"""Unit tests for octop-browser v2 engine capabilities."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from octop_browser.actions.batch import batch_execute
from octop_browser.actions.interact import click, fill_text, type_text
from octop_browser.auth import (
    detect_login_wall,
    export_storage_state,
    import_storage_state,
)
from octop_browser.cdp.debug import DebugCollector
from octop_browser.cdp.dialog import DialogGuard
from octop_browser.cdp.intent_wal import IntentWal, IntentWalError
from octop_browser.cdp.settle import PageSettler
from octop_browser.dom.refs import RefCache, RefEntry
from octop_browser.dom.vom import VOMTracker


class MockCDPClient:
    """Lightweight in-memory CDP client supporting events and scripted responses."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.listeners: dict[str, list[Any]] = {}
        self.handlers: dict[str, Any] = {}

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        track_activity: bool = True,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        del track_activity, timeout
        payload = params or {}
        self.sent.append((method, payload))
        handler = self.handlers.get(method)
        if callable(handler):
            res = handler(payload)
            if asyncio.iscoroutine(res):
                return await res
            return res
        return {}

    def on(self, event: str, cb: Any) -> None:
        self.listeners.setdefault(event, []).append(cb)

    def off(self, event: str, cb: Any) -> None:
        cbs = self.listeners.get(event, [])
        if cb in cbs:
            cbs.remove(cb)

    def emit(self, event: str, params: dict[str, Any]) -> None:
        for cb in list(self.listeners.get(event, [])):
            res = cb(params)
            if asyncio.iscoroutine(res):
                asyncio.create_task(res)


@pytest.mark.asyncio
async def test_dialog_guard_auto_handles_alert() -> None:
    client = MockCDPClient()
    guard = DialogGuard(auto_handle=True, default_accept=True)
    guard.attach(client)

    client.emit(
        "Page.javascriptDialogOpening",
        {"type": "alert", "message": "Saved!", "url": "http://localhost/"},
    )
    await asyncio.sleep(0.02)

    assert any(m == "Page.handleJavaScriptDialog" for m, _ in client.sent)
    hist = guard.history()
    assert len(hist) == 1
    assert hist[0].handled is True
    assert hist[0].message == "Saved!"
    assert guard.pending is None


@pytest.mark.asyncio
async def test_page_settler_ignores_websocket_and_respects_cap() -> None:
    client = MockCDPClient()
    client.handlers["Runtime.evaluate"] = lambda _p: {
        "result": {"value": {"settled": True, "mutations": 2}}
    }
    settler = PageSettler()
    settler.attach(client)

    # WebSocket should be ignored and not block settlement.
    client.emit("Network.requestWillBeSent", {"requestId": "ws1", "type": "WebSocket"})
    assert settler.active_request_count() == 0

    # XHR tracked and drained on finish.
    client.emit("Network.requestWillBeSent", {"requestId": "r1", "type": "XHR"})
    assert settler.active_request_count() == 1
    client.emit("Network.loadingFinished", {"requestId": "r1"})
    assert settler.active_request_count() == 0

    res = await settler.settle(quiet_ms=20, cap_ms=500)
    assert res.settled is True
    assert res.mutations == 2


@pytest.mark.asyncio
async def test_type_dispatches_character_events() -> None:
    client = MockCDPClient()
    refs = RefCache()
    res = await type_text(client, refs, "hello world 12345")
    assert res.success is True
    assert client.sent == [
        ("Input.dispatchKeyEvent", {"type": "char", "text": char})
        for char in "hello world 12345"
    ]


@pytest.mark.asyncio
async def test_fill_text_selects_and_dispatches_character_events() -> None:
    client = MockCDPClient()
    client.handlers["Runtime.evaluate"] = lambda _p: {"result": {"value": True}}
    refs = RefCache()
    res = await fill_text(client, refs, "new value")
    assert res.success is True
    assert client.sent[0][0] == "Runtime.evaluate"
    assert client.sent[1:] == [
        (
            "Input.dispatchKeyEvent",
            {"type": "keyDown", "key": "Backspace", "code": "Backspace"},
        ),
        (
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": "Backspace", "code": "Backspace"},
        ),
        *[
            ("Input.dispatchKeyEvent", {"type": "char", "text": char})
            for char in "new value"
        ],
    ]


@pytest.mark.asyncio
async def test_click_scrolls_and_checks_occlusion() -> None:
    client = MockCDPClient()
    client.handlers["DOM.getBoxModel"] = lambda _p: {
        "model": {"content": [10, 20, 110, 20, 110, 60, 10, 60]}
    }
    refs = RefCache()
    refs.store_entry(RefEntry(ref="e1", node_id=10, backend_node_id=99))

    res = await click(client, refs, ref="e1")
    assert res.success is True
    methods = [m for m, _ in client.sent]
    assert "DOM.scrollIntoViewIfNeeded" in methods
    assert ("DOM.getBoxModel", {"backendNodeId": 99}) in client.sent


def test_ref_cache_persists_across_processes(tmp_path: Path) -> None:
    path = tmp_path / "refs.json"
    c1 = RefCache()
    c1.store_entry(
        RefEntry(
            ref="e1",
            node_id=5,
            backend_node_id=55,
            role="button",
            name="Submit",
            selector_hint="#submit",
        )
    )
    c1.save_to_file(path)

    c2 = RefCache()
    loaded = c2.load_from_file(path)
    assert loaded == 1
    assert c2.lookup_backend_id("e1") == 55
    entry = c2.lookup_entry("e1")
    assert entry is not None and entry.selector_hint == "#submit"


@pytest.mark.asyncio
async def test_vom_tracker_modal_layering_and_delta() -> None:
    client = MockCDPClient()
    probe_data = {
        "url": "http://localhost:3000/orders",
        "title": "Orders",
        "viewport": [1440, 900],
        "scrollY": 0,
        "maxScrollY": 0,
        "hasModal": True,
        "bodyText": "Confirm delete order?",
        "elements": [
            {
                "idx": 0,
                "tag": "button",
                "role": "button",
                "name": "Background Nav",
                "value": "",
                "states": [],
                "layer": "page",
                "occluded": True,
                "selector": "#nav",
                "bounds": [0, 0, 80, 30],
                "inViewport": True,
            },
            {
                "idx": 1,
                "tag": "button",
                "role": "button",
                "name": "Confirm Delete",
                "value": "",
                "states": [],
                "layer": "modal",
                "occluded": False,
                "selector": "#confirm",
                "bounds": [500, 400, 120, 40],
                "inViewport": True,
            },
        ],
    }
    client.handlers["Runtime.evaluate"] = lambda _p: {"result": {"value": probe_data}}
    client.handlers["Accessibility.getFullAXTree"] = lambda _p: {"nodes": []}
    client.handlers["DOM.getDocument"] = lambda _p: {
        "root": {
            "nodeId": 1,
            "children": [
                {
                    "nodeId": 2,
                    "backendNodeId": 200,
                    "attributes": ["data-octop-vom-idx", "1"],
                }
            ],
        }
    }

    refs = RefCache()
    tracker = VOMTracker()
    snap1 = await tracker.capture(client, refs, delta=False)
    assert snap1.kind == "full"
    assert snap1.has_modal is True
    assert len(snap1.elements) == 1
    assert snap1.elements[0].name == "Confirm Delete"
    assert "Background Nav" not in snap1.text
    assert refs.lookup_backend_id("e1") == 200

    # Second identical capture with delta=True returns compact unchanged.
    snap2 = await tracker.capture(client, refs, delta=True)
    assert snap2.kind == "unchanged"
    assert "Page unchanged" in snap2.text


@pytest.mark.asyncio
@pytest.mark.parametrize("capture_error_bodies", [False, True])
async def test_debug_collector_captures_console_and_500(
    capture_error_bodies: bool,
) -> None:
    client = MockCDPClient()
    client.handlers["Network.getResponseBody"] = lambda _p: {
        "body": '{"error":"internal failure"}'
    }
    dbg = DebugCollector(capture_error_bodies=capture_error_bodies)
    dbg.attach(client)

    client.emit(
        "Runtime.consoleAPICalled",
        {"type": "error", "args": [{"value": "TypeError: x is undefined"}]},
    )
    client.emit(
        "Network.requestWillBeSent",
        {
            "requestId": "req-1",
            "request": {"method": "POST", "url": "http://localhost:8080/api/orders"},
            "type": "Fetch",
        },
    )
    client.emit(
        "Network.responseReceived",
        {
            "requestId": "req-1",
            "response": {
                "status": 500,
                "statusText": "Internal Server Error",
                "headers": {"X-Request-Id": "trace-abc-123"},
            },
        },
    )
    await asyncio.sleep(0.02)

    snap = dbg.snapshot()
    assert len(snap.console_errors) == 1
    assert "TypeError" in snap.console_errors[0]["text"]
    assert len(snap.failed_requests) == 1
    assert snap.failed_requests[0]["status"] == 500
    assert snap.failed_requests[0]["trace_id"] == "trace-abc-123"
    excerpt = snap.failed_requests[0]["response_body_excerpt"]
    if capture_error_bodies:
        assert "internal failure" in excerpt
    else:
        assert excerpt == ""
        assert not any(method == "Network.getResponseBody" for method, _ in client.sent)


def test_intent_wal_blocks_duplicate_commit_until_reconciled() -> None:
    wal = IntentWal()
    e1 = wal.begin("click", "e9")
    wal.mark_unknown(e1, "timeout")
    with pytest.raises(IntentWalError):
        wal.begin("click", "e9")
    assert wal.reconcile() == 1
    e2 = wal.begin("click", "e9")
    wal.settle(e2, "ok")
    assert wal.pending_unknown() is None


@pytest.mark.asyncio
async def test_storage_state_export_import_and_login_wall() -> None:
    client = MockCDPClient()
    client.handlers["Network.getAllCookies"] = lambda _p: {
        "cookies": [
            {"name": "sid", "value": "secret", "domain": "localhost", "path": "/"}
        ]
    }
    client.handlers["Runtime.evaluate"] = lambda _p: {
        "result": {
            "value": {
                "origin": "http://localhost:3000",
                "localStorage": [{"name": "token", "value": "jwt123"}],
            }
        }
    }
    state = await export_storage_state(client, origins=["http://localhost:3000"])
    assert len(state.cookies) == 1
    assert state.origins[0].localStorage[0]["name"] == "token"

    counts = await import_storage_state(client, state.to_dict())
    assert counts == {"cookies": 1, "origins": 1}

    is_wall, reason = detect_login_wall(url="https://sso.corp.com/login?next=/app")
    assert is_wall is True
    assert "auth URL" in reason


@pytest.mark.asyncio
async def test_batch_execute_runs_sequence_and_short_circuits() -> None:
    from octop_browser.models import ActionMetrics, ToolResult

    class _FakeInternal:
        def __init__(self) -> None:
            self.intent_wal = IntentWal()
            self.settler = PageSettler()
            self.debug = DebugCollector()

    class _FakeSession:
        def __init__(self) -> None:
            self._internal = _FakeInternal()
            self.calls: list[str] = []

        async def fill(self, text: str, ref=None, selector=None) -> ToolResult:
            self.calls.append(f"fill:{ref}:{text}")
            return ToolResult(
                success=True,
                content=f"Filled {text}",
                metrics=ActionMetrics(
                    action="fill",
                    duration_ms=5,
                    dom_nodes_scanned=1,
                    estimated_tokens=5,
                ),
            )

        async def click(self, ref=None, selector=None, x=None, y=None) -> ToolResult:
            self.calls.append(f"click:{ref}")
            return ToolResult(
                success=True,
                content=f"Clicked {ref}",
                metrics=ActionMetrics(
                    action="click",
                    duration_ms=5,
                    dom_nodes_scanned=1,
                    estimated_tokens=5,
                ),
            )

        async def eval_js(self, expression: str) -> ToolResult:
            self.calls.append("eval_js")
            return ToolResult(
                success=True,
                content="Order #42 created",
                metrics=ActionMetrics(
                    action="eval_js",
                    duration_ms=5,
                    dom_nodes_scanned=1,
                    estimated_tokens=5,
                ),
            )

        async def observe(self, *, delta: bool = False, **_kw) -> ToolResult:
            return ToolResult(
                success=True,
                content="Page delta: ok",
                metrics=ActionMetrics(
                    action="observe",
                    duration_ms=5,
                    dom_nodes_scanned=1,
                    estimated_tokens=5,
                ),
                metadata={"kind": "delta"},
            )

    sess = _FakeSession()
    res = await batch_execute(
        sess,  # type: ignore[arg-type]
        [
            {"op": "fill", "ref": "e1", "text": "Widget"},
            {"op": "click", "ref": "e2", "commit": True},
            {"op": "assert_text", "text": "Order #42"},
        ],
    )
    assert res.success is True
    assert sess.calls == ["fill:e1:Widget", "click:e2", "eval_js"]
    assert "Page delta: ok" in res.content
    assert sess._internal.intent_wal.pending_unknown() is None


def test_profile_manager_prune_stale_reclaims_dir_and_ports(tmp_path: Path) -> None:
    import os
    import socket
    import time

    from octop_browser.profile import ProfileManager
    from octop_browser.settings import OctopSettings

    settings = OctopSettings(profiles_dir=tmp_path)
    with socket.socket() as listener:
        listener.bind((settings.cdp_host, 0))
        settings.cdp_port_start = listener.getsockname()[1]
    pm = ProfileManager(base_dir=tmp_path, settings=settings)
    p_old = pm.get_or_create("wally-old111")
    p_keep = pm.get_or_create("wally-keep222")
    p_other = pm.get_or_create("custom-user")

    old_ts = time.time() - 48 * 3600
    os.utime(p_old.data_dir, (old_ts, old_ts))
    os.utime(p_keep.data_dir, (old_ts, old_ts))
    os.utime(p_other.data_dir, (old_ts, old_ts))

    reclaimed = pm.prune_stale(
        max_age_hours=24.0, keep_names={"wally-keep222"}, prefix="wally-"
    )
    assert reclaimed == 1
    assert not p_old.data_dir.exists()
    assert p_keep.data_dir.exists()
    assert p_other.data_dir.exists()
    # Port of reclaimed profile is reused for the next new profile.
    p_new = pm.get_or_create("wally-new333")
    assert p_new.cdp_port == p_old.cdp_port


@pytest.mark.asyncio
async def test_cdp_cancellation_cleans_pending_requests(monkeypatch) -> None:
    from octop_browser.cdp.client import CDPClient

    class SilentWebSocket:
        async def send(self, payload: str) -> None:
            started.set()

    started = asyncio.Event()
    client = CDPClient()
    client.attach_dialog_guard(DialogGuard())
    monkeypatch.setattr(client, "_ws", SilentWebSocket())
    task = asyncio.create_task(client.send("Page.captureScreenshot"))
    await started.wait()
    future = next(iter(client._pending.values()))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not client._pending
    assert future.cancelled()


@pytest.mark.asyncio
async def test_mcp_batch_returns_screenshot_for_failed_assertion(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from octop_browser import mcp_server
    from octop_browser.models import ActionMetrics, ToolResult

    result = ToolResult(
        success=False,
        content="Batch failed at step 0",
        error="Expected text not found",
        metrics=ActionMetrics(
            action="batch", duration_ms=0, dom_nodes_scanned=0, estimated_tokens=0
        ),
        metadata={
            "screenshot": {
                "path": "/tmp/synthetic.jpg",
                "mime_type": "image/jpeg",
                "base64_data": "c3ludGhldGlj",
            }
        },
    )
    monkeypatch.setattr(mcp_server, "browser_tool", AsyncMock(return_value=result))
    summary, screenshot = await mcp_server.call_tool(
        "browser_batch",
        {
            "steps": [{"op": "assert_text", "text": "missing"}],
            "capture_screenshot": True,
        },
    )
    assert summary.type == "text"
    assert "Expected text not found" in summary.text
    assert "/tmp/synthetic.jpg" in summary.text
    assert screenshot.type == "image"
    assert screenshot.mimeType == "image/jpeg"


def test_profile_removal_keeps_directory_and_port_on_failure(tmp_path, monkeypatch):
    import os
    import time
    from unittest.mock import Mock

    from octop_browser.profile import ProfileManager

    manager = ProfileManager(base_dir=tmp_path)
    profile = manager.get_or_create("wally-old")
    past = time.time() - 48 * 3600
    os.utime(profile.data_dir, (past, past))
    monkeypatch.setattr(manager, "_port_is_free", Mock(return_value=True))
    monkeypatch.setattr(
        "octop_browser.profile.shutil.rmtree", Mock(side_effect=PermissionError)
    )
    assert manager.prune_stale() == 0
    manager.delete(profile.name)
    assert profile.data_dir.is_dir()
    assert manager._load_ports()[profile.name] == profile.cdp_port


def test_profile_removal_keeps_live_port(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from octop_browser.profile import ProfileManager

    manager = ProfileManager(base_dir=tmp_path)
    profile = manager.get_or_create("wally-live")
    monkeypatch.setattr(manager, "_port_is_free", Mock(return_value=False))
    assert manager.prune_stale(max_age_hours=0) == 0
    manager.delete(profile.name)
    assert profile.data_dir.is_dir()
    assert manager._load_ports()[profile.name] == profile.cdp_port


@pytest.mark.asyncio
async def test_batch_gates_count_events_evicted_from_diagnostics():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from octop_browser.models import ActionMetrics, ToolResult

    debug = DebugCollector(max_console=2, max_network=2)

    async def run_expression(expression):
        debug._on_console({"type": "error"})
        for index in range(3):
            request_id = str(index)
            debug._on_request({"requestId": request_id})
            debug._on_response(
                {
                    "requestId": request_id,
                    "response": {"status": 503 if index == 0 else 200},
                }
            )
            debug._on_console({"type": "warning"})
        return ToolResult(
            success=True,
            content="ok",
            metrics=ActionMetrics(
                action="eval_js", duration_ms=0, dom_nodes_scanned=0, estimated_tokens=0
            ),
        )

    session = SimpleNamespace(
        _internal=SimpleNamespace(
            debug=debug, settler=SimpleNamespace(settle=AsyncMock())
        ),
        eval_js=run_expression,
    )
    result = await batch_execute(
        session,
        [{"op": "eval_js", "expression": "1"}],
        return_mode="none",
        fail_on_console_errors=True,
        fail_on_http_5xx=True,
    )
    assert not result.success
    assert result.metadata["debug"]["failed_requests"] == []
    assert result.metadata["debug"]["console_errors"] == []
    assert result.metadata["gate_counts"] == {"console_errors": 1, "http_5xx": 1}


@pytest.mark.asyncio
async def test_batch_deadline_cancels_screenshot_and_preserves_step_trace():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from octop_browser.models import ActionMetrics, ToolResult

    async def screenshot(**kwargs):
        await asyncio.Event().wait()

    succeeded = ToolResult(
        success=True,
        content="ok",
        metrics=ActionMetrics(
            action="click", duration_ms=0, dom_nodes_scanned=0, estimated_tokens=0
        ),
    )
    session = SimpleNamespace(
        _internal=SimpleNamespace(
            debug=DebugCollector(), settler=SimpleNamespace(settle=AsyncMock())
        ),
        click=AsyncMock(return_value=succeeded),
        screenshot=AsyncMock(side_effect=screenshot),
    )
    result = await asyncio.wait_for(
        batch_execute(
            session,
            [{"op": "click", "selector": "button"}],
            return_mode="none",
            capture_screenshot=True,
            timeout_s=0.1,
        ),
        timeout=1,
    )
    assert not result.success
    assert "timeout" in result.error.lower()
    assert result.metadata["steps"][0]["ok"]
    session.screenshot.assert_awaited_once()
