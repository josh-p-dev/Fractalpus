"""Pure validation, serialization, script-generation, and alignment helpers extracted
from ``fractalpus.smartscripts.compiler`` (GY-3 #9224).

Pure Python 3.10+ stdlib implementation (plus ``fractalpus.smartscripts._primitives``
and ``fractalpus.vitals.common``) with zero circular imports into
``fractalpus.smartscripts.compiler``.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import math
import os
import pprint
import re
import tempfile
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import (
    CompilationGateError,
    SkillCondition,
    _strict_equal,
)
from fractalpus.vitals.common import SEMVER_3_0_0

SEMVER_3_1_0: str = "3.1.0"
SEMVER_4_0_0: str = "4.0.0"

_FORBIDDEN_ACTION_RE = re.compile(r"\b(eval|exec)\s*\(")
_FORBIDDEN_AST_CALLS: frozenset[str] = frozenset({"eval", "exec", "compile", "__import__"})
_FORBIDDEN_AST_IMPORTS: frozenset[str] = frozenset({"ctypes", "pickle", "marshal", "pty", "socket"})
_TRIVIAL_NOOP_COMMANDS: frozenset[str] = frozenset({"echo", "true", "pass", ":", "nop"})
_UNHEALTHY_STATES: frozenset[str] = frozenset(
    {"degraded", "quarantined", "retired", "disabled", "inactive", "broken", "failed"}
)
_VERSION_MANIFEST_RE = re.compile(r"^v(\d+)\.manifest\.json$")
_VERSION_PLAYBOOK_RE = re.compile(r"^v(\d+)\.playbook\.json$")
_TAG_SPLIT_RE = re.compile(r"[-_.\s]+")
_LEADING_DIGITS_RE = re.compile(r"^\d+")
_DEFAULT_DEOPT_POLICY: dict[str, Any] = {
    "degrade_after": 1,
    "max_consecutive_failures": 3,
    "rollback_to_previous": True,
}
_DEFAULT_GH_FALLBACK_TIERS: list[str] = [
    "tier1_direct_api",
    "tier2_dom_accessibility",
    "tier3_vision_fallback",
]


# ---------------------------------------------------------------------------
# Atomic I/O, hashing, and primitive validation
# ---------------------------------------------------------------------------


def _atomic_write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _validate_generated_script_ast(source: str) -> None:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise CompilationGateError(f"Generated script failed AST parse: {exc}") from exc
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _FORBIDDEN_AST_IMPORTS:
                    raise CompilationGateError(f"Generated script contains forbidden import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".", 1)[0]
            if mod in _FORBIDDEN_AST_IMPORTS:
                raise CompilationGateError(f"Generated script contains forbidden import from: {node.module}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_AST_CALLS:
                raise CompilationGateError(f"Generated script contains forbidden call: {node.func.id}()")
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"eval", "exec", "system"}:
                raise CompilationGateError(f"Generated script contains forbidden attribute call: .{node.func.attr}()")
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    raise CompilationGateError("Generated script contains forbidden shell=True")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require_finite_float(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number (non-bool), got {value!r}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if positive and fval <= 0.0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    if not allow_negative and fval < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return fval


def _require_non_neg_int(value: Any, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or type(value) is not int:
        raise ValueError(f"{name} must be an exact int (non-bool), got {value!r}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value!r}")
    return value


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty str, got {value!r}")
    return value


def _parse_version_tuple(raw: Any) -> tuple[int, ...]:
    """Parse a dot-separated version string into a tuple of ints for comparison."""
    text = str(raw).strip()
    if not text:
        return (0,)
    parts: list[int] = []
    for segment in text.split("."):
        match = _LEADING_DIGITS_RE.match(segment.strip())
        if match:
            parts.append(int(match.group(0)))
        else:
            break
    return tuple(parts) if parts else (0,)


def default_fractalpus_version_compat(current_version: str | None = None) -> str:
    """Return the default semver compat range covering v3.x through future majors."""
    if current_version is None:
        try:
            from fractalpus import __version__ as _pkg_version

            current_version = _pkg_version
        except ImportError:
            current_version = SEMVER_3_0_0
    parsed = _parse_version_tuple(current_version)
    cur_major = parsed[0] if parsed else 3
    upper_major = max(7, cur_major + 2)
    return f">={SEMVER_3_0_0},<{upper_major}.0.0"


# ---------------------------------------------------------------------------
# Safety validation & standalone script generation
# ---------------------------------------------------------------------------


def validate_step_safety(step: Any) -> tuple[bool, str]:
    """Validate that a SmartScriptStep does not use unsafe execution constructs."""
    if isinstance(step.timeout_s, bool) or not isinstance(step.timeout_s, (int, float)) or not math.isfinite(float(step.timeout_s)) or float(step.timeout_s) <= 0.0:
        return False, f"step {step.step_index}: timeout_s must be finite and > 0"
    if isinstance(step.retry_backoff_s, bool) or not isinstance(step.retry_backoff_s, (int, float)) or not math.isfinite(float(step.retry_backoff_s)) or float(step.retry_backoff_s) < 0.0:
        return False, f"step {step.step_index}: retry_backoff_s must be finite and >= 0"
    if isinstance(step.avg_latency_ms, bool) or not isinstance(step.avg_latency_ms, (int, float)) or not math.isfinite(float(step.avg_latency_ms)) or float(step.avg_latency_ms) < 0.0:
        return False, f"step {step.step_index}: avg_latency_ms must be finite and >= 0"
    if isinstance(step.step_index, bool) or type(step.step_index) is not int or step.step_index < 0:
        return False, f"step {step.step_index}: step_index must be a non-negative int"
    if isinstance(step.retry_max, bool) or type(step.retry_max) is not int or step.retry_max < 0:
        return False, f"step {step.step_index}: retry_max must be a non-negative int"
    if isinstance(step.avg_tokens_used, bool) or type(step.avg_tokens_used) is not int or step.avg_tokens_used < 0:
        return False, f"step {step.step_index}: avg_tokens_used must be a non-negative int"
    if not isinstance(step.step_kind, str) or not step.step_kind.strip():
        return False, f"step {step.step_index}: step_kind must be a non-empty str"
    if not isinstance(step.modality, str) or not step.modality.strip():
        return False, f"step {step.step_index}: modality must be a non-empty str"
    if not isinstance(step.action, str) or not step.action.strip():
        return False, f"step {step.step_index}: action must be a non-empty str"
    if step.params is None:
        params: dict[str, Any] = {}
    elif isinstance(step.params, dict):
        params = step.params
    else:
        return False, f"step {step.step_index}: params must be a dict, got {type(step.params).__name__}"
    if bool(params.get("shell")):
        return False, f"step {step.step_index}: shell=True is forbidden"
    if _FORBIDDEN_ACTION_RE.search(step.action):
        return False, f"step {step.step_index}: eval/exec in action is forbidden"
    for key in ("command", "code", "expr", "script"):
        val = params.get(key)
        if isinstance(val, str) and _FORBIDDEN_ACTION_RE.search(val):
            return False, f"step {step.step_index}: eval/exec in params[{key!r}] is forbidden"
    if step.step_kind == "shell":
        argv = params.get("argv")
        if not isinstance(argv, list) or len(argv) == 0:
            return False, f"step {step.step_index}: shell step requires non-empty argv list"
        for i, elem in enumerate(argv):
            if not isinstance(elem, str):
                return (
                    False,
                    f"step {step.step_index}: argv[{i}] must be str, got {type(elem).__name__}",
                )
    return True, "ok"


def generate_script_source(
    manifest: Any,
    *,
    store_dir: Path | str | None = None,
) -> str:
    """Emit a readable, standalone, auditable Python module for the manifest."""
    seen_indices: set[int] = set()
    for step in manifest.steps:
        if step.step_index in seen_indices:
            raise CompilationGateError(f"Duplicate step_index detected: {step.step_index}")
        seen_indices.add(step.step_index)
        ok, reason = validate_step_safety(step)
        if not ok:
            raise CompilationGateError(f"Unsafe step detected: {reason}")

    manifest_meta = {
        "skill_id": manifest.skill_id,
        "workflow_name": manifest.workflow_name,
        "version": int(manifest.version),
        "parent_version": manifest.parent_version,
        "schema_version": manifest.schema_version,
        "manifest_schema_version": manifest.manifest_schema_version,
        "compiler_abi": manifest.compiler_abi,
        "provenance": manifest.provenance,
        "verified_run_count": int(manifest.verified_run_count),
        "source_trajectory_ids": list(manifest.source_trajectory_ids),
        "compiled_at_utc": manifest.compiled_at_utc,
        "heal_reason": manifest.heal_reason,
    }
    input_schema = [s.to_dict() for s in manifest.input_schema]
    preconditions = [c.to_dict() for c in manifest.preconditions]
    steps = [s.to_dict() for s in manifest.steps]
    postconditions = [c.to_dict() for c in manifest.postconditions]

    gh_tiers: list[str] = []
    for step in manifest.steps:
        for tier in step.gh_fallback_tiers:
            if tier not in gh_tiers:
                gh_tiers.append(tier)
    if not gh_tiers:
        gh_tiers = list(_DEFAULT_GH_FALLBACK_TIERS)

    default_store_dir = str(store_dir) if store_dir is not None else None
    lines = [
        f'"""Auto-generated SmartScript for workflow {manifest.workflow_name!r} (v{manifest.version}).',
        "",
        "Generated by fractalpus.smartscripts.compiler.",
        "Pure Python 3.10+ stdlib; explicit argv lists; zero dynamic code evaluation.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "",
        f"SKILL_ID: str = {manifest.skill_id!r}",
        f"VERSION: int = {int(manifest.version)}",
        f"DEFAULT_STORE_DIR: str | None = {default_store_dir!r}",
        f"MANIFEST_META: dict[str, Any] = {pprint.pformat(manifest_meta, sort_dicts=True)}",
        f"INPUT_SCHEMA: list[dict[str, Any]] = {pprint.pformat(input_schema, sort_dicts=True)}",
        f"PRECONDITIONS: list[dict[str, Any]] = {pprint.pformat(preconditions, sort_dicts=True)}",
        f"STEPS: list[dict[str, Any]] = {pprint.pformat(steps, sort_dicts=True)}",
        f"POSTCONDITIONS: list[dict[str, Any]] = {pprint.pformat(postconditions, sort_dicts=True)}",
        f"GH_FALLBACK_TIERS: list[str] = {pprint.pformat(gh_tiers)}",
        "",
        "",
        "def run(",
        "    inputs: dict[str, Any],",
        "    *,",
        "    runtime: Any = None,",
        "    store_dir: str | None = None,",
        ") -> dict[str, Any]:",
        '    """Execute this SmartScript using the provided SmartScriptRuntime or store-aware default."""',
        "    resolved_store_dir = store_dir if store_dir is not None else DEFAULT_STORE_DIR",
        "    if runtime is None:",
        "        from fractalpus.smartscripts.runtime import SmartScriptRuntime",
        "",
        "        if resolved_store_dir is not None:",
        "            runtime = SmartScriptRuntime(store_dir=resolved_store_dir)",
        "        else:",
        "            runtime = SmartScriptRuntime()",
        "    receipt = runtime.run(SKILL_ID, inputs, version=VERSION)",
        "    return receipt.to_dict()",
        "",
    ]
    source = "\n".join(lines)
    _validate_generated_script_ast(source)
    return source


# ---------------------------------------------------------------------------
# Persistence & playbook validation helpers
# ---------------------------------------------------------------------------


def _update_active_json(
    skill_dir: Path,
    skill_id: str,
    new_version: int,
    *,
    reason: str = "compiled",
    parent_version: int | None = None,
) -> Path:
    active_path = skill_dir / "active.json"
    if active_path.is_file():
        data = json.loads(active_path.read_text(encoding="utf-8"))
        versions: list[int] = sorted(set(int(v) for v in data.get("versions") or []) | {int(new_version)})
        history: list[dict[str, Any]] = list(data.get("history") or [])
    else:
        versions = [int(new_version)]
        history = []

    history.append(
        {
            "version": int(new_version),
            "parent_version": int(parent_version) if parent_version is not None else None,
            "reason": str(reason),
            "timestamp_utc": _utc_now_iso(),
        }
    )
    payload = {
        "skill_id": str(skill_id),
        "active_version": int(new_version),
        "versions": versions,
        "history": history,
    }
    _atomic_write_text(
        active_path, json.dumps(payload, indent=2, sort_keys=True) + "\n"
    )
    return active_path


def _safe_read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _coerce_cerebellum_trajectory(item: Any) -> Any:
    if callable(getattr(item, "to_action_trajectory", None)):
        return item.to_action_trajectory()
    if isinstance(item, Mapping):
        from fractalpus.smartscripts.trajectory_cerebellum import ActionTrajectory

        return ActionTrajectory.from_dict(item)
    return item


def _validate_playbook_dir(out_dir: Path | str, playbook_id: Any) -> tuple[Path, str]:
    if not isinstance(playbook_id, str):
        raise ValueError(
            f"playbook_id must be a non-empty str, got {type(playbook_id).__name__}"
        )
    if not playbook_id or not playbook_id.strip():
        raise ValueError("playbook_id must not be blank or whitespace-only")
    if playbook_id != playbook_id.strip():
        raise ValueError("playbook_id must not have leading or trailing whitespace")
    if (
        playbook_id in {".", ".."}
        or "/" in playbook_id
        or "\\" in playbook_id
        or "\x00" in playbook_id
    ):
        raise ValueError(f"playbook_id contains disallowed path characters: {playbook_id!r}")
    root = Path(out_dir).resolve()
    candidate = (root / playbook_id).resolve()
    if candidate == root or not candidate.is_relative_to(root):
        raise ValueError(
            f"playbook_id escapes output directory boundary: {playbook_id!r}"
        )
    return candidate, playbook_id


def _update_active_playbook_json(
    playbook_dir: Path,
    playbook: Any,
    version_filename: str,
    *,
    reason: str = "sealed",
) -> Path:
    active_path = playbook_dir / "active_playbook.json"
    existing = _safe_read_json_dict(active_path) or {}
    active_version = int(playbook.version)

    version_set: set[int] = {active_version}
    raw_versions = existing.get("versions")
    if isinstance(raw_versions, list):
        for v in raw_versions:
            if type(v) is int:
                version_set.add(v)
    raw_active = existing.get("active_version")
    if type(raw_active) is int:
        version_set.add(raw_active)
    versions = sorted(version_set)

    raw_history = existing.get("history")
    history: list[dict[str, Any]] = (
        [dict(entry) for entry in raw_history if isinstance(entry, dict)]
        if isinstance(raw_history, list)
        else []
    )
    raw_parent = getattr(playbook, "parent_version", None)
    parent_version: int | None = raw_parent if type(raw_parent) is int else None
    active_sha256 = str(getattr(playbook, "playbook_sha256", ""))

    history.append(
        {
            "version": active_version,
            "parent_version": parent_version,
            "playbook_sha256": active_sha256,
            "filename": str(version_filename),
            "reason": str(reason),
            "timestamp_utc": _utc_now_iso(),
        }
    )
    payload = {
        "playbook_id": str(getattr(playbook, "playbook_id", playbook_dir.name)),
        "workflow_name": str(getattr(playbook, "workflow_name", "")),
        "active_version": active_version,
        "active_sha256": active_sha256,
        "active_filename": str(version_filename),
        "versions": versions,
        "history": history,
    }
    return _atomic_write_text(
        active_path, json.dumps(payload, indent=2, sort_keys=True) + "\n"
    )


# ---------------------------------------------------------------------------
# Spec fingerprint & alignment/parameterization helpers
# ---------------------------------------------------------------------------


def _spec_fingerprint(manifest: Any) -> str:
    """Return a stable SHA-256 fingerprint of a manifest's executable spec."""
    payload = {
        "skill_id": str(manifest.skill_id),
        "workflow_name": str(manifest.workflow_name),
        "input_schema": [s.to_dict() for s in manifest.input_schema],
        "input_patterns": dict(sorted(manifest.input_patterns.items())),
        "preconditions": [c.to_dict() for c in manifest.preconditions],
        "steps": [s.to_dict() for s in manifest.steps],
        "postconditions": [c.to_dict() for c in manifest.postconditions],
    }
    return _sha256_hex(_canonical_json(payload))


def _is_noop_drift_heal(heal_reason: str, old_steps: list[Any], new_steps: list[Any]) -> bool:
    """Return True if a heal/recompile would produce identical steps."""
    old_canon = _canonical_json([s.to_dict() for s in old_steps])
    new_canon = _canonical_json([s.to_dict() for s in new_steps])
    return old_canon == new_canon


def _step_sig(step: Any) -> tuple[str, str]:
    return (str(step.modality), str(step.action))


def _lcs_indices(seq_a: list[tuple[str, str]], seq_b: list[tuple[str, str]]) -> list[tuple[int, int]]:
    """Return LCS matching index pairs (i_in_a, j_in_b)."""
    m, n = len(seq_a), len(seq_b)
    dp = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(m - 1, -1, -1):
        for j in range(n - 1, -1, -1):
            if seq_a[i] == seq_b[j]:
                dp[i][j] = dp[i + 1][j + 1] + 1
            else:
                dp[i][j] = max(dp[i + 1][j], dp[i][j + 1])
    pairs: list[tuple[int, int]] = []
    i = j = 0
    while i < m and j < n:
        if seq_a[i] == seq_b[j]:
            pairs.append((i, j))
            i += 1
            j += 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1
    return pairs


def _infer_string_pattern(values: list[str]) -> str | None:
    if len(values) < 2 or not all(isinstance(v, str) and v for v in values):
        return None
    prefix = os.path.commonprefix(values)
    if len(prefix) >= 2:
        return f"^{re.escape(prefix)}.*$"
    return None


def _infer_when_condition(
    trajectories: Sequence[Any],
    present_flags: list[bool],
) -> SkillCondition | None:
    """Infer a simple equality guard ``inputs.<key> == True/False/val`` if perfectly correlated."""
    if all(present_flags) or not any(present_flags):
        return None
    common_keys = set(trajectories[0].inputs.keys())
    for traj in trajectories[1:]:
        common_keys &= set(traj.inputs.keys())
    for key in sorted(common_keys):
        true_vals = [trajectories[i].inputs[key] for i, p in enumerate(present_flags) if p]
        false_vals = [trajectories[i].inputs[key] for i, p in enumerate(present_flags) if not p]
        if not true_vals or not false_vals:
            continue
        target = true_vals[0]
        if all(_strict_equal(v, target) for v in true_vals[1:]) and not any(
            _strict_equal(v, target) for v in false_vals
        ):
            return SkillCondition(
                name=f"when_{key}_{target}",
                field_path=f"inputs.{key}",
                operator="equals",
                expected=copy.deepcopy(target),
            )
    return None


def _collect_prior_output_candidates(
    trajectories: Sequence[Any],
    step_idx_in_traj: list[int],
) -> list[tuple[str, list[Any]]]:
    """Return list of ``(placeholder_expr, [val_per_traj])`` for prior step outputs."""
    candidates: list[tuple[str, list[Any]]] = []
    min_len = min(step_idx_in_traj)
    for prev_idx in range(min_len):
        per_traj_outputs: list[dict[str, Any]] = []
        for _t_i, traj in enumerate(trajectories):
            prev_step = traj.steps[prev_idx]
            outs = getattr(prev_step, "outputs", None)
            if not isinstance(outs, dict):
                per_traj_outputs.append({})
            else:
                per_traj_outputs.append(outs)
        common_fields = set(per_traj_outputs[0].keys())
        for d in per_traj_outputs[1:]:
            common_fields &= set(d.keys())
        for field_name in sorted(common_fields):
            vals = [d[field_name] for d in per_traj_outputs]
            if all(v is not None and v != "" for v in vals):
                candidates.append((f"{{{{steps.{prev_idx}.outputs.{field_name}}}}}", vals))
    return candidates


def _parameterize_value_v2(
    values: list[Any],
    trajectories: Sequence[Any],
    prior_outputs: list[tuple[str, list[Any]]],
) -> Any:
    """Parameterize values using constants, top-level ``{{input}}``, or ``{{steps.i.outputs.f}}``."""
    first = values[0]
    if all(_strict_equal(v, first) for v in values[1:]):
        return copy.deepcopy(first)

    # Check step-to-step exact output binding first.
    for expr, out_vals in prior_outputs:
        if all(_strict_equal(v, o) for v, o in zip(values, out_vals)):
            return expr

    # Check exact top-level input key match.
    common_keys = set(trajectories[0].inputs.keys())
    for traj in trajectories[1:]:
        common_keys &= set(traj.inputs.keys())
    for key in sorted(common_keys):
        if all(_strict_equal(val, traj.inputs[key]) for val, traj in zip(values, trajectories)):
            return f"{{{{{key}}}}}"

    # Recurse into dicts.
    if all(isinstance(v, dict) for v in values):
        first_keys = set(first.keys())
        if all(set(v.keys()) == first_keys for v in values[1:]):
            return {
                k: _parameterize_value_v2([v[k] for v in values], trajectories, prior_outputs)
                for k in sorted(first_keys)
            }

    # Recurse into lists.
    if all(isinstance(v, list) for v in values):
        first_len = len(first)
        if all(len(v) == first_len for v in values[1:]):
            return [
                _parameterize_value_v2([v[i] for v in values], trajectories, prior_outputs)
                for i in range(first_len)
            ]

    # String interpolation (inputs and prior outputs).
    if all(isinstance(v, str) for v in values):
        for expr, out_vals in prior_outputs:
            if all(isinstance(o, str) and o and o in v for v, o in zip(values, out_vals)):
                templated = [v.replace(o, expr) for v, o in zip(values, out_vals)]
                if all(t == templated[0] for t in templated[1:]):
                    return templated[0]
        for key in sorted(common_keys):
            raw_vals = [traj.inputs[key] for traj in trajectories]
            if any(isinstance(r, (bool, dict, list)) or r is None or not str(r) for r in raw_vals):
                continue
            templated = [
                v.replace(str(r), f"{{{{{key}}}}}") for v, r in zip(values, raw_vals)
            ]
            if all(t == templated[0] for t in templated[1:]):
                return templated[0]

    # Fallback: reject unresolved parameter variation instead of freezing run 1.
    raise CompilationGateError(
        f"Unresolved parameter variation across trajectories: {values!r}"
    )


__all__ = [
    "SEMVER_3_1_0",
    "SEMVER_4_0_0",
    "_DEFAULT_DEOPT_POLICY",
    "_DEFAULT_GH_FALLBACK_TIERS",
    "_FORBIDDEN_ACTION_RE",
    "_FORBIDDEN_AST_CALLS",
    "_FORBIDDEN_AST_IMPORTS",
    "_LEADING_DIGITS_RE",
    "_TAG_SPLIT_RE",
    "_TRIVIAL_NOOP_COMMANDS",
    "_UNHEALTHY_STATES",
    "_VERSION_MANIFEST_RE",
    "_VERSION_PLAYBOOK_RE",
    "_atomic_write_text",
    "_coerce_cerebellum_trajectory",
    "_collect_prior_output_candidates",
    "_canonical_json",
    "_infer_string_pattern",
    "_infer_when_condition",
    "_is_noop_drift_heal",
    "_lcs_indices",
    "_parameterize_value_v2",
    "_parse_version_tuple",
    "_require_finite_float",
    "_require_non_empty_str",
    "_require_non_neg_int",
    "_safe_read_json_dict",
    "_sha256_bytes",
    "_sha256_hex",
    "_spec_fingerprint",
    "_step_sig",
    "_update_active_json",
    "_update_active_playbook_json",
    "_utc_now_iso",
    "_validate_generated_script_ast",
    "_validate_playbook_dir",
    "default_fractalpus_version_compat",
    "generate_script_source",
    "validate_step_safety",
]
