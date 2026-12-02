import json
import time
from types import SimpleNamespace

import pytest
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope

from proactive_agent import tracks
from proactive_agent.engine import Engine, Policy
from proactive_agent.store import Store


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


def test_peer_window_real_read_only(tmp_path, monkeypatch):
    home = tmp_path / "a"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert tracks.conversation_window(home, 0) == []
    assert not (home / "state.db").exists()
    now = time.time()
    with open_persistence(profile_scope(home=home)) as peer:
        peer.sessions.create(NewSession("user-chat", "cli"))
        peer.sessions.create(NewSession("automatic", "cron"))
        peer.sessions.create(NewSession("unbound", "telegram", chat_type="dm", chat_id="99"))
        peer.sessions.create(NewSession("bound", "telegram", chat_type="dm", chat_id="10"))
        peer.messages.append("unbound", NewMessage("user", "other DM", timestamp=now))
        peer.messages.append("bound", NewMessage("user", "my DM", timestamp=now))
        peer.messages.append("automatic", NewMessage("user", "cron prompt", timestamp=now))
        for row in (NewMessage("user", "old", timestamp=now-20),
                    NewMessage("user", "fresh", timestamp=now-5),
                    NewMessage("user", "plugin signal", timestamp=now-5,
                               display_kind="internal_notification"),
                    NewMessage("tool", "secret tool bytes", timestamp=now-4),
                    NewMessage("assistant", "reply", timestamp=now-3, reasoning="private")):
            peer.messages.append("user-chat", row)
    rows = tracks.conversation_window(home, now-10)
    assert [(r["role"], r["text"]) for r in rows] == [("user", "fresh"), ("assistant", "reply")]
    paired = tracks.conversation_window(home, now-10, delivery_target="telegram:10")
    assert [r["text"] for r in paired] == ["fresh", "reply", "my DM"]


def admitted(store):
    engine = Engine(store, Policy(quiet_start=0, quiet_end=0))
    item = store.create_item("Release", is_user_responsibility=True)
    store.db.execute("UPDATE items SET tonic=100 WHERE id=?", (item,))
    run = engine.tick()
    assert run.track == "foreground"
    return item, engine, run


def test_fresh_foreground_research_append_finish(tmp_path):
    with Store(tmp_path) as store:
        item, engine, run = admitted(store)
        engine.ingest("hermes-releases", [("release-1", "Release v1", "https://example.org", "summary")])
        text = tracks.foreground_prompt(ctx([]), store, engine, run, tmp_path)
        assert "proactive_work" in text and "Release" in text
        for args in [{"action": "search", "query": "Release"},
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
            tracks.run_track(model, store, engine, run("housekeeping"), tmp_path, None)
        assert tracks.read_digest(store, "knowledge") == ""
        assert engine.spent == 123


@pytest.mark.parametrize(("quiet", "success", "advanced"),
                         [(True, True, False), (False, False, False), (False, True, True)])
def test_housekeeping_interest_provenance_compaction_and_report(tmp_path, quiet, success, advanced):
    home = tmp_path / "a"
    (home / "memories").mkdir(parents=True)
    native = home / "memories" / "USER.md"
    native.write_text("I read astronomy papers")
    with Store(tmp_path / "shared") as store:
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
            "discard_ideas": [old], "report": "Recent observations"}
        messages = []
        def deliver(text, cutoff):
            messages.append(text)
            if success:
                store.set("last_report_at", cutoff)
            return success
        model = ctx([reply])
        tracks.run_track(model, store, engine, run("housekeeping"), home, deliver)
        assert model.llm.calls[0]["json_schema"] == tracks.REVIEW_SCHEMA
        assert ("Astronomy" in tracks.read_digest(store, "interests") and
                "Football" not in tracks.read_digest(store, "interests"))
        assert tracks.read_digest(store, "knowledge").strip() == "Reviewed observation"
        assert store.ideas() == []
        assert "lens was scratched" in store.read_note(item)
        assert store.read_note(item).endswith("x" * 100 + "\n")
        assert native.read_text() == "I read astronomy papers"
        assert (store.get("last_report_at") > 1) == advanced
        assert messages == ([] if quiet else ["Recent observations"])


def test_old_obligation_stays_in_report_after_slot_promotion_and_paging(tmp_path):
    with Store(tmp_path) as store:
        ids = [store.create_item(f"Duty {i}", now=time.time()-20*86400,
                                 is_user_responsibility=True) for i in range(18)]
        item_id = ids[-1]
        store.activate(item_id, time.time(), user_requested=True)
        assert store.item(item_id)["updated_at"] > time.time()-5
        engine = Budget(store)
        model = ctx([{"interests": [], "knowledge": "", "compact": "", "discard_ideas": [],
                      "report": ""}])
        tracks.run_track(model, store, engine, run("housekeeping"), tmp_path, None)
        payload = json.loads(model.llm.calls[0]["input"][0]["text"])
        assert payload["stale_count"] == len(ids)
        assert item_id in [i["id"] for i in tracks._responsibilities(store, 12)["items"]]


def test_structured_review_reconciles_real_engine_unknown_cost(tmp_path):
    with Store(tmp_path) as store:
        engine = Engine(store, Policy(quiet_start=0, quiet_end=0), now=time.time()-86500)
        session = engine.tick()
        assert session.track == "housekeeping"
        result = {"interests": [], "knowledge": "", "compact": "", "discard_ideas": [], "report": ""}
        class Reviewer:
            def complete_structured(self, **kwargs):
                invoice = store.db.execute("SELECT reserved FROM runs WHERE id=?", (session.id,)).fetchone()[0]
                assert invoice >= 2 * len(json.dumps(kwargs["json_schema"])) + kwargs["max_tokens"]
                return SimpleNamespace(parsed=result, usage=SimpleNamespace(total_tokens=20, cost_usd=None))
        model = SimpleNamespace(llm=Reviewer(), redact_text=lambda text, force: text)
        labels = tracks.run_track(model, store, engine, session, tmp_path, None)
        engine.finish(session.id, labels)
        events = store.events_since(0)
        assert [e["detail"]["cost"] for e in events if e["kind"] == "usage"] == [None]
        assert engine.snapshot()["budget"]["spent"] == 20
