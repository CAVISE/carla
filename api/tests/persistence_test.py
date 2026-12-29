"""Verify restart and cleanup behavior without launching CARLA."""

from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from api import main
from api.persistence import Occupancy


@pytest.mark.parametrize("pid", [None, 12345])
def test_unresolved_intent_blocks_start_and_stop(tmp_path, monkeypatch, pid):
    monkeypatch.setenv("CAVISE_ADAPTER_STATE_DIR", str(tmp_path))
    store = Occupancy(tmp_path)
    store.reserve()
    if pid is not None:
        store.started(pid)
    store.close()

    spawn = AsyncMock()
    signal_group = Mock()
    monkeypatch.setattr(main.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(main.os, "killpg", signal_group)
    with TestClient(main.app) as client:
        assert client.get("/v1/status").json() == {"state": "UNKNOWN", "pid": None, "returncode": None}
        assert client.post("/v1/run").status_code == 409
        assert client.post("/v1/stop").status_code == 409
    spawn.assert_not_awaited()
    signal_group.assert_not_called()

    restored = Occupancy(tmp_path)
    assert restored.uncertain
    restored.close()


def test_shutdown_does_not_signal_stale_process_with_unresolved_intent(tmp_path, monkeypatch):
    monkeypatch.setenv("CAVISE_ADAPTER_STATE_DIR", str(tmp_path))
    store = Occupancy(tmp_path)
    store.reserve()
    store.started(12345)
    store.close()

    stale_process = Mock(pid=12345)
    signal_group = Mock()
    monkeypatch.setattr(main, "process", stale_process)
    monkeypatch.setattr(main.os, "killpg", signal_group)

    with TestClient(main.app):
        pass

    signal_group.assert_not_called()


def test_clean_stop_releases_intent(tmp_path, monkeypatch):
    monkeypatch.setenv("CAVISE_ADAPTER_STATE_DIR", str(tmp_path))
    process = Mock(pid=12345, returncode=0, wait=AsyncMock(return_value=0))

    async def spawn(*args, **kwargs):
        store = Occupancy(tmp_path)
        assert store.uncertain
        store.close()
        return process

    monkeypatch.setattr(main.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(main, "last_pid", None)
    monkeypatch.setattr(main, "last_returncode", None)
    monkeypatch.setattr(main.os, "killpg", Mock(side_effect=ProcessLookupError))
    with TestClient(main.app) as client:
        assert client.post("/v1/run").status_code == 200
        assert client.post("/v1/stop").json() == {"state": "STOPPED", "pid": 12345, "returncode": 0}
    restored = Occupancy(tmp_path)
    assert not restored.uncertain
    restored.close()
