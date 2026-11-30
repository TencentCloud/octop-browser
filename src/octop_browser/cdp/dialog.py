"""JavaScript dialog guard: prevents alert/confirm/prompt from freezing CDP."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from octop_browser.cdp.client import CDPClient

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DialogRecord:
    """Snapshot of a JavaScript dialog observed on the page."""

    dialog_type: str
    message: str
    url: str
    default_prompt: str
    opened_at: float
    handled: bool = False
    accepted: bool = False


class DialogGuard:
    """Listens to ``Page.javascriptDialogOpening`` so dialogs never deadlock CDP.

    Inspired by browser-use 1.0's dialog race protection:
    - When ``auto_handle=True``, dialogs are immediately dismissed or
      accepted via ``Page.handleJavaScriptDialog`` and recorded in a bounded
      ring buffer so the agent still knows what happened.
    - When ``auto_handle=False`` (default), ``opened_event`` is set so in-flight CDP
      commands can fail fast (~2s) instead of hanging until the 30s CDP timeout.
    """

    def __init__(
        self,
        *,
        auto_handle: bool = False,
        default_accept: bool = False,
        max_history: int = 50,
    ) -> None:
        self.auto_handle = auto_handle
        self.default_accept = default_accept
        self._history: deque[DialogRecord] = deque(maxlen=max_history)
        self._pending: DialogRecord | None = None
        self._opened_event: asyncio.Event = asyncio.Event()
        self._client: CDPClient | None = None
        self._attached = False

    def attach(self, client: CDPClient) -> None:
        if self._attached and self._client is client:
            return
        self.detach()
        self._client = client
        client.on("Page.javascriptDialogOpening", self._on_opening)
        client.on("Page.javascriptDialogClosed", self._on_closed)
        self._attached = True

    def detach(self) -> None:
        if self._attached and self._client is not None:
            self._client.off("Page.javascriptDialogOpening", self._on_opening)
            self._client.off("Page.javascriptDialogClosed", self._on_closed)
        self._attached = False
        self._client = None
        self._pending = None
        self._opened_event.clear()

    @property
    def pending(self) -> DialogRecord | None:
        return self._pending

    @property
    def opened_event(self) -> asyncio.Event:
        return self._opened_event

    def history(self, *, since: float = 0.0) -> list[DialogRecord]:
        if since <= 0:
            return list(self._history)
        return [d for d in self._history if d.opened_at >= since]

    def clear_history(self) -> None:
        self._history.clear()

    def _on_opening(self, params: dict[str, Any]) -> None:
        dialog_type = str(params.get("type", "alert"))
        message = str(params.get("message", ""))
        url = str(params.get("url", ""))
        default_prompt = str(params.get("defaultPrompt", ""))
        rec = DialogRecord(
            dialog_type=dialog_type,
            message=message,
            url=url,
            default_prompt=default_prompt,
            opened_at=time.time(),
            handled=False,
            accepted=False,
        )
        self._pending = rec
        self._opened_event.set()
        logger.info("JS dialog opened (%s): %s", dialog_type, message[:120])
        if self.auto_handle and self._client is not None:
            asyncio.create_task(self._auto_dismiss(self._client, rec))
        else:
            self._history.append(rec)

    def _on_closed(self, _params: dict[str, Any]) -> None:
        self._pending = None
        self._opened_event.clear()

    async def _auto_dismiss(self, client: CDPClient, rec: DialogRecord) -> None:
        if self._client is not client or self._pending is not rec:
            return
        accept = self.default_accept
        if rec.dialog_type == "beforeunload":
            accept = True
        handled = False
        try:
            await client.send(
                "Page.handleJavaScriptDialog",
                {"accept": accept, "promptText": rec.default_prompt or ""},
                track_activity=False,
                timeout=3.0,
            )
            handled = True
        except Exception:  # noqa: BLE001  # pylint: disable=broad-except
            logger.debug("Auto-handling JS dialog failed", exc_info=True)
        final = DialogRecord(
            dialog_type=rec.dialog_type,
            message=rec.message,
            url=rec.url,
            default_prompt=rec.default_prompt,
            opened_at=rec.opened_at,
            handled=handled,
            accepted=accept if handled else False,
        )
        self._history.append(final)
        if handled and self._pending is rec:
            self._pending = None
            self._opened_event.clear()

    async def handle_pending(
        self, *, accept: bool = True, prompt_text: str = ""
    ) -> bool:
        """Manually accept or dismiss the currently open JS dialog."""
        if self._client is None or self._pending is None:
            return False
        rec = self._pending
        await self._client.send(
            "Page.handleJavaScriptDialog",
            {"accept": accept, "promptText": prompt_text},
            timeout=3.0,
        )
        self._history.append(
            DialogRecord(
                dialog_type=rec.dialog_type,
                message=rec.message,
                url=rec.url,
                default_prompt=rec.default_prompt,
                opened_at=rec.opened_at,
                handled=True,
                accepted=accept,
            )
        )
        self._pending = None
        self._opened_event.clear()
        return True
