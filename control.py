"""Deterministic Profile A controls shared by slash commands, CLI and tools."""
import argparse
import json
import shlex
from dataclasses import asdict
from datetime import datetime


def _schema(name, description, properties, required=()):
    return {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": list(required),
        "additionalProperties": False}}


STATUS_SCHEMA = _schema("proactive_status", "查看主动研究压力、预算和未结责任。", {})
ACTIONS = ("assign", "stop", "pause", "resume", "pause_item", "resume_item", "cancel", "complete")
MANAGE_SCHEMA = _schema(
    "proactive_manage", "仅在当前用户明确要求时交办、暂停或取消事项。闲聊不是委托。",
    {"action": {"type": "string", "enum": list(ACTIONS)},
     "title": {"type": "string"}, "item_id": {"type": "integer"},
     "deadline": {"type": "string", "description": "ISO 8601 with timezone"},
     **{name: {"type": "array", "items": {"type": "string"}}
        for name in ("keywords", "tags", "rss_sources")}}, ["action"])


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def policy(store):
    from .engine import Policy
    return Policy(**store.get("policy", {}))


def manage(store, engine, action, **args):
    if action == "status":
        return {**store.status(), "scheduler": engine.snapshot(), "policy": asdict(policy(store)),
                "delivery_target": store.get("delivery_target"), "dry_run": store.get("dry_run", True)}
    if action == "assign":
        deadline = args.get("deadline")
        if deadline:
            value = datetime.fromisoformat(deadline)
            if value.tzinfo is None:
                raise ValueError("deadline requires a time zone, e.g. 2026-12-03T20:00+08:00")
            deadline = value.timestamp()
        item_id = store.create_item(args.get("title", ""), is_user_responsibility=True,
                                    deadline=deadline, keywords=args.get("keywords", ()),
                                    tags=args.get("tags", ()), rss_sources=args.get("rss_sources", ()))
        return {"assigned": item_id}
    if action == "source":
        with store.transaction():
            engine.toggle_source(args["name"], args["enabled"])
            store.control("stop")
            store.log("source_changed", {"name": args["name"], "enabled": args["enabled"]})
    elif action == "budget":
        from .engine import Policy
        limits = {k: args[k] for k in ("cycle_tokens", "run_tokens", "reserve_tokens")}
        if not 0 < limits["reserve_tokens"] <= limits["cycle_tokens"] or limits["run_tokens"] <= 0:
            raise ValueError("require 0 < reserve <= cycle and run > 0")
        with store.transaction():
            settings = {**store.get("policy", {}), **limits}
            Policy(**settings)
            store.set("policy", settings)
            store.control("stop")
            store.log("budget_changed", limits)
    elif action in ACTIONS:
        store.control(action, args.get("item_id"))
    else:
        raise ValueError("unknown proactive action: " + action)
    return {"applied": action}


class CommandParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def control_arguments(parser):
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("status", "stop", "pause", "resume"):
        actions.add_parser(action, add_help=False)
    for action in ("pause_item", "resume_item", "complete", "cancel"):
        actions.add_parser(action, add_help=False).add_argument("item_id", type=int)
    assign = actions.add_parser("assign", add_help=False)
    assign.add_argument("title", nargs="+")
    assign.add_argument("--deadline")
    for arg in ("keywords", "tags", "rss_sources"):
        assign.add_argument("--" + arg.replace("_", "-"), action="append", default=[])
    source = actions.add_parser("source", add_help=False)
    source.add_argument("name")
    source.add_argument("switch", choices=("on", "off"))
    budget = actions.add_parser("budget", add_help=False)
    for key in ("cycle_tokens", "run_tokens", "reserve_tokens"):
        budget.add_argument(key, type=int)
    return actions


def parsed_control(store, engine, args):
    fields = vars(args).copy()
    if fields.get("title"):
        fields["title"] = " ".join(fields["title"])
    if "switch" in fields:
        fields["enabled"] = fields.pop("switch") == "on"
    return manage(store, engine, **fields)


def slash(store, engine, raw):
    parser = CommandParser(prog="/proactive_agent", add_help=False)
    control_arguments(parser)
    if raw.strip() in ("help", "--help", "-h"):
        return parser.format_usage().strip()
    args = parser.parse_args(shlex.split(raw) or ["status"])
    return json_text(parsed_control(store, engine, args))
