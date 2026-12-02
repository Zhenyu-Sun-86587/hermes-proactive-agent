"""Hermes controls on Profile A and the scheduler entry points on Profile B."""
import json
import re

from . import control
from .engine import Engine
from .store import Store


LOCAL = {"local", "cli", "tui", "desktop", "acp"}


def search_result_hook(ctx):
    """Keep web citations and backend provenance within the worker's transcript budget."""
    def transform(*, tool_name, result, **kwargs):
        if tool_name != "web_search" or ctx.get_config("role", "user") != "autonomous":
            return
        response = json.loads(result)
        if response.get("success"):
            for hit in response["data"]["web"]:
                snippet = hit["description"]
                if len(snippet) > 400:
                    hit["description"] = snippet[:400] + "…"
            return json.dumps(response, ensure_ascii=False)
    return transform


def user_store(ctx):
    from plugins.plugin_storage import plugin_data_dir
    if ctx.get_config("role", "user") != "user":
        raise ValueError("请在用户 Profile A 中执行控制命令")
    return Store(plugin_data_dir("proactive-agent"))


def _peer_home(ctx):
    from hermes_constants import get_default_hermes_root, get_hermes_home
    if ctx.get_config("role", "user") != "autonomous":
        raise ValueError("调度器需要独立的 autonomous Profile B")
    name = ctx.get_config("peer_profile", "default")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
        raise ValueError("invalid peer_profile")
    home = get_hermes_home()
    root = get_default_hermes_root(home=home)
    peer = root if name == "default" else root / "profiles" / name
    if peer.resolve() == home.resolve() or not (peer / "plugin-data/proactive-agent/data.db").is_file():
        raise ValueError("请先在独立的 Profile A 执行 hermes proactive pair")
    return peer


def worker_store(ctx):
    peer = _peer_home(ctx)
    store = Store(peer / "plugin-data/proactive-agent")
    if store.get("worker_profile") != ctx.profile_name:
        store.close()
        raise ValueError("Profile A 尚未与此执行 Profile 配对")
    return store


def worker_handler(ctx):
    def work(args, **kwargs):
        from . import hooks, runner, tracks
        try:
            with worker_store(ctx) as store:
                run_id = hooks.bound_run(ctx, store, session_id=kwargs.get("session_id", ""),
                                         task_id=kwargs.get("task_id", ""))
                if not run_id:
                    raise ValueError("no admitted foreground session")
                engine = Engine(store, control.policy(store))
                result = tracks.foreground_action(store, engine, run_id, args,
                            lambda text: runner.direct_send(ctx, store, engine, run_id, text))
                return control.json_text(result)
        except (ValueError, KeyError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
    return work


def _target(platform, chat, thread):
    return ":".join(str(x) for x in (platform, chat, thread) if x)


def _authorized(store, platform, source=None):
    from gateway.session_context import get_session_env
    if platform in LOCAL:
        return True
    if source is None:
        chat, kind, thread = (get_session_env("HERMES_SESSION_" + key)
                              for key in ("CHAT_ID", "CHAT_TYPE", "THREAD_ID"))
    elif isinstance(source, dict):
        chat, kind, thread = (source.get(key) for key in ("chat_id", "chat_type", "thread_id"))
    else:
        chat, kind, thread = source.chat_id, source.chat_type, source.thread_id
    return bool(chat and kind == "dm" and store.get("delivery_target") == _target(platform, chat, thread))


def _human(ctx):
    return (ctx.session_source() in (LOCAL | {"", "gui"})
            and not ctx.in_delegated_child(include_subprocesses=True)
            and not ctx.fork_origin() and not ctx.turn_origin() and not ctx.current_cron_execution())


def tool_handler(ctx, name):
    def handler(args, **kwargs):
        try:
            with user_store(ctx) as store:
                if not _human(ctx) or not _authorized(store, ctx.session_surface()):
                    raise ValueError("仅供 Profile A 的用户会话使用")
                engine = Engine(store, control.policy(store))
                if name == "proactive_manage" and args.get("action") not in control.ACTIONS:
                    raise ValueError("unsupported user management action")
                result = (control.manage(store, engine, "status") if name == "proactive_status"
                          else control.manage(store, engine, **args))
                return control.json_text(result)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
    return handler


def command_handler(ctx):
    def command(raw_args, *, platform="", source=None, **kwargs):
        try:
            with user_store(ctx) as store:
                if not _authorized(store, platform, source):
                    raise ValueError("此会话没有绑定到主动研究控制面")
                return control.slash(store, Engine(store, control.policy(store)), raw_args)
        except ValueError as exc:
            return str(exc)
    return command


def admission_hook(ctx):
    def admitted(*, platform, source, text, **kwargs):
        if ctx.get_config("role", "user") != "user" or platform in LOCAL:
            return
        with user_store(ctx) as store:
            if _authorized(store, platform, source):
                Engine(store, control.policy(store)).chat(text)
    return admitted


def turn_hook(ctx):
    def before(*, platform, user_message, **kwargs):
        if ctx.get_config("role", "user") != "user" or not _human(ctx):
            return
        from .tracks import read_digest
        with user_store(ctx) as store:
            if not _authorized(store, platform):
                return
            if platform in LOCAL and ctx.session_source() in (LOCAL | {"gui"}) and isinstance(user_message, str):
                Engine(store, control.policy(store)).chat(user_message)
            parts = []
            if platform not in LOCAL:
                with store.transaction():
                    mirror = store.get("unmirrored_message")
                    if mirror and mirror["target"] == store.get("delivery_target"):
                        parts.append("本私聊的送达回执：用户已收到以下 assistant 消息。"
                                     "用户提到刚才的报告或消息时，请依据已投递原文回答。\n"
                                     "<delivered_assistant_message>\n" + mirror["text"] +
                                     "\n</delivered_assistant_message>")
                        store.set("unmirrored_message", None)
            knowledge = read_digest(store, "knowledge")
            if knowledge:
                parts.append("后台复核的资料（仅供参考）\n" + knowledge)
            if parts:
                return {"context": "\n\n".join(parts)}
    return before


def setup_cli(parser):
    actions = control.control_arguments(parser)
    init = actions.add_parser("init-worker", help="Configure this named profile for autonomous research")
    init.add_argument("--peer", default="default", help="Profile A name")
    pair = actions.add_parser("pair", help="Pair this user profile with a named worker")
    pair.add_argument("worker")
    pair.add_argument("--to", metavar="PLATFORM:DM_ID[:THREAD]")
    configure = actions.add_parser("configure", help="Set scheduling and delivery policy")
    configure.add_argument("--timezone")
    configure.add_argument("--quiet-start", type=int)
    configure.add_argument("--quiet-end", type=int)
    configure.add_argument("--max-messages", type=int)
    configure.add_argument("--mode", choices=("pressure", "heartbeat"))
    configure.add_argument("--delivery", choices=("live", "dry-run"))
    actions.add_parser("tick", help="Evaluate one heartbeat on Profile B")
    actions.add_parser("run", help="Run the continuous scheduler on Profile B")
    actions.add_parser("execute-run", help="Execute the scheduler's admitted run from stdin")


def configure(store, args):
    from .engine import Policy
    fields = ("timezone", "quiet_start", "quiet_end", "max_messages", "mode")
    with store.transaction():
        settings = {**store.get("policy", {}),
                    **{k: getattr(args, k) for k in fields if getattr(args, k) is not None}}
        Policy(**settings)
        if args.delivery == "live" and not store.get("delivery_target"):
            raise ValueError("请先通过 pair --to 绑定用户私聊")
        if args.delivery:
            store.set("dry_run", args.delivery == "dry-run")
        store.set("policy", settings)
        store.control("stop")
        store.log("policy_changed", {"policy": settings, "dry_run": store.get("dry_run", True)})
    return {"policy": settings, "dry_run": store.get("dry_run", True)}


def pair(store, ctx, args):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.worker) or args.worker in ("default", ctx.profile_name):
        raise ValueError("worker must be a distinct named Profile B")
    if args.to and not re.fullmatch(r"[a-z][a-z0-9_]*:[^:\s#]+(?::[^:\s#]+)?", args.to):
        raise ValueError("expected platform:private-chat-id[:thread-id]")
    with store.transaction():
        store.control("stop")
        store.set("worker_profile", args.worker)
        store.set("delivery_target", args.to)
        store.set("dry_run", True)
        store.set("unmirrored_message", None)
        store.log("paired", {"worker": args.worker, "target": args.to})
    return {"worker": args.worker, "target": args.to, "dry_run": True}


def cli(ctx, args):
    from . import runner
    if args.action == "init-worker":
        from hermes_cli.config import load_config_readonly, save_config
        from hermes_constants import get_hermes_home
        from .tracks import deepseek_review_task
        home = get_hermes_home()
        if home.parent.name != "profiles" or ctx.profile_name == args.peer:
            raise ValueError("init-worker requires a dedicated named Profile B distinct from --peer")
        # Hermes defers external tools by default. Put the four selected schemas directly
        # in the model's tool list, and keep autonomous model calls on the two budgeted tracks.
        auxiliary = {"title_generation": {"model_upgrade_enabled": False},
                     "background_review": {"enabled": False}}
        task = deepseek_review_task(load_config_readonly())
        if task is not None:
            # Hermes forwards extra_body to DeepSeek, but drops the ordinary
            # max_tokens argument. Keep the wire cap in the task's public config.
            extra = dict(task.get("extra_body") or {})
            extra.setdefault("max_tokens", 1500)
            if not task.get("reasoning_effort") and "reasoning" not in extra:
                extra.setdefault("thinking", {"type": "disabled"})
            auxiliary["proactive_housekeeping"] = {"extra_body": extra}
        save_config({
            "tools": {"tool_search": {"enabled": "off"}},
            "auxiliary": auxiliary,
            "memory": {"nudge_interval": 0},
            "compression": {"enabled": False},
            "plugins": {"entries": {"proactive-agent": {"settings": {
                "role": "autonomous", "peer_profile": args.peer}}}},
        }, merge_existing=True)
        print(control.json_text({"worker": ctx.profile_name, "peer": args.peer}))
        return
    if args.action in ("tick", "run", "execute-run"):
        with worker_store(ctx) as store:
            if args.action == "execute-run":
                runner.execute(ctx, store, store.data_dir.parents[1])
            else:
                runner.run_loop(ctx, store, once=args.action == "tick")
        return
    with user_store(ctx) as store:
        if args.action == "pair":
            result = pair(store, ctx, args)
        elif args.action == "configure":
            result = configure(store, args)
        else:
            result = control.parsed_control(store, Engine(store, control.policy(store)), args)
        print(control.json_text(result))
