"""Hermes controls on default and the scheduler entry points on proactive."""
import json
from . import setup

from . import control
from .engine import Engine
from .store import Store




def search_result_hook(ctx):
    """Keep web citations and backend provenance within the worker's transcript budget."""
    def transform(*, tool_name, result, **kwargs):
        if tool_name != "web_search" or setup.profile() != setup.WORKER:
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
    if setup.profile() != setup.WORKER:
        raise ValueError("此操作需要 proactive Profile")
    return scheduler_store()


def scheduler_store():
    if setup.profile() not in ("default", setup.WORKER):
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


def tool_handler(ctx, name):
    def handler(args, **kwargs):
        from . import hooks
        try:
            with shared_store() as store:
                if (setup.profile() == setup.WORKER
                        and hooks.bound_run(ctx, store, session_id=kwargs.get("session_id", ""),
                                            task_id=kwargs.get("task_id", ""))):
                    raise ValueError("自主研究运行中不可修改自身控制面")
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
            with shared_store() as store:
                return control.slash(store, Engine(store, control.policy(store)), raw_args)
        except ValueError as exc:
            return str(exc)
    return command


def setup_cli(parser):
    actions = control.control_arguments(parser)
    setup.add_options(actions.add_parser("setup", help="设置专属 proactive Profile"), wizard=True)
    setup.add_options(actions.add_parser("configure", help="更新调度、同步、渠道和预算设置"))
    actions.add_parser("tick", help="执行一次心跳")
    actions.add_parser("wake-now", help="调试：立即强制触发一次主动研究")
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
            runner.run_loop(ctx, store, once=args.action != "run", force=args.action == "wake-now")
        return
    read_only = args.action in ("status", "note") and setup.profile() == setup.WORKER
    with (worker_store(ctx) if read_only else user_store(ctx)) as store:
        engine = Engine(store, control.policy(store))
        if args.action == "setup":
            result = setup.run(store, engine, args)
        elif args.action == "configure":
            result = control.update_config(store, engine, setup.options(args))
        else:
            result = control.parsed_control(store, engine, args)
        print(control.json_text(result))
