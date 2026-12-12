"""Comprehensive V3 multi-track architecture, migration, security and PaperWeaver protocol tests."""
import json
import os
import sqlite3
import stat
from types import SimpleNamespace

import pytest

from proactive_agent import control, hooks, integration, memory_sync, outbox, setup, tracks
from proactive_agent.engine import MAX_PRIORITY_WAIT, Engine, Policy
from proactive_agent.store import Store


def _provision(home, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("model:\n  default: test-model\n  provider: openai\n", encoding="utf-8")
    (home / ".env").write_text("TEST_KEY=placeholder\n", encoding="utf-8")
    with integration.user_store(None) as store:
        engine = Engine(store, control.policy(store))
        setup.apply_setup(store, engine, {"delivery": {"dry_run": False, "delivery_target": "onebot:private:12345"}})


def test_v2_to_v3_zero_loss_migration(tmp_path):
    """Migrate a realistic V2 production DB snapshot preserving IDs, #27, sqlite_sequence, runtime keys & inbox."""
    data_dir = tmp_path / "plugin-data" / "proactive-agent"
    data_dir.mkdir(parents=True)
    db_path = data_dir / "data.db"
    with sqlite3.connect(db_path) as raw:
        raw.executescript("""
            CREATE TABLE state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO state VALUES
              ('paused','false'),
              ('generation','7'),
              ('resumed_at','100'),
              ('origin','1000'),
              ('last_wake','1500'),
              ('last_chat','1600'),
              ('last_housekeeping','1400'),
              ('maintenance_cycle','3'),
              ('last_report_at','1200'),
              ('tick_at','1700'),
              ('pressure_at','1700'),
              ('policy','{"cycle_tokens":500000,"run_tokens":360000,"reserve_tokens":30000,"timezone":"Asia/Shanghai","max_messages":8}');
            CREATE TABLE items(
              id INTEGER PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL DEFAULT 'open',
              attention TEXT NOT NULL DEFAULT 'waiting', is_user_responsibility INTEGER NOT NULL,
              deadline REAL, keywords TEXT NOT NULL, tags TEXT NOT NULL, rss_sources TEXT NOT NULL,
              tonic REAL NOT NULL DEFAULT 0, phasic REAL NOT NULL DEFAULT 0, backoff REAL NOT NULL DEFAULT 1,
              created_at REAL NOT NULL, updated_at REAL NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
              stagnant_runs INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO items(id,title,goal,attention,is_user_responsibility,deadline,keywords,tags,rss_sources,tonic,phasic,backoff,created_at,updated_at,revision,stagnant_runs,note)
              VALUES (27,'Rex long-term interest','open','active',1,NULL,'["rex"]','["interest"]','[]',42.5,5.0,0.5,1100,1200,1,0,'# Rex\n');
            CREATE TABLE ideas(
              id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL UNIQUE, tags TEXT NOT NULL,
              created_at REAL NOT NULL, last_recalled REAL
            );
            INSERT INTO ideas(id,text,tags,created_at,last_recalled) VALUES (10,'old idea','["tag1"]',1100,NULL);
            UPDATE sqlite_sequence SET seq=42 WHERE name='ideas';
            CREATE TABLE events(id INTEGER PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
            INSERT INTO events VALUES (1,1500,'item_created','{"id":27}');
            CREATE TABLE motives(name TEXT PRIMARY KEY, tonic REAL NOT NULL DEFAULT 0, phasic REAL NOT NULL DEFAULT 0, backoff REAL NOT NULL DEFAULT 1, waiting INTEGER NOT NULL DEFAULT 0);
            INSERT INTO motives VALUES ('curiosity',20,5,1,0),('reflection',10,0,0.5,0),('anticipation',15,0,1,0),('care',30,0,1,0);
            CREATE TABLE feeds(name TEXT PRIMARY KEY, url TEXT NOT NULL DEFAULT '', high INTEGER NOT NULL DEFAULT 0, broad INTEGER NOT NULL DEFAULT 1, exclude_keywords TEXT NOT NULL DEFAULT '[]', enabled INTEGER NOT NULL DEFAULT 1, baseline INTEGER NOT NULL DEFAULT 0, last_poll REAL, observed REAL, pending INTEGER NOT NULL DEFAULT 0);
            INSERT INTO feeds VALUES ('hacker-news','https://news.ycombinator.com/rss',0,1,'[]',1,1,1600,1600,0);
            CREATE TABLE feed_entries(source TEXT NOT NULL REFERENCES feeds(name), entry_id TEXT NOT NULL, title TEXT NOT NULL, link TEXT NOT NULL, summary TEXT NOT NULL, seen_at REAL NOT NULL, PRIMARY KEY(source,entry_id));
            INSERT INTO feed_entries VALUES ('hacker-news','e1','HN story','https://example.com','summary',1600);
            CREATE TABLE deliveries(at REAL NOT NULL);
            INSERT INTO deliveries VALUES (1550);
            CREATE TABLE outbox(id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, target TEXT NOT NULL, digest TEXT NOT NULL UNIQUE, text TEXT NOT NULL, report_through REAL, created_at REAL NOT NULL, retry_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending');
            INSERT INTO outbox VALUES (5,'r0','onebot:private:123','d0','hello',NULL,1650,1650,0,'pending');
        """)
    (data_dir / "sync_inbox.json").write_text(
        json.dumps([{"id": "legacy-drop-1", "source": "default", "status": "pending", "created_at": 1660, "summary": "legacy note", "topics": [], "ideas": [], "memory_notes": []}]),
        encoding="utf-8",
    )

    with Store(data_dir) as store:
        assert store.db.execute("PRAGMA user_version").fetchone()[0] == 3
        assert store.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert store.db.execute("PRAGMA foreign_key_check").fetchall() == []
        # Built-in tracks exist
        track_ids = {r[0] for r in store.db.execute("SELECT id FROM tracks")}
        assert track_ids == {"general", "housekeeping"}
        # #27 preserved active on general
        item27 = store.item(27)
        assert item27["title"] == "Rex long-term interest" and item27["attention"] == "active" and item27["track_id"] == "general"
        # Runtime keys & policy preserved
        assert store.get("last_wake") == 1500
        assert store.get("last_chat") == 1600
        assert store.get("last_housekeeping") == 1400
        assert store.get("maintenance_cycle") == 3
        assert store.get("policy")["timezone"] == "Asia/Shanghai"
        assert store.get("policy")["max_messages"] == 8
        # sqlite_sequence high-water mark preserved for ideas (next id > 42)
        next_idea = store.add_idea("brand new idea")
        assert next_idea > 42
        # Legacy sync_inbox.json imported
        assert [r["id"] for r in memory_sync.inbox(store)] == ["legacy-drop-1"]
        # Legacy feeds/deliveries/outbox migrated to general
        assert store.db.execute("SELECT track_id FROM feeds WHERE name='hacker-news'").fetchone()[0] == "general"
        assert store.db.execute("SELECT track_id FROM deliveries").fetchone()[0] == "general"
        assert store.db.execute("SELECT track_id FROM outbox WHERE id=5").fetchone()[0] == "general"

    # Idempotent reopen
    with Store(data_dir) as store:
        assert store.db.execute("PRAGMA user_version").fetchone()[0] == 3
        assert store.item(27)["attention"] == "active"


def test_track_crud_worker_provisioning_and_security_p0(tmp_path, monkeypatch):
    """Only default can create/manage tracks; custom workers are isolated and subject to P0 blocks & hooks."""
    home = tmp_path / "home"
    home.mkdir()
    _provision(home, monkeypatch)

    ctx = SimpleNamespace(
        session_source=lambda: "tool",
        get_config=lambda key, default: default,
    )
    manage_fn = integration.tool_handler(ctx, "proactive_manage")
    status_fn = integration.tool_handler(ctx, "proactive_status")
    slash_fn = integration.command_handler(ctx)

    # Default creates a high-frequency silent research track
    created = json.loads(manage_fn({
        "action": "create_track",
        "id": "research",
        "display_name": "科研探索",
        "purpose": "围绕 PaperWeaver 论文笔记持续深入调研",
        "guidance": "优先保存带引用的结构化 finding",
        "motives": [],
        "policy": {
            "mode": "heartbeat",
            "refractory_seconds": 900,
            "cycle_tokens": 600000,
            "run_tokens": 60000,
            "reserve_tokens": 30000,
            "active_limit": 12,
            "idea_limit": 100,
            "delivery_mode": "silent",
            "period_report": False,
            "max_turns": 12,
            "run_seconds": 300,
        },
    }))
    assert created["id"] == "research"
    assert created["worker_profile"] == "proactive-research"
    assert created["policy"]["delivery_mode"] == "silent"
    assert created["policy"]["active_limit"] == 12

    # Worker profile provisioned cleanly with 0600 .env and disabled platforms
    worker_dir = home / "profiles" / "proactive-research"
    assert (worker_dir / "config.yaml").is_file()
    assert (worker_dir / "memories").is_dir()
    assert stat.S_IMODE(os.stat(worker_dir / ".env").st_mode) == 0o600
    worker_cfg = setup._config(worker_dir)
    assert worker_cfg["platforms"]["telegram"]["enabled"] is False
    assert "proactive-agent" in worker_cfg["plugins"]["enabled"]

    # Custom track starts with zero RSS feeds (general feeds do NOT leak)
    r_state = json.loads(status_fn({"track_id": "research"}))
    assert r_state["track_id"] == "research"
    assert r_state["sources"] == {}
    assert r_state["active_limit"] == 12

    # Built-in tracks cannot be archived
    assert "error" in json.loads(manage_fn({"action": "archive_track", "track_id": "general"}))
    assert "error" in json.loads(manage_fn({"action": "archive_track", "track_id": "housekeeping"}))

    # Non-default bot profile CANNOT create or pause tracks
    ops = home / "profiles" / "ops-bot"
    ops.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(ops))
    assert "error" in json.loads(manage_fn({"action": "create_track", "id": "rogue", "display_name": "Rogue"}))
    assert "error" in json.loads(manage_fn({"action": "pause_track", "track_id": "research"}))

    # P0: Custom worker profile proactive-research is strictly blocked from proactive_manage & slash commands
    monkeypatch.setenv("HERMES_HOME", str(worker_dir))
    assert setup.is_worker_profile(setup.profile())
    assert "error" in json.loads(manage_fn({"action": "pause"}))
    assert "error" in json.loads(manage_fn({"action": "add_idea", "text": "sneaky"}))
    assert "不可" in slash_fn("status")

    # P0: Custom worker profile is strictly enforced by hooks.py (blocks unbound LLM calls!)
    registered = {}
    hook_ctx = SimpleNamespace(
        session_source=lambda: "tool",
        get_config=lambda key, default: default,
        register_hook=lambda name, fn: registered.setdefault(name, fn),
        register_middleware=lambda name, fn: registered.setdefault(name, fn),
    )
    hooks.register(hook_ctx)
    verdict = registered["pre_llm_call"](
        user_message="PROACTIVE_RUN " + "a" * 32 + "\nhi",
        session_id="sess-unadmitted",
        platform="tool",
        is_first_turn=True,
    )
    assert verdict and verdict["action"] == "block"


def test_two_level_revocation_fair_arbitration_and_idle_heartbeat(tmp_path, monkeypatch):
    """Pausing research does not kill general; losing tracks keep triggers; 30m anti-starvation & idle heartbeat work."""
    home = tmp_path / "home"
    home.mkdir()
    _provision(home, monkeypatch)

    with integration.user_store(None) as store:
        control.create_track(
            store,
            id="research",
            display_name="科研",
            policy_config={
                "mode": "heartbeat",
                "refractory_seconds": 900,
                "cycle_tokens": 200000,
                "run_tokens": 50000,
                "reserve_tokens": 10000,
                "delivery_mode": "silent",
                "period_report": False,
            },
        )
        engine = Engine(store, control.policy(store), now=1000)
        store.set("origin", 1000)
        store.set("pressure_at", 1000)
        store.set("tick_at", 1000)
        rstore = store.for_track("research")
        rstore.set("pressure_at", 1000)
        rstore.set("tick_at", 1000)

        # Idle research track in heartbeat mode does NOT fire
        assert engine.tick_all(now=2500, draw=1.0) is None

        # Add work to research -> fires on research
        r_item = rstore.create_item("Investigate sparse attention")
        run_r = engine.tick_all(now=2600, draw=1.0)
        assert run_r is not None and run_r.track_id == "research" and run_r.worker_profile == "proactive-research"

        # Two-level revocation: pausing research immediately invalidates research run
        control.pause_track(store, "research")
        assert not engine.is_current(run_r.id, now=2605)
        engine.finish(run_r.id, None, now=2610, reason="control")
        control.resume_track(store, "research")
        rstore.set("track_resumed_at", 2615)

        # Start a general run; pausing research MUST NOT invalidate general's run!
        g_item = store.create_item("General task")
        store.db.execute("UPDATE items SET tonic=100 WHERE id=?", (g_item,))
        run_g = engine.tick_all(now=3000, draw=0.0)
        assert run_g is not None and run_g.track_id == "general"
        control.pause_track(store, "research")
        assert engine.is_current(run_g.id, now=3005)
        engine.finish(run_g.id, {str(g_item): "satisfied"}, now=3010)
        control.resume_track(store, "research")
        rstore.set("track_resumed_at", 3015)

        # Non-destructive arbitration + anti-starvation:
        # Both tracks have work; schedule a timer on research and make general win first after refractory (7200s).
        r_timer_at = 10500
        rengine = engine.for_track("research")
        rengine.schedule(r_timer_at, "follow up", r_item, now=4000)
        # Put general at ready_at = 8500 (> 30 min old at now=11000, and past 3000+7200 refractory) so general is starved!
        store.set("foreground_ready_at", 8500)
        store.set("last_wake", 3000)
        rstore.set("last_wake", 2600)
        store.db.execute("UPDATE items SET tonic=100 WHERE id=?", (g_item,))
        winner1 = engine.tick_all(now=11000, draw=0.0)
        assert winner1 is not None and winner1.track_id == "general"
        # Losing track (research) MUST keep its due timer intact!
        remaining_timers = store.db.execute(
            "SELECT count(*) FROM timers t JOIN items i ON i.id=t.item_id WHERE i.track_id='research'"
        ).fetchone()[0]
        assert remaining_timers == 1
        engine.finish(winner1.id, {str(g_item): "satisfied"}, now=11010)

        # Next tick: research wins and consumes its timer!
        winner2 = engine.tick_all(now=11100, draw=1.0)
        assert winner2 is not None and winner2.track_id == "research"
        assert any(r.startswith(f"timer:{r_item}:") for r in winner2.reasons)
        engine.finish(winner2.id, {}, now=11110)


def test_budget_isolation_silent_constraint_and_outbox_protection(tmp_path, monkeypatch):
    """Per-track budgets are isolated; silent mode hard-blocks all sends; custom track cannot evict general outbox."""
    home = tmp_path / "home"
    home.mkdir()
    _provision(home, monkeypatch)

    with integration.user_store(None) as store:
        control.create_track(
            store,
            id="research",
            display_name="科研",
            policy_config={
                "mode": "heartbeat",
                "refractory_seconds": 60,
                "cycle_tokens": 10000,
                "run_tokens": 10000,
                "reserve_tokens": 0,
                "delivery_mode": "silent",
                "period_report": False,
            },
        )
        import time as _time
        now = _time.time()
        engine = Engine(store, control.policy(store), now=now - 200)
        rstore = store.for_track("research")
        rengine = engine.for_track("research")
        r_item = rstore.create_item("Silent paper check")
        run_r = rengine.tick(now=now, force=True)
        assert run_r is not None

        # Hard silent enforcement at action, finish, queue_findings, and outbox.enqueue
        sent_called = []
        res = tracks.foreground_action(rstore, rengine, run_r.id, {"action": "send", "text": "should not send"}, lambda t: sent_called.append(t) or True)
        assert res == {"sent": False, "reason": "silent"} and not sent_called
        assert outbox.enqueue(rstore, run_r.id, "direct enqueue blocked", now=now) is None
        tracks.foreground_action(
            rstore, rengine, run_r.id,
            {"action": "append", "id": r_item, "kind": "finding", "text": "Key lemma verified", "citations": ["https://arxiv.org/abs/2601.00001"]},
            lambda t: True,
        )
        tracks.foreground_action(rstore, rengine, run_r.id, {"action": "finish", "labels": {str(r_item): "satisfied"}, "report": "Should stay silent"}, lambda t: True)
        tracks.queue_findings(rstore, run_r, interrupted=False)
        assert store.db.execute("SELECT count(*) FROM outbox WHERE track_id='research'").fetchone()[0] == 0

        # Exhaust research budget completely; general budget remains unaffected!
        rengine.reserve(run_r.id, 10000, now=now)
        rengine.settle(run_r.id, 10000, 10000, now=now)
        rengine.finish(run_r.id, {str(r_item): "satisfied"}, now=now)
        assert rengine._allowance("foreground", now) == 0
        assert engine._allowance("foreground", now) == 360000

        # General outbox is protected from custom live track queue overflow AND switching to silent suppresses custom queue
        control.create_track(
            store,
            id="alerts",
            display_name="提醒",
            policy_config={"delivery_mode": "live", "max_messages": 5, "period_report": False},
        )
        g_msg = outbox.enqueue(store, "r-gen", "General message 1", now=2000)
        assert g_msg is not None
        astore = store.for_track("alerts")
        for i in range(4):
            outbox.enqueue(astore, f"r-alert-{i}", f"Alert message {i}", now=2010 + i)
        # General message MUST still exist in outbox!
        assert store.db.execute("SELECT count(*) FROM outbox WHERE id=? AND track_id='general'", (g_msg,)).fetchone()[0] == 1
        assert store.db.execute("SELECT count(*) FROM outbox WHERE track_id='alerts'").fetchone()[0] == outbox.MAX_PENDING_NON_REPORT
        # Switching alerts to silent suppresses alerts pending messages without touching general!
        control.update_track(store, "alerts", policy_config={"delivery_mode": "silent"})
        assert store.db.execute("SELECT count(*) FROM outbox WHERE track_id='alerts'").fetchone()[0] == 0
        assert store.db.execute("SELECT count(*) FROM outbox WHERE id=? AND track_id='general'", (g_msg,)).fetchone()[0] == 1


def test_paperweaver_sync_origin_findings_and_multi_consumer_export(tmp_path, monkeypatch):
    """End-to-end PaperWeaver contract: idempotent push_sync, anti-loop, origin provenance, findings, named export cursors."""
    home = tmp_path / "home"
    home.mkdir()
    _provision(home, monkeypatch)

    with integration.user_store(None) as store:
        control.create_track(
            store,
            id="research",
            display_name="科研探索",
            policy_config={"mode": "heartbeat", "delivery_mode": "silent", "period_report": False},
        )
        engine = Engine(store, control.policy(store), now=1000)
        gen_last_chat_before = store.get("last_chat")
        care_before = store.db.execute("SELECT phasic FROM motives WHERE track_id='general' AND name='care'").fetchone()[0]

        origin = {"source": "paperweaver", "paper_id": "arxiv:2601.12345", "annotation_id": "ann-9", "vault_path": "Papers/attention.md"}
        first = memory_sync.push_sync(
            store, engine,
            summary="Reading paper on sparse state space models",
            ideas=["Compare SSM vs linear attention on 128k context"],
            source="paperweaver",
            source_kind="obsidian_note",
            track_id="research",
            event_id="pw-evt-1",
            origin=origin,
            last_user_active_at=5000,
        )
        assert first["track_id"] == "research" and not first.get("duplicate")
        # Must NOT touch general's last_chat or care motive!
        assert store.get("last_chat") == gen_last_chat_before
        assert store.db.execute("SELECT phasic FROM motives WHERE track_id='general' AND name='care'").fetchone()[0] == care_before

        # Idempotent replay returns duplicate=True without inserting a second row
        replay = memory_sync.push_sync(
            store, engine,
            summary="Reading paper on sparse state space models",
            ideas=["Compare SSM vs linear attention on 128k context"],
            source="paperweaver",
            source_kind="obsidian_note",
            track_id="research",
            event_id="pw-evt-1",
            origin=origin,
            last_user_active_at=5000,
        )
        assert replay["duplicate"] is True and replay["id"] == first["id"]
        assert len(memory_sync.inbox(store.for_track("research"))) == 1

        # Conflicting payload with same event_id rejected
        with pytest.raises(ValueError, match="idempotency conflict"):
            memory_sync.push_sync(
                store, engine,
                summary="Different content reusing same event_id",
                source="paperweaver",
                track_id="research",
                event_id="pw-evt-1",
            )

        # Anti-loop guard blocks proactive outputs from being re-ingested
        with pytest.raises(ValueError, match="sync loop"):
            memory_sync.push_sync(
                store, engine,
                summary="Relayed proactive output",
                source="paperweaver",
                track_id="research",
                origin={"producer": "proactive-agent"},
            )

        # Origin provenance flows idea -> promote -> item -> finding -> export_since
        rstore = store.for_track("research")
        idea_id = rstore.add_idea("Verify SSM memory bound", tags=["ssm"], origin=origin)
        item_id = rstore.promote_idea(idea_id)
        assert rstore.item(item_id)["origin"] == origin
        rstore.append_note(
            item_id,
            "- [finding] Proven O(N) memory with chunked scan",
            kind="finding",
            citations=["https://arxiv.org/abs/2601.12345"],
        )
        findings = rstore.findings()
        assert len(findings) == 1
        assert findings[0]["origin"] == origin
        assert findings[0]["citations"] == ["https://arxiv.org/abs/2601.12345"]
        assert findings[0]["producer"] == "proactive-agent" and findings[0]["author_type"] == "ai"

        # Independent multi-consumer cursors
        exp_pw = memory_sync.export_since(store, track_id="research", consumer="paperweaver")
        assert exp_pw["track_id"] == "research" and len(exp_pw["findings"]) == 1 and exp_pw["next_cursor"] > 0
        # Before ack, re-fetching returns the same changes!
        exp_pw_retry = memory_sync.export_since(store, track_id="research", consumer="paperweaver")
        assert len(exp_pw_retry["changes"]) == len(exp_pw["changes"])
        # Ack paperweaver cursor -> subsequent fetch has 0 changes
        memory_sync.ack_export(store, consumer="paperweaver", track_id="research", cursor=exp_pw["next_cursor"])
        exp_pw_after = memory_sync.export_since(store, track_id="research", consumer="paperweaver")
        assert exp_pw_after["changes"] == []
        # Second consumer 'obsidian-backup' still sees all changes independently!
        exp_other = memory_sync.export_since(store, track_id="research", consumer="obsidian-backup")
        assert len(exp_other["changes"]) == len(exp_pw["changes"])


def test_multitrack_rest_api_and_archive_recovery(tmp_path, monkeypatch):
    """Verify REST /tracks CRUD, ?track= scoping, archive/unarchive preserving history, and /export/ack."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from proactive_agent.dashboard import plugin_api

    home = tmp_path / "home"
    home.mkdir()
    _provision(home, monkeypatch)

    app = FastAPI()
    app.include_router(plugin_api.router, prefix="/api")
    client = TestClient(app)

    # Create track via REST
    resp = client.post("/api/tracks", json={
        "id": "research",
        "display_name": "科研轨",
        "purpose": "论文调研",
        "policy": {"mode": "heartbeat", "delivery_mode": "disabled", "active_limit": 10},
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["worker_profile"] == "proactive-research"

    # Track-scoped items, ideas, sources do not leak into general
    assert client.post("/api/ideas?track=research", json={"text": "Research idea 1", "origin": {"paper_id": "p1"}}).status_code == 200
    assert client.post("/api/items?track=research", json={"title": "Paper item 1", "origin": {"paper_id": "p1"}}).status_code == 200
    assert client.post("/api/sources?track=research", json={"name": "arxiv-cs", "url": "https://rss.arxiv.org/rss/cs.AI"}).status_code == 200

    r_state = client.get("/api/state?track=research").json()
    g_state = client.get("/api/state").json()
    assert r_state["track_id"] == "research"
    assert len(r_state["ideas"]) == 1 and r_state["ideas"][0]["origin"] == {"paper_id": "p1"}
    assert "arxiv-cs" in r_state["sources"] and "hacker-news" not in r_state["sources"]
    assert len(g_state["ideas"]) == 0 and "arxiv-cs" not in g_state["sources"]
    assert len(g_state["tracks"]) == 3  # general, housekeeping, research

    # Pause, resume, archive, unarchive preserve data
    assert client.post("/api/tracks/research/pause").json()["paused"] is True
    assert client.post("/api/tracks/research/resume").json()["paused"] is False
    archived = client.post("/api/tracks/research/archive").json()
    assert archived["deleted_at"] is not None and archived["enabled"] is False
    restored = client.post("/api/tracks/research/unarchive").json()
    assert restored["deleted_at"] is None and restored["enabled"] is True
    assert len(client.get("/api/state?track=research").json()["items" if False else "active"]) == 1

    # Export + ack via REST
    exp = client.get("/api/export?track=research&consumer=pw").json()
    assert exp["next_cursor"] > 0
    ack = client.post("/api/export/ack", json={"consumer": "pw", "track_id": "research", "cursor": exp["next_cursor"]})
    assert ack.status_code == 200 and ack.json()["acked"] is True
    assert client.get("/api/export?track=research&consumer=pw").json()["changes"] == []
