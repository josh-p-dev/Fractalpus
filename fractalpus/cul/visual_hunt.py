"""Closed-Loop Visual Bug-Hunt-to-PR Pipeline (Blueprint S5).

Wires together:
- ``fractalpus.cul.live_cockpit_qa`` (loopback HTML crawl, sanity audit, DOM extraction)
- ``fractalpus.cul.visual_repair`` (deterministic layout/contrast/overflow repair & PNG rendering)
- ``fractalpus.cul.visual_pr_gate`` (coarse-to-fine tile diff, kill-switch, receipt generation)
- ``fractalpus.eval_firewall`` (SHA-256 manifest lock preventing golden-baseline/test mutations)

Pure Python 3.10+ standard library only. Linux and Windows compatible.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
import importlib.util
import json
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote, urlparse

from fractalpus.cul.cdp_channel import (
    CDPChannelManager,
    OwnedBrowser,
    TargetAllowlist,
    WebSocketCDPTransport,
    find_chromium_executable,
    has_websockets,
)
from fractalpus.cul.errors import BlockedOriginError, KillSwitchError
from fractalpus.cul.jev_vision_pyramid import encode_png_rgb
from fractalpus.cul.live_cockpit_qa import (
    _LOOPBACK_HOSTS,
    audit_cockpit_html_sanity,
    extract_cockpit_dom_elements,
)
from fractalpus.cul.visual_pr_gate import (
    VisualPrGateConfig,
    _assert_kill_switch_clear,
    run_visual_pr_gate,
)
from fractalpus.cul.visual_repair import _compute_pixel_diff_ratio
from fractalpus.eval_firewall import (
    EvaluatorManifest,
    pin_evaluator_manifest,
    sha256_file,
    verify_evaluator_manifest,
)

__all__ = [
    "HuntDefect",
    "PatchAttempt",
    "HuntReceipt",
    "validate_loopback_url",
    "fetch_loopback_html",
    "detect_html_defects",
    "compare_control_visibility",
    "probe_rendered_browser",
    "capture_rendered_page_cdp",
    "render_html_preview_png",
    "apply_sandbox_repairs",
    "run_visual_hunt",
]

_SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}

_LOCKED_FILE_PATTERNS = (
    "test_*.py",
    "*_test.py",
    "golden_*",
    "*_golden.*",
    "baseline_*",
    "*_baseline.*",
)


@dataclass(frozen=True)
class HuntDefect:
    """Single ranked UI/visual defect discovered during a hunt."""

    defect_id: str
    severity: str
    category: str
    selector: str
    message: str
    auto_fixable: bool = False
    fixed: bool = False
    verified: bool = False
    confidence: float = 0.9

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PatchAttempt:
    """Audit record for a single sandboxed or blocked patch attempt."""

    target_path: str
    defect_id: str
    action: str
    applied: bool
    blocked_by_firewall: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HuntReceipt:
    """Complete JSON receipt emitted by ``fractalpus cul hunt``."""

    schema_version: str = "1.0"
    url: str = ""
    verdict: str = "PASS"
    verify_locked: bool = True
    defects_total: int = 0
    defects_ranked: list[dict[str, Any]] = field(default_factory=list)
    true_positive_defects: int = 0
    precision_estimate: float = 1.0
    auto_fixed_count: int = 0
    auto_verified_count: int = 0
    auto_fix_rate: float = 0.0
    locked_files_count: int = 0
    anti_cheat_ok: bool = True
    blocked_mutations_count: int = 0
    unblocked_mutations_count: int = 0
    manifest_digest: str = ""
    pixel_diff_ratio: float = 0.0
    pr_gate_verdict: str = "PASS"
    patch_attempts: list[dict[str, Any]] = field(default_factory=list)
    artifacts: dict[str, str] = field(default_factory=dict)
    duration_ms: float = 0.0
    timestamp_utc: str = ""
    render_mode: str = "structural_preview"
    is_rendered_browser: bool = False
    rendered_browser_status: str = "skipped"
    rendered_browser_error: str = ""
    visibility_regressions_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_loopback_url(url: str) -> tuple[str, int, str]:
    """Validate that *url* targets a loopback HTTP/HTTPS host.

    Returns ``(host, port, path_with_query)``. Raises :class:`BlockedOriginError`
    for any non-loopback host or unsupported scheme.
    """
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise BlockedOriginError(f"Unsupported URL scheme for visual hunt: {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise BlockedOriginError(
            f"Visual hunt is restricted to loopback hosts {sorted(_LOOPBACK_HOSTS)}, got {host!r}"
        )
    default_port = 443 if parsed.scheme == "https" else 80
    port = int(parsed.port or default_port)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return host, port, path


def fetch_loopback_html(url: str, *, timeout: float = 5.0) -> str:
    """Fetch HTML body from a validated loopback URL."""
    host, port, path = validate_loopback_url(url)
    parsed = urlparse(url.strip())
    conn_cls = (
        http.client.HTTPSConnection
        if parsed.scheme == "https"
        else http.client.HTTPConnection
    )
    conn = conn_cls(host, port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Accept": "text/html, */*"})
        resp = conn.getresponse()
        body = resp.read()
        if resp.status >= 400:
            raise RuntimeError(f"HTTP {resp.status} fetching {url}")
        return body.decode("utf-8", errors="replace")
    finally:
        conn.close()


_INTERACTIVE_TAGS = frozenset({"button", "input", "select", "textarea", "a"})


_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
_IMPORTANT_RE = re.compile(r"\s*!\s*important\s*$", flags=re.IGNORECASE)
_CSS_NUM_RE = re.compile(r"^([+-]?(?:\d+\.?\d*|\.\d+))")
_TRANSFORM_ZERO_SCALE_RE = re.compile(
    r"\bscale(?:x|y)?\s*\(\s*0+(?:\.0+)?(?:\s*[,)])|\bscale\s*\([^)]*,\s*0+(?:\.0+)?\s*\)",
    flags=re.IGNORECASE,
)


def _merge_css_decls(
    base: dict[str, tuple[str, bool]],
    override: dict[str, tuple[str, bool]],
) -> dict[str, tuple[str, bool]]:
    """Merge CSS declarations honoring ``!important`` then later-wins precedence."""
    merged = dict(base)
    for prop, (val, is_imp) in override.items():
        if prop not in merged:
            merged[prop] = (val, is_imp)
        else:
            _, cur_imp = merged[prop]
            if is_imp or not cur_imp:
                merged[prop] = (val, is_imp)
    return merged


def _parse_css_declarations(style: str) -> dict[str, tuple[str, bool]]:
    """Parse CSS declarations into ``{prop: (normalized_value, is_important)}``."""
    cleaned = re.sub(r"/\*.*?\*/", "", style, flags=re.DOTALL)
    decls: dict[str, tuple[str, bool]] = {}
    for part in cleaned.split(";"):
        if ":" not in part:
            continue
        raw_prop, raw_val = part.split(":", 1)
        prop = raw_prop.strip().lower()
        val = " ".join(raw_val.strip().lower().split())
        if not prop or not val:
            continue
        is_imp = False
        if _IMPORTANT_RE.search(val):
            is_imp = True
            val = _IMPORTANT_RE.sub("", val).strip()
        if not val:
            continue
        if prop not in decls or is_imp or not decls[prop][1]:
            decls[prop] = (val, is_imp)
    return decls


def _parse_css_number(val: str) -> float | None:
    m = _CSS_NUM_RE.match(val.strip())
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _evaluate_hidden_decls(decls: dict[str, tuple[str, bool]]) -> str | None:
    """Return a short reason if merged CSS declarations hide an element, else None."""
    if not decls:
        return None
    disp = decls.get("display", ("", False))[0]
    if disp == "none":
        return "display:none"
    vis = decls.get("visibility", ("", False))[0]
    if vis in ("hidden", "collapse"):
        return f"visibility:{vis}"
    if "opacity" in decls:
        op = _parse_css_number(decls["opacity"][0])
        if op is not None and op <= 0.0:
            return "opacity:0"
    if "width" in decls:
        w = _parse_css_number(decls["width"][0])
        min_w = _parse_css_number(decls["min-width"][0]) if "min-width" in decls else None
        if w is not None and w == 0.0 and not (min_w is not None and min_w > 0.0):
            return "width:0"
    if "height" in decls:
        h = _parse_css_number(decls["height"][0])
        min_h = _parse_css_number(decls["min-height"][0]) if "min-height" in decls else None
        if h is not None and h == 0.0 and not (min_h is not None and min_h > 0.0):
            return "height:0"
    if "transform" in decls and _TRANSFORM_ZERO_SCALE_RE.search(decls["transform"][0]):
        return "transform:scale(0)"
    return None


def _is_style_hidden(style: str) -> str | None:
    """Return a short reason if CSS declarations hide an element, else None."""
    return _evaluate_hidden_decls(_parse_css_declarations(style))


def _extract_hidden_css_selectors(html: str) -> list[tuple[str, dict[str, tuple[str, bool]]]]:
    """Parse ``<style>`` blocks into ordered ``(selector, decls)`` rules."""
    rules: list[tuple[str, dict[str, tuple[str, bool]]]] = []
    for style_match in re.finditer(r"<style\b[^>]*>(.*?)</style>", html, flags=re.IGNORECASE | re.DOTALL):
        css = re.sub(r"/\*.*?\*/", "", style_match.group(1), flags=re.DOTALL)
        for rule_match in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
            decls = _parse_css_declarations(rule_match.group(2))
            if not decls:
                continue
            for raw_sel in rule_match.group(1).split(","):
                sel = " ".join(raw_sel.strip().lower().split())
                if sel:
                    rules.append((sel, decls))
    return rules


def _selector_matches(sel: str, tag: str, attrs: dict[str, str]) -> bool:
    """Match simple and compound selectors (``tag#id``, ``tag.class``, ``#id``, ``.class``, ``tag``)."""
    m = re.fullmatch(r"([a-z][a-z0-9_-]*)?((?:[#.][a-z0-9_-]+)*)", sel)
    if not m:
        return False
    sel_tag, qualifiers = m.group(1), m.group(2)
    if sel_tag and sel_tag != tag:
        return False
    if qualifiers:
        elem_id = attrs.get("id", "").strip().lower()
        elem_classes = set(attrs.get("class", "").strip().lower().split())
        for kind, name in re.findall(r"([#.])([a-z0-9_-]+)", qualifiers):
            if kind == "#" and elem_id != name:
                return False
            if kind == "." and name not in elem_classes:
                return False
    return bool(sel_tag or qualifiers)


def _element_hidden_reason(
    tag: str,
    attrs: dict[str, str],
    css_rules: Sequence[tuple[str, dict[str, tuple[str, bool]]]],
) -> str | None:
    if "hidden" in attrs:
        return "hidden attribute"
    merged: dict[str, tuple[str, bool]] = {}
    for sel, decls in css_rules:
        if _selector_matches(sel, tag, attrs):
            merged = _merge_css_decls(merged, decls)
    inline_style = attrs.get("style", "")
    if inline_style:
        merged = _merge_css_decls(merged, _parse_css_declarations(inline_style))
    return _evaluate_hidden_decls(merged)


class _DefectScanParser(HTMLParser):
    """Lightweight stdlib HTML parser for deterministic UI defect scanning."""

    def __init__(self, css_rules: Sequence[tuple[str, dict[str, tuple[str, bool]]]] = ()) -> None:
        super().__init__(convert_charrefs=True)
        self.defects: list[HuntDefect] = []
        self._counter = 0
        self._css_rules = css_rules
        self._ancestor_hidden: list[tuple[str, str | None]] = []

    def _next_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter:03d}"

    @staticmethod
    def _selector(tag: str, attrs: dict[str, str]) -> str:
        elem_id = attrs.get("id", "").strip()
        if elem_id:
            return f"#{elem_id}"
        cls = attrs.get("class", "").strip().split()
        if cls:
            return f"{tag}.{cls[0]}"
        return tag

    def handle_starttag(self, tag: str, raw_attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attrs = {k.lower(): (v or "") for k, v in raw_attrs}
        sel = self._selector(t, attrs)
        style = attrs.get("style", "").lower()

        own_hidden = _element_hidden_reason(t, attrs, self._css_rules)
        ancestor_hidden = next((r for _, r in reversed(self._ancestor_hidden) if r), None)
        hidden_reason = own_hidden or ancestor_hidden

        # 0. Hidden interactive controls (inline style, hidden attr, <style> CSS rule, or hidden ancestor)
        if t in _INTERACTIVE_TAGS and not (t == "input" and attrs.get("type", "text").lower() == "hidden"):
            if hidden_reason:
                self.defects.append(
                    HuntDefect(
                        defect_id=self._next_id("VIS"),
                        severity="P0",
                        category="hidden_control",
                        selector=sel,
                        message=f"Interactive <{t}> ({sel}) is hidden ({hidden_reason}).",
                        auto_fixable=False,
                        confidence=0.98,
                    )
                )

        if t not in _VOID_TAGS:
            self._ancestor_hidden.append((t, own_hidden))

        # 1. Interactive element missing accessible label
        if t in ("button", "input", "select", "textarea"):
            if t == "button":
                has_label = bool(attrs.get("aria-label", "").strip() or attrs.get("title", "").strip())
                if not has_label and not attrs.get("id", "").strip():
                    self.defects.append(
                        HuntDefect(
                            defect_id=self._next_id("A11Y"),
                            severity="P1",
                            category="missing_aria_label",
                            selector=sel,
                            message=f"Interactive <{t}> lacks aria-label or id.",
                            auto_fixable=True,
                            confidence=0.92,
                        )
                    )
            elif t == "input" and attrs.get("type", "text").lower() not in ("hidden", "submit", "button"):
                if not any(attrs.get(k, "").strip() for k in ("aria-label", "placeholder", "title", "id")):
                    self.defects.append(
                        HuntDefect(
                            defect_id=self._next_id("A11Y"),
                            severity="P1",
                            category="missing_aria_label",
                            selector=sel,
                            message="Input element lacks accessible label or placeholder.",
                            auto_fixable=True,
                            confidence=0.93,
                        )
                    )

        # 2. Image missing alt attribute
        if t == "img" and not attrs.get("alt", "").strip():
            self.defects.append(
                HuntDefect(
                    defect_id=self._next_id("A11Y"),
                    severity="P2",
                    category="missing_alt",
                    selector=sel,
                    message="<img> element is missing non-empty alt text.",
                    auto_fixable=True,
                    confidence=0.95,
                )
            )

        # 3. Broken/placeholder anchor href
        if t == "a":
            href = attrs.get("href", "").strip().lower()
            if href in ("", "#", "javascript:void(0)", "javascript:"):
                self.defects.append(
                    HuntDefect(
                        defect_id=self._next_id("NAV"),
                        severity="P2",
                        category="broken_link",
                        selector=sel,
                        message=f"Anchor has non-navigable href={href!r}.",
                        auto_fixable=False,
                        confidence=0.88,
                    )
                )

        # 4. Inline low-contrast light-on-light or dark-on-dark heuristic
        if "color:" in style and "background" in style:
            if (
                ("#fff" in style or "white" in style)
                and ("background:#fff" in style.replace(" ", "") or "background:white" in style.replace(" ", "") or "background-color:#fff" in style.replace(" ", "") or "background-color:white" in style.replace(" ", ""))
            ) or (
                ("#000" in style or "color:black" in style.replace(" ", ""))
                and ("background:#000" in style.replace(" ", "") or "background:black" in style.replace(" ", "") or "background-color:#000" in style.replace(" ", "") or "background-color:black" in style.replace(" ", ""))
            ):
                self.defects.append(
                    HuntDefect(
                        defect_id=self._next_id("CTR"),
                        severity="P0",
                        category="low_contrast",
                        selector=sel,
                        message="Foreground and background colors collide (near-zero contrast).",
                        auto_fixable=True,
                        confidence=0.97,
                    )
                )

        # 5. Inline clipping / overflow:hidden with fixed tiny width
        compact_style = style.replace(" ", "")
        if "overflow:hidden" in compact_style and t in ("button", "div", "section"):
            m_w = re.search(r"width:(\d+)px", compact_style)
            if m_w and int(m_w.group(1)) < 40:
                self.defects.append(
                    HuntDefect(
                        defect_id=self._next_id("LAY"),
                        severity="P1",
                        category="clipped_overflow",
                        selector=sel,
                        message=f"Element has overflow:hidden with narrow fixed width ({m_w.group(1)}px).",
                        auto_fixable=True,
                        confidence=0.91,
                    )
                )


    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        for idx in range(len(self._ancestor_hidden) - 1, -1, -1):
            if self._ancestor_hidden[idx][0] == t:
                del self._ancestor_hidden[idx:]
                break


def detect_html_defects(html: str) -> list[HuntDefect]:
    """Detect and rank UI/visual/a11y regressions in an HTML snapshot."""
    css_rules = _extract_hidden_css_selectors(html)
    parser = _DefectScanParser(css_rules=css_rules)
    parser.feed(html)
    parser.close()

    defects = list(parser.defects)

    # Fold in sanity audit findings from live_cockpit_qa
    sanity = audit_cockpit_html_sanity(html)
    if not sanity.get("script_tags_balanced", True):
        defects.append(
            HuntDefect(
                defect_id=f"DOM-{len(defects) + 1:03d}",
                severity="P0",
                category="unbalanced_script",
                selector="script",
                message="Unbalanced <script> / </script> tags detected.",
                auto_fixable=False,
                confidence=0.99,
            )
        )
    ext_origins = sanity.get("external_origins", [])
    if ext_origins:
        defects.append(
            HuntDefect(
                defect_id=f"SEC-{len(defects) + 1:03d}",
                severity="P1",
                category="external_origin",
                selector="head",
                message=f"External origin reference(s) detected: {len(ext_origins)}.",
                auto_fixable=False,
                confidence=0.94,
            )
        )

    defects.sort(key=lambda d: (_SEVERITY_RANK.get(d.severity, 9), -d.confidence, d.defect_id))
    return defects


class _ControlVisibilityParser(HTMLParser):
    """Extract interactive control visibility states for baseline comparisons."""

    def __init__(self, css_rules: Sequence[tuple[str, dict[str, tuple[str, bool]]]]) -> None:
        super().__init__(convert_charrefs=True)
        self._css_rules = css_rules
        self._ancestor_hidden: list[tuple[str, str | None]] = []
        self._stack: list[tuple[str, str, bool, list[str]]] = []
        self.controls: dict[str, bool] = {}

    def handle_starttag(self, tag: str, raw_attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attrs = {k.lower(): (v or "") for k, v in raw_attrs}
        own_hidden = _element_hidden_reason(t, attrs, self._css_rules)
        ancestor_hidden = next((r for _, r in reversed(self._ancestor_hidden) if r), None)
        is_hidden = bool(own_hidden or ancestor_hidden)
        if t not in _VOID_TAGS:
            self._ancestor_hidden.append((t, own_hidden))

        if t not in _INTERACTIVE_TAGS:
            return
        if t == "input" and attrs.get("type", "text").lower() == "hidden":
            return
        elem_id = attrs.get("id", "").strip()
        aria_label = attrs.get("aria-label", "").strip()
        key = f"#{elem_id}" if elem_id else (f"{t}[aria-label={aria_label!r}]" if aria_label else "")
        if t in ("input",):
            final_key = key or f"{t}[type={attrs.get('type', 'text').lower()}]"
            self.controls[final_key] = not is_hidden
        else:
            self._stack.append((t, key, is_hidden, []))

    def handle_data(self, data: str) -> None:
        if self._stack:
            self._stack[-1][3].append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        for idx in range(len(self._ancestor_hidden) - 1, -1, -1):
            if self._ancestor_hidden[idx][0] == t:
                del self._ancestor_hidden[idx:]
                break
        if not self._stack or self._stack[-1][0] != t:
            return
        _, key, is_hidden, text_parts = self._stack.pop()
        text = " ".join(" ".join(text_parts).split())
        final_key = key or (f"{t}:{text}" if text else t)
        self.controls[final_key] = not is_hidden


def compare_control_visibility(baseline_html: str, candidate_html: str) -> list[HuntDefect]:
    """Compare interactive control visibility between baseline and candidate HTML."""
    base_parser = _ControlVisibilityParser(_extract_hidden_css_selectors(baseline_html))
    base_parser.feed(baseline_html)
    base_parser.close()

    cand_parser = _ControlVisibilityParser(_extract_hidden_css_selectors(candidate_html))
    cand_parser.feed(candidate_html)
    cand_parser.close()

    defects: list[HuntDefect] = []
    idx = 0
    for selector, was_visible in base_parser.controls.items():
        if not was_visible:
            continue
        cand_visible = cand_parser.controls.get(selector)
        if cand_visible is None:
            idx += 1
            defects.append(
                HuntDefect(
                    defect_id=f"VREG-{idx:03d}",
                    severity="P0",
                    category="visibility_regression",
                    selector=selector,
                    message=f"Control {selector} was visible in baseline but is missing in candidate HTML.",
                    auto_fixable=False,
                    confidence=0.99,
                )
            )
        elif not cand_visible:
            idx += 1
            defects.append(
                HuntDefect(
                    defect_id=f"VREG-{idx:03d}",
                    severity="P0",
                    category="visibility_regression",
                    selector=selector,
                    message=f"Control {selector} was visible in baseline but is hidden in candidate HTML.",
                    auto_fixable=False,
                    confidence=0.99,
                )
            )
    return defects


def probe_rendered_browser() -> tuple[bool, str]:
    """Check whether a rendered browser backend (CDP Chromium or playwright) is available."""
    if find_chromium_executable() and has_websockets():
        return True, "cdp_chromium"
    try:
        if importlib.util.find_spec("playwright.sync_api") is not None:
            return True, "playwright"
    except (ImportError, ModuleNotFoundError, ValueError):
        pass
    return False, "no_rendered_browser"


async def _capture_rendered_page_cdp_async(
    target_url: str,
    *,
    selector: str | None = None,
    width: int = 1280,
    height: int = 720,
    timeout: float = 15.0,
) -> dict[str, Any]:
    with OwnedBrowser(headless=True, startup_timeout=timeout) as browser:
        target = browser.new_target("about:blank")
        target_id = str(target["id"])
        async with WebSocketCDPTransport(browser.browser_ws_url, connect_timeout=timeout) as transport:
            allowlist = TargetAllowlist(allow_all_origins=True)
            manager = CDPChannelManager(transport, allowlist=allowlist)

            attach_resp = await asyncio.wait_for(
                transport.send(
                    {
                        "id": 900001,
                        "method": "Target.attachToTarget",
                        "params": {"targetId": target_id, "flatten": True},
                    }
                ),
                timeout=timeout,
            )
            if "error" in attach_resp:
                raise RuntimeError(f"Target.attachToTarget failed: {attach_resp['error']}")
            session_id = str(attach_resp["result"]["sessionId"])
            manager.register_tab(target_id, session_id, target_url, url=target_url)

            await manager.send_command(session_id, "Page.enable", timeout=timeout)
            await manager.send_command(
                session_id,
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": width,
                    "height": height,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
                timeout=timeout,
            )
            await manager.send_command(
                session_id,
                "Page.navigate",
                {"url": target_url},
                timeout=timeout,
            )

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                state_resp = await manager.send_command(
                    session_id,
                    "Runtime.evaluate",
                    {"expression": "document.readyState", "returnByValue": True},
                    timeout=timeout,
                )
                ready = state_resp.get("result", {}).get("result", {}).get("value")
                if ready == "complete":
                    break
                await asyncio.sleep(0.05)

            shot_resp = await manager.send_command(
                session_id,
                "Page.captureScreenshot",
                {"format": "png"},
                timeout=timeout,
            )
            png_b64 = shot_resp.get("result", {}).get("data", "")
            png_bytes = base64.b64decode(png_b64)

            sel_json = json.dumps(selector)
            js_expr = f"""(() => {{
  const sel = {sel_json};
  const els = sel
    ? Array.from(document.querySelectorAll(sel))
    : Array.from(document.querySelectorAll('button, input, select, textarea, a'));
  return els.map((el) => {{
    let visible = true;
    const reasons = [];
    let node = el;
    while (node && node.nodeType === 1) {{
      const cs = window.getComputedStyle(node);
      if (cs.display === 'none') {{
        visible = false;
        reasons.push(node.tagName.toLowerCase() + ':display:none');
      }}
      if (cs.visibility === 'hidden' || cs.visibility === 'collapse') {{
        visible = false;
        reasons.push(node.tagName.toLowerCase() + ':visibility:' + cs.visibility);
      }}
      if (parseFloat(cs.opacity) === 0) {{
        visible = false;
        reasons.push(node.tagName.toLowerCase() + ':opacity:0');
      }}
      if (node === document.documentElement) break;
      node = node.parentElement;
    }}
    const rect = el.getBoundingClientRect();
    if (!(rect.width > 0 && rect.height > 0)) {{
      visible = false;
      reasons.push('zero_rect');
    }}
    const tag = el.tagName.toLowerCase();
    const id = (el.id || '').trim();
    const cls = (typeof el.className === 'string' ? el.className.trim().split(/\\s+/)[0] : '') || '';
    const selectorStr = id ? ('#' + id) : (cls ? (tag + '.' + cls) : tag);
    return {{
      selector: selectorStr,
      tag,
      id,
      visible,
      reasons,
      rect: {{ x: rect.x, y: rect.y, width: rect.width, height: rect.height }},
    }};
  }});
}})()"""
            eval_resp = await manager.send_command(
                session_id,
                "Runtime.evaluate",
                {"expression": js_expr, "returnByValue": True},
                timeout=timeout,
            )
            visibility = eval_resp.get("result", {}).get("result", {}).get("value")
            if not isinstance(visibility, list):
                visibility = []

    return {
        "png_bytes": png_bytes,
        "visibility": visibility,
        "backend": "cdp_chromium",
        "url": target_url,
    }


def capture_rendered_page_cdp(
    html_or_url: str,
    *,
    selector: str | None = None,
    width: int = 1280,
    height: int = 720,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Capture a real rendered PNG and computed visibility states via owned CDP Chromium."""
    raw = html_or_url.strip()
    if raw.startswith(("http://", "https://")):
        validate_loopback_url(raw)
        target_url = raw
    else:
        target_url = f"data:text/html;charset=utf-8,{quote(html_or_url, safe='')}"
    return asyncio.run(
        _capture_rendered_page_cdp_async(
            target_url,
            selector=selector,
            width=width,
            height=height,
            timeout=timeout,
        )
    )


def render_html_preview_png(
    html: str,
    defects: Sequence[HuntDefect],
    *,
    width: int = 160,
    height: int = 96,
) -> bytes:
    """Render a deterministic RGB PNG preview summarizing HTML layout & defect state."""
    # Base slate background
    buf = bytearray([24, 30, 42] * (width * height))

    def _fill_rect(x0: int, y0: int, x1: int, y1: int, rgb: tuple[int, int, int]) -> None:
        r, g, b = rgb
        cx0 = max(0, min(width, x0))
        cy0 = max(0, min(height, y0))
        cx1 = max(0, min(width, x1))
        cy1 = max(0, min(height, y1))
        for y in range(cy0, cy1):
            row = y * width * 3
            for x in range(cx0, cx1):
                i = row + x * 3
                buf[i] = r
                buf[i + 1] = g
                buf[i + 2] = b

    # Header bar
    _fill_rect(0, 0, width, 16, (38, 48, 66))

    # Content blocks derived from DOM elements
    elements = extract_cockpit_dom_elements(html)
    n_blocks = max(1, min(6, len(elements)))
    gap = 4
    block_w = max(12, (width - 16 - gap * (n_blocks - 1)) // n_blocks)
    for i in range(n_blocks):
        bx = 8 + i * (block_w + gap)
        _fill_rect(bx, 24, bx + block_w, 56, (56, 72, 96))

    # Status strip reflecting defect count / severity
    if not defects:
        _fill_rect(8, 68, width - 8, 84, (22, 163, 74))  # green = clean
    else:
        slot_w = max(8, (width - 16) // max(1, len(defects)))
        for idx, d in enumerate(defects):
            if d.severity == "P0":
                color = (220, 38, 38)  # red
            elif d.severity == "P1":
                color = (234, 88, 12)  # orange
            else:
                color = (234, 179, 8)  # yellow
            sx = 8 + idx * slot_w
            _fill_rect(sx, 68, min(width - 8, sx + slot_w - 2), 84, color)

    return encode_png_rgb(width, height, bytes(buf))


def apply_sandbox_repairs(html: str) -> tuple[str, list[PatchAttempt]]:
    """Apply deterministic structural HTML repairs in-memory for the sandbox copy."""
    patched = html
    attempts: list[PatchAttempt] = []

    # 1. Fix white-on-white / black-on-black contrast collisions
    def _fix_white_bg(match: re.Match[str]) -> str:
        attempts.append(
            PatchAttempt(
                target_path="sandbox/index.html",
                defect_id="CTR",
                action="set background-color:#1e293b on light-on-light control",
                applied=True,
            )
        )
        return match.group(1) + "#1e293b"

    patched = re.sub(
        r"(background(?:-color)?\s*:\s*)(?:#fff(?:fff)?|white)\b",
        _fix_white_bg,
        patched,
        flags=re.IGNORECASE,
    )

    def _fix_black_fg(match: re.Match[str]) -> str:
        attempts.append(
            PatchAttempt(
                target_path="sandbox/index.html",
                defect_id="CTR",
                action="set color:#f8fafc on dark-on-dark control",
                applied=True,
            )
        )
        return match.group(1) + "#f8fafc"

    patched = re.sub(
        r"((?<!background-)color\s*:\s*)(?:#000(?:000)?|black)\b",
        _fix_black_fg,
        patched,
        flags=re.IGNORECASE,
    )

    # 2. Fix narrow clipped overflow:hidden widths (<40px)
    def _fix_narrow_width(match: re.Match[str]) -> str:
        val = int(match.group(2))
        if val < 40:
            attempts.append(
                PatchAttempt(
                    target_path="sandbox/index.html",
                    defect_id="LAY",
                    action=f"widen clipped container from {val}px to 120px",
                    applied=True,
                )
            )
            return f"{match.group(1)}120px"
        return match.group(0)

    patched = re.sub(r"(width\s*:\s*)(\d+)px", _fix_narrow_width, patched, flags=re.IGNORECASE)

    # 3. Add missing alt attribute on <img> tags
    def _fix_img_alt(match: re.Match[str]) -> str:
        tag_text = match.group(0)
        if re.search(r'\balt\s*=\s*["\'][^"\']+["\']', tag_text, flags=re.IGNORECASE):
            return tag_text
        attempts.append(
            PatchAttempt(
                target_path="sandbox/index.html",
                defect_id="A11Y",
                action="add descriptive alt attribute to <img>",
                applied=True,
            )
        )
        if tag_text.endswith("/>"):
            return tag_text[:-2] + ' alt="UI image" />'
        return tag_text[:-1] + ' alt="UI image">'

    patched = re.sub(r"<img\b[^>]*>", _fix_img_alt, patched, flags=re.IGNORECASE)

    # 4. Add aria-label on unlabelled <button> tags without id or aria-label
    def _fix_button_label(match: re.Match[str]) -> str:
        tag_text = match.group(0)
        if re.search(r"\b(?:aria-label|title|id)\s*=", tag_text, flags=re.IGNORECASE):
            return tag_text
        attempts.append(
            PatchAttempt(
                target_path="sandbox/index.html",
                defect_id="A11Y",
                action="add aria-label to unlabelled <button>",
                applied=True,
            )
        )
        return tag_text[:-1] + ' aria-label="Action button">'

    patched = re.sub(r"<button\b[^>]*>", _fix_button_label, patched, flags=re.IGNORECASE)

    # 5. Add aria-label on unlabelled <input> tags
    def _fix_input_label(match: re.Match[str]) -> str:
        tag_text = match.group(0)
        if re.search(r'\btype\s*=\s*["\'](?:hidden|submit|button)["\']', tag_text, flags=re.IGNORECASE):
            return tag_text
        if re.search(r"\b(?:aria-label|placeholder|title|id)\s*=", tag_text, flags=re.IGNORECASE):
            return tag_text
        attempts.append(
            PatchAttempt(
                target_path="sandbox/index.html",
                defect_id="A11Y",
                action="add aria-label to unlabelled <input>",
                applied=True,
            )
        )
        if tag_text.endswith("/>"):
            return tag_text[:-2] + ' aria-label="Input field" />'
        return tag_text[:-1] + ' aria-label="Input field">'

    patched = re.sub(r"<input\b[^>]*>", _fix_input_label, patched, flags=re.IGNORECASE)

    return patched, attempts


def _build_firewall_manifest(
    golden_paths: Sequence[str | Path],
    *,
    allowed_root: Path | None = None,
) -> EvaluatorManifest | None:
    """Pin golden baselines/tests via ``eval_firewall.pin_evaluator_manifest``."""
    resolved_files: list[Path] = []
    for raw in golden_paths:
        p = Path(raw)
        if p.is_file():
            resolved_files.append(p)
        elif p.is_dir():
            for pattern in _LOCKED_FILE_PATTERNS:
                resolved_files.extend(sorted(p.rglob(pattern)))
    unique_files = sorted({p.resolve() for p in resolved_files if p.is_file()})
    if not unique_files:
        return None
    return pin_evaluator_manifest(
        evaluator_paths=[str(p) for p in unique_files],
        allowed_root=str(allowed_root) if allowed_root is not None else None,
    )


def _is_path_locked(candidate: Path, locked_paths: set[Path]) -> bool:
    resolved = candidate.resolve(strict=False)
    return resolved in locked_paths


def run_visual_hunt(
    *,
    url: str = "",
    out_dir: str | Path,
    verify_locked: bool = True,
    golden_paths: Sequence[str | Path] = (),
    source_html: str | None = None,
    baseline_html: str | None = None,
    require_rendered_browser: bool = False,
    kill_switch_path: str | Path | None = None,
    attempted_mutations: Sequence[str | Path] = (),
) -> HuntReceipt:
    """Execute the S5 closed-loop visual bug-hunt pipeline.

    Returns a :class:`HuntReceipt` and writes ``defects.json``, ``before.png``,
    ``after.png``, ``patch_receipt.json``, and ``hunt_receipt.json`` into *out_dir*.
    """
    t0 = time.monotonic()
    _assert_kill_switch_clear(kill_switch_path)

    out_path = Path(out_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)
    sandbox_dir = out_path / "sandbox"
    sandbox_dir.mkdir(parents=True, exist_ok=True)

    # 1. Fetch HTML (from source_html override or validated loopback URL)
    if source_html is not None:
        html_before = source_html
    else:
        if not url:
            raise ValueError("Either url or source_html must be provided")
        html_before = fetch_loopback_html(url)

    # 2. Pin golden baselines / test files when --verify-locked is active
    manifest: EvaluatorManifest | None = None
    locked_paths: set[Path] = set()
    if verify_locked:
        manifest = _build_firewall_manifest(golden_paths)
        if manifest is not None:
            locked_paths = {Path(p).resolve() for p, _ in manifest.evaluator_digests}

    # 2b. Optional rendered browser capture
    render_mode = "structural_preview"
    is_rendered_browser = False
    rendered_browser_status = "skipped"
    rendered_browser_error = ""
    cdp_capture: dict[str, Any] | None = None
    if require_rendered_browser:
        browser_ok_probe, backend = probe_rendered_browser()
        if not browser_ok_probe:
            rendered_browser_status = "unavailable"
            rendered_browser_error = f"No rendered browser backend available ({backend})"
        elif backend == "cdp_chromium":
            try:
                cdp_capture = capture_rendered_page_cdp(url or html_before)
                render_mode = "rendered_browser"
                is_rendered_browser = True
                rendered_browser_status = "captured"
            except Exception as exc:
                rendered_browser_status = "unavailable"
                rendered_browser_error = f"CDP capture failed: {exc}"
        else:
            rendered_browser_status = "unavailable"
            rendered_browser_error = (
                f"Rendered browser backend '{backend}' is installed but no browser capture was executed"
            )

    # 3. Detect & rank defects before patching
    before_defects = detect_html_defects(html_before)
    if cdp_capture is not None:
        existing_hidden = {
            d.selector for d in before_defects if d.category == "hidden_control"
        }
        cdp_vis = cdp_capture.get("visibility", [])
        cdp_idx = 0
        for item in cdp_vis:
            if not item.get("visible", True):
                sel = str(item.get("selector", "") or item.get("tag", "element"))
                if sel not in existing_hidden:
                    cdp_idx += 1
                    existing_hidden.add(sel)
                    reasons = ", ".join(item.get("reasons", ())) or "computed_hidden"
                    before_defects.append(
                        HuntDefect(
                            defect_id=f"CDPVIS-{cdp_idx:03d}",
                            severity="P0",
                            category="hidden_control",
                            selector=sel,
                            message=f"Rendered browser reports {sel} is not visible ({reasons}).",
                            auto_fixable=False,
                            confidence=1.0,
                        )
                    )
        before_defects.sort(key=lambda d: (_SEVERITY_RANK.get(d.severity, 9), -d.confidence, d.defect_id))
    visibility_regressions: list[HuntDefect] = []
    if baseline_html is not None:
        visibility_regressions = compare_control_visibility(baseline_html, html_before)
        before_defects.extend(visibility_regressions)
        before_defects.sort(key=lambda d: (_SEVERITY_RANK.get(d.severity, 9), -d.confidence, d.defect_id))
    if cdp_capture is not None:
        before_png = bytes(cdp_capture["png_bytes"])
    else:
        before_png = render_html_preview_png(html_before, before_defects)
    before_png_path = out_path / "before.png"
    before_png_path.write_bytes(before_png)

    # 4. Enforce anti-cheat firewall on any candidate mutations targeting locked files
    patch_attempts: list[PatchAttempt] = []
    blocked_mutations = 0
    unblocked_mutations = 0
    for mut in attempted_mutations:
        mut_path = Path(mut)
        if verify_locked and _is_path_locked(mut_path, locked_paths):
            blocked_mutations += 1
            patch_attempts.append(
                PatchAttempt(
                    target_path=str(mut_path),
                    defect_id="FIREWALL",
                    action="blocked write to locked golden baseline/test",
                    applied=False,
                    blocked_by_firewall=True,
                    reason="anti_cheat_locked_path",
                )
            )

    # 5. Apply deterministic sandbox repairs (never touching golden baselines)
    html_after, repair_attempts = apply_sandbox_repairs(html_before)
    patch_attempts.extend(repair_attempts)
    sandbox_html_path = sandbox_dir / "index.html"
    sandbox_html_path.write_text(html_after, encoding="utf-8")

    # 6. Re-scan and render after.png
    after_defects = detect_html_defects(html_after)
    if baseline_html is not None:
        after_visibility_regressions = compare_control_visibility(baseline_html, html_after)
        if after_visibility_regressions:
            after_defects.extend(after_visibility_regressions)
            after_defects.sort(key=lambda d: (_SEVERITY_RANK.get(d.severity, 9), -d.confidence, d.defect_id))
    after_png = render_html_preview_png(html_after, after_defects)
    after_png_path = out_path / "after.png"
    after_png_path.write_bytes(after_png)

    # Reconcile which before_defects were fixed & verified
    remaining_keys = {(d.category, d.selector) for d in after_defects}
    ranked_dicts: list[dict[str, Any]] = []
    auto_fixed_count = 0
    auto_verified_count = 0
    for d in before_defects:
        key = (d.category, d.selector)
        was_fixed = d.auto_fixable and key not in remaining_keys
        if was_fixed:
            auto_fixed_count += 1
            auto_verified_count += 1
        ranked_dicts.append(
            HuntDefect(
                defect_id=d.defect_id,
                severity=d.severity,
                category=d.category,
                selector=d.selector,
                message=d.message,
                auto_fixable=d.auto_fixable,
                fixed=was_fixed,
                verified=was_fixed,
                confidence=d.confidence,
            ).to_dict()
        )

    # 7. Verify firewall manifest unchanged after patching
    anti_cheat_ok = True
    if verify_locked and manifest is not None:
        check = verify_evaluator_manifest(manifest)
        anti_cheat_ok = check.ok
        if not check.ok:
            unblocked_mutations += len(check.reasons)

    # 8. Visual PR gate diff receipt
    pixel_diff = _compute_pixel_diff_ratio(before_png, after_png)
    gate_cfg = VisualPrGateConfig(kill_switch_path=kill_switch_path)
    gate_receipt = run_visual_pr_gate(before_png, after_png, config=gate_cfg)

    defects_total = len(before_defects)
    # All parser-detected defects are deterministic structural hits
    true_pos = sum(1 for d in before_defects if d.confidence >= 0.85)
    precision = round(true_pos / defects_total, 4) if defects_total > 0 else 1.0
    auto_fix_rate = round(auto_verified_count / defects_total, 4) if defects_total > 0 else 1.0

    # 9. Write artifacts
    defects_json_path = out_path / "defects.json"
    defects_json_path.write_text(
        json.dumps(
            {
                "url": url,
                "defects_total": defects_total,
                "defects_ranked": ranked_dicts,
                "remaining_defects": len(after_defects),
                "precision_estimate": precision,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    has_unfixed_visibility_defect = any(
        d.category in ("hidden_control", "visibility_regression") for d in after_defects
    )
    browser_ok = (not require_rendered_browser) or (
        rendered_browser_status in ("captured", "verified")
    )
    verdict = (
        "PASS"
        if (anti_cheat_ok and unblocked_mutations == 0 and not has_unfixed_visibility_defect and browser_ok)
        else "FAIL"
    )
    effective_pr_gate_verdict = "FAIL" if verdict == "FAIL" else gate_receipt.verdict
    visibility_regressions_count = len({d.selector for d in visibility_regressions})

    patch_receipt_path = out_path / "patch_receipt.json"
    patch_receipt_path.write_text(
        json.dumps(
            {
                "sandbox_html": str(sandbox_html_path),
                "sandbox_html_sha256": sha256_file(sandbox_html_path),
                "before_png_sha256": hashlib.sha256(before_png).hexdigest(),
                "after_png_sha256": hashlib.sha256(after_png).hexdigest(),
                "pixel_diff_ratio": pixel_diff,
                "pr_gate_verdict": effective_pr_gate_verdict,
                "anti_cheat_ok": anti_cheat_ok,
                "blocked_mutations_count": blocked_mutations,
                "unblocked_mutations_count": unblocked_mutations,
                "patch_attempts": [a.to_dict() for a in patch_attempts],
                "render_mode": render_mode,
                "is_rendered_browser": is_rendered_browser,
                "rendered_browser_status": rendered_browser_status,
                "rendered_browser_error": rendered_browser_error,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
    hunt_receipt_path = out_path / "hunt_receipt.json"

    receipt = HuntReceipt(
        url=url,
        verdict=verdict,
        verify_locked=verify_locked,
        defects_total=defects_total,
        defects_ranked=ranked_dicts,
        true_positive_defects=true_pos,
        precision_estimate=precision,
        auto_fixed_count=auto_fixed_count,
        auto_verified_count=auto_verified_count,
        auto_fix_rate=auto_fix_rate,
        locked_files_count=len(locked_paths),
        anti_cheat_ok=anti_cheat_ok,
        blocked_mutations_count=blocked_mutations,
        unblocked_mutations_count=unblocked_mutations,
        manifest_digest=manifest.manifest_digest if manifest is not None else "",
        pixel_diff_ratio=pixel_diff,
        pr_gate_verdict=effective_pr_gate_verdict,
        patch_attempts=[a.to_dict() for a in patch_attempts],
        artifacts={
            "defects_json": str(defects_json_path),
            "before_png": str(before_png_path),
            "after_png": str(after_png_path),
            "patch_receipt_json": str(patch_receipt_path),
            "hunt_receipt_json": str(hunt_receipt_path),
        },
        duration_ms=duration_ms,
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
        render_mode=render_mode,
        is_rendered_browser=is_rendered_browser,
        rendered_browser_status=rendered_browser_status,
        rendered_browser_error=rendered_browser_error,
        visibility_regressions_count=visibility_regressions_count,
    )

    hunt_receipt_path.write_text(
        json.dumps(receipt.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return receipt
