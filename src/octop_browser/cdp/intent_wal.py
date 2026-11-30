"""Write-Ahead Intent Ledger (inspired by BrowserSkill IntentWal).

Tracks commit-like mutating actions (``DISPATCHED -> SETTLED | UNKNOWN``) so an
agent never blindly retries a form submit / delete after a timeout or disconnect
without first reconciling page & network state.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Literal

IntentStatus = Literal["DISPATCHED", "SETTLED", "UNKNOWN"]


@dataclass
class IntentEntry:
    """Single mutating browser intent."""

    intent_id: str
    action: str
    target: str
    status: IntentStatus
    started_at: float
    finished_at: float = 0.0
    detail: str = ""


class IntentWalError(RuntimeError):
    """Raised when a mutating action is blocked by an unreconciled UNKNOWN intent."""


class IntentWal:
    """In-memory write-ahead ledger for commit-level browser actions."""

    def __init__(self, *, max_entries: int = 100) -> None:
        self._entries: list[IntentEntry] = []
        self._max_entries = max_entries

    def pending_unknown(self) -> IntentEntry | None:
        for entry in reversed(self._entries):
            if entry.status == "UNKNOWN":
                return entry
        return None

    def begin(self, action: str, target: str) -> IntentEntry:
        """Start a commit only when the previous commit outcome is known."""
        blocker = next(
            (e for e in reversed(self._entries) if e.status != "SETTLED"),
            None,
        )
        if blocker is not None:
            raise IntentWalError(
                f"Blocked mutating action '{action}': previous commit intent "
                f"'{blocker.action}' ({blocker.target}, id={blocker.intent_id}) "
                f"is {blocker.status}. Verify its outcome and reconcile "
                "explicitly before retrying."
            )
        entry = IntentEntry(
            intent_id=uuid.uuid4().hex[:10],
            action=action,
            target=target,
            status="DISPATCHED",
            started_at=time.time(),
        )
        self._entries.append(entry)
        if len(self._entries) > self._max_entries:
            self._entries = self._entries[-self._max_entries :]
        return entry

    def settle(self, entry: IntentEntry, detail: str = "") -> None:
        entry.status = "SETTLED"
        entry.finished_at = time.time()
        entry.detail = detail

    def mark_unknown(self, entry: IntentEntry, detail: str = "") -> None:
        entry.status = "UNKNOWN"
        entry.finished_at = time.time()
        entry.detail = detail

    def reconcile(self, detail: str = "explicitly reconciled") -> int:
        """Mark all UNKNOWN intents as SETTLED after observing current page state."""
        count = 0
        for entry in self._entries:
            if entry.status == "UNKNOWN":
                entry.status = "SETTLED"
                entry.finished_at = time.time()
                entry.detail = detail
                count += 1
        return count

    def history(self) -> list[IntentEntry]:
        return list(self._entries)
