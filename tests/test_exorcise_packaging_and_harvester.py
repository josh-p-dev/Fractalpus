"""Behavioral tests for R2 exorcise fixes:
1. 100% of skills/*/SKILL.md are packaged in pyproject.toml [tool.setuptools.data-files].
2. fractalpus.exorcist_cells skips `.worktrees` and does not count pytest `monkeypatch`
   env-isolation (setenv/delenv/chdir) as a mock.
3. Sniper max-files defaults in bus_cells._shared and frontier.wave_planner match
   canonical topology.sniper_max_files (20).
"""
from __future__ import annotations

import json
from pathlib import Path
import re

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

from fractalpus.bus_cells import _shared as bus_shared
from fractalpus.exorcist_cells import harvest_repo_evidence, models as exorcist_models
from fractalpus.frontier import wave_planner

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_pyproject_data_files() -> dict[str, list[str]]:
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    if tomllib is not None:
        parsed = tomllib.loads(text)
        return dict(parsed["tool"]["setuptools"]["data-files"])
    # Python 3.10 fallback parser for [tool.setuptools.data-files]
    in_section = False
    out: dict[str, list[str]] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_section = stripped == "[tool.setuptools.data-files]"
            continue
        if not in_section or "=" not in stripped:
            continue
        m = re.match(r'^"([^"]+)"\s*=\s*\["([^"]+)"\]$', stripped)
        if m:
            out[m.group(1)] = [m.group(2)]
    return out


def test_pyproject_packages_all_skill_directories() -> None:
    skill_dirs = sorted(
        p.name
        for p in (REPO_ROOT / "skills").iterdir()
        if p.is_dir() and (p / "SKILL.md").is_file()
    )
    assert skill_dirs, "Expected at least one skill directory under skills/"

    data_files = _load_pyproject_data_files()
    missing = [
        name
        for name in skill_dirs
        if f"share/fractalpus/skills/{name}" not in data_files
    ]
    assert missing == [], f"Skills missing from pyproject.toml data-files: {missing}"

    for name in skill_dirs:
        key = f"share/fractalpus/skills/{name}"
        assert f"skills/{name}/*.md" in data_files[key]


def test_exorcist_skips_worktrees_directory(tmp_path: Path) -> None:
    assert ".worktrees" in exorcist_models._SKIP_DIR_NAMES

    (tmp_path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    wt_dir = tmp_path / ".worktrees" / "lane-a"
    wt_dir.mkdir(parents=True)
    (wt_dir / "app.py").write_text("MAX_WORKERS = 999\n", encoding="utf-8")
    (wt_dir / "AGENTS.md").write_text("# Duplicate worktree rules\n", encoding="utf-8")

    packet = harvest_repo_evidence(tmp_path)
    doc_paths = [d.path for d in packet.instruction_docs]
    assert not any(".worktrees" in p for p in doc_paths), doc_paths

    const_paths = [
        item["path"] for item in packet.structural_inventory.hardcoded_numeric_constants
    ]
    assert not any(".worktrees" in p for p in const_paths), const_paths


def test_exorcist_monkeypatch_env_isolation_not_counted_as_mock(tmp_path: Path) -> None:
    assert "monkeypatch" not in exorcist_models._MOCK_IDENTIFIERS

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_env_isolation.py").write_text(
        "def test_env_isolation(monkeypatch, tmp_path):\n"
        "    monkeypatch.setenv('FRACTALPUS_MODE', 'test')\n"
        "    monkeypatch.delenv('FRACTALPUS_UNUSED', raising=False)\n"
        "    monkeypatch.chdir(tmp_path)\n"
        "    assert True\n",
        encoding="utf-8",
    )

    packet = harvest_repo_evidence(tmp_path)
    ratios = packet.structural_inventory.test_file_ratios
    assert len(ratios) == 1
    assert ratios[0]["mock_reference_count"] == 0


def test_sniper_max_files_matches_canonical_config(tmp_path: Path) -> None:
    canonical_cfg = json.loads(
        (REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8")
    )
    canonical_max = int(canonical_cfg["topology"]["sniper_max_files"])
    assert canonical_max == 20
    assert bus_shared.DEFAULT_SNIPER_MAX_FILES == canonical_max
    assert bus_shared.MAX_SNIPER_FILES == canonical_max
    assert wave_planner.SNIPER_MAX_FILES_DEFAULT == canonical_max
    assert wave_planner._resolve_sniper_max_files(tmp_path, None) == canonical_max
