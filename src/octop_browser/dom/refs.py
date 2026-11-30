"""Ref-to-node_id cache with backendNodeId & cross-process persistence."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RefEntry:
    """Rich metadata backing a short interactive ref (e.g. ``e1`` or ``btn_0``)."""

    ref: str
    node_id: int = 0
    backend_node_id: int = 0
    role: str = ""
    name: str = ""
    tag: str = ""
    frame_id: str = ""
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)
    selector_hint: str = ""
    fingerprint: str = ""


class RefCache:
    """Maps short ref strings (e.g. 'btn_1', 'e1') to CDP node & backend IDs.

    The cache is invalidated after any cross-document navigation.
    """

    def __init__(self) -> None:
        self._refs: dict[str, int] = {}
        self._entries: dict[str, RefEntry] = {}

    def store(self, ref: str, node_id: int) -> None:
        """Register a ref → node_id mapping."""
        self._refs[ref] = node_id
        existing = self._entries.get(ref)
        if existing is None or existing.node_id != node_id:
            self._entries[ref] = RefEntry(ref=ref, node_id=node_id)

    def store_entry(self, entry: RefEntry) -> None:
        """Register a full RefEntry (supports both node_id and backend_node_id)."""
        self._entries[entry.ref] = entry
        if entry.node_id:
            self._refs[entry.ref] = entry.node_id
        elif entry.backend_node_id:
            self._refs[entry.ref] = entry.backend_node_id

    def lookup(self, ref: str) -> int | None:
        """Return the node_id for a ref, or None if not found."""
        return self._refs.get(ref)

    def lookup_entry(self, ref: str) -> RefEntry | None:
        """Return rich RefEntry metadata for a ref, or None."""
        return self._entries.get(ref)

    def lookup_backend_id(self, ref: str) -> int | None:
        """Return the stable backendNodeId for a ref, if known."""
        entry = self._entries.get(ref)
        if entry is not None and entry.backend_node_id > 0:
            return entry.backend_node_id
        return None

    def discard(self, ref: str) -> None:
        """Remove one ref without invalidating the rest of the document."""
        self._refs.pop(ref, None)
        self._entries.pop(ref, None)

    def invalidate(self) -> None:
        """Clear all refs (called after navigation)."""
        self._refs.clear()
        self._entries.clear()

    def all_refs(self) -> dict[str, int]:
        """Return a copy of all current mappings."""
        return dict(self._refs)

    def all_entries(self) -> dict[str, RefEntry]:
        """Return a copy of all rich RefEntry records."""
        return dict(self._entries)

    def save_to_file(self, path: Path) -> None:
        """Persist current ref entries so subsequent CLI processes can resolve them."""
        payload: dict[str, Any] = {
            "entries": {k: asdict(v) for k, v in self._entries.items()}
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def load_from_file(self, path: Path) -> int:
        """Restore persisted ref entries from disk. Returns number loaded."""
        if not path.exists():
            return 0
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        entries = raw.get("entries")
        if not isinstance(entries, dict):
            return 0
        count = 0
        for ref, data in entries.items():
            if not isinstance(data, dict):
                continue
            bounds_raw = data.get("bounds") or (0, 0, 0, 0)
            bounds = (
                int(bounds_raw[0]),
                int(bounds_raw[1]),
                int(bounds_raw[2]),
                int(bounds_raw[3]),
            )
            entry = RefEntry(
                ref=str(data.get("ref", ref)),
                node_id=int(data.get("node_id", 0)),
                backend_node_id=int(data.get("backend_node_id", 0)),
                role=str(data.get("role", "")),
                name=str(data.get("name", "")),
                tag=str(data.get("tag", "")),
                frame_id=str(data.get("frame_id", "")),
                bounds=bounds,
                selector_hint=str(data.get("selector_hint", "")),
                fingerprint=str(data.get("fingerprint", "")),
            )
            self.store_entry(entry)
            count += 1
        return count
