"""Behavioral & E2E tests for Stage 4 D-2:
- Zero-touch Day-0/Solo/Swarm habitation with <git_common_dir>/info/exclude
- hooks/session_start.py <750 LOC cellular facade + pure-stdlib cells
- Bounded <3s SessionEnd consolidation (canonical + legacy SmartScript minting)
- Session 2 E5/E6 inherited behavioral delta
- Axis-C Consumer Crucible v2 (Part A split-brain rescue + Part B 2-session habitation)
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_clean_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Sample Repo\n", encoding="utf-8", newline="\n")
    (repo / "pyproject.toml").write_text('[project]\nname = "sample"\nversion = "0.1.0"\n', encoding="utf-8", newline="\n")
    (repo / "app.py").write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8", newline="\n")
    _git(repo, "init")
    _git(repo, "config", "user.name", "D2 Test")
    _git(repo, "config", "user.email", "d2@example.invalid")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")


def test_git_common_dir_exclude_standard_repo_and_linked_worktree(tmp_path: Path) -> None:
    from hooks.session_start_cells.day0_exclude_cell import (
        ensure_ops_git_excluded,
        resolve_git_common_dir,
    )

    main_repo = tmp_path / "main_repo"
    _init_clean_git_repo(main_repo)

    # Standard .git directory
    common_main = resolve_git_common_dir(main_repo)
    assert common_main is not None and common_main.is_dir()

    res1 = ensure_ops_git_excluded(main_repo)
    assert res1["ok"] is True and res1["excluded"] is True and res1["added"] is True
    # Idempotency
    res2 = ensure_ops_git_excluded(main_repo)
    assert res2["ok"] is True and res2["already_present"] is True and res2["added"] is False

    # Write .ops/ artifact without .ops/ in .gitignore -> git status stays clean
    (main_repo / ".ops").mkdir(parents=True, exist_ok=True)
    (main_repo / ".ops" / "probe.json").write_text("{}\n", encoding="utf-8")
    assert _git(main_repo, "status", "--porcelain").stdout.strip() == ""

    # Linked worktree (.git file with gitdir: + commondir)
    wt_repo = tmp_path / "linked_wt"
    _git(main_repo, "worktree", "add", "-b", "wt-branch", str(wt_repo))
    assert (wt_repo / ".git").is_file()
    common_wt = resolve_git_common_dir(wt_repo)
    assert common_wt is not None
    assert common_wt.resolve() == common_main.resolve()

    res_wt = ensure_ops_git_excluded(wt_repo)
    assert res_wt["ok"] is True and res_wt["excluded"] is True
    (wt_repo / ".ops").mkdir(parents=True, exist_ok=True)
    (wt_repo / ".ops" / "wt_probe.json").write_text("{}\n", encoding="utf-8")
    assert _git(wt_repo, "status", "--porcelain").stdout.strip() == ""


def test_session_start_cellular_facade_loc_and_isolated_canary() -> None:
    facade_path = REPO_ROOT / "hooks" / "session_start.py"
    loc = len(facade_path.read_text(encoding="utf-8").splitlines())
    assert loc < 750, f"hooks/session_start.py must stay <750 LOC, got {loc}"

    for cmd in (
        [sys.executable, "-I", "-S", "-B", str(REPO_ROOT / "fractalpus" / "hook_isolation_canary.py"), "--plugin-root", str(REPO_ROOT), "--strict", "--json"],
        [sys.executable, "-B", "-m", "fractalpus.hook_isolation_canary", "--plugin-root", str(REPO_ROOT), "--strict", "--json"],
    ):
        proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"Canary failed: {proc.stderr}\n{proc.stdout}"
        data = json.loads(proc.stdout)
        assert data["ok"] is True
        assert data["violations"] == []
        probe_names = {p.get("name") for p in data["probes"]}
        assert {
            "benign_command",
            "benign_edit",
            "secret_command",
            "forbidden_write",
            "session_start",
        }.issubset(probe_names)
        assert all(p.get("ok") for p in data["probes"])


def test_two_session_zero_touch_habitation_and_decision_delta(tmp_path: Path) -> None:
    repo = tmp_path / "consumer_repo"
    _init_clean_git_repo(repo)

    session_start = REPO_ROOT / "hooks" / "session_start.py"
    session_end = REPO_ROOT / "hooks" / "session_end_octopus_hook.py"

    # Session 1: Turn-0 zero-touch Day-0 awakening via python -I -S -B
    s1_in = json.dumps({"cwd": str(repo), "session_id": "s1", "hook_event_name": "SessionStart"})
    p1 = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(session_start)],
        cwd=str(repo),
        input=s1_in,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    assert "[Turn-1 Day-0 Arrival]" in p1.stdout
    assert "[Inherited Repo Memory]" not in p1.stdout
    assert (repo / ".ops" / "day0_awakening.json").is_file()
    tablet = repo / ".ops" / "arrival_tablet.md"
    assert tablet.is_file() and tablet.stat().st_size < 4096

    cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert cfg["federation"]["consent_state"] == "unasked"
    assert cfg["federation"]["enabled"] is False
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""

    # Session 1 End: bounded consolidation minting canonical + legacy SmartScript + scar
    end_in = json.dumps(
        {
            "cwd": str(repo),
            "session_id": "s1",
            "hook_event_name": "SessionEnd",
            "commands": ["pytest -q", "pytest -q", "pytest -q"],
            "errors": ["ImportError: missing_widget_module"],
        }
    )
    p_end = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(session_end)],
        cwd=str(repo),
        input=end_in,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    end_doc = json.loads(p_end.stdout)
    assert end_doc["tier_a_promoted"] >= 1
    assert end_doc["scars_harvested"] >= 1
    assert end_doc["federation_emitted"] is False
    ss_dir = repo / ".ops" / "smartscripts"
    promoted_flat = list(ss_dir.glob("pytest-q*.json"))
    promoted_dirs = [p for p in ss_dir.iterdir() if p.is_dir() and p.name.startswith("pytest-q")]
    assert promoted_flat, f"Expected promoted flat SmartScript in {list(ss_dir.iterdir())}"
    assert promoted_dirs, f"Expected promoted canonical SmartScript dir in {list(ss_dir.iterdir())}"
    assert (promoted_dirs[0] / "active.json").is_file()
    assert (promoted_dirs[0] / "v1.manifest.json").is_file()

    # Session 2: SessionStart surfaces minted SmartScript & scar (E5/E6 decision delta)
    s2_in = json.dumps({"cwd": str(repo), "session_id": "s2", "hook_event_name": "SessionStart"})
    p2 = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(session_start)],
        cwd=str(repo),
        input=s2_in,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    assert "[Inherited Repo Memory]" in p2.stdout
    assert "pytest-q" in p2.stdout
    assert "missing_widget_module" in p2.stdout
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""


def test_axis_c_consumer_crucible_v2_json_contract() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "scripts" / "axis_c_consumer_crucible.py"), "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Crucible v2 failed: {proc.stderr}\n{proc.stdout}"
    receipt = json.loads(proc.stdout)
    assert receipt["ok"] is True
    assert receipt["passed"] is True
    assert receipt["git_status_clean"] is True
    assert receipt["session2_decision_changed"] is True
    assert receipt["consent_state"] == "unasked"
    assert receipt["leaks"] == 0
    assert receipt["cross_project_leaks"] == 0
    assert receipt["part_a_split_brain_rescue"]["passed"] is True
    assert receipt["part_a_split_brain_rescue"]["remaining_shadow_dirs"] == []
    assert receipt["part_b_two_session_habitation"]["passed"] is True
