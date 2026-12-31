"""Tests for bus tidy live @role directory guard and canonical exec_receipts."""
from __future__ import annotations

import json
import pathlib
import types

from fractalpus.bus import tidy
from fractalpus.bus.launch_cells.telemetry import record_worktree_forge_receipt
from fractalpus.bus.retire import _run_retire_smartscript_and_s2_hooks


def _make_fake_org_bus(conversations: list[dict], calls: list[tuple[str, dict]]):
    def _call_cs(method: str, payload: dict):
        calls.append((method, payload))
        if method == "ListConversations":
            return {"conversations": list(conversations)}
        if method == "UpdateConversation":
            return {"ok": True}
        return {}

    return types.SimpleNamespace(call_cs=_call_cs)


def _setup_workspace_with_cards(tmp_path: pathlib.Path, *, include_directory: bool = True, corrupt_dir: bool = False):
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    cos_cid = "cid-cos-2-active"
    worker_cid = "cid-worker-done"

    (shifts_dir / "cos2.json").write_text(
        json.dumps(
            {
                "conversation_id": cos_cid,
                "level": "L1",
                "role": "@cos-2",
                "status": "DONE",
                "title": "[L1] @cos-2 Chief of Staff",
                "tags": ["fractalpus", "l1", "cos-2"],
            }
        ),
        encoding="utf-8",
    )
    (shifts_dir / "worker.json").write_text(
        json.dumps(
            {
                "conversation_id": worker_cid,
                "level": "L3",
                "status": "DONE",
                "title": "[L3] worker completed",
                "tags": ["fractalpus", "l3", "worker"],
            }
        ),
        encoding="utf-8",
    )

    if include_directory:
        dir_path = ops_dir / "bus_directory.json"
        if corrupt_dir:
            dir_path.write_text("{not valid json", encoding="utf-8")
        else:
            dir_path.write_text(
                json.dumps(
                    {
                        "roles": {
                            "@cos-2": {
                                "conversation_id": cos_cid,
                                "status": "active",
                                "level": "L1",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

    convs = [
        {
            "conversationId": cos_cid,
            "runState": "IDLE",
            "title": "[L1] @cos-2 Chief of Staff",
            "tags": ["fractalpus", "l1", "cos-2"],
            "workspacePath": str(tmp_path),
            "annotations": {"pinned": True, "archived": False},
        },
        {
            "conversationId": worker_cid,
            "runState": "IDLE",
            "title": "[L3] worker completed",
            "tags": ["fractalpus", "l3", "worker"],
            "workspacePath": str(tmp_path),
            "annotations": {"pinned": False, "archived": False},
        },
    ]
    return shifts_dir, cos_cid, worker_cid, convs


def test_tidy_archive_done_protects_active_role_in_directory_dry_and_live(tmp_path: pathlib.Path, monkeypatch):
    shifts_dir, cos_cid, worker_cid, convs = _setup_workspace_with_cards(tmp_path)

    # dry_run=True
    calls_dry: list[tuple[str, dict]] = []
    monkeypatch.setattr(tidy, "resolve_org_bus", lambda _mod=None: _make_fake_org_bus(convs, calls_dry))
    res_dry = tidy.tidy_bus_sidebar(
        archive_done=True,
        unpin_non_l0=False,
        dry_run=True,
        shifts_dir=shifts_dir,
        repo_root=str(tmp_path),
    )
    assert cos_cid in res_dry["skipped_protected"]
    assert all(item["conversation_id"] != cos_cid for item in res_dry["would_archive"])
    assert any(item["conversation_id"] == worker_cid for item in res_dry["would_archive"])
    assert all(method != "UpdateConversation" for method, _ in calls_dry)

    # dry_run=False
    calls_live: list[tuple[str, dict]] = []
    monkeypatch.setattr(tidy, "resolve_org_bus", lambda _mod=None: _make_fake_org_bus(convs, calls_live))
    res_live = tidy.tidy_bus_sidebar(
        archive_done=True,
        unpin_non_l0=False,
        dry_run=False,
        shifts_dir=shifts_dir,
        repo_root=str(tmp_path),
    )
    assert cos_cid in res_live["skipped_protected"]
    assert all(item["conversation_id"] != cos_cid for item in res_live["archived"])
    assert any(item["conversation_id"] == worker_cid for item in res_live["archived"])
    archived_call_cids = [
        payload.get("conversationId")
        for method, payload in calls_live
        if method == "UpdateConversation" and payload.get("annotations", {}).get("archived") is True
    ]
    assert cos_cid not in archived_call_cids
    assert worker_cid in archived_call_cids


def test_tidy_directory_guard_fails_safe_when_corrupt(tmp_path: pathlib.Path, monkeypatch):
    shifts_dir, _cos_cid, worker_cid, convs = _setup_workspace_with_cards(tmp_path, corrupt_dir=True)
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(tidy, "resolve_org_bus", lambda _mod=None: _make_fake_org_bus(convs, calls))
    res = tidy.tidy_bus_sidebar(
        archive_done=True,
        unpin_non_l0=False,
        dry_run=True,
        shifts_dir=shifts_dir,
        repo_root=str(tmp_path),
    )
    assert any(item["conversation_id"] == worker_cid for item in res["would_archive"])


def test_canonical_receipts_telemetry_and_retire(tmp_path: pathlib.Path):
    ops_dir = tmp_path / ".ops"

    # worktree-forge: dry_run=True must NOT emit success=True
    r_wf_dry = record_worktree_forge_receipt(ops_dir=ops_dir, dry_run=True, succeeded=True)
    assert r_wf_dry["skill_id"] == "worktree-forge"
    assert r_wf_dry["execution_id"].startswith("wf-")
    assert r_wf_dry["success"] is False
    assert r_wf_dry["execution_mode"] == "dry_run"
    assert r_wf_dry["provenance"] == "dry_run"
    assert r_wf_dry["tokens_saved_est"] == 0

    # worktree-forge: live succeeded=True
    r_wf_live = record_worktree_forge_receipt(ops_dir=ops_dir, dry_run=False, succeeded=True)
    assert r_wf_live["skill_id"] == "worktree-forge"
    assert r_wf_live["execution_id"] != r_wf_dry["execution_id"]
    assert r_wf_live["success"] is True
    assert r_wf_live["execution_mode"] == "live"
    assert r_wf_live["provenance"] == "live_execution"
    assert r_wf_live["tokens_saved_est"] > 0

    # retire-and-prune: dry_run=True must NOT emit success=True
    _run_retire_smartscript_and_s2_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=["cid-1"],
        dry_run=True,
    )
    # retire-and-prune: live empty retired_cids must NOT emit success=True
    _run_retire_smartscript_and_s2_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=[],
        dry_run=False,
    )
    # retire-and-prune: live non-empty retired_cids emits success=True
    _run_retire_smartscript_and_s2_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=["cid-2"],
        dry_run=False,
    )

    lines = (ops_dir / "smartscripts" / "exec_receipts.jsonl").read_text(encoding="utf-8").splitlines()
    recs = [json.loads(line) for line in lines]
    rp_recs = [r for r in recs if r.get("skill_id") == "retire-and-prune"]
    assert len(rp_recs) == 3

    assert rp_recs[0]["execution_id"].startswith("rp-")
    assert rp_recs[0]["success"] is False
    assert rp_recs[0]["execution_mode"] == "dry_run"
    assert rp_recs[0]["provenance"] == "dry_run"
    assert rp_recs[0]["tokens_saved_est"] == 0

    assert rp_recs[1]["success"] is False
    assert rp_recs[1]["execution_mode"] == "live"
    assert rp_recs[1]["tokens_saved_est"] == 0

    assert rp_recs[2]["success"] is True
    assert rp_recs[2]["execution_mode"] == "live"
    assert rp_recs[2]["provenance"] == "live_execution"
    assert rp_recs[2]["tokens_saved_est"] > 0
