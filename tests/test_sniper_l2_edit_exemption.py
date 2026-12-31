"""Behavioral tests for sniper L2 direct-edit exemption and cold_start_card persistence (#6126)."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fractalpus.bus.launch_cells import single_dispatch
from hooks.guards import GuardContext
from hooks.guards.l2_delegation import check_edits_swarm_and_l2_delegation


class _FakeBridge:
    def pre_launch_route_and_claim(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class _FakeOb:
    def get_budget_ledger(self, _ops_dir: Path) -> None:
        return None

    def normalize_task_family(self, epic_val: Any) -> str:
        return str(epic_val or "general")

    def _make_stigmergic_bridge(self, *_args: Any, **_kwargs: Any) -> _FakeBridge:
        return _FakeBridge()

    def _is_budget_or_leakage_error(self, _exc: BaseException) -> bool:
        return False

    def budget_reserve_launch(self, *_args: Any, **_kwargs: Any) -> tuple[None, None]:
        return None, None

    def budget_finalize_launch(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def _commit_reservation_record_locked(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def _remove_reservation_by_token_locked(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _run_dispatch(
    tmp_path: Path,
    *,
    is_sniper: bool,
    sniper_files: list[str],
    owned_globs: list[str],
    sniper_worktree: dict[str, Any] | None = None,
) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    class _FakeLf:
        @staticmethod
        def _run_pre_dispatch_stages_parallel(stages: dict[str, Any], **_kw: Any) -> tuple[dict[str, Any], dict[str, Any]]:
            return {k: fn() for k, fn in stages.items()}, {}

        @staticmethod
        def _bind_pre_dispatch_context(_ob: Any, *, prompt_text: str, **_kw: Any) -> tuple[str, dict[str, Any], None, str]:
            return prompt_text, {}, None, ""

        @staticmethod
        def _dispatch_lane(_ob: Any, _plan: Any, *, cold_start_card: dict[str, Any], **_kw: Any) -> tuple[dict[str, Any], str]:
            captured["cold_start_card"] = dict(cold_start_card)
            return {"id": "conv-test-6126"}, "test-model"

        @staticmethod
        def _emit_bus_decision_effect(**_kw: Any) -> None:
            return None

    args = argparse.Namespace(
        slot="slot-6126",
        title="SR-1 sniper test",
        allow_l0_model=False,
        shifts_dir="",
        no_central_index=True,
        use_jev=False,
        force_jev=False,
        no_jev=True,
        squad_id="",
        overlay=None,
        no_auto_overlay=True,
        hat_ids=(),
        specialist_id="",
    )
    ctx: dict[str, Any] = {
        "proj_id": "proj-1",
        "out_dir": tmp_path / "out",
        "brief_text": "fix the bug",
        "tags": [],
        "owned_globs": owned_globs,
        "norm_bus_lvl": "l2",
        "pcp_level": "L2",
        "pcp_role": "builder",
        "is_coord_one": False,
        "is_sniper": is_sniper,
        "sniper_files": sniper_files,
        "epic_val": "6123",
        "raw_issue": "6126",
        "is_no_gh": False,
        "parent_issue_val": "6123",
        "resolved_model": "test-model",
        "launch_dispatch_policy": {},
        "l0_goal_meta": None,
        "raw_goal_arg": False,
        "pcp_parent": "parent-cid",
        "resolved_cwd": tmp_path,
        "lane_pool_plan": None,
        "worktree_pool_meta": None,
        "sniper_worktree": sniper_worktree,
        "handoff_from_cid": "",
        "handoff_synthesis_summary": None,
    }
    with patch.object(single_dispatch, "_lf", return_value=_FakeLf()):
        single_dispatch.dispatch_launch_one_lane(
            args,
            ob=_FakeOb(),
            ctx=ctx,
            reg_path=None,
            reservation_token="",
            effective_repo_root_one=tmp_path,
            budget_ops_dir=tmp_path / ".ops",
        )
    return captured["cold_start_card"]


def test_dispatch_cold_start_card_persists_sniper_fields(tmp_path: Path) -> None:
    wt_dir = tmp_path / "wt-6126"
    wt_dir.mkdir()
    card = _run_dispatch(
        tmp_path,
        is_sniper=True,
        sniper_files=["src/foo.py"],
        owned_globs=["src/foo.py", "tests/test_foo.py"],
        sniper_worktree={"worktree_path": str(wt_dir), "branch": "feat/6126-sniper"},
    )
    assert card["sniper"] is True
    assert card["sniper_files"] == ["src/foo.py"]
    assert card["owned_globs"] == ["src/foo.py", "tests/test_foo.py"]
    assert card["worktree_path"] == str(wt_dir)
    assert card["branch"] == "feat/6126-sniper"


def test_dispatch_cold_start_card_omits_sniper_for_non_sniper(tmp_path: Path) -> None:
    card = _run_dispatch(
        tmp_path,
        is_sniper=False,
        sniper_files=[],
        owned_globs=[],
        sniper_worktree=None,
    )
    assert "sniper" not in card
    assert "sniper_files" not in card
    assert "owned_globs" not in card
    assert "worktree_path" not in card
    assert "branch" not in card


def _make_l2_edit_ctx(
    ws_root: Path,
    target_path: Path,
    *,
    payload_extra: dict[str, Any] | None = None,
) -> GuardContext:
    payload: dict[str, Any] = {
        "cwd": str(ws_root),
        "conversationId": "conv-l2-6126",
        **(payload_extra or {}),
    }
    topo: dict[str, Any] = {
        "l2_direct_edit_soft_limit": 0,
        "l2_enforce_mode": "strict",
        "allowed_coordinator_edit_globs": [],
    }
    return GuardContext(
        harness="antigravity",
        tool_name="edit_file",
        args={"Path": str(target_path)},
        payload=payload,
        ws_root=ws_root,
        topo=topo,
        level="L2",
        l2_mode="strict",
        law_val="adaptive",
        forbid_edit_levels={"L0", "L1"},
        is_direct_edit=True,
        extracted_targets=[str(target_path)],
        sniper_max_files=10,
        velocity_tier="S" if payload.get("sniper") is True else "L",
        active_leases=[],
        lease_error=None,
    )


def test_sniper_l2_allows_declared_file_with_soft_limit_zero(tmp_path: Path) -> None:
    target = tmp_path / "src" / "allowed.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")
    ctx = _make_l2_edit_ctx(
        tmp_path,
        target,
        payload_extra={"sniper": True, "sniper_files": ["src/allowed.py"]},
    )
    with patch("hooks.guards.l2_delegation._modify_l2_state", return_value=(True, None)):
        resp = check_edits_swarm_and_l2_delegation(ctx)
    assert resp is not None
    assert resp.get("decision") == "allow"


def test_sniper_l2_blocks_undeclared_file(tmp_path: Path) -> None:
    target = tmp_path / "src" / "other.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")
    ctx = _make_l2_edit_ctx(
        tmp_path,
        target,
        payload_extra={"sniper": True, "sniper_files": ["src/allowed.py"]},
    )
    resp = check_edits_swarm_and_l2_delegation(ctx)
    assert resp is not None
    assert resp.get("decision") == "deny"
    assert "not in declared sniper_files" in str(resp.get("reason", ""))


def test_normal_non_sniper_l2_blocked_at_soft_limit_zero(tmp_path: Path) -> None:
    target = tmp_path / "src" / "allowed.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")
    ctx = _make_l2_edit_ctx(tmp_path, target, payload_extra={"sniper": False})
    resp = check_edits_swarm_and_l2_delegation(ctx)
    assert resp is not None
    assert resp.get("decision") == "deny"


def test_sniper_l2_with_empty_sniper_files_fails_closed(tmp_path: Path) -> None:
    target = tmp_path / "src" / "allowed.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")
    ctx = _make_l2_edit_ctx(
        tmp_path,
        target,
        payload_extra={"sniper": True, "sniper_files": []},
    )
    resp = check_edits_swarm_and_l2_delegation(ctx)
    assert resp is not None
    assert resp.get("decision") == "deny"
    assert "missing/empty declared sniper_files" in str(resp.get("reason", ""))
