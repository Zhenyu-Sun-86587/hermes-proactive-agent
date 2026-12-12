"""Single-flight proactive worker and direct default delivery."""
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import asdict

from . import control, hooks, outbox, ownership, rss, tracks, setup
from .engine import MAX_TURNS, RUN_SECONDS, Engine, Run

hermes_command = setup.hermes_argv


def direct_send(ctx, store, engine, run_id, text, *, report_through=None):
    """Persist a send before attempting transport. Return True, False, or queued."""
    with outbox.delivery_lock(store) as acquired:
        if not acquired:
            return False
        with store.transaction():
            if not engine.is_current(run_id):
                return False
            entry = outbox.enqueue(store, run_id, text, report_through)
        if entry is None:
            return False
        if outbox.deliver(store, engine, hermes_command, entry_id=entry, live_run=run_id):
            return True
        row = store.db.execute("SELECT status FROM outbox WHERE id=?", (entry,)).fetchone()
        return "queued" if row and row[0] == "pending" else False


def execute(ctx, store):
    run = Run(**json.load(sys.stdin))
    tstore = store.for_track(run.track_id)
    if setup.profile() != run.worker_profile:
        raise ValueError("housekeeping run worker profile mismatch")
    engine = Engine(tstore, control.policy(tstore))
    if run.track != "housekeeping" or not engine.is_current(run.id):
        raise ValueError("housekeeping run is no longer admitted")
    tracks.run_track(
        ctx,
        tstore,
        engine,
        run,
        lambda text, cutoff: direct_send(ctx, tstore, engine, run.id, text, report_through=cutoff),
    )


def supervise(ctx, store, engine, run, stopping=None):
    default_seconds = ctx.get_config("run_seconds", RUN_SECONDS)
    default_turns = ctx.get_config("max_turns", MAX_TURNS)
    seconds = engine.policy.run_seconds if engine.policy.run_seconds != RUN_SECONDS else default_seconds
    turns = engine.policy.max_turns if engine.policy.max_turns != MAX_TURNS else default_turns
    if seconds <= 0 or turns <= 0:
        raise ValueError("run_seconds and max_turns must be positive")
    profile = run.worker_profile
    worker_dir = setup._worker_home(store.data_dir.parents[1], profile)
    hooks.require_native(setup._config(worker_dir))
    if run.track == "foreground":
        store.set("turn_limit:" + run.id, turns)
        prompt = tracks.foreground_prompt(ctx, store, engine, run)
        payload = f"PROACTIVE_RUN {run.id}\n{prompt}"
        args = [
            "-p", profile, "chat", "--query-file", "-", "--oneshot", "-Q",
            "--toolsets", hooks.TOOLSETS, "--max-turns", str(turns),
            "--run-budget", str(seconds), "--source", "tool",
        ]
    else:
        args = ["-p", profile, "proactive", "execute-run"]
        payload = json.dumps(asdict(run))
    # The CLI's quiet-session SIGTERM handler interrupts its remote gateway turn.
    started = time.monotonic()
    deadline = started + seconds + 30
    stop_reason = None
    with subprocess.Popen(
        hermes_command(args),
        stdin=subprocess.PIPE,
        text=True,
        stdout=subprocess.DEVNULL,
        cwd=store.data_dir,
        start_new_session=True,
    ) as child:
        try:
            child.stdin.write(payload)
            child.stdin.close()
            while (
                child.poll() is None
                and (stopping is None or not stopping.is_set())
                and engine.is_current(run.id)
                and time.monotonic() < deadline
            ):
                time.sleep(0.25)
        finally:
            if child.poll() is None:
                if stopping is not None and stopping.is_set():
                    stop_reason = "scheduler_stopping"
                elif not engine.is_current(run.id):
                    stop_reason = "control"
                elif time.monotonic() >= deadline:
                    stop_reason = "timeout"
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
            child.wait()
    if stop_reason is None and time.monotonic() - started >= seconds:
        stop_reason = "timeout"
    return child.returncode, stop_reason


def _execute_admitted(ctx, store, engine, run, stopping=None):
    labels = None
    budget_stop = False
    code = None
    reason = None
    try:
        code, reason = supervise(ctx, store, engine, run, stopping)
    finally:
        with store.transaction():
            valid = engine.is_current(run.id)
            if run.track == "foreground":
                labels = store.get("release:" + run.id)
            elif code == 0:
                labels = {}
            if not valid:
                labels = None
                reason = reason or "control"
            elif labels is not None:
                reason = "completed"
            elif reason is None:
                last_stop = store.db.execute(
                    """
                    SELECT json_extract(detail,'$.reason') FROM events
                    WHERE track_id=? AND kind='request.stopped' AND json_extract(detail,'$.run')=?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (store.track_id, run.id),
                ).fetchone()
                spent = store.db.execute("SELECT reserved FROM runs WHERE id=?", (run.id,)).fetchone()
                calls = store.db.execute(
                    "SELECT count(DISTINCT request_id) FROM api_attempts WHERE run_id=?",
                    (run.id,),
                ).fetchone()[0]
                turn_limit = store.get("turn_limit:" + run.id, ctx.get_config("max_turns", MAX_TURNS))
                if last_stop:
                    reason = last_stop[0]
                    budget_stop = reason == "budget" and not spent["reserved"]
                elif code is None:
                    reason = "worker_error"
                elif code:
                    reason = "child_exit"
                elif run.track == "foreground" and calls >= turn_limit:
                    reason = "turn_limit"
                else:
                    reason = "missing_finish"
            if valid and run.track == "foreground":
                tracks.queue_findings(store, run, interrupted=labels is None)
            engine.finish(run.id, labels, reason=reason, child_exit=code)
            store.db.execute("DELETE FROM state WHERE key IN (?,?)", ("release:" + run.id, "turn_limit:" + run.id))

    failed = bool(labels is None and (code or not budget_stop))
    result = {
        "run": run.id,
        "track": run.track,
        "track_id": run.track_id,
        "worker_profile": run.worker_profile,
        "exit": (code or 1) if failed else 0,
        "reason": reason,
    }
    if labels is None:
        result["child_exit"] = code
    return result


def heartbeat(ctx, store, stopping=None, *, force=False, force_track=None):
    engine = Engine(store, control.policy(store))
    if stopping is not None and stopping.is_set():
        return {"wake": False, "stopping": True}
    if not store.get("paused"):
        with outbox.delivery_lock(store) as acquired:
            if acquired:
                outbox.deliver(store, engine, hermes_command)
        rss.poll_all(store)
    if stopping is not None and stopping.is_set():
        return {"wake": False, "stopping": True}
    target_track = force_track
    if target_track is None and force:
        has_req = store.db.execute(
            "SELECT 1 FROM wake_requests WHERE expires_at>=? LIMIT 1", (time.time(),)
        ).fetchone()
        if not has_req:
            target_track = store.track_id
    with store.transaction():
        # RSS is polled outside the lock. Apply any policy change committed during I/O.
        engine.policy = control.policy(store)
        run = engine.tick_all(force_track=target_track, housekeeping_check=tracks.housekeeping_due)
    if not run:
        result = {"wake": False, "paused": store.get("paused")}
        if force or force_track:
            tstore = store.for_track(target_track) if target_track else store
            result["reason"] = (
                "paused" if tstore.is_paused() else "running" if engine._running() else "budget"
            )
        return result
    tstore = store.for_track(run.track_id)
    tengine = Engine(tstore, control.policy(tstore))
    with ownership.hold(store, run.id):
        return _execute_admitted(ctx, tstore, tengine, run, stopping)


def run_loop(ctx, store, *, once, force=False, track_id=None):
    from .gateway_loop import request_tick, request_wake, scheduler_lock

    with scheduler_lock(store.data_dir, "cli") as acquired:
        if not acquired:
            if once and (request_wake(store, track_id=track_id) if force else request_tick(store)):
                print(control.json_text({"queued": True}))
                return
            raise ValueError("另一个调度器正在运行")
        Engine(store, control.policy(store)).restart(tick_seconds=store.get("tick_seconds", 60))
        while True:
            if force:
                result = heartbeat(ctx, store, force=True, force_track=track_id or store.track_id)
            else:
                result = heartbeat(ctx, store)
            print(control.json_text(result), flush=True)
            if once:
                if result.get("exit"):
                    raise SystemExit(1)
                return
            due = store.get("last_heartbeat_at") + store.get("tick_seconds", 60)
            time.sleep(max(0, due - time.time()))
