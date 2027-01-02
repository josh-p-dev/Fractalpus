"""Thin drop-in micro-kernel router for Fractalpus /do backed by smartscript_depot."""

from __future__ import annotations

import base64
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

__all__ = ["DoRouter", "build_ghost_hands_reflex_hint", "classify_ghost_hands_intent", "discover_routing_catalog", "dispatch_do", "match_goal_to_catalog", "verify_depot_envelope"]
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
        Pipe,
    )
    from smartscript_depot.core.factory import SmartScriptFactory
    _HAS_ALGEBRA = _HAS_FACTORY = True
except ImportError:
    _DEPOT_VERSION = _depot_sign_receipt = AlgebraicResult = Comb = ExecContext = FanOut = Pipe = SmartScriptFactory = None  # type: ignore[assignment]
    _HAS_ALGEBRA = _HAS_FACTORY = False

_DEPOT_ACTIVE: bool = bool(_HAS_ALGEBRA and _HAS_FACTORY and _depot_sign_receipt is not None)
_ALGEBRA_PIPELINE: str = "smartscript_depot.algebra(Pipe>>FanOut|SmartScriptFactory)" if _DEPOT_ACTIVE else "stdlib_fallback"
_EPHEMERAL_SECRET: str | None = None


def _stdlib_sign_receipt(receipt: Mapping[str, Any], secret_key: str) -> dict[str, Any]:
    if not isinstance(secret_key, str) or not secret_key.strip():
        raise ValueError("secret_key must be a non-empty string")
    unsigned = {k: v for k, v in receipt.items() if k != "signature"}
    canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    return {**unsigned, "signature": hmac.new(secret_key.encode("utf-8"), canonical, hashlib.sha256).hexdigest()}


def _sign_receipt(receipt: Mapping[str, Any], secret_key: str) -> dict[str, Any]:
    return _depot_sign_receipt(receipt, secret_key) if _depot_sign_receipt is not None else _stdlib_sign_receipt(receipt, secret_key)
def _resolve_receipt_secret(explicit: str | None = None) -> str:
    global _EPHEMERAL_SECRET
    if explicit and explicit.strip():
        return explicit.strip()
    if (env_key := os.environ.get("FRACTALPUS_DO_RECEIPT_KEY", "").strip()):
        return env_key
    if _EPHEMERAL_SECRET is None:
        _EPHEMERAL_SECRET = secrets.token_hex(32)
    return _EPHEMERAL_SECRET
def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()
def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", str(text).lower()) if len(t) >= 2}
def _token_sim(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if len(a) >= 4 and len(b) >= 4:
        lo, hi = (a, b) if len(a) <= len(b) else (b, a)
        if hi.startswith(lo) and len(hi) - len(lo) <= 4:
            return 0.8
        if len(lo) >= 6 and lo[:5] == hi[:5] and len(hi) - len(lo) <= 6:
            return 0.7
    return 0.0


def verify_depot_envelope(payload: Mapping[str, Any] | bytes | str, envelope: Mapping[str, Any] | None, *, public_key: bytes | str | None = None, pqc_strict: bool = True) -> dict[str, Any]:
    """Fail-closed FIPS 205 (PackEnvelopeV2) verification for Depot packs."""
    if not isinstance(envelope, Mapping) or not envelope:
        return {"pqc_verified": False, "status": "verification_failed", "error": "MISSING_ENVELOPE"}
    try:
        from smartscript_depot.verification.pqc_envelope import verify_pack_envelope
    except ImportError:
        return {"pqc_verified": False, "status": "verification_failed", "error": "PQC_VERIFIER_UNAVAILABLE"}
    try:
        pub_bytes = base64.b64decode(public_key.encode("ascii"), validate=True) if isinstance(public_key, str) else bytes(public_key or b"")
    except (ValueError, UnicodeEncodeError, TypeError):
        return {"pqc_verified": False, "status": "verification_failed", "error": "INVALID_PUBLIC_KEY"}
    if not pub_bytes:
        return {"pqc_verified": False, "status": "verification_failed", "error": "MISSING_PUBLIC_KEY"}
    try:
        res = verify_pack_envelope(payload, envelope, public_key=pub_bytes, pqc_strict=pqc_strict)
    except Exception as exc:  # noqa: BLE001
        return {"pqc_verified": False, "status": "verification_failed", "error": f"{type(exc).__name__}: {exc}"}
    if not getattr(res, "ok", False):
        return {"pqc_verified": False, "status": "verification_failed", "error": str(getattr(res, "error", None) or "SIGNATURE_INVALID"), "alg": str(getattr(res, "alg", "") or "")}
    return {"pqc_verified": True, "status": "ok", "alg": str(getattr(res, "alg", "") or ""), "digest_alg": str(getattr(res, "digest_alg", "") or ""), "key_id": str(getattr(res, "key_id", "") or "")}


def discover_routing_catalog(*, store_dir: Path | None = None) -> list[dict[str, Any]]:
    """Dynamically discover local SmartScripts and smartscript_depot packs."""
    catalog: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        from fractalpus.smartscripts.pack_loader import discover_declarative_packs
        for pack_id, path in sorted(discover_declarative_packs().items()):
            meta: dict[str, Any] = {}
            try:
                raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
                meta = dict(raw) if isinstance(raw, Mapping) else {}
            except (OSError, json.JSONDecodeError):
                pass
            seen.add(pack_id)
            tags = [*(meta.get("tags") if isinstance(meta.get("tags"), list) else ()), *(meta.get("triggers") if isinstance(meta.get("triggers"), list) else ()), *([str(meta["category"])] if meta.get("category") else ())]
            catalog.append({"id": pack_id, "source": "local_smartscript", "path": str(path), "name": str(meta.get("name") or meta.get("title") or meta.get("workflow_name") or pack_id), "description": str(meta.get("description") or meta.get("summary") or ""), "tags": tags, "ability": str(meta.get("ability") or meta.get("skill_id") or ""), "envelope": meta.get("pqc_envelope") or meta.get("envelope"), "public_key_b64": meta.get("public_key_b64"), "manifest": meta})
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        from fractalpus.bridges.ssdepot_client import list_depot_packs
        for entry in list_depot_packs(store_dir=store_dir).get("packs") or []:
            pid = str(entry.get("id") or "")
            if pid and pid not in seen and entry.get("source") == "smartscript_depot":
                seen.add(pid)
                catalog.append({"id": pid, "source": "smartscript_depot", "path": str(entry.get("path") or ""), "uri": str(entry.get("uri") or f"depot://{pid}"), "name": str(entry.get("name") or entry.get("title") or pid), "description": str(entry.get("description") or entry.get("summary") or ""), "tags": list(entry.get("tags") or []) if isinstance(entry.get("tags"), list) else [], "ability": str(entry.get("ability") or ""), "envelope": entry.get("pqc_envelope") or entry.get("envelope"), "public_key_b64": entry.get("public_key_b64"), "manifest": entry})
    except Exception:  # noqa: BLE001, S110
        pass
    return catalog


def match_goal_to_catalog(goal: str, catalog: list[dict[str, Any]], *, min_score: float = 0.45) -> tuple[dict[str, Any] | None, float, list[dict[str, Any]]]:
    """Score a plain-English goal against catalog descriptors via dynamic token overlap."""
    g_tokens = _tokens(goal)
    if not g_tokens or not catalog:
        return None, 0.0, []
    scored: list[tuple[float, int, dict[str, Any]]] = []
    for item in catalog:
        hi = _tokens(f"{item.get('id', '')} {item.get('name', '')} {item.get('ability', '')}")
        mid = _tokens(" ".join(str(t) for t in item.get("tags") or ()))
        lo = _tokens(str(item.get("description", "")))
        if not (hi or mid or lo):
            continue
        hits = [(max((_token_sim(gt, c) for c in hi), default=0.0) * 1.4, max((_token_sim(gt, c) for c in mid), default=0.0) * 1.1, max((_token_sim(gt, c) for c in lo), default=0.0) * 0.9) for gt in g_tokens]
        vals = [max(h) for h in hits if max(h) > 0.0]
        if vals and (norm := min(1.0, sum(vals) / len(g_tokens))) >= 0.05:
            scored.append((round(norm, 4), len(vals), item))
    scored.sort(key=lambda pair: (pair[0], pair[1], str(pair[2].get("id", ""))), reverse=True)
    suggestions = [{"id": it["id"], "source": it["source"], "score": sc, "description": str(it.get("description", ""))[:120]} for sc, _m, it in scored[:3]]
    if scored and scored[0][0] >= min_score and (scored[0][1] >= 2 or len(g_tokens) == 1):
        return scored[0][2], scored[0][0], suggestions
    return None, (scored[0][0] if scored else 0.0), suggestions


def _run_guards(ctx: dict[str, Any]) -> dict[str, Any] | None:
    return next((out for cell in discover_cells("guard") if (out := cell["handle"](ctx) or {}).get("blocked") or out.get("halted")), None)
def _run_pre_route(ctx: dict[str, Any]) -> dict[str, Any] | None:
    return next((out for cell in discover_cells("pre_route") if (out := cell["handle"](ctx) or {}).get("route") == "S0_FAST_PATH" or out.get("status") == "s0_fast_path"), None)


def _run_route_stage(ctx: dict[str, Any], pin_state: dict[str, Any]) -> dict[str, Any]:
    if pin_state.get("circuit_open"):
        return {"status": "ok", "route": "STAGE1_PASSTHROUGH", "circuit_open": True, "stage_fallback": pin_state.get("stage_fallback", 1), "tier": "S0", "llm_calls": 0}
    pin_mgr = ctx["pin_manager"]
    try:
        route_outcome: dict[str, Any] = {"status": "ok", "route": "PASS_THROUGH"}
        for cell in discover_cells("route"):
            if out := (cell["handle"](ctx) or {}):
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
        return {"status": "error", "route": "ROUTER_ERROR", "error": err_msg, "rolled_back": bool(fail_state.get("rolled_back")), "circuit_open": bool(fail_state.get("circuit_open")), "stage_fallback": fail_state.get("stage_fallback")}


def _build_depot_pipeline() -> Any:
    guard_c = Comb(lambda ctx, _e: AlgebraicResult(value=h, ok=False, verdict="VIOLATION") if (h := _run_guards(ctx)) is not None else AlgebraicResult(value=ctx, ok=True), op="do_guard")
    pre_c = Comb(lambda ctx, _e: AlgebraicResult(value=h, ok=False, verdict="ALIGNED") if (h := _run_pre_route(ctx)) is not None else AlgebraicResult(value=None, ok=True), op="do_pre_route")
    pin_c = Comb(lambda ctx, _e: AlgebraicResult(value=ctx["pin_manager"].load_pin(), ok=True), op="do_load_pin")
    route_c = Comb(lambda pair, ectx: AlgebraicResult(value=_run_route_stage(ectx.inputs, pair[1]), ok=True), op="do_route")
    return SmartScriptFactory.compose("fractalpus_do_pipeline", Pipe(guard_c, FanOut(pre_c, pin_c)) >> route_c)


_PIPELINE_CLS: Any = _build_depot_pipeline() if _DEPOT_ACTIVE else None


def dispatch_do(intent: str, *, target_paths: list[str] | None = None, dry_run: bool = False, allow_auto_compose: bool = True, escape_valve_reason: str | None = None, caller_tier: str = "L3", caller_role: str = "builder", caller_cid: str = "", repo_root: Path | None = None, ops_dir: Path | None = None, stack_context: dict[str, Any] | None = None, cache: dict[str, Any] | None = None, ask_fn: Any = None, receipt_secret: str | None = None, pin_manager: Any = None, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Dispatch a do.request.v1 through discovered cells and return a signed receipt."""
    started = time.perf_counter()
    secret, effective_ops = _resolve_receipt_secret(receipt_secret), Path(ops_dir) if ops_dir is not None else Path(".ops")
    pin_mgr = pin_manager if pin_manager is not None else PinRollbackManager(effective_ops / "smartscripts" / "active_do.pin.json")
    request_id = uuid4().hex[:16]
    ctx: dict[str, Any] = {"schema_version": "do.request.v1", "request_id": request_id, "intent": intent, "scope": {"target_paths": list(target_paths or [])}, "constraints": {"dry_run": dry_run, "allow_auto_compose": allow_auto_compose, "escape_valve_reason": escape_valve_reason}, "caller": {"tier": caller_tier, "role": caller_role, "cid": caller_cid}, "ops_dir": effective_ops, "repo_root": repo_root, "stack_context": stack_context, "cache": cache, "ask_fn": ask_fn, "env": env, "pin_manager": pin_mgr}
    if intent.strip().startswith("depot://"):
        payload = _run_guards(ctx)
        if payload is None:
            sc = stack_context if isinstance(stack_context, Mapping) else {}
            env_obj = sc.get("pqc_envelope") or sc.get("envelope")
            if env_obj is not None or sc.get("requires_pqc"):
                ver = verify_depot_envelope(sc.get("pack_payload", sc), env_obj, public_key=sc.get("public_key") or sc.get("public_key_b64"))
                if not ver["pqc_verified"]:
                    payload = {"status": "verification_failed", "route": "VERIFICATION_FAILED", "pqc_verified": False, "error": ver["error"], "selected_target": intent.strip(), "route_source": "smartscript_depot"}
            if payload is None:
                from fractalpus.bridges.ssdepot_client import run_depot_pack
                dres = run_depot_pack(intent.strip(), sc or None, dry_run=dry_run)
                payload = {"status": "ok" if dres.get("ok", True) else "error", "route": "DEPOT_URI", "route_source": "smartscript_depot", "selected_target": intent.strip(), "pqc_verified": bool(env_obj is not None), "depot_result": dres}
    elif _PIPELINE_CLS is not None:
        res = _PIPELINE_CLS.graph(ctx, ExecContext(inputs=ctx))
        payload = res.value[0] if isinstance(res.value, tuple) else res.value
    else:
        payload = _run_guards(ctx) or _run_pre_route(ctx) or _run_route_stage(ctx, pin_mgr.load_pin())
    receipt: dict[str, Any] = {"schema_version": "do.receipt.v1", "request_id": request_id, "intent": intent, "latency_ms": round((time.perf_counter() - started) * 1000.0, 3), "issued_utc": _now_utc(), **payload, "depot_backend_active": _DEPOT_ACTIVE, "depot_version": _DEPOT_VERSION, "algebra_pipeline": _ALGEBRA_PIPELINE}
    gh_reflex = classify_ghost_hands_intent(intent, use_s1=False)
    if gh_reflex["matched"]:
        receipt["ghost_hands_reflex"] = gh_reflex
    return _sign_receipt(receipt, secret)


class DoRouter:
    """Thin facade binding default paths and signing config for dispatch_do."""

    def __init__(self, *, ops_dir: Path | None = None, repo_root: Path | None = None, receipt_secret: str | None = None, pin_manager: Any = None) -> None:
        self.ops_dir, self.repo_root, self.receipt_secret, self.pin_manager = ops_dir, repo_root, receipt_secret, pin_manager

    def dispatch(self, intent: str, **kwargs: Any) -> dict[str, Any]:
        for k, v in (("ops_dir", self.ops_dir), ("repo_root", self.repo_root), ("receipt_secret", self.receipt_secret), ("pin_manager", self.pin_manager)):
            kwargs.setdefault(k, v)
        return dispatch_do(intent, **kwargs)
