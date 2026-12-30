"""Unified VisualVerificationEngine facade class."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.defect_emitter import (
    append_defect_jsonl,
    build_dogfood_defect_record,
)
from fractalpus.ghost_hands.visual_cells.ab_cli import run_ab_diff
from fractalpus.ghost_hands.visual_cells.effects import _assert_kill_switch_clear
from fractalpus.ghost_hands.visual_cells.gate_cli import (
    run_visual_pr_gate,
    run_visual_pr_gate_safe,
)
from fractalpus.ghost_hands.visual_cells.models import (
    IMMUTABLE_WALLS,
    MODEL_SLUG_JEV_1_16_0,
    SEMVER_3_0_0,
)
from fractalpus.ghost_hands.visual_cells.qa_runner import run_visual_qa
from fractalpus.ghost_hands.visual_cells.r7_oracle import verify_r7_before_after


class VisualVerificationEngine:
    """Unified canonical facade for Ghost Hands visual verification workflows."""

    def __init__(self, *, ops_dir: Path | str | None = None) -> None:
        self.ops_dir = Path(ops_dir) if ops_dir is not None else None
        self.immutable_walls = IMMUTABLE_WALLS
        self.model_slug = MODEL_SLUG_JEV_1_16_0
        self.semver = SEMVER_3_0_0

    def assert_kill_switch_clear(self, ops_dir: Path | str | None = None) -> None:
        _assert_kill_switch_clear(ops_dir if ops_dir is not None else self.ops_dir)

    def ab_diff(self, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        ops_dir = call_kwargs.pop("ops_dir", None)
        self.assert_kill_switch_clear(ops_dir)
        return run_ab_diff(**call_kwargs)

    def pr_gate(self, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        ops_dir = call_kwargs.pop("ops_dir", None)
        self.assert_kill_switch_clear(ops_dir)
        return run_visual_pr_gate(**call_kwargs)

    def pr_gate_safe(self, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        ops_dir = call_kwargs.pop("ops_dir", None)
        self.assert_kill_switch_clear(ops_dir)
        return run_visual_pr_gate_safe(**call_kwargs)

    def visual_qa(self, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        ops_dir = call_kwargs.pop("ops_dir", None)
        self.assert_kill_switch_clear(ops_dir)
        return run_visual_qa(**call_kwargs)

    def verify_r7(self, **kwargs: Any) -> Any:
        return verify_r7_before_after(**kwargs)

    def emit_defect(
        self,
        *,
        jsonl_path: Path | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        record = build_dogfood_defect_record(**kwargs)
        if jsonl_path is not None:
            append_defect_jsonl(jsonl_path, record)
        return record
