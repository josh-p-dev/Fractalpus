"""Thin drop-in micro-kernel router for Fractalpus /do backed by smartscript_depot."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from fractalpus.do_cells import discover_cells
from fractalpus.do_cells.pin_rollback import PinRollbackManager

try:
    from smartscript_depot import __version__ as _DEPOT_VERSION
except ImportError:
    _DEPOT_VERSION = None  # type: ignore[assignment]
try:
    from smartscript_depot.constitution.kernel import sign_receipt as _depot_sign_receipt
except ImportError:
    _depot_sign_receipt = None
try:
    from smartscript_depot.core.algebra import (
        AlgebraicResult,
        Comb,
        ExecContext,
        FanOut,
        Invoke,
        Pipe,
    )
    _HAS_ALGEBRA = True
except ImportError:
    AlgebraicResult = Comb = ExecContext = FanOut = Invoke = Pipe = None  # type: ignore[assignment]
    _HAS_ALGEBRA = False
try:
    from smartscript_depot.core.factory import SmartScriptFactory
    _HAS_FACTORY = True
except ImportError:
    SmartScriptFactory = None  # type: ignore[assignment]
    _HAS_FACTORY = False
try:
    from smartscript_depot.meta.do_router import DoRouter as DepotDoRouter
    _HAS_META_DO_ROUTER = True
except ImportError:
    DepotDoRouter = None  # type: ignore[assignment]
    _HAS_META_DO_ROUTER = False

_DEPOT_ACTIVE: bool = bool(_HAS_ALGEBRA and _HAS_FACTORY and _depot_sign_receipt is not None)
_ALGEBRA_PIPELINE: str = (
    "smartscript_depot.algebra(Pipe>>FanOut|SmartScriptFactory)"
    if _DEPOT_ACTIVE
    else "stdlib_fallback"
)
_EPHEMERAL_SECRET: str | None = None


def _stdlib_sign_receipt(receipt: Mapping[str, Any], secret_key: str) -> dict[str, Any]:
    """Pure-stdlib canonical JSON + HMAC-SHA256 fallback when depot wheel is absent."""
    if not isinstance(secret_key, str) or not secret_key.strip():
        raise ValueError("secret_key must be a non-empty string")
    unsigned = {k: v for k, v in receipt.items() if k != "signature"}
    canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    return {**unsigned, "signature": hmac.new(secret_key.encode("utf-8"), canonical, hashlib.sha256).hexdigest()}


def _sign_receipt(receipt: Mapping[str, Any], secret_key: str) -> dict[str, Any]:
    return _depot_sign_receipt(receipt, secret_key) if _depot_sign_receipt is not None else _stdlib_sign_receipt(receipt, secret_key)


def _resolve_receipt_secret(explicit: str | None = None) -> str:
    """Resolve receipt HMAC secret from explicit arg, env, or ephemeral key."""
    global _EPHEMERAL_SECRET
    if explicit and explicit.strip():
        return explicit.strip()
    env_key = os.environ.get("FRACTALPUS_DO_RECEIPT_KEY", "").strip()
    if env_key:
        return env_key
    if _EPHEMERAL_SECRET is None:
        _EPHEMERAL_SECRET = secrets.token_hex(32)
    return _EPHEMERAL_SECRET


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _run_guards(ctx: dict[str, Any]) -> dict[str, Any] | None:
    for cell in discover_cells("guard"):
        out = cell["handle"](ctx) or {}
        if out.get("blocked") or out.get("halted"):
            return out
    return None


def _run_pre_route(ctx: dict[str, Any]) -> dict[str, Any] | None:
    for cell in discover_cells("pre_route"):
        out = cell["handle"](ctx) or {}
        if out.get("route") == "S0_FAST_PATH" or out.get("status") == "s0_fast_path":
            return out
    return None


def _run_route_stage(ctx: dict[str, Any], pin_state: dict[str, Any]) -> dict[str, Any]:
    if pin_state.get("circuit_open"):
        return {
            "status": "ok",
            "route": "STAGE1_PASSTHROUGH",
            "circuit_open": True,
            "stage_fallback": pin_state.get("stage_fallback", 1),
            "tier": "S0",
            "llm_calls": 0,
        }
    pin_mgr = ctx["pin_manager"]
    try:
        route_outcome: dict[str, Any] = {"status": "ok", "route": "PASS_THROUGH"}
        for cell in discover_cells("route"):
            out = cell["handle"](ctx) or {}
            if out:
                route_outcome = out
                break
        if hasattr(pin_mgr, "record_success"):
            pin_mgr.record_success()
        ctx["route_outcome"] = route_outcome
        for cell in discover_cells("post_route"):
            cell["handle"](ctx)
        return route_outcome
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
        fail_state = pin_mgr.record_failure(err_msg)
        return {
            "status": "error",
            "route": "ROUTER_ERROR",
            "error": err_msg,
            "rolled_back": bool(fail_state.get("rolled_back")),
            "circuit_open": bool(fail_state.get("circuit_open")),
            "stage_fallback": fail_state.get("stage_fallback"),
        }


def _build_depot_pipeline() -> Any:
    """Pre-compile the algebraic /do pipeline once at module load."""
    def _guard_fn(ctx: dict[str, Any], _ectx: Any) -> Any:
        hit = _run_guards(ctx)
        return AlgebraicResult(value=hit, ok=False, verdict="VIOLATION") if hit is not None else AlgebraicResult(value=ctx, ok=True)

    def _pre_fn(ctx: dict[str, Any], _ectx: Any) -> Any:
        hit = _run_pre_route(ctx)
        return AlgebraicResult(value=hit, ok=False, verdict="ALIGNED") if hit is not None else AlgebraicResult(value=None, ok=True)

    guard_c = Comb(_guard_fn, op="do_guard")
    pre_c = Comb(_pre_fn, op="do_pre_route")
    pin_c = Comb(lambda ctx, _ectx: AlgebraicResult(value=ctx["pin_manager"].load_pin(), ok=True), op="do_load_pin")
    route_c = Comb(lambda pair, ectx: AlgebraicResult(value=_run_route_stage(ectx.inputs, pair[1]), ok=True), op="do_route")
    graph = Pipe(guard_c, FanOut(pre_c, pin_c)) >> route_c
    return SmartScriptFactory.compose("fractalpus_do_pipeline", graph)


_PIPELINE_CLS: Any = _build_depot_pipeline() if _DEPOT_ACTIVE else None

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
    r"browser|chrome|chromium|edge|firefox|safari|"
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
            except Exception:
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


def dispatch_do(
    intent: str,
    *,
    target_paths: list[str] | None = None,
    dry_run: bool = False,
    allow_auto_compose: bool = True,
    escape_valve_reason: str | None = None,
    caller_tier: str = "L3",
    caller_role: str = "builder",
    caller_cid: str = "",
    repo_root: Path | None = None,
    ops_dir: Path | None = None,
    stack_context: dict[str, Any] | None = None,
    cache: dict[str, Any] | None = None,
    ask_fn: Any = None,
    receipt_secret: str | None = None,
    pin_manager: Any = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Dispatch a do.request.v1 through discovered cells and return a signed receipt."""
    started = time.perf_counter()
    secret = _resolve_receipt_secret(receipt_secret)
    effective_ops = Path(ops_dir) if ops_dir is not None else Path(".ops")
    pin_mgr = pin_manager if pin_manager is not None else PinRollbackManager(effective_ops / "smartscripts" / "active_do.pin.json")
    request_id = uuid4().hex[:16]
    ctx: dict[str, Any] = {
        "schema_version": "do.request.v1",
        "request_id": request_id,
        "intent": intent,
        "scope": {"target_paths": list(target_paths or [])},
        "constraints": {"dry_run": dry_run, "allow_auto_compose": allow_auto_compose, "escape_valve_reason": escape_valve_reason},
        "caller": {"tier": caller_tier, "role": caller_role, "cid": caller_cid},
        "ops_dir": effective_ops,
        "repo_root": repo_root,
        "stack_context": stack_context,
        "cache": cache,
        "ask_fn": ask_fn,
        "env": env,
        "pin_manager": pin_mgr,
    }
    if _PIPELINE_CLS is not None:
        res = _PIPELINE_CLS.graph(ctx, ExecContext(inputs=ctx))
        payload = res.value[0] if isinstance(res.value, tuple) else res.value
    else:
        payload = _run_guards(ctx) or _run_pre_route(ctx) or _run_route_stage(ctx, pin_mgr.load_pin())

    receipt: dict[str, Any] = {
        "schema_version": "do.receipt.v1",
        "request_id": request_id,
        "intent": intent,
        "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
        "issued_utc": _now_utc(),
    }
    receipt.update(payload)
    receipt["depot_backend_active"] = _DEPOT_ACTIVE
    receipt["depot_version"] = _DEPOT_VERSION
    receipt["algebra_pipeline"] = _ALGEBRA_PIPELINE
    gh_reflex = classify_ghost_hands_intent(intent, use_s1=False)
    if gh_reflex["matched"]:
        receipt["ghost_hands_reflex"] = gh_reflex
    return _sign_receipt(receipt, secret)


class DoRouter:
    """Thin facade binding default paths and signing config for dispatch_do."""

    def __init__(
        self,
        *,
        ops_dir: Path | None = None,
        repo_root: Path | None = None,
        receipt_secret: str | None = None,
        pin_manager: Any = None,
    ) -> None:
        self.ops_dir = ops_dir
        self.repo_root = repo_root
        self.receipt_secret = receipt_secret
        self.pin_manager = pin_manager

    def dispatch(self, intent: str, **kwargs: Any) -> dict[str, Any]:
        """Dispatch an intent using router defaults overridden by kwargs."""
        kwargs.setdefault("ops_dir", self.ops_dir)
        kwargs.setdefault("repo_root", self.repo_root)
        kwargs.setdefault("receipt_secret", self.receipt_secret)
        kwargs.setdefault("pin_manager", self.pin_manager)
        return dispatch_do(intent, **kwargs)
