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

    from proactive_agent import setup
    monkeypatch.setattr(setup, "profile", lambda: "proactive")
    handles = {}
    ctx = SimpleNamespace(
        get_config=lambda key, default=None: default, session_source=lambda: "tool",
        register_hook=handles.__setitem__, register_middleware=handles.__setitem__,
    )
    monkeypatch.setattr(integration, "worker_store", lambda _: Store(tmp_path))
    hooks.register(ctx)
    with Store(tmp_path) as store:
        engine = Engine(store, Policy())
        store.db.execute("UPDATE motives SET tonic=100,phasic=10 WHERE name='care'")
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
    assert engine.store.events_since(0)[-1]["detail"]["reason"] == "control"


@pytest.mark.parametrize("change", ["none", "prefix", "model", "provider", "base_url", "wire", "tools"])
def test_only_identical_invoiced_history_reuses_provider_input_count(callbacks, change):
    handles, engine, run = callbacks
    messages = [{"role": "user", "content": "历史" * 1100}]
    body = {"messages": messages, "tools": []}
    route = dict(api_mode="chat_completions", provider="custom", base_url="https://model.example/v1",
                 model="deepseek-flash", session_id="worker-session")
    calls = []
    execute = handles["llm_execution"]
    execute(request=body, next_call=calls.append, api_request_id="first", **route)
    assert len(calls) == 1
    handles["post_api_request"](usage={"prompt_tokens": 1600, "total_tokens": 1630},
                                api_request_id="first", session_id="worker-session")
    # 3k remain: enough for 1,600 measured input tokens and the new message,
    # insufficient for the original 6,600+ bytes without a matching receipt.
    engine.account(run.id, run.limit - 4630)
    body["messages"] = [*messages, {"role": "assistant", "content": "新增"}]
    if change == "prefix":
        body["messages"][0] = {**messages[0], "content": "替" + messages[0]["content"][1:]}
    elif change == "wire":
        route["api_mode"] = "anthropic_messages"
    elif change == "tools":
        body["tools"] = [{"type": "function", "name": "different"}]
    elif change in ("provider", "base_url", "model"):
        route[change] += "-different"
    execute(request=body, next_call=calls.append, api_request_id="second", **route)
    assert len(calls) == (2 if change == "none" else 1)
    if change == "none":
        cap = calls[-1]["max_completion_tokens"]
        assert 64 <= cap < 3000 - 1600
        assert engine.remaining(run.id) == 0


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
    assert e.store.events_since(0)[-1]["detail"]["reason"] == "budget"


def test_provider_timeout_preserves_reservation_without_budget_stop(callbacks):
    handles, engine, run = callbacks
    def timeout(_):
        raise TimeoutError("missing provider receipt")
    with pytest.raises(TimeoutError):
        handles["llm_execution"](request={"messages": [{"role": "user", "content": "hello"}]},
                                 next_call=timeout, api_mode="chat_completions",
                                 session_id="worker-session", api_request_id="timeout")
    assert engine.db.execute("SELECT reserved FROM runs WHERE id=?", (run.id,)).fetchone()[0] > 0
    assert not any(event["kind"] == "request.stopped" for event in engine.store.events_since(0))


def test_replayed_retry_receipt_does_not_settle_unanswered_attempt(callbacks):
    handles, engine, run = callbacks
    args = dict(request={"messages": [{"role": "user", "content": "hello"}]}, api_mode="chat_completions",
                session_id="worker-session", api_request_id="same-logical-request")
    def timeout(_):
        raise TimeoutError("missing provider receipt")
    with pytest.raises(TimeoutError):
        handles["llm_execution"](next_call=timeout, **args)
    unknown = engine.db.execute("SELECT reserved FROM runs WHERE id=?", (run.id,)).fetchone()[0]
    handles["llm_execution"](next_call=lambda body: None, **args)
    for _ in range(2):
        handles["post_api_request"](usage={"prompt_tokens": 30, "total_tokens": 40},
                                    session_id=args["session_id"], api_request_id=args["api_request_id"])
        charges = engine.db.execute("SELECT spent,reserved FROM runs WHERE id=?", (run.id,)).fetchone()
        assert tuple(charges) == (unknown + 40, unknown)
    assert [r[0] for r in engine.db.execute("SELECT settled FROM api_attempts ORDER BY id")] == [0, 1]


@pytest.mark.parametrize("case", ["ok", "pause", "shrink", "error", "unknown", "other-host", "other-wire"])
def test_official_deepseek_count_and_readmission(callbacks, monkeypatch, case):
    import httpx
    from hermes_cli import config
    from proactive_agent import hooks

    handles, engine, run = callbacks
    engine.db.execute("UPDATE runs SET token_limit=1800 WHERE id=?", (run.id,))
    request = {"model": "deepseek-flash", "system": "system " * 800, "max_tokens": 1400,
               "messages": [{"role": "user", "content": "q"}],
               "extra_body": {"messages": [{"role": "user", "content": "override"}], "max_tokens": 99999}}
    if case == "unknown":
        request["extra_body"]["unrecognized_context"] = True
    counts, calls = [], []
    monkeypatch.setattr(config, "get_env_value", lambda name: "test-credential" if name == "DEEPSEEK_API_KEY" else None)
    def count(url, **kwargs):
        counts.append(url)
        assert url == "https://api.deepseek.com/anthropic/v1/messages/count_tokens"
        assert not kwargs["follow_redirects"]
        assert kwargs["json"]["model"] == request["model"]
        assert kwargs["json"]["messages"] == request["extra_body"]["messages"]
        assert kwargs["json"]["system"].endswith(request["system"])
        assert "50 tool-calling rounds and 1800 total tokens" in kwargs["json"]["system"]
        # The independent writer succeeds during network I/O.
        if case == "pause":
            engine.store.control("pause")
        if case == "shrink":
            engine.db.execute("UPDATE runs SET token_limit=700 WHERE id=?", (run.id,))
        return httpx.Response(503 if case == "error" else 200, request=httpx.Request("POST", url),
                              json={"input_tokens": 500})
    monkeypatch.setattr(httpx, "post", count)
    mode = "chat_completions" if case == "other-wire" else "anthropic_messages"
    base_url = hooks.DEEPSEEK_ANTHROPIC + (".invalid" if case == "other-host" else "")
    handles["llm_execution"](request=request, next_call=calls.append, api_mode=mode, session_id="worker-session",
                             api_request_id="counted", base_url=base_url, provider="deepseek", model="deepseek-flash")
    assert len(counts) == int(case in ("ok", "pause", "shrink", "error"))
    assert len(calls) == int(case == "ok")
    diagnostics = [{k: v for k, v in e["detail"].items() if k != "run"}
                   for e in engine.store.events_since(0) if e["kind"] == "request.counted"]
    if case == "error":
        assert diagnostics == [{"input_tokens": None, "error": "HTTPStatusError", "status": 503}]
    elif case == "unknown":
        assert diagnostics == [{"input_tokens": None, "error": "request_fields",
                                "unknown": ["unrecognized_context"], "missing": []}]
    if case == "ok":
        assert calls[0]["max_tokens"] == 1800 - 500 - 256
        assert "max_tokens" not in calls[0]["extra_body"]
        assert engine.remaining(run.id) == 0
    else:
        assert engine.db.execute("SELECT count(*) FROM api_attempts").fetchone()[0] == 0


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
    assert e.store.events_since(0)[-1]["detail"]["reason"] == "unsupported"


def test_auxiliary_reservation_and_settlement(callbacks):
    handles, engine, run = callbacks
    identity = dict(session_id="worker-session", started_at=1.0, api_request_id="title", aux_task="title_generation")
    handles["pre_auxiliary_call"](**identity, request_messages=[{"content": "title"}], max_tokens=24)
    assert 24 < engine.snapshot()["budget"]["spent"] < 512
    handles["post_auxiliary_call"](**identity, usage={"total_tokens": 19})
    assert engine.snapshot()["budget"]["spent"] == 19


def test_lost_scheduler_blocks_old_gateway_and_accepts_late_receipt(callbacks):
    from proactive_agent import ownership, tracks

    handles, engine, run = callbacks
    store = engine.store
    route = dict(session_id="worker-session", api_mode="chat_completions")
    requests = []
    body = {"messages": [{"role": "user", "content": "research"}]}
    with ownership.hold(store, run.id):
        handles["llm_execution"](request=body, next_call=requests.append, api_request_id="paid", **route)
        assert handles["pre_tool_call"](tool_name="proactive_work", args={}, session_id="worker-session") is None

    # A replacement scheduler has its own lock. An in-flight native gateway
    # cannot borrow that owner's identity to act or spend against the old run.
    with ownership.hold(store, "replacement"):
        assert not engine.is_current(run.id)
        assert handles["pre_tool_call"](tool_name="web_search", args={}, session_id="worker-session")["action"] == "block"
        with pytest.raises(ValueError, match="foreground run stopped"):
            tracks.foreground_action(store, engine, run.id, {"action": "ideas"}, None)
        handles["llm_execution"](request=body, next_call=requests.append, api_request_id="late", **route)
        assert len(requests) == 1
        engine.restart()
        assert not store.get("supervised:" + run.id)
        handles["post_api_request"](usage={"total_tokens": 91}, api_request_id="paid", session_id="worker-session")
    assert tuple(store.db.execute("SELECT spent,reserved FROM runs WHERE id=?", (run.id,)).fetchone()) == (91, 0)


def test_chat_cold_reserves_balance_caps_provider_and_charges_dynamic_data(callbacks):
    from proactive_agent import hooks

    handles, engine, run = callbacks
    body = {"messages": [{"role": "system", "content": "Read available research evidence. " * 360},
                         {"role": "user", "content": "测量"}],
            "tools": [{"type": "function", "function": {"name": "proactive_work"}}],
            "extra_body": {"max_tokens": 200000}, "max_completion_tokens": 700}
    estimated = hooks._chat_template_tokens(body)
    assert estimated < 6000 < len(hooks._wire_bytes(body))
    engine.db.execute("UPDATE runs SET token_limit=6000 WHERE id=?", (run.id,))
    args = dict(request=body, session_id="worker-session", api_mode="chat_completions",
                provider="deepseek", api_request_id="cold")
    calls = []
    handles["llm_execution"](next_call=calls.append, **args)
    assert calls[0]["max_tokens"] == 700 and "max_completion_tokens" not in calls[0]
    assert calls[0]["extra_body"] == {} and engine.remaining(run.id) == 0
    handles["post_api_request"](usage={"prompt_tokens": 3000, "total_tokens": 3100},
                                session_id=args["session_id"], api_request_id="cold")
    assert engine.remaining(run.id) == 2900
    body["messages"].append({"role": "tool", "content": "实测" * 1100})
    handles["llm_execution"](next_call=calls.append, **{**args, "api_request_id": "oversized"})
    assert len(calls) == 1
    body["extra_body"]["messages"] = [{"role": "user", "content": [{"type": "image_url"}]}]
    assert hooks._chat_template_tokens(body) is None


def test_truncated_response_settles_once_before_native_retry(callbacks):
    handles, engine, run = callbacks
    usage = SimpleNamespace(prompt_tokens=73, total_tokens=146)
    reply = SimpleNamespace(choices=[SimpleNamespace(finish_reason="length")], usage=usage)
    args = dict(api_mode="chat_completions", api_request_id="length", session_id="worker-session")
    assert handles["llm_execution"](request={"messages": []}, next_call=lambda body: reply, **args) is reply
    handles["post_api_request"](usage=vars(usage), api_request_id="length", session_id="worker-session")
    assert tuple(engine.db.execute("SELECT spent,reserved FROM runs").fetchone()) == (146, 0)
    assert len([e for e in engine.store.events_since(0) if e["kind"] == "usage"]) == 1


def test_overrun_books_full_invoice_and_ends_run(callbacks):
    handles, engine, run = callbacks
    args = dict(api_mode="chat_completions", api_request_id="overrun", session_id="worker-session")
    handles["llm_execution"](request={"messages": []}, next_call=lambda body: None, **args)
    bound = engine.db.execute("SELECT bound FROM api_attempts").fetchone()[0]
    handles["post_api_request"](usage={"total_tokens": bound + 4}, api_request_id="overrun",
                                session_id="worker-session")
    assert tuple(engine.db.execute("SELECT spent,reserved FROM runs").fetchone()) == (bound + 4, 0)
    assert not engine.is_current(run.id)
    assert handles["pre_tool_call"](tool_name="proactive_work", args={}, session_id="worker-session")["action"] == "block"


def test_provider_output_setting_can_lower_the_scheduler_cap(callbacks):
    handles, _, _ = callbacks
    calls = []
    handles["llm_execution"](request={"messages": [], "extra_body": {"max_tokens": 42}},
                             next_call=calls.append, api_mode="chat_completions", provider="deepseek",
                             session_id="worker-session", api_request_id="lower-cap")
    assert calls[0]["max_tokens"] == 42 and calls[0]["extra_body"] == {}


def test_explicit_provider_rejection_releases_reservation_before_fallback(callbacks):
    handles, engine, run = callbacks
    args = dict(request={"messages": [{"role": "user", "content": "hello"}]},
                api_mode="codex_responses", session_id="worker-session", api_request_id="fallback-req")

    class Rejected(Exception):
        status_code = 429

    def reject(_):
        raise Rejected("rate limited")

    with pytest.raises(Rejected):
        handles["llm_execution"](next_call=reject, **args)
    assert tuple(engine.db.execute("SELECT spent,reserved FROM runs WHERE id=?", (run.id,)).fetchone()) == (0, 0)
    assert [r[0] for r in engine.db.execute("SELECT settled FROM api_attempts WHERE run_id=?", (run.id,))] == [1]

    handles["llm_execution"](next_call=lambda body: None, **{**args, "api_mode": "chat_completions"})
    handles["post_api_request"](usage={"prompt_tokens": 80, "total_tokens": 120},
                                session_id=args["session_id"], api_request_id=args["api_request_id"])
    assert tuple(engine.db.execute("SELECT spent,reserved FROM runs WHERE id=?", (run.id,)).fetchone()) == (120, 0)
    assert [r[0] for r in engine.db.execute("SELECT settled FROM api_attempts WHERE run_id=? ORDER BY id",
                                            (run.id,))] == [1, 1]


def test_wrapped_downstream_rate_limit_releases_reservation_before_fallback(callbacks):
    handles, engine, run = callbacks
    args = dict(request={"messages": [{"role": "user", "content": "hello"}]},
                api_mode="codex_responses", session_id="worker-session", api_request_id="wrapped-req")

    class RateLimitError(Exception):
        pass

    class WrappedDownstream(Exception):
        def __init__(self, original):
            super().__init__(str(original))
            self.original = original

    def reject_rate_limit(_):
        raise WrappedDownstream(RateLimitError("HTTP 429: The usage limit has been reached"))

    with pytest.raises(WrappedDownstream):
        handles["llm_execution"](next_call=reject_rate_limit, **args)
    assert tuple(engine.db.execute("SELECT spent,reserved FROM runs WHERE id=?", (run.id,)).fetchone()) == (0, 0)
    assert [r[0] for r in engine.db.execute("SELECT settled FROM api_attempts WHERE run_id=?", (run.id,))] == [1]

    # Ambiguous TimeoutError wrapped the same way must still keep its reservation.
    def reject_timeout(_):
        raise WrappedDownstream(TimeoutError("timed out"))

    with pytest.raises(WrappedDownstream):
        handles["llm_execution"](next_call=reject_timeout, **{**args, "api_request_id": "wrapped-timeout"})
    spent, reserved = engine.db.execute("SELECT spent,reserved FROM runs WHERE id=?", (run.id,)).fetchone()
    assert reserved > 0 and spent == reserved
