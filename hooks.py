"""Bind a native Hermes session to one admitted run and charge its actual requests."""
import hashlib
import json
import logging
import re
from types import SimpleNamespace

from gateway.session_context import get_session_env
from hermes_cli.config import load_config
from providers import get_provider_profile

from . import setup
from .control import policy
from .engine import MAX_TURNS, Engine


TOOLSETS = "web,session_search,memory,proactive_worker"
ALLOWED = {"proactive_work", "web_search", "web_extract", "session_search", "memory", "fact_store", "fact_feedback"}
RUN_HEADER = re.compile(r"PROACTIVE_RUN ([0-9a-f]{32})(?:\n|$)")
NATIVE_WIRES = {"chat_completions", "codex_responses", "anthropic_messages", "bedrock_converse"}
DEEPSEEK_ANTHROPIC = "https://api.deepseek.com/anthropic"
STOP_MESSAGE = "Proactive session stopped by its control or token budget."
_REJECTED_STATUSES = {400, 401, 402, 403, 404, 422, 429}
_REJECTED_CLASS_NAMES = {
    "ratelimiterror": 429,
    "authenticationerror": 401,
    "permissiondeniederror": 403,
    "badrequesterror": 400,
    "unprocessableentityerror": 422,
}


def _rejection_status(exc):
    """Unwrap Hermes middleware wrappers to spot definitive pre-execution 4xx provider refusals."""
    seen = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        status = getattr(cur, "status_code", None)
        if status is None:
            status = getattr(getattr(cur, "response", None), "status_code", None)
        if status is None:
            status = _REJECTED_CLASS_NAMES.get(type(cur).__name__.lower())
        if status in _REJECTED_STATUSES:
            return status
        nxt = getattr(cur, "original", None)
        cur = nxt if isinstance(nxt, BaseException) else getattr(cur, "__cause__", None)
    return None


def _agent_provider(name, url):
    profile = get_provider_profile(name) if name else None
    return (name == "moa" or str(url).lower().startswith(("acp://", "acp+tcp://"))
            or (profile is not None and profile.auth_type == "external_process"))


def require_native(config=None):
    """The app-server path skips execution middleware entirely. Check before launch/binding."""
    cfg = load_config() if config is None else config
    model = cfg.get("model", {})
    model = model if isinstance(model, dict) else {}
    if model.get("openai_runtime") == "codex_app_server":
        raise ValueError("proactive requires the Hermes tool loop. Set model.openai_runtime to auto")
    routes = [model, (cfg.get("auxiliary") or {}).get("proactive_housekeeping", {})]
    for key in ("fallback_providers", "fallback_model"):
        entries = cfg.get(key) or []
        routes.extend([entries] if isinstance(entries, dict) else entries)
    named = dict(cfg.get("providers") or {})
    for entry in cfg.get("custom_providers") or []:
        named.setdefault(entry["name"], entry)
    for route in routes:
        if not isinstance(route, dict):
            continue
        name = (route.get("provider") or "").lower()
        settings = {**(named.get(name.removeprefix("custom:")) or {}), **route}
        mode = settings.get("api_mode") or settings.get("transport")
        if mode == "codex_app_server" or _agent_provider(name, settings.get("base_url")):
            raise ValueError(f"proactive requires native model requests for route {name or mode}")


def bound_run(ctx, store, session_id="", task_id=""):
    """Lookup retains completed runs so a late response still pays its original invoice."""
    session_id = session_id or get_session_env("HERMES_SESSION_ID", "")
    if not session_id and not task_id:
        return None
    field = "session_id" if session_id else "task_id"
    row = store.db.execute(
        "SELECT s.run_id FROM run_sessions s JOIN runs r ON r.id=s.run_id "
        f"WHERE s.{field}=? AND r.track_id=? AND r.worker_profile=? AND r.track='foreground'",
        (session_id or task_id, store.track_id, setup.profile()),
    ).fetchone()
    return row[0] if row else None


def _blocked(message):
    return {"action": "block", "message": message}


def _bind(ctx, store, engine, user_message, session_id, task_id, platform, is_first_turn):
    if not isinstance(user_message, str):
        return _blocked("Expected an admitted proactive run")
    match = RUN_HEADER.match(user_message)
    if platform != "tool" and ctx.session_source() != "tool":
        return _blocked("Expected a proactive tool session")
    if not match or not is_first_turn or not session_id:
        return _blocked("Expected a fresh, admitted proactive run")
    try:
        require_native()
    except ValueError as exc:
        return _blocked(str(exc))
    run_id = match.group(1)
    with store.transaction():
        row = store.db.execute("SELECT track FROM runs WHERE id=? AND track_id=? AND worker_profile=?",
                               (run_id, store.track_id, setup.profile())).fetchone()
        if not row or not engine.is_current(run_id):
            return _blocked("Proactive run is no longer admitted")
        if row["track"] != "foreground":
            return _blocked("Only foreground runs open a native session")
        inserted = store.db.execute("INSERT OR IGNORE INTO run_sessions VALUES(?,?,?)",
                                    (run_id, session_id, task_id or None)).rowcount
        if not inserted:
            return _blocked("Proactive run already has a session")
        store.log("session.bound", {"run": run_id, "session": session_id})


def _stop_reply(api_mode, text=STOP_MESSAGE):
    """Normal terminal content from execution middleware; no provider or other session is touched."""
    if api_mode == "anthropic_messages":
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn", usage=None)
    if api_mode == "codex_responses":
        message = SimpleNamespace(type="message", role="assistant", content=[SimpleNamespace(type="output_text", text=text)])
        return SimpleNamespace(status="completed", output=[message], output_text=text, usage=None)
    message = SimpleNamespace(content=text, role="assistant", tool_calls=[])
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=None)


def _wire_bytes(value):
    return json.dumps(value, ensure_ascii=False, default=str).encode()


def _chat_template_tokens(body):
    """Discount ordinary English in the native system prompt and function schemas only."""
    effective = {**body, **(body.get("extra_body") or {})}
    messages = effective.get("messages") or []
    tools = effective.get("tools") or []
    if (not messages or messages[0].get("role") != "system"
            or not isinstance(messages[0].get("content"), str)
            or not tools or any(t.get("type") != "function" for t in tools)
            or any(not isinstance(m.get("content"), (str, type(None))) for m in messages)):
        return None
    # Keep full bytes for dynamic content and long unbroken strings such as IDs.
    # Estimate ordinary ASCII in the fixed template at one token per three bytes.
    template = _wire_bytes([messages[0]["content"], tools])
    ordinary = re.sub(rb"\S{32,}", b"", template)
    ascii_bytes = sum(c < 128 for c in ordinary)
    return len(_wire_bytes(body)) - ascii_bytes * 2 // 3 + 256


def _deepseek_count(request):
    """Ask the official Messages counter about the exact input accepted on this wire."""
    import httpx
    from hermes_cli.config import get_env_value

    fields = {"model", "system", "messages", "tools", "tool_choice", "thinking"}
    generation = {"max_tokens", "max_completion_tokens", "max_output_tokens", "stream", "top_p",
                  "top_k", "temperature", "stop_sequences", "metadata"}
    # SDK extra_body is merged over the native body. Unrecognized input-affecting
    # fields (or transport overrides) cannot be silently left out of the count.
    body = {k: v for k, v in request.items() if k not in ("extra_body", "timeout")}
    body.update(request.get("extra_body") or {})
    unknown = body.keys() - fields - generation
    missing = {"model", "messages"} - body.keys()
    if unknown or missing:
        return {"input_tokens": None, "error": "request_fields", "unknown": sorted(unknown), "missing": sorted(missing)}
    key = get_env_value("DEEPSEEK_API_KEY")
    if not key:
        return {"input_tokens": None, "error": "missing_credential"}
    try:
        response = httpx.post(DEEPSEEK_ANTHROPIC + "/v1/messages/count_tokens",
                              json={k: v for k, v in body.items() if k in fields},
                              headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                              timeout=10, follow_redirects=False)
        response.raise_for_status()
        count = response.json()["input_tokens"]
    except httpx.HTTPStatusError as exc:
        return {"input_tokens": None, "error": "HTTPStatusError", "status": exc.response.status_code}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        return {"input_tokens": None, "error": type(exc).__name__}
    if type(count) is not int or count <= 0:
        return {"input_tokens": None, "error": "invalid_input_tokens"}
    return {"input_tokens": count}


def _budget_prompt(request, wire, turns, limit, *, closeout=False):
    """Place guidance in system context on each wire before estimating or counting tokens."""
    text = (f"Proactive research limits: at most {turns} tool-calling rounds and {limit} total tokens "
            "for this run, including repeated input. Work in small batches, save sourced findings, "
            "and leave room to call proactive_work finish with labels and a short report.")
    if closeout:
        text += " Close out now. Call proactive_work finish with the evidence already saved."
    body = dict(request)
    extra = dict(body.get("extra_body") or {})
    key = {"chat_completions": "messages", "codex_responses": "instructions"}.get(wire, "system")
    layer = extra if key in extra else body
    current = layer.get(key)
    if wire == "chat_completions":
        messages = list(current or [])
        if messages and messages[0].get("role") in ("system", "developer") and isinstance(messages[0].get("content"), str):
            messages[0] = {**messages[0], "content": text + "\n\n" + messages[0]["content"]}
        else:
            messages.insert(0, {"role": "system", "content": text})
        layer[key] = messages
    elif wire == "bedrock_converse":
        layer[key] = [{"text": text}, *(current or [])]
    elif isinstance(current, list) and wire == "anthropic_messages":
        layer[key] = [{"type": "text", "text": text}, *current]
    else:
        layer[key] = text + ("\n\n" + current if current else "")
    if extra:
        body["extra_body"] = extra
    return body


def _bounded(request, remaining, api_mode, route, receipt, counted=None, *, allow_count=False):
    """Use invoiced input only for an identical request prefix on the same model route."""
    if api_mode not in NATIVE_WIRES:
        return "unsupported"
    body = dict(request)
    # SDK extra_body overrides named kwargs. Only the scheduler owns output limits.
    extra = body.get("extra_body") or {}
    if extra:
        body["extra_body"] = {k: v for k, v in extra.items()
                              if k not in ("max_tokens", "max_completion_tokens", "max_output_tokens")}
    # Hosted shell, connector and code tools execute outside pre_tool_call. Native web
    # search can remain a provider tool on Responses rather than a Hermes function.
    for layer in (body, extra):
        for tool in layer.get("tools") or ():
            kind = tool.get("type", "function")
            if kind not in {"function", "custom", "web_search", "web_search_preview"}:
                return "unsupported"
        if any(p.get("id") not in {"pareto-router", "web"} for p in layer.get("plugins") or ()):
            return "unsupported"
    # Count the effective payload, including tool schemas and the actual system prompt.
    input_bound = len(_wire_bytes(body)) + 256
    history_key = "input" if api_mode == "codex_responses" else "messages"
    history = body.get(history_key)
    signature = None
    known_input = 0
    if isinstance(history, list):
        options = {key: value for key, value in body.items() if key != history_key}
        def digest(messages):
            return hashlib.sha256(_wire_bytes([route, api_mode, options, messages])).hexdigest()

        signature = {"count": len(history), "hash": digest(history)}
        if receipt and receipt["count"] <= len(history):
            count = receipt["count"]
            if digest(history[:count]) == receipt["hash"]:
                known_input = receipt["prompt_tokens"]
                input_bound = known_input + len(_wire_bytes(history[count:])) + 256
    if counted is not None:
        input_bound = counted + 256
    cold_reservation = False
    if api_mode == "chat_completions" and not known_input and remaining < input_bound + 2048:
        estimate = _chat_template_tokens(body)
        if estimate is not None:
            input_bound = estimate
            cold_reservation = True
    cap = min(2048, remaining - input_bound)
    if cap < 64:
        if allow_count and remaining > known_input + 256 + 64:
            return "count"
        return "budget"
    for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        if extra.get(key) is not None:
            cap = min(cap, extra[key])
    if api_mode == "bedrock_converse":
        config = dict(body.get("inferenceConfig", {}))
        config["maxTokens"] = min(cap, config.get("maxTokens", cap))
        body["inferenceConfig"] = config
        cap = config["maxTokens"]
    else:
        if api_mode == "codex_responses":
            key = "max_output_tokens"
        elif api_mode == "anthropic_messages" or "max_tokens" in body or route[1] == "deepseek":
            key = "max_tokens"
            cap = min(cap, body.pop("max_completion_tokens", None) or cap)
        else:
            key = "max_completion_tokens"
        cap = min(cap, body.get(key) or cap)
        body[key] = cap
    return body, remaining if cold_reservation else input_bound + cap, signature


def register(ctx):
    from .integration import worker_store

    def worker():
        return setup.is_worker_profile(setup.profile())

    def bind(*, user_message, session_id, task_id="", platform="", is_first_turn=False, **kwargs):
        if worker():
            try:
                with worker_store(ctx) as store:
                    return _bind(ctx, store, Engine(store, policy(store)), user_message,
                                 session_id, task_id, platform, is_first_turn)
            except Exception:
                # The host skips failed hooks; an unknown or unavailable worker must fail closed.
                return _blocked("Proactive session admission failed")

    def before_tool(*, tool_name, args, session_id="", task_id="", **kwargs):
        if not worker():
            return
        if tool_name not in ALLOWED:
            return _blocked("Tool outside the proactive worker's allowed toolset")
        if tool_name == "session_search" and (args.get("profile") or "/" in str(args.get("session_id", ""))):
            return _blocked("Only this worker profile's sessions are available")
        try:
            with worker_store(ctx) as store:
                run_id = bound_run(ctx, store, session_id, task_id)
                if (not run_id or not Engine(store, policy(store)).is_current(run_id)
                        or store.get("release:" + run_id) is not None):
                    return _blocked("An active proactive session is required")
        except Exception:
            return _blocked("Proactive tool admission failed")

    def after_tool(*, tool_name, session_id="", task_id="", duration_ms=None, **kwargs):
        if worker():
            with worker_store(ctx) as store:
                run_id = bound_run(ctx, store, session_id, task_id)
                if run_id:
                    store.log("tool.called", {"run": run_id, "tool": tool_name, "duration_ms": duration_ms})

    def execute(*, request, next_call, api_mode="", api_request_id="", session_id="", task_id="",
                provider="", base_url="", model="", **kwargs):
        if not worker():
            return next_call(request)
        # The host skips middleware that raises. Return a terminal reply when admission fails.
        try:
            with worker_store(ctx) as store:
                engine = Engine(store, policy(store))
                run_id = bound_run(ctx, store, session_id, task_id)
                if not run_id:
                    return _stop_reply(api_mode)
                if store.get("release:" + run_id) is not None:
                    # Hermes asks for a final assistant turn after a tool result. finish has
                    # already committed the model's labels and completed the research.
                    return _stop_reply(api_mode, "Research session finished.")
                turns = store.get("turn_limit:" + run_id, ctx.get_config("max_turns", MAX_TURNS))
                row = store.db.execute("SELECT token_limit FROM runs WHERE id=?", (run_id,)).fetchone()
                attempt_stats = store.db.execute(
                    "SELECT count(DISTINCT request_id), "
                    "(SELECT bound FROM api_attempts WHERE run_id=? ORDER BY id DESC LIMIT 1) "
                    "FROM api_attempts WHERE run_id=?", (run_id, run_id)).fetchone()
                remaining = engine.remaining(run_id)
                # Prompt before the final round, or while there is still headroom for a
                # request similar in size to the last one and a short terminal reply.
                closeout = type(turns) is int and attempt_stats[0] >= turns - 2
                bound = attempt_stats[1] or 0
                if bound >= 4096 and bound + 4096 <= remaining <= 2 * bound + 4096:
                    closeout = True
                if api_mode in NATIVE_WIRES:
                    request = _budget_prompt(request, api_mode, turns, row["token_limit"], closeout=closeout)
                route = (run_id, provider, base_url, model)
                counted = None
                count_result = None
                external = _agent_provider(provider, base_url)
                if not external and api_mode == "anthropic_messages" and str(base_url).rstrip("/") == DEEPSEEK_ANTHROPIC:
                    if _bounded(request, engine.remaining(run_id), api_mode, route,
                                store.get("wire_receipt:" + run_id), allow_count=True) == "count":
                        count_result = _deepseek_count(request)
                        counted = count_result["input_tokens"]
                with store.transaction():
                    if bound_run(ctx, store, session_id, task_id) != run_id:
                        return _stop_reply(api_mode)
                    if store.get("release:" + run_id) is not None:
                        return _stop_reply(api_mode, "Research session finished.")
                    remaining = engine.remaining(run_id)
                    if not engine.is_current(run_id):
                        bounded = "control"
                    elif external or (count_result is not None and counted is None):
                        bounded = "unsupported"
                    else:
                        bounded = _bounded(request, remaining, api_mode, route,
                                           store.get("wire_receipt:" + run_id), counted)
                    if count_result is not None:
                        store.log("request.counted", {"run": run_id, **count_result})
                    if isinstance(bounded, str):
                        store.log("request.stopped", {"run": run_id, "wire": api_mode, "reason": bounded})
                        return _stop_reply(api_mode)
                    body, bound, signature = bounded
                    engine.reserve(run_id, bound)
                    attempt = store.db.execute("INSERT INTO api_attempts(run_id,request_id,bound) VALUES(?,?,?)",
                                               (run_id, api_request_id, bound))
                    attempt_id = attempt.lastrowid
                    if signature:
                        store.set("wire_request:" + run_id, {"attempt": attempt_id, **signature})
        except Exception:
            # An escaping exception makes Hermes invoke the *unmodified* downstream
            # provider. Preserve the admission boundary and surface the underlying error.
            logging.getLogger(__name__).exception("Proactive request admission failed")
            return _stop_reply(api_mode)
        try:
            response = next_call(body)
        except Exception as exc:
            # Release pre-reservation only on explicit provider rejection (0 tokens billed),
            # e.g. 429/401/402/403 before Hermes falls back to another provider with the same request_id.
            # Ambiguous timeouts/disconnects still keep the reservation to prevent hidden overspend.
            if _rejection_status(exc) is not None:
                with worker_store(ctx) as store:
                    engine = Engine(store, policy(store))
                    with store.transaction():
                        row = store.db.execute(
                            "SELECT id,bound,settled FROM api_attempts WHERE id=? AND run_id=?",
                            (attempt_id, run_id),
                        ).fetchone()
                        if row and not row["settled"] and bound_run(ctx, store, session_id, task_id) == run_id:
                            engine.settle(run_id, row["bound"], 0)
                            store.db.execute("UPDATE api_attempts SET settled=1 WHERE id=?", (row["id"],))
            raise
        # Hermes retries length-truncated Chat responses before post_api_request.
        # Settle the provider's available invoice before that retry can spend again.
        choices = getattr(response, "choices", None)
        usage = getattr(response, "usage", None)
        if api_mode == "chat_completions" and choices and choices[0].finish_reason == "length" and usage:
            receipt(usage={"prompt_tokens": usage.prompt_tokens, "total_tokens": usage.total_tokens},
                    api_request_id=api_request_id, session_id=session_id, task_id=task_id)
        return response

    def receipt(*, usage=None, api_request_id="", session_id="", task_id="", **kwargs):
        if not worker() or not usage or not usage.get("total_tokens"):
            return
        with worker_store(ctx) as store:
            engine = Engine(store, policy(store))
            with store.transaction():
                run_id = bound_run(ctx, store, session_id, task_id)
                if not run_id:
                    return
                # Hermes uses one logical request ID across retries. Only the last attempt
                # can close it; replaying its receipt must preserve older unknown charges.
                row = store.db.execute("SELECT id,bound,settled FROM api_attempts WHERE run_id=? AND request_id=? "
                                       "ORDER BY id DESC LIMIT 1", (run_id, api_request_id)).fetchone()
                if row and not row["settled"]:
                    engine.settle(run_id, row["bound"], usage["total_tokens"], usage.get("cost_usd"))
                    store.db.execute("UPDATE api_attempts SET settled=1 WHERE id=?", (row["id"],))
                    pending = store.get("wire_request:" + run_id)
                    if pending and pending["attempt"] == row["id"] and usage.get("prompt_tokens", 0) > 0:
                        store.set("wire_receipt:" + run_id, {**pending, "prompt_tokens": usage["prompt_tokens"]})

    def before_auxiliary(*, session_id="", task_id="", api_request_id="", started_at=0,
                         request_messages=(), system_prompt="", max_tokens=None, aux_task="", **kwargs):
        if not worker():
            return
        with worker_store(ctx) as store:
            engine = Engine(store, policy(store))
            with store.transaction():
                run_id = bound_run(ctx, store, session_id, task_id)
                if not run_id or not engine.is_current(run_id) or store.get("release:" + run_id) is not None:
                    return
                key = f"aux:{api_request_id}:{started_at}"
                if store.db.execute("SELECT 1 FROM api_attempts WHERE run_id=? AND request_id=?",
                                    (run_id, key)).fetchone():
                    return
                available = engine.remaining(run_id)
                size = len(json.dumps(request_messages, ensure_ascii=False, default=str).encode())
                bound = min(available, size + len(system_prompt.encode()) + 256 + max_tokens) if max_tokens else available
                if bound:
                    engine.reserve(run_id, bound)
                    store.db.execute("INSERT INTO api_attempts(run_id,request_id,bound) VALUES(?,?,?)",
                                     (run_id, key, bound))
                store.log("auxiliary.started", {"run": run_id, "task": aux_task, "reserved": bound})

    def auxiliary(*, usage=None, session_id="", task_id="", aux_task="", api_request_id="", started_at=0, **kwargs):
        if worker():
            with worker_store(ctx) as store:
                run_id = bound_run(ctx, store, session_id, task_id)
                if run_id:
                    engine = Engine(store, policy(store))
                    with store.transaction():
                        key = f"aux:{api_request_id}:{started_at}"
                        row = store.db.execute("SELECT id,bound,settled FROM api_attempts WHERE run_id=? AND request_id=? "
                                               "ORDER BY id DESC LIMIT 1", (run_id, key)).fetchone()
                        if row and row["settled"]:
                            return
                        if usage and usage.get("total_tokens"):
                            if row:
                                engine.settle(run_id, row["bound"], usage["total_tokens"], usage.get("cost_usd"))
                                store.db.execute("UPDATE api_attempts SET settled=1 WHERE id=?", (row["id"],))
                            else:
                                # Hermes' auxiliary before-hook observes the request; it cannot veto.
                                engine.account(run_id, usage["total_tokens"], usage.get("cost_usd"))
                                store.db.execute("INSERT INTO api_attempts(run_id,request_id,bound,settled) VALUES(?,?,0,1)",
                                                 (run_id, key))
                        store.log("auxiliary.finished", {"run": run_id, "task": aux_task,
                                                         "tokens": usage.get("total_tokens") if usage else None})

    for name, callback in (("pre_llm_call", bind), ("pre_tool_call", before_tool), ("post_tool_call", after_tool),
                           ("post_api_request", receipt), ("pre_auxiliary_call", before_auxiliary),
                           ("post_auxiliary_call", auxiliary)):
        ctx.register_hook(name, callback)
    ctx.register_middleware("llm_execution", execute)
