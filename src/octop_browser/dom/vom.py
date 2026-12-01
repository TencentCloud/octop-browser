"""Visual Object Model (VOM) perception + delta snapshots.

Fuses BrowserSkill's VOM (visibility filtering, modal/mask occlusion layering,
custom widget recovery, compact token-budgeted tree, delta patching) with
browser-use 1.0's fast AX/visibility probe and head+tail truncation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from octop_browser.cdp.client import CDPSessionError
from octop_browser.dom.refs import RefCache, RefEntry

if TYPE_CHECKING:
    from octop_browser.cdp.client import CDPClient

logger = logging.getLogger(__name__)

VOMKind = Literal["full", "delta", "unchanged"]

# Single fast in-page probe covering light DOM + open shadow roots:
# - Visibility filtering (checkVisibility + zero-rect check)
# - Top-most modal / dialog detection (occluding background layer)
# - Custom clickable widget recovery (cursor:pointer, onclick, tabindex, contenteditable)
# - Hidden styled input[type=file] surfacing
# - Live input/textarea/select value & checked state extraction
# - Clean visible body excerpt & scroll metrics
_VOM_PROBE_JS = r"""
(function() {
  var vw = window.innerWidth || document.documentElement.clientWidth || 1440;
  var vh = window.innerHeight || document.documentElement.clientHeight || 900;
  var scrollY = window.scrollY || window.pageYOffset || 0;
  var docEl = document.documentElement || document.body;
  var maxScrollY = docEl ? Math.max(0, (docEl.scrollHeight || 0) - vh) : 0;

  var INTERACTIVE_TAGS = {
    A: 1, BUTTON: 1, INPUT: 1, SELECT: 1, TEXTAREA: 1, SUMMARY: 1
  };
  var INTERACTIVE_ROLES = {
    button: 1, link: 1, textbox: 1, searchbox: 1, combobox: 1,
    checkbox: 1, radio: 1, switch: 1, tab: 1, menuitem: 1,
    option: 1, slider: 1, spinbutton: 1
  };

  function isVisible(el, style) {
    if (!el || !style) return false;
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    if (parseFloat(style.opacity || '1') <= 0.01) return false;
    if (typeof el.checkVisibility === 'function') {
      try {
        if (!el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) {
          return false;
        }
      } catch (e) {}
    }
    var r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  }

  function findActiveModal() {
    var candidates = [];
    var nodes = document.querySelectorAll(
      'dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]'
    );
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      var st = window.getComputedStyle(el);
      if (!isVisible(el, st)) continue;
      var z = parseInt(st.zIndex, 10);
      candidates.push({el: el, z: isNaN(z) ? 0 : z, idx: i});
    }
    if (!candidates.length) return null;
    candidates.sort(function(a, b) { return (b.z - a.z) || (b.idx - a.idx); });
    return candidates[0].el;
  }

  var activeModal = findActiveModal();

  function cleanText(s, limit) {
    if (!s) return '';
    return String(s).replace(/\s+/g, ' ').trim().slice(0, limit || 120);
  }

  function labelForInput(el) {
    var aria = el.getAttribute('aria-label');
    if (aria) return cleanText(aria, 80);
    var labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) {
      var parts = labelledBy.split(/\s+/).map(function(id) {
        var ref = document.getElementById(id);
        return ref ? cleanText(ref.innerText || ref.textContent, 60) : '';
      }).filter(Boolean);
      if (parts.length) return parts.join(' ').slice(0, 80);
    }
    if (el.id) {
      try {
        var lbl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
        if (lbl) return cleanText(lbl.innerText || lbl.textContent, 80);
      } catch (e) {}
    }
    var parentLbl = el.closest && el.closest('label');
    if (parentLbl) return cleanText(parentLbl.innerText || parentLbl.textContent, 80);
    return cleanText(el.getAttribute('placeholder') || el.getAttribute('title') || el.name || '', 80);
  }

  function selectorHint(el) {
    var tag = el.tagName.toLowerCase();
    var tid = el.getAttribute('data-testid') || el.getAttribute('data-test') || el.getAttribute('data-cy');
    if (tid) return '[data-testid="' + tid.replace(/"/g, '\\"') + '"]';
    if (el.id) return '#' + el.id;
    if (el.getAttribute('name')) return tag + '[name="' + el.getAttribute('name').replace(/"/g, '\\"') + '"]';
    if (el.getAttribute('aria-label')) return tag + '[aria-label="' + el.getAttribute('aria-label').replace(/"/g, '\\"') + '"]';
    return tag;
  }

  var results = [];
  var seen = new Set();
  var MAX_ELEMENTS = 180;

  function isCustomClickable(el, style, tag) {
    if (el.getAttribute('onclick')) return true;
    if (el.isContentEditable) return true;
    var tabIdx = el.getAttribute('tabindex');
    if (tabIdx !== null && tabIdx !== '-1') return true;
    if (style.cursor === 'pointer' && (tag === 'DIV' || tag === 'SPAN' || tag === 'LI' || tag === 'LABEL')) {
      var txt = cleanText(el.innerText || el.textContent, 80);
      if (txt && el.children.length <= 3) return true;
    }
    return false;
  }

  function hasInteractiveAncestor(el) {
    var p = el.parentElement;
    while (p && p !== document.body) {
      if (seen.has(p)) return true;
      p = p.parentElement;
    }
    return false;
  }

  function walk(root, inModal) {
    if (!root || results.length >= MAX_ELEMENTS) return;
    var children = root.children || [];
    for (var i = 0; i < children.length; i++) {
      if (results.length >= MAX_ELEMENTS) break;
      var el = children[i];
      var tag = el.tagName;
      if (!tag) continue;
      if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'META' || tag === 'LINK' || tag === 'SVG') {
        continue;
      }

      var nowInModal = inModal || (activeModal !== null && el === activeModal);
      var style = window.getComputedStyle(el);
      var isFileInput = (tag === 'INPUT' && (el.type || '').toLowerCase() === 'file');
      var vis = isFileInput ? true : isVisible(el, style);
      if (!vis) continue;

      var role = (el.getAttribute('role') || '').toLowerCase();
      var nativeInteractive = !!INTERACTIVE_TAGS[tag] || !!INTERACTIVE_ROLES[role];
      if (tag === 'A' && !el.getAttribute('href') && !el.getAttribute('onclick') && style.cursor !== 'pointer') {
        nativeInteractive = false;
      }
      var customInteractive = !nativeInteractive && isCustomClickable(el, style, tag);

      if ((nativeInteractive || customInteractive) && !(customInteractive && hasInteractiveAncestor(el))) {
        var r = el.getBoundingClientRect();
        var layer = nowInModal ? 'modal' : 'page';
        var occluded = (activeModal !== null && !nowInModal);

        // Assign a temporary marker attribute for fast backendNodeId resolution
        var idx = results.length;
        el.setAttribute('data-octop-vom-idx', String(idx));

        var name = '';
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') {
          name = labelForInput(el);
        } else {
          name = cleanText(
            el.getAttribute('aria-label') || el.innerText || el.textContent || el.getAttribute('title') || '',
            100
          );
        }

        var value = '';
        var states = [];
        if (el === document.activeElement) states.push('focused');
        if (el.disabled || el.getAttribute('aria-disabled') === 'true') states.push('disabled');
        if (el.getAttribute('aria-expanded') === 'true') states.push('expanded');
        if (el.getAttribute('aria-selected') === 'true') states.push('selected');

        if (tag === 'INPUT') {
          var itype = (el.type || 'text').toLowerCase();
          if (itype === 'checkbox' || itype === 'radio') {
            if (el.checked) states.push('checked');
          } else if (itype === 'password') {
            value = el.value ? '••••' : '';
          } else if (itype !== 'file') {
            value = cleanText(el.value, 80);
          }
          if (!role) role = itype === 'submit' ? 'button' : ('input:' + itype);
        } else if (tag === 'TEXTAREA') {
          value = cleanText(el.value, 80);
          if (!role) role = 'textarea';
        } else if (tag === 'SELECT') {
          var opt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
          value = opt ? cleanText(opt.text || opt.value, 60) : cleanText(el.value, 60);
          if (!role) role = 'select';
        } else if (!role) {
          role = tag === 'A' ? 'link' : (tag === 'BUTTON' ? 'button' : (el.isContentEditable ? 'textbox' : 'clickable'));
        }

        seen.add(el);
        results.push({
          idx: idx,
          tag: tag.toLowerCase(),
          role: role,
          name: name,
          value: value,
          states: states,
          layer: layer,
          occluded: occluded,
          selector: selectorHint(el),
          bounds: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
          inViewport: (r.bottom >= 0 && r.top <= vh && r.right >= 0 && r.left <= vw)
        });
      }

      if (el.shadowRoot) {
        walk(el.shadowRoot, nowInModal);
      }
      walk(el, nowInModal);
    }
  }

  if (document.body) {
    walk(document.body, false);
  }

  var textRoot = activeModal || document.body;
  var bodyText = textRoot ? cleanText(textRoot.innerText || '', 1200) : '';

  return {
    url: location.href,
    title: document.title || '',
    viewport: [vw, vh],
    scrollY: Math.round(scrollY),
    maxScrollY: Math.round(maxScrollY),
    hasModal: activeModal !== null,
    bodyText: bodyText,
    elements: results
  };
})()
"""


@dataclass(frozen=True)
class VOMElement:
    """One actionable element in the Visual Object Model."""

    ref: str
    tag: str
    role: str
    name: str
    value: str = ""
    states: tuple[str, ...] = ()
    layer: Literal["page", "modal"] = "page"
    occluded: bool = False
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)
    in_viewport: bool = True
    node_id: int = 0
    backend_node_id: int = 0
    selector_hint: str = ""
    is_new: bool = False

    def fingerprint(self) -> str:
        return f"{self.layer}|{self.role}|{self.name}|{self.selector_hint}"

    def format_line(self) -> str:
        marker = "*" if self.is_new else " "
        parts = [f"{marker}[{self.ref}] {self.role}"]
        if self.name:
            parts.append(json.dumps(self.name, ensure_ascii=False))
        if self.value:
            parts.append(f"= {json.dumps(self.value, ensure_ascii=False)}")
        if self.states:
            parts.append("[" + ",".join(self.states) + "]")
        if not self.in_viewport:
            parts.append("(offscreen)")
        return " ".join(parts)


@dataclass(frozen=True)
class VOMSnapshot:
    """Compact, token-budgeted Visual Object Model snapshot."""

    url: str
    title: str
    kind: VOMKind
    text: str
    digest: str
    elements: list[VOMElement] = field(default_factory=list)
    has_modal: bool = False
    scroll_y: int = 0
    max_scroll_y: int = 0
    body_text: str = ""
    truncated: bool = False


def _truncate_head_tail(text: str, max_chars: int) -> tuple[str, bool]:
    """Keep 80% head + 20% tail so bottom modal/form Submit buttons survive."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    head_len = int(max_chars * 0.8)
    tail_len = max(max_chars - head_len - 40, 80)
    omitted = len(text) - head_len - tail_len
    trimmed = (
        text[:head_len].rstrip()
        + f"\n... ({omitted} chars omitted) ...\n"
        + text[-tail_len:].lstrip()
    )
    return trimmed, True


def _extract_ax_names(ax_resp: dict[str, Any]) -> dict[int, tuple[str, str]]:
    """Map backendDOMNodeId -> (ax_role, ax_name) from Accessibility.getFullAXTree."""
    mapping: dict[int, tuple[str, str]] = {}
    for node in ax_resp.get("nodes", []):
        if node.get("ignored"):
            continue
        backend_id = node.get("backendDOMNodeId")
        if not isinstance(backend_id, int) or backend_id <= 0:
            continue
        role_val = node.get("role", {}).get("value", "")
        name_val = node.get("name", {}).get("value", "")
        if role_val or name_val:
            mapping[backend_id] = (str(role_val), str(name_val).strip())
    return mapping


class VOMTracker:
    """Captures VOM snapshots and computes compact delta patches across turns."""

    def __init__(self) -> None:
        self._last_url: str = ""
        self._last_digest: str = ""
        self._last_lines: list[str] = []
        self._last_fingerprints: set[str] = set()
        self._refs_by_backend_id: dict[int, str] = {}
        self._active_refs: set[str] = set()
        self._next_ref = 1
        self._document_generation = 0
        self._capture_lock = asyncio.Lock()

    def reset(self) -> None:
        self._last_url = ""
        self._last_digest = ""
        self._last_lines = []
        self._last_fingerprints = set()
        self._refs_by_backend_id.clear()
        self._active_refs.clear()
        self._document_generation += 1

    async def capture(
        self,
        client: CDPClient,
        ref_cache: RefCache,
        *,
        delta: bool = False,
        max_chars: int = 3500,
        include_occluded: bool = False,
    ) -> VOMSnapshot:
        """Capture VOM using parallel AXTree + in-page visibility/layer probe."""

        async with self._capture_lock:
            document_generation = self._document_generation
            data, ax_resp = await self._probe(client)
            raw_elements = data.get("elements") or []
            idx_to_ids = await self._resolve_node_ids(client, len(raw_elements))
            await self._cleanup_markers(client)
            if document_generation != self._document_generation:
                raise CDPSessionError(
                    "Document changed during observation. Observe again."
                )

        url = str(data.get("url", ""))
        title = str(data.get("title", ""))
        has_modal = bool(data.get("hasModal", False))
        scroll_y = int(data.get("scrollY", 0))
        max_scroll_y = int(data.get("maxScrollY", 0))
        body_text = str(data.get("bodyText", ""))
        ax_names = _extract_ax_names(ax_resp)

        # Build VOM elements; if a modal is open, prioritize modal elements first
        # and suppress occluded background elements unless explicitly requested.
        elements: list[VOMElement] = []
        current_refs: set[str] = set()
        refs_by_backend_id: dict[int, str] = {}
        new_fingerprints: set[str] = set()

        ordered = sorted(
            raw_elements,
            key=lambda item: (
                0 if item.get("layer") == "modal" else 1,
                item.get("idx", 0),
            ),
        )
        for item in ordered:
            occluded = bool(item.get("occluded", False))
            if occluded and not include_occluded:
                continue
            idx = int(item.get("idx", -1))
            node_id, backend_id = idx_to_ids.get(idx, (0, 0))
            ref = self._refs_by_backend_id.get(backend_id)
            if ref is None:
                ref = f"e{self._next_ref}"
                self._next_ref += 1
            if backend_id:
                refs_by_backend_id[backend_id] = ref
            current_refs.add(ref)

            role = str(item.get("role", item.get("tag", "element")))
            name = str(item.get("name", ""))
            if backend_id and backend_id in ax_names:
                ax_role, ax_name = ax_names[backend_id]
                if not name and ax_name:
                    name = ax_name[:100]
                if (
                    role == "clickable"
                    and ax_role
                    and ax_role not in ("generic", "none")
                ):
                    role = ax_role

            bounds_raw = item.get("bounds") or [0, 0, 0, 0]
            bounds = (
                int(bounds_raw[0]),
                int(bounds_raw[1]),
                int(bounds_raw[2]),
                int(bounds_raw[3]),
            )
            layer: Literal["page", "modal"] = (
                "modal" if item.get("layer") == "modal" else "page"
            )
            selector_hint = str(item.get("selector", ""))
            fp = f"{layer}|{role}|{name}|{selector_hint}"
            is_new = bool(self._last_fingerprints) and (
                fp not in self._last_fingerprints
            )
            new_fingerprints.add(fp)

            elem = VOMElement(
                ref=ref,
                tag=str(item.get("tag", "")),
                role=role,
                name=name,
                value=str(item.get("value", "")),
                states=tuple(str(s) for s in (item.get("states") or ())),
                layer=layer,
                occluded=occluded,
                bounds=bounds,
                in_viewport=bool(item.get("inViewport", True)),
                node_id=node_id,
                backend_node_id=backend_id,
                selector_hint=selector_hint,
                is_new=is_new,
            )
            elements.append(elem)
            ref_cache.store_entry(
                RefEntry(
                    ref=ref,
                    node_id=node_id,
                    backend_node_id=backend_id,
                    role=role,
                    name=name,
                    tag=elem.tag,
                    bounds=bounds,
                    selector_hint=selector_hint,
                    fingerprint=fp,
                )
            )

        for stale_ref in self._active_refs - current_refs:
            ref_cache.discard(stale_ref)
        self._active_refs = current_refs
        self._refs_by_backend_id = refs_by_backend_id

        full_lines = self._render_lines(
            url=url,
            title=title,
            has_modal=has_modal,
            scroll_y=scroll_y,
            max_scroll_y=max_scroll_y,
            elements=elements,
            body_text=body_text,
        )
        full_text_raw = "\n".join(full_lines)
        digest = hashlib.sha1(
            full_text_raw.encode("utf-8", errors="replace")
        ).hexdigest()[:16]

        kind: VOMKind = "full"
        rendered = full_text_raw
        if delta and self._last_digest:
            if digest == self._last_digest and url == self._last_url:
                kind = "unchanged"
                rendered = (
                    f'Page unchanged: {url} | "{title}" (elements={len(elements)})'
                )
            elif url == self._last_url and self._last_lines:
                diff_lines = self._compute_delta_lines(self._last_lines, full_lines)
                if diff_lines and len(diff_lines) < max(int(len(full_lines) * 0.45), 6):
                    kind = "delta"
                    header = f'Page delta: {url} | "{title}" (elements={len(elements)})'
                    rendered = header + "\n" + "\n".join(diff_lines)

        final_text, truncated = _truncate_head_tail(rendered, max_chars)

        self._last_url = url
        self._last_digest = digest
        self._last_lines = full_lines
        self._last_fingerprints = new_fingerprints

        return VOMSnapshot(
            url=url,
            title=title,
            kind=kind,
            text=final_text,
            digest=digest,
            elements=elements,
            has_modal=has_modal,
            scroll_y=scroll_y,
            max_scroll_y=max_scroll_y,
            body_text=body_text,
            truncated=truncated,
        )

    @staticmethod
    def _render_lines(
        *,
        url: str,
        title: str,
        has_modal: bool,
        scroll_y: int,
        max_scroll_y: int,
        elements: list[VOMElement],
        body_text: str,
    ) -> list[str]:
        scroll_pct = (
            int(round((scroll_y / max_scroll_y) * 100)) if max_scroll_y > 0 else 100
        )
        header = f'Page: {url} | "{title}" | scroll={scroll_pct}%'
        if has_modal:
            header += " | MODAL_ACTIVE"
        lines = [header]

        modal_els = [e for e in elements if e.layer == "modal"]
        page_els = [e for e in elements if e.layer != "modal"]
        if modal_els:
            lines.append(f"Modal controls ({len(modal_els)}):")
            lines.extend(e.format_line() for e in modal_els)
        if page_els:
            lines.append(f"Interactive controls ({len(page_els)}):")
            lines.extend(e.format_line() for e in page_els)
        if not elements:
            lines.append("Interactive controls (0):")
        if body_text:
            lines.append("Visible text:")
            lines.append(body_text)
        return lines

    @staticmethod
    async def _probe(client: CDPClient) -> tuple[dict[str, Any], dict[str, Any]]:
        async def _safe_ax() -> dict[str, Any]:
            try:
                return await client.send("Accessibility.getFullAXTree", {}, timeout=4.0)
            except Exception:  # noqa: BLE001  # pylint: disable=broad-except
                return {}

        probe = client.send(
            "Runtime.evaluate",
            {"expression": _VOM_PROBE_JS, "returnByValue": True},
            timeout=5.0,
        )
        response, ax_tree = await asyncio.gather(probe, _safe_ax())
        data = response.get("result", {}).get("value")
        return (data if isinstance(data, dict) else {}), ax_tree

    @staticmethod
    def _compute_delta_lines(old_lines: list[str], new_lines: list[str]) -> list[str]:
        old_set = set(old_lines)
        new_set = set(new_lines)
        diff: list[str] = []
        for line in old_lines:
            if line not in new_set and not line.startswith("Page:"):
                diff.append(f"- {line}")
        for line in new_lines:
            if line not in old_set and not line.startswith("Page:"):
                diff.append(f"+ {line}")
        return diff

    @staticmethod
    async def _resolve_node_ids(
        client: CDPClient, count: int
    ) -> dict[int, tuple[int, int]]:
        """Map data-octop-vom-idx -> (nodeId, backendNodeId) using DOM.getDocument."""
        if count <= 0:
            return {}
        try:
            doc = await client.send(
                "DOM.getDocument", {"depth": -1, "pierce": True}, timeout=4.0
            )
        except Exception:  # noqa: BLE001  # pylint: disable=broad-except
            return {}

        mapping: dict[int, tuple[int, int]] = {}

        def _walk(node: dict[str, Any]) -> None:
            attrs = node.get("attributes") or []
            for i in range(0, len(attrs) - 1, 2):
                if attrs[i] == "data-octop-vom-idx":
                    try:
                        idx = int(attrs[i + 1])
                        mapping[idx] = (
                            int(node.get("nodeId", 0)),
                            int(node.get("backendNodeId", 0)),
                        )
                    except (ValueError, TypeError):
                        pass
                    break
            for child in node.get("children") or []:
                _walk(child)
            cd = node.get("contentDocument")
            if isinstance(cd, dict):
                _walk(cd)
            for sr in node.get("shadowRoots") or []:
                if isinstance(sr, dict):
                    _walk(sr)

        root = doc.get("root")
        if isinstance(root, dict):
            _walk(root)
        return mapping

    @staticmethod
    async def _cleanup_markers(client: CDPClient) -> None:
        try:
            await client.send(
                "Runtime.evaluate",
                {
                    "expression": (
                        "document.querySelectorAll('[data-octop-vom-idx]').forEach("
                        "e => e.removeAttribute('data-octop-vom-idx'))"
                    )
                },
                track_activity=False,
                timeout=2.0,
            )
        except Exception:  # noqa: BLE001  # pylint: disable=broad-except
            pass
