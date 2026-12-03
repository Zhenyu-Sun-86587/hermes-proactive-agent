"""Explicit memory exchange between the isolated worker and its callers."""
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from time import time
from uuid import uuid4

from . import setup

NATIVE = ("MEMORY.md", "USER.md")
DIGESTS = ("interests.md", "knowledge.md")
INBOX = ("sync_inbox.md", "sync_inbox.json")


def worker_home(store):
    return store.data_dir.parents[1] / "profiles" / setup.WORKER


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
    home = worker_home(store)
    path = home / relative
    if path.resolve() != home.resolve() / relative:
        raise ValueError("worker memory path must stay within the isolated profile")
    return path


def path_for(store, name):
    if name in NATIVE:
        return worker_path(store, Path("memories") / name)
    if name in DIGESTS + INBOX:
        return store.data_dir / name
    raise ValueError("unknown memory file")


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    setup._atomic(path, text.encode("utf-8"))


def contents(path):
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def inbox(store):
    return json.loads(contents(path_for(store, INBOX[1])) or "[]")


def summary(store):
    rows = inbox(store)
    pending = sum(r["status"] == "pending" for r in rows)
    return dict(pending_count=pending, consumed_count=len(rows) - pending,
                last_pushed_at=max((r["created_at"] for r in rows), default=None),
                last_consumed_at=max((r["consumed_at"] for r in rows if r["consumed_at"]), default=None))


def save_inbox(store, rows):
    rows = [r for i, r in enumerate(rows) if i >= len(rows) - 50 or r["status"] == "pending"]
    blocks = ["# Sync inbox"]
    for row in rows:
        blocks.append(f"## {row['status']} · {row['source']} · {row['id']}\n\n{row['summary']}")
        for key in ("created_at", "consumed_at", "last_user_active_at", "topics", "ideas", "memory_notes"):
            if row[key]:
                blocks.append(f"{key}: {row[key]}")
    write(path_for(store, INBOX[0]), "\n\n".join(blocks) + "\n")
    write(path_for(store, INBOX[1]), json.dumps(rows, ensure_ascii=False, indent=2))


def push_sync(store, engine, summary, topics=None, ideas=None, memory_notes=None,
              last_user_active_at=None, source="external"):
    from .gateway_loop import request_tick
    active = epoch(last_user_active_at) if last_user_active_at is not None else None
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("summary required")
    row = dict(id=uuid4().hex, status="pending", consumed_at=None, source=source, summary=summary,
               last_user_active_at=active)
    for key, values in (("topics", topics), ("ideas", ideas), ("memory_notes", memory_notes)):
        if values is not None and (not isinstance(values, list) or not all(isinstance(s, str) for s in values)):
            raise ValueError(f"{key} requires a list of strings")
        row[key] = values or []
    with store.transaction():
        now = row["created_at"] = time()
        newer_activity = active is not None and active > (store.get("last_chat") or 0)
        if newer_activity or not store.get("paused"):
            engine._advance(now)
        if newer_activity:
            store.set("last_chat", active)
            if now - active < 8 * 3600:
                store.db.execute("UPDATE motives SET tonic=0,phasic=0,backoff=1,waiting=0 WHERE name='care'")
        if not store.get("paused") and engine.policy.mode != "heartbeat":
            for motive, amount in (("anticipation", 12), ("reflection", 8)):
                store.db.execute("UPDATE motives SET phasic=min(100,phasic+?*backoff),waiting=0 WHERE name=?",
                                 (amount, motive))
        engine.record_pressure(now, force=True)
        save_inbox(store, [*inbox(store), row])
        store.log("sync.pushed", {"id": row["id"]}, now)
    request_tick(store)
    return row


def read_db(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def inherit_memory(store):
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
            link = worker / "plugins/holographic"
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


def export_since(store, since=None, ack=False):
    with store.transaction(read_only=not ack):
        since = epoch(since) if since is not None else store.get("export_cursor", 0)
        cursor = time()
        items = [dict(r, is_user_responsibility=bool(r["is_user_responsibility"])) for r in store.db.execute(
            "SELECT id,title,goal,attention,is_user_responsibility,updated_at,note FROM items "
            "WHERE updated_at>? ORDER BY updated_at,id", (since,))]
        files = {}
        for name in NATIVE + DIGESTS:
            path = path_for(store, name)
            info = file_info(path)
            if name in DIGESTS or (info["mtime"] or 0) > since:
                info["content"] = contents(path)
            files[name] = info
        result = dict(since=since, cursor=cursor, items=items, digests={n[:-3]: files[n] for n in DIGESTS},
                      memories={n: files[n] for n in NATIVE}, facts=facts(store, since),
                      recent_runs=[dict(r) for r in store.db.execute("SELECT * FROM runs WHERE max(started,coalesce(ended,0))>? ORDER BY started", (since,))],
                      deliveries=[dict(r) for r in store.db.execute("SELECT * FROM deliveries WHERE at>? ORDER BY at", (since,))],
                      sync_inbox=summary(store))
        if ack:
            store.set("export_cursor", cursor)
            store.log("export.acked", {"cursor": cursor})
        return result
