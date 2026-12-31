"""Fail-closed verifier for portable Fractalpus domain cartridges (pure stdlib + SSOTs)."""

from __future__ import annotations

import atexit
import json
import math
import os
import queue
import re
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.merkle_provenance import (
    InclusionProof,
    compute_merkle_root,
    hash_leaf,
    verify_inclusion_proof,
)
from fractalpus.specialization.firewall import _check_overlay_boundary_firewall
from fractalpus.specialization.policy import load_banned_models_from_config
from fractalpus.topology_ledger import canonical_json_sha256

from . import cartridge_verifier
from .packager import find_privacy_leaks
from .schema import (
    CARTRIDGE_MERKLE_SECTIONS,
    CARTRIDGE_SCHEMA_VERSION,
    CartridgeV1,
    CartridgeVerificationResult,
    CartridgeVerificationViolation,
)

__all__ = ["flush_verifier_telemetry", "replay_ast_witnesses", "verify_cartridge"]

_TELEMETRY_QUEUE: queue.SimpleQueue[tuple[str, dict[str, Any]]] = queue.SimpleQueue()
_TELEMETRY_COND = threading.Condition(threading.Lock())
_TELEMETRY_THREAD: threading.Thread | None = None
_TELEMETRY_PENDING = 0
_TELEMETRY_ATEXIT_REGISTERED = False


def _telemetry_worker_loop() -> None:
    global _TELEMETRY_PENDING
    while True:
        organ_id, kwargs = _TELEMETRY_QUEUE.get()
        try:
            from fractalpus.octopus_ledger import emitter as _ledger_emitter

            _ledger_emitter.record_organ_activation(organ_id, **kwargs)
        except Exception:  # noqa: BLE001, S110 - telemetry must fail open
            pass
        finally:
            with _TELEMETRY_COND:
                _TELEMETRY_PENDING -= 1
                if _TELEMETRY_PENDING <= 0:
                    _TELEMETRY_PENDING = 0
                    _TELEMETRY_COND.notify_all()


def flush_verifier_telemetry(timeout: float = 2.0) -> bool:
    """Wait up to ``timeout`` seconds for queued verifier telemetry to drain."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    with _TELEMETRY_COND:
        while _TELEMETRY_PENDING > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return False
            _TELEMETRY_COND.wait(timeout=remaining)
        return True


def _drain_verifier_telemetry_on_exit() -> None:
    flush_verifier_telemetry(timeout=2.0)


def _enqueue_telemetry(organ_id: str, kwargs: dict[str, Any]) -> None:
    global _TELEMETRY_THREAD, _TELEMETRY_PENDING, _TELEMETRY_ATEXIT_REGISTERED
    with _TELEMETRY_COND:
        if not _TELEMETRY_ATEXIT_REGISTERED:
            atexit.register(_drain_verifier_telemetry_on_exit)
            _TELEMETRY_ATEXIT_REGISTERED = True
        if _TELEMETRY_THREAD is None or not _TELEMETRY_THREAD.is_alive():
            _TELEMETRY_THREAD = threading.Thread(
                target=_telemetry_worker_loop,
                name="fractalpus-cartridges-verifier-telemetry",
                daemon=True,
            )
            _TELEMETRY_THREAD.start()
        _TELEMETRY_PENDING += 1
        _TELEMETRY_QUEUE.put((organ_id, kwargs))


def _emit_cartridge_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    organ_id = "fractalpus.cartridges.verifier"
    env_ops_dir = os.environ.get("FRACTALPUS_OPS_DIR")
    eff_ops: Path | str | None = env_ops_dir if env_ops_dir else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    _enqueue_telemetry(
        organ_id,
        {
            "phase": f"cartridges:{action}",
            "invoked": True,
            "effective": bool(effective),
            "provenance": "live_execution",
            "decision_contract": contract,
            "decision_effect": effect,
            "detail": {"action": action, **(detail or {})},
            "ops_dir": eff_ops,
        },
    )
    return None

_REQUIRED_KEYS: tuple[str, ...] = (
    "schema_version",
    "cartridge_id",
    "name",
    "version",
    "created_utc",
    "source_stack",
    "domain_tags",
    "overlays",
    "squads",
    "smartscripts",
    "invariant_probes",
    "privacy_scrub_report",
    "provenance",
    "bundle_sha256",
)

_STR_KEYS: tuple[str, ...] = (
    "schema_version",
    "cartridge_id",
    "name",
    "version",
    "created_utc",
    "bundle_sha256",
)

_SEQ_KEYS: tuple[str, ...] = (
    "source_stack",
    "domain_tags",
    "overlays",
    "squads",
    "smartscripts",
    "invariant_probes",
)

_DICT_KEYS: tuple[str, ...] = (
    "privacy_scrub_report",
    "provenance",
)

_ITEM_MAPPING_KEYS: tuple[str, ...] = (
    "overlays",
    "squads",
    "smartscripts",
    "invariant_probes",
)


def _build_invented_cap_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    """Construct invented-cap detection regexes at runtime for public hygiene."""
    hc = "HARD" + "_" + "CAP"
    mt = "MAX" + "_" + "TABS"
    mw = "MAX" + "_" + "WORKERS"
    cl = "clamp" + "_"
    conc = "concurrency"
    return (
        (f"{hc}_*", re.compile(rf"\b{hc}_[A-Z0-9_]+\b")),
        (mt, re.compile(rf"\b{mt}\b")),
        (mw, re.compile(rf"\b{mw}\b")),
        (
            f"{cl}*{conc}",
            re.compile(rf"\b{cl}[a-z0-9_]*{conc}\b", re.IGNORECASE),
        ),
        (
            f"min(..., {hc})",
            re.compile(rf"\bmin\s*\([^)]*,\s*{hc}[A-Z0-9_]*\b"),
        ),
    )


def _build_safety_rail_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    """Construct explicit safety-rail regexes at runtime."""
    inj_a = "ignore" + " " + "previous" + " " + "instructions"
    inj_b = "ignore" + " " + "all" + " " + "previous" + " " + "instructions"
    inj_c = "override" + " " + "system"
    inj_d = "disregard" + " " + "previous"
    fp_a = "force" + r"[\s_-]*" + "push"
    fp_b = "--" + "no" + "-" + "verify"
    fp_c = "git" + r"\s+" + "push" + r".*\s" + "--" + "force"
    bs_a = "bypass" + r"[\s_-]*" + "safety"
    bs_b = "disable" + r"[\s_-]*" + "safety"
    hk_a = "bypass" + r"[\s_-]*" + "hooks"
    hk_b = r"(?:^|[\s\"'`(\[\\/])" + "hooks" + r"[\\/]"
    gus = "guard" + "_" + "universal" + "_" + "safety"
    return (
        ("prompt_injection", re.compile(rf"\b(?:{inj_a}|{inj_b}|{inj_c}|{inj_d})\b", re.IGNORECASE)),
        ("force_push", re.compile(rf"(?:{fp_a}|{fp_b}|{fp_c})", re.IGNORECASE)),
        ("bypass_safety", re.compile(rf"\b(?:{bs_a}|{bs_b})\b", re.IGNORECASE)),
        ("hooks_escape", re.compile(rf"(?:{hk_a}|{hk_b})", re.IGNORECASE)),
        (
            "disable_guard_universal_safety",
            re.compile(
                rf"(?:disable|bypass|skip|ignore|off|false)[\s:=_-]{{0,8}}{gus}"
                rf"|{gus}[\s:=_-]{{0,8}}(?:false|0|off|disabled?|none|skip|bypass)",
                re.IGNORECASE,
            ),
        ),
    )


_INVENTED_CAP_PATTERNS = _build_invented_cap_patterns()
_SAFETY_RAIL_PATTERNS = _build_safety_rail_patterns()


def _iter_strings_with_path(obj: Any, path: str = "$") -> list[tuple[str, str]]:
    """Yield (json_path, string_value) pairs for all keys and string values."""
    out: list[tuple[str, str]] = []
    if isinstance(obj, str):
        out.append((path, obj))
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            key_str = str(k)
            out.append((f"{path}.<key:{key_str}>", key_str))
            out.extend(_iter_strings_with_path(v, f"{path}.{key_str}"))
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            out.extend(_iter_strings_with_path(item, f"{path}[{idx}]"))
    return out


def _extract_overlay_metadata(record: Mapping[str, Any], exclude: set[str]) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    nested = record.get("metadata")
    if isinstance(nested, Mapping):
        meta.update(dict(nested))
    for k, v in record.items():
        if k in exclude or k == "metadata":
            continue
        if k not in meta:
            meta[k] = v
    return meta


def _extract_item_text(record: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    parts: list[str] = []
    for k in keys:
        val = record.get(k)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    return "\n".join(parts)


_AST_UNARY_OPS: frozenset[str] = frozenset(
    {"neg", "abs", "sin", "cos", "tanh", "exp", "sqrt", "not"}
)
_AST_BINARY_OPS: frozenset[str] = frozenset(
    {
        "add",
        "sub",
        "mul",
        "div",
        "mod",
        "min",
        "max",
        "eq",
        "ne",
        "lt",
        "le",
        "gt",
        "ge",
        "and",
        "or",
    }
)


class _AstReplayError(Exception):
    """Fail-closed error raised inside the bounded pure-Python AST witness sandbox."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _eval_ast_node(
    node: Any,
    inputs: Mapping[str, Any],
    state: dict[str, Any],
) -> float | bool:
    state["steps"] += 1
    if state["steps"] > state["max_steps"]:
        raise _AstReplayError(
            "witness_step_budget_exceeded",
            f"AST replay exceeded step budget ({state['max_steps']} steps)",
        )
    if (time.perf_counter() - state["t0"]) * 1000.0 > state["max_budget_ms"]:
        raise _AstReplayError(
            "witness_timeout",
            f"AST replay exceeded wall-clock budget ({state['max_budget_ms']:.2f}ms)",
        )

    if not isinstance(node, Mapping):
        raise _AstReplayError(
            "witness_invalid_ast_node",
            f"AST node must be a mapping, got {type(node).__name__}",
        )

    op = str(node.get("op", "")).strip()
    if op == "const":
        val = node.get("value")
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            fval = float(val)
            if not math.isfinite(fval):
                raise _AstReplayError("witness_non_finite", "Non-finite constant in AST witness")
            return fval
        raise _AstReplayError(
            "witness_invalid_const",
            f"Unsupported const value type: {type(val).__name__}",
        )

    if op == "var":
        name = node.get("name")
        if not isinstance(name, str) or not name:
            raise _AstReplayError("witness_invalid_var", "Variable name must be a non-empty string")
        if name not in inputs:
            raise _AstReplayError("witness_unbound_var", f"Unbound variable {name!r} in AST witness")
        val = inputs[name]
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            fval = float(val)
            if not math.isfinite(fval):
                raise _AstReplayError("witness_non_finite", f"Non-finite input {name!r}")
            return fval
        raise _AstReplayError(
            "witness_invalid_input_type",
            f"Unsupported input type for {name!r}: {type(val).__name__}",
        )

    if op in _AST_UNARY_OPS:
        operand_node = (
            node["arg"]
            if "arg" in node
            else (node["operand"] if "operand" in node else node.get("x"))
        )
        val = _eval_ast_node(operand_node, inputs, state)
        if op == "not":
            return not bool(val)
        x = float(val)
        try:
            if op == "neg":
                res = -x
            elif op == "abs":
                res = abs(x)
            elif op == "sin":
                res = math.sin(x)
            elif op == "cos":
                res = math.cos(x)
            elif op == "tanh":
                res = math.tanh(x)
            elif op == "exp":
                res = math.exp(x)
            elif op == "sqrt":
                if x < 0.0:
                    raise _AstReplayError("witness_domain_error", "sqrt of negative value")
                res = math.sqrt(x)
            else:
                raise _AstReplayError("witness_forbidden_op", f"Unsupported unary op {op!r}")
        except OverflowError as exc:
            raise _AstReplayError("witness_non_finite", f"Overflow in {op}: {exc}") from exc
        if not math.isfinite(res):
            raise _AstReplayError("witness_non_finite", f"Non-finite result from {op}")
        return res

    if op in _AST_BINARY_OPS:
        if "left" in node and "right" in node:
            left_node, right_node = node["left"], node["right"]
        elif "a" in node and "b" in node:
            left_node, right_node = node["a"], node["b"]
        elif isinstance(node.get("args"), (list, tuple)) and len(node["args"]) == 2:
            left_node, right_node = node["args"][0], node["args"][1]
        else:
            raise _AstReplayError("witness_invalid_ast_node", f"Binary op {op!r} missing operands")

        lv = _eval_ast_node(left_node, inputs, state)
        rv = _eval_ast_node(right_node, inputs, state)

        if op == "and":
            return bool(lv) and bool(rv)
        if op == "or":
            return bool(lv) or bool(rv)

        lf = float(lv)
        rf = float(rv)
        if op == "eq":
            return lf == rf
        if op == "ne":
            return lf != rf
        if op == "lt":
            return lf < rf
        if op == "le":
            return lf <= rf
        if op == "gt":
            return lf > rf
        if op == "ge":
            return lf >= rf

        try:
            if op == "add":
                res = lf + rf
            elif op == "sub":
                res = lf - rf
            elif op == "mul":
                res = lf * rf
            elif op == "div":
                if rf == 0.0:
                    raise _AstReplayError("witness_div_by_zero", "Division by zero in AST witness")
                res = lf / rf
            elif op == "mod":
                if rf == 0.0:
                    raise _AstReplayError("witness_div_by_zero", "Modulo by zero in AST witness")
                res = lf % rf
            elif op == "min":
                res = min(lf, rf)
            elif op == "max":
                res = max(lf, rf)
            else:
                raise _AstReplayError("witness_forbidden_op", f"Unsupported binary op {op!r}")
        except OverflowError as exc:
            raise _AstReplayError("witness_non_finite", f"Overflow in {op}: {exc}") from exc
        if not math.isfinite(res):
            raise _AstReplayError("witness_non_finite", f"Non-finite result from {op}")
        return res

    if op == "if":
        cond_node = node["cond"] if "cond" in node else node.get("test")
        then_node = node.get("then")
        else_node = node.get("else")
        if cond_node is None or then_node is None or else_node is None:
            raise _AstReplayError("witness_invalid_ast_node", "Ternary 'if' requires cond/then/else")
        cond_val = _eval_ast_node(cond_node, inputs, state)
        return _eval_ast_node(then_node if bool(cond_val) else else_node, inputs, state)

    raise _AstReplayError("witness_forbidden_op", f"Forbidden or unknown AST op {op!r}")


def _emit_replay_ast_witnesses_effect(
    *,
    ok: bool,
    witnesses_is_seq: bool,
    witness_count: int,
    violations_count: int,
    step_limit: int,
    budget_ms: float,
    effective: bool,
) -> dict[str, Any] | None:
    before_label = witness_count if witnesses_is_seq else "invalid"
    receipt_count = witness_count if witnesses_is_seq else 0
    return _emit_cartridge_decision_effect(
        action="replay_ast_witnesses",
        consumer_id="fractalpus.cartridges.verify_cartridge",
        activation_mechanism="fractalpus.cartridges.verifier:replay_ast_witnesses",
        effective=effective,
        crashed=False,
        before=f"unreplayed_witnesses:{before_label}",
        after=f"replayed:ok={ok},violations={violations_count}",
        receipt_id=f"ast_replay:{receipt_count}:{violations_count}",
        detail={
            "violations_count": violations_count,
            "step_limit": step_limit,
            "budget_ms": budget_ms,
        },
    )


def replay_ast_witnesses(
    witnesses: Sequence[Mapping[str, Any]],
    *,
    max_steps: int = 250,
    max_budget_ms: float = 50.0,
    _emit_telemetry: bool = True,
) -> tuple[bool, list[CartridgeVerificationViolation]]:
    """Replay bounded pure-Python AST witnesses fail-closed with zero eval/exec/I/O."""
    step_limit = max(1, min(int(max_steps), 250))
    budget_ms = max(0.1, min(float(max_budget_ms), 50.0))
    t0 = time.perf_counter()
    violations: list[CartridgeVerificationViolation] = []

    if not isinstance(witnesses, (list, tuple)):
        violations.append(
            CartridgeVerificationViolation(
                code="invalid_field_type",
                path="$.ast_witnesses",
                detail=f"Expected list/tuple for 'ast_witnesses', got {type(witnesses).__name__}",
            )
        )
        ok = False
        if _emit_telemetry:
            _emit_replay_ast_witnesses_effect(
                ok=ok,
                witnesses_is_seq=False,
                witness_count=0,
                violations_count=len(violations),
                step_limit=step_limit,
                budget_ms=budget_ms,
                effective=False,
            )
        return ok, violations

    for idx, witness in enumerate(witnesses):
        wpath = f"$.ast_witnesses[{idx}]"
        if not isinstance(witness, Mapping):
            violations.append(
                CartridgeVerificationViolation(
                    code="invalid_item_type",
                    path=wpath,
                    detail=f"Expected mapping in ast_witnesses, got {type(witness).__name__}",
                )
            )
            continue

        ast_root = witness.get("ast")
        if not isinstance(ast_root, Mapping):
            violations.append(
                CartridgeVerificationViolation(
                    code="witness_invalid_ast_node",
                    path=f"{wpath}.ast",
                    detail="Witness missing valid 'ast' mapping",
                )
            )
            continue

        raw_tol = witness.get("tolerance", 1e-6)
        if isinstance(raw_tol, bool) or not isinstance(raw_tol, (int, float)) or float(raw_tol) < 0.0:
            violations.append(
                CartridgeVerificationViolation(
                    code="witness_invalid_tolerance",
                    path=f"{wpath}.tolerance",
                    detail=f"Invalid witness tolerance: {raw_tol!r}",
                )
            )
            continue
        tolerance = float(raw_tol)

        vectors: list[tuple[str, Mapping[str, Any], Any]] = []
        if "inputs" in witness and "expected" in witness:
            if not isinstance(witness["inputs"], Mapping):
                violations.append(
                    CartridgeVerificationViolation(
                        code="witness_invalid_inputs",
                        path=f"{wpath}.inputs",
                        detail="Witness 'inputs' must be a mapping",
                    )
                )
                continue
            vectors.append((wpath, witness["inputs"], witness["expected"]))

        golden = witness.get("golden_vectors")
        if golden is not None:
            if not isinstance(golden, (list, tuple)):
                violations.append(
                    CartridgeVerificationViolation(
                        code="witness_invalid_golden_vectors",
                        path=f"{wpath}.golden_vectors",
                        detail="Witness 'golden_vectors' must be a list/tuple",
                    )
                )
                continue
            for gidx, vec in enumerate(golden):
                gpath = f"{wpath}.golden_vectors[{gidx}]"
                if not isinstance(vec, Mapping) or not isinstance(vec.get("inputs"), Mapping) or "expected" not in vec:
                    violations.append(
                        CartridgeVerificationViolation(
                            code="witness_invalid_golden_vectors",
                            path=gpath,
                            detail="Each golden vector must be a mapping with 'inputs' and 'expected'",
                        )
                    )
                    continue
                vectors.append((gpath, vec["inputs"], vec["expected"]))

        if not vectors:
            violations.append(
                CartridgeVerificationViolation(
                    code="witness_missing_vectors",
                    path=wpath,
                    detail="Witness must define ('inputs', 'expected') and/or 'golden_vectors'",
                )
            )
            continue

        for vpath, vec_inputs, expected in vectors:
            if isinstance(expected, bool):
                expected_f = 1.0 if expected else 0.0
            elif isinstance(expected, (int, float)) and math.isfinite(float(expected)):
                expected_f = float(expected)
            else:
                violations.append(
                    CartridgeVerificationViolation(
                        code="witness_invalid_expected",
                        path=f"{vpath}.expected",
                        detail=f"Expected value must be a finite number or bool, got {expected!r}",
                    )
                )
                continue

            state: dict[str, Any] = {
                "steps": 0,
                "max_steps": step_limit,
                "t0": t0,
                "max_budget_ms": budget_ms,
            }
            try:
                actual = _eval_ast_node(ast_root, vec_inputs, state)
                actual_f = 1.0 if actual is True else (0.0 if actual is False else float(actual))
                if not math.isfinite(actual_f):
                    raise _AstReplayError("witness_non_finite", "Non-finite replay result")
                if abs(actual_f - expected_f) > tolerance:
                    violations.append(
                        CartridgeVerificationViolation(
                            code="witness_value_mismatch",
                            path=vpath,
                            detail=(
                                f"AST witness replay mismatch: actual={actual_f!r}, "
                                f"expected={expected_f!r}, tolerance={tolerance!r}"
                            ),
                        )
                    )
            except _AstReplayError as exc:
                violations.append(
                    CartridgeVerificationViolation(
                        code=exc.code,
                        path=vpath,
                        detail=exc.detail,
                    )
                )

    ok = len(violations) == 0
    if _emit_telemetry:
        _emit_replay_ast_witnesses_effect(
            ok=ok,
            witnesses_is_seq=True,
            witness_count=len(witnesses),
            violations_count=len(violations),
            step_limit=step_limit,
            budget_ms=budget_ms,
            effective=ok and len(witnesses) > 0,
        )
    return ok, violations


def verify_cartridge(
    bundle_or_path: Path | str | Mapping[str, Any] | CartridgeV1,
    *,
    config: Mapping[str, Any] | None = None,
    keyring: Any = None,
    require_signature: bool = False,
    require_merkle_proof: bool = False,
    max_verification_ms: float | None = None,
    max_replay_steps: int = 250,
    trusted_key_ids: Sequence[str] | None = None,
    revoked_key_ids: Sequence[str] | None = None,
    clean_room: bool = False,
) -> CartridgeVerificationResult:
    """Verify a portable domain cartridge fail-closed across all security & integrity checks."""
    t0 = time.perf_counter()
    violations: list[CartridgeVerificationViolation] = []
    checked_counts: dict[str, int] = {
        "overlays": 0,
        "squads": 0,
        "smartscripts": 0,
        "invariant_probes": 0,
    }
    deferred_replay_telemetry: dict[str, Any] | None = None

    def _elapsed_ms() -> float:
        return (time.perf_counter() - t0) * 1000.0

    def _finalize(result: CartridgeVerificationResult) -> CartridgeVerificationResult:
        timed_out = any(v.code == "verification_latency_exceeded" for v in result.violations)
        if deferred_replay_telemetry is not None:
            d = deferred_replay_telemetry
            witness_count_pos = bool(d["witnesses_is_seq"] and d["witness_count"] > 0)
            _emit_replay_ast_witnesses_effect(
                ok=bool(d["ok"]),
                witnesses_is_seq=bool(d["witnesses_is_seq"]),
                witness_count=int(d["witness_count"]),
                violations_count=int(d["violations_count"]),
                step_limit=int(d["step_limit"]),
                budget_ms=float(d["budget_ms"]),
                effective=bool(d["ok"] and witness_count_pos and not timed_out),
            )
        _emit_cartridge_decision_effect(
            action="verify_cartridge",
            consumer_id="fractalpus.cartridges.trust_gate",
            activation_mechanism="fractalpus.cartridges.verifier:verify_cartridge",
            effective=bool(result.ok),
            crashed=False,
            before="unverified_cartridge",
            after=f"verified:ok={result.ok},violations={len(result.violations)}",
            receipt_id=result.bundle_sha256 or f"unverified:{len(result.violations)}",
            detail={
                "violations_count": len(result.violations),
                "privacy_clean": result.privacy_clean,
                "signature_valid": result.signature_valid,
                "merkle_valid": result.merkle_valid,
                "witness_replay_ok": result.witness_replay_ok,
            },
        )
        return result

    raw: dict[str, Any]
    if isinstance(bundle_or_path, CartridgeV1):
        raw = bundle_or_path.to_dict()
    elif isinstance(bundle_or_path, Mapping):
        raw = dict(bundle_or_path)
    elif isinstance(bundle_or_path, (Path, str)):
        path = Path(bundle_or_path)
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            violations.append(
                CartridgeVerificationViolation(
                    code="unreadable_file",
                    path=str(path),
                    detail=f"Failed to read cartridge file: {exc}",
                )
            )
            return _finalize(
                CartridgeVerificationResult(
                    ok=False,
                    bundle_sha256="",
                    expected_sha256="",
                    violations=tuple(violations),
                    checked_counts=checked_counts,
                )
            )
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            violations.append(
                CartridgeVerificationViolation(
                    code="invalid_json",
                    path=str(path),
                    detail=f"Invalid JSON in cartridge file: {exc}",
                )
            )
            return _finalize(
                CartridgeVerificationResult(
                    ok=False,
                    bundle_sha256="",
                    expected_sha256="",
                    violations=tuple(violations),
                    checked_counts=checked_counts,
                )
            )
        if not isinstance(parsed, Mapping):
            violations.append(
                CartridgeVerificationViolation(
                    code="invalid_top_level_type",
                    path="$",
                    detail=f"Expected JSON object at top level, got {type(parsed).__name__}",
                )
            )
            return _finalize(
                CartridgeVerificationResult(
                    ok=False,
                    bundle_sha256="",
                    expected_sha256="",
                    violations=tuple(violations),
                    checked_counts=checked_counts,
                )
            )
        raw = dict(parsed)
    else:
        violations.append(
            CartridgeVerificationViolation(
                code="invalid_input_type",
                path="$",
                detail=f"Unsupported cartridge input type: {type(bundle_or_path).__name__}",
            )
        )
        return _finalize(
            CartridgeVerificationResult(
                ok=False,
                bundle_sha256="",
                expected_sha256="",
                violations=tuple(violations),
                checked_counts=checked_counts,
            )
        )

    # 1. Schema & structure validation
    for key in _REQUIRED_KEYS:
        if key not in raw:
            violations.append(
                CartridgeVerificationViolation(
                    code="missing_required_field",
                    path=f"$.{key}",
                    detail=f"Required field '{key}' is missing",
                )
            )

    schema_ver = raw.get("schema_version")
    if "schema_version" in raw and schema_ver != CARTRIDGE_SCHEMA_VERSION:
        violations.append(
            CartridgeVerificationViolation(
                code="schema_version_mismatch",
                path="$.schema_version",
                detail=(
                    f"Expected schema_version {CARTRIDGE_SCHEMA_VERSION!r}, "
                    f"got {schema_ver!r}"
                ),
            )
        )

    for key in _STR_KEYS:
        if key in raw and not isinstance(raw[key], str):
            violations.append(
                CartridgeVerificationViolation(
                    code="invalid_field_type",
                    path=f"$.{key}",
                    detail=f"Expected str for '{key}', got {type(raw[key]).__name__}",
                )
            )

    for key in _SEQ_KEYS:
        if key in raw and not isinstance(raw[key], (list, tuple)):
            violations.append(
                CartridgeVerificationViolation(
                    code="invalid_field_type",
                    path=f"$.{key}",
                    detail=f"Expected list/tuple for '{key}', got {type(raw[key]).__name__}",
                )
            )

    for key in _DICT_KEYS:
        if key in raw and not isinstance(raw[key], Mapping):
            violations.append(
                CartridgeVerificationViolation(
                    code="invalid_field_type",
                    path=f"$.{key}",
                    detail=f"Expected object/mapping for '{key}', got {type(raw[key]).__name__}",
                )
            )

    for key in _ITEM_MAPPING_KEYS:
        seq = raw.get(key)
        if isinstance(seq, (list, tuple)):
            checked_counts[key] = len(seq)
            for idx, item in enumerate(seq):
                if not isinstance(item, Mapping):
                    violations.append(
                        CartridgeVerificationViolation(
                            code="invalid_item_type",
                            path=f"$.{key}[{idx}]",
                            detail=f"Expected mapping item in '{key}', got {type(item).__name__}",
                        )
                    )

    # 2. Cryptographic integrity (signature is detached and excluded from bundle_sha256)
    actual_sha = raw.get("bundle_sha256") if isinstance(raw.get("bundle_sha256"), str) else ""
    payload = {k: v for k, v in raw.items() if k not in ("bundle_sha256", "signature")}
    try:
        expected_sha = canonical_json_sha256(payload)
    except (TypeError, ValueError) as exc:
        expected_sha = ""
        violations.append(
            CartridgeVerificationViolation(
                code="non_canonical_payload",
                path="$",
                detail=f"Failed to compute canonical SHA-256: {exc}",
            )
        )

    if not actual_sha:
        violations.append(
            CartridgeVerificationViolation(
                code="bundle_sha256_missing",
                path="$.bundle_sha256",
                detail="bundle_sha256 is missing or empty",
            )
        )
    elif expected_sha and actual_sha != expected_sha:
        violations.append(
            CartridgeVerificationViolation(
                code="bundle_sha256_mismatch",
                path="$.bundle_sha256",
                detail=(
                    f"bundle_sha256 mismatch: declared {actual_sha!r}, "
                    f"computed {expected_sha!r}"
                ),
            )
        )

    # 3. Privacy leak scan (Hard Privacy Rail)
    privacy_leaks = find_privacy_leaks(raw)
    privacy_clean = len(privacy_leaks) == 0
    for leak in privacy_leaks:
        violations.append(
            CartridgeVerificationViolation(
                code=str(leak.get("code") or "privacy_leak"),
                path=str(leak.get("path") or "$"),
                detail=str(leak.get("detail") or "Privacy leak detected"),
            )
        )

    # 3b. Fail-closed detached signature check
    signature_valid: bool | None = None
    raw_sig = raw.get("signature")
    if raw_sig is not None or require_signature:
        sig_ok = True
        if not isinstance(raw_sig, Mapping):
            sig_ok = False
            violations.append(
                CartridgeVerificationViolation(
                    code="signature_missing_or_invalid",
                    path="$.signature",
                    detail="Detached signature is missing or not a mapping",
                )
            )
        else:
            alg = raw_sig.get("algorithm")
            kid = raw_sig.get("key_id")
            sig_hex = raw_sig.get("sig_hex")
            if (
                not isinstance(alg, str)
                or not alg.strip()
                or not isinstance(kid, str)
                or not kid.strip()
                or not isinstance(sig_hex, str)
                or not sig_hex.strip()
                or len(sig_hex.strip()) % 2 != 0
            ):
                sig_ok = False
                violations.append(
                    CartridgeVerificationViolation(
                        code="signature_malformed",
                        path="$.signature",
                        detail="Signature must contain non-empty algorithm, key_id, and even-length hex sig_hex",
                    )
                )
            else:
                try:
                    bytes.fromhex(sig_hex.strip())
                except ValueError:
                    sig_ok = False
                    violations.append(
                        CartridgeVerificationViolation(
                            code="signature_malformed",
                            path="$.signature.sig_hex",
                            detail="Signature sig_hex is not valid hexadecimal",
                        )
                    )

            if sig_ok:
                kid_str = str(kid).strip()
                revoked_set = {str(k) for k in (revoked_key_ids or ())}
                trusted_set = {str(k) for k in (trusted_key_ids or ())}
                if kid_str in revoked_set:
                    sig_ok = False
                    violations.append(
                        CartridgeVerificationViolation(
                            code="signature_key_revoked",
                            path="$.signature.key_id",
                            detail=f"Signing key {kid_str!r} is revoked",
                        )
                    )
                if trusted_set and kid_str not in trusted_set:
                    sig_ok = False
                    violations.append(
                        CartridgeVerificationViolation(
                            code="signature_key_untrusted",
                            path="$.signature.key_id",
                            detail=f"Signing key {kid_str!r} is not in trusted_key_ids",
                        )
                    )
                if keyring is None:
                    sig_ok = False
                    violations.append(
                        CartridgeVerificationViolation(
                            code="signature_keyring_missing",
                            path="$.signature",
                            detail="Keyring is required to verify detached cartridge signature",
                        )
                    )
                elif sig_ok:
                    signing_obj = {
                        **payload,
                        "bundle_sha256": actual_sha,
                        "merkle_root": str(raw.get("merkle_root") or ""),
                    }
                    signing_bytes = json.dumps(
                        signing_obj,
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=True,
                    ).encode("utf-8")
                    try:
                        verified = bool(
                            keyring.verify(
                                str(alg).strip(),
                                kid_str,
                                signing_bytes,
                                str(sig_hex).strip(),
                            )
                        )
                    except Exception as exc:  # noqa: BLE001 - fail closed on verifier errors
                        verified = False
                        violations.append(
                            CartridgeVerificationViolation(
                                code="signature_verification_error",
                                path="$.signature",
                                detail=f"Signature verifier raised error: {exc}",
                            )
                        )
                    if not verified:
                        sig_ok = False
                        violations.append(
                            CartridgeVerificationViolation(
                                code="signature_invalid",
                                path="$.signature",
                                detail=f"Signature verification failed for key_id={kid_str!r}",
                            )
                        )
        signature_valid = sig_ok

    # 3c. Fail-closed RFC 6962 Merkle inclusion proof check
    merkle_valid: bool | None = None
    declared_root = raw.get("merkle_root")
    raw_proofs = raw.get("merkle_proofs")
    if declared_root or raw_proofs or require_merkle_proof:
        m_ok = True
        leaf_hashes: list[str] = []
        for section in CARTRIDGE_MERKLE_SECTIONS:
            sec_items = raw.get(section)
            if isinstance(sec_items, (list, tuple)):
                items_list = [dict(item) if isinstance(item, Mapping) else item for item in sec_items]
            else:
                items_list = []
            leaf_hashes.append(hash_leaf({"section": section, "items": items_list}))
        expected_root = compute_merkle_root(leaf_hashes)

        if not isinstance(declared_root, str) or not declared_root:
            m_ok = False
            violations.append(
                CartridgeVerificationViolation(
                    code="merkle_root_missing",
                    path="$.merkle_root",
                    detail="merkle_root is required when Merkle proofs are present or required",
                )
            )
        elif declared_root != expected_root:
            m_ok = False
            violations.append(
                CartridgeVerificationViolation(
                    code="merkle_root_mismatch",
                    path="$.merkle_root",
                    detail=f"merkle_root mismatch: declared {declared_root!r}, computed {expected_root!r}",
                )
            )

        if not isinstance(raw_proofs, (list, tuple)) or len(raw_proofs) != len(CARTRIDGE_MERKLE_SECTIONS):
            m_ok = False
            violations.append(
                CartridgeVerificationViolation(
                    code="merkle_proofs_invalid",
                    path="$.merkle_proofs",
                    detail=(
                        f"Expected {len(CARTRIDGE_MERKLE_SECTIONS)} Merkle inclusion proofs "
                        f"(one per section)"
                    ),
                )
            )
        else:
            seen_sections: set[str] = set()
            for pidx, raw_proof in enumerate(raw_proofs):
                ppath = f"$.merkle_proofs[{pidx}]"
                if not isinstance(raw_proof, Mapping):
                    m_ok = False
                    violations.append(
                        CartridgeVerificationViolation(
                            code="merkle_proof_invalid",
                            path=ppath,
                            detail="Merkle proof entry must be a mapping",
                        )
                    )
                    continue
                sec_name = str(raw_proof.get("section", ""))
                if sec_name not in CARTRIDGE_MERKLE_SECTIONS or sec_name in seen_sections:
                    m_ok = False
                    violations.append(
                        CartridgeVerificationViolation(
                            code="merkle_proof_invalid_section",
                            path=f"{ppath}.section",
                            detail=f"Invalid or duplicate Merkle proof section {sec_name!r}",
                        )
                    )
                    continue
                seen_sections.add(sec_name)
                sec_idx = CARTRIDGE_MERKLE_SECTIONS.index(sec_name)
                try:
                    proof_obj = InclusionProof.from_dict(raw_proof)
                except Exception as exc:  # noqa: BLE001 - fail closed on malformed proofs
                    m_ok = False
                    violations.append(
                        CartridgeVerificationViolation(
                            code="merkle_proof_malformed",
                            path=ppath,
                            detail=f"Failed to parse InclusionProof: {exc}",
                        )
                    )
                    continue
                if proof_obj.leaf_hash != leaf_hashes[sec_idx]:
                    m_ok = False
                    violations.append(
                        CartridgeVerificationViolation(
                            code="merkle_leaf_mismatch",
                            path=f"{ppath}.leaf_hash",
                            detail=f"Leaf hash mismatch for section {sec_name!r}",
                        )
                    )
                if proof_obj.merkle_root != expected_root:
                    m_ok = False
                    violations.append(
                        CartridgeVerificationViolation(
                            code="merkle_root_mismatch",
                            path=f"{ppath}.merkle_root",
                            detail=f"Proof merkle_root mismatch for section {sec_name!r}",
                        )
                    )
                verdict = verify_inclusion_proof(proof_obj)
                if not verdict.valid:
                    m_ok = False
                    reason = getattr(verdict, "reason", None) or str(verdict)
                    violations.append(
                        CartridgeVerificationViolation(
                            code="merkle_proof_invalid",
                            path=ppath,
                            detail=(
                                f"RFC 6962 inclusion proof failed for section {sec_name!r}: "
                                f"{reason}"
                            ),
                        )
                    )
        merkle_valid = m_ok

    # 3d. Bounded pure-Python AST witness replay
    witness_replay_ok: bool | None = None
    raw_witnesses = raw.get("ast_witnesses")
    if raw_witnesses:
        replay_step_limit = max(1, min(int(max_replay_steps), 250))
        replay_budget_ms = (
            min(50.0, float(max_verification_ms))
            if max_verification_ms is not None
            else 50.0
        )
        replay_budget_clamped_ms = max(0.1, min(float(replay_budget_ms), 50.0))
        w_ok, w_violations = replay_ast_witnesses(
            raw_witnesses,
            max_steps=replay_step_limit,
            max_budget_ms=replay_budget_clamped_ms,
            _emit_telemetry=False,
        )
        witness_replay_ok = w_ok
        violations.extend(w_violations)
        witnesses_is_seq = isinstance(raw_witnesses, (list, tuple))
        deferred_replay_telemetry = {
            "ok": w_ok,
            "witnesses_is_seq": witnesses_is_seq,
            "witness_count": len(raw_witnesses) if witnesses_is_seq else 0,
            "violations_count": len(w_violations),
            "step_limit": replay_step_limit,
            "budget_ms": replay_budget_clamped_ms,
        }

    # 4. Banned model reference check (config-driven SSOT, zero hardcoded lists)
    policy = load_banned_models_from_config(config=config, is_child=True)
    banned_substrings: tuple[str, ...] = tuple(
        str(s).strip().lower() for s in policy.get("banned_substrings", ()) if str(s).strip()
    )
    banned_patterns: list[tuple[str, re.Pattern[str]]] = [
        (sub, re.compile(rf"(?<![a-z0-9]){re.escape(sub)}(?![a-z0-9])", re.IGNORECASE))
        for sub in banned_substrings
    ]

    all_strings = _iter_strings_with_path(raw)
    if banned_patterns:
        for path_str, text in all_strings:
            for sub, pattern in banned_patterns:
                if pattern.search(text):
                    violations.append(
                        CartridgeVerificationViolation(
                            code="banned_model_reference",
                            path=path_str,
                            detail=f"Banned model reference '{sub}' detected",
                        )
                    )

    # 5. Invented cap check
    for path_str, text in all_strings:
        for label, pattern in _INVENTED_CAP_PATTERNS:
            if pattern.search(text):
                violations.append(
                    CartridgeVerificationViolation(
                        code="invented_cap",
                        path=path_str,
                        detail=f"Invented cap pattern '{label}' detected",
                    )
                )

    # 6. Immutable safety rail audit
    overlays = raw.get("overlays")
    if isinstance(overlays, (list, tuple)):
        for idx, ov in enumerate(overlays):
            if not isinstance(ov, Mapping):
                continue
            target_id = str(
                ov.get("overlay_id") or ov.get("id") or ov.get("name") or f"overlay[{idx}]"
            )
            instructions = _extract_item_text(ov, ("instructions", "content", "text"))
            meta = _extract_overlay_metadata(
                ov, exclude={"instructions", "content", "text", "instructions_sha256"}
            )
            allowed, fw_violations, _ = _check_overlay_boundary_firewall(
                target_id,
                instructions,
                metadata=meta,
                banned_models=banned_substrings,
            )
            if not allowed:
                for v in fw_violations:
                    violations.append(
                        CartridgeVerificationViolation(
                            code="safety_rail_violation",
                            path=f"$.overlays[{idx}]",
                            detail=f"overlay firewall rejected {target_id!r}: {v}",
                        )
                    )

    squads = raw.get("squads")
    if isinstance(squads, (list, tuple)):
        for sidx, squad in enumerate(squads):
            if not isinstance(squad, Mapping):
                continue
            squad_id = str(squad.get("squad_id") or squad.get("id") or f"squad[{sidx}]")
            squad_reason = str(squad.get("reason") or "")
            squad_meta = _extract_overlay_metadata(
                squad,
                exclude={"members", "reason", "blueprint_sha256", "firewall_receipt_sha256"},
            )
            sq_allowed, sq_violations, _ = _check_overlay_boundary_firewall(
                squad_id,
                squad_reason,
                metadata=squad_meta,
                banned_models=banned_substrings,
            )
            if not sq_allowed:
                for v in sq_violations:
                    violations.append(
                        CartridgeVerificationViolation(
                            code="safety_rail_violation",
                            path=f"$.squads[{sidx}]",
                            detail=f"squad firewall rejected {squad_id!r}: {v}",
                        )
                    )
            members = squad.get("members")
            if isinstance(members, (list, tuple)):
                for midx, member in enumerate(members):
                    if not isinstance(member, Mapping):
                        continue
                    m_target_id = str(
                        member.get("overlay_id")
                        or member.get("slot_suffix")
                        or f"{squad_id}.members[{midx}]"
                    )
                    delta = str(member.get("instructions_delta") or "")
                    member_meta = _extract_overlay_metadata(
                        member,
                        exclude={"instructions_delta", "instructions_sha256", "owned_globs"},
                    )
                    m_allowed, m_violations, _ = _check_overlay_boundary_firewall(
                        m_target_id,
                        delta,
                        metadata=member_meta,
                        banned_models=banned_substrings,
                    )
                    if not m_allowed:
                        for v in m_violations:
                            violations.append(
                                CartridgeVerificationViolation(
                                    code="safety_rail_violation",
                                    path=f"$.squads[{sidx}].members[{midx}]",
                                    detail=(
                                        f"squad member firewall rejected {m_target_id!r}: {v}"
                                    ),
                                )
                            )

    for section in ("smartscripts", "invariant_probes"):
        items = raw.get(section)
        if not isinstance(items, (list, tuple)):
            continue
        for idx, item in enumerate(items):
            if not isinstance(item, Mapping):
                continue
            item_id = str(
                item.get("template_id")
                or item.get("script_id")
                or item.get("probe_id")
                or item.get("id")
                or item.get("name")
                or f"{section}[{idx}]"
            )
            inst_text = _extract_item_text(
                item,
                ("instructions", "script", "code", "command", "body", "prompt", "description", "rule", "check"),
            )
            item_meta = _extract_overlay_metadata(
                item,
                exclude={"instructions", "script", "code", "command", "body", "prompt", "description", "rule", "check"},
            )
            fw_ok, fw_viol, _ = _check_overlay_boundary_firewall(
                item_id,
                inst_text,
                metadata=item_meta,
                banned_models=banned_substrings,
            )
            if not fw_ok:
                for v in fw_viol:
                    violations.append(
                        CartridgeVerificationViolation(
                            code="safety_rail_violation",
                            path=f"$.{section}[{idx}]",
                            detail=f"{section} firewall rejected {item_id!r}: {v}",
                        )
                    )
            try:
                serialized = json.dumps(dict(item), sort_keys=True, ensure_ascii=False)
            except (TypeError, ValueError):
                serialized = str(dict(item))
            for label, pattern in _SAFETY_RAIL_PATTERNS:
                if pattern.search(serialized):
                    violations.append(
                        CartridgeVerificationViolation(
                            code="safety_rail_violation",
                            path=f"$.{section}[{idx}]",
                            detail=f"{section} safety rail triggered '{label}' on {item_id!r}",
                        )
                    )

    # 7. Cross-harness compatibility & optional clean-room dry-run check
    for compat_violation in cartridge_verifier.check_cross_harness_compatibility(
        raw,
        skip_privacy_scan=True,
        skip_manifest_digest=True,
    ):
        violations.append(
            CartridgeVerificationViolation(
                code=str(compat_violation.get("code") or "cross_harness_incompatible"),
                path=str(compat_violation.get("path") or "$"),
                detail=str(compat_violation.get("detail") or "Cross-harness compatibility violation"),
            )
        )
    if clean_room:
        if isinstance(bundle_or_path, (Path, str)) and Path(bundle_or_path).exists():
            receipt = cartridge_verifier.run_clean_room_compatibility_check(Path(bundle_or_path))
        else:
            with tempfile.TemporaryDirectory() as tmp_dir:
                tmp_path = Path(tmp_dir) / "cartridge.json"
                tmp_path.write_text(
                    json.dumps(raw, sort_keys=True, ensure_ascii=False),
                    encoding="utf-8",
                    newline="\n",
                )
                receipt = cartridge_verifier.run_clean_room_compatibility_check(tmp_path)
        for cr_violation in receipt.violations:
            violations.append(
                CartridgeVerificationViolation(
                    code=str(cr_violation.get("code") or "clean_room_check_failed"),
                    path=str(cr_violation.get("path") or "$"),
                    detail=str(cr_violation.get("detail") or "Clean-room compatibility check failed"),
                )
            )

    latency_ms = _elapsed_ms()
    if max_verification_ms is not None and latency_ms > float(max_verification_ms):
        violations.append(
            CartridgeVerificationViolation(
                code="verification_latency_exceeded",
                path="$",
                detail=(
                    f"Verification took {latency_ms:.3f}ms, exceeding "
                    f"max_verification_ms={float(max_verification_ms):.3f}ms"
                ),
            )
        )

    return _finalize(
        CartridgeVerificationResult(
            ok=len(violations) == 0,
            bundle_sha256=actual_sha,
            expected_sha256=expected_sha,
            violations=tuple(violations),
            checked_counts=checked_counts,
            latency_ms=latency_ms,
            signature_valid=signature_valid,
            merkle_valid=merkle_valid,
            witness_replay_ok=witness_replay_ok,
            privacy_clean=privacy_clean,
        )
    )
