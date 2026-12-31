"""Drop-in cell providing Ghost Hands S0 + optional S1 GUI/desktop/visual-QA intent reflex."""

from __future__ import annotations

import re
from typing import Any

from fractalpus.do_cells.s0_precision_leaf import try_s0_fast_path
from fractalpus.do_cells.s1_router_cell import handle as route_s1

CELL_META: dict[str, Any] = {
    "name": "ghost_hands_reflex",
    "phase": "post_route",
    "priority": 90,
}

_GH_DESKTOP_APP_RE = re.compile(
    r"\b(?:"
    r"audacity|ableton|fl\s*studio|logic\s+pro|reaper|pro\s*tools|garageband|cubase|obs\s+studio|daw|"
    r"blender|maya|cinema\s*4d|houdini|unreal\s+engine|unity\s+editor|godot|"
    r"autocad|solidworks|fusion\s*360|freecad|"
    r"photoshop|illustrator|figma|sketch|gimp|inkscape|krita|"
    r"premiere|after\s+effects|davinci\s+resolve|final\s+cut|canva|lightroom|"
    r"excel|powerpoint|libreoffice|notepad|calculator|paint|"
    r"file\s+explorer|finder|task\s+manager|control\s+panel|system\s+settings|"
    r"desktop\s+apps?|native\s+apps?|gui\s+apps?|window\s+layout|virtual\s+desktop|hdesk|"
    r"watchable\s+(?:pip|preview|desktop)|real\s+mouse|mouse\s+and\s+keyboard|"
    r"uia\s+tree|accessibility\s+tree"
    r")\b",
    re.IGNORECASE,
)

_GH_DESKTOP_ACTION_RE = re.compile(
    r"\b(?:open|launch|focus|click|double[-\s]?click|right[-\s]?click|drag|screenshot|capture|record|render)\b"
    r"(?:\s+[a-z0-9_'\".:/-]+){0,4}\s+"
    r"\b(?:window|dialog|modal|menu|toolbar|button|canvas|viewport|timeline|track|vocal|scene|mesh|angle|layer|slide|spreadsheet|app|desktop|screen)\b",
    re.IGNORECASE,
)

_GH_BROWSER_RE = re.compile(
    r"(?:https?://\S+|\b(?:"
    r"localhost(?::\d+)?|127\.0\.0\.1(?::\d+)?|"
    r"(?:open|launch|navigat(?:e|es|ed|ing)|brows(?:e|es|ed|ing)|"
    r"automat(?:e|es|ed|ing)|driv(?:e|es|ing)|click(?:s|ed|ing)?|"
    r"fill(?:s|ed|ing)?|submit(?:s|ted|ting)?|captur(?:e|es|ed|ing)|"
    r"screenshot(?:s|ted|ting)?|record(?:s|ed|ing)?|hover(?:s|ed|ing)?|"
    r"scroll(?:s|ed|ing)?|smoke[-\s]?test(?:s|ed|ing)?)"
    r"(?:\s+[a-z0-9_'\".:/-]+){0,4}\s+browser|"
    r"chrome|chromium|edge|firefox|safari|"
    r"web\s*app|webapp|website|webpage|frontend|landing\s+page|"
    r"mobile\s+(?:view|viewport|layout)|on\s+mobile|tablet\s+(?:view|viewport|layout)|"
    r"responsive\s+(?:layout|design|check)|viewport|devtools|console\s+errors|"
    r"(?:checkout|signup|sign[-\s]?up|login|log[-\s]?in|onboarding|user|booking|payment|cart)\s+flow|"
    r"test\s+the\s+(?:\w+\s+){0,3}flow|"
    r"visual\s+(?:qa|regression)|"
    r"(?:verify|check|inspect)\s+the\s+ui|"
    r"smoke[-\s]?test\s+the\s+(?:app|site|ui|page)|"
    r"(?:fill|submit)\s+(?:in\s+)?the\s+form|"
    r"click\s+through|hover\s+over|take\s+a\s+screenshot"
    r")\b)",
    re.IGNORECASE,
)

_GH_VALID_SURFACES = frozenset({"desktop", "browser", "hybrid"})


def _format_ghost_hands_hint(surface: str) -> str:
    return (
        f"[GHOST HANDS AUTO-ROUTE | surface={surface} | watchable_preview=on] "
        "Engage Ghost Hands (desktop/act/browse) + Watchable Preview for this GUI/visual task."
    )


def classify_ghost_hands_intent(
    text: str,
    *,
    use_s1: bool = False,
    s1_ask_fn: Any = None,
) -> dict[str, Any]:
    """Classify GUI/desktop/creative/visual-QA intent via S0 regex and optional S1 hook."""
    cleaned = text.strip() if isinstance(text, str) else ""
    if cleaned:
        desktop_reasons: list[str] = []
        app_match = _GH_DESKTOP_APP_RE.search(cleaned)
        if app_match:
            desktop_reasons.append(f"desktop_term:{app_match.group(0).lower()}")
        action_match = _GH_DESKTOP_ACTION_RE.search(cleaned)
        if action_match:
            desktop_reasons.append(f"desktop_action:{action_match.group(0).lower()}")

        browser_match = _GH_BROWSER_RE.search(cleaned)
        has_desktop = bool(desktop_reasons)
        has_browser = browser_match is not None

        if has_desktop or has_browser:
            if has_desktop and has_browser:
                surface = "hybrid"
                confidence = 0.95
                reason = ",".join([*desktop_reasons, f"browser_term:{browser_match.group(0).lower()}"])
            elif has_desktop:
                surface = "desktop"
                confidence = 0.92
                reason = ",".join(desktop_reasons)
            else:
                surface = "browser"
                confidence = 0.92
                reason = f"browser_term:{browser_match.group(0).lower()}"
            return {
                "matched": True,
                "surface": surface,
                "tier": "S0",
                "confidence": confidence,
                "reason": reason,
                "preview_recommended": True,
                "route": "GHOST_HANDS_AUTO",
                "hint": _format_ghost_hands_hint(surface),
            }

        if use_s1 and callable(s1_ask_fn):
            try:
                s1_res = s1_ask_fn(cleaned)
                if isinstance(s1_res, dict) and s1_res.get("matched"):
                    raw_surface = str(s1_res.get("surface") or "hybrid").strip().lower()
                    surface = raw_surface if raw_surface in _GH_VALID_SURFACES else "hybrid"
                    reason = str(s1_res.get("reason") or "s1_classifier_match").strip() or "s1_classifier_match"
                    try:
                        confidence = float(s1_res.get("confidence", 0.78))
                    except (TypeError, ValueError):
                        confidence = 0.78
                    return {
                        "matched": True,
                        "surface": surface,
                        "tier": "S1",
                        "confidence": confidence,
                        "reason": reason,
                        "preview_recommended": True,
                        "route": "GHOST_HANDS_AUTO",
                        "hint": _format_ghost_hands_hint(surface),
                    }
                if isinstance(s1_res, bool) and s1_res:
                    return {
                        "matched": True,
                        "surface": "hybrid",
                        "tier": "S1",
                        "confidence": 0.75,
                        "reason": "s1_classifier_match",
                        "preview_recommended": True,
                        "route": "GHOST_HANDS_AUTO",
                        "hint": _format_ghost_hands_hint("hybrid"),
                    }
            except Exception:  # noqa: BLE001, S110
                pass

    return {
        "matched": False,
        "surface": "none",
        "tier": "S0",
        "confidence": 0.0,
        "reason": "no_gui_intent_detected",
        "preview_recommended": False,
        "route": "PASS_THROUGH",
        "hint": "",
    }


def build_ghost_hands_reflex_hint(
    text: str,
    *,
    use_s1: bool = False,
    s1_ask_fn: Any = None,
) -> str:
    """Return the Ghost Hands auto-route hint string when intent matches, else empty."""
    return str(classify_ghost_hands_intent(text, use_s1=use_s1, s1_ask_fn=s1_ask_fn)["hint"])


def handle(ctx: dict[str, Any]) -> dict[str, Any]:
    """Post-route cell hook attaching Ghost Hands reflex metadata when matched."""
    outcome = ctx.get("route_outcome")
    intent = ctx.get("intent")
    reflex = classify_ghost_hands_intent(str(intent or ""), use_s1=False)
    if isinstance(outcome, dict) and reflex["matched"]:
        outcome.setdefault("ghost_hands_reflex", reflex)

    result: dict[str, Any] = {}
    if intent and not reflex["matched"]:
        s0_receipt = try_s0_fast_path(
            ctx,
            cache=ctx.get("cache"),
            ops_dir=ctx.get("ops_dir"),
        )
        if s0_receipt is not None:
            if isinstance(outcome, dict):
                outcome.setdefault("s0_fast_path", s0_receipt)
            result["s0_fast_path"] = s0_receipt
        elif ctx.get("use_s1_router"):
            s1_result = route_s1(ctx)
            if isinstance(outcome, dict):
                outcome.setdefault("s1_route", s1_result)
            result["s1_route"] = s1_result
    return result
