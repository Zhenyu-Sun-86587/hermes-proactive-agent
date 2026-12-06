import math
from dataclasses import replace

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
    source = "hacker-news"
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
    assert e.snapshot(1)["pressure"]["curiosity"]["phasic"] == 20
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
    engine._advance(chat + 2 * DAY)
    expected = 72 * (1 - math.exp(-(0.65 if urgent else 1) * 23.75 / 12))
    assert engine.snapshot()["pressure"]["anticipation"]["tonic"] == pytest.approx(expected)
    engine._advance(chat + 3 * DAY)
    assert engine.snapshot()["pressure"]["anticipation"]["tonic"] == pytest.approx(expected)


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
    engine.ingest("hacker-news", [feed_entry("hn-0", "baseline")], 0)
    engine.ingest("hacker-news", [feed_entry("hn-0", "baseline"), feed_entry("hn-1", "unrelated show hn")], 1)
    assert engine.store.item(item)["phasic"] == 0
    assert engine.snapshot(1)["pressure"]["curiosity"]["phasic"] == 20
    engine.ingest("hacker-news", [feed_entry("hn-0", "baseline"), feed_entry("hn-1", "unrelated show hn"),
                                  feed_entry("hn-2", "esp32 boot analysis")], 2)
    assert engine.store.item(item)["phasic"] == 20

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
