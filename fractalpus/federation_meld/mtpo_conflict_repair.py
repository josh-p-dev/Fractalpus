"""CoAgent MTPO Advisory Conflict-Repair Engine.

Pure Python 3.10+ stdlib implementation for:
1. AST-based Python interface signature extraction (functions, async functions,
   classes, dataclasses with fields, and public methods).
2. Deterministic contract drift classification (breaking vs. additive).
3. Cone_1 worktree conflict localization against touched files, imports, and call sites.
4. Non-aborting, cryptographically signed advisory interface notice creation,
   constant-time verification, and atomic inbox broadcast.
5. Minimal typed repair-plan synthesis with explicit post-repair verification gates.
6. DecisionContractV1 / DecisionEffectV1 receipt emission.

Zero network calls, zero third-party dependencies, zero literal secrets or local paths.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from difflib import SequenceMatcher
from enum import Enum
import hashlib
import hmac
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import subprocess
import sys
import tempfile
import time
from typing import Any

DECISION_CONTRACT_SCHEMA = "DecisionContractV1"
DECISION_EFFECT_SCHEMA = "DecisionEffectV1"
MTPO_PRODUCER_ID = "fractalpus.federation_meld.mtpo_conflict_repair"
ADVISORY_NOTICE_SCHEMA = "AdvisoryInterfaceNoticeV1"
REPAIR_PLAN_SCHEMA = "RepairPlanV1"

_SAFE_NOTICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_VALID_PARAM_KINDS = frozenset({"posonly", "positional", "vararg", "kwonly", "varkw"})
_VALID_SYMBOL_KINDS = frozenset({"function", "async_function", "method", "class", "dataclass"})
_VALID_GATE_KINDS = frozenset({"ast_syntax", "signature_compat", "pytest_targeted"})
_VALID_ACTION_KINDS = frozenset(
    {
        "keyword_shim",
        "param_adapter",
        "symbol_alias",
        "call_site_update",
        "return_adapter",
        "base_class_adapter",
    }
)


class DriftKind(str, Enum):
    """Classification of interface signature drifts between upstream and downstream."""

    ADDED_REQUIRED_PARAM = "added_required_param"
    ADDED_OPTIONAL_PARAM = "added_optional_param"
    REMOVED_PARAM = "removed_param"
    RENAMED_PARAM = "renamed_param"
    REORDERED_PARAM = "reordered_param"
    DEFAULT_CHANGED = "default_changed"
    RETURN_TYPE_DRIFT = "return_type_drift"
    BASE_CLASS_DRIFT = "base_class_drift"
    SYMBOL_REMOVED = "symbol_removed"
    SYMBOL_RENAMED = "symbol_renamed"
    SYMBOL_ADDED = "symbol_added"


class DriftSeverity(str, Enum):
    """Severity of a detected contract drift."""

    BREAKING = "breaking"
    ADDITIVE = "additive"


@dataclass(frozen=True)
class ParamSpec:
    """Extracted AST parameter (or dataclass field) specification."""

    name: str
    kind: str
    annotation: str | None = None
    has_default: bool = False
    default_repr: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in _VALID_PARAM_KINDS:
            raise ValueError(f"Invalid param kind: {self.kind!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "annotation": self.annotation,
            "has_default": self.has_default,
            "default_repr": self.default_repr,
        }


@dataclass(frozen=True)
class SymbolSignature:
    """Extracted AST signature for a function, method, class, or dataclass."""

    symbol_name: str
    qualname: str
    symbol_kind: str
    params: tuple[ParamSpec, ...] = ()
    return_annotation: str | None = None
    bases: tuple[str, ...] = ()
    fields: tuple[ParamSpec, ...] = ()
    module_path: str = ""
    lineno: int = 1
    is_async: bool = False

    def __post_init__(self) -> None:
        if self.symbol_kind not in _VALID_SYMBOL_KINDS:
            raise ValueError(f"Invalid symbol_kind: {self.symbol_kind!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol_name": self.symbol_name,
            "qualname": self.qualname,
            "symbol_kind": self.symbol_kind,
            "params": [p.to_dict() for p in self.params],
            "return_annotation": self.return_annotation,
            "bases": list(self.bases),
            "fields": [f.to_dict() for f in self.fields],
            "module_path": self.module_path,
            "lineno": self.lineno,
            "is_async": self.is_async,
        }


@dataclass(frozen=True)
class ContractDrift:
    """A single classified drift between upstream and downstream signatures."""

    drift_id: str
    symbol_name: str
    module_path: str
    kind: DriftKind
    severity: DriftSeverity
    summary: str
    before_signature: str | None
    after_signature: str | None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "drift_id": self.drift_id,
            "symbol_name": self.symbol_name,
            "module_path": self.module_path,
            "kind": self.kind.value if isinstance(self.kind, DriftKind) else str(self.kind),
            "severity": (
                self.severity.value if isinstance(self.severity, DriftSeverity) else str(self.severity)
            ),
            "summary": self.summary,
            "before_signature": self.before_signature,
            "after_signature": self.after_signature,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class WorktreeCone:
    """Observed footprint of an active sibling worktree."""

    worktree_id: str
    worktree_path: str
    touched_files: tuple[str, ...] = ()
    imported_symbols: tuple[str, ...] = ()
    call_sites: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "worktree_id": self.worktree_id,
            "worktree_path": self.worktree_path,
            "touched_files": list(self.touched_files),
            "imported_symbols": list(self.imported_symbols),
            "call_sites": {k: list(v) for k, v in sorted(self.call_sites.items())},
        }


@dataclass(frozen=True)
class ConflictConeMatch:
    """Cone_1 intersection result for a worktree affected by interface drifts."""

    worktree_id: str
    worktree_path: str
    intersecting_symbols: tuple[str, ...] = ()
    intersecting_files: tuple[str, ...] = ()
    drift_ids: tuple[str, ...] = ()
    cone_level: str = "Cone_1"
    symbol_files: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "worktree_id": self.worktree_id,
            "worktree_path": self.worktree_path,
            "intersecting_symbols": list(self.intersecting_symbols),
            "intersecting_files": list(self.intersecting_files),
            "drift_ids": list(self.drift_ids),
            "cone_level": self.cone_level,
            "symbol_files": {k: list(v) for k, v in sorted(self.symbol_files.items())},
        }


@dataclass(frozen=True)
class AdvisoryInterfaceNotice:
    """Non-aborting, signed advisory notice delivered to an affected worktree inbox."""

    notice_id: str
    worktree_id: str
    worktree_path: str
    module_path: str
    drifts: tuple[ContractDrift, ...] = ()
    intersecting_symbols: tuple[str, ...] = ()
    created_utc: str = ""
    nonce: str = ""
    schema_version: str = ADVISORY_NOTICE_SCHEMA
    abort_session: bool = False
    digest_sha256: str = ""
    signature_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "notice_id": self.notice_id,
            "worktree_id": self.worktree_id,
            "worktree_path": self.worktree_path,
            "module_path": self.module_path,
            "drifts": [d.to_dict() for d in self.drifts],
            "intersecting_symbols": list(self.intersecting_symbols),
            "created_utc": self.created_utc,
            "nonce": self.nonce,
            "abort_session": self.abort_session,
            "digest_sha256": self.digest_sha256,
            "signature_sha256": self.signature_sha256,
        }


@dataclass(frozen=True)
class VerificationGate:
    """Explicit post-repair verification check attached to a RepairPlan."""

    gate_id: str
    kind: str
    description: str
    command: tuple[str, ...] = ()
    target_symbol: str | None = None
    target_path: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in _VALID_GATE_KINDS:
            raise ValueError(f"Invalid verification gate kind: {self.kind!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id,
            "kind": self.kind,
            "description": self.description,
            "command": list(self.command),
            "target_symbol": self.target_symbol,
            "target_path": self.target_path,
        }


@dataclass(frozen=True)
class RepairStep:
    """A minimal typed adapter or reconciliation step for a detected drift."""

    step_id: str
    action_kind: str
    target_symbol: str
    target_file: str
    summary: str
    code_template: str
    drift_id: str

    def __post_init__(self) -> None:
        if self.action_kind not in _VALID_ACTION_KINDS:
            raise ValueError(f"Invalid repair action_kind: {self.action_kind!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "action_kind": self.action_kind,
            "target_symbol": self.target_symbol,
            "target_file": self.target_file,
            "summary": self.summary,
            "code_template": self.code_template,
            "drift_id": self.drift_id,
        }


@dataclass(frozen=True)
class RepairPlan:
    """Typed conflict-repair plan with verification gates and DecisionContract/Effect."""

    plan_id: str
    module_path: str
    drifts: tuple[ContractDrift, ...] = ()
    affected_worktrees: tuple[ConflictConeMatch, ...] = ()
    steps: tuple[RepairStep, ...] = ()
    verification_gates: tuple[VerificationGate, ...] = ()
    decision_contract: dict[str, Any] = field(default_factory=dict)
    decision_effect: dict[str, Any] = field(default_factory=dict)
    schema_version: str = REPAIR_PLAN_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "plan_id": self.plan_id,
            "module_path": self.module_path,
            "drifts": [d.to_dict() for d in self.drifts],
            "affected_worktrees": [w.to_dict() for w in self.affected_worktrees],
            "steps": [s.to_dict() for s in self.steps],
            "verification_gates": [g.to_dict() for g in self.verification_gates],
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _short_hash(*parts: Any, length: int = 16) -> str:
    raw = _canonical_json(parts)
    return _sha256_hex(raw)[:length]


def _safe_unparse(node: ast.AST | None) -> str | None:
    if node is None:
        return None
    try:
        return ast.unparse(node)
    except Exception:
        return type(node).__name__


def _normalize_path_str(path_str: str) -> str:
    cleaned = path_str.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


def _is_dataclass_decorator(dec: ast.expr) -> bool:
    target = dec.func if isinstance(dec, ast.Call) else dec
    if isinstance(target, ast.Name) and target.id == "dataclass":
        return True
    if isinstance(target, ast.Attribute) and target.attr == "dataclass":
        return True
    return False


def _is_classvar_annotation(annotation: ast.expr | None) -> bool:
    if annotation is None:
        return False
    rendered = _safe_unparse(annotation) or ""
    return rendered == "ClassVar" or rendered.startswith("ClassVar[") or ".ClassVar" in rendered


def _extract_func_params(args: ast.arguments) -> tuple[ParamSpec, ...]:
    params: list[ParamSpec] = []

    positional_all = list(args.posonlyargs) + list(args.args)
    defaults_all = list(args.defaults)
    default_offset = len(positional_all) - len(defaults_all)

    for idx, arg in enumerate(positional_all):
        kind = "posonly" if idx < len(args.posonlyargs) else "positional"
        has_default = idx >= default_offset
        default_node = defaults_all[idx - default_offset] if has_default else None
        params.append(
            ParamSpec(
                name=arg.arg,
                kind=kind,
                annotation=_safe_unparse(arg.annotation),
                has_default=has_default,
                default_repr=_safe_unparse(default_node),
            )
        )

    if args.vararg is not None:
        params.append(
            ParamSpec(
                name=args.vararg.arg,
                kind="vararg",
                annotation=_safe_unparse(args.vararg.annotation),
                has_default=False,
                default_repr=None,
            )
        )

    for arg, default_node in zip(args.kwonlyargs, args.kw_defaults):
        has_default = default_node is not None
        params.append(
            ParamSpec(
                name=arg.arg,
                kind="kwonly",
                annotation=_safe_unparse(arg.annotation),
                has_default=has_default,
                default_repr=_safe_unparse(default_node),
            )
        )

    if args.kwarg is not None:
        params.append(
            ParamSpec(
                name=args.kwarg.arg,
                kind="varkw",
                annotation=_safe_unparse(args.kwarg.annotation),
                has_default=False,
                default_repr=None,
            )
        )

    return tuple(params)


def _extract_dataclass_fields(
    node: ast.ClassDef, *, include_private: bool
) -> tuple[ParamSpec, ...]:
    fields: list[ParamSpec] = []
    for stmt in node.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            fname = stmt.target.id
            if not include_private and fname.startswith("_"):
                continue
            if _is_classvar_annotation(stmt.annotation):
                continue
            has_default = stmt.value is not None
            fields.append(
                ParamSpec(
                    name=fname,
                    kind="positional",
                    annotation=_safe_unparse(stmt.annotation),
                    has_default=has_default,
                    default_repr=_safe_unparse(stmt.value),
                )
            )
    return tuple(fields)


def _format_signature(sig: SymbolSignature) -> str:
    if sig.symbol_kind in {"class", "dataclass"}:
        bases_str = f"({', '.join(sig.bases)})" if sig.bases else ""
        prefix = "@dataclass class " if sig.symbol_kind == "dataclass" else "class "
        if sig.fields:
            field_parts = []
            for f in sig.fields:
                part = f.name
                if f.annotation:
                    part += f": {f.annotation}"
                if f.has_default and f.default_repr is not None:
                    part += f" = {f.default_repr}"
                field_parts.append(part)
            return f"{prefix}{sig.symbol_name}{bases_str}[{', '.join(field_parts)}]"
        return f"{prefix}{sig.symbol_name}{bases_str}"

    prefix = "async def " if sig.symbol_kind == "async_function" else "def "
    parts: list[str] = []
    inserted_posonly_sep = False
    inserted_kwonly_sep = False
    has_vararg = any(p.kind == "vararg" for p in sig.params)
    for idx, p in enumerate(sig.params):
        if p.kind == "posonly":
            piece = p.name
            if p.annotation:
                piece += f": {p.annotation}"
            if p.has_default and p.default_repr is not None:
                piece += f" = {p.default_repr}"
            parts.append(piece)
            next_is_posonly = idx + 1 < len(sig.params) and sig.params[idx + 1].kind == "posonly"
            if not next_is_posonly and not inserted_posonly_sep:
                parts.append("/")
                inserted_posonly_sep = True
            continue
        if p.kind == "kwonly" and not has_vararg and not inserted_kwonly_sep:
            parts.append("*")
            inserted_kwonly_sep = True
        if p.kind == "vararg":
            piece = f"*{p.name}"
            if p.annotation:
                piece += f": {p.annotation}"
        elif p.kind == "varkw":
            piece = f"**{p.name}"
            if p.annotation:
                piece += f": {p.annotation}"
        else:
            piece = p.name
            if p.annotation:
                piece += f": {p.annotation}"
            if p.has_default and p.default_repr is not None:
                piece += f" = {p.default_repr}"
        parts.append(piece)
    ret = f" -> {sig.return_annotation}" if sig.return_annotation else ""
    return f"{prefix}{sig.symbol_name}({', '.join(parts)}){ret}"


def extract_module_signatures(
    source: str,
    *,
    module_path: str = "<module>",
    include_private: bool = False,
) -> dict[str, SymbolSignature]:
    """Parse Python source with ``ast.parse`` and extract symbol signatures.

    Extracts top-level public functions, async functions, classes, dataclasses
    (including dataclass fields), and public methods (``ClassName.method_name``).
    """
    tree = ast.parse(source, filename=module_path)
    signatures: dict[str, SymbolSignature] = {}

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not include_private and node.name.startswith("_"):
                continue
            is_async = isinstance(node, ast.AsyncFunctionDef)
            kind = "async_function" if is_async else "function"
            signatures[node.name] = SymbolSignature(
                symbol_name=node.name,
                qualname=node.name,
                symbol_kind=kind,
                params=_extract_func_params(node.args),
                return_annotation=_safe_unparse(node.returns),
                bases=(),
                fields=(),
                module_path=module_path,
                lineno=int(getattr(node, "lineno", 1)),
                is_async=is_async,
            )
        elif isinstance(node, ast.ClassDef):
            if not include_private and node.name.startswith("_"):
                continue
            is_dc = any(_is_dataclass_decorator(dec) for dec in node.decorator_list)
            dc_fields = _extract_dataclass_fields(node, include_private=include_private) if is_dc else ()
            bases = tuple(_safe_unparse(b) or "" for b in node.bases)
            init_node: ast.FunctionDef | ast.AsyncFunctionDef | None = None
            for stmt in node.body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == "__init__":
                    init_node = stmt
                    break
            if is_dc and init_node is None:
                class_params = dc_fields
            elif init_node is not None:
                raw_init = _extract_func_params(init_node.args)
                class_params = tuple(p for i, p in enumerate(raw_init) if not (i == 0 and p.name == "self"))
            else:
                class_params = ()
            signatures[node.name] = SymbolSignature(
                symbol_name=node.name,
                qualname=node.name,
                symbol_kind="dataclass" if is_dc else "class",
                params=class_params,
                return_annotation=None,
                bases=bases,
                fields=dc_fields,
                module_path=module_path,
                lineno=int(getattr(node, "lineno", 1)),
                is_async=False,
            )
            for stmt in node.body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not include_private and stmt.name.startswith("_"):
                        continue
                    qual = f"{node.name}.{stmt.name}"
                    stmt_async = isinstance(stmt, ast.AsyncFunctionDef)
                    signatures[qual] = SymbolSignature(
                        symbol_name=qual,
                        qualname=qual,
                        symbol_kind="method",
                        params=_extract_func_params(stmt.args),
                        return_annotation=_safe_unparse(stmt.returns),
                        bases=(),
                        fields=(),
                        module_path=module_path,
                        lineno=int(getattr(stmt, "lineno", 1)),
                        is_async=stmt_async,
                    )

    return signatures


def _make_drift(
    *,
    symbol_name: str,
    module_path: str,
    kind: DriftKind,
    severity: DriftSeverity,
    summary: str,
    before_signature: str | None,
    after_signature: str | None,
    details: dict[str, Any] | None = None,
) -> ContractDrift:
    det = dict(details or {})
    drift_id = f"drift_{_short_hash(module_path, symbol_name, kind.value, summary, det)}"
    return ContractDrift(
        drift_id=drift_id,
        symbol_name=symbol_name,
        module_path=module_path,
        kind=kind,
        severity=severity,
        summary=summary,
        before_signature=before_signature,
        after_signature=after_signature,
        details=det,
    )


def _param_signature_overlap(old_sig: SymbolSignature, new_sig: SymbolSignature) -> float:
    """Compute structural similarity between two symbols for rename detection."""
    if old_sig.symbol_kind != new_sig.symbol_kind:
        return 0.0
    if old_sig.symbol_kind == "method":
        old_cls = old_sig.symbol_name.split(".", 1)[0]
        new_cls = new_sig.symbol_name.split(".", 1)[0]
        if old_cls != new_cls:
            return 0.0

    old_params = old_sig.fields if old_sig.symbol_kind == "dataclass" else old_sig.params
    new_params = new_sig.fields if new_sig.symbol_kind == "dataclass" else new_sig.params
    old_names = {p.name for p in old_params}
    new_names = {p.name for p in new_params}

    if old_names or new_names:
        union = old_names | new_names
        inter = old_names & new_names
        param_jaccard = len(inter) / len(union) if union else 0.0
    else:
        param_jaccard = 0.0

    old_ret = old_sig.return_annotation
    new_ret = new_sig.return_annotation
    ret_bonus = 0.15 if (old_ret is not None and old_ret == new_ret) else 0.0

    old_bases = set(old_sig.bases)
    new_bases = set(new_sig.bases)
    base_bonus = 0.0
    if old_bases and old_bases == new_bases:
        base_bonus = 0.35

    name_sim = SequenceMatcher(
        None,
        old_sig.symbol_name.split(".")[-1].lower(),
        new_sig.symbol_name.split(".")[-1].lower(),
    ).ratio()

    if old_sig.symbol_kind == "class":
        if old_bases and old_bases == new_bases and name_sim >= 0.45:
            return 0.65 + 0.35 * name_sim
        return 0.0

    # Functions, methods, dataclasses: require meaningful parameter overlap
    if not (old_names and new_names):
        return 0.0
    if param_jaccard < 0.5:
        return 0.0
    return min(1.0, 0.7 * param_jaccard + ret_bonus + base_bonus + 0.15 * name_sim)


def _diff_params(
    old_sig: SymbolSignature,
    new_sig: SymbolSignature,
    *,
    module_path: str,
) -> list[ContractDrift]:
    drifts: list[ContractDrift] = []
    before_str = _format_signature(old_sig)
    after_str = _format_signature(new_sig)

    old_params = old_sig.fields if old_sig.symbol_kind == "dataclass" else old_sig.params
    new_params = new_sig.fields if new_sig.symbol_kind == "dataclass" else new_sig.params

    old_by_name = {p.name: (idx, p) for idx, p in enumerate(old_params)}
    new_by_name = {p.name: (idx, p) for idx, p in enumerate(new_params)}

    matched_names = [p.name for p in old_params if p.name in new_by_name]

    # 1. Default changes on matched parameter names
    for name in matched_names:
        _, op = old_by_name[name]
        _, np = new_by_name[name]
        if op.has_default and not np.has_default:
            drifts.append(
                _make_drift(
                    symbol_name=old_sig.symbol_name,
                    module_path=module_path,
                    kind=DriftKind.DEFAULT_CHANGED,
                    severity=DriftSeverity.BREAKING,
                    summary=f"Default removed from parameter '{name}' in '{old_sig.symbol_name}'",
                    before_signature=before_str,
                    after_signature=after_str,
                    details={
                        "param_name": name,
                        "change": "default_removed",
                        "before_default": op.default_repr,
                        "after_default": None,
                    },
                )
            )
        elif not op.has_default and np.has_default:
            drifts.append(
                _make_drift(
                    symbol_name=old_sig.symbol_name,
                    module_path=module_path,
                    kind=DriftKind.DEFAULT_CHANGED,
                    severity=DriftSeverity.ADDITIVE,
                    summary=f"Default added to parameter '{name}' in '{old_sig.symbol_name}'",
                    before_signature=before_str,
                    after_signature=after_str,
                    details={
                        "param_name": name,
                        "change": "default_added",
                        "before_default": None,
                        "after_default": np.default_repr,
                    },
                )
            )
        elif op.has_default and np.has_default and op.default_repr != np.default_repr:
            drifts.append(
                _make_drift(
                    symbol_name=old_sig.symbol_name,
                    module_path=module_path,
                    kind=DriftKind.DEFAULT_CHANGED,
                    severity=DriftSeverity.ADDITIVE,
                    summary=f"Default value changed for parameter '{name}' in '{old_sig.symbol_name}'",
                    before_signature=before_str,
                    after_signature=after_str,
                    details={
                        "param_name": name,
                        "change": "default_value_changed",
                        "before_default": op.default_repr,
                        "after_default": np.default_repr,
                    },
                )
            )
        if op.kind != np.kind:
            drifts.append(
                _make_drift(
                    symbol_name=old_sig.symbol_name,
                    module_path=module_path,
                    kind=DriftKind.REORDERED_PARAM,
                    severity=DriftSeverity.BREAKING,
                    summary=(
                        f"Parameter '{name}' kind changed from '{op.kind}' to '{np.kind}' "
                        f"in '{old_sig.symbol_name}'"
                    ),
                    before_signature=before_str,
                    after_signature=after_str,
                    details={
                        "param_name": name,
                        "change": "kind_changed",
                        "before_kind": op.kind,
                        "after_kind": np.kind,
                    },
                )
            )

    # 2. Check reordering among matched positional/posonly parameters
    pos_kinds = {"posonly", "positional"}
    matched_pos_old = [
        p.name for p in old_params if p.name in new_by_name and p.kind in pos_kinds and new_by_name[p.name][1].kind in pos_kinds
    ]
    matched_pos_new = [
        p.name for p in new_params if p.name in old_by_name and p.kind in pos_kinds and old_by_name[p.name][1].kind in pos_kinds
    ]
    if matched_pos_old != matched_pos_new:
        drifts.append(
            _make_drift(
                symbol_name=old_sig.symbol_name,
                module_path=module_path,
                kind=DriftKind.REORDERED_PARAM,
                severity=DriftSeverity.BREAKING,
                summary=f"Positional parameters reordered in '{old_sig.symbol_name}': {matched_pos_old} -> {matched_pos_new}",
                before_signature=before_str,
                after_signature=after_str,
                details={
                    "before_order": matched_pos_old,
                    "after_order": matched_pos_new,
                },
            )
        )

    # 3. Unmatched params: detect renames before classifying removed/added
    old_unmatched = [(idx, p) for idx, p in enumerate(old_params) if p.name not in new_by_name]
    new_unmatched = [(idx, p) for idx, p in enumerate(new_params) if p.name not in old_by_name]

    paired_old_idx: set[int] = set()
    paired_new_idx: set[int] = set()

    # Pair unmatched params sharing exact positional slot and compatible kind
    for o_idx, op in old_unmatched:
        if op.kind in {"vararg", "varkw"}:
            continue
        for n_idx, np in new_unmatched:
            if n_idx in paired_new_idx or np.kind in {"vararg", "varkw"}:
                continue
            if o_idx == n_idx and (
                op.kind == np.kind or {op.kind, np.kind} <= pos_kinds
            ):
                paired_old_idx.add(o_idx)
                paired_new_idx.add(n_idx)
                drifts.append(
                    _make_drift(
                        symbol_name=old_sig.symbol_name,
                        module_path=module_path,
                        kind=DriftKind.RENAMED_PARAM,
                        severity=DriftSeverity.BREAKING,
                        summary=f"Parameter '{op.name}' renamed to '{np.name}' in '{old_sig.symbol_name}'",
                        before_signature=before_str,
                        after_signature=after_str,
                        details={
                            "old_name": op.name,
                            "new_name": np.name,
                            "index": o_idx,
                            "kind": np.kind,
                        },
                    )
                )
                break

    # Remaining unmatched old -> REMOVED_PARAM
    for o_idx, op in old_unmatched:
        if o_idx in paired_old_idx:
            continue
        drifts.append(
            _make_drift(
                symbol_name=old_sig.symbol_name,
                module_path=module_path,
                kind=DriftKind.REMOVED_PARAM,
                severity=DriftSeverity.BREAKING,
                summary=f"Parameter '{op.name}' removed from '{old_sig.symbol_name}'",
                before_signature=before_str,
                after_signature=after_str,
                details={"param_name": op.name, "kind": op.kind, "index": o_idx},
            )
        )

    # Remaining unmatched new -> ADDED_REQUIRED_PARAM or ADDED_OPTIONAL_PARAM
    for n_idx, np in new_unmatched:
        if n_idx in paired_new_idx:
            continue
        is_optional = np.has_default or np.kind in {"vararg", "varkw"}
        kind = DriftKind.ADDED_OPTIONAL_PARAM if is_optional else DriftKind.ADDED_REQUIRED_PARAM
        severity = DriftSeverity.ADDITIVE if is_optional else DriftSeverity.BREAKING
        qualifier = "optional" if is_optional else "required"
        drifts.append(
            _make_drift(
                symbol_name=old_sig.symbol_name,
                module_path=module_path,
                kind=kind,
                severity=severity,
                summary=f"Added {qualifier} parameter '{np.name}' to '{old_sig.symbol_name}'",
                before_signature=before_str,
                after_signature=after_str,
                details={
                    "param_name": np.name,
                    "kind": np.kind,
                    "has_default": np.has_default,
                    "default_repr": np.default_repr,
                    "annotation": np.annotation,
                },
            )
        )

    return drifts


def diff_interface_signatures(
    upstream_source: str,
    downstream_source: str,
    *,
    module_path: str = "<module>",
    include_private: bool = False,
) -> tuple[ContractDrift, ...]:
    """Compare upstream (old/base) and downstream (new/modified) Python source interfaces.

    Returns a deterministic tuple of ``ContractDrift`` sorted by ``(symbol_name, kind, drift_id)``.
    """
    upstream = extract_module_signatures(
        upstream_source, module_path=module_path, include_private=include_private
    )
    downstream = extract_module_signatures(
        downstream_source, module_path=module_path, include_private=include_private
    )

    drifts: list[ContractDrift] = []

    removed_names = sorted(set(upstream) - set(downstream))
    added_names = sorted(set(downstream) - set(upstream))

    # Detect symbol renames via greedy best structural overlap
    rename_candidates: list[tuple[float, str, str]] = []
    for old_name in removed_names:
        for new_name in added_names:
            score = _param_signature_overlap(upstream[old_name], downstream[new_name])
            if score >= 0.55:
                rename_candidates.append((score, old_name, new_name))
    rename_candidates.sort(key=lambda item: (-item[0], item[1], item[2]))

    matched_removed: set[str] = set()
    matched_added: set[str] = set()
    for score, old_name, new_name in rename_candidates:
        if old_name in matched_removed or new_name in matched_added:
            continue
        matched_removed.add(old_name)
        matched_added.add(new_name)
        old_sig = upstream[old_name]
        new_sig = downstream[new_name]
        drifts.append(
            _make_drift(
                symbol_name=old_name,
                module_path=module_path,
                kind=DriftKind.SYMBOL_RENAMED,
                severity=DriftSeverity.BREAKING,
                summary=f"Symbol '{old_name}' renamed to '{new_name}'",
                before_signature=_format_signature(old_sig),
                after_signature=_format_signature(new_sig),
                details={
                    "old_symbol": old_name,
                    "new_symbol": new_name,
                    "overlap_score": round(score, 4),
                },
            )
        )

    for old_name in removed_names:
        if old_name in matched_removed:
            continue
        old_sig = upstream[old_name]
        drifts.append(
            _make_drift(
                symbol_name=old_name,
                module_path=module_path,
                kind=DriftKind.SYMBOL_REMOVED,
                severity=DriftSeverity.BREAKING,
                summary=f"Symbol '{old_name}' removed from interface",
                before_signature=_format_signature(old_sig),
                after_signature=None,
                details={"symbol_kind": old_sig.symbol_kind},
            )
        )

    for new_name in added_names:
        if new_name in matched_added:
            continue
        new_sig = downstream[new_name]
        drifts.append(
            _make_drift(
                symbol_name=new_name,
                module_path=module_path,
                kind=DriftKind.SYMBOL_ADDED,
                severity=DriftSeverity.ADDITIVE,
                summary=f"Symbol '{new_name}' added to interface",
                before_signature=None,
                after_signature=_format_signature(new_sig),
                details={"symbol_kind": new_sig.symbol_kind},
            )
        )

    # Compare symbols present in both upstream and downstream
    for name in sorted(set(upstream) & set(downstream)):
        old_sig = upstream[name]
        new_sig = downstream[name]
        before_str = _format_signature(old_sig)
        after_str = _format_signature(new_sig)

        # Base class drift (for classes / dataclasses)
        if old_sig.bases != new_sig.bases:
            drifts.append(
                _make_drift(
                    symbol_name=name,
                    module_path=module_path,
                    kind=DriftKind.BASE_CLASS_DRIFT,
                    severity=DriftSeverity.BREAKING,
                    summary=f"Base classes changed for '{name}': {list(old_sig.bases)} -> {list(new_sig.bases)}",
                    before_signature=before_str,
                    after_signature=after_str,
                    details={
                        "before_bases": list(old_sig.bases),
                        "after_bases": list(new_sig.bases),
                    },
                )
            )

        # Return type drift
        if old_sig.return_annotation != new_sig.return_annotation:
            severity = (
                DriftSeverity.ADDITIVE
                if old_sig.return_annotation is None and new_sig.return_annotation is not None
                else DriftSeverity.BREAKING
            )
            drifts.append(
                _make_drift(
                    symbol_name=name,
                    module_path=module_path,
                    kind=DriftKind.RETURN_TYPE_DRIFT,
                    severity=severity,
                    summary=(
                        f"Return type changed for '{name}': "
                        f"{old_sig.return_annotation!r} -> {new_sig.return_annotation!r}"
                    ),
                    before_signature=before_str,
                    after_signature=after_str,
                    details={
                        "before_return": old_sig.return_annotation,
                        "after_return": new_sig.return_annotation,
                    },
                )
            )

        # Sync <-> Async conversion drift
        old_async = old_sig.symbol_kind == "async_function" or old_sig.is_async
        new_async = new_sig.symbol_kind == "async_function" or new_sig.is_async
        if old_async != new_async:
            drifts.append(
                _make_drift(
                    symbol_name=name,
                    module_path=module_path,
                    kind=DriftKind.RETURN_TYPE_DRIFT,
                    severity=DriftSeverity.BREAKING,
                    summary=(
                        f"Async/sync mismatch for '{name}': "
                        f"{'async' if old_async else 'sync'} -> {'async' if new_async else 'sync'}"
                    ),
                    before_signature=before_str,
                    after_signature=after_str,
                    details={
                        "change": "async_changed",
                        "before_async": old_async,
                        "after_async": new_async,
                    },
                )
            )

        # Parameters / dataclass fields / class explicit constructor drift
        if old_sig.symbol_kind == "class" and new_sig.symbol_kind == "class":
            if old_sig.params or new_sig.params:
                init_old = SymbolSignature(
                    symbol_name=f"{name}.__init__",
                    qualname=f"{name}.__init__",
                    symbol_kind="method",
                    params=old_sig.params,
                    module_path=module_path,
                    lineno=old_sig.lineno,
                )
                init_new = SymbolSignature(
                    symbol_name=f"{name}.__init__",
                    qualname=f"{name}.__init__",
                    symbol_kind="method",
                    params=new_sig.params,
                    module_path=module_path,
                    lineno=new_sig.lineno,
                )
                drifts.extend(_diff_params(init_old, init_new, module_path=module_path))
        else:
            drifts.extend(_diff_params(old_sig, new_sig, module_path=module_path))

    drifts.sort(key=lambda d: (d.symbol_name, d.kind.value, d.drift_id))
    return tuple(drifts)


def _paths_match(drift_module_path: str, touched_file: str) -> bool:
    norm_drift = _normalize_path_str(drift_module_path)
    norm_touch = _normalize_path_str(touched_file)
    if not norm_drift or not norm_touch or norm_drift == "<module>":
        return False
    if norm_drift == norm_touch:
        return True
    if norm_drift.endswith("/" + norm_touch) or norm_touch.endswith("/" + norm_drift):
        return True
    if ("/" not in norm_drift or "/" not in norm_touch) and (
        PurePosixPath(norm_drift).name == PurePosixPath(norm_touch).name
    ):
        return True
    return False


def _symbol_matches_ref(drift: ContractDrift, ref: str) -> bool:
    sym = drift.symbol_name
    if ref == sym:
        return True
    # Class.method prefix matching
    if "." in sym:
        cls_prefix = sym.split(".", 1)[0]
        if ref == cls_prefix:
            return True
    if "." in ref:
        ref_cls = ref.split(".", 1)[0]
        if sym == ref_cls:
            return True
    # Also check renamed new_symbol in details
    new_sym = drift.details.get("new_symbol")
    if isinstance(new_sym, str) and new_sym:
        if ref == new_sym:
            return True
        if "." in new_sym and ref == new_sym.split(".", 1)[0]:
            return True
    return False


def localize_conflict_cone(
    drifts: Sequence[ContractDrift],
    worktrees: Sequence[WorktreeCone],
) -> tuple[ConflictConeMatch, ...]:
    """Compute Cone_1 intersections between detected drifts and active worktrees."""
    matches: list[ConflictConeMatch] = []

    for wt in sorted(worktrees, key=lambda w: w.worktree_id):
        hit_symbols: set[str] = set()
        hit_files: set[str] = set()
        hit_drifts: set[str] = set()
        per_symbol_files: dict[str, set[str]] = {}

        symbol_refs = set(wt.imported_symbols) | set(wt.call_sites.keys())

        for drift in drifts:
            drift_hit = False

            for ref in symbol_refs:
                if _symbol_matches_ref(drift, ref):
                    hit_symbols.add(drift.symbol_name)
                    sym_bucket = per_symbol_files.setdefault(drift.symbol_name, set())
                    for site_file in wt.call_sites.get(ref, ()):
                        hit_files.add(site_file)
                        sym_bucket.add(site_file)
                    drift_hit = True

            for touched in wt.touched_files:
                if _paths_match(drift.module_path, touched):
                    hit_files.add(touched)
                    per_symbol_files.setdefault(drift.symbol_name, set()).add(touched)
                    drift_hit = True

            if drift_hit:
                hit_drifts.add(drift.drift_id)

        if hit_drifts:
            matches.append(
                ConflictConeMatch(
                    worktree_id=wt.worktree_id,
                    worktree_path=wt.worktree_path,
                    intersecting_symbols=tuple(sorted(hit_symbols)),
                    intersecting_files=tuple(sorted(hit_files)),
                    drift_ids=tuple(sorted(hit_drifts)),
                    cone_level="Cone_1",
                    symbol_files={k: tuple(sorted(v)) for k, v in sorted(per_symbol_files.items()) if v},
                )
            )

    return tuple(matches)


def _notice_canonical_payload(notice_dict: Mapping[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in notice_dict.items()
        if k not in {"digest_sha256", "signature_sha256"}
    }


def _compute_notice_signature(digest_sha256: str, signing_key: str | None) -> str:
    if signing_key is not None:
        return hmac.new(
            signing_key.encode("utf-8"),
            digest_sha256.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
    return _sha256_hex(f"advisory-v1:{digest_sha256}")


def build_advisory_notice(
    match: ConflictConeMatch,
    drifts: Sequence[ContractDrift],
    *,
    module_path: str = "<module>",
    signing_key: str | None = None,
    created_utc: str | None = None,
) -> AdvisoryInterfaceNotice:
    """Build a non-aborting, cryptographically signed AdvisoryInterfaceNotice."""
    match_drift_ids = set(match.drift_ids)
    relevant_drifts = tuple(
        d for d in drifts if not match_drift_ids or d.drift_id in match_drift_ids
    )
    ts = created_utc or _utc_now_iso()
    nonce = secrets.token_hex(8)
    notice_id = f"adv_{_short_hash(match.worktree_id, module_path, ts, nonce, length=12)}"

    unsigned = AdvisoryInterfaceNotice(
        notice_id=notice_id,
        worktree_id=match.worktree_id,
        worktree_path=match.worktree_path,
        module_path=module_path,
        drifts=relevant_drifts,
        intersecting_symbols=match.intersecting_symbols,
        created_utc=ts,
        nonce=nonce,
        schema_version=ADVISORY_NOTICE_SCHEMA,
        abort_session=False,
        digest_sha256="",
        signature_sha256="",
    )
    digest = _sha256_hex(_canonical_json(_notice_canonical_payload(unsigned.to_dict())))
    signature = _compute_notice_signature(digest, signing_key)
    return AdvisoryInterfaceNotice(
        notice_id=notice_id,
        worktree_id=match.worktree_id,
        worktree_path=match.worktree_path,
        module_path=module_path,
        drifts=relevant_drifts,
        intersecting_symbols=match.intersecting_symbols,
        created_utc=ts,
        nonce=nonce,
        schema_version=ADVISORY_NOTICE_SCHEMA,
        abort_session=False,
        digest_sha256=digest,
        signature_sha256=signature,
    )


def verify_advisory_notice(
    notice: AdvisoryInterfaceNotice | Mapping[str, Any],
    *,
    signing_key: str | None = None,
) -> bool:
    """Verify notice digest_sha256 and signature_sha256 in constant time."""
    if isinstance(notice, AdvisoryInterfaceNotice):
        data: Mapping[str, Any] = notice.to_dict()
    elif isinstance(notice, Mapping):
        data = notice
    else:
        return False

    claimed_digest = data.get("digest_sha256")
    claimed_sig = data.get("signature_sha256")
    if not isinstance(claimed_digest, str) or not claimed_digest:
        return False
    if not isinstance(claimed_sig, str) or not claimed_sig:
        return False

    expected_digest = _sha256_hex(_canonical_json(_notice_canonical_payload(data)))
    expected_sig = _compute_notice_signature(expected_digest, signing_key)

    digest_ok = hmac.compare_digest(claimed_digest, expected_digest)
    sig_ok = hmac.compare_digest(claimed_sig, expected_sig)
    return bool(digest_ok and sig_ok)


def _validate_notice_id(notice_id: str) -> str:
    if not isinstance(notice_id, str) or not _SAFE_NOTICE_ID_RE.fullmatch(notice_id):
        raise ValueError(f"Unsafe or invalid notice_id: {notice_id!r}")
    if ".." in notice_id or "/" in notice_id or "\\" in notice_id:
        raise ValueError(f"Path traversal rejected in notice_id: {notice_id!r}")
    return notice_id


def _validate_inbox_rel(inbox_rel: str) -> Path:
    rel = Path(inbox_rel)
    if rel.is_absolute():
        raise ValueError(f"inbox_rel must be relative: {inbox_rel!r}")
    if ".." in rel.parts:
        raise ValueError(f"Path traversal rejected in inbox_rel: {inbox_rel!r}")
    return rel


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_adv_", suffix=".json", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        last_err: OSError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_path, target)
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.02 * (2**attempt))
        if last_err is not None:
            raise last_err
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def broadcast_advisory_notices(
    notices: Sequence[AdvisoryInterfaceNotice],
    *,
    inbox_rel: str = ".ops/advisory_inbox",
    signing_key: str | None = None,
    require_authenticated: bool = False,
) -> tuple[Path, ...]:
    """Atomically deliver verified advisory notices within each target worktree inbox."""
    rel = _validate_inbox_rel(inbox_rel)
    if require_authenticated and (not isinstance(signing_key, str) or not signing_key):
        raise ValueError("Authenticated broadcast requires a non-empty signing_key")

    written: list[Path] = []
    for notice in notices:
        safe_id = _validate_notice_id(notice.notice_id)
        if not verify_advisory_notice(notice, signing_key=signing_key):
            raise ValueError(
                f"Advisory notice '{safe_id}' failed digest/signature verification"
            )
        wt_root = Path(notice.worktree_path).resolve()
        inbox_dir = (wt_root / rel).resolve()
        if not inbox_dir.is_relative_to(wt_root):
            raise ValueError(
                f"Resolved inbox directory escapes worktree root: {inbox_rel!r}"
            )
        target = (inbox_dir / f"{safe_id}.json").resolve()
        if not target.is_relative_to(inbox_dir):
            raise ValueError(
                f"Resolved notice path escapes inbox directory: {safe_id!r}"
            )
        _atomic_write_json(target, notice.to_dict())
        written.append(target)
    return tuple(written)


def build_mtpo_decision_pair(
    *,
    action: str,
    consumer_id: str,
    before: str,
    after: str,
    receipt_id: str,
    effective: bool = True,
    claimed_state: str = "EFFECTIVE",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build a matched DecisionContractV1 / DecisionEffectV1 pair for MTPO actions."""
    contract: dict[str, Any] = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": MTPO_PRODUCER_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": f"mtpo_conflict_repair:{action}",
        "default_on": True,
    }
    effect: dict[str, Any] = {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "producer_id": MTPO_PRODUCER_ID,
        "claimed_state": claimed_state if effective else "AVAILABLE",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": before != after,
            "before": before,
            "after": after,
            "receipt_id": receipt_id,
        },
    }
    return contract, effect


def _action_for_drift(drift: ContractDrift) -> tuple[str, str, str] | None:
    kind = drift.kind
    sym = drift.symbol_name
    if kind in {DriftKind.ADDED_REQUIRED_PARAM, DriftKind.DEFAULT_CHANGED}:
        pname = str(drift.details.get("param_name", "param"))
        template = (
            f"def {sym.split('.')[-1]}_compat(*args, {pname}=None, **kwargs):\n"
            f"    return {sym.split('.')[-1]}(*args, {pname}={pname}, **kwargs)"
        )
        return (
            "keyword_shim",
            f"Add backward-compatible keyword shim for '{pname}' on '{sym}'",
            template,
        )
    if kind in {DriftKind.REMOVED_PARAM, DriftKind.RENAMED_PARAM, DriftKind.REORDERED_PARAM}:
        old_name = str(drift.details.get("old_name") or drift.details.get("param_name") or "arg")
        new_name = str(drift.details.get("new_name") or old_name)
        template = (
            f"def {sym.split('.')[-1]}_adapter(*args, {old_name}=None, **kwargs):\n"
            f"    if {old_name} is not None and {new_name!r} not in kwargs:\n"
            f"        kwargs[{new_name!r}] = {old_name}\n"
            f"    return {sym.split('.')[-1]}(*args, **kwargs)"
        )
        return (
            "param_adapter",
            f"Add parameter adapter reconciling {kind.value} on '{sym}'",
            template,
        )
    if kind in {DriftKind.SYMBOL_REMOVED, DriftKind.SYMBOL_RENAMED}:
        new_sym = str(drift.details.get("new_symbol") or sym)
        template = (
            f"# Deprecated compatibility alias\n{sym} = {new_sym}"
            if kind == DriftKind.SYMBOL_RENAMED
            else f"# Restore compatibility shim or re-export for removed symbol '{sym}'"
        )
        return (
            "symbol_alias",
            f"Provide compatibility alias for '{sym}' ({kind.value})",
            template,
        )
    if kind == DriftKind.RETURN_TYPE_DRIFT:
        template = (
            f"# Adapt return value of '{sym}' from {drift.details.get('after_return')!r} "
            f"to preserve {drift.details.get('before_return')!r}"
        )
        return (
            "return_adapter",
            f"Add return-value adapter for '{sym}'",
            template,
        )
    if kind == DriftKind.BASE_CLASS_DRIFT:
        template = (
            f"# Bridge base class drift for '{sym}': "
            f"{drift.details.get('before_bases')} -> {drift.details.get('after_bases')}"
        )
        return (
            "base_class_adapter",
            f"Add base-class compatibility mixin/adapter for '{sym}'",
            template,
        )
    return None


def synthesize_repair_plan(
    drifts: Sequence[ContractDrift],
    cone_matches: Sequence[ConflictConeMatch] = (),
    *,
    module_path: str = "<module>",
    test_paths: Sequence[str] = (),
) -> RepairPlan:
    """Synthesize a minimal typed RepairPlan with verification gates and decision pair."""
    steps: list[RepairStep] = []
    for drift in drifts:
        spec = _action_for_drift(drift)
        if spec is None:
            continue
        action_kind, summary, template = spec
        step_id = f"step_{_short_hash(module_path, drift.drift_id, action_kind, length=12)}"
        steps.append(
            RepairStep(
                step_id=step_id,
                action_kind=action_kind,
                target_symbol=drift.symbol_name,
                target_file=module_path,
                summary=summary,
                code_template=template,
                drift_id=drift.drift_id,
            )
        )

    drifts_by_symbol: dict[str, list[ContractDrift]] = {}
    for drift in drifts:
        drifts_by_symbol.setdefault(drift.symbol_name, []).append(drift)

    for match in cone_matches:
        match_drift_set = set(match.drift_ids)
        for sym in match.intersecting_symbols:
            target_files = (
                match.symbol_files.get(sym)
                or match.intersecting_files
                or (module_path,)
            )
            exact_drift_ids = [
                d.drift_id
                for d in drifts_by_symbol.get(sym, ())
                if not match_drift_set or d.drift_id in match_drift_set
            ]
            drift_refs = exact_drift_ids or [""]
            for tfile in target_files:
                for drift_ref in drift_refs:
                    step_id = f"step_{_short_hash(match.worktree_id, sym, tfile, drift_ref, 'call_site_update', length=12)}"
                    steps.append(
                        RepairStep(
                            step_id=step_id,
                            action_kind="call_site_update",
                            target_symbol=sym,
                            target_file=tfile,
                            summary=f"Update call site for '{sym}' in worktree '{match.worktree_id}' ({tfile})",
                            code_template=f"# Reconcile call sites referencing '{sym}' in {tfile}",
                            drift_id=drift_ref,
                        )
                    )

    gates: list[VerificationGate] = [
        VerificationGate(
            gate_id=f"gate_{_short_hash(module_path, 'ast_syntax', length=10)}",
            kind="ast_syntax",
            description=f"Verify candidate source for '{module_path}' parses cleanly with ast.parse",
            command=(),
            target_path=module_path,
        ),
        VerificationGate(
            gate_id=f"gate_{_short_hash(module_path, 'signature_compat', length=10)}",
            kind="signature_compat",
            description=f"Verify zero breaking signature drift against upstream interface for '{module_path}'",
            command=(),
            target_path=module_path,
        ),
    ]
    if test_paths:
        for tpath in test_paths:
            gates.append(
                VerificationGate(
                    gate_id=f"gate_{_short_hash(module_path, 'pytest_targeted', tpath, length=10)}",
                    kind="pytest_targeted",
                    description=f"Run targeted pytest suite: {tpath}",
                    command=("pytest", "-q", str(tpath)),
                    target_path=str(tpath),
                )
            )
    else:
        gates.append(
            VerificationGate(
                gate_id=f"gate_{_short_hash(module_path, 'pytest_targeted', 'default', length=10)}",
                kind="pytest_targeted",
                description="Run targeted pytest verification",
                command=("pytest", "-q"),
                target_path=None,
            )
        )

    plan_id = f"plan_{_short_hash(module_path, [d.drift_id for d in drifts], [m.worktree_id for m in cone_matches], length=12)}"
    breaking_count = sum(1 for d in drifts if d.severity == DriftSeverity.BREAKING)
    contract, effect = build_mtpo_decision_pair(
        action="synthesize_repair_plan",
        consumer_id="fractalpus.federation_meld.mtpo_consumer",
        before=f"drifts={len(drifts)},breaking={breaking_count}",
        after=f"plan={plan_id},steps={len(steps)},gates={len(gates)}",
        receipt_id=plan_id,
        effective=True,
        claimed_state="EFFECTIVE",
    )

    return RepairPlan(
        plan_id=plan_id,
        module_path=module_path,
        drifts=tuple(drifts),
        affected_worktrees=tuple(cone_matches),
        steps=tuple(steps),
        verification_gates=tuple(gates),
        decision_contract=contract,
        decision_effect=effect,
        schema_version=REPAIR_PLAN_SCHEMA,
    )


def run_repair_verification_gates(
    plan: RepairPlan,
    candidate_source: str,
    *,
    reference_source: str | None = None,
    required_symbols: Sequence[str] | None = None,
    execute_pytest: bool = False,
    cwd: Path | str | None = None,
) -> dict[str, Any]:
    """Execute verification gates attached to a RepairPlan against candidate source."""
    gate_results: list[dict[str, Any]] = []
    breaking_drifts: list[dict[str, Any]] = []
    missing_symbols: list[str] = []
    all_passed = True
    all_gates_executed = True

    ast_ok = False
    ast_error: str | None = None
    try:
        ast.parse(candidate_source, filename=plan.module_path)
        ast_ok = True
    except SyntaxError as exc:
        ast_error = f"{type(exc).__name__}: {exc.msg} (line {exc.lineno})"

    has_breaking_plan_drifts = any(
        d.severity == DriftSeverity.BREAKING for d in plan.drifts
    )

    for gate in plan.verification_gates:
        if gate.kind == "ast_syntax":
            passed = ast_ok
            all_passed = all_passed and passed
            gate_results.append(
                {
                    "gate_id": gate.gate_id,
                    "kind": gate.kind,
                    "passed": passed,
                    "status": "passed" if passed else "failed",
                    "executed": True,
                    "detail": "ok" if passed else (ast_error or "syntax error"),
                }
            )
        elif gate.kind == "signature_compat":
            if not ast_ok:
                all_passed = False
                all_gates_executed = False
                gate_results.append(
                    {
                        "gate_id": gate.gate_id,
                        "kind": gate.kind,
                        "passed": False,
                        "status": "skipped",
                        "executed": False,
                        "detail": "skipped due to ast_syntax failure",
                    }
                )
                continue
            if has_breaking_plan_drifts and reference_source is None and not required_symbols:
                all_passed = False
                all_gates_executed = False
                gate_results.append(
                    {
                        "gate_id": gate.gate_id,
                        "kind": gate.kind,
                        "passed": False,
                        "status": "incomplete",
                        "executed": False,
                        "detail": "Missing reference_source for breaking drift compatibility check",
                    }
                )
                continue
            cand_sigs = extract_module_signatures(candidate_source, module_path=plan.module_path)
            if required_symbols:
                for req in required_symbols:
                    if req not in cand_sigs and req not in missing_symbols:
                        missing_symbols.append(req)
            if reference_source is not None:
                found_drifts = diff_interface_signatures(
                    reference_source, candidate_source, module_path=plan.module_path
                )
                for drift in found_drifts:
                    if drift.severity == DriftSeverity.BREAKING:
                        breaking_drifts.append(drift.to_dict())
            passed = len(breaking_drifts) == 0 and len(missing_symbols) == 0
            all_passed = all_passed and passed
            gate_results.append(
                {
                    "gate_id": gate.gate_id,
                    "kind": gate.kind,
                    "passed": passed,
                    "status": "passed" if passed else "failed",
                    "executed": True,
                    "detail": (
                        "ok"
                        if passed
                        else f"breaking_drifts={len(breaking_drifts)}, missing_symbols={len(missing_symbols)}"
                    ),
                }
            )
        elif gate.kind == "pytest_targeted":
            if not execute_pytest:
                all_gates_executed = False
                gate_results.append(
                    {
                        "gate_id": gate.gate_id,
                        "kind": gate.kind,
                        "passed": None,
                        "status": "skipped",
                        "executed": False,
                        "detail": "skipped (execute_pytest=False)",
                    }
                )
                continue
            cmd = list(gate.command) if gate.command else ["pytest", "-q"]
            if cmd[0] == "pytest":
                cmd = [sys.executable, "-m", *cmd]
            proc = subprocess.run(
                cmd,
                cwd=str(cwd) if cwd is not None else None,
                capture_output=True,
                text=True,
                check=False,
            )
            passed = proc.returncode == 0
            all_passed = all_passed and passed
            gate_results.append(
                {
                    "gate_id": gate.gate_id,
                    "kind": gate.kind,
                    "passed": passed,
                    "status": "passed" if passed else "failed",
                    "executed": True,
                    "returncode": proc.returncode,
                    "detail": (proc.stdout or proc.stderr or "").strip()[:400],
                }
            )

    return {
        "passed": all_passed,
        "complete": all_gates_executed,
        "all_gates_executed": all_gates_executed,
        "gates": gate_results,
        "breaking_drifts": breaking_drifts,
        "missing_symbols": missing_symbols,
    }


def analyze_interface_conflict(
    upstream_source: str,
    downstream_source: str,
    *,
    module_path: str = "<module>",
    worktrees: Sequence[WorktreeCone] = (),
    signing_key: str | None = None,
    test_paths: Sequence[str] = (),
) -> dict[str, Any]:
    """End-to-end MTPO advisory conflict analysis, localization, notice build, and repair plan."""
    drifts = diff_interface_signatures(
        upstream_source, downstream_source, module_path=module_path
    )
    cone_matches = localize_conflict_cone(drifts, worktrees)
    notices = tuple(
        build_advisory_notice(
            match,
            drifts,
            module_path=module_path,
            signing_key=signing_key,
        )
        for match in cone_matches
    )
    plan = synthesize_repair_plan(
        drifts,
        cone_matches,
        module_path=module_path,
        test_paths=test_paths,
    )
    return {
        "drifts": drifts,
        "cone_matches": cone_matches,
        "notices": notices,
        "repair_plan": plan,
        "decision_contract": plan.decision_contract,
        "decision_effect": plan.decision_effect,
    }


__all__ = [
    "ADVISORY_NOTICE_SCHEMA",
    "DECISION_CONTRACT_SCHEMA",
    "DECISION_EFFECT_SCHEMA",
    "MTPO_PRODUCER_ID",
    "REPAIR_PLAN_SCHEMA",
    "AdvisoryInterfaceNotice",
    "ConflictConeMatch",
    "ContractDrift",
    "DriftKind",
    "DriftSeverity",
    "ParamSpec",
    "RepairPlan",
    "RepairStep",
    "SymbolSignature",
    "VerificationGate",
    "WorktreeCone",
    "analyze_interface_conflict",
    "broadcast_advisory_notices",
    "build_advisory_notice",
    "build_mtpo_decision_pair",
    "diff_interface_signatures",
    "extract_module_signatures",
    "localize_conflict_cone",
    "run_repair_verification_gates",
    "synthesize_repair_plan",
    "verify_advisory_notice",
]
