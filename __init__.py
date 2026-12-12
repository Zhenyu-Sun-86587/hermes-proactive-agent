"""Hermes plugin entry point. All profile state is resolved at invocation time."""


def register(ctx):
    from . import integration, hooks, setup, gateway_loop
    from .tracks import WORK_SCHEMA
    from .control import MANAGE_SCHEMA, STATUS_SCHEMA

    for schema in (STATUS_SCHEMA, MANAGE_SCHEMA):
        ctx.register_tool(
            name=schema["name"], toolset="proactive", schema=schema,
            handler=integration.tool_handler(ctx, schema["name"]),
            check_fn=lambda: not setup.is_worker_profile(setup.profile()),
        )
    ctx.register_tool(
        name="proactive_work", toolset="proactive_worker", schema=WORK_SCHEMA,
        handler=integration.worker_handler(ctx),
        check_fn=lambda: setup.is_worker_profile(setup.profile()),
    )
    hooks.register(ctx)
    gateway_loop.register(ctx)
    ctx.register_command(
        "proactive_agent", integration.command_handler(ctx), description="管理主动研究、轨道、预算与用户责任",
        args_hint="[status|assign|stop|pause|resume|list-tracks|create-track|pause-track|resume-track|add_idea|source|budget]",
        busy_policy="dispatch",
    )
    ctx.register_cli_command("proactive", "Run or control proactive research",
                             integration.setup_cli, lambda args: integration.cli(ctx, args))
    ctx.register_hook("transform_tool_result", integration.search_result_hook(ctx))
    ctx.register_auxiliary_task("proactive_housekeeping", display_name="Proactive housekeeping",
                                description="Review notes, user interests and activity")
