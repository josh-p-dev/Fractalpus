"""Behavioral tests for ultra-aggro saturation nudges, shifts/active scanning, and PCP cleanliness."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hooks.guards import GuardContext
from hooks.guards.portfolio_pulse import _count_active_shifts, _has_child_shift_card
from hooks.guards.pre_invocation import check_pre_invocation

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _make_l0_ctx(
    ws_root: Path,
    payload: dict[str, Any],
    *,
    topo: dict[str, Any] | None = None,
) -> GuardContext:
    return GuardContext(
        payload=payload,
        ws_root=ws_root,
        topo=topo or {},
        tool_name=None,
        args={},
        harness=SimpleNamespace(name="codex"),
        level="L0",
        velocity_tier="normal",
        forbid_edit_levels={"L0"},
        law_val="strict_org_bus",
        l2_mode="strict",
        sniper_max_files=2,
    )


def _extract_advisory_text(res: dict[str, Any] | None) -> str:
    if not res:
        return ""
    return json.dumps(res)


class TestShiftsActiveScanning:
    def test_count_active_shifts_scans_active_subdir_and_ignores_retired(self, tmp_path: Path) -> None:
        shifts_dir = tmp_path / "shifts"
        _write_json(shifts_dir / "active" / "a1.json", {"conversation_id": "cid-a1", "status": "active"})
        _write_json(shifts_dir / "active" / "a2.json", {"conversation_id": "cid-a2", "status": "running"})
        _write_json(shifts_dir / "active" / "done1.json", {"conversation_id": "cid-done", "status": "completed"})
        _write_json(shifts_dir / "active" / "ret1.json", {"conversation_id": "cid-ret", "status": "retired"})
        # Duplicate in root should be deduplicated by conversation_id
        _write_json(shifts_dir / "a1-dup.json", {"conversation_id": "cid-a1", "status": "active"})

        assert _count_active_shifts(tmp_path, shifts_dir=shifts_dir) == 2

    def test_has_child_shift_card_finds_child_in_active_subdir(self, tmp_path: Path) -> None:
        shifts_dir = tmp_path / "shifts"
        _write_json(
            shifts_dir / "active" / "child.json",
            {"conversation_id": "cid-child", "parent_conversation_id": "cid-parent", "status": "active"},
        )

        assert _has_child_shift_card(tmp_path, "cid-parent", shifts_dir=shifts_dir) is True
        assert _has_child_shift_card(tmp_path, "cid-missing", shifts_dir=shifts_dir) is False


class TestPreInvocationSaturationAndAntiRepeat:
    @pytest.mark.parametrize("profile", ["high", "ultra-aggro"])
    def test_emits_saturation_nudge_when_lanes_low(self, tmp_path: Path, profile: str) -> None:
        ctx = _make_l0_ctx(
            tmp_path,
            {
                "invocationNum": 3,
                "post_compact": False,
                "autonomy_profile": profile,
                "active_worker_lanes": 1,
            },
        )
        res = check_pre_invocation(ctx)
        text = _extract_advisory_text(res).lower()
        assert res is not None and bool(res)
        assert "parallel" in text or "saturat" in text

    @pytest.mark.parametrize("profile", ["high", "ultra-aggro"])
    def test_no_saturation_nudge_when_lanes_ge_2(self, tmp_path: Path, profile: str) -> None:
        ctx = _make_l0_ctx(
            tmp_path,
            {
                "invocationNum": 3,
                "post_compact": False,
                "autonomy_profile": profile,
                "active_worker_lanes": 2,
            },
        )
        res = check_pre_invocation(ctx)
        text = _extract_advisory_text(res).lower()
        assert "saturat" not in text

    def test_normal_profile_does_not_emit_saturation_nudge(self, tmp_path: Path) -> None:
        ctx = _make_l0_ctx(
            tmp_path,
            {
                "invocationNum": 3,
                "post_compact": False,
                "autonomy_profile": "normal",
                "active_worker_lanes": 0,
            },
        )
        res = check_pre_invocation(ctx)
        text = _extract_advisory_text(res).lower()
        assert "saturat" not in text

    def test_anti_repeat_detects_hollow_waiting_reactively_in_last_assistant_message(self, tmp_path: Path) -> None:
        ctx = _make_l0_ctx(
            tmp_path,
            {
                "invocationNum": 3,
                "post_compact": False,
                "autonomy_profile": "normal",
                "active_worker_lanes": 3,
                "last_assistant_message": "Waiting reactively.",
            },
        )
        res = check_pre_invocation(ctx)
        text = _extract_advisory_text(res).lower()
        assert res is not None and bool(res)
        assert "waiting reactively" in text

    def test_anti_repeat_detects_hollow_waiting_reactively_in_recent_messages(self, tmp_path: Path) -> None:
        ctx = _make_l0_ctx(
            tmp_path,
            {
                "invocationNum": 3,
                "post_compact": False,
                "autonomy_profile": "normal",
                "active_worker_lanes": 3,
                "recent_messages": [{"role": "assistant", "content": "Waiting reactively."}],
            },
        )
        res = check_pre_invocation(ctx)
        text = _extract_advisory_text(res).lower()
        assert res is not None and bool(res)
        assert "waiting reactively" in text


class TestPcpCleanliness:
    @pytest.mark.parametrize(
        "rel_path",
        [
            "pcp/base.md",
            "pcp/levels/l0.md",
            "pcp/levels/l2.md",
            "pcp/roles/chief_of_staff.md",
        ],
    )
    def test_pcp_has_no_schedule_and_bans_waiting_reactively(self, rel_path: str) -> None:
        text = (_REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert "schedule(" not in text
        assert "waiting reactively" in text.lower()
