"""The shared, durable ledger for one pair of Hermes profiles.

Open a Store per callback. A transaction can enclose a run-authority check
and several store operations, so user decisions serialize with worker writes.
All times in the ledger are Unix seconds.
"""
from __future__ import annotations

import json
import random
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

ACTIVE_LIMIT = 5
IDEA_LIMIT = 25
DAY = 86400

_SCHEMA = """
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT OR IGNORE INTO state VALUES ('paused','false'),('generation','0'),('resumed_at','0');

CREATE TABLE IF NOT EXISTS items(
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT 'open'
        CHECK(goal IN ('open','done','cancelled','abandoned','impossible')),
    attention TEXT NOT NULL DEFAULT 'waiting'
        CHECK(attention IN ('active','waiting','paused')),
    is_user_responsibility INTEGER NOT NULL,
    deadline REAL,
    keywords TEXT NOT NULL,
    tags TEXT NOT NULL,
    rss_sources TEXT NOT NULL,
    tonic REAL NOT NULL DEFAULT 0,
    phasic REAL NOT NULL DEFAULT 0,
    backoff REAL NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    stagnant_runs INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS attention_idx ON items(goal, attention);
CREATE TABLE IF NOT EXISTS ideas(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL UNIQUE,
    tags TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_recalled REAL
);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY,
    at REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_at ON events(at);
"""


def _time(now):
    return time.time() if now is None else now


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _labels(values):
    if isinstance(values, str):
        raise ValueError("anchors must be a list of strings")
    return _json(list(dict.fromkeys(v.strip().casefold() for v in values if v.strip())))


def _anchors(encoded_groups):
    return tuple(frozenset(json.loads(group)) for group in encoded_groups)


def _item_dict(row):
    item = dict(row)
    item.pop("note")
    item["is_user_responsibility"] = bool(item["is_user_responsibility"])
    for field in ("keywords", "tags", "rss_sources"):
        item[field] = json.loads(item[field])
    return item


class MissingRecord(ValueError):
    pass


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.data_dir / "data.db", timeout=30.0, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=30000")
        if self.db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        if not self.has_tables("state", "items", "events", "ideas"):
            self.db.executescript(_SCHEMA)
        cols = {row[1] for row in self.db.execute("PRAGMA table_info(items)")}
        if "stagnant_runs" not in cols:
            with self.transaction():
                cols = {row[1] for row in self.db.execute("PRAGMA table_info(items)")}
                if "stagnant_runs" not in cols:
                    self.db.execute("ALTER TABLE items ADD COLUMN stagnant_runs INTEGER NOT NULL DEFAULT 0")
        self.scheduler_mode = None

    def has_tables(self, *names):
        rows = self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        return set(names).issubset(row[0] for row in rows)

    def _pulse_motive(self, name, amount):
        mode = self.get("policy", {}).get("mode", self.scheduler_mode)
        if mode != "heartbeat" and not self.get("paused") and self.has_tables("motives"):
            self.db.execute("UPDATE motives SET phasic=min(100,phasic+?*backoff),waiting=0 "
                            "WHERE name=?", (amount, name))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self, *, read_only=False):
        if self.db.in_transaction:
            yield self.db
            return
        with self.db:
            self.db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
            yield self.db

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        self.db.execute(
            "INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, _json(value)),
        )

    def log(self, kind, detail, now=None):
        self.db.execute(
            "INSERT INTO events(at,kind,detail) VALUES (?,?,?)",
            (_time(now), kind, _json(detail)),
        )

    def events_since(self, since):
        rows = self.db.execute(
            "SELECT id,at,kind,detail FROM events WHERE at>? ORDER BY at,id", (since,)
        )
        return [{**dict(row), "detail": json.loads(row["detail"])} for row in rows]

    def _row(self, item_id):
        row = self.db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        if row is None:
            raise MissingRecord(f"unknown item {item_id}")
        return row

    def item(self, item_id):
        return _item_dict(self._row(item_id))

    def _open_item(self, item_id):
        row = self._row(item_id)
        if row["goal"] != "open":
            raise ValueError(f"item {item_id} is {row['goal']}")
        return row

    def status(self):
        rows = self.db.execute("SELECT * FROM items WHERE goal='open' ORDER BY id")
        items = [_item_dict(row) for row in rows]
        return {
            "paused": self.get("paused"), "generation": self.get("generation"),
            "active": [i for i in items if i["attention"] == "active"],
            "waiting": [i for i in items if i["attention"] != "active"],
            "responsibilities": [i for i in items if i["is_user_responsibility"]],
        }

    def closed_items(self):
        rows = self.db.execute("""
            SELECT id,title,goal,updated_at,is_user_responsibility,deadline FROM items
            WHERE goal!='open' ORDER BY updated_at DESC,id DESC
        """)
        return [dict(row) for row in rows]

    def create_item(self, title, *, is_user_responsibility=False, deadline=None,
                    keywords=(), tags=(), rss_sources=(), now=None):
        now = _time(now)
        title = title.strip()
        if not title:
            raise ValueError("item title required")
        with self.transaction():
            cursor = self.db.execute("""
                INSERT INTO items(title,is_user_responsibility,deadline,keywords,tags,
                                  rss_sources,created_at,updated_at,note)
                VALUES (?,?,?,?,?,?,?,?,?)
            """, (title, int(is_user_responsibility), deadline, _labels(keywords),
                  _labels(tags), _labels(rss_sources), now, now,
                  f"# {title}\n\n阻塞点：待记录\n\n下一步：待记录\n"))
            item_id = cursor.lastrowid
            self.activate(item_id, now)
            self.log("item_created", {"id": item_id, "title": title,
                                      "is_user_responsibility": bool(is_user_responsibility)}, now)
            return item_id

    def find_or_create_exploration(self, title, *, keywords=(), tags=(), rss_sources=(), now=None):
        """A renamed research branch with the same anchors inherits the original decision."""
        title = title.strip()
        if not title:
            raise ValueError("item title required")
        signature = _anchors(_labels(values) for values in (keywords, tags, rss_sources))
        with self.transaction():
            rows = self.db.execute("SELECT id,title,goal,attention,backoff,keywords,tags,rss_sources "
                                   "FROM items ORDER BY (goal!='open' OR attention='paused') DESC, "
                                   "(backoff<=0.25) DESC, id DESC")
            for row in rows:
                same_title = row["title"].casefold() == title.casefold()
                anchors = _anchors(row[field] for field in ("keywords", "tags", "rss_sources"))
                restricted = row["goal"] != "open" or row["attention"] == "paused" or row["backoff"] <= 0.25
                same_topic = restricted and signature[0] and signature[0] == anchors[0]
                if same_title or (any(signature) and signature == anchors) or same_topic:
                    if row["goal"] != "open" or row["attention"] == "paused":
                        raise ValueError(f"existing item {row['id']} is closed or paused")
                    return row["id"]
            return self.create_item(title, keywords=keywords, tags=tags, rss_sources=rss_sources, now=now)

    def activate(self, item_id, now, *, user_requested=False):
        """Place a waiting item in the pool. An evicted item keeps its goal and notes."""
        with self.transaction():
            item = self._row(item_id)
            if item["goal"] != "open" or item["attention"] == "paused":
                return False
            if item["attention"] == "active":
                return True
            active = self.db.execute("""
                SELECT * FROM items WHERE goal='open' AND attention='active'
                ORDER BY is_user_responsibility, (deadline IS NOT NULL), deadline DESC,
                         tonic+phasic, id
            """).fetchall()
            if len(active) >= ACTIVE_LIMIT:
                weakest = active[0]
                def priority(row):
                    deadline = row["deadline"]
                    return row["is_user_responsibility"], -(deadline if deadline is not None else float("inf"))

                if not user_requested and priority(item) <= priority(weakest):
                    return False
                self.db.execute("UPDATE items SET attention='waiting',updated_at=? WHERE id=?", (now, weakest["id"]))
                self.log("slot_released", {"id": weakest["id"], "for": item_id}, now)
            self.db.execute("UPDATE items SET attention='active',stagnant_runs=0,updated_at=? WHERE id=?", (now, item_id))
            self.log("activated", {"id": item_id}, now)
            return True

    def control(self, action, item_id=None, *, now=None):
        """Apply a default decision; invalidate previously admitted worker writes."""
        now = _time(now)
        with self.transaction():
            if action in ("pause", "resume"):
                paused = action == "pause"
                if self.get("paused") == paused:
                    return
                self.set("paused", paused)
                if not paused:
                    self.set("resumed_at", now)
            elif action in ("cancel", "complete", "pause_item", "resume_item"):
                self._open_item(item_id)
                goal = {"cancel": "cancelled", "complete": "done"}.get(action, "open")
                attention = "paused" if action == "pause_item" else "waiting"
                self.db.execute("""
                    UPDATE items SET goal=?,attention=?,revision=revision+1,stagnant_runs=0,updated_at=? WHERE id=?
                """, (goal, attention, now, item_id))
                if action == "resume_item":
                    self.activate(item_id, now, user_requested=True)
            elif action != "stop":
                raise ValueError(f"unknown control action {action}")
            self.set("generation", self.get("generation") + 1)
            self.log("user_control", {"action": action, "id": item_id}, now)

    def read_note(self, item_id):
        return self._row(item_id)["note"]

    def close_exploration(self, item_id, goal, *, now=None):
        if goal not in ("done", "abandoned", "impossible"):
            raise ValueError("invalid exploration outcome")
        now = _time(now)
        with self.transaction():
            row = self._open_item(item_id)
            if row["is_user_responsibility"] or row["attention"] == "paused":
                raise ValueError("a user decision is required to close this item")
            self.db.execute("UPDATE items SET goal=?,attention='waiting',updated_at=? WHERE id=?",
                            (goal, now, item_id))
            if goal == "done":
                self._pulse_motive("care", 10)
            self.log("exploration_closed", {"id": item_id, "goal": goal}, now)

    def append_note(self, item_id, text, *, now=None):
        now = _time(now)
        text = text.strip()
        if not text:
            raise ValueError("note text required")
        with self.transaction():
            row = self._open_item(item_id)
            if row["attention"] == "paused":
                raise ValueError(f"item {item_id} is paused")
            self.db.execute("UPDATE items SET note=note||?,updated_at=? WHERE id=?",
                            ("\n" + text + "\n", now, item_id))
            self._pulse_motive("reflection", 8)
            if "[finding]" in text.lower():
                self._pulse_motive("care", 10)
            self.log("note_appended", {"id": item_id, "characters": len(text), "excerpt": text[:180]}, now)

    def replace_note(self, item_id, before, after, *, now=None):
        """Compact only the exact note version reviewed by housekeeping."""
        if not after.strip():
            raise ValueError("empty note replacement")
        with self.transaction():
            changed = self.db.execute("""
                UPDATE items SET note=?,updated_at=? WHERE id=? AND note=? AND goal='open' AND attention!='paused'
            """, (after, _time(now), item_id, before)).rowcount
            if changed:
                self.log("note_compacted", {"id": item_id, "characters": len(after)}, now)
            return bool(changed)

    @staticmethod
    def _idea(row):
        last = row["last_recalled"]
        return {**dict(row), "tags": json.loads(row["tags"]),
                "cooldown_until": None if last is None else last + DAY}

    def idea(self, idea_id):
        row = self.db.execute("SELECT * FROM ideas WHERE id=?", (idea_id,)).fetchone()
        if row is None:
            raise MissingRecord(f"unknown idea {idea_id}")
        return self._idea(row)

    def update_idea(self, idea_id, *, text=None, tags=None):
        if text is None and tags is None:
            raise ValueError("provide text or tags")
        with self.transaction():
            idea = self.idea(idea_id)
            title = idea["text"] if text is None else text.strip()
            if not title:
                raise ValueError("idea text required")
            if self.db.execute("SELECT 1 FROM ideas WHERE text=? AND id!=?", (title, idea_id)).fetchone():
                raise ValueError("another idea already has this text")
            self.db.execute("UPDATE ideas SET text=?,tags=? WHERE id=?",
                            (title, _labels(idea["tags"] if tags is None else tags), idea_id))
            self.log("idea_updated", {"id": idea_id})
            return self.idea(idea_id)

    def promote_idea(self, idea_id, **fields):
        with self.transaction():
            idea = self.idea(idea_id)
            item_id = self.create_item(idea["text"], tags=idea["tags"], **fields)
            self.discard_idea(idea_id)
            return item_id

    def ideas(self):
        rows = self.db.execute("SELECT * FROM ideas ORDER BY id")
        return [self._idea(r) for r in rows]

    def add_idea(self, text, *, tags=(), now=None):
        now = _time(now)
        text = text.strip()
        if not text:
            raise ValueError("idea text required")
        with self.transaction():
            existing = self.db.execute("SELECT id FROM ideas WHERE text=?", (text,)).fetchone()
            if existing:
                return existing[0]
            self.db.execute("""
                DELETE FROM ideas WHERE id IN (
                    SELECT id FROM ideas ORDER BY created_at DESC,id DESC LIMIT -1 OFFSET ?
                )
            """, (IDEA_LIMIT - 1,))
            cursor = self.db.execute("INSERT INTO ideas(text,tags,created_at) VALUES (?,?,?)",
                                     (text, _labels(tags), now))
            self._pulse_motive("reflection", 8)
            self.log("idea_added", {"id": cursor.lastrowid, "text": text}, now)
            return cursor.lastrowid

    def discard_idea(self, idea_id, *, now=None, reviewed=None):
        with self.transaction():
            if reviewed is not None:
                deleted = self.db.execute("DELETE FROM ideas WHERE id=? AND text=? AND tags=?",
                                          (idea_id, reviewed["text"], _labels(reviewed["tags"]))).rowcount
            else:
                deleted = self.db.execute("DELETE FROM ideas WHERE id=?", (idea_id,)).rowcount
                if not deleted:
                    raise MissingRecord(f"unknown idea {idea_id}")
            if deleted:
                self.log("idea_removed", {"id": idea_id}, now)

    def recall_ideas(self, now):
        """Prefer related and long-shelved ideas. Give each recall a one-day cooldown."""
        with self.transaction():
            active = self.db.execute(
                "SELECT keywords,tags FROM items WHERE goal='open' AND attention='active'"
            )
            anchors = {v for item in active for field in ("keywords", "tags")
                       for v in json.loads(item[field])}
            candidates = []
            for idea in self.ideas():
                last = idea["last_recalled"]
                if last is not None and now - last < DAY:
                    continue
                age_days = (now - (idea["created_at"] if last is None else last)) / DAY
                related = set(idea["tags"]) & anchors or any(s in idea["text"].casefold() for s in anchors)
                score = 2 * bool(related) + min(age_days / 7, 1) + random.random()
                candidates.append((score, idea))
            selected = [idea for _, idea in sorted(candidates, key=lambda c: c[0], reverse=True)[:2]]
            self.db.executemany("UPDATE ideas SET last_recalled=? WHERE id=?",
                                [(now, idea["id"]) for idea in selected])
            return selected
