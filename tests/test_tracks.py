import json
import time
from types import SimpleNamespace

import pytest
from hermes_cli.plugins_context import PluginContext

from proactive_agent import tracks
from proactive_agent.engine import Engine, Policy
from proactive_agent.store import Store


@pytest.fixture(autouse=True)
def isolated_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profile"))


def test_context_json_keeps_budget_and_redacts_each_text_record():
    credential = "sk-" + "A1b2C3d4" * 4
    records = {"budget": {"cycle_tokens": 40000}, "coverage": {"reported_tokens": 594},
               "notes": [{"text": "API_KEY=" + credential}, "核对覆盖索引"], "targets": ["care"]}
    result = json.loads(tracks._context_json(SimpleNamespace(
        redact_text=lambda text, force: PluginContext.redact_text(None, text, force=force)), records))
    assert result["budget"] == records["budget"] and result["coverage"] == records["coverage"]
    assert credential not in result["notes"][0]["text"]
    assert result["notes"][1] == "核对覆盖索引" and result["targets"] == ["care"]


def test_deepseek_fixed_wire_cap_blocks_unfunded_review(tmp_path, monkeypatch):
    task = {"provider": "deepseek", "extra_body": {"max_tokens": 1000}}
    monkeypatch.setattr(tracks, "load_config_readonly", lambda: {"auxiliary": {"proactive_housekeeping": task}})
    with Store(tmp_path) as store:
        engine = Budget(store)
        payload = {"user_evidence": []}
        model = ctx([{"interests": [], "knowledge": "", "compact": "", "discard_ideas": [], "language": "und"}])
        engine.limit = tracks._REVIEW_OVERHEAD + len(tracks._context_json(model, payload).encode()) + 999
        with pytest.raises(ValueError, match="insufficient run budget"):
            tracks._review(model, engine, run("housekeeping"), payload)
        assert not model.llm.calls and engine.spent == 0
        engine.limit += 1
        tracks._review(model, engine, run("housekeeping"), payload)
        call = model.llm.calls[0]
        assert call["max_tokens"] == 1000 and call["json_mode"] is True and "json_schema" not in call
        assert json.dumps(tracks.REVIEW_SCHEMA, sort_keys=True) in call["instructions"]
        task["api_mode"] = "anthropic_messages"
        assert tracks.deepseek_review_task({"auxiliary": {"proactive_housekeeping": task}}, chat_only=True) is None


class Model:
    def __init__(self, replies, hook=None):
        self.replies = iter(replies)
        self.calls = []
        self.hook = hook

    def complete_structured(self, **kwargs):
        self.calls.append(kwargs)
        if self.hook:
            self.hook()
        return SimpleNamespace(parsed=next(self.replies),
                               usage=SimpleNamespace(total_tokens=123, cost_usd=0.001))


class Budget:
    def __init__(self, store):
        self.store = store
        self.generation = store.get("generation")
        self.limit = 12000
        self.spent = 0
        self.quiet = False

    def reserve(self, id, bound):
        assert 0 < bound <= self.remaining(id)
        self.spent += bound

    def settle(self, id, bound, tokens, cost):
        self.spent += tokens - bound

    def remaining(self, id):
        return self.limit - self.spent

    def is_current(self, id):
        return self.generation == self.store.get("generation")

    def snapshot(self):
        return {"pressure": {"1": {"total": 90}}, "sources": {}, "budget": {}}

    def entries(self, query, limit):
        return [{"title": "Release v1", "entry_id": query}]

    def can_send(self):
        return not self.quiet


def ctx(replies, hook=None):
    return SimpleNamespace(llm=Model(replies, hook), redact_text=lambda s, force: s)


def run(track):
    return SimpleNamespace(id="wake", track=track, since=0, reasons=["period"])


def admitted(store):
    engine = Engine(store, Policy(quiet_start=0, quiet_end=0))
    item = store.create_item("Release", is_user_responsibility=True)
    store.db.execute("UPDATE items SET tonic=100 WHERE id=?", (item,))
    run = engine.tick()
    assert run.track == "foreground"
    return item, engine, run


def test_fresh_foreground_research_append_finish(tmp_path):
    from proactive_agent import memory_sync
    with Store(tmp_path / "plugin-data/proactive-agent") as store:
        item, engine, run = admitted(store)
        (tmp_path / "memories").mkdir()
        (tmp_path / "memories/USER.md").write_text("default private text")
        memory_sync.memory_write(store, "USER.md", "worker profile")
        memory_sync.push_sync(store, engine, "immediate context")
        engine.ingest("hermes-releases", [("release-1", "Release v1", "https://example.org", "summary")])
        store.append_note(item, "- [finding] Already verified Release v1")
        text = tracks.foreground_prompt(ctx([]), store, engine, run)
        assert "proactive_work" in text and "Release" in text
        context = json.loads(text.split("Context records:\n")[1])
        assert "default private text" not in text
        assert context["memory"]["USER.md"] == "worker profile"
        assert context["sync_inbox"] == ["immediate context"]
        assert context["recent_target_records"][str(item)] == ["- [finding] Already verified Release v1"]
        for args in [{"action": "search", "query": "Release"},
                     {"action": "idea", "text": "Compare two build logs"},
                     {"action": "explore", "title": "Build logs", "keywords": ["build"]},
                     {"action": "append", "id": item, "kind": "failed", "text": "Hash mismatch"},
                     {"action": "finish", "labels": {str(item): "no_progress"}}]:
            result = tracks.foreground_action(store, engine, run.id, args, None)
            if args["action"] == "search":
                assert result["result"][0]["title"] == "Release v1"
        assert "- [failed] Hash mismatch" in store.read_note(item)
        assert store.get("release:" + run.id) == {str(item): "no_progress"}
        with pytest.raises(ValueError, match="not accepting"):
            tracks.foreground_action(store, engine, run.id, {"action": "send", "text": "stale"}, None)


def test_no_privileged_action_or_forged_run_dispatch(tmp_path):
    with Store(tmp_path) as store:
        item, engine, run = admitted(store)
        with pytest.raises(ValueError, match="unknown foreground action"):
            tracks.foreground_action(store, engine, run.id, {"action": "terminal"}, None)
        with pytest.raises(ValueError, match="invalid pressure labels"):
            tracks.foreground_action(store, engine, run.id, {"action": "finish", "labels":
                                     {"99": "satisfied"}}, None)
        store.control("cancel", item)
        with pytest.raises(ValueError, match="stopped"):
            tracks.foreground_action(store, engine, run.id, {"action": "idea"}, None)
        assert store.ideas() == []


def test_stopped_review_accounts_but_cannot_write(tmp_path):
    with Store(tmp_path) as store:
        engine = Budget(store)
        model = ctx([{"knowledge": "stale"}], lambda: store.control("stop"))
        with pytest.raises(ValueError, match="stopped"):
            tracks.run_track(model, store, engine, run("housekeeping"), None)
        assert tracks.read_digest(store, "knowledge") == ""
        assert engine.spent == 123


@pytest.mark.parametrize(("quiet", "success", "advanced"),
                         [(True, True, False), (False, False, False), (False, True, True)])
def test_housekeeping_interest_provenance_compaction_and_report(tmp_path, quiet, success, advanced):
    home = tmp_path / "profiles/proactive"
    (home / "memories").mkdir(parents=True)
    native = home / "memories" / "USER.md"
    native.write_text("I read astronomy papers")
    with Store(tmp_path / "plugin-data/shared") as store:
        engine = Budget(store)
        engine.quiet = quiet
        item = store.create_item("Stars", is_user_responsibility=True)
        store.append_note(item, "- [excluded] bad optics: lens was scratched\n" + "x" * 5000)
        old = store.add_idea("old lead")
        store.set("last_report_at", 1)
        assert tracks.housekeeping_due(store)
        reply = {"interests": [
            {"category": "stable", "summary": "Astronomy", "quote": "astronomy papers", "replaces": ""},
            {"category": "stable", "summary": "Football", "quote": "never said this", "replaces": ""}],
            "knowledge": "Reviewed observation", "compact": "Candidate observations checked.",
            "discard_ideas": [old], "language": "en"}
        messages = []
        def deliver(text, cutoff):
            messages.append(text)
            if quiet:
                return "queued"
            if success:
                store.set("last_report_at", cutoff)
            return success
        model = ctx([reply, {"report": "Recent observations"}])
        tracks.run_track(model, store, engine, run("housekeeping"), deliver)
        assert model.llm.calls[0]["json_schema"] == tracks.REVIEW_SCHEMA
        assert ("Astronomy" in tracks.read_digest(store, "interests") and
                "Football" not in tracks.read_digest(store, "interests"))
        assert tracks.read_digest(store, "knowledge").strip() == "Reviewed observation"
        assert store.ideas() == []
        assert "lens was scratched" in store.read_note(item)
        assert store.read_note(item).endswith("x" * 100 + "\n")
        assert native.read_text() == "I read astronomy papers"
        assert (store.get("last_report_at") > 1) == advanced
        assert messages == ["Recent observations"]


def test_repeat_interest_review_preserves_distinct_evidence_and_corrections(tmp_path):
    source = "我长期关注 SQLite 查询计划，也研究覆盖索引。最近改看 PostgreSQL。"
    evidence = "SQLite 查询计划"
    original = f"- [stable] 研究 SQLite 的执行计划 («{evidence}»)"
    duplicate = f"- [stable] 关注 SQLite 查询规划 («{evidence}»)"
    other = "- [stable] 索引 («覆盖索引»)"
    with Store(tmp_path) as store:
        tracks._write_digest(store, "interests", "\n".join([original, duplicate, other]))
        repeated = {"category": "stable", "summary": "SQLite 执行计划", "quote": evidence, "replaces": ""}
        another = {**repeated, "category": "recent"}
        assert tracks._update_interests(store, [repeated, another], [source]) == 1
        first = tracks.read_digest(store, "interests")
        assert first.splitlines() == [f"- [recent] SQLite 执行计划 («{evidence}»)", original, other]
        assert tracks._update_interests(store, [repeated, another], [source]) == 0
        assert tracks.read_digest(store, "interests") == first
        tracks._write_digest(store, "interests", first + duplicate)
        correction = {**repeated, "summary": "PostgreSQL", "quote": "最近改看 PostgreSQL", "replaces": original}
        assert tracks._update_interests(store, [correction], [source]) == 1
        updated = tracks.read_digest(store, "interests")
        assert original not in updated and duplicate not in updated and other in updated and "最近改看 PostgreSQL" in updated


def test_coverage_counts_interruptions_outside_the_recent_activity_sample(tmp_path):
    with Store(tmp_path) as store:
        for i in range(12):
            store.log("run.finished", {"run": f"r{i}", "unsettled": 0, "interrupted": i == 0}, now=10+i)
        ledger = tracks._coverage(store, 0, 30)
        assert len(ledger["latest"]) == 8
        assert all(not json.loads(row[1])["interrupted"] for row in ledger["latest"])
        assert ledger["counts"]["run.finished"] == 12 and ledger["interrupted_runs"] == 1
        assert tracks._coverage(store, 10, 30)["interrupted_runs"] == 0


def test_delivered_history_is_excluded_from_the_period_report_request(tmp_path):
    now = time.time()
    with Store(tmp_path) as store:
        item = store.create_item("previous-window-item", now=now-60)
        store.append_note(item, "- [finding] old-evidence", now=now-55)
        store.add_idea("previous-window-idea", now=now-50)
        tracks._write_digest(store, "knowledge", "previous-window-digest")
        store.set("last_report_at", now-30)
        store.append_note(item, "- [finding] current-evidence", now=now-2)
        model = ctx([{"interests": [], "knowledge": "", "compact": "", "discard_ideas": [], "language": "en"},
                     {"report": "Current finding"}])
        sent = []
        tracks.run_track(model, store, Budget(store), run("housekeeping"),
                         lambda message, cutoff: sent.append(message))
        review, report = model.llm.calls
        assert "previous-window-digest" in review["input"][0]["text"]
        text = report["input"][0]["text"]
        assert "current-evidence" in text and "previous-window" not in text and "old-evidence" not in text
        assert report["json_schema"] == tracks.REPORT_SCHEMA and sent == ["Current finding"]


def test_old_obligation_stays_in_report_after_slot_promotion_and_paging(tmp_path):
    with Store(tmp_path) as store:
        ids = [store.create_item(f"Duty {i}", now=time.time()-20*86400,
                                 is_user_responsibility=True) for i in range(18)]
        item_id = ids[-1]
        store.activate(item_id, time.time(), user_requested=True)
        assert store.item(item_id)["updated_at"] > time.time()-5
        engine = Budget(store)
        model = ctx([{"interests": [], "knowledge": "", "compact": "", "discard_ideas": [],
                      "language": "en"}, {"report": ""}])
        tracks.run_track(model, store, engine, run("housekeeping"), None)
        payload = json.loads(model.llm.calls[1]["input"][0]["text"])
        assert payload["stale_count"] == len(ids)
        assert item_id in [i["id"] for i in tracks._responsibilities(store, 12)["items"]]


def test_owner_mentions_refresh_stale_obligations_without_reactivating_paused_items(tmp_path):
    now = time.time()
    old = now - 20 * 86400
    with Store(tmp_path) as store:
        engine = Engine(store, now=old)
        ids = {key: store.create_item(key, keywords=[key], is_user_responsibility=True, now=old)
               for key in ("mentioned", "paused-item", "global-pause", "feed-only", "unseen")}
        store.control("pause_item", ids["paused-item"], now=old)
        engine.chat("mentioned and paused-item received a measurement", now=now-1)
        store.control("pause", now=now-1)
        engine.chat("global-pause received a correction", now=now-1)
        store.control("resume", now=now-1)
        engine.ingest("hacker-news", [], now=now)
        engine.ingest("hacker-news", [("new", "feed-only", "link", "")], now=now)
        assert store.item(ids["paused-item"])["attention"] == "paused"
        assert store.item(ids["global-pause"])["phasic"] == 0

        model = ctx([{"interests": [], "knowledge": "", "compact": "", "discard_ideas": [], "language": "en"}, {"report": ""}])
        tracks.run_track(model, store, Budget(store), run("housekeeping"), None)
        payload = json.loads(model.llm.calls[1]["input"][0]["text"])
        assert {i["id"] for i in payload["stale_responsibilities"]} == {ids["feed-only"], ids["unseen"]}


def test_structured_review_reconciles_real_engine_unknown_cost(tmp_path):
    with Store(tmp_path) as store:
        engine = Engine(store, Policy(quiet_start=0, quiet_end=0), now=time.time()-86500)
        session = engine.tick()
        assert session.track == "housekeeping"
        result = {"interests": [], "knowledge": "", "compact": "", "discard_ideas": [], "language": "en"}
        class Reviewer:
            def complete_structured(self, **kwargs):
                invoice = store.db.execute("SELECT reserved FROM runs WHERE id=?", (session.id,)).fetchone()[0]
                assert invoice >= 2 * len(json.dumps(kwargs["json_schema"])) + kwargs["max_tokens"]
                parsed = {"report": ""} if kwargs["json_schema"] == tracks.REPORT_SCHEMA else result
                return SimpleNamespace(parsed=parsed, usage=SimpleNamespace(total_tokens=20, cost_usd=None))
        model = SimpleNamespace(llm=Reviewer(), redact_text=lambda text, force: text)
        labels = tracks.run_track(model, store, engine, session, None)
        engine.finish(session.id, labels)
        events = store.events_since(0)
        assert [e["detail"]["cost"] for e in events if e["kind"] == "usage"] == [None, None]
        assert engine.snapshot()["budget"]["spent"] == 40


def test_review_reserves_headroom_and_still_runs_on_tight_budget(tmp_path):
    with Store(tmp_path) as store:
        engine = Engine(store, Policy(quiet_start=0, quiet_end=0, cycle_tokens=50000, run_tokens=50000, reserve_tokens=50000),
                        now=time.time() - 86500)
        session = engine.tick()
        payload = {"user_evidence": [], "memory_notes": "", "previous_interests": "", "previous_knowledge": "",
                   "note_to_compact": "", "research": [], "ideas": []}
        result = {"interests": [], "knowledge": "", "compact": "", "discard_ideas": [], "language": "zh"}

        class Cushioned:
            def complete_structured(self, **kwargs):
                reserved = store.db.execute("SELECT reserved FROM runs WHERE id=?", (session.id,)).fetchone()[0]
                actual = len(tracks._context_json(model, payload).encode("utf-8")) + tracks._REVIEW_OVERHEAD + kwargs["max_tokens"] + 1350
                assert reserved >= actual
                return SimpleNamespace(parsed=result, usage=SimpleNamespace(total_tokens=actual, cost_usd=None))

        model = SimpleNamespace(llm=Cushioned(), redact_text=lambda text, force: text)
        tracks._review(model, engine, session, payload)
        assert not any(e["kind"] == "request.overrun" for e in store.events_since(0))

        # Tight budget where available == max_tokens (1500): zero headroom left, still succeeds cleanly.
        exact_needed = len(tracks._context_json(model, payload).encode("utf-8")) + tracks._REVIEW_OVERHEAD + 1500
        already_spent = store.db.execute("SELECT spent FROM runs WHERE id=?", (session.id,)).fetchone()[0]
        engine.db.execute("UPDATE runs SET token_limit=? WHERE id=?", (already_spent + exact_needed, session.id))

        class ExactFit:
            def complete_structured(self, **kwargs):
                return SimpleNamespace(parsed=result, usage=SimpleNamespace(total_tokens=exact_needed, cost_usd=None))

        model.llm = ExactFit()
        tracks._review(model, engine, session, payload)
        assert engine.remaining(session.id) == 0


def test_foreground_prompt_isolates_motives_includes_local_time_and_recent_sync(tmp_path):
    from proactive_agent import memory_sync

    now = time.time() - 10
    with Store(tmp_path / "plugin-data/proactive-agent") as store:
        engine = Engine(store, Policy(quiet_start=0, quiet_end=0, refractory_seconds=1, timezone="Asia/Shanghai"),
                        now=now - 100)
        item = store.create_item("Rex tips", is_user_responsibility=True, now=now)
        store.append_note(item, "- [finding] Shift+Cmd+P opens palette", now=now)
        memory_sync.push_sync(store, engine, "recently started morning walks")
        rows = memory_sync.inbox(store)
        rows[0]["status"] = "consumed"
        rows[0]["consumed_at"] = time.time()
        memory_sync.save_inbox(store, rows)

        # care run: includes local_time/timezone & consumed sync_inbox, omits items/responsibilities/sources.
        engine.db.execute("UPDATE motives SET tonic=100 WHERE name='care'")
        care_run = engine.tick(now + 1)
        assert care_run.targets == ["care"]
        care_prompt = tracks.foreground_prompt(ctx([]), store, engine, care_run)
        care_ctx = json.loads(care_prompt.split("Context records:\n")[1])
        assert care_ctx["timezone"] == "Asia/Shanghai" and "local_time" in care_ctx
        assert care_ctx["sync_inbox"] == ["recently started morning walks"]
        assert care_ctx["responsibilities"]["items"] == []
        assert care_ctx["responsibilities"]["count"] == 1
        assert care_ctx["active"] == [] and care_ctx["sources"] == {}
        engine.finish(care_run.id, {"care": "satisfied"}, now + 2)

        # curiosity run: omits responsibilities items and active pool.
        engine.db.execute("UPDATE motives SET tonic=100 WHERE name='curiosity'")
        cur_run = engine.tick(now + 4)
        assert cur_run.targets == ["curiosity"]
        cur_ctx = json.loads(tracks.foreground_prompt(ctx([]), store, engine, cur_run).split("Context records:\n")[1])
        assert cur_ctx["responsibilities"]["items"] == [] and cur_ctx["active"] == []
        assert cur_ctx["sources"]
        engine.finish(cur_run.id, {"curiosity": "satisfied"}, now + 5)

        # Item-targeted run: includes responsibilities items and recent_target_records.
        engine.db.execute("UPDATE items SET tonic=100 WHERE id=?", (item,))
        item_run = engine.tick(now + 7)
        assert item_run.targets == [str(item)]
        item_ctx = json.loads(tracks.foreground_prompt(ctx([]), store, engine, item_run).split("Context records:\n")[1])
        assert [r["id"] for r in item_ctx["responsibilities"]["items"]] == [item]
        assert item_ctx["recent_target_records"][str(item)] == ["- [finding] Shift+Cmd+P opens palette"]


def test_expanded_chinese_digest_capacity(tmp_path):
    """Verify expanded interests.md (6000 chars) and knowledge.md (6000 bytes) survive storage and prompt injection."""
    with Store(tmp_path / "plugin-data/proactive-agent") as store:
        # 1) Interests storage accepts > 2400 chars (up to 6000 chars)
        quotes = [f"科研主题线索{i}" for i in range(40)]
        rows = [
            {"category": "stable", "summary": f"长期关注方向编号{i}的深入研究与应用验证说明" * 2, "quote": q, "replaces": ""}
            for i, q in enumerate(quotes)
        ]
        added = tracks._update_interests(store, rows, quotes)
        saved_interests = tracks.read_digest(store, "interests")
        assert added > 25 and 2400 < len(saved_interests) <= tracks.INTERESTS_STORAGE_CHARS

        # 2) Knowledge storage & housekeeping review accept > 1200 bytes (up to 6000 bytes)
        long_knowledge = ("深度复核结论：稀疏注意力与状态空间模型在长上下文推理中的显存界限分析。\n" * 40).strip()
        assert len(long_knowledge.encode("utf-8")) > 3000
        engine = Budget(store)
        engine.limit = 30000
        reply = {
            "interests": [], "knowledge": long_knowledge, "compact": "",
            "discard_ideas": [], "language": "zh",
        }
        model = ctx([reply])
        hk_run = SimpleNamespace(id="wake", track="housekeeping", since=0, reasons=["notes"])
        tracks.run_track(model, store, engine, hk_run, lambda *a: True)
        saved_knowledge = tracks.read_digest(store, "knowledge")
        assert len(saved_knowledge.encode("utf-8")) > 3000
        assert len(saved_knowledge.encode("utf-8")) <= tracks.KNOWLEDGE_STORAGE_BYTES + 1

        # 3) Foreground prompt injects up to DIGEST_PROMPT_BYTES (3600 bytes) instead of old 800 bytes
        real_engine = Engine(store, Policy(quiet_start=0, quiet_end=0, refractory_seconds=1), now=time.time() - 10)
        store.db.execute("UPDATE motives SET tonic=80 WHERE track_id='general' AND name='curiosity'")
        fg_run = real_engine.tick(force=True)
        prompt = tracks.foreground_prompt(SimpleNamespace(redact_text=lambda text, force: text), store, real_engine, fg_run)
        fg_ctx = json.loads(prompt.split("Context records:\n", 1)[1])
        assert len(fg_ctx["interests"].encode("utf-8")) > 2000
        assert len(fg_ctx["knowledge"].encode("utf-8")) > 2000
