"""Interaction actions: click, type_text, fill_text, scroll, hover, press, select."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from octop_browser.cdp.client import CDPClient, CDPSessionError
from octop_browser.dom.refs import RefCache
from octop_browser.models import ActionMetrics, ToolResult

logger = logging.getLogger(__name__)


def _metrics(action: str, start: float) -> ActionMetrics:
    return ActionMetrics(
        action=action,
        duration_ms=int((time.monotonic() - start) * 1000),
        dom_nodes_scanned=1,
        estimated_tokens=10,
    )


def _node_selector_params(ref_cache: RefCache, ref: str) -> dict[str, int]:
    """Return CDP params targeting either backendNodeId (preferred) or nodeId."""
    entry = ref_cache.lookup_entry(ref)
    if entry is not None:
        if entry.backend_node_id > 0:
            return {"backendNodeId": entry.backend_node_id}
        if entry.node_id > 0:
            return {"nodeId": entry.node_id}
    node_id = ref_cache.lookup(ref)
    if node_id is None:
        raise CDPSessionError(f"Ref '{ref}' not found. Call dom_tree() first.")
    return {"nodeId": node_id}


async def _scroll_into_view(
    client: CDPClient, node_params: dict[str, int], *, center: bool = False
) -> None:
    """Best-effort scroll target element into view before computing coordinates."""
    try:
        if center:
            resolved = await client.send("DOM.resolveNode", node_params)
            obj_id = resolved.get("object", {}).get("objectId")
            if obj_id:
                await client.send(
                    "Runtime.callFunctionOn",
                    {
                        "objectId": obj_id,
                        "functionDeclaration": (
                            "function(){ this.scrollIntoView("
                            "{block:'center', inline:'center', behavior:'instant'}); }"
                        ),
                    },
                )
                return
        await client.send("DOM.scrollIntoViewIfNeeded", node_params)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-except
        logger.debug("scrollIntoViewIfNeeded skipped", exc_info=True)


async def _get_center_by_params(
    client: CDPClient, node_params: dict[str, int]
) -> tuple[float, float]:
    """Get the center coordinates of a DOM node (scrolls into view first)."""
    await _scroll_into_view(client, node_params)
    box = await client.send("DOM.getBoxModel", node_params)
    model = box.get("model", {})
    content = model.get("content", [0, 0, 0, 0, 0, 0, 0, 0])
    cx = (content[0] + content[4]) / 2
    cy = (content[1] + content[5]) / 2
    return cx, cy


async def _get_center(client: CDPClient, node_id: int) -> tuple[float, float]:
    """Get the center coordinates of a DOM node by nodeId."""
    return await _get_center_by_params(client, {"nodeId": node_id})


async def _check_occlusion(
    client: CDPClient, node_params: dict[str, int], cx: float, cy: float
) -> tuple[bool, str]:
    """Check whether (cx, cy) hits the target element or a covering overlay.

    Returns ``(is_occluded, blocker_desc)``. Fails open (not occluded) if the
    check cannot run (e.g. lightweight mock CDP clients in unit tests).
    """
    try:
        resolved = await client.send("DOM.resolveNode", node_params)
        obj_id = resolved.get("object", {}).get("objectId")
        if not obj_id:
            return False, ""
        resp = await client.send(
            "Runtime.callFunctionOn",
            {
                "objectId": obj_id,
                "functionDeclaration": (
                    "function(x, y) {"
                    "  var hit = document.elementFromPoint(x, y);"
                    "  if (!hit) return {occluded: false, blocker: ''};"
                    "  if (hit === this || this.contains(hit) || hit.contains(this)) {"
                    "    return {occluded: false, blocker: ''};"
                    "  }"
                    "  var role = hit.getAttribute('role') || hit.tagName.toLowerCase();"
                    "  var txt = (hit.getAttribute('aria-label') || hit.innerText || '').trim().slice(0, 60);"
                    "  return {occluded: true, blocker: role + (txt ? ' \"' + txt + '\"' : '')};"
                    "}"
                ),
                "arguments": [{"value": cx}, {"value": cy}],
                "returnByValue": True,
            },
        )
        val = resp.get("result", {}).get("value")
        if isinstance(val, dict):
            return bool(val.get("occluded", False)), str(val.get("blocker", ""))
    except Exception:  # noqa: BLE001  # pylint: disable=broad-except
        pass
    return False, ""


async def _resolve_target(
    client: CDPClient,
    ref_cache: RefCache,
    ref: str | None,
    selector: str | None,
    x: int | None,
    y: int | None,
) -> tuple[float, float, str, dict[str, int] | None]:
    """Resolve click target to (x, y, description, node_params)."""
    if ref is not None:
        node_params = _node_selector_params(ref_cache, ref)
        cx, cy = await _get_center_by_params(client, node_params)
        return cx, cy, f"ref={ref}", node_params
    if selector is not None:
        doc = await client.send("DOM.getDocument", {"depth": 0})
        root_id = doc["root"]["nodeId"]
        result = await client.send(
            "DOM.querySelector", {"nodeId": root_id, "selector": selector}
        )
        node_id = result.get("nodeId", 0)
        if not node_id:
            raise CDPSessionError(f"Selector '{selector}' matched no elements.")
        node_params = {"nodeId": node_id}
        cx, cy = await _get_center_by_params(client, node_params)
        return cx, cy, f"selector={selector}", node_params
    if x is not None and y is not None:
        return float(x), float(y), f"({x}, {y})", None
    raise ValueError("Must provide ref, selector, or (x, y)")


async def click(
    client: CDPClient,
    ref_cache: RefCache,
    ref: str | None = None,
    selector: str | None = None,
    x: int | None = None,
    y: int | None = None,
    *,
    check_occlusion: bool = True,
) -> ToolResult:
    """Click an element identified by ref, selector, or coordinates."""
    start = time.monotonic()
    cx, cy, desc, node_params = await _resolve_target(
        client, ref_cache, ref, selector, x, y
    )
    if check_occlusion and node_params is not None:
        occluded, blocker = await _check_occlusion(client, node_params, cx, cy)
        if occluded:
            # Re-center in viewport in case a sticky header/footer covered it.
            await _scroll_into_view(client, node_params, center=True)
            try:
                box = await client.send("DOM.getBoxModel", node_params)
                content = box.get("model", {}).get("content", [0, 0, 0, 0, 0, 0, 0, 0])
                cx = (content[0] + content[4]) / 2
                cy = (content[1] + content[5]) / 2
            except Exception:  # noqa: BLE001  # pylint: disable=broad-except
                pass
            still_occluded, blocker2 = await _check_occlusion(
                client, node_params, cx, cy
            )
            if still_occluded:
                return ToolResult(
                    success=False,
                    content="",
                    error=f"Cannot click {desc}: target occluded by {blocker2 or blocker}",
                    metrics=_metrics("click", start),
                    metadata={"occluded": True},
                )

    for event_type in ("mousePressed", "mouseReleased"):
        await client.send(
            "Input.dispatchMouseEvent",
            {
                "type": event_type,
                "x": cx,
                "y": cy,
                "button": "left",
                "clickCount": 1,
            },
        )
    return ToolResult(
        success=True,
        content=f"Clicked {desc} at ({cx:.0f}, {cy:.0f})",
        metrics=_metrics("click", start),
    )


async def _dispatch_characters(client: CDPClient, text: str) -> None:
    for char in text:
        await client.send("Input.dispatchKeyEvent", {"type": "char", "text": char})


async def type_text(
    client: CDPClient,
    ref_cache: RefCache,
    text: str,
    ref: str | None = None,
    selector: str | None = None,
) -> ToolResult:
    """Type text with keyboard events, optionally clicking a target first."""
    start = time.monotonic()
    if ref is not None or selector is not None:
        focus = await click(client, ref_cache, ref=ref, selector=selector)
        if not focus.success:
            return focus.model_copy(update={"metrics": _metrics("type", start)})
    await _dispatch_characters(client, text)
    return ToolResult(
        success=True,
        content=f"Typed {len(text)} character(s)",
        metrics=_metrics("type", start),
    )


async def scroll(
    client: CDPClient,
    ref_cache: RefCache,
    direction: str = "down",
    amount: int = 300,
    ref: str | None = None,
) -> ToolResult:
    """Scroll the page (or a container identified by ``ref``) by pixel amount."""
    start = time.monotonic()
    delta_y = amount if direction == "down" else (-amount if direction == "up" else 0)
    delta_x = (
        amount if direction == "right" else (-amount if direction == "left" else 0)
    )
    origin_x, origin_y = 400.0, 300.0
    if ref is not None:
        node_params = _node_selector_params(ref_cache, ref)
        origin_x, origin_y = await _get_center_by_params(client, node_params)
    await client.send(
        "Input.dispatchMouseEvent",
        {
            "type": "mouseWheel",
            "x": origin_x,
            "y": origin_y,
            "deltaX": delta_x,
            "deltaY": delta_y,
        },
    )
    return ToolResult(
        success=True,
        content=f"Scrolled {direction} by {amount}px",
        metrics=_metrics("scroll", start),
    )


async def hover(
    client: CDPClient,
    ref_cache: RefCache,
    ref: str,
) -> ToolResult:
    """Move the mouse over an element."""
    start = time.monotonic()
    node_params = _node_selector_params(ref_cache, ref)
    cx, cy = await _get_center_by_params(client, node_params)
    await client.send(
        "Input.dispatchMouseEvent",
        {
            "type": "mouseMoved",
            "x": cx,
            "y": cy,
        },
    )
    return ToolResult(
        success=True,
        content=f"Hovered over ref={ref} at ({cx:.0f}, {cy:.0f})",
        metrics=_metrics("hover", start),
    )


async def fill_text(
    client: CDPClient,
    ref_cache: RefCache,
    text: str,
    ref: str | None = None,
    selector: str | None = None,
) -> ToolResult:
    """Replace the current field value with text quickly and reliably."""
    start = time.monotonic()
    if ref is not None or selector is not None:
        focus = await click(client, ref_cache, ref=ref, selector=selector)
        if not focus.success:
            return focus.model_copy(update={"metrics": _metrics("fill", start)})
    # Fast select-all + delete on active element via JS when possible; fallback
    # to Ctrl+A / Meta+A + Backspace.
    cleared = False
    try:
        resp = await client.send(
            "Runtime.evaluate",
            {
                "expression": (
                    "(function(){"
                    "var el=document.activeElement;"
                    "if(!el) return false;"
                    "if(typeof el.select==='function'){ el.select(); }"
                    "else if(el.isContentEditable){"
                    "  var r=document.createRange(); r.selectNodeContents(el);"
                    "  var s=window.getSelection(); s.removeAllRanges(); s.addRange(r);"
                    "} else { return false; }"
                    "return true;})()"
                ),
                "returnByValue": True,
            },
        )
        cleared = bool(resp.get("result", {}).get("value", False))
    except Exception:  # noqa: BLE001  # pylint: disable=broad-except
        cleared = False

    if not cleared:
        for modifiers in (2, 4):  # Ctrl, Meta
            await client.send(
                "Input.dispatchKeyEvent",
                {"type": "keyDown", "key": "a", "code": "KeyA", "modifiers": modifiers},
            )
            await client.send(
                "Input.dispatchKeyEvent",
                {"type": "keyUp", "key": "a", "code": "KeyA", "modifiers": modifiers},
            )

    await client.send(
        "Input.dispatchKeyEvent",
        {"type": "keyDown", "key": "Backspace", "code": "Backspace"},
    )
    await client.send(
        "Input.dispatchKeyEvent",
        {"type": "keyUp", "key": "Backspace", "code": "Backspace"},
    )
    await _dispatch_characters(client, text)
    return ToolResult(
        success=True,
        content=f"Filled {len(text)} character(s)",
        metrics=_metrics("fill", start),
    )


async def press_key(client: CDPClient, key: str) -> ToolResult:
    """Press a keyboard key such as Enter or Tab."""
    start = time.monotonic()
    code = {
        "Enter": "Enter",
        "Tab": "Tab",
        "Escape": "Escape",
        "Backspace": "Backspace",
        "ArrowDown": "ArrowDown",
        "ArrowUp": "ArrowUp",
        "Space": "Space",
    }.get(key, key)
    extra: dict[str, Any] = {}
    if key == "Enter":
        extra["windowsVirtualKeyCode"] = 13
        extra["text"] = "\r"
    await client.send(
        "Input.dispatchKeyEvent",
        {"type": "keyDown", "key": key, "code": code, **extra},
    )
    await client.send(
        "Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": code}
    )
    return ToolResult(
        success=True, content=f"Pressed {key}", metrics=_metrics("press", start)
    )


async def select_value(
    client: CDPClient,
    ref_cache: RefCache,
    value: str,
    ref: str | None = None,
    selector: str | None = None,
) -> ToolResult:
    """Set a select element value (matching value or option text) and fire events."""
    start = time.monotonic()
    expr = (
        "function(v){"
        " var matched = false;"
        " if (this.options) {"
        "   for (var i = 0; i < this.options.length; i++) {"
        "     var o = this.options[i];"
        "     if (o.value === v || o.text.trim() === v) {"
        "       this.selectedIndex = i; matched = true; break;"
        "     }"
        "   }"
        " }"
        " if (!matched) this.value = v;"
        " this.dispatchEvent(new Event('input',{bubbles:true}));"
        " this.dispatchEvent(new Event('change',{bubbles:true}));"
        " return this.value; }"
    )
    if ref is not None:
        node_params = _node_selector_params(ref_cache, ref)
        obj = await client.send("DOM.resolveNode", node_params)
        object_id = obj.get("object", {}).get("objectId")
        if not object_id:
            raise CDPSessionError(f"Could not resolve ref '{ref}'.")
        await client.send(
            "Runtime.callFunctionOn",
            {
                "objectId": object_id,
                "functionDeclaration": expr,
                "arguments": [{"value": value}],
                "returnByValue": True,
            },
        )
    elif selector is not None:
        expression = (
            "(function(sel,v){const el=document.querySelector(sel);"
            " if(!el) throw new Error('selector not found');"
            " return ("
            + expr
            + ").call(el, v);})("
            + json.dumps(selector)
            + ","
            + json.dumps(value)
            + ")"
        )
        await client.send(
            "Runtime.evaluate", {"expression": expression, "returnByValue": True}
        )
    else:
        raise ValueError("Must provide ref or selector")
    return ToolResult(
        success=True, content=f"Selected {value}", metrics=_metrics("select", start)
    )
