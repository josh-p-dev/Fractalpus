"""Regression tests for additive count tolerance in scripts/check_release_parity.py.

Covers concurrent-swarm additive count drift (bounded by MAX_ADDITIVE_COUNT_DELTA = 25)
while verifying hard-fail invariants remain enforced for:
  - overstated/regressed counts (documented > actual)
  - version mismatches (e.g. 5.3.0 != 5.3.1)
  - extreme un-synced additive drift (actual - documented > 25)
  - non-capability config drift (e.g. pcp_rotation_compactions)
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
REAL_MANIFEST_PATH = REPO_ROOT / "docs" / "LIVING_DOCS_MANIFEST.json"


def _load_script_module(name: str) -> ModuleType:
    cache_key = f"_test_additive_tol_{name}"
    existing = sys.modules.get(cache_key)
    if existing is not None:
        return existing
    target = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(cache_key, str(target))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[cache_key] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(cache_key, None)
        raise
    return module


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _build_synced_repo(tmp_path: Path, *, version: str = "5.3.0") -> Path:
    sync_mod = _load_script_module("sync_living_docs")
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)

    _write(
        repo / "pyproject.toml",
        f'[project]\nname = "fractalpus"\nversion = "{version}"\n',
    )
    _write(
        repo / "plugin.json",
        json.dumps({"name": "fractalpus", "version": version}, indent=2) + "\n",
    )
    _write(
        repo / "fractalpus.config.json",
        json.dumps(
            {
                "schema_version": "1.0",
                "gear_state": {"default": "cruise"},
                "shift_budgets": {"pcp_rotation_compactions": 1},
            },
            indent=2,
        )
        + "\n",
    )
    _write(
        repo / "CHANGELOG.md",
        f"# Changelog\n\n## [{version}] - 2026-12-27\n- Synthetic test fixture.\n",
    )
    _write(
        repo / "scripts" / "fractalpus_cli.py",
        "\n".join(
            [
                "import argparse",
                "",
                "def build_parser():",
                "    parser = argparse.ArgumentParser(prog='fractalpus')",
                "    sub = parser.add_subparsers(dest='command')",
                "    sub.add_parser('alpha')",
                "    return parser",
                "",
            ]
        ),
    )
    _write(repo / "pcp" / "roles" / "builder.md", "# Builder\n")
    _write(repo / "pcp" / "levels" / "L0.md", "# L0\n")
    _write(repo / "skills" / "demo" / "SKILL.md", "# Demo Skill\n")
    _write(repo / "docs" / "JEV-SETUP.md", "# Jev Setup\n")
    _write(repo / "docs" / "PEER-REVIEWERS.md", "# Peer Reviewers\n")
    _write(
        repo / "docs" / "LIVING_DOCS_MANIFEST.json",
        REAL_MANIFEST_PATH.read_text(encoding="utf-8"),
    )
    _write(repo / "fractalpus" / "mod_0.py", "VALUE = 0\n")

    wheel = (
        f"https://github.com/josh-p-dev/Fractalpus/releases/download/"
        f"v{version}/fractalpus-{version}-py3-none-any.whl"
    )
    _write(
        repo / "README.md",
        "\n".join(
            [
                "# Fractalpus",
                "",
                f'<img alt="Version: {version}" src="https://img.shields.io/badge/version-{version}-purple" />',
                f"Install: `{wheel}`",
                "",
                f"### `v{version}` — Latest, Live on `main`",
                "",
                "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->",
                "stale",
                "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->",
                "",
            ]
        ),
    )
    _write(
        repo / "llms.txt",
        "\n".join(
            [
                f"# Fractalpus (`{version}`)",
                "",
                f"Wheel: {wheel}",
                "",
                "## 1 Top-Level CLI Commands (scripts/fractalpus_cli.py)",
                "",
                "## 1 Bundled Skills (`skills/*/SKILL.md`)",
                "",
                "- **Live Scripts (`1` `scripts/*.py` modules):** demo",
                "",
                "(`show|set eco|cruise|high|overdrive`, default `cruise`)",
                "at `pcp_rotation_compactions: 1`",
                "",
                f"## Live `v{version}` Capabilities",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "stale",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "ROADMAP.md",
        "\n".join(
            [
                f"# Fractalpus Roadmap (`v{version}`) — `josh-p-dev/Fractalpus`",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "stale",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "CAPABILITIES-AND-ROADMAP.md",
        "\n".join(
            [
                f"# Fractalpus Capabilities & Roadmap (v{version})",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "stale",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "ARCHITECTURE.md",
        "\n".join(
            [
                f"# Fractalpus Architecture (`v{version}`)",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "stale",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "AGENT-SETUP.md",
        "\n".join(
            [
                f"# Fractalpus (`v{version}`) — Agent-Native Setup & Configuration Reference",
                "",
                f"Wheel: {wheel}",
                "",
                f"## 4. Native CLI Reference (All 1 Top-Level Commands — v{version})",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "stale",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
            ]
        ),
    )

    assert sync_mod.sync_living_docs(repo, write=True)["exit_code"] == 0
    return repo


def test_additive_line_pair_bounds_and_invariants() -> None:
    parity_mod = _load_script_module("check_release_parity")
    assert parity_mod.MAX_ADDITIVE_COUNT_DELTA == 25

    # +2 concurrent PRs (960 -> 962): valid additive drift.
    assert parity_mod._check_additive_line_pair(
        "| **Core Python Modules** | `960` | `fractalpus/**/*.py` |",
        "| **Core Python Modules** | `962` | `fractalpus/**/*.py` |",
    ) == (True, True)

    # Exact boundary (+25): valid additive drift.
    assert parity_mod._check_additive_line_pair(
        "| **Core Python Modules** | `960` | `fractalpus/**/*.py` |",
        "| **Core Python Modules** | `985` | `fractalpus/**/*.py` |",
    ) == (True, True)

    # Overstated count (962 -> 960): MUST hard-fail.
    assert parity_mod._check_additive_line_pair(
        "| **Core Python Modules** | `962` | `fractalpus/**/*.py` |",
        "| **Core Python Modules** | `960` | `fractalpus/**/*.py` |",
    ) == (False, False)

    # Extreme un-synced drift (960 -> 1000, +40 > 25): MUST hard-fail.
    assert parity_mod._check_additive_line_pair(
        "| **Core Python Modules** | `960` | `fractalpus/**/*.py` |",
        "| **Core Python Modules** | `1000` | `fractalpus/**/*.py` |",
    ) == (False, False)

    # Just past boundary (+26 > 25): MUST hard-fail.
    assert parity_mod._check_additive_line_pair(
        "| **Core Python Modules** | `960` | `fractalpus/**/*.py` |",
        "| **Core Python Modules** | `986` | `fractalpus/**/*.py` |",
    ) == (False, False)

    # Version mismatch (5.3.0 != 5.3.1): MUST hard-fail even with additive count.
    assert parity_mod._check_additive_line_pair(
        "Synced Snapshot (`v5.3.0`): `960` modules",
        "Synced Snapshot (`v5.3.1`): `962` modules",
    ) == (False, False)


@pytest.mark.parametrize(
    "metric_id",
    [
        "top_level_cli_heading",
        "top_level_cli_commands",
        "bundled_skills_heading",
        "bundled_skills",
        "live_scripts_count",
        "live_scripts",
        "core_python_modules",
        "test_files",
        "pcp_core_roles_bullet",
    ],
)
def test_llms_additive_count_ids_accepted_within_delta_and_rejected_over_limit(
    metric_id: str,
) -> None:
    parity_mod = _load_script_module("check_release_parity")
    ok_item = {
        "label": f"living_doc.llms.{metric_id}",
        "found": "Count: 960",
        "expected": "Count: 962",
    }
    assert parity_mod._is_additive_capability_count_drift(ok_item) is True

    over_item = {
        "label": f"living_doc.llms.{metric_id}",
        "found": "Count: 960",
        "expected": "Count: 1000",
    }
    assert parity_mod._is_additive_capability_count_drift(over_item) is False

    reg_item = {
        "label": f"living_doc.llms.{metric_id}",
        "found": "Count: 962",
        "expected": "Count: 960",
    }
    assert parity_mod._is_additive_capability_count_drift(reg_item) is False


def test_llms_config_key_never_treated_as_additive() -> None:
    parity_mod = _load_script_module("check_release_parity")
    cfg_item = {
        "label": "living_doc.llms.pcp_rotation_compactions",
        "found": "at `pcp_rotation_compactions: 1`",
        "expected": "at `pcp_rotation_compactions: 2`",
    }
    assert parity_mod._is_additive_capability_count_drift(cfg_item) is False


def test_concurrent_plus_two_modules_emits_advisory_exit_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_STRICT_DOC_PARITY", raising=False)
    monkeypatch.delenv("GITHUB_REF_TYPE", raising=False)
    parity_mod = _load_script_module("check_release_parity")
    repo = _build_synced_repo(tmp_path, version="5.3.0")

    # Simulate concurrent swarm PR adding 2 Python modules after docs were synced.
    _write(repo / "fractalpus" / "concurrent_a.py", "A = 1\n")
    _write(repo / "fractalpus" / "concurrent_b.py", "B = 2\n")

    res = parity_mod.check_release_parity(repo, strict=False)
    assert res["exit_code"] == 0, res["mismatches"]
    assert res["status"] == "ok"
    assert res["mismatches"] == []
    advisory_files = {item["file"] for item in res["advisories"]}
    assert "README.md" in advisory_files
    assert "docs/ARCHITECTURE.md" in advisory_files
    assert all(item["code"] == parity_mod.ADVISORY_SYNC_PENDING for item in res["advisories"])


def test_overstated_count_hard_fails_exit_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_STRICT_DOC_PARITY", raising=False)
    monkeypatch.delenv("GITHUB_REF_TYPE", raising=False)
    parity_mod = _load_script_module("check_release_parity")
    repo = _build_synced_repo(tmp_path, version="5.3.0")

    # Remove the synced module so documented count > actual live count.
    (repo / "fractalpus" / "mod_0.py").unlink()

    res = parity_mod.check_release_parity(repo, strict=False)
    assert res["exit_code"] == 1
    assert res["status"] == "mismatch"
    assert res["mismatches"]
    assert res["advisories"] == []


def test_version_mismatch_hard_fails_exit_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_STRICT_DOC_PARITY", raising=False)
    monkeypatch.delenv("GITHUB_REF_TYPE", raising=False)
    parity_mod = _load_script_module("check_release_parity")
    repo = _build_synced_repo(tmp_path, version="5.3.0")

    # Bump plugin.json to 5.3.1 while rest of repo stays at 5.3.0.
    plugin_path = repo / "plugin.json"
    plugin_path.write_text(
        json.dumps({"name": "fractalpus", "version": "5.3.1"}, indent=2) + "\n",
        encoding="utf-8",
    )

    res = parity_mod.check_release_parity(repo, strict=False)
    assert res["exit_code"] == 1
    assert res["status"] == "mismatch"
    assert any(
        item["file"] == "plugin.json" and item["found"] == "5.3.1" and item["expected"] == "5.3.0"
        for item in res["mismatches"]
    )


def test_extreme_additive_drift_over_25_hard_fails_exit_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_STRICT_DOC_PARITY", raising=False)
    monkeypatch.delenv("GITHUB_REF_TYPE", raising=False)
    parity_mod = _load_script_module("check_release_parity")
    repo = _build_synced_repo(tmp_path, version="5.3.0")

    # Add 26 modules (> MAX_ADDITIVE_COUNT_DELTA = 25) to simulate stale un-synced docs.
    for idx in range(26):
        _write(repo / "fractalpus" / f"drift_mod_{idx}.py", f"X = {idx}\n")

    res = parity_mod.check_release_parity(repo, strict=False)
    assert res["exit_code"] == 1
    assert res["status"] == "mismatch"
    mismatch_files = {item["file"] for item in res["mismatches"]}
    assert "README.md" in mismatch_files
    assert "docs/ARCHITECTURE.md" in mismatch_files


def test_tag_release_env_allows_plus_two_modules_and_blocks_over_25(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GITHUB_REF_TYPE=tag (release.yml) allows <=25 additive growth, fails closed on >25."""
    monkeypatch.delenv("FRACTALPUS_STRICT_DOC_PARITY", raising=False)
    monkeypatch.setenv("GITHUB_REF_TYPE", "tag")
    parity_mod = _load_script_module("check_release_parity")
    repo = _build_synced_repo(tmp_path, version="5.3.0")

    _write(repo / "fractalpus" / "concurrent_a.py", "A = 1\n")
    _write(repo / "fractalpus" / "concurrent_b.py", "B = 2\n")

    tag_ok = parity_mod.check_release_parity(repo)
    assert tag_ok["strict"] is False
    assert tag_ok["exit_code"] == 0, tag_ok["mismatches"]
    assert tag_ok["status"] == "ok"
    assert tag_ok["mismatches"] == []
    assert all(item["code"] == parity_mod.ADVISORY_SYNC_PENDING for item in tag_ok["advisories"])

    # Push drift past MAX_ADDITIVE_COUNT_DELTA (26 > 25): tag release MUST hard-fail.
    for idx in range(24):
        _write(repo / "fractalpus" / f"drift_mod_{idx}.py", f"X = {idx}\n")

    tag_fail = parity_mod.check_release_parity(repo)
    assert tag_fail["exit_code"] == 1
    assert tag_fail["status"] == "mismatch"
    assert tag_fail["mismatches"]
