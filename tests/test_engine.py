import math
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from proactive_agent.engine import DAY, HALF_LIFE, HOUR, Engine, Policy, hazard
from proactive_agent.rss import parse_feed, poll
from proactive_agent.store import Store


@pytest.fixture
def engine(tmp_path):
    with Store(tmp_path) as store:
        yield Engine(store, Policy(quiet_start=0, quiet_end=0), now=0)


def full(e, item_id=None):
    if item_id is None:
        e.db.execute("UPDATE motives SET tonic=100,phasic=10 WHERE name='care'")
    else:
        e.db.execute("UPDATE items SET tonic=100 WHERE id=?", (item_id,))


def feed_entry(key, text):
    return (key, text, "", "")


def test_continuous_hazard_interval_and_top_three():
    assert hazard([45], DAY) == 0
    assert hazard([100], 0) == 1
    assert hazard([80, 60, 40], 1) == 1
    p = hazard([68, 30, 21], 60)
    assert p == hazard([68, 30, 21] + [20] * 100, 60)
    assert 1 - (1 - p) ** 10 == pytest.approx(hazard([68, 30, 21], 600))


def test_deadline_acceleration_and_exploration_saturation(engine):
    e = engine
    far = e.store.create_item("future", is_user_responsibility=True, deadline=4*DAY, now=0)
    near = e.store.create_item("today", is_user_responsibility=True, deadline=8*HOUR, now=0)
    open_id = e.store.create_item("explore", now=0)
    e.tick(HOUR, draw=1)
    first = e.store.item(near)["tonic"]
    assert first > e.store.item(far)["tonic"] > e.store.item(open_id)["tonic"]
    e.tick(2*HOUR, draw=1)
    assert e.store.item(near)["tonic"] - first > first
    e.tick(60 * DAY, draw=1)
    assert 60 < e.store.item(open_id)["tonic"] <= 65


def test_explicit_anchors_resonance_and_chat_preserves_care(engine):
    e = engine
    a = e.store.create_item("unrelated title", keywords=["solar"], now=0)
    b = e.store.create_item("second", tags=["SOLAR"], now=0)
    c = e.store.create_item("solar", now=0)
    e.db.execute("UPDATE motives SET tonic=80 WHERE name='care'")
    e.chat("Solar arrays", now=100)
    assert e.store.item(a)["phasic"] == e.store.item(b)["phasic"] == 15
    assert e.store.item(c)["phasic"] == 0
    assert e.snapshot(100)["pressure"]["care"]["tonic"] == pytest.approx(68 + 12 * math.exp(-100 / DAY))
    e.tick(100+HALF_LIFE, draw=1)
    assert e.store.item(a)["phasic"] == pytest.approx(7.5)


def test_shared_feed_does_not_resonate_with_an_item_evicted_in_the_same_pulse(engine):
    e = engine
    source = "hermes-releases"
    weak = e.store.create_item("unhurried", is_user_responsibility=True, rss_sources=[source], now=0)
    for i in range(4):
        e.store.create_item(f"other {i}", is_user_responsibility=True, deadline=400+i, now=0)
    urgent = e.store.create_item("urgent", is_user_responsibility=True, deadline=200,
                                 rss_sources=[source], now=0)
    full(e, urgent)
    run = e.tick(1)
    e.finish(run.id, {str(urgent): "blocked"}, 1)
    e.store.control("resume_item", weak, now=1)
    assert e.store.item(weak)["attention"] == "active"
    assert e.store.item(urgent)["attention"] == "waiting"

    e.ingest(source, [], 2)
    e.ingest(source, [feed_entry("new", "update")], 3)
    assert e.store.item(weak)["attention"] == "waiting"
    assert e.store.item(weak)["phasic"] == 0
    assert e.store.item(urgent)["attention"] == "active"
    assert e.store.item(urgent)["phasic"] == 20
    assert len(e.snapshot(3)["pressure"]) == 9  # Five active items plus four motives.


def test_rss_baseline_and_pulse_and_high_signal_merge(engine):
    e = engine
    regular, high = "hacker-news", "hermes-releases"
    for source in (regular, high):
        e.ingest(source, [feed_entry("old", "baseline")], 0)
    new = [feed_entry("old", "baseline"), feed_entry("new", "today")]
    e.ingest(regular, new, 1)
    e.ingest(regular, new, 1)
    assert e.snapshot(1)["pressure"]["curiosity"]["phasic"] == 3
    assert e.tick(1, draw=1) is None
    item = e.store.create_item("release", rss_sources=[high], now=1)
    due = 2*HOUR + 2
    e.schedule(due, "review", item, now=1)
    e.ingest(high, new, due)
    run = e.tick(due, draw=1)
    assert f"timer:{item}:review" in run.reasons and f"rss:{high}" in run.reasons
    assert e.entries("today")[0]["entry_id"] == "new"
    assert e.tick(due) is None
    e.finish(run.id, {str(item): "momentum"}, due)
    assert e.store.item(item)["tonic"] == 65
    e.ingest(high, new + [feed_entry("third", "third")], due + 1)
    assert e.tick(due + 1) is None
    assert e.tick(due + 2*HOUR).reasons[0] == f"rss:{high}"


def test_parse_atom_and_rss_and_record_fetch_failures(engine):
    assert list(parse_feed(b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>1</id><title>T</title>'
                           b'<link href="L"/></entry></feed>')) == [("1", "T", "L", "")]
    assert list(parse_feed(b'<rss><channel><item><link>L</link><title>T</title></item></channel></rss>')) == [("L","T","L","")]
    calls = []
    def fetch(url):
        calls.append(url)
        raise TimeoutError("feed unavailable")
    poll(engine, now=0, fetch_feed=fetch)
    poll(engine, now=60, fetch_feed=fetch)
    assert len(calls) == 2
    assert [r["kind"] for r in engine.store.events_since(-1)].count("rss.failure") == 2
    engine.store.control("pause", now=100)
    poll(engine, now=HOUR, fetch_feed=fetch)
    assert len(calls) == 2


def test_release_content_backfill_preserves_feed_order_and_does_not_wake(engine):
    feed = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>stable</id><title>v2</title>' \
           b'<content type="html">&lt;p&gt;patch&lt;/p&gt;</content></entry><entry><id>rc</id>' \
           b'<title>v2-rc</title><summary>preview</summary></entry></feed>'
    entries = list(parse_feed(feed))
    engine.ingest("hermes-releases", [(*e[:3], "") for e in entries], 0)
    engine.ingest("hermes-releases", entries, 60)
    results = engine.entries("hermes-releases")
    assert [(e["title"], e["summary"]) for e in results] == [("v2", "<p>patch</p>"), ("v2-rc", "preview")]
    assert engine.tick(60, draw=1) is None


def test_report_reserve_and_request_inflight_at_pause(engine):
    e = Engine(engine.store, replace(engine.policy, cycle_tokens=100, run_tokens=100, reserve_tokens=20), now=0)
    full(e)
    run = e.tick(1)
    assert run.limit == 80
    with pytest.raises(ValueError):
        e.reserve(run.id, 81, 1)
    e.reserve(run.id, 80, 1)
    assert e.remaining(run.id, 1) == 0
    assert e.is_current(run.id, 1)
    e.store.control("pause", now=2)
    assert not e.is_current(run.id, 2)
    e.settle(run.id, 80, 80, 0.01, now=2)
    e.finish(run.id, {}, 2)
    e.store.control("resume", now=3)
    assert e.tick(3*HOUR) is None
    b = e.snapshot(3*HOUR)["budget"]
    assert b["pacing"] < 1 and b["spent"] == 80
    housekeeping = e.tick(3*HOUR, housekeeping_due=True)
    assert housekeeping.track == "housekeeping" and housekeeping.limit == 20
    e.reserve(housekeeping.id, 20, 3*HOUR)
    e.settle(housekeeping.id, 20, 20, now=3*HOUR)
    e.finish(housekeeping.id, {}, 3*HOUR)
    assert e.tick(6*HOUR, housekeeping_due=True) is None
    assert "period" in e.tick(DAY).reasons


def test_lease_recovery_and_cancellation(engine):
    e = engine
    item = e.store.create_item("duty", is_user_responsibility=True, now=0)
    full(e, item)
    run = e.tick(1)
    e.reserve(run.id, 200, 1)
    e.restart(2)
    assert not e.is_current(run.id, 2)
    assert e.snapshot(2)["budget"]["spent"] == 200
    assert e.store.item(item)["backoff"] == .5 and e.store.item(item)["tonic"] == 50
    full(e, item)
    run = e.tick(3*HOUR)
    e.store.control("cancel", item, now=3*HOUR+1)
    assert not e.is_current(run.id, 3*HOUR+1)
    e.finish(run.id, {str(item): "momentum"}, 3*HOUR+1)
    assert e.store.item(item)["goal"] == "cancelled" and e.store.item(item)["tonic"] == 100


def test_four_discharge_labels_and_untouched(engine):
    e = engine
    ids = [e.store.create_item(str(i), is_user_responsibility=True, now=0) for i in range(5)]
    e.db.execute("UPDATE items SET tonic=100,backoff=0.5")
    run = e.tick(0)
    e.finish(run.id, dict(zip(map(str, ids), ["satisfied", "momentum", "no_progress", "blocked"])), 0)
    assert [(e.store.item(i)["tonic"], e.store.item(i)["backoff"]) for i in ids] == [
        (0, 1), (65, .5), (50, .25), (0, .5), (100, .5)]
    assert e.store.item(ids[3])["attention"] == "waiting"
    assert len(e.store.status()["responsibilities"]) == 5


def test_timer_invalidation_cooldown_restart_and_quiet(engine):
    e = engine
    item = e.store.create_item("thing", now=0)
    with pytest.raises(ValueError):
        e.schedule(1, "too soon", item, now=0)
    at = 2*HOUR
    e.schedule(at, "missed", item, now=0)
    e.restart(at+1)
    assert not e.snapshot(at+1)["timers"]
    e.schedule(at*2+1, "revoked", item, now=at+1)
    e.store.control("pause_item", item, now=at+2)
    e.store.control("resume_item", item, now=at+3)
    assert e.tick(at*2+1, draw=1) is None
    e = Engine(e.store, replace(e.policy, quiet_start=22, quiet_end=8, max_messages=1), now=at)
    full(e)
    assert e.tick(5*HOUR).track == "foreground"
    assert not e.can_send(5*HOUR)
    assert e.can_send(8*HOUR)
    e.mark_sent(8*HOUR)
    assert not e.can_send(9*HOUR)
    


def test_hard_deadline_inside_refractory_only_once(engine):
    e = engine
    item = e.store.create_item("deadline", is_user_responsibility=True, deadline=HOUR, now=0)
    full(e)
    run = e.tick(1)
    e.finish(run.id, {}, 1)
    assert e.tick(HOUR-1) is None
    run = e.tick(HOUR)
    assert f"deadline:{item}" in run.reasons
    e.finish(run.id, {}, HOUR)
    assert e.tick(HOUR+1) is None


def test_active_chat_and_urgent_responsibility_inhibit_exploration(engine):
    e = engine
    item = e.store.create_item("open research", now=0)
    duty = e.store.create_item("urgent", is_user_responsibility=True, now=0)
    e.tick(HOUR, draw=1)
    initial_delta = e.store.item(item)["tonic"]
    e.db.execute("UPDATE items SET tonic=90 WHERE id=?", (duty,))
    curiosity = e.snapshot(HOUR)["pressure"]["curiosity"]["tonic"]
    e.chat("unrelated", now=HOUR)
    e.tick(HOUR+900, draw=1)
    assert e.snapshot(HOUR+900)["pressure"]["curiosity"]["tonic"] == pytest.approx(curiosity)
    e.tick(2*HOUR, draw=1)
    assert e.store.item(item)["tonic"] - initial_delta < initial_delta * .5


def test_scheduled_slots_and_deep_backoff(engine):
    e = engine
    item = e.store.create_item("probe", now=0)
    for index in range(8):
        e.schedule(3*HOUR+index, "review", item, now=0)
    with pytest.raises(ValueError, match="eight"):
        e.schedule(4*HOUR, "ninth", item, now=0)
    e.db.execute("UPDATE items SET backoff=0.25 WHERE id=?", (item,))
    assert e.tick(4*HOUR, draw=1) is None
    assert not e.snapshot(4*HOUR)["timers"]


def test_paused_time_does_not_replay_regular_feed_or_timers(engine):
    e = engine
    e.ingest("hermes-releases", [feed_entry("a", "before")], 0)
    item = e.store.create_item("time", now=0)
    e.schedule(2*HOUR, "during pause", item, now=0)
    e.store.control("pause", now=1)
    e.store.control("resume", now=3*HOUR)
    e.ingest("hermes-releases", [feed_entry("b", "during pause")], 3*HOUR)
    assert e.tick(3*HOUR, draw=1) is None
    assert e.snapshot(3*HOUR)["pressure"]["curiosity"]["phasic"] == 0


def test_fixed_heartbeat_fair_baseline(engine):
    e = Engine(engine.store, replace(engine.policy, mode="heartbeat"), now=0)
    e.ingest("hermes-releases", [feed_entry("a", "first")], 0)
    e.ingest("hermes-releases", [feed_entry("b", "new")], HOUR)
    full(e)
    assert e.tick(HOUR) is None
    run = e.tick(2*HOUR)
    assert "heartbeat" in run.reasons and "rss:hermes-releases" in run.reasons
    e.finish(run.id, {}, 2*HOUR)
    assert e.tick(2*HOUR + 1) is None


def test_resume_while_daemon_off_skips_missed_period_and_ages_old_evidence(engine):
    e = engine
    item = e.store.create_item("Weather", keywords=["wind"], now=0)
    e.chat("wind", now=100)
    e.db.execute("UPDATE motives SET tonic=90 WHERE name='care'")
    e.store.control("pause", now=101)
    assert e.tick(DAY) is None
    e.chat("wind", now=2*DAY-2)
    assert e.store.item(item)["phasic"] == 12   # No new topic pulse while paused.
    e.store.control("resume", now=2*DAY-1)
    e.restart(2*DAY-0.5)
    assert e.tick(2*DAY-0.5, draw=1) is None
    assert e.snapshot()["pressure"]["care"]["total"] == pytest.approx(90, abs=.001)
    assert e.store.item(item)["phasic"] < .001
    assert e.tick(2*DAY, draw=1).reasons == ["period"]


def test_restart_keeps_received_release_for_end_of_cooldown(engine):
    e = engine
    high = "hermes-releases"
    e.ingest(high, [feed_entry("first", "baseline")], 1)
    full(e)
    wake = e.tick(2)
    e.finish(wake.id, {"care": "satisfied"}, 2)
    e.ingest(high, [feed_entry("second", "release")], 3)
    assert e.tick(4, draw=1) is None
    e.restart(5)
    assert e.tick(2*HOUR+2, draw=1).reasons == ["rss:hermes-releases"]


def test_external_ticks_skip_downtime_and_keep_the_current_due_review(engine):
    e = engine
    item = e.store.create_item("review", now=0)
    e.schedule(3*HOUR, "stale", item, now=0)
    e.schedule(6*HOUR-20, "current", item, now=0)
    e.restart(6*HOUR, tick_seconds=60)
    run = e.tick(6*HOUR, draw=1)
    assert run.reasons == [f"timer:{item}:current"]
    e.finish(run.id, {}, 6*HOUR)
    e.schedule(8*HOUR, "on schedule", item, now=6*HOUR)
    e.tick(8*HOUR-60, draw=1)
    e.restart(8*HOUR+5, tick_seconds=60)
    assert e.tick(8*HOUR+5, draw=1).reasons == [f"timer:{item}:on schedule"]


def test_scheduler_recovers_already_issued_labels_without_penalizing_work(engine):
    full(engine)
    run = engine.tick(1)
    key = "release:" + run.id
    engine.store.set(key, {"care": "satisfied"})
    engine.restart(2, tick_seconds=60)
    assert engine.store.get(key) is None
    assert engine.snapshot(2)["pressure"]["care"]["total"] == 0
    assert engine.snapshot(2)["pressure"]["care"]["backoff"] == 1


@pytest.mark.parametrize("material", ["blank", "item", "idea", "knowledge.md", "interests.md"])
def test_idle_motive_curves(engine, material):
    store = engine.store
    if material == "item":
        store.create_item("open", now=0)
    elif material == "idea":
        store.add_idea("lead", now=0)
    elif material == "blank":
        (store.data_dir / "knowledge.md").write_text("  \n")
        closed = store.create_item("closed", now=0)
        store.control("complete", closed, now=0)
    else:
        (store.data_dir / material).write_text("prior findings")
    engine._advance(1800)
    assert engine.snapshot(1800)["pressure"]["reflection"]["tonic"] == 0
    engine._advance(DAY)
    p = engine.snapshot(DAY)["pressure"]
    assert p["reflection"]["tonic"] == pytest.approx(
        0 if material == "blank" else 60 * (1 - math.exp(-23.5 / 28)))
    assert p["curiosity"]["tonic"] == pytest.approx(65 * (1 - math.exp(-23.75 / 24)))
    assert p["anticipation"]["tonic"] == 0
    assert p["care"]["tonic"] == pytest.approx(68 * (1 - math.exp(-1)))


@pytest.mark.parametrize("urgent", [True, False])
def test_anticipation_window_across_time_jumps(engine, urgent):
    if urgent:
        item = engine.store.create_item("urgent", is_user_responsibility=True, now=0)
        full(engine, item)
    chat = DAY
    engine.chat("plans", chat)
    engine._advance(chat + 900)
    assert engine.snapshot()["pressure"]["anticipation"]["tonic"] == 0
    engine._advance(chat + DAY)
    expected_24h = 72 * (1 - math.exp(-(0.65 if urgent else 1) * 23.75 / 12))
    assert engine.snapshot()["pressure"]["anticipation"]["tonic"] == pytest.approx(expected_24h)
    engine._advance(chat + 3 * DAY)
    expected_72h = 72 * (1 - math.exp(-(0.65 if urgent else 1) * (23.75 / 12 + 48 / 48)))
    assert engine.snapshot()["pressure"]["anticipation"]["tonic"] == pytest.approx(expected_72h)
    engine._advance(chat + 4 * DAY)
    assert engine.snapshot()["pressure"]["anticipation"]["tonic"] == pytest.approx(expected_72h)


@pytest.mark.parametrize("mode,paused", [("pressure", False), ("heartbeat", False), ("pressure", True)])
def test_material_and_chat_pulses(engine, mode, paused):
    store = engine.store
    e = Engine(store, replace(engine.policy, mode=mode), now=0)
    item = store.create_item("plan", keywords=["release"], now=0)
    if paused:
        store.control("pause", now=0)
    e.db.execute("UPDATE motives SET waiting=1,backoff=0.5 WHERE name IN ('anticipation','reflection')")
    store.add_idea("idea", now=0)
    store.add_idea("idea", now=0)
    store.append_note(item, "note", now=0)
    e.chat("release", 0)
    e.chat("unmatched", 0)
    e.chat(" ", 0)
    enabled = mode == "pressure" and not paused
    for name, amount in [("anticipation", 7), ("reflection", 8)]:
        row = e.db.execute("SELECT phasic,waiting FROM motives WHERE name=?", (name,)).fetchone()
        assert tuple(row) == ((amount, 0) if enabled else (0, 1))
    assert store.item(item)["phasic"] == (12 if enabled else 0)


def test_legacy_motives_migrate_once(tmp_path):
    with Store(tmp_path) as store:
        Engine(store, now=1)
        store.db.execute("DELETE FROM motives WHERE name IN ('reflection','anticipation')")
        store.db.execute("UPDATE motives SET tonic=37 WHERE name='care'")
    with Store(tmp_path) as store:
        e = Engine(store, now=99)
        assert e.member_labels() == {"curiosity": "好奇探索", "reflection": "内省联结",
                                     "anticipation": "前瞻协助", "care": "自然交流"}
        p = e.snapshot()["pressure"]
        assert p.keys() == e.member_labels().keys()
        assert p["care"]["tonic"] == 37
        assert p["reflection"]["total"] == p["anticipation"]["total"] == 0
        assert store.get("origin") == 1
        before = store.db.total_changes
        Engine(store, now=100)
        assert store.db.total_changes == before


@pytest.mark.parametrize("urgent", [False, True])
def test_daily_activity_care_curve(engine, urgent):
    if urgent:
        duty = engine.store.create_item("deadline", is_user_responsibility=True, now=0)
        engine.db.execute("UPDATE items SET tonic=85 WHERE id=?", (duty,))
    for hours in (24, 32):
        engine.chat("working", (hours - 2) * HOUR)
        engine._advance(hours * HOUR)
        expected = 68 * (1 - math.exp(-(0.35 if urgent else 1) * hours / 24))
        assert engine.snapshot()["pressure"]["care"]["tonic"] == pytest.approx(expected)


def test_long_silence_boost_and_cap(engine):
    engine._advance(2 * DAY)
    assert engine.snapshot()["pressure"]["care"]["tonic"] == pytest.approx(68 * (1 - math.exp(-2)) + 24)
    engine._advance(4 * DAY)
    assert engine.snapshot()["pressure"]["care"]["tonic"] == 100


@pytest.mark.parametrize("mode,paused", [("pressure", False), ("pressure", True), ("heartbeat", False)])
def test_care_discovery_and_completion_pulses(engine, mode, paused):
    store = engine.store
    Engine(store, replace(engine.policy, mode=mode), now=0)
    item = store.create_item("research", now=0)
    other = store.create_item("discard", now=0)
    if paused:
        store.control("pause", now=0)
    store.db.execute("UPDATE motives SET backoff=.5,waiting=1 WHERE name='care'")
    care = "SELECT phasic,waiting FROM motives WHERE name='care'"
    store.append_note(item, "progress")
    store.close_exploration(other, "abandoned")
    assert tuple(store.db.execute(care).fetchone()) == (0, 1)
    enabled = mode == "pressure" and not paused
    store.append_note(item, "new [Finding]")
    assert tuple(store.db.execute(care).fetchone()) == ((5, 0) if enabled else (0, 1))
    store.close_exploration(item, "done")
    assert tuple(store.db.execute(care).fetchone()) == ((10, 0) if enabled else (0, 1))


def test_broad_feed_requires_keyword_hit_and_releases_skip_canary(engine):
    item = engine.store.create_item("ESP32 secure boot", keywords=["ESP32"], rss_sources=["hacker-news"], now=0)
    no_kw = engine.store.create_item("Bind HN without keywords", keywords=[], rss_sources=["hacker-news"], now=0)
    engine.ingest("hacker-news", [feed_entry("hn-0", "baseline")], 0)
    engine.ingest("hacker-news", [feed_entry("hn-0", "baseline"), feed_entry("hn-1", "unrelated show hn")], 1)
    assert engine.store.item(item)["phasic"] == 0
    assert engine.store.item(no_kw)["phasic"] == 0
    assert engine.snapshot(1)["pressure"]["curiosity"]["phasic"] == 3
    engine.ingest("hacker-news", [feed_entry("hn-0", "baseline"), feed_entry("hn-1", "unrelated show hn"),
                                  feed_entry("hn-2", "esp32 boot analysis")], 2)
    assert engine.store.item(item)["phasic"] == 20
    assert engine.store.item(no_kw)["phasic"] == 0

    engine.ingest("hermes-releases", [feed_entry("rel-0", "v0.23.6")], 0)
    engine.ingest("hermes-releases", [
        feed_entry("rel-0", "v0.23.6"),
        feed_entry("canary.20261205T064525Z-v0.23.6", "canary.20261205T064525Z-v0.23.6"),
    ], 10)
    assert not engine.entries("canary")
    assert engine.db.execute("SELECT pending FROM feeds WHERE name='hermes-releases'").fetchone()[0] == 0
    assert engine.tick(11, draw=1) is None

    engine.ingest("hermes-releases", [feed_entry("rel-1", "v0.24.0")], 12)
    assert engine.db.execute("SELECT pending FROM feeds WHERE name='hermes-releases'").fetchone()[0] == 1
    assert engine.tick(12, draw=1).reasons == ["rss:hermes-releases"]


def test_custom_rss_crud_migration_and_ssrf_guard(tmp_path):
    # Legacy feeds table without url/high/broad/exclude_keywords migrates cleanly on Store upgrade.
    import sqlite3

    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(legacy_dir / "data.db") as raw:
        raw.executescript("""
            CREATE TABLE feeds(name TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1,
                               baseline INTEGER NOT NULL DEFAULT 0, last_poll REAL, observed REAL,
                               pending INTEGER NOT NULL DEFAULT 0);
            INSERT INTO feeds(name, enabled) VALUES ('hacker-news', 1), ('hermes-releases', 0);
        """)
    with Store(legacy_dir) as store:
        engine = Engine(store, now=0)
        records = engine.source_records()
        assert records["hacker-news"]["url"] == "https://news.ycombinator.com/rss" and records["hacker-news"]["broad"]
        assert not records["hermes-releases"]["enabled"] and records["hermes-releases"]["exclude_keywords"] == ["canary"]

    with Store(tmp_path / "crud") as store:
        engine = Engine(store, now=0)
        created = engine.add_source("rust-blog", "https://blog.rust-lang.org/feed.xml",
                                    high=True, broad=False, exclude_keywords=["nightly", "Nightly", "beta"])
        assert created["exclude_keywords"] == ["nightly", "beta"] and created["high"] and not created["broad"]
        updated = engine.update_source("rust-blog", exclude_keywords=["alpha"], enabled=False)
        assert updated["exclude_keywords"] == ["alpha"] and not updated["enabled"]
        engine.update_source("rust-blog", enabled=True)
        engine.ingest("rust-blog", [feed_entry("r0", "baseline")], 1)
        engine.ingest("rust-blog", [
            feed_entry("r0", "baseline"),
            feed_entry("r1", "Rust alpha release"),
        ], 2)
        assert engine.db.execute("SELECT pending FROM feeds WHERE name='rust-blog'").fetchone()[0] == 0

        # Deleting hermes-releases persists across Engine restarts.
        assert engine.delete_source("hermes-releases") == {"deleted": True, "name": "hermes-releases"}
        assert "hermes-releases" not in Engine(store, now=3).source_records()

        # SSRF guard & validation
        for bad_url in ("http://127.0.0.1/feed.xml", "http://localhost:8080/rss", "https://192.168.1.1/feed",
                        "http://169.254.169.254/latest", "ftp://example.com/rss", "https://user:pass@example.com/rss"):
            with pytest.raises(ValueError):
                engine.add_source("bad-src", bad_url)
        with pytest.raises(ValueError):
            engine.add_source("../bad", "https://example.com/rss")


def test_stagnant_exploration_auto_demotes_without_affecting_responsibilities(engine):
    e = engine
    explore_id = e.store.create_item("Self research", is_user_responsibility=False, now=0)
    duty_id = e.store.create_item("User duty", is_user_responsibility=True, now=0)

    # 1st stagnant run (satisfied with no [finding] and no delivery) -> downgraded to no_progress (backoff=0.5)
    e.db.execute("UPDATE items SET tonic=100,phasic=10 WHERE id=?", (explore_id,))
    run1 = e.tick(10)
    e.finish(run1.id, {str(explore_id): "satisfied"}, 11)
    row1 = e.store.item(explore_id)
    assert row1["attention"] == "active" and row1["backoff"] == 0.5 and row1["stagnant_runs"] == 1

    # 2nd consecutive stagnant run -> auto-demoted to waiting & exploration_stagnant logged
    e.db.execute("UPDATE items SET tonic=100,phasic=10 WHERE id=?", (explore_id,))
    run2 = e.tick(2 * HOUR + 20)
    e.finish(run2.id, {str(explore_id): "satisfied"}, 2 * HOUR + 21)
    row2 = e.store.item(explore_id)
    assert row2["attention"] == "waiting" and row2["tonic"] == 0 and row2["stagnant_runs"] == 2
    assert any(ev["kind"] == "exploration_stagnant" for ev in e.store.events_since(0))

    # Resuming clears stagnant_runs; a real [finding] also resets stagnant_runs and honors satisfied
    e.store.control("resume_item", explore_id, now=2 * HOUR + 30)
    assert e.store.item(explore_id)["stagnant_runs"] == 0
    e.db.execute("UPDATE items SET tonic=100,phasic=10 WHERE id=?", (explore_id,))
    run3 = e.tick(4 * HOUR + 40)
    e.store.append_note(explore_id, "- [finding] Real new insight", now=4 * HOUR + 41)
    e.finish(run3.id, {str(explore_id): "satisfied"}, 4 * HOUR + 42)
    row3 = e.store.item(explore_id)
    assert row3["attention"] == "active" and row3["backoff"] == 1 and row3["stagnant_runs"] == 0

    # User responsibility items are never downgraded by safeguard B.
    e.db.execute("UPDATE items SET tonic=100,phasic=10 WHERE id=?", (duty_id,))
    run4 = e.tick(6 * HOUR + 50)
    e.finish(run4.id, {str(duty_id): "satisfied"}, 6 * HOUR + 51)
    assert e.store.item(duty_id)["attention"] == "active" and e.store.item(duty_id)["backoff"] == 1


def test_broad_rss_curiosity_throttled_and_capped(engine):
    e = engine
    e.ingest("hacker-news", [feed_entry("hn-base", "baseline")], 0)
    e.ingest("hermes-releases", [feed_entry("rel-base", "v0.1.0")], 0)
    batch1 = [feed_entry("hn-base", "baseline")] + [feed_entry(f"hn-a-{i}", f"post {i}") for i in range(10)]
    e.ingest("hacker-news", batch1, 1)
    assert e.snapshot(1)["pressure"]["curiosity"]["phasic"] == 6

    for step in range(2, 10):
        batch = batch1 + [feed_entry(f"hn-b-{step}-{i}", f"extra {step}-{i}") for i in range(5)]
        e.ingest("hacker-news", batch, step)
        batch1 = batch
    assert e.snapshot(9)["pressure"]["curiosity"]["phasic"] == 28

    # Dedicated (broad=False) unmatched feed entries still pulse +20 and can exceed 28.
    e.ingest("hermes-releases", [feed_entry("rel-base", "v0.1.0"), feed_entry("rel-1", "v0.2.0")], 9)
    assert e.snapshot(9)["pressure"]["curiosity"]["phasic"] == 48


def test_motive_backoff_recovers_and_prevents_monopoly(engine):
    e = engine
    e.db.execute("UPDATE motives SET backoff=0.25 WHERE name IN ('reflection','anticipation')")
    e._advance(12 * HOUR)
    expected_12h = 1.0 - 0.75 * math.exp(-1)
    p12 = e.snapshot(12 * HOUR)["pressure"]
    assert p12["reflection"]["backoff"] == pytest.approx(expected_12h)
    assert p12["anticipation"]["backoff"] == pytest.approx(expected_12h)
    e._advance(72 * HOUR)
    p72 = e.snapshot(72 * HOUR)["pressure"]
    assert p72["reflection"]["backoff"] == 1.0 and p72["anticipation"]["backoff"] == 1.0

    # Clear periodic housekeeping due from the 72h jump, then set up a foreground curiosity run.
    period_run = e.tick(72 * HOUR)
    assert period_run.track == "housekeeping"
    e.finish(period_run.id, {}, 72 * HOUR)

    # Last foreground run targeted curiosity -> anticipation at 47 beats curiosity at 52 (<100).
    e.db.execute("UPDATE motives SET tonic=52,phasic=0 WHERE name='curiosity'")
    e.db.execute("UPDATE motives SET tonic=0,phasic=0 WHERE name IN ('care','anticipation','reflection')")
    run1 = e.tick(72 * HOUR + 1, draw=0)
    assert run1.targets == ["curiosity"]
    e.finish(run1.id, {"curiosity": "satisfied"}, 72 * HOUR + 2)

    t_next = 74 * HOUR + 10
    e.db.execute("UPDATE motives SET tonic=52,phasic=0 WHERE name='curiosity'")
    e.db.execute("UPDATE motives SET tonic=47,phasic=0 WHERE name='anticipation'")
    e.db.execute("UPDATE motives SET tonic=40,phasic=0 WHERE name='reflection'")
    e.db.execute("UPDATE motives SET tonic=5,phasic=0 WHERE name='care'")
    run2 = e.tick(t_next, draw=0)
    assert run2.targets == ["anticipation"]
    e.finish(run2.id, {"anticipation": "satisfied"}, t_next + 1)

    # A motive hitting mandatory 100 is never damped even if it ran most recently.
    t_third = 76 * HOUR + 20
    e.db.execute("UPDATE motives SET tonic=100,phasic=0 WHERE name='anticipation'")
    e.db.execute("UPDATE motives SET tonic=60,phasic=0 WHERE name='reflection'")
    run3 = e.tick(t_third, draw=1)
    assert run3.targets == ["anticipation"]
    e.finish(run3.id, {"anticipation": "satisfied"}, t_third + 1)

    # Open deadline user responsibility items are never damped even after winning previously.
    duty = e.store.create_item("Duty", is_user_responsibility=True, deadline=t_third + 100_000, now=t_third + 2)
    t_fourth = 78 * HOUR + 30
    e.db.execute("UPDATE items SET tonic=55,phasic=0 WHERE id=?", (duty,))
    e.db.execute("UPDATE motives SET tonic=50,phasic=0 WHERE name='reflection'")
    run4 = e.tick(t_fourth, draw=0)
    assert run4.targets == [str(duty)]
    e.finish(run4.id, {str(duty): "satisfied"}, t_fourth + 1)
    t_fifth = 80 * HOUR + 40
    e.db.execute("UPDATE items SET tonic=55,phasic=0 WHERE id=?", (duty,))
    e.db.execute("UPDATE motives SET tonic=50,phasic=0 WHERE name='reflection'")
    run5 = e.tick(t_fifth, draw=0)
    assert run5.targets == [str(duty)]


def test_no_deadline_interest_slow_cadence_diminishing_and_anticipation_floor(tmp_path):
    with Store(tmp_path) as store:
        e = Engine(store, Policy(quiet_start=22, quiet_end=8, timezone="Asia/Shanghai"), now=0)
        interest = e.store.create_item("Rex tips", is_user_responsibility=True, keywords=["rex"], now=0)
        deadline_duty = e.store.create_item("Exam prep", is_user_responsibility=True, deadline=10 * DAY, now=0)
        e._advance(DAY)
        assert e.store.item(interest)["tonic"] == pytest.approx(55 * (1 - math.exp(-24 / 72)))
        assert e.store.item(interest)["tonic"] < 20 < e.store.item(deadline_duty)["tonic"]

        # Satisfied with a real finding: stays active (no waiting), resets tonic, and dims backoff (1.0 -> 0.5 -> 0.25).
        # First clear the periodic housekeeping run from crossing into Day 2 and silence deadline_duty.
        period_run = e.tick(2 * DAY)
        assert period_run.track == "housekeeping"
        e.finish(period_run.id, {}, 2 * DAY)
        e.store.control("complete", deadline_duty, now=2 * DAY)
        for expected_backoff, t in ((0.5, 2 * DAY + 1), (0.25, 2 * DAY + 3 * HOUR)):
            e.db.execute("UPDATE motives SET tonic=0,phasic=0")
            e.db.execute("UPDATE items SET tonic=90,phasic=0 WHERE id=?", (interest,))
            run = e.tick(t, draw=0)
            assert run.targets == [str(interest)]
            e.store.append_note(interest, f"- [finding] tip at {t}", now=t + 1)
            e.finish(run.id, {str(interest): "satisfied"}, t + 2)
            row = e.store.item(interest)
            assert row["attention"] == "active" and row["tonic"] == 0 and row["backoff"] == expected_backoff

        # Mentioning the interest in user chat restores backoff to 1.0.
        e.chat("how about rex", now=2 * DAY + 4 * HOUR)
        assert e.store.item(interest)["backoff"] == 1.0

        # Anticipation discharged to 0 after chat + 3*DAY recovers gently toward 50 when material exists.
        t_ant = 10 * DAY
        e._advance(t_ant)
        e.db.execute("UPDATE motives SET tonic=0,phasic=0 WHERE name='anticipation'")
        e._advance(t_ant + 72 * HOUR)
        assert e.snapshot(t_ant + 72 * HOUR)["pressure"]["anticipation"]["tonic"] == pytest.approx(
            50 * (1 - math.exp(-1))
        )

        # Quiet hours (22:00-08:00 Asia/Shanghai) suppress care (<100), waking cleanly after 08:00.
        quiet_ts = datetime(2026, 12, 11, 2, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        awake_ts = datetime(2026, 12, 11, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        e.store.set("tick_at", quiet_ts - 60)
        e.store.set("pressure_at", quiet_ts)
        e.store.set("maintenance_cycle", e._cycle(awake_ts))
        e.store.set("last_wake", 0)
        e.db.execute("UPDATE motives SET tonic=60,phasic=0 WHERE name='care'")
        e.db.execute("UPDATE motives SET tonic=0,phasic=0 WHERE name!='care'")
        e.db.execute("UPDATE items SET tonic=0,phasic=0")
        assert e.tick(quiet_ts, draw=0) is None
        run_awake = e.tick(awake_ts, draw=0)
        assert run_awake and run_awake.targets == ["care"]
