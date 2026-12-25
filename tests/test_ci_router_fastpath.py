"""Wave 5 tests for fast-path and AST-incremental routing in scripts/ci_router.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) in sys.path:
    sys.path.remove(str(ROOT))
sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import ci_router  # noqa: E402

_FULL_MATRIX_SHARDS = "[1,2,3,4]"
_SINGLE_SHARD = "[1]"
_RELEASE_TARGET_TESTS = (
    "tests/test_packaging_and_hygiene.py",
    "tests/test_wave4_onboarding_hygiene.py",
    "tests/test_check_release_parity.py",
    "tests/test_svg_readme_showcase.py",
)

_BASE_PYPROJECT = """[build-system]
requires = ["setuptools>=68.0"]
build-backend = "setuptools.build_meta"

[project]
name = "demo-pkg"
version = "1.0.0"
description = "Demo package"
dependencies = []

[project.optional-dependencies]
dev = ["pytest>=8.0"]

[tool.setuptools.packages.find]
include = ["demo*"]
"""

_BASE_PLUGIN_JSON: dict[str, Any] = {
    "name": "demo-plugin",
    "version": "1.0.0",
    "description": "Demo plugin",
    "hooks": {"pre": "hooks/pre.py"},
    "scripts": {"check": "scripts/check.py"},
}


@pytest.fixture(autouse=True)
def _clear_ci_full_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests hermetic even if the caller environment sets CI/tag env vars."""
    for var in (
        "FRACTALPUS_CI_FULL",
        "GITHUB_REF",
        "GITHUB_REF_TYPE",
        "GITHUB_EVENT_NAME",
        "GITHUB_BASE_REF",
        "GITHUB_HEAD_REF",
    ):
        monkeypatch.delenv(var, raising=False)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )


def _init_release_repo(repo: Path) -> None:
    """Create a minimal git repo with base release metadata and targeted tests."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci-test@example.com")
    _git(repo, "config", "user.name", "CI Test")
    _git(repo, "config", "commit.gpgsign", "false")

    (repo / "pyproject.toml").write_text(_BASE_PYPROJECT, encoding="utf-8")
    (repo / "plugin.json").write_text(json.dumps(_BASE_PLUGIN_JSON, indent=2) + "\n", encoding="utf-8")
    (repo / "CHANGELOG.md").write_text("# Changelog\n\n## 1.0.0\n- Initial.\n", encoding="utf-8")
    (repo / "README.md").write_text("# Demo\n\nVersion 1.0.0.\n", encoding="utf-8")

    for rel in _RELEASE_TARGET_TESTS:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def test_ok() -> None:\n    assert True\n", encoding="utf-8")

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base release 1.0.0")


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _assert_full_matrix(result: dict[str, Any]) -> None:
    assert result["ci_path"] == "full_matrix"
    assert result["full_matrix_required"] is True
    assert result["shard_count"] == 4
    assert result["shard_matrix"] == _FULL_MATRIX_SHARDS
    assert result["selected_test_count"] == len(result["pytest_targets"])


# 1. Docs / assets / skills / rules / pcp fast path
@pytest.mark.parametrize(
    ("changed_file", "expected_tests"),
    [
        (
            "README.md",
            (
                "tests/test_svg_readme_showcase.py",
                "tests/test_packaging_and_hygiene.py",
                "tests/test_wave4_onboarding_hygiene.py",
            ),
        ),
        (
            "llms.txt",
            (
                "tests/test_svg_readme_showcase.py",
                "tests/test_packaging_and_hygiene.py",
                "tests/test_wave4_onboarding_hygiene.py",
            ),
        ),
        (
            "CHANGELOG.md",
            (
                "tests/test_packaging_and_hygiene.py",
                "tests/test_svg_readme_showcase.py",
                "tests/test_wave4_onboarding_hygiene.py",
            ),
        ),
        (
            "docs/overview.md",
            (
                "tests/test_svg_readme_showcase.py",
                "tests/test_packaging_and_hygiene.py",
                "tests/test_wave4_onboarding_hygiene.py",
            ),
        ),
        (
            "assets/banner.svg",
            (
                "tests/test_svg_readme_showcase.py",
                "tests/test_packaging_and_hygiene.py",
                "tests/test_wave4_onboarding_hygiene.py",
            ),
        ),
        (
            "skills/demo/SKILL.md",
            (
                "tests/test_packaging_and_hygiene.py",
                "tests/test_wave4_onboarding_hygiene.py",
                "tests/test_svg_readme_showcase.py",
            ),
        ),
        (
            "rules/core.md",
            (
                "tests/test_packaging_and_hygiene.py",
                "tests/test_wave4_onboarding_hygiene.py",
                "tests/test_svg_readme_showcase.py",
            ),
        ),
        (
            "rules/AGENTS.md",
            (
                "tests/test_packaging_and_hygiene.py",
                "tests/test_wave4_onboarding_hygiene.py",
                "tests/test_svg_readme_showcase.py",
            ),
        ),
        (
            "pcp/default.md",
            (
                "tests/test_research_and_planning.py",
                "tests/test_packaging_and_hygiene.py",
                "tests/test_wave4_onboarding_hygiene.py",
                "tests/test_svg_readme_showcase.py",
            ),
        ),
    ],
)
def test_docs_assets_skills_rules_pcp_fast_path(
    changed_file: str,
    expected_tests: tuple[str, ...],
) -> None:
    result = ci_router.select_impacted_tests(ROOT, [changed_file])
    assert result["ci_path"] == "docs_release_fast"
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["shard_matrix"] == _SINGLE_SHARD
    assert result["selected_test_count"] == len(result["pytest_targets"])
    targets = set(result["pytest_targets"])
    for expected in expected_tests:
        assert expected in targets


# 2. Real git repo in tmp_path — version-only release bump
def test_version_only_release_bump_in_git_repo_takes_fast_path(tmp_path: Path) -> None:
    repo = tmp_path / "release_repo"
    _init_release_repo(repo)

    updated_pyproject = _BASE_PYPROJECT.replace('version = "1.0.0"', 'version = "1.1.0"').replace(
        'description = "Demo package"',
        'description = "Demo package v1.1.0"',
    )
    (repo / "pyproject.toml").write_text(updated_pyproject, encoding="utf-8")

    updated_plugin = {**_BASE_PLUGIN_JSON, "version": "1.1.0", "description": "Demo plugin v1.1.0"}
    (repo / "plugin.json").write_text(json.dumps(updated_plugin, indent=2) + "\n", encoding="utf-8")
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## 1.1.0\n- Bump.\n\n## 1.0.0\n- Initial.\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Demo\n\nVersion 1.1.0.\n", encoding="utf-8")
    _commit_all(repo, "chore(release): bump to 1.1.0")

    changed = ci_router._git_changed_files(repo, "HEAD~1", "HEAD")
    result = ci_router.select_impacted_tests(repo, changed, base_ref="HEAD~1", head_ref="HEAD")

    if ci_router.tomllib is None:
        # Python 3.10 lacks stdlib tomllib; pyproject.toml diffs fail closed safely.
        _assert_full_matrix(result)
        assert result["fail_closed_reason"] == "unverified_metadata:pyproject.toml"
        assert result["version_only_metadata_files"] == ["plugin.json"]
        return

    assert result["ci_path"] == "docs_release_fast"
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["shard_matrix"] == _SINGLE_SHARD
    assert result["version_only_metadata_files"] == ["plugin.json", "pyproject.toml"]
    assert result["selected_test_count"] == len(result["pytest_targets"])
    targets = set(result["pytest_targets"])
    for expected in _RELEASE_TARGET_TESTS:
        assert expected in targets


def test_plugin_json_release_bump_takes_fast_path_even_under_tag_ref_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v* release tags explicitly trigger 4-shard full_matrix per policy."""
    monkeypatch.setenv("GITHUB_REF", "refs/tags/v3.3.0")
    monkeypatch.setenv("GITHUB_REF_TYPE", "tag")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")

    repo = tmp_path / "tag_env_release_repo"
    _init_release_repo(repo)

    updated_plugin = {**_BASE_PLUGIN_JSON, "version": "1.1.0", "description": "Demo plugin v1.1.0"}
    (repo / "plugin.json").write_text(json.dumps(updated_plugin, indent=2) + "\n", encoding="utf-8")
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## 1.1.0\n- Bump.\n\n## 1.0.0\n- Initial.\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Demo\n\nVersion 1.1.0.\n", encoding="utf-8")
    _commit_all(repo, "chore(release): bump plugin metadata to 1.1.0")

    changed = ci_router._git_changed_files(repo, "HEAD~1", "HEAD")
    result = ci_router.select_impacted_tests(repo, changed, base_ref="HEAD~1", head_ref="HEAD")
    _assert_full_matrix(result)


def test_pyproject_version_bump_fails_closed_when_tomllib_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simulate Python 3.10 (no stdlib tomllib) to verify fail-closed pyproject.toml handling."""
    monkeypatch.setattr(ci_router, "tomllib", None)
    repo = tmp_path / "py310_release_repo"
    _init_release_repo(repo)

    updated_pyproject = _BASE_PYPROJECT.replace('version = "1.0.0"', 'version = "1.1.0"')
    (repo / "pyproject.toml").write_text(updated_pyproject, encoding="utf-8")
    updated_plugin = {**_BASE_PLUGIN_JSON, "version": "1.1.0"}
    (repo / "plugin.json").write_text(json.dumps(updated_plugin, indent=2) + "\n", encoding="utf-8")
    _commit_all(repo, "chore(release): bump to 1.1.0")

    changed = ci_router._git_changed_files(repo, "HEAD~1", "HEAD")
    result = ci_router.select_impacted_tests(repo, changed, base_ref="HEAD~1", head_ref="HEAD")

    _assert_full_matrix(result)
    assert result["fail_closed_reason"] == "unverified_metadata:pyproject.toml"
    assert result["version_only_metadata_files"] == ["plugin.json"]


# 3. Real git repo in tmp_path — pyproject.toml structural/dependency changes fail closed
@pytest.mark.parametrize(
    ("old_snippet", "new_snippet"),
    [
        ("dependencies = []", 'dependencies = ["requests>=2.31"]'),
        ('dev = ["pytest>=8.0"]', 'dev = ["pytest>=8.0", "ruff>=0.6"]'),
        ('requires = ["setuptools>=68.0"]', 'requires = ["setuptools>=70.0", "wheel"]'),
        ('include = ["demo*"]', 'include = ["demo*", "extra*"]'),
    ],
    ids=["dependencies", "optional-dependencies", "build-system", "tool.setuptools"],
)
def test_pyproject_structural_change_fails_closed_to_full_matrix(
    tmp_path: Path,
    old_snippet: str,
    new_snippet: str,
) -> None:
    repo = tmp_path / "pyproject_structural"
    _init_release_repo(repo)

    mutated = _BASE_PYPROJECT.replace(old_snippet, new_snippet)
    assert mutated != _BASE_PYPROJECT
    (repo / "pyproject.toml").write_text(mutated, encoding="utf-8")
    _commit_all(repo, "chore: modify pyproject structure")

    changed = ci_router._git_changed_files(repo, "HEAD~1", "HEAD")
    result = ci_router.select_impacted_tests(repo, changed, base_ref="HEAD~1", head_ref="HEAD")

    _assert_full_matrix(result)
    assert result["pytest_targets"] == ["tests"]
    assert result["version_only_metadata_files"] == []


# 4. Real git repo in tmp_path — plugin.json structural changes fail closed
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("hooks", {"pre": "hooks/new_pre.py"}),
        ("name", "renamed-plugin"),
        ("scripts", {"check": "scripts/new_check.py"}),
    ],
    ids=["hooks", "name", "scripts"],
)
def test_plugin_json_structural_change_fails_closed_to_full_matrix(
    tmp_path: Path,
    field: str,
    value: Any,
) -> None:
    repo = tmp_path / "plugin_structural"
    _init_release_repo(repo)

    mutated = {**_BASE_PLUGIN_JSON, field: value}
    (repo / "plugin.json").write_text(json.dumps(mutated, indent=2) + "\n", encoding="utf-8")
    _commit_all(repo, f"chore: modify plugin.json {field}")

    changed = ci_router._git_changed_files(repo, "HEAD~1", "HEAD")
    result = ci_router.select_impacted_tests(repo, changed, base_ref="HEAD~1", head_ref="HEAD")

    _assert_full_matrix(result)
    assert result["pytest_targets"] == ["tests"]
    assert result["version_only_metadata_files"] == []


# 5. Real Fractalpus git commit 7926ced~1 -> 7926ced (v3.1.0 release bump PR #1637)
def test_real_release_commit_7926ced_takes_single_shard_fast_path() -> None:
    for ref in ("7926ced~1", "7926ced"):
        probe = subprocess.run(
            ["git", "-C", str(ROOT), "cat-file", "-e", ref],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if probe.returncode != 0:
            pytest.skip(f"Shallow clone lacks commit ref {ref}")

    changed = ci_router._git_changed_files(ROOT, "7926ced~1", "7926ced")
    result = ci_router.select_impacted_tests(ROOT, changed, base_ref="7926ced~1", head_ref="7926ced")

    if ci_router.tomllib is None:
        _assert_full_matrix(result)
        assert result["version_only_metadata_files"] == ["plugin.json"]
        return

    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["shard_matrix"] == _SINGLE_SHARD
    assert result["version_only_metadata_files"] == ["plugin.json", "pyproject.toml"]
    assert result["selected_test_count"] == len(result["pytest_targets"])


# 6. Fail-closed full-matrix triggers vs 1-shard security/scoped PR triggers
@pytest.mark.parametrize(
    "changed_files",
    [
        ["conftest.py"],
        ["tests/sub/conftest.py"],
        [],
    ],
)
def test_fail_closed_full_matrix_triggers(changed_files: list[str]) -> None:
    result = ci_router.select_impacted_tests(ROOT, changed_files)
    _assert_full_matrix(result)


@pytest.mark.parametrize(
    "changed_files",
    [
        ["fractalpus/rsi/immutable_rails.py"],
        ["AGENTS.md"],
        ["hooks/guard_universal_safety.py"],
        [".github/workflows/ci.yml"],
        ["schemas/foo.json"],
        ["requirements.txt"],
        ["poetry.lock"],
    ],
)
def test_immutable_rail_triggers_route_to_single_shard_security_pack(
    changed_files: list[str],
) -> None:
    result = ci_router.select_impacted_tests(ROOT, changed_files)
    assert result["ci_path"] == "security_rails_fast"
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["shard_matrix"] == _SINGLE_SHARD


def test_fail_closed_env_kill_switch_overrides_docs_fast_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_CI_FULL", "true")
    result = ci_router.select_impacted_tests(ROOT, ["README.md"])
    _assert_full_matrix(result)


def test_fail_closed_ast_syntax_error_in_changed_py_file(tmp_path: Path) -> None:
    repo = tmp_path / "syntax_err_repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "broken.py").write_text("def oops(:\n    pass\n", encoding="utf-8")
    (repo / "tests" / "test_ok.py").write_text("def test_ok() -> None:\n    assert True\n", encoding="utf-8")

    result = ci_router.select_impacted_tests(repo, ["broken.py"])
    _assert_full_matrix(result)


def test_fail_closed_repo_graph_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_repo_root: Path) -> Any:
        raise RuntimeError("RepoGraph exploded")

    monkeypatch.setattr(ci_router, "_load_repo_graph", _boom)
    result = ci_router.select_impacted_tests(ROOT, ["scripts/ci_router.py"])
    _assert_full_matrix(result)


# 7. AST-incremental scoped PR and >25 test shard escalation
def test_ast_scoped_scripts_uses_repo_graph_and_stays_under_500ms() -> None:
    changed = ["scripts/ci_router.py", "scripts/repo_graph.py"]
    # Warm in-process graph cache once, then measure steady-state routing latency.
    ci_router.select_impacted_tests(ROOT, changed)

    t0 = time.perf_counter()
    result = ci_router.select_impacted_tests(ROOT, changed)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert result["ci_path"] == "ast_scoped"
    assert result["repo_graph_used"] is True
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["shard_matrix"] == _SINGLE_SHARD
    assert result["selected_test_count"] == len(result["pytest_targets"])
    targets = set(result["pytest_targets"])
    assert "tests/test_ci_router.py" in targets
    assert "tests/test_repo_graph.py" in targets
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert elapsed_ms < 500.0, f"steady-state select_impacted_tests took {elapsed_ms:.1f}ms (> 500ms)"


@pytest.mark.parametrize(
    ("test_count", "expected_shards", "expected_matrix"),
    [
        (25, 1, _SINGLE_SHARD),
        (26, 1, _SINGLE_SHARD),
        (60, 1, _SINGLE_SHARD),
    ],
)
def test_ast_scoped_shard_escalation_threshold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    test_count: int,
    expected_shards: int,
    expected_matrix: str,
) -> None:
    repo = tmp_path / f"shard_repo_{test_count}"
    tests_dir = repo / "tests"
    tests_dir.mkdir(parents=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    selected: list[str] = []
    for idx in range(test_count):
        rel = f"tests/test_mod_{idx:02d}.py"
        (repo / rel).write_text("def test_ok() -> None:\n    assert True\n", encoding="utf-8")
        selected.append(rel)

    fake_inc = types.ModuleType("fake_incremental_ci")
    fake_inc.normalize_repo_path = ci_router._normalize_repo_path  # type: ignore[attr-defined]
    fake_inc.select_affected_tests = lambda _root, _files: {  # type: ignore[attr-defined]
        "selected_tests": list(selected),
        "fallback_full_suite": False,
        "full_suite": False,
        "rationale": f"Matched {len(selected)} scoped tests.",
    }
    monkeypatch.setattr(ci_router, "_load_incremental_ci", lambda _root: fake_inc)

    result = ci_router.select_impacted_tests(repo, ["app.py"])
    assert result["ci_path"] == "ast_scoped"
    assert result["full_matrix_required"] is False
    assert result["selected_test_count"] == test_count
    assert result["shard_count"] == expected_shards
    assert result["shard_matrix"] == expected_matrix


# 8. CLI --select-tests --github-output ... --github-summary
def test_cli_select_tests_writes_github_output_and_step_summary(tmp_path: Path) -> None:
    gh_out = tmp_path / "github_output.txt"
    gh_summary = tmp_path / "github_step_summary.md"
    existing_pp = os.environ.get("PYTHONPATH", "")
    env = {
        **os.environ,
        "PYTHONPATH": f"{ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(ROOT),
        "GITHUB_STEP_SUMMARY": str(gh_summary),
    }

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "scripts" / "ci_router.py"),
            "--select-tests",
            "--changed-files",
            "README.md",
            "--github-output",
            str(gh_out),
            "--github-summary",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ci_path"] == "docs_release_fast"
    assert data["full_matrix_required"] is False
    assert data["shard_count"] == 1
    assert data["shard_matrix"] == _SINGLE_SHARD

    out_text = gh_out.read_text(encoding="utf-8")
    kv = dict(line.split("=", 1) for line in out_text.splitlines() if "=" in line)
    for key in (
        "ci_path",
        "full_matrix_required",
        "pytest_targets",
        "shard_count",
        "shard_matrix",
        "selected_test_count",
    ):
        assert key in kv, f"Missing {key}= in --github-output: {out_text!r}"

    assert kv["ci_path"] == "docs_release_fast"
    assert kv["full_matrix_required"] == "false"
    assert kv["shard_count"] == "1"
    assert kv["shard_matrix"] == _SINGLE_SHARD
    assert int(kv["selected_test_count"]) == len(kv["pytest_targets"].split())

    summary_text = gh_summary.read_text(encoding="utf-8")
    assert "### CI Routing Summary" in summary_text
    assert "| " in summary_text
    assert "docs_release_fast" in summary_text


# 9. Cold-start subprocess timing regression tests
# Note: incremental_ci._analyze_repo_graph cold-parses ~602 files (~6-7s on Windows NTFS,
# more under `-n auto`), whereas the old RepoGraph.build() regression took 31-33s+.
# RepoGraph.fast_impact_tests itself is asserted < 3.0s in test_repo_graph_ci_impact.py.
def test_cli_cold_start_scripts_ci_router_fast() -> None:
    existing_pp = os.environ.get("PYTHONPATH", "")
    env = {
        **os.environ,
        "PYTHONPATH": f"{ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(ROOT),
    }
    env.pop("FRACTALPUS_CI_FULL", None)

    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "scripts" / "ci_router.py"),
            "--select-tests",
            "--changed-files",
            "scripts/ci_router.py",
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    elapsed = time.perf_counter() - t0

    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    targets = set(data["pytest_targets"])
    assert "tests/test_ci_router.py" in targets
    assert "tests/test_ci_router_w12.py" in targets
    assert data["full_matrix_required"] is False
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert elapsed < 15.0, f"Cold CLI for scripts/ci_router.py took {elapsed:.3f}s (>= 15.0s)"


def test_cli_cold_start_release_commit_7926ced_fast() -> None:
    probe = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--verify", "7926ced~1"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if probe.returncode != 0:
        pytest.skip("Shallow clone lacks commit ref 7926ced~1")

    existing_pp = os.environ.get("PYTHONPATH", "")
    env = {
        **os.environ,
        "PYTHONPATH": f"{ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(ROOT),
    }
    env.pop("FRACTALPUS_CI_FULL", None)

    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "scripts" / "ci_router.py"),
            "--select-tests",
            "--base",
            "7926ced~1",
            "--head",
            "7926ced",
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    elapsed = time.perf_counter() - t0

    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    if ci_router.tomllib is None:
        assert data["full_matrix_required"] is True
        assert data["version_only_metadata_files"] == ["plugin.json"]
    else:
        assert data["full_matrix_required"] is False
        assert data["shard_count"] == 1
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert elapsed < 15.0, f"Cold CLI for 7926ced~1..7926ced took {elapsed:.3f}s (>= 15.0s)"


# 10. Blast-radius override, deleted module, and CLI additive-only subcommand routing
def test_new_module_blast_radius_override_routes_ast_scoped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "new_mod_repo"
    tests_dir = repo / "tests"
    pkg_dir = repo / "fractalpus"
    tests_dir.mkdir(parents=True)
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "portal_composer.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tests_dir / "test_no_sys_path_mutations.py").write_text("def test_ok() -> None:\n    assert True\n", encoding="utf-8")
    (tests_dir / "test_portal_composer.py").write_text("def test_ok() -> None:\n    assert True\n", encoding="utf-8")

    fake_inc = types.ModuleType("fake_incremental_ci")
    fake_inc.normalize_repo_path = ci_router._normalize_repo_path  # type: ignore[attr-defined]
    fake_inc.select_affected_tests = lambda _root, _files: {  # type: ignore[attr-defined]
        "selected_tests": [],
        "fallback_full_suite": True,
        "full_suite": True,
        "fail_closed_reason": "blast_radius_tests:fractalpus/__init__.py:243",
        "rationale": "Core module fan-out fallback: fractalpus/__init__.py reaches 243 test files (threshold 20).",
    }
    monkeypatch.setattr(ci_router, "_load_incremental_ci", lambda _root: fake_inc)

    result = ci_router.select_impacted_tests(
        repo,
        ["fractalpus/portal_composer.py", "tests/test_portal_composer.py"],
    )
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["shard_matrix"] == _SINGLE_SHARD
    assert result["ci_path"] == "ast_scoped"
    assert result["pytest_targets"] != ["tests"]
    assert len(result["pytest_targets"]) < 15
    assert "tests/test_portal_composer.py" in result["pytest_targets"]


def test_deleted_module_in_base_ref_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "deleted_mod_repo"
    (repo / "fractalpus").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci-test@example.com")
    _git(repo, "config", "user.name", "CI Test")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "fractalpus" / "old_mod.py").write_text("OLD = 1\n", encoding="utf-8")
    (repo / "tests" / "test_no_sys_path_mutations.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    _commit_all(repo, "base with old_mod")
    (repo / "fractalpus" / "old_mod.py").unlink()

    fake_inc = types.ModuleType("fake_incremental_ci")
    fake_inc.normalize_repo_path = ci_router._normalize_repo_path  # type: ignore[attr-defined]
    fake_inc.select_affected_tests = lambda _root, _files: {  # type: ignore[attr-defined]
        "selected_tests": [],
        "fallback_full_suite": True,
        "full_suite": True,
        "fail_closed_reason": "deleted_module:fractalpus/old_mod.py",
        "rationale": "Deleted module requires full suite.",
    }
    monkeypatch.setattr(ci_router, "_load_incremental_ci", lambda _root: fake_inc)

    result = ci_router.select_impacted_tests(
        repo,
        ["fractalpus/old_mod.py"],
        base_ref="HEAD",
        head_ref="HEAD",
    )
    assert result["ci_path"] == "ast_scoped"
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["shard_matrix"] == _SINGLE_SHARD
    assert "tests/test_no_sys_path_mutations.py" in result["pytest_targets"]


def _init_cli_repo(repo: Path) -> None:
    (repo / "fractalpus").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci-test@example.com")
    _git(repo, "config", "user.name", "CI Test")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "fractalpus" / "cli.py").write_text("def main() -> int:\n    return 0\n", encoding="utf-8")
    (repo / "tests" / "test_fractalpus_config_and_cli.py").write_text("def test_ok() -> None:\n    assert True\n", encoding="utf-8")
    (repo / "tests" / "test_no_sys_path_mutations.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    _commit_all(repo, "base cli repo")


def test_cli_additive_only_subcommand_routes_ast_scoped(tmp_path: Path) -> None:
    repo = tmp_path / "cli_additive_repo"
    _init_cli_repo(repo)
    extra_lines = "\n".join(f"# subcommand registration line {i}" for i in range(35))
    (repo / "fractalpus" / "cli.py").write_text(
        "def main() -> int:\n    return 0\n" + extra_lines + "\n",
        encoding="utf-8",
    )
    _commit_all(repo, "add safe subcommand lines")

    result = ci_router.select_impacted_tests(
        repo,
        ["fractalpus/cli.py"],
        base_ref="HEAD~1",
        head_ref="HEAD",
    )
    assert result["ci_path"] == "ast_scoped"
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["shard_matrix"] == _SINGLE_SHARD
    assert "tests/test_fractalpus_config_and_cli.py" in result["pytest_targets"]


def test_cli_deletion_unsafe_token_or_hooks_fails_closed(tmp_path: Path) -> None:
    # (a) Modifying/deleting a line in fractalpus/cli.py stays 1-shard ast_scoped + Core Safety Pack
    repo_del = tmp_path / "cli_del_repo"
    _init_cli_repo(repo_del)
    (repo_del / "fractalpus" / "cli.py").write_text("def main() -> int:\n    return 1\n", encoding="utf-8")
    _commit_all(repo_del, "modify existing line in cli.py")
    res_del = ci_router.select_impacted_tests(
        repo_del, ["fractalpus/cli.py"], base_ref="HEAD~1", head_ref="HEAD"
    )
    assert res_del["ci_path"] == "ast_scoped"
    assert res_del["full_matrix_required"] is False
    assert res_del["shard_count"] == 1

    # (b) Adding a line containing "subprocess" stays 1-shard ast_scoped + Core Safety Pack
    repo_unsafe = tmp_path / "cli_unsafe_repo"
    _init_cli_repo(repo_unsafe)
    (repo_unsafe / "fractalpus" / "cli.py").write_text(
        "def main() -> int:\n    return 0\n# uses subprocess\n",
        encoding="utf-8",
    )
    _commit_all(repo_unsafe, "add unsafe token line")
    res_unsafe = ci_router.select_impacted_tests(
        repo_unsafe, ["fractalpus/cli.py"], base_ref="HEAD~1", head_ref="HEAD"
    )
    assert res_unsafe["ci_path"] == "ast_scoped"
    assert res_unsafe["full_matrix_required"] is False
    assert res_unsafe["shard_count"] == 1

    # (c) Changing hooks/x.py alongside fractalpus/cli.py routes to 1-shard security_rails_fast
    repo_hooks = tmp_path / "cli_hooks_repo"
    _init_cli_repo(repo_hooks)
    (repo_hooks / "hooks").mkdir(parents=True)
    (repo_hooks / "hooks" / "x.py").write_text("X = 1\n", encoding="utf-8")
    (repo_hooks / "fractalpus" / "cli.py").write_text(
        "def main() -> int:\n    return 0\n# safe line\n",
        encoding="utf-8",
    )
    _commit_all(repo_hooks, "change hooks alongside cli.py")
    res_hooks = ci_router.select_impacted_tests(
        repo_hooks, ["fractalpus/cli.py", "hooks/x.py"], base_ref="HEAD~1", head_ref="HEAD"
    )
    assert res_hooks["ci_path"] == "security_rails_fast"
    assert res_hooks["full_matrix_required"] is False
    assert res_hooks["shard_count"] == 1


def test_portal_composer_real_repo_scoped() -> None:
    result = ci_router.select_impacted_tests(
        ROOT,
        ["fractalpus/portal_composer.py", "tests/test_portal_composer.py"],
    )
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["ci_path"] == "ast_scoped"
    assert result["pytest_targets"] != ["tests"]
    assert "tests/test_portal_composer.py" in result["pytest_targets"]
    full_suite_count = len(list((ROOT / "tests").glob("test_*.py")))
    assert 0 < len(result["pytest_targets"]) < full_suite_count


# 11. Nuclear <35s 1-shard PR CI policy invariants
@pytest.mark.parametrize(
    "changed_file",
    [
        "scripts/fractalpus_cli.py",
        "scripts/config_loader.py",
        "fractalpus.config.json",
        "fractalpus.config.schema.json",
        "pcp/default.md",
        "skills/demo/SKILL.md",
        "rules/core.md",
        "templates/README.md",
    ],
)
def test_ordinary_high_fanout_and_config_paths_stay_single_shard(changed_file: str) -> None:
    result = ci_router.select_impacted_tests(ROOT, [changed_file])
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["shard_matrix"] == _SINGLE_SHARD
    assert result["ci_path"] != "full_matrix"
    assert result["pytest_targets"] != ["tests"]


@pytest.mark.parametrize(
    "changed_file",
    [
        "fractalpus/rsi/immutable_rails.py",
        "hooks/guard_universal_safety.py",
        "scripts/oss_shield_check.py",
        "config/safety_rails.json",
        "config/banned_models.json",
    ],
)
def test_security_rails_route_to_single_shard_security_pack(changed_file: str) -> None:
    result = ci_router.select_impacted_tests(ROOT, [changed_file])
    assert result["ci_path"] == "security_rails_fast"
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["shard_matrix"] == _SINGLE_SHARD
    assert 0 < len(result["pytest_targets"]) <= len(ci_router.SECURITY_RAILS_PACK)
    assert set(result["pytest_targets"]).issubset(set(ci_router.SECURITY_RAILS_PACK))


@pytest.mark.parametrize(
    ("env_key", "env_val"),
    [
        ("PR_TITLE", "fix: urgent [full-ci]"),
        ("PR_BODY", "Summary\n\n[full-ci]\n"),
        ("HEAD_COMMIT_MSG", "chore: [full-ci] verify matrix"),
        ("PR_LABELS", '["bug", "full-ci"]'),
        ("GITHUB_EVENT_NAME", "schedule"),
        ("GITHUB_REF", "refs/tags/v4.0.0"),
        ("FRACTALPUS_CI_FULL", "true"),
    ],
)
def test_full_matrix_reserved_for_explicit_markers_and_events(
    monkeypatch: pytest.MonkeyPatch,
    env_key: str,
    env_val: str,
) -> None:
    monkeypatch.setenv(env_key, env_val)
    result = ci_router.select_impacted_tests(ROOT, ["README.md"])
    _assert_full_matrix(result)


@pytest.mark.parametrize(
    "pr_body",
    [
        "Please run [full-ci] on this PR.",
        "Reserved 4-shard full_matrix strictly for `[full-ci]` opt-in.",
        "| pull_request + [full-ci] | full_matrix | 4 |",
        "prefix [full-ci] suffix",
    ],
)
def test_pr_body_prose_or_backticks_full_ci_does_not_trigger_full_matrix(
    monkeypatch: pytest.MonkeyPatch,
    pr_body: str,
) -> None:
    monkeypatch.setenv("PR_BODY", pr_body)
    result = ci_router.select_impacted_tests(ROOT, ["README.md"])
    assert result["ci_path"] == "docs_release_fast"
    assert result["full_matrix_required"] is False
    assert result["shard_count"] == 1
    assert result["shard_matrix"] == _SINGLE_SHARD


def test_push_to_main_triggers_full_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    result = ci_router.select_impacted_tests(ROOT, ["README.md"])
    _assert_full_matrix(result)
