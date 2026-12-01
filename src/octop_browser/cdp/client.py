"""Pure asyncio Chrome DevTools Protocol WebSocket client."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

import websockets
from websockets.asyncio.client import ClientConnection

from octop_browser.settings import settings as _settings

if TYPE_CHECKING:
    from octop_browser.cdp.dialog import DialogGuard

logger = logging.getLogger(__name__)


class CDPSessionError(Exception):
    """Raised when a CDP command fails or the session is invalid."""


class ActivityTracker(Protocol):
    # pylint: disable=multiple-statements  # ruff format collapses stub bodies
    def activity_started(self) -> None: ...

    def activity_finished(self) -> None: ...


class CDPClient:
    """
    Manages a single CDP WebSocket connection to one browser page.

    Usage::

        client = CDPClient()
        await client.connect("ws://localhost:9222/devtools/page/ABC")
        result = await client.send("Page.navigate", {"url": "https://example.com"})
        await client.close()
    """

    def __init__(
        self,
        timeout: float | None = None,
        *,
        activity_tracker: ActivityTracker | None = None,
    ) -> None:
        self._timeout = timeout if timeout is not None else _settings.cdp_timeout
        self._activity_tracker = activity_tracker
        self._ws: ClientConnection | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._listeners: dict[str, list[Callable[..., Any]]] = {}
        self._recv_task: asyncio.Task[None] | None = None
        self._id = 0
        self._dialog_guard: DialogGuard | None = None
        self._crashed: bool = False

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and not self._crashed

    def attach_dialog_guard(self, guard: DialogGuard | None) -> None:
        """Attach a DialogGuard so blocked CDP commands fail fast on JS dialogs."""
        self._dialog_guard = guard

    async def connect(self, ws_url: str) -> None:
        """Connect to a CDP WebSocket endpoint."""
        ws = await websockets.connect(
            ws_url,
            max_size=_settings.cdp_max_message_size,
        )
        self._ws = ws
        self._crashed = False
        self._recv_task = asyncio.create_task(self._recv_loop())
        logger.debug("CDP connected to %s", ws_url)

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        track_activity: bool = True,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send a CDP command and await its response."""
        if self._ws is None:
            raise CDPSessionError("Not connected")
        if self._crashed:
            raise CDPSessionError("Connection lost: renderer target crashed")
        effective_timeout = self._timeout if timeout is None else timeout
        tracker = self._activity_tracker if track_activity else None
        if tracker is not None:
            tracker.activity_started()
        try:
            self._id += 1
            msg_id = self._id
            payload = json.dumps(
                {"id": msg_id, "method": method, "params": params or {}}
            )
            loop = asyncio.get_event_loop()
            future: asyncio.Future[dict[str, Any]] = loop.create_future()
            self._pending[msg_id] = future
            try:
                await self._ws.send(payload)
                result = await self._await_with_dialog_race(
                    method, future, effective_timeout
                )
            except asyncio.TimeoutError as exc:
                raise CDPSessionError(
                    f"Timeout waiting for response to {method}"
                ) from exc
            except CDPSessionError:
                raise
            except Exception as exc:
                raise CDPSessionError(f"CDP send failed for {method}: {exc}") from exc
            finally:
                self._pending.pop(msg_id, None)
                if not future.done():
                    future.cancel()
        finally:
            if tracker is not None:
                tracker.activity_finished()
        if "error" in result:
            raise CDPSessionError(f"CDP error for {method}: {result['error']}")
        inner: dict[str, Any] = result.get("result", {})
        return inner

    async def _await_with_dialog_race(
        self,
        method: str,
        future: asyncio.Future[dict[str, Any]],
        timeout: float,
    ) -> dict[str, Any]:
        """Race a CDP response against an unhandled JS dialog opening (fail-fast)."""
        guard = self._dialog_guard
        if (
            guard is None
            or guard.auto_handle
            or method == "Page.handleJavaScriptDialog"
        ):
            return await asyncio.wait_for(future, timeout=timeout)

        # If a dialog is already open and unhandled, fail fast within 2s.
        dlg = guard.pending
        if dlg is not None:
            try:
                return await asyncio.wait_for(future, timeout=min(timeout, 2.0))
            except asyncio.TimeoutError as exc:
                raise CDPSessionError(
                    f"Blocked by JS {dlg.dialog_type} dialog: {dlg.message!r}"
                ) from exc

        dialog_wait = asyncio.create_task(guard.opened_event.wait())
        try:
            dialog_wait_typed: asyncio.Future[Any] = dialog_wait
            done, _ = await asyncio.wait(
                {future, dialog_wait_typed},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if future in done:
                return future.result()
            if dialog_wait in done:
                # Give the command a brief 2s grace window in case it completes anyway.
                try:
                    return await asyncio.wait_for(future, timeout=min(timeout, 2.0))
                except asyncio.TimeoutError as exc:
                    dlg = guard.pending
                    msg = dlg.message if dlg else ""
                    dtype = dlg.dialog_type if dlg else "dialog"
                    raise CDPSessionError(
                        f"Blocked by JS {dtype} dialog: {msg!r}"
                    ) from exc
            raise asyncio.TimeoutError()
        finally:
            if not dialog_wait.done():
                dialog_wait.cancel()

    async def send_passive(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send a health/status probe without extending the idle deadline."""
        return await self.send(method, params, track_activity=False, timeout=timeout)

    async def health_check(self, *, timeout: float = 3.0) -> bool:
        """Fast non-invasive liveness probe for anti-hang watchdogs."""
        if not self.is_connected:
            return False
        try:
            await self.send_passive("Browser.getVersion", timeout=timeout)
            return True
        except Exception:  # noqa: BLE001  # pylint: disable=broad-except
            try:
                await self.send_passive(
                    "Runtime.evaluate",
                    {"expression": "1", "returnByValue": True},
                    timeout=timeout,
                )
                return True
            except Exception:  # noqa: BLE001  # pylint: disable=broad-except
                return False

    async def enable_domain(self, domain: str) -> None:
        """Enable a CDP domain (e.g. 'DOM', 'Page', 'Input')."""
        await self.send(f"{domain}.enable")

    def on(self, event: str, callback: Callable[..., Any]) -> None:
        """Register a listener for a CDP event."""
        self._listeners.setdefault(event, []).append(callback)

    def off(self, event: str, callback: Callable[..., Any]) -> None:
        """Unregister a listener."""
        listeners = self._listeners.get(event, [])
        if callback in listeners:
            listeners.remove(callback)

    async def close(self) -> None:
        """Close the WebSocket connection."""
        ws = self._ws
        if ws:
            self._ws = None
            await ws.close()
        if self._recv_task:
            self._recv_task.cancel()
            try:
                await self._recv_task
            except asyncio.CancelledError:
                pass
        logger.debug("CDP connection closed")

    async def _recv_loop(self) -> None:
        """Background task: read messages and dispatch to pending futures or
        listeners."""
        assert self._ws is not None
        try:
            async for raw in self._ws:
                msg: dict[str, Any] = json.loads(raw)
                if "id" in msg:
                    future = self._pending.pop(msg["id"], None)
                    if future and not future.done():
                        future.set_result(msg)
                elif "method" in msg:
                    method: str = msg["method"]
                    params: dict[str, Any] = msg.get("params", {})
                    if method == "Inspector.targetCrashed":
                        self._crashed = True
                        for future in self._pending.values():
                            if not future.done():
                                future.set_exception(
                                    CDPSessionError(
                                        "Connection lost: renderer target crashed"
                                    )
                                )
                        self._pending.clear()
                    callback_params = dict(params)
                    callback_params["__client"] = self
                    for cb in list(self._listeners.get(method, [])):
                        result = cb(callback_params)
                        if asyncio.iscoroutine(result):
                            asyncio.create_task(result)
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            logger.debug("CDP recv loop ended: %s", exc)
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(CDPSessionError(f"Connection lost: {exc}"))
            self._pending.clear()
