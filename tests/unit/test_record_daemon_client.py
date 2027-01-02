"""Tests for the record daemon client helpers."""

from __future__ import annotations

import asyncio
import contextlib
import sys

import pytest

from octop_browser.record import daemon

posix_only = pytest.mark.skipif(
    sys.platform.startswith("win"), reason="Unix domain sockets are POSIX-only"
)


@pytest.fixture(autouse=True)
def isolated_base_dir(monkeypatch, tmp_path):
    """Keep every test away from the real ``~/.octop-browser`` daemon state."""
    monkeypatch.setattr(daemon.settings, "base_dir", tmp_path)


@posix_only
async def test_send_request_reports_missing_daemon(monkeypatch):
    """A missing socket must yield an actionable message, not a raw errno."""
    monkeypatch.setattr(daemon, "uses_unix_socket", lambda: True)

    result = await daemon.send_request({"command": "status"})

    assert result["ok"] is False
    assert "daemon-start" in result["error"]
    assert "Errno" not in result["error"]


async def test_send_request_reports_missing_tcp_daemon(monkeypatch):
    """Windows/loopback daemons answer the same envelope when absent."""
    monkeypatch.setattr(daemon, "uses_unix_socket", lambda: False)
    assert daemon.port_path().is_file() is False

    result = await daemon.send_request({"command": "status"})

    assert result["ok"] is False
    assert "daemon-start" in result["error"]
    assert "Errno" not in result["error"]


@posix_only
async def test_is_running_false_when_socket_absent(monkeypatch):
    """``is_running`` still resolves to False now that send_request returns a dict."""
    monkeypatch.setattr(daemon, "uses_unix_socket", lambda: True)

    assert await daemon.is_running() is False


async def test_daemon_round_trip_over_tcp(monkeypatch):
    """The loopback transport used on Windows answers requests end to end."""
    monkeypatch.setattr(daemon, "uses_unix_socket", lambda: False)
    task = asyncio.create_task(daemon.RecordDaemon().run())
    try:
        for _ in range(100):
            if await daemon.is_running():
                break
            await asyncio.sleep(0.02)
        assert await daemon.is_running() is True
        assert daemon.port_path().is_file()

        result = await daemon.send_request({"command": "status"})

        assert result["ok"] is True
        assert result["active"] is None

        await daemon.send_request({"command": "shutdown"})
        await asyncio.wait_for(task, timeout=5)
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def test_ensure_daemon_failure_is_not_ok(monkeypatch):
    """A spawned process that never answers must not look like success."""
    monkeypatch.setattr(daemon, "_START_ATTEMPTS", 1)
    monkeypatch.setattr(daemon, "_START_INTERVAL_S", 0)

    async def never_running() -> bool:
        return False

    monkeypatch.setattr(daemon, "is_running", never_running)
    monkeypatch.setattr(
        daemon, "start_daemon_process", lambda: {"ok": True, "pid": 1234}
    )

    result = await daemon.ensure_daemon()

    assert result["ok"] is False
    assert result["error"] == "Daemon did not start"
