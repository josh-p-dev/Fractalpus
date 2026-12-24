"""Wave 26-B Bug #4 & Bug #5 tests: L1 guard readonly/meta exemption and worktree GC."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

try:
    from scripts._sibling_loader import load_sibling_module
except ModuleNotFoundError:
    import importlib.util as _importlib_util

    _helper_path = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
    _spec = _importlib_util.spec_from_file_location("_sibling_loader_fallback", _helper_path)
    assert _spec is not None and _spec.loader is not None
    _mod = _importlib_util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    load_sibling_module = _mod.load_sibling_module
from fractalpus.worktree_ops import gc_worktrees, main, remove_worktree_safe

_HOOK_PATH = Path(__file__).resolve().parent.parent / "hooks" / "fractal_topology_guard.py"


def _load_guard():
    return load_sibling_module(
        "fractal_topology_guard",
        base_dir=_HOOK_PATH.parent,
        cache_name="fractal_topology_guard_w26b",
    )


@pytest.fixture()
def guard():
    mod = _load_guard()
    if hasattr(mod, "reset_l0_ops_guard_state"):
        mod.reset_l0_ops_guard_state()
    if hasattr(mod, "reset_l1_execution_guard_state"):
        mod.reset_l1_execution_guard_state()
    yield mod
    if hasattr(mod, "reset_l0_ops_guard_state"):
        mod.reset_l0_ops_guard_state()
    if hasattr(mod, "reset_l1_execution_guard_state"):
        mod.reset_l1_execution_guard_state()


def _cmd_payload(
    tmp_path: Path,
    art: Path,
    caller_level: str,
    cmd: str,
) -> dict[str, Any]:
    art.mkdir(parents=True, exist_ok=True)
    return {
        "cwd": str(tmp_path),
        "level": caller_level,
        "artifactDirectoryPath": str(art),
        "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
    }


ALLOWED_READONLY_META_CMDS = [
    # fractalpus CLI & python -m fractalpus variants
    "fractalpus status",
    "fractalpus doctor",
    "fractalpus doctor --json",
    "fractalpus version",
    "fractalpus --version",
    "fractalpus models show",
    "fractalpus metrics",
    "fractalpus vitals",
    "fractalpus bus status",
    "fractalpus board list",
    "fractalpus board show 42",
    "fractalpus board board",
    "fractalpus board audit",
    "fractalpus top",
    "fractalpus gear show",
    "fractalpus upgrade --check",
    "fractalpus upgrade --dry-run",
    "python -m fractalpus status",
    "python -B -m fractalpus doctor --json",
    "python -I -m fractalpus.cli metrics",
    "python3 -m fractalpus bus status",
    "py -m fractalpus board list",
    # gh read-only commands
    "gh pr list",
    "gh pr view 123",
    "gh pr status",
    "gh pr checks 123",
    "gh issue list",
    "gh issue view 45",
    "gh issue status",
    "gh run list",
    "gh run view 999",
    "gh release list",
    "gh release view v1.0.0",
    # git read-only commands
    "git status",
    "git status -sb",
    "git log -n 5 --oneline",
    "git diff",
    "git diff HEAD~1",
    "git show HEAD",
    "git branch",
    "git branch -a",
    "git rev-parse --abbrev-ref HEAD",
    "git worktree list",
    "git remote -v",
    # safe shell nav/read commands
    "Set-Location D:\\Fractalpus",
    "cd src",
    "Get-ChildItem tests",
    "ls -la",
    "dir",
    "Test-Path hooks/fractal_topology_guard.py",
    "Write-Output hello",
    "echo hello",
    "pwd",
    "Get-Content README.md",
    "cat README.md",
    "type README.md",
    "Select-String -Pattern foo -Path README.md",
    "rg foo README.md",
    # multi-segment chained commands
    "cd src && git status -sb && fractalpus bus status",
    "git log -n 3 --oneline; gh pr list; fractalpus metrics",
]


@pytest.mark.parametrize("cmd", ALLOWED_READONLY_META_CMDS)
def test_is_exempt_readonly_meta_cmd_allows_safe_commands(guard, cmd: str) -> None:
    assert guard._is_exempt_readonly_meta_cmd(cmd) is True


def test_l1_not_blocked_after_8_plus_readonly_meta_calls(guard, tmp_path: Path) -> None:
    art = tmp_path / "art_l1_readonly_meta"
    for i, cmd in enumerate(ALLOWED_READONLY_META_CMDS[:12]):
        res = guard.handle_payload(_cmd_payload(tmp_path, art, "L1", cmd))
        assert res.get("decision") != "deny", (i + 1, cmd, res)


ADVERSARIAL_AND_MUTATING_CMDS = [
    # Redirects
    "git status > out.txt",
    "fractalpus status >> out.txt",
    "echo hi | Out-File out.txt",
    "echo hi | Set-Content out.txt",
    "echo hi | Add-Content out.txt",
    "git status | Tee-Object out.txt",
    # Pipes to destructive / non-exempt commands
    "git status | rm -rf .",
    "fractalpus board list | python -c \"import sys; print(sys.stdin.read())\"",
    # Command-substitution writes
    "echo $(touch evil.txt)",
    "echo $(git commit -m x)",
    "echo `touch evil.txt`",
    # Mutating git commands
    "git branch -D feature",
    "git branch -d feature",
    "git branch -m old new",
    "git branch -M old new",
    "git branch --delete feature",
    "git worktree add ../wt branch",
    "git worktree remove ../wt",
    "git worktree prune",
    "git remote add origin https://example.com/repo.git",
    "git diff --output=patch.diff",
    # Mutating fractalpus commands
    "fractalpus doctor --fix",
    "fractalpus doctor --repair",
    "fractalpus train",
    # Hard-blocked L1 execution patterns
    "pytest tests/",
    "python -m pytest tests/",
    "git commit -m 'msg'",
    "git push origin main",
    "gh pr merge 123",
    "python scripts/invoke_astra_portable.py",
    "while ($true) { git status; Start-Sleep 5 }",
]


@pytest.mark.parametrize("cmd", ADVERSARIAL_AND_MUTATING_CMDS)
def test_is_exempt_readonly_meta_cmd_rejects_adversarial_and_mutating(guard, cmd: str) -> None:
    assert guard._is_exempt_readonly_meta_cmd(cmd) is False


@pytest.mark.parametrize(
    "cmd",
    [
        "pytest tests/",
        "git commit -m 'msg'",
        "git push origin main",
        "gh pr merge 123",
        "fractalpus train",
        "python scripts/invoke_astra_portable.py",
        "while ($true) { git status; Start-Sleep 5 }",
    ],
)
def test_l1_hard_blocks_remain_enforced(guard, tmp_path: Path, cmd: str) -> None:
    art = tmp_path / "art_l1_hard_block"
    first = guard.handle_payload(_cmd_payload(tmp_path, art, "L1", cmd))
    assert "[L1-EXEC GUARD]" in str(first), (cmd, first)
    second = guard.handle_payload(_cmd_payload(tmp_path, art, "L1", cmd))
    assert "[L1-EXEC GUARD]" in str(second), (cmd, second)
    third = guard.handle_payload(_cmd_payload(tmp_path, art, "L1", cmd))
    assert third.get("decision") == "deny", (cmd, third)


def test_l1_unbranched_cmd_steps_still_increments_and_blocks_non_exempt(
    guard, tmp_path: Path
) -> None:
    art = tmp_path / "art_l1_non_exempt_cap"
    non_exempt = "git branch -D feature"
    for i in range(7):
        res = guard.handle_payload(_cmd_payload(tmp_path, art, "L1", non_exempt))
        assert res.get("decision") != "deny", (i + 1, res)

    eighth = guard.handle_payload(_cmd_payload(tmp_path, art, "L1", non_exempt))
    assert eighth.get("decision") == "deny", eighth


# ---------------------------------------------------------------------------
# Wave 26-B Bug #5 tests: worktree_ops (fail-closed)
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def _add_worktree(repo: Path, wt_path: Path, branch: str) -> Path:
    _git(repo, "worktree", "add", "-b", branch, str(wt_path), "main")
    return wt_path


class TestRemoveWorktreeSafe:
    def test_clean_removal(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        wt = _add_worktree(repo, tmp_path / "wt_clean", "feat-clean")
        assert wt.exists()

        res = remove_worktree_safe(wt, repo_root=repo, dry_run=False)
        assert res["removed"] is True
        assert res["ok"] is True
        assert not wt.exists()

    def test_dry_run_leaves_worktree_intact(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        wt = _add_worktree(repo, tmp_path / "wt_dry", "feat-dry")
        assert wt.exists()

        res = remove_worktree_safe(wt, repo_root=repo, dry_run=True)
        assert res.get("dry_run") is True
        assert res.get("removed") is False
        assert wt.exists()

    def test_repo_root_protection(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        res = remove_worktree_safe(repo, repo_root=repo, dry_run=False)
        assert res["removed"] is False
        assert res["ok"] is False
        assert res["reason_code"] == "protected_main"
        assert repo.exists()

    def test_transient_permission_error_retry_backoff_fails_closed(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        wt = _add_worktree(repo, tmp_path / "wt_retry", "feat-retry")

        from fractalpus.worktree_ops import _run_git as real_run_git

        def selective_run_git(cmd, *args, **kwargs):
            if "worktree" in cmd and "remove" in cmd:
                return subprocess.CompletedProcess(["git"], 1, "", "PermissionError: locked")
            return real_run_git(cmd, *args, **kwargs)

        with (
            patch("fractalpus.worktree_ops.time.sleep") as mock_sleep,
            patch("fractalpus.worktree_ops._run_git", side_effect=selective_run_git),
        ):
            res = remove_worktree_safe(wt, repo_root=repo, dry_run=False, max_retries=3)

        assert res["removed"] is False
        assert res["ok"] is False
        assert wt.exists()
        assert mock_sleep.call_count == 2
        delays = [c.args[0] for c in mock_sleep.call_args_list]
        assert delays[1] > delays[0]

    def test_git_worktree_prune_called(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        wt = _add_worktree(repo, tmp_path / "wt_prune", "feat-prune")

        with patch("fractalpus.worktree_ops.subprocess.run", wraps=subprocess.run) as mock_run:
            res = remove_worktree_safe(wt, repo_root=repo, dry_run=False, prune=True)

        assert res["removed"] is True
        assert res["pruned"] is True
        prune_calls = [
            c for c in mock_run.call_args_list
            if len(c.args) > 0 and isinstance(c.args[0], (list, tuple)) and "prune" in c.args[0]
        ]
        assert len(prune_calls) >= 1

    def test_unregistered_path_refusal(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        unregistered = tmp_path / "not_a_worktree"
        unregistered.mkdir()
        keep = unregistered / "keep.txt"
        keep.write_text("keep\n", encoding="utf-8")

        res = remove_worktree_safe(unregistered, repo_root=repo, dry_run=False)
        assert res["removed"] is False
        assert res.get("ok") is False
        assert res["reason_code"] == "unregistered_worktree"
        assert unregistered.exists()
        assert keep.exists()

    def test_symlink_or_junction_refusal(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        wt = _add_worktree(repo, tmp_path / "wt_target", "feat-target")
        keep = wt / "keep.txt"
        keep.write_text("keep\n", encoding="utf-8")

        link_path = tmp_path / "wt_link"
        try:
            os.symlink(wt, link_path, target_is_directory=True)
        except OSError:
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(wt)],
                check=True,
                capture_output=True,
            )

        res = remove_worktree_safe(link_path, repo_root=repo, dry_run=False)
        assert res["removed"] is False
        assert res.get("ok") is False
        assert res["reason_code"] == "symlink_or_reparse"
        assert wt.exists()
        assert keep.exists()

    def test_dirty_worktree_refusal(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        wt = _add_worktree(repo, tmp_path / "wt_dirty_refuse", "feat-dirty-refuse")
        dirty = wt / "dirty.txt"
        dirty.write_text("dirty\n", encoding="utf-8")

        res = remove_worktree_safe(wt, repo_root=repo, dry_run=False)
        assert res["removed"] is False
        assert res.get("ok") is False
        assert res["reason_code"] == "dirty_tree"
        assert wt.exists()
        assert dirty.exists()

    def test_locked_worktree_refusal(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        wt = _add_worktree(repo, tmp_path / "wt_locked_refuse", "feat-locked-refuse")
        _git(repo, "worktree", "lock", "--reason", "in use", str(wt))

        res = remove_worktree_safe(wt, repo_root=repo, dry_run=False)
        assert res["removed"] is False
        assert res.get("ok") is False
        assert res["reason_code"] == "worktree_locked"
        assert wt.exists()


class TestGcWorktrees:
    def test_gc_worktrees_merged_dirty_unmerged_and_dry_run(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        wt_root = tmp_path / "worktrees"
        wt_root.mkdir()

        # 1. Merged clean worktree -> should be removed when dry_run=False
        wt_merged = _add_worktree(repo, wt_root / "wt_merged", "feat-merged")

        # 2. Dirty uncommitted worktree -> should be skipped with dirty_tree
        wt_dirty = _add_worktree(repo, wt_root / "wt_dirty", "feat-dirty")
        (wt_dirty / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")

        # 3. Unmerged commit worktree -> ALWAYS skipped even if merged_only=False (fail-closed)
        wt_unmerged = _add_worktree(repo, wt_root / "wt_unmerged", "feat-unmerged")
        (wt_unmerged / "unmerged.txt").write_text("new commit\n", encoding="utf-8")
        _git(wt_unmerged, "add", "unmerged.txt")
        _git(wt_unmerged, "commit", "-m", "unmerged work")

        # Dry run first: nothing removed
        dry_report = gc_worktrees(
            repo_root=repo,
            worktree_root=wt_root,
            merged_only=True,
            dry_run=True,
            stale_hours=0,
            no_cooldown=True,
        )
        assert wt_merged.exists()
        assert wt_dirty.exists()
        assert wt_unmerged.exists()
        assert repo.exists()
        assert dry_report["removed"] == []
        assert dry_report["candidate_count"] == 1

        # Real run with merged_only=True
        report_merged_only = gc_worktrees(
            repo_root=repo,
            worktree_root=wt_root,
            merged_only=True,
            dry_run=False,
            stale_hours=0,
            no_cooldown=True,
        )
        assert not wt_merged.exists()
        assert wt_dirty.exists()
        assert wt_unmerged.exists()
        assert repo.exists()
        skipped = report_merged_only.get("skipped", [])
        assert any(s.get("reason_code") == "dirty_tree" for s in skipped)

        # Real run with merged_only=False -> STILL skips unmerged clean worktree (fail-closed)
        gc_worktrees(
            repo_root=repo,
            worktree_root=wt_root,
            merged_only=False,
            dry_run=False,
            stale_hours=0,
            no_cooldown=True,
        )
        assert wt_unmerged.exists()
        assert wt_dirty.exists()
        assert repo.exists()

    def test_worktree_root_scoping(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        wt_in_scope = _add_worktree(repo, tmp_path / "scoped" / "wt_in", "feat-in")
        wt_out_scope = _add_worktree(repo, tmp_path / "other" / "wt_out", "feat-out")

        gc_worktrees(
            repo_root=repo,
            worktree_root=tmp_path / "scoped",
            merged_only=True,
            dry_run=False,
            stale_hours=0,
            no_cooldown=True,
        )
        assert not wt_in_scope.exists()
        assert wt_out_scope.exists()
        assert repo.exists()

    def test_gc_worktrees_skips_locked(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        wt_root = tmp_path / "worktrees"
        wt_root.mkdir()

        wt_locked_plain = _add_worktree(repo, wt_root / "wt_locked_plain", "feat-locked-plain")
        _git(repo, "worktree", "lock", str(wt_locked_plain))

        wt_locked_reason = _add_worktree(repo, wt_root / "wt_locked_reason", "feat-locked-reason")
        _git(repo, "worktree", "lock", "--reason", "active shift", str(wt_locked_reason))

        report = gc_worktrees(
            repo_root=repo,
            worktree_root=wt_root,
            merged_only=True,
            dry_run=False,
            stale_hours=0,
            no_cooldown=True,
        )
        assert wt_locked_plain.exists()
        assert wt_locked_reason.exists()
        skipped = report.get("skipped", [])
        locked_codes = [s.get("reason_code") for s in skipped if s.get("reason_code") == "worktree_locked"]
        assert len(locked_codes) >= 2


class TestCliMain:
    def test_cli_dry_run_json(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        repo = _init_repo(tmp_path)
        _add_worktree(repo, tmp_path / "wt_cli", "feat-cli")

        exit_code = main(["--repo", str(repo), "--dry-run", "--stale-hours", "0", "--json"])
        assert exit_code == 0

        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert data["schema_version"] == "1.0"
        assert data["dry_run"] is True
        assert data["removed"] == []
        assert data["candidate_count"] == 1

    def test_cli_summary_compact_output(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _init_repo(tmp_path)
        wt_root = tmp_path / "worktrees"
        wt_root.mkdir()

        wt_clean = _add_worktree(repo, wt_root / "wt_clean", "feat-clean")
        wt_dirty = _add_worktree(repo, wt_root / "wt_dirty", "feat-dirty")
        (wt_dirty / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")

        wt_unmerged = _add_worktree(repo, wt_root / "wt_unmerged", "feat-unmerged")
        (wt_unmerged / "unmerged.txt").write_text("new commit\n", encoding="utf-8")
        _git(wt_unmerged, "add", "unmerged.txt")
        _git(wt_unmerged, "commit", "-m", "unmerged work")

        exit_code = main(
            [
                "--repo", str(repo),
                "--worktree-root", str(wt_root),
                "--dry-run",
                "--stale-hours", "0",
                "--summary",
            ]
        )
        assert exit_code == 0

        captured = capsys.readouterr()
        lines = captured.out.strip().splitlines()
        assert len(lines) == 1
        line = lines[0]
        assert line == "[DRY-RUN] clean=1 stale=1 dirty=1 reclaimable=1 errors=0"

        assert wt_clean.exists()
        assert wt_dirty.exists()
        assert wt_unmerged.exists()

    def test_cli_default_output_honest_dry_run(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _init_repo(tmp_path)
        _add_worktree(repo, tmp_path / "wt_default", "feat-default")

        exit_code = main(["--repo", str(repo), "--dry-run", "--stale-hours", "0"])
        assert exit_code == 0

        captured = capsys.readouterr()
        out = captured.out.strip()
        assert "[DRY-RUN]" in out
        assert "removed=0" in out
        assert "candidates=1" in out
