"""Persistent text delivery through the paired default profile."""
import fcntl
import hashlib
import json
import subprocess
from contextlib import contextmanager
from time import time


@contextmanager
def delivery_lock(store):
    with (store.data_dir / "delivery.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def enqueue(store, run_id, text, report_through=None):
    """Queue only on a live, bound route. Caller owns the store transaction."""
    target = store.get("delivery_target")
    if store.get("dry_run", True) or not target:
        store.log("delivery.skipped", {"run": run_id, "reason": "dry-run or unbound"})
        return None
    if not text.strip() or "MEDIA:" in text.upper():
        store.log("delivery.skipped", {"run": run_id, "reason": "text messages only"})
        return None
    digest = hashlib.sha256(text.strip().encode()).hexdigest()
    if digest in store.get("delivery_hashes", []):
        return None
    now = time()
    row = store.db.execute("""
        INSERT INTO outbox(run_id,target,digest,text,report_through,created_at,retry_at)
        VALUES(?,?,?,?,?,?,?) ON CONFLICT(digest) DO NOTHING RETURNING id
    """, (run_id, target, digest, text, report_through, now, now)).fetchone()
    if row:
        store.log("delivery.queued", {"run": run_id, "id": row["id"]}, now)
        return row["id"]
    return None


def deliver(store, engine, command, *, entry_id=None, live_run=None):
    """Send one due entry under the delivery lock, with the receipt committed atomically."""
    with store.transaction():
        now = time()
        store.db.execute("UPDATE outbox SET status='uncertain' WHERE status='sending'")
        target = store.get("delivery_target")
        if (not target or store.get("dry_run", True) or not engine.can_send(now)
                or (live_run is not None and not engine.is_current(live_run, now))):
            return False
        row = store.db.execute("""
            SELECT * FROM outbox WHERE status='pending' AND target=? AND retry_at<=?
            AND id=coalesce(?,id) ORDER BY id LIMIT 1
        """, (target, now, entry_id)).fetchone()
        if not row:
            return False
        store.db.execute("UPDATE outbox SET status='sending',attempts=attempts+1 WHERE id=?", (row["id"],))

    try:
        result = subprocess.run(command(["-p", "default", "send", "--to", target, "--json", "--file", "-"]),
                                input=row["text"], capture_output=True, text=True, timeout=75)
        receipt = json.loads(result.stdout)
        if not isinstance(receipt, dict):
            receipt = {}
    except OSError:
        # Popen failed before contacting the transport.
        receipt = {"success": False}
    except (subprocess.TimeoutExpired, ValueError):
        receipt = {}

    with store.transaction():
        if receipt.get("success") is not True or receipt.get("skipped"):
            # A missing receipt can mean the transport sent successfully before its
            # process died. Keep that entry visible and avoid an automatic duplicate.
            status = "pending" if receipt.get("success") is False else "uncertain"
            delay = min(3600, 60 * 2 ** min(6, row["attempts"]))
            store.db.execute("UPDATE outbox SET status=?,retry_at=? WHERE id=?",
                             (status, time() + delay, row["id"]))
            store.log("delivery.failed", {"run": row["run_id"], "id": row["id"], "status": status})
            return False
        engine.mark_sent()
        if row["report_through"] is not None:
            store.set("last_report_at", max(store.get("last_report_at", 0) or 0, row["report_through"]))
        receipts = store.get("delivery_hashes", [])
        store.set("delivery_hashes", (receipts + [row["digest"]])[-25:])
        store.db.execute("DELETE FROM outbox WHERE id=?", (row["id"],))
        store.log("delivery.sent", {"run": row["run_id"], "target": target, "hash": row["digest"],
                                    "mirrored": bool(receipt.get("mirrored"))})
    return True
