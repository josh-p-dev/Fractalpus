"""Behavioral tests for YY-3 (#7710) sandbagging cap & caution-footgun exorcism."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from fractalpus import jev_triage_reflex, memory_cone_injector
from fractalpus.bus import restart_recovery
from fractalpus.bus_cells import (
    conversation_create_cell,
    federated_tablet_and_qa_cell,
    specialist_capsule_cell,
)
from fractalpus.capsules import genius_capsule_v1
from fractalpus.consolidation import reflex_harvester
from fractalpus.epistemic import arrival_tablets
from fractalpus.intel import hook_accelerators
from fractalpus.merge_train_cells import _common as merge_common
from fractalpus.merge_train_cells import speculative_merge_tree

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "hooks") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "hooks"))

import post_tool_use_dispatcher


def test_conversation_goal_line_1_allows_2048_chars() -> None:
    assert conversation_create_cell._GOAL_LINE_1_MAX_CHARS == 2048
    long_goal = "word " * 300  # 1500 chars
    collapsed = conversation_create_cell._collapse_single_line(long_goal)
    assert len(collapsed) == len(long_goal.strip())
    assert not collapsed.endswith("...")


def test_memory_cone_native_budget_is_8192() -> None:
    assert memory_cone_injector._NATIVE_MAX_BUDGET_CHARS == 8192


def test_restart_recovery_windows_safe_timeouts_and_tail() -> None:
    assert restart_recovery.DEFAULT_DIRTY_TIMEOUT == 5.0
    assert restart_recovery.DEFAULT_WORKTREE_TIMEOUT == 8.0
    assert restart_recovery.DEFAULT_PR_TIMEOUT == 10.0
    assert restart_recovery._TRANSCRIPT_TAIL_BYTES == 524_288


def test_genius_capsule_arrival_tablet_accepts_above_4kb_and_rejects_above_32kb() -> None:
    assert genius_capsule_v1.MAX_ARRIVAL_TABLET_BYTES == 32_768
    big_ok = {"summary": "a" * 10_000}
    raw_ok = genius_capsule_v1.canonical_json_bytes(big_ok)
    assert len(raw_ok) > 4096
    assert genius_capsule_v1._validate_arrival_tablet(big_ok) == len(raw_ok)

    too_big = {"summary": "a" * 34_000}
    with pytest.raises(genius_capsule_v1.ArrivalTabletBudgetError):
        genius_capsule_v1._validate_arrival_tablet(too_big)


def test_epistemic_arrival_tablets_budget_is_32kb() -> None:
    assert arrival_tablets.MAX_TABLET_BYTES == 32_768


def test_hook_accelerators_spool_threshold_is_64kb() -> None:
    assert hook_accelerators.DEFAULT_SPOOL_THRESHOLD_BYTES == 65_536


def test_jev_triage_state_payload_allows_up_to_8kb() -> None:
    assert jev_triage_reflex.MAX_STATE_PAYLOAD_BYTES == 8192
    payload = {
        "files": [f"fractalpus/module_{i}.py" for i in range(120)],
        "subsystems": ["bus", "memory", "capsules"],
        "finding_codes": [f"CODE_{i}" for i in range(40)],
    }
    encoded_len = len(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    assert 1500 < encoded_len < jev_triage_reflex.MAX_STATE_PAYLOAD_BYTES


def test_advice_tablet_squad_and_tail_budgets_expanded() -> None:
    assert reflex_harvester._MAX_ADVICE_CHARS == 1600
    assert federated_tablet_and_qa_cell._DEFAULT_TABLETS_MAX_CHARS == 8000
    assert specialist_capsule_cell._DEFAULT_CARTRIDGE_SQUAD_MAX_CHARS == 9600
    assert merge_common._TAIL_MAX_CHARS == 16_000
    assert speculative_merge_tree._TAIL_MAX_CHARS == 16_000

    sample = "x" * 10_000
    assert len(merge_common._tail(sample)) == 10_000
    assert len(speculative_merge_tree._tail(sample)) == 10_000


def test_post_tool_use_dispatcher_spool_budgets_expanded() -> None:
    assert post_tool_use_dispatcher._SPOOL_FAST_THRESHOLD_BYTES == 32_768
    assert post_tool_use_dispatcher._SPOOL_MAX_READ_BYTES == 524_288
    assert post_tool_use_dispatcher._SPOOL_HALF_READ_BYTES == 262_144
