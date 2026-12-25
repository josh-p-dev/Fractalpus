"""Deterministic regression tests for Wave 6 crucible polyglot & CLI fixes."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus import capability_discovery, polyglot_onboard, worktree_ops  # noqa: E402
from scripts._sibling_loader import load_sibling_module  # noqa: E402

GH_BOARD_SCRIPT = REPO_ROOT / "scripts" / "gh_board.py"


def _load_gh_board() -> Any:
    return load_sibling_module("gh_board", base_dir=GH_BOARD_SCRIPT.parent, cache_name="gh_board_w6_test")


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


# ---------------------------------------------------------------------------
# 1. Nested 3-language polyglot repo_signals & ignored dependency dirs
# ---------------------------------------------------------------------------


def test_probe_environment_detects_nested_three_language_polyglot_and_ignores_vendor_dirs(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "poly_nested"
    (repo / "api").mkdir(parents=True)
    (repo / "api" / "service.py").write_text("def handle() -> int:\n    return 200\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_api_integration.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (repo / "cli").mkdir(parents=True)
    (repo / "cli" / "package.json").write_text('{"name": "cli", "version": "1.0.0"}\n', encoding="utf-8")
    (repo / "tools" / "digest_rs").mkdir(parents=True)
    (repo / "tools" / "digest_rs" / "Cargo.toml").write_text(
        '[package]\nname = "digest_rs"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    # Plant decoys inside ignored directories (go should NOT be detected).
    (repo / "node_modules" / "fake_go").mkdir(parents=True)
    (repo / "node_modules" / "fake_go" / "go.mod").write_text("module fake/nm\n", encoding="utf-8")
    (repo / "target" / "debug").mkdir(parents=True)
    (repo / "target" / "debug" / "go.mod").write_text("module fake/target\n", encoding="utf-8")
    (repo / ".venv" / "lib").mkdir(parents=True)
    (repo / ".venv" / "lib" / "go.mod").write_text("module fake/venv\n", encoding="utf-8")

    report = capability_discovery.probe_environment(repo, probe_bin=lambda _name: None, home_dir=tmp_path / "home")
    signals = report["repo_signals"]

    assert signals["python"] is True
    assert signals["rust"] is True
    assert signals["node_ts"] is True
    assert signals["go"] is False
    assert signals["languages"] == ["python", "rust", "node_ts"]


def test_probe_environment_ignores_languages_only_in_excluded_dirs(tmp_path: Path) -> None:
    repo = tmp_path / "vendor_only"
    repo.mkdir()
    (repo / "README.md").write_text("docs only\n", encoding="utf-8")

    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "package.json").write_text('{"name": "x"}\n', encoding="utf-8")
    (repo / "target" / "crate").mkdir(parents=True)
    (repo / "target" / "crate" / "Cargo.toml").write_text('[package]\nname = "x"\n', encoding="utf-8")
    (repo / ".venv" / "lib").mkdir(parents=True)
    (repo / ".venv" / "lib" / "mod.py").write_text("x = 1\n", encoding="utf-8")

    report = capability_discovery.probe_environment(repo, probe_bin=lambda _name: None, home_dir=tmp_path / "home")
    signals = report["repo_signals"]

    assert signals["python"] is False
    assert signals["rust"] is False
    assert signals["node_ts"] is False
    assert signals["go"] is False
    assert signals["languages"] == []


# ---------------------------------------------------------------------------
# 2. Linked git worktree inherits untracked primary .ops/ config & lockfile
# ---------------------------------------------------------------------------


def test_probe_environment_linked_worktree_inherits_primary_ops_and_respects_override(
    tmp_path: Path,
) -> None:
    primary = _init_git_repo(tmp_path / "primary_repo")
    ops_dir = primary / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"schema_version": "1.0", "org_name": "PrimaryOrg"}),
        encoding="utf-8",
    )
    (ops_dir / "fractalpus.lock.json").write_text(
        json.dumps(
            {
                "schema_version": "1.2",
                "repo": "acme/demo",
                "ref": "v3.1.0",
                "installed_version": "3.1.0",
            }
        ),
        encoding="utf-8",
    )
    assert _git(primary, "status", "--porcelain").startswith("?? .ops")

    wt_path = tmp_path / "linked_wt"
    _git(primary, "worktree", "add", "-b", "feat/inherit-ops", str(wt_path), "main")
    try:
        assert not (wt_path / ".ops").exists()
        inherited = capability_discovery.probe_environment(
            wt_path,
            probe_bin=lambda _name: None,
            home_dir=tmp_path / "home",
        )
        assert inherited["repo_signals"]["has_ops_config"] is True
        rcv = inherited["repo_config_version"]
        assert rcv["schema_version"] == "1.0"
        assert rcv["lock_schema_version"] == "1.2"
        assert rcv["lock_version"] in ("3.1.0", "v3.1.0")

        # Worktree-local .ops/fractalpus.json overrides primary while still inheriting lockfile.
        wt_ops = wt_path / ".ops"
        wt_ops.mkdir()
        (wt_ops / "fractalpus.json").write_text(
            json.dumps({"schema_version": "2.0", "org_name": "OverrideOrg"}),
            encoding="utf-8",
        )
        overridden = capability_discovery.probe_environment(
            wt_path,
            probe_bin=lambda _name: None,
            home_dir=tmp_path / "home",
        )
        assert overridden["repo_signals"]["has_ops_config"] is True
        rcv_override = overridden["repo_config_version"]
        assert rcv_override["schema_version"] == "2.0"
        assert rcv_override["lock_schema_version"] == "1.2"
        assert rcv_override["lock_version"] in ("3.1.0", "v3.1.0")
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt_path)],
            cwd=str(primary),
            capture_output=True,
            text=True,
            check=False,
        )


# ---------------------------------------------------------------------------
# 3. Wheel-safe subsystems.worktree_gc probe & callable API
# ---------------------------------------------------------------------------


def test_probe_worktree_gc_subsystem_wheel_safe_and_callable_dry_run(tmp_path: Path) -> None:
    empty_repo = tmp_path / "no_scripts_repo"
    _init_git_repo(empty_repo)
    assert not (empty_repo / "scripts").exists()

    probe = capability_discovery.probe_worktree_gc_subsystem(empty_repo)
    assert probe["available"] is True
    assert probe["enabled"] is True
    assert probe["host_supported"] is True
    assert probe["module"] == "fractalpus.worktree_ops"

    env_report = capability_discovery.probe_environment(
        empty_repo,
        probe_bin=lambda _name: None,
        home_dir=tmp_path / "home",
    )
    assert env_report["subsystems"]["worktree_gc"]["available"] is True
    assert env_report["subsystems"]["worktree_gc"]["module"] == "fractalpus.worktree_ops"

    assert callable(worktree_ops.worktree_gc)
    receipt = worktree_ops.worktree_gc(repo_root=empty_repo, dry_run=True, stale_hours=0)
    assert receipt["ok"] is True
    assert receipt["dry_run"] is True


# ---------------------------------------------------------------------------
# 4. polyglot_onboard prefers "python -m pytest" over "python -m unittest discover"
# ---------------------------------------------------------------------------


def test_polyglot_python_test_command_prefers_pytest_for_import_markers_and_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    no_which = lambda _name: None  # noqa: E731
    has_pytest_which = lambda name: "/usr/bin/pytest" if name == "pytest" else None  # noqa: E731

    # (a) tests/test_app.py imports pytest (no pytest in manifest, no pytest on PATH)
    repo_a = tmp_path / "case_import"
    (repo_a / "tests").mkdir(parents=True)
    (repo_a / "pyproject.toml").write_text('[project]\nname = "case-a"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo_a / "tests" / "test_app.py").write_text("import pytest\n\ndef test_a():\n    assert True\n", encoding="utf-8")
    assert polyglot_onboard.detect_python_test_command(repo_a, repo_a, which_fn=no_which) == "python -m pytest"
    monkeypatch.setattr(polyglot_onboard.shutil, "which", no_which)
    stack_a = polyglot_onboard._detect_python_stack(repo_a, repo_a)
    assert stack_a is not None and stack_a["test_cmd"] == "python -m pytest"

    # (b1) pytest.ini
    repo_b1 = tmp_path / "case_ini"
    repo_b1.mkdir()
    (repo_b1 / "pyproject.toml").write_text('[project]\nname = "case-b1"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo_b1 / "pytest.ini").write_text("[pytest]\naddopts = -q\n", encoding="utf-8")
    assert polyglot_onboard.detect_python_test_command(repo_b1, repo_b1, which_fn=no_which) == "python -m pytest"

    # (b2) conftest.py
    repo_b2 = tmp_path / "case_conftest"
    repo_b2.mkdir()
    (repo_b2 / "pyproject.toml").write_text('[project]\nname = "case-b2"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo_b2 / "conftest.py").write_text("# fixtures\n", encoding="utf-8")
    assert polyglot_onboard.detect_python_test_command(repo_b2, repo_b2, which_fn=no_which) == "python -m pytest"

    # (b3) [tool.pytest...] in pyproject.toml
    repo_b3 = tmp_path / "case_pyproject"
    repo_b3.mkdir()
    (repo_b3 / "pyproject.toml").write_text(
        '[project]\nname = "case-b3"\nversion = "0.1.0"\n\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
        encoding="utf-8",
    )
    assert polyglot_onboard.detect_python_test_command(repo_b3, repo_b3, which_fn=no_which) == "python -m pytest"

    # (c) pytest on PATH alongside Python tests
    repo_c = tmp_path / "case_which"
    (repo_c / "tests").mkdir(parents=True)
    (repo_c / "pyproject.toml").write_text('[project]\nname = "case-c"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo_c / "tests" / "test_plain.py").write_text("def test_c():\n    assert 1 == 1\n", encoding="utf-8")
    assert polyglot_onboard.detect_python_test_command(repo_c, repo_c, which_fn=has_pytest_which) == "python -m pytest"
    stacks_c = polyglot_onboard.detect_polyglot_stacks(repo_c)
    # Also verify with a controlled empty PATH that fallback is deterministic.
    monkeypatch.setenv("PATH", "")
    stack_fb_check = polyglot_onboard._detect_python_stack(repo_c, repo_c)
    assert stack_fb_check is not None and stack_fb_check["test_cmd"] == "python -m unittest discover"
    assert isinstance(stacks_c, list) and len(stacks_c) == 1

    # Fallback: no pytest markers, no pytest import, and which_fn returns None
    repo_fb = tmp_path / "case_fallback"
    (repo_fb / "tests").mkdir(parents=True)
    (repo_fb / "pyproject.toml").write_text('[project]\nname = "case-fb"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo_fb / "tests" / "test_unit.py").write_text(
        "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
        encoding="utf-8",
    )
    assert (
        polyglot_onboard.detect_python_test_command(repo_fb, repo_fb, which_fn=no_which)
        == "python -m unittest discover"
    )
    monkeypatch.setenv("PATH", "")
    stack_fb = polyglot_onboard._detect_python_stack(repo_fb, repo_fb)
    assert stack_fb is not None and stack_fb["test_cmd"] == "python -m unittest discover"


# ---------------------------------------------------------------------------
# 5. gh_board CLI help preserves "fractalpus board" prefix when wrapped
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv0",
    [
        "fractalpus",
        "fractalpus.exe",
        "fractalpus board",
        r"C:\venv\Scripts\fractalpus.exe",
        "/usr/local/bin/fractalpus",
        "fractalpus_cli.py",
    ],
)
def test_gh_board_pr_closes_help_preserves_board_prefix(
    argv0: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load_gh_board()
    monkeypatch.setattr(sys, "argv", [argv0, "pr-closes", "--help"])
    with pytest.raises(SystemExit) as exc_info:
        mod.main(["pr-closes", "--help"])
    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert "usage: fractalpus board pr-closes" in out


def test_gh_board_direct_script_help_preserves_gh_board_prog() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(GH_BOARD_SCRIPT), "pr-closes", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "usage: gh_board.py pr-closes" in proc.stdout


# ---------------------------------------------------------------------------
# 6. gh_board --self-test exits 0 with empty stderr and PASS: in stdout
# ---------------------------------------------------------------------------


def test_gh_board_self_test_clean_stderr() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(GH_BOARD_SCRIPT), "--self-test"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert proc.stderr == "", f"expected empty stderr, got {proc.stderr!r}"
    assert "PASS:" in proc.stdout


# ---------------------------------------------------------------------------
# 7. Live CLI seams: _collect_capabilities worktree inheritance, wheel-safe
#    worktree_gc, and repo_profiler pytest preference (#1675, #1678)
# ---------------------------------------------------------------------------


def test_cli_collect_capabilities_linked_worktree_inherits_primary_ops_and_override(
    tmp_path: Path,
) -> None:
    from scripts import fractalpus_cli

    primary = _init_git_repo(tmp_path / "cli_primary_repo")
    ops_dir = primary / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"schema_version": "1.0", "org_name": "PrimaryCLIOrg"}),
        encoding="utf-8",
    )
    (ops_dir / "fractalpus.lock.json").write_text(
        json.dumps(
            {
                "schema_version": "1.2",
                "installed_version": "3.1.0",
            }
        ),
        encoding="utf-8",
    )
    assert _git(primary, "status", "--porcelain").startswith("?? .ops")

    wt_path = tmp_path / "cli_linked_wt"
    _git(primary, "worktree", "add", "-b", "feat/cli-inherit-ops", str(wt_path), "main")
    try:
        assert not (wt_path / ".ops").exists()
        inherited = fractalpus_cli._collect_capabilities(wt_path, REPO_ROOT)
        rcv = inherited["repo_config_version"]
        assert rcv["schema_version"] == "1.0"
        assert rcv["lock_version"] == "3.1.0"
        assert rcv["lock_schema_version"] == "1.2"

        # Worktree-local .ops/fractalpus.json overrides primary while inheriting lockfile.
        wt_ops = wt_path / ".ops"
        wt_ops.mkdir()
        (wt_ops / "fractalpus.json").write_text(
            json.dumps({"schema_version": "2.5", "org_name": "WorktreeOverrideOrg"}),
            encoding="utf-8",
        )
        overridden = fractalpus_cli._collect_capabilities(wt_path, REPO_ROOT)
        rcv_override = overridden["repo_config_version"]
        assert rcv_override["schema_version"] == "2.5"
        assert rcv_override["lock_version"] == "3.1.0"
        assert rcv_override["lock_schema_version"] == "1.2"
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt_path)],
            cwd=str(primary),
            capture_output=True,
            text=True,
            check=False,
        )


def test_cli_collect_capabilities_worktree_gc_wheel_safe_with_empty_plugin_root(
    tmp_path: Path,
) -> None:
    from scripts import fractalpus_cli

    repo = _init_git_repo(tmp_path / "wheel_repo")
    fake_empty_plugin_root = tmp_path / "fake_empty_plugin_root"
    fake_empty_plugin_root.mkdir()
    assert not (fake_empty_plugin_root / "scripts").exists()
    assert not (REPO_ROOT / "scripts" / "worktree_gc.py").exists()

    caps = fractalpus_cli._collect_capabilities(repo, fake_empty_plugin_root)
    assert caps["subsystems"]["worktree_gc"]["available"] is True
    assert caps["subsystems"]["worktree_gc"]["enabled"] is True


def test_repo_profiler_prefers_pytest_for_polyglot_repo_importing_pytest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import repo_profiler

    polyglot_repo = tmp_path / "polyglot_pytest_repo"
    (polyglot_repo / "api").mkdir(parents=True)
    (polyglot_repo / "api" / "service.py").write_text(
        "def health() -> dict[str, str]:\n    return {'status': 'ok'}\n",
        encoding="utf-8",
    )
    (polyglot_repo / "tests").mkdir(parents=True)
    (polyglot_repo / "tests" / "test_api_integration.py").write_text(
        "import pytest\n\ndef test_health():\n    assert True\n",
        encoding="utf-8",
    )
    (polyglot_repo / "cli").mkdir(parents=True)
    (polyglot_repo / "cli" / "package.json").write_text(
        json.dumps({"name": "cli", "version": "1.0.0", "scripts": {"test": "node --test"}}),
        encoding="utf-8",
    )
    (polyglot_repo / "tools" / "digest_rs").mkdir(parents=True)
    (polyglot_repo / "tools" / "digest_rs" / "Cargo.toml").write_text(
        '[package]\nname = "digest_rs"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    # Even without pytest on PATH, importing pytest in tests/test_api_integration.py
    # must select python -m pytest (not unittest).
    monkeypatch.setattr(polyglot_onboard.shutil, "which", lambda _name: None)
    profile = repo_profiler.profile_repo(polyglot_repo)
    test_cmds = profile["commands"]["test"]
    assert any("pytest" in cmd for cmd in test_cmds), f"expected pytest in {test_cmds!r}"
    assert not any("unittest" in cmd for cmd in test_cmds), f"unexpected unittest in {test_cmds!r}"
    assert "python -m pytest" in test_cmds
