"""Behavioral tests for automatic linked git worktree provisioning on launch-sniper."""
from __future__ import annotations

import argparse
import pathlib
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.bus import launch as bus_launch
from fractalpus.bus.launch_cells.cli import register_launch_commands
from fractalpus.bus.launch_cells.single_prepare import prepare_launch_one_context
from fractalpus.bus.launch_cells.worktree_and_gh import _provision_sniper_worktree


def _git(repo: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_temp_git_repo(repo: pathlib.Path) -> pathlib.Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("# hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


def _make_fake_ob(repo_root: pathlib.Path) -> Any:
    return SimpleNamespace(
        _infer_level_and_role=lambda **kw: ("L2", "builder"),
        normalize_bus_level=lambda lvl: str(lvl or "l2").strip().lower(),
        _format_level_display=lambda lvl: str(lvl or "L2").strip().upper(),
        normalize_composable_role=lambda role: str(role or "builder").strip().lower(),
        _map_role_for_pcp_engine=lambda role: str(role or "builder").strip().lower(),
        pcp_engine=SimpleNamespace(VALID_ROLES=("coordinator", "researcher", "builder", "skeptic")),
        resolve_project_id=lambda pid, cwd=None: pid or "test-proj",
        _validate_and_resolve_output_dir=lambda out, slot, repo_root=None, shifts_dir="": (
            pathlib.Path(out) if out else (pathlib.Path(repo_root or ".") / ".ops" / "shifts" / slot),
            "DONE.json",
        ),
        normalize_owned_glob=lambda g: str(g).replace("\\", "/"),
        validate_sniper_scope=lambda files: [str(f) for f in files],
        build_dry_role_prompt=lambda text, **kw: text,
        _format_capability_hints_header=lambda *a, **kw: "",
        format_scars_for_launch=lambda *a, **kw: "",
        _load_verified_capsule_injection=lambda **kw: "",
        _enrich_brief_with_rsi=lambda **kw: kw["brief_text"],
        _resolve_env_parent_cid=lambda: "",
        _enforce_gh_issue_binding=lambda **kw: None,
        _enforce_peer_swarm_fairness=lambda **kw: None,
    )


def _make_sniper_args(
    repo_root: pathlib.Path,
    brief_file: pathlib.Path,
    *,
    slot: str = "sniper_test",
    no_worktree: bool = False,
) -> argparse.Namespace:
    return argparse.Namespace(
        slot=slot,
        title="Sniper Test",
        model="gemini-4-neon-medium",
        tags="l2,sniper",
        brief_file=str(brief_file),
        handoff_from_cid="",
        handoff_file="",
        output_dir=str(repo_root.parent / f"out-{slot}"),
        registry_json="",
        project_id="test-proj",
        level="L2",
        role="builder",
        parent_cid="",
        allow_unverified_parent=True,
        child_manifest="",
        epic="",
        issue="",
        standalone_issue="",
        parent_issue="",
        pcp_pin=[],
        custom_layer=[],
        repo_root=str(repo_root),
        shifts_dir="",
        no_central_index=True,
        owned_glob=[],
        allow_glob_overlap=False,
        auto_role_layer=False,
        sniper=True,
        sniper_file=["README.md"],
        allow_l0_model=False,
        goal=None,
        retire_old_cid="",
        no_gh_issue=True,
        allow_peer_takeover=False,
        no_jev=True,
        no_auto_overlay=True,
        disk_warn_gb=None,
        disk_block_gb=None,
        ignore_disk_guard=True,
        no_worktree_pool=True,
        no_worktree=no_worktree,
        wave_id="",
    )


def test_provision_sniper_worktree_creates_linked_worktree_and_keeps_root_clean(tmp_path: pathlib.Path) -> None:
    repo = _init_temp_git_repo(tmp_path / "repo")
    wt1 = _provision_sniper_worktree(repo, slot="fix_bug")
    assert wt1 is not None
    wt1_path = pathlib.Path(wt1["worktree_path"])
    assert wt1_path.is_dir()
    assert wt1_path.parent == tmp_path
    assert wt1_path != repo
    assert (wt1_path / ".git").exists()
    assert wt1["branch"] == "sniper/fix_bug"
    assert _git(wt1_path, "branch", "--show-current").stdout.strip() == "sniper/fix_bug"

    # Root repo remains 100% clean on main.
    assert _git(repo, "branch", "--show-current").stdout.strip() == "main"
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""

    # Second call with the same slot handles collision safely with a unique suffix.
    wt2 = _provision_sniper_worktree(repo, slot="fix_bug")
    assert wt2 is not None
    wt2_path = pathlib.Path(wt2["worktree_path"])
    assert wt2_path.is_dir()
    assert wt2_path != wt1_path
    assert wt2["branch"].startswith("sniper/fix_bug-")
    assert _git(repo, "branch", "--show-current").stdout.strip() == "main"


def test_prepare_launch_one_context_sniper_auto_provisions_worktree_and_injects_prompt(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_temp_git_repo(tmp_path / "repo")
    brief = tmp_path / "brief.md"
    brief.write_text("# Fix bug\n", encoding="utf-8")

    monkeypatch.setattr(bus_launch, "_resolve_lane_worktree_pool", lambda *a, **kw: None)
    monkeypatch.setattr(bus_launch, "_enforce_prelaunch_disk_guard", lambda *a, **kw: (True, {}))
    monkeypatch.setattr(bus_launch, "_route_launch_model", lambda *a, **kw: ("gemini-4-neon-medium", {}))

    args = _make_sniper_args(repo, brief, slot="wave_sniper", no_worktree=False)
    ctx = prepare_launch_one_context(args, ob=_make_fake_ob(repo))

    wt = ctx.get("sniper_worktree")
    assert isinstance(wt, dict)
    wt_path = pathlib.Path(wt["worktree_path"])
    assert wt_path.is_dir()
    assert wt_path != repo
    assert wt["worktree_path"] in ctx["brief_text"]
    assert "Set-Location -LiteralPath" in ctx["brief_text"]
    assert "cd -- " in ctx["brief_text"]
    assert _git(repo, "branch", "--show-current").stdout.strip() == "main"
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""


def test_prepare_launch_one_context_sniper_no_worktree_flag_disables_provisioning(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_temp_git_repo(tmp_path / "repo")
    brief = tmp_path / "brief.md"
    brief.write_text("# Fix bug\n", encoding="utf-8")

    monkeypatch.setattr(bus_launch, "_resolve_lane_worktree_pool", lambda *a, **kw: None)
    monkeypatch.setattr(bus_launch, "_enforce_prelaunch_disk_guard", lambda *a, **kw: (True, {}))
    monkeypatch.setattr(bus_launch, "_route_launch_model", lambda *a, **kw: ("gemini-4-neon-medium", {}))

    args = _make_sniper_args(repo, brief, slot="in_place_sniper", no_worktree=True)
    ctx = prepare_launch_one_context(args, ob=_make_fake_ob(repo))

    assert ctx.get("sniper_worktree") is None
    assert "Set-Location -LiteralPath" not in ctx["brief_text"]


def test_provision_sniper_worktree_fails_open_on_non_git_dir(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    assert _provision_sniper_worktree(non_git, slot="fix_bug") is None

    brief = tmp_path / "brief.md"
    brief.write_text("# Non git\n", encoding="utf-8")
    monkeypatch.setattr(bus_launch, "_resolve_lane_worktree_pool", lambda *a, **kw: None)
    monkeypatch.setattr(bus_launch, "_enforce_prelaunch_disk_guard", lambda *a, **kw: (True, {}))
    monkeypatch.setattr(bus_launch, "_route_launch_model", lambda *a, **kw: ("gemini-4-neon-medium", {}))

    args = _make_sniper_args(non_git, brief, slot="non_git_sniper", no_worktree=False)
    ctx = prepare_launch_one_context(args, ob=_make_fake_ob(non_git))
    assert ctx.get("sniper_worktree") is None


def test_cli_launch_sniper_accepts_no_worktree_and_in_place_flags() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    fake_ob = SimpleNamespace(COMPOSABLE_ROLES=("builder", "researcher", "coordinator", "skeptic"))
    register_launch_commands(sub, org_bus_mod=fake_ob)

    ns1 = parser.parse_args(
        ["launch-sniper", "--slot", "s1", "--title", "T", "--brief-file", "b.md", "--sniper-file", "a.py", "--no-worktree"]
    )
    assert ns1.no_worktree is True

    ns2 = parser.parse_args(
        ["launch-sniper", "--slot", "s2", "--title", "T", "--brief-file", "b.md", "--sniper-file", "a.py", "--in-place"]
    )
    assert ns2.no_worktree is True
