"""Tests for CD-1 #8315: SmartScript vN GC, bus status discovery/BOM/errors, and JSONL quarantine."""

from __future__ import annotations

import argparse
import io
import json
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.bus import status as bus_status
from fractalpus.smartscripts.store_gc import prune_old_script_versions, run_store_gc
from fractalpus.specialization.overlays import (
    MAX_JSONL_ROW_BYTES,
    quarantine_and_load_jsonl,
    resolve_auto_overlay,
    sanitize_jsonl_file,
)


def _status_args(
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    summary: bool = True,
    include_retired: bool = False,
    only_active: bool = False,
) -> argparse.Namespace:
    return argparse.Namespace(
        manifest="",
        all_active=False,
        tree=False,
        ascii=False,
        json=True,
        summary=summary,
        format="json",
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        max_age_hours=0.0,
        include_retired=include_retired,
        only_active=only_active,
        all=False,
    )


def _run_cmd_status(args: argparse.Namespace) -> dict:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = bus_status.cmd_status(args)
    assert rc == 0
    return json.loads(buf.getvalue())


def test_prune_old_script_versions_keeps_active_and_latest_three(tmp_path: Path) -> None:
    skill_dir = tmp_path / "demo_skill"
    skill_dir.mkdir(parents=True)
    active_content = "def run():\n    return 'active-v12'\n"

    for v in range(1, 51):
        script_path = skill_dir / f"v{v}.py"
        manifest_path = skill_dir / f"v{v}.manifest.json"
        script_path.write_text(
            active_content if v == 12 else f"def run():\n    return 'v{v}'\n",
            encoding="utf-8",
        )
        manifest_path.write_text(
            json.dumps({"skill_id": "demo_skill", "version": v}),
            encoding="utf-8",
        )

    (skill_dir / "active.json").write_text(
        json.dumps({"active_version": 12, "versions": list(range(1, 51))}),
        encoding="utf-8",
    )

    expected_kept = [12, 48, 49, 50]
    expected_removed = [v for v in range(1, 51) if v not in expected_kept]
    expected_pruned_file_count = len(expected_removed) * 2

    dry = prune_old_script_versions(skill_dir, keep_latest=3, dry_run=True)
    assert dry["kept_versions"] == expected_kept
    assert dry["removed_versions"] == expected_removed
    assert len(dry["pruned_files"]) == expected_pruned_file_count
    assert dry["bytes_reclaimed"] > 0
    assert (skill_dir / "v1.py").is_file()

    result = prune_old_script_versions(skill_dir, keep_latest=3)
    assert result["kept_versions"] == expected_kept
    assert result["removed_versions"] == expected_removed
    assert len(result["pruned_files"]) == expected_pruned_file_count
    assert result["bytes_reclaimed"] > 0

    for kept in (12, 48, 49, 50):
        assert (skill_dir / f"v{kept}.py").is_file()
        assert (skill_dir / f"v{kept}.manifest.json").is_file()
    for removed in range(1, 48):
        if removed == 12:
            continue
        assert not (skill_dir / f"v{removed}.py").exists()
        assert not (skill_dir / f"v{removed}.manifest.json").exists()

    assert (skill_dir / "v12.py").read_text(encoding="utf-8") == active_content
    updated_active = json.loads((skill_dir / "active.json").read_text(encoding="utf-8"))
    assert updated_active["active_version"] == 12
    assert updated_active["versions"] == [12, 48, 49, 50]


def test_run_store_gc_wires_version_pruning_receipt(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    skill_dir = store_dir / "alpha_skill"
    skill_dir.mkdir(parents=True)
    (store_dir / "capability_index.json").write_text(
        json.dumps({"skills": {"alpha_skill": {"active": True, "pinned": True}}}),
        encoding="utf-8",
    )

    for v in range(1, 51):
        (skill_dir / f"v{v}.py").write_text(f"# script v{v}\n", encoding="utf-8")
        (skill_dir / f"v{v}.manifest.json").write_text(
            json.dumps({"skill_id": "alpha_skill", "version": v}),
            encoding="utf-8",
        )
    (skill_dir / "active.json").write_text(
        json.dumps({"active_version": 12, "active": True, "pinned": True}),
        encoding="utf-8",
    )

    expected_kept = [12, 48, 49, 50]
    expected_removed_files = sum(2 for v in range(1, 51) if v not in expected_kept)
    report = run_store_gc(store_dir, repair_hashes=False, rebuild_index=False, retain_versions=3)
    assert report["ok"] is True
    assert report["kept_versions"]["alpha_skill"] == expected_kept
    assert len(report["pruned_files"]) == expected_removed_files
    assert report["bytes_reclaimed"] > 0
    assert (skill_dir / "v12.py").is_file()
    assert (skill_dir / "v50.manifest.json").is_file()
    assert not (skill_dir / "v1.py").exists()


def test_bus_status_discovery_parity_bom_and_parse_errors(
    tmp_path: Path, monkeypatch
) -> None:
    repo_root = tmp_path / "repo"
    (repo_root / ".git").mkdir(parents=True)
    shifts_dir = repo_root / ".ops" / "shifts"
    retired_dir = shifts_dir / "retired"
    retired_dir.mkdir(parents=True)

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Active card
    (shifts_dir / "cid-active.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-active",
                "slot": "l3-active",
                "level": "L3",
                "status": "RUNNING",
                "updated_utc": now_iso,
            }
        ),
        encoding="utf-8",
    )
    # Done card
    (shifts_dir / "cid-done.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-done",
                "slot": "l3-done",
                "level": "L3",
                "status": "COMPLETED",
                "updated_utc": now_iso,
            }
        ),
        encoding="utf-8",
    )
    # Retired card inside retired/
    (retired_dir / "cid-retired.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-retired",
                "slot": "l3-retired",
                "level": "L3",
                "status": "RETIRED",
                "updated_utc": now_iso,
            }
        ),
        encoding="utf-8",
    )
    # UTF-8 BOM DONE.json sentinel + UTF-8 BOM shift card
    deliverable_path = tmp_path / "deliverable.md"
    deliverable_path.write_text("# Deliverable\n", encoding="utf-8")
    bom_done_path = tmp_path / "DONE.json"
    bom_done_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "slot": "l3-bom",
                "conversation_id": "cid-bom",
                "level": "L3",
                "role": "builder",
                "status": "completed",
                "deliverable_path": str(deliverable_path),
                "completed_utc": now_iso,
            }
        ),
        encoding="utf-8-sig",
    )
    (shifts_dir / "cid-bom.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-bom",
                "slot": "l3-bom",
                "level": "L3",
                "done_sentinel": str(bom_done_path),
                "updated_utc": now_iso,
            }
        ),
        encoding="utf-8-sig",
    )
    # Corrupt JSON file to verify parse_errors surfacing
    (shifts_dir / "cid-corrupt.json").write_text("{not valid json", encoding="utf-8")

    # Simulate a linked git worktree pointing back to repo_root/.git via commondir
    worktree_dir = repo_root / ".worktrees" / "wt-1"
    worktree_dir.mkdir(parents=True)
    wt_git_meta = repo_root / ".git" / "worktrees" / "wt-1"
    wt_git_meta.mkdir(parents=True)
    (wt_git_meta / "commondir").write_text("../..", encoding="utf-8")
    (worktree_dir / ".git").write_text(f"gitdir: {wt_git_meta}", encoding="utf-8")

    monkeypatch.chdir(worktree_dir)
    s_no_flags = _run_cmd_status(_status_args())
    s_shifts = _run_cmd_status(_status_args(shifts_dir=str(shifts_dir)))
    s_repo = _run_cmd_status(_status_args(repo_root=str(repo_root)))

    for summary in (s_no_flags, s_shifts, s_repo):
        assert summary["total"] == 4
        assert summary["active"] == 1
        assert summary["done"] == 2
        assert summary["retired"] == 1
        assert summary["parse_errors"] == 1

    keys = ("total", "active", "done", "retired", "failed", "unresolved", "parse_errors")
    assert {k: s_no_flags[k] for k in keys} == {k: s_shifts[k] for k in keys}
    assert {k: s_no_flags[k] for k in keys} == {k: s_repo[k] for k in keys}


def test_overlays_and_squads_jsonl_bom_and_quarantine(tmp_path: Path) -> None:
    assert MAX_JSONL_ROW_BYTES == 4096

    for filename, quarantine_name in (
        ("overlays.jsonl", "overlays.quarantine.jsonl"),
        ("squads.jsonl", "squads.quarantine.jsonl"),
    ):
        target = tmp_path / filename
        valid_1 = {"id": "ok-1", "name": "first valid row"}
        valid_2 = {"id": "ok-2", "name": "second valid row"}
        giant = {"id": "giant", "payload": "x" * 10_240}
        corrupt = "{broken json row"

        raw_text = "\n".join(
            [
                json.dumps(valid_1),
                json.dumps(giant),
                corrupt,
                json.dumps(valid_2),
            ]
        ) + "\n"
        target.write_bytes(b"\xef\xbb\xbf" + raw_text.encode("utf-8"))

        receipt = sanitize_jsonl_file(target)
        assert receipt["bom_stripped"] is True
        assert receipt["quarantined_count"] == 2
        assert receipt["valid_rows"] == [valid_1, valid_2]

        q_path = tmp_path / quarantine_name
        assert q_path.is_file()
        q_lines = [ln for ln in q_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(q_lines) == 2
        assert len(q_lines[0].encode("utf-8")) > 10_000
        assert q_lines[1] == corrupt

        # Rewritten primary file must have no BOM and preserve 100% of valid rows.
        cleaned_bytes = target.read_bytes()
        assert not cleaned_bytes.startswith(b"\xef\xbb\xbf")
        reloaded = quarantine_and_load_jsonl(target)
        assert reloaded == [valid_1, valid_2]


def test_resolve_auto_overlay_triggers_quarantine(tmp_path: Path) -> None:
    store_dir = tmp_path / "spec_store"
    store_dir.mkdir(parents=True)
    overlays_path = store_dir / "overlays.jsonl"
    valid_row = {
        "overlay_id": "ov_keep",
        "base_role_affinity": "builder",
        "state": "SHADOW_EVAL",
        "instructions": "Keep valid overlay row intact.",
        "keywords": ["rust"],
    }
    giant_row = {"overlay_id": "ov_giant", "instructions": "z" * 10_240}
    raw = json.dumps(valid_row) + "\n" + json.dumps(giant_row) + "\n"
    overlays_path.write_bytes(b"\xef\xbb\xbf" + raw.encode("utf-8"))

    resolve_auto_overlay(
        task_title="Update rust parser",
        brief_text="Small targeted update",
        store_dir=store_dir,
        persist=False,
        auto_synthesize=False,
    )

    q_path = store_dir / "overlays.quarantine.jsonl"
    assert q_path.is_file()
    remaining = quarantine_and_load_jsonl(overlays_path)
    assert remaining == [valid_row]
