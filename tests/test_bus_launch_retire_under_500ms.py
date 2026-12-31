"""Deterministic latency and durability regression tests for bus launch/retire hot paths."""
from __future__ import annotations

import argparse
import json
import pathlib
import time
from contextlib import nullcontext
from typing import Any

from fractalpus.bus.launch_cells import single_reserve
from fractalpus.bus.retire_cells import cards, targets
from fractalpus.bus.self_cleaning_lease import LeaseManager


def _write_json(path: pathlib.Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def test_archive_retired_card_files_dedups_and_avoids_double_lease_lookup(
    tmp_path: pathlib.Path,
    monkeypatch: Any,
) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    active_dir = shifts_dir / "active"
    cids = [f"cid-{i}" for i in range(12)]
    for cid in cids:
        _write_json(
            active_dir / f"{cid}.json",
            {"conversation_id": cid, "status": "completed", "active": True},
        )

    get_lease_calls: list[str] = []
    has_active_calls: list[str] = []
    orig_get_lease = LeaseManager.get_lease
    orig_has_active = LeaseManager.has_active_lease

    def spy_get_lease(self: LeaseManager, cid: str) -> Any:
        get_lease_calls.append(cid)
        return orig_get_lease(self, cid)

    def spy_has_active(self: LeaseManager, cid: str) -> bool:
        has_active_calls.append(cid)
        return orig_has_active(self, cid)

    monkeypatch.setattr(LeaseManager, "get_lease", spy_get_lease)
    monkeypatch.setattr(LeaseManager, "has_active_lease", spy_has_active)

    # Pass duplicates intentionally to verify deduplication.
    batch = cids + cids[:6]
    t0 = time.perf_counter()
    moved = cards._archive_retired_card_files(
        shifts_dir,
        batch,
        ops_dir=ops_dir,
        retired_fields={"retired_reason": "vz2_test"},
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(moved) == len(cids)
    assert has_active_calls == []
    assert len(get_lease_calls) == len(cids)
    assert elapsed_ms < 500.0

    for cid in cids:
        assert not (active_dir / f"{cid}.json").exists()
        archived = shifts_dir / "archive" / f"{cid}.json"
        assert archived.is_file()
        data = json.loads(archived.read_text(encoding="utf-8"))
        assert data["retired"] is True
        assert data["active"] is False
        assert data["retired_reason"] == "vz2_test"


def test_discover_live_descendants_for_retire_under_500ms(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    active_dir = shifts_dir / "active"
    _write_json(active_dir / "root.json", {"conversation_id": "root", "level": "L1"})
    for i in range(15):
        _write_json(
            active_dir / f"child-{i}.json",
            {
                "conversation_id": f"child-{i}",
                "parent_cid": "root",
                "level": "L2",
                "title": f"[L2] Child {i}",
                "tags": ["level:L2", "vz2"],
            },
        )
    # Protected L0 descendant must be skipped.
    _write_json(
        active_dir / "protected-l0.json",
        {
            "conversation_id": "protected-l0",
            "parent_cid": "root",
            "level": "L0",
            "title": "[L0] Root",
        },
    )

    def fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert method == "ListConversations"
        assert payload == {"includeArchived": False}
        return {
            "conversations": [
                {
                    "conversationId": "cs-grandchild",
                    "parentConversationId": "child-0",
                    "annotations": {"title": "[L3] Grandchild", "tags": ["level:L3"]},
                },
                {
                    "conversationId": "cs-archived",
                    "parentConversationId": "child-1",
                    "annotations": {"title": "[L3] Old", "archived": True},
                },
            ]
        }

    t0 = time.perf_counter()
    found = targets.discover_live_descendants_for_retire(
        "root",
        shifts_dir=shifts_dir,
        call_cs_fn=fake_cs,
        exclude_cids={"child-14"},
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    found_ids = {item["conversation_id"] for item in found}
    assert "child-0" in found_ids
    assert "cs-grandchild" in found_ids
    assert "child-14" not in found_ids
    assert "protected-l0" not in found_ids
    assert "cs-archived" not in found_ids
    assert elapsed_ms < 500.0


def test_reserve_launch_one_registry_durable_and_under_500ms(
    tmp_path: pathlib.Path,
    monkeypatch: Any,
) -> None:
    reg_path = tmp_path / "registry.json"
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    class _FakeLaunchFacade:
        @staticmethod
        def _record_launch_capability_events(*_args: Any, **_kwargs: Any) -> None:
            return None

        @staticmethod
        def _enforce_plan_contract_gate(*_args: Any, **_kwargs: Any) -> None:
            return None

    monkeypatch.setattr(single_reserve, "_lf", lambda: _FakeLaunchFacade())

    class _FakeOB:
        @staticmethod
        def _manifest_file_lock(_path: pathlib.Path) -> Any:
            return nullcontext()

        @staticmethod
        def _safe_list(val: Any) -> list[Any]:
            return list(val) if isinstance(val, list) else []

        @staticmethod
        def _prune_expired_reservations(convs: list[Any], now: Any = None) -> list[Any]:
            del now
            return list(convs)

        @staticmethod
        def _validate_reservation_conflicts(*_args: Any, **_kwargs: Any) -> None:
            return None

        @staticmethod
        def _make_reservation_record(**kwargs: Any) -> dict[str, Any]:
            return {
                "slot": kwargs["slot"],
                "owned_globs": list(kwargs["owned_globs"]),
                "ticket_issue": kwargs["ticket_issue"],
                "level": kwargs["level"],
                "reservation_token": "tok-vz2-1",
                "status": "reserved",
            }

        @staticmethod
        def _atomic_write_json(path: pathlib.Path, payload: dict[str, Any]) -> None:
            _write_json(path, payload)

    args = argparse.Namespace(
        registry_json=str(reg_path),
        slot="vz2-slot",
        allow_glob_overlap=False,
        wave_id="vz2",
        plan_contract=None,
        read_only=None,
        red_handoff=False,
        touches_architecture=False,
    )
    ctx = {
        "proj_id": "proj-vz2",
        "out_dir": out_dir,
        "pcp_level": "L3",
        "pcp_role": "builder",
        "owned_globs": ["fractalpus/bus/retire_cells/cards.py"],
        "raw_issue": 7139,
        "epic_val": 7134,
        "pcp_parent": "parent-cid",
        "parent_issue_val": 7134,
        "resolved_cwd": tmp_path,
        "lane_pool_plan": None,
    }

    t0 = time.perf_counter()
    returned_reg, token, _repo_root, _ops_dir = single_reserve.reserve_launch_one_registry(
        args,
        ob=_FakeOB(),
        ctx=ctx,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert returned_reg == reg_path.resolve()
    assert token == "tok-vz2-1"
    assert elapsed_ms < 500.0
    saved = json.loads(reg_path.read_text(encoding="utf-8"))
    assert saved["project_id"] == "proj-vz2"
    assert len(saved["conversations"]) == 1
    assert saved["conversations"][0]["reservation_token"] == "tok-vz2-1"
