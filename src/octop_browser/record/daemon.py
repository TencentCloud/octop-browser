"""Local daemon for long-lived browser recording sessions."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from octop_browser.record.models import PrivacySettings
from octop_browser.record.recorder import RecordController, RecordSession
from octop_browser.record.settings import settings

_LOOPBACK = "127.0.0.1"
_START_ATTEMPTS = 30
_START_INTERVAL_S = 0.1


class RecordDaemon:
    def __init__(self) -> None:
        self.controller = RecordController()
        self.active: RecordSession | None = None
        self.active_name: str | None = None
        self.server: asyncio.AbstractServer | None = None

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw = await reader.readline()
            request = json.loads(raw.decode("utf-8")) if raw else {}
            response = await self.dispatch(request)
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            response = {"ok": False, "error": str(exc)}
        writer.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        command = request.get("command")
        if command == "ping":
            return {"ok": True, "active": self._active_info()}
        if command == "start":
            if self.active is not None:
                return {
                    "ok": False,
                    "error": "A recording is already active",
                    "active": self._active_info(),
                }
            privacy = PrivacySettings(
                input_policy=request.get("privacy", "mask-sensitive"),
                url_query_policy="mask-sensitive",
                screenshot_policy=request.get("screenshots", "off"),
            )
            session, data = await self.controller.start_in_process(
                profile=request.get("profile", "default"),
                privacy=privacy,
                name=request.get("name"),
            )
            self.active = session
            self.active_name = request.get("name")
            data["daemon"] = True
            return data
        if command == "stop":
            if self.active is None:
                return {"ok": False, "error": "No active recording"}
            rec_id = request.get("recording_id")
            if rec_id and rec_id != self.active.manifest.recording_id:
                return {
                    "ok": False,
                    "error": f"Active recording is {self.active.manifest.recording_id}, not {rec_id}",
                }
            data = await self.active.stop(
                generate_steps=bool(request.get("generate_steps", True)),
                skill_name=request.get("name") or self.active_name,
            )
            await self.active.close()
            self.active = None
            self.active_name = None
            data["ok"] = True
            return data
        if command == "status":
            return {"ok": True, "active": self._active_info()}
        if command == "shutdown":
            if self.active is not None:
                await self.active.stop(generate_steps=True, skill_name=self.active_name)
                await self.active.close()
                self.active = None
            asyncio.get_running_loop().call_soon(self._close_server)
            return {"ok": True, "shutdown": True}
        return {"ok": False, "error": f"Unknown command: {command}"}

    def _active_info(self) -> dict[str, Any] | None:
        if self.active is None:
            return None
        return {
            "recordingId": self.active.manifest.recording_id,
            "profile": self.active.manifest.profile,
            "startUrl": self.active.manifest.target.start_url,
            "events": self.active.manifest.stats.events,
        }

    def _close_server(self) -> None:
        if self.server is not None:
            self.server.close()

    async def run(self) -> None:
        settings.base_dir.mkdir(parents=True, exist_ok=True)
        if uses_unix_socket():
            await self._serve_unix()
        else:
            await self._serve_tcp()

    async def _serve_unix(self) -> None:
        sock = socket_path()
        try:
            sock.unlink()
        except FileNotFoundError:
            pass
        # ``getattr`` keeps this module importable/type-checkable on Windows,
        # where typeshed omits the Unix-only asyncio APIs entirely.
        starter = getattr(asyncio, "start_unix_server", None)
        if starter is None:
            raise NotImplementedError("asyncio has no Unix socket support")
        self.server = await starter(self.handle, path=str(sock))
        pid_path().write_text(str(os.getpid()), encoding="utf-8")
        try:
            async with self.server:
                await self.server.serve_forever()
        except asyncio.CancelledError:
            pass
        finally:
            _remove_files(sock, pid_path())

    async def _serve_tcp(self) -> None:
        """Loopback TCP transport for Windows, which has no asyncio Unix socket.

        The port is chosen by the OS and published in ``daemon.port`` so the
        long-lived daemon and short-lived clients agree on one endpoint.
        """
        port_file = port_path()
        try:
            port_file.unlink()
        except FileNotFoundError:
            pass
        server = await asyncio.start_server(self.handle, host=_LOOPBACK, port=0)
        self.server = server
        sockets = server.sockets or ()
        port = int(sockets[0].getsockname()[1])
        port_file.write_text(str(port), encoding="utf-8")
        pid_path().write_text(str(os.getpid()), encoding="utf-8")
        try:
            async with server:
                await server.serve_forever()
        except asyncio.CancelledError:
            pass
        finally:
            _remove_files(port_file, pid_path())


def _remove_files(*paths: Path) -> None:
    for path in paths:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def uses_unix_socket() -> bool:
    """Whether the daemon talks over a Unix domain socket.

    ``asyncio`` only ships ``start_unix_server`` / ``open_unix_connection`` on
    POSIX; Windows uses loopback TCP instead.
    """
    return not sys.platform.startswith("win")


def socket_path() -> Path:
    return settings.base_dir / "daemon.sock"


def port_path() -> Path:
    return settings.base_dir / "daemon.port"


def _read_port() -> int | None:
    try:
        return int(port_path().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _endpoint() -> dict[str, Any]:
    """Describe the live daemon endpoint for status payloads and CLI output."""
    if uses_unix_socket():
        return {"socket": str(socket_path())}
    port = _read_port()
    if port is None:
        return {"host": _LOOPBACK}
    return {"host": _LOOPBACK, "port": port}


def pid_path() -> Path:
    return settings.base_dir / "daemon.pid"


async def _open_connection(
    timeout: float,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if uses_unix_socket():
        opener = getattr(asyncio, "open_unix_connection", None)
        if opener is None:
            raise NotImplementedError("asyncio has no Unix socket support")
        streams: tuple[
            asyncio.StreamReader, asyncio.StreamWriter
        ] = await asyncio.wait_for(opener(str(socket_path())), timeout=timeout)
        return streams
    port = _read_port()
    if port is None:
        raise FileNotFoundError(str(port_path()))
    return await asyncio.wait_for(
        asyncio.open_connection(_LOOPBACK, port), timeout=timeout
    )


async def send_request(request: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
    """Send one JSON request to the record daemon and return its reply.

    When the daemon is not reachable this returns the standard
    ``{"ok": False, "error": ...}`` envelope instead of leaking a raw
    ``[Errno 2] No such file or directory`` from the socket, so CLI and MCP
    callers can surface an actionable message. ``AttributeError`` /
    ``NotImplementedError`` cover platforms whose ``asyncio`` lacks Unix
    socket support.
    """
    try:
        reader, writer = await _open_connection(timeout)
    except (
        OSError,
        asyncio.TimeoutError,
        AttributeError,
        NotImplementedError,
    ):
        return {
            "ok": False,
            "error": (
                "Record daemon is not running. Start it with "
                "`octop-browser record daemon-start`."
            ),
        }
    writer.write((json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"))
    await writer.drain()
    raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
    writer.close()
    await writer.wait_closed()
    return dict(json.loads(raw.decode("utf-8")))


async def is_running() -> bool:
    try:
        response = await send_request({"command": "ping"}, timeout=1.0)
        return bool(response.get("ok"))
    except Exception:  # pylint: disable=broad-except
        return False


def start_daemon_process() -> dict[str, Any]:
    settings.base_dir.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "octop_browser.record.daemon"]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if hasattr(os, "setsid"):
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)  # noqa: S603
    return {"ok": True, "pid": proc.pid, **_endpoint()}


async def ensure_daemon() -> dict[str, Any]:
    if await is_running():
        return {"ok": True, "alreadyRunning": True, **_endpoint()}
    started = start_daemon_process()
    for _ in range(_START_ATTEMPTS):
        await asyncio.sleep(_START_INTERVAL_S)
        if await is_running():
            return {"ok": True, "pid": started.get("pid"), **_endpoint()}
    # ``started`` carries ``ok: True`` from a successful spawn; the failure
    # flags must come after it so callers never treat "process spawned,
    # daemon dead" as ok.
    return {**started, "ok": False, "error": "Daemon did not start"}


async def main() -> None:
    await RecordDaemon().run()


if __name__ == "__main__":
    asyncio.run(main())
