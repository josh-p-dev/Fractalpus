"""Single authoritative runtime policy kernel for Canon Law 1 (Hybrid Read / Hardware Write).

Enforces that all Ghost Hands mutations execute through genuine OS hardware-level
mouse/keyboard input while allowing read-only perception (UIA/AX tree, WGC/DXGI
captures/bounds) and blocking all hard-banned hollowing/bypass shortcuts.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

READ_ONLY_PERCEPTION_ACTIONS: frozenset[str] = frozenset(
    {
        "uia_probe", "uia_snapshot", "uia_read", "axtree", "axtree_snapshot",
        "ax_read", "wgc_capture", "dxgi_capture", "screenshot", "capture",
        "bounds_read", "window_bounds", "window_info", "list_windows",
        "inspect", "read", "snapshot", "vision_probe", "pixel_diff", "probe", "status",
    }
)

HARDWARE_INPUT_ACTIONS: frozenset[str] = frozenset(
    {
        "move", "mouse_move", "click", "left_click", "right_click",
        "double_click", "middle_click", "mouse_click", "mouse_down", "mouse_up",
        "drag", "drag_drop", "mouse_drag", "scroll", "scroll_horizontal",
        "mouse_scroll", "wheel", "key_down", "key_up", "key_press", "press_key",
        "key_chord", "hotkey", "type_unicode", "type_text", "text_input",
        "scancode", "send_input", "cgevent", "uinput",
    }
)

# (rule_code, category, compiled_pattern, label)
BANNED_BYPASS_RULES: tuple[tuple[str, str, re.Pattern[str], str], ...] = (
    ("CANON_LAW1_BLENDER_HEADLESS", "dcc_headless_bypass", re.compile(r"\bblender\b[^\n]*--background\b", re.IGNORECASE), "blender --background"),
    ("CANON_LAW1_BLENDER_PYTHON", "dcc_headless_bypass", re.compile(r"\bblender\b[^\n]*--python\b", re.IGNORECASE), "blender --python"),
    ("CANON_LAW1_HEADLESS_BG", "dcc_headless_bypass", re.compile(r"(?:^|\s)--background\b", re.IGNORECASE), "--background"),
    ("CANON_LAW1_HEADLESS_PY", "dcc_headless_bypass", re.compile(r"(?:^|\s)--python\b", re.IGNORECASE), "--python"),
    ("CANON_LAW1_BPY_BYPASS", "dcc_headless_bypass", re.compile(r"\bbpy\b", re.IGNORECASE), "bpy"),
    ("CANON_LAW1_FLUIDSYNTH_CLI", "daw_cli_bypass", re.compile(r"\bfluidsynth\b", re.IGNORECASE), "fluidsynth"),
    ("CANON_LAW1_REAPER_RENDER", "daw_cli_bypass", re.compile(r"\breaper\b[^\n]*-renderproject\b", re.IGNORECASE), "reaper -renderproject"),
    ("CANON_LAW1_RENDERPROJECT_FLAG", "daw_cli_bypass", re.compile(r"(?:^|\s)-renderproject\b", re.IGNORECASE), "-renderproject"),
    ("CANON_LAW1_HTTP_URLLIB", "http_api_download_bypass", re.compile(r"\burllib\b", re.IGNORECASE), "urllib"),
    ("CANON_LAW1_HTTP_CURL", "http_api_download_bypass", re.compile(r"\bcurl\b", re.IGNORECASE), "curl"),
    ("CANON_LAW1_HTTP_WGET", "http_api_download_bypass", re.compile(r"\bwget\b", re.IGNORECASE), "wget"),
    ("CANON_LAW1_HTTP_REQUESTS", "http_api_download_bypass", re.compile(r"\brequests\.(?:get|post|put|delete|request)\b", re.IGNORECASE), "requests"),
    ("CANON_LAW1_HTTP_HTTPX", "http_api_download_bypass", re.compile(r"\bhttpx\.(?:get|post|put|delete|request)\b", re.IGNORECASE), "httpx"),
    ("CANON_LAW1_API_DOWNLOAD", "http_api_download_bypass", re.compile(r"\b(?:api_download|cli_bypass|api_bypass)\b", re.IGNORECASE), "api_bypass"),
    ("CANON_LAW1_CDP_EVAL", "cdp_js_injection", re.compile(r"\bRuntime\.evaluate\b"), "Runtime.evaluate"),
    ("CANON_LAW1_CDP_INJECT", "cdp_js_injection", re.compile(r"\bPage\.addScriptToEvaluateOnNewDocument\b"), "Page.addScriptToEvaluateOnNewDocument"),
    ("CANON_LAW1_WIN32_WM_SETTEXT", "win32_message_injection", re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE), "WM_SETTEXT"),
    ("CANON_LAW1_WIN32_SENDMESSAGE", "win32_message_injection", re.compile(r"\bSendMessage[AW]?\b", re.IGNORECASE), "SendMessage"),
    ("CANON_LAW1_WIN32_POSTMESSAGE", "win32_message_injection", re.compile(r"\bPostMessage[AW]?\b", re.IGNORECASE), "PostMessage"),
    ("CANON_LAW1_PRIVATE_OSC", "private_osc_rpc_bypass", re.compile(r"\b(?:osc_bypass|private_osc|pythonosc|osc_client)\b", re.IGNORECASE), "private_osc"),
    ("CANON_LAW1_PRIVATE_RPC", "private_osc_rpc_bypass", re.compile(r"\b(?:rpc_bypass|private_rpc)\b", re.IGNORECASE), "private_rpc"),
)


@dataclass(frozen=True)
class CanonLaw1Receipt:
    """Structured runtime decision receipt emitted by the Canon Law 1 policy kernel."""

    allowed: bool
    verdict: str
    rule_code: str
    category: str
    matched_pattern: str
    reason: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iter_payload_strings(obj: Any) -> Iterable[str]:
    if isinstance(obj, str):
        if obj:
            yield obj
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str) and k:
                yield k
            yield from _iter_payload_strings(v)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            yield from _iter_payload_strings(item)


def scan_banned_bypasses(payload: Any) -> list[tuple[str, str, str]]:
    """Scan arbitrary text/mapping/sequence payloads for banned Canon Law 1 bypasses.

    Returns a deduplicated list of ``(rule_code, category, matched_pattern)`` tuples.
    """
    hits: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for text in _iter_payload_strings(payload):
        for rule_code, category, pattern, label in BANNED_BYPASS_RULES:
            if label in seen:
                continue
            if pattern.search(text):
                seen.add(label)
                hits.append((rule_code, category, label))
    return hits


def evaluate_canon_law1_action(
    action: str,
    target: str = "",
    context: Mapping[str, Any] | None = None,
) -> CanonLaw1Receipt:
    """Evaluate an action dispatch against Canon Law 1 (Hybrid Read / Hardware Write)."""
    ts = _utc_now_iso()
    hits = scan_banned_bypasses((action or "", target or "", context or {}))
    if hits:
        rule_code, category, matched_pattern = hits[0]
        return CanonLaw1Receipt(
            allowed=False,
            verdict="BLOCKED",
            rule_code=rule_code,
            category=category,
            matched_pattern=matched_pattern,
            reason=(
                f"Canon Law 1 violation ({category}): banned bypass shortcut "
                f"'{matched_pattern}' is forbidden; use genuine OS hardware input."
            ),
            timestamp_utc=ts,
        )

    norm_action = (action or "").strip().lower()
    if norm_action in READ_ONLY_PERCEPTION_ACTIONS:
        return CanonLaw1Receipt(
            allowed=True,
            verdict="ALLOWED",
            rule_code="CANON_LAW1_READ_ONLY_PERCEPTION",
            category="read_only_perception",
            matched_pattern="",
            reason="Allowed read-only perception under Canon Law 1.",
            timestamp_utc=ts,
        )
    if norm_action in HARDWARE_INPUT_ACTIONS:
        return CanonLaw1Receipt(
            allowed=True,
            verdict="ALLOWED",
            rule_code="CANON_LAW1_HARDWARE_INPUT",
            category="hardware_input",
            matched_pattern="",
            reason="Allowed genuine OS hardware input under Canon Law 1.",
            timestamp_utc=ts,
        )
    return CanonLaw1Receipt(
        allowed=True,
        verdict="ALLOWED",
        rule_code="CANON_LAW1_PASS",
        category="neutral_action",
        matched_pattern="",
        reason="No Canon Law 1 bypass shortcut detected.",
        timestamp_utc=ts,
    )
