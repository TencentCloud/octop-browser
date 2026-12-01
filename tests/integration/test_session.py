"""Integration tests: real Chrome headless + CDP."""

import asyncio
import socket
from pathlib import Path

import pytest

from octop_browser.profile import ProfileManager
from octop_browser.session import BrowserSession
from octop_browser.settings import OctopSettings


@pytest.fixture()
async def sess(tmp_path: Path):
    settings = OctopSettings(screenshots_dir=tmp_path / "screenshots")
    with socket.socket() as listener:
        listener.bind((settings.cdp_host, 0))
        settings.cdp_port_start = listener.getsockname()[1]
    pm = ProfileManager(base_dir=tmp_path / "profiles", settings=settings)
    try:
        s = await BrowserSession.create(
            profile="test", headless=True, profile_manager=pm, settings=settings
        )
    except RuntimeError as exc:
        if "Chrome" in str(exc) or "Chromium" in str(exc):
            pytest.skip(f"Chrome/Chromium unavailable for integration: {exc}")
        raise
    yield s
    await s.close(kill=True)


async def test_navigate_returns_success(sess: BrowserSession):
    result = await sess.navigate("data:text/html,<h1>Hello</h1>")
    assert result.success is True
    assert "Navigated" in result.content


async def test_dom_tree_minimal(sess: BrowserSession):
    await sess.navigate("data:text/html,<h1>Test</h1><button>Click me</button>")
    result = await sess.dom_tree(level="minimal")
    assert result.success is True
    assert "Interactive elements" in result.content


async def test_dom_tree_interactive_has_button(sess: BrowserSession):
    await sess.navigate("data:text/html,<button>Submit</button>")
    result = await sess.dom_tree(level="interactive")
    assert result.success is True
    assert "button" in result.content.lower()
    assert "[ref=" in result.content


async def test_confirm_stays_open_for_manual_cancellation(sess: BrowserSession):
    await sess.navigate("data:text/html,<title>Manual dialog</title>")
    client = sess._internal.client
    opened = asyncio.Event()
    client.on("Page.javascriptDialogOpening", lambda _: opened.set())
    await client.send(
        "Runtime.evaluate",
        {
            "expression": "void setTimeout(() => { window.decision = confirm('Continue?'); }, 0)"
        },
    )
    await asyncio.wait_for(opened.wait(), timeout=3)
    await client.send("Page.handleJavaScriptDialog", {"accept": False})
    decision = await client.send(
        "Runtime.evaluate", {"expression": "window.decision", "returnByValue": True}
    )
    assert decision["result"]["value"] is False


async def test_element_refs_expire_on_page_navigation_and_reattach(
    sess: BrowserSession,
):
    await sess.navigate("data:text/html,<button>Old target</button>")
    assert (await sess.dom_tree()).success
    internal = sess._internal
    assert internal.ref_cache.lookup("btn_0") is not None
    internal.ref_cache.save_to_file(
        internal._profile.data_dir / ".octop-browser-refs.json"
    )

    updated = asyncio.Event()
    internal.client.on("DOM.documentUpdated", lambda _: updated.set())
    await internal.client.send(
        "Runtime.evaluate",
        {"expression": "void setTimeout(() => { location.href = 'about:blank'; }, 0)"},
    )
    await asyncio.wait_for(updated.wait(), timeout=3)
    assert internal.ref_cache.lookup("btn_0") is None

    await sess.close(kill=False)
    await internal.connect(headless=True)
    assert internal.ref_cache.lookup("btn_0") is None


async def test_fragment_navigation_does_not_wait_for_page_load(
    sess: BrowserSession, tmp_path: Path
):
    page = tmp_path / "page.html"
    page.write_text("<p id='target'>Target</p>", encoding="utf-8")
    url = page.as_uri()
    assert (await sess.navigate(url)).success

    result = await asyncio.wait_for(sess.navigate(f"{url}#target"), timeout=3)
    assert result.success


async def test_observe_preserves_dom_refs_and_does_not_reassign_removed_refs(
    sess: BrowserSession, tmp_path: Path
):
    page = tmp_path / "refs.html"
    page.write_text(
        "<button id='first'>First</button><button id='second'>Second</button>"
    )
    await sess.navigate(page.as_uri())
    assert (await sess.dom_tree()).success
    assert '[e1] button "First"' in (await sess.observe()).content
    assert (await sess.click(ref="btn_0")).success

    await sess.eval_js("document.querySelector('#first').remove()")
    refreshed = await sess.observe(delta=True)
    assert (
        '[e2] button "Second"' in refreshed.content
        or refreshed.metadata["kind"] == "delta"
    )
    refs = sess._internal.ref_cache
    assert refs.lookup_entry("e1") is None
    assert refs.lookup_entry("e2").name == "Second"
    assert (await sess.click(ref="e2")).success


async def test_occluded_target_does_not_click_or_type_into_another_control(
    sess: BrowserSession, tmp_path: Path
):
    page = tmp_path / "covered.html"
    page.write_text(
        "<input id='other' autofocus value='keep'><input id='target'>"
        "<div style='position:fixed;inset:0;z-index:10' "
        "onclick='window.coverClicked=true'>Cover</div>"
    )
    await sess.navigate(page.as_uri())
    for action in (sess.click, sess.type, sess.fill):
        args = {} if action == sess.click else {"text": "wrong field"}
        result = await action(selector="#target", **args)
        assert not result.success
        assert "occluded" in result.error
    result = await sess.eval_js(
        "({clicked: !!window.coverClicked, value: document.querySelector('#other').value})"
    )
    assert result.content == {"clicked": False, "value": "keep"}


async def test_batch_rejects_empty_assertions_and_enforces_console_gate(
    sess: BrowserSession, tmp_path: Path
):
    page = tmp_path / "batch.html"
    page.write_text("<h1>Verify</h1>")
    await sess.navigate(page.as_uri())
    invalid = await sess.batch(
        [{"op": "assert_text"}, {"op": "assert_url", "contains": " "}],
        stop_on_error=False,
        return_mode="none",
    )
    assert not invalid.success
    assert all(not step["ok"] for step in invalid.metadata["steps"])

    steps = [{"op": "eval_js", "expression": "console.error('synthetic failure'); 1"}]
    observational = await sess.batch(steps, return_mode="none")
    assert observational.success
    assert observational.metadata["debug"]["console_errors"]
    gated = await sess.batch(steps, fail_on_console_errors=True, return_mode="none")
    assert not gated.success
    assert "Console error gate failed" in gated.error


async def test_batch_enforces_http_5xx_gate(sess: BrowserSession):
    from aiohttp import web

    async def failed_request(request: web.Request) -> web.Response:
        return web.Response(status=503, text="Service unavailable")

    app = web.Application()
    app.router.add_get("/", failed_request)
    runner = web.AppRunner(app)
    await runner.setup()
    host = sess._internal._cfg.cdp_host
    with socket.socket() as listener:
        listener.bind((host, 0))
        port = listener.getsockname()[1]
    site = web.TCPSite(runner, host, port)
    await site.start()
    try:
        result = await sess.batch(
            [{"op": "navigate", "url": f"http://{host}:{port}/"}],
            fail_on_http_5xx=True,
            return_mode="none",
        )
        assert not result.success
        assert "HTTP 5xx gate failed" in result.error
        assert any(
            req["status"] == 503 for req in result.metadata["debug"]["failed_requests"]
        )
    finally:
        await runner.cleanup()


async def test_mcp_batch_returns_real_jpeg_on_assertion_failure(
    sess: BrowserSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import base64

    from octop_browser import mcp_server
    from octop_browser.tool_interface import _registry

    page = tmp_path / "evidence.html"
    page.write_text("<h1>Evidence</h1>")
    await sess.navigate(page.as_uri())
    monkeypatch.setitem(_registry, "capture-regression", sess)
    text, image = await mcp_server.call_tool(
        "browser_batch",
        {
            "steps": [{"op": "assert_text", "text": "missing text"}],
            "profile": "capture-regression",
            "capture_screenshot": True,
            "return_mode": "none",
        },
    )
    assert text.type == "text"
    assert "did not find" in text.text
    assert "Screenshot:" in text.text
    assert image.type == "image"
    assert image.mimeType == "image/jpeg"
    assert base64.b64decode(image.data).startswith(b"\xff\xd8")


async def test_batch_observation_cannot_unlock_timed_out_commit(
    sess: BrowserSession, monkeypatch: pytest.MonkeyPatch
):
    from unittest.mock import AsyncMock

    await sess.navigate("data:text/html,<button>Submit</button>")
    click = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(sess, "click", click)
    steps = [{"op": "click", "selector": "button", "commit": True}]
    first = await sess.batch(steps)
    assert not first.success
    assert first.metadata["vom"]
    assert sess._internal.intent_wal.pending_unknown()

    second = await sess.batch(steps)
    assert not second.success
    assert "UNKNOWN" in second.error
    click.assert_awaited_once()
    assert sess.reconcile_intent() == 1
    await sess.batch(steps)
    assert click.await_count == 2
