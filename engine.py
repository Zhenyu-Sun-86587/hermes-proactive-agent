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
MAX_PRIORITY_WAIT = 30 * 60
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
DELIVERY_MODES = ("inherit", "disabled", "silent", "dry_run", "live")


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
    active_limit: int = 5
    idea_limit: int = 25
    delivery_mode: str = "inherit"
    respect_quiet_hours: bool = True
    period_report: bool = True
    max_turns: int = MAX_TURNS
    run_seconds: int = RUN_SECONDS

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
        if self.active_limit < 1 or self.idea_limit < 1:
            raise ValueError("active_limit and idea_limit must be positive")
        if self.delivery_mode not in DELIVERY_MODES:
            raise ValueError("Unknown delivery_mode")
        if self.max_turns < 1 or self.run_seconds < 1:
            raise ValueError("max_turns and run_seconds must be positive")


@dataclass(frozen=True)
class Run:
    id: str
    track: str
    reasons: list
    targets: list
    limit: int
    since: float
    epoch: int
    track_id: str = "general"
    track_epoch: int = 0
    worker_profile: str = "proactive"
    delivery_mode: str = "live"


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


def effective_delivery_mode(store, policy):
    mode = policy.delivery_mode
    if mode in ("disabled", "silent"):
        return "silent"
    if mode == "dry_run":
        return "dry_run"
    if mode == "live":
        return "live"
    return "dry_run" if store.get("dry_run", True) else "live"


def track_policy(store):
    raw = dict(store.get("policy", {}))
    if store.track_id != "general":
        general_raw = json.loads(store.track("general")["policy_json"])
        for key in ("timezone", "quiet_start", "quiet_end"):
            if key not in raw and key in general_raw:
                raw[key] = general_raw[key]
        raw.setdefault("delivery_mode", "disabled")
        raw.setdefault("period_report", False)
    allowed = set(Policy.__dataclass_fields__)
    return Policy(**{k: v for k, v in raw.items() if k in allowed})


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
        tid = store.track_id
        track_row = store.track(tid)
        wanted_motives = tuple(json.loads(track_row["motives_json"])) if tid != "general" else MOTIVES
        existing_motives = {
            row[0] for row in self.db.execute("SELECT name FROM motives WHERE track_id=?", (tid,))
        }
        feeds_seeded = bool(store.get("feeds_seeded", False)) if tid == "general" else True
        has_runtime = (
            store.get("origin") is not None
            and store.get("pressure_at") is not None
            and store.get("tick_at") is not None
            and store.get("maintenance_cycle") is not None
        )
        if has_runtime and existing_motives.issuperset(wanted_motives) and feeds_seeded:
            return
        with store.transaction():
            if wanted_motives:
                self.db.executemany(
                    "INSERT OR IGNORE INTO motives(track_id,name) VALUES(?,?)",
                    [(tid, n) for n in wanted_motives],
                )
            if tid == "general" and not store.get("feeds_seeded", False):
                for name, src in SOURCES.items():
                    excludes = json.dumps(list(src.exclude_keywords))
                    self.db.execute(
                        "INSERT OR IGNORE INTO feeds(track_id,name,url,high,broad,exclude_keywords) VALUES(?,?,?,?,?,?)",
                        ("general", name, src.url, int(src.high), int(src.broad), excludes),
                    )
                    self.db.execute(
                        "UPDATE feeds SET url=?,high=?,broad=?,exclude_keywords=? WHERE track_id='general' AND name=? AND url=''",
                        (src.url, int(src.high), int(src.broad), excludes, name),
                    )
                store.set("feeds_seeded", True)
            if store.get("origin") is None:
                store.set("origin", now)
            if store.get("pressure_at") is None:
                store.set("pressure_at", now)
            if store.get("tick_at") is None:
                store.set("tick_at", now)
            if store.get("maintenance_cycle") is None:
                store.set("maintenance_cycle", self._cycle(now))

    def for_track(self, track_id):
        if track_id == self.store.track_id:
            return self
        scoped = self.store.for_track(track_id)
        return Engine(scoped, track_policy(scoped))

    def _cycle(self, now):
        return int((now - self.store.get("origin")) // DAY)

    def _budget(self, now):
        row = self.db.execute(
            "SELECT coalesce(sum(spent),0),coalesce(sum(CASE WHEN track='housekeeping' THEN spent END),0)"
            " FROM runs WHERE track_id=? AND cycle=?",
            (self.store.track_id, self._cycle(now)),
        ).fetchone()
        spent, housekeeping = row
        p = self.policy
        elapsed = ((now - self.store.get("origin")) % DAY) / DAY
        pacing = min(1.0, max(0.1, elapsed * p.cycle_tokens / spent)) if spent else 1.0
        return dict(
            cycle_tokens=p.cycle_tokens,
            spent=spent,
            reserve_tokens=p.reserve_tokens,
            run_tokens=p.run_tokens,
            pacing=pacing,
            reserved_for_housekeeping=max(0, p.reserve_tokens - housekeeping),
        )

    def _allowance(self, track, now):
        b = self._budget(now)
        reserve = b["reserved_for_housekeeping"] if track == "foreground" else 0
        return max(0, min(b["run_tokens"], b["cycle_tokens"] - b["spent"] - reserve))

    def _quiet(self, now):
        if not self.policy.respect_quiet_hours:
            return False
        hour = datetime.fromtimestamp(now, ZoneInfo(self.policy.timezone)).hour
        start, end = self.policy.quiet_start, self.policy.quiet_end
        return start <= hour < end if start <= end else hour >= start or hour < end

    def can_send(self, now=None):
        now = timestamp(now)
        if self.store.is_paused():
            return False
        if self.policy.delivery_mode in ("disabled", "silent"):
            return False
        if self._quiet(now):
            return False
        track_count = self.db.execute(
            "SELECT count(*) FROM deliveries WHERE track_id=? AND at>?",
            (self.store.track_id, now - DAY),
        ).fetchone()[0]
        if track_count >= self.policy.max_messages:
            return False
        if self.store.track_id != "general":
            gen_policy = track_policy(self.store.for_track("general"))
            global_max = max(gen_policy.max_messages, self.policy.max_messages)
            total_count = self.db.execute(
                "SELECT count(*) FROM deliveries WHERE at>?", (now - DAY,)
            ).fetchone()[0]
            if total_count >= global_max:
                return False
        return True

    def mark_sent(self, now=None, *, reset_care=True, run_id=None):
        now = timestamp(now)
        with self.store.transaction():
            self._advance(now)
            self.db.execute(
                "INSERT INTO deliveries(at,track_id,run_id) VALUES(?,?,?)",
                (now, self.store.track_id, run_id),
            )
            if reset_care:
                self.db.execute(
                    "UPDATE motives SET tonic=0,phasic=0,backoff=1,waiting=0 WHERE track_id=? AND name='care'",
                    (self.store.track_id,),
                )
            else:
                self.db.execute(
                    "UPDATE motives SET phasic=phasic*0.75 WHERE track_id=? AND name='care'",
                    (self.store.track_id,),
                )
            self.record_pressure(now, force=True)

    def _active(self):
        return self.db.execute(
            "SELECT * FROM items WHERE track_id=? AND goal='open' AND attention='active' ORDER BY id",
            (self.store.track_id,),
        ).fetchall()

    def _pressure(self):
        members = [(str(r["id"]), r) for r in self._active()]
        members.extend(
            (r["name"], r)
            for r in self.db.execute(
                "SELECT * FROM motives WHERE track_id=? AND waiting=0",
                (self.store.track_id,),
            )
        )
        return {
            key: dict(
                tonic=r["tonic"],
                phasic=r["phasic"],
                backoff=r["backoff"],
                total=min(100.0, r["tonic"] + r["phasic"]),
            )
            for key, r in members
        }

    def member_labels(self):
        return {
            "curiosity": "好奇探索",
            "reflection": "内省联结",
            "anticipation": "前瞻协助",
            "care": "自然交流",
            **{
                str(r["id"]): r["title"]
                for r in self.db.execute(
                    "SELECT id,title FROM items WHERE track_id=?", (self.store.track_id,)
                )
            },
        }

    def record_pressure(self, now, *, wake=False, force=False):
        tid = self.store.track_id
        last = self.db.execute(
            "SELECT max(at) FROM pressure_history WHERE track_id=?", (tid,)
        ).fetchone()[0]
        if not (wake or force) and last is not None and now - last < 60:
            return
        members = self._pressure()
        maximum, score = top_scores(r["total"] for r in members.values())
        self.db.execute(
            "INSERT INTO pressure_history(at,max_pressure,top3_score,wake,members_json,track_id)"
            " VALUES(?,?,?,?,?,?)",
            (now, maximum, score, wake, json.dumps(members), tid),
        )
        self.db.execute(
            "DELETE FROM pressure_history WHERE track_id=? AND at<?", (tid, now - 7 * DAY)
        )
        self.db.execute(
            "DELETE FROM pressure_history WHERE id IN ("
            "SELECT id FROM pressure_history WHERE track_id=? ORDER BY at DESC,id DESC LIMIT -1 OFFSET 2000)",
            (tid,),
        )

    def pressure_history(self, hours, now=None):
        now = timestamp(now)
        rows = self.db.execute(
            "SELECT * FROM pressure_history WHERE track_id=? AND at BETWEEN ? AND ? ORDER BY at,id",
            (self.store.track_id, now - hours * HOUR, now),
        )
        series = [
            dict(
                at=r["at"],
                max_pressure=r["max_pressure"],
                top3_score=r["top3_score"],
                wake=bool(r["wake"]),
                members=json.loads(r["members_json"]),
            )
            for r in rows
        ]
        return {"hours": hours, "track_id": self.store.track_id, "series": series, "labels": self.member_labels()}

    def _has_work(self, now):
        tid = self.store.track_id
        if self.db.execute("SELECT 1 FROM items WHERE track_id=? AND goal='open' AND attention='active' LIMIT 1", (tid,)).fetchone():
            return True
        if self.db.execute(
            "SELECT 1 FROM ideas WHERE track_id=? AND (last_recalled IS NULL OR last_recalled<=?) LIMIT 1",
            (tid, now - DAY),
        ).fetchone():
            return True
        if self.db.execute("SELECT 1 FROM sync_inbox WHERE track_id=? AND status='pending' LIMIT 1", (tid,)).fetchone():
            return True
        if self.db.execute(
            "SELECT 1 FROM timers t JOIN items i ON i.id=t.item_id WHERE i.track_id=? AND t.at_time<=? LIMIT 1",
            (tid, now),
        ).fetchone():
            return True
        if self.db.execute(
            "SELECT 1 FROM feeds WHERE track_id=? AND enabled=1 AND pending=1 LIMIT 1",
            (tid,),
        ).fetchone():
            return True
        if self.db.execute("SELECT 1 FROM wake_requests WHERE track_id=? AND expires_at>=?", (tid, now)).fetchone():
            return True
        return False

    def _care_pending_in_outbox(self):
        return self.db.execute(
            "SELECT 1 FROM outbox o JOIN runs r ON r.id=o.run_id "
            "WHERE o.track_id=? AND o.status='pending' AND r.targets LIKE '%\"care\"%' LIMIT 1",
            (self.store.track_id,),
        ).fetchone() is not None

    def schedule_state(self, now, timers):
        tid = self.store.track_id
        origin = self.store.get("origin")
        interval = self.store.get("tick_seconds", 60)
        tick = self.store.get("last_heartbeat_at")
        heartbeat = max(now, (tick if tick is not None else now) + interval)
        last = self.store.get("last_wake")
        cooldown = None if last is None else last + self.policy.refractory_seconds
        first = max(self.store.resumed_at(), last if last is not None else origin - 1)
        deadline = min(
            (
                r["deadline"]
                for r in self._active()
                if r["is_user_responsibility"] and r["deadline"] is not None and r["deadline"] > first
            ),
            default=None,
        )
        timer = min((r["at_time"] for r in timers), default=None)
        report = (
            origin + (self.store.get("maintenance_cycle", 0) + 1) * DAY
            if self.policy.period_report
            else None
        )
        gate = (last if last is not None else origin) + self.policy.refractory_seconds
        earliest = gate if self.policy.mode == "heartbeat" else cooldown or now

        def evaluation(at):
            steps = max(0, math.ceil((at - heartbeat) / interval))
            return heartbeat + steps * interval

        candidates = []
        if report is not None:
            period = report if self._allowance("housekeeping", now) else origin + (self._cycle(now) + 1) * DAY
            candidates.append((evaluation(period), "period_report"))
        if self._allowance("foreground", now):
            if deadline is not None:
                eligible = max(deadline, gate) if self.policy.mode == "heartbeat" else deadline
                candidates.append((evaluation(eligible), "deadline"))
            if timer is not None:
                candidates.append((evaluation(max(earliest, timer)), "timer"))
            pending_feed = self.db.execute(
                "SELECT 1 FROM feeds WHERE track_id=? AND enabled=1 AND pending=1 LIMIT 1",
                (tid,),
            ).fetchone()
            if pending_feed:
                candidates.append((evaluation(earliest), "rss"))
            scores = (r["total"] for r in self._pressure().values())
            hb_ready = self.policy.mode == "heartbeat" and (tid == "general" or self._has_work(now))
            if hb_ready or earliest > heartbeat or hazard(scores, interval) > 0:
                reason = "refractory_cooldown" if earliest > heartbeat else "heartbeat"
                candidates.append((evaluation(earliest), reason))
        if candidates:
            estimate, reason = min(candidates, key=lambda c: c[0])
        else:
            estimate, reason = None, "idle"
        track_row = self.store.track(tid)
        if self.store.get("paused"):
            estimate, reason = None, "paused"
        elif track_row["paused"] or not track_row["enabled"] or track_row["worker_state"] != "ready":
            estimate, reason = None, "track_paused"
        elif self._running():
            estimate, reason = None, "running"
        return dict(
            tick_seconds=interval,
            last_tick_at=tick,
            next_heartbeat_at=heartbeat,
            last_wake_at=last,
            refractory_until=cooldown,
            next_timer_at=timer,
            next_deadline_at=deadline,
            last_report_at=self.store.get("last_report_at"),
            next_report_at=report,
            estimated_next_run_at=estimate,
            estimated_next_reason=reason,
        )

    def _advance(self, now):
        tid = self.store.track_id
        previous = self.store.get("pressure_at")
        if previous is None:
            self.store.set("pressure_at", now)
            return
        if now <= previous:
            return
        self.store.set("pressure_at", now)
        if self.policy.mode == "heartbeat":
            return
        decay = 2 ** (-(now - previous) / HALF_LIFE)
        self.db.execute(
            "UPDATE items SET phasic=phasic*? WHERE track_id=? AND goal='open' AND phasic>0",
            (decay, tid),
        )
        self.db.execute(
            "UPDATE motives SET phasic=phasic*? WHERE track_id=? AND phasic>0",
            (decay, tid),
        )
        start = max(previous, self.store.resumed_at())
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

                    def proximity(at):
                        return math.exp(-max(deadline - at, 0) / (8 * HOUR))

                    growth += 65 * (proximity(now) - proximity(begin))
                    tonic = min(100.0, r["tonic"] + k * growth)
                else:
                    tonic = max(
                        r["tonic"],
                        55 + (r["tonic"] - 55) * math.exp(-k * exploratory * dt / (72 * HOUR)),
                    )
            else:
                tonic = 65 + (r["tonic"] - 65) * math.exp(-k * exploratory * dt / (20 * HOUR))
            self.db.execute("UPDATE items SET tonic=? WHERE id=?", (tonic, r["id"]))

        chat_at = self.store.get("last_chat")
        last_chat = self.store.get("origin") if chat_at is None else chat_at
        dt_wall = max(0, now - start)
        for r in self.db.execute(
            "SELECT * FROM motives WHERE track_id=? AND waiting=0", (tid,)
        ).fetchall():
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
                        self.db.execute(
                            "UPDATE motives SET backoff=? WHERE track_id=? AND name=?",
                            (backoff, tid, r["name"]),
                        )
                    continue
                tonic = 60 + (r["tonic"] - 60) * math.exp(-k * exploratory * dt / (28 * HOUR))
            elif r["name"] == "anticipation":
                if chat_at is None:
                    if backoff != r["backoff"]:
                        self.db.execute(
                            "UPDATE motives SET backoff=? WHERE track_id=? AND name=?",
                            (backoff, tid, r["name"]),
                        )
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
            self.db.execute(
                "UPDATE motives SET tonic=?,backoff=? WHERE track_id=? AND name=?",
                (tonic, backoff, tid, r["name"]),
            )

    def _has_reflection_material(self):
        tid = self.store.track_id
        if self.db.execute(
            "SELECT EXISTS(SELECT 1 FROM items WHERE track_id=? AND goal='open') "
            "OR EXISTS(SELECT 1 FROM ideas WHERE track_id=?)",
            (tid, tid),
        ).fetchone()[0]:
            return True
        for name in ("knowledge.md", "interests.md"):
            path = self.store.track_dir / name
            if path.is_file() and path.read_text(encoding="utf-8").strip():
                return True
        return False

    def _pulse(self, text, source, amount, now, *, paused=False, curiosity_budget=None):
        tid = self.store.track_id
        matched = []
        has_open_match = False
        folded = text.casefold()
        feed_meta = (
            self.db.execute(
                "SELECT broad FROM feeds WHERE track_id=? AND name=?", (tid, source)
            ).fetchone()
            if source
            else None
        )
        is_broad = bool(feed_meta["broad"]) if feed_meta is not None else True
        for r in self.db.execute(
            "SELECT * FROM items WHERE track_id=? AND goal='open' ORDER BY is_user_responsibility DESC,id",
            (tid,),
        ).fetchall():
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
            active = self.db.execute(
                "SELECT id FROM items WHERE track_id=? AND goal='open' AND attention='active'",
                (tid,),
            )
            matched = {row[0] for row in active}.intersection(matched)
        pulse = amount * (1.25 if len(matched) > 1 else 1)
        for item_id in matched:
            self.db.execute(
                "UPDATE items SET phasic=min(100,phasic+?*backoff) WHERE id=? AND attention='active'",
                (pulse, item_id),
            )
        if source is None and text.strip():
            self.db.execute(
                "UPDATE motives SET phasic=min(100,phasic+?*backoff),waiting=0 "
                "WHERE track_id=? AND name='anticipation'",
                (4 if has_open_match else 10, tid),
            )
        if source and not matched:
            if is_broad:
                delta = (
                    BROAD_RSS_PULSE
                    if curiosity_budget is None
                    else min(BROAD_RSS_PULSE, max(0.0, curiosity_budget))
                )
                if delta > 0:
                    self.db.execute(
                        "UPDATE motives SET phasic=CASE WHEN phasic>=? THEN phasic ELSE min(?,phasic+?*backoff) END, "
                        "waiting=0 WHERE track_id=? AND name='curiosity'",
                        (BROAD_RSS_PHASIC_CAP, BROAD_RSS_PHASIC_CAP, delta, tid),
                    )
                return delta
            self.db.execute(
                "UPDATE motives SET phasic=min(100,phasic+?*backoff),waiting=0 "
                "WHERE track_id=? AND name='curiosity'",
                (amount, tid),
            )
        return 0.0

    def chat(self, text, now=None):
        now = timestamp(now)
        with self.store.transaction():
            paused = self.store.is_paused()
            if not paused:
                self._advance(now)
            self.store.set("last_chat", now)
            self._pulse(text, None, 12.0, now, paused=paused)
            self.record_pressure(now)

    def sources(self):
        return {
            r["name"]: Source(
                r["url"],
                bool(r["high"]),
                bool(r["broad"]),
                tuple(json.loads(r["exclude_keywords"])),
            )
            for r in self.db.execute(
                "SELECT name,url,high,broad,exclude_keywords FROM feeds WHERE track_id=? AND url!='' ORDER BY name",
                (self.store.track_id,),
            )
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
            for r in self.db.execute(
                "SELECT * FROM feeds WHERE track_id=? ORDER BY name", (self.store.track_id,)
            )
        }

    def add_source(self, name, url, *, high=False, broad=True, exclude_keywords=(), enabled=True):
        name = validate_source_name(name)
        url = validate_feed_url(url)
        excludes = list(normalize_excludes(exclude_keywords))
        tid = self.store.track_id
        with self.store.transaction():
            if self.db.execute(
                "SELECT 1 FROM feeds WHERE track_id=? AND name=?", (tid, name)
            ).fetchone():
                raise ValueError(f"RSS 源已存在: {name}")
            self.db.execute(
                "INSERT INTO feeds(track_id,name,url,high,broad,exclude_keywords,enabled) VALUES(?,?,?,?,?,?,?)",
                (tid, name, url, int(bool(high)), int(bool(broad)), json.dumps(excludes), int(bool(enabled))),
            )
            self.store.invalidate()
            self.store.log(
                "source.added",
                {
                    "name": name,
                    "url": url,
                    "high": bool(high),
                    "broad": bool(broad),
                    "exclude_keywords": excludes,
                    "enabled": bool(enabled),
                },
            )
        return {"name": name, **self.source_records()[name]}

    def update_source(self, name, *, url=None, high=None, broad=None, exclude_keywords=None, enabled=None):
        from .store import MissingRecord

        tid = self.store.track_id
        with self.store.transaction():
            row = self.db.execute(
                "SELECT * FROM feeds WHERE track_id=? AND name=?", (tid, name)
            ).fetchone()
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
                self.db.execute(
                    f"UPDATE feeds SET {assignments} WHERE track_id=? AND name=?",
                    (*updates.values(), tid, name),
                )
                self.store.invalidate()
                self.store.log("source.updated", {"name": name, "fields": sorted(updates)})
        return {"name": name, **self.source_records()[name]}

    def delete_source(self, name):
        from .store import MissingRecord

        tid = self.store.track_id
        with self.store.transaction():
            if not self.db.execute(
                "SELECT 1 FROM feeds WHERE track_id=? AND name=?", (tid, name)
            ).fetchone():
                raise MissingRecord(f"Unknown feed: {name}")
            self.db.execute("DELETE FROM feed_entries WHERE track_id=? AND source=?", (tid, name))
            self.db.execute("DELETE FROM feeds WHERE track_id=? AND name=?", (tid, name))
            self.store.invalidate()
            self.store.log("source.deleted", {"name": name})
        return {"deleted": True, "name": name}

    def toggle_source(self, name, enabled):
        tid = self.store.track_id
        if not self.db.execute(
            "SELECT 1 FROM feeds WHERE track_id=? AND name=?", (tid, name)
        ).fetchone():
            raise ValueError("Unknown feed")
        self.db.execute(
            "UPDATE feeds SET enabled=?,pending=0,baseline=0,last_poll=NULL "
            "WHERE track_id=? AND name=? AND enabled!=?",
            (int(enabled), tid, name, int(enabled)),
        )

    def ingest(self, name, entries, now=None, epoch=None):
        now = timestamp(now)
        tid = self.store.track_id
        with self.store.transaction():
            feed = self.db.execute(
                "SELECT * FROM feeds WHERE track_id=? AND name=?", (tid, name)
            ).fetchone()
            if not feed:
                raise ValueError("Unknown feed")
            if self.store.is_paused() or not feed["enabled"]:
                return
            current_epoch = self.store.get("generation", 0) if tid == "general" else self.store.track(tid)["generation"]
            if epoch is not None and epoch != current_epoch:
                return
            excludes = json.loads(feed["exclude_keywords"])
            is_high = bool(feed["high"])
            self._advance(now)
            baseline = feed["baseline"] and feed["observed"] >= self.store.resumed_at()
            broad_budget = BROAD_RSS_INGEST_CAP
            new = 0
            for entry_id, title, link, summary in entries:
                if not entry_id or is_excluded((entry_id, title, link, summary), excludes):
                    continue
                inserted = self.db.execute(
                    "INSERT OR IGNORE INTO feed_entries(track_id,source,entry_id,title,link,summary,seen_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (tid, name, entry_id, title[:512], link[:2048], summary[:2048], now),
                ).rowcount
                if inserted:
                    new += 1
                    if baseline:
                        used = self._pulse(
                            title + " " + summary[:2048], name, 20.0, now, curiosity_budget=broad_budget
                        )
                        if used:
                            broad_budget = max(0.0, broad_budget - used)
                elif summary:
                    self.db.execute(
                        "UPDATE feed_entries SET summary=? WHERE track_id=? AND source=? AND entry_id=? AND summary=''",
                        (summary[:2048], tid, name, entry_id),
                    )
            pending = bool(baseline and (feed["pending"] or (new and is_high)))
            self.db.execute(
                "UPDATE feeds SET baseline=1,observed=?,pending=? WHERE track_id=? AND name=?",
                (now, int(pending), tid, name),
            )
            if new or not baseline:
                self.store.log(
                    "rss.update" if baseline else "rss.baseline",
                    {"source": name, "entries": new},
                    now,
                )
            self.record_pressure(now)

    def entries(self, query="", limit=12):
        tid = self.store.track_id
        rows = self.db.execute(
            "SELECT e.* FROM feed_entries e JOIN feeds f ON f.track_id=e.track_id AND f.name=e.source "
            "WHERE e.track_id=? AND f.enabled=1 "
            "AND (instr(lower(e.title),lower(?)) OR instr(lower(e.source),lower(?)) OR instr(lower(e.summary),lower(?))) "
            "ORDER BY seen_at DESC, e.rowid ASC LIMIT ?",
            (tid, query, query, query, min(max(1, limit), 30)),
        )
        return [dict(r) for r in rows]

    def schedule(self, at_time, purpose, item_id, now=None):
        now = timestamp(now)
        tid = self.store.track_id
        with self.store.transaction():
            if at_time < now + self.policy.refractory_seconds or not math.isfinite(at_time):
                raise ValueError("Review time is inside the minimum scheduling interval")
            r = self.db.execute(
                "SELECT goal,attention,backoff,revision FROM items WHERE id=? AND track_id=?",
                (item_id, tid),
            ).fetchone()
            if not r or r["goal"] != "open" or r["attention"] == "paused" or r["backoff"] <= 0.25:
                raise ValueError("Item cannot receive a scheduled review")
            self._prune_timers()
            count = self.db.execute(
                "SELECT count(*) FROM timers t JOIN items i ON i.id=t.item_id WHERE i.track_id=?",
                (tid,),
            ).fetchone()[0]
            if count >= 8:
                raise ValueError("All eight review slots are occupied")
            if self.store.is_paused() or not purpose.strip():
                raise ValueError("A review requires an active system and a purpose")
            cursor = self.db.execute(
                "INSERT INTO timers(at_time,purpose,item_id,revision) VALUES(?,?,?,?)",
                (at_time, purpose[:512], item_id, r["revision"]),
            )
            self.store.log("timer.scheduled", {"item": item_id, "at": at_time, "purpose": purpose[:512]}, now)
            return cursor.lastrowid

    def _prune_timers(self):
        tid = self.store.track_id
        self.db.execute(
            "DELETE FROM timers WHERE item_id IN (SELECT id FROM items WHERE track_id=?) "
            "AND NOT EXISTS (SELECT 1 FROM items i WHERE "
            "i.id=timers.item_id AND i.track_id=? AND i.goal='open' AND i.attention!='paused' "
            "AND i.backoff>0.25 AND i.revision=timers.revision)",
            (tid, tid),
        )

    def snapshot(self, now=None):
        now = timestamp(now)
        tid = self.store.track_id
        run = self.db.execute("SELECT id FROM runs WHERE ended IS NULL").fetchone()
        return dict(
            paused=self.store.is_paused(),
            pressure=self._pressure(),
            budget=self._budget(now),
            sources={
                r[0]: bool(r[1])
                for r in self.db.execute("SELECT name,enabled FROM feeds WHERE track_id=?", (tid,))
            },
            timers=[
                dict(r)
                for r in self.db.execute(
                    "SELECT t.id,t.at_time,t.purpose,t.item_id FROM timers t JOIN items i ON i.id=t.item_id "
                    "WHERE i.track_id=? AND i.goal='open' AND i.attention!='paused' "
                    "AND i.backoff>0.25 AND i.revision=t.revision "
                    "ORDER BY t.at_time,t.id",
                    (tid,),
                )
            ],
            running=run[0] if run else None,
        )

    def _running(self):
        return self.db.execute("SELECT * FROM runs WHERE ended IS NULL").fetchone()

    def _current(self, run, now):
        if run is None or run["ended"] is not None:
            return False
        tstore = self.store.for_track(run["track_id"])
        track_row = tstore.track()
        return (
            run["epoch"] == self.store.get("generation", 0)
            and run["track_epoch"] == track_row["generation"]
            and not tstore.is_paused()
            and run["cycle"] == self._cycle(now)
            and now - run["started"] < LEASE
            and ownership.alive(self.store, run["id"])
        )

    def is_current(self, run_id, now=None):
        run = self._running()
        return bool(run and run["id"] == run_id and self._current(run, timestamp(now)))

    def remaining(self, run_id, now=None):
        now = timestamp(now)
        run = self._running()
        if not run or run["id"] != run_id or not self._current(run, now):
            return 0
        tengine = self.for_track(run["track_id"])
        return max(0, min(run["token_limit"] - run["spent"], tengine._allowance(run["track"], now)))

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
            row = self.db.execute("SELECT track_id FROM runs WHERE id=?", (run_id,)).fetchone()
            updated = self.db.execute(
                "UPDATE runs SET spent=spent-?+?,reserved=reserved-?,cost=cost+coalesce(?,0) WHERE id=? AND reserved>=?",
                (bound, tokens, bound, cost, run_id, bound),
            ).rowcount
            if not updated:
                raise ValueError("No corresponding request reservation")
            tstore = self.store.for_track(row["track_id"]) if row else self.store
            tstore.log("usage", {"run": run_id, "tokens": tokens, "cost": cost}, timestamp(now))
            if tokens > bound:
                tstore.log("request.overrun", {"run": run_id, "reserved": bound, "actual": tokens}, timestamp(now))
                self.finish(run_id, None, now, reason="token_overrun")

    def account(self, run_id, tokens, cost=0, now=None):
        if tokens < 0:
            raise ValueError("Invalid token invoice")
        with self.store.transaction():
            row = self.db.execute("SELECT track_id FROM runs WHERE id=?", (run_id,)).fetchone()
            updated = self.db.execute(
                "UPDATE runs SET spent=spent+?,cost=cost+coalesce(?,0) WHERE id=?",
                (tokens, cost, run_id),
            ).rowcount
            if not updated:
                raise ValueError("Unknown run")
            tstore = self.store.for_track(row["track_id"]) if row else self.store
            tstore.log("usage", {"run": run_id, "tokens": tokens, "cost": cost}, timestamp(now))

    def _discharge(self, key, label, *, track_id=None):
        tid = self.store.track_id if track_id is None else track_id
        if key in MOTIVES:
            table, predicate, params = "motives", "track_id=? AND name=? AND waiting=0", (tid, key)
        else:
            table, predicate, params = "items", "track_id=? AND id=? AND attention='active' AND goal='open'", (tid, key)
        if label == "satisfied":
            change = "tonic=0,phasic=0,backoff=1"
        elif label == "momentum":
            change = "tonic=65,phasic=0"
        elif label == "no_progress":
            change = "tonic=min(100,tonic+phasic)/2,phasic=0,backoff=backoff/2"
        else:
            change = "tonic=0,phasic=0," + ("waiting=1" if key in MOTIVES else "attention='waiting'")
        self.db.execute(f"UPDATE {table} SET {change} WHERE {predicate}", params)

    def _finish(self, run, labels, now, *, reason=None, child_exit=None):
        tid = run["track_id"]
        tstore = self.store.for_track(tid)
        tengine = self.for_track(tid)
        valid = (
            run["epoch"] == self.store.get("generation", 0)
            and run["track_epoch"] == tstore.track()["generation"]
            and not tstore.is_paused()
        )
        if valid and run["track"] == "foreground":
            members = json.loads(run["members"])
            findings = {
                str(r[0])
                for r in self.db.execute(
                    "SELECT json_extract(detail,'$.id') FROM events WHERE track_id=? AND at>=? "
                    "AND ((kind='foreground_action' AND json_extract(detail,'$.run')=? AND json_extract(detail,'$.finding') IS NOT NULL) "
                    "OR (kind='note_appended' AND lower(json_extract(detail,'$.excerpt')) LIKE '%[finding]%'))",
                    (tid, run["started"], run["id"]),
                )
            }
            if labels is None:
                labels_used = {
                    key: "momentum" if key in findings else "no_progress"
                    for key in json.loads(run["targets"])
                }
            else:
                labels_used = labels
            sent = self.db.execute(
                "SELECT 1 FROM events WHERE track_id=? AND at>=? AND kind='delivery.sent' "
                "AND json_extract(detail,'$.run')=? LIMIT 1",
                (tid, run["started"], run["id"]),
            ).fetchone()
            delivered = bool(
                sent
                or self.db.execute(
                    "SELECT 1 FROM events WHERE track_id=? AND at>=? AND kind='delivery.queued' "
                    "AND json_extract(detail,'$.run')=? LIMIT 1",
                    (tid, run["started"], run["id"]),
                ).fetchone()
            )
            for key, label in labels_used.items():
                if key not in members or label not in LABELS:
                    raise ValueError(f"Unknown pressure member or release label: {key} {label}")
                diminish_backoff = None
                if key not in MOTIVES:
                    item_row = self.db.execute(
                        "SELECT is_user_responsibility, deadline, goal, attention, stagnant_runs, backoff "
                        "FROM items WHERE id=? AND track_id=?",
                        (key, tid),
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
                                    tstore.log(
                                        "exploration_stagnant",
                                        {"id": int(key), "stagnant_runs": stagnant, "action": "waiting"},
                                        now,
                                    )
                                else:
                                    label = "no_progress"
                        elif item_row["deadline"] is None and label == "satisfied" and (key in findings or delivered):
                            diminish_backoff = max(0.25, item_row["backoff"] * 0.5)
                if key == "care":
                    if sent:
                        pass
                    elif delivered:
                        # Queued in outbox but not yet delivered: keep tonic intact until receipt,
                        # clearing only phasic so failed/expired outbox messages do not falsely satisfy care.
                        self.db.execute(
                            "UPDATE motives SET phasic=0 WHERE track_id=? AND name='care'", (tid,)
                        )
                    else:
                        self._discharge(key, label, track_id=tid)
                else:
                    self._discharge(key, label, track_id=tid)
                if diminish_backoff is not None:
                    self.db.execute("UPDATE items SET backoff=? WHERE id=?", (diminish_backoff, key))
        self.db.execute("UPDATE runs SET ended=? WHERE id=?", (now, run["id"]))
        self.db.execute("DELETE FROM state WHERE key=?", ("run_pulse:" + run["id"],))
        ownership.retire(self.store, run["id"])
        tstore.log(
            "run.finished",
            {
                "run": run["id"],
                "track_id": tid,
                "interrupted": labels is None,
                "valid": valid,
                "reason": reason or ("completed" if labels is not None else "unknown"),
                "child_exit": child_exit,
                "labels": labels,
                "tokens": run["spent"],
                "unsettled": run["reserved"],
            },
            now,
        )
        tengine.record_pressure(now, force=True)

    def finish(self, run_id, labels, now=None, *, reason=None, child_exit=None):
        with self.store.transaction():
            run = self._running()
            if run and run["id"] == run_id:
                self._finish(run, labels, timestamp(now), reason=reason, child_exit=child_exit)

    def _discard_paused_events(self):
        tid = self.store.track_id
        resumed = self.store.resumed_at()
        tick_at = self.store.get("tick_at") or 0
        if resumed > tick_at:
            self.db.execute(
                "DELETE FROM timers WHERE at_time<=? AND item_id IN (SELECT id FROM items WHERE track_id=?)",
                (resumed, tid),
            )
            self.db.execute("UPDATE feeds SET pending=0 WHERE track_id=? AND observed<?", (tid, resumed))
            self.store.set("maintenance_cycle", self._cycle(resumed))
            self.store.set("pressure_pending", False)
            self.store.set("foreground_ready_at", None)
            self.store.set("maintenance_ready_at", None)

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
            rows = self.db.execute(
                "SELECT id FROM tracks WHERE kind='business' AND deleted_at IS NULL"
            ).fetchall()
            for row in rows:
                tengine = self.for_track(row["id"])
                tstore = tengine.store
                tick_at = tstore.get("tick_at") or 0
                if tick_seconds is not None and now - tick_at <= 2 * tick_seconds:
                    continue
                cutoff = now if tick_seconds is None else now - tick_seconds
                self.db.execute(
                    "DELETE FROM timers WHERE at_time<=? AND item_id IN (SELECT id FROM items WHERE track_id=?)",
                    (cutoff, row["id"]),
                )
                tengine._discard_paused_events()
                tstore.set("tick_at", cutoff)

    def _admit(self, track, reasons, targets, now, limit):
        tid = self.store.track_id
        track_row = self.store.track(tid)
        since = self.store.get("last_wake", 0)
        dmode = effective_delivery_mode(self.store, self.policy)
        run = Run(
            uuid4().hex,
            track,
            reasons,
            targets,
            limit,
            since,
            self.store.get("generation", 0),
            track_id=tid,
            track_epoch=track_row["generation"],
            worker_profile=track_row["worker_profile"],
            delivery_mode=dmode,
        )
        pressure = self._pressure()
        self.db.execute(
            "INSERT INTO runs(id,track,started,epoch,cycle,token_limit,targets,members,"
            "track_id,track_epoch,worker_profile,delivery_mode,reasons_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run.id,
                track,
                now,
                run.epoch,
                self._cycle(now),
                limit,
                json.dumps(targets),
                json.dumps(list(pressure)),
                tid,
                run.track_epoch,
                run.worker_profile,
                dmode,
                json.dumps(reasons),
            ),
        )
        self.store.log(
            "run.started",
            {
                "run": run.id,
                "track": track,
                "track_id": tid,
                "worker_profile": run.worker_profile,
                "reasons": reasons,
                "targets": targets,
                "pressure": pressure,
                "limit": limit,
            },
            now,
        )
        return run

    def tick(self, now=None, housekeeping_due=False, draw=None, *, force=False):
        now = timestamp(now)
        with self.store.transaction():
            self.store.set("last_heartbeat_at", now)
            run = self._tick(now, housekeeping_due, draw, force=force)
            self.record_pressure(now, wake=run is not None)
            return run

    def _pick_pressure_target(self, scores, now):
        tid = self.store.track_id
        recent = [
            json.loads(r["targets"])[0]
            for r in self.db.execute(
                "SELECT targets FROM runs WHERE track_id=? AND track='foreground' ORDER BY started DESC, rowid DESC LIMIT 2",
                (tid,),
            )
            if json.loads(r["targets"])
        ]
        no_deadline_items = {
            str(r[0])
            for r in self.db.execute(
                "SELECT id FROM items WHERE track_id=? AND goal='open' AND attention='active' AND deadline IS NULL",
                (tid,),
            )
        }
        origin = self.store.get("origin") or 0
        last_targeted = {}
        for m in MOTIVES:
            row = self.db.execute(
                "SELECT max(started) FROM runs WHERE track_id=? AND track='foreground' AND targets LIKE ?",
                (tid, f'%"{m}"%'),
            ).fetchone()
            last_targeted[m] = row[0] if row and row[0] is not None else origin
        quiet = self._quiet(now)
        care_queued = self._care_pending_in_outbox()
        max_deadline_score = max(
            (scores[k] for k in scores if k not in MOTIVES and k not in no_deadline_items),
            default=-1.0,
        )

        def effective(key):
            total = scores[key]
            if key == "care" and (care_queued or (quiet and total < 100)):
                return -1.0
            if key not in MOTIVES and key not in no_deadline_items:
                return total
            if total >= 100:
                return total
            val = total
            if len(recent) >= 2 and recent[0] == key and recent[1] == key:
                val = total * 0.55
            elif recent and recent[0] == key:
                val = total * 0.70
            elif key in MOTIVES:
                hours_waiting = max(0.0, (now - last_targeted.get(key, origin)) / HOUR)
                val = total + min(20.0, 0.5 * max(0.0, hours_waiting - 12.0))
                if total < max_deadline_score:
                    val = min(val, max_deadline_score - 0.01)
            return val

        return max(scores, key=lambda k: (effective(k), scores[k]))

    def _tick(self, now, housekeeping_due, draw, *, force=False):
        now = timestamp(now)
        tid = self.store.track_id
        with self.store.transaction():
            if self.store.is_paused():
                return None
            current = self._running()
            if current:
                if now - current["started"] < LEASE:
                    return None
                self._recover_run(current, now)

            previous = self.store.get("tick_at") or now
            resumed = self.store.resumed_at()
            self._discard_paused_events()
            dt = max(0, now - max(resumed, previous))
            self.store.set("tick_at", now)
            self._advance(now)
            cycle = self._cycle(now)
            period_due = self.policy.period_report and cycle > self.store.get("maintenance_cycle", 0)
            last_housekeeping = self.store.get("last_housekeeping")
            notes_due = housekeeping_due and (
                last_housekeeping is None or now - last_housekeeping >= self.policy.refractory_seconds
            )
            from .memory_sync import inbox

            inbox_due = (
                last_housekeeping is None or now - last_housekeeping >= INBOX_COOLDOWN
            ) and any(r["status"] == "pending" for r in inbox(self.store))
            if not force and (period_due or notes_due or inbox_due):
                limit = self._allowance("housekeeping", now)
                if limit:
                    self.store.set("maintenance_cycle", cycle)
                    self.store.set("last_housekeeping", now)
                    reasons = (["period"] if period_due else []) + (["notes"] if notes_due else [])
                    if inbox_due:
                        reasons.append("inbox")
                    return self._admit("housekeeping", reasons, [], now, limit)

            self._prune_timers()
            limit = self._allowance("foreground", now)
            if not limit:
                return None
            last = self.store.get("last_wake")
            deadlines = [
                str(r["id"])
                for r in self._active()
                if r["is_user_responsibility"]
                and r["deadline"] is not None
                and r["deadline"] <= now
                and r["deadline"] > max(resumed, last if last is not None else self.store.get("origin") - 1)
            ]
            cooling = last is not None and now - last < self.policy.refractory_seconds
            anchor = last if last is not None else self.store.get("origin")
            if not force:
                if self.policy.mode == "heartbeat" and now - anchor < self.policy.refractory_seconds:
                    return None
                if cooling and not deadlines:
                    return None
            reasons = [f"deadline:{key}" for key in deadlines]
            targets = list(deadlines)
            due = self.db.execute(
                "SELECT t.* FROM timers t JOIN items i ON i.id=t.item_id "
                "WHERE i.track_id=? AND t.at_time<=? ORDER BY t.at_time,t.id",
                (tid, now),
            ).fetchall()
            feeds = self.db.execute(
                "SELECT name FROM feeds WHERE track_id=? AND enabled=1 AND pending=1 ORDER BY name",
                (tid,),
            ).fetchall()
            for timer in due:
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
                    fires = tid == "general" or self._has_work(now)
                    pressure_reason = "heartbeat"
                else:
                    suppress_care = (self._quiet(now) and scores.get("care", 0) < 100) or self._care_pending_in_outbox()
                    hazard_scores = (
                        [v for k, v in scores.items() if k != "care"]
                        if suppress_care
                        else scores.values()
                    )
                    probability = hazard(hazard_scores, dt)
                    fires = probability == 1 or (
                        probability > 0 and (random.random() if draw is None else draw) < probability
                    )
                    pressure_reason = "pressure"
                if fires:
                    reasons.append(pressure_reason)
                    if scores:
                        targets.append(self._pick_pressure_target(scores, now))
                    elif tid != "general" and self.db.execute(
                        "SELECT 1 FROM ideas WHERE track_id=? AND (last_recalled IS NULL OR last_recalled<=?) LIMIT 1",
                        (tid, now - DAY),
                    ).fetchone():
                        reasons.append("ideas")
            if not reasons:
                return None
            if not targets and scores:
                targets.append(self._pick_pressure_target(scores, now))
            self.db.execute(
                "DELETE FROM timers WHERE at_time<=? AND item_id IN (SELECT id FROM items WHERE track_id=?)",
                (now, tid),
            )
            self.db.execute("UPDATE feeds SET pending=0 WHERE track_id=? AND pending=1", (tid,))
            run = self._admit("foreground", reasons, list(dict.fromkeys(targets)), now, limit)
            self.store.set("last_wake", now)
            return run

    def _evaluate_track(self, now, dt, *, housekeeping_due=False, draw=None, explicit_wake=False):
        """Read-only evaluation of a single track. Never consumes timers, feeds, or last_wake."""
        tid = self.store.track_id
        resumed = self.store.resumed_at()
        cycle = self._cycle(now)
        candidates = []

        # 1. Maintenance evaluation
        period_due = self.policy.period_report and cycle > self.store.get("maintenance_cycle", 0)
        last_hk = self.store.get("last_housekeeping")
        notes_due = housekeeping_due and (
            last_hk is None or now - last_hk >= self.policy.refractory_seconds
        )
        from .memory_sync import inbox

        inbox_due = (last_hk is None or now - last_hk >= INBOX_COOLDOWN) and any(
            r["status"] == "pending" for r in inbox(self.store)
        )
        hk_limit = self._allowance("housekeeping", now)
        if not explicit_wake and (period_due or notes_due or inbox_due) and hk_limit:
            ready_at = self.store.get("maintenance_ready_at")
            if ready_at is None:
                ready_at = now
                self.store.set("maintenance_ready_at", ready_at)
            reasons = (["period"] if period_due else []) + (["notes"] if notes_due else [])
            if inbox_due:
                reasons.append("inbox")
            candidates.append(
                dict(
                    track_id=tid,
                    kind="housekeeping",
                    priority_class="housekeeping",
                    ready_at=ready_at,
                    last_wake=self.store.get("last_wake") or 0,
                    reasons=reasons,
                    limit=hk_limit,
                    cycle=cycle,
                )
            )
        else:
            if self.store.get("maintenance_ready_at") is not None:
                self.store.set("maintenance_ready_at", None)

        # 2. Foreground evaluation
        fg_limit = self._allowance("foreground", now)
        if not fg_limit:
            if self.store.get("foreground_ready_at") is not None:
                self.store.set("foreground_ready_at", None)
            return candidates

        last = self.store.get("last_wake")
        deadlines = [
            str(r["id"])
            for r in self._active()
            if r["is_user_responsibility"]
            and r["deadline"] is not None
            and r["deadline"] <= now
            and r["deadline"] > max(resumed, last if last is not None else self.store.get("origin") - 1)
        ]
        cooling = last is not None and now - last < self.policy.refractory_seconds
        anchor = last if last is not None else self.store.get("origin")
        blocked_by_cooldown = False
        if not explicit_wake:
            if self.policy.mode == "heartbeat" and now - anchor < self.policy.refractory_seconds:
                blocked_by_cooldown = True
            elif cooling and not deadlines:
                blocked_by_cooldown = True
        if blocked_by_cooldown:
            if self.store.get("foreground_ready_at") is not None:
                self.store.set("foreground_ready_at", None)
            return candidates

        due = self.db.execute(
            "SELECT t.* FROM timers t JOIN items i ON i.id=t.item_id "
            "WHERE i.track_id=? AND t.at_time<=? ORDER BY t.at_time,t.id",
            (tid, now),
        ).fetchall()
        feeds = self.db.execute(
            "SELECT name FROM feeds WHERE track_id=? AND enabled=1 AND pending=1 ORDER BY name",
            (tid,),
        ).fetchall()
        reasons = [f"deadline:{key}" for key in deadlines]
        reasons.extend(f"timer:{timer['item_id']}:{timer['purpose']}" for timer in due)
        reasons.extend(f"rss:{feed['name']}" for feed in feeds)
        scores = {key: r["total"] for key, r in self._pressure().items()}

        fires = False
        pressure_reason = None
        if explicit_wake:
            reasons.append("manual_debug")
        elif self.policy.mode == "heartbeat":
            if tid == "general" or self._has_work(now):
                fires = True
                pressure_reason = "heartbeat"
        else:
            if self.store.get("pressure_pending"):
                fires = True
                pressure_reason = "pressure"
            else:
                suppress_care = (self._quiet(now) and scores.get("care", 0) < 100) or self._care_pending_in_outbox()
                hazard_scores = (
                    [v for k, v in scores.items() if k != "care"]
                    if suppress_care
                    else scores.values()
                )
                probability = hazard(hazard_scores, dt)
                if probability == 1 or (
                    probability > 0 and (random.random() if draw is None else draw) < probability
                ):
                    self.store.set("pressure_pending", True)
                    fires = True
                    pressure_reason = "pressure"
        if fires and pressure_reason:
            reasons.append(pressure_reason)
            if tid != "general" and not scores and not due and not feeds and not deadlines and self.db.execute(
                "SELECT 1 FROM ideas WHERE track_id=? AND (last_recalled IS NULL OR last_recalled<=?) LIMIT 1",
                (tid, now - DAY),
            ).fetchone():
                reasons.append("ideas")

        if not reasons:
            if self.store.get("foreground_ready_at") is not None:
                self.store.set("foreground_ready_at", None)
            return candidates

        ready_at = self.store.get("foreground_ready_at")
        if ready_at is None:
            ready_at = now
            self.store.set("foreground_ready_at", ready_at)
        pclass = "wake" if explicit_wake else "deadline" if deadlines else "foreground"
        candidates.append(
            dict(
                track_id=tid,
                kind="foreground",
                priority_class=pclass,
                ready_at=ready_at,
                last_wake=last if last is not None else 0,
                reasons=reasons,
                deadlines=deadlines,
                due=due,
                explicit_wake=explicit_wake,
                limit=fg_limit,
            )
        )
        return candidates

    def tick_all(self, now=None, *, force_track=None, draw=None, housekeeping_check=None):
        """Single-flight 4-phase fair arbitration across all active business tracks."""
        now = timestamp(now)
        if housekeeping_check is None:
            from . import tracks as _tracks

            housekeeping_check = _tracks.housekeeping_due
        with self.store.transaction():
            self.store.set("last_heartbeat_at", now)
            if self.store.get("paused", False):
                return None
            current = self._running()
            if current:
                if now - current["started"] < LEASE:
                    return None
                self._recover_run(current, now)

            # Prune expired wake requests and load active ones.
            self.db.execute("DELETE FROM wake_requests WHERE expires_at<?", (now,))
            wake_reqs = {
                r["track_id"]: r["requested_at"]
                for r in self.db.execute("SELECT track_id, requested_at FROM wake_requests ORDER BY requested_at")
            }

            rows = self.db.execute(
                "SELECT id, builtin FROM tracks WHERE kind='business' AND deleted_at IS NULL "
                "ORDER BY builtin DESC, created_at ASC, id ASC"
            ).fetchall()
            builtins = {r["id"]: bool(r["builtin"]) for r in rows}

            # Phase 1: Advance all non-paused business tracks.
            active_engines = []
            for row in rows:
                tengine = self.for_track(row["id"])
                tstore = tengine.store
                if tstore.is_paused():
                    continue
                previous = tstore.get("tick_at") or now
                resumed = tstore.resumed_at()
                tengine._discard_paused_events()
                dt = max(0, now - max(resumed, previous))
                tstore.set("tick_at", now)
                tengine._advance(now)
                tengine._prune_timers()
                active_engines.append((tengine, dt))

            # Phase 2: Evaluate all tracks without consuming triggers.
            candidates = []
            for tengine, dt in active_engines:
                tid = tengine.store.track_id
                explicit = force_track == tid or tid in wake_reqs
                hk_due = bool(housekeeping_check(tengine.store))
                found = tengine._evaluate_track(now, dt, housekeeping_due=hk_due, draw=draw, explicit_wake=explicit)
                for cand in found:
                    cand["requested_at"] = wake_reqs.get(tid, now)
                    cand["builtin"] = builtins.get(tid, False)
                    candidates.append(cand)

            # Phase 3: Fair arbitration with 30-minute anti-starvation.
            winner = None
            if candidates:
                def rank(c):
                    if c["priority_class"] == "wake":
                        return (0, c["requested_at"], 0)
                    if now - c["ready_at"] >= MAX_PRIORITY_WAIT:
                        return (1, c["ready_at"], 0)
                    if c["priority_class"] == "housekeeping":
                        return (2, c["ready_at"], 0)
                    if c["priority_class"] == "deadline":
                        return (3, c["ready_at"], 0)
                    # Fair foreground rotation: least-recently-woken track goes first.
                    return (4, c["last_wake"], c["ready_at"], 0 if c["builtin"] else 1)

                winner = min(candidates, key=rank)

            # Phase 4: Admit ONLY the winner and consume ONLY its triggers.
            run = None
            if winner is not None:
                tid = winner["track_id"]
                tengine = self.for_track(tid)
                tstore = tengine.store
                if winner["kind"] == "housekeeping":
                    tstore.set("maintenance_ready_at", None)
                    tstore.set("maintenance_cycle", winner["cycle"])
                    tstore.set("last_housekeeping", now)
                    run = tengine._admit("housekeeping", winner["reasons"], [], now, winner["limit"])
                else:
                    self.db.execute("DELETE FROM wake_requests WHERE track_id=?", (tid,))
                    tstore.set("foreground_ready_at", None)
                    tstore.set("pressure_pending", False)
                    targets = list(winner["deadlines"])
                    for timer in winner["due"]:
                        if tstore.activate(timer["item_id"], now):
                            targets.append(str(timer["item_id"]))
                    scores = {key: r["total"] for key, r in tengine._pressure().items()}
                    ordered = sorted(scores, key=scores.get, reverse=True)
                    if winner["explicit_wake"]:
                        if ordered:
                            targets.append(ordered[0])
                    elif ("pressure" in winner["reasons"] or "heartbeat" in winner["reasons"]) and scores:
                        targets.append(tengine._pick_pressure_target(scores, now))
                    if not targets and scores:
                        targets.append(tengine._pick_pressure_target(scores, now))
                    self.db.execute(
                        "DELETE FROM timers WHERE at_time<=? AND item_id IN (SELECT id FROM items WHERE track_id=?)",
                        (now, tid),
                    )
                    self.db.execute("UPDATE feeds SET pending=0 WHERE track_id=? AND pending=1", (tid,))
                    run = tengine._admit("foreground", winner["reasons"], list(dict.fromkeys(targets)), now, winner["limit"])
                    tstore.set("last_wake", now)

            for tengine, _ in active_engines:
                tengine.record_pressure(now, wake=(run is not None and run.track_id == tengine.store.track_id))
            return run
