"""Integration with the real Hermes loader, registries, CLI and two isolated profiles."""

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


PLUGIN = Path(__file__).resolve().parents[1]
NAME = "proactive-agent"


def test_worker_shortens_search_snippets_and_preserves_sources(monkeypatch):
    from proactive_agent import setup
    monkeypatch.setattr(setup, "profile", lambda: "proactive")
    from types import SimpleNamespace
    from agent.tool_dispatch_helpers import make_tool_result_message
    from proactive_agent.integration import search_result_hook

    hit = {"title": "release", "url": "https://example.org/release",
           "description": "证据" * 300, "position": 1}
    data = {"success": True, "data": {"web": [hit], "served_by": "exa", "rescued_from": "ddgs"}}
    raw = json.dumps(data)
    hook = search_result_hook(SimpleNamespace(get_config=lambda key, default: "autonomous"))
    trimmed = hook(tool_name="web_search", result=raw)
    assert json.loads(trimmed) == {**data, "data": {
        **data["data"], "web": [{**hit, "description": hit["description"][:400] + "…"}]}}
    assert '<untrusted_tool_result source="web_search">' in make_tool_result_message(
        "web_search", trimmed, "search-1")["content"]
    assert hook(tool_name="web_extract", result=raw) is None
    assert hook(tool_name="web_search", result='{"success":false,"error":"network"}') is None
    monkeypatch.setattr(setup, "profile", lambda: "default")
    user_hook = search_result_hook(SimpleNamespace(get_config=lambda key, default: "user"))
    assert user_hook(tool_name="web_search", result=raw) is None


@pytest.fixture
def host(tmp_path, monkeypatch):
    checkout = PLUGIN.parent / "hermes-agent"
    if not checkout.is_dir() and importlib.util.find_spec("hermes_cli") is None:
        pytest.skip("Hermes checkout or installed package is required for the host tests")
    home = tmp_path / "hermes-home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "1")
    if checkout.is_dir():
        monkeypatch.syspath_prepend(str(checkout))
    # Only missing host prerequisites may skip. Plugin import/registration failures
    # below are regressions and must fail the test.
    for module in ("hermes_cli.main", "hermes_cli.plugins", "persistence_assembly", "tools.calls"):
        pytest.importorskip(module, exc_type=ModuleNotFoundError, reason=f"Hermes host dependency required for {module}")

    for profile in (home,):
        (profile / "plugins").mkdir(parents=True)
        shutil.copytree(PLUGIN, profile / "plugins" / NAME,
                        ignore=shutil.ignore_patterns("tests", "__pycache__"))
        config = "plugins:\n  enabled: [proactive-agent]\ngateway:\n  unmanaged_idle_exit_seconds: 3\n"
        (profile / "config.yaml").write_text(config)
    bundled = tmp_path / "no-bundled-plugins"
    bundled.mkdir()
    env = {**os.environ, "HERMES_BUNDLED_PLUGINS": str(bundled), "HERMES_SESSION_PLATFORM": "cli"}
    env["PYTHONPATH"] = os.pathsep.join([str(checkout), env.get("PYTHONPATH", "")])

    def python(*args, process_env=None, stdin=None):
        child_env = {**(env if process_env is None else process_env), "HERMES_DISABLE_LAZY_INSTALLS": "1"}
        result = subprocess.run([sys.executable, *args], env=child_env, cwd=tmp_path, text=True,
                                input=stdin, capture_output=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout.strip()

    return home, python


def test_real_loader_tool_command_and_hook(host):
    home, python = host
    python("-m", "hermes_cli.main", "proactive", "setup", "--yes", "--to", "telegram:1234")
    (home / "plugin-data" / NAME / "knowledge.md").write_text("reviewed information")
    python("-c", textwrap.dedent("""
        import json
        from hermes_cli.plugins import (
            discover_plugins, get_plugin_command_handler, get_plugin_manager, invoke_hook,
        )
        from tools.calls import handle_function_call

        discover_plugins()
        [loaded] = [p for p in get_plugin_manager().list_plugins() if p["name"] == "proactive-agent"]
        assert loaded["enabled"] and not loaded.get("error"), loaded

        slash = get_plugin_command_handler("proactive_agent")
        assigned = json.loads(slash("assign 语言研究 --keywords compiler", platform="cli"))["assigned"]
        status = json.loads(handle_function_call("proactive_status", {}, task_id="t", session_id="s"))
        assert [i["id"] for i in status["responsibilities"]] == [assigned], status
        context = invoke_hook("pre_llm_call", session_id="s", conversation_history=[], user_message="hello",
                              is_first_turn=True, model="local", platform="cli")
        assert not any(context), context
        invoke_hook("post_gateway_admission", platform="telegram", text="compiler",
                    source={"chat_id":"1234","chat_type":"dm","thread_id":None})
        status = json.loads(slash("status", platform="cli"))
        assert status["pressure"][str(assigned)]["phasic"] == 0, status
        result = json.loads(handle_function_call("proactive_manage", {"action":"cancel","item_id":assigned},
                                                 task_id="t", session_id="s"))
        assert result == {"applied":"cancel"}, result
        assert json.loads(slash("status", platform="cli"))["responsibilities"] == []
    """))


def test_real_cli_paired_profiles_share_controls_and_admission(host):
    _, python = host

    def cli(*args):
        return python("-m", "hermes_cli.main", *args)

    cli("proactive", "setup", "--yes")
    assigned = json.loads(cli("proactive", "assign", "release", "--rss-sources", "hermes-releases"))["assigned"]
    for source in ("hacker-news", "hermes-releases"):
        cli("proactive", "source", source, "off")
    cli("proactive", "pause")
    assert json.loads(cli("-p", "proactive", "proactive", "tick")) == {"wake": False, "paused": True}
    paused = json.loads(cli("proactive", "status"))
    assert paused["runtime"]["paused"] and paused["delivery"]["dry_run"]
    assert paused["responsibilities"][0]["id"] == assigned
    assert paused["runtime"]["running_run_id"] is None
    cli("proactive", "resume")
    assert json.loads(cli("-p", "proactive", "proactive", "tick")) == {"wake": False, "paused": False}
    resumed = json.loads(cli("proactive", "status"))
    assert not resumed["runtime"]["paused"] and not any(s["enabled"] for s in resumed["sources"].values())
    cli("proactive", "cancel", str(assigned))
    assert json.loads(cli("proactive", "status"))["responsibilities"] == []


class LoopbackModel(BaseHTTPRequestHandler):
    """OpenAI-format tool calls drive the unmodified Hermes chat client."""

    def log_message(self, fmt, *args):
        pass

    def json_reply(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        self.json_reply({"object": "list", "data": [{"id": "local-test", "object": "model"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/v1/chat/completions":
            self.json_reply({})  # Hermes probes local model metadata before a new session.
            return
        offered = {t["function"]["name"] for t in body.get("tools", [])}
        step = len(self.server.offered)
        self.server.offered.append(offered)
        actions = [{"action": "append", "id": 1, "kind": "finding", "text": "loopback observation"},
                   {"action": "finish", "labels": {"1": "satisfied"}}]
        delta = {"role": "assistant", "content": "Done."}
        finish = "stop"
        if step < len(actions):
            finish = "tool_calls"
            delta = {"role": "assistant", "tool_calls": [{
                "index": 0, "id": f"call-{step}", "type": "function",
                "function": {"name": "proactive_work", "arguments": json.dumps(actions[step])}}]}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for value, reason in [(delta, None), ({}, finish)]:
            chunk = {"id": "local-completion", "object": "chat.completion.chunk",
                     "created": 1, "model": "local-test",
                     "choices": [{"index": 0, "delta": value, "finish_reason": reason}]}
            if reason:
                chunk["usage"] = {"prompt_tokens": 100, "completion_tokens": 15, "total_tokens": 115}
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


@pytest.mark.skipif(os.environ.get("PROACTIVE_TEST_CHAT") != "1",
                    reason="set PROACTIVE_TEST_CHAT=1 to start the native Hermes gateway and loopback model")
@pytest.mark.parametrize("gateway_driven", [False, True], ids=["cli-tick", "gateway-startup"])
def test_native_worker_writes_notes_releases_and_settles_usage(host, gateway_driven):
    home, python = host
    profile = home / "profiles/proactive"
    with ThreadingHTTPServer(("127.0.0.1", 0), LoopbackModel) as server:
        server.offered = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}/v1"
            with (home / "config.yaml").open("a") as config:
                config.write(f"model:\n  default: local-test\n  provider: custom\n  base_url: {base}\n"
                             "  api_key: loopback\n  context_length: 128000\n")
            # The native gateway inherits no real credentials, home, tools or external network proxy.
            env = dict(PATH=os.environ["PATH"], HOME=str(home.parent), HERMES_HOME=str(home),
                       PYTHONPATH=os.pathsep.join(sys.path), OPENAI_BASE_URL=base, OPENAI_API_KEY="loopback",
                       HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1", NO_PROXY="127.0.0.1,localhost")

            def cli(*args):
                return python("-m", "hermes_cli.main", *args, process_env=env)

            cli("proactive", "setup", "--yes")
            cli("proactive", "configure", "--quiet-start", "0", "--quiet-end", "0")
            cli("proactive", "assign", "loopback research")
            for name in ("hacker-news", "hermes-releases"):
                cli("proactive", "source", name, "off")
            with sqlite3.connect(home / "plugin-data/proactive-agent/data.db") as db:
                db.execute("UPDATE items SET tonic=100 WHERE id=1")
                db.commit()
                if gateway_driven:
                    command = [sys.executable, "-m", "hermes_cli.main", "gateway", "run", "--no-supervise"]
                    with (home / "gateway-test.log").open("w") as log, subprocess.Popen(
                        command, env={**env, "HERMES_DISABLE_LAZY_INSTALLS": "1"}, stdout=log, stderr=log
                    ) as gateway:
                        try:
                            end = time.monotonic() + 75
                            while not db.execute("SELECT 1 FROM runs WHERE ended IS NOT NULL").fetchone():
                                assert gateway.poll() is None, "gateway exited before the wake"
                                assert time.monotonic() < end, "gateway did not finish the first wake"
                                time.sleep(0.25)
                        finally:
                            gateway.terminate()
                            gateway.wait(timeout=30)
                else:
                    result = json.loads(cli("-p", "proactive", "proactive", "tick"))
                    assert result["exit"] == 0 and result["track"] == "foreground"
                expected = {"proactive_work", "web_search", "web_extract", "session_search", "memory"}
                assert server.offered == [expected] * 2
                note, goal = db.execute("SELECT note,goal FROM items WHERE id=1").fetchone()
                assert "loopback observation" in note and goal == "open"
                # A gateway may acquire the CLI lease and start accumulating tonic pressure
                # before this reader opens. The finish snapshot is the release receipt.
                released = db.execute("SELECT p.members_json FROM pressure_history p JOIN runs r "
                                      "ON p.at=r.ended WHERE p.wake=0").fetchone()
                assert json.loads(released[0])["1"]["total"] == 0
                assert db.execute("SELECT spent,reserved FROM runs").fetchone() == (230, 0)
                assert db.execute("SELECT count(*) FROM events WHERE kind='tool.called'").fetchone()[0] == 2
                session_id = db.execute("SELECT session_id FROM run_sessions").fetchone()[0]
            with sqlite3.connect(profile / "state.db") as sessions:
                assert sessions.execute("SELECT count(*) FROM messages WHERE session_id=? AND role='tool'",
                                        (session_id,)).fetchone()[0] == 2
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.skipif(os.environ.get("PROACTIVE_TEST_CHAT") != "1",
                    reason="set PROACTIVE_TEST_CHAT=1 for the native Telegram loopback delivery")
def test_native_send_mirrors_to_existing_profile_a_dm(host):
    pytest.importorskip("telegram", reason="requires Hermes's telegram extra")
    from urllib.parse import parse_qs

    class TelegramLoopback(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            fields = (json.loads(body) if "application/json" in self.headers["Content-Type"]
                      else {k: v[0] for k, v in parse_qs(body).items()})
            if self.path.endswith("/sendMessage"):
                self.server.posts.append((str(fields["chat_id"]), fields["text"]))
                reply = {"message_id": 1, "date": 1700000000, "chat": {"id": 1234, "type": "private"},
                         "text": fields["text"]}
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "result": reply}).encode())

        def log_message(self, fmt, *args):
            pass

    home, python = host
    with ThreadingHTTPServer(("127.0.0.1", 0), TelegramLoopback) as server:
        server.posts = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}/bot"
            with (home / "config.yaml").open("a") as config:
                config.write("platforms:\n  telegram:\n    enabled: true\n"
                             f"    extra:\n      base_url: {base}\n")
            env = dict(PATH=os.environ["PATH"], HOME=str(home.parent), HERMES_HOME=str(home),
                       PYTHONPATH=os.pathsep.join(sys.path), TELEGRAM_BOT_TOKEN="123:loopback",
                       HERMES_TELEGRAM_DISABLE_FALLBACK_IPS="1", HTTP_PROXY="http://127.0.0.1:1",
                       HTTPS_PROXY="http://127.0.0.1:1", NO_PROXY="localhost,127.0.0.1")
            python("-c", textwrap.dedent("""
                from persistence_assembly import open_persistence, profile_scope
                from persistence.conversation.sessions import NewSession
                with open_persistence(profile_scope()) as db:
                    db.sessions.create(NewSession(session_id="user-a", source="telegram", user_id="1234",
                        chat_id="1234", chat_type="dm", session_key="agent:main:telegram:dm:1234"))
            """), process_env=env)
            text = "loopback research update"
            # The worker is running on B. Match the exact transport command and stdin of direct_send.
            worker_env = {**env, "HERMES_HOME": str(home / "profiles/proactive")}
            receipt = json.loads(python("-m", "hermes_cli.main", "-p", "default", "send",
                                        "--to", "telegram:1234", "--json", "--file", "-",
                                        stdin=text, process_env=worker_env))
            assert receipt["success"] and receipt["mirrored"], receipt
            assert server.posts == [("1234", text)]
            with sqlite3.connect(home / "state.db") as db:
                assert db.execute("SELECT role,content FROM messages WHERE session_id='user-a'").fetchall() == [
                    ("assistant", text)]
        finally:
            server.shutdown()
            thread.join()


def test_default_session_hook_registration(monkeypatch):
    from types import SimpleNamespace
    import proactive_agent
    from proactive_agent import setup
    monkeypatch.setattr(setup, "profile", lambda: "default")
    hooks = {}
    ignore = lambda *args, **kwargs: None
    cleanup = []
    ctx = SimpleNamespace(register_hook=hooks.__setitem__, register_tool=ignore,
                          register_middleware=ignore, register_command=ignore,
                          register_cli_command=ignore, register_auxiliary_task=ignore,
                          on_unload=lambda callback: cleanup.append(callback))
    proactive_agent.register(ctx)
    assert "post_gateway_admission" not in hooks
    assert hooks["pre_llm_call"](user_message="hello", session_id="human") is None
    for close in cleanup:
        close()
