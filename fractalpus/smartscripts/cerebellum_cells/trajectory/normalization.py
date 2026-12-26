"""Trajectory normalization, structural fingerprinting, Tier-B gating & clustering."""

from __future__ import annotations

import copy
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from fractalpus.smartscripts._primitives import (
    InputParamSpec,
    _canonical_json,
    _sha256_hex,
    _slugify,
    _strict_equal,
    _utc_now_iso,
)

from .anchors import ActionTrajectory, TrajectoryStep
from .constants import (
    CerebellumError,
    VALID_ACTION_MODALITIES,
    _SHORT_FLAG_RE,
    _TIER_B_AUTH_WALL_RE,
    _TIER_B_DESTRUCTIVE_PATTERNS,
    _TIER_B_PAYMENT_RE,
    _VALID_ACTIONS_BY_MODALITY,
)
from .redact import (
    _redact_sibling_offsets,
    _redact_string,
    _redact_value,
)
from .validation import (
    _collect_strings,
    _has_shell_true_flag,
    _infer_common_param_type,
    _require_exact_int,
    _try_match_string_template,
    _validate_pixel_hash_anchor,
    _validate_sibling_offsets,
)

__all__ = [
    "_compute_argv_shape",
    "normalize_trajectory",
    "compute_trajectory_fingerprint",
    "is_tier_b_blocked_step",
    "TrajectoryCluster",
    "_analyze_cluster_parametrization",
    "cluster_trajectories",
]


def _compute_argv_shape(args: Sequence[str]) -> list[str]:
    shape: list[str] = []
    for raw in args:
        token = str(raw)
        if token.startswith("--"):
            shape.append(token.split("=", 1)[0])
        elif _SHORT_FLAG_RE.fullmatch(token):
            shape.append(token)
        elif token.startswith("-") and "=" in token and not token.startswith("-="):
            shape.append(token.split("=", 1)[0])
        else:
            shape.append("<ARG>")
    return shape


def normalize_trajectory(trajectory: ActionTrajectory) -> ActionTrajectory:
    """Return a normalized, validated, redacted copy of ``trajectory``."""
    norm = copy.deepcopy(trajectory)
    if _has_shell_true_flag(norm.metadata):
        raise CerebellumError("shell execution mode is forbidden in trajectory metadata")

    norm.inputs = _redact_value(norm.inputs)
    norm.outputs = _redact_value(norm.outputs)
    norm.metadata = _redact_value(norm.metadata)

    normalized_steps: list[TrajectoryStep] = []
    for idx, step in enumerate(norm.steps):
        if step.modality not in VALID_ACTION_MODALITIES:
            raise CerebellumError(
                f"Invalid modality {step.modality!r} at step {idx}; "
                f"expected one of {sorted(VALID_ACTION_MODALITIES)}"
            )
        valid_actions = _VALID_ACTIONS_BY_MODALITY[step.modality]
        if step.action not in valid_actions:
            raise CerebellumError(
                f"Invalid action {step.action!r} for modality {step.modality!r} at step {idx}; "
                f"expected one of {sorted(valid_actions)}"
            )
        if _has_shell_true_flag(step.params) or _has_shell_true_flag(step.metadata):
            raise CerebellumError(f"shell execution mode is forbidden at step {idx}")

        step.step_index = idx
        step.params = _redact_value(step.params, redact_all_strings=bool(step.sensitive_redacted))
        step.expected_outputs = _redact_value(step.expected_outputs)
        step.outputs = _redact_value(step.outputs)
        step.metadata = _redact_value(step.metadata)

        if step.desktop_anchor is not None:
            step.desktop_anchor.window_title_pattern = _redact_string(step.desktop_anchor.window_title_pattern)
            if step.sensitive_redacted:
                step.desktop_anchor.pixel_hash_anchor = ""
                step.desktop_anchor.inner_ring_dhash = ""
                step.desktop_anchor.outer_ring_dhash = ""
                step.desktop_anchor.sibling_offsets = _redact_sibling_offsets(
                    step.desktop_anchor.sibling_offsets
                )
            else:
                step.desktop_anchor.pixel_hash_anchor = _validate_pixel_hash_anchor(
                    step.desktop_anchor.pixel_hash_anchor
                )
                step.desktop_anchor.inner_ring_dhash = _validate_pixel_hash_anchor(
                    step.desktop_anchor.inner_ring_dhash
                )
                step.desktop_anchor.outer_ring_dhash = _validate_pixel_hash_anchor(
                    step.desktop_anchor.outer_ring_dhash
                )
                step.desktop_anchor.sibling_offsets = _validate_sibling_offsets(
                    step.desktop_anchor.sibling_offsets
                )

        if step.browser_anchor is not None:
            step.browser_anchor.url_pattern = _redact_string(step.browser_anchor.url_pattern)
            step.browser_anchor.dom_assertion = _redact_value(step.browser_anchor.dom_assertion)
            if step.sensitive_redacted:
                step.browser_anchor.pixel_hash_anchor = ""
            else:
                step.browser_anchor.pixel_hash_anchor = _validate_pixel_hash_anchor(
                    step.browser_anchor.pixel_hash_anchor
                )

        if step.cli_anchor is not None:
            step.cli_anchor.argv = [_redact_string(str(arg)) for arg in step.cli_anchor.argv]
            step.cli_anchor.cwd_pattern = _redact_string(step.cli_anchor.cwd_pattern)
            step.cli_anchor.stdout_contains = _redact_string(step.cli_anchor.stdout_contains)

        if step.sub_playbook_anchor is not None:
            step.sub_playbook_anchor.input_bindings = _redact_value(
                step.sub_playbook_anchor.input_bindings,
                redact_all_strings=bool(step.sensitive_redacted),
            )
            step.sub_playbook_anchor.output_namespace = _redact_string(
                step.sub_playbook_anchor.output_namespace
            )

        if step.hybrid_anchor is not None:
            if step.sensitive_redacted:
                step.hybrid_anchor.prompt_template = (
                    "<REDACTED>" if step.hybrid_anchor.prompt_template else ""
                )
            else:
                step.hybrid_anchor.prompt_template = _redact_string(step.hybrid_anchor.prompt_template)

        normalized_steps.append(step)

    norm.steps = normalized_steps
    if not norm.timestamp_utc:
        norm.timestamp_utc = _utc_now_iso()
    return norm


def compute_trajectory_fingerprint(trajectory: ActionTrajectory) -> str:
    """Compute a deterministic SHA-256 structural fingerprint invariant to variable values."""
    norm = normalize_trajectory(trajectory)
    signatures = [step.structural_signature() for step in norm.steps]
    return _sha256_hex(_canonical_json(signatures))


def is_tier_b_blocked_step(step: TrajectoryStep) -> tuple[bool, str]:
    """Return ``(blocked, reason)`` if ``step`` violates Tier-B autonomous compilation rules."""
    if _has_shell_true_flag(step.params) or _has_shell_true_flag(step.metadata):
        return True, "unsafe_shell_true"

    fragments: list[str] = [step.action]
    _collect_strings(step.params, fragments)
    _collect_strings(step.metadata, fragments)

    if step.desktop_anchor is not None:
        fragments.extend(
            [
                step.desktop_anchor.window_title_pattern,
                step.desktop_anchor.process_name,
                step.desktop_anchor.app_id,
                step.desktop_anchor.uia_automation_id,
                step.desktop_anchor.uia_name,
            ]
        )
        fragments.extend(step.desktop_anchor.uia_path)

    if step.browser_anchor is not None:
        fragments.extend(
            [
                step.browser_anchor.url_pattern,
                step.browser_anchor.css_selector,
                step.browser_anchor.ax_name,
                step.browser_anchor.data_testid,
            ]
        )
        _collect_strings(step.browser_anchor.dom_assertion, fragments)

    cli_command_text = ""
    if step.cli_anchor is not None:
        cli_command_text = " ".join(step.cli_anchor.argv)
        fragments.append(cli_command_text)
        fragments.append(step.cli_anchor.cwd_pattern)

    if step.sub_playbook_anchor is not None:
        fragments.append(step.sub_playbook_anchor.target_playbook_id)
        fragments.append(step.sub_playbook_anchor.output_namespace)
        _collect_strings(step.sub_playbook_anchor.input_bindings, fragments)

    if step.hybrid_anchor is not None:
        if step.hybrid_anchor.prompt_template:
            fragments.append(step.hybrid_anchor.prompt_template)
        _collect_strings(step.hybrid_anchor.expected_schema, fragments)

    combined = " | ".join(part for part in fragments if part)

    for pattern, reason in _TIER_B_DESTRUCTIVE_PATTERNS:
        if cli_command_text and pattern.search(cli_command_text):
            return True, reason
        if pattern.search(combined):
            return True, reason

    payment_match = _TIER_B_PAYMENT_RE.search(combined)
    if payment_match is not None:
        return True, f"tier_b_payment_or_billing:{payment_match.group(1).lower()}"

    auth_match = _TIER_B_AUTH_WALL_RE.search(combined)
    if auth_match is not None:
        return True, f"tier_b_auth_or_challenge_wall:{auth_match.group(1).lower()}"

    return False, ""


@dataclass
class TrajectoryCluster:
    cluster_id: str
    fingerprint: str
    workflow_name: str
    trajectory_ids: list[str]
    trajectories: list[ActionTrajectory]
    support_count: int
    verified_count: int
    inferred_params: list[InputParamSpec]
    variable_fields: dict[str, list[Any]]
    invariant_step_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": str(self.cluster_id),
            "fingerprint": str(self.fingerprint),
            "workflow_name": str(self.workflow_name),
            "trajectory_ids": list(self.trajectory_ids),
            "trajectories": [traj.to_dict() for traj in self.trajectories],
            "support_count": int(self.support_count),
            "verified_count": int(self.verified_count),
            "inferred_params": [spec.to_dict() for spec in self.inferred_params],
            "variable_fields": copy.deepcopy(self.variable_fields),
            "invariant_step_count": int(self.invariant_step_count),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TrajectoryCluster:
        if not isinstance(data, Mapping):
            raise CerebellumError("TrajectoryCluster must be a mapping")
        return cls(
            cluster_id=str(data["cluster_id"]),
            fingerprint=str(data["fingerprint"]),
            workflow_name=str(data["workflow_name"]),
            trajectory_ids=[str(t) for t in (data.get("trajectory_ids") or [])],
            trajectories=[ActionTrajectory.from_dict(t) for t in (data.get("trajectories") or [])],
            support_count=_require_exact_int(data.get("support_count", 0), "TrajectoryCluster.support_count", minimum=0),
            verified_count=_require_exact_int(data.get("verified_count", 0), "TrajectoryCluster.verified_count", minimum=0),
            inferred_params=[InputParamSpec.from_dict(dict(p)) for p in (data.get("inferred_params") or [])],
            variable_fields=copy.deepcopy(dict(data.get("variable_fields") or {})),
            invariant_step_count=_require_exact_int(
                data.get("invariant_step_count", 0),
                "TrajectoryCluster.invariant_step_count",
                minimum=0,
            ),
        )


def _analyze_cluster_parametrization(
    trajectories: Sequence[ActionTrajectory],
) -> tuple[list[InputParamSpec], dict[str, list[Any]], list[TrajectoryStep], int]:
    """Infer typed ``InputParamSpec``s, ``variable_fields``, template steps, and invariant count."""
    first = trajectories[0]
    param_map: dict[str, InputParamSpec] = {}
    variable_fields: dict[str, list[Any]] = {}
    synth_values_index: list[tuple[str, list[Any]]] = []

    all_input_keys = sorted({k for traj in trajectories for k in traj.inputs.keys()})
    common_input_keys = sorted(
        set.intersection(*(set(traj.inputs.keys()) for traj in trajectories)) if trajectories else set()
    )

    for key in all_input_keys:
        present_vals = [traj.inputs[key] for traj in trajectories if key in traj.inputs]
        ptype = _infer_common_param_type(present_vals)
        is_required = len(present_vals) == len(trajectories)
        param_map[key] = InputParamSpec(name=key, param_type=ptype, required=is_required)
        if len(present_vals) > 1 and any(not _strict_equal(v, present_vals[0]) for v in present_vals[1:]):
            variable_fields[f"inputs.{key}"] = copy.deepcopy(present_vals)
        elif not is_required:
            variable_fields[f"inputs.{key}"] = copy.deepcopy(present_vals)

    def _register_synth_param(base_name: str, values: list[Any]) -> str:
        for existing_name, existing_vals in synth_values_index:
            if len(existing_vals) == len(values) and all(
                _strict_equal(a, b) for a, b in zip(existing_vals, values)
            ):
                return existing_name
        candidate = base_name
        suffix = 2
        while candidate in param_map:
            candidate = f"{base_name}_{suffix}"
            suffix += 1
        ptype = _infer_common_param_type(values)
        param_map[candidate] = InputParamSpec(name=candidate, param_type=ptype, required=True)
        synth_values_index.append((candidate, copy.deepcopy(values)))
        return candidate

    def _bind_values(values: list[Any], field_label: str, base_name: str, *, allow_substring: bool = True) -> Any:
        if all(_strict_equal(v, values[0]) for v in values[1:]):
            return copy.deepcopy(values[0])
        variable_fields[field_label] = copy.deepcopy(values)
        for key in common_input_keys:
            if all(_strict_equal(val, traj.inputs[key]) for val, traj in zip(values, trajectories)):
                return f"{{{{{key}}}}}"
        if allow_substring and all(isinstance(v, str) for v in values):
            template = _try_match_string_template(values, trajectories)
            if template is not None:
                return template
        synth_name = _register_synth_param(base_name, values)
        return f"{{{{{synth_name}}}}}"

    template_steps: list[TrajectoryStep] = []
    invariant_step_count = 0

    for step_idx in range(len(first.steps)):
        step_group = [traj.steps[step_idx] for traj in trajectories]
        tmpl = copy.deepcopy(step_group[0])
        before_fields = len(variable_fields)

        param_keys = sorted(tmpl.params.keys())
        for pkey in param_keys:
            vals = [s.params[pkey] for s in step_group]
            safe_key = _slugify(pkey).replace("-", "_")
            tmpl.params[pkey] = _bind_values(
                vals,
                f"steps[{step_idx}].params.{pkey}",
                f"step{step_idx}_{safe_key}",
                allow_substring=True,
            )

        if tmpl.browser_anchor is not None:
            url_vals = [s.browser_anchor.url_pattern if s.browser_anchor is not None else "" for s in step_group]
            tmpl.browser_anchor.url_pattern = _bind_values(
                url_vals,
                f"steps[{step_idx}].browser_anchor.url_pattern",
                f"step{step_idx}_url",
                allow_substring=True,
            )

        if tmpl.cli_anchor is not None:
            cwd_vals = [s.cli_anchor.cwd_pattern if s.cli_anchor is not None else "" for s in step_group]
            tmpl.cli_anchor.cwd_pattern = _bind_values(
                cwd_vals,
                f"steps[{step_idx}].cli_anchor.cwd_pattern",
                f"step{step_idx}_cwd",
                allow_substring=True,
            )
            argv_len = len(tmpl.cli_anchor.argv)
            if all(s.cli_anchor is not None and len(s.cli_anchor.argv) == argv_len for s in step_group):
                new_argv: list[str] = []
                for arg_idx in range(argv_len):
                    arg_vals = [s.cli_anchor.argv[arg_idx] for s in step_group if s.cli_anchor is not None]
                    new_argv.append(
                        _bind_values(
                            arg_vals,
                            f"steps[{step_idx}].cli_anchor.argv[{arg_idx}]",
                            f"step{step_idx}_arg{arg_idx}",
                            allow_substring=True,
                        )
                    )
                tmpl.cli_anchor.argv = new_argv

        if tmpl.desktop_anchor is not None:
            title_vals = [
                s.desktop_anchor.window_title_pattern if s.desktop_anchor is not None else ""
                for s in step_group
            ]
            tmpl.desktop_anchor.window_title_pattern = _bind_values(
                title_vals,
                f"steps[{step_idx}].desktop_anchor.window_title_pattern",
                f"step{step_idx}_window_title",
                allow_substring=True,
            )

        if tmpl.sub_playbook_anchor is not None and all(
            s.sub_playbook_anchor is not None for s in step_group
        ):
            for bkey in sorted(tmpl.sub_playbook_anchor.input_bindings.keys()):
                if all(
                    s.sub_playbook_anchor is not None and bkey in s.sub_playbook_anchor.input_bindings
                    for s in step_group
                ):
                    bvals = [
                        s.sub_playbook_anchor.input_bindings[bkey]
                        for s in step_group
                        if s.sub_playbook_anchor is not None
                    ]
                    safe_bkey = _slugify(bkey).replace("-", "_")
                    tmpl.sub_playbook_anchor.input_bindings[bkey] = _bind_values(
                        bvals,
                        f"steps[{step_idx}].sub_playbook_anchor.input_bindings.{bkey}",
                        f"step{step_idx}_bind_{safe_bkey}",
                        allow_substring=True,
                    )

        if tmpl.hybrid_anchor is not None and all(s.hybrid_anchor is not None for s in step_group):
            prompt_vals = [
                s.hybrid_anchor.prompt_template
                for s in step_group
                if s.hybrid_anchor is not None
            ]
            tmpl.hybrid_anchor.prompt_template = _bind_values(
                prompt_vals,
                f"steps[{step_idx}].hybrid_anchor.prompt_template",
                f"step{step_idx}_prompt",
                allow_substring=True,
            )

        if len(variable_fields) == before_fields:
            invariant_step_count += 1
        template_steps.append(tmpl)

    inferred_params = [param_map[k] for k in sorted(param_map.keys())]
    return inferred_params, variable_fields, template_steps, invariant_step_count


def cluster_trajectories(
    trajectories: Sequence[ActionTrajectory],
    *,
    min_support: int = 2,
    require_verified: bool = True,
    require_live_provenance: bool = True,
) -> list[TrajectoryCluster]:
    """Normalize, fingerprint, group, and parametrize recurring trajectories."""
    _require_exact_int(min_support, "min_support", minimum=1)
    grouped: dict[str, list[ActionTrajectory]] = defaultdict(list)

    for raw_traj in trajectories:
        norm = normalize_trajectory(raw_traj)
        if require_verified and not norm.is_verified_deterministic():
            continue
        if require_live_provenance and norm.provenance != "live_execution":
            continue
        fp = _sha256_hex(_canonical_json([s.structural_signature() for s in norm.steps]))
        grouped[fp].append(norm)

    clusters: list[TrajectoryCluster] = []
    for fp in sorted(grouped.keys()):
        group = grouped[fp]
        if len(group) < min_support:
            continue
        inferred_params, variable_fields, _template_steps, invariant_count = _analyze_cluster_parametrization(group)
        workflow_name = group[0].workflow_name
        verified_count = sum(1 for t in group if t.is_verified_deterministic())
        clusters.append(
            TrajectoryCluster(
                cluster_id=f"cluster-{_slugify(workflow_name)}-{fp[:12]}",
                fingerprint=fp,
                workflow_name=workflow_name,
                trajectory_ids=[t.trajectory_id for t in group],
                trajectories=group,
                support_count=len(group),
                verified_count=verified_count,
                inferred_params=inferred_params,
                variable_fields=variable_fields,
                invariant_step_count=invariant_count,
            )
        )
    return clusters
