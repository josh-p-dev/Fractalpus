"""Thin drop-in micro-kernel router for Fractalpus /do."""

from __future__ import annotations

import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from smartscript_depot.constitution.kernel import sign_receipt

from fractalpus.do_cells import discover_cells
from fractalpus.do_cells.pin_rollback import PinRollbackManager

_EPHEMERAL_SECRET: str | None = None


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
    pin_mgr = (
        pin_manager
        if pin_manager is not None
        else PinRollbackManager(effective_ops / "smartscripts" / "active_do.pin.json")
    )

    request_id = uuid4().hex[:16]
    ctx: dict[str, Any] = {
        "schema_version": "do.request.v1",
        "request_id": request_id,
        "intent": intent,
        "scope": {"target_paths": list(target_paths or [])},
        "constraints": {
            "dry_run": dry_run,
            "allow_auto_compose": allow_auto_compose,
            "escape_valve_reason": escape_valve_reason,
        },
        "caller": {
            "tier": caller_tier,
            "role": caller_role,
            "cid": caller_cid,
        },
        "ops_dir": effective_ops,
        "repo_root": repo_root,
        "stack_context": stack_context,
        "cache": cache,
        "ask_fn": ask_fn,
        "env": env,
        "pin_manager": pin_mgr,
    }

    def _emit_receipt(payload: dict[str, Any]) -> dict[str, Any]:
        receipt: dict[str, Any] = {
            "schema_version": "do.receipt.v1",
            "request_id": request_id,
            "intent": intent,
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "issued_utc": _now_utc(),
        }
        receipt.update(payload)
        return sign_receipt(receipt, secret)

    # 1. Guard cells
    for cell in discover_cells("guard"):
        out = cell["handle"](ctx) or {}
        if out.get("blocked") or out.get("halted"):
            return _emit_receipt(out)

    # 2. Pre-route cells (S0 fast path)
    for cell in discover_cells("pre_route"):
        out = cell["handle"](ctx) or {}
        if out.get("route") == "S0_FAST_PATH" or out.get("status") == "s0_fast_path":
            return _emit_receipt(out)

    # 3. Circuit-breaker check via pin manager
    pin_state = pin_mgr.load_pin()
    if pin_state.get("circuit_open"):
        return _emit_receipt(
            {
                "status": "ok",
                "route": "STAGE1_PASSTHROUGH",
                "circuit_open": True,
                "stage_fallback": pin_state.get("stage_fallback", 1),
                "tier": "S0",
                "llm_calls": 0,
            }
        )

    # 4. Route cells with rollback-on-failure protection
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

        return _emit_receipt(route_outcome)
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
        fail_state = pin_mgr.record_failure(err_msg)
        return _emit_receipt(
            {
                "status": "error",
                "route": "ROUTER_ERROR",
                "error": err_msg,
                "rolled_back": bool(fail_state.get("rolled_back")),
                "circuit_open": bool(fail_state.get("circuit_open")),
                "stage_fallback": fail_state.get("stage_fallback"),
            }
        )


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
