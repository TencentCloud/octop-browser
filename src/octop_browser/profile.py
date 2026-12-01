"""Profile management for browser session persistence."""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from octop_browser.settings import settings as _settings

if TYPE_CHECKING:
    from octop_browser.settings import OctopSettings

logger = logging.getLogger(__name__)

# State file inside the profile dir that pins the page-level CDP target the
# *previous* octop-browser session attached to. CLI invocations are
# short-lived (one process per command) so without this file each new process
# would attach to whatever target Chrome happens to list first — which can be
# a stale ``about:blank`` tab rather than the one the user was driving.
_TARGET_STATE_FILE = ".octop-browser-target.json"
_PROFILE_PORTS_FILE = ".octop-browser-profiles.json"
_PROFILE_PORTS_LOCK_FILE = ".octop-browser-profiles.lock"

# Older alternate filenames, read as a fallback so an existing profile keeps
# its port assignment and target binding instead of re-attaching to a random tab.
_LEGACY_TARGET_STATE_FILE = ".harness-browser-target.json"
_LEGACY_PROFILE_PORTS_FILE = ".harness-browser-profiles.json"


@dataclass
class Profile:
    """A named browser profile backed by a Chrome user-data-dir."""

    name: str
    data_dir: Path
    cdp_port: int

    # ------------------------------------------------------------------
    # Cross-process target stickiness
    # ------------------------------------------------------------------

    @property
    def _target_state_path(self) -> Path:
        return self.data_dir / _TARGET_STATE_FILE

    def load_target(self) -> str | None:
        """Return the cached page-level CDP target id, or ``None``.

        Used by :func:`octop_browser.cdp.launcher.get_page_ws_url` to
        re-attach to the same tab across CLI invocations.
        """
        path = self._target_state_path
        if not path.is_file():
            legacy = self.data_dir / _LEGACY_TARGET_STATE_FILE
            if not legacy.is_file():
                return None
            path = legacy
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.debug("Could not read %s: %s", path, exc)
            return None
        target_id = payload.get("target_id")
        return target_id if isinstance(target_id, str) and target_id else None

    def save_target(self, target_id: str) -> None:
        """Persist the active page-level target id.

        Best-effort: any I/O error is swallowed (next attach falls back to
        the heuristic in ``get_page_ws_url``).
        """
        if not target_id:
            return
        path = self._target_state_path
        try:
            path.write_text(
                json.dumps({"target_id": target_id}),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.debug("Could not write %s: %s", path, exc)

    def clear_target(self) -> None:
        """Forget the cached target id (best-effort)."""
        path = self._target_state_path
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("Could not unlink %s: %s", path, exc)


class ProfileManager:
    """Creates and tracks browser profiles with stable CDP ports."""

    def __init__(
        self,
        base_dir: Path | None = None,
        settings: OctopSettings | None = None,
    ) -> None:
        """Create a manager.

        Args:
            base_dir: Root for profile user-data-dirs. Defaults to
                ``settings.profiles_dir``.
            settings: Settings used for port allocation. Defaults to the
                process-wide singleton. Pass an explicit object to keep a
                manager fully independent of the ambient environment —
                otherwise ``cdp_port_start`` would still come from the global
                settings even when ``base_dir`` is overridden.
        """
        cfg = settings or _settings
        self._settings = cfg
        self._base_dir = base_dir if base_dir is not None else cfg.profiles_dir
        self._profiles: dict[str, Profile] = {}

    @property
    def _ports_path(self) -> Path:
        return self._base_dir / _PROFILE_PORTS_FILE

    def _load_ports(self) -> dict[str, int]:
        path = self._ports_path
        if not path.is_file():
            legacy = self._base_dir / _LEGACY_PROFILE_PORTS_FILE
            if not legacy.is_file():
                return {}
            path = legacy
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.debug("Could not read %s: %s", path, exc)
            return {}
        if not isinstance(payload, dict):
            return {}
        ports: dict[str, int] = {}
        for key, value in payload.items():
            if isinstance(key, str) and isinstance(value, int):
                ports[key] = value
        return ports

    @contextmanager
    def _lock_ports(self) -> Iterator[None]:
        """Serialize port allocation and cleanup across processes."""
        self._base_dir.mkdir(parents=True, exist_ok=True)
        with (self._base_dir / _PROFILE_PORTS_LOCK_FILE).open("a+b") as lock:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                locking = getattr(msvcrt, "locking")
                lk_lock = getattr(msvcrt, "LK_LOCK")
                locking(lock.fileno(), lk_lock, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            # Closing the descriptor releases the lock on both platforms.
            yield

    def _save_ports(self, ports: dict[str, int]) -> None:
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._base_dir, delete=False
            ) as temp:
                temp_path = Path(temp.name)
                json.dump(ports, temp, sort_keys=True)
            temp_path.replace(self._ports_path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def _assign_port(self, name: str) -> int:
        ports = self._load_ports()
        existing = ports.get(name)
        if existing is not None:
            if any(other != name and port == existing for other, port in ports.items()):
                raise RuntimeError(
                    f"CDP port {existing} is assigned to multiple browser profiles"
                )
            return existing

        used_ports = set(ports.values())
        port = self._settings.cdp_port_start
        while port in used_ports:
            port += 1
        ports[name] = port
        self._save_ports(ports)
        return port

    def get_or_create(self, name: str) -> Profile:
        """Return an existing profile or create a new one."""
        with self._lock_ports():
            data_dir = self._base_dir / name
            data_dir.mkdir(parents=True, exist_ok=True)
            port = self._assign_port(name)
            profile = self._profiles.get(name)
            if profile is None or profile.cdp_port != port:
                profile = Profile(name=name, data_dir=data_dir, cdp_port=port)
                self._profiles[name] = profile
            return profile

    def list_profiles(self) -> list[Profile]:
        """Return all known profiles."""
        return list(self._profiles.values())

    def _port_is_free(self, port: int | None) -> bool:
        if port is None:
            return True
        try:
            with socket.create_connection(
                (self._settings.cdp_host, port), timeout=0.15
            ):
                return False
        except ConnectionRefusedError:
            return True
        except OSError as exc:
            logger.debug("Cannot confirm CDP port %d is free: %s", port, exc)
            return False

    @staticmethod
    def _remove_profile_dir(data_dir: Path) -> bool:
        try:
            shutil.rmtree(data_dir)
        except FileNotFoundError:
            return not data_dir.exists()
        except OSError as exc:
            logger.debug("Could not remove browser profile %s: %s", data_dir, exc)
            return False
        return not data_dir.exists()

    def delete(self, name: str) -> None:
        """Remove an inactive profile and release its port after deletion succeeds."""
        if (
            not name
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
            or Path(name).drive
        ):
            raise ValueError("Browser profile name must be a single path segment")
        with self._lock_ports():
            profile = self._profiles.get(name)
            data_dir = (
                profile.data_dir if profile is not None else self._base_dir / name
            )
            ports = self._load_ports()
            port = ports.get(name, profile.cdp_port if profile is not None else None)
            if not self._port_is_free(port) or not self._remove_profile_dir(data_dir):
                return
            self._profiles.pop(name, None)
            if ports.pop(name, None) is not None:
                self._save_ports(ports)

    def prune_stale(
        self,
        *,
        max_age_hours: float = 24.0,
        keep_names: set[str] | None = None,
        prefix: str = "wally-",
    ) -> int:
        """Remove old inactive profile directories and reclaim their CDP ports.

        Never touches profiles listed in ``keep_names``. Returns the number of
        profiles reclaimed.
        """
        if not self._base_dir.is_dir():
            return 0
        with self._lock_ports():
            keep = set(keep_names or ())
            cutoff = time.time() - max(max_age_hours, 0.0) * 3600.0
            ports = self._load_ports()
            ports_changed = False
            reclaimed = 0

            for child in list(self._base_dir.iterdir()):
                if not child.is_dir():
                    continue
                name = child.name
                if prefix and not name.startswith(prefix):
                    continue
                if name in keep:
                    continue
                try:
                    mtime = child.stat().st_mtime
                except OSError:
                    continue
                if mtime > cutoff:
                    continue
                profile = self._profiles.get(name)
                port = ports.get(
                    name, profile.cdp_port if profile is not None else None
                )
                if not self._port_is_free(port) or not self._remove_profile_dir(child):
                    continue
                self._profiles.pop(name, None)
                if name in ports:
                    ports.pop(name, None)
                    ports_changed = True
                reclaimed += 1

            # Also clean orphan port entries whose directories no longer exist.
            for name in list(ports):
                if prefix and not name.startswith(prefix):
                    continue
                if name in keep:
                    continue
                if not (self._base_dir / name).exists() and self._port_is_free(
                    ports[name]
                ):
                    self._profiles.pop(name, None)
                    ports.pop(name, None)
                    ports_changed = True

            if ports_changed:
                self._save_ports(ports)
            return reclaimed
