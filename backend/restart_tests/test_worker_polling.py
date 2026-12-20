"""Daemon lock contention must defer work without changing durable task state."""

from types import SimpleNamespace

import pytest

from app.core.errors import ApiError
from app.restart import (
    agent_cache_worker,
    chat_worker,
    config,
    database,
    file_worker,
    purge,
    retention,
    source_worker,
    worker_runtime,
)


@pytest.fixture(
    params=[chat_worker, agent_cache_worker, file_worker, source_worker, retention, purge]
)
def daemon(request, monkeypatch):
    module = request.param
    monkeypatch.setattr(config, "RestartSettings", lambda: SimpleNamespace(instance_id="test"))
    monkeypatch.setattr(
        database, "create_database", lambda settings: SimpleNamespace(dispose=lambda: None)
    )
    monkeypatch.setattr(database, "verify_database", lambda *args: None)
    monkeypatch.setattr(database, "sessions", lambda engine: "factory")
    # agent_cache_worker imports these at module scope; chat imports at entry.
    for name in ("RestartSettings", "create_database", "verify_database", "sessions"):
        if hasattr(module, name):
            source = config if name == "RestartSettings" else database
            monkeypatch.setattr(module, name, getattr(source, name))
    return module


def test_busy_control_defers_then_rechecks_without_exiting(daemon, monkeypatch, caplog):
    monkeypatch.setattr("sys.argv", ["worker"])
    calls, waits = [], []

    def run(*args):
        calls.append(args)
        if len(calls) == 1:
            raise ApiError(503, "CONTROL_FACTS_UNAVAILABLE", "do-not-log-private-detail")
        return False

    class StopPolling(Exception):
        pass

    def sleep(seconds):
        waits.append(seconds)
        if len(calls) == 2:
            raise StopPolling

    monkeypatch.setattr(daemon, "run_one", run)
    monkeypatch.setattr(daemon, "sleep", sleep)
    monkeypatch.setattr(worker_runtime, "sleep", sleep)
    with pytest.raises(StopPolling):
        daemon.main()
    assert len(calls) == 2
    assert waits == [5, *([30, 30] if daemon in (retention, purge) else [1, 1])]
    assert "CONTROL_FACTS_UNAVAILABLE" in caplog.text
    assert "do-not-log-private-detail" not in caplog.text


@pytest.mark.parametrize(
    "once,code", [(True, "CONTROL_FACTS_UNAVAILABLE"), (False, "RESTORE_ISOLATED")]
)
def test_once_and_other_authority_failures_remain_explicit(daemon, monkeypatch, once, code):
    monkeypatch.setattr("sys.argv", ["worker", *(["--once"] if once else [])])

    def run(*args):
        raise ApiError(503, code, "blocked")

    monkeypatch.setattr(daemon, "run_one", run)
    with pytest.raises(ApiError) as failure:
        daemon.main()
    assert failure.value.code == code
