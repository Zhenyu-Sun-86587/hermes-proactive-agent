"""Scheduler-owned, run-specific file locks for native gateway workers."""
from contextlib import contextmanager


def _path(store, run_id):
    return store.data_dir / f"worker-{run_id}.lock"


@contextmanager
def hold(store, run_id):
    import fcntl

    path = _path(store, run_id)
    with path.open("xb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        store.set("supervised:" + run_id, True)
        yield  # finish/recovery retires the marker in the same transaction as the run.


def alive(store, run_id):
    if not store.get("supervised:" + run_id):
        return True  # Engine-only evaluations have no external worker.
    import fcntl

    try:
        lock = _path(store, run_id).open("rb")
    except FileNotFoundError:
        return False
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def retire(store, run_id):
    store.db.execute("DELETE FROM state WHERE key=?", ("supervised:" + run_id,))
    _path(store, run_id).unlink(missing_ok=True)
