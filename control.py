"""Deterministic default controls shared by slash commands, CLI and tools."""
import argparse
import json
import re
import shlex
from dataclasses import asdict
from datetime import datetime
from time import time

from . import setup, memory_sync, outbox
from .engine import MOTIVES, Policy, effective_delivery_mode, track_policy
from .store import ACTIVE_LIMIT, IDEA_LIMIT, MissingRecord

_TRACK_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_RESERVED_TRACK_IDS = {"general", "housekeeping", "default", "proactive", "all"}

TRACK_LIFECYCLE_ACTIONS = frozenset({
    "create_track", "update_track", "pause_track", "resume_track",
    "archive_track", "unarchive_track", "delete_track",
})


def _schema(name, description, properties, required=()):
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    }


STATUS_SCHEMA = _schema(
    "proactive_status",
    "查看主动研究系统完整状态：轨道列表、各成员压力值、预计下次运行时间、Token 预算与配速、推送渠道、活跃事项、用户责任、研究发现(findings)、Ideas 灵感看板、RSS 源与最近运行记录。可传 track_id 查看指定业务轨道。",
    {"track_id": {"type": "string"}, "track": {"type": "string"}},
)
ACTIONS = (
    "assign", "note", "wake_now", "wake_track", "stop", "pause", "resume",
    "pause_item", "resume_item", "cancel", "complete",
    "add_idea", "delete_idea", "update_idea", "promote_idea",
    "source", "add_source", "update_source", "delete_source",
    "budget", "push_sync", "export_since", "ack_export",
    "memory_read", "memory_write", "inherit_memory",
    "list_tracks", "create_track", "update_track",
    "pause_track", "resume_track", "archive_track", "unarchive_track", "delete_track",
)
MANAGE_SCHEMA = _schema(
    "proactive_manage",
    "仅在当前用户明确要求时操作主动研究系统：交办/暂停/恢复/完成/取消事项、读取事项研究笔记(note)、管理 Ideas 灵感看板、管理 RSS 源、调整预算、触发唤醒(wake_now/wake_track)、暂停/恢复/停止调度，以及创建/更新/暂停/恢复/归档自定义业务轨道(create_track/update_track/pause_track/resume_track/archive_track/unarchive_track/list_tracks)。支持通过 track_id 指定业务轨道，并支持 push_sync(幂等 event_id/origin)、export_since(多 consumer 游标) 与 ack_export。",
    {
        "action": {"type": "string", "enum": list(ACTIONS)},
        **{
            k: {"type": "string"}
            for k in (
                "track_id", "track", "id", "display_name", "purpose", "guidance",
                "model", "provider", "system_prompt",
                "summary", "source", "source_kind", "event_id", "idempotency_key",
                "consumer", "content", "mode", "query", "url",
            )
        },
        **{k: {"type": ["number", "string"]} for k in ("since", "last_user_active_at")},
        "ack": {"type": "boolean"},
        "cursor": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer"},
        "title": {"type": "string"},
        "item_id": {"type": "integer"},
        "idea_id": {"type": "integer"},
        "text": {"type": "string"},
        "name": {"type": "string"},
        "enabled": {"type": "boolean"},
        "high": {"type": "boolean"},
        "broad": {"type": "boolean"},
        "is_user_responsibility": {"type": "boolean"},
        **{k: {"type": "integer"} for k in ("cycle_tokens", "run_tokens", "reserve_tokens")},
        "deadline": {"type": "string", "description": "ISO 8601 with timezone"},
        "origin": {"type": "object"},
        "policy": {"type": "object"},
        **{
            name: {"type": "array", "items": {"type": "string"}}
            for name in ("keywords", "tags", "rss_sources", "exclude_keywords", "topics", "ideas", "memory_notes", "motives")
        },
    },
    ["action"],
)


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def policy(store):
    return track_policy(store)


def _resolve_track(store, track_id=None, track=None):
    if track_id is not None and track is not None and track != track_id:
        raise ValueError("track and track_id disagree")
    value = track if track_id is None else track_id
    return store.track_id if not value else value.strip()


def _track_dict(store, row, now):
    from .engine import Engine

    kind = row["kind"]
    if kind == "business":
        tstore = store.for_track(row["id"])
        tpol = policy(tstore)
        budget = Engine(tstore, tpol)._budget(now)
        pol_dict = asdict(tpol)
    else:
        # Built-in maintenance service view aggregates housekeeping spend across tracks.
        origin = store.get("origin") or now
        cycle = int((now - origin) // 86400)
        hk_spent = store.db.execute(
            "SELECT coalesce(sum(spent),0) FROM runs WHERE track='housekeeping' AND cycle=?",
            (cycle,),
        ).fetchone()[0]
        total_reserve = 0
        for b in store.db.execute("SELECT id FROM tracks WHERE kind='business' AND deleted_at IS NULL"):
            total_reserve += policy(store.for_track(b["id"])).reserve_tokens
        pol_dict = {"mode": "maintenance", "delivery_mode": "inherit", "cycle_tokens": total_reserve}
        budget = {
            "cycle_tokens": total_reserve,
            "spent": hk_spent,
            "reserve_tokens": total_reserve,
            "run_tokens": total_reserve,
            "pacing": 1.0,
            "reserved_for_housekeeping": max(0, total_reserve - hk_spent),
        }
    return {
        "id": row["id"],
        "display_name": row["display_name"],
        "kind": kind,
        "builtin": bool(row["builtin"]),
        "enabled": bool(row["enabled"]),
        "paused": bool(row["paused"]),
        "worker_profile": row["worker_profile"],
        "worker_state": row["worker_state"],
        "purpose": row["purpose"],
        "guidance": row["guidance"],
        "motives": json.loads(row["motives_json"]),
        "policy": pol_dict,
        "generation": row["generation"],
        "model": row["model"],
        "provider": row["provider"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "deleted_at": row["deleted_at"],
        "budget": budget,
    }


def list_tracks(store, now=None):
    now = time() if now is None else now
    rows = store.db.execute(
        "SELECT * FROM tracks ORDER BY builtin DESC, (kind!='business'), created_at ASC, id ASC"
    ).fetchall()
    return [_track_dict(store, row, now) for row in rows]


def _validate_motives(motives):
    if motives is None:
        return []
    if not isinstance(motives, (list, tuple)) or not all(isinstance(m, str) for m in motives):
        raise ValueError("motives must be a list of strings")
    cleaned = []
    for raw in motives:
        m = raw.strip().lower()
        if not m:
            continue
        if m not in MOTIVES:
            raise ValueError(f"unknown motive: {m}")
        if m not in cleaned:
            cleaned.append(m)
    return cleaned


def _merge_track_policy(store, base_policy, patch, *, is_general):
    general_raw = json.loads(store.track("general")["policy_json"])
    merged = dict(base_policy)
    if not is_general:
        for key in ("timezone", "quiet_start", "quiet_end"):
            if key not in merged and key in general_raw:
                merged[key] = general_raw[key]
        merged.setdefault("delivery_mode", "disabled")
        merged.setdefault("period_report", False)
    if patch:
        if not isinstance(patch, dict):
            raise ValueError("policy must be an object")
        allowed = set(Policy.__dataclass_fields__)
        unknown = set(patch) - allowed
        if unknown:
            raise ValueError(f"unknown policy fields: {sorted(unknown)}")
        merged.update(patch)
    validated = Policy(**merged)
    return asdict(validated), validated


def create_track(
    store,
    *,
    id,
    display_name,
    purpose="",
    guidance="",
    motives=(),
    policy_config=None,
    model=None,
    provider=None,
    system_prompt=None,
):
    if not isinstance(id, str) or not _TRACK_ID_RE.fullmatch(id.strip()):
        raise ValueError("轨道 ID 须为 2~32 位小写字母开头，仅含小写字母/数字/-/_")
    tid = id.strip()
    if tid in _RESERVED_TRACK_IDS:
        raise ValueError(f"轨道 ID '{tid}' 为系统保留名称")
    if not isinstance(display_name, str) or not display_name.strip() or len(display_name.strip()) > 64:
        raise ValueError("轨道名称必填且不超过 64 字符")
    display_name = display_name.strip()
    purpose = (purpose or "").strip()[:1000]
    guidance = (guidance or "").strip()[:4000]
    motive_list = _validate_motives(motives)
    pol_dict, _ = _merge_track_policy(store, {}, policy_config or {}, is_general=False)
    worker_name = f"{setup.WORKER}-{tid}"
    root = store.data_dir.parents[1]

    with store.transaction():
        if store.db.execute("SELECT 1 FROM tracks WHERE id=?", (tid,)).fetchone():
            raise ValueError(f"轨道已存在: {tid}")
        now = time()
        setup.provision_worker(
            root, worker_name, model=model or None, provider=provider or None, system_prompt=system_prompt
        )
        store.db.execute(
            "INSERT INTO tracks(id,display_name,kind,builtin,enabled,paused,worker_profile,worker_state,"
            "purpose,guidance,motives_json,policy_json,generation,model,provider,created_at,updated_at) "
            "VALUES(?,?,'business',0,1,0,?,'ready',?,?,?,?,0,?,?,?,?)",
            (
                tid,
                display_name,
                worker_name,
                purpose,
                guidance,
                json.dumps(motive_list),
                json.dumps(pol_dict),
                model or None,
                provider or None,
                now,
                now,
            ),
        )
        for m in motive_list:
            store.db.execute("INSERT OR IGNORE INTO motives(track_id,name) VALUES(?,?)", (tid, m))
        tstore = store.for_track(tid)
        tstore.track_dir.mkdir(parents=True, exist_ok=True)
        origin = store.get("origin")
        if origin is None:
            origin = now
            store.set("origin", origin)
        tstore.set("pressure_at", now)
        tstore.set("tick_at", now)
        tstore.set("maintenance_cycle", int((now - origin) // 86400))
        store.for_track("general").log(
            "track.created",
            {"track_id": tid, "worker_profile": worker_name, "delivery_mode": pol_dict["delivery_mode"]},
            now,
        )
        row = store.track(tid)
        return _track_dict(store, row, now)


def update_track(
    store,
    track_id,
    *,
    display_name=None,
    purpose=None,
    guidance=None,
    motives=None,
    policy_config=None,
    model=None,
    provider=None,
    system_prompt=None,
    model_set=False,
    provider_set=False,
):
    with store.transaction():
        row = store.track(track_id)
        if row["kind"] != "business":
            raise ValueError("housekeeping 维护服务不可编辑")
        now = time()
        is_general = track_id == "general"
        new_display = row["display_name"]
        if display_name is not None:
            if not isinstance(display_name, str) or not display_name.strip() or len(display_name.strip()) > 64:
                raise ValueError("轨道名称必填且不超过 64 字符")
            new_display = display_name.strip()
        new_purpose = row["purpose"] if purpose is None else purpose.strip()[:1000]
        new_guidance = row["guidance"] if guidance is None else guidance.strip()[:4000]
        new_motives = json.loads(row["motives_json"])
        if motives is not None:
            new_motives = list(MOTIVES) if is_general else _validate_motives(motives)
        current_pol = json.loads(row["policy_json"])
        new_pol_dict, new_pol = _merge_track_policy(store, current_pol, policy_config or {}, is_general=is_general)
        new_model = model if model_set else row["model"]
        new_provider = provider if provider_set else row["provider"]

        if model_set or provider_set or system_prompt is not None:
            setup.provision_worker(
                store.data_dir.parents[1],
                row["worker_profile"],
                model=new_model or None,
                provider=new_provider or None,
                system_prompt=system_prompt,
            )

        store.db.execute(
            "UPDATE tracks SET display_name=?,purpose=?,guidance=?,motives_json=?,policy_json=?,"
            "model=?,provider=?,updated_at=?,generation=generation+1 WHERE id=?",
            (
                new_display,
                new_purpose,
                new_guidance,
                json.dumps(new_motives),
                json.dumps(new_pol_dict),
                new_model or None,
                new_provider or None,
                now,
                track_id,
            ),
        )
        if is_general:
            store.set("generation", store.get("generation", 0) + 1)
        if motives is not None and not is_general:
            existing = {
                r[0] for r in store.db.execute("SELECT name FROM motives WHERE track_id=?", (track_id,))
            }
            for m in set(new_motives) - existing:
                store.db.execute("INSERT OR IGNORE INTO motives(track_id,name) VALUES(?,?)", (track_id, m))
            for m in existing - set(new_motives):
                store.db.execute("DELETE FROM motives WHERE track_id=? AND name=?", (track_id, m))
        if effective_delivery_mode(store.for_track(track_id), new_pol) == "silent":
            outbox.suppress_track(store, track_id, "silent", now=now)
        store.for_track(track_id).log("track.updated", {"track_id": track_id}, now)
        return _track_dict(store, store.track(track_id), now)


def pause_track(store, track_id):
    with store.transaction():
        row = store.track(track_id)
        if row["kind"] != "business":
            raise ValueError("housekeeping 维护服务不可单独暂停")
        if row["deleted_at"] is not None:
            raise ValueError("已归档轨道不可暂停")
        now = time()
        store.db.execute(
            "UPDATE tracks SET paused=1,updated_at=?,generation=generation+1 WHERE id=?",
            (now, track_id),
        )
        store.db.execute("DELETE FROM wake_requests WHERE track_id=?", (track_id,))
        store.for_track(track_id).log("track.paused", {"track_id": track_id}, now)
        return _track_dict(store, store.track(track_id), now)


def resume_track(store, track_id):
    with store.transaction():
        row = store.track(track_id)
        if row["kind"] != "business":
            raise ValueError("housekeeping 维护服务不可单独恢复")
        if row["deleted_at"] is not None:
            raise ValueError("已归档轨道请先恢复归档")
        now = time()
        store.db.execute(
            "UPDATE tracks SET paused=0,updated_at=?,generation=generation+1 WHERE id=?",
            (now, track_id),
        )
        tstore = store.for_track(track_id)
        tstore.set("track_resumed_at", now)
        tstore.log("track.resumed", {"track_id": track_id}, now)
        return _track_dict(store, store.track(track_id), now)


def archive_track(store, track_id):
    with store.transaction():
        row = store.track(track_id)
        if row["builtin"]:
            raise ValueError("内置轨道不可归档或删除")
        if row["deleted_at"] is not None:
            return _track_dict(store, row, time())
        now = time()
        store.db.execute(
            "UPDATE tracks SET enabled=0,paused=1,deleted_at=?,updated_at=?,generation=generation+1 WHERE id=?",
            (now, now, track_id),
        )
        store.db.execute("DELETE FROM wake_requests WHERE track_id=?", (track_id,))
        outbox.suppress_track(store, track_id, "archived", now=now)
        store.for_track(track_id).log("track.archived", {"track_id": track_id}, now)
        return _track_dict(store, store.track(track_id), now)


def unarchive_track(store, track_id):
    with store.transaction():
        row = store.track(track_id)
        if row["builtin"]:
            raise ValueError("内置轨道无需恢复归档")
        now = time()
        setup.provision_worker(
            store.data_dir.parents[1],
            row["worker_profile"],
            model=row["model"],
            provider=row["provider"],
        )
        store.db.execute(
            "UPDATE tracks SET enabled=1,paused=0,deleted_at=NULL,updated_at=?,generation=generation+1 WHERE id=?",
            (now, track_id),
        )
        tstore = store.for_track(track_id)
        tstore.set("track_resumed_at", now)
        tstore.log("track.unarchived", {"track_id": track_id}, now)
        return _track_dict(store, store.track(track_id), now)


def update_config(store, engine, values):
    with store.transaction():
        before = store.db.total_changes
        is_general = store.track_id == "general"
        current_policy = store.get("policy", {})
        pol_patch = values.get("policy", {})
        settings_dict, validated = _merge_track_policy(store, current_policy, pol_patch, is_general=is_general)
        delivery = values.get("delivery", {})
        if delivery:
            if not is_general:
                raise ValueError("全局投递目标仅可在 general 轨道修改")
            setup.validate_delivery(
                store.data_dir.parents[1],
                delivery.get("delivery_target", store.get("delivery_target")),
                delivery.get("dry_run", store.get("dry_run", True)),
            )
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
        if pol_patch:
            merged_store = {**current_policy, **pol_patch}
            if merged_store != current_policy:
                store.set("policy", merged_store)
                if effective_delivery_mode(store, validated) == "silent":
                    outbox.suppress_track(store, store.track_id, "silent")
        if store.db.total_changes != before:
            store.invalidate()
            store.log("config.updated", {"fields": list(values), "track_id": store.track_id})
    if interval_changed:
        from .gateway_loop import request_tick

        request_tick(store)
    return {"ok": True}


def state(store, engine, now=None):
    from .gateway_loop import gateway_active
    from .tracks import read_digest

    now = time() if now is None else now
    tid = store.track_id
    with store.transaction(read_only=True):
        track_row = store.track(tid)
        board = store.status()
        snap = engine.snapshot(now)
        timers = snap["timers"]
        kinds = {
            str(r["id"]): "responsibility" if r["is_user_responsibility"] else "exploration"
            for r in board["active"]
        }
        labels = engine.member_labels()
        pressure = {
            key: {**p, "label": labels[key], "kind": kinds.get(key, "motive")}
            for key, p in snap["pressure"].items()
        }
        target = store.get("delivery_target")
        sent = store.db.execute(
            "SELECT count(*) FROM deliveries WHERE track_id=? AND at>?", (tid, now - 86400)
        ).fetchone()[0]
        next_quota_release_at = None
        if engine.policy.max_messages > 0 and sent >= engine.policy.max_messages:
            oldest = store.db.execute(
                "SELECT at FROM deliveries WHERE track_id=? AND at>? ORDER BY at ASC LIMIT 1 OFFSET ?",
                (tid, now - 86400, sent - engine.policy.max_messages),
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
                "WHERE target=? AND track_id=? AND NOT (status='pending' AND report_through IS NULL AND created_at<?) "
                "GROUP BY status",
                (target, tid, now - outbox.STALE_OUTBOX_TTL),
            )
        }
        dmode = effective_delivery_mode(store, engine.policy)
        # Observability health metrics (7d window)
        cutoff_7d = now - 7 * 86400
        fg_runs_7d = store.db.execute(
            "SELECT id, started, targets FROM runs WHERE track_id=? AND track='foreground' AND started>=? ORDER BY started DESC",
            (tid, cutoff_7d),
        ).fetchall()
        empty_target_runs_7d = sum(1 for r in fg_runs_7d if not json.loads(r["targets"]))
        no_output_runs_7d = 0
        for r in fg_runs_7d:
            has_out = store.db.execute(
                "SELECT 1 FROM events WHERE track_id=? AND json_extract(detail,'$.run')=? "
                "AND (kind IN ('delivery.sent','delivery.queued') "
                "OR (kind='foreground_action' AND json_extract(detail,'$.finding') IS NOT NULL)) LIMIT 1",
                (tid, r["id"]),
            ).fetchone()
            if not has_out:
                no_output_runs_7d += 1
        motive_stats = {}
        origin_ts = store.get("origin") or now
        for m in MOTIVES:
            last_t = store.db.execute(
                "SELECT max(started) FROM runs WHERE track_id=? AND track='foreground' AND targets LIKE ?",
                (tid, f'%"{m}"%'),
            ).fetchone()[0]
            last_d = store.db.execute(
                "SELECT max(d.at) FROM deliveries d JOIN runs r ON r.id=d.run_id "
                "WHERE d.track_id=? AND r.targets LIKE ?",
                (tid, f'%"{m}"%'),
            ).fetchone()[0]
            missed = 0
            for r in fg_runs_7d:
                if m in json.loads(r["targets"]):
                    break
                missed += 1
            motive_stats[m] = {
                "last_targeted_at": last_t,
                "last_delivered_at": last_d,
                "hours_since_targeted": round(max(0.0, (now - (last_t if last_t is not None else origin_ts)) / 3600), 1),
                "missed_runs": missed,
            }
        return {
            "track_id": tid,
            "tracks": list_tracks(store, now),
            "health": {
                "motive_stats": motive_stats,
                "empty_target_runs_7d": empty_target_runs_7d,
                "no_output_run_ratio_7d": round(no_output_runs_7d / len(fg_runs_7d), 3) if fg_runs_7d else 0.0,
            },
            "setup": {
                "initialized": store.get("initialized", False),
                "worker_profile": store.worker_profile,
                **setup.default_route_info(store.data_dir.parents[1], store.worker_profile),
            },
            "last_memory_inherit_at": store.get("last_memory_inherit_at"),
            "sync_inbox": memory_sync.summary(store),
            "runtime": {
                "paused": board["paused"],
                "track_paused": bool(track_row["paused"] or not track_row["enabled"]),
                "quiet_active": engine._quiet(now),
                "running_run_id": snap["running"],
                "gateway_loop_active": gateway_active(store),
                "generation": board["generation"],
                "track_generation": track_row["generation"],
                "mode": engine.policy.mode,
                "now": now,
            },
            "schedule": engine.schedule_state(now, timers),
            "delivery": {
                "channel_source": "default",
                "delivery_target": target,
                "dry_run": store.get("dry_run", True),
                "delivery_mode": dmode,
                "can_send": bool(target and dmode == "live" and engine.can_send(now)),
                "sent_last_24h": sent,
                "max_messages": engine.policy.max_messages,
                "next_quota_release_at": next_quota_release_at,
                "next_spacing_at": next_spacing_at,
                "available_targets": setup.targets(store.data_dir.parents[1]),
                "queue": queue,
            },
            "budget": snap["budget"],
            "policy": asdict(engine.policy),
            "pressure": pressure,
            **{k: board[k] for k in ("active", "waiting", "responsibilities")},
            "active_limit": engine.policy.active_limit,
            "closed": store.closed_items(),
            "ideas": store.ideas(),
            "idea_limit": engine.policy.idea_limit,
            "findings": store.findings(50),
            "sources": engine.source_records(),
            "timers": timers,
            "digests": {k: read_digest(store, k) for k in ("interests", "knowledge")},
            "recent_runs": [
                {**dict(r), "targets": json.loads(r["targets"])}
                for r in store.db.execute(
                    """WITH recent AS (
                          SELECT id,track,track_id,worker_profile,started,ended,spent,reserved,token_limit,targets,rowid
                          FROM runs WHERE track_id=? ORDER BY started DESC,rowid DESC LIMIT 30
                       )
                       SELECT r.id,r.track,r.track_id,r.worker_profile,r.started,r.ended,r.spent,r.reserved,r.token_limit,r.targets,
                         json_extract(e.detail,'$.reason') AS reason,
                         json_extract(e.detail,'$.interrupted') AS interrupted
                       FROM recent r LEFT JOIN events e ON e.id=(
                         SELECT id FROM events WHERE track_id=r.track_id AND kind='run.finished' AND at=r.ended
                           AND json_extract(detail,'$.run')=r.id ORDER BY id DESC LIMIT 1
                       ) ORDER BY r.started DESC,r.rowid DESC""",
                    (tid,),
                )
            ],
            "recent_events": [
                {**dict(r), "detail": json.loads(r["detail"])}
                for r in store.db.execute(
                    "SELECT * FROM events WHERE track_id=? ORDER BY at DESC,id DESC LIMIT 50",
                    (tid,),
                )
            ],
        }


def check_wake_ready(store, engine, now=None):
    now = time() if now is None else now
    if not store.get("initialized"):
        raise ValueError("请先运行 hermes proactive setup 或在面板点击「一键初始化主动调度」")
    if store.get("paused", False):
        raise ValueError("调度已暂停，请先恢复后再触发主动研究")
    if store.is_paused():
        raise ValueError(f"轨道 {store.track_id} 已暂停或归档，请先恢复后再唤醒")
    if engine.snapshot(now)["running"]:
        raise ValueError("已有主动研究正在执行，请等待完成或先停止当前运行")
    if not engine._allowance("foreground", now):
        raise ValueError("当前周期前台 Token 预算已用尽，请调大预算或等待下个周期")


def manage(store, engine, action, **args):
    action = action.replace("-", "_")
    if action == "list_tracks":
        return {"tracks": list_tracks(store)}
    if action == "create_track":
        tid = args.get("id") or args.get("track_id") or args.get("track")
        return create_track(
            store,
            id=tid,
            display_name=args.get("display_name") or "",
            purpose=args.get("purpose", ""),
            guidance=args.get("guidance", ""),
            motives=args.get("motives") or (),
            policy_config=args.get("policy"),
            model=args.get("model"),
            provider=args.get("provider"),
            system_prompt=args.get("system_prompt"),
        )
    if action == "update_track":
        tid = _resolve_track(store, args.get("track_id") or args.get("id"), args.get("track"))
        return update_track(
            store,
            tid,
            display_name=args.get("display_name"),
            purpose=args.get("purpose"),
            guidance=args.get("guidance"),
            motives=args.get("motives"),
            policy_config=args.get("policy"),
            model=args.get("model"),
            provider=args.get("provider"),
            system_prompt=args.get("system_prompt"),
            model_set="model" in args,
            provider_set="provider" in args,
        )
    if action == "pause_track":
        tid = _resolve_track(store, args.get("track_id") or args.get("id"), args.get("track"))
        return pause_track(store, tid)
    if action == "resume_track":
        tid = _resolve_track(store, args.get("track_id") or args.get("id"), args.get("track"))
        return resume_track(store, tid)
    if action in ("archive_track", "delete_track"):
        tid = _resolve_track(store, args.get("track_id") or args.get("id"), args.get("track"))
        return archive_track(store, tid)
    if action == "unarchive_track":
        tid = _resolve_track(store, args.get("track_id") or args.get("id"), args.get("track"))
        return unarchive_track(store, tid)

    if action == "push_sync":
        keys = (
            "summary", "topics", "ideas", "memory_notes", "last_user_active_at", "source",
            "track_id", "track", "idempotency_key", "origin", "source_kind", "event_id",
        )
        return memory_sync.push_sync(store, engine, **{k: args[k] for k in keys if k in args})
    if action == "export_since":
        keys = ("since", "ack", "track_id", "track", "consumer", "cursor", "limit")
        return memory_sync.export_since(store, **{k: args[k] for k in keys if k in args})
    if action == "ack_export":
        keys = ("consumer", "track_id", "track", "cursor")
        return memory_sync.ack_export(store, **{k: args[k] for k in keys if k in args})

    # Scope subsequent actions to target track when track/track_id is specified.
    scope = _resolve_track(store, args.get("track_id"), args.get("track"))
    if scope != store.track_id:
        store = store.for_track(scope)
        engine = engine.for_track(scope)

    if action == "memory_read":
        keys = ("name", "since", "query", "limit")
        return memory_sync.memory_read(store, **{k: args[k] for k in keys if k in args})
    if action == "memory_write":
        keys = ("name", "content", "mode")
        return memory_sync.memory_write(store, **{k: args[k] for k in keys if k in args})
    if action == "inherit_memory":
        return memory_sync.inherit_memory(store)
    if action == "note":
        item_id = args.get("item_id")
        if item_id is None:
            raise ValueError("note requires item_id")
        return {"id": item_id, "title": store.item(item_id)["title"], "note": store.read_note(item_id)}
    if action in ("wake_now", "wake_track"):
        from .gateway_loop import request_wake

        check_wake_ready(store, engine)
        if request_wake(store, track_id=store.track_id):
            return {"queued": True} if store.track_id == "general" else {"queued": True, "track_id": store.track_id}
        raise ValueError("Gateway 心跳未活跃，请先启动 Gateway 或在终端执行 hermes proactive wake-now")
    if action == "status":
        return state(store, engine)
    if action == "add_idea":
        with store.transaction():
            idea_id = store.add_idea(args.get("text", ""), tags=args.get("tags", ()), origin=args.get("origin"))
            return {"id": idea_id, "ideas": store.ideas()}
    if action == "update_idea":
        idea = store.update_idea(args.get("idea_id"), text=args.get("text"), tags=args.get("tags"))
        return {"id": idea["id"], "idea": idea}
    if action == "delete_idea":
        store.discard_idea(args.get("idea_id"))
        return {"deleted": True, "id": args["idea_id"]}
    if action == "promote_idea":
        item_id = store.promote_idea(
            args.get("idea_id"),
            **{k: args[k] for k in ("keywords", "rss_sources", "is_user_responsibility") if k in args},
        )
        return {"item_id": item_id, "deleted_idea_id": args["idea_id"]}
    if action == "assign":
        deadline = args.get("deadline")
        if deadline:
            value = datetime.fromisoformat(deadline)
            if value.tzinfo is None:
                raise ValueError("deadline requires a time zone, e.g. 2026-12-03T20:00+08:00")
            deadline = value.timestamp()
        item_id = store.create_item(
            args.get("title", ""),
            is_user_responsibility=True,
            deadline=deadline,
            keywords=args.get("keywords", ()),
            tags=args.get("tags", ()),
            rss_sources=args.get("rss_sources", ()),
            origin=args.get("origin"),
        )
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
        p = actions.add_parser(action, add_help=False)
        if action in ("status", "wake_now"):
            p.add_argument("--track", dest="track_id")
    for action in ("pause_item", "resume_item", "complete", "cancel"):
        p = actions.add_parser(action, add_help=False)
        p.add_argument("item_id", type=int)
        p.add_argument("--track", dest="track_id")
    note_p = actions.add_parser("note", add_help=False)
    note_p.add_argument("item_id", type=int)
    note_p.add_argument("--track", dest="track_id")
    assign = actions.add_parser("assign", add_help=False)
    assign.add_argument("title", nargs="+")
    assign.add_argument("--deadline")
    assign.add_argument("--track", dest="track_id")
    for arg in ("keywords", "tags", "rss_sources"):
        assign.add_argument("--" + arg.replace("_", "-"), action="append", default=[])
    add = actions.add_parser("add_idea", add_help=False)
    add.add_argument("text")
    add.add_argument("--tags", action="append", default=[])
    add.add_argument("--track", dest="track_id")
    update = actions.add_parser("update_idea", add_help=False)
    update.add_argument("idea_id", type=int)
    update.add_argument("--text")
    update.add_argument("--tags", nargs="*")
    update.add_argument("--track", dest="track_id")
    del_idea = actions.add_parser("delete_idea", add_help=False)
    del_idea.add_argument("idea_id", type=int)
    del_idea.add_argument("--track", dest="track_id")
    promote = actions.add_parser("promote_idea", add_help=False)
    promote.add_argument("idea_id", type=int)
    promote.add_argument("--is-user-responsibility", action="store_true")
    promote.add_argument("--keywords", action="append", default=[])
    promote.add_argument("--rss-sources", action="append", default=[])
    promote.add_argument("--track", dest="track_id")
    source = actions.add_parser("source", add_help=False)
    source.add_argument("name")
    source.add_argument("switch", choices=("on", "off"))
    source.add_argument("--track", dest="track_id")
    add_src = actions.add_parser("add-source", add_help=False)
    add_src.add_argument("name")
    add_src.add_argument("url")
    add_src.add_argument("--high", action="store_true")
    add_src.add_argument("--broad", action=argparse.BooleanOptionalAction, default=True)
    add_src.add_argument("--exclude", dest="exclude_keywords", action="append", default=[])
    add_src.add_argument("--enabled", action=argparse.BooleanOptionalAction, default=True)
    add_src.add_argument("--track", dest="track_id")
    upd_src = actions.add_parser("update-source", add_help=False)
    upd_src.add_argument("name")
    upd_src.add_argument("--url")
    upd_src.add_argument("--high", action=argparse.BooleanOptionalAction, default=None)
    upd_src.add_argument("--broad", action=argparse.BooleanOptionalAction, default=None)
    upd_src.add_argument("--exclude", dest="exclude_keywords", action="append", default=None)
    upd_src.add_argument("--enabled", action=argparse.BooleanOptionalAction, default=None)
    upd_src.add_argument("--track", dest="track_id")
    del_src = actions.add_parser("delete-source", add_help=False)
    del_src.add_argument("name")
    del_src.add_argument("--track", dest="track_id")
    budget = actions.add_parser("budget", add_help=False)
    for key in ("cycle_tokens", "run_tokens", "reserve_tokens"):
        budget.add_argument(key, type=int)
    budget.add_argument("--track", dest="track_id")
    actions.add_parser("inherit-memory")
    push = actions.add_parser("push-sync")
    push.add_argument("--summary", required=True)
    push.add_argument("--source", default="cli")
    push.add_argument("--last-user-active-at")
    push.add_argument("--track", dest="track_id")
    push.add_argument("--event-id")
    push.add_argument("--source-kind")
    for option, dest in (("topic", "topics"), ("idea", "ideas"), ("memory-note", "memory_notes")):
        push.add_argument("--" + option, dest=dest, action="append")
    read = actions.add_parser("memory-read")
    read.add_argument("--name")
    read.add_argument("--query")
    read.add_argument("--since")
    read.add_argument("--limit", type=int, default=30)
    read.add_argument("--track", dest="track_id")
    write = actions.add_parser("memory-write")
    write.add_argument("--name", required=True)
    write.add_argument("--content", required=True)
    write.add_argument("--mode", choices=["replace", "append"], default="replace")
    write.add_argument("--track", dest="track_id")
    export = actions.add_parser("export-since")
    export.add_argument("--since")
    export.add_argument("--ack", action="store_true")
    export.add_argument("--track", dest="track_id")
    export.add_argument("--consumer")
    export.add_argument("--cursor", type=int)
    export.add_argument("--limit", type=int, default=200)
    ack_p = actions.add_parser("ack-export")
    ack_p.add_argument("--consumer", required=True)
    ack_p.add_argument("--track", dest="track_id")
    ack_p.add_argument("--cursor", type=int)

    # Track lifecycle commands
    actions.add_parser("list-tracks", add_help=False)
    ct = actions.add_parser("create-track", add_help=False)
    ct.add_argument("id")
    ct.add_argument("--name", dest="display_name", required=True)
    ct.add_argument("--purpose", default="")
    ct.add_argument("--guidance", default="")
    ct.add_argument("--model")
    ct.add_argument("--provider")
    for action in ("pause-track", "resume-track", "archive-track", "unarchive-track", "wake-track"):
        actions.add_parser(action, add_help=False).add_argument("track_id")
    return actions


def parsed_control(store, engine, args):
    fields = {k: v for k, v in vars(args).items() if v is not None}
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
