"""Deterministic tests for W26A Bus DX deliverables (Bugs #1-#3 and Feature #4)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import org_bus  # noqa: E402
import org_bus_supervisor  # noqa: E402


def _clear_org_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_CONVERSATION_ID",
    ):
        monkeypatch.delenv(key, raising=False)


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _setup_repo(tmp_path: Path, *, shifts_dir: Path | None = None) -> Path:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    cfg: dict[str, Any] = {"project_id": "proj-w26a", "antigravity_project_id": "proj-w26a"}
    if shifts_dir is not None:
        cfg["shifts_dir"] = str(shifts_dir)
    _write_json(ops / "fractalpus.json", cfg)
    return repo


def _run_bus(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", ["org_bus.py", *argv])
    return org_bus.main()


def _mock_launch_deps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    created_cids: list[str] | None = None,
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    cid_iter = iter(created_cids or ["cid-new-1", "cid-new-2", "cid-new-3"])

    def _fake_create_full_conversation(**kwargs: Any) -> tuple[dict[str, Any], str]:
        cid = next(cid_iter, f"cid-new-{len(calls) + 1}")
        calls.append({"fn": "create_full_conversation", "cid": cid, **kwargs})
        return ({"id": cid, "conversation_id": cid, "title": kwargs.get("title", "")}, str(kwargs.get("model") or "gemini-helium-low"))

    monkeypatch.setattr(org_bus, "create_full_conversation", _fake_create_full_conversation)
    monkeypatch.setattr(org_bus, "_enforce_gh_issue_binding", lambda **kwargs: None)
    monkeypatch.setattr(org_bus, "_enforce_peer_swarm_fairness", lambda **kwargs: None)
    monkeypatch.setattr(org_bus, "route_model_for_role", lambda *a, **kw: "gemini-helium-low")
    return calls


# ---------------------------------------------------------------------------
# Bug #1: cmd_launch / manifest validation & launch --help
# ---------------------------------------------------------------------------


def test_launch_unknown_top_level_key_slots_fails_exit_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = _setup_repo(tmp_path)
    manifest = _write_json(
        tmp_path / "manifest.json",
        {"project_id": "proj-w26a", "slots": [{"slot": "l3-a"}]},
    )

    rc = _run_bus(monkeypatch, ["launch", "--manifest", str(manifest), "--repo-root", str(repo)])
    captured = capsys.readouterr()

    assert rc == 2
    err_payload = json.loads(captured.err.strip().splitlines()[-1])
    assert "Did you mean 'conversations' instead of 'slots'?" in json.dumps(err_payload)


def test_launch_missing_or_empty_conversations_fails_exit_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = _setup_repo(tmp_path)

    missing_manifest = _write_json(tmp_path / "missing.json", {"project_id": "proj-w26a"})
    rc_missing = _run_bus(monkeypatch, ["launch", "--manifest", str(missing_manifest), "--repo-root", str(repo)])
    assert rc_missing == 2
    _ = capsys.readouterr()

    empty_manifest = _write_json(
        tmp_path / "empty.json",
        {"project_id": "proj-w26a", "conversations": []},
    )
    rc_empty = _run_bus(monkeypatch, ["launch", "--manifest", str(empty_manifest), "--repo-root", str(repo)])
    assert rc_empty == 2
    err_payload = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert "error" in err_payload


def test_launch_unmatched_slot_launched_count_zero_fails_exit_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = _setup_repo(tmp_path)
    _mock_launch_deps(monkeypatch)
    brief = tmp_path / "brief.md"
    brief.write_text("Do work", encoding="utf-8")

    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "project_id": "proj-w26a",
            "conversations": [
                {
                    "slot": "l3-alpha",
                    "title": "Alpha",
                    "brief_path": str(brief),
                    "no_gh_issue": True,
                }
            ],
        },
    )

    rc = _run_bus(
        monkeypatch,
        ["launch", "--manifest", str(manifest), "--repo-root", str(repo), "--slot", "l3-missing"],
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert "launched_count" in captured.err or "error" in captured.err


def test_launch_idempotent_rerun_already_launched_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = _setup_repo(tmp_path)
    calls = _mock_launch_deps(monkeypatch, created_cids=["cid-alpha-1"])
    brief = tmp_path / "brief.md"
    brief.write_text("Do work", encoding="utf-8")

    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "project_id": "proj-w26a",
            "conversations": [
                {
                    "slot": "l3-alpha",
                    "title": "Alpha",
                    "brief_path": str(brief),
                    "no_gh_issue": True,
                }
            ],
        },
    )

    rc1 = _run_bus(monkeypatch, ["launch", "--manifest", str(manifest), "--repo-root", str(repo)])
    out1 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc1 == 0
    assert out1["launched_count"] == 1
    assert len(calls) == 1

    # Re-running the same already-launched manifest should be idempotent (0 new launches, exit 0)
    rc2 = _run_bus(monkeypatch, ["launch", "--manifest", str(manifest), "--repo-root", str(repo)])
    out2 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc2 == 0
    assert out2["launched_count"] == 0
    assert len(calls) == 1


def test_launch_help_shows_manifest_json_snippet(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        _run_bus(monkeypatch, ["launch", "--help"])
    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "conversations" in help_text
    assert "{" in help_text


# ---------------------------------------------------------------------------
# Bug #2: Multi-dir shift card discovery, stamping, and --all-completed
# ---------------------------------------------------------------------------


def test_multi_dir_shift_card_discovery_and_retire_stamps_all_cards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    configured_shifts = tmp_path / "configured_shifts"
    repo = _setup_repo(tmp_path, shifts_dir=configured_shifts)
    cid = "11111111-1111-4111-8111-111111111111"

    repo_cid_card = _write_json(
        repo / ".ops" / "shifts" / f"{cid}.json",
        {"conversation_id": cid, "slot": "l3-worker", "title": "Worker"},
    )
    repo_pcp_card = _write_json(
        repo / ".ops" / "shifts" / "l3-worker" / "pcp_card.json",
        {"conversation_id": cid, "slot": "l3-worker", "title": "Worker"},
    )
    cfg_cid_card = _write_json(
        configured_shifts / f"{cid}.json",
        {"conversation_id": cid, "slot": "l3-worker", "title": "Worker"},
    )

    discovered = org_bus_supervisor._discover_card_paths_for_cid(
        cid,
        shifts_dir=str(configured_shifts),
        repo_root=str(repo),
    )
    discovered_paths = {p.resolve() for p, _ in discovered}
    assert repo_cid_card.resolve() in discovered_paths
    assert repo_pcp_card.resolve() in discovered_paths
    assert cfg_cid_card.resolve() in discovered_paths

    rpc_calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_cs(method: str, params: dict[str, Any]) -> dict[str, Any]:
        rpc_calls.append((method, params))
        if method == "GetConversation":
            return {"title": "Worker", "pinned": True}
        return {}

    result = org_bus_supervisor.retire_conversation_tree(
        cid,
        archive=True,
        recursive=False,
        shifts_dir=str(configured_shifts),
        repo_root=str(repo),
        call_cs_fn=_fake_cs,
    )

    assert result["retired"] == cid
    assert result["archived"] is True
    for card_path in (repo_cid_card, repo_pcp_card, cfg_cid_card):
        data = json.loads(card_path.read_text(encoding="utf-8"))
        assert data.get("retired") is True
        assert data.get("archived") is True


def test_retire_all_completed_and_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = _setup_repo(tmp_path)
    shifts_dir = repo / ".ops" / "shifts"

    cid_done = "22222222-2222-4222-8222-222222222222"
    cid_ended = "33333333-3333-4333-8333-333333333333"
    cid_active = "44444444-4444-4444-8444-444444444444"
    cid_already_retired = "55555555-5555-4555-8555-555555555555"

    out_done = shifts_dir / "slot-done"
    out_done.mkdir(parents=True, exist_ok=True)
    deliverable = out_done / "deliverable.md"
    deliverable.write_text("ok\n", encoding="utf-8")
    _write_json(
        out_done / "DONE.json",
        {
            "status": "completed",
            "conversation_id": cid_done,
            "slot": "slot-done",
            "deliverable_path": str(deliverable),
            "completed_utc": "2026-12-21T00:00:00Z",
            "summary": "ok",
        },
    )
    _write_json(
        shifts_dir / f"{cid_done}.json",
        {
            "conversation_id": cid_done,
            "slot": "slot-done",
            "output_dir": str(out_done),
            "done_sentinel": str(out_done / "DONE.json"),
            "title": "Done",
        },
    )
    _write_json(
        shifts_dir / f"{cid_ended}.json",
        {"conversation_id": cid_ended, "slot": "slot-ended", "title": "[SHIFT-ENDED] Ended"},
    )
    _write_json(
        shifts_dir / f"{cid_active}.json",
        {"conversation_id": cid_active, "slot": "slot-active", "title": "Still Running"},
    )
    _write_json(
        shifts_dir / f"{cid_already_retired}.json",
        {
            "conversation_id": cid_already_retired,
            "slot": "slot-retired",
            "title": "[SHIFT-ENDED] Old",
            "retired": True,
        },
    )

    retired_calls: list[str] = []

    def _fake_retire_tree(cid: str, **kwargs: Any) -> dict[str, Any]:
        retired_calls.append(cid)
        return {"retired": cid, "archived": True, "cards_updated": []}

    monkeypatch.setattr(org_bus, "retire_conversation_tree", _fake_retire_tree)

    # Dry-run should not call retire_conversation_tree
    rc_dry = _run_bus(
        monkeypatch,
        ["retire", "--all-completed", "--dry-run", "--repo-root", str(repo), "--shifts-dir", str(shifts_dir)],
    )
    dry_out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc_dry == 0
    assert dry_out["dry_run"] is True
    assert retired_calls == []

    # Real run retires cid_done and cid_ended, skipping cid_active and cid_already_retired
    rc_real = _run_bus(
        monkeypatch,
        ["retire", "--all-completed", "--repo-root", str(repo), "--shifts-dir", str(shifts_dir)],
    )
    real_out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc_real == 0
    assert set(retired_calls) == {cid_done, cid_ended}
    assert real_out["retired_count"] == 2


# ---------------------------------------------------------------------------
# Bug #3: bus retire --slot <name>
# ---------------------------------------------------------------------------


def test_retire_by_slot_resolves_cid_and_retires(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = _setup_repo(tmp_path)
    shifts_dir = repo / ".ops" / "shifts"
    cid = "66666666-6666-4666-8666-666666666666"
    _write_json(
        shifts_dir / f"{cid}.json",
        {"conversation_id": cid, "slot": "l3-target", "title": "Target"},
    )

    retired_calls: list[str] = []
    monkeypatch.setattr(
        org_bus,
        "retire_conversation_tree",
        lambda c, **kw: (retired_calls.append(c), {"retired": c, "archived": True, "cards_updated": []})[1],
    )

    rc = _run_bus(
        monkeypatch,
        ["retire", "--slot", "l3-target", "--repo-root", str(repo), "--shifts-dir", str(shifts_dir)],
    )
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 0
    assert retired_calls == [cid]
    assert out["retired"] == cid


def test_retire_by_slot_fails_closed_on_zero_or_ambiguous_cids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = _setup_repo(tmp_path)
    shifts_dir = repo / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    # Zero matches -> exit 2
    rc_zero = _run_bus(
        monkeypatch,
        ["retire", "--slot", "nonexistent-slot", "--repo-root", str(repo), "--shifts-dir", str(shifts_dir)],
    )
    assert rc_zero == 2
    _ = capsys.readouterr()

    # Ambiguous multiple distinct unretired CIDs -> exit 2
    cid_a = "77777777-7777-4777-8777-777777777777"
    cid_b = "88888888-8888-4888-8888-888888888888"
    _write_json(shifts_dir / f"{cid_a}.json", {"conversation_id": cid_a, "slot": "dup-slot"})
    _write_json(shifts_dir / f"{cid_b}.json", {"conversation_id": cid_b, "slot": "dup-slot"})

    rc_ambig = _run_bus(
        monkeypatch,
        ["retire", "--slot", "dup-slot", "--repo-root", str(repo), "--shifts-dir", str(shifts_dir)],
    )
    assert rc_ambig == 2
    err_out = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert "error" in err_out


# ---------------------------------------------------------------------------
# Feature #4: launch-one --level L0 --retire-old-cid <cid>
# ---------------------------------------------------------------------------


def test_launch_one_l0_retire_old_cid_non_recursive_and_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = _setup_repo(tmp_path)
    _mock_launch_deps(monkeypatch, created_cids=["cid-l0-new"])
    brief = tmp_path / "l0_brief.md"
    brief.write_text("L0 shift", encoding="utf-8")

    retire_calls: list[dict[str, Any]] = []

    def _fake_retire_tree(cid: str, **kwargs: Any) -> dict[str, Any]:
        retire_calls.append({"cid": cid, **kwargs})
        return {"retired": cid, "archived": True, "cards_updated": []}

    monkeypatch.setattr(org_bus, "retire_conversation_tree", _fake_retire_tree)

    old_cid = "99999999-9999-4999-8999-999999999999"
    rc = _run_bus(
        monkeypatch,
        [
            "launch-one",
            "--slot",
            "l0-shift-2",
            "--title",
            "L0 Shift 2",
            "--level",
            "L0",
            "--brief-file",
            str(brief),
            "--repo-root",
            str(repo),
            "--no-gh-issue",
            "--retire-old-cid",
            old_cid,
        ],
    )
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    assert rc == 0
    assert len(retire_calls) == 1
    assert retire_calls[0]["cid"] == old_cid
    assert retire_calls[0]["archive"] is True
    assert retire_calls[0]["recursive"] is False
    assert "retired_previous_l0" in out
    assert old_cid in json.dumps(out["retired_previous_l0"])


def test_launch_one_l0_retire_old_cid_failsafe_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = _setup_repo(tmp_path)
    _mock_launch_deps(monkeypatch, created_cids=["cid-l0-new-2"])
    brief = tmp_path / "l0_brief.md"
    brief.write_text("L0 shift", encoding="utf-8")

    def _boom_retire(cid: str, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("RPC timeout retiring old L0")

    monkeypatch.setattr(org_bus, "retire_conversation_tree", _boom_retire)

    old_cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    rc = _run_bus(
        monkeypatch,
        [
            "launch-one",
            "--slot",
            "l0-shift-3",
            "--title",
            "L0 Shift 3",
            "--level",
            "L0",
            "--brief-file",
            str(brief),
            "--repo-root",
            str(repo),
            "--no-gh-issue",
            "--retire-old-cid",
            old_cid,
        ],
    )
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    assert rc == 0
    assert out["conversation_id"] == "cid-l0-new-2"
    assert "retired_previous_l0" in out
    assert "error" in out["retired_previous_l0"]
    assert "RPC timeout" in out["retired_previous_l0"]["error"]


# ---------------------------------------------------------------------------
# Regression tests
# ---------------------------------------------------------------------------


def test_rebind_children_multi_dir_shift_cards_no_name_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    configured_shifts = tmp_path / "configured_shifts"
    repo = _setup_repo(tmp_path, shifts_dir=configured_shifts)

    old_parent = "10000000-0000-4000-8000-000000000001"
    new_parent = "10000000-0000-4000-8000-000000000002"
    child_cid = "10000000-0000-4000-8000-000000000003"

    repo_card = _write_json(
        repo / ".ops" / "shifts" / f"{child_cid}.json",
        {
            "conversation_id": child_cid,
            "parent_conversation_id": old_parent,
            "slot": "l3-child",
            "title": "Child",
        },
    )
    cfg_card = _write_json(
        configured_shifts / f"{child_cid}.json",
        {
            "conversation_id": child_cid,
            "parent_conversation_id": old_parent,
            "slot": "l3-child",
            "title": "Child",
        },
    )

    rc = _run_bus(
        monkeypatch,
        [
            "rebind",
            "--from-parent",
            old_parent,
            "--to-parent",
            new_parent,
            "--no-notify",
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(configured_shifts),
        ],
    )
    out = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert out.get("action") == "rebind"
    assert json.loads(repo_card.read_text(encoding="utf-8"))["parent_conversation_id"] == new_parent
    assert json.loads(cfg_card.read_text(encoding="utf-8"))["parent_conversation_id"] == new_parent


def test_retire_all_completed_skips_stale_done_json_mismatched_cid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = _setup_repo(tmp_path)
    shifts_dir = repo / ".ops" / "shifts"

    cid_active = "20000000-0000-4000-8000-000000000001"
    cid_stale = "20000000-0000-4000-8000-000000000099"

    out_dir = shifts_dir / "slot-stale-done"
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        out_dir / "DONE.json",
        {"status": "done", "conversation_id": cid_stale, "summary": "old run"},
    )
    _write_json(
        shifts_dir / f"{cid_active}.json",
        {
            "conversation_id": cid_active,
            "slot": "slot-stale-done",
            "output_dir": str(out_dir),
            "done_sentinel": str(out_dir / "DONE.json"),
            "title": "Active Run",
        },
    )

    retired_calls: list[str] = []
    monkeypatch.setattr(
        org_bus,
        "retire_conversation_tree",
        lambda c, **kw: (retired_calls.append(c), {"retired": c, "archived": True, "cards_updated": []})[1],
    )

    rc = _run_bus(
        monkeypatch,
        ["retire", "--all-completed", "--repo-root", str(repo), "--shifts-dir", str(shifts_dir)],
    )
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    assert rc == 0
    assert retired_calls == []
    assert out["retired_count"] == 0


def test_retire_all_completed_is_non_recursive_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = _setup_repo(tmp_path)
    shifts_dir = repo / ".ops" / "shifts"

    cid_ended = "30000000-0000-4000-8000-000000000001"
    _write_json(
        shifts_dir / f"{cid_ended}.json",
        {"conversation_id": cid_ended, "slot": "slot-ended", "title": "[SHIFT-ENDED] Ended"},
    )

    retire_kwargs: list[dict[str, Any]] = []

    def _fake_retire_tree(cid: str, **kwargs: Any) -> dict[str, Any]:
        retire_kwargs.append({"cid": cid, **kwargs})
        return {"retired": cid, "archived": True, "cards_updated": []}

    monkeypatch.setattr(org_bus, "retire_conversation_tree", _fake_retire_tree)

    rc = _run_bus(
        monkeypatch,
        ["retire", "--all-completed", "--repo-root", str(repo), "--shifts-dir", str(shifts_dir)],
    )
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    assert rc == 0
    assert out["retired_count"] == 1
    assert len(retire_kwargs) == 1
    assert retire_kwargs[0]["cid"] == cid_ended
    assert retire_kwargs[0]["recursive"] is False


def test_retire_slot_and_all_completed_fails_closed_exit_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = _setup_repo(tmp_path)
    shifts_dir = repo / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    rc = _run_bus(
        monkeypatch,
        [
            "retire",
            "--slot",
            "l3-target",
            "--all-completed",
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
        ],
    )
    _ = capsys.readouterr()

    assert rc == 2


def test_launch_accepts_top_level_auto_role_layer_in_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = _setup_repo(tmp_path)
    _mock_launch_deps(monkeypatch, created_cids=["cid-auto-role-1"])
    brief = tmp_path / "brief.md"
    brief.write_text("Do work", encoding="utf-8")

    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "project_id": "proj-w26a",
            "auto_role_layer": True,
            "conversations": [
                {
                    "slot": "l3-alpha",
                    "title": "Alpha",
                    "brief_path": str(brief),
                    "no_gh_issue": True,
                }
            ],
        },
    )

    rc = _run_bus(
        monkeypatch,
        ["launch", "--manifest", str(manifest), "--repo-root", str(repo)],
    )
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    assert rc == 0
    assert out["launched_count"] == 1
