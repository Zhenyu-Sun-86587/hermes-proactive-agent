"""Persistent text delivery through the paired default profile."""
import fcntl
import hashlib
import json
import subprocess
from contextlib import contextmanager
from time import time

from .engine import effective_delivery_mode, track_policy


MIN_DELIVERY_INTERVAL = 30 * 60
STALE_OUTBOX_TTL = 12 * 3600
MAX_PENDING_NON_REPORT = 2


@contextmanager
def delivery_lock(store):
    with (store.data_dir / "delivery.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def suppress_track(store, track_id, reason="silent", *, now=None):
    """Cancel pending queued messages for a track switched to silent/archived."""
    now = time() if now is None else now
    rows = store.db.execute(
        "SELECT id, run_id FROM outbox WHERE track_id=? AND status='pending'",
        (track_id,),
    ).fetchall()
    tstore = store.for_track(track_id)
    for r in rows:
        store.db.execute("DELETE FROM outbox WHERE id=?", (r["id"],))
        tstore.log("delivery.expired", {"run": r["run_id"], "id": r["id"], "reason": reason}, now)
    return len(rows)


def prune_expired(store, now):
    """Expire stale non-report pending items so old exploration updates are not delivered cold."""
    cutoff = now - STALE_OUTBOX_TTL
    stale = store.db.execute(
        "SELECT id, run_id, track_id FROM outbox WHERE status='pending' AND report_through IS NULL AND created_at<?",
        (cutoff,),
    ).fetchall()
    for r in stale:
        store.db.execute("DELETE FROM outbox WHERE id=?", (r["id"],))
        tstore = store.for_track(r["track_id"])
        tstore.log("delivery.expired", {"run": r["run_id"], "id": r["id"], "reason": "stale"}, now)
    return len(stale)


def enqueue(store, run_id, text, report_through=None, *, now=None):
    """Queue only on a live, bound route. Hard-blocks silent/disabled tracks."""
    policy = track_policy(store)
    mode = effective_delivery_mode(store, policy)
    if mode == "silent":
        store.log("delivery.skipped", {"run": run_id, "reason": "silent"})
        return None
    target = store.get("delivery_target")
    if mode != "live" or not target:
        store.log("delivery.skipped", {"run": run_id, "reason": "dry-run or unbound"})
        return None
    if not text.strip() or "MEDIA:" in text.upper():
        store.log("delivery.skipped", {"run": run_id, "reason": "text messages only"})
        return None
    digest = hashlib.sha256(text.strip().encode()).hexdigest()
    if digest in store.get("delivery_hashes", []):
        return None
    now = time() if now is None else now
    prune_expired(store, now)
    row = store.db.execute(
        """
        INSERT INTO outbox(run_id,target,digest,text,report_through,created_at,retry_at,track_id)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(digest) DO NOTHING RETURNING id
        """,
        (run_id, target, digest, text, report_through, now, now, store.track_id),
    ).fetchone()
    if row:
        store.log("delivery.queued", {"run": run_id, "id": row["id"], "track_id": store.track_id}, now)
        if report_through is None:
            # Cap non-report queue per track so custom tracks never evict general's messages.
            overflow = store.db.execute(
                "SELECT id, run_id FROM outbox "
                "WHERE status='pending' AND target=? AND track_id=? AND report_through IS NULL "
                "ORDER BY id DESC LIMIT -1 OFFSET ?",
                (target, store.track_id, MAX_PENDING_NON_REPORT),
            ).fetchall()
            for old in overflow:
                store.db.execute("DELETE FROM outbox WHERE id=?", (old["id"],))
                store.log("delivery.expired", {"run": old["run_id"], "id": old["id"], "reason": "queue_cap"}, now)
        return row["id"]
    return None


def deliver(store, engine, command, *, entry_id=None, live_run=None, now=None):
    """Send one due entry under the delivery lock, with the receipt committed atomically."""
    explicit_now = now is not None
    now = time() if now is None else now
    with store.transaction():
        store.db.execute("UPDATE outbox SET status='uncertain' WHERE status='sending'")
        prune_expired(store, now)
        target = store.get("delivery_target")
        if (
            not target
            or store.get("paused", False)
            or (live_run is not None and not engine.is_current(live_run, now))
        ):
            return False
        last_sent = store.db.execute("SELECT max(at) FROM deliveries").fetchone()[0]
        if last_sent is not None and now - last_sent < MIN_DELIVERY_INTERVAL:
            return False
        candidates = store.db.execute(
            """
            SELECT * FROM outbox WHERE status='pending' AND target=? AND retry_at<=?
            AND id=coalesce(?,id)
            ORDER BY (report_through IS NULL), (track_id != 'general'), id
            """,
            (target, now, entry_id),
        ).fetchall()
        row = None
        for cand in candidates:
            tid = cand["track_id"]
            tstore = store.for_track(tid)
            trow = tstore.track()
            tpol = track_policy(tstore)
            tmode = effective_delivery_mode(tstore, tpol)
            if trow["deleted_at"] is not None or tmode == "silent":
                store.db.execute("DELETE FROM outbox WHERE id=?", (cand["id"],))
                tstore.log("delivery.expired", {"run": cand["run_id"], "id": cand["id"], "reason": "silent"}, now)
                continue
            if tmode != "live":
                continue
            tengine = engine.for_track(tid) if tid != engine.store.track_id else engine
            if not tengine.can_send(now):
                continue
            row = cand
            break
        if not row:
            return False
        store.db.execute("UPDATE outbox SET status='sending',attempts=attempts+1 WHERE id=?", (row["id"],))

    try:
        result = subprocess.run(
            command(["-p", "default", "send", "--to", target, "--json", "--file", "-"]),
            input=row["text"],
            capture_output=True,
            text=True,
            timeout=75,
        )
        receipt = json.loads(result.stdout)
        if not isinstance(receipt, dict):
            receipt = {}
    except OSError:
        receipt = {"success": False}
    except (subprocess.TimeoutExpired, ValueError):
        receipt = {}

    with store.transaction():
        done_at = now if explicit_now else time()
        tid = row["track_id"]
        tstore = store.for_track(tid)
        tengine = engine.for_track(tid) if tid != engine.store.track_id else engine
        if receipt.get("success") is not True or receipt.get("skipped"):
            status = "pending" if receipt.get("success") is False else "uncertain"
            delay = min(3600, 60 * 2 ** min(6, row["attempts"]))
            store.db.execute(
                "UPDATE outbox SET status=?,retry_at=? WHERE id=?",
                (status, done_at + delay, row["id"]),
            )
            tstore.log("delivery.failed", {"run": row["run_id"], "id": row["id"], "status": status}, done_at)
            return False
        is_care = False
        if row["report_through"] is None:
            run_row = store.db.execute("SELECT targets FROM runs WHERE id=?", (row["run_id"],)).fetchone()
            if run_row:
                is_care = "care" in json.loads(run_row["targets"])
        tengine.mark_sent(now if explicit_now else None, reset_care=is_care, run_id=row["run_id"])
        if row["report_through"] is not None:
            tstore.set("last_report_at", max(tstore.get("last_report_at", 0) or 0, row["report_through"]))
        receipts = store.get("delivery_hashes", [])
        store.set("delivery_hashes", (receipts + [row["digest"]])[-25:])
        store.db.execute("DELETE FROM outbox WHERE id=?", (row["id"],))
        tstore.log(
            "delivery.sent",
            {
                "run": row["run_id"],
                "track_id": tid,
                "target": target,
                "hash": row["digest"],
                "mirrored": bool(receipt.get("mirrored")),
            },
            done_at,
        )
    return True
