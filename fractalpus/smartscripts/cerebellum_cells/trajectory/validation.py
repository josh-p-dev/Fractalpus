"""Layer 1 validation, template rendering, schema checking, and anchor patching helpers."""

from __future__ import annotations

import copy
import re
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from fractalpus.smartscripts._primitives import (
    CompilationGateError,
    _evaluate_condition,
    _infer_type_name,
    _matches_param_type,
    _strict_equal,
)

from .constants import (
    CerebellumError,
    _BROWSER_PATCHABLE_FIELDS,
    _CLI_PATCHABLE_FIELDS,
    _DATA_IMAGE_RE,
    _DESKTOP_PATCHABLE_FIELDS,
    _TEMPLATE_TOKEN_RE,
)
from .redact import (
    _contains_host_user_path,
    _redact_sibling_offsets,
    _redact_string,
)

if TYPE_CHECKING:
    from .anchors import ActionTrajectory, TrajectoryStep


def _require_exact_int(
    value: Any,
    name: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if type(value) is not int:
        raise CerebellumError(f"{name} must be an exact non-bool int, got {value!r}")
    if minimum is not None and value < minimum:
        raise CerebellumError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise CerebellumError(f"{name} must be <= {maximum}, got {value}")
    return value


def _validate_roi_norm_milli(value: Any) -> tuple[int, int, int, int] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise CerebellumError(
            f"roi_norm_milli must be a 4-element sequence of ints in 0..1000, got {value!r}"
        )
    coords = tuple(
        _require_exact_int(coord, f"roi_norm_milli[{idx}]", minimum=0, maximum=1000)
        for idx, coord in enumerate(value)
    )
    return (coords[0], coords[1], coords[2], coords[3])


def _validate_pixel_hash_anchor(value: str) -> str:
    if not isinstance(value, str):
        raise CerebellumError(f"pixel_hash_anchor must be a string, got {type(value).__name__}")
    stripped = value.strip()
    if not stripped:
        return ""
    if _DATA_IMAGE_RE.search(stripped):
        raise CerebellumError("pixel_hash_anchor must not contain raw image data URIs")
    if _contains_host_user_path(stripped):
        raise CerebellumError("pixel_hash_anchor must not contain host user paths")
    return stripped


def _validate_sibling_offsets(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise CerebellumError(
            f"sibling_offsets must be a sequence of mappings, got {type(value).__name__}"
        )
    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(value):
        if not isinstance(entry, Mapping):
            raise CerebellumError(
                f"sibling_offsets[{idx}] must be a mapping, got {type(entry).__name__}"
            )
        raw_dx = entry.get("dx_milli", 0)
        raw_dy = entry.get("dy_milli", 0)
        if isinstance(raw_dx, bool) or not isinstance(raw_dx, (int, float)):
            raise CerebellumError(f"sibling_offsets[{idx}].dx_milli must be numeric, got {raw_dx!r}")
        if isinstance(raw_dy, bool) or not isinstance(raw_dy, (int, float)):
            raise CerebellumError(f"sibling_offsets[{idx}].dy_milli must be numeric, got {raw_dy!r}")
        dx = max(-1000, min(1000, int(round(float(raw_dx)))))
        dy = max(-1000, min(1000, int(round(float(raw_dy)))))
        item: dict[str, Any] = {"dx_milli": dx, "dy_milli": dy}
        role = entry.get("role")
        if isinstance(role, str) and role.strip():
            item["role"] = _redact_string(role.strip())
        label = entry.get("label")
        if isinstance(label, str) and label.strip():
            item["label"] = _redact_string(label.strip())
        dhash = entry.get("dhash")
        if isinstance(dhash, str) and dhash.strip():
            item["dhash"] = _validate_pixel_hash_anchor(dhash)
        normalized.append(item)
    return normalized


def _has_shell_true_flag(value: Any) -> bool:
    if isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str) and k.strip().lower() == "shell" and v is True:
                return True
            if _has_shell_true_flag(v):
                return True
    elif isinstance(value, (list, tuple)):
        for item in value:
            if _has_shell_true_flag(item):
                return True
    return False


def _normalize_executable(raw: str) -> str:
    base = re.split(r"[/\\]", raw.strip())[-1].lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _collect_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        if value:
            out.append(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            out.append(str(k))
            _collect_strings(v, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_strings(item, out)


def _traverse_mapping(root: Any, parts: Sequence[str]) -> tuple[bool, Any]:
    current = root
    for part in parts:
        if isinstance(current, Mapping):
            if part not in current:
                return False, None
            current = current[part]
        elif isinstance(current, list) and part.isdigit():
            idx = int(part)
            if idx < 0 or idx >= len(current):
                return False, None
            current = current[idx]
        else:
            return False, None
    return True, current


def _resolve_template_key(
    key: str,
    context: Mapping[str, Any],
    *,
    inputs_map: Mapping[str, Any] | None = None,
    outputs_map: Mapping[str, Any] | None = None,
    step_outputs: Sequence[Mapping[str, Any]] = (),
) -> tuple[bool, Any]:
    if key in context:
        return True, context[key]
    parts = key.split(".")
    head = parts[0]
    if head == "inputs" and len(parts) >= 2 and inputs_map is not None:
        return _traverse_mapping(inputs_map, parts[1:])
    if head == "outputs" and len(parts) >= 2 and outputs_map is not None:
        return _traverse_mapping(outputs_map, parts[1:])
    if head == "steps" and len(parts) >= 3 and parts[1].isdigit():
        idx = int(parts[1])
        if 0 <= idx < len(step_outputs):
            entry = step_outputs[idx]
            if isinstance(entry, Mapping):
                if parts[2] == "outputs":
                    inner = entry.get("outputs")
                    if isinstance(inner, Mapping):
                        if len(parts) == 3:
                            return True, inner
                        return _traverse_mapping(inner, parts[3:])
                    if len(parts) == 3:
                        return True, entry
                    return _traverse_mapping(entry, parts[3:])
                return _traverse_mapping(entry, parts[2:])
        return False, None
    if len(parts) >= 2:
        return _traverse_mapping(context, parts)
    return False, None


def _build_template_context(
    inputs: Mapping[str, Any],
    step_outputs: Sequence[Mapping[str, Any]] = (),
    outputs: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    inputs_map = copy.deepcopy(dict(inputs))
    outputs_map: dict[str, Any] = {}
    flat_context: dict[str, Any] = {}
    for entry in step_outputs:
        if isinstance(entry, Mapping):
            inner = entry.get("outputs")
            if isinstance(inner, Mapping):
                inner_copy = copy.deepcopy(dict(inner))
                outputs_map.update(inner_copy)
                flat_context.update(inner_copy)
            else:
                entry_copy = copy.deepcopy(dict(entry))
                outputs_map.update(entry_copy)
                flat_context.update(entry_copy)
    if isinstance(outputs, Mapping):
        out_copy = copy.deepcopy(dict(outputs))
        outputs_map.update(out_copy)
        flat_context.update(out_copy)
    flat_context.update(inputs_map)
    return flat_context, inputs_map, outputs_map


def _substitute_template_str(
    template: str,
    context: Mapping[str, Any],
    *,
    inputs_map: Mapping[str, Any] | None = None,
    outputs_map: Mapping[str, Any] | None = None,
    step_outputs: Sequence[Mapping[str, Any]] = (),
    defer_missing_steps: bool = False,
) -> str:
    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        found, val = _resolve_template_key(
            key,
            context,
            inputs_map=inputs_map,
            outputs_map=outputs_map,
            step_outputs=step_outputs,
        )
        if not found:
            if defer_missing_steps and key.startswith("steps."):
                return match.group(0)
            raise KeyError(f"missing template input key {key!r}")
        return str(val)

    return _TEMPLATE_TOKEN_RE.sub(_replace, template)


def _substitute_template_value(
    value: Any,
    context: Mapping[str, Any],
    *,
    inputs_map: Mapping[str, Any] | None = None,
    outputs_map: Mapping[str, Any] | None = None,
    step_outputs: Sequence[Mapping[str, Any]] = (),
    defer_missing_steps: bool = False,
) -> Any:
    if isinstance(value, str):
        full_match = _TEMPLATE_TOKEN_RE.fullmatch(value)
        if full_match is not None:
            key = full_match.group(1)
            found, val = _resolve_template_key(
                key,
                context,
                inputs_map=inputs_map,
                outputs_map=outputs_map,
                step_outputs=step_outputs,
            )
            if not found:
                if defer_missing_steps and key.startswith("steps."):
                    return value
                raise KeyError(f"missing template input key {key!r}")
            return copy.deepcopy(val)
        return _substitute_template_str(
            value,
            context,
            inputs_map=inputs_map,
            outputs_map=outputs_map,
            step_outputs=step_outputs,
            defer_missing_steps=defer_missing_steps,
        )
    if isinstance(value, dict):
        return {
            k: _substitute_template_value(
                v,
                context,
                inputs_map=inputs_map,
                outputs_map=outputs_map,
                step_outputs=step_outputs,
                defer_missing_steps=defer_missing_steps,
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            _substitute_template_value(
                item,
                context,
                inputs_map=inputs_map,
                outputs_map=outputs_map,
                step_outputs=step_outputs,
                defer_missing_steps=defer_missing_steps,
            )
            for item in value
        ]
    return copy.deepcopy(value)


def _render_single_step(
    step: TrajectoryStep,
    inputs: Mapping[str, Any],
    step_outputs: Sequence[Mapping[str, Any]] = (),
    outputs: Mapping[str, Any] | None = None,
    *,
    defer_missing_steps: bool = False,
) -> TrajectoryStep:
    flat_ctx, inputs_map, outputs_map = _build_template_context(inputs, step_outputs, outputs)
    copy_step = copy.deepcopy(step)
    copy_step.params = _substitute_template_value(
        copy_step.params,
        flat_ctx,
        inputs_map=inputs_map,
        outputs_map=outputs_map,
        step_outputs=step_outputs,
        defer_missing_steps=defer_missing_steps,
    )
    if copy_step.browser_anchor is not None and copy_step.browser_anchor.url_pattern:
        copy_step.browser_anchor.url_pattern = _substitute_template_str(
            copy_step.browser_anchor.url_pattern,
            flat_ctx,
            inputs_map=inputs_map,
            outputs_map=outputs_map,
            step_outputs=step_outputs,
            defer_missing_steps=defer_missing_steps,
        )
    if copy_step.cli_anchor is not None:
        copy_step.cli_anchor.argv = [
            _substitute_template_str(
                arg,
                flat_ctx,
                inputs_map=inputs_map,
                outputs_map=outputs_map,
                step_outputs=step_outputs,
                defer_missing_steps=defer_missing_steps,
            )
            for arg in copy_step.cli_anchor.argv
        ]
        if copy_step.cli_anchor.cwd_pattern:
            copy_step.cli_anchor.cwd_pattern = _substitute_template_str(
                copy_step.cli_anchor.cwd_pattern,
                flat_ctx,
                inputs_map=inputs_map,
                outputs_map=outputs_map,
                step_outputs=step_outputs,
                defer_missing_steps=defer_missing_steps,
            )
    if copy_step.desktop_anchor is not None and copy_step.desktop_anchor.window_title_pattern:
        copy_step.desktop_anchor.window_title_pattern = _substitute_template_str(
            copy_step.desktop_anchor.window_title_pattern,
            flat_ctx,
            inputs_map=inputs_map,
            outputs_map=outputs_map,
            step_outputs=step_outputs,
            defer_missing_steps=defer_missing_steps,
        )
    if copy_step.sub_playbook_anchor is not None and copy_step.sub_playbook_anchor.input_bindings:
        copy_step.sub_playbook_anchor.input_bindings = _substitute_template_value(
            copy_step.sub_playbook_anchor.input_bindings,
            flat_ctx,
            inputs_map=inputs_map,
            outputs_map=outputs_map,
            step_outputs=step_outputs,
            defer_missing_steps=defer_missing_steps,
        )
    if copy_step.hybrid_anchor is not None and copy_step.hybrid_anchor.prompt_template:
        copy_step.hybrid_anchor.prompt_template = _substitute_template_str(
            copy_step.hybrid_anchor.prompt_template,
            flat_ctx,
            inputs_map=inputs_map,
            outputs_map=outputs_map,
            step_outputs=step_outputs,
            defer_missing_steps=defer_missing_steps,
        )
    return copy_step


def _matches_schema_type(value: Any, type_spec: str) -> bool:
    norm = type_spec.strip().lower()
    if norm == "any":
        return True
    if norm == "none":
        return value is None
    if norm in {"str", "string"}:
        return isinstance(value, str)
    if norm in {"int", "integer"}:
        return isinstance(value, int) and not isinstance(value, bool)
    if norm in {"float", "number"}:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if norm in {"bool", "boolean"}:
        return isinstance(value, bool)
    if norm in {"list", "array"}:
        return isinstance(value, list)
    if norm in {"dict", "object"}:
        return isinstance(value, dict)
    return _matches_param_type(value, norm)


def _validate_expected_schema(
    data: Mapping[str, Any],
    expected_schema: Mapping[str, Any],
) -> tuple[bool, list[str]]:
    if not expected_schema:
        return True, []
    if not isinstance(data, Mapping):
        return False, [f"expected mapping outputs, got {type(data).__name__}"]
    violations: list[str] = []
    for field_name, spec in expected_schema.items():
        key = str(field_name)
        if isinstance(spec, str):
            if key not in data:
                violations.append(f"schema field {key!r} missing")
                continue
            if not _matches_schema_type(data[key], spec):
                violations.append(
                    f"schema field {key!r} expected type {spec!r}, got {type(data[key]).__name__}"
                )
        elif isinstance(spec, Mapping):
            required = bool(spec.get("required", True))
            if key not in data:
                if required:
                    violations.append(f"schema field {key!r} missing")
                continue
            val = data[key]
            spec_type = spec.get("type")
            if isinstance(spec_type, str) and spec_type.strip():
                if not _matches_schema_type(val, spec_type):
                    violations.append(
                        f"schema field {key!r} expected type {spec_type!r}, got {type(val).__name__}"
                    )
                    continue
            allowed = spec.get("allowed_values")
            if isinstance(allowed, (list, tuple, set)):
                if not any(_strict_equal(val, item) for item in allowed):
                    violations.append(
                        f"schema field {key!r}={val!r} not in allowed_values {list(allowed)!r}"
                    )
        else:
            violations.append(f"schema field {key!r} has unsupported spec {spec!r}")
    return (len(violations) == 0), violations


def _evaluate_step_postconditions(
    step: TrajectoryStep,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any],
) -> list[str]:
    violations: list[str] = []
    if not step.postconditions:
        return violations
    eval_ctx = {
        "inputs": copy.deepcopy(dict(inputs)),
        "outputs": copy.deepcopy(dict(outputs)),
    }
    for cond in step.postconditions:
        cond_ok, cond_err = _evaluate_condition(cond, eval_ctx)
        if not cond_ok:
            violations.append(f"{cond.name}: {cond_err}")
    return violations


def _pattern_matches_observed(pattern: str, observed: str) -> bool:
    if not pattern:
        return True
    if pattern in observed:
        return True
    try:
        return re.search(pattern, observed) is not None
    except re.error:
        return False


def _infer_common_param_type(values: Sequence[Any]) -> str:
    if not values:
        return "str"
    inferred = [_infer_type_name(v) for v in values]
    if any(t is None for t in inferred):
        raise CompilationGateError(f"Cannot infer parameter type for values: {values!r}")
    unique = set(inferred)
    if unique == {"bool"}:
        return "bool"
    if "bool" in unique:
        raise CompilationGateError(f"Incompatible bool/non-bool values: {values!r}")
    if unique == {"int"}:
        return "int"
    if unique <= {"int", "float"}:
        return "float"
    if unique == {"str"}:
        return "str"
    if unique == {"list"}:
        return "list"
    if unique == {"dict"}:
        return "dict"
    raise CompilationGateError(f"Incompatible varying parameter types {sorted(unique)} for values: {values!r}")


def _try_match_string_template(values: list[str], trajectories: Sequence[ActionTrajectory]) -> str | None:
    if not values or not trajectories:
        return None
    common_keys = set(trajectories[0].inputs.keys())
    for traj in trajectories[1:]:
        common_keys &= set(traj.inputs.keys())

    candidates: list[str] = []
    for key in sorted(common_keys):
        valid = True
        for traj in trajectories:
            raw = traj.inputs[key]
            if isinstance(raw, (bool, dict, list)) or raw is None or not str(raw):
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
            if templated[0] == token and any(not isinstance(traj.inputs[key], str) for traj in trajectories):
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
            if all(str(traj.inputs[key]) in cur for cur, traj in zip(templated, trajectories)):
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


def _expected_anchor_dict(step: TrajectoryStep) -> dict[str, Any]:
    if step.modality == "desktop" and step.desktop_anchor is not None:
        data = step.desktop_anchor.to_dict()
        if step.sensitive_redacted:
            data["pixel_hash_anchor"] = ""
            data["inner_ring_dhash"] = ""
            data["outer_ring_dhash"] = ""
            data["sibling_offsets"] = _redact_sibling_offsets(data.get("sibling_offsets") or [])
        return data
    if step.modality == "browser" and step.browser_anchor is not None:
        data = step.browser_anchor.to_dict()
        if step.sensitive_redacted:
            data["pixel_hash_anchor"] = ""
        return data
    if step.modality == "cli" and step.cli_anchor is not None:
        return step.cli_anchor.to_dict()
    return {}


def _apply_anchor_patch(
    step: TrajectoryStep,
    patch: Mapping[str, Any],
) -> tuple[TrajectoryStep, dict[str, Any]]:
    from .anchors import BrowserAnchor, CliAnchor, DesktopAnchor

    patched = copy.deepcopy(step)
    diff: dict[str, Any] = {}

    if patched.modality == "desktop":
        anchor = patched.desktop_anchor if patched.desktop_anchor is not None else DesktopAnchor()
        for field_name, new_val in patch.items():
            if field_name not in _DESKTOP_PATCHABLE_FIELDS:
                continue
            if field_name in {"pixel_hash_anchor", "inner_ring_dhash", "outer_ring_dhash"}:
                val: Any = _validate_pixel_hash_anchor(str(new_val))
            elif field_name == "roi_norm_milli":
                val = _validate_roi_norm_milli(new_val)
            elif field_name == "max_pixel_hamming":
                val = _require_exact_int(new_val, "max_pixel_hamming", minimum=0)
            elif field_name == "sibling_offsets":
                val = _validate_sibling_offsets(new_val)
            elif field_name == "uia_path":
                if not isinstance(new_val, (list, tuple)):
                    raise CerebellumError("uia_path patch must be a list of strings")
                val = [str(item) for item in new_val]
            else:
                val = str(new_val)
            old_val = getattr(anchor, field_name)
            if not _strict_equal(old_val, val):
                setattr(anchor, field_name, val)
                diff[field_name] = {
                    "old": list(old_val) if isinstance(old_val, tuple) else copy.deepcopy(old_val),
                    "new": list(val) if isinstance(val, tuple) else copy.deepcopy(val),
                }
        patched.desktop_anchor = anchor

    elif patched.modality == "browser":
        anchor = patched.browser_anchor if patched.browser_anchor is not None else BrowserAnchor()
        for field_name, new_val in patch.items():
            if field_name not in _BROWSER_PATCHABLE_FIELDS:
                continue
            if field_name == "pixel_hash_anchor":
                val = _validate_pixel_hash_anchor(str(new_val))
            elif field_name == "max_pixel_hamming":
                val = _require_exact_int(new_val, "max_pixel_hamming", minimum=0)
            elif field_name == "dom_assertion":
                if not isinstance(new_val, Mapping):
                    raise CerebellumError("dom_assertion patch must be a dict")
                val = copy.deepcopy(dict(new_val))
            else:
                val = str(new_val)
            old_val = getattr(anchor, field_name)
            if not _strict_equal(old_val, val):
                setattr(anchor, field_name, val)
                diff[field_name] = {
                    "old": copy.deepcopy(old_val),
                    "new": copy.deepcopy(val),
                }
        patched.browser_anchor = anchor

    elif patched.modality == "cli":
        anchor = patched.cli_anchor if patched.cli_anchor is not None else CliAnchor()
        for field_name, new_val in patch.items():
            if field_name not in _CLI_PATCHABLE_FIELDS:
                continue
            if field_name == "expected_exit_code":
                val = _require_exact_int(new_val, "expected_exit_code")
            else:
                val = str(new_val)
            old_val = getattr(anchor, field_name)
            if not _strict_equal(old_val, val):
                setattr(anchor, field_name, val)
                diff[field_name] = {
                    "old": copy.deepcopy(old_val),
                    "new": copy.deepcopy(val),
                }
        patched.cli_anchor = anchor

    return patched, diff


__all__ = [
    "_require_exact_int",
    "_validate_roi_norm_milli",
    "_validate_pixel_hash_anchor",
    "_validate_sibling_offsets",
    "_has_shell_true_flag",
    "_normalize_executable",
    "_collect_strings",
    "_traverse_mapping",
    "_resolve_template_key",
    "_build_template_context",
    "_substitute_template_str",
    "_substitute_template_value",
    "_render_single_step",
    "_matches_schema_type",
    "_validate_expected_schema",
    "_evaluate_step_postconditions",
    "_pattern_matches_observed",
    "_infer_common_param_type",
    "_try_match_string_template",
    "_expected_anchor_dict",
    "_apply_anchor_patch",
]
