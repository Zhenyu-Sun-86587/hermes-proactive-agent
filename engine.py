"""The zero-token scheduler. All three inputs share a single admission transaction."""

import json
import math
import random
from dataclasses import dataclass
from datetime import datetime
from time import time
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import ownership
from .rss import SOURCES, Source, is_excluded, normalize_excludes, validate_feed_url, validate_source_name


INBOX_COOLDOWN = 15 * 60
HOUR = 3600
DAY = 24 * HOUR
LEASE = 30 * 60
MAX_TURNS = 50
RUN_SECONDS = 900
HALF_LIFE = 3 * HOUR
BROAD_RSS_PULSE = 3.0
BROAD_RSS_INGEST_CAP = 6.0
BROAD_RSS_PHASIC_CAP = 28.0
MOTIVE_BACKOFF_RECOVERY_TAU = 12 * HOUR
LABELS = {"satisfied", "momentum", "no_progress", "blocked"}
MOTIVES = ("curiosity", "reflection", "anticipation", "care")


@dataclass(frozen=True)
class Policy:
    cycle_tokens: int = 500000
    run_tokens: int = 360000
    reserve_tokens: int = 30000
    refractory_seconds: int = 2 * HOUR
    quiet_start: int = 22
    quiet_end: int = 8
    timezone: str = "UTC"
    max_messages: int = 3
    mode: str = "pressure"

    def __post_init__(self):
        if self.cycle_tokens <= 0 or not 0 <= self.reserve_tokens <= self.cycle_tokens or self.run_tokens <= 0:
            raise ValueError("Invalid cycle, reserve or per-run budget")
        if self.refractory_seconds <= 0 or self.max_messages < 0:
            raise ValueError("Invalid refractory period or message limit")
        if not (0 <= self.quiet_start < 24 and 0 <= self.quiet_end < 24):
            raise ValueError("Quiet hours must be between 0 and 23")
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("Unknown time zone") from exc
        if self.mode not in ("pressure", "heartbeat"):
            raise ValueError("Unknown scheduler mode")


@dataclass(frozen=True)
class Run:
    id: str
    track: str
    reasons: list
    targets: list
    limit: int
    since: float
    epoch: int


_SCHEMA = """
CREATE TABLE IF NOT EXISTS pressure_history(
 id INTEGER PRIMARY KEY, at REAL NOT NULL, max_pressure REAL NOT NULL, top3_score REAL NOT NULL,
 wake INTEGER NOT NULL, members_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS pressure_history_at ON pressure_history(at);
CREATE TABLE IF NOT EXISTS motives(
 name TEXT PRIMARY KEY, tonic REAL NOT NULL DEFAULT 0, phasic REAL NOT NULL DEFAULT 0,
 backoff REAL NOT NULL DEFAULT 1, waiting INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS timers(
 id INTEGER PRIMARY KEY, at_time REAL NOT NULL, purpose TEXT NOT NULL,
 item_id INTEGER NOT NULL REFERENCES items(id), revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
 id TEXT PRIMARY KEY, track TEXT NOT NULL, started REAL NOT NULL, epoch INTEGER NOT NULL,
 cycle INTEGER NOT NULL, token_limit INTEGER NOT NULL, spent INTEGER NOT NULL DEFAULT 0,
 reserved INTEGER NOT NULL DEFAULT 0, cost REAL NOT NULL DEFAULT 0,
 targets TEXT NOT NULL, members TEXT NOT NULL, ended REAL);
CREATE UNIQUE INDEX IF NOT EXISTS one_run ON runs((1)) WHERE ended IS NULL;
CREATE INDEX IF NOT EXISTS runs_cycle ON runs(cycle);
CREATE TABLE IF NOT EXISTS run_sessions(
 run_id TEXT PRIMARY KEY REFERENCES runs(id), session_id TEXT NOT NULL UNIQUE, task_id TEXT);
CREATE INDEX IF NOT EXISTS run_session_task ON run_sessions(task_id);
CREATE TABLE IF NOT EXISTS api_attempts(
 id INTEGER PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id),request_id TEXT NOT NULL,
 bound INTEGER NOT NULL,settled INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS api_attempts_run ON api_attempts(run_id);
CREATE TABLE IF NOT EXISTS feeds(
 name TEXT PRIMARY KEY, url TEXT NOT NULL DEFAULT '',
 high INTEGER NOT NULL DEFAULT 0, broad INTEGER NOT NULL DEFAULT 1,
 exclude_keywords TEXT NOT NULL DEFAULT '[]',
 enabled INTEGER NOT NULL DEFAULT 1, baseline INTEGER NOT NULL DEFAULT 0,
 last_poll REAL, observed REAL, pending INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS feed_entries(
 source TEXT NOT NULL REFERENCES feeds(name), entry_id TEXT NOT NULL, title TEXT NOT NULL,
 link TEXT NOT NULL, summary TEXT NOT NULL, seen_at REAL NOT NULL,
 PRIMARY KEY(source,entry_id));
CREATE TABLE IF NOT EXISTS deliveries(at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS deliveries_at ON deliveries(at);
CREATE TABLE IF NOT EXISTS outbox(
 id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, target TEXT NOT NULL, digest TEXT NOT NULL UNIQUE,
 text TEXT NOT NULL, report_through REAL, created_at REAL NOT NULL, retry_at REAL NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending');
"""


def timestamp(now):
    return time() if now is None else now


def top_scores(scores):
    top = sorted(scores, reverse=True)[:3]
    return max(top, default=0), sum(p * w for p, w in zip(top, (1, 0.5, 0.25)))


def hazard(scores, seconds):
    """Probability integrated over a heartbeat interval at the observed pressure."""
    maximum, score = top_scores(scores)
    if maximum >= 100 or score >= 120:
        return 1.0
    if score <= 50:
        return 0.0
    rate_per_hour = 2 * ((score - 50) / 70) ** 2
    return -math.expm1(-rate_per_hour * seconds / HOUR)


class Engine:
    def __init__(self, store, policy=Policy(), now=None):
        self.store = store
        self.db = store.db
        self.policy = policy
        now = timestamp(now)
        store.scheduler_mode = policy.mode
        if not store.has_tables("motives", "feeds", "feed_entries", "timers", "runs", "deliveries",
                                "run_sessions", "pressure_history", "api_attempts", "outbox"):
            self.db.executescript(_SCHEMA)
        motives = {row[0] for row in self.db.execute("SELECT name FROM motives")}
        feed_cols = {row[1] for row in self.db.execute("PRAGMA table_info(feeds)")}
        need_feed_migration = not {"url", "high", "broad", "exclude_keywords"}.issubset(feed_cols)
        feeds_seeded = bool(store.get("feeds_seeded", False))
        if store.get("origin") is not None and motives.issuperset(MOTIVES) and not need_feed_migration and feeds_seeded:
            return
        with store.transaction():
            self.db.executemany("INSERT OR IGNORE INTO motives(name) VALUES(?)", [(n,) for n in MOTIVES])
            feed_cols = {row[1] for row in self.db.execute("PRAGMA table_info(feeds)")}
            for col, spec in (("url", "TEXT NOT NULL DEFAULT ''"), ("high", "INTEGER NOT NULL DEFAULT 0"),
                              ("broad", "INTEGER NOT NULL DEFAULT 1"), ("exclude_keywords", "TEXT NOT NULL DEFAULT '[]'")):
                if col not in feed_cols:
                    self.db.execute(f"ALTER TABLE feeds ADD COLUMN {col} {spec}")
            if not store.get("feeds_seeded", False):
                for name, src in SOURCES.items():
                    excludes = json.dumps(list(src.exclude_keywords))
                    self.db.execute(
                        "INSERT OR IGNORE INTO feeds(name,url,high,broad,exclude_keywords) VALUES(?,?,?,?,?)",
                        (name, src.url, int(src.high), int(src.broad), excludes),
                    )
                    self.db.execute(
                        "UPDATE feeds SET url=?,high=?,broad=?,exclude_keywords=? WHERE name=? AND url=''",
                        (src.url, int(src.high), int(src.broad), excludes, name),
                    )
                store.set("feeds_seeded", True)
            if store.get("origin") is None:
                store.set("origin", now)
                store.set("pressure_at", now)
                store.set("tick_at", now)
                store.set("maintenance_cycle", 0)

    def _cycle(self, now):
        return int((now - self.store.get("origin")) // DAY)

    def _budget(self, now):
        row = self.db.execute(
            "SELECT coalesce(sum(spent),0),coalesce(sum(CASE WHEN track='housekeeping' THEN spent END),0)"
            " FROM runs WHERE cycle=?", (self._cycle(now),)
        ).fetchone()
        spent, housekeeping = row
        p = self.policy
        elapsed = ((now - self.store.get("origin")) % DAY) / DAY
        pacing = min(1.0, max(0.1, elapsed * p.cycle_tokens / spent)) if spent else 1.0
        return dict(cycle_tokens=p.cycle_tokens, spent=spent, reserve_tokens=p.reserve_tokens,
                    run_tokens=p.run_tokens, pacing=pacing, reserved_for_housekeeping=max(0, p.reserve_tokens - housekeeping))

    def _allowance(self, track, now):
        b = self._budget(now)
        reserve = b["reserved_for_housekeeping"] if track == "foreground" else 0
        return max(0, min(b["run_tokens"], b["cycle_tokens"] - b["spent"] - reserve))

    def _quiet(self, now):
        hour = datetime.fromtimestamp(now, ZoneInfo(self.policy.timezone)).hour
        start, end = self.policy.quiet_start, self.policy.quiet_end
        return start <= hour < end if start <= end else hour >= start or hour < end

    def can_send(self, now=None):
        now = timestamp(now)
        count = self.db.execute("SELECT count(*) FROM deliveries WHERE at>?", (now - DAY,)).fetchone()[0]
        return not self.store.get("paused", False) and not self._quiet(now) and count < self.policy.max_messages

    def mark_sent(self, now=None, *, reset_care=True):
        now = timestamp(now)
        with self.store.transaction():
            self._advance(now)
            self.db.execute("INSERT INTO deliveries VALUES(?)", (now,))
            if reset_care:
                self.db.execute("UPDATE motives SET tonic=0,phasic=0,backoff=1,waiting=0 WHERE name='care'")
            else:
                self.db.execute("UPDATE motives SET tonic=tonic*0.65,phasic=phasic*0.5 WHERE name='care'")
            self.record_pressure(now, force=True)

    def _active(self):
        return self.db.execute("SELECT * FROM items WHERE goal='open' AND attention='active' ORDER BY id").fetchall()

    def _pressure(self):
        members = [(str(r["id"]), r) for r in self._active()]
        members.extend((r["name"], r) for r in self.db.execute("SELECT * FROM motives WHERE waiting=0"))
        return {
            key: dict(tonic=r["tonic"], phasic=r["phasic"], backoff=r["backoff"],
                      total=min(100.0, r["tonic"] + r["phasic"]))
            for key, r in members
        }

    def member_labels(self):
        return {"curiosity": "好奇探索", "reflection": "内省联结",
                "anticipation": "前瞻协助", "care": "自然交流",
                **{str(r["id"]): r["title"] for r in self.db.execute("SELECT id,title FROM items")}}

    def record_pressure(self, now, *, wake=False, force=False):
        last = self.db.execute("SELECT max(at) FROM pressure_history").fetchone()[0]
        if not (wake or force) and last is not None and now - last < 60:
            return
        members = self._pressure()
        maximum, score = top_scores(r["total"] for r in members.values())
        self.db.execute("INSERT INTO pressure_history(at,max_pressure,top3_score,wake,members_json)"
                        " VALUES(?,?,?,?,?)", (now, maximum, score, wake, json.dumps(members)))
        self.db.execute("DELETE FROM pressure_history WHERE at<?", (now - 7 * DAY,))
        self.db.execute("DELETE FROM pressure_history WHERE id IN (SELECT id FROM pressure_history "
                        "ORDER BY at DESC,id DESC LIMIT -1 OFFSET 2000)")

    def pressure_history(self, hours, now=None):
        now = timestamp(now)
        rows = self.db.execute("SELECT * FROM pressure_history WHERE at BETWEEN ? AND ? ORDER BY at,id",
                               (now - hours * HOUR, now))
        series = [dict(at=r["at"], max_pressure=r["max_pressure"], top3_score=r["top3_score"],
                       wake=bool(r["wake"]), members=json.loads(r["members_json"])) for r in rows]
        return {"hours": hours, "series": series, "labels": self.member_labels()}

    def schedule_state(self, now, timers):
        origin = self.store.get("origin")
        interval = self.store.get("tick_seconds", 60)
        tick = self.store.get("last_heartbeat_at")
        heartbeat = max(now, (tick if tick is not None else now) + interval)
        last = self.store.get("last_wake")
        cooldown = None if last is None else last + self.policy.refractory_seconds
        first = max(self.store.get("resumed_at"), last if last is not None else origin - 1)
        deadline = min((r["deadline"] for r in self._active() if r["is_user_responsibility"]
                        and r["deadline"] is not None and r["deadline"] > first), default=None)
        timer = min((r["at_time"] for r in timers), default=None)
        report = origin + (self.store.get("maintenance_cycle") + 1) * DAY
        # Deadlines bypass pressure cooldown. In fixed cadence mode all foreground work waits.
        gate = (last if last is not None else origin) + self.policy.refractory_seconds
        earliest = gate if self.policy.mode == "heartbeat" else cooldown or now
        # Compare actual evaluation slots. Ties retain tick() priority: maintenance,
        # deadline, timer, feed, then the probabilistic pressure evaluation.
        def evaluation(at):
            steps = max(0, math.ceil((at - heartbeat) / interval))
            return heartbeat + steps * interval

        period = report if self._allowance("housekeeping", now) else origin + (self._cycle(now) + 1) * DAY
        candidates = [(evaluation(period), "period_report")]
        if self._allowance("foreground", now):
            if deadline is not None:
                eligible = max(deadline, gate) if self.policy.mode == "heartbeat" else deadline
                candidates.append((evaluation(eligible), "deadline"))
            if timer is not None:
                candidates.append((evaluation(max(earliest, timer)), "timer"))
            pending_feed = self.db.execute("SELECT 1 FROM feeds WHERE enabled=1 AND pending=1 LIMIT 1").fetchone()
            if pending_feed:
                candidates.append((evaluation(earliest), "rss"))
            scores = (r["total"] for r in self._pressure().values())
            if self.policy.mode == "heartbeat" or earliest > heartbeat or hazard(scores, interval) > 0:
                reason = "refractory_cooldown" if earliest > heartbeat else "heartbeat"
                candidates.append((evaluation(earliest), reason))
        estimate, reason = min(candidates, key=lambda c: c[0])
        if self.store.get("paused"):
            estimate, reason = None, "paused"
        elif self._running():
            estimate, reason = None, "running"
        return dict(tick_seconds=interval, last_tick_at=tick, next_heartbeat_at=heartbeat,
                    last_wake_at=last, refractory_until=cooldown, next_timer_at=timer,
                    next_deadline_at=deadline, last_report_at=self.store.get("last_report_at"),
                    next_report_at=report, estimated_next_run_at=estimate, estimated_next_reason=reason)

    def _advance(self, now):
        previous = self.store.get("pressure_at")
        if now <= previous:
            return
        self.store.set("pressure_at", now)
        if self.policy.mode == "heartbeat":
            return
        # Evidence ages in wall time, including pauses and time outside the active pool.
        decay = 2 ** (-(now - previous) / HALF_LIFE)
        self.db.execute("UPDATE items SET phasic=phasic*? WHERE goal='open' AND phasic>0", (decay,))
        self.db.execute("UPDATE motives SET phasic=phasic*? WHERE phasic>0", (decay,))
        start = max(previous, self.store.get("resumed_at", 0))
        items = self._active()
        pace = self._budget(now)["pacing"]
        urgent = any(r["is_user_responsibility"] and r["tonic"] + r["phasic"] >= 85 for r in items)
        exploratory = 0.35 if urgent else 1.0
        for r in items:
            begin = max(start, r["updated_at"])
            dt = max(0, now - begin)
            k = pace * r["backoff"]
            if r["is_user_responsibility"]:
                if r["deadline"] is not None:
                    growth = 4.0 * dt / HOUR
                    deadline = r["deadline"]
                    # Integral of a rising rate as the deadline approaches.
                    def proximity(at):
                        return math.exp(-max(deadline - at, 0) / (8 * HOUR))
                    growth += 65 * (proximity(now) - proximity(begin))
                    tonic = min(100.0, r["tonic"] + k * growth)
                else:
                    tonic = max(r["tonic"], 55 + (r["tonic"] - 55) * math.exp(-k * exploratory * dt / (72 * HOUR)))
            else:
                tonic = 65 + (r["tonic"] - 65) * math.exp(-k * exploratory * dt / (20 * HOUR))
            self.db.execute("UPDATE items SET tonic=? WHERE id=?", (tonic, r["id"]))

        chat_at = self.store.get("last_chat")
        last_chat = self.store.get("origin") if chat_at is None else chat_at
        dt_wall = max(0, now - start)
        for r in self.db.execute("SELECT * FROM motives WHERE waiting=0").fetchall():
            backoff = r["backoff"]
            if backoff < 1.0 and dt_wall > 0:
                backoff = 1.0 - (1.0 - backoff) * math.exp(-dt_wall / MOTIVE_BACKOFF_RECOVERY_TAU)
                if backoff > 0.995:
                    backoff = 1.0
            k = pace * backoff
            if r["name"] == "care":
                dt = max(0, now - start)
                tonic = 68 + (r["tonic"] - 68) * math.exp(-k * exploratory * dt / DAY)
                long_idle = max(0, now - max(start, last_chat + DAY))
                tonic = min(100.0, tonic + k * long_idle / HOUR)
            elif r["name"] == "reflection":
                dt = max(0, now - max(start, last_chat + 30 * 60))
                if not dt or not self._has_reflection_material():
                    if backoff != r["backoff"]:
                        self.db.execute("UPDATE motives SET backoff=? WHERE name=?", (backoff, r["name"]))
                    continue
                tonic = 60 + (r["tonic"] - 60) * math.exp(-k * exploratory * dt / (28 * HOUR))
            elif r["name"] == "anticipation":
                if chat_at is None:
                    if backoff != r["backoff"]:
                        self.db.execute("UPDATE motives SET backoff=? WHERE name=?", (backoff, r["name"]))
                    continue
                dt_fast = max(0, min(now, chat_at + DAY) - max(start, chat_at + 15 * 60))
                dt_slow = max(0, min(now, chat_at + 3 * DAY) - max(start, chat_at + DAY))
                rate = k * (0.65 if urgent else 1.0)
                tonic = 72 + (r["tonic"] - 72) * math.exp(-rate * (dt_fast / (12 * HOUR) + dt_slow / (48 * HOUR)))
                dt_floor = max(0, now - max(start, chat_at + 3 * DAY))
                if dt_floor > 0 and tonic < 50.0 and self._has_reflection_material():
                    tonic = 50.0 + (tonic - 50.0) * math.exp(-rate * dt_floor / (72 * HOUR))
            else:
                undisturbed = max(0, now - max(start, last_chat + 15 * 60))
                tonic = 65 + (r["tonic"] - 65) * math.exp(-k * exploratory * undisturbed / (24 * HOUR))
            self.db.execute("UPDATE motives SET tonic=?,backoff=? WHERE name=?", (tonic, backoff, r["name"]))

    def _has_reflection_material(self):
        if self.db.execute("SELECT EXISTS(SELECT 1 FROM items WHERE goal='open') "
                           "OR EXISTS(SELECT 1 FROM ideas)").fetchone()[0]:
            return True
        for name in ("knowledge.md", "interests.md"):
            path = self.store.data_dir / name
            if path.is_file() and path.read_text(encoding="utf-8").strip():
                return True
        return False

    def _pulse(self, text, source, amount, now, *, paused=False, curiosity_budget=None):
        matched = []
        has_open_match = False
        folded = text.casefold()
        feed_meta = self.db.execute("SELECT broad FROM feeds WHERE name=?", (source,)).fetchone() if source else None
        is_broad = bool(feed_meta["broad"]) if feed_meta is not None else True
        for r in self.db.execute("SELECT * FROM items WHERE goal='open' "
                                 "ORDER BY is_user_responsibility DESC,id").fetchall():
            keywords = json.loads(r["keywords"]) + json.loads(r["tags"])
            bound_sources = json.loads(r["rss_sources"])
            keyword_hit = any(k.casefold() in folded for k in keywords if k)
            source_hit = source in bound_sources and not is_broad
            if not source_hit and not keyword_hit:
                continue
            has_open_match = True
            if source is None and r["is_user_responsibility"]:
                self.store.log("responsibility_mentioned", {"id": r["id"]}, now)
                if not paused and r["deadline"] is None and r["backoff"] < 1.0:
                    self.db.execute("UPDATE items SET backoff=1 WHERE id=?", (r["id"],))
            if paused or r["attention"] == "paused":
                continue
            if r["attention"] == "active" or self.store.activate(r["id"], now):
                matched.append(r["id"])
        if paused or self.policy.mode == "heartbeat":
            return 0.0
        if len(matched) > 1:
            # A later promotion can displace an earlier match from the active pool.
            active = self.db.execute("SELECT id FROM items WHERE goal='open' AND attention='active'")
            matched = {row[0] for row in active}.intersection(matched)
        pulse = amount * (1.25 if len(matched) > 1 else 1)
        for item_id in matched:
            self.db.execute("UPDATE items SET phasic=min(100,phasic+?*backoff) WHERE id=? AND attention='active'", (pulse, item_id))
        if source is None and text.strip():
            self.db.execute("UPDATE motives SET phasic=min(100,phasic+?*backoff),waiting=0 "
                            "WHERE name='anticipation'", (4 if has_open_match else 10,))
        if source and not matched:
            if is_broad:
                delta = BROAD_RSS_PULSE if curiosity_budget is None else min(BROAD_RSS_PULSE, max(0.0, curiosity_budget))
                if delta > 0:
                    self.db.execute(
                        "UPDATE motives SET phasic=CASE WHEN phasic>=? THEN phasic ELSE min(?,phasic+?*backoff) END, "
                        "waiting=0 WHERE name='curiosity'",
                        (BROAD_RSS_PHASIC_CAP, BROAD_RSS_PHASIC_CAP, delta),
                    )
                return delta
            self.db.execute("UPDATE motives SET phasic=min(100,phasic+?*backoff),waiting=0 WHERE name='curiosity'", (amount,))
        return 0.0

    def chat(self, text, now=None):
        now = timestamp(now)
        with self.store.transaction():
            paused = self.store.get("paused", False)
            if not paused:
                self._advance(now)
            self.store.set("last_chat", now)
            self._pulse(text, None, 12.0, now, paused=paused)
            self.record_pressure(now)

    def sources(self):
        return {
            r["name"]: Source(
                r["url"], bool(r["high"]), bool(r["broad"]),
                tuple(json.loads(r["exclude_keywords"])),
            )
            for r in self.db.execute("SELECT name,url,high,broad,exclude_keywords FROM feeds WHERE url!='' ORDER BY name")
        }

    def source_records(self):
        return {
            r["name"]: {
                "url": r["url"],
                "enabled": bool(r["enabled"]),
                "pending": bool(r["pending"]),
                "high": bool(r["high"]),
                "broad": bool(r["broad"]),
                "exclude_keywords": json.loads(r["exclude_keywords"]),
                "last_poll": r["last_poll"],
            }
            for r in self.db.execute("SELECT * FROM feeds ORDER BY name")
        }

    def add_source(self, name, url, *, high=False, broad=True, exclude_keywords=(), enabled=True):
        name = validate_source_name(name)
        url = validate_feed_url(url)
        excludes = list(normalize_excludes(exclude_keywords))
        with self.store.transaction():
            if self.db.execute("SELECT 1 FROM feeds WHERE name=?", (name,)).fetchone():
                raise ValueError(f"RSS 源已存在: {name}")
            self.db.execute(
                "INSERT INTO feeds(name,url,high,broad,exclude_keywords,enabled) VALUES(?,?,?,?,?,?)",
                (name, url, int(bool(high)), int(bool(broad)), json.dumps(excludes), int(bool(enabled))),
            )
            self.store.set("generation", self.store.get("generation") + 1)
            self.store.log("source.added", {"name": name, "url": url, "high": bool(high),
                                            "broad": bool(broad), "exclude_keywords": excludes, "enabled": bool(enabled)})
        return {"name": name, **self.source_records()[name]}

    def update_source(self, name, *, url=None, high=None, broad=None, exclude_keywords=None, enabled=None):
        from .store import MissingRecord
        with self.store.transaction():
            row = self.db.execute("SELECT * FROM feeds WHERE name=?", (name,)).fetchone()
            if not row:
                raise MissingRecord(f"Unknown feed: {name}")
            updates = {}
            if url is not None:
                cleaned = validate_feed_url(url)
                if cleaned != row["url"]:
                    updates.update(url=cleaned, baseline=0, pending=0, last_poll=None)
            if high is not None:
                updates["high"] = int(bool(high))
            if broad is not None:
                updates["broad"] = int(bool(broad))
            if exclude_keywords is not None:
                updates["exclude_keywords"] = json.dumps(list(normalize_excludes(exclude_keywords)))
            if enabled is not None and int(bool(enabled)) != row["enabled"]:
                updates.update(enabled=int(bool(enabled)), pending=0, baseline=0, last_poll=None)
            if updates:
                assignments = ", ".join(f"{k}=?" for k in updates)
                self.db.execute(f"UPDATE feeds SET {assignments} WHERE name=?", (*updates.values(), name))
                self.store.set("generation", self.store.get("generation") + 1)
                self.store.log("source.updated", {"name": name, "fields": sorted(updates)})
        return {"name": name, **self.source_records()[name]}

    def delete_source(self, name):
        from .store import MissingRecord
        with self.store.transaction():
            if not self.db.execute("SELECT 1 FROM feeds WHERE name=?", (name,)).fetchone():
                raise MissingRecord(f"Unknown feed: {name}")
            self.db.execute("DELETE FROM feed_entries WHERE source=?", (name,))
            self.db.execute("DELETE FROM feeds WHERE name=?", (name,))
            self.store.set("generation", self.store.get("generation") + 1)
            self.store.log("source.deleted", {"name": name})
        return {"deleted": True, "name": name}

    def toggle_source(self, name, enabled):
        if not self.db.execute("SELECT 1 FROM feeds WHERE name=?", (name,)).fetchone():
            raise ValueError("Unknown feed")
        self.db.execute("UPDATE feeds SET enabled=?,pending=0,baseline=0,last_poll=NULL WHERE name=? AND enabled!=?",
                        (int(enabled), name, int(enabled)))

    def ingest(self, name, entries, now=None, epoch=None):
        now = timestamp(now)
        with self.store.transaction():
            feed = self.db.execute("SELECT * FROM feeds WHERE name=?", (name,)).fetchone()
            if not feed:
                raise ValueError("Unknown feed")
            if self.store.get("paused", False) or not feed["enabled"]:
                return
            if epoch is not None and epoch != self.store.get("generation", 0):
                return
            excludes = json.loads(feed["exclude_keywords"])
            is_high = bool(feed["high"])
            self._advance(now)
            baseline = feed["baseline"] and feed["observed"] >= self.store.get("resumed_at", 0)
            broad_budget = BROAD_RSS_INGEST_CAP
            new = 0
            for entry_id, title, link, summary in entries:
                if not entry_id or is_excluded((entry_id, title, link, summary), excludes):
                    continue
                inserted = self.db.execute(
                    "INSERT OR IGNORE INTO feed_entries VALUES(?,?,?,?,?,?)",
                    (name, entry_id, title[:512], link[:2048], summary[:2048], now)
                ).rowcount
                if inserted:
                    new += 1
                    if baseline:
                        used = self._pulse(title + " " + summary[:2048], name, 20.0, now, curiosity_budget=broad_budget)
                        if used:
                            broad_budget = max(0.0, broad_budget - used)
                elif summary:
                    # Refresh entries cached before Atom content was ingested, without a second pulse.
                    self.db.execute("UPDATE feed_entries SET summary=? WHERE source=? AND entry_id=? AND summary=''",
                                    (summary[:2048], name, entry_id))
            pending = bool(baseline and (feed["pending"] or (new and is_high)))
            self.db.execute("UPDATE feeds SET baseline=1,observed=?,pending=? WHERE name=?",
                            (now, int(pending), name))
            if new or not baseline:
                self.store.log("rss.update" if baseline else "rss.baseline", {"source": name, "entries": new}, now)

            self.record_pressure(now)

    def entries(self, query="", limit=12):
        rows = self.db.execute(
            "SELECT e.* FROM feed_entries e JOIN feeds f ON f.name=e.source WHERE f.enabled=1 "
            "AND (instr(lower(e.title),lower(?)) OR instr(lower(e.source),lower(?)) OR instr(lower(e.summary),lower(?))) "
            "ORDER BY seen_at DESC, e.rowid ASC LIMIT ?", (query, query, query, min(max(1, limit), 30))
        )
        return [dict(r) for r in rows]

    def schedule(self, at_time, purpose, item_id, now=None):
        now = timestamp(now)
        with self.store.transaction():
            if at_time < now + self.policy.refractory_seconds or not math.isfinite(at_time):
                raise ValueError("Review time is inside the minimum scheduling interval")
            r = self.db.execute("SELECT goal,attention,backoff,revision FROM items WHERE id=?", (item_id,)).fetchone()
            if not r or r["goal"] != "open" or r["attention"] == "paused" or r["backoff"] <= 0.25:
                raise ValueError("Item cannot receive a scheduled review")
            self._prune_timers()
            if self.db.execute("SELECT count(*) FROM timers").fetchone()[0] >= 8:
                raise ValueError("All eight review slots are occupied")
            if self.store.get("paused", False) or not purpose.strip():
                raise ValueError("A review requires an active system and a purpose")
            cursor = self.db.execute("INSERT INTO timers(at_time,purpose,item_id,revision) VALUES(?,?,?,?)",
                                     (at_time, purpose[:512], item_id, r["revision"]))
            self.store.log("timer.scheduled", {"item": item_id, "at": at_time, "purpose": purpose[:512]}, now)
            return cursor.lastrowid

    def _prune_timers(self):
        self.db.execute("DELETE FROM timers WHERE NOT EXISTS (SELECT 1 FROM items i WHERE "
                        "i.id=timers.item_id AND i.goal='open' AND i.attention!='paused' AND i.backoff>0.25 "
                        "AND i.revision=timers.revision)")

    def snapshot(self, now=None):
        now = timestamp(now)
        run = self.db.execute("SELECT id FROM runs WHERE ended IS NULL").fetchone()
        return dict(paused=self.store.get("paused", False), pressure=self._pressure(), budget=self._budget(now),
                    sources={r[0]: bool(r[1]) for r in self.db.execute("SELECT name,enabled FROM feeds")},
                    timers=[dict(r) for r in self.db.execute(
                        "SELECT t.id,t.at_time,t.purpose,t.item_id FROM timers t JOIN items i ON i.id=t.item_id "
                        "WHERE i.goal='open' AND i.attention!='paused' AND i.backoff>0.25 AND i.revision=t.revision "
                        "ORDER BY t.at_time,t.id")],
                    running=run[0] if run else None)

    def _running(self):
        return self.db.execute("SELECT * FROM runs WHERE ended IS NULL").fetchone()

    def _current(self, run, now):
        return (run is not None and run["ended"] is None
                and run["epoch"] == self.store.get("generation", 0)
                and not self.store.get("paused", False)
                and run["cycle"] == self._cycle(now) and now - run["started"] < LEASE
                and ownership.alive(self.store, run["id"]))

    def is_current(self, run_id, now=None):
        run = self._running()
        return bool(run and run["id"] == run_id and self._current(run, timestamp(now)))

    def remaining(self, run_id, now=None):
        now = timestamp(now)
        run = self._running()
        if not run or run["id"] != run_id or not self._current(run, now):
            return 0
        return max(0, min(run["token_limit"] - run["spent"], self._allowance(run["track"], now)))

    def reserve(self, run_id, bound, now=None):
        with self.store.transaction():
            if not 0 < bound <= self.remaining(run_id, now):
                raise ValueError("Run stopped, expired, or has insufficient token budget")
            self.db.execute("UPDATE runs SET spent=spent+?,reserved=reserved+? WHERE id=?", (bound, bound, run_id))

    def settle(self, run_id, bound, tokens, cost=0, now=None):
        """A returned invoice belongs to the admitted run even after pause or rollover."""
        with self.store.transaction():
            if tokens < 0 or bound <= 0:
                raise ValueError("Invalid token invoice")
            updated = self.db.execute(
                "UPDATE runs SET spent=spent-?+?,reserved=reserved-?,cost=cost+coalesce(?,0) WHERE id=? AND reserved>=?",
                (bound, tokens, bound, cost, run_id, bound),
            ).rowcount
            if not updated:
                raise ValueError("No corresponding request reservation")
            self.store.log("usage", {"run": run_id, "tokens": tokens, "cost": cost}, timestamp(now))
            if tokens > bound:
                self.store.log("request.overrun", {"run": run_id, "reserved": bound, "actual": tokens}, timestamp(now))
                self.finish(run_id, None, now, reason="token_overrun")

    def account(self, run_id, tokens, cost=0, now=None):
        if tokens < 0:
            raise ValueError("Invalid token invoice")
        with self.store.transaction():
            updated = self.db.execute("UPDATE runs SET spent=spent+?,cost=cost+coalesce(?,0) WHERE id=?", (tokens, cost, run_id)).rowcount
            if not updated:
                raise ValueError("Unknown run")
            self.store.log("usage", {"run": run_id, "tokens": tokens, "cost": cost}, timestamp(now))

    def _discharge(self, key, label):
        if key in MOTIVES:
            table, predicate = "motives", "name=? AND waiting=0"
        else:
            table, predicate = "items", "id=? AND attention='active' AND goal='open'"
        if label == "satisfied":
            change = "tonic=0,phasic=0,backoff=1"
        elif label == "momentum":
            change = "tonic=65,phasic=0"
        elif label == "no_progress":
            change = "tonic=min(100,tonic+phasic)/2,phasic=0,backoff=backoff/2"
        else:
            change = "tonic=0,phasic=0," + ("waiting=1" if key in MOTIVES else "attention='waiting'")
        self.db.execute(f"UPDATE {table} SET {change} WHERE {predicate}", (key,))

    def _finish(self, run, labels, now, *, reason=None, child_exit=None):
        valid = run["epoch"] == self.store.get("generation", 0) and not self.store.get("paused", False)
        if valid and run["track"] == "foreground":
            members = json.loads(run["members"])
            findings = {str(r[0]) for r in self.db.execute(
                "SELECT json_extract(detail,'$.id') FROM events WHERE at>=? "
                "AND ((kind='foreground_action' AND json_extract(detail,'$.run')=? AND json_extract(detail,'$.finding') IS NOT NULL) "
                "OR (kind='note_appended' AND lower(json_extract(detail,'$.excerpt')) LIKE '%[finding]%'))",
                (run["started"], run["id"]))}
            if labels is None:
                labels_used = {key: "momentum" if key in findings else "no_progress"
                               for key in json.loads(run["targets"])}
            else:
                labels_used = labels
            sent = self.db.execute(
                "SELECT 1 FROM events WHERE at>=? AND kind='delivery.sent' "
                "AND json_extract(detail,'$.run')=? LIMIT 1", (run["started"], run["id"])).fetchone()
            delivered = bool(sent or self.db.execute(
                "SELECT 1 FROM events WHERE at>=? AND kind='delivery.queued' "
                "AND json_extract(detail,'$.run')=? LIMIT 1", (run["started"], run["id"])).fetchone())
            for key, label in labels_used.items():
                if key not in members or label not in LABELS:
                    raise ValueError(f"Unknown pressure member or release label: {key} {label}")
                diminish_backoff = None
                if key not in MOTIVES:
                    item_row = self.db.execute(
                        "SELECT is_user_responsibility, deadline, goal, attention, stagnant_runs, backoff FROM items WHERE id=?",
                        (key,),
                    ).fetchone()
                    if item_row and item_row["goal"] == "open" and item_row["attention"] == "active":
                        if not item_row["is_user_responsibility"]:
                            if key in findings or delivered:
                                self.db.execute("UPDATE items SET stagnant_runs=0 WHERE id=?", (key,))
                            elif label == "satisfied":
                                stagnant = item_row["stagnant_runs"] + 1
                                self.db.execute("UPDATE items SET stagnant_runs=? WHERE id=?", (stagnant, key))
                                if stagnant >= 2:
                                    label = "blocked"
                                    self.store.log("exploration_stagnant",
                                                   {"id": int(key), "stagnant_runs": stagnant, "action": "waiting"}, now)
                                else:
                                    label = "no_progress"
                        elif item_row["deadline"] is None and label == "satisfied" and (key in findings or delivered):
                            diminish_backoff = max(0.25, item_row["backoff"] * 0.5)
                if key != "care" or not sent:
                    self._discharge(key, label)
                if diminish_backoff is not None:
                    self.db.execute("UPDATE items SET backoff=? WHERE id=?", (diminish_backoff, key))
        self.db.execute("UPDATE runs SET ended=? WHERE id=?", (now, run["id"]))
        ownership.retire(self.store, run["id"])
        self.store.log("run.finished", {"run": run["id"], "interrupted": labels is None, "valid": valid,
                                        "reason": reason or ("completed" if labels is not None else "unknown"),
                                        "child_exit": child_exit, "labels": labels,
                                        "tokens": run["spent"], "unsettled": run["reserved"]}, now)

        self.record_pressure(now, force=True)

    def finish(self, run_id, labels, now=None, *, reason=None, child_exit=None):
        with self.store.transaction():
            run = self._running()
            if run and run["id"] == run_id:
                self._finish(run, labels, timestamp(now), reason=reason, child_exit=child_exit)

    def _discard_paused_events(self):
        resumed = self.store.get("resumed_at", 0)
        if resumed > self.store.get("tick_at"):
            self.db.execute("DELETE FROM timers WHERE at_time<=?", (resumed,))
            self.db.execute("UPDATE feeds SET pending=0 WHERE observed<?", (resumed,))
            self.store.set("maintenance_cycle", self._cycle(resumed))

    def _recover_run(self, run, now):
        key = "release:" + run["id"]
        labels = self.store.get(key)
        self._finish(run, labels, now, reason="scheduler_restart" if labels is None else None)
        self.db.execute("DELETE FROM state WHERE key IN (?,?)", (key, "turn_limit:" + run["id"]))

    def restart(self, now=None, *, tick_seconds=None):
        """Recover after taking the process lock. Regular single ticks keep their due timers."""
        now = timestamp(now)
        with self.store.transaction():
            run = self._running()
            if run:
                self._recover_run(run, now)
            if tick_seconds is not None and now - self.store.get("tick_at") <= 2 * tick_seconds:
                return
            # On a missed stretch of external ticks, evaluate only the current heartbeat window.
            cutoff = now if tick_seconds is None else now - tick_seconds
            self.db.execute("DELETE FROM timers WHERE at_time<=?", (cutoff,))
            self._discard_paused_events()
            self.store.set("tick_at", cutoff)

    def _admit(self, track, reasons, targets, now, limit):
        since = self.store.get("last_wake", 0)
        run = Run(uuid4().hex, track, reasons, targets, limit, since, self.store.get("generation", 0))
        pressure = self._pressure()
        self.db.execute(
            "INSERT INTO runs(id,track,started,epoch,cycle,token_limit,targets,members) VALUES(?,?,?,?,?,?,?,?)",
            (run.id, track, now, run.epoch, self._cycle(now), limit, json.dumps(targets), json.dumps(list(pressure)))
        )
        self.store.log("run.started", {"run": run.id, "track": track, "reasons": reasons, "targets": targets,
                                       "pressure": pressure, "limit": limit}, now)
        return run

    def tick(self, now=None, housekeeping_due=False, draw=None, *, force=False):
        now = timestamp(now)
        with self.store.transaction():
            self.store.set("last_heartbeat_at", now)
            run = self._tick(now, housekeeping_due, draw, force=force)
            self.record_pressure(now, wake=run is not None)
            return run

    def _pick_pressure_target(self, scores, now):
        recent = [
            json.loads(r["targets"])[0]
            for r in self.db.execute(
                "SELECT targets FROM runs WHERE track='foreground' ORDER BY started DESC, rowid DESC LIMIT 2"
            )
            if json.loads(r["targets"])
        ]
        no_deadline_items = {
            str(r[0]) for r in self.db.execute(
                "SELECT id FROM items WHERE goal='open' AND attention='active' AND deadline IS NULL"
            )
        }
        quiet = self._quiet(now)

        def effective(key):
            total = scores[key]
            if key == "care" and quiet and total < 100:
                return -1.0
            if key not in MOTIVES and key not in no_deadline_items:
                return total
            if total >= 100:
                return total
            if len(recent) >= 2 and recent[0] == key and recent[1] == key:
                return total * 0.55
            if recent and recent[0] == key:
                return total * 0.70
            return total

        return max(scores, key=lambda k: (effective(k), scores[k]))

    def _tick(self, now, housekeeping_due, draw, *, force=False):
        now = timestamp(now)
        with self.store.transaction():
            if self.store.get("paused", False):
                return None
            current = self._running()
            if current:
                if now - current["started"] < LEASE:
                    return None
                self._recover_run(current, now)

            previous = self.store.get("tick_at")
            resumed = self.store.get("resumed_at", 0)
            self._discard_paused_events()
            dt = max(0, now - max(resumed, previous))
            self.store.set("tick_at", now)
            self._advance(now)
            cycle = self._cycle(now)
            period_due = cycle > self.store.get("maintenance_cycle")
            last_housekeeping = self.store.get("last_housekeeping")
            notes_due = housekeeping_due and (last_housekeeping is None or now - last_housekeeping >= self.policy.refractory_seconds)
            from .memory_sync import inbox
            inbox_due = (last_housekeeping is None or now - last_housekeeping >= INBOX_COOLDOWN) and any(
                r["status"] == "pending" for r in inbox(self.store))
            if not force and (period_due or notes_due or inbox_due):
                limit = self._allowance("housekeeping", now)
                if limit:
                    self.store.set("maintenance_cycle", cycle)
                    self.store.set("last_housekeeping", now)
                    reasons = (["period"] if period_due else []) + (["notes"] if notes_due else [])
                    if inbox_due:
                        reasons.append("inbox")
                    return self._admit("housekeeping", reasons, [], now, limit)

            # Invalidated timers release their slots even in quiet hours or during cooldown.
            self._prune_timers()
            limit = self._allowance("foreground", now)
            if not limit:
                return None
            last = self.store.get("last_wake")
            deadlines = [str(r["id"]) for r in self._active() if r["is_user_responsibility"]
                         and r["deadline"] is not None and r["deadline"] <= now
                         and r["deadline"] > max(resumed, last if last is not None else self.store.get("origin") - 1)]
            cooling = last is not None and now - last < self.policy.refractory_seconds
            anchor = last if last is not None else self.store.get("origin")
            if not force:
                if self.policy.mode == "heartbeat" and now - anchor < self.policy.refractory_seconds:
                    return None
                if cooling and not deadlines:
                    return None
            reasons = [f"deadline:{key}" for key in deadlines]
            targets = list(deadlines)
            due = self.db.execute("SELECT * FROM timers WHERE at_time<=? ORDER BY at_time,id", (now,)).fetchall()
            feeds = self.db.execute("SELECT name FROM feeds WHERE enabled=1 AND pending=1 ORDER BY name").fetchall()
            for timer in due:
                # A full pool can retain the item on the responsibility list. Its timer
                # still carries the explicitly requested review into the fresh context.
                activated = self.store.activate(timer["item_id"], now)
                reasons.append(f"timer:{timer['item_id']}:{timer['purpose']}")
                if activated:
                    targets.append(str(timer["item_id"]))
            for feed in feeds:
                reasons.append(f"rss:{feed['name']}")
            scores = {key: r["total"] for key, r in self._pressure().items()}
            ordered = sorted(scores, key=scores.get, reverse=True)
            if force:
                reasons.append("manual_debug")
                if ordered:
                    targets.append(ordered[0])
            else:
                if self.policy.mode == "heartbeat":
                    fires = True
                    pressure_reason = "heartbeat"
                else:
                    hazard_scores = (
                        [v for k, v in scores.items() if k != "care"]
                        if self._quiet(now) and scores.get("care", 0) < 100
                        else scores.values()
                    )
                    probability = hazard(hazard_scores, dt)
                    fires = probability == 1 or (probability > 0 and (random.random() if draw is None else draw) < probability)
                    pressure_reason = "pressure"
                if fires:
                    reasons.append(pressure_reason)
                    if scores:
                        targets.append(self._pick_pressure_target(scores, now))
            if not reasons:
                return None
            if not targets and scores:
                targets.append(self._pick_pressure_target(scores, now))
            self.db.execute("DELETE FROM timers WHERE at_time<=?", (now,))
            self.db.execute("UPDATE feeds SET pending=0 WHERE pending=1")
            run = self._admit("foreground", reasons, list(dict.fromkeys(targets)), now, limit)
            self.store.set("last_wake", now)
            return run
