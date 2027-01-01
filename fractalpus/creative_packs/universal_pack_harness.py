"""Universal declarative SmartScript v2 creative pack harness.

Pure Python 3.10+ stdlib paired with Fractalpus SSOT primitives for canonical
SHA-256 sealing, pack discovery, Canon Law 1 verification, zero-app-overfit
scanning, repo-relative path hygiene, DAG validation, and dry-run execution.
"""

from __future__ import annotations

import hmac
import importlib.util
import json
import re
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.octopus_ledger.emitter import record_organ_activation
from fractalpus.smartscripts.pack_loader import (
    PACK_MANIFEST_SUFFIX,
    discover_declarative_packs,
)
from fractalpus.topology_ledger import canonical_json_sha256

UNIVERSAL_PACK_ENTRYPOINT = (
    "fractalpus.creative_packs.universal_pack_harness:run_universal_pack"
)
REQUIRED_SCHEMA_VERSION = "smartscript.v2"
CANON_LAW_1_MODE = "hybrid_read_hardware_write"
ORGAN_ID = "fractalpus.creative_packs.universal_pack_harness"

_HEX_64_RE = re.compile(r"^[0-9a-f]{64}$")
_WIN_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
_POSIX_HOME_PATH_RE = re.compile(r"(?:^|\s)/(?:Users|home)/")
_UNC_PATH_RE = re.compile(r"^\\\\[^\\]+\\")
_URL_SCHEME_RE = re.compile(r"https?://\S+", re.IGNORECASE)

_HOLLOWING_MARKERS: tuple[str, ...] = (
    "background_script",
    "headless_bypass",
    "cli_render_bypass",
    "cdp_js_injection",
    "raw_http_download_bypass",
    "wm_settext",
    "private_rpc_bypass",
    "private_osc_bypass",
    "runtime_evaluate_inject",
)

_ACTIVE_STAGE_MODE_FIELDS: tuple[str, ...] = (
    "kind",
    "mode",
    "execution_mode",
    "entrypoint",
    "shortcut",
    "driver",
)

_ACTIVE_CANON_MODE_FIELDS: tuple[str, ...] = ("mode", "execution_mode")

_CACHED_FORBIDDEN_APP_RE: re.Pattern[str] | None = None


def _violation(rule: str, detail: str, field: str) -> dict[str, str]:
    return {"rule": rule, "detail": detail, "field": field}


def _load_forbidden_app_regex() -> re.Pattern[str]:
    """Dynamically load forbidden app patterns from the repo anti-overfit gate."""
    global _CACHED_FORBIDDEN_APP_RE
    if _CACHED_FORBIDDEN_APP_RE is not None:
        return _CACHED_FORBIDDEN_APP_RE

    gate_path = (
        Path(__file__).resolve().parents[2] / "scripts" / "anti_app_overfit_gate.py"
    )
    if not gate_path.is_file():
        raise FileNotFoundError(
            f"Anti-overfit gate module not found at {gate_path}"
        )

    spec = importlib.util.spec_from_file_location(
        "_fractalpus_anti_app_overfit_gate_dynamic",
        gate_path,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not create module spec for {gate_path}")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    names = getattr(module, "FORBIDDEN_APP_NAMES", None)
    if not isinstance(names, (list, tuple)) or not names:
        raise ValueError(
            "FORBIDDEN_APP_NAMES missing or empty in anti_app_overfit_gate.py"
        )

    escaped = "|".join(re.escape(str(item)) for item in names if str(item))
    pattern = re.compile(rf"(?<![a-z0-9])({escaped})(?![a-z0-9])", re.IGNORECASE)
    _CACHED_FORBIDDEN_APP_RE = pattern
    return pattern


def _iter_strings_recursive(
    node: Any,
    prefix: str = "$",
    *,
    include_keys: bool = True,
) -> list[tuple[str, str]]:
    """Collect (field_path, text) pairs from nested JSON-like containers."""
    collected: list[tuple[str, str]] = []
    if isinstance(node, str):
        collected.append((prefix, node))
    elif isinstance(node, Mapping):
        for key, value in node.items():
            key_str = str(key)
            child_path = f"{prefix}.{key_str}"
            if include_keys and isinstance(key, str):
                collected.append((f"{child_path}<key>", key_str))
            collected.extend(
                _iter_strings_recursive(value, child_path, include_keys=include_keys)
            )
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            collected.extend(
                _iter_strings_recursive(
                    item, f"{prefix}[{idx}]", include_keys=include_keys
                )
            )
    return collected


def _check_hollowing_text(text: str) -> str | None:
    lowered = text.lower()
    for marker in _HOLLOWING_MARKERS:
        if marker in lowered:
            return marker
    return None


def _has_machine_local_path(value: str) -> str | None:
    cleaned = _URL_SCHEME_RE.sub("", value)
    if _WIN_DRIVE_PATH_RE.search(cleaned):
        return "windows_drive_path"
    if _POSIX_HOME_PATH_RE.search(cleaned):
        return "posix_home_path"
    if _UNC_PATH_RE.search(cleaned):
        return "unc_path"
    return None


def _resolve_stage_dag(
    stages: list[Any],
) -> tuple[list[str], list[dict[str, str]]]:
    """Validate stage definitions and return topological order via Kahn's algorithm."""
    violations: list[dict[str, str]] = []
    stage_ids: list[str] = []
    seen_ids: set[str] = set()
    deps_by_id: dict[str, list[str]] = {}

    for idx, raw_stage in enumerate(stages):
        field = f"stages[{idx}]"
        if not isinstance(raw_stage, Mapping):
            violations.append(
                _violation("invalid_stage", "Stage entry must be an object", field)
            )
            continue
        stage_id = raw_stage.get("id")
        if not isinstance(stage_id, str) or not stage_id.strip():
            violations.append(
                _violation(
                    "invalid_stage_id",
                    "Stage id must be a non-empty string",
                    f"{field}.id",
                )
            )
            continue
        stage_id = stage_id.strip()
        if stage_id in seen_ids:
            violations.append(
                _violation(
                    "duplicate_stage_id",
                    f"Duplicate stage id '{stage_id}'",
                    f"{field}.id",
                )
            )
            continue
        seen_ids.add(stage_id)
        stage_ids.append(stage_id)

        raw_deps = raw_stage.get("depends_on", [])
        if not isinstance(raw_deps, list) or not all(
            isinstance(dep, str) and dep.strip() for dep in raw_deps
        ):
            violations.append(
                _violation(
                    "invalid_depends_on",
                    f"Stage '{stage_id}' depends_on must be a list of non-empty strings",
                    f"{field}.depends_on",
                )
            )
            deps_by_id[stage_id] = []
            continue
        deps_by_id[stage_id] = [dep.strip() for dep in raw_deps]

    dependents: dict[str, list[str]] = {sid: [] for sid in stage_ids}
    in_degree: dict[str, int] = {sid: 0 for sid in stage_ids}

    for sid in stage_ids:
        unique_deps = list(dict.fromkeys(deps_by_id.get(sid, [])))
        for dep in unique_deps:
            if dep not in seen_ids:
                violations.append(
                    _violation(
                        "missing_stage_dependency",
                        f"Stage '{sid}' depends on unknown stage '{dep}'",
                        f"stages[{sid}].depends_on",
                    )
                )
                continue
            dependents[dep].append(sid)
            in_degree[sid] += 1

    queue: deque[str] = deque(sid for sid in stage_ids if in_degree[sid] == 0)
    order: list[str] = []
    while queue:
        current = queue.popleft()
        order.append(current)
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(order) != len(stage_ids):
        cycled = [sid for sid in stage_ids if sid not in set(order)]
        violations.append(
            _violation(
                "stage_dag_cycle",
                f"Stage dependency cycle detected involving: {', '.join(cycled)}",
                "stages",
            )
        )
        return [], violations

    return order, violations


def compute_pack_canonical_sha256(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest with ``canonical_sha256`` stripped."""
    shallow = dict(payload)
    shallow.pop("canonical_sha256", None)
    return canonical_json_sha256(shallow)


def _load_pack_source(
    pack_path_or_dict: str | Path | Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str | None, list[dict[str, str]]]:
    if isinstance(pack_path_or_dict, Mapping):
        return dict(pack_path_or_dict), None, []

    path = Path(pack_path_or_dict)
    path_str = str(path)
    if not path.is_file():
        candidate_id = str(pack_path_or_dict).strip()
        if candidate_id and "/" not in candidate_id and "\\" not in candidate_id:
            discovered = discover_declarative_packs()
            resolved = discovered.get(candidate_id)
            if resolved is not None and resolved.is_file():
                path = resolved
                path_str = str(resolved)
    if not path.is_file():
        return (
            None,
            path_str,
            [_violation("pack_not_found", f"Pack file not found: {path_str}", "path")],
        )
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        return (
            None,
            path_str,
            [_violation("invalid_json", f"Failed to parse pack JSON: {exc}", "path")],
        )
    if not isinstance(parsed, dict):
        return (
            None,
            path_str,
            [_violation("invalid_root", "Pack manifest must be a JSON object", "$")],
        )
    return parsed, path_str, []


def validate_universal_pack(
    pack_path_or_dict: str | Path | Mapping[str, Any],
) -> dict[str, Any]:
    """Validate a universal declarative SmartScript v2 pack manifest."""
    data, pack_path, load_violations = _load_pack_source(pack_path_or_dict)
    if data is None:
        return {
            "ok": False,
            "pack_id": "",
            "pack_path": pack_path,
            "canonical_sha256": "",
            "expected_canonical_sha256": "",
            "stage_order": [],
            "violations": load_violations,
        }

    violations: list[dict[str, str]] = []
    pack_id = data.get("id")
    pack_id_str = pack_id.strip() if isinstance(pack_id, str) else ""

    # Schema version checks
    if data.get("schema") != REQUIRED_SCHEMA_VERSION:
        violations.append(
            _violation(
                "invalid_schema",
                f"schema must equal '{REQUIRED_SCHEMA_VERSION}'",
                "schema",
            )
        )
    if data.get("schema_version") != REQUIRED_SCHEMA_VERSION:
        violations.append(
            _violation(
                "invalid_schema_version",
                f"schema_version must equal '{REQUIRED_SCHEMA_VERSION}'",
                "schema_version",
            )
        )

    # Required non-empty string fields
    for field_name in ("id", "name", "version", "category", "entrypoint"):
        val = data.get(field_name)
        if not isinstance(val, str) or not val.strip():
            violations.append(
                _violation(
                    "missing_required_field",
                    f"'{field_name}' must be a non-empty string",
                    field_name,
                )
            )

    if not isinstance(data.get("enabled"), bool):
        violations.append(
            _violation("invalid_enabled", "'enabled' must be a boolean", "enabled")
        )

    # input_schema check
    input_schema = data.get("input_schema")
    if not isinstance(input_schema, Mapping):
        violations.append(
            _violation(
                "invalid_input_schema",
                "'input_schema' must be an object",
                "input_schema",
            )
        )
    else:
        if input_schema.get("type") != "object":
            violations.append(
                _violation(
                    "invalid_input_schema_type",
                    "'input_schema.type' must equal 'object'",
                    "input_schema.type",
                )
            )
        if not isinstance(input_schema.get("required"), list):
            violations.append(
                _violation(
                    "invalid_input_schema_required",
                    "'input_schema.required' must be a list",
                    "input_schema.required",
                )
            )
        if not isinstance(input_schema.get("properties"), Mapping):
            violations.append(
                _violation(
                    "invalid_input_schema_properties",
                    "'input_schema.properties' must be an object",
                    "input_schema.properties",
                )
            )

    # safety_walls check
    if not isinstance(data.get("safety_walls"), Mapping):
        violations.append(
            _violation(
                "invalid_safety_walls",
                "'safety_walls' must be an object",
                "safety_walls",
            )
        )

    # canon_law_1 check
    canon_law_1 = data.get("canon_law_1")
    if not isinstance(canon_law_1, Mapping):
        violations.append(
            _violation(
                "invalid_canon_law_1",
                "'canon_law_1' must be an object",
                "canon_law_1",
            )
        )
    else:
        if canon_law_1.get("mode") != CANON_LAW_1_MODE:
            violations.append(
                _violation(
                    "canon_law_1_mode_violation",
                    f"'canon_law_1.mode' must equal '{CANON_LAW_1_MODE}'",
                    "canon_law_1.mode",
                )
            )
        if canon_law_1.get("hardware_input_only_writes") is not True:
            violations.append(
                _violation(
                    "canon_law_1_hardware_write_violation",
                    "'canon_law_1.hardware_input_only_writes' must be True",
                    "canon_law_1.hardware_input_only_writes",
                )
            )
        if canon_law_1.get("read_only_uia_ax") is not True:
            violations.append(
                _violation(
                    "canon_law_1_read_only_uia_violation",
                    "'canon_law_1.read_only_uia_ax' must be True",
                    "canon_law_1.read_only_uia_ax",
                )
            )
        for field_name in _ACTIVE_CANON_MODE_FIELDS:
            raw_val = canon_law_1.get(field_name)
            if isinstance(raw_val, str):
                marker = _check_hollowing_text(raw_val)
                if marker is not None:
                    violations.append(
                        _violation(
                            "canon_law_1_hollowing_mode",
                            f"Banned hollowing marker '{marker}' in canon_law_1.{field_name}",
                            f"canon_law_1.{field_name}",
                        )
                    )

    # Top-level execution_mode hollowing check
    top_exec_mode = data.get("execution_mode")
    if isinstance(top_exec_mode, str):
        marker = _check_hollowing_text(top_exec_mode)
        if marker is not None:
            violations.append(
                _violation(
                    "canon_law_1_hollowing_mode",
                    f"Banned hollowing marker '{marker}' in execution_mode",
                    "execution_mode",
                )
            )

    # Stage checks + DAG topological sort
    stage_order: list[str] = []
    stages = data.get("stages")
    if not isinstance(stages, list) or not stages:
        violations.append(
            _violation(
                "invalid_stages",
                "'stages' must be a non-empty list",
                "stages",
            )
        )
    else:
        for idx, raw_stage in enumerate(stages):
            if not isinstance(raw_stage, Mapping):
                continue
            for field_name in _ACTIVE_STAGE_MODE_FIELDS:
                raw_val = raw_stage.get(field_name)
                if isinstance(raw_val, str):
                    marker = _check_hollowing_text(raw_val)
                    if marker is not None:
                        violations.append(
                            _violation(
                                "canon_law_1_hollowing_mode",
                                f"Banned hollowing marker '{marker}' in stages[{idx}].{field_name}",
                                f"stages[{idx}].{field_name}",
                            )
                        )
        stage_order, dag_violations = _resolve_stage_dag(stages)
        violations.extend(dag_violations)

    # Canonical SHA-256 verification
    expected_sha = compute_pack_canonical_sha256(data)
    raw_sha = data.get("canonical_sha256")
    actual_sha = raw_sha if isinstance(raw_sha, str) else ""
    if not isinstance(raw_sha, str) or not _HEX_64_RE.fullmatch(raw_sha):
        violations.append(
            _violation(
                "invalid_canonical_sha256",
                "'canonical_sha256' must be a 64-character lowercase hex digest",
                "canonical_sha256",
            )
        )
    elif not hmac.compare_digest(actual_sha, expected_sha):
        violations.append(
            _violation(
                "canonical_sha256_mismatch",
                "Pack canonical_sha256 does not match computed digest",
                "canonical_sha256",
            )
        )

    # Zero-app-overfit recursive scan (keys and values)
    forbidden_app_re = _load_forbidden_app_regex()
    for field_path, text in _iter_strings_recursive(data, include_keys=True):
        match = forbidden_app_re.search(text)
        if match is not None:
            violations.append(
                _violation(
                    "forbidden_app_name",
                    f"Forbidden app-specific token detected: '{match.group(0)}'",
                    field_path,
                )
            )

    # Repo-relative path hygiene recursive scan (values only)
    for field_path, text in _iter_strings_recursive(data, include_keys=False):
        path_kind = _has_machine_local_path(text)
        if path_kind is not None:
            violations.append(
                _violation(
                    "machine_local_path",
                    f"Non-portable {path_kind} detected in manifest value",
                    field_path,
                )
            )

    return {
        "ok": len(violations) == 0,
        "pack_id": pack_id_str,
        "pack_path": pack_path,
        "canonical_sha256": actual_sha,
        "expected_canonical_sha256": expected_sha,
        "stage_order": stage_order,
        "violations": violations,
    }


def dry_run_universal_pack(
    pack_path_or_dict: str | Path | Mapping[str, Any],
    inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and trace a universal pack in topological stage order without side effects."""
    validation = validate_universal_pack(pack_path_or_dict)
    effective_inputs = dict(inputs) if inputs is not None else {}
    violations = list(validation["violations"])
    missing_inputs: list[str] = []

    if not validation["ok"]:
        return {
            "ok": False,
            "provenance": "dry_run",
            "pack_id": validation["pack_id"],
            "canonical_sha256": validation["canonical_sha256"],
            "resolved_stage_order": [],
            "stage_trace": [],
            "violations": violations,
            "inputs": effective_inputs,
            "missing_inputs": missing_inputs,
        }

    data, _path, _load_err = _load_pack_source(pack_path_or_dict)
    assert data is not None  # validated ok above

    if inputs is not None:
        input_schema = data.get("input_schema", {})
        required_keys = (
            input_schema.get("required", [])
            if isinstance(input_schema, Mapping)
            else []
        )
        for req_key in required_keys:
            if isinstance(req_key, str) and req_key not in effective_inputs:
                missing_inputs.append(req_key)
                violations.append(
                    _violation(
                        "missing_required_input",
                        f"Missing required input '{req_key}'",
                        f"inputs.{req_key}",
                    )
                )

    stages_by_id: dict[str, Mapping[str, Any]] = {}
    for raw_stage in data.get("stages", []):
        if isinstance(raw_stage, Mapping):
            sid = raw_stage.get("id")
            if isinstance(sid, str) and sid.strip():
                stages_by_id[sid.strip()] = raw_stage

    stage_trace: list[dict[str, Any]] = []
    for sid in validation["stage_order"]:
        stage = stages_by_id.get(sid, {})
        entry: dict[str, Any] = {
            "stage_id": sid,
            "tier": stage.get("tier"),
            "kind": stage.get("kind"),
            "depends_on": list(stage.get("depends_on", [])),
            "status": "dry_run_ok",
        }
        if "execution_kind" in stage:
            entry["execution_kind"] = stage["execution_kind"]
        if "local_zero_cost" in stage:
            entry["local_zero_cost"] = stage["local_zero_cost"]
        stage_trace.append(entry)

    return {
        "ok": len(violations) == 0,
        "provenance": "dry_run",
        "pack_id": validation["pack_id"],
        "canonical_sha256": validation["canonical_sha256"],
        "resolved_stage_order": list(validation["stage_order"]),
        "stage_trace": stage_trace,
        "violations": violations,
        "inputs": effective_inputs,
        "missing_inputs": missing_inputs,
    }


def discover_universal_packs(
    packs_root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Discover and summarize all universal creative SmartScript v2 packs."""
    candidate_paths: list[Path] = []
    if packs_root is not None:
        root = Path(packs_root)
        if root.is_dir():
            candidate_paths = sorted(
                path for path in root.rglob(f"*{PACK_MANIFEST_SUFFIX}") if path.is_file()
            )
    else:
        candidate_paths = sorted(discover_declarative_packs().values())

    discovered: list[dict[str, Any]] = []
    for path in candidate_paths:
        data, _path_str, load_err = _load_pack_source(path)
        if data is None or load_err:
            continue
        if data.get("entrypoint") != UNIVERSAL_PACK_ENTRYPOINT:
            continue
        validation = validate_universal_pack(data)
        stages = data.get("stages")
        stage_count = len(stages) if isinstance(stages, list) else 0
        discovered.append(
            {
                "pack_id": validation["pack_id"] or str(data.get("id", "")),
                "name": str(data.get("name", "")),
                "version": str(data.get("version", "")),
                "category": str(data.get("category", "")),
                "path": str(path),
                "ok": validation["ok"],
                "canonical_sha256": validation["canonical_sha256"],
                "stage_count": stage_count,
                "violations": validation["violations"],
            }
        )

    discovered.sort(key=lambda item: (item["pack_id"], item["path"]))
    return discovered


def _resolve_pack_target(pack_id_or_path: str | Path) -> Path | None:
    candidate = Path(pack_id_or_path)
    if candidate.is_file():
        return candidate
    if isinstance(pack_id_or_path, str):
        discovered = discover_declarative_packs()
        return discovered.get(pack_id_or_path)
    return None


def run_universal_pack(
    pack_id_or_path: str | Path,
    inputs: Mapping[str, Any] | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Resolve, validate, execute (plan/trace), and record organ activation for a pack."""
    provenance = "dry_run" if dry_run else "live_execution"
    target = _resolve_pack_target(pack_id_or_path)
    if target is None:
        receipt: dict[str, Any] = {
            "ok": False,
            "provenance": provenance,
            "pack_id": str(pack_id_or_path),
            "canonical_sha256": "",
            "resolved_stage_order": [],
            "stage_trace": [],
            "violations": [
                _violation(
                    "pack_not_found",
                    f"Could not resolve universal pack '{pack_id_or_path}'",
                    "pack_id_or_path",
                )
            ],
            "inputs": dict(inputs) if inputs is not None else {},
            "missing_inputs": [],
        }
    else:
        receipt = dry_run_universal_pack(target, inputs=inputs)
        receipt["provenance"] = provenance

    record_organ_activation(
        ORGAN_ID,
        phase="run_universal_pack",
        invoked=True,
        effective=bool(receipt["ok"]),
        provenance=provenance,
        detail={
            "pack_id": receipt["pack_id"],
            "canonical_sha256": receipt["canonical_sha256"],
            "ok": receipt["ok"],
            "violation_count": len(receipt["violations"]),
        },
    )
    return receipt


def run_hardware_studio_workflow(
    phases: Sequence[Any],
    *,
    live_execution: bool = False,
    stage_b_paused: bool = True,
) -> Any:
    """Delegate execution to the Canon-Law-1 hardware studio workflow orchestrator."""
    from fractalpus.creative_packs.hardware_studio_workflow import (
        execute_hardware_studio_workflow,
    )

    return execute_hardware_studio_workflow(
        phases,
        live_execution=live_execution,
        stage_b_paused=stage_b_paused,
    )


__all__ = [
    "CANON_LAW_1_MODE",
    "ORGAN_ID",
    "REQUIRED_SCHEMA_VERSION",
    "UNIVERSAL_PACK_ENTRYPOINT",
    "compute_pack_canonical_sha256",
    "discover_universal_packs",
    "dry_run_universal_pack",
    "run_hardware_studio_workflow",
    "run_universal_pack",
    "validate_universal_pack",
]
