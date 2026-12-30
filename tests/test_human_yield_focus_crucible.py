"""Tests for the Ghost Hands human-input preemption & Desktop-1 focus-invariance crucible."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands, gh_human_yield_cmd
from fractalpus.ghost_hands.crucibles.human_yield_focus_crucible import (
    HumanInputPreemptionController,
    HumanYieldFocusConfig,
    run_human_yield_focus_crucible,
)
from fractalpus.ghost_hands.hdesk_barrier import ForegroundSnapshot
from fractalpus.ghost_hands.window_isolation_guard import (
    Desktop1Snapshot,
    WindowSnapshot,
)


class _SequenceFocusProbe:
    """Deterministic ForegroundFocusProbe that yields snapshots from a sequence."""

    def __init__(self, snapshots: list[ForegroundSnapshot]) -> None:
        self._snapshots = list(snapshots)
        self._index = 0
        self.restore_calls: list[ForegroundSnapshot] = []

    def snapshot(self) -> ForegroundSnapshot:
        if self._index < len(self._snapshots):
            snap = self._snapshots[self._index]
            self._index += 1
            return snap
        return self._snapshots[-1]

    def restore(self, target: ForegroundSnapshot) -> bool:
        self.restore_calls.append(target)
        return True


def test_human_input_preemption_controller_lifecycle() -> None:
    controller = HumanInputPreemptionController()

    assert controller.can_mutate() is True

    event = controller.signal_human_input("mouse_move")
    assert event.kind == "mouse_move"
    assert controller.can_mutate() is False

    latency_us = controller.acknowledge_agent_yield()
    assert isinstance(latency_us, float)
    assert 0.0 <= latency_us < 100.0

    controller.reset()
    assert controller.can_mutate() is True


def test_run_human_yield_focus_crucible_happy_path(tmp_path: Path) -> None:
    receipt_path = tmp_path / "receipt.json"
    config = HumanYieldFocusConfig(
        trials=32,
        concurrent_seats=4,
        output_path=receipt_path,
    )

    receipt = run_human_yield_focus_crucible(config)

    assert receipt.passed is True
    assert receipt.honesty_ladder == "unit_verified"
    assert receipt.yield_metrics.median_us <= 14.2
    assert receipt.yield_metrics.p99_us <= 100.0
    assert receipt.yield_metrics.all_paused_immediately is True
    assert receipt.yield_metrics.zero_post_yield_mutations is True
    assert receipt.focus_invariance.focus_steal_count == 0
    assert receipt.focus_invariance.focus_invariance_verified is True
    assert receipt.canon_law_1.banned_hollowing_bypasses_detected == 0

    assert receipt_path.is_file()
    written = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert written == receipt.to_dict()


def test_run_human_yield_focus_crucible_detects_focus_steal() -> None:
    baseline_fg = ForegroundSnapshot(
        hwnd=1001,
        desktop_name="Default",
        window_title="User Editor",
        pid=2001,
    )
    stolen_fg = ForegroundSnapshot(
        hwnd=9009,
        desktop_name="Default",
        window_title="Background Seat",
        pid=9999,
    )
    probe = _SequenceFocusProbe([baseline_fg, stolen_fg, stolen_fg])

    def _desktop_snapshot() -> Desktop1Snapshot:
        return Desktop1Snapshot(
            windows=(WindowSnapshot(hwnd=1001, pid=2001, title="User Editor", visible=True),),
            foreground_hwnd=1001,
            foreground_pid=2001,
        )

    receipt = run_human_yield_focus_crucible(
        HumanYieldFocusConfig(trials=16, concurrent_seats=2),
        focus_probe=probe,
        desktop1_snapshot_fn=_desktop_snapshot,
    )

    assert receipt.focus_invariance.focus_steal_count >= 1
    assert receipt.focus_invariance.focus_invariance_verified is False
    assert receipt.passed is False


def test_run_human_yield_focus_crucible_honesty_ladder_never_fakes_live() -> None:
    default_receipt = run_human_yield_focus_crucible(
        HumanYieldFocusConfig(trials=8, concurrent_seats=2)
    )
    assert default_receipt.honesty_ladder == "unit_verified"

    synthetic_fg = ForegroundSnapshot(
        hwnd=1001,
        desktop_name="Default",
        window_title="User Editor",
        pid=2001,
    )
    injected_receipt = run_human_yield_focus_crucible(
        HumanYieldFocusConfig(trials=8, concurrent_seats=2, live_probe=True),
        focus_probe=_SequenceFocusProbe([synthetic_fg]),
    )
    assert injected_receipt.honesty_ladder == "unit_verified"

    if sys.platform == "win32":
        live_receipt = run_human_yield_focus_crucible(
            HumanYieldFocusConfig(trials=8, concurrent_seats=2, live_probe=True)
        )
        assert live_receipt.honesty_ladder == "live_verified"


def test_gh_human_yield_cli_command_registered_and_runs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = discover_commands()
    assert "gh-human-yield" in registry

    exit_code = gh_human_yield_cmd.main(
        ["--trials", "16", "--seats", "2", "--no-write", "--json"]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["focus_invariance"]["focus_steal_count"] == 0
    assert payload["passed"] is True
