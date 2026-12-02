"""Bind a native Hermes session to one admitted run and charge its actual requests."""
import json
import logging
import re
from types import SimpleNamespace

from gateway.session_context import get_session_env
from hermes_cli.config import load_config
from providers import get_provider_profile

from .control import policy
from .engine import Engine


TOOLSETS = "web,session_search,proactive_worker"
ALLOWED = {"proactive_work", "web_search", "web_extract", "session_search"}
RUN_HEADER = re.compile(r"PROACTIVE_RUN ([0-9a-f]{32})(?:\n|$)")
NATIVE_WIRES = {"chat_completions", "codex_responses", "anthropic_messages", "bedrock_converse"}
STOP_MESSAGE = "Proactive session stopped by its control or token budget."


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
        raise ValueError("Profile B requires the Hermes tool loop. Set model.openai_runtime to auto")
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
            raise ValueError(f"Profile B requires native model requests for route {name or mode}")


def bound_run(ctx, store, session_id="", task_id=""):
    """Lookup retains completed runs so a late response still pays its original invoice."""
    session_id = session_id or get_session_env("HERMES_SESSION_ID", "")
    if session_id:
        row = store.db.execute("SELECT run_id FROM run_sessions WHERE session_id=?", (session_id,)).fetchone()
    elif task_id:
        row = store.db.execute("SELECT run_id FROM run_sessions WHERE task_id=?", (task_id,)).fetchone()
    else:
        return None
    return row[0] if row else None


def _blocked(message):
    return {"action": "block", "message": message}


def _bind(ctx, store, engine, user_message, session_id, task_id, platform, is_first_turn):
    if not isinstance(user_message, str):
        return _blocked("Expected an admitted proactive run")
    match = RUN_HEADER.match(user_message)
    if platform != "tool" and ctx.session_source() != "tool":
        return _blocked("Expected a Profile B tool session")
    if not match or not is_first_turn or not session_id:
        return _blocked("Expected a fresh, admitted proactive run")
    try:
        require_native()
    except ValueError as exc:
        return _blocked(str(exc))
    run_id = match.group(1)
    with store.transaction():
        if not engine.is_current(run_id):
            return _blocked("Proactive run is no longer admitted")
        row = store.db.execute("SELECT track FROM runs WHERE id=?", (run_id,)).fetchone()
        if row["track"] != "foreground":
            return _blocked("Only foreground runs open a native session")
        inserted = store.db.execute("INSERT OR IGNORE INTO run_sessions VALUES(?,?,?)",
                                    (run_id, session_id, task_id or None)).rowcount
        if not inserted:
            return _blocked("Proactive run already has a session")
        store.log("session.bound", {"run": run_id, "session": session_id})


def _stop_reply(api_mode):
    """Normal terminal content from execution middleware; no provider or other session is touched."""
    text = STOP_MESSAGE
    if api_mode == "anthropic_messages":
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn", usage=None)
    if api_mode == "codex_responses":
        message = SimpleNamespace(type="message", role="assistant", content=[SimpleNamespace(type="output_text", text=text)])
        return SimpleNamespace(status="completed", output=[message], output_text=text, usage=None)
    message = SimpleNamespace(content=text, role="assistant", tool_calls=[])
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=None)


def _bounded(request, remaining, api_mode):
    """Reserve the UTF-8 wire size and framing before granting an output cap."""
    if api_mode not in NATIVE_WIRES:
        return None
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
                return None
        if any(p.get("id") not in {"pareto-router", "web"} for p in layer.get("plugins") or ()):
            return None
    # Count the effective payload, including tool schemas and the actual system prompt.
    input_bound = len(json.dumps(body, ensure_ascii=False, default=str).encode()) + 256
    cap = min(2048, remaining - input_bound)
    if cap < 64:
        return None
    if api_mode == "bedrock_converse":
        config = dict(body.get("inferenceConfig", {}))
        config["maxTokens"] = min(cap, config.get("maxTokens", cap))
        body["inferenceConfig"] = config
        cap = config["maxTokens"]
    else:
        if api_mode == "codex_responses":
            key = "max_output_tokens"
        elif api_mode == "anthropic_messages" or "max_tokens" in body:
            key = "max_tokens"
        elif api_mode == "chat_completions":
            key = "max_completion_tokens"
        else:
            return None
        cap = min(cap, body.get(key) or cap)
        body[key] = cap
    return body, input_bound + cap


def register(ctx):
    from .integration import worker_store

    def worker():
        return ctx.get_config("role", "user") == "autonomous"

    def bind(*, user_message, session_id, task_id="", platform="", is_first_turn=False, **kwargs):
        if worker():
            with worker_store(ctx) as store:
                return _bind(ctx, store, Engine(store, policy(store)), user_message,
                             session_id, task_id, platform, is_first_turn)

    def before_tool(*, tool_name, args, session_id="", task_id="", **kwargs):
        if not worker():
            return
        if tool_name not in ALLOWED:
            return _blocked("Tool outside the proactive worker's read-only toolset")
        if tool_name == "session_search" and (args.get("profile") or "/" in str(args.get("session_id", ""))):
            return _blocked("Only this worker profile's sessions are available")
        with worker_store(ctx) as store:
            run_id = bound_run(ctx, store, session_id, task_id)
            if not run_id or not Engine(store, policy(store)).is_current(run_id):
                return _blocked("An active proactive session is required")

    def after_tool(*, tool_name, session_id="", task_id="", duration_ms=None, **kwargs):
        if worker():
            with worker_store(ctx) as store:
                run_id = bound_run(ctx, store, session_id, task_id)
                if run_id:
                    store.log("tool.called", {"run": run_id, "tool": tool_name, "duration_ms": duration_ms})

    def execute(*, request, next_call, api_mode="", api_request_id="", session_id="", task_id="",
                provider="", base_url="", **kwargs):
        if not worker():
            return next_call(request)
        # The host skips middleware that raises. Return a terminal reply when admission fails.
        try:
            with worker_store(ctx) as store:
                engine = Engine(store, policy(store))
                with store.transaction():
                    run_id = bound_run(ctx, store, session_id, task_id)
                    if not run_id or _agent_provider(provider, base_url):
                        return _stop_reply(api_mode)
                    bounded = _bounded(request, engine.remaining(run_id), api_mode)
                    if bounded is None:
                        store.log("request.stopped", {"run": run_id, "wire": api_mode,
                                                      "reason": "budget, control or unsupported transport"})
                        return _stop_reply(api_mode)
                    body, bound = bounded
                    engine.reserve(run_id, bound)
                    store.db.execute("INSERT INTO api_attempts(run_id,request_id,bound) VALUES(?,?,?)",
                                     (run_id, api_request_id, bound))
        except Exception:
            # An escaping exception makes Hermes invoke the *unmodified* downstream
            # provider. Preserve the admission boundary and surface the underlying error.
            logging.getLogger(__name__).exception("Proactive request admission failed")
            return _stop_reply(api_mode)
        return next_call(body)

    def receipt(*, usage=None, api_request_id="", session_id="", task_id="", **kwargs):
        if not worker() or not usage or not usage.get("total_tokens"):
            return
        with worker_store(ctx) as store:
            engine = Engine(store, policy(store))
            with store.transaction():
                run_id = bound_run(ctx, store, session_id, task_id)
                row = store.db.execute("SELECT id,bound FROM api_attempts WHERE run_id=? AND request_id=? "
                                       "AND settled=0 ORDER BY id DESC LIMIT 1", (run_id, api_request_id)).fetchone()
                if row:
                    engine.settle(run_id, row["bound"], usage["total_tokens"], usage.get("cost_usd"))
                    store.db.execute("UPDATE api_attempts SET settled=1 WHERE id=?", (row["id"],))

    def before_auxiliary(*, session_id="", task_id="", api_request_id="", started_at=0,
                         request_messages=(), system_prompt="", max_tokens=None, aux_task="", **kwargs):
        if not worker():
            return
        with worker_store(ctx) as store:
            engine = Engine(store, policy(store))
            with store.transaction():
                run_id = bound_run(ctx, store, session_id, task_id)
                if not run_id:
                    return
                available = engine.remaining(run_id)
                size = len(json.dumps(request_messages, ensure_ascii=False, default=str).encode())
                bound = min(available, size + len(system_prompt.encode()) + 256 + max_tokens) if max_tokens else available
                if bound:
                    engine.reserve(run_id, bound)
                    store.db.execute("INSERT INTO api_attempts(run_id,request_id,bound) VALUES(?,?,?)",
                                     (run_id, f"aux:{api_request_id}:{started_at}", bound))
                store.log("auxiliary.started", {"run": run_id, "task": aux_task, "reserved": bound})

    def auxiliary(*, usage=None, session_id="", task_id="", aux_task="", api_request_id="", started_at=0, **kwargs):
        if worker():
            with worker_store(ctx) as store:
                run_id = bound_run(ctx, store, session_id, task_id)
                if run_id:
                    engine = Engine(store, policy(store))
                    with store.transaction():
                        key = f"aux:{api_request_id}:{started_at}"
                        row = store.db.execute("SELECT id,bound FROM api_attempts WHERE run_id=? AND request_id=?",
                                               (run_id, key)).fetchone()
                        if usage and usage.get("total_tokens"):
                            if row:
                                engine.settle(run_id, row["bound"], usage["total_tokens"], usage.get("cost_usd"))
                                store.db.execute("UPDATE api_attempts SET settled=1 WHERE id=?", (row["id"],))
                            else:
                                # Hermes' auxiliary before-hook observes the request; it cannot veto.
                                engine.account(run_id, usage["total_tokens"], usage.get("cost_usd"))
                        store.log("auxiliary.finished", {"run": run_id, "task": aux_task,
                                                         "tokens": usage.get("total_tokens") if usage else None})

    for name, callback in (("pre_llm_call", bind), ("pre_tool_call", before_tool), ("post_tool_call", after_tool),
                           ("post_api_request", receipt), ("pre_auxiliary_call", before_auxiliary),
                           ("post_auxiliary_call", auxiliary)):
        ctx.register_hook(name, callback)
    ctx.register_middleware("llm_execution", execute)
