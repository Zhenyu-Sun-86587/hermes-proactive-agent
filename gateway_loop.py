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

    def step(self, directory, recovering):
        from .runner import heartbeat
        with Store(directory) as store:
            if not store.get("initialized") or store.get("worker_profile") != setup.WORKER:
                raise ValueError("请运行 hermes proactive setup")
            if recovering:
                Engine(store, control.policy(store)).restart(tick_seconds=store.get("tick_seconds", 60))
            heartbeat(self.ctx, store, self.stopping)
            return store.get("last_heartbeat_at", time()) + store.get("tick_seconds", 60)

    async def run(self, directory):
        while not self.stopping.is_set():
            with scheduler_lock(directory, "gateway") as acquired:
                if acquired:
                    await self.serve(directory)
                    return
            await asyncio.sleep(1)

    async def serve(self, directory):
        request = directory / "tick.request"
        recovering = True
        loop = asyncio.get_running_loop()
        while not self.stopping.is_set():
            request.unlink(missing_ok=True)
            step = asyncio.create_task(asyncio.to_thread(self.step, directory, recovering))
            try:
                next_tick = await asyncio.shield(step)
            except asyncio.CancelledError:
                self.stopping.set()
                await step  # Keep the lease until the subprocess and SQLite writer exit.
                raise
            recovering = False
            due = loop.time() + max(0, next_tick - time())
            while loop.time() < due and not request.exists():
                await asyncio.sleep(min(1, due - loop.time()))


def register(ctx):
    if setup.profile() == "default":
        lifecycle = Lifecycle(ctx)
        sys.modules[BRIDGE] = lifecycle.bridge
        ctx.on_unload(lifecycle.close)
        # A reload after gateway:startup can reattach to the same live event loop.
        hook = sys.modules.get("proactive_agent_started_gateway")
        if hook is not None and hook.loop.is_running():
            hook.loop.call_soon_threadsafe(lifecycle.start)
