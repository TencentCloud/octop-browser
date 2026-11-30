"""Collect passive console and network diagnostics from CDP."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from octop_browser.cdp.client import CDPClient

logger = logging.getLogger(__name__)

_MAX_BODY_CHARS = 4096
_TRACE_HEADERS = ("x-request-id", "x-trace-id", "traceparent", "x-correlation-id")
_SLOW_REQUEST_MS = 3000


@dataclass(frozen=True)
class ConsoleEntry:
    """One captured browser console message or uncaught JS exception."""

    level: str
    text: str
    url: str = ""
    line: int = 0
    timestamp: float = 0.0
    source: str = "console"


@dataclass
class NetworkEntry:
    """One captured HTTP request/response summary with trace ID & error details."""

    request_id: str
    method: str
    url: str
    resource_type: str = ""
    status: int = 0
    status_text: str = ""
    ok: bool = True
    failed: bool = False
    error_text: str = ""
    trace_id: str = ""
    started_at: float = 0.0
    duration_ms: int = 0
    response_body_excerpt: str = ""


@dataclass(frozen=True)
class DebugSnapshot:
    """Structured diagnostic summary for IT assertions and failure triage."""

    console_errors: list[dict[str, Any]] = field(default_factory=list)
    console_warnings: list[dict[str, Any]] = field(default_factory=list)
    failed_requests: list[dict[str, Any]] = field(default_factory=list)
    slow_requests: list[dict[str, Any]] = field(default_factory=list)
    total_requests: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class DebugCollector:
    """Ring-buffered passive CDP collector for Console, Exceptions, and Network."""

    def __init__(
        self,
        *,
        max_console: int = 200,
        max_network: int = 200,
        capture_error_bodies: bool = False,
    ) -> None:
        self._capture_error_bodies = capture_error_bodies
        self._console_error_count = 0
        self._http_5xx_count = 0
        self._console: deque[ConsoleEntry] = deque(maxlen=max_console)
        self._network: deque[NetworkEntry] = deque(maxlen=max_network)
        self._by_req_id: dict[str, NetworkEntry] = {}
        self._client: CDPClient | None = None
        self._attached = False

    def attach(self, client: CDPClient) -> None:
        if self._attached and self._client is client:
            return
        self.detach()
        self._client = client
        client.on("Runtime.consoleAPICalled", self._on_console)
        client.on("Runtime.exceptionThrown", self._on_exception)
        client.on("Log.entryAdded", self._on_log_entry)
        client.on("Network.requestWillBeSent", self._on_request)
        client.on("Network.responseReceived", self._on_response)
        client.on("Network.loadingFinished", self._on_loading_finished)
        client.on("Network.loadingFailed", self._on_loading_failed)
        self._attached = True

    def detach(self) -> None:
        if self._attached and self._client is not None:
            self._client.off("Runtime.consoleAPICalled", self._on_console)
            self._client.off("Runtime.exceptionThrown", self._on_exception)
            self._client.off("Log.entryAdded", self._on_log_entry)
            self._client.off("Network.requestWillBeSent", self._on_request)
            self._client.off("Network.responseReceived", self._on_response)
            self._client.off("Network.loadingFinished", self._on_loading_finished)
            self._client.off("Network.loadingFailed", self._on_loading_failed)
        self._attached = False
        self._client = None

    def clear(self) -> None:
        self._console.clear()
        self._network.clear()
        self._by_req_id.clear()

    def gate_counts(self) -> tuple[int, int]:
        """Return cumulative Console and HTTP 5xx counts, independent of logs."""
        return self._console_error_count, self._http_5xx_count

    def _record_console(self, entry: ConsoleEntry) -> None:
        self._console.append(entry)
        if entry.level == "error":
            self._console_error_count += 1

    def _on_console(self, params: dict[str, Any]) -> None:
        level = str(params.get("type", "log")).lower()
        if level not in ("error", "warning", "assert"):
            return
        args = params.get("args") or []
        parts: list[str] = []
        for arg in args:
            if isinstance(arg, dict):
                val = arg.get("value")
                if val is not None:
                    parts.append(str(val))
                elif arg.get("description"):
                    parts.append(str(arg["description"]))
        text = " ".join(parts).strip()[:500]
        stack = params.get("stackTrace") or {}
        frames = stack.get("callFrames") or []
        url = str(frames[0].get("url", "")) if frames else ""
        line = int(frames[0].get("lineNumber", 0)) if frames else 0
        self._record_console(
            ConsoleEntry(
                level="error" if level in ("error", "assert") else "warning",
                text=text or f"console.{level}",
                url=url,
                line=line,
                timestamp=time.time(),
                source="console",
            )
        )

    def _on_exception(self, params: dict[str, Any]) -> None:
        details = params.get("exceptionDetails") or {}
        text = str(details.get("text", "Uncaught exception"))
        exc_obj = details.get("exception") or {}
        desc = str(exc_obj.get("description") or "")
        if desc and desc not in text:
            text = f"{text}: {desc}"
        self._record_console(
            ConsoleEntry(
                level="error",
                text=text[:600],
                url=str(details.get("url", "")),
                line=int(details.get("lineNumber", 0)),
                timestamp=time.time(),
                source="exception",
            )
        )

    def _on_log_entry(self, params: dict[str, Any]) -> None:
        entry = params.get("entry") or {}
        level = str(entry.get("level", "")).lower()
        if level not in ("error", "warning"):
            return
        self._record_console(
            ConsoleEntry(
                level=level,
                text=str(entry.get("text", ""))[:500],
                url=str(entry.get("url", "")),
                line=int(entry.get("lineNumber", 0)),
                timestamp=time.time(),
                source=str(entry.get("source", "log")),
            )
        )

    def _on_request(self, params: dict[str, Any]) -> None:
        req_id = str(params.get("requestId", ""))
        req = params.get("request") or {}
        if not req_id:
            return
        entry = NetworkEntry(
            request_id=req_id,
            method=str(req.get("method", "GET")),
            url=str(req.get("url", ""))[:500],
            resource_type=str(params.get("type", "")),
            started_at=time.time(),
        )
        self._network.append(entry)
        self._by_req_id[req_id] = entry
        if len(self._by_req_id) > 400:
            # Trim oldest map references not in the deque.
            live_ids = {e.request_id for e in self._network}
            self._by_req_id = {
                k: v for k, v in self._by_req_id.items() if k in live_ids
            }

    def _on_response(self, params: dict[str, Any]) -> None:
        req_id = str(params.get("requestId", ""))
        resp = params.get("response") or {}
        status = int(resp.get("status", 0))
        if 500 <= status < 600:
            self._http_5xx_count += 1
        entry = self._by_req_id.get(req_id)
        if entry is None:
            return
        entry.status = status
        entry.status_text = str(resp.get("statusText", ""))
        entry.ok = 0 < status < 400
        entry.failed = status >= 400
        headers = resp.get("headers") or {}
        if isinstance(headers, dict):
            lower_headers = {str(k).lower(): str(v) for k, v in headers.items()}
            for key in _TRACE_HEADERS:
                if lower_headers.get(key):
                    entry.trace_id = lower_headers[key][:128]
                    break
        if entry.started_at > 0:
            entry.duration_ms = int((time.time() - entry.started_at) * 1000)
        if self._capture_error_bodies and entry.failed and self._client is not None:
            asyncio.create_task(self._fetch_error_body(req_id, entry))

    def _on_loading_finished(self, params: dict[str, Any]) -> None:
        req_id = str(params.get("requestId", ""))
        entry = self._by_req_id.get(req_id)
        if entry is not None and entry.started_at > 0:
            entry.duration_ms = int((time.time() - entry.started_at) * 1000)

    def _on_loading_failed(self, params: dict[str, Any]) -> None:
        req_id = str(params.get("requestId", ""))
        entry = self._by_req_id.get(req_id)
        if entry is None:
            return
        if params.get("canceled"):
            return
        entry.ok = False
        entry.failed = True
        entry.error_text = str(params.get("errorText", "loadingFailed"))
        if entry.started_at > 0:
            entry.duration_ms = int((time.time() - entry.started_at) * 1000)

    async def _fetch_error_body(self, req_id: str, entry: NetworkEntry) -> None:
        if self._client is None:
            return
        try:
            res = await self._client.send(
                "Network.getResponseBody",
                {"requestId": req_id},
                track_activity=False,
                timeout=2.0,
            )
            body = str(res.get("body", ""))
            if body:
                entry.response_body_excerpt = body[:_MAX_BODY_CHARS]
        except Exception:  # noqa: BLE001  # pylint: disable=broad-except
            pass

    def snapshot(self, *, since: float = 0.0, clear: bool = False) -> DebugSnapshot:
        """Build a structured diagnostic snapshot since ``since`` (epoch seconds)."""
        console_errors: list[dict[str, Any]] = []
        console_warnings: list[dict[str, Any]] = []
        for item in self._console:
            if since > 0 and item.timestamp < since:
                continue
            row = asdict(item)
            if item.level == "error":
                console_errors.append(row)
            else:
                console_warnings.append(row)

        failed_requests: list[dict[str, Any]] = []
        slow_requests: list[dict[str, Any]] = []
        total_requests = 0
        for req in self._network:
            if since > 0 and req.started_at < since:
                continue
            total_requests += 1
            if req.failed or req.status >= 400:
                failed_requests.append(asdict(req))
            elif req.duration_ms >= _SLOW_REQUEST_MS:
                slow_requests.append(asdict(req))

        snap = DebugSnapshot(
            console_errors=console_errors,
            console_warnings=console_warnings,
            failed_requests=failed_requests,
            slow_requests=slow_requests,
            total_requests=total_requests,
        )
        if clear:
            self.clear()
        return snap
