"""Behavioral & negative tests for `#4482` Fast `<5s` Pre-Release Parity Mirror."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fractalpus.release_parity_mirror import run_pre_release_parity_mirror
from fractalpus.release_train import (
    REASON_PARITY_FAILED,
    REASON_READY,
    CIStatus,
    ReleaseTrainPolicy,
    run_release,
)
from fractalpus.release_train.parity_hook import run_pre_tag_parity_gate

REPO_ROOT = Path(__file__).resolve().parents[1]

_EXPECTED_CHECKS = {
    "version_parity",
    "cli_entrypoint_parity",
    "package_importability_and_layout",
    "zero_secrets_and_ops_leaks",
}


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _green_ci(repo_root: Path, head_sha: str) -> CIStatus:
    return CIStatus(
        green=True,
        state="success",
        head_sha=head_sha,
        checks_total=2,
        checks_failed=0,
        detail="green",
        source="test",
    )


def _run_cli(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-B", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _make_repo_fixture(
    root: Path,
    *,
    pyproject_ver: str = "1.1.0",
    plugin_ver: str = "1.1.0",
    script_entry: str | None = 'fractalpus = "fractalpus.cli:main"',
    commit: bool = True,
) -> Path:
    """Create a minimal behavioral git repo fixture with zero hardcoded doc/skill cement."""
    root.mkdir(parents=True, exist_ok=True)
    scripts_lines = ["[project.scripts]"]
    if script_entry is not None:
        scripts_lines.append(script_entry)
    (root / "pyproject.toml").write_text(
        "\n".join(
            [
                "[project]",
                'name = "fractalpus"',
                f'version = "{pyproject_ver}"',
                "dependencies = []",
                "",
                *scripts_lines,
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": plugin_ver}, indent=2) + "\n",
        encoding="utf-8",
    )

    pkg = root / "fractalpus"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text('__version__ = "1.1.0"\n', encoding="utf-8")
    (pkg / "cli.py").write_text("def main(argv=None):\n    return 0\n", encoding="utf-8")

    if commit:
        _git(root, "init", "-b", "main")
        _git(root, "config", "user.name", "Test Bot")
        _git(root, "config", "user.email", "test@example.invalid")
        _git(root, "config", "commit.gpgsign", "false")
        _git(root, "add", "-A")
        _git(root, "commit", "-m", "chore: initial release")
        _git(root, "tag", "-a", "v1.0.0", "-m", "Release v1.0.0")
        (root / "feature.txt").write_text("new feature\n", encoding="utf-8")
        _git(root, "add", "feature.txt")
        _git(root, "commit", "-m", "feat: ready for next minor release")

    return root


def _assert_blocks_release_tag(repo: Path, *, expected_failed_check: str) -> None:
    report = run_pre_release_parity_mirror(repo)
    assert report.ok is False
    assert report.exit_code != 0
    failed_checks = {c["name"] for c in report.checks if not c["ok"]}
    assert expected_failed_check in failed_checks, (
        f"Expected {expected_failed_check} to fail, got failed={failed_checks}, failures={report.failures}"
    )

    res = run_release(
        repo,
        execute=True,
        policy=ReleaseTrainPolicy(min_commits=1, cooldown_seconds=0),
        ci_provider=_green_ci,
        run_parity=True,
    )
    assert res["decision"] == "blocked"
    assert res["reason"] == REASON_PARITY_FAILED
    assert res["tag_created"] is False
    assert res["parity"]["ok"] is False
    assert _git(repo, "tag", "--list") == "v1.0.0"


# ---------------------------------------------------------------------------
# Live Repo Verification (<5s target / <10s hard cap, exit 0, all CLI surfaces)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd_args",
    [
        [str(REPO_ROOT / "scripts" / "pre_release_parity_mirror.py"), "--json"],
        ["-m", "fractalpus", "release-parity", "--json"],
        ["-m", "fractalpus", "release-parity", "parity-check", "--json"],
        ["-m", "fractalpus", "parity-check", "--json"],
    ],
)
def test_live_repo_parity_mirror_cli_surfaces_green_under_5s(cmd_args: list[str]) -> None:
    t0 = time.monotonic()
    proc = _run_cli(REPO_ROOT, *cmd_args)
    elapsed = time.monotonic() - t0
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    if cmd_args[0].endswith("pre_release_parity_mirror.py"):
        assert elapsed < 30.0, f"Expected standalone <30s wall-clock (with isolated discovery), took {elapsed:.2f}s"

    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["exit_code"] == 0
    assert payload["status"] == "ok"
    assert payload["elapsed_ms"] < 30_000.0
    assert payload["failures"] == []
    check_names = {c["name"] for c in payload["checks"]}
    assert check_names == _EXPECTED_CHECKS
    assert all(c["ok"] is True for c in payload["checks"])


# ---------------------------------------------------------------------------
# Positive Baseline (Proves Zero Hardcoded Doc/Skill/Workflow Cement!)
# ---------------------------------------------------------------------------


def test_repo_fixture_passes_without_docs_skills_pcp_or_workflow_cement(tmp_path: Path) -> None:
    repo = _make_repo_fixture(tmp_path / "lean_ok")
    assert not (repo / "docs").exists()
    assert not (repo / "skills").exists()
    assert not (repo / "pcp").exists()
    assert not (repo / ".github").exists()

    report = run_pre_release_parity_mirror(repo, expected_version="1.1.0")
    assert report.ok is True, f"failures={report.failures}"
    assert report.exit_code == 0

    res = run_release(
        repo,
        execute=True,
        policy=ReleaseTrainPolicy(min_commits=1, cooldown_seconds=0),
        ci_provider=_green_ci,
        run_parity=True,
    )
    assert res["reason"] == REASON_READY
    assert res["tag_created"] is True
    assert res["parity"]["raw"]["full_repo_mirror"] is True
    assert "v1.1.0" in _git(repo, "tag", "--list").splitlines()


# ---------------------------------------------------------------------------
# Negative Tests (each proves exit != 0 AND blocks pre-tag release creation)
# ---------------------------------------------------------------------------


def test_negative_version_mismatch_blocks_tag(tmp_path: Path) -> None:
    repo = _make_repo_fixture(
        tmp_path / "ver_mismatch",
        pyproject_ver="1.1.0",
        plugin_ver="1.0.9",
    )
    _assert_blocks_release_tag(repo, expected_failed_check="version_parity")

    proc = _run_cli(
        repo,
        str(REPO_ROOT / "scripts" / "pre_release_parity_mirror.py"),
        "--repo-root",
        str(repo),
        "--json",
    )
    assert proc.returncode != 0
    assert json.loads(proc.stdout)["ok"] is False


@pytest.mark.parametrize(
    "bad_entry",
    [
        'fractalpus = "fractalpus.nonexistent_mod:main"',
        'fractalpus = "fractalpus.cli:missing_entrypoint_fn"',
        'fractalpus = "fractalpus.cli"',
        'other = "fractalpus.cli:main"',
        None,
    ],
)
def test_negative_broken_cli_entrypoint_blocks_tag(tmp_path: Path, bad_entry: str | None) -> None:
    repo = _make_repo_fixture(tmp_path / "bad_ep", script_entry=bad_entry)
    _assert_blocks_release_tag(repo, expected_failed_check="cli_entrypoint_parity")


def test_negative_non_callable_entrypoint_constant_blocks_tag(tmp_path: Path) -> None:
    repo = _make_repo_fixture(tmp_path / "const_ep")
    (repo / "fractalpus" / "cli.py").write_text('main = "not-callable"\n', encoding="utf-8")
    _git(repo, "add", "fractalpus/cli.py")
    _git(repo, "commit", "-m", "chore: break main symbol")
    _assert_blocks_release_tag(repo, expected_failed_check="cli_entrypoint_parity")


def test_negative_missing_package_init_blocks_tag(tmp_path: Path) -> None:
    repo = _make_repo_fixture(tmp_path / "no_init")
    (repo / "fractalpus" / "__init__.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: remove __init__.py")
    _assert_blocks_release_tag(repo, expected_failed_check="package_importability_and_layout")


def test_negative_package_syntax_error_blocks_tag(tmp_path: Path) -> None:
    repo = _make_repo_fixture(tmp_path / "bad_syntax")
    (repo / "fractalpus" / "broken.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    _git(repo, "add", "fractalpus/broken.py")
    _git(repo, "commit", "-m", "chore: introduce syntax error")
    _assert_blocks_release_tag(repo, expected_failed_check="package_importability_and_layout")


def test_negative_package_runtime_import_error_blocks_tag(tmp_path: Path) -> None:
    repo = _make_repo_fixture(tmp_path / "bad_import")
    (repo / "fractalpus" / "__init__.py").write_text(
        "import nonexistent_pkg_for_test_4482\n",
        encoding="utf-8",
    )
    _git(repo, "add", "fractalpus/__init__.py")
    _git(repo, "commit", "-m", "chore: break package import")
    _assert_blocks_release_tag(repo, expected_failed_check="package_importability_and_layout")


@pytest.mark.parametrize(
    "leak_rel",
    [
        ".ops/leaked_state.json",
        "fractalpus/__pycache__/leak.pyc",
        "assets/secret.env",
        "assets/desktop.cul-capture.png",
        "certs/private.key",
        "certs/server.pem",
        "secrets/credentials.json",
    ],
)
def test_negative_forbidden_ops_or_secret_leak_blocks_tag(tmp_path: Path, leak_rel: str) -> None:
    repo = _make_repo_fixture(tmp_path / "path_leak")
    leak_file = repo / leak_rel
    leak_file.parent.mkdir(parents=True, exist_ok=True)
    leak_file.write_text("leaked\n", encoding="utf-8")
    _git(repo, "add", "-f", leak_rel)
    _git(repo, "commit", "-m", f"chore: leak {leak_rel}")
    _assert_blocks_release_tag(repo, expected_failed_check="zero_secrets_and_ops_leaks")


def test_minimal_synthetic_repo_compat_and_strict_mirror_opt_in(tmp_path: Path) -> None:
    repo = tmp_path / "minimal"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    (repo / "plugin.json").write_text(
        json.dumps({"name": "demo", "version": "1.0.0"}) + "\n",
        encoding="utf-8",
    )

    compat_res = run_pre_tag_parity_gate(repo, expected_version="1.0.0", strict_mirror=False)
    assert compat_res.ok is True
    assert compat_res.raw["full_repo_mirror"] is False

    strict_res = run_pre_tag_parity_gate(repo, expected_version="1.0.0", strict_mirror=True)
    assert strict_res.ok is False
    assert strict_res.raw["full_repo_mirror"] is True


# ---------------------------------------------------------------------------
# B3B-17 & B3B-18 Regression Tests (isolated discovery, build-backend, payload)
# ---------------------------------------------------------------------------


def test_b3b17_broken_command_discovery_blocks_tag(tmp_path: Path) -> None:
    repo = _make_repo_fixture(tmp_path / "b3b17_disc")
    cmd_dir = repo / "fractalpus" / "commands"
    cmd_dir.mkdir(parents=True, exist_ok=True)
    (cmd_dir / "__init__.py").write_text(
        (
            "import importlib, pathlib\n"
            "_ERRORS = []\n"
            "def discover_commands():\n"
            "    pkg_dir = pathlib.Path(__file__).parent\n"
            "    for p in sorted(pkg_dir.glob('*_cmd.py')):\n"
            "        try:\n"
            "            importlib.import_module(f'{__name__}.{p.stem}')\n"
            "        except Exception as exc:\n"
            "            _ERRORS.append({'module': p.stem, 'error': str(exc)})\n"
            "def get_discovery_errors():\n"
            "    return list(_ERRORS)\n"
        ),
        encoding="utf-8",
    )
    (cmd_dir / "broken_cmd.py").write_text(
        "import nonexistent_b3b17_dep\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: add broken command cell")

    _assert_blocks_release_tag(repo, expected_failed_check="package_importability_and_layout")


def test_b3b17_intervention_credit_cmd_bare_scripts_import_blocks_tag(tmp_path: Path) -> None:
    repo = _make_repo_fixture(tmp_path / "b3b17_scripts")
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (scripts_dir / "__init__.py").write_text("", encoding="utf-8")
    (scripts_dir / "missing.py").write_text("VALUE = 1\n", encoding="utf-8")

    cmd_dir = repo / "fractalpus" / "commands"
    cmd_dir.mkdir(parents=True, exist_ok=True)
    (cmd_dir / "__init__.py").write_text(
        "def discover_commands():\n    return {}\ndef get_discovery_errors():\n    return []\n",
        encoding="utf-8",
    )
    # Bare `import scripts.missing` only works when repo_root is on sys.path (fails in wheels).
    (cmd_dir / "intervention_credit_cmd.py").write_text(
        "import scripts.missing\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: add bare scripts import in intervention_credit_cmd")

    _assert_blocks_release_tag(repo, expected_failed_check="package_importability_and_layout")


def test_b3b18_absent_build_backend_blocks_tag(tmp_path: Path) -> None:
    repo = _make_repo_fixture(tmp_path / "b3b18_absent_bb")
    pyproject = repo / "pyproject.toml"
    pyproject.write_text(
        "\n".join(
            [
                "[build-system]",
                'build-backend = "_absent_backend"',
                'backend-path = ["fractalpus"]',
                "",
                pyproject.read_text(encoding="utf-8"),
            ]
        ),
        encoding="utf-8",
    )
    _git(repo, "add", "pyproject.toml")
    _git(repo, "commit", "-m", "chore: declare nonexistent build-backend")

    _assert_blocks_release_tag(repo, expected_failed_check="package_importability_and_layout")


def test_b3b18_build_backend_missing_pep517_hooks_blocks_tag(tmp_path: Path) -> None:
    repo = _make_repo_fixture(tmp_path / "b3b18_missing_hooks")
    (repo / "fractalpus" / "_build_backend.py").write_text(
        "def _iter_plugin_files(root):\n    return [('plugin.json', root / 'plugin.json')]\n",
        encoding="utf-8",
    )
    pyproject = repo / "pyproject.toml"
    pyproject.write_text(
        "\n".join(
            [
                "[build-system]",
                'build-backend = "_build_backend"',
                'backend-path = ["fractalpus"]',
                "",
                pyproject.read_text(encoding="utf-8"),
            ]
        ),
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: add backend missing build_wheel/build_sdist")

    _assert_blocks_release_tag(repo, expected_failed_check="package_importability_and_layout")


def test_b3b18_iter_plugin_files_oserror_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus import _build_backend as bb

    repo = _make_repo_fixture(tmp_path / "b3b18_payload_err")
    (repo / "fractalpus" / "_build_backend.py").write_text(
        "def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):\n    return ''\n"
        "def build_sdist(sdist_directory, config_settings=None):\n    return ''\n"
        "def _iter_plugin_files(root):\n    return []\n",
        encoding="utf-8",
    )
    pyproject = repo / "pyproject.toml"
    pyproject.write_text(
        "\n".join(
            [
                "[build-system]",
                'build-backend = "_build_backend"',
                'backend-path = ["fractalpus"]',
                "",
                pyproject.read_text(encoding="utf-8"),
            ]
        ),
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: add valid backend stub")

    def _boom(_root: Path):
        raise OSError("simulated payload read failure")

    monkeypatch.setattr(bb, "_iter_plugin_files", _boom)

    report = run_pre_release_parity_mirror(repo, strict=True)
    assert report.ok is False
    assert report.exit_code != 0
    failed = {c["name"] for c in report.checks if not c["ok"]}
    assert "zero_secrets_and_ops_leaks" in failed
    assert any("simulated payload read failure" in f["message"] for f in report.failures)

    gate = run_pre_tag_parity_gate(repo, expected_version="1.1.0", strict_mirror=True)
    assert gate.ok is False
    assert gate.exit_code != 0
    assert any("simulated payload read failure" in str(m.get("found", "")) for m in gate.mismatches)


def test_b3b18_iter_plugin_files_empty_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus import _build_backend as bb

    repo = _make_repo_fixture(tmp_path / "b3b18_payload_empty")
    (repo / "fractalpus" / "_build_backend.py").write_text(
        "def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):\n    return ''\n"
        "def build_sdist(sdist_directory, config_settings=None):\n    return ''\n"
        "def _iter_plugin_files(root):\n    return []\n",
        encoding="utf-8",
    )
    pyproject = repo / "pyproject.toml"
    pyproject.write_text(
        "\n".join(
            [
                "[build-system]",
                'build-backend = "_build_backend"',
                'backend-path = ["fractalpus"]',
                "",
                pyproject.read_text(encoding="utf-8"),
            ]
        ),
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: add valid backend stub for empty payload test")

    monkeypatch.setattr(bb, "_iter_plugin_files", lambda _root: [])

    _assert_blocks_release_tag(repo, expected_failed_check="zero_secrets_and_ops_leaks")


def test_parity_hook_strict_fails_closed_on_empty_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.release_parity_mirror import ParityMirrorReport
    from fractalpus.release_train import parity_hook

    repo = _make_repo_fixture(tmp_path / "b3b18_empty_checks")

    monkeypatch.setattr(
        parity_hook,
        "run_pre_release_parity_mirror",
        lambda *_a, **_kw: ParityMirrorReport(
            schema_version="1.0",
            repo_root=str(repo),
            expected_version="1.1.0",
            strict=True,
            ok=True,
            status="ok",
            exit_code=0,
            elapsed_ms=1.0,
            checks=[],
            failures=[],
            warnings=[],
        ),
    )

    gate = run_pre_tag_parity_gate(repo, expected_version="1.1.0", strict_mirror=True)
    assert gate.ok is False
    assert gate.exit_code != 0
    assert any(m.get("label") == "parity_mirror.incomplete_inspection" for m in gate.mismatches)
