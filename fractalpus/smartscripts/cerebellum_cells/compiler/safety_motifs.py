"""Fail-closed Tier-B safety gate and repeated motif factoring."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
import copy
from typing import Any

from fractalpus.smartscripts._primitives import (
    _canonical_json,
    _sha256_hex,
)
from fractalpus.smartscripts.subplaybook import (
    SubPlaybookCycleError,
    detect_call_graph_cycles,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    ActionTrajectory,
    CerebellumError,
    SubPlaybookAnchor,
    TierBCompilationBlockedError,
    TrajectoryCluster,
    TrajectoryStep,
    _analyze_cluster_parametrization,
    _evaluate_step_postconditions,
    is_tier_b_blocked_step,
)

from .constants import (
    _EXTERNAL_POST_RE,
    _HOST_HOME_PATH_RE,
    _LOGIN_CREDENTIAL_RE,
    _SECRET_PATTERN_SPECS,
)
from .io_templates import (
    _extract_template_vars_from_step,
    _infer_step_input_specs,
    _step_to_raw_fragments,
)
from .models import FactoredSubPlaybook


# ---------------------------------------------------------------------------
# Fail-Closed Tier-B Safety Gate
# ---------------------------------------------------------------------------


def check_tier_b_compilation_safety(step: TrajectoryStep) -> tuple[bool, str]:
    """Fail-closed check returning ``(blocked, reason)`` for Tier-B / unsafe steps."""
    blocked, reason = is_tier_b_blocked_step(step)
    if blocked:
        return True, reason

    combined = " | ".join(_step_to_raw_fragments(step))

    login_match = _LOGIN_CREDENTIAL_RE.search(combined)
    if login_match is not None:
        return True, f"tier_b_login_or_credential:{login_match.group(0).lower()}"

    ext_match = _EXTERNAL_POST_RE.search(combined)
    if ext_match is not None:
        return True, f"tier_b_external_post_or_message:{ext_match.group(0).lower()}"

    for pattern, sec_reason in _SECRET_PATTERN_SPECS:
        if pattern.search(combined):
            return True, sec_reason

    if _HOST_HOME_PATH_RE.search(combined):
        return True, "unredacted_host_user_path"

    return False, ""


def assert_trajectory_compilation_safe(trajectory: ActionTrajectory) -> None:
    """Raise :class:`TierBCompilationBlockedError` if any step fails safety gating."""
    for step in trajectory.steps:
        blocked, reason = check_tier_b_compilation_safety(step)
        if blocked:
            raise TierBCompilationBlockedError(
                f"Trajectory '{trajectory.trajectory_id}' step {step.step_index} blocked by Tier-B gate: {reason}"
            )


# ---------------------------------------------------------------------------
# Motif Factoring (Zero Invented Caps; Cycle-Only Guard)
# ---------------------------------------------------------------------------


def _step_sig_key(step: TrajectoryStep) -> str:
    return _canonical_json(step.structural_signature())


def factor_repeated_motifs(
    clusters: Sequence[TrajectoryCluster],
    *,
    min_motif_len: int = 2,
    min_motif_occurrences: int = 2,
) -> tuple[dict[str, FactoredSubPlaybook], list[list[TrajectoryStep]]]:
    """Factor recurring contiguous multi-step motifs into sealed sub-playbooks.

    Returns ``(subplaybooks_by_id, factored_step_lists_per_cluster)``.
    Zero artificial caps on motif count, playbook count, or recursion depth
    (uses ``max_recursion_depth=None`` on factored ``SubPlaybookAnchor``s and
    verifies acyclicity via :func:`detect_call_graph_cycles`).
    """
    if min_motif_len < 2:
        raise CerebellumError(f"min_motif_len must be >= 2, got {min_motif_len!r}")
    if min_motif_occurrences < 2:
        raise CerebellumError(f"min_motif_occurrences must be >= 2, got {min_motif_occurrences!r}")

    cluster_steps: list[list[TrajectoryStep]] = []
    for cluster in clusters:
        if cluster.trajectories:
            _inferred_params, _var_fields, template_steps, _invariant_count = (
                _analyze_cluster_parametrization(cluster.trajectories)
            )
            cluster_steps.append([copy.deepcopy(s) for s in template_steps])
        else:
            cluster_steps.append([])
    subplaybooks: dict[str, FactoredSubPlaybook] = {}

    while True:
        # Count non-overlapping occurrences of contiguous motifs of length >= min_motif_len.
        motif_positions: dict[tuple[str, ...], list[tuple[int, int]]] = defaultdict(list)
        motif_sample_steps: dict[tuple[str, ...], list[TrajectoryStep]] = {}

        for c_idx, steps in enumerate(cluster_steps):
            n = len(steps)
            if n < min_motif_len:
                continue
            keys = [_step_sig_key(s) for s in steps]
            for length in range(min_motif_len, n + 1):
                last_end: dict[tuple[str, ...], int] = {}
                for start in range(0, n - length + 1):
                    # Skip sub-sequences that are already a single smartscript invoke to the same motif.
                    sub = steps[start : start + length]
                    if all(s.modality == "smartscript" and s.action == "invoke" for s in sub):
                        continue
                    key = tuple(keys[start : start + length])
                    if last_end.get(key, -1) > start:
                        continue
                    last_end[key] = start + length
                    motif_positions[key].append((c_idx, start))
                    if key not in motif_sample_steps:
                        motif_sample_steps[key] = [copy.deepcopy(s) for s in sub]

        candidates = [
            (key, positions)
            for key, positions in motif_positions.items()
            if len(positions) >= min_motif_occurrences
        ]
        if not candidates:
            break

        # Choose motif maximizing saved steps: (length - 1) * occurrences, then length, then deterministic key.
        best_key, best_positions = max(
            candidates,
            key=lambda item: ((len(item[0]) - 1) * len(item[1]), len(item[0]), len(item[1]), item[0]),
        )
        motif_len = len(best_key)
        sample_steps = motif_sample_steps[best_key]
        for idx, s in enumerate(sample_steps):
            s.step_index = idx

        motif_hash = _sha256_hex(_canonical_json(list(best_key)))[:12]
        sp_id = f"sub-motif-{motif_hash}"
        counter = 2
        while sp_id in subplaybooks:
            sp_id = f"sub-motif-{motif_hash}-{counter}"
            counter += 1

        inferred_schema = _infer_step_input_specs(sample_steps)
        sp = FactoredSubPlaybook(
            playbook_id=sp_id,
            workflow_name=f"motif_{motif_hash}",
            version=1,
            input_schema=inferred_schema,
            steps=sample_steps,
            support_count=len(best_positions),
        ).seal()
        subplaybooks[sp_id] = sp

        # Replace non-overlapping occurrences from right to left per cluster.
        by_cluster: dict[int, list[int]] = defaultdict(list)
        for c_idx, start in best_positions:
            by_cluster[c_idx].append(start)

        for c_idx, starts in by_cluster.items():
            steps = cluster_steps[c_idx]
            for start in sorted(starts, reverse=True):
                if start + motif_len > len(steps):
                    continue
                current_keys = tuple(_step_sig_key(s) for s in steps[start : start + motif_len])
                if current_keys != best_key:
                    continue
                bindings: dict[str, Any] = {
                    spec.name: f"{{{{{spec.name}}}}}" for spec in sp.input_schema
                }
                invoke_step = TrajectoryStep(
                    step_index=start,
                    modality="smartscript",
                    action="invoke",
                    params={"sub_playbook_id": sp.playbook_id},
                    sub_playbook_anchor=SubPlaybookAnchor(
                        target_playbook_id=sp.playbook_id,
                        target_sha256=sp.dag_sha256,
                        input_bindings=bindings,
                        max_recursion_depth=None,
                    ),
                    succeeded=True,
                    metadata={"factored_motif_len": motif_len},
                )
                steps[start : start + motif_len] = [invoke_step]

            for idx, s in enumerate(steps):
                s.step_index = idx

    # Verify call-graph acyclicity.
    edges: dict[str, list[str]] = {}
    for sp_id, sp in subplaybooks.items():
        edges[sp_id] = [
            s.sub_playbook_anchor.target_playbook_id
            for s in sp.steps
            if s.sub_playbook_anchor is not None
        ]
    cycles = detect_call_graph_cycles(edges)
    if cycles:
        raise SubPlaybookCycleError(cycles[0])

    return subplaybooks, cluster_steps


def _step_text_blob(step: TrajectoryStep) -> str:
    parts: list[str] = [step.modality, step.action]
    if step.desktop_anchor is not None:
        parts.extend(
            [
                step.desktop_anchor.window_title_pattern,
                step.desktop_anchor.process_name,
                step.desktop_anchor.app_id,
                step.desktop_anchor.uia_automation_id,
                step.desktop_anchor.uia_name,
                step.desktop_anchor.uia_control_type,
                " ".join(step.desktop_anchor.uia_path),
            ]
        )
    if step.browser_anchor is not None:
        parts.extend(
            [
                step.browser_anchor.url_pattern,
                step.browser_anchor.css_selector,
                step.browser_anchor.ax_role,
                step.browser_anchor.ax_name,
                step.browser_anchor.data_testid,
            ]
        )
    for key in ("keys", "hotkey", "key", "target", "label", "panel", "dialog", "intent"):
        val = step.params.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
    return " ".join(p for p in parts if p).strip()
