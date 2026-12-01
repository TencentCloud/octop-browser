"""StorageState (cookies + localStorage) export/import & login-wall detection."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

if TYPE_CHECKING:
    from octop_browser.cdp.client import CDPClient

logger = logging.getLogger(__name__)

_LOGIN_URL_RE = re.compile(
    r"/(login|signin|sign-in|sign_in|sso|oauth|auth|cas/login|passport)\b",
    re.IGNORECASE,
)
_LOGIN_TEXT_RE = re.compile(
    r"(sign\s*in|log\s*in|扫码登录|账号登录|统一身份认证|单点登录|请输入密码|验证码|captcha|verify\s+you\s+are\s+human)",
    re.IGNORECASE,
)


@dataclass
class OriginStorage:
    """localStorage snapshot for one origin (Playwright storageState compatible)."""

    origin: str
    # Field name kept as Playwright storageState-compatible key (N815).
    localStorage: list[dict[str, str]] = field(default_factory=list)  # noqa: N815


@dataclass
class StorageState:
    """Portable browser authentication state (cookies + per-origin localStorage)."""

    cookies: list[dict[str, Any]] = field(default_factory=list)
    origins: list[OriginStorage] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cookies": list(self.cookies),
            "origins": [asdict(o) for o in self.origins],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StorageState":
        cookies = [c for c in (data.get("cookies") or []) if isinstance(c, dict)]
        origins: list[OriginStorage] = []
        for item in data.get("origins") or []:
            if not isinstance(item, dict) or not item.get("origin"):
                continue
            ls = [
                {"name": str(kv["name"]), "value": str(kv.get("value", ""))}
                for kv in (item.get("localStorage") or [])
                if isinstance(kv, dict) and "name" in kv
            ]
            origins.append(OriginStorage(origin=str(item["origin"]), localStorage=ls))
        return cls(cookies=cookies, origins=origins)


async def export_storage_state(
    client: CDPClient,
    *,
    origins: list[str] | None = None,
) -> StorageState:
    """Export all cookies and current-page localStorage via CDP."""
    cookies: list[dict[str, Any]] = []
    try:
        resp = await client.send("Network.getAllCookies", {}, timeout=5.0)
        raw_cookies = resp.get("cookies") or []
        if origins:
            allowed_hosts = {
                urlparse(o).hostname for o in origins if urlparse(o).hostname
            }
            cookies = [
                c
                for c in raw_cookies
                if isinstance(c, dict)
                and any(
                    str(c.get("domain", "")).lstrip(".").endswith(h)
                    or h.endswith(str(c.get("domain", "")).lstrip("."))
                    for h in allowed_hosts
                    if h
                )
            ]
        else:
            cookies = [c for c in raw_cookies if isinstance(c, dict)]
    except Exception:  # noqa: BLE001  # pylint: disable=broad-except
        logger.debug("Network.getAllCookies failed", exc_info=True)

    origin_entries: list[OriginStorage] = []
    try:
        ls_resp = await client.send(
            "Runtime.evaluate",
            {
                "expression": (
                    "(function(){"
                    " if (!location.origin || location.origin === 'null') return null;"
                    " var items = [];"
                    " try {"
                    "   for (var i = 0; i < localStorage.length; i++) {"
                    "     var k = localStorage.key(i);"
                    "     if (k !== null) items.push({name: k, "
                    "value: String(localStorage.getItem(k) || '')});"
                    "   }"
                    " } catch (e) { return null; }"
                    " return {origin: location.origin, localStorage: items};"
                    "})()"
                ),
                "returnByValue": True,
            },
            timeout=4.0,
        )
        val = ls_resp.get("result", {}).get("value")
        if isinstance(val, dict) and val.get("origin"):
            origin_entries.append(
                OriginStorage(
                    origin=str(val["origin"]),
                    localStorage=list(val.get("localStorage") or []),
                )
            )
    except Exception:  # noqa: BLE001  # pylint: disable=broad-except
        logger.debug("Exporting localStorage failed", exc_info=True)

    return StorageState(cookies=cookies, origins=origin_entries)


async def import_storage_state(
    client: CDPClient,
    state: StorageState | dict[str, Any],
) -> dict[str, int]:
    """Inject cookies and pre-document localStorage into the active browser session."""
    parsed = state if isinstance(state, StorageState) else StorageState.from_dict(state)
    cookies_injected = 0
    if parsed.cookies:
        sanitized: list[dict[str, Any]] = []
        for c in parsed.cookies:
            item: dict[str, Any] = {
                "name": str(c.get("name", "")),
                "value": str(c.get("value", "")),
            }
            if not item["name"]:
                continue
            for field_name in (
                "url",
                "domain",
                "path",
                "secure",
                "httpOnly",
                "sameSite",
                "expires",
            ):
                if field_name in c and c[field_name] is not None:
                    item[field_name] = c[field_name]
            sanitized.append(item)
        if sanitized:
            await client.send("Network.setCookies", {"cookies": sanitized}, timeout=5.0)
            cookies_injected = len(sanitized)

    origins_injected = 0
    if parsed.origins:
        origin_map = {
            o.origin: {kv["name"]: kv["value"] for kv in o.localStorage}
            for o in parsed.origins
            if o.localStorage
        }
        if origin_map:
            script = (
                "(function(map){"
                " try {"
                "   var kv = map[location.origin];"
                "   if (!kv) return;"
                "   Object.keys(kv).forEach(function(k){ "
                "localStorage.setItem(k, kv[k]); });"
                " } catch (e) {}"
                "})(" + json.dumps(origin_map, ensure_ascii=False) + ");"
            )
            await client.send(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": script},
                timeout=4.0,
            )
            # Also apply immediately if already on a matching origin.
            try:
                await client.send(
                    "Runtime.evaluate", {"expression": script}, timeout=3.0
                )
            except Exception:  # noqa: BLE001  # pylint: disable=broad-except
                pass
            origins_injected = len(origin_map)

    return {"cookies": cookies_injected, "origins": origins_injected}


def detect_login_wall(
    *,
    url: str,
    title: str = "",
    body_text: str = "",
    elements: list[Any] | None = None,
    http_statuses: list[int] | None = None,
) -> tuple[bool, str]:
    """Heuristically detect whether the browser landed on a login/SSO/CAPTCHA wall."""
    if http_statuses and 401 in http_statuses:
        return True, "HTTP 401 Unauthorized observed"
    if _LOGIN_URL_RE.search(url or ""):
        return True, f"Redirected to auth URL: {url}"
    has_password_input = False
    for el in elements or []:
        role = (
            getattr(el, "role", "") if not isinstance(el, dict) else el.get("role", "")
        )
        if role == "input:password":
            has_password_input = True
            break
    if has_password_input:
        return True, "Password input detected on page"
    combined = f"{title}\n{body_text[:400]}"
    if _LOGIN_TEXT_RE.search(combined) and len(body_text) < 600:
        return True, "Login/verification prompt detected on page"
    return False, ""
