import json
from types import SimpleNamespace

from proactive_agent import outbox, runner
from proactive_agent.engine import Engine, Policy
from proactive_agent.store import Store


def admitted(store):
    engine = Engine(store, Policy(quiet_start=0, quiet_end=0))
    engine.db.execute("UPDATE motives SET tonic=100,phasic=10 WHERE name='care'")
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
        assert sent == [(["-p", "default", "send", "--to", "telegram:321", "--json", "--file", "-"], "一份简报")]
        assert store.get("unmirrored_message") is None
        store.control("pause")
        assert not send("暂停期间")
        assert len(sent) == 1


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
        store.db.execute("UPDATE motives SET backoff=.5,waiting=1 WHERE name='care'")
        care = "SELECT tonic,phasic,backoff,waiting FROM motives WHERE name='care'"
        before = tuple(store.db.execute(care).fetchone())
        assert send() == "queued"
        assert tuple(store.db.execute(care).fetchone()) == before
        assert _coverage(store, store.get("last_report_at"), 4)["counts"] == {"item_created": 1}
        store.db.execute("UPDATE outbox SET retry_at=0")
        assert outbox.deliver(store, engine, runner.hermes_command)
        assert tuple(store.db.execute(care).fetchone()) == (0, 0, 1, 0)
        assert store.get("last_report_at") == 4
        assert _coverage(store, store.get("last_report_at"), 6)["counts"] == {"note_appended": 1}



def test_quiet_delivery_survives_restart_and_obeys_route(tmp_path, monkeypatch):
    with Store(tmp_path) as store:
        engine, run = admitted(store)
        store.set("dry_run", False)
        store.set("delivery_target", "telegram:123")
        monkeypatch.setattr(engine, "_quiet", lambda _: True)
        sent = []
        def transport(args, *, input, **kwargs):
            sent.append((args, input))
            return SimpleNamespace(returncode=0, stdout='{"success":true}')
        monkeypatch.setattr(runner, "hermes_command", list)
        monkeypatch.setattr(outbox.subprocess, "run", transport)
        assert runner.direct_send(None, store, engine, run.id, "夜间发现") == "queued"
        assert not runner.direct_send(None, store, engine, run.id, "夜间发现")
        assert not sent
        engine.finish(run.id, {})
    with Store(tmp_path) as store:
        engine = Engine(store, Policy(quiet_start=0, quiet_end=0))
        store.set("delivery_target", "telegram:other")
        assert not outbox.deliver(store, engine, list)
        store.set("delivery_target", "telegram:123")
        assert outbox.deliver(store, engine, list)
        assert not outbox.deliver(store, engine, list)
        assert len(sent) == 1 and sent[0][1] == "夜间发现"
