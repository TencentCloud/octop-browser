"""Execute ordered browser actions and collect evidence for the batch."""

from __future__ import annotations

import asyncio
import json
import math
import time
from typing import TYPE_CHECKING, Any, Literal

from octop_browser.cdp.client import CDPSessionError
from octop_browser.cdp.intent_wal import IntentWalError
from octop_browser.models import ActionMetrics, ToolResult

if TYPE_CHECKING:
    from octop_browser.session import BrowserSession

_MAX_BATCH_STEPS = 20


async def batch_execute(
    session: BrowserSession,
    steps: list[dict[str, Any]],
    *,
    stop_on_error: bool = True,
    return_mode: Literal["delta", "full", "none"] = "delta",
    capture_screenshot: bool = False,
    timeout_s: float = 30.0,
    fail_on_console_errors: bool = False,
    fail_on_http_5xx: bool = False,
) -> ToolResult:
    """Execute a sequence of browser steps in one turn with a single final settle + VOM.

    Supported step ops:
    ``navigate``, ``click``, ``fill``, ``type``, ``press``, ``select``,
    ``scroll``, ``hover``, ``wait``, ``eval_js``, ``assert_text``, ``assert_url``.

    Console errors and HTTP failures are reported in diagnostics. Use the
    corresponding gates to make Console errors or HTTP 5xx fail the batch.
    """
    start = time.monotonic()
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        return ToolResult(
            success=False,
            content="",
            error="timeout_s must be a finite positive number",
            metrics=ActionMetrics(
                action="batch", duration_ms=0, dom_nodes_scanned=0, estimated_tokens=0
            ),
        )
    if not steps:
        return ToolResult(
            success=False,
            content="",
            error="batch_execute requires at least one step",
            metrics=ActionMetrics(
                action="batch", duration_ms=0, dom_nodes_scanned=0, estimated_tokens=0
            ),
        )
    if len(steps) > _MAX_BATCH_STEPS:
        return ToolResult(
            success=False,
            content="",
            error=(
                f"batch_execute supports at most {_MAX_BATCH_STEPS} steps"
                f" (got {len(steps)})"
            ),
            metrics=ActionMetrics(
                action="batch", duration_ms=0, dom_nodes_scanned=0, estimated_tokens=0
            ),
        )

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    trace: list[dict[str, Any]] = []
    failed_step: dict[str, Any] | None = None
    debug_since = time.time()
    initial_console_errors, initial_http_5xx = session._internal.debug.gate_counts()

    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            failed_step = {"index": idx, "op": None, "error": "Step must be an object"}
            trace.append({**failed_step, "ok": False, "detail": failed_step["error"]})
            if stop_on_error:
                break
            continue

        remaining = deadline - loop.time()
        if remaining <= 0:
            failed_step = {
                "index": idx,
                "op": step.get("op"),
                "error": "Batch timeout exceeded",
            }
            trace.append({**failed_step, "ok": False})
            break

        op = str(step.get("op", "")).strip().lower()
        is_commit = bool(step.get("commit", False))
        wal_entry = None
        if is_commit:
            try:
                wal_entry = session._internal.intent_wal.begin(
                    op,
                    str(
                        step.get("ref") or step.get("selector") or step.get("url") or ""
                    ),
                )
            except IntentWalError as exc:
                failed_step = {"index": idx, "op": op, "error": str(exc)}
                trace.append({**failed_step, "ok": False})
                break

        try:
            res = await asyncio.wait_for(
                _run_single_step(session, op, step),
                timeout=min(remaining, 15.0),
            )
        except asyncio.CancelledError:
            if wal_entry is not None:
                session._internal.intent_wal.mark_unknown(wal_entry, "Commit cancelled")
            raise
        except asyncio.TimeoutError:
            err = f"Step {idx} ({op}) timed out"
            if wal_entry is not None:
                session._internal.intent_wal.mark_unknown(wal_entry, err)
            failed_step = {"index": idx, "op": op, "error": err}
            trace.append({**failed_step, "ok": False})
            if stop_on_error:
                break
            continue
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            err = str(exc)
            if wal_entry is not None:
                session._internal.intent_wal.mark_unknown(wal_entry, err)
            failed_step = {"index": idx, "op": op, "error": err}
            trace.append({**failed_step, "ok": False})
            if stop_on_error:
                break
            continue

        if wal_entry is not None:
            session._internal.intent_wal.settle(
                wal_entry, str(res.content) if res.success else (res.error or "")
            )

        entry = {
            "index": idx,
            "op": op,
            "ok": res.success,
            "detail": res.content if res.success else (res.error or "failed"),
        }
        trace.append(entry)
        if not res.success:
            failed_step = entry
            if stop_on_error:
                break

    vom_text = ""
    vom_meta: dict[str, Any] = {}
    screenshot_meta: dict[str, Any] = {}
    evidence_errors: list[str] = []
    try:
        async with asyncio.timeout_at(deadline):
            if loop.time() >= deadline:
                raise TimeoutError
            await session._internal.settler.settle(quiet_ms=80, cap_ms=2500)
            if return_mode != "none":
                obs = await session.observe(delta=(return_mode == "delta"))
                if obs.success:
                    vom_text = str(obs.content)
                    vom_meta = dict(obs.metadata or {})

            if capture_screenshot:
                try:
                    shot = await session.screenshot(
                        image_format="jpeg", quality=80, return_base64=True
                    )
                    if shot.success and shot.metadata:
                        screenshot_meta = dict(shot.metadata)
                    else:
                        evidence_errors.append(shot.error or "Screenshot unavailable")
                except (CDPSessionError, OSError) as exc:
                    evidence_errors.append(f"Screenshot failed: {exc}")
            if loop.time() >= deadline:
                raise TimeoutError
    except TimeoutError:
        evidence_errors.append("Batch timeout exceeded while collecting evidence")

    debug_snap = session._internal.debug.snapshot(since=debug_since).to_dict()
    observed_console_errors, observed_http_5xx = session._internal.debug.gate_counts()
    console_count = observed_console_errors - initial_console_errors
    http_5xx_count = observed_http_5xx - initial_http_5xx
    if fail_on_console_errors and console_count:
        evidence_errors.append(f"Console error gate failed ({console_count} error(s))")
    if fail_on_http_5xx and http_5xx_count:
        evidence_errors.append(f"HTTP 5xx gate failed ({http_5xx_count} response(s))")
    error = (
        str(failed_step.get("error") or failed_step.get("detail"))
        if failed_step is not None
        else ("; ".join(evidence_errors) or None)
    )
    status = "OK" if error is None else "FAILED"
    if failed_step is not None:
        status = f"FAILED at step {failed_step['index']}"
    elapsed_ms = int((time.monotonic() - start) * 1000)

    summary_lines = [
        f"Batch executed {len(trace)}/{len(steps)} step(s) in {elapsed_ms}ms ({status})"
    ]
    for row in trace:
        icon = "✓" if row["ok"] else "✗"
        detail = row.get("detail", row.get("error", ""))
        summary_lines.append(f"  {icon} [{row['index']}] {row['op']}: {detail}")
    summary_lines.extend(evidence_errors)
    if debug_snap["console_errors"]:
        summary_lines.append(
            f"Console errors ({len(debug_snap['console_errors'])}): "
            + "; ".join(e["text"][:100] for e in debug_snap["console_errors"][:3])
        )
    if debug_snap["failed_requests"]:
        summary_lines.append(
            f"Failed HTTP requests ({len(debug_snap['failed_requests'])}): "
            + "; ".join(
                f"{r['method']} {r['url'][:80]} -> {r['status'] or r['error_text']}"
                for r in debug_snap["failed_requests"][:3]
            )
        )
    if vom_text:
        summary_lines.append("")
        summary_lines.append(vom_text)

    content = "\n".join(summary_lines)
    return ToolResult(
        success=error is None,
        content=content,
        error=error,
        metrics=ActionMetrics(
            action="batch",
            duration_ms=elapsed_ms,
            dom_nodes_scanned=len(trace),
            estimated_tokens=len(content) // 4,
        ),
        metadata={
            "steps": trace,
            "vom": vom_meta,
            "debug": debug_snap,
            "gate_counts": {
                "console_errors": console_count,
                "http_5xx": http_5xx_count,
            },
            "screenshot": screenshot_meta,
        },
    )


async def _run_single_step(
    session: BrowserSession, op: str, step: dict[str, Any]
) -> ToolResult:
    if op == "navigate":
        return await session.navigate(str(step["url"]))
    if op == "click":
        return await session.click(
            ref=step.get("ref"),
            selector=step.get("selector"),
            x=step.get("x"),
            y=step.get("y"),
        )
    if op == "fill":
        return await session.fill(
            text=str(step.get("text", "")),
            ref=step.get("ref"),
            selector=step.get("selector"),
        )
    if op == "type":
        return await session.type(
            text=str(step.get("text", "")),
            ref=step.get("ref"),
            selector=step.get("selector"),
        )
    if op == "press":
        return await session.press(str(step["key"]))
    if op == "select":
        return await session.select(
            value=str(step["value"]),
            ref=step.get("ref"),
            selector=step.get("selector"),
        )
    if op == "scroll":
        return await session.scroll(
            direction=str(step.get("direction", "down")),
            amount=int(step.get("amount", 300)),
            ref=step.get("ref"),
        )
    if op == "hover":
        return await session.hover(str(step["ref"]))
    if op == "wait":
        return await session.wait(
            url_contains=step.get("url_contains"),
            text=step.get("text"),
            selector=step.get("selector"),
            timeout_ms=int(step.get("timeout_ms", 5000)),
        )
    if op == "eval_js":
        return await session.eval_js(str(step["expression"]))
    if op == "assert_text":
        return await _assert_contains(
            session, op, step, "text", "document.body ? document.body.innerText : ''"
        )
    if op == "assert_url":
        return await _assert_contains(session, op, step, "contains", "location.href")
    return ToolResult(
        success=False,
        content="",
        error=f"Unsupported batch step op: {op!r}",
        metrics=ActionMetrics(
            action="batch", duration_ms=0, dom_nodes_scanned=0, estimated_tokens=0
        ),
    )


async def _assert_contains(
    session: BrowserSession, op: str, step: dict[str, Any], key: str, expression: str
) -> ToolResult:
    expected = step.get(key)
    if not isinstance(expected, str) or not expected.strip():
        raise ValueError(f"{op} requires a non-empty {key!r} string")

    result = await session.eval_js(expression)
    if not result.success:
        return result
    actual = result.content
    if isinstance(actual, str) and actual.startswith('"'):
        try:
            actual = json.loads(actual)
        except ValueError:
            pass
    ok = isinstance(actual, str) and expected in actual
    return ToolResult(
        success=ok,
        content=f"{op}({expected!r}) -> {'PASS' if ok else 'FAIL'}",
        error=None if ok else f"{op} did not find {expected!r}",
        metrics=result.metrics,
    )
