"""The shared, durable ledger for one pair of Hermes profiles.

Open a Store per callback. A transaction can enclose a run-authority check
and several store operations, so user decisions serialize with worker writes.
All times in the ledger are Unix seconds.
"""
from __future__ import annotations

import json
import random
import re
import sqlite3
import time
from copy import copy
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from . import migrations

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


def validate_origin(value):
    if value is not None:
        if not isinstance(value, dict) or len(json.dumps(value, allow_nan=False).encode()) > 8192:
            raise ValueError("origin must be a JSON object up to 8 KiB")
    return value


def _origin(value):
    return _json(validate_origin(value)) if value is not None else None


def _labels(values):
    if isinstance(values, str):
        raise ValueError("anchors must be a list of strings")
    return _json(list(dict.fromkeys(v.strip().casefold() for v in values if v.strip())))


def _anchors(encoded_groups):
    return tuple(frozenset(json.loads(group)) for group in encoded_groups)


_ARXIV_RE = re.compile(r"(?:arxiv:|arxiv\.org/(?:abs|html|pdf)/)(\d{4}\.\d{4,5})", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"'）)】\]，。；;]+", re.IGNORECASE)


def _idea_fingerprints(text, origin=None):
    """Extract normalized text, canonical paper IDs, and non-root URLs for lightweight dedup."""
    norm = re.sub(r"\s+", " ", text.strip()).casefold()
    keys = set()
    for m in _ARXIV_RE.finditer(text):
        keys.add("arxiv:" + m.group(1).lower())
    if isinstance(origin, dict):
        pid = origin.get("paper_id")
        if isinstance(pid, str) and pid.strip():
            keys.add("paper:" + pid.strip().casefold())
    for m in _URL_RE.finditer(text):
        raw = m.group(0).rstrip(".,;:!?。，；：")
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower()
        path = parsed.path.rstrip("/")
        if host and path and path != "/":
            keys.add(f"url:{host}{path.lower()}")
    return norm, keys


def _item_dict(row):
    item = dict(row)
    item.pop("note")
    item["origin"] = json.loads(row["origin"]) if row["origin"] else None
    item["is_user_responsibility"] = bool(item["is_user_responsibility"])
    for field in ("keywords", "tags", "rss_sources"):
        item[field] = json.loads(item[field])
    return item


class MissingRecord(ValueError):
    pass


class Store:
    track_id = 'general'
    _local_keys = {'last_wake', 'last_chat', 'last_housekeeping', 'maintenance_cycle', 'last_report_at',
                   'tick_at', 'pressure_at', 'inbox_offset', 'last_memory_inherit_at', 'last_memory_inherit',
                   'foreground_ready_at', 'maintenance_ready_at', 'pressure_pending', 'track_resumed_at',
                   'export_cursor', 'maintenance_retry_at'}

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.data_dir / "data.db", timeout=30.0, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=30000")
        if self.db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.scheduler_mode = None
        migrations.migrate(self, _SCHEMA)

    def track(self, name=None):
        name = self.track_id if name is None else name
        row = self.db.execute('SELECT * FROM tracks WHERE id=?', (name,)).fetchone()
        if not row:
            raise MissingRecord(f'unknown track {name}')
        return row

    def for_track(self, track_id):
        if track_id == self.track_id:
            return self
        if self.track(track_id)['kind'] != 'business':
            raise ValueError('housekeeping is a maintenance service')
        scoped = copy(self)  # Same connection and transaction, independent identity.
        scoped.track_id = track_id
        scoped.scheduler_mode = None
        return scoped

    @property
    def worker_profile(self):
        return self.track()['worker_profile']

    @property
    def track_dir(self):
        if self.track_id == 'general':
            return self.data_dir
        path = self.data_dir / 'tracks' / self.track_id
        if path.resolve() != self.data_dir.resolve() / 'tracks' / self.track_id:
            raise ValueError('Invalid track directory')
        return path

    def is_paused(self):
        row = self.track()
        return bool(self.get('paused') or row['paused'] or not row['enabled'] or row['worker_state'] != 'ready')

    def resumed_at(self):
        return max(self.get('resumed_at', 0), self.get('track_resumed_at', 0))

    def invalidate(self):
        self.db.execute('UPDATE tracks SET generation=generation+1 WHERE id=?', (self.track_id,))
        if self.track_id == 'general':
            self.set('generation', self.get('generation') + 1)

    def change(self, entity_type, entity_id, operation, payload=None, now=None):
        self.db.execute('INSERT INTO changes(track_id,entity_type,entity_id,operation,payload_json,created_at) '
                        'VALUES(?,?,?,?,?,?)', (self.track_id, entity_type, str(entity_id), operation, _json(payload), _time(now)))

    def item_change(self, item_id, now):
        row = self._row(item_id)
        self.change('item', item_id, 'upsert', {**_item_dict(row), 'note': row['note']}, now)

    def has_tables(self, *names):
        rows = self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        return set(names).issubset(row[0] for row in rows)

    def _pulse_motive(self, name, amount, *, run_id=None, run_cap=None):
        mode = self.get("policy", {}).get("mode", self.scheduler_mode)
        if mode == "heartbeat" or self.is_paused() or amount <= 0:
            return
        effective = float(amount)
        if run_id and run_cap is not None:
            key = "run_pulse:" + run_id
            used = dict(self.get(key) or {})
            already = float(used.get(name, 0.0))
            effective = max(0.0, min(effective, float(run_cap) - already))
            if effective <= 0:
                return
            used[name] = already + effective
            self.set(key, used)
        self.db.execute("UPDATE motives SET phasic=min(100,phasic+?*backoff),waiting=0 "
                        "WHERE track_id=? AND name=?", (effective, self.track_id, name))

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
        if key == 'policy':
            return json.loads(self.track()['policy_json'])
        if key in self._local_keys:
            row = self.db.execute('SELECT value FROM track_runtime WHERE track_id=? AND key=?', (self.track_id, key)).fetchone()
        else:
            row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        if key == 'policy':
            self.db.execute('UPDATE tracks SET policy_json=? WHERE id=?', (_json(value), self.track_id))
            return
        if key in self._local_keys:
            self.db.execute('INSERT INTO track_runtime VALUES(?,?,?) ON CONFLICT(track_id,key) DO UPDATE SET value=excluded.value',
                            (self.track_id, key, _json(value)))
            return
        self.db.execute(
            "INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, _json(value)),
        )

    def log(self, kind, detail, now=None):
        self.db.execute(
            "INSERT INTO events(at,kind,detail,track_id) VALUES (?,?,?,?)",
            (_time(now), kind, _json(detail), self.track_id),
        )

    def events_since(self, since):
        rows = self.db.execute(
            "SELECT id,at,kind,detail FROM events WHERE track_id=? AND at>? ORDER BY at,id", (self.track_id, since)
        )
        return [{**dict(row), "detail": json.loads(row["detail"])} for row in rows]

    def _row(self, item_id):
        row = self.db.execute("SELECT * FROM items WHERE id=? AND track_id=?", (item_id, self.track_id)).fetchone()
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
        rows = self.db.execute("SELECT * FROM items WHERE track_id=? AND goal='open' ORDER BY id", (self.track_id,))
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
            WHERE track_id=? AND goal!='open' ORDER BY updated_at DESC,id DESC
        """, (self.track_id,))
        return [dict(row) for row in rows]

    def create_item(self, title, *, is_user_responsibility=False, deadline=None,
                    keywords=(), tags=(), rss_sources=(), now=None, origin=None):
        now = _time(now)
        title = title.strip()
        if not title:
            raise ValueError("item title required")
        with self.transaction():
            cursor = self.db.execute("""
                INSERT INTO items(title,is_user_responsibility,deadline,keywords,tags,
                                  rss_sources,created_at,updated_at,note,track_id,origin)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """, (title, int(is_user_responsibility), deadline, _labels(keywords),
                  _labels(tags), _labels(rss_sources), now, now,
                  f"# {title}\n\n阻塞点：待记录\n\n下一步：待记录\n", self.track_id, _origin(origin)))
            item_id = cursor.lastrowid
            if not self.activate(item_id, now):
                self.item_change(item_id, now)
            self.log("item_created", {"id": item_id, "title": title,
                                      "is_user_responsibility": bool(is_user_responsibility)}, now)
            return item_id

    def find_or_create_exploration(self, title, *, keywords=(), tags=(), rss_sources=(), now=None, origin=None):
        """A renamed research branch with the same anchors inherits the original decision."""
        title = title.strip()
        if not title:
            raise ValueError("item title required")
        signature = _anchors(_labels(values) for values in (keywords, tags, rss_sources))
        with self.transaction():
            rows = self.db.execute("SELECT id,title,goal,attention,backoff,keywords,tags,rss_sources "
                                   "FROM items WHERE track_id=? ORDER BY (goal!='open' OR attention='paused') DESC, "
                                   "(backoff<=0.25) DESC, id DESC", (self.track_id,))
            for row in rows:
                same_title = row["title"].casefold() == title.casefold()
                anchors = _anchors(row[field] for field in ("keywords", "tags", "rss_sources"))
                restricted = row["goal"] != "open" or row["attention"] == "paused" or row["backoff"] <= 0.25
                same_topic = restricted and signature[0] and signature[0] == anchors[0]
                if same_title or (any(signature) and signature == anchors) or same_topic:
                    if row["goal"] != "open" or row["attention"] == "paused":
                        raise ValueError(f"existing item {row['id']} is closed or paused")
                    return row["id"]
            return self.create_item(title, keywords=keywords, tags=tags, rss_sources=rss_sources, now=now, origin=origin)

    def activate(self, item_id, now, *, user_requested=False):
        """Place a waiting item in the pool. An evicted item keeps its goal and notes."""
        with self.transaction():
            item = self._row(item_id)
            if item["goal"] != "open" or item["attention"] == "paused":
                return False
            if item["attention"] == "active":
                return True
            active = self.db.execute("""
                SELECT * FROM items WHERE track_id=? AND goal='open' AND attention='active'
                ORDER BY is_user_responsibility, (deadline IS NOT NULL), deadline DESC,
                         tonic+phasic, id
            """, (self.track_id,)).fetchall()
            if len(active) >= self.get('policy').get('active_limit', ACTIVE_LIMIT):
                weakest = active[0]
                def priority(row):
                    deadline = row["deadline"]
                    return row["is_user_responsibility"], -(deadline if deadline is not None else float("inf"))

                if not user_requested and priority(item) <= priority(weakest):
                    return False
                self.db.execute("UPDATE items SET attention='waiting',updated_at=? WHERE id=?", (now, weakest["id"]))
                self.item_change(weakest['id'], now)
                self.log("slot_released", {"id": weakest["id"], "for": item_id}, now)
            self.db.execute("UPDATE items SET attention='active',stagnant_runs=0,updated_at=? WHERE id=?", (now, item_id))
            self.item_change(item_id, now)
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
                else:
                    self.item_change(item_id, now)
            elif action != "stop":
                raise ValueError(f"unknown control action {action}")
            if item_id is not None:
                self.invalidate()
            else:
                self.set('global_epoch', self.get('global_epoch', 0) + 1)
                self.set("generation", self.get("generation") + 1)
                self.db.execute('DELETE FROM wake_requests')
            self.log("user_control", {"action": action, "id": item_id}, now)

    def read_note(self, item_id):
        return self._row(item_id)["note"]

    def close_exploration(self, item_id, goal, *, now=None, run_id=None):
        if goal not in ("done", "abandoned", "impossible"):
            raise ValueError("invalid exploration outcome")
        now = _time(now)
        with self.transaction():
            row = self._open_item(item_id)
            if row["is_user_responsibility"] or row["attention"] == "paused":
                raise ValueError("a user decision is required to close this item")
            self.db.execute("UPDATE items SET goal=?,attention='waiting',updated_at=? WHERE id=?",
                            (goal, now, item_id))
            self.item_change(item_id, now)
            if goal == "done":
                self._pulse_motive("care", 4 if run_id else 10, run_id=run_id, run_cap=4.0 if run_id else None)
            self.log("exploration_closed", {"id": item_id, "goal": goal}, now)

    def append_note(self, item_id, text, *, now=None, kind=None, run_id=None, citations=()):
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
            self.item_change(item_id, now)
            if kind:
                body = text.removeprefix(f'- [{kind}] ')
                fid = self.db.execute('INSERT INTO findings(track_id,item_id,run_id,kind,text,origin,citations_json,created_at) '
                                      'VALUES(?,?,?,?,?,?,?,?)', (self.track_id, item_id, run_id, kind, body,
                                                                  row['origin'], _json(citations), now)).lastrowid
                self.change('finding', fid, 'upsert', self.findings(1)[0], now)
            lower = text.lower()
            is_negative = kind in ("failed", "excluded") or lower.startswith(("- [failed]", "- [excluded]"))
            if not is_negative:
                self._pulse_motive("reflection", 8, run_id=run_id, run_cap=12.0 if run_id else None)
                if "[finding]" in lower:
                    self._pulse_motive("care", 4 if run_id else 10, run_id=run_id, run_cap=4.0 if run_id else None)
            self.log("note_appended", {"id": item_id, "characters": len(text), "excerpt": text[:180]}, now)

    def replace_note(self, item_id, before, after, *, now=None):
        """Compact only the exact note version reviewed by housekeeping."""
        if not after.strip():
            raise ValueError("empty note replacement")
        with self.transaction():
            changed = self.db.execute("""
                UPDATE items SET note=?,updated_at=? WHERE id=? AND track_id=? AND note=? AND goal='open' AND attention!='paused'
            """, (after, _time(now), item_id, self.track_id, before)).rowcount
            if changed:
                self.item_change(item_id, now)
                self.log("note_compacted", {"id": item_id, "characters": len(after)}, now)
            return bool(changed)

    def findings(self, limit=50):
        rows = self.db.execute('SELECT * FROM findings WHERE track_id=? ORDER BY id DESC LIMIT ?', (self.track_id, limit))
        result = []
        for row in rows:
            record = dict(row)
            record.update(origin=json.loads(row['origin']) if row['origin'] else None,
                          citations=json.loads(record.pop('citations_json')), producer='proactive-agent', author_type='ai')
            result.append(record)
        return result

    @staticmethod
    def _idea(row):
        last = row["last_recalled"]
        data = dict(row)
        data.pop("updated_at", None)
        return {**data, "tags": json.loads(row["tags"]), "origin": json.loads(row['origin']) if row['origin'] else None,
                "cooldown_until": None if last is None else last + DAY}

    def idea(self, idea_id):
        row = self.db.execute("SELECT * FROM ideas WHERE id=? AND track_id=?", (idea_id, self.track_id)).fetchone()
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
            if self.db.execute("SELECT 1 FROM ideas WHERE text=? AND id!=? AND track_id=?", (title, idea_id, self.track_id)).fetchone():
                raise ValueError("another idea already has this text")
            self.db.execute("UPDATE ideas SET text=?,tags=?,updated_at=? WHERE id=?",
                            (title, _labels(idea["tags"] if tags is None else tags), time.time(), idea_id))
            self.change('idea', idea_id, 'upsert', self.idea(idea_id))
            self.log("idea_updated", {"id": idea_id})
            return self.idea(idea_id)

    def promote_idea(self, idea_id, **fields):
        with self.transaction():
            idea = self.idea(idea_id)
            item_id = self.create_item(idea["text"], tags=idea["tags"], origin=idea['origin'], **fields)
            self.discard_idea(idea_id)
            return item_id

    def ideas(self):
        rows = self.db.execute("SELECT * FROM ideas WHERE track_id=? ORDER BY id", (self.track_id,))
        return [self._idea(r) for r in rows]

    def add_idea(self, text, *, tags=(), now=None, origin=None, run_id=None):
        now = _time(now)
        text = text.strip()
        if not text:
            raise ValueError("idea text required")
        validated_origin = validate_origin(origin)
        norm, keys = _idea_fingerprints(text, validated_origin)
        with self.transaction():
            existing = self.db.execute("SELECT id FROM ideas WHERE track_id=? AND text=?", (self.track_id, text)).fetchone()
            if existing:
                return existing[0]
            # Lightweight approximate dedup by normalized text, paper ID, or canonical URL.
            for prior in self.ideas():
                p_norm, p_keys = _idea_fingerprints(prior["text"], prior["origin"])
                if norm == p_norm or (keys and (keys & p_keys)):
                    merged_tags = list(dict.fromkeys([*prior["tags"], *[t.strip().casefold() for t in tags if t.strip()]]))
                    if merged_tags != prior["tags"]:
                        self.db.execute("UPDATE ideas SET tags=?,updated_at=? WHERE id=?",
                                        (_json(merged_tags), now, prior["id"]))
                        self.change("idea", prior["id"], "upsert", self.idea(prior["id"]), now)
                    return prior["id"]
            limit = self.get('policy').get('idea_limit', IDEA_LIMIT)
            for row in self.db.execute('SELECT id FROM ideas WHERE track_id=? ORDER BY created_at DESC,id DESC LIMIT -1 OFFSET ?',
                                       (self.track_id, limit - 1)).fetchall():
                self.discard_idea(row[0], now=now)
            cursor = self.db.execute("INSERT INTO ideas(track_id,text,tags,created_at,updated_at,origin) VALUES (?,?,?,?,?,?)",
                                     (self.track_id, text, _labels(tags), now, now, _origin(validated_origin)))
            self.change('idea', cursor.lastrowid, 'upsert', self.idea(cursor.lastrowid), now)
            self._pulse_motive("reflection", 8, run_id=run_id, run_cap=12.0 if run_id else None)
            self.log("idea_added", {"id": cursor.lastrowid, "text": text}, now)
            return cursor.lastrowid

    def discard_idea(self, idea_id, *, now=None, reviewed=None):
        with self.transaction():
            if reviewed is not None:
                deleted = self.db.execute("DELETE FROM ideas WHERE id=? AND track_id=? AND text=? AND tags=?",
                                          (idea_id, self.track_id, reviewed["text"], _labels(reviewed["tags"]))).rowcount
            else:
                deleted = self.db.execute("DELETE FROM ideas WHERE id=? AND track_id=?", (idea_id, self.track_id)).rowcount
                if not deleted:
                    raise MissingRecord(f"unknown idea {idea_id}")
            if deleted:
                self.change('idea', idea_id, 'delete', {'id': idea_id}, now)
                self.log("idea_removed", {"id": idea_id}, now)

    def recall_ideas(self, now):
        """Return up to 2 ideas: 1 related slot + 1 exploratory cross-domain slot, with 24h cooldown."""
        with self.transaction():
            active = self.db.execute(
                "SELECT keywords,tags FROM items WHERE track_id=? AND goal='open' AND attention='active'", (self.track_id,)
            )
            anchors = {v for item in active for field in ("keywords", "tags")
                       for v in json.loads(item[field])}
            candidates = []
            for idea in self.ideas():
                last = idea["last_recalled"]
                if last is not None and now - last < DAY:
                    continue
                age_days = (now - (idea["created_at"] if last is None else last)) / DAY
                related = bool(set(idea["tags"]) & anchors or any(s in idea["text"].casefold() for s in anchors))
                rel_score = 2 * related + min(age_days / 7, 1) + random.random()
                candidates.append((rel_score, age_days, related, idea))
            if not candidates:
                return []
            first_entry = max(candidates, key=lambda c: c[0])
            selected = [first_entry[3]]
            remaining = [c for c in candidates if c[3]["id"] != first_entry[3]["id"]]
            if remaining:
                first_tags = set(first_entry[3]["tags"])
                def explore_score(c):
                    _, age_days, related, idea = c
                    disjoint = 1.0 if not (set(idea["tags"]) & first_tags) else 0.0
                    return 2.0 * (not related) + disjoint + min(age_days / 7, 1) + random.random()
                second_entry = max(remaining, key=explore_score)
                selected.append(second_entry[3])
            self.db.executemany("UPDATE ideas SET last_recalled=? WHERE id=?",
                                [(now, idea["id"]) for idea in selected])
            return selected
