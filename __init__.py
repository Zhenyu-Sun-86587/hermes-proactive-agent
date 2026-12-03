"""Hermes plugin entry point. All profile state is resolved at invocation time."""


def register(ctx):
    from . import integration, hooks, setup, gateway_loop
    from .tracks import WORK_SCHEMA
    from .control import MANAGE_SCHEMA, STATUS_SCHEMA

    for schema in (STATUS_SCHEMA, MANAGE_SCHEMA):
        ctx.register_tool(
            name=schema["name"], toolset="proactive", schema=schema,
            handler=integration.tool_handler(ctx, schema["name"]),
            check_fn=lambda: setup.profile() != setup.WORKER,
        )
    ctx.register_tool(
        name="proactive_work", toolset="proactive_worker", schema=WORK_SCHEMA,
        handler=integration.worker_handler(ctx),
        check_fn=lambda: setup.profile() == setup.WORKER,
    )
    hooks.register(ctx)
    gateway_loop.register(ctx)
    ctx.register_command(
        "proactive_agent", integration.command_handler(ctx), description="管理主动研究、预算与用户责任",
        args_hint="[status|assign|stop|pause|resume|add_idea|update_idea|delete_idea|promote_idea|source|budget]",
        busy_policy="dispatch",
    )
    ctx.register_cli_command("proactive", "Run or control proactive research",
                             integration.setup_cli, lambda args: integration.cli(ctx, args))
    ctx.register_hook("pre_llm_call", integration.turn_hook(ctx))
    ctx.register_hook("post_gateway_admission", integration.admission_hook(ctx))
    ctx.register_hook("transform_tool_result", integration.search_result_hook(ctx))
    ctx.register_auxiliary_task("proactive_housekeeping", display_name="Proactive housekeeping",
                                description="Review notes, user interests and activity")
