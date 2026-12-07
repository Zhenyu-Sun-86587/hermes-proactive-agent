"""Deterministic default controls shared by slash commands, CLI and tools."""
import argparse
import json
import shlex
from dataclasses import asdict
from datetime import datetime
from time import time

from . import setup, memory_sync, outbox
from .store import ACTIVE_LIMIT, IDEA_LIMIT


def _schema(name, description, properties, required=()):
    return {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": list(required),
        "additionalProperties": False}}


STATUS_SCHEMA = _schema(
    "proactive_status",
    "查看主动研究系统完整状态：各成员压力值、预计下次运行时间、Token 预算与配速、推送渠道、活跃事项、用户责任、Ideas 灵感看板、RSS 源与最近运行记录。",
    {},
)
ACTIONS = (
    "assign", "note", "wake_now", "stop", "pause", "resume",
    "pause_item", "resume_item", "cancel", "complete",
    "add_idea", "delete_idea", "update_idea", "promote_idea",
    "source", "add_source", "update_source", "delete_source",
    "budget", "push_sync", "export_since", "memory_read", "memory_write", "inherit_memory",
)
MANAGE_SCHEMA = _schema(
    "proactive_manage",
    "仅在当前用户明确要求时操作主动研究系统：交办/暂停/恢复/完成/取消事项、读取事项研究笔记(note)、管理 Ideas 灵感看板(add_idea/update_idea/promote_idea/delete_idea)、管理与增删改 RSS 源(source/add_source/update_source/delete_source)、调整 Token 预算(budget)、调试触发一次主动研究(wake_now)及暂停/恢复/停止调度。闲聊不是委托。已授权的 Cron 可用 push_sync 投递摘要、export_since 导出增量。memory_read 读取清单、文件或 facts，memory_write 写入指定文件，inherit_memory 显式继承 default 快照。",
    {"action": {"type": "string", "enum": list(ACTIONS)},
     **{k: {"type": "string"} for k in ("summary", "source", "content", "mode", "query", "url")},
     **{k: {"type": ["number", "string"]} for k in ("since", "last_user_active_at")},
     "ack": {"type": "boolean"}, "limit": {"type": "integer"},
     "title": {"type": "string"}, "item_id": {"type": "integer"},
     "idea_id": {"type": "integer"}, "text": {"type": "string"}, "name": {"type": "string"},
     "enabled": {"type": "boolean"}, "high": {"type": "boolean"}, "broad": {"type": "boolean"},
     "is_user_responsibility": {"type": "boolean"},
     **{k: {"type": "integer"} for k in ("cycle_tokens", "run_tokens", "reserve_tokens")},
     "deadline": {"type": "string", "description": "ISO 8601 with timezone"},
     **{name: {"type": "array", "items": {"type": "string"}}
        for name in ("keywords", "tags", "rss_sources", "exclude_keywords", "topics", "ideas", "memory_notes")}}, ["action"])


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def policy(store):
    from .engine import Policy
    return Policy(**store.get("policy", {}))


def update_config(store, engine, values):
    from .engine import Policy
    with store.transaction():
        before = store.db.total_changes
        current_policy = store.get("policy", {})
        settings = {**current_policy, **values.get("policy", {})}
        Policy(**settings)
        delivery = values.get("delivery", {})
        if delivery:
            setup.validate_delivery(store.data_dir.parents[1],
                                    delivery.get("delivery_target", store.get("delivery_target")),
                                    delivery.get("dry_run", store.get("dry_run", True)))
        interval_changed = False
        if "tick_seconds" in values:
            if values["tick_seconds"] < 1:
                raise ValueError("tick_seconds must be positive")
            if values["tick_seconds"] != store.get("tick_seconds", 60):
                store.set("tick_seconds", values["tick_seconds"])
                interval_changed = True
        for name, enabled in values.get("sources", {}).items():
            engine.toggle_source(name, enabled)
        for key, value in delivery.items():
            default = None if key == "delivery_target" else True
            if value != store.get(key, default):
                store.set(key, value)
        if settings != current_policy:
            store.set("policy", settings)
        if store.db.total_changes != before:
            store.set("generation", store.get("generation") + 1)
            store.log("config.updated", {"fields": list(values)})
    if interval_changed:
        from .gateway_loop import request_tick
        request_tick(store)
    return {"ok": True}


def state(store, engine, now=None):
    from .gateway_loop import gateway_active
    from .tracks import read_digest
    now = time() if now is None else now
    with store.transaction(read_only=True):
        board = store.status()
        snap = engine.snapshot(now)
        timers = snap["timers"]
        kinds = {str(r["id"]): "responsibility" if r["is_user_responsibility"] else "exploration"
                 for r in board["active"]}
        labels = engine.member_labels()
        pressure = {key: {**p, "label": labels[key], "kind": kinds.get(key, "motive")}
                    for key, p in snap["pressure"].items()}
        target = store.get("delivery_target")
        sent = store.db.execute("SELECT count(*) FROM deliveries WHERE at>?", (now - 86400,)).fetchone()[0]
        next_quota_release_at = None
        if engine.policy.max_messages > 0 and sent >= engine.policy.max_messages:
            oldest = store.db.execute(
                "SELECT at FROM deliveries WHERE at>? ORDER BY at ASC LIMIT 1 OFFSET ?",
                (now - 86400, sent - engine.policy.max_messages),
            ).fetchone()
            if oldest:
                next_quota_release_at = oldest[0] + 86400
        last_sent = store.db.execute("SELECT max(at) FROM deliveries").fetchone()[0]
        next_spacing_at = (
            last_sent + outbox.MIN_DELIVERY_INTERVAL
            if last_sent is not None and now - last_sent < outbox.MIN_DELIVERY_INTERVAL
            else None
        )
        queue = {
            r["status"]: r["count"]
            for r in store.db.execute(
                "SELECT status, count(*) AS count FROM outbox "
                "WHERE target=? AND NOT (status='pending' AND report_through IS NULL AND created_at<?) "
                "GROUP BY status",
                (target, now - outbox.STALE_OUTBOX_TTL),
            )
        }
        return {
            "setup": {"initialized": store.get("initialized", False), "worker_profile": setup.WORKER,
                      **setup.default_route_info(store.data_dir.parents[1])},
            "last_memory_inherit_at": store.get("last_memory_inherit_at"),
            "sync_inbox": memory_sync.summary(store),
            "runtime": {"paused": board["paused"], "quiet_active": engine._quiet(now),
                        "running_run_id": snap["running"], "gateway_loop_active": gateway_active(store),
                        "generation": board["generation"], "mode": engine.policy.mode, "now": now},
            "schedule": engine.schedule_state(now, timers),
            "delivery": {"channel_source": "default", "delivery_target": target,
                         "dry_run": store.get("dry_run", True), "can_send": bool(target and engine.can_send(now)),
                         "sent_last_24h": sent, "max_messages": engine.policy.max_messages,
                         "next_quota_release_at": next_quota_release_at,
                         "next_spacing_at": next_spacing_at,
                         "available_targets": setup.targets(store.data_dir.parents[1]),
                         "queue": queue},
            "budget": snap["budget"], "policy": asdict(engine.policy), "pressure": pressure,
            **{k: board[k] for k in ("active", "waiting", "responsibilities")}, "active_limit": ACTIVE_LIMIT,
            "closed": store.closed_items(),
            "ideas": store.ideas(), "idea_limit": IDEA_LIMIT,
            "sources": engine.source_records(),
            "timers": timers, "digests": {k: read_digest(store, k) for k in ("interests", "knowledge")},
            "recent_runs": [{**dict(r), "targets": json.loads(r["targets"])} for r in store.db.execute(
                """WITH recent AS (
                      SELECT id,track,started,ended,spent,reserved,token_limit,targets,rowid
                      FROM runs ORDER BY started DESC,rowid DESC LIMIT 30
                   )
                   SELECT r.id,r.track,r.started,r.ended,r.spent,r.reserved,r.token_limit,r.targets,
                     json_extract(e.detail,'$.reason') AS reason,
                     json_extract(e.detail,'$.interrupted') AS interrupted
                   FROM recent r LEFT JOIN events e ON e.id=(
                     SELECT id FROM events WHERE kind='run.finished' AND at=r.ended
                       AND json_extract(detail,'$.run')=r.id ORDER BY id DESC LIMIT 1
                   ) ORDER BY r.started DESC,r.rowid DESC""")],
            "recent_events": [{**dict(r), "detail": json.loads(r["detail"])} for r in store.db.execute(
                "SELECT * FROM events ORDER BY at DESC,id DESC LIMIT 50")],
        }


def check_wake_ready(store, engine, now=None):
    now = time() if now is None else now
    if not store.get("initialized"):
        raise ValueError("请先运行 hermes proactive setup 或在面板点击「一键初始化主动调度」")
    if store.get("paused", False):
        raise ValueError("调度已暂停，请先恢复后再触发主动研究")
    if engine.snapshot(now)["running"]:
        raise ValueError("已有主动研究正在执行，请等待完成或先停止当前运行")
    if not engine._allowance("foreground", now):
        raise ValueError("当前周期前台 Token 预算已用尽，请调大预算或等待下个周期")


def manage(store, engine, action, **args):
    action = action.replace("-", "_")
    if action == "push_sync":
        keys = ("summary", "topics", "ideas", "memory_notes", "last_user_active_at", "source")
        return memory_sync.push_sync(store, engine, **{k: args[k] for k in keys if k in args})
    if action == "memory_read":
        keys = ("name", "since", "query", "limit")
        return memory_sync.memory_read(store, **{k: args[k] for k in keys if k in args})
    if action == "memory_write":
        keys = ("name", "content", "mode")
        return memory_sync.memory_write(store, **{k: args[k] for k in keys if k in args})
    if action == "inherit_memory":
        return memory_sync.inherit_memory(store)
    if action == "export_since":
        keys = ("since", "ack")
        return memory_sync.export_since(store, **{k: args[k] for k in keys if k in args})
    if action == "note":
        item_id = args.get("item_id")
        if item_id is None:
            raise ValueError("note requires item_id")
        return {"id": item_id, "title": store.item(item_id)["title"], "note": store.read_note(item_id)}
    if action == "wake_now":
        from .gateway_loop import request_wake
        check_wake_ready(store, engine)
        if request_wake(store):
            return {"queued": True}
        raise ValueError("Gateway 心跳未活跃，请先启动 Gateway 或在终端执行 hermes proactive wake-now")
    if action == "status":
        return state(store, engine)
    if action == "add_idea":
        with store.transaction():
            idea_id = store.add_idea(args.get("text", ""), tags=args.get("tags", ()))
            return {"id": idea_id, "ideas": store.ideas()}
    if action == "update_idea":
        idea = store.update_idea(args.get("idea_id"), text=args.get("text"), tags=args.get("tags"))
        return {"id": idea["id"], "idea": idea}
    if action == "delete_idea":
        store.discard_idea(args.get("idea_id"))
        return {"deleted": True, "id": args["idea_id"]}
    if action == "promote_idea":
        item_id = store.promote_idea(args.get("idea_id"), **{k: args[k] for k in
                                     ("keywords", "rss_sources", "is_user_responsibility") if k in args})
        return {"item_id": item_id, "deleted_idea_id": args["idea_id"]}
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
    if action == "add_source":
        keys = ("high", "broad", "exclude_keywords", "enabled")
        return engine.add_source(args.get("name"), args.get("url"), **{k: args[k] for k in keys if k in args})
    if action == "update_source":
        keys = ("url", "high", "broad", "exclude_keywords", "enabled")
        return engine.update_source(args.get("name"), **{k: args[k] for k in keys if k in args})
    if action == "delete_source":
        return engine.delete_source(args.get("name"))
    if action == "source":
        if not args.get("name") or not isinstance(args.get("enabled"), bool):
            raise ValueError("source requires name and enabled")
        update_config(store, engine, {"sources": {args["name"]: args["enabled"]}})
    elif action == "budget":
        fields = ("cycle_tokens", "run_tokens", "reserve_tokens")
        if not all(k in args for k in fields):
            raise ValueError("budget requires cycle_tokens, run_tokens and reserve_tokens")
        update_config(store, engine, {"policy": {k: args[k] for k in fields}})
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
    for action in ("status", "stop", "pause", "resume", "wake_now"):
        actions.add_parser(action, add_help=False)
    for action in ("pause_item", "resume_item", "complete", "cancel"):
        actions.add_parser(action, add_help=False).add_argument("item_id", type=int)
    actions.add_parser("note", add_help=False).add_argument("item_id", type=int)
    assign = actions.add_parser("assign", add_help=False)
    assign.add_argument("title", nargs="+")
    assign.add_argument("--deadline")
    for arg in ("keywords", "tags", "rss_sources"):
        assign.add_argument("--" + arg.replace("_", "-"), action="append", default=[])
    add = actions.add_parser("add_idea", add_help=False)
    add.add_argument("text")
    add.add_argument("--tags", action="append", default=[])
    update = actions.add_parser("update_idea", add_help=False)
    update.add_argument("idea_id", type=int)
    update.add_argument("--text")
    update.add_argument("--tags", nargs="*")
    actions.add_parser("delete_idea", add_help=False).add_argument("idea_id", type=int)
    promote = actions.add_parser("promote_idea", add_help=False)
    promote.add_argument("idea_id", type=int)
    promote.add_argument("--is-user-responsibility", action="store_true")
    promote.add_argument("--keywords", action="append", default=[])
    promote.add_argument("--rss-sources", action="append", default=[])
    source = actions.add_parser("source", add_help=False)
    source.add_argument("name")
    source.add_argument("switch", choices=("on", "off"))
    add_src = actions.add_parser("add-source", add_help=False)
    add_src.add_argument("name")
    add_src.add_argument("url")
    add_src.add_argument("--high", action="store_true")
    add_src.add_argument("--broad", action=argparse.BooleanOptionalAction, default=True)
    add_src.add_argument("--exclude", dest="exclude_keywords", action="append", default=[])
    add_src.add_argument("--enabled", action=argparse.BooleanOptionalAction, default=True)
    upd_src = actions.add_parser("update-source", add_help=False)
    upd_src.add_argument("name")
    upd_src.add_argument("--url")
    upd_src.add_argument("--high", action=argparse.BooleanOptionalAction, default=None)
    upd_src.add_argument("--broad", action=argparse.BooleanOptionalAction, default=None)
    upd_src.add_argument("--exclude", dest="exclude_keywords", action="append", default=None)
    upd_src.add_argument("--enabled", action=argparse.BooleanOptionalAction, default=None)
    actions.add_parser("delete-source", add_help=False).add_argument("name")
    budget = actions.add_parser("budget", add_help=False)
    for key in ("cycle_tokens", "run_tokens", "reserve_tokens"):
        budget.add_argument(key, type=int)
    actions.add_parser("inherit-memory")
    push = actions.add_parser("push-sync")
    push.add_argument("--summary", required=True)
    push.add_argument("--source", default="cli")
    push.add_argument("--last-user-active-at")
    for option, dest in (("topic", "topics"), ("idea", "ideas"), ("memory-note", "memory_notes")):
        push.add_argument("--"+option, dest=dest, action="append")
    read = actions.add_parser("memory-read")
    read.add_argument("--name")
    read.add_argument("--query")
    read.add_argument("--since")
    read.add_argument("--limit", type=int, default=30)
    write = actions.add_parser("memory-write")
    write.add_argument("--name", required=True)
    write.add_argument("--content", required=True)
    write.add_argument("--mode", choices=["replace", "append"], default="replace")
    export = actions.add_parser("export-since")
    export.add_argument("--since")
    export.add_argument("--ack", action="store_true")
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
