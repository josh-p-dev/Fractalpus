"""Stdlib-only behavioral tests for scripts/check_release_parity.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import sys
from types import ModuleType

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_release_parity.py"


def _load_parity_module() -> ModuleType:
    module_name = "_check_release_parity_under_test"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return mod


def _write_synthetic_release_repo(
    root: Path,
    *,
    pyproject_version: str = "1.2.3",
    plugin_version: str = "1.2.3",
    badge_version: str = "1.2.3",
    wheel_tag_version: str = "1.2.3",
    wheel_file_version: str = "1.2.3",
    llms_version: str = "1.2.3",
    agent_setup_version: str = "1.2.3",
    changelog_version: str = "1.2.3",
) -> Path:
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "fractalpus"\nversion = "{pyproject_version}"\n',
        encoding="utf-8",
    )
    (root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": plugin_version}) + "\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text(
        f'<img alt="Version: {badge_version}" />\n'
        f"https://example.invalid/releases/download/v{wheel_tag_version}/"
        f"fractalpus-{wheel_file_version}-py3-none-any.whl\n",
        encoding="utf-8",
    )
    (root / "llms.txt").write_text(
        f"# Fractalpus (`{llms_version}`)\n",
        encoding="utf-8",
    )
    (root / "docs" / "AGENT-SETUP.md").write_text(
        f"# Fractalpus (`v{agent_setup_version}`)\n",
        encoding="utf-8",
    )
    (root / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [Unreleased]\n\n## [{changelog_version}]\n",
        encoding="utf-8",
    )
    return root


def test_repo_release_parity_is_clean() -> None:
    mod = _load_parity_module()
    result = mod.check_release_parity(REPO_ROOT)
    assert result["status"] == "ok"
    assert result["exit_code"] == 0
    assert result["mismatches"] == []
    assert isinstance(result["expected_version"], str)
    assert re.fullmatch(r"\d+\.\d+\.\d+", result["expected_version"])
    assert result["summary"]["matches"] >= 1


def test_synthetic_clean_tempdir_passes(tmp_path: Path) -> None:
    mod = _load_parity_module()
    repo = _write_synthetic_release_repo(tmp_path / "clean")
    result = mod.check_release_parity(repo)
    assert result["status"] == "ok"
    assert result["exit_code"] == 0
    assert result["expected_version"] == "1.2.3"
    assert result["mismatches"] == []
    assert result["missing_files"] == []


def test_synthetic_version_mismatch_fails(tmp_path: Path) -> None:
    mod = _load_parity_module()
    repo = _write_synthetic_release_repo(
        tmp_path / "mismatch",
        pyproject_version="2.0.0",
        plugin_version="1.9.0",
        badge_version="2.0.0",
        wheel_tag_version="2.0.0",
        wheel_file_version="1.9.5",
        llms_version="2.0.0",
        agent_setup_version="1.8.0",
        changelog_version="2.0.0",
    )
    result = mod.check_release_parity(repo)
    assert result["status"] == "mismatch"
    assert result["exit_code"] == 1
    assert result["expected_version"] == "2.0.0"

    mismatched_files = {item["file"] for item in result["mismatches"]}
    assert {"plugin.json", "README.md", "docs/AGENT-SETUP.md"} <= mismatched_files
    assert all(item["expected"] == "2.0.0" for item in result["mismatches"])
    assert all(item.get("hint") for item in result["mismatches"])


def test_strict_exit_warns_on_missing_optional_files(tmp_path: Path) -> None:
    mod = _load_parity_module()
    repo = tmp_path / "partial"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "1.2.3"\n',
        encoding="utf-8",
    )

    relaxed = mod.check_release_parity(repo, strict_exit=False)
    assert relaxed["status"] == "ok"
    assert relaxed["exit_code"] == 0
    assert relaxed["missing_files"]

    strict = mod.check_release_parity(repo, strict_exit=True)
    assert strict["status"] == "warning"
    assert strict["exit_code"] == 2
    assert strict["missing_files"] == relaxed["missing_files"]


def test_cli_dry_run_json_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_parity_module()
    exit_code = mod.main(["--repo-root", str(REPO_ROOT), "--dry-run", "--json"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["exit_code"] == 0
    assert payload["mismatches"] == []
