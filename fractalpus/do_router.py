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
from fractalpus.do_cells.ghost_hands_reflex_cell import (
    build_ghost_hands_reflex_hint,
    classify_ghost_hands_intent,
)
from fractalpus.do_cells.pin_rollback import PinRollbackManager

__all__ = ["DoRouter", "build_ghost_hands_reflex_hint", "classify_ghost_hands_intent", "dispatch_do"]

try:
    from smartscript_depot import __version__ as _DEPOT_VERSION
    from smartscript_depot.constitution.kernel import (
        sign_receipt as _depot_sign_receipt,
    )
    from smartscript_depot.core.algebra import (
        AlgebraicResult,
        Comb,
        ExecContext,
        FanOut,
        Invoke,
        Pipe,
    )
    from smartscript_depot.core.factory import SmartScriptFactory
    from smartscript_depot.meta.do_router import DoRouter as DepotDoRouter
    _HAS_ALGEBRA = _HAS_FACTORY = _HAS_META_DO_ROUTER = True
except ImportError:
    _DEPOT_VERSION = _depot_sign_receipt = AlgebraicResult = Comb = ExecContext = FanOut = Invoke = Pipe = SmartScriptFactory = DepotDoRouter = None  # type: ignore[assignment]
    _HAS_ALGEBRA = _HAS_FACTORY = _HAS_META_DO_ROUTER = False

_DEPOT_ACTIVE: bool = bool(_HAS_ALGEBRA and _HAS_FACTORY and _depot_sign_receipt is not None)
_ALGEBRA_PIPELINE: str = (
    "smartscript_depot.algebra(Pipe>>FanOut|SmartScriptFactory)"
    if _DEPOT_ACTIVE
    else "stdlib_fallback"
)
_EPHEMERAL_SECRET: str | None = None
_AUTO_COMPOSE_STOPWORDS: frozenset[str] = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "do", "for", "from",
    "in", "into", "is", "it", "my", "of", "on", "or", "our", "run", "that",
    "the", "then", "this", "to", "with",
})
_AUTO_COMPOSE_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_CRYSTALLIZED_EXT_PRIORITY: dict[str, int] = {
    ".smartscript.json": 4,
    ".json": 3,
    ".yaml": 2,
    ".yml": 2,
    ".py": 1,
}


def _tokenize_intent(text: str) -> set[str]:
    return {
        tok
        for tok in _AUTO_COMPOSE_TOKEN_RE.findall(text.lower())
        if len(tok) >= 2 and tok not in _AUTO_COMPOSE_STOPWORDS
    }


def _collect_text_fields(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            out.append(stripped)
    elif isinstance(value, list):
        for item in value:
            _collect_text_fields(item, out)


def _crystallized_file_priority(path: Path) -> int:
    name_lower = path.name.lower()
    if name_lower.endswith(".pin.json"):
        return 0
    if name_lower.endswith(".smartscript.json"):
        return _CRYSTALLIZED_EXT_PRIORITY[".smartscript.json"]
    return _CRYSTALLIZED_EXT_PRIORITY.get(path.suffix.lower(), 0)


def _lookup_crystallized_smartscript(intent: str, repo_root: Path) -> dict[str, Any] | None:
    """Fast deterministic S0 lookup across .ops/smartscripts/ and compositions/."""
    intent_lower = intent.strip().lower()
    intent_tokens = _tokenize_intent(intent_lower)
    if not intent_tokens:
        return None

    candidate_dirs = [
        repo_root / ".ops" / "smartscripts",
        repo_root / ".ops" / "smartscripts" / "compositions",
    ]
    seen_paths: set[Path] = set()
    best: tuple[tuple[int, int, str], dict[str, Any]] | None = None

    for base_dir in candidate_dirs:
        if not base_dir.is_dir():
            continue
        try:
            entries = sorted(base_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for path in entries:
            if not path.is_file() or path in seen_paths:
                continue
            prio = _crystallized_file_priority(path)
            if prio <= 0:
                continue
            seen_paths.add(path)

            manifest: dict[str, Any] = {}
            text_parts: list[str] = [path.stem.replace("-", " ").replace("_", " ")]
            if path.suffix.lower() == ".json":
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        manifest = raw
                except (OSError, json.JSONDecodeError, ValueError):
                    manifest = {}

            for key in ("skill_id", "id", "name", "intent", "goal", "summary", "triggers", "keywords", "description", "pack_ids"):
                if key in manifest:
                    _collect_text_fields(manifest.get(key), text_parts)

            candidate_tokens = _tokenize_intent(" ".join(text_parts))
            overlap = len(intent_tokens & candidate_tokens)
            skill_id = str(manifest.get("skill_id") or manifest.get("id") or path.stem)
            exact_hit = any(
                needle and len(needle) >= 3 and needle in intent_lower
                for needle in (
                    skill_id.lower(),
                    path.stem.lower(),
                    str(manifest.get("name") or "").strip().lower(),
                )
            )
            if overlap < 2 and not (overlap >= 1 and exact_hit):
                continue

            pack_ids_raw = manifest.get("pack_ids")
            pack_ids = [str(p) for p in pack_ids_raw if p] if isinstance(pack_ids_raw, list) else []
            summary = str(manifest.get("summary") or manifest.get("description") or f"Crystallized SmartScript: {skill_id}")
            score_key = (overlap + (2 if exact_hit else 0), prio, path.as_posix())
            plan = {
                "matched": True,
                "source": "crystallized",
                "matched_script": str(path),
                "skill_id": skill_id,
                "pack_ids": pack_ids,
                "summary": summary,
                "tier_used": "s0",
            }
            if best is None or score_key > best[0]:
                best = (score_key, plan)

    return best[1] if best is not None else None


def _resolve_auto_compose(
    intent: str,
    *,
    repo_root: Path,
) -> dict[str, Any] | None:
    """Fail-open S0 auto-compose resolution: crystallized first, then dynamic port-graph."""
    try:
        crystallized = _lookup_crystallized_smartscript(intent, repo_root)
        if crystallized is not None:
            result: dict[str, Any] = {
                "route": "AUTO_COMPOSE_CRYSTALLIZED",
                "auto_compose": crystallized,
                "matched_script": crystallized["matched_script"],
                "smartscript_plan": crystallized,
            }
            if crystallized.get("pack_ids"):
                result["pack_ids"] = list(crystallized["pack_ids"])
            return result
    except Exception:  # noqa: BLE001, S110
        pass

    try:
        from fractalpus.smartscripts.autonomic_compose_hook import suggest_composition

        suggestion = suggest_composition(intent, repo_root=repo_root)
        if isinstance(suggestion, dict) and suggestion.get("matched"):
            pack_ids = list(suggestion.get("pack_ids") or [])
            return {
                "route": "AUTO_COMPOSE_DYNAMIC",
                "auto_compose": {
                    "matched": True,
                    "source": "dynamic",
                    "tier_used": suggestion.get("tier_used", "s0"),
                    "pack_ids": pack_ids,
                    "summary": suggestion.get("summary", ""),
                    "command": suggestion.get("command", ""),
                },
                "smartscript_plan": suggestion,
                "pack_ids": pack_ids,
            }
    except Exception:  # noqa: BLE001, S110
        pass

    return None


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
    except Exception as exc:  # noqa: BLE001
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
    if allow_auto_compose and receipt.get("route") in {"PASS_THROUGH", "INTELLIGENCE_UNAVAILABLE"}:
        resolved_repo_root = Path(repo_root) if repo_root is not None else effective_ops.parent
        auto_composed = _resolve_auto_compose(intent, repo_root=resolved_repo_root)
        if auto_composed is not None:
            receipt.update(auto_composed)
            receipt["status"] = "ok"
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
