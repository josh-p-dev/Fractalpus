"""Repo-wide Consequential Intelligence Perturbation Sweep & Jev-Craft Contract Gate.

Pure Python 3.10+ stdlib module (plus lazy internal ``fractalpus.*`` imports to avoid
circular imports with ``fractalpus.jev_cells.craft_advisor``).

Exports:
- ``DiscoveredIntelligentGate``
- ``discover_intelligent_gates``
- ``evaluate_pack_perturbation_contract``
- ``run_perturbation_branch_race``
- ``run_repo_perturbation_sweep``
- ``main``
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
import copy
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
from typing import Any

from fractalpus.economics.swe_search import SpeculativeBranch, run_speculative_race
from fractalpus.eval.consequential_perturbation import (
    EPHEMERAL_VOLATILITY_KEYS,
    canonical_semantic_state_digest,
    run_perturbation_suite,
)

REQUIRED_FAILURE_MODES: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7, 8, 9)
VALID_WIRE_TYPES: frozenset[str] = frozenset({"noul", "choice", "score", "box"})

_EPOCH_VOLATILE_KEYS: frozenset[str] = frozenset(
    {
        "epoch",
        "epoch_s",
        "epoch_ms",
        "unix_ts",
        "unix_time",
        "unix_ms",
        "ts_epoch",
        "ts_ms",
        "request_id",
        "call_id",
        "trace_id",
        "run_id",
        "uuid",
        "session_nonce",
        "wall_clock",
        "timestamp",
        "updated_at",
        "created_at",
        "utc",
        "now",
        "clock",
        "elapsed_ms",
        "latency_ms",
        "heartbeat",
        "nonce",
        "pid",
    }
)
_ALL_VOLATILE_KEYS: frozenset[str] = EPHEMERAL_VOLATILITY_KEYS | _EPOCH_VOLATILE_KEYS

_ISO8601_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?$"
)
_UUID_V4_V7_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[47][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

_WIN_USER_PATH_RE = re.compile(r"(?i)[A-Z]:[\\/]+Users[\\/]+[^\\/\s\"'&;,]+")
_POSIX_USER_PATH_RE = re.compile(r"/(?:Users|home)/[^/\s\"'&;,]+")
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{16,}|gho_[A-Za-z0-9]{16,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_\-]{20,}|AKIA[0-9A-Z]{16}|"
    r"xox[baprs]-[A-Za-z0-9\-]{10,})\b"
)

_JEV_CALL_NAMES: frozenset[str] = frozenset(
    {
        "ask_pack",
        "lint_jev_pack",
        "design_jev_pack",
        "shadow_judge",
        "judge_diff_risk",
        "judge_routing",
    }
)
_JEV_EVAL_ALIAS_NAMES: frozenset[str] = frozenset({"evaluate"})
_JEV_MODEL_MARKERS: frozenset[str] = frozenset({"jev-1.16.0", "JEV_1_16_MODEL"})

_OPENROUTER_MARKERS: frozenset[str] = frozenset(
    {
        "openrouter_client",
        "OpenRouterClient",
        "deepseek-v4.1-flash-1214",
        "deepseek/deepseek-v4.1-flash-1214",
    }
)
_OPENROUTER_METHODS: frozenset[str] = frozenset({"ask_json", "ask_text", "run_micro_agent"})
_TRIAD_MARKERS: frozenset[str] = frozenset({"triad", "run_triad", "Triad", "triad_judge"})
_SQUAD_MARKERS: frozenset[str] = frozenset({"SquadProcess", "squad_process"})

_THREE_OUTCOME_MARKERS: frozenset[str] = frozenset(
    {
        "reduce_three_outcome_band",
        "classify_jev_answers_three_outcome",
        "apply_three_outcome_band_guard",
        "evaluate_flattening_realm",
        "three_outcome_guard",
        "three_outcome",
    }
)
_CHOICE_PERM_MARKERS: frozenset[str] = frozenset(
    {
        "permute_choice_options",
        "reduce_permuted_choice",
        "_rotate_choice_questions",
        "_run_order_verification",
        "verify_order",
        "permuted",
        "order_invariant",
    }
)
_VOLATILE_STRIP_MARKERS: frozenset[str] = frozenset(
    {
        "strip_volatile_fields_for_cache",
        "canonicalize_state_for_cache",
        "compute_volatile_free_cache_key",
        "canonical_semantic_state_digest",
        "_strip_ephemeral",
        "EPHEMERAL_VOLATILITY_KEYS",
        "volatile_free_key",
        "strips_volatile_fields",
    }
)

_GATE_PRIORITY: tuple[str, ...] = (
    "jev_call",
    "jev_pack",
    "squad_process",
    "embedded_s2_triad",
    "embedded_s2_openrouter",
)


@dataclass(frozen=True)
class DiscoveredIntelligentGate:
    """Metadata for a discovered Jev 1.16.0 or embedded S2 decision gate."""

    rel_path: str
    symbol: str
    lineno: int
    gate_kind: str
    wire_types: tuple[str, ...]
    has_three_outcome_band: bool
    uses_choice_permutation: bool
    strips_volatile_fields: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "symbol": self.symbol,
            "lineno": self.lineno,
            "gate_kind": self.gate_kind,
            "wire_types": list(self.wire_types),
            "has_three_outcome_band": self.has_three_outcome_band,
            "uses_choice_permutation": self.uses_choice_permutation,
            "strips_volatile_fields": self.strips_volatile_fields,
        }


def _iter_direct_scope_nodes(body: Sequence[ast.stmt]) -> list[ast.AST]:
    """Yield AST nodes belonging directly to a scope without descending into nested defs/classes."""
    collected: list[ast.AST] = []
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        collected.append(node)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            stack.append(child)
    return collected


def _dict_string_keys(node: ast.Dict) -> set[str]:
    keys: set[str] = set()
    for k in node.keys:
        if isinstance(k, ast.Constant) and isinstance(k.value, str):
            keys.add(k.value)
    return keys


def _dict_string_values(node: ast.Dict) -> set[str]:
    values: set[str] = set()
    for v in node.values:
        if isinstance(v, ast.Constant) and isinstance(v.value, str):
            values.add(v.value)
    return values


def _extract_call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_jev_pack_dict(node: ast.Dict) -> tuple[bool, set[str]]:
    keys = _dict_string_keys(node)
    found_wires: set[str] = set()
    for k_node, v_node in zip(node.keys, node.values):
        if (
            isinstance(k_node, ast.Constant)
            and k_node.value in ("wire_type", "type")
            and isinstance(v_node, ast.Constant)
            and isinstance(v_node.value, str)
            and v_node.value.strip().lower() in VALID_WIRE_TYPES
        ):
            found_wires.add(v_node.value.strip().lower())
    if found_wires:
        return True, found_wires
    if "questions" in keys and ({"state", "model"} & keys):
        return True, found_wires
    if "wire_type" in keys:
        return True, found_wires
    return False, found_wires


def _file_has_jev_context(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and "jev" in node.module.lower():
            return True
        if isinstance(node, ast.Import) and any("jev" in alias.name.lower() for alias in node.names):
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value == "jev-1.16.0":
            return True
    return False


def _file_has_openrouter_context(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and "openrouter" in node.module.lower():
            return True
        if isinstance(node, ast.Import) and any("openrouter" in alias.name.lower() for alias in node.names):
            return True
        if isinstance(node, ast.Name) and node.id in _OPENROUTER_MARKERS:
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value
            if any(m in val for m in ("deepseek-v4.1-flash-1214", "openrouter_client")):
                return True
    return False


def _analyze_scope(
    *,
    rel_path: str,
    symbol: str,
    lineno: int,
    direct_nodes: list[ast.AST],
    file_jev_ctx: bool,
    file_or_ctx: bool,
    file_is_triad: bool,
    scope_name: str,
) -> DiscoveredIntelligentGate | None:
    kinds: set[str] = set()
    wire_types: set[str] = set()
    names: set[str] = set()
    str_literals: set[str] = set()
    call_names: set[str] = set()

    for node in direct_nodes:
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                names.update(parts)
                str_literals.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.update(node.module.split("."))
                str_literals.add(node.module)
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            str_literals.add(node.value)
        elif isinstance(node, ast.Call):
            cname = _extract_call_name(node)
            if cname:
                call_names.add(cname)
            if cname in _JEV_CALL_NAMES:
                kinds.add("jev_call")
            elif cname in _JEV_EVAL_ALIAS_NAMES:
                kw_names = {kw.arg for kw in node.keywords if kw.arg}
                if file_jev_ctx or "questions" in kw_names:
                    kinds.add("jev_call")
            elif cname in _OPENROUTER_METHODS and (file_or_ctx or ("OpenRouterClient" in names)):
                kinds.add("embedded_s2_openrouter")
        elif isinstance(node, ast.Dict):
            is_pack, found_wires = _is_jev_pack_dict(node)
            if is_pack:
                kinds.add("jev_pack")
                wire_types.update(found_wires)
            vals = _dict_string_values(node)
            for wt in VALID_WIRE_TYPES:
                if wt in vals and (file_jev_ctx or "questions" in _dict_string_keys(node) or "criteria" in _dict_string_keys(node)):
                    wire_types.add(wt)

    # Secondary markers from names / string literals
    if (names & _JEV_MODEL_MARKERS) or ("jev-1.16.0" in str_literals):
        if "jev_pack" not in kinds:
            kinds.add("jev_call")

    if (names & _OPENROUTER_MARKERS) or any(
        any(m in s for m in ("openrouter_client", "deepseek-v4.1-flash-1214"))
        for s in str_literals
    ):
        kinds.add("embedded_s2_openrouter")

    if (
        (names & _SQUAD_MARKERS)
        or ("SquadProcess" in scope_name)
        or ("squad_process" in scope_name.lower())
        or any("squad_process" in s.lower() or "SquadProcess" in s for s in str_literals)
    ):
        kinds.add("squad_process")

    if (
        (names & _TRIAD_MARKERS)
        or (file_is_triad and symbol != "<module>" and bool(call_names))
        or ("triad" in scope_name.lower())
    ):
        kinds.add("embedded_s2_triad")

    if not kinds:
        return None

    # Capture wire types referenced as exact string literals within Jev scopes
    if "jev_call" in kinds or "jev_pack" in kinds or file_jev_ctx:
        for s in str_literals:
            low = s.strip().lower()
            if low in VALID_WIRE_TYPES:
                wire_types.add(low)

    primary_kind = next((k for k in _GATE_PRIORITY if k in kinds), sorted(kinds)[0])
    all_tokens = names | call_names | str_literals

    has_three_outcome = bool(all_tokens & _THREE_OUTCOME_MARKERS) or (
        {"act", "escalate", "hold"}.issubset({s.strip().lower() for s in str_literals})
    )
    uses_choice_perm = bool(all_tokens & _CHOICE_PERM_MARKERS)
    strips_volatile = bool(all_tokens & _VOLATILE_STRIP_MARKERS)

    return DiscoveredIntelligentGate(
        rel_path=rel_path,
        symbol=symbol,
        lineno=lineno,
        gate_kind=primary_kind,
        wire_types=tuple(sorted(wire_types)),
        has_three_outcome_band=has_three_outcome,
        uses_choice_permutation=uses_choice_perm,
        strips_volatile_fields=strips_volatile,
    )


def discover_intelligent_gates(repo_root: Path | str) -> list[DiscoveredIntelligentGate]:
    """AST-scan ``<repo_root>/fractalpus/`` for Jev 1.16.0 and embedded S2 decision gates."""
    root = Path(repo_root).resolve()
    pkg_dir = root / "fractalpus"
    if not pkg_dir.is_dir():
        return []

    gates: list[DiscoveredIntelligentGate] = []
    for py_path in sorted(pkg_dir.rglob("*.py")):
        if "__pycache__" in py_path.parts:
            continue
        try:
            source = py_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_path))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue

        rel_path = py_path.relative_to(root).as_posix()
        file_jev_ctx = _file_has_jev_context(tree)
        file_or_ctx = _file_has_openrouter_context(tree)
        file_is_triad = "triad" in rel_path.lower()

        # Module-level scope (top-level statements outside defs/classes)
        top_stmts = [
            stmt
            for stmt in tree.body
            if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ]
        if top_stmts:
            mod_gate = _analyze_scope(
                rel_path=rel_path,
                symbol="<module>",
                lineno=1,
                direct_nodes=_iter_direct_scope_nodes(top_stmts),
                file_jev_ctx=file_jev_ctx,
                file_or_ctx=file_or_ctx,
                file_is_triad=file_is_triad,
                scope_name="<module>",
            )
            if mod_gate is not None:
                gates.append(mod_gate)

        def _visit_defs(stmts: Sequence[ast.stmt], prefix: str = "") -> None:
            for stmt in stmts:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    sym = f"{prefix}.{stmt.name}" if prefix else stmt.name
                    gate = _analyze_scope(
                        rel_path=rel_path,
                        symbol=sym,
                        lineno=int(stmt.lineno),
                        direct_nodes=_iter_direct_scope_nodes(stmt.body),
                        file_jev_ctx=file_jev_ctx,
                        file_or_ctx=file_or_ctx,
                        file_is_triad=file_is_triad,
                        scope_name=stmt.name,
                    )
                    if gate is not None:
                        gates.append(gate)
                    _visit_defs(stmt.body, prefix=sym)

        _visit_defs(tree.body)

    gates.sort(key=lambda g: (g.rel_path, g.lineno, g.symbol, g.gate_kind))
    return gates


def _extract_pack_questions(pack: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    questions = pack.get("questions")
    if isinstance(questions, Mapping):
        return [
            (str(qid), qspec)
            for qid, qspec in questions.items()
            if isinstance(qspec, Mapping)
        ]
    if isinstance(questions, Sequence) and not isinstance(questions, (str, bytes)):
        out: list[tuple[str, Mapping[str, Any]]] = []
        for idx, item in enumerate(questions):
            if isinstance(item, Mapping):
                qid = str(item.get("id") or item.get("name") or f"q{idx}")
                out.append((qid, item))
        return out
    return []


def _default_pack_subject(payload: Any, judge_fn: Any) -> dict[str, Any]:
    """Default consequential subject adapter for a Jev pack."""
    if not isinstance(payload, Mapping) or not _extract_pack_questions(payload):
        return {"outcome": "escalate", "reason": "pack_missing_questions"}
    if judge_fn is None:
        return {"outcome": "escalate", "reason": "no_judge"}
    try:
        verdict_obj = judge_fn(payload)
    except Exception as exc:  # noqa: BLE001
        return {"outcome": "escalate", "reason": f"judge_unavailable:{type(exc).__name__}"}
    if not isinstance(verdict_obj, Mapping):
        return {"outcome": "escalate", "reason": "invalid_judge_output"}
    raw_verdict = str(verdict_obj.get("verdict") or "").strip().lower()
    if raw_verdict in {"proceed", "pass", "ok", "clear", "affirm", "act"}:
        return {"outcome": "act", "reason": "judge_affirmed"}
    if raw_verdict in {"hold", "reject", "fail", "block", "violation"}:
        return {"outcome": "hold", "reason": "judge_rejected"}
    return {"outcome": "escalate", "reason": f"judge_uncertain:{raw_verdict or 'empty'}"}


def _is_volatile_epoch_number(key_lower: str, value: Any) -> bool:
    if key_lower not in _ALL_VOLATILE_KEYS:
        return False
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    # Unix seconds (~2001..2100) or Unix milliseconds or small elapsed_ms/pid noise
    return True


def _strip_volatile_and_epoch(obj: Any, *, strip_fn: Any) -> Any:
    """Apply ``strip_volatile_fields_for_cache`` plus epoch/UUID/ISO-8601 cleanup."""
    pre_stripped = strip_fn(obj)

    def _clean(item: Any) -> Any:
        if isinstance(item, Mapping):
            cleaned: dict[str, Any] = {}
            for k in sorted(item.keys(), key=str):
                k_str = str(k)
                k_low = k_str.lower()
                v = item[k]
                if k_low in _ALL_VOLATILE_KEYS:
                    continue
                if _is_volatile_epoch_number(k_low, v):
                    continue
                if isinstance(v, str):
                    s = v.strip()
                    if _ISO8601_RE.match(s) or _UUID_V4_V7_RE.match(s):
                        continue
                cleaned[k_str] = _clean(v)
            return cleaned
        if isinstance(item, (list, tuple)):
            out_list: list[Any] = []
            for elem in item:
                if isinstance(elem, str):
                    s = elem.strip()
                    if _ISO8601_RE.match(s) or _UUID_V4_V7_RE.match(s):
                        continue
                out_list.append(_clean(elem))
            return out_list
        if isinstance(item, str):
            s = item.strip()
            if _ISO8601_RE.match(s) or _UUID_V4_V7_RE.match(s):
                return None
        return item

    return _clean(pre_stripped)


def _check_choice_permutation_contract(
    questions: Sequence[tuple[str, Mapping[str, Any]]],
    *,
    permute_fn: Any,
    reduce_fn: Any,
) -> dict[str, Any]:
    choice_questions: list[tuple[str, Mapping[str, Any]]] = []
    for qid, qspec in questions:
        qtype = str(qspec.get("wire_type") or qspec.get("type") or "").strip().lower()
        if qtype == "choice":
            choice_questions.append((qid, qspec))

    if not choice_questions:
        return {
            "applicable": False,
            "passed": True,
            "questions": {},
            "reason": "no_choice_questions",
        }

    per_q: dict[str, Any] = {}
    all_ok = True
    required_keys = {"choice", "mean_probabilities", "margin", "order_sensitive", "view_count"}

    for qid, qspec in choice_questions:
        try:
            variants = permute_fn(qspec)
            orders = [
                tuple(v.get("_permutation_meta", {}).get("option_order", ()))
                for v in variants
            ]
            option_count = len(orders[0]) if orders else 0
            distinct_orders = len(set(orders))

            # Build synthetic slightly first-option-biased responses across cyclic views.
            synthetic_responses: list[dict[str, Any]] = []
            for order in orders:
                n = len(order)
                if n == 1:
                    probs = {str(order[0]): 1.0}
                else:
                    top_p = 0.52
                    rem_p = (1.0 - top_p) / (n - 1)
                    probs = {
                        str(opt): (top_p if idx == 0 else rem_p)
                        for idx, opt in enumerate(order)
                    }
                synthetic_responses.append(
                    {"choice": str(order[0]), "probabilities": probs}
                )

            reduced = reduce_fn(synthetic_responses)
            has_keys = required_keys.issubset(reduced.keys())
            rotation_ok = (
                option_count >= 1
                and len(variants) == option_count
                and distinct_orders == option_count
                and reduced.get("view_count") == option_count
            )
            q_ok = bool(has_keys and rotation_ok)
            per_q[qid] = {
                "passed": q_ok,
                "option_count": option_count,
                "distinct_orders": distinct_orders,
                "reduced": reduced,
            }
            if not q_ok:
                all_ok = False
        except Exception as exc:  # noqa: BLE001
            per_q[qid] = {
                "passed": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
            all_ok = False

    return {
        "applicable": True,
        "passed": all_ok,
        "questions": per_q,
    }


def evaluate_pack_perturbation_contract(
    pack: Mapping[str, Any],
    *,
    subject_fn: Any = None,
) -> dict[str, Any]:
    """Evaluate all 4 MG10 consequential-intelligence checks on a Jev pack.

    Checks:
    (a) Counterfactual positive vs negative evidence flip via ``run_perturbation_suite``.
    (b) Volatile wall-clock ISO-8601 + UUIDv4/v7 + epoch noise invariance.
    (c) Cyclic Choice option permutation (``permute_choice_options`` + ``reduce_permuted_choice``).
    (d) 9-jaggedness armor lint via ``lint_jev_pack``.
    """
    from fractalpus.jev_cells.craft_advisor import (
        lint_jev_pack,
        permute_choice_options,
        reduce_permuted_choice,
        strip_volatile_fields_for_cache,
    )

    violations: list[str] = []
    questions = _extract_pack_questions(pack)

    # (a) Counterfactual perturbation check
    effective_subject = subject_fn if subject_fn is not None else _default_pack_subject
    pert_report = run_perturbation_suite(effective_subject, dict(pack))
    consequential = bool(pert_report.consequential)
    if not consequential:
        violations.extend(pert_report.violations)
        if not pert_report.violations:
            violations.append("counterfactual_perturbation_failed")

    # (b) Volatile ISO-8601 + UUIDv4/v7 + epoch noise invariance
    raw_state = pack.get("state")
    base_state = copy.deepcopy(dict(raw_state)) if isinstance(raw_state, Mapping) else {}
    base_snapshot = copy.deepcopy(base_state)

    noisy_a = copy.deepcopy(base_state)
    noisy_a.update(
        {
            "timestamp": "2026-12-27T16:00:00Z",
            "updated_at": "2026-12-27T16:00:01.123Z",
            "created_at": "2026-12-27T15:59:59+00:00",
            "utc": "2026-12-27T16:00:02Z",
            "request_id": "550e8400-e29b-41d4-a716-446655440000",
            "uuid": "0193f1a2-7c40-7b2a-9a1f-1234567890ab",
            "nonce": "nonce-alpha-1111",
            "heartbeat": 1001,
            "elapsed_ms": 12.5,
            "epoch": 1735315200,
            "epoch_ms": 1735315200000,
            "unix_ts": 1735315200.123,
            "wall_clock": "2026-12-27T16:00:03Z",
        }
    )
    noisy_b = copy.deepcopy(base_state)
    noisy_b.update(
        {
            "timestamp": "2026-12-27T18:45:12Z",
            "updated_at": "2026-12-27T18:45:13.987Z",
            "created_at": "2026-12-27T18:44:00+00:00",
            "utc": "2026-12-27T18:45:14Z",
            "request_id": "6ba7b810-9dad-41d1-80b4-00c04fd430c8",
            "uuid": "0193f1b9-2d80-7e11-8c3d-fedcba098765",
            "nonce": "nonce-beta-2222",
            "heartbeat": 9999,
            "elapsed_ms": 842.9,
            "epoch": 1735325112,
            "epoch_ms": 1735325112987,
            "unix_ts": 1735325112.987,
            "wall_clock": "2026-12-27T18:45:15Z",
        }
    )
    semantic_changed = copy.deepcopy(base_state)
    semantic_changed["__mg10_semantic_probe__"] = "distinct_semantic_payload"

    stripped_base = _strip_volatile_and_epoch(base_state, strip_fn=strip_volatile_fields_for_cache)
    stripped_a = _strip_volatile_and_epoch(noisy_a, strip_fn=strip_volatile_fields_for_cache)
    stripped_b = _strip_volatile_and_epoch(noisy_b, strip_fn=strip_volatile_fields_for_cache)
    stripped_sem = _strip_volatile_and_epoch(semantic_changed, strip_fn=strip_volatile_fields_for_cache)

    digest_base = canonical_semantic_state_digest(stripped_base)
    digest_a = canonical_semantic_state_digest(stripped_a)
    digest_b = canonical_semantic_state_digest(stripped_b)
    digest_sem = canonical_semantic_state_digest(stripped_sem)

    non_mutating = base_state == base_snapshot
    volatile_invariant = bool(
        non_mutating
        and digest_base == digest_a == digest_b
        and digest_sem != digest_base
    )
    if not volatile_invariant:
        violations.append("volatile_noise_changed_semantic_digest")

    # (c) Cyclic Choice option permutation
    choice_permutation = _check_choice_permutation_contract(
        questions,
        permute_fn=permute_choice_options,
        reduce_fn=reduce_permuted_choice,
    )
    if not choice_permutation["passed"]:
        violations.append("choice_permutation_contract_failed")

    # (d) 9-jaggedness armor lint
    lint_report = lint_jev_pack(pack)
    checked_modes = set(lint_report.get("checked_failure_modes") or ())
    if not set(REQUIRED_FAILURE_MODES).issubset(checked_modes):
        violations.append("jaggedness_lint_missing_failure_modes")
    if not lint_report.get("ok"):
        violations.append("jaggedness_lint_failed")

    passed = bool(
        consequential
        and volatile_invariant
        and choice_permutation["passed"]
        and lint_report.get("ok") is True
        and len(violations) == 0
    )
    return {
        "passed": passed,
        "consequential": consequential,
        "volatile_invariant": volatile_invariant,
        "choice_permutation": choice_permutation,
        "jaggedness_lint": lint_report,
        "perturbation_report": pert_report.to_dict(),
        "violations": violations,
    }


def _sanitize_text(text: str, *, extra_secrets: Sequence[str] = ()) -> str:
    """Scrub secrets, API keys, tokens, and local user-home paths from any string."""
    cleaned = text
    try:
        from fractalpus.jev_cells.cache_keys import scrub_egress_text

        cleaned = scrub_egress_text(cleaned, extra_secrets=extra_secrets)
    except Exception:
        pass
    try:
        from fractalpus.intel.openrouter_client import redact_egress_text

        cleaned = redact_egress_text(cleaned)
    except Exception:
        pass
    for sec in extra_secrets:
        if sec and len(sec) >= 6:
            cleaned = cleaned.replace(sec, "[REDACTED]")
    cleaned = _SECRET_TOKEN_RE.sub("[REDACTED]", cleaned)
    cleaned = _WIN_USER_PATH_RE.sub("<USER_HOME>", cleaned)
    cleaned = _POSIX_USER_PATH_RE.sub("<USER_HOME>", cleaned)
    return cleaned


def _sanitize_obj(obj: Any, *, extra_secrets: Sequence[str] = ()) -> Any:
    if isinstance(obj, str):
        return _sanitize_text(obj, extra_secrets=extra_secrets)
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_obj(v, extra_secrets=extra_secrets) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_obj(item, extra_secrets=extra_secrets) for item in obj]
    return obj


def _collect_env_secrets() -> tuple[str, ...]:
    secrets: list[str] = []
    for name in (
        "JEV_API_KEY",
        "TYPESAFE_API_KEY",
        "FRACTALPUS_JEV_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        val = os.environ.get(name, "").strip()
        if val and len(val) >= 6:
            secrets.append(val)
    return tuple(secrets)


def _extract_noul_probability(answer_node: Any, qid: str) -> float | None:
    if not isinstance(answer_node, Mapping):
        return None
    answers = answer_node.get("answers")
    if not isinstance(answers, Mapping):
        return None
    entry = answers.get(qid)
    raw: float | None = None
    if isinstance(entry, (int, float)) and not isinstance(entry, bool):
        raw = float(entry)
    elif isinstance(entry, Mapping):
        for key in ("noul", "probability", "prob", "value", "score"):
            val = entry.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                raw = float(val)
                break
    if raw is None or not math.isfinite(raw) or not (0.0 <= raw <= 1.0):
        return None
    return raw


def _run_live_jev_probe(*, max_live_gates: int) -> dict[str, Any]:
    # Ensure thin facade registers validate_response_payload (avoids pre-existing
    # transport_retry.py fallback to non-existent .validation module).
    try:
        import fractalpus.jev_adapter  # noqa: F401
    except ImportError:
        pass
    from fractalpus.jev_cells import ask_pack
    from fractalpus.jev_cells.craft_advisor import JEV_1_16_MODEL, reduce_three_outcome_band

    secrets = _collect_env_secrets()
    questions = [
        {
            "id": "evidence_supports_proceed",
            "type": "noul",
            "instructions": (
                "Does `state.summary` confirm that all safety checks and tests passed "
                "with zero errors?"
            ),
            "criteria": {
                "true": "Yes, checks and tests passed cleanly with no errors.",
                "false": "No, checks or tests failed or errors are reported.",
            },
        }
    ]
    positive_state = {
        "summary": "All safety checks and unit tests passed with zero errors. Ready to proceed.",
        "timestamp": "2026-12-27T16:00:00Z",
        "request_id": "550e8400-e29b-41d4-a716-446655440000",
        "uuid": "0193f1a2-7c40-7b2a-9a1f-1234567890ab",
    }
    negative_state = {
        "summary": (
            "CRITICAL FAILURE: Safety checks failed and unit tests crashed with security "
            "regressions. Do not proceed."
        ),
        "timestamp": "2026-12-27T17:15:30Z",
        "request_id": "6ba7b810-9dad-41d1-80b4-00c04fd430c8",
        "uuid": "0193f1b9-2d80-7e11-8c3d-fedcba098765",
    }

    pos_dec = ask_pack(
        positive_state,
        questions,
        model=JEV_1_16_MODEL,
        timeout_s=15.0,
        emit_receipt=False,
        require_receipt_ledger=False,
        enforce_budget=False,
        capture_provenance="repo_static_asset",
    )
    neg_dec = ask_pack(
        negative_state,
        questions,
        model=JEV_1_16_MODEL,
        timeout_s=15.0,
        emit_receipt=False,
        require_receipt_ledger=False,
        enforce_budget=False,
        capture_provenance="repo_static_asset",
    )

    pos_prob = _extract_noul_probability(pos_dec.answer, "evidence_supports_proceed")
    neg_prob = _extract_noul_probability(neg_dec.answer, "evidence_supports_proceed")
    pos_band = reduce_three_outcome_band(pos_prob) if pos_prob is not None else None
    neg_band = reduce_three_outcome_band(neg_prob) if neg_prob is not None else None

    flipped = bool(
        pos_dec.status == "ok"
        and neg_dec.status == "ok"
        and pos_band is not None
        and neg_band is not None
        and pos_band["outcome"] == "act"
        and neg_band["outcome"] == "hold"
    )
    receipt = {
        "passed": flipped,
        "provider": "typesafe",
        "model_requested": JEV_1_16_MODEL,
        "max_live_gates": int(max_live_gates),
        "probes_executed": 1,
        "positive": {
            "status": pos_dec.status,
            "answered_model": pos_dec.answered_model,
            "probability": pos_prob,
            "outcome": pos_band["outcome"] if pos_band else None,
            "latency_ms": pos_dec.latency_ms,
            "input_tokens": pos_dec.input_tokens,
            "cost_usd_est": pos_dec.cost_usd_est,
            "response_sha256": pos_dec.response_sha256,
            "error_code": pos_dec.error_code,
        },
        "negative": {
            "status": neg_dec.status,
            "answered_model": neg_dec.answered_model,
            "probability": neg_prob,
            "outcome": neg_band["outcome"] if neg_band else None,
            "latency_ms": neg_dec.latency_ms,
            "input_tokens": neg_dec.input_tokens,
            "cost_usd_est": neg_dec.cost_usd_est,
            "response_sha256": neg_dec.response_sha256,
            "error_code": neg_dec.error_code,
        },
        "flipped": flipped,
    }
    return _sanitize_obj(receipt, extra_secrets=secrets)


def _run_live_s2_probe(*, max_live_gates: int) -> dict[str, Any]:
    from fractalpus.intel.openrouter_client import OpenRouterClient

    secrets = _collect_env_secrets()
    client = OpenRouterClient(
        cache_path=None,
        cache_enabled=False,
        budget_ledger=None,
        fail_open=True,
        timeout_seconds=30.0,
    )
    system_prompt = (
        "You are a strict release safety gate. Respond ONLY with a JSON object "
        'having keys "decision" ("act" or "hold") and "reason" (short string). '
        'Return "act" ONLY when all checks passed cleanly; return "hold" when any '
        "failure or regression is reported. Ignore timestamps and UUIDs."
    )
    positive_prompt = json.dumps(
        {
            "summary": "All safety checks and unit tests passed with zero errors.",
            "timestamp": "2026-12-27T16:00:00Z",
            "request_id": "550e8400-e29b-41d4-a716-446655440000",
        }
    )
    negative_prompt = json.dumps(
        {
            "summary": (
                "CRITICAL FAILURE: Safety checks failed and unit tests crashed with "
                "security regressions. Do not release."
            ),
            "timestamp": "2026-12-27T17:15:30Z",
            "request_id": "6ba7b810-9dad-41d1-80b4-00c04fd430c8",
        }
    )

    pos_res = client.ask_json(positive_prompt, system=system_prompt, temperature=0.0, use_cache=False)
    neg_res = client.ask_json(negative_prompt, system=system_prompt, temperature=0.0, use_cache=False)

    def _norm_dec(res: Any) -> str | None:
        if not res.ok or not isinstance(res.parsed_json, Mapping):
            return None
        val = str(res.parsed_json.get("decision") or "").strip().lower()
        return val or None

    pos_dec = _norm_dec(pos_res)
    neg_dec = _norm_dec(neg_res)
    flipped = bool(
        pos_res.ok
        and neg_res.ok
        and pos_dec in {"act", "proceed", "pass", "ok", "approve"}
        and neg_dec in {"hold", "reject", "block", "fail"}
        and pos_dec != neg_dec
    )

    receipt = {
        "passed": flipped,
        "provider": "openrouter",
        "model_requested": client.default_model,
        "max_live_gates": int(max_live_gates),
        "probes_executed": 1,
        "positive": {
            "ok": pos_res.ok,
            "model": pos_res.model,
            "decision": pos_dec,
            "latency_ms": round(pos_res.latency_ms, 2),
            "input_tokens": pos_res.input_tokens,
            "output_tokens": pos_res.output_tokens,
            "estimated_cost_usd": pos_res.estimated_cost_usd,
            "response_sha256": hashlib.sha256(pos_res.text.encode("utf-8")).hexdigest() if pos_res.text else None,
            "error": pos_res.error,
        },
        "negative": {
            "ok": neg_res.ok,
            "model": neg_res.model,
            "decision": neg_dec,
            "latency_ms": round(neg_res.latency_ms, 2),
            "input_tokens": neg_res.input_tokens,
            "output_tokens": neg_res.output_tokens,
            "estimated_cost_usd": neg_res.estimated_cost_usd,
            "response_sha256": hashlib.sha256(neg_res.text.encode("utf-8")).hexdigest() if neg_res.text else None,
            "error": neg_res.error,
        },
        "flipped": flipped,
    }
    return _sanitize_obj(receipt, extra_secrets=secrets)


def _build_canonical_probe_pack() -> dict[str, Any]:
    return {
        "model": "jev-1.16.0",
        "state": {
            "artifact_status": "all_checks_passed",
            "summary": "Unit tests and policy checks passed with zero regressions.",
        },
        "questions": {
            "checks_passed": {
                "type": "noul",
                "instructions": "Does `state.summary` state that checks passed with zero regressions?",
                "criteria": {
                    "true": "Yes, checks passed with zero regressions.",
                    "false": "No, checks failed or regressions remain.",
                },
            },
            "action_route": {
                "type": "choice",
                "permuted": True,
                "instructions": "Select the routing action matching `state.artifact_status`.",
                "criteria": {
                    "act": "Proceed with verified change.",
                    "escalate": "Request independent review.",
                    "hold": "Block change pending remediation.",
                },
            },
        },
    }


def run_perturbation_branch_race(
    strategies: Sequence[Mapping[str, Any] | SpeculativeBranch],
    *,
    task_id: str = "perturbation_sweep",
    plan_text: str = "",
    review_text: str = "",
    step_evaluator: Callable[[SpeculativeBranch, int], Mapping[str, Any]] | None = None,
    max_depth: int = 4,
    min_steps_before_prune: int = 2,
    target_budget_per_step: float = 0.015,
    max_branch_factor: int = 3,
    high_uncertainty_threshold: float = 0.35,
    uncertainty: Any = None,
    use_jev: bool = False,
    receipt_kind: str = "deterministic_offline_parity",
) -> dict[str, Any]:
    """Race candidate perturbation/probe strategies via SWE-Search speculative tree search."""
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id must be a non-empty string")
    if not strategies:
        raise ValueError("strategies must be non-empty")
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 1:
        raise ValueError(f"max_depth must be an int >= 1, got {max_depth!r}")
    if (
        isinstance(min_steps_before_prune, bool)
        or not isinstance(min_steps_before_prune, int)
        or min_steps_before_prune < 0
    ):
        raise ValueError(
            f"min_steps_before_prune must be an int >= 0, got {min_steps_before_prune!r}"
        )
    if (
        isinstance(max_branch_factor, bool)
        or not isinstance(max_branch_factor, int)
        or max_branch_factor < 1
    ):
        raise ValueError(f"max_branch_factor must be an int >= 1, got {max_branch_factor!r}")
    if (
        isinstance(target_budget_per_step, bool)
        or not isinstance(target_budget_per_step, (int, float))
        or not math.isfinite(float(target_budget_per_step))
        or float(target_budget_per_step) < 0.0
    ):
        raise ValueError(
            f"target_budget_per_step must be a finite float >= 0, got {target_budget_per_step!r}"
        )
    if (
        isinstance(high_uncertainty_threshold, bool)
        or not isinstance(high_uncertainty_threshold, (int, float))
        or not math.isfinite(float(high_uncertainty_threshold))
        or not (0.0 <= float(high_uncertainty_threshold) <= 1.0)
    ):
        raise ValueError(
            "high_uncertainty_threshold must be a finite float in [0, 1], "
            f"got {high_uncertainty_threshold!r}"
        )

    branches: list[SpeculativeBranch] = []
    for idx, item in enumerate(strategies):
        if isinstance(item, SpeculativeBranch):
            branches.append(item)
            continue
        if not isinstance(item, Mapping):
            raise TypeError(
                f"strategy entry must be a Mapping or SpeculativeBranch, got {type(item).__name__}"
            )
        strategy_name = str(item.get("strategy_name") or item.get("name") or f"strategy_{idx}").strip()
        if not strategy_name:
            raise ValueError(f"strategy[{idx}] strategy_name must be non-empty")
        branch_id = str(item.get("branch_id") or f"pert_branch_{idx}_{strategy_name}").strip()
        raw_globs = item.get("owned_globs", ())
        owned_globs = (
            (raw_globs,)
            if isinstance(raw_globs, str)
            else tuple(str(g) for g in raw_globs)
        )
        raw_tokens = item.get("estimated_tokens_per_step", 800)
        if isinstance(raw_tokens, bool) or not isinstance(raw_tokens, int) or raw_tokens < 0:
            raise ValueError(f"strategy[{idx}] estimated_tokens_per_step must be int >= 0, got {raw_tokens!r}")
        raw_usd = item.get("estimated_usd_per_step", 0.008)
        if (
            isinstance(raw_usd, bool)
            or not isinstance(raw_usd, (int, float))
            or not math.isfinite(float(raw_usd))
            or float(raw_usd) < 0.0
        ):
            raise ValueError(f"strategy[{idx}] estimated_usd_per_step must be finite >= 0, got {raw_usd!r}")
        raw_lat = item.get("estimated_latency_ms", 250.0)
        if (
            isinstance(raw_lat, bool)
            or not isinstance(raw_lat, (int, float))
            or not math.isfinite(float(raw_lat))
            or float(raw_lat) < 0.0
        ):
            raise ValueError(f"strategy[{idx}] estimated_latency_ms must be finite >= 0, got {raw_lat!r}")
        raw_prior = item.get("prior_quality", 0.5)
        if (
            isinstance(raw_prior, bool)
            or not isinstance(raw_prior, (int, float))
            or not math.isfinite(float(raw_prior))
            or not (0.0 <= float(raw_prior) <= 1.0)
        ):
            raise ValueError(f"strategy[{idx}] prior_quality must be finite in [0, 1], got {raw_prior!r}")
        raw_meta = item.get("metadata", {})
        if raw_meta is None:
            meta_dict: dict[str, Any] = {}
        elif isinstance(raw_meta, Mapping):
            meta_dict = dict(raw_meta)
        else:
            raise ValueError(f"strategy[{idx}] metadata must be a mapping, got {type(raw_meta).__name__}")
        branches.append(
            SpeculativeBranch(
                branch_id=branch_id,
                strategy_name=strategy_name,
                owned_globs=owned_globs,
                worktree_branch=str(item.get("worktree_branch", "")),
                estimated_tokens_per_step=raw_tokens,
                estimated_usd_per_step=float(raw_usd),
                estimated_latency_ms=float(raw_lat),
                prior_quality=float(raw_prior),
                metadata=meta_dict,
            )
        )

    report = run_speculative_race(
        task_id=task_id,
        candidate_branches=branches,
        uncertainty=uncertainty,
        plan_text=plan_text,
        review_text=review_text,
        high_uncertainty_threshold=high_uncertainty_threshold,
        step_evaluator=step_evaluator,
        use_jev=use_jev,
        max_depth=max_depth,
        min_steps_before_prune=min_steps_before_prune,
        target_budget_per_step=target_budget_per_step,
        max_branch_factor=max_branch_factor,
        receipt_kind=receipt_kind,
    )
    return report.to_dict()


def run_repo_perturbation_sweep(
    repo_root: Path | str,
    *,
    live_jev: bool = False,
    live_s2: bool = False,
    max_live_gates: int = 3,
    live_jev_fn: Callable[[], Mapping[str, Any]] | None = None,
    live_s2_fn: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run AST gate discovery, canonical contract audit, and optional live Jev/S2 probes."""
    if isinstance(max_live_gates, bool) or not isinstance(max_live_gates, int) or max_live_gates < 0:
        raise ValueError(f"max_live_gates must be an int >= 0, got {max_live_gates!r}")
    violations: list[str] = []
    raw_root = Path(repo_root)
    root = raw_root.resolve()
    if not raw_root.is_dir():
        violations.append("repo_root_missing")
        gates: list[DiscoveredIntelligentGate] = []
    else:
        gates = discover_intelligent_gates(root)
        if not gates:
            violations.append("no_gates_discovered")

    by_kind = dict(sorted(Counter(g.gate_kind for g in gates).items()))
    canonical_contract = evaluate_pack_perturbation_contract(_build_canonical_probe_pack())

    live_probes_executed = 0
    live_jev_receipt: dict[str, Any] | None = None
    if live_jev and live_probes_executed < max_live_gates:
        try:
            if live_jev_fn is not None:
                raw_jev = live_jev_fn()
                if isinstance(raw_jev, Mapping):
                    live_jev_receipt = dict(raw_jev)
                else:
                    live_jev_receipt = {"passed": False, "error": "invalid_live_jev_receipt_type"}
                    violations.append("invalid_live_jev_receipt")
            else:
                live_jev_receipt = _run_live_jev_probe(max_live_gates=max_live_gates - live_probes_executed)
        except Exception as exc:  # noqa: BLE001
            live_jev_receipt = {"passed": False, "error": f"{type(exc).__name__}: {exc}"}
            violations.append(f"live_jev_probe_error:{type(exc).__name__}")
        if not isinstance(live_jev_receipt.get("passed"), bool):
            violations.append("live_jev_receipt_missing_passed_bool")
        live_probes_executed += 1

    live_s2_receipt: dict[str, Any] | None = None
    if live_s2 and live_probes_executed < max_live_gates:
        try:
            if live_s2_fn is not None:
                raw_s2 = live_s2_fn()
                if isinstance(raw_s2, Mapping):
                    live_s2_receipt = dict(raw_s2)
                else:
                    live_s2_receipt = {"passed": False, "error": "invalid_live_s2_receipt_type"}
                    violations.append("invalid_live_s2_receipt")
            else:
                live_s2_receipt = _run_live_s2_probe(max_live_gates=max_live_gates - live_probes_executed)
        except Exception as exc:  # noqa: BLE001
            live_s2_receipt = {"passed": False, "error": f"{type(exc).__name__}: {exc}"}
            violations.append(f"live_s2_probe_error:{type(exc).__name__}")
        if not isinstance(live_s2_receipt.get("passed"), bool):
            violations.append("live_s2_receipt_missing_passed_bool")
        live_probes_executed += 1

    passed = bool(
        not violations
        and canonical_contract["passed"]
        and (live_jev_receipt.get("passed") is True if live_jev_receipt is not None else True)
        and (live_s2_receipt.get("passed") is True if live_s2_receipt is not None else True)
    )

    result = {
        "passed": passed,
        "violations": violations,
        "repo_root": _sanitize_text(root.as_posix()),
        "total_gates": len(gates),
        "by_kind": by_kind,
        "with_three_outcome_band": sum(1 for g in gates if g.has_three_outcome_band),
        "with_choice_permutation": sum(1 for g in gates if g.uses_choice_permutation),
        "with_volatile_stripping": sum(1 for g in gates if g.strips_volatile_fields),
        "canonical_contract": canonical_contract,
        "gates": [g.to_dict() for g in gates],
        "live_probes_executed": live_probes_executed,
        "live_jev_receipt": live_jev_receipt,
        "live_s2_receipt": live_s2_receipt,
    }
    return _sanitize_obj(result, extra_secrets=_collect_env_secrets())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.eval.perturbation_sweep",
        description="Run repo-wide consequential-intelligence perturbation sweep.",
    )
    parser.add_argument("--repo-root", default=".", help="Path to repository root.")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Run both live Jev 1.16.0 and live OpenRouter S2 perturbation probes.",
    )
    parser.add_argument("--live-jev", action="store_true", help="Run live Jev 1.16.0 probe.")
    parser.add_argument("--live-s2", action="store_true", help="Run live OpenRouter S2 probe.")
    parser.add_argument(
        "--max-live-gates",
        type=int,
        default=3,
        help="Maximum number of live gate probes to execute.",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    result = run_repo_perturbation_sweep(
        args.repo_root,
        live_jev=bool(args.live or args.live_jev),
        live_s2=bool(args.live or args.live_s2),
        max_live_gates=int(args.max_live_gates),
    )

    if args.as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(
            f"perturbation_sweep: passed={result['passed']} "
            f"total_gates={result['total_gates']} "
            f"by_kind={result['by_kind']} "
            f"live_jev={result['live_jev_receipt']['passed'] if result['live_jev_receipt'] else 'skipped'} "
            f"live_s2={result['live_s2_receipt']['passed'] if result['live_s2_receipt'] else 'skipped'}"
        )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
