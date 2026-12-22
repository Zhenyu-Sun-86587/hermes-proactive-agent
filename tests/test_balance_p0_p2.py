"""Tests for P0/P1/P2 balance, anti-spin, care isolation, anti-echo-chamber, and observability."""
import json
import time
from types import SimpleNamespace

from proactive_agent import control, integration, outbox, setup, tracks
from proactive_agent.engine import DAY, HOUR, Engine, Policy
from proactive_agent.store import Store


def _provision(home, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("model:\n  default: test-model\n  provider: openai\n", encoding="utf-8")
    (home / ".env").write_text("TEST_KEY=placeholder\n", encoding="utf-8")
    with integration.user_store(None) as store:
        engine = Engine(store, control.policy(store))
        setup.apply_setup(store, engine, {"delivery": {"dry_run": False, "delivery_target": "onebot:private:12345"}})


def test_p0_research_heartbeat_does_not_spin_on_cooling_ideas_or_waiting_items(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    _provision(home, monkeypatch)
    with integration.user_store(None) as store:
        control.create_track(
            store,
            id="research",
            display_name="科研",
            motives=[],
            policy_config={"mode": "heartbeat", "refractory_seconds": 900, "delivery_mode": "silent", "period_report": False},
        )
        store.set("origin", 1000)
        rstore = store.for_track("research")
        rstore.set("pressure_at", 1000)
        rstore.set("tick_at", 1000)
        rengine = Engine(rstore, control.policy(rstore), now=1000)
        # Pure waiting item must NOT trigger _has_work
        item = rstore.create_item("Paused-like waiting item", now=1000)
        rstore.db.execute("UPDATE items SET attention='waiting' WHERE id=?", (item,))
        assert not rengine._has_work(2500)

        # Fresh idea DOES trigger _has_work and tags reason 'ideas'
        idea_id = rstore.add_idea("Investigate chunked SSM", now=1000)
        assert rengine._has_work(2500)
        run = rengine.tick(now=2500, draw=1.0)
        assert run is not None and "ideas" in run.reasons
        rengine.finish(run.id, {}, now=2510)

        # Once all ideas are in 24h recall cooldown, heartbeat MUST stay idle (no spinning!)
        rstore.db.execute("UPDATE ideas SET last_recalled=? WHERE id=?", (2505, idea_id))
        assert not rengine._has_work(4000)
        assert rengine.tick(now=4000, draw=1.0) is None
        # After 24h cooldown passes, idea becomes recallable again
        assert rengine._has_work(2505 + DAY + 1)


def test_p0_care_queued_preserves_tonic_blocks_duplicate_and_isolates_context(tmp_path):
    now = time.time()
    with Store(tmp_path / "plugin-data/proactive-agent") as store:
        engine = Engine(store, Policy(quiet_start=0, quiet_end=0, refractory_seconds=1), now=now - 100)
        store.set("delivery_target", "onebot:private:123")
        store.set("dry_run", False)
        idea_id = store.add_idea("Deep RSI paper lead", tags=["rsi"], now=now - 50)
        tracks._write_digest(store, "knowledge", "Technical paper digest that must not leak into care")
        store.db.execute("UPDATE motives SET tonic=85, phasic=15 WHERE track_id='general' AND name='care'")

        run = engine.tick(now=now, draw=0.0)
        assert run is not None and run.targets == ["care"]

        # Care prompt must NOT recall ideas (preserves last_recalled=None) and must NOT inject knowledge.md
        prompt = tracks.foreground_prompt(SimpleNamespace(redact_text=lambda t, force: t), store, engine, run)
        assert "CARE (natural daily-life check-in)" in prompt
        ctx = json.loads(prompt.split("Context records:\n", 1)[1])
        assert ctx["recalled"] == [] and ctx["knowledge"] == ""
        assert store.idea(idea_id)["last_recalled"] is None

        # Queue care message in outbox without delivering yet -> finish must preserve tonic (not wipe to 0)
        with store.transaction():
            outbox.enqueue(store, run.id, "晚上好，今天早点休息呀", now=now + 1)
        engine.finish(run.id, {"care": "satisfied"}, now=now + 2)
        care_row = store.db.execute("SELECT tonic, phasic FROM motives WHERE track_id='general' AND name='care'").fetchone()
        assert care_row["tonic"] >= 80.0 and care_row["phasic"] == 0.0

        # While care message is pending in outbox, care is suppressed from picking/double-queueing
        assert engine._care_pending_in_outbox()
        scores = {"care": 95.0, "curiosity": 40.0}
        assert engine._pick_pressure_target(scores, now + 10) == "curiosity"


def test_p1_recall_ideas_one_related_one_exploratory_and_pulse_caps(tmp_path):
    now = time.time()
    with Store(tmp_path / "plugin-data/proactive-agent") as store:
        engine = Engine(store, Policy(quiet_start=0, quiet_end=0, refractory_seconds=1), now=now - 100)
        active = store.create_item("Agent benchmark study", keywords=["agent", "benchmark"], tags=["rsi"], now=now - 90)
        r1 = store.add_idea("Agent benchmark paper A", tags=["rsi"], now=now - 80)
        r2 = store.add_idea("Agent benchmark paper B", tags=["rsi"], now=now - 70)
        u1 = store.add_idea("Weekend coffee roasting beans guide", tags=["life"], now=now - 60)

        recalled = store.recall_ideas(now)
        ids = {i["id"] for i in recalled}
        assert len(recalled) == 2
        assert u1 in ids and bool(ids & {r1, r2})

        # Per-run pulse cap & zero pulse on failed/excluded
        store.db.execute("UPDATE motives SET tonic=0, phasic=0, backoff=1 WHERE track_id='general'")
        run = engine.tick(now=now, force=True)
        tracks.foreground_action(store, engine, run.id, {"action": "append", "id": active, "kind": "failed", "text": "404 dead link"}, lambda t: True)
        tracks.foreground_action(store, engine, run.id, {"action": "append", "id": active, "kind": "excluded", "text": "unverified claim"}, lambda t: True)
        refl_after_neg = store.db.execute("SELECT phasic FROM motives WHERE track_id='general' AND name='reflection'").fetchone()[0]
        assert refl_after_neg == 0.0

        for i in range(4):
            tracks.foreground_action(store, engine, run.id, {"action": "append", "id": active, "kind": "finding", "text": f"Verified finding {i}"}, lambda t: True)
            tracks.foreground_action(store, engine, run.id, {"action": "idea", "text": f"Unique new idea number {i}"}, lambda t: True)
        refl_capped = store.db.execute("SELECT phasic FROM motives WHERE track_id='general' AND name='reflection'").fetchone()[0]
        care_capped = store.db.execute("SELECT phasic FROM motives WHERE track_id='general' AND name='care'").fetchone()[0]
        assert refl_capped <= 12.0 and care_capped <= 4.0


def test_p1_starvation_bonus_helps_long_neglected_motive(tmp_path):
    with Store(tmp_path) as store:
        engine = Engine(store, Policy(quiet_start=0, quiet_end=0, refractory_seconds=1), now=0)
        # curiosity ran recently (at 48h - 2h), care never ran since origin (0) -> 48h waiting -> +18 bonus
        t_now = 48 * HOUR
        r = engine.tick(now=t_now - 2 * HOUR, force=True)
        store.db.execute("UPDATE runs SET targets='[\"curiosity\"]' WHERE id=?", (r.id,))
        engine.finish(r.id, {}, now=t_now - 2 * HOUR + 10)
        # Even though anticipation has 52 vs care 42, care's 48h wait bonus (+18 => 60) lets care win!
        r2 = engine.tick(now=t_now - HOUR, force=True)
        store.db.execute("UPDATE runs SET targets='[\"anticipation\"]' WHERE id=?", (r2.id,))
        engine.finish(r2.id, {}, now=t_now - HOUR + 10)
        picked = engine._pick_pressure_target({"anticipation": 52.0, "care": 42.0, "curiosity": 40.0}, t_now)
        assert picked == "care"


def test_p2_stratified_interests_idea_dedup_delivered_topics_and_health(tmp_path):
    now = time.time()
    with Store(tmp_path / "plugin-data/proactive-agent") as store:
        engine = Engine(store, Policy(quiet_start=0, quiet_end=0, refractory_seconds=1), now=now - 100)

        # 1) Stratified interests preserves stable interests even behind huge recent burst
        recent_lines = [f"- [recent] 近期科研论文流水线追踪条目 {i}：关于多智能体训练与数据筛选的详细说明" for i in range(40)]
        stable_lines = ["- [stable] 平时喜欢极简工具、咖啡与轻松日常话题 («极简与轻松日常»)"]
        combined = "\n".join(recent_lines + stable_lines)
        sampled = tracks._sample_interests(combined, 1200)
        assert "极简工具" in sampled and len(sampled.encode("utf-8")) <= 1200

        # 2) Lightweight approximate idea dedup by canonical URL and arXiv ID
        i1 = store.add_idea("Google SpannerCG code graph https://cloud.google.com/blog/spannercg?utm_source=hn", tags=["agent"])
        i2 = store.add_idea("Another summary of SpannerCG https://cloud.google.com/blog/spannercg/", tags=["tools"])
        assert i1 == i2
        assert set(store.idea(i1)["tags"]) == {"agent", "tools"}

        a1 = store.add_idea("ArchEval benchmark https://arxiv.org/abs/2612.21142", tags=["bench"])
        a2 = store.add_idea("Follow-up on arXiv:2612.21142 evaluation methodology", tags=["eval"])
        assert a1 == a2

        # 3) Delivered topics & health observability in control.state()
        item = store.create_item("Delivered exploration", now=now - 50)
        run = engine.tick(now=now - 40, force=True)
        store.db.execute("UPDATE runs SET targets='[\"curiosity\"]' WHERE id=?", (run.id,))
        tracks.foreground_action(store, engine, run.id, {"action": "append", "id": item, "kind": "finding", "text": "PureDarwin 2026.12 ships new disk image"}, lambda t: True)
        engine.mark_sent(now=now - 35, reset_care=False, run_id=run.id)
        engine.finish(run.id, {"curiosity": "satisfied"}, now=now - 30)

        topics = tracks._recent_delivered_topics(store)
        assert any("PureDarwin" in t for t in topics)

        st = control.state(store, engine, now=now)
        assert "health" in st
        assert "care" in st["health"]["motive_stats"]
        assert st["health"]["motive_stats"]["curiosity"]["last_delivered_at"] is not None
        assert st["health"]["empty_target_runs_7d"] == 0
        assert 0.0 <= st["health"]["no_output_run_ratio_7d"] <= 1.0
