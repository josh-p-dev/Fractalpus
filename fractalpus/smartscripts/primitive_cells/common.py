"""Shared constants, exceptions, and helper utilities for primitive_cells."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .skill_models import (
    CompiledSkillManifest,
    SkillCondition,
    VerificationReceipt,
    WorkflowTrajectory,
)

VALID_PARAM_TYPES: frozenset[str] = frozenset({"str", "int", "float", "bool", "list", "dict"})
VALID_OPERATORS: frozenset[str] = frozenset(
    {"exists", "non_empty", "equals", "in", "gt", "gte", "lt", "lte", "type_is"}
)
_FULL_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_.-]*)\}\}")
_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_.-]*)\}\}")
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_STEP_KIND_ALIASES: dict[str, str] = {
    "callable": "python_callable",
    "python_callable": "python_callable",
    "shell": "shell",
    "gh_action": "gh_action",
    "assertion": "assertion",
}


class CompilationGateError(ValueError):
    """Raised when a workflow fails deterministic compilation gating."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _slugify(name: str) -> str:
    slug = _SLUG_NON_ALNUM_RE.sub("-", name.strip().lower()).strip("-")
    return slug or "skill"


def _strict_equal(left: Any, right: Any) -> bool:
    """Compare values for equality without ever equating ``bool`` and ``int``/``float``."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        if set(left.keys()) != set(right.keys()):
            return False
        return all(_strict_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return False
        return all(_strict_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, tuple) and isinstance(right, tuple):
        if len(left) != len(right):
            return False
        return all(_strict_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    return bool(left == right)


def _infer_type_name(value: Any) -> str | None:
    """Infer schema param type name, checking ``bool`` before ``int``."""
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "dict"
    return None


def _matches_param_type(value: Any, param_type: str) -> bool:
    if param_type == "bool":
        return isinstance(value, bool)
    if param_type == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if param_type == "float":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if param_type == "str":
        return isinstance(value, str)
    if param_type == "list":
        return isinstance(value, list)
    if param_type == "dict":
        return isinstance(value, dict)
    return False


def _is_strict_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _resolve_dot_path(context: dict[str, Any], field_path: str) -> tuple[bool, Any]:
    """Resolve a dot-path rooted at ``inputs``, ``outputs``, ``inputs.<k>``, or ``outputs.<k>``."""
    if not isinstance(field_path, str) or not field_path.strip():
        return False, None
    parts = field_path.split(".")
    if parts[0] not in {"inputs", "outputs"}:
        return False, None
    current: Any = context
    for part in parts:
        if isinstance(current, dict):
            if part not in current:
                return False, None
            current = current[part]
        elif isinstance(current, list):
            if not part.isdigit():
                return False, None
            idx = int(part)
            if idx < 0 or idx >= len(current):
                return False, None
            current = current[idx]
        else:
            return False, None
    return True, current


def _evaluate_condition(cond: SkillCondition, context: dict[str, Any]) -> tuple[bool, str]:
    """Evaluate a single ``SkillCondition`` against ``{"inputs": ..., "outputs": ...}``."""
    op = "equals" if cond.operator == "eq" else cond.operator
    if op not in VALID_OPERATORS:
        return False, f"unsupported operator {op!r}"
    found, value = _resolve_dot_path(context, cond.field_path)
    if op == "exists":
        return (True, "") if found else (False, f"field {cond.field_path!r} does not exist")
    if op == "non_empty":
        if not found:
            return False, f"field {cond.field_path!r} does not exist"
        if value is None:
            return False, f"field {cond.field_path!r} is None"
        if isinstance(value, (str, bytes, list, dict, tuple, set)):
            if len(value) == 0:
                return False, f"field {cond.field_path!r} is empty"
        return True, ""
    if not found:
        return False, f"field {cond.field_path!r} does not exist"
    if op == "equals":
        if _strict_equal(value, cond.expected):
            return True, ""
        return False, f"{cond.field_path!r}={value!r} != {cond.expected!r}"
    if op == "in":
        expected = cond.expected
        if isinstance(expected, (list, tuple, set)):
            if any(_strict_equal(value, item) for item in expected):
                return True, ""
            return False, f"{cond.field_path!r}={value!r} not in {expected!r}"
        if isinstance(expected, str) and isinstance(value, str):
            if value in expected:
                return True, ""
            return False, f"{cond.field_path!r}={value!r} not in {expected!r}"
        if isinstance(expected, dict):
            if any(_strict_equal(value, k) for k in expected.keys()):
                return True, ""
            return False, f"{cond.field_path!r}={value!r} not in dict keys"
        return False, f"operator 'in' expected container, got {type(expected).__name__}"
    if op in {"gt", "gte", "lt", "lte"}:
        if not (_is_strict_number(value) and _is_strict_number(cond.expected)):
            return (
                False,
                f"operator {op!r} requires numeric operands (non-bool), "
                f"got {type(value).__name__} and {type(cond.expected).__name__}",
            )
        if op == "gt":
            ok = value > cond.expected
        elif op == "gte":
            ok = value >= cond.expected
        elif op == "lt":
            ok = value < cond.expected
        else:
            ok = value <= cond.expected
        return (True, "") if ok else (False, f"{cond.field_path!r}={value!r} failed {op} {cond.expected!r}")
    if op == "type_is":
        expected_type = str(cond.expected)
        if expected_type == "none":
            ok = value is None
        else:
            ok = _matches_param_type(value, expected_type)
        if ok:
            return True, ""
        return (
            False,
            f"{cond.field_path!r} expected type {expected_type!r}, got {type(value).__name__}",
        )
    return False, f"unsupported operator {op!r}"


def _parameterize_string(values: list[str], trajectories: Sequence[WorkflowTrajectory]) -> str | None:
    """Attempt to turn varying string values into a consistent ``{{k}}`` template."""
    if not values:
        return None
    common_keys = set(trajectories[0].inputs.keys())
    for traj in trajectories[1:]:
        common_keys &= set(traj.inputs.keys())

    candidates: list[str] = []
    for key in sorted(common_keys):
        valid = True
        for traj in trajectories:
            raw = traj.inputs[key]
            if isinstance(raw, (bool, dict, list)) or raw is None:
                valid = False
                break
            if not str(raw):
                valid = False
                break
        if valid:
            candidates.append(key)

    for key in candidates:
        token = f"{{{{{key}}}}}"
        templated: list[str] = []
        matched_any = False
        for val, traj in zip(values, trajectories):
            needle = str(traj.inputs[key])
            if needle in val:
                matched_any = True
                templated.append(val.replace(needle, token))
            else:
                templated.append(val)
        if matched_any and all(t == templated[0] for t in templated[1:]):
            if templated[0] == token and any(
                not isinstance(traj.inputs[key], str) for traj in trajectories
            ):
                continue
            return templated[0]

    if len(candidates) > 1:
        ordered = sorted(
            candidates,
            key=lambda k: len(str(trajectories[0].inputs[k])),
            reverse=True,
        )
        templated = list(values)
        substituted_any = False
        for key in ordered:
            token = f"{{{{{key}}}}}"
            present_all = all(
                str(traj.inputs[key]) in cur
                for cur, traj in zip(templated, trajectories)
            )
            if present_all:
                templated = [
                    cur.replace(str(traj.inputs[key]), token)
                    for cur, traj in zip(templated, trajectories)
                ]
                substituted_any = True
        if substituted_any and all(t == templated[0] for t in templated[1:]):
            bare_non_str = any(
                templated[0] == f"{{{{{key}}}}}"
                and any(not isinstance(traj.inputs[key], str) for traj in trajectories)
                for key in ordered
            )
            if not bare_non_str:
                return templated[0]

    return None


def _parameterize_value(values: list[Any], trajectories: Sequence[WorkflowTrajectory]) -> Any:
    """Parameterize a parameter value aligned across all verified trajectories."""
    first = values[0]
    if all(_strict_equal(v, first) for v in values[1:]):
        return copy.deepcopy(first)

    common_keys = set(trajectories[0].inputs.keys())
    for traj in trajectories[1:]:
        common_keys &= set(traj.inputs.keys())
    for key in sorted(common_keys):
        if all(_strict_equal(val, traj.inputs[key]) for val, traj in zip(values, trajectories)):
            return f"{{{{{key}}}}}"

    if all(isinstance(v, dict) for v in values):
        first_keys = set(first.keys())
        if all(set(v.keys()) == first_keys for v in values[1:]):
            return {
                k: _parameterize_value([v[k] for v in values], trajectories)
                for k in sorted(first_keys)
            }

    if all(isinstance(v, list) for v in values):
        first_len = len(first)
        if all(len(v) == first_len for v in values[1:]):
            return [
                _parameterize_value([v[i] for v in values], trajectories)
                for i in range(first_len)
            ]

    if all(isinstance(v, str) for v in values):
        template = _parameterize_string(values, trajectories)
        if template is not None:
            return template

    raise CompilationGateError(
        f"Cannot parameterize incompatible varying values across trajectories: {values!r}"
    )


def _render_value(value: Any, inputs: dict[str, Any]) -> Any:
    """Render ``{{key}}`` templates in nested dicts/lists/strings using typed inputs."""
    if isinstance(value, str):
        full_match = _FULL_PLACEHOLDER_RE.fullmatch(value)
        if full_match is not None:
            key = full_match.group(1)
            if key not in inputs:
                raise KeyError(f"missing template input key {key!r}")
            return copy.deepcopy(inputs[key])

        def _replace(match: re.Match[str]) -> str:
            key = match.group(1)
            if key not in inputs:
                raise KeyError(f"missing template input key {key!r}")
            return str(inputs[key])

        return _FULL_PLACEHOLDER_RE.sub(_replace, value)

    if isinstance(value, dict):
        return {k: _render_value(v, inputs) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_value(item, inputs) for item in value]
    return copy.deepcopy(value)


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")


def _rejection_reason(receipt: VerificationReceipt) -> str:
    reasons: list[str] = []
    if not (type(receipt.verified) is bool and receipt.verified is True):
        reasons.append(f"verified={receipt.verified!r}")
    if not (type(receipt.abstained) is bool and receipt.abstained is False):
        reasons.append(f"abstained={receipt.abstained!r}")
    if not (type(receipt.exit_code) is int and receipt.exit_code == 0):
        reasons.append(f"exit_code={receipt.exit_code!r}")
    if not (type(receipt.assertions_total) is int and receipt.assertions_total > 0):
        reasons.append(f"assertions_total={receipt.assertions_total!r}")
    if not (
        type(receipt.assertions_passed) is int
        and type(receipt.assertions_total) is int
        and receipt.assertions_passed == receipt.assertions_total
    ):
        reasons.append(
            f"assertions_passed={receipt.assertions_passed!r}/{receipt.assertions_total!r}"
        )
    return ", ".join(reasons) or "unverified"


def extract_parameter_names(manifest: CompiledSkillManifest) -> list[str]:
    """Return sorted unique ``{{param}}`` placeholder names found in compiled steps."""
    found: set[str] = set()

    def _walk(obj: Any) -> None:
        if isinstance(obj, str):
            for match in _FULL_PLACEHOLDER_RE.finditer(obj):
                found.add(match.group(1))
        elif isinstance(obj, dict):
            for value in obj.values():
                _walk(value)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    for step in manifest.steps:
        _walk(step.params)
    return sorted(found)
