"""The scheduler's oneshot exit describes the terminal outcome of the native session."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from proactive_agent.engine import Engine
from proactive_agent.store import Store


@pytest.mark.parametrize(("reason", "pending", "child_exit", "expected_exit"), [
    ("budget", 0, 0, 0),
    ("budget", 400, 0, 1),
    ("budget", 0, 7, 1),
    ("unsupported", 0, 0, 1),
    ("control", 0, 0, 1),
    (None, 0, 0, 1),
])
def test_oneshot_foreground_exit(tmp_path, monkeypatch, capsys, reason, pending, child_exit, expected_exit):
    root = Path(__file__).resolve().parents[2] / "hermes-agent"
    if root.is_dir():
        monkeypatch.syspath_prepend(str(root))
    pytest.importorskip("hermes_cli.chat_launch")
    from proactive_agent import runner

    def supervised_session(ctx, store, engine, run, stopping):
        if pending:
            engine.reserve(run.id, pending)
        if reason:
            store.log("request.stopped", {"run": run.id, "reason": reason})
        return child_exit

    monkeypatch.setattr(runner, "supervise", supervised_session)
    monkeypatch.setattr(runner.rss, "poll", lambda engine: None)
    ctx = SimpleNamespace(profile_name="proactive", get_config=lambda key, default: default)
    with Store(tmp_path) as store:
        engine = Engine(store)
        store.set("worker_profile", ctx.profile_name)
        store.db.execute("UPDATE motives SET tonic=100,phasic=10 WHERE name='care'")
        if expected_exit:
            with pytest.raises(SystemExit) as exit_status:
                runner.run_loop(ctx, store, once=True)
            assert exit_status.value.code == expected_exit
        else:
            runner.run_loop(ctx, store, once=True)
        result = json.loads(capsys.readouterr().out)
        assert result["exit"] == (child_exit or expected_exit)
        if expected_exit and not child_exit:
            assert result["child_exit"] == 0
        assert result.get("reason") == (None if expected_exit else "budget")
        assert engine.snapshot()["running"] is None
