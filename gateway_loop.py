"""The default gateway owns one scheduler lease across all hosted profiles."""
import asyncio
import fcntl
import sys
import threading
from contextlib import contextmanager
from types import ModuleType
from time import time

from . import control, setup
from .engine import Engine
from .store import Store

BRIDGE = "proactive_agent_gateway_lifecycle"
STARTED_GATEWAY = "proactive_agent_started_gateway"


@contextmanager
def scheduler_lock(directory, owner):
    # Keep the inode. flock releases on process death, including container restarts.
    with (directory / "scheduler.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        lock.seek(0)
        lock.truncate()
        lock.write(owner)
        lock.flush()
        yield True


def gateway_active(store):
    path = store.data_dir / "scheduler.lock"
    if not path.exists():
        return False
    with path.open() as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return lock.read() == "gateway"
    return False


def request_tick(store):
    if gateway_active(store):
        (store.data_dir / "tick.request").touch()
        return True
    return False


def request_wake(store, track_id=None):
    tid = store.track_id if track_id is None else track_id
    if gateway_active(store):
        now = time()
        with store.transaction():
            store.for_track(tid)
            store.db.execute(
                "INSERT INTO wake_requests(track_id,requested_at,expires_at) VALUES(?,?,?) "
                "ON CONFLICT(track_id) DO UPDATE SET requested_at=excluded.requested_at,expires_at=excluded.expires_at",
                (tid, now, now + 600),
            )
        (store.data_dir / "wake.request").touch()
        return True
    return False


def start_if_online(store):
    """Called by the synchronous REST handler after setup has committed."""
    if gateway_active(store):
        return True
    hook = sys.modules.get(STARTED_GATEWAY)
    if hook is None or not hook.loop.is_running():
        return False

    async def start():
        lifecycle = sys.modules.get(BRIDGE)
        if lifecycle is None:
            return False
        lifecycle.start()
        return True

    # The handler runs in FastAPI's thread pool. Wait only for task creation,
    # never for RSS, model calls, or the rest of the heartbeat.
    return asyncio.run_coroutine_threadsafe(start(), hook.loop).result(timeout=5)


class Lifecycle:
    def __init__(self, ctx):
        self.bridge = ModuleType(BRIDGE)
        self.bridge.start = self.start
        self.ctx = ctx
        self.task = None
        self.stopping = threading.Event()

    def start(self):
        if self.stopping.is_set() or self.task is not None and not self.task.done():
            return
        directory = setup.root_home() / "plugin-data" / setup.PLUGIN
        self.task = self.ctx.spawn_task(self.run(directory), name="proactive-agent-heartbeat")

    def close(self):
        self.stopping.set()
        if self.task is not None:
            self.task.get_loop().call_soon_threadsafe(self.cancel)
        if sys.modules.get(BRIDGE) is self.bridge:
            del sys.modules[BRIDGE]

    def cancel(self):
        if not self.task.done() and not self.task.cancelling():
            self.task.cancel()

    def step(self, directory, recovering, force=False):
        from .runner import heartbeat
        with Store(directory) as store:
            if not store.get("initialized") or store.get("worker_profile") != setup.WORKER:
                raise ValueError("请运行 hermes proactive setup")
            if recovering:
                Engine(store, control.policy(store)).restart(tick_seconds=store.get("tick_seconds", 60))
            if force:
                heartbeat(self.ctx, store, self.stopping, force=True)
            else:
                heartbeat(self.ctx, store, self.stopping)
            return store.get("last_heartbeat_at", time()) + store.get("tick_seconds", 60)

    async def run(self, directory):
        while not self.stopping.is_set():
            with scheduler_lock(directory, "gateway") as acquired:
                if acquired:
                    await self.serve(directory)
                    return
            await asyncio.sleep(1)

    def _record_error(self, directory, exc):
        with Store(directory) as store:
            store.log("heartbeat.error", {"error": f"{type(exc).__name__}: {exc}"})
            return time() + store.get("tick_seconds", 60)

    async def serve(self, directory):
        tick_request = directory / "tick.request"
        wake_request = directory / "wake.request"
        recovering = True
        loop = asyncio.get_running_loop()
        while not self.stopping.is_set():
            try:
                wake_request.unlink()
                force = True
            except FileNotFoundError:
                force = False
            tick_request.unlink(missing_ok=True)
            step = asyncio.create_task(asyncio.to_thread(self.step, directory, recovering, force))
            try:
                next_tick = await asyncio.shield(step)
            except asyncio.CancelledError:
                self.stopping.set()
                await step  # Keep the lease until the subprocess and SQLite writer exit.
                raise
            except Exception as exc:
                next_tick = await asyncio.to_thread(self._record_error, directory, exc)
            recovering = False
            due = loop.time() + max(0, next_tick - time())
            while loop.time() < due and not tick_request.exists() and not wake_request.exists():
                await asyncio.sleep(min(1, due - loop.time()))


def register(ctx):
    if setup.profile() == "default":
        lifecycle = Lifecycle(ctx)
        sys.modules[BRIDGE] = lifecycle.bridge
        ctx.on_unload(lifecycle.close)
        # A reload after gateway:startup can reattach to the same live event loop.
        hook = sys.modules.get(STARTED_GATEWAY)
        if hook is not None and hook.loop.is_running():
            hook.loop.call_soon_threadsafe(lifecycle.start)
