import argparse
import asyncio
import importlib.util
import json
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from hermes_yaml import safe_load

from proactive_agent import control, gateway_loop, integration, runner, setup, tracks
from proactive_agent.engine import DAY, HALF_LIFE, Engine, Policy
from proactive_agent.store import Store


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "home"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    (root / "config.yaml").write_text(
        "model: {default: test, provider: custom}\nweb: {search_backend: searxng}\n"
        "plugins: {enabled: [other-plugin]}\n")
    (root / ".env").write_text("TEST_KEY=fixture-only\n")
    (root / "channel_directory.json").write_text(json.dumps({"platforms": {"telegram": [
        {"id": "123:42", "thread_id": "42", "type": "dm"}, {"id": "999", "type": "group"}]}}))
    return root


def options(*args):
    parser = argparse.ArgumentParser()
    integration.setup_cli(parser)
    return parser.parse_args(["setup", *args])


def provision(home, *args):
    with Store(home / "plugin-data" / setup.PLUGIN) as store:
        return setup.run(store, Engine(store, control.policy(store)), options(*args))


def test_setup_inherits_once_and_limits_profile(home, monkeypatch):
    for _ in range(2):
        assert provision(home, "--yes") == {"initialized": True, "worker_profile": "proactive", "dry_run": True}
    worker, = (home / "profiles").iterdir()
    assert worker.name == "proactive"
    assert (worker / ".env").read_bytes() == (home / ".env").read_bytes()
    assert (worker / ".env").stat().st_mode & 0o777 == 0o600
    assert (worker / "plugins/proactive-agent").is_symlink()
    cfg = safe_load((worker / "config.yaml").read_text())
    assert cfg["model"] == {"default": "test", "provider": "custom"}
    assert cfg["web"]["search_backend"] == "searxng"
    assert cfg["platforms"]["telegram"]["enabled"] is False
    assert "other-plugin" in safe_load((home / "config.yaml").read_text())["plugins"]["enabled"]
    with integration.user_store(None) as store:
        assert store.get("delivery_target") == "telegram:123:42"
        assert store.get("last_memory_inherit_at")
    monkeypatch.setenv("HERMES_HOME", str(worker))
    with integration.worker_store(None) as store:
        assert store.data_dir == home / "plugin-data/proactive-agent"
    with pytest.raises(ValueError, match="default"):
        integration.cli(None, options("--yes"))
    monkeypatch.setenv("HERMES_HOME", str(home / "profiles/another"))
    with pytest.raises(ValueError, match="proactive"):
        integration.worker_store(None)


def test_interactive_setup_and_private_sync(home, monkeypatch):
    from hermes_cli import setup as prompts
    answers = {"模型名": "custom-model", "Provider": "custom", "时区": "Asia/Shanghai"}
    monkeypatch.setattr(prompts, "prompt", lambda label, default=None: answers.get(label, default))
    monkeypatch.setattr(prompts, "prompt_choice", lambda *args, **kw: 1)
    monkeypatch.setattr(prompts, "prompt_yes_no", lambda label, default: False)
    provision(home)
    cfg = safe_load((home / "profiles/proactive/config.yaml").read_text())
    assert cfg["model"]["default"] == "custom-model"
    with integration.user_store(None) as store:
        engine = Engine(store, control.policy(store))
        assert not any(engine.snapshot()["sources"].values())
        assert engine.policy.timezone == "Asia/Shanghai"


def test_actual_tools_idea_lifecycle(home):
    ctx = SimpleNamespace(session_source=lambda: "cli", session_surface=lambda: "cli", fork_origin=lambda: "",
                          in_delegated_child=lambda **kw: False, turn_origin=lambda: None, current_cron_execution=lambda: None)
    handler = integration.tool_handler(ctx, "proactive_manage")

    def manage(action, **args):
        return json.loads(handler(dict(action=action, **args)))
    first = manage("add_idea", text="original", tags=["X"])["ideas"][0]
    edited = manage("update_idea", idea_id=first["id"], text="edited")["idea"]
    assert edited == {**first, "text": "edited"}
    assert "error" in manage("update_idea", idea_id=first["id"])
    other = manage("add_idea", text="duplicate")["id"]
    assert "error" in manage("update_idea", idea_id=other, text="edited")
    assert manage("delete_idea", idea_id=other)["deleted"]
    promoted = manage("promote_idea", idea_id=first["id"], is_user_responsibility=True)["item_id"]
    note = manage("note", item_id=promoted)
    assert note["id"] == promoted and note["title"] == "edited" and "# edited" in note["note"]
    assert "error" in manage("note")
    assert "note" in control.ACTIONS and "wake_now" in control.ACTIONS
    assert "压力" in control.STATUS_SCHEMA["description"] and "Ideas" in control.STATUS_SCHEMA["description"]
    assert "note" in control.MANAGE_SCHEMA["description"] and "wake_now" in control.MANAGE_SCHEMA["description"]
    manage("source", name="hermes-releases", enabled=False)
    manage("budget", cycle_tokens=40000, reserve_tokens=5000, run_tokens=9000)
    state = json.loads(integration.tool_handler(ctx, "proactive_status")({}))
    assert not state["ideas"] and state["responsibilities"][0]["id"] == promoted
    assert state["budget"]["run_tokens"] == 9000 and not state["sources"]["hermes-releases"]["enabled"]


def test_tools_and_slash_accessible_to_any_bot_or_surface(home, monkeypatch):
    provision(home, "--yes")
    bot_ctx = SimpleNamespace(
        session_source=lambda: "feishu",
        session_surface=lambda: "feishu",
        fork_origin=lambda: "subagent",
        in_delegated_child=lambda **kw: True,
        turn_origin=lambda: "cron",
        current_cron_execution=lambda: "job-1",
    )
    status_fn = integration.tool_handler(bot_ctx, "proactive_status")
    manage_fn = integration.tool_handler(bot_ctx, "proactive_manage")
    slash_fn = integration.command_handler(bot_ctx)

    # Accessible from any bot / delegated child / cron / unbound chat on default
    assert "pressure" in json.loads(status_fn({}))
    idea_id = json.loads(manage_fn({"action": "add_idea", "text": "from feishu bot"}))["id"]
    assert idea_id > 0
    assert json.loads(slash_fn("status", platform="napcat", source={"chat_id": "group-1", "chat_type": "group"}))["ideas"]

    # Accessible from another non-worker bot profile too
    other_profile = home / "profiles" / "ops-bot"
    other_profile.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(other_profile))
    assert json.loads(status_fn({}))["ideas"][0]["id"] == idea_id
    assert json.loads(manage_fn({"action": "delete_idea", "idea_id": idea_id}))["deleted"]

    # Still blocked inside an admitted proactive autonomous worker session
    monkeypatch.setenv("HERMES_HOME", str(home / "profiles" / "proactive"))
    with integration.shared_store() as store:
        engine = Engine(store, control.policy(store))
        run = engine.tick(force=True)
        store.db.execute("INSERT INTO run_sessions VALUES(?,?,?)", (run.id, "auto-session", None))
    assert "error" in json.loads(manage_fn({"action": "pause"}, session_id="auto-session"))


def test_default_budget_and_force_wake(home, api, monkeypatch):
    default_policy = Policy()
    assert (default_policy.cycle_tokens, default_policy.run_tokens, default_policy.reserve_tokens) == (500000, 360000, 30000)

    # Engine.tick(force=True) bypasses refractory, probability threshold, and housekeeping preemption,
    # while still respecting pause, active run lock, and exhausted foreground budget.
    with Store(home / "force-test") as store:
        engine = Engine(store, Policy(refractory_seconds=3600), now=0)
        assert engine.tick(10, draw=1) is None
        run = engine.tick(10, housekeeping_due=True, draw=1, force=True)
        assert run is not None and run.track == "foreground" and "manual_debug" in run.reasons
        assert engine.tick(11, force=True) is None  # Respects active single-flight run
        engine.finish(run.id, {t: "satisfied" for t in run.targets}, now=12)
        # Immediately within refractory window (12 < 3610): normal tick stays idle, force wakes again.
        assert engine.tick(20, draw=1) is None
        second = engine.tick(20, draw=1, force=True)
        assert second is not None and second.track == "foreground" and "manual_debug" in second.reasons
        engine.finish(second.id, {t: "satisfied" for t in second.targets}, now=21)
        store.control("pause", now=22)
        assert engine.tick(25, force=True) is None  # Respects paused state
        store.control("resume", now=26)
        engine.policy = Policy(cycle_tokens=100, run_tokens=100, reserve_tokens=100)
        assert engine.tick(27, force=True) is None  # Respects zero foreground allowance

    # REST POST /control {"action": "wake_now"} & default tool wake_now
    assert api.post("control", json={"action": "wake_now"}).status_code == 409
    provision(home, "--yes")
    api.post("control", json={"action": "pause"})
    assert api.post("control", json={"action": "wake_now"}).status_code == 409
    api.post("control", json={"action": "resume"})

    ctx = SimpleNamespace(session_source=lambda: "cli", session_surface=lambda: "cli", fork_origin=lambda: "",
                          in_delegated_child=lambda **kw: False, turn_origin=lambda: None, current_cron_execution=lambda: None)
    tool_manage = integration.tool_handler(ctx, "proactive_manage")
    assert "error" in json.loads(tool_manage({"action": "wake_now"}))  # Gateway offline

    async def exercise_gateway_wake():
        loop = asyncio.get_running_loop()
        forced = asyncio.Event()
        calls = []

        def fake_heartbeat(ctx_, store_, stopping_, *, force=False):
            calls.append(force)
            if force:
                loop.call_soon_threadsafe(forced.set)

        monkeypatch.setattr(runner, "heartbeat", fake_heartbeat)
        tasks, callbacks = [], []
        gateway_loop.register(SimpleNamespace(
            spawn_task=lambda coro, **kw: tasks.append(loop.create_task(coro, **kw)) or tasks[-1],
            on_unload=callbacks.append,
        ))
        monkeypatch.setitem(sys.modules, gateway_loop.STARTED_GATEWAY, SimpleNamespace(loop=loop))
        try:
            sys.modules[gateway_loop.BRIDGE].start()
            # Wait briefly for gateway lock acquisition, then trigger wake_now via REST.
            for _ in range(50):
                if (await asyncio.to_thread(api.get, "state")).json()["runtime"]["gateway_loop_active"]:
                    break
                await asyncio.sleep(0.05)
            resp = await asyncio.to_thread(api.post, "control", json={"action": "wake_now"})
            assert resp.status_code == 200 and resp.json() == {"applied": "wake_now", "result": {"queued": True}}
            await asyncio.wait_for(forced.wait(), timeout=5)
            assert True in calls
            tool_resp = await asyncio.to_thread(tool_manage, {"action": "wake_now"})
            assert json.loads(tool_resp) == {"queued": True}
        finally:
            callbacks[0]()
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(exercise_gateway_wake())


def test_hermes_argv_docker_fallback_and_gateway_error_survival(home, tmp_path, monkeypatch):
    import hermes_cli.chat_launch as chat_launch
    missing = str(tmp_path / "missing" / ".hermes" / "bin" / "hermes")
    shim = tmp_path / "hermes"
    shim.write_text("#!/bin/sh\n")
    monkeypatch.setattr(chat_launch, "hermes_command", lambda args=(): [missing, *args])
    monkeypatch.setattr(setup.shutil, "which", lambda name: str(shim) if name == "hermes" else None)
    assert setup.hermes_argv(["--version"]) == [str(shim), "--version"]

    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    assert setup.hermes_argv(["-p", "proactive"])[-2:] == ["-p", "proactive"]

    provision(home, "--yes")

    async def exercise():
        loop = asyncio.get_running_loop()
        recovered = asyncio.Event()
        attempts = 0

        def flaky_heartbeat(ctx_, store_, stopping_, *, force=False):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient docker failure")
            loop.call_soon_threadsafe(recovered.set)

        monkeypatch.setattr(runner, "heartbeat", flaky_heartbeat)
        tasks, callbacks = [], []
        gateway_loop.register(SimpleNamespace(
            spawn_task=lambda coro, **kw: tasks.append(loop.create_task(coro, **kw)) or tasks[-1],
            on_unload=callbacks.append,
        ))
        try:
            sys.modules[gateway_loop.BRIDGE].start()
            directory = home / "plugin-data/proactive-agent"
            for _ in range(50):
                with Store(directory) as store:
                    if store.db.execute("SELECT 1 FROM events WHERE kind='heartbeat.error'").fetchone():
                        break
                await asyncio.sleep(0.05)
            with Store(directory) as store:
                assert gateway_loop.gateway_active(store)
                assert gateway_loop.request_wake(store)
            await asyncio.wait_for(recovered.wait(), timeout=5)
            assert attempts >= 2
        finally:
            callbacks[0]()
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(exercise())


def test_pressure_history_and_forecast(tmp_path):
    with Store(tmp_path) as store:
        engine = Engine(store, Policy(refractory_seconds=120), now=0)
        engine.chat("a", now=1)
        engine.ingest("hacker-news", [], now=2)
        assert engine.tick(3, draw=1) is None
        item = store.create_item("due", deadline=85, is_user_responsibility=True, now=0)
        engine.schedule(150, "review", item, now=1)
        engine.db.execute("UPDATE motives SET tonic=100 WHERE name='curiosity'")
        run = engine.tick(5)
        engine.finish(run.id, {"curiosity": "satisfied"}, now=6)
        points = engine.pressure_history(48, now=7)["series"]
        assert [p["at"] for p in points] == [1, 5, 6]
        assert points[1]["wake"] and points[1]["max_pressure"] == 100
        assert points[2]["members"]["curiosity"]["total"] == 0
        state = control.state(store, engine, now=7)
        assert state["schedule"] == dict(tick_seconds=60, last_tick_at=5, next_heartbeat_at=65,
            last_wake_at=5, refractory_until=125, next_timer_at=150, next_deadline_at=85,
            last_report_at=None, next_report_at=DAY, estimated_next_run_at=125, estimated_next_reason="deadline")
        store.control("pause_item", item, now=8)
        assert not control.state(store, engine, now=9)["timers"]
        store.control("pause", now=10)
        assert control.state(store, engine, now=10)["schedule"]["estimated_next_run_at"] is None
        with store.transaction():
            for at in range(2001):
                engine.record_pressure(8 * DAY + at, force=True)
        minimum, total = engine.db.execute("SELECT min(at),count(*) FROM pressure_history").fetchone()
        assert (minimum, total) == (8 * DAY + 1, 2000)


@pytest.fixture
def api(home):
    path = Path(setup.__file__).parent / "dashboard/plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_proactive_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router, prefix="/api/plugins/proactive-agent")
    with TestClient(app, base_url="http://testserver/api/plugins/proactive-agent/") as client:
        yield client


def test_dashboard_setup_inherits_and_resyncs(api, home):
    initial = api.get("state").json()["setup"]
    assert initial == {"initialized": False, "worker_profile": "proactive",
                       "default_model": "test", "default_provider": "custom",
                       "worker_model": None, "worker_provider": None}
    worker = home / "profiles/proactive"
    assert not worker.exists()
    assert api.post("setup", json={}).json() == {
        "initialized": True, "worker_profile": "proactive", "dry_run": True,
        "gateway_started": False, "needs_gateway_restart": True}
    state = api.get("state").json()
    assert state["setup"] == {**initial, "initialized": True, "worker_model": "test",
                              "worker_provider": "custom"}
    assert state["delivery"]["delivery_target"] == "telegram:123:42"
    assert state["delivery"]["dry_run"] and state["policy"]["timezone"] == "UTC"
    assert (worker / ".env").stat().st_mode & 0o777 == 0o600
    assert (home / "hooks/proactive-agent-autostart/handler.py").is_file()

    custom = {"inherit_default_model": False, "model": "worker-only", "provider": "other",
              "delivery": {"dry_run": False},
              "policy": {"timezone": "Asia/Shanghai", "max_messages": 2}, "sources": {"hacker-news": False}}
    assert api.post("setup", json=custom).json()["dry_run"] is False
    state = api.get("state").json()
    assert state["setup"] == {**initial, "initialized": True, "worker_model": "worker-only",
                              "worker_provider": "other"}
    assert safe_load((worker / "config.yaml").read_text())["model"] == {"default": "worker-only", "provider": "other"}
    assert state["policy"]["timezone"] == "Asia/Shanghai" and state["policy"]["max_messages"] == 2
    assert not state["sources"]["hacker-news"]["enabled"]

    (home / "config.yaml").write_text("model: refreshed\nprovider: legacy\n")
    (home / ".env").write_text("TEST_KEY=refreshed-fixture\n")
    with integration.user_store(None) as store, gateway_loop.scheduler_lock(store.data_dir, "gateway"):
        result = api.post("setup", json={}).json()
        assert result["gateway_started"] and not result["needs_gateway_restart"] and not result["dry_run"]
    assert list((home / "profiles").iterdir()) == [worker]
    assert (worker / ".env").read_bytes() == (home / ".env").read_bytes()
    assert (worker / ".env").stat().st_mode & 0o777 == 0o600
    state = api.get("state").json()
    assert state["setup"]["worker_model"] == state["setup"]["default_model"] == "refreshed"
    assert state["setup"]["worker_provider"] == state["setup"]["default_provider"] == "legacy"
    assert state["policy"]["max_messages"] == 2


def test_dashboard_setup_explicitly_unbound_without_env(api, home):
    (home / ".env").unlink()
    (home / "config.yaml").write_text(
        "model: {default: {provider: custom, model: preview}, api_key: fixture-only}\n")
    result = api.post("setup", json={"inherit_default_model": True, "model": None, "provider": None,
                                     "delivery": {"delivery_target": None}}).json()
    assert result["initialized"]
    state = api.get("state").json()
    assert state["delivery"]["delivery_target"] is None
    assert state["setup"]["default_model"] == state["setup"]["worker_model"] == "preview"
    assert state["setup"]["default_provider"] == state["setup"]["worker_provider"] == "custom"
    assert "fixture-only" not in json.dumps(state)
    worker_env = home / "profiles/proactive/.env"
    assert worker_env.read_bytes() == b"" and worker_env.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("invalid", [
    {"worker_profile": "another"}, {"inherit_default_model": "false"}, {"inherit_default_model": False},
    {"inherit_default_model": False, "model": "  "}, {"inherit_default_model": True, "model": "other"},
    {"sync": {"sync_default_memory": "false"}}, {"sync": {"extra": True}}, {"sync": None},
    {"policy": {"cycle_tokens": "50000"}}, {"policy": {"quiet_end": None}}, {"policy": {"quiet_start": 24}},
    {"delivery": {"dry_run": 0}}, {"delivery": {"delivery_target": None, "dry_run": False}},
    {"sources": {"hermes-releases": 1}}, {"sources": {"unknown": True}},
])
def test_dashboard_setup_rejects_invalid_input(api, home, invalid):
    response = api.post("setup", json=invalid)
    assert response.status_code in (400, 422) and isinstance(response.json()["detail"], str)
    assert not api.get("state").json()["setup"]["initialized"]
    assert not (home / "profiles").exists()


def test_dashboard_setup_starts_live_gateway_once(api, monkeypatch):
    async def exercise():
        loop = asyncio.get_running_loop()
        called = asyncio.Event()
        tasks, unload = [], []

        def spawn(coro, **kwargs):
            assert asyncio.get_running_loop() is loop
            task = loop.create_task(coro, **kwargs)
            tasks.append(task)
            return task

        def heartbeat(ctx, store, stopping):
            assert store.get("initialized")
            loop.call_soon_threadsafe(called.set)

        monkeypatch.setattr(runner, "heartbeat", heartbeat)
        gateway_loop.register(SimpleNamespace(spawn_task=spawn, on_unload=unload.append))
        monkeypatch.setitem(sys.modules, gateway_loop.STARTED_GATEWAY, SimpleNamespace(loop=loop))
        try:
            for _ in range(2):
                response = await asyncio.to_thread(api.post, "setup", json={})
                assert response.json() == {"initialized": True, "worker_profile": "proactive",
                                           "dry_run": True, "gateway_started": True, "needs_gateway_restart": False}
                await asyncio.wait_for(called.wait(), timeout=5)
            assert len(tasks) == 1 and api.get("state").json()["runtime"]["gateway_loop_active"]
        finally:
            unload[0]()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert not api.get("state").json()["runtime"]["gateway_loop_active"]

    asyncio.run(exercise())


def test_dashboard_endpoints_are_shared_and_atomic(api, home, monkeypatch):
    assert not api.get("state").json()["setup"]["initialized"]
    assert api.post("control", json={"action": "tick"}).status_code == 409
    provision(home, "--yes", "--no-hacker-news", "--no-hermes-releases")
    result = api.put("config", json={"policy": {"max_messages": 4},
                                    "sources": {"hermes-releases": True}, "tick_seconds": 9,
                                    "delivery": {"dry_run": False}}).json()
    assert result == {"ok": True}
    assert api.put("config", json={"tick_seconds": 2, "sources": {"unknown": True}}).status_code == 400
    state = api.get("state").json()
    assert state["schedule"]["tick_seconds"] == 9 and state["policy"]["max_messages"] == 4
    assert state["delivery"]["available_targets"] == ["telegram:123:42"]
    assert not state["delivery"]["dry_run"]
    assert isinstance(api.put("config", json={"extra": True}).json()["detail"], str)
    assert api.put("config", json={"policy": {"timezone": "Unknown/City"}}).status_code == 400
    assert api.put("config", json={"delivery": {"delivery_target": "telegram:999"}}).status_code == 400
    assert api.get("items/77/note").status_code == 404
    first = api.post("ideas", json={"text": "Test", "tags": ["topic"]}).json()["id"]
    url = f"ideas/{first}"
    assert api.patch(url, json={}).status_code == 400
    assert api.patch(url, json={"tags": []}).json()["idea"]["tags"] == []
    assert api.patch(url, json={"text": "New"}).json()["id"] == first
    item = api.post(url + "/promote", json={}).json()["item_id"]
    assert api.patch(url, json={"text": "Missing"}).status_code == 404
    other = api.post("ideas", json={"text": "Delete"}).json()["id"]
    assert api.delete(f"ideas/{other}").json() == {"deleted": True, "id": other}
    assert api.post(f"items/{item}/action", json={"action": "cancel"}).json()["applied"] == "cancel"
    item = api.post("items", json={"title": "Assigned", "deadline": 2, "tags": ["x"]}).json()["id"]
    assert api.get(f"items/{item}/note").json()["note"].startswith("# Assigned")
    for action in ("pause_item", "resume_item", "complete"):
        assert api.post(f"items/{item}/action", json={"action": action}).json() == {"applied": action}
    assert api.post(f"items/{item}/action", json={"action": "complete"}).status_code == 400
    for action in ("pause", "stop", "resume"):
        assert api.post("control", json={"action": action}).json()["applied"] == action
    with integration.user_store(None) as store, gateway_loop.scheduler_lock(store.data_dir, "gateway"):
        assert api.post("control", json={"action": "tick"}).json()["result"] == {"queued": True}
        assert (store.data_dir / "tick.request").is_file()
        Engine(store).chat("news")
    assert len(api.get("pressure-history?hours=48").json()["series"]) == 1
    assert isinstance(api.get("pressure-history?hours=0").json()["detail"], str)
    monkeypatch.setenv("HERMES_HOME", str(home / "profiles/unrelated"))
    assert api.get("state").status_code == 403


def test_gateway_bridge_restart_and_unload(home, monkeypatch):
    provision(home, "--yes")
    directory = home / "plugin-data/proactive-agent"
    # Simulate a killed container with an abandoned scheduler inode and an unfinished run.
    command = ["import fcntl,os,sys", "f=open(sys.argv[1],'w')", "fcntl.flock(f,fcntl.LOCK_EX)",
               "f.write('gateway')", "f.flush()", "os._exit(0)"]
    subprocess.run([sys.executable, "-c", ";".join(command), str(directory / "scheduler.lock")], check=True)
    with Store(directory) as store:
        engine = Engine(store)
        engine.db.execute("UPDATE motives SET tonic=100,phasic=10 WHERE name='care'")
        abandoned = engine.tick()
        assert not gateway_loop.gateway_active(store)

    async def exercise():
        loop = asyncio.get_running_loop()
        called = asyncio.Event()
        release = threading.Event()
        def heartbeat(ctx, store, stopping):
            assert not Engine(store).snapshot()["running"]
            loop.call_soon_threadsafe(called.set)
            release.wait(timeout=5)

        monkeypatch.setattr(runner, "heartbeat", heartbeat)
        tasks, callbacks = [], []
        def spawn(coro, **kw):
            task = loop.create_task(coro, **kw)
            tasks.append(task)
            return task
        ctx = SimpleNamespace(spawn_task=spawn, on_unload=callbacks.append)
        gateway_loop.register(ctx)
        path = home / "hooks/proactive-agent-autostart/handler.py"
        spec = importlib.util.spec_from_file_location("proactive_lifecycle_test", path)
        hook = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, hook)
        spec.loader.exec_module(hook)
        try:
            await hook.handle("gateway:startup", {})
            await hook.handle("gateway:startup", {})
            await asyncio.wait_for(called.wait(), 5)
            assert len(tasks) == 1
            with Store(directory) as store:
                assert gateway_loop.gateway_active(store)
                with gateway_loop.scheduler_lock(directory, "cli") as acquired:
                    assert not acquired
            callbacks[0]()
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await hook.handle("gateway:startup", {})
            assert len(tasks) == 1
        finally:
            release.set()
            sys.modules.pop("proactive_agent_started_gateway", None)
        with Store(directory) as store:
            assert not gateway_loop.gateway_active(store)
            assert store.db.execute("SELECT ended FROM runs WHERE id=?", (abandoned.id,)).fetchone()[0]
    asyncio.run(exercise())


def test_dashboard_reads_during_worker_write(api, home):
    with Store(home / "plugin-data" / setup.PLUGIN) as writer:
        Engine(writer, now=0)
        item = writer.create_item("test note", now=0)
        with writer.transaction():
            writer.set("paused", True)
            writer.append_note(item, "uncommitted", now=0)
            assert api.get("state").raise_for_status().json()["runtime"]["paused"] is False
            assert api.get("pressure-history").raise_for_status().json()["series"] == []
            note = api.get(f"items/{item}/note").raise_for_status().json()["note"]
            assert "test note" in note and "uncommitted" not in note
        assert api.get("state").json()["runtime"]["paused"] is True


def test_foreground_motive_guidance():
    for name, cues in {"curiosity": ("RSS", "verify"), "reflection": ("note(id)", "ideas()", "assumptions"),
                       "anticipation": ("sync_inbox", "profile memory", "read-only"),
                       "care": ("daily-life", "local_time", "synced topics", "memories", "check-in", "Report it")}.items():
        guidance = tracks.FOREGROUND.split(f"For a{'n' if name == 'anticipation' else ''} {name} target", 1)[1]
        assert all(cue in guidance.split("For a", 1)[0] for cue in cues)


@pytest.mark.parametrize("database", ["memory_store.db", "custom.db"])
def test_memory_snapshot_and_exchange_ports(api, home, database):
    import sqlite3
    from contextlib import closing

    worker = home / "profiles/proactive"
    worker.mkdir(parents=True)
    (worker / "state.db").write_bytes(b"existing sessions")
    (home / "plugins/holographic").mkdir(parents=True)
    (home / "config.yaml").write_text(
        "memory: {provider: holographic, memory_enabled: true, user_profile_enabled: true, memory_char_limit: 10000}\n"
        + ("plugins: {hermes-memory-store: {db_path: custom.db}}\n" if database == "custom.db" else ""))
    files = ["USER.md", "MEMORY.md", "nested/layered.md"]
    for name in files:
        path = home / "memories" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    with closing(sqlite3.connect(home / database)) as live:
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE facts(fact_id INTEGER, content, category, tags, trust_score, created_at, updated_at)")
        live.execute("INSERT INTO facts VALUES(1,'first','topic','[]',1,'2001-01-01','2001-01-01')")
        live.commit()
        assert api.post("setup", json={}).is_success
        assert api.get("memory").json()["fact_store"]["fact_count"] == 1
        config = safe_load((worker / "config.yaml").read_text())
        assert config["memory"]["provider"] == "holographic" and config["memory"]["nudge_interval"] == 0
        assert "holographic" in config["plugins"]["enabled"]
        assert (worker / "plugins/holographic").resolve() == home / "plugins/holographic"
        if database == "custom.db":
            assert Path(config["plugins"]["hermes-memory-store"]["db_path"]) == worker / "memory_store.db"
        for name in files:
            path = worker / "memories" / name
            assert path.read_text() == name and path.stat().st_mode & 0o777 == 0o600
        live.execute("INSERT INTO facts VALUES(2,'second','topic','[]',1,'2002-01-01','2002-01-01')")
        live.commit()
        assert api.post("setup", json={}).is_success
        assert api.get("memory").json()["fact_store"]["fact_count"] == 1
        inherited = api.post("inherit-memory").json()
        assert inherited["facts_copied"] == 2 and sorted(inherited["copied_files"]) == sorted(files)
    assert (worker / "state.db").read_bytes() == b"existing sessions"
    assert (worker / "memory_store.db").stat().st_mode & 0o777 == 0o600
    rows = api.get("memory", params={"name":"facts", "query":"TOPIC", "since":"2001-01-01T00:00:00Z"}).json()
    assert [r["fact_id"] for r in rows] == [2]
    for name in ("USER.md", "MEMORY.md", "interests.md", "knowledge.md"):
        assert api.put("memory/"+name, json={"content":"a"}).is_success
        assert api.put("memory/"+name, json={"content":"b", "mode":"append"}).is_success
        assert api.get("memory", params={"name":name}).json()["content"] == "ab"
    assert api.put("memory/sync_inbox.json", json={"content":"[]"}).status_code == 400
    with integration.user_store(None) as store:
        with pytest.raises(ValueError):
            control.manage(store, Engine(store), "memory_write", name="../USER.md", content="escape")
        item = store.create_item("closed exploration")
        store.append_note(item, "exported note")
        store.close_exploration(item, "abandoned")
    exported = api.get("export", params={"ack":"true"}).json()
    assert "exported note" in exported["items"][0]["note"] and exported["items"][0]["goal"] == "abandoned"
    assert len(exported["facts"]) == 2 and exported["memories"]["USER.md"]["content"] == "ab"
    again = api.get("export").json()
    assert again["since"] == exported["cursor"] and not again["items"] and not again["facts"]


def test_sync_inbox_housekeeping_lifecycle(api, home, monkeypatch):
    import time
    from proactive_agent import memory_sync
    now = time.time()
    provision(home, "--yes")
    with integration.user_store(None) as store:
        engine = Engine(store)
        store.set("last_housekeeping", now)
        store.db.execute("UPDATE motives SET tonic=10,phasic=5,backoff=.5,waiting=1 WHERE name='care'")
        previous = store.get("pressure_at")
        entry = api.post("sync-inbox", json=dict(summary="prefers optics", ideas=["test lenses"],
                         memory_notes=["lens review"], last_user_active_at=now)).json()
        assert entry["status"] == "pending" and store.get("last_chat") == now
        elapsed = store.get("pressure_at") - previous
        expected_phasic = 5 * 2 ** (-elapsed / HALF_LIFE) + 6 * .5
        care = store.db.execute("SELECT tonic,phasic,backoff,waiting FROM motives WHERE name='care'").fetchone()
        assert tuple(care) == pytest.approx((10, expected_phasic, .5, 0))
        for motive, pulse in (("anticipation",12), ("reflection",8)):
            assert store.db.execute("SELECT phasic FROM motives WHERE name=?", (motive,)).fetchone()[0] == pulse
        assert engine.tick(now+899, draw=1) is None
        run = engine.tick(now+900, draw=1)
        assert run.reasons == ["inbox"]
        def review(ctx, engine, run, context):
            assert context["sync_inbox"][0]["summary"] == "prefers optics"
            return dict(interests=[dict(category="stable", summary="Optics", quote="prefers optics", replaces="")],
                        knowledge="Optics digest", compact="", discard_ideas=[], new_ideas=["test lenses"]*2,
                        memory_append="Reviewed notes", language="en")
        monkeypatch.setattr(tracks, "_review", review)
        tracks.run_track(None, store, engine, run, None)
        assert memory_sync.inbox(store)[0]["consumed_at"] and memory_sync.summary(store)["pending_count"] == 0
        assert "consumed" in (store.data_dir / "sync_inbox.md").read_text()
        assert "prefers optics" in tracks.read_digest(store,"interests")
        assert "Optics digest" in tracks.read_digest(store,"knowledge")
        assert "Reviewed notes" in (home/"profiles/proactive/memories/MEMORY.md").read_text()
        assert [r["text"] for r in store.ideas()] == ["test lenses"]


def test_external_sync_cli_and_retention(home, capsys):
    from proactive_agent import memory_sync
    parser = argparse.ArgumentParser()
    integration.setup_cli(parser)
    def cli(*args):
        integration.cli(None, parser.parse_args(args))
        return json.loads(capsys.readouterr().out)
    provision(home, "--yes")
    assert cli("memory-read", "--name", "facts") == []
    assert not (home / "profiles/proactive/memory_store.db").exists()
    cli("memory-write", "--name", "knowledge.md", "--content", "reviewed")
    assert cli("memory-read", "--name", "knowledge.md")["content"] == "reviewed"
    assert cli("inherit-memory")["facts_copied"] == 0
    entry = cli("push-sync", "--summary", "sync", "--topic", "a", "--idea", "b", "--memory-note", "c",
                "--last-user-active-at", "2001-01-01T00:00:00Z")
    assert entry["topics"] == ["a"] and entry["ideas"] == ["b"] and entry["memory_notes"] == ["c"]
    assert cli("export-since", "--ack")["sync_inbox"]["pending_count"] == 1
    with integration.user_store(None) as store:
        rows = [entry] + [dict(entry, id=str(i), status="consumed", consumed_at=1) for i in range(60)]
        memory_sync.save_inbox(store, rows)
        kept = memory_sync.inbox(store)
        assert kept == [entry] + rows[-50:]
        assert "sync" in (store.data_dir / "sync_inbox.md").read_text()



def test_completed_exploration_notes_are_listed_and_readable(api, home):
    provision(home, "--yes")
    with integration.user_store(None) as store:
        item = store.create_item("Completed research")
        store.append_note(item, "- [finding] Saved source evidence")
        store.close_exploration(item, "done")
        board = api.get("state").raise_for_status().json()
        assert item not in {row["id"] for row in board["active"] + board["waiting"]}
        assert [(row["id"], row["goal"]) for row in board["closed"]] == [(item, "done")]
        assert "[finding] Saved source evidence" in api.get(f"items/{item}/note").json()["note"]


def test_custom_rss_ports_only_for_default_and_dashboard_never_worker(api, home):
    provision(home, "--yes")
    res = api.post("sources", json={"name": "py-blog", "url": "https://blog.python.org/feeds/posts/default",
                                    "broad": False, "high": True, "exclude_keywords": ["rc", "beta"]})
    assert res.status_code == 200 and res.json()["name"] == "py-blog"
    assert api.post("sources", json={"name": "ssrf", "url": "http://127.0.0.1/feed"}).status_code == 400
    patched = api.patch("sources/py-blog", json={"exclude_keywords": ["canary"], "enabled": False})
    assert patched.status_code == 200 and not patched.json()["enabled"] and patched.json()["exclude_keywords"] == ["canary"]
    assert api.patch("sources/py-blog", json={}).status_code == 400
    assert api.delete("sources/hermes-releases").json() == {"deleted": True, "name": "hermes-releases"}
    assert api.delete("sources/hermes-releases").status_code == 404

    # Default LLM tool proactive_manage exposes add_source / update_source / delete_source
    ctx = SimpleNamespace(session_source=lambda: "cli", session_surface=lambda: "cli", fork_origin=lambda: "",
                          in_delegated_child=lambda **kw: False, turn_origin=lambda: None, current_cron_execution=lambda: None)
    manage = integration.tool_handler(ctx, "proactive_manage")
    added = json.loads(manage({"action": "add_source", "name": "hn-extra", "url": "https://example.com/rss.xml"}))
    assert added["name"] == "hn-extra"
    deleted = json.loads(manage({"action": "delete_source", "name": "hn-extra"}))
    assert deleted == {"deleted": True, "name": "hn-extra"}

    # Worker tool proactive_work MUST NOT expose or permit RSS URL editing
    enum_actions = tracks.WORK_SCHEMA["parameters"]["properties"]["action"]["enum"]
    for verb in ("add_source", "update_source", "delete_source"):
        assert verb not in enum_actions
