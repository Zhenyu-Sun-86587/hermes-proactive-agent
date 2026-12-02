"""The public native-call interfaces using a controllable provider boundary."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from proactive_agent.engine import Engine, Policy
from proactive_agent.store import Store


@pytest.fixture
def callbacks(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2] / "hermes-agent"
    if root.is_dir():
        monkeypatch.syspath_prepend(str(root))
    pytest.importorskip("gateway.session_context", exc_type=ModuleNotFoundError)
    from proactive_agent import hooks, integration

    handles = {}
    ctx = SimpleNamespace(
        get_config=lambda key, default=None: "autonomous", session_source=lambda: "tool",
        register_hook=handles.__setitem__, register_middleware=handles.__setitem__,
    )
    monkeypatch.setattr(integration, "worker_store", lambda _: Store(tmp_path))
    hooks.register(ctx)
    with Store(tmp_path) as store:
        engine = Engine(store, Policy())
        store.db.execute("UPDATE motives SET tonic=100 WHERE name='care'")
        run = engine.tick()
        bind = handles["pre_llm_call"]
        args = dict(user_message="PROACTIVE_RUN " + run.id + "\nwork", session_id="worker-session",
                    task_id="worker-task", platform="tool", is_first_turn=True)
        assert bind(**args) is None
        assert bind(**{**args, "session_id": "unrelated-session"})["action"] == "block"
        yield handles, engine, run


def test_native_request_reservation_and_late_invoice(callbacks):
    handles, engine, run = callbacks
    execute = handles["llm_execution"]
    calls = []
    def call(body):
        calls.append(body)
        return "provider response"
    body = {"messages": [{"role": "user", "content": "小问题"}]}
    request = dict(request=body, next_call=call, session_id="worker-session",
                   api_mode="chat_completions", api_request_id="request-1")
    assert execute(**request) == "provider response"
    assert 0 < calls[0]["max_completion_tokens"] <= 2048
    assert engine.remaining(run.id) < run.limit
    engine.store.control("pause")
    handles["post_api_request"](usage={"total_tokens": 54}, api_request_id="request-1", session_id="worker-session")
    assert engine.snapshot()["budget"]["spent"] == 54
    handles["post_auxiliary_call"](usage={"total_tokens": 6}, aux_task="compression", session_id="worker-session")
    assert engine.snapshot()["budget"]["spent"] == 60
    assert execute(**request).choices[0].message.content
    assert len(calls) == 1


def test_off_profile_history_and_mutation_blocked(callbacks):
    handles, e, run = callbacks
    before = handles["pre_tool_call"]
    for tool, args in [("terminal", {}), ("proactive_manage", {}),
                       ("session_search", {"session_id": "@session:default/secret"}),
                       ("session_search", {"profile": "default"})]:
        assert before(tool_name=tool, args=args, session_id="worker-session")["action"] == "block"
    assert before(tool_name="session_search", args={"query":"x"}, session_id="worker-session") is None
    assert before(tool_name="web_search", args={}, session_id="other")["action"] == "block"
    e.store.control("stop")
    assert before(tool_name="proactive_work", args={}, session_id="worker-session")["action"] == "block"


def test_large_request_is_ended_before_network(callbacks):
    handles, e, run = callbacks
    def provider(_):
        pytest.fail("oversized request left the worker")
    reply = handles["llm_execution"](request={"messages":[{"content":"x"*run.limit}]},
                                     next_call=provider, api_mode="codex_responses",
                                     session_id="worker-session", api_request_id="R")
    assert reply.output_text and e.snapshot()["budget"]["spent"] == 0


def test_profile_rejects_external_agent_primary_and_fallback(callbacks):
    from proactive_agent.hooks import require_native
    with pytest.raises(ValueError, match="Hermes tool loop"):
        require_native({"model": {"openai_runtime": "codex_app_server"}})
    with pytest.raises(ValueError, match="native model requests"):
        require_native({"fallback_providers": [{"provider": "custom:agent", "model": "external"}],
                        "providers": {"agent": {"base_url": "acp+tcp://localhost:4000"}}})
    require_native({"model": {"provider": "custom", "base_url": "http://localhost:5000/v1"},
                    "fallback_providers": [{"provider": "openrouter", "model": "a-model"}]})


def test_hosted_connector_cannot_bypass_tool_gate(callbacks):
    handles, e, run = callbacks
    def provider(_):
        pytest.fail("provider-hosted connector was sent")
    reply = handles["llm_execution"](request={"extra_body":{"tools":[{"type":"mcp"}]}},
                                     next_call=provider, api_mode="codex_responses",
                                     session_id="worker-session", api_request_id="R")
    assert reply.output and e.snapshot()["budget"]["spent"] == 0


def test_auxiliary_reservation_and_settlement(callbacks):
    handles, engine, run = callbacks
    identity = dict(session_id="worker-session", started_at=1.0, api_request_id="title", aux_task="title_generation")
    handles["pre_auxiliary_call"](**identity, request_messages=[{"content": "title"}], max_tokens=24)
    assert 24 < engine.snapshot()["budget"]["spent"] < 512
    handles["post_auxiliary_call"](**identity, usage={"total_tokens": 19})
    assert engine.snapshot()["budget"]["spent"] == 19
