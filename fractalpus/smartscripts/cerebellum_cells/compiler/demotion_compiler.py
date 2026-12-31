"""Action-space demotion compiler for GUI -> CLI/FS/DOM trajectory lowering."""

from __future__ import annotations

import copy
import math
from collections.abc import Sequence
from typing import Any

from fractalpus.smartscripts.trajectory_cerebellum import (
    ActionTrajectory,
    TrajectoryStep,
)

from .demotion_rules import (
    DEFAULT_DEMOTION_RULES,
    DemotionMatch,
    DemotionReport,
    DemotionRule,
    _merge_demoted_contracts,
)
from .safety_motifs import check_tier_b_compilation_safety


class ActionSpaceDemotionCompiler:
    """Extensible UI-TARS-2 style GUI -> CLI/FS/DOM action-space demotion compiler.

    Fail-closed: enforces Tier-B safety before and after demotion, preserves all
    ``{{param}}`` template variables and postconditions, and leaves ambiguous or
    unsafe GUI sequences untouched.
    """

    def __init__(self, rules: Sequence[DemotionRule] | None = None) -> None:
        initial = list(DEFAULT_DEMOTION_RULES) if rules is None else list(rules)
        self._rules: list[DemotionRule] = sorted(initial, key=lambda r: (r.priority, r.name))

    @property
    def rules(self) -> tuple[DemotionRule, ...]:
        return tuple(self._rules)

    def register_rule(self, rule: DemotionRule) -> None:
        self._rules = [r for r in self._rules if r.name != rule.name]
        self._rules.append(rule)
        self._rules.sort(key=lambda r: (r.priority, r.name))

    def demote_steps(self, steps: Sequence[TrajectoryStep]) -> tuple[list[TrajectoryStep], DemotionReport]:
        orig_steps = [copy.deepcopy(s) for s in steps]
        original_gui_count = sum(1 for s in orig_steps if s.modality == "desktop")
        output_steps: list[TrajectoryStep] = []
        receipts: list[dict[str, Any]] = []
        rules_applied: list[str] = []
        blocked_unsafe: list[dict[str, Any]] = []
        demoted_steps_count = 0

        # Fail-closed trajectory-level Tier-B gate: if ANY step is Tier-B blocked,
        # refuse all demotions and leave the original sequence untouched.
        for s_idx, orig_s in enumerate(orig_steps):
            is_blk, blk_reason = check_tier_b_compilation_safety(orig_s)
            if is_blk:
                blocked_unsafe.append(
                    {
                        "rule_name": "trajectory_tier_b_gate",
                        "start_index": s_idx,
                        "end_index": s_idx + 1,
                        "reason": f"pre_demotion_tier_b:{blk_reason}",
                    }
                )
        if blocked_unsafe:
            return orig_steps, DemotionReport(
                demoted_sequences_count=0,
                demoted_steps_count=0,
                original_gui_steps_count=original_gui_count,
                resulting_steps_count=len(orig_steps),
                demotion_ratio=0.0,
                demotion_rules_applied=[],
                demotion_receipts=[],
                blocked_unsafe_demotions=blocked_unsafe,
            )

        idx = 0
        n = len(orig_steps)
        while idx < n:
            matched: DemotionMatch | None = None
            for rule in self._rules:
                candidate = rule.matcher(orig_steps, idx, blocked_unsafe)
                if candidate is None:
                    continue
                if (
                    candidate.start_index < idx
                    or candidate.end_index <= candidate.start_index
                    or candidate.end_index > n
                ):
                    blocked_unsafe.append(
                        {
                            "rule_name": rule.name,
                            "start_index": candidate.start_index,
                            "end_index": candidate.end_index,
                            "reason": "invalid_match_bounds",
                        }
                    )
                    continue
                window = orig_steps[candidate.start_index : candidate.end_index]
                if not window:
                    continue

                # Pre-demotion Tier-B safety gate on every original step in window.
                pre_blocked_reason = ""
                for orig_s in window:
                    is_blk, blk_reason = check_tier_b_compilation_safety(orig_s)
                    if is_blk:
                        pre_blocked_reason = blk_reason
                        break
                if pre_blocked_reason:
                    blocked_unsafe.append(
                        {
                            "rule_name": rule.name,
                            "start_index": candidate.start_index,
                            "end_index": candidate.end_index,
                            "reason": f"pre_demotion_tier_b:{pre_blocked_reason}",
                        }
                    )
                    continue

                # Merge postconditions & verify zero lost {{param}} variables.
                ok_merge, merged_step, preserved_vars, merge_err = _merge_demoted_contracts(
                    window,
                    candidate.demoted_step,
                    rule_name=rule.name,
                )
                if not ok_merge:
                    blocked_unsafe.append(
                        {
                            "rule_name": rule.name,
                            "start_index": candidate.start_index,
                            "end_index": candidate.end_index,
                            "reason": merge_err,
                        }
                    )
                    continue

                # Post-demotion Tier-B safety gate on synthesized node.
                post_blk, post_reason = check_tier_b_compilation_safety(merged_step)
                if post_blk:
                    blocked_unsafe.append(
                        {
                            "rule_name": rule.name,
                            "start_index": candidate.start_index,
                            "end_index": candidate.end_index,
                            "reason": f"post_demotion_tier_b:{post_reason}",
                        }
                    )
                    continue

                candidate.demoted_step = merged_step
                candidate.preserved_params = preserved_vars
                candidate.preserved_postconditions = len(merged_step.postconditions)
                matched = candidate
                break

            if matched is not None:
                output_steps.append(matched.demoted_step)
                receipts.append(matched.to_dict())
                if matched.rule_name not in rules_applied:
                    rules_applied.append(matched.rule_name)
                demoted_steps_count += matched.original_steps_count
                idx = matched.end_index
            else:
                output_steps.append(orig_steps[idx])
                idx += 1

        for new_idx, step in enumerate(output_steps):
            step.step_index = new_idx

        ratio = (demoted_steps_count / original_gui_count) if original_gui_count > 0 else 0.0
        if not math.isfinite(ratio):
            raise ValueError(f"Non-finite demotion_ratio computed: {ratio!r}")
        ratio = max(0.0, min(1.0, ratio))
        report = DemotionReport(
            demoted_sequences_count=len(receipts),
            demoted_steps_count=demoted_steps_count,
            original_gui_steps_count=original_gui_count,
            resulting_steps_count=len(output_steps),
            demotion_ratio=round(ratio, 6),
            demotion_rules_applied=rules_applied,
            demotion_receipts=receipts,
            blocked_unsafe_demotions=blocked_unsafe,
        )
        return output_steps, report

    def demote_trajectory(self, trajectory: ActionTrajectory) -> tuple[ActionTrajectory, DemotionReport]:
        demoted = copy.deepcopy(trajectory)
        new_steps, report = self.demote_steps(demoted.steps)
        demoted.steps = new_steps
        total_latency_ms = 0.0
        total_tokens = 0
        for s in new_steps:
            if s.latency_ms is not None:
                if isinstance(s.latency_ms, bool):
                    raise ValueError(f"Invalid latency_ms (bool): {s.latency_ms!r}")
                lat = float(s.latency_ms)
                if not math.isfinite(lat) or lat < 0.0:
                    raise ValueError(f"Invalid latency_ms (must be finite and >= 0): {s.latency_ms!r}")
                total_latency_ms += lat
            if s.tokens_used is not None:
                if isinstance(s.tokens_used, bool):
                    raise ValueError(f"Invalid tokens_used (bool): {s.tokens_used!r}")
                tok = int(s.tokens_used)
                if tok < 0:
                    raise ValueError(f"Invalid tokens_used (must be >= 0): {s.tokens_used!r}")
                total_tokens += tok
        demoted.total_latency_ms = total_latency_ms
        demoted.total_tokens = total_tokens
        demoted.metadata["action_demotion"] = report.to_dict()
        return demoted, report


def demote_gui_trajectory(
    trajectory: ActionTrajectory,
    *,
    rules: Sequence[DemotionRule] | None = None,
) -> tuple[ActionTrajectory, DemotionReport]:
    """Convenience helper to demote eligible GUI sub-sequences in an ``ActionTrajectory``."""
    return ActionSpaceDemotionCompiler(rules=rules).demote_trajectory(trajectory)


__all__ = [
    "ActionSpaceDemotionCompiler",
    "demote_gui_trajectory",
]
