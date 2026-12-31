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

_CODE_FILENAME_RE = re.compile(
    r"(?<![a-zA-Z0-9_])[a-zA-Z0-9_./\\-]+\.(?:py|tsx?|jsx?|rs|blood|go|md|json|ya?ml|toml)\b",
    re.IGNORECASE,
)

_GH_DESKTOP_APP_RE = re.compile(
    r"\b(?:"
    r"audacity|ableton|fl\s*studio|logic\s+pro|pro\s*tools|garageband|cubase|obs\s+studio|daw|"
    r"blender|maya|cinema\s*4d|houdini|unreal\s+engine|unity\s+editor|godot|"
    r"autocad|solidworks|fusion\s*360|freecad|"
    r"photoshop|illustrator|figma|gimp|inkscape|krita|"
    r"premiere|after\s+effects|davinci\s+resolve|final\s+cut|canva|lightroom|"
    r"excel|powerpoint|libreoffice|notepad|"
    r"file\s+explorer|task\s+manager|control\s+panel|system\s+settings|"
    r"desktop\s+apps?|native\s+apps?|gui\s+apps?|window\s+layout|virtual\s+desktop|hdesk|"
    r"watchable\s+(?:pip|preview|desktop)|real\s+mouse|mouse\s+and\s+keyboard|"
    r"uia\s+tree|accessibility\s+tree"
    r")\b",
    re.IGNORECASE,
)

_REAPER_WORD_RE = re.compile(r"\breaper\b", re.IGNORECASE)
_REAPER_SYSTEMS_CTX_RE = re.compile(
    r"\b(?:"
    r"disk[-\s]?hygiene|disk[-\s]?reaper|hygiene|orphan|zombie|process|scratch|"
    r"worktree|reap\s+stale|stale|autopilot|gc|cleanup|prune|daemon|memory|cache|tmp"
    r")\b",
    re.IGNORECASE,
)
_REAPER_DAW_CUE_RE = re.compile(
    r"\b(?:"
    r"daw|audio|tracks?|midi|mix(?:ing)?|master(?:ing)?|stems?|score|orchestral|"
    r"synth|vst|plugin|fx|render|export|record(?:ing)?|reascript|cockos|"
    r"open|launch|gui|window|timeline|project|session|rpp"
    r")\b",
    re.IGNORECASE,
)

_AMBIGUOUS_DESKTOP_SPECS: tuple[tuple[str, re.Pattern[str], re.Pattern[str], re.Pattern[str]], ...] = (
    (
        "sketch",
        re.compile(r"\bsketch\b", re.IGNORECASE),
        re.compile(r"\b(?:sketch\s+out|rough\s+sketch|quick\s+sketch|initial\s+sketch)\b", re.IGNORECASE),
        re.compile(r"\b(?:open|launch|app|design|ui|canvas|vector|artboard|draw|in\s+sketch|figma|gui|window)\b", re.IGNORECASE),
    ),
    (
        "paint",
        re.compile(r"\bpaint\b", re.IGNORECASE),
        re.compile(r"\b(?:coat\s+of\s+paint|fresh\s+paint|paint\s+a\s+picture|paint\s+the\s+town)\b", re.IGNORECASE),
        re.compile(r"\b(?:open|launch|draw|in\s+paint|ms\s*paint|app|canvas|image|pixel|brush|gui|window)\b", re.IGNORECASE),
    ),
    (
        "finder",
        re.compile(r"\bfinder\b", re.IGNORECASE),
        re.compile(r"\b(?:path|bug|root|dup(?:licate)?|dead\s+code|symbol|file)\s+finder\b", re.IGNORECASE),
        re.compile(r"\b(?:open|launch|in\s+finder|mac(?:os)?\s+finder|finder\s+window|app|gui|window|folder|(?:reveal|show)\s+in\s+finder)\b", re.IGNORECASE),
    ),
    (
        "calculator",
        re.compile(r"\bcalculator\b", re.IGNORECASE),
        re.compile(r"\b(?:cost|hash|risk|score|roi|size|token|price|budget|eta)\s+calculator\b", re.IGNORECASE),
        re.compile(r"\b(?:open|launch|in\s+calculator|windows\s+calculator|app|gui|window|desktop)\b", re.IGNORECASE),
    ),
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
    r"chrome|chromium|microsoft\s+edge|msedge|firefox|safari|"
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

_EDGE_NON_BROWSER_RE = re.compile(
    r"\b(?:edge[-\s]cases?|graph\s+edges?|symbol\s+edges?|cutting[-\s]edge|bleeding[-\s]edge|edge\s+nodes?|edge\s+rout(?:er|ing))\b",
    re.IGNORECASE,
)
_EDGE_WORD_RE = re.compile(r"\bedge\b", re.IGNORECASE)
_EDGE_BROWSER_CTX_RE = re.compile(
    r"\b(?:browser|tabs?|window|open|launch|click|navigate|url|https?|localhost|web|site|page|(?:test\s+)?in\s+edge)\b",
    re.IGNORECASE,
)

_GH_VALID_SURFACES = frozenset({"desktop", "browser", "hybrid"})


def _strip_code_filenames(text: str) -> str:
    return _CODE_FILENAME_RE.sub(" ", text)


def _match_reaper_daw(text: str) -> str | None:
    if not _REAPER_WORD_RE.search(text):
        return None
    if _REAPER_SYSTEMS_CTX_RE.search(text):
        return None
    if _REAPER_DAW_CUE_RE.search(text):
        return "reaper"
    return None


def _match_ambiguous_desktop_app(text: str) -> str | None:
    for term, word_re, reject_re, cue_re in _AMBIGUOUS_DESKTOP_SPECS:
        if not word_re.search(text):
            continue
        scrubbed = reject_re.sub(" ", text)
        if word_re.search(scrubbed) and cue_re.search(scrubbed):
            return term
    return None


def _match_edge_browser(text: str) -> str | None:
    scrubbed = _EDGE_NON_BROWSER_RE.sub(" ", text)
    if _EDGE_WORD_RE.search(scrubbed) and _EDGE_BROWSER_CTX_RE.search(scrubbed):
        return "edge"
    return None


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
        matchable = _strip_code_filenames(cleaned)
        desktop_reasons: list[str] = []
        app_match = _GH_DESKTOP_APP_RE.search(matchable)
        if app_match:
            desktop_reasons.append(f"desktop_term:{app_match.group(0).lower()}")
        else:
            reaper_match = _match_reaper_daw(matchable)
            if reaper_match:
                desktop_reasons.append(f"desktop_term:{reaper_match}")
            else:
                ambig_match = _match_ambiguous_desktop_app(matchable)
                if ambig_match:
                    desktop_reasons.append(f"desktop_term:{ambig_match}")
        action_match = _GH_DESKTOP_ACTION_RE.search(matchable)
        if action_match:
            desktop_reasons.append(f"desktop_action:{action_match.group(0).lower()}")

        browser_match = _GH_BROWSER_RE.search(matchable)
        browser_term = browser_match.group(0).lower() if browser_match else _match_edge_browser(matchable)
        has_desktop = bool(desktop_reasons)
        has_browser = browser_term is not None

        if has_desktop or has_browser:
            if has_desktop and has_browser:
                surface = "hybrid"
                confidence = 0.95
                reason = ",".join([*desktop_reasons, f"browser_term:{browser_term}"])
            elif has_desktop:
                surface = "desktop"
                confidence = 0.92
                reason = ",".join(desktop_reasons)
            else:
                surface = "browser"
                confidence = 0.92
                reason = f"browser_term:{browser_term}"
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
