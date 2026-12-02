import json
from types import SimpleNamespace

from proactive_agent import integration, runner
from proactive_agent.engine import Engine, Policy
from proactive_agent.store import Store


def admitted(store):
    engine = Engine(store, Policy(quiet_start=0, quiet_end=0))
    engine.db.execute("UPDATE motives SET tonic=100 WHERE name='care'")
    return engine, engine.tick()


def test_direct_send_to_paired_profile_and_mirror_receipt(tmp_path, monkeypatch):
    ctx = SimpleNamespace(get_config=lambda key, default=None: "personal")
    with Store(tmp_path) as store:
        engine, run = admitted(store)
        sent = []
        store.set("delivery_target", "telegram:321")
        monkeypatch.setattr(runner, "hermes_command", list)
        def transport(args, *, input, **_):
            sent.append((args, input))
            return SimpleNamespace(returncode=0, stdout=json.dumps({"success": True, "mirrored": True}))
        monkeypatch.setattr(runner.subprocess, "run", transport)
        send = lambda text: runner.direct_send(ctx, store, engine, run.id, text)
        assert not send("观察期")
        store.set("dry_run", False)
        assert not send("MEDIA:/tmp/report.md")
        assert send("一份简报") and not send("一份简报")
        assert sent == [(["-p", "personal", "send", "--to", "telegram:321", "--json", "--file", "-"], "一份简报")]
        assert store.get("unmirrored_message") is None
        store.control("pause")
        assert not send("暂停期间")
        assert len(sent) == 1


def test_delivered_text_only_enters_bound_conversation_once(tmp_path, monkeypatch):
    ctx = SimpleNamespace(get_config=lambda key, default=None: default, session_source=lambda: "",
                          in_delegated_child=lambda **_: False, fork_origin=lambda: "",
                          turn_origin=lambda: None, current_cron_execution=lambda: None)
    monkeypatch.setattr(integration, "user_store", lambda _: Store(tmp_path))
    from gateway import session_context
    with Store(tmp_path) as store:
        store.set("delivery_target", "telegram:321")
        store.set("unmirrored_message", {"target": "telegram:321", "text": "进展"})
        (store.data_dir / "knowledge.md").write_text("后台资料")
    before = integration.turn_hook(ctx)
    def turn(chat):
        lookup = {"HERMES_SESSION_CHAT_TYPE": "dm", "HERMES_SESSION_CHAT_ID": chat}
        monkeypatch.setattr(session_context, "get_session_env", lambda key: lookup.get(key, ""))
        return before(platform="telegram", user_message="接着说")
    assert turn("999") is None
    first = turn("321")["context"]
    assert "<delivered_assistant_message>\n进展\n</delivered_assistant_message>" in first
    assert first.index("进展") < first.index("后台资料")
    assert turn("321")["context"] == "后台复核的资料（仅供参考）\n后台资料"


def test_report_watermark_covers_only_logs_read_before_successful_delivery(tmp_path, monkeypatch):
    from proactive_agent.tracks import _coverage

    with Store(tmp_path) as store:
        engine, run = admitted(store)
        ctx = SimpleNamespace(get_config=lambda key, default=None: "personal")
        store.set("delivery_target", "telegram:123")
        store.set("dry_run", False)
        store.set("last_report_at", 1)
        store.log("item_created", {"title": "included"}, now=3)
        store.log("note_appended", {"id": 5}, now=5)
        monkeypatch.setattr(runner, "hermes_command", list)
        outcomes = iter([False, True])
        def transport(*args, **kwargs):
            success = next(outcomes)
            return SimpleNamespace(returncode=0, stdout=json.dumps({"success": success, "mirrored": True}))
        monkeypatch.setattr(runner.subprocess, "run", transport)
        send = lambda: runner.direct_send(ctx, store, engine, run.id, "period report", report_through=4)
        assert not send()
        assert _coverage(store, store.get("last_report_at"), 4)["counts"] == {"item_created": 1}
        assert send()
        assert store.get("last_report_at") == 4
        assert _coverage(store, store.get("last_report_at"), 6)["counts"] == {"note_appended": 1}
