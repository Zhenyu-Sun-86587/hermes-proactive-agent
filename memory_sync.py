"""Explicit memory exchange between the isolated worker and its callers."""
import hashlib
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from time import time
from uuid import uuid4

from . import setup
from .store import validate_origin

NATIVE = ("MEMORY.md", "USER.md")
DIGESTS = ("interests.md", "knowledge.md")
INBOX = ("sync_inbox.md", "sync_inbox.json")


def _identifier(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or not value.isprintable():
        raise ValueError(f"invalid {field}")
    return value.strip()


def _scope(store, track_id, track):
    if track_id is not None and track is not None and track != track_id:
        raise ValueError("track and track_id disagree")
    value = track if track_id is None else track_id
    return store.track_id if value is None else _identifier(value, "track_id")


def _within(root, relative):
    relative = Path(relative)
    path = root / relative
    if relative.is_absolute() or ".." in relative.parts or path.resolve() != root.resolve() / relative:
        raise ValueError("memory path must stay within the isolated profile")
    return path


def worker_home(store):
    profile = store.worker_profile
    if store.track_id != "general" and profile == setup.WORKER:
        raise ValueError("missing isolated worker profile")
    return setup._worker_home(store.data_dir.parents[1], profile)


def epoch(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        date = datetime.fromisoformat(str(value))
        if date.tzinfo is None:
            raise ValueError("timestamp requires timezone")
        result = date.timestamp()
    if not math.isfinite(result):
        raise ValueError("timestamp must be finite")
    return result


def worker_path(store, relative):
    return _within(worker_home(store), relative)


def path_for(store, name):
    if name in NATIVE:
        return worker_path(store, Path("memories") / name)
    if name in DIGESTS + INBOX:
        relative = store.track_dir.relative_to(store.data_dir)
        if not relative.parts and store.track_id != "general":
            raise ValueError("missing isolated track directory")
        return _within(store.data_dir, relative / name)
    raise ValueError("unknown memory file")


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    setup._atomic(path, text.encode("utf-8"))


def contents(path):
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def inbox(store):
    rows = store.db.execute("SELECT payload_json FROM sync_inbox WHERE track_id=? ORDER BY seq", (store.track_id,))
    return [json.loads(row[0]) for row in rows]


def summary(store):
    rows = inbox(store)
    pending = sum(r["status"] == "pending" for r in rows)
    return dict(pending_count=pending, consumed_count=len(rows) - pending,
                last_pushed_at=max((r["created_at"] for r in rows), default=None),
                last_consumed_at=max((r["consumed_at"] for r in rows if r["consumed_at"]), default=None))


def _inbox_views(rows):
    blocks = ["# Sync inbox"]
    for row in rows:
        blocks.append(f"## {row['status']} · {row['source']} · {row['id']}\n\n{row['summary']}")
        for key in ("track_id", "source_kind", "event_id", "origin", "created_at", "consumed_at",
                    "last_user_active_at", "topics", "ideas", "memory_notes"):
            if row.get(key):
                blocks.append(f"{key}: {row[key]}")
    return {INBOX[0]: "\n\n".join(blocks) + "\n", INBOX[1]: json.dumps(rows, ensure_ascii=False, indent=2)}


def save_inbox(store, rows):
    """Merge acknowledgements without losing concurrent pushes or reopening old drops."""
    with store.transaction():
        for row in rows:
            if row.get("track_id", store.track_id) != store.track_id or row["status"] not in ("pending", "consumed"):
                raise ValueError("invalid inbox row")
            store.db.execute("""
                INSERT INTO sync_inbox(id,track_id,source,event_id,status,created_at,payload_json)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status='consumed',
                  payload_json=json_set(payload_json,'$.status','consumed','$.consumed_at',?)
                WHERE track_id=excluded.track_id AND status='pending' AND excluded.status='consumed'
            """, (row["id"], store.track_id, row["source"], row.get("event_id"), row["status"],
                  row["created_at"], json.dumps(row, ensure_ascii=False), row["consumed_at"]))
        store.db.execute("""
            DELETE FROM sync_inbox WHERE seq IN (
                SELECT seq FROM sync_inbox WHERE track_id=? AND status='consumed'
                ORDER BY json_extract(payload_json,'$.consumed_at') DESC, seq DESC LIMIT -1 OFFSET 50)
        """, (store.track_id,))
        for name, text in _inbox_views(inbox(store)).items():
            write(path_for(store, name), text)


def _check_source(source, source_kind, origin):
    # An external relay may preserve our provenance while changing its own source.
    markers = [source, source_kind, *(origin.get(k) for k in
               ("source", "source_kind", "system", "kind", "producer", "profile"))]
    for marker in markers:
        if isinstance(marker, str):
            name = marker.strip().casefold().replace("-", "_")
            if name in ("proactive", "export_since", "hermes_proactive_agent") or name.startswith(
                    ("proactive_", "proactive:", "proactive.")):
                raise ValueError("sync loop: cannot ingest proactive output")


def push_sync(store, engine, summary, topics=None, ideas=None, memory_notes=None,
              last_user_active_at=None, source="default", *, track_id=None, track=None,
              idempotency_key=None, origin=None, source_kind=None, event_id=None):
    from .gateway_loop import request_tick
    scope = _scope(store, track_id, track)
    if scope in ("*", "housekeeping"):
        raise ValueError("push_sync requires a single business track")
    source = _identifier(source, "source")
    origin = validate_origin(origin)
    if source_kind is not None:
        source_kind = _identifier(source_kind, "source_kind")
    _check_source(source, source_kind, origin or {})
    if event_id is not None and idempotency_key is not None and event_id != idempotency_key:
        raise ValueError("event_id and idempotency_key disagree")
    if event_id is None:
        event_id = idempotency_key
    if event_id is not None:
        event_id = _identifier(event_id, "event_id")
    active = epoch(last_user_active_at) if last_user_active_at is not None else None
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("summary required")
    row = dict(track_id=scope, source=source, source_kind=source_kind, event_id=event_id,
               idempotency_key=event_id, origin=origin, summary=summary, last_user_active_at=active)
    for key, values in (("topics", topics), ("ideas", ideas), ("memory_notes", memory_notes)):
        if values is not None and (not isinstance(values, list) or not all(isinstance(s, str) for s in values)):
            raise ValueError(f"{key} requires a list of strings")
        row[key] = values or []
    with store.transaction():
        store = store.for_track(scope)
        inbox_id = uuid4().hex
        if event_id is not None:
            digest = hashlib.sha256(json.dumps(row, sort_keys=True, allow_nan=False).encode()).hexdigest()
            key = (scope, source, event_id)
            prior = store.db.execute("""
                SELECT k.digest,k.inbox_id,i.payload_json FROM sync_keys k LEFT JOIN sync_inbox i ON i.id=k.inbox_id
                WHERE k.track_id=? AND k.source=? AND k.event_id=?
            """, key).fetchone()
            if prior:
                if prior["digest"] != digest:
                    raise ValueError("idempotency conflict: event_id reused with different content")
                previous = json.loads(prior["payload_json"]) if prior["payload_json"] else dict(
                    row, id=prior["inbox_id"], status="consumed")
                return dict(previous, duplicate=True)
            store.db.execute("INSERT INTO sync_keys(track_id,source,event_id,digest,inbox_id) VALUES(?,?,?,?,?)",
                             (*key, digest, inbox_id))
        engine = engine.for_track(scope)
        now = time()
        row.update(id=inbox_id, status="pending", consumed_at=None, created_at=now)
        chat = scope == "general" and source.strip().casefold() in ("default", "main", "main-agent", "main_agent", "api", "cli")
        paused = store.is_paused()
        if chat and active is not None and active > (store.get("last_chat") or 0):
            if not paused:
                engine._advance(min(active, now))
            store.set("last_chat", active)
        if chat and not paused:
            engine._advance(now)
        if not paused and engine.policy.mode != "heartbeat":
            store._pulse_motive("anticipation", 12)
            store._pulse_motive("reflection", 8)
            if chat:
                store._pulse_motive("care", 6)
        engine.record_pressure(now, force=True)
        save_inbox(store, [row])
        store.log("sync.pushed", {"id": row["id"]}, now)
    request_tick(store)
    return row


def read_db(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def inherit_memory(store):
    if store.track_id != "general":
        raise ValueError("only general can inherit default memory")
    with store.transaction():
        worker = worker_home(store)
        root = store.data_dir.parents[1]
        default = setup._config(root)
        config = setup._config(worker)
        worker.mkdir(parents=True, exist_ok=True)
        memory = config.setdefault("memory", {})
        for key in ("memory_enabled", "user_profile_enabled", "memory_char_limit", "user_char_limit", "provider"):
            if key in default.get("memory", {}):
                memory[key] = default["memory"][key]
            else:
                memory.pop(key, None)
        memory["nudge_interval"] = 0
        plugins = default.get("plugins", {})
        target = config.setdefault("plugins", {})
        database = root / "memory_store.db"
        dest = worker_path(store, "memory_store.db")
        sections = ("hermes-memory-store", "holographic")
        enabled = target.setdefault("enabled", [])
        for key in sections:
            if key not in plugins:
                target.pop(key, None)
        use_holographic = (memory.get("provider") == "holographic" or
                           "holographic" in plugins.get("enabled", []) or any(k in plugins for k in sections))
        if use_holographic:
            for key in reversed(sections):
                if key in plugins:
                    settings = dict(plugins[key] or {})
                    if settings.get("db_path"):
                        database = root / Path(settings["db_path"]).expanduser()
                        settings["db_path"] = str(dest)
                    target[key] = settings
            if "holographic" not in enabled:
                enabled.append("holographic")
            if "holographic" in target.get("disabled", []):
                target["disabled"].remove("holographic")
            plugin = root / "plugins/holographic"
            link = worker_path(store, "plugins") / "holographic"
            if plugin.is_dir() and not link.exists():
                link.parent.mkdir(exist_ok=True)
                link.symlink_to(plugin, target_is_directory=True)
        elif "holographic" in enabled:
            enabled.remove("holographic")
        count = 0
        if database.is_file():
            # Back up into the live destination connection so existing WAL readers remain valid.
            if database.resolve() == dest.resolve():
                raise ValueError("source and destination databases coincide")
            dest.touch(mode=0o600, exist_ok=True)
            dest.chmod(0o600)
            with read_db(database) as src, closing(sqlite3.connect(dest)) as dst:
                src.backup(dst)
                if dst.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='facts'").fetchone():
                    count = dst.execute("SELECT count(*) FROM facts").fetchone()[0]
        copied = []
        folder = root / "memories"
        for path in sorted(folder.rglob("*.md")):
            if not path.is_file() or not path.resolve().is_relative_to(folder.resolve()):
                continue
            rel = path.relative_to(folder)
            out = worker_path(store, Path("memories") / rel)
            out.parent.mkdir(parents=True, exist_ok=True)
            setup._atomic(out, path.read_bytes())
            copied.append(str(rel))
        setup._write_config(worker, config)
        result = dict(copied_files=copied, facts_copied=count, inherited_at=time())
        store.set("last_memory_inherit_at", result["inherited_at"])
        store.set("last_memory_inherit", result)
        store.log("memory.inherited", result)
        return result


def facts(store, since=None, query=None, limit=None):
    path = worker_path(store, "memory_store.db")
    if not path.exists():
        return []
    sql = "SELECT fact_id,content,category,tags,trust_score,created_at,updated_at FROM facts WHERE 1"
    params = []
    if since is not None:
        sql += " AND (strftime('%s',updated_at) + substr(strftime('%f',updated_at),3)) > ?"
        params.append(epoch(since))
    if query:
        sql += " AND (instr(lower(content),lower(?)) OR instr(lower(category),lower(?)) OR instr(lower(tags),lower(?)))"
        params.extend([query] * 3)
    sql += " ORDER BY updated_at DESC,fact_id DESC"
    if limit is not None:
        if limit < 0:
            raise ValueError("limit must be nonnegative")
        sql += " LIMIT ?"
        params.append(limit)
    with read_db(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='facts'").fetchone():
            return []
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute(sql, params)]


def file_info(path):
    stat = path.stat() if path.is_file() else None
    return dict(size=stat.st_size if stat else 0, mtime=stat.st_mtime if stat else None)


def memory_read(store, name=None, since=None, query=None, limit=30):
    if name == "facts":
        return facts(store, since, query, limit)
    if name in INBOX:
        return dict(name=name, content=_inbox_views(inbox(store))[name])
    if name is not None:
        return dict(name=name, content=contents(path_for(store, name)))
    path = worker_path(store, "memory_store.db")
    count, latest = 0, None
    if path.is_file():
        with read_db(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='facts'").fetchone():
                count, latest = db.execute("SELECT count(*),max(updated_at) FROM facts").fetchone()
    return dict(files={n: file_info(path_for(store, n)) for n in NATIVE + DIGESTS + (INBOX[0],)},
                sync_inbox=summary(store), fact_store=dict(exists=path.exists(), fact_count=count, latest_updated_at=latest))


def memory_write(store, name, content, mode="replace"):
    if name not in NATIVE + DIGESTS or mode not in ("append", "replace") or not isinstance(content, str):
        raise ValueError("invalid memory write")
    path = path_for(store, name)
    with store.transaction():
        write(path, contents(path) + content if mode == "append" else content)
        store.log("memory.written", dict(name=name, mode=mode))
    return file_info(path)


def export_since(store, since=None, ack=False, *, track_id=None, track=None, consumer=None, cursor=None, limit=200):
    scope = _scope(store, track_id, track)
    if scope in ("*", "housekeeping"):
        raise ValueError("export_since requires a single business track")
    if consumer is not None:
        consumer = _identifier(consumer, "consumer")
    if cursor is not None and (isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0):
        raise ValueError("cursor must be a non-negative integer")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 1000):
        raise ValueError("limit must be between 1 and 1000")
    write_needed = bool(ack or consumer is not None)
    with store.transaction(read_only=not write_needed):
        scoped = store.for_track(scope)
        now = time()
        since_ts = epoch(since) if since is not None else scoped.get("export_cursor", 0)
        cursor_seq = cursor
        if consumer is not None:
            row = scoped.db.execute(
                "SELECT cursor_seq FROM export_cursors WHERE consumer=? AND scope=?",
                (consumer, scope),
            ).fetchone()
            if cursor_seq is None:
                cursor_seq = row["cursor_seq"] if row else 0
            if since is None and cursor is None:
                since_ts = 0 if cursor_seq == 0 else since_ts
        change_rows = scoped.db.execute(
            "SELECT seq,entity_type,entity_id,operation,payload_json,created_at FROM changes "
            "WHERE track_id=? AND seq>? ORDER BY seq LIMIT ?",
            (scope, cursor_seq or 0, limit or 200),
        ).fetchall()
        changes = [
            dict(
                seq=r["seq"],
                entity_type=r["entity_type"],
                entity_id=r["entity_id"],
                operation=r["operation"],
                payload=json.loads(r["payload_json"]) if r["payload_json"] else None,
                created_at=r["created_at"],
            )
            for r in change_rows
        ]
        max_seq_row = scoped.db.execute("SELECT coalesce(max(seq),0) FROM changes WHERE track_id=?", (scope,)).fetchone()
        latest_seq = max_seq_row[0] if max_seq_row else 0
        next_cursor = changes[-1]["seq"] if changes else (cursor_seq if cursor_seq is not None else latest_seq)
        has_more = bool(changes and changes[-1]["seq"] < latest_seq)

        items = [
            dict(
                r,
                is_user_responsibility=bool(r["is_user_responsibility"]),
                origin=json.loads(r["origin"]) if r["origin"] else None,
            )
            for r in scoped.db.execute(
                "SELECT id,track_id,title,goal,attention,is_user_responsibility,updated_at,note,origin FROM items "
                "WHERE track_id=? AND updated_at>? ORDER BY updated_at,id",
                (scope, since_ts),
            )
        ]
        findings = [
            dict(
                r,
                origin=json.loads(r["origin"]) if r["origin"] else None,
                citations=json.loads(r["citations_json"]),
                producer="proactive-agent",
                author_type="ai",
            )
            for r in scoped.db.execute(
                "SELECT id,track_id,item_id,run_id,kind,text,origin,citations_json,created_at FROM findings "
                "WHERE track_id=? AND created_at>? ORDER BY id",
                (scope, since_ts),
            )
        ]
        for row in findings:
            row.pop("citations_json", None)
        ideas = [
            scoped._idea(r)
            for r in scoped.db.execute(
                "SELECT * FROM ideas WHERE track_id=? AND coalesce(updated_at,created_at)>? ORDER BY id",
                (scope, since_ts),
            )
        ]
        files = {}
        for name in NATIVE + DIGESTS:
            path = path_for(scoped, name)
            info = file_info(path)
            if name in DIGESTS or (info["mtime"] or 0) > since_ts:
                info["content"] = contents(path)
            files[name] = info
        result = dict(
            track_id=scope,
            consumer=consumer,
            producer="proactive-agent",
            author_type="ai",
            since=since_ts,
            cursor=now,
            cursor_seq=cursor_seq or 0,
            next_cursor=next_cursor,
            has_more=has_more,
            changes=changes,
            items=items,
            findings=findings,
            ideas=ideas,
            digests={n[:-3]: files[n] for n in DIGESTS},
            memories={n: files[n] for n in NATIVE},
            facts=facts(scoped, since_ts),
            recent_runs=[
                dict(r)
                for r in scoped.db.execute(
                    "SELECT * FROM runs WHERE track_id=? AND max(started,coalesce(ended,0))>? ORDER BY started",
                    (scope, since_ts),
                )
            ],
            deliveries=[
                dict(r)
                for r in scoped.db.execute(
                    "SELECT * FROM deliveries WHERE track_id=? AND at>? ORDER BY at",
                    (scope, since_ts),
                )
            ],
            sync_inbox=summary(scoped),
        )
        if consumer is not None:
            scoped.db.execute(
                "INSERT INTO export_cursors(consumer,scope,cursor_seq,offered_seq,updated_at) VALUES(?,?,0,?,?) "
                "ON CONFLICT(consumer,scope) DO UPDATE SET offered_seq=max(offered_seq,excluded.offered_seq),updated_at=excluded.updated_at",
                (consumer, scope, next_cursor, now),
            )
            if ack:
                scoped.db.execute(
                    "UPDATE export_cursors SET cursor_seq=max(cursor_seq,?),updated_at=? WHERE consumer=? AND scope=?",
                    (next_cursor, now, consumer, scope),
                )
                scoped.log("export.acked", {"consumer": consumer, "scope": scope, "cursor_seq": next_cursor}, now)
        elif ack:
            scoped.set("export_cursor", now)
            scoped.log("export.acked", {"cursor": now}, now)
        return result


def ack_export(store, *, consumer, track_id=None, track=None, cursor=None):
    scope = _scope(store, track_id, track)
    if scope in ("*", "housekeeping"):
        raise ValueError("ack_export requires a single business track")
    consumer = _identifier(consumer, "consumer")
    if cursor is not None and (isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0):
        raise ValueError("cursor must be a non-negative integer")
    with store.transaction():
        scoped = store.for_track(scope)
        now = time()
        row = scoped.db.execute(
            "SELECT cursor_seq, offered_seq FROM export_cursors WHERE consumer=? AND scope=?",
            (consumer, scope),
        ).fetchone()
        target = cursor if cursor is not None else (row["offered_seq"] if row else 0)
        scoped.db.execute(
            "INSERT INTO export_cursors(consumer,scope,cursor_seq,offered_seq,updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(consumer,scope) DO UPDATE SET cursor_seq=max(cursor_seq,excluded.cursor_seq),"
            "offered_seq=max(offered_seq,excluded.offered_seq),updated_at=excluded.updated_at",
            (consumer, scope, target, target, now),
        )
        scoped.log("export.acked", {"consumer": consumer, "scope": scope, "cursor_seq": target}, now)
        return {"consumer": consumer, "track_id": scope, "cursor_seq": target, "acked": True}
