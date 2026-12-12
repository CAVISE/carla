"""API lifecycle regression tests; no simulator installation is required."""

import asyncio
import importlib.util
import logging
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def api(monkeypatch, caplog, tmp_path):
    monkeypatch.setenv("CAVISE_ADAPTER_STATE_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("component_api", Path(__file__).resolve().parents[1] / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    caplog.set_level(logging.DEBUG, logger=module.logger.name)
    if hasattr(module, "_group_exists"):
        monkeypatch.setattr(module, "_group_exists", lambda pid: False)
    return module


@pytest.fixture
def client(api):
    with TestClient(api.app) as client:
        yield client


@pytest.fixture
def process(api, monkeypatch):
    process = Mock(pid=12345, returncode=None)

    async def wait():
        process.returncode = 0
        return 0

    process.wait = AsyncMock(side_effect=wait)
    api.process = process
    if hasattr(api, "os"):
        monkeypatch.setattr(api.os, "killpg", process.send_signal)
    return process


def test_idle(client):
    assert client.get("/v1/status").json()["state"] == "IDLE"
    assert client.post("/v1/stop").json()["state"] == "IDLE"


def test_stop_and_repeat(api, client, process, caplog):
    assert client.post("/v1/stop").json() == {"state": "STOPPED", "pid": 12345, "returncode": 0}
    assert api.process is None
    assert client.post("/v1/stop").status_code == 200
    assert process.send_signal.call_count == 1
    assert "Process stopped" in caplog.text


def test_disappeared_process(api, client, process, caplog):
    process.send_signal.side_effect = ProcessLookupError()  # noqa: DC05 - Read by unittest.mock when the mock is called.
    assert client.post("/v1/stop").status_code == 200
    assert api.process is None
    assert "already exited" in caplog.text


def test_signal_failure_can_retry(api, client, process, caplog):
    process.send_signal.side_effect = PermissionError("private detail")  # noqa: DC05 - Read by unittest.mock when the mock is called.
    response = client.post("/v1/stop")
    assert response.status_code == 500
    assert "private detail" not in response.text
    assert api.process is process and not api.stop_requested
    assert any(record.exc_info for record in caplog.records)
    process.send_signal.side_effect = None  # noqa: DC05 - Read by unittest.mock when the mock is called.
    assert client.post("/v1/stop").status_code == 200


def test_timeout_can_retry(api, client, process, monkeypatch, caplog):
    async def timeout(awaitable, timeout):
        awaitable.close()
        raise asyncio.TimeoutError()

    with monkeypatch.context() as patch:
        patch.setattr(api.asyncio, "wait_for", timeout)
        assert client.post("/v1/stop").status_code == 504
    assert api.process is process and api.stop_requested
    assert "Stop timed out" in caplog.text
    assert client.post("/v1/stop").status_code == 200
    assert process.send_signal.call_count == 2


def test_start_and_duplicate(api, client, monkeypatch, caplog):
    spawn = AsyncMock(return_value=Mock(pid=12345, returncode=None, wait=AsyncMock()))
    monkeypatch.setattr(api.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(api.os, "killpg", Mock())
    assert client.post("/v1/run?scenario=demo").status_code in (200, 202)
    assert client.get("/v1/status").json()["pid"] == 12345
    assert client.post("/v1/run?scenario=demo").status_code in (200, 409)
    spawn.assert_awaited_once_with("/workspace/CarlaUnreal.sh", "-quality-level=Low", "-RenderOffScreen", start_new_session=True)
    assert "started" in caplog.text


def test_start_failure_can_retry(api, client, monkeypatch, caplog):
    spawn = AsyncMock(side_effect=FileNotFoundError("private executable"))
    monkeypatch.setattr(api.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(api.os, "killpg", Mock())
    response = client.post("/v1/run?scenario=demo")
    assert response.status_code == 500
    assert "private executable" not in response.text
    assert api.process is None
    assert any(record.exc_info for record in caplog.records)
    spawn.side_effect = None  # noqa: DC05 - Read by unittest.mock when the mock is called.
    spawn.return_value = Mock(pid=12345, returncode=None, wait=AsyncMock())  # noqa: DC05 - Read by unittest.mock when the mock is called.
    assert client.post("/v1/run?scenario=demo").status_code in (200, 202)


def test_shutdown_stops_tracked_process(api, process):
    with TestClient(api.app):
        pass
    assert api.process is None
    process.wait.assert_awaited()
    process.send_signal.assert_called_once()


def test_stop_kills_unresponsive_group(api, process, monkeypatch):
    calls = 0

    async def wait_for(awaitable, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            awaitable.close()
            raise asyncio.TimeoutError()
        return await awaitable

    monkeypatch.setattr(api.asyncio, "wait_for", wait_for)
    result = asyncio.run(api.stop())
    assert result["state"] == "STOPPED"
    assert api.process is None
    assert [call.args for call in process.send_signal.call_args_list] == [(process.pid, api.signal.SIGINT), (process.pid, api.signal.SIGKILL)]


@pytest.mark.parametrize(("exitcode", "state"), [(0, "STOPPED"), (1, "FAILED")])
def test_observed_exit_retires_group(api, process, monkeypatch, tmp_path, exitcode, state):
    """Neither stop nor shutdown may signal a recycled group after natural exit."""
    process.returncode = exitcode
    monkeypatch.setattr(api.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    api.process = None
    with TestClient(api.app) as client:
        assert client.post("/v1/run").status_code == 200
        expected = {"state": state, "pid": process.pid, "returncode": exitcode}
        assert client.get("/v1/status").json() == expected
        restored = api.Occupancy(tmp_path)
        assert not restored.uncertain
        restored.close()

        monkeypatch.setattr(api, "_group_exists", lambda pid: True)
        assert client.post("/v1/stop").json() == expected
        assert client.get("/v1/status").json() == expected
    process.send_signal.assert_not_called()


def test_shutdown_does_not_signal_after_launcher_exit(api, process, monkeypatch):
    """When the launcher exits during stop, timeout escalation must leave surviving groups alone."""

    async def timeout(awaitable, timeout):
        process.returncode = 0
        awaitable.close()
        raise asyncio.TimeoutError()

    monkeypatch.setattr(api.asyncio, "wait_for", timeout)
    monkeypatch.setattr(api, "_group_exists", lambda pid: True)
    with TestClient(api.app) as client:
        assert client.post("/v1/stop").status_code == 504
        assert client.get("/v1/status").json()["state"] == "UNKNOWN"
    process.send_signal.assert_called_once_with(process.pid, api.signal.SIGINT)


def test_stop_after_launcher_exit(api, client, process):
    """A direct stop after a failed exit retains the failure without signalling the old group."""
    process.returncode = 1
    process.wait = AsyncMock(return_value=1)
    assert client.post("/v1/stop").json()["state"] == "FAILED"
    process.send_signal.assert_not_called()


def test_status_during_stop_retires_group_once(api, process, monkeypatch):
    """Status stays responsive and may observe completion before the stop waiter resumes."""

    async def check():
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def wait():
            entered.set()
            await finish.wait()

        process.wait = wait
        stopping = asyncio.create_task(api.stop())
        await asyncio.wait_for(entered.wait(), timeout=1)
        try:
            assert (await asyncio.wait_for(api.status(), timeout=1))["state"] == "STOPPING"
            process.returncode = -api.signal.SIGINT
            assert (await api.status())["state"] == "STOPPED"
            monkeypatch.setattr(api, "_group_exists", lambda pid: True)
        finally:
            finish.set()
        assert (await asyncio.wait_for(stopping, timeout=1))["state"] == "STOPPED"
        process.send_signal.assert_called_once_with(process.pid, api.signal.SIGINT)

    asyncio.run(check())
