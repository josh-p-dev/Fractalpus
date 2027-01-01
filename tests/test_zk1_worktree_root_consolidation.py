"""Tests for ZK-1 #7777 canonical worktree root consolidation."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fractalpus import worktree_ops
from fractalpus.bus import worktrees as bus_worktrees


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_temp_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("synthetic fixture\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def _add_worktree(repo: Path, path: Path, branch: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", branch, str(path), "main")
    return path


def _list_worktree_paths(repo: Path) -> list[Path]:
    out = _git(repo, "worktree", "list", "--porcelain").stdout
    paths: list[Path] = []
    for line in out.splitlines():
        if line.startswith("worktree "):
            paths.append(Path(line[len("worktree ") :].strip()).resolve())
    return paths


def test_constants_exported_from_both_modules() -> None:
    assert worktree_ops.CANONICAL_WORKTREE_ROOT == ".ops/worktrees"
    assert worktree_ops.LEGACY_WORKTREE_ROOTS == ("worktrees", ".worktrees")
    assert bus_worktrees.CANONICAL_WORKTREE_ROOT == ".ops/worktrees"
    assert bus_worktrees.LEGACY_WORKTREE_ROOTS == ("worktrees", ".worktrees")
    assert "CANONICAL_WORKTREE_ROOT" in worktree_ops.__all__
    assert "LEGACY_WORKTREE_ROOTS" in worktree_ops.__all__
    assert "CANONICAL_WORKTREE_ROOT" in bus_worktrees.__all__
    assert "LEGACY_WORKTREE_ROOTS" in bus_worktrees.__all__


def test_resolve_canonical_and_worktree_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    expected_root = repo.resolve() / ".ops" / "worktrees"
    assert worktree_ops.resolve_canonical_worktree_root(repo) == expected_root
    assert worktree_ops.resolve_worktree_path(repo, "feat-123") == expected_root / "feat-123"
    assert bus_worktrees.resolve_canonical_worktree_root(repo) == expected_root
    assert bus_worktrees.resolve_worktree_path(repo, "feat-123") == expected_root / "feat-123"


def test_classify_worktree_root_kind_and_is_managed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    canonical = repo / ".ops" / "worktrees" / "feat-a"
    legacy_plain = repo / "worktrees" / "feat-b"
    legacy_dot = repo / ".worktrees" / "feat-c"
    external = tmp_path / "other-worktrees" / "feat-d"

    assert worktree_ops.classify_worktree_root_kind(canonical, repo) == "canonical"
    assert worktree_ops.classify_worktree_root_kind(legacy_plain, repo) == "legacy"
    assert worktree_ops.classify_worktree_root_kind(legacy_dot, repo) == "legacy"
    assert worktree_ops.classify_worktree_root_kind(external, repo) == "external"
    assert worktree_ops.classify_worktree_root_kind(repo, repo) == "external"

    assert worktree_ops.is_managed_worktree_path(canonical, repo) is True
    assert worktree_ops.is_managed_worktree_path(legacy_plain, repo) is True
    assert worktree_ops.is_managed_worktree_path(legacy_dot, repo) is True
    assert worktree_ops.is_managed_worktree_path(external, repo) is False
    assert worktree_ops.is_managed_worktree_path(repo, repo) is False


def test_audit_worktrees_discovers_and_removes_stale_legacy(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path / "repo")
    wt_canonical = _add_worktree(repo, repo / ".ops" / "worktrees" / "feat-canonical", "feat/canonical")
    wt_legacy_plain = _add_worktree(repo, repo / "worktrees" / "feat-legacy-plain", "feat/legacy-plain")
    wt_legacy_dot = _add_worktree(repo, repo / ".worktrees" / "feat-legacy-dot", "feat/legacy-dot")

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "conversations": [
                    {
                        "name": "feat-canonical",
                        "status": "active",
                        "branch": "feat/canonical",
                        "worktree_path": str(wt_canonical),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    report_dry, rc_dry = bus_worktrees.audit_worktrees(
        repo_root=repo,
        apply=False,
        manifest=str(manifest_path),
    )
    assert rc_dry == 0
    assert report_dry["canonical_worktree_root"] == str((repo / ".ops" / "worktrees").resolve())
    assert report_dry["legacy_worktree_roots"] == ["worktrees", ".worktrees"]

    all_items = (
        report_dry["protected"]
        + report_dry["active"]
        + report_dry["stale"]
        + report_dry["untracked"]
    )
    by_path = {Path(item["resolved_path"]).resolve(): item for item in all_items}

    assert by_path[wt_canonical.resolve()]["root_kind"] == "canonical"
    assert by_path[wt_canonical.resolve()]["is_managed_root"] is True
    assert by_path[wt_legacy_plain.resolve()]["root_kind"] == "legacy"
    assert by_path[wt_legacy_plain.resolve()]["is_managed_root"] is True
    assert by_path[wt_legacy_dot.resolve()]["root_kind"] == "legacy"
    assert by_path[wt_legacy_dot.resolve()]["is_managed_root"] is True

    # Main repo worktree must be protected.
    protected_paths = {Path(item["resolved_path"]).resolve() for item in report_dry["protected"]}
    assert repo.resolve() in protected_paths

    # Apply removes only stale legacy worktrees, leaving canonical and main untouched.
    report_apply, rc_apply = bus_worktrees.audit_worktrees(
        repo_root=repo,
        apply=True,
        manifest=str(manifest_path),
    )
    assert rc_apply == 0
    assert report_apply["canonical_worktree_root"] == str((repo / ".ops" / "worktrees").resolve())
    assert report_apply["legacy_worktree_roots"] == ["worktrees", ".worktrees"]

    remaining = set(_list_worktree_paths(repo))
    assert repo.resolve() in remaining
    assert wt_canonical.resolve() in remaining
    assert wt_legacy_plain.resolve() not in remaining
    assert wt_legacy_dot.resolve() not in remaining


def test_gc_worktrees_dry_run_annotates_root_kind(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path / "repo")
    wt_canonical = _add_worktree(repo, repo / ".ops" / "worktrees" / "feat-canonical", "feat/canonical")
    wt_legacy_plain = _add_worktree(repo, repo / "worktrees" / "feat-legacy-plain", "feat/legacy-plain")
    wt_legacy_dot = _add_worktree(repo, repo / ".worktrees" / "feat-legacy-dot", "feat/legacy-dot")

    receipt = worktree_ops.gc_worktrees(
        repo=repo,
        stale_hours=0,
        dry_run=True,
    )
    assert receipt["canonical_worktree_root"] == str((repo / ".ops" / "worktrees").resolve())
    assert receipt["legacy_worktree_roots"] == ["worktrees", ".worktrees"]

    entries = list(receipt.get("candidates", [])) + list(receipt.get("skipped", []))
    by_path = {Path(item["path"]).resolve(): item for item in entries if item.get("path")}

    assert by_path[wt_canonical.resolve()]["root_kind"] == "canonical"
    assert by_path[wt_legacy_plain.resolve()]["root_kind"] == "legacy"
    assert by_path[wt_legacy_dot.resolve()]["root_kind"] == "legacy"

    # Main repo worktree must be protected and never in candidates.
    candidate_paths = {Path(item["path"]).resolve() for item in receipt.get("candidates", []) if item.get("path")}
    assert repo.resolve() not in candidate_paths
    assert repo.resolve() in set(_list_worktree_paths(repo))
