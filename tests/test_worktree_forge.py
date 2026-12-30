"""Behavioral tests for fractalpus.worktree_forge, CLI cell, and fleet SmartScripts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus import cli
from fractalpus.smartscripts import fleet_ops
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    refresh_capability_index,
)
from fractalpus.worktree_forge import (
    create_worktree,
    load_declarative_junction_dirs,
    resolve_primary_repo_root,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr or proc.stdout}"
        )
    return proc


def _init_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.email", "test@example.com")
    _git(repo_dir, "config", "user.name", "Test User")
    (repo_dir / "README.md").write_text("worktree forge test\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "chore: initial commit")
    return repo_dir


def _norm(p: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(Path(p).resolve())))


def _worktree_porcelain_entry(repo: Path, wt_path: Path) -> dict[str, Any]:
    out = _git(repo, "worktree", "list", "--porcelain").stdout
    target = _norm(wt_path)
    blocks = [b.strip() for b in out.strip().split("\n\n") if b.strip()]
    for block in blocks:
        info: dict[str, Any] = {"locked": False, "lock_reason": ""}
        for line in block.splitlines():
            if line.startswith("worktree "):
                info["worktree"] = line.split(" ", 1)[1].strip()
            elif line.startswith("branch "):
                info["branch"] = line.split(" ", 1)[1].strip()
            elif line == "locked":
                info["locked"] = True
            elif line.startswith("locked "):
                info["locked"] = True
                info["lock_reason"] = line.split(" ", 1)[1].strip()
        if "worktree" in info and _norm(info["worktree"]) == target:
            return info
    raise AssertionError(f"worktree {wt_path} not found in porcelain output:\n{out}")


def test_resolve_primary_repo_root_from_subdir_and_linked_worktree(tmp_path: Path) -> None:
    primary = _init_repo(tmp_path / "primary")
    subdir = primary / "a" / "b" / "c"
    subdir.mkdir(parents=True)
    linked = tmp_path / "wt-existing"
    _git(primary, "worktree", "add", "-b", "feat/existing", str(linked), "main")
    linked_sub = linked / "nested" / "dir"
    linked_sub.mkdir(parents=True)

    assert _norm(resolve_primary_repo_root(primary)) == _norm(primary)
    assert _norm(resolve_primary_repo_root(subdir)) == _norm(primary)
    assert _norm(resolve_primary_repo_root(linked)) == _norm(primary)
    assert _norm(resolve_primary_repo_root(linked_sub)) == _norm(primary)


def test_create_worktree_from_nested_subdir_and_linked_worktree_locks_and_verifies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = _init_repo(tmp_path / "primary")
    linked_a = tmp_path / "wt-a"
    _git(primary, "worktree", "add", "-b", "feat/a", str(linked_a), "main")
    nested = linked_a / "deep" / "sub"
    nested.mkdir(parents=True)

    wt_b = tmp_path / "wt-b"
    monkeypatch.chdir(nested)
    receipt = create_worktree(
        "feat/b",
        path=wt_b,
        base="main",
        reason="lane-b-lock",
    )

    assert receipt["ok"] is True
    assert receipt["dry_run"] is False
    assert _norm(receipt["primary_repo_root"]) == _norm(primary)
    assert _norm(receipt["worktree_path"]) == _norm(wt_b)
    assert _norm(receipt["toplevel"]) == _norm(wt_b)
    assert receipt["locked"] is True
    assert receipt["lock_reason"] == "lane-b-lock"
    assert receipt["clean"] is True

    entry = _worktree_porcelain_entry(primary, wt_b)
    assert entry["locked"] is True
    assert entry["lock_reason"] == "lane-b-lock"
    assert entry["branch"] == "refs/heads/feat/b"
    assert _norm(_git(wt_b, "rev-parse", "--show-toplevel").stdout.strip()) == _norm(wt_b)
    assert _git(wt_b, "status", "--short").stdout.strip() == ""


def test_create_worktree_dry_run_does_not_mutate_git_or_disk(tmp_path: Path) -> None:
    primary = _init_repo(tmp_path / "primary")
    wt = tmp_path / "wt-dry"
    plan = create_worktree(
        "feat/dry",
        path=wt,
        base="main",
        repo_root=primary,
        junction_dirs=["shared_cache"],
        dry_run=True,
    )
    assert plan["ok"] is True
    assert plan["dry_run"] is True
    assert plan["locked"] is False
    assert plan["junction_dirs"] == ["shared_cache"]
    assert isinstance(plan["commands"], list) and len(plan["commands"]) >= 4
    assert not wt.exists()
    branches = _git(primary, "branch", "--list", "feat/dry").stdout.strip()
    assert branches == ""


def test_create_worktree_rejects_existing_local_branch_unless_requested(tmp_path: Path) -> None:
    primary = _init_repo(tmp_path / "primary")
    _git(primary, "branch", "feat/dup", "main")
    wt = tmp_path / "wt-dup"
    with pytest.raises(RuntimeError, match="already exists locally"):
        create_worktree("feat/dup", path=wt, base="main", repo_root=primary)
    assert not wt.exists()

    receipt = create_worktree(
        "feat/dup",
        path=wt,
        base="main",
        repo_root=primary,
        existing_branch=True,
    )
    assert receipt["ok"] is True
    assert receipt["locked"] is True
    assert _norm(receipt["toplevel"]) == _norm(wt)


def test_declarative_junction_dirs_shared_zero_duplication_and_traversal_rejected(
    tmp_path: Path,
) -> None:
    primary = _init_repo(tmp_path / "primary")
    ops_dir = primary / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    shared_dir = primary / "cache" / "models"
    shared_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "worktree": {
                    "junction_dirs": ["cache/models", "does/not/exist"],
                }
            }
        ),
        encoding="utf-8",
    )

    assert load_declarative_junction_dirs(primary) == ["cache/models", "does/not/exist"]

    wt = tmp_path / "wt-junc"
    receipt = create_worktree(
        "feat/junc",
        path=wt,
        base="main",
        repo_root=primary,
        junction_dirs=["cache/models"],  # deduped with declarative
    )
    assert receipt["ok"] is True
    assert receipt["junctions_created"] == ["cache/models"]
    assert receipt["junctions_skipped"] == ["does/not/exist"]

    # Zero-duplication live visibility check
    probe = shared_dir / "probe.txt"
    probe.write_text("live-shared-content", encoding="utf-8")
    wt_probe = wt / "cache" / "models" / "probe.txt"
    assert wt_probe.is_file()
    assert wt_probe.read_text(encoding="utf-8") == "live-shared-content"

    # Reject traversal and absolute paths
    with pytest.raises(ValueError, match="traversal|\\.\\."):
        create_worktree(
            "feat/escape",
            path=tmp_path / "wt-escape",
            base="main",
            repo_root=primary,
            junction_dirs=["../escape"],
        )
    abs_bad = str((tmp_path / "abs").resolve())
    with pytest.raises(ValueError, match="relative|drive"):
        create_worktree(
            "feat/abs",
            path=tmp_path / "wt-abs",
            base="main",
            repo_root=primary,
            junction_dirs=[abs_bad],
        )


def test_cli_worktree_create_from_nested_subdir_json_and_validation_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    primary = _init_repo(tmp_path / "primary")
    sub = primary / "src" / "pkg"
    sub.mkdir(parents=True)
    wt = tmp_path / "wt-cli"

    monkeypatch.chdir(sub)
    rc = cli.main(
        [
            "worktree",
            "create",
            "feat/cli",
            "--path",
            str(wt),
            "--base",
            "main",
            "--reason",
            "cli-lock",
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["locked"] is True
    assert payload["lock_reason"] == "cli-lock"
    assert _norm(payload["primary_repo_root"]) == _norm(primary)
    assert _worktree_porcelain_entry(primary, wt)["locked"] is True

    # Invalid traversal returns exit code 2
    rc_bad = cli.main(
        [
            "worktree",
            "create",
            "feat/cli-bad",
            "--path",
            str(tmp_path / "wt-cli-bad"),
            "--base",
            "main",
            "--junction-dir",
            "../nope",
            "--json",
        ]
    )
    bad_out = capsys.readouterr().out
    assert rc_bad == 2
    assert json.loads(bad_out)["ok"] is False


def test_builtin_worktree_forge_and_issue_and_link_materialize_and_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "worktree-forge" in fleet_ops.FLEET_SKILL_IDS
    assert "issue-and-link" in fleet_ops.FLEET_SKILL_IDS

    catalog = fleet_ops.get_fleet_catalog()
    assert "worktree-forge" in catalog
    assert "issue-and-link" in catalog

    store_dir = tmp_path / "store" / "smartscripts"
    summary = fleet_ops.materialize_fleet_scripts(
        store_dir,
        skill_ids=["worktree-forge", "issue-and-link"],
    )
    for sid in ("worktree-forge", "issue-and-link"):
        assert sid in summary
        m_path = Path(summary[sid]["manifest_path"])
        s_path = Path(summary[sid]["script_path"])
        ok, reason = SmartScriptManifest.load(m_path).verify_integrity(s_path)
        assert (ok, reason) == (True, "ok")

    idx_path = refresh_capability_index(store_dir)
    idx_data = json.loads(idx_path.read_text(encoding="utf-8"))
    raw_skills = idx_data.get("skills", [])
    if isinstance(raw_skills, dict):
        indexed_ids = set(raw_skills.keys())
    else:
        indexed_ids = {
            str(e.get("skill_id") if isinstance(e, dict) else e)
            for e in raw_skills
        }
    assert {"worktree-forge", "issue-and-link"}.issubset(indexed_ids)

    primary = _init_repo(tmp_path / "primary")

    # worktree-forge dry_run via runtime
    wt_dry = tmp_path / "wt-ss-dry"
    r_wf_dry = fleet_ops.run_fleet_script(
        "worktree-forge",
        {
            "repo_root": str(primary),
            "branch": "feat/ss-dry",
            "worktree_path": str(wt_dry),
            "base": "main",
        },
        store_dir=store_dir,
        dry_run=True,
    )
    assert r_wf_dry.success is True, r_wf_dry.error_details
    assert not wt_dry.exists()

    # worktree-forge live execution on real temp git repo
    wt_live = tmp_path / "wt-ss-live"
    r_wf_live = fleet_ops.run_fleet_script(
        "worktree-forge",
        {
            "repo_root": str(primary),
            "branch": "feat/ss-live",
            "worktree_path": str(wt_live),
            "base": "main",
            "reason": "ss-lock",
        },
        store_dir=store_dir,
        dry_run=False,
    )
    assert r_wf_live.success is True, r_wf_live.error_details
    assert _worktree_porcelain_entry(primary, wt_live)["locked"] is True
    assert _norm(_git(wt_live, "rev-parse", "--show-toplevel").stdout.strip()) == _norm(wt_live)

    # issue-and-link dry_run never spawns gh
    captured_cmds: list[list[str]] = []

    def _fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmd = [str(a) for a in argv]
        assert kwargs.get("shell") is False
        captured_cmds.append(cmd)
        if cmd[:3] == ["gh", "issue", "create"]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout="https://github.com/org/repo/issues/999\n",
                stderr="",
            )
        if cmd[:5] == [sys.executable, "-m", "fractalpus", "board", "link"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="linked\n", stderr="")
        raise AssertionError(f"Unexpected command: {cmd!r}")

    monkeypatch.setattr(fleet_ops.subprocess, "run", _fake_run)

    r_il_dry = fleet_ops.run_fleet_script(
        "issue-and-link",
        {
            "repo_root": str(primary),
            "repo": "org/repo",
            "title": "Test issue",
            "body": "Body",
            "labels": ["level:L3"],
            "parent_epic": "4542",
        },
        store_dir=store_dir,
        dry_run=True,
    )
    assert r_il_dry.success is True, r_il_dry.error_details
    assert captured_cmds == []

    # issue-and-link live callable boundary check
    res_live = fleet_ops.get_fleet_callable_registry()["fleet.issue_and_link"](
        repo_root=str(primary),
        repo="org/repo",
        title="Test issue",
        body="Body",
        labels=["level:L3"],
        parent_epic="4542",
        dry_run=False,
    )
    assert res_live["exit_code"] == 0
    assert res_live["ok"] is True
    assert res_live["linked"] is True
    assert res_live["issue_ref"] == "999"
    assert len(captured_cmds) == 2
    assert captured_cmds[0][:3] == ["gh", "issue", "create"]
    assert captured_cmds[1][:5] == [sys.executable, "-m", "fractalpus", "board", "link"]
