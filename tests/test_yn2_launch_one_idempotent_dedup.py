"""Behavioral regression tests for YN-2 (#7630): idempotent bus launch-one reservation & RPC dedup."""
from __future__ import annotations

import argparse
import contextlib
import json
import pathlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.bus.launch_cells import single_dispatch, single_reserve


class _FakeLedger:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeOb:
    def __init__(self, *, conversations_from_rpc: list[dict[str, Any]] | None = None) -> None:
        self.conversations_from_rpc = list(conversations_from_rpc or [])
        self.removed_tokens: list[str] = []
        self.committed_records: list[dict[str, Any]] = []
        self.finalized_budgets: list[dict[str, Any]] = []
        self.validate_calls = 0

    @contextlib.contextmanager
    def _manifest_file_lock(self, _path: pathlib.Path) -> Any:
        yield

    def _safe_list(self, value: Any) -> list[Any]:
        return list(value) if isinstance(value, list) else []

    def _prune_expired_reservations(self, convs: list[Any], *, now: Any) -> list[Any]:
        return [c for c in convs if isinstance(c, dict)]

    def _validate_reservation_conflicts(
        self,
        existing: list[dict[str, Any]],
        candidates: list[dict[str, Any]],
        *,
        allow_overlap: bool,
        reject_same_slot: bool,
        now: Any,
    ) -> None:
        self.validate_calls += 1
        for cand in candidates:
            for item in existing:
                if reject_same_slot and str(item.get("slot") or "") == str(cand.get("slot") or ""):
                    raise ValueError(f"slot conflict: {cand.get('slot')}")

    def _make_reservation_record(
        self,
        *,
        slot: str,
        owned_globs: list[str],
        ticket_issue: str,
        level: str,
        parent_conversation_id: str,
        parent_issue: str,
        output_dir: str,
        done_sentinel: str,
        now: Any,
    ) -> dict[str, Any]:
        return {
            "status": "reserving",
            "slot": slot,
            "owned_globs": list(owned_globs),
            "ticket_issue": ticket_issue,
            "level": level,
            "parent_conversation_id": parent_conversation_id,
            "parent_issue": parent_issue,
            "output_dir": output_dir,
            "done_sentinel": done_sentinel,
            "reservation_token": f"tok-{slot}-{ticket_issue}",
        }

    def _atomic_write_json(self, path: pathlib.Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def _commit_reservation_record_locked(
        self,
        reg_path: pathlib.Path,
        *,
        proj_id: str,
        slot: str,
        reservation_token: str,
        rec: dict[str, Any],
    ) -> None:
        self.committed_records.append(dict(rec))
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        for idx, item in enumerate(reg.get("conversations", [])):
            if item.get("reservation_token") == reservation_token:
                merged = dict(item)
                merged.update(rec)
                reg["conversations"][idx] = merged
                break
        reg_path.write_text(json.dumps(reg), encoding="utf-8")

    def _remove_reservation_by_token_locked(self, reg_path: pathlib.Path, token: str) -> None:
        self.removed_tokens.append(token)
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        reg["conversations"] = [
            c for c in reg.get("conversations", []) if c.get("reservation_token") != token
        ]
        reg_path.write_text(json.dumps(reg), encoding="utf-8")

    def get_budget_ledger(self, _ops_dir: pathlib.Path) -> _FakeLedger:
        return _FakeLedger()

    def normalize_task_family(self, _epic_val: Any) -> str:
        return "feature"

    def _make_stigmergic_bridge(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def _is_budget_or_leakage_error(self, _exc: BaseException) -> bool:
        return False

    def budget_reserve_launch(self, _slot: str, **_kwargs: Any) -> tuple[None, Any]:
        return None, SimpleNamespace(reservation_id="bres-1")

    def budget_finalize_launch(self, _ledger: Any, _handle: Any, *, ok: bool, reason: str) -> None:
        self.finalized_budgets.append({"ok": ok, "reason": reason})

    def list_conversations(self, project_id: str = "") -> list[dict[str, Any]]:
        return list(self.conversations_from_rpc)


def _make_args(reg_path: pathlib.Path, *, slot: str = "yn2-slot", title: str = "[L3] YN-2") -> argparse.Namespace:
    return argparse.Namespace(
        registry_json=str(reg_path),
        slot=slot,
        title=title,
        allow_glob_overlap=False,
        wave_id="",
        read_only=None,
        plan_contract=None,
        red_handoff=False,
        touches_architecture=False,
        use_jev=False,
        force_jev=False,
        no_jev=True,
        squad_id="",
        overlay=None,
        hat_ids=(),
        specialist_id="",
        no_auto_overlay=True,
        project_id="proj-1",
        shifts_dir="",
        no_central_index=True,
        allow_l0_model=False,
    )


def _make_ctx(tmp_path: pathlib.Path, *, issue: str = "7630") -> dict[str, Any]:
    return {
        "proj_id": "proj-1",
        "out_dir": tmp_path / "out",
        "brief_text": "test brief",
        "tags": [],
        "norm_bus_lvl": "l3",
        "pcp_level": "L3",
        "pcp_role": "builder",
        "is_coord_one": False,
        "is_sniper": False,
        "sniper_files": [],
        "owned_globs": ["fractalpus/bus/launch_cells/single_reserve.py"],
        "raw_issue": issue,
        "epic_val": "7627",
        "is_no_gh": False,
        "pcp_parent": "parent-cid-1",
        "parent_issue_val": "7627",
        "resolved_model": "gemini-helium-medium",
        "launch_dispatch_policy": {},
        "l0_goal_meta": None,
        "raw_goal_arg": False,
        "resolved_cwd": tmp_path,
        "lane_pool_plan": None,
        "worktree_pool_meta": None,
        "handoff_from_cid": "",
        "handoff_synthesis_summary": None,
    }


def _make_fake_lf(*, dispatch_side_effect: Any = None) -> SimpleNamespace:
    def _run_pre_dispatch_stages_parallel(stages: dict[str, Any], *, fatal_predicate: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        out = {k: fn() for k, fn in stages.items()}
        return out, {}

    def _bind_pre_dispatch_context(_ob: Any, *, prompt_text: str, **_kwargs: Any) -> tuple[str, dict[str, Any], None, str]:
        return prompt_text, {}, None, ""

    def _dispatch_lane(*_args: Any, **_kwargs: Any) -> tuple[dict[str, Any], str]:
        if dispatch_side_effect is not None:
            raise dispatch_side_effect
        return {"id": "conv-fresh-1"}, "gemini-helium-medium"

    return SimpleNamespace(
        _record_launch_capability_events=lambda *_a, **_k: None,
        _enforce_plan_contract_gate=lambda *_a, **_k: None,
        _run_pre_dispatch_stages_parallel=_run_pre_dispatch_stages_parallel,
        _bind_pre_dispatch_context=_bind_pre_dispatch_context,
        _dispatch_lane=_dispatch_lane,
        _emit_bus_decision_effect=lambda *_a, **_k: None,
        apply_l0_goal_prompt=lambda p, **_k: (p, {}),
    )


def test_reserve_idempotent_same_slot_and_issue_and_conflict_on_diff_issue(tmp_path: pathlib.Path) -> None:
    reg_path = tmp_path / "registry.json"
    ob = _FakeOb()
    fake_lf = _make_fake_lf()
    args = _make_args(reg_path)
    ctx = _make_ctx(tmp_path, issue="7630")

    with patch.object(single_reserve, "_lf", return_value=fake_lf):
        _, tok1, _, _ = single_reserve.reserve_launch_one_registry(args, ob=ob, ctx=ctx)
        _, tok2, _, _ = single_reserve.reserve_launch_one_registry(args, ob=ob, ctx=ctx)

    assert tok1 == tok2 == "tok-yn2-slot-7630"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    assert len(reg["conversations"]) == 1

    # Different ticket_issue on the same slot must still raise conflict.
    diff_ctx = _make_ctx(tmp_path, issue="9999")
    with patch.object(single_reserve, "_lf", return_value=fake_lf), pytest.raises(ValueError, match="slot conflict"):
        single_reserve.reserve_launch_one_registry(args, ob=ob, ctx=diff_ctx)


def test_dispatch_short_circuits_existing_created_record(tmp_path: pathlib.Path) -> None:
    reg_path = tmp_path / "registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "project_id": "proj-1",
                "conversations": [
                    {
                        "status": "launched",
                        "slot": "yn2-slot",
                        "ticket_issue": "7630",
                        "conversation_id": "conv-existing-7630",
                        "model": "gemini-helium-medium",
                        "launch_utc": "2026-12-31T00:00:00Z",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ob = _FakeOb()
    fake_lf = _make_fake_lf(dispatch_side_effect=AssertionError("should not dispatch"))
    args = _make_args(reg_path)
    ctx = _make_ctx(tmp_path, issue="7630")

    with patch.object(single_dispatch, "_lf", return_value=fake_lf):
        result = single_dispatch.dispatch_launch_one_lane(
            args,
            ob=ob,
            ctx=ctx,
            reg_path=reg_path,
            reservation_token="",
            effective_repo_root_one=tmp_path,
            budget_ops_dir=tmp_path / ".ops",
        )

    assert result["cid"] == "conv-existing-7630"
    assert result["deduplicated"] is True


def test_dispatch_post_exit1_recovers_created_conversation_via_rpc(tmp_path: pathlib.Path) -> None:
    reg_path = tmp_path / "registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "project_id": "proj-1",
                "conversations": [
                    {
                        "status": "reserving",
                        "slot": "yn2-slot",
                        "ticket_issue": "7630",
                        "reservation_token": "tok-1",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ob = _FakeOb(
        conversations_from_rpc=[
            {"id": "conv-rpc-recovered-1", "project_id": "proj-1", "title": "[L3] YN-2"}
        ]
    )
    fake_lf = _make_fake_lf(dispatch_side_effect=RuntimeError("transient exit-1"))
    args = _make_args(reg_path)
    ctx = _make_ctx(tmp_path, issue="7630")

    with (
        patch.object(single_dispatch, "_lf", return_value=fake_lf),
        pytest.raises(RuntimeError, match="transient exit-1"),
    ):
        single_dispatch.dispatch_launch_one_lane(
            args,
            ob=ob,
            ctx=ctx,
            reg_path=reg_path,
            reservation_token="tok-1",
            effective_repo_root_one=tmp_path,
            budget_ops_dir=tmp_path / ".ops",
        )

    assert ob.removed_tokens == []
    assert ob.finalized_budgets == []
    assert len(ob.committed_records) == 1
    assert ob.committed_records[0]["status"] == "failed_post_create"
    assert ob.committed_records[0]["conversation_id"] == "conv-rpc-recovered-1"


def test_dispatch_genuine_pre_create_failure_cleans_up_without_fake_cid(tmp_path: pathlib.Path) -> None:
    reg_path = tmp_path / "registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "project_id": "proj-1",
                "conversations": [
                    {
                        "status": "reserving",
                        "slot": "yn2-slot",
                        "ticket_issue": "7630",
                        "reservation_token": "tok-2",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ob = _FakeOb(conversations_from_rpc=[])
    fake_lf = _make_fake_lf(dispatch_side_effect=RuntimeError("pre-create failure"))
    args = _make_args(reg_path)
    ctx = _make_ctx(tmp_path, issue="7630")

    with (
        patch.object(single_dispatch, "_lf", return_value=fake_lf),
        pytest.raises(RuntimeError, match="pre-create failure"),
    ):
        single_dispatch.dispatch_launch_one_lane(
            args,
            ob=ob,
            ctx=ctx,
            reg_path=reg_path,
            reservation_token="tok-2",
            effective_repo_root_one=tmp_path,
            budget_ops_dir=tmp_path / ".ops",
        )

    assert ob.committed_records == []
    assert ob.removed_tokens == ["tok-2"]
    assert ob.finalized_budgets == [{"ok": False, "reason": "pre-create failure"}]
