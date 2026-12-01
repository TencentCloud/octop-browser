"""Screenshot capture action with bounded anti-hang timeout & multimodal option."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from pathlib import Path
from typing import Any, Literal

from octop_browser.cdp.client import CDPClient, CDPSessionError
from octop_browser.dom.refs import RefCache
from octop_browser.models import ActionMetrics, ToolResult
from octop_browser.settings import OctopSettings
from octop_browser.settings import settings as _default_settings

logger = logging.getLogger(__name__)

_SCREENSHOT_TIMEOUT_S = 5.0


def _resolve_path(
    path: str | Path | None,
    cfg: OctopSettings,
    *,
    ext: str = "png",
) -> Path:
    """Compute the destination path for a screenshot."""
    base = Path(cfg.screenshots_dir)
    if path:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        candidate.parent.mkdir(parents=True, exist_ok=True)
        return candidate
    base.mkdir(parents=True, exist_ok=True)
    return base / f"octop-{int(time.time() * 1000)}.{ext}"


async def _page_context(client: CDPClient) -> dict[str, str]:
    """Return ``{"url": ..., "title": ...}`` via a single Runtime.evaluate."""
    try:
        info = await client.send(
            "Runtime.evaluate",
            {
                "expression": (
                    "JSON.stringify({url: location.href, title: document.title})"
                ),
                "returnByValue": True,
            },
        )
        raw = info.get("result", {}).get("value", "{}")
        data = json.loads(raw) if isinstance(raw, str) else {}
        return {
            "url": str(data.get("url", "")),
            "title": str(data.get("title", "")),
        }
    except Exception:  # pylint: disable=broad-except
        return {"url": "", "title": ""}


async def _capture_with_fallback(
    client: CDPClient,
    params: dict[str, Any],
    *,
    timeout_s: float = _SCREENSHOT_TIMEOUT_S,
) -> dict[str, Any]:
    """Run ``Page.captureScreenshot`` with a bounded timeout and hidden-tab fallback.

    Linux headless Chrome can hang on ``Page.captureScreenshot`` for background
    tabs. If the first attempt times out, bring the target to front and retry
    once so the session never stalls indefinitely.
    """
    try:
        return await asyncio.wait_for(
            client.send("Page.captureScreenshot", params),
            timeout=timeout_s,
        )
    except (asyncio.TimeoutError, CDPSessionError) as first_exc:
        logger.debug(
            "Page.captureScreenshot timed out/failed (%s); "
            "attempting bringToFront retry",
            first_exc,
        )
        try:
            await asyncio.wait_for(
                client.send("Page.bringToFront", {}),
                timeout=2.0,
            )
            return await asyncio.wait_for(
                client.send("Page.captureScreenshot", params),
                timeout=timeout_s,
            )
        except Exception as retry_exc:  # noqa: BLE001  # pylint: disable=broad-except
            raise CDPSessionError(
                f"Screenshot timed out after {timeout_s:.1f}s "
                f"(hidden tab fallback failed: {retry_exc})"
            ) from first_exc


async def screenshot(
    client: CDPClient,
    ref_cache: RefCache,
    crop: bool = False,
    element_ref: str | None = None,
    full_page: bool = False,
    path: str | Path | None = None,
    settings: OctopSettings | None = None,
    *,
    image_format: Literal["png", "jpeg"] = "png",
    quality: int = 80,
    return_base64: bool = False,
    timeout_s: float = _SCREENSHOT_TIMEOUT_S,
) -> ToolResult:
    """Capture a screenshot, write it to disk, and return its path.

    Optionally includes the base64 payload in the result metadata.
    """
    cfg = settings or _default_settings
    start = time.monotonic()
    params: dict[str, Any] = {"format": image_format}
    if image_format == "jpeg":
        params["quality"] = max(10, min(int(quality), 100))

    width = 0
    height = 0

    if element_ref is not None:
        entry = ref_cache.lookup_entry(element_ref)
        node_params: dict[str, int]
        if entry is not None and entry.backend_node_id > 0:
            node_params = {"backendNodeId": entry.backend_node_id}
        else:
            node_id = ref_cache.lookup(element_ref)
            if node_id is None:
                raise CDPSessionError(
                    f"Ref '{element_ref}' not found. Call dom_tree() first."
                )
            node_params = {"nodeId": node_id}
        box = await client.send("DOM.getBoxModel", node_params)
        model = box.get("model", {})
        content_pts = model.get("content", [0, 0, 100, 0, 100, 100, 0, 100])
        x = min(content_pts[0::2])
        y = min(content_pts[1::2])
        width = max(content_pts[0::2]) - x
        height = max(content_pts[1::2]) - y
        params["clip"] = {
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "scale": 1,
        }
    elif full_page:
        metrics = await client.send("Page.getLayoutMetrics", {})
        css = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
        width = int(css.get("width", 0)) or 0
        height = int(css.get("height", 0)) or 0
        if width > 0 and height > 0:
            params["clip"] = {
                "x": 0,
                "y": 0,
                "width": width,
                "height": height,
                "scale": 1,
            }
            params["captureBeyondViewport"] = True

    result = await _capture_with_fallback(client, params, timeout_s=timeout_s)
    raw_b64: str = result.get("data", "")
    if not raw_b64:
        return ToolResult(
            success=False,
            content="",
            error="Page.captureScreenshot returned empty data",
            metrics=ActionMetrics(
                action="screenshot",
                duration_ms=int((time.monotonic() - start) * 1000),
                dom_nodes_scanned=0,
                estimated_tokens=0,
            ),
        )

    img_bytes = base64.b64decode(raw_b64)
    ext = "jpg" if image_format == "jpeg" else "png"
    target = _resolve_path(path, cfg, ext=ext)
    target.write_bytes(img_bytes)

    if width == 0 and height == 0:
        try:
            metrics_resp = await client.send("Page.getLayoutMetrics", {})
            vp = (
                metrics_resp.get("cssVisualViewport")
                or metrics_resp.get("visualViewport")
                or {}
            )
            width = int(vp.get("clientWidth") or vp.get("width") or 0)
            height = int(vp.get("clientHeight") or vp.get("height") or 0)
        except Exception:  # pylint: disable=broad-except
            pass

    ctx = await _page_context(client)
    metadata: dict[str, object] = {
        "path": str(target),
        "url": ctx["url"],
        "title": ctx["title"],
        "full_page": bool(full_page and element_ref is None),
        "element_ref": element_ref,
        "width": width,
        "height": height,
        "size_kb": len(img_bytes) // 1024,
        "mime_type": "image/jpeg" if image_format == "jpeg" else "image/png",
    }
    if return_base64:
        metadata["base64_data"] = raw_b64

    return ToolResult(
        success=True,
        content=str(target),
        metrics=ActionMetrics(
            action="screenshot",
            duration_ms=int((time.monotonic() - start) * 1000),
            dom_nodes_scanned=0,
            estimated_tokens=0,
            screenshot_size_kb=len(img_bytes) // 1024,
        ),
        metadata=metadata,
    )
