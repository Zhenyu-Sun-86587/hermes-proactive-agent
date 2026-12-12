"""Hermes controls on default and the scheduler entry points on proactive workers."""
import json

from . import control, setup
from .engine import Engine
from .store import Store


def search_result_hook(ctx):
    """Keep web citations and backend provenance within the worker's transcript budget."""
    def transform(*, tool_name, result, **kwargs):
        if tool_name != "web_search" or not setup.is_worker_profile(setup.profile()):
            return
        response = json.loads(result)
        if response.get("success"):
            for hit in response["data"]["web"]:
                snippet = hit["description"]
                if len(snippet) > 400:
                    hit["description"] = snippet[:400] + "…"
            return json.dumps(response, ensure_ascii=False)
    return transform


def shared_store():
    return Store(setup.root_home() / "plugin-data" / setup.PLUGIN)


def user_store(ctx):
    if setup.profile() != "default":
        raise ValueError("请在 default 中执行控制命令")
    return shared_store()


def worker_store(ctx):
    prof = setup.profile()
    if not setup.is_worker_profile(prof):
        raise ValueError("此操作需要 proactive Worker Profile")
    store = scheduler_store()
    row = store.db.execute(
        "SELECT id FROM tracks WHERE worker_profile=? AND kind='business'", (prof,)
    ).fetchone()
    if not row:
        store.close()
        raise ValueError(f"未找到绑定到 {prof} 的业务轨道")
    return store.for_track(row["id"])


def scheduler_store():
    prof = setup.profile()
    if prof != "default" and not setup.is_worker_profile(prof):
        raise ValueError("此操作需要 default 或 proactive Profile")
    store = Store(setup.root_home() / "plugin-data" / setup.PLUGIN)
    if not store.get("initialized") or store.get("worker_profile") != setup.WORKER:
        store.close()
        raise ValueError("请先运行 hermes proactive setup")
    return store


def worker_handler(ctx):
    def work(args, **kwargs):
        from . import hooks, runner, tracks
        try:
            with worker_store(ctx) as store:
                run_id = hooks.bound_run(
                    ctx,
                    store,
                    session_id=kwargs.get("session_id", ""),
                    task_id=kwargs.get("task_id", ""),
                )
                if not run_id:
                    raise ValueError("no admitted foreground session")
                engine = Engine(store, control.policy(store))
                result = tracks.foreground_action(
                    store,
                    engine,
                    run_id,
                    args,
                    lambda text: runner.direct_send(ctx, store, engine, run_id, text),
                )
                return control.json_text(result)
        except (ValueError, KeyError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
    return work


def tool_handler(ctx, name):
    def handler(args, **kwargs):
        try:
            prof = setup.profile()
            if setup.is_worker_profile(prof):
                raise ValueError("proactive Worker 不可修改或调用控制面")
            args = dict(args or {})
            action = args.get("action", "")
            if name == "proactive_manage":
                norm = action.replace("-", "_")
                if norm not in control.ACTIONS:
                    raise ValueError("unsupported user management action")
                if norm in control.TRACK_LIFECYCLE_ACTIONS and prof != "default":
                    raise ValueError("仅主 Agent (default) 可管理业务轨道生命周期")
            with shared_store() as store:
                engine = Engine(store, control.policy(store))
                if name == "proactive_status":
                    result = control.manage(
                        store,
                        engine,
                        "status",
                        **{k: args[k] for k in ("track_id", "track") if k in args},
                    )
                else:
                    result = control.manage(store, engine, **args)
                return control.json_text(result)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
    return handler


def command_handler(ctx):
    def command(raw_args, *, platform="", source=None, **kwargs):
        try:
            prof = setup.profile()
            if setup.is_worker_profile(prof):
                raise ValueError("proactive Worker 不可使用控制指令")
            with shared_store() as store:
                return control.slash(store, Engine(store, control.policy(store)), raw_args)
        except ValueError as exc:
            return str(exc)
    return command


def setup_cli(parser):
    actions = control.control_arguments(parser)
    setup.add_options(actions.add_parser("setup", help="设置专属 proactive Profile"), wizard=True)
    cfg = actions.add_parser("configure", help="更新调度、同步、渠道和预算设置")
    setup.add_options(cfg)
    cfg.add_argument("--track", dest="track_id")
    actions.add_parser("tick", help="执行一次心跳")
    wake = actions.add_parser("wake-now", help="调试：立即强制触发一次主动研究")
    wake.add_argument("--track", dest="track_id")
    actions.add_parser("run", help="运行独立调度器")
    actions.add_parser("execute-run", help="执行已获准的内务任务")


def cli(ctx, args):
    from . import runner
    if args.action == "execute-run":
        with worker_store(ctx) as store:
            runner.execute(ctx, store)
        return
    if args.action in ("tick", "run", "wake-now"):
        with scheduler_store() as store:
            runner.run_loop(
                ctx,
                store,
                once=args.action != "run",
                force=args.action == "wake-now",
                track_id=getattr(args, "track_id", None),
            )
        return
    read_only = args.action in ("status", "note") and setup.is_worker_profile(setup.profile())
    with (worker_store(ctx) if read_only else user_store(ctx)) as store:
        track_id = getattr(args, "track_id", None)
        if track_id and args.action == "configure":
            store = store.for_track(track_id)
        engine = Engine(store, control.policy(store))
        if args.action == "setup":
            result = setup.run(store, engine, args)
        elif args.action == "configure":
            result = control.update_config(store, engine, setup.options(args))
        else:
            result = control.parsed_control(store, engine, args)
        print(control.json_text(result))
