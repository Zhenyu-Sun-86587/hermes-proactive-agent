import json
from types import SimpleNamespace

import pytest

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
        store.db.execute("UPDATE motives SET tonic=40,phasic=10,backoff=.5,waiting=0 WHERE name='care'")
        care = "SELECT tonic,phasic,backoff,waiting FROM motives WHERE name='care'"
        before = tuple(store.db.execute(care).fetchone())
        assert send() == "queued"
        assert tuple(store.db.execute(care).fetchone()) == before
        assert _coverage(store, store.get("last_report_at"), 4)["counts"] == {"item_created": 1}
        store.db.execute("UPDATE outbox SET retry_at=0")
        assert outbox.deliver(store, engine, runner.hermes_command)
        after = tuple(store.db.execute(care).fetchone())
        assert after[0] == pytest.approx(40.0, abs=0.1)
        assert after[1] == pytest.approx(7.5, abs=0.1)
        assert after[2] == pytest.approx(0.5, abs=0.01)
        assert after[3] == 0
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


def test_outbox_spacing_expiry_cap_and_quota_release(tmp_path, monkeypatch):
    from proactive_agent import control

    t0 = 100_000.0
    with Store(tmp_path) as store:
        engine = Engine(store, Policy(quiet_start=0, quiet_end=0, max_messages=2), now=t0)
        store.set("dry_run", False)
        store.set("delivery_target", "telegram:123")
        sent = []

        def transport(args, *, input, **kwargs):
            sent.append(input)
            return SimpleNamespace(returncode=0, stdout='{"success":true}')

        monkeypatch.setattr(outbox.subprocess, "run", transport)

        # Queue 3 non-report exploration entries + 1 period report during quiet hours -> cap drops oldest exploration,
        # preserves 2 newest exploration items AND preserves the period report.
        with store.transaction():
            outbox.enqueue(store, "r1", "exp-1", now=t0)
            outbox.enqueue(store, "r2", "exp-2", now=t0 + 1)
            outbox.enqueue(store, "r3", "exp-3", now=t0 + 2)
            outbox.enqueue(store, "r4", "report-1", report_through=t0 + 3, now=t0 + 3)

        remaining = [r["text"] for r in store.db.execute("SELECT text FROM outbox ORDER BY id")]
        assert remaining == ["exp-2", "exp-3", "report-1"]
        expired = [e for e in store.events_since(0) if e["kind"] == "delivery.expired"]
        assert len(expired) == 1 and expired[0]["detail"]["reason"] == "queue_cap"

        # 1st deliver prioritizes the period report at t0 + 10.
        assert outbox.deliver(store, engine, list, now=t0 + 10)
        assert sent == ["report-1"]

        # Attempt immediate 2nd deliver within 30 min -> deferred by MIN_DELIVERY_INTERVAL.
        assert not outbox.deliver(store, engine, list, now=t0 + 60)
        st = control.state(store, engine, now=t0 + 60)
        assert st["delivery"]["next_spacing_at"] == t0 + 10 + outbox.MIN_DELIVERY_INTERVAL
        assert st["delivery"]["queue"] == {"pending": 2}
        assert st["delivery"]["next_quota_release_at"] is None

        # After 30 min spacing, 2nd deliver sends exp-2 and reaches max_messages=2 quota.
        t_second = t0 + 10 + outbox.MIN_DELIVERY_INTERVAL
        assert outbox.deliver(store, engine, list, now=t_second)
        assert sent == ["report-1", "exp-2"]
        st2 = control.state(store, engine, now=t_second + 5)
        assert st2["delivery"]["sent_last_24h"] == 2
        assert st2["delivery"]["next_quota_release_at"] == (t0 + 10) + 86400

        # Expire stale (>12h) non-report item on deliver(), while keeping stale period reports alive.
        with store.transaction():
            outbox.enqueue(store, "r5", "report-2", report_through=t_second + 10, now=t_second + 10)
        t_late = t0 + 24 * 3600 + 20  # >12h after t0+2 (exp-3), and quota released
        assert outbox.deliver(store, engine, list, now=t_late)
        assert sent[-1] == "report-2"
        assert store.db.execute("SELECT count(*) FROM outbox WHERE status='pending'").fetchone()[0] == 0
        assert any(
            e["kind"] == "delivery.expired" and e["detail"]["reason"] == "stale"
            for e in store.events_since(0)
        )


def test_care_delivery_resets_care_while_curiosity_only_attenuates(tmp_path, monkeypatch):
    t0 = 200_000.0
    with Store(tmp_path) as store:
        engine = Engine(store, Policy(quiet_start=0, quiet_end=0, max_messages=5), now=t0)
        store.set("dry_run", False)
        store.set("delivery_target", "telegram:123")
        monkeypatch.setattr(outbox.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout='{"success":true}'))

        engine.db.execute("UPDATE motives SET tonic=60,phasic=0 WHERE name='curiosity'")
        run_cur = engine.tick(t0 + 1, draw=0)
        assert run_cur.targets == ["curiosity"]
        with store.transaction():
            outbox.enqueue(store, run_cur.id, "curiosity brief", now=t0 + 2)
        engine.finish(run_cur.id, {"curiosity": "satisfied"}, t0 + 3)

        # Deliver curiosity message: care tonic is preserved intact (no cross-motive suppression),
        # only phasic gently attenuates (*0.75).
        engine.db.execute("UPDATE motives SET tonic=40,phasic=10,waiting=0 WHERE name='care'")
        assert outbox.deliver(store, engine, list, now=t0 + 3)
        care_row = store.db.execute("SELECT tonic,phasic,backoff,waiting FROM motives WHERE name='care'").fetchone()
        assert tuple(care_row) == pytest.approx((40.0, 7.5, 1.0, 0), abs=0.05)

        # Now run a care-targeted run and deliver it -> care resets cleanly to 0.
        t_care = t0 + 3 + outbox.MIN_DELIVERY_INTERVAL + 7200
        engine.db.execute("UPDATE motives SET tonic=90,phasic=10,backoff=0.5,waiting=0 WHERE name='care'")
        run_care = engine.tick(t_care, draw=0)
        assert run_care.targets == ["care"]
        with store.transaction():
            outbox.enqueue(store, run_care.id, "warm check-in", now=t_care + 1)
        engine.finish(run_care.id, {"care": "satisfied"}, t_care + 2)

        engine.db.execute("UPDATE motives SET tonic=40,phasic=10,backoff=0.5 WHERE name='care'")
        assert outbox.deliver(store, engine, list, now=t_care + 2)
        care_after = store.db.execute("SELECT tonic,phasic,backoff,waiting FROM motives WHERE name='care'").fetchone()
        assert tuple(care_after) == (0, 0, 1, 0)
