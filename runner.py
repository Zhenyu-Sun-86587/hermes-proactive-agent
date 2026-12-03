"""Single-flight proactive worker and direct default delivery."""
import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import asdict

from hermes_cli.chat_launch import hermes_command

from . import control, hooks, ownership, rss, tracks, setup
from .engine import Engine, Run


def direct_send(ctx, store, engine, run_id, text, *, report_through=None):
    """One delivery decision. Only a receipt can advance the report pointer."""
    # Hermes can dispatch parallel tool calls inside a single admitted research session.
    with (store.data_dir / "delivery.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return _deliver(ctx, store, engine, run_id, text, report_through)


def _deliver(ctx, store, engine, run_id, text, report_through):
    target = store.get("delivery_target")
    digest = hashlib.sha256(text.strip().encode()).hexdigest()
    if not engine.is_current(run_id) or not engine.can_send():
        return False
    if store.get("dry_run", True) or not target:
        store.log("delivery.skipped", {"run": run_id, "reason": "dry-run or unbound"})
        return False
    if not text.strip() or "MEDIA:" in text.upper():
        store.log("delivery.skipped", {"run": run_id, "reason": "text messages only"})
        return False
    receipts = store.get("delivery_hashes", [])
    if digest in receipts:
        return False
    # The default CLI performs a text-only direct send and its native session mirror.
    command = hermes_command(["-p", "default", "send", "--to", target, "--json", "--file", "-"])
    if not engine.is_current(run_id) or not engine.can_send():
        return False
    result = subprocess.run(command, input=text, capture_output=True, text=True, timeout=75)
    if result.returncode:
        store.log("delivery.failed", {"run": run_id, "exit": result.returncode})
        return False
    receipt = json.loads(result.stdout)
    if not receipt.get("success") or receipt.get("skipped"):
        store.log("delivery.failed", {"run": run_id, "reason": "no receipt"})
        return False
    with store.transaction():
        engine.mark_sent()
        if report_through is not None:
            store.set("last_report_at", report_through)
        store.set("delivery_hashes", (receipts + [digest])[-25:])
        store.set("unmirrored_message", None if receipt.get("mirrored") else
                  {"target": target, "text": text})
        store.log("delivery.sent", {"run": run_id, "target": target, "hash": digest,
                                    "mirrored": bool(receipt.get("mirrored"))})
    return True


def execute(ctx, store, peer_home):
    engine = Engine(store, control.policy(store))
    run = Run(**json.load(sys.stdin))
    if run.track != "housekeeping" or not engine.is_current(run.id):
        raise ValueError("housekeeping run is no longer admitted")
    tracks.run_track(ctx, store, engine, run, peer_home,
                     lambda text, cutoff: direct_send(ctx, store, engine, run.id, text,
                                                      report_through=cutoff))


def supervise(ctx, store, engine, run, stopping=None):
    seconds = ctx.get_config("run_seconds", 300)
    turns = ctx.get_config("max_turns", 8)
    if seconds <= 0 or turns <= 0:
        raise ValueError("run_seconds and max_turns must be positive")
    profile = setup.WORKER
    hooks.require_native(setup._config(store.data_dir.parents[1] / "profiles" / profile))
    if run.track == "foreground":
        prompt = tracks.foreground_prompt(ctx, store, engine, run, store.data_dir.parents[1])
        payload = f"PROACTIVE_RUN {run.id}\n{prompt}"
        args = ["-p", profile, "chat", "--query-file", "-", "--oneshot", "-Q",
                "--toolsets", hooks.TOOLSETS, "--max-turns", str(turns),
                "--run-budget", str(seconds), "--source", "tool"]
    else:
        args = ["-p", profile, "proactive", "execute-run"]
        payload = json.dumps(asdict(run))
    # The CLI's quiet-session SIGTERM handler interrupts its remote gateway turn.
    deadline = time.monotonic() + seconds + 30
    with subprocess.Popen(hermes_command(args), stdin=subprocess.PIPE, text=True,
                          stdout=subprocess.DEVNULL, cwd=store.data_dir,
                          start_new_session=True) as child:
        try:
            child.stdin.write(payload)
            child.stdin.close()
            while (child.poll() is None and (stopping is None or not stopping.is_set())
                   and engine.is_current(run.id) and time.monotonic() < deadline):
                time.sleep(0.25)
        finally:
            if child.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
            child.wait()
    return child.returncode


def _execute_admitted(ctx, store, engine, run, stopping=None):
    labels = None
    budget_stop = False
    try:
        code = supervise(ctx, store, engine, run, stopping)
        if not code:
            labels = (store.get("release:" + run.id) if run.track == "foreground" else {})
    finally:
        with store.transaction():
            if labels is None and engine.is_current(run.id):
                stop = store.db.execute("""
                    SELECT json_extract(e.detail,'$.reason') AS reason, r.reserved
                    FROM runs r JOIN events e ON e.at >= r.started
                    WHERE r.id=? AND e.kind='request.stopped'
                      AND json_extract(e.detail,'$.run')=r.id
                    ORDER BY e.id DESC LIMIT 1
                """, (run.id,)).fetchone()
                budget_stop = bool(stop and stop["reason"] == "budget" and not stop["reserved"])
            engine.finish(run.id, labels)
            store.db.execute("DELETE FROM state WHERE key=?", ("release:" + run.id,))

    failed = bool(code or (labels is None and not budget_stop))
    result = {"run": run.id, "track": run.track, "exit": code or int(failed)}
    if not code and failed:
        result["child_exit"] = code
    if not code and budget_stop:
        result["reason"] = "budget"
    return result


def heartbeat(ctx, store, stopping=None, *, force=False):
    engine = Engine(store, control.policy(store))
    if not store.get("paused"):
        rss.poll(engine)
    if stopping is not None and stopping.is_set():
        return {"wake": False, "stopping": True}
    with store.transaction():
        # RSS is polled outside the lock. Apply any policy change committed during I/O.
        engine.policy = control.policy(store)
        run = engine.tick(housekeeping_due=tracks.housekeeping_due(store), force=force)
    if not run:
        result = {"wake": False, "paused": store.get("paused")}
        if force:
            result["reason"] = "paused" if store.get("paused") else "running" if engine._running() else "budget"
        return result
    with ownership.hold(store, run.id):
        return _execute_admitted(ctx, store, engine, run, stopping)


def run_loop(ctx, store, *, once, force=False):
    from .gateway_loop import request_tick, request_wake, scheduler_lock

    with scheduler_lock(store.data_dir, "cli") as acquired:
        if not acquired:
            if once and (request_wake(store) if force else request_tick(store)):
                print(control.json_text({"queued": True}))
                return
            raise ValueError("另一个调度器正在运行")
        Engine(store, control.policy(store)).restart(tick_seconds=store.get("tick_seconds", 60))
        while True:
            result = heartbeat(ctx, store, force=force) if force else heartbeat(ctx, store)
            print(control.json_text(result), flush=True)
            if once:
                if result.get("exit"):
                    raise SystemExit(1)
                return
            due = store.get("last_heartbeat_at") + store.get("tick_seconds", 60)
            time.sleep(max(0, due - time.time()))
