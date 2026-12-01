"""Event-driven page settlement: DOM quiet window + in-flight network tracking.

Replaces hardcoded blind sleeps (e.g. 250ms) and brittle ``Page.loadEventFired``
waits with a bounded quiet-window settler inspired by browser-use 1.0 ``ax.py``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from octop_browser.cdp.client import CDPClient

logger = logging.getLogger(__name__)

# Resource types that represent long-lived streams, media, or non-blocking
# cosmetic fetches — ignoring them prevents SSE/WebSocket/analytics from
# stalling settlement.
_IGNORED_RESOURCE_TYPES = frozenset(
    {"WebSocket", "EventSource", "Media", "Ping", "Font", "Image", "Other"}
)

# Ignore individual in-flight requests older than this threshold (likely
# long-polling or streaming endpoints).
_STALE_REQUEST_AGE_S = 2.0

_DOM_QUIET_JS = """
(function(quietMs, capMs) {
  return new Promise(function(resolve) {
    var root = document.documentElement || document.body;
    if (!root) {
      setTimeout(function() { resolve({settled: true, mutations: 0}); }, quietMs);
      return;
    }
    var done = false;
    var mutations = 0;
    var quietTimer = null;
    var capTimer = null;
    var observer = null;

    function finish(settled) {
      if (done) return;
      done = true;
      if (quietTimer) clearTimeout(quietTimer);
      if (capTimer) clearTimeout(capTimer);
      if (observer) {
        try { observer.disconnect(); } catch (e) {}
      }
      resolve({settled: settled, mutations: mutations});
    }

    function armQuiet() {
      if (quietTimer) clearTimeout(quietTimer);
      quietTimer = setTimeout(function() { finish(true); }, quietMs);
    }

    try {
      observer = new MutationObserver(function(records) {
        mutations += records.length;
        armQuiet();
      });
      observer.observe(root, {
        childList: true,
        subtree: true,
        attributes: true,
        characterData: true
      });
    } catch (e) {
      finish(true);
      return;
    }

    capTimer = setTimeout(function() { finish(false); }, capMs);
    armQuiet();
  });
})
"""


@dataclass(frozen=True)
class SettleResult:
    """Outcome of waiting for the page to reach a quiet state."""

    settled: bool
    elapsed_ms: int
    pending_requests: int
    mutations: int = 0


class PageSettler:
    """Tracks in-flight XHR/Fetch/Document requests and awaits DOM quiescence."""

    def __init__(self) -> None:
        self._inflight: dict[str, float] = {}
        self._client: CDPClient | None = None
        self._attached = False

    def attach(self, client: CDPClient) -> None:
        if self._attached and self._client is client:
            return
        self.detach()
        self._client = client
        client.on("Network.requestWillBeSent", self._on_request)
        client.on("Network.loadingFinished", self._on_finished)
        client.on("Network.loadingFailed", self._on_finished)
        client.on("Page.frameNavigated", self._on_navigated)
        self._attached = True

    def detach(self) -> None:
        if self._attached and self._client is not None:
            self._client.off("Network.requestWillBeSent", self._on_request)
            self._client.off("Network.loadingFinished", self._on_finished)
            self._client.off("Network.loadingFailed", self._on_finished)
            self._client.off("Page.frameNavigated", self._on_navigated)
        self._attached = False
        self._client = None
        self._inflight.clear()

    def _on_request(self, params: dict[str, Any]) -> None:
        rtype = str(params.get("type", ""))
        if rtype in _IGNORED_RESOURCE_TYPES:
            return
        req_id = params.get("requestId")
        if isinstance(req_id, str) and req_id:
            self._inflight[req_id] = time.monotonic()

    def _on_finished(self, params: dict[str, Any]) -> None:
        req_id = params.get("requestId")
        if isinstance(req_id, str):
            self._inflight.pop(req_id, None)

    def _on_navigated(self, params: dict[str, Any]) -> None:
        frame = params.get("frame")
        if isinstance(frame, dict) and not frame.get("parentId"):
            # Main-frame navigation: purge stale pre-navigation request IDs.
            self._inflight.clear()

    def active_request_count(self) -> int:
        now = time.monotonic()
        stale = [
            rid
            for rid, started in self._inflight.items()
            if now - started > _STALE_REQUEST_AGE_S
        ]
        for rid in stale:
            self._inflight.pop(rid, None)
        return len(self._inflight)

    async def settle(
        self,
        *,
        quiet_ms: int = 80,
        cap_ms: int = 3000,
    ) -> SettleResult:
        """Wait until DOM mutations and active XHR/Fetch requests go quiet.

        Always returns within ``cap_ms`` (hard ceiling) and never raises if the
        execution context is destroyed mid-navigation.
        """
        start = time.monotonic()
        deadline = start + max(cap_ms, quiet_ms) / 1000.0
        total_mutations = 0

        if self._client is None:
            await asyncio.sleep(min(quiet_ms, cap_ms) / 1000.0)
            return SettleResult(
                settled=True,
                elapsed_ms=int((time.monotonic() - start) * 1000),
                pending_requests=0,
            )

        while True:
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                return SettleResult(
                    settled=False,
                    elapsed_ms=int((time.monotonic() - start) * 1000),
                    pending_requests=self.active_request_count(),
                    mutations=total_mutations,
                )

            # 1. Wait briefly for active XHR/Fetch requests to drain (bounded).
            if self.active_request_count() > 0:
                await asyncio.sleep(min(0.05, remaining_ms / 1000.0))
                continue

            # 2. Await DOM quiet window in the page (bounded by remaining_ms).
            probe_cap = max(min(remaining_ms, cap_ms), quiet_ms)
            expr = f"({_DOM_QUIET_JS})({int(quiet_ms)}, {int(probe_cap)})"
            try:
                res = await self._client.send(
                    "Runtime.evaluate",
                    {
                        "expression": expr,
                        "awaitPromise": True,
                        "returnByValue": True,
                    },
                    timeout=max(probe_cap / 1000.0 + 1.0, 2.0),
                )
                val = res.get("result", {}).get("value")
                if isinstance(val, dict):
                    total_mutations += int(val.get("mutations", 0))
                    dom_settled = bool(val.get("settled", True))
                else:
                    dom_settled = True
            except Exception:  # noqa: BLE001  # pylint: disable=broad-except
                # Likely mid-navigation context reset; retry until deadline.
                logger.debug("settle DOM probe transient error", exc_info=True)
                await asyncio.sleep(min(0.08, max(0.0, deadline - time.monotonic())))
                continue

            # Re-check network after DOM settled; if quiet too, we are done!
            pending = self.active_request_count()
            if dom_settled and pending == 0:
                return SettleResult(
                    settled=True,
                    elapsed_ms=int((time.monotonic() - start) * 1000),
                    pending_requests=0,
                    mutations=total_mutations,
                )
            if time.monotonic() >= deadline:
                return SettleResult(
                    settled=False,
                    elapsed_ms=int((time.monotonic() - start) * 1000),
                    pending_requests=pending,
                    mutations=total_mutations,
                )
