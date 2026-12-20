"""Hermetic regression tests for W13.7 end-user CLI ergonomics.

Group A: scripts/merge_train.py
  1. Impacted ci_router.select_impacted_tests default when --test-cmd is omitted (None).
  2. Fallback behavior (full_matrix_required=True, no runnable targets / exception,
     non-pytest default_test_cmd preserved, bare unconfigured repo skips cleanly).
  3. Explicit --test-cmd "<cmd>" and --test-cmd "" bypass ci_router completely.
  4. Streamed unbuffered stdout/stderr when stream_output=True:
     - PYTHONUNBUFFERED=1 injected into subprocess env.
     - stdout and stderr lines streamed live to sys.stderr (never sys.stdout) with flush=True.
     - captured test_stdout_tail / test_stderr_tail receipts still contain the output.
     - merge_train.py run --json keeps stdout 100% valid JSON while test output streams to stderr.
     - timeout + process group kill returns exit code 124 and appends timeout message.

Group B: scripts/fractalpus_cli.py
  1. fractalpus init --auto with no positional repo_dir defaults to cwd (.) and succeeds.
  2. Fresh Day-1 init --auto writes .ops/fractalpus.lock.json atomically so doctor --json
     passes config_lock_sync with zero WARN.
  3. doctor --json ignores .fractalpus.staging-* in plugin_conflicts (no false WARN),
     and cmd_install cleans stale .fractalpus.staging-* directories.
  4. doctor --json repo_toolchains maps language names (rust -> rustc, python -> python,
     typescript/javascript -> node) and never passes relative paths or Cargo workspace crate
     names to shutil.which.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ci_router  # noqa: E402
import fractalpus_cli  # noqa: E402
import merge_train  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path, *, with_tests: bool = True, config: dict[str, Any] | None = None) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.local")

    if config is not None:
        ops_dir = repo / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(json.dumps(config, indent=2), encoding="utf-8")

    if with_tests:
        tests_dir = repo / "tests"
        tests_dir.mkdir(parents=True, exist_ok=True)
        (tests_dir / "test_alpha.py").write_text(
            "from pathlib import Path\n"
            "def test_alpha():\n"
            "    Path('marker_alpha.txt').write_text('ran', encoding='utf-8')\n"
            "    assert True\n",
            encoding="utf-8",
        )
        (tests_dir / "test_beta.py").write_text(
            "from pathlib import Path\n"
            "def test_beta():\n"
            "    Path('marker_beta.txt').write_text('ran', encoding='utf-8')\n"
            "    assert True\n",
            encoding="utf-8",
        )

    (repo / "README.md").write_text("# test repo\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _create_branch_with_change(repo: Path, branch: str, rel_path: str, content: str) -> None:
    _git(repo, "checkout", "-b", branch, "main")
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", f"update {rel_path}")
    _git(repo, "checkout", "main")


class _FlushRecordingStream(io.StringIO):
    """StringIO that tracks flush() calls."""

    def __init__(self) -> None:
        super().__init__()
        self.flush_count = 0

    def flush(self) -> None:
        self.flush_count += 1
        super().flush()


# ---------------------------------------------------------------------------
# Group A: scripts/merge_train.py
# ---------------------------------------------------------------------------


class TestMergeTrainImpactedTests:
    def test_default_narrows_to_impacted_pytest_target(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = _init_git_repo(tmp_path / "repo", with_tests=True)
        wt_root = tmp_path / "wt"
        _create_branch_with_change(
            repo,
            "feat/alpha-only",
            "tests/test_alpha.py",
            "from pathlib import Path\n"
            "def test_alpha():\n"
            "    Path(r'" + str(tmp_path / "alpha_ran.txt") + "').write_text('ok', encoding='utf-8')\n"
            "    assert True\n",
        )

        called: list[list[str]] = []
        orig_select = ci_router.select_impacted_tests

        def _spy_select(repo_root: Path | str, changed_files: list[str]) -> dict[str, Any]:
            called.append(list(changed_files))
            return {
                "full_matrix_required": False,
                "reason": "narrowed to alpha",
                "changed_files": list(changed_files),
                "pytest_targets": ["tests/test_alpha.py"],
                "high_risk_matches": [],
            }

        monkeypatch.setattr(ci_router, "select_impacted_tests", _spy_select)
        receipt = merge_train.run_merge_train(
            branches=["feat/alpha-only"],
            base="main",
            test_cmd=None,
            repo_root=repo,
            worktree_root=wt_root,
            astra_policy="off",
        )
        assert receipt["status"] == "pass"
        assert called, "expected ci_router.select_impacted_tests to be called when test_cmd is None"
        assert (tmp_path / "alpha_ran.txt").is_file()
        assert not (tmp_path / "beta_ran.txt").is_file()
        assert orig_select is not None

    def test_fallback_when_full_matrix_required(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        marker = tmp_path / "full_matrix.txt"
        fallback_cmd = f'"{sys.executable}" -c "from pathlib import Path; Path(r\'{marker}\').write_text(\'full\', encoding=\'utf-8\')"'
        repo = _init_git_repo(
            tmp_path / "repo",
            with_tests=True,
            config={"merge_train": {"default_test_cmd": fallback_cmd}},
        )
        wt_root = tmp_path / "wt"
        _create_branch_with_change(repo, "feat/core", "README.md", "# changed\n")

        monkeypatch.setattr(
            ci_router,
            "select_impacted_tests",
            lambda _r, _c: {
                "full_matrix_required": True,
                "reason": "high-risk change",
                "changed_files": ["README.md"],
                "pytest_targets": ["tests"],
                "high_risk_matches": ["README.md"],
            },
        )
        receipt = merge_train.run_merge_train(
            branches=["feat/core"],
            base="main",
            test_cmd=None,
            repo_root=repo,
            worktree_root=wt_root,
            astra_policy="off",
        )
        assert receipt["status"] == "pass"
        assert marker.is_file()

    def test_fallback_when_no_targets_or_exception(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        marker_empty = tmp_path / "empty_targets.txt"
        cmd_empty = f'"{sys.executable}" -c "from pathlib import Path; Path(r\'{marker_empty}\').write_text(\'ok\', encoding=\'utf-8\')"'
        repo = _init_git_repo(
            tmp_path / "repo",
            with_tests=True,
            config={"merge_train": {"default_test_cmd": cmd_empty}},
        )
        wt_root = tmp_path / "wt"
        _create_branch_with_change(repo, "feat/docs", "docs.md", "hello\n")

        monkeypatch.setattr(
            ci_router,
            "select_impacted_tests",
            lambda _r, _c: {
                "full_matrix_required": False,
                "reason": "no runnable targets",
                "changed_files": ["docs.md"],
                "pytest_targets": [],
                "high_risk_matches": [],
            },
        )
        r1 = merge_train.run_merge_train(
            branches=["feat/docs"],
            base="main",
            test_cmd=None,
            repo_root=repo,
            worktree_root=wt_root,
            astra_policy="off",
        )
        assert r1["status"] == "pass"
        assert marker_empty.is_file()

        def _boom(_r: Any, _c: Any) -> dict[str, Any]:
            raise RuntimeError("router exploded")

        marker_empty.unlink()
        monkeypatch.setattr(ci_router, "select_impacted_tests", _boom)
        r2 = merge_train.run_merge_train(
            branches=["feat/docs"],
            base="main",
            test_cmd=None,
            repo_root=repo,
            worktree_root=wt_root,
            astra_policy="off",
        )
        assert r2["status"] == "pass"
        assert marker_empty.is_file()

    def test_non_pytest_default_test_cmd_preserved(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Avoid embedding tmp_path (which contains "pytest-of-...") inside the command string.
        custom_cmd = f'"{sys.executable}" -c "print(\'CUSTOM_RUNNER_OK\')"'
        repo = _init_git_repo(
            tmp_path / "repo",
            with_tests=True,
            config={"merge_train": {"default_test_cmd": custom_cmd}},
        )
        wt_root = tmp_path / "wt"
        _create_branch_with_change(repo, "feat/change", "tests/test_alpha.py", "def test_alpha(): assert True\n")

        monkeypatch.setattr(
            ci_router,
            "select_impacted_tests",
            lambda _r, _c: {
                "full_matrix_required": False,
                "reason": "matched alpha",
                "changed_files": ["tests/test_alpha.py"],
                "pytest_targets": ["tests/test_alpha.py"],
                "high_risk_matches": [],
            },
        )
        receipt = merge_train.run_merge_train(
            branches=["feat/change"],
            base="main",
            test_cmd=None,
            repo_root=repo,
            worktree_root=wt_root,
            astra_policy="off",
        )
        assert receipt["status"] == "pass"
        assert "CUSTOM_RUNNER_OK" in receipt["test_stdout_tail"]

    def test_bare_unconfigured_repo_skips_tests_cleanly(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "bare_repo", with_tests=False, config=None)
        wt_root = tmp_path / "wt"
        _create_branch_with_change(repo, "feat/readme", "README.md", "# updated\n")

        receipt = merge_train.run_merge_train(
            branches=["feat/readme"],
            base="main",
            test_cmd=None,
            repo_root=repo,
            worktree_root=wt_root,
            astra_policy="off",
        )
        assert receipt["status"] == "pass"

    @pytest.mark.parametrize("explicit_cmd", [f'"{sys.executable}" -c "print(\'explicit\')"', ""])
    def test_explicit_test_cmd_bypasses_ci_router(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit_cmd: str
    ) -> None:
        repo = _init_git_repo(tmp_path / "repo", with_tests=True)
        wt_root = tmp_path / "wt"
        _create_branch_with_change(repo, "feat/bypass", "tests/test_alpha.py", "def test_alpha(): assert True\n")

        def _should_not_be_called(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("ci_router.select_impacted_tests must not be called for explicit --test-cmd")

        monkeypatch.setattr(ci_router, "select_impacted_tests", _should_not_be_called)
        receipt = merge_train.run_merge_train(
            branches=["feat/bypass"],
            base="main",
            test_cmd=explicit_cmd,
            repo_root=repo,
            worktree_root=wt_root,
            astra_policy="off",
        )
        assert receipt["status"] == "pass"

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            ("pytest", True),
            ("pytest -q", True),
            ("python -m pytest", True),
            ("python -B -m pytest -q", True),
            ("python3 -m pytest --quiet", True),
            ("pytest && npm test", False),
            ("pytest -k alpha", False),
            ("pytest --maxfail=1", False),
            ("pytest tests/unit", False),
            ("FOO=1 pytest", False),
        ],
    )
    def test_is_standalone_default_pytest_cmd(self, cmd: str, expected: bool) -> None:
        assert merge_train._is_standalone_default_pytest_cmd(cmd) is expected

    def test_composite_and_custom_pytest_commands_preserved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _init_git_repo(tmp_path / "repo", with_tests=True)
        monkeypatch.setattr(
            ci_router,
            "select_impacted_tests",
            lambda _r, _c: {
                "full_matrix_required": False,
                "reason": "narrowed",
                "changed_files": ["tests/test_alpha.py"],
                "pytest_targets": ["tests/test_alpha.py"],
                "high_risk_matches": [],
            },
        )
        for cmd in ("pytest && npm test", "pytest -k alpha", "pytest --maxfail=1", "pytest tests/unit", "FOO=1 pytest"):
            resolved = merge_train._resolve_impacted_test_cmd(repo, repo, ["tests/test_alpha.py"], cmd)
            assert resolved == cmd

    @pytest.mark.parametrize("test_rel", ["tests/integration.rs", "tests/app.test.js"])
    def test_unconfigured_non_python_tests_dir_skips_pytest_cleanly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, test_rel: str
    ) -> None:
        repo = _init_git_repo(tmp_path / "non_py_repo", with_tests=False, config=None)
        target = repo / test_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("// non-python test\n", encoding="utf-8")
        _git(repo, "add", test_rel)
        _git(repo, "commit", "-m", f"add {test_rel}")

        _create_branch_with_change(repo, "feat/update", "README.md", "# updated\n")

        monkeypatch.setattr(
            ci_router,
            "select_impacted_tests",
            lambda _r, _c: {
                "full_matrix_required": False,
                "reason": "fallback tests dir",
                "changed_files": ["README.md"],
                "pytest_targets": ["tests"],
                "high_risk_matches": [],
            },
        )
        receipt = merge_train.run_merge_train(
            branches=["feat/update"],
            base="main",
            test_cmd=None,
            repo_root=repo,
            worktree_root=tmp_path / "wt",
            astra_policy="off",
        )
        assert receipt["status"] == "pass"
        assert receipt["test_returncode"] is None

    def test_unconfigured_repo_with_pytest_ini_still_selects_pytest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _init_git_repo(tmp_path / "pytest_ini_repo", with_tests=False, config=None)
        (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        _git(repo, "add", "pytest.ini")
        _git(repo, "commit", "-m", "add pytest.ini")

        monkeypatch.setattr(
            ci_router,
            "select_impacted_tests",
            lambda _r, _c: {
                "full_matrix_required": False,
                "reason": "no targets",
                "changed_files": ["README.md"],
                "pytest_targets": [],
                "high_risk_matches": [],
            },
        )
        resolved = merge_train._resolve_impacted_test_cmd(repo, repo, ["README.md"], None)
        assert "-m" in resolved and "pytest" in resolved

    @pytest.mark.parametrize("configured_cmd", [None, "pytest -q"])
    def test_crosscheck_does_not_receive_narrowed_merged_only_cmd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured_cmd: str | None
    ) -> None:
        config = {"merge_train": {"default_test_cmd": configured_cmd}} if configured_cmd is not None else None
        repo = _init_git_repo(tmp_path / "repo", with_tests=False, config=config)
        _create_branch_with_change(
            repo,
            "feat/new-test",
            "tests/test_merged_only.py",
            "def test_merged_only():\n    assert True\n",
        )

        monkeypatch.setattr(
            ci_router,
            "select_impacted_tests",
            lambda _r, _c: {
                "full_matrix_required": False,
                "reason": "merged-only test",
                "changed_files": ["tests/test_merged_only.py"],
                "pytest_targets": ["tests/test_merged_only.py"],
                "high_risk_matches": [],
            },
        )

        seen_test_cmds: list[str] = []

        def _fake_crosscheck(**kwargs: Any) -> dict[str, Any]:
            seen_test_cmds.append(str(kwargs.get("test_cmd", "")))
            return {
                "enabled": True,
                "ran": False,
                "passed": True,
                "status": "skipped",
                "reason": "spy",
                "variants": [],
            }

        monkeypatch.setattr(merge_train, "_run_behavioral_crosscheck", _fake_crosscheck)
        receipt = merge_train.run_merge_train(
            branches=["feat/new-test"],
            base="main",
            test_cmd=None,
            repo_root=repo,
            worktree_root=tmp_path / "wt",
            crosscheck=True,
            astra_policy="off",
        )
        assert receipt["status"] == "pass"
        assert len(seen_test_cmds) == 1
        assert "test_merged_only.py" not in seen_test_cmds[0]
        assert seen_test_cmds[0] == (configured_cmd or "")


class TestMergeTrainStreamedOutput:
    def test_stream_output_injects_unbuffered_and_streams_to_stderr(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_out = _FlushRecordingStream()
        fake_err = _FlushRecordingStream()
        monkeypatch.setattr(sys, "stdout", fake_out)
        monkeypatch.setattr(sys, "stderr", fake_err)

        cmd = (
            f'"{sys.executable}" -c '
            '"import os, sys; '
            "print('ENV_UNBUFFERED=' + os.environ.get('PYTHONUNBUFFERED', '')); "
            "print('ERR_LINE', file=sys.stderr)\""
        )
        rc, out_tail, err_tail = merge_train._run_cmd_with_pg_kill(
            cmd, cwd=tmp_path, timeout=30, stream_output=True
        )
        assert rc == 0
        assert "ENV_UNBUFFERED=1" in out_tail
        assert "ERR_LINE" in err_tail
        assert fake_out.getvalue() == ""
        assert "ENV_UNBUFFERED=1" in fake_err.getvalue()
        assert "ERR_LINE" in fake_err.getvalue()
        assert fake_err.flush_count >= 1

    def test_stream_output_timeout_returns_124_and_appends_message(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_err = _FlushRecordingStream()
        monkeypatch.setattr(sys, "stderr", fake_err)

        cmd = f'"{sys.executable}" -c "import time; print(\'before_sleep\', flush=True); time.sleep(30)"'
        rc, out_tail, err_tail = merge_train._run_cmd_with_pg_kill(
            cmd, cwd=tmp_path, timeout=1, stream_output=True
        )
        assert rc == 124
        assert "timed out after 1s" in err_tail
        assert "before_sleep" in out_tail or "before_sleep" in fake_err.getvalue()

    def test_run_json_keeps_stdout_valid_json_while_streaming_to_stderr(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "repo", with_tests=False)
        wt_root = tmp_path / "wt"
        _create_branch_with_change(repo, "feat/json", "README.md", "# json test\n")

        cmd = [
            sys.executable,
            "-B",
            str(SCRIPTS_DIR / "merge_train.py"),
            "run",
            "--branches",
            "feat/json",
            "--base",
            "main",
            "--repo-root",
            str(repo),
            "--worktree-root",
            str(wt_root),
            "--test-cmd",
            f'"{sys.executable}" -c "print(\'NOISE_ON_STDOUT\')"',
            "--astra-policy",
            "off",
            "--json",
        ]
        proc = subprocess.run(
            cmd,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        assert proc.stdout.lstrip().startswith("{")
        payload = json.loads(proc.stdout)
        assert payload["status"] == "pass"
        assert "NOISE_ON_STDOUT" in payload["test_stdout_tail"]
        assert "NOISE_ON_STDOUT" in proc.stderr


# ---------------------------------------------------------------------------
# Group B: scripts/fractalpus_cli.py
# ---------------------------------------------------------------------------


class TestFractalpusCliErgonomics:
    def test_init_auto_without_positional_repo_dir_defaults_to_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "my_proj"
        target.mkdir(parents=True, exist_ok=True)
        monkeypatch.chdir(target)

        parser = fractalpus_cli.build_parser()
        args = parser.parse_args(["init", "--auto"])
        assert getattr(args, "repo_dir", ".") == "."
        rc = fractalpus_cli.cmd_init(args)
        assert rc == 0
        assert (target / ".ops" / "fractalpus.json").is_file()

    def test_fresh_init_auto_writes_lock_file_and_doctor_passes_config_lock_sync(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        target = tmp_path / "day1_proj"
        target.mkdir(parents=True, exist_ok=True)
        monkeypatch.chdir(target)

        parser = fractalpus_cli.build_parser()
        init_args = parser.parse_args(["init", "--auto"])
        assert fractalpus_cli.cmd_init(init_args) == 0

        lock_path = target / ".ops" / "fractalpus.lock.json"
        assert lock_path.is_file(), "init --auto should write .ops/fractalpus.lock.json"
        capsys.readouterr()

        doc_args = parser.parse_args(["doctor", "--repo", str(target), "--json"])
        fractalpus_cli.cmd_doctor(doc_args)
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        checks = {c["name"]: c for c in payload.get("checks", [])}
        assert "config_lock_sync" in checks
        assert checks["config_lock_sync"]["status"] == "PASS"

    def test_doctor_ignores_staging_dirs_and_install_cleans_stale_staging(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        plugins_dir = tmp_path / "plugins"
        plugins_dir.mkdir(parents=True, exist_ok=True)
        stale = plugins_dir / ".fractalpus.staging-abc123"
        stale.mkdir(parents=True, exist_ok=True)
        (stale / "marker.txt").write_text("stale", encoding="utf-8")
        old_ts = time.time() - 600
        os.utime(stale, (old_ts, old_ts))

        repo = tmp_path / "repo"
        repo.mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr(fractalpus_cli, "_default_plugins_parent_dir", lambda: plugins_dir)
        parser = fractalpus_cli.build_parser()
        doc_args = parser.parse_args(["doctor", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json"])
        fractalpus_cli.cmd_doctor(doc_args)
        payload = json.loads(capsys.readouterr().out)
        checks = {c["name"]: c for c in payload.get("checks", [])}
        assert "plugin_conflicts" in checks
        assert checks["plugin_conflicts"]["status"] == "PASS"

        install_args = argparse.Namespace(
            mode="copy",
            target=str(plugins_dir / "fractalpus"),
            force=True,
        )
        # Only verify stale staging cleanup if cmd_install runs with the patched plugins_dir.
        rc = fractalpus_cli.cmd_install(install_args)
        assert rc == 0
        assert not stale.exists(), "cmd_install should clean stale .fractalpus.staging-* directories"

    def test_install_preserves_active_staging_and_scopes_target_prefix(self, tmp_path: Path) -> None:
        plugins_dir = tmp_path / "plugins"
        plugins_dir.mkdir(parents=True, exist_ok=True)
        old_ts = time.time() - 600

        active = plugins_dir / ".fractalpus.staging-active"
        active.mkdir()
        (active / "marker.txt").write_text("active", encoding="utf-8")

        stale_fp = plugins_dir / ".fractalpus.staging-old"
        stale_fp.mkdir()
        (stale_fp / "marker.txt").write_text("old", encoding="utf-8")
        os.utime(stale_fp, (old_ts, old_ts))

        rc = fractalpus_cli.cmd_install(
            argparse.Namespace(mode="copy", target=str(plugins_dir / "fractalpus"), force=True)
        )
        assert rc == 0
        assert active.exists(), "fresh staging dir must be preserved"
        assert not stale_fp.exists(), "stale staging dir must be removed"

        sibling_stale = plugins_dir / ".fractalpus.staging-sibling"
        sibling_stale.mkdir()
        os.utime(sibling_stale, (old_ts, old_ts))

        other_stale = plugins_dir / ".otherplugin.staging-old"
        other_stale.mkdir()
        os.utime(other_stale, (old_ts, old_ts))

        rc_other = fractalpus_cli.cmd_install(
            argparse.Namespace(mode="copy", target=str(plugins_dir / "otherplugin"), force=True)
        )
        assert rc_other == 0
        assert sibling_stale.exists(), "other target install must preserve .fractalpus.staging-*"
        assert not other_stale.exists(), "other target install must remove stale .otherplugin.staging-*"

        fractalpus_cli._cleanup_stale_staging_dirs(plugins_dir, target_name="fractalpus", stale_after_s=0)
        assert not active.exists(), "stale_after_s=0 should remove fresh matching staging dir"
        assert not sibling_stale.exists(), "stale_after_s=0 should remove matching sibling staging dir"

    def test_doctor_repo_toolchains_maps_languages_and_skips_paths_or_crates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "polyglot_repo"
        ops_dir = repo / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        profile = {
            "primary_stack": "Rust",
            "languages": ["rust", "python", "typescript", "javascript"],
            "frameworks": [],
            "package_managers": [],
            "commands": {"build": [], "test": [], "lint": [], "typecheck": []},
            "monorepo": {
                "is_monorepo": True,
                "tool": "cargo",
                "workspaces": ["crates/fractalpus-cul", "fractalpus-cul"],
            },
            "packages": [],
            "risk_globs": [],
        }
        (ops_dir / "repo_profile.json").write_text(json.dumps(profile, indent=2), encoding="utf-8")

        which_calls: list[str] = []
        real_which = shutil.which

        def _spy_which(name: str, *args: Any, **kwargs: Any) -> str | None:
            which_calls.append(name)
            return real_which(name, *args, **kwargs)

        monkeypatch.setattr(shutil, "which", _spy_which)
        parser = fractalpus_cli.build_parser()
        doc_args = parser.parse_args(["doctor", "--repo", str(repo), "--json"])
        fractalpus_cli.cmd_doctor(doc_args)
        _ = json.loads(capsys.readouterr().out)

        assert "crates/fractalpus-cul" not in which_calls
        assert "fractalpus-cul" not in which_calls
        # Language names should be mapped to real binary names, never raw "rust"/"typescript"/"javascript".
        assert "rust" not in which_calls
        assert "typescript" not in which_calls
        assert "javascript" not in which_calls
