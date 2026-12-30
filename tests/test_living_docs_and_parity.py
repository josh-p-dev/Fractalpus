"""Unit tests for living-docs sync, CLI discovery parity, and release parity gates.

All tests run purely offline against synthetic ``tmp_path`` fixtures with zero
hardcoded live repository counts.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
REAL_MANIFEST_PATH = REPO_ROOT / "docs" / "LIVING_DOCS_MANIFEST.json"


def _load_script_module(name: str) -> ModuleType:
    """Load a module from ``scripts/`` dynamically without mutating ``sys.path``."""
    cache_key = f"_test_living_docs_{name}"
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


def _build_synthetic_repo(tmp_path: Path, *, version: str = "3.6.0") -> Path:
    """Create a minimal synthetic Fractalpus-shaped repo fixture under ``tmp_path``."""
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
        "\n".join(
            [
                "# Changelog",
                "",
                f"## [{version}] - 2026-01-01",
                "- Added synthetic living-docs sync test fixture.",
                "",
            ]
        ),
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
                "    sub.add_parser('beta')",
                "    return parser",
                "",
            ]
        ),
    )
    _write(
        repo / "fractalpus" / "commands" / "sample_cmd.py",
        "\n".join(
            [
                "def CommandSpec(**kwargs):",
                "    return kwargs",
                "",
                "COMMAND = CommandSpec(name='sample', help='sample command')",
                "",
            ]
        ),
    )
    _write(repo / "pcp" / "roles" / "builder.md", "# Builder\n")
    _write(repo / "pcp" / "levels" / "L0.md", "# L0\n")
    _write(repo / "skills" / "demo" / "SKILL.md", "# Demo Skill\n")

    # Copy real manifest so tests validate the actual manifest contract.
    manifest_text = REAL_MANIFEST_PATH.read_text(encoding="utf-8")
    _write(repo / "docs" / "LIVING_DOCS_MANIFEST.json", manifest_text)

    wheel = (
        "https://github.com/josh-p-dev/Fractalpus/releases/download/"
        "v0.1.0/fractalpus-0.1.0-py3-none-any.whl"
    )
    _write(
        repo / "README.md",
        "\n".join(
            [
                "# Fractalpus",
                "",
                '<img alt="Version: 0.1.0" src="https://img.shields.io/badge/version-0.1.0-purple" />',
                f"Install: `{wheel}`",
                "",
                "### `v0.1.0` — Latest, Live on `main`",
                "",
                "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->",
                "stale metrics",
                "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->",
                "",
            ]
        ),
    )
    _write(
        repo / "llms.txt",
        "\n".join(
            [
                "# Fractalpus (`0.1.0`)",
                "",
                f"Wheel: {wheel}",
                "",
                "## 99 Top-Level CLI Commands (scripts/fractalpus_cli.py)",
                "",
                "## 99 Bundled Skills (`skills/*/SKILL.md`)",
                "",
                "- **Live Scripts (`99` `scripts/*.py` modules):** demo",
                "",
                "(`show|set eco|cruise|high|overdrive`, default `eco`)",
                "at `pcp_rotation_compactions: 9`",
                "",
                "## Live `v0.1.0` Capabilities",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "stale llms snapshot",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
                "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:START -->",
                "stale cli commands",
                "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:END -->",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "ROADMAP.md",
        "\n".join(
            [
                "# Fractalpus Roadmap (`v0.1.0`) — `josh-p-dev/Fractalpus`",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "stale roadmap",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "CAPABILITIES-AND-ROADMAP.md",
        "\n".join(
            [
                "# Fractalpus Capabilities & Roadmap (v0.1.0)",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "stale capabilities",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "ARCHITECTURE.md",
        "\n".join(
            [
                "# Fractalpus Architecture (`v0.1.0`)",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "stale architecture",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "AGENT-SETUP.md",
        "\n".join(
            [
                "# Fractalpus (`v0.1.0`) — Agent-Native Setup & Configuration Reference",
                "",
                f"Wheel: {wheel}",
                "",
                "## 4. Native CLI Reference (All 99 Top-Level Commands — v0.1.0)",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "stale agent setup",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
                "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:START -->",
                "stale cli commands",
                "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:END -->",
                "",
            ]
        ),
    )
    return repo


def test_sync_living_docs_write_then_check_is_idempotent(tmp_path: Path) -> None:
    sync_mod = _load_script_module("sync_living_docs")
    repo = _build_synthetic_repo(tmp_path, version="3.6.0")

    expected_cmds = sync_mod.discover_top_level_cli_commands(repo)
    assert expected_cmds == ["alpha", "beta", "sample"]
    expected_cli_count = len(expected_cmds)

    write_result = sync_mod.sync_living_docs(repo, write=True)
    assert write_result["exit_code"] == 0, write_result["mismatches"]

    check_result = sync_mod.check_living_docs(repo)
    assert check_result["exit_code"] == 0, check_result["mismatches"]
    assert check_result["mismatches"] == []

    llms_text = (repo / "llms.txt").read_text(encoding="utf-8")
    assert f"## {expected_cli_count} Top-Level CLI Commands (`scripts/fractalpus_cli.py`)" in llms_text

    readme_text = (repo / "README.md").read_text(encoding="utf-8")
    assert "### `v3.6.0` — Latest, Live on `main`" in readme_text
    block_match = re.search(
        r"<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->(.*?)"
        r"<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->",
        readme_text,
        re.DOTALL,
    )
    assert block_match is not None
    block_body = block_match.group(1)
    assert "3.6.0" in block_body
    assert str(expected_cli_count) in block_body


def test_readme_live_metrics_drift_and_stale_heading_fail_closed(tmp_path: Path) -> None:
    sync_mod = _load_script_module("sync_living_docs")
    repo = _build_synthetic_repo(tmp_path, version="3.6.0")

    assert sync_mod.sync_living_docs(repo, write=True)["exit_code"] == 0

    readme_path = repo / "README.md"
    readme_text = readme_path.read_text(encoding="utf-8")
    readme_text = readme_text.replace(
        "### `v3.6.0` — Latest, Live on `main`",
        "### `v3.0.0` — Latest, Live on `main`",
    )
    readme_text = re.sub(
        r"(<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->)(.*?)"
        r"(<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->)",
        r"\1\ndrifted live metrics content\n\3",
        readme_text,
        flags=re.DOTALL,
    )
    readme_path.write_text(readme_text, encoding="utf-8", newline="\n")

    check_result = sync_mod.check_living_docs(repo)
    assert check_result["exit_code"] == 1
    labels = [str(item.get("label", "")) for item in check_result["mismatches"]]
    assert any("readme_live_metrics" in lbl for lbl in labels), labels
    assert any("stale_heading" in lbl for lbl in labels), labels


def test_release_parity_doc_relative_links_and_reports_exclusion(tmp_path: Path) -> None:
    parity_mod = _load_script_module("check_release_parity")
    repo = tmp_path / "repo"
    _write(repo / "pyproject.toml", '[project]\nname = "fractalpus"\nversion = "3.6.0"\n')
    _write(
        repo / "README.md",
        "\n".join(
            [
                "# Fractalpus",
                "",
                '<img alt="Version: 3.6.0" src="https://img.shields.io/badge/version-3.6.0-purple" />',
                "",
                "See [guide](docs/GUIDE.md).",
                "",
            ]
        ),
    )
    _write(repo / "docs" / "TARGET.md", "# Target\n")
    _write(
        repo / "docs" / "LIVING_DOCS_MANIFEST.json",
        json.dumps(
            {
                "docs": [{"path": "README.md"}],
                "truth_invariants": {
                    "forbidden_phrases": [
                        {"id": "no_local_jev", "pattern": r"\blocal\s+Jev\b", "message": "Jev is hosted-only."},
                        {"id": "no_zero_dollar_jev", "pattern": r"\$0\s+Jev\b", "message": "Jev is not $0."},
                        {"id": "no_in_process_jev", "pattern": r"\bJev\s+in-process\b", "message": "Jev is not in-process."},
                    ]
                },
            }
        ),
    )
    _write(
        repo / "docs" / "GUIDE.md",
        "\n".join(
            [
                "# Guide",
                "",
                "Valid link: [target](TARGET.md)",
                "Broken link: [broken](DOES_NOT_EXIST.md)",
                "Inline code example: `[fake](missing.md)`",
                "",
                "```markdown",
                "[fenced](also_missing.md)",
                "```",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "ghost-hands" / "README.md",
        "# CUL\n\nBroken CUL link: [gone](nope.md)\n",
    )
    _write(
        repo / "docs" / "reports" / "old_report.md",
        "# Old Report\n\nArchived link: [dead](missing_report_asset.md)\n",
    )

    result = parity_mod.check_release_parity(repo)
    assert result["exit_code"] == 1

    broken_links = [
        item for item in result["mismatches"] if item.get("label") == "doc.broken_relative_link"
    ]
    broken_pairs = {(item["file"], item["found"]) for item in broken_links}

    assert ("docs/GUIDE.md", "DOES_NOT_EXIST.md") in broken_pairs
    assert ("docs/ghost-hands/README.md", "nope.md") in broken_pairs
    assert ("docs/GUIDE.md", "missing.md") not in broken_pairs
    assert ("docs/GUIDE.md", "also_missing.md") not in broken_pairs
    assert all(not item["file"].startswith("docs/reports/") for item in broken_links)


def test_release_parity_jev_honesty_scan_across_docs(tmp_path: Path) -> None:
    parity_mod = _load_script_module("check_release_parity")
    repo = tmp_path / "repo"
    _write(repo / "pyproject.toml", '[project]\nname = "fractalpus"\nversion = "3.6.0"\n')
    _write(
        repo / "README.md",
        '# Fractalpus\n\n<img alt="Version: 3.6.0" src="https://example.com/v.svg" />\n',
    )
    _write(
        repo / "docs" / "LIVING_DOCS_MANIFEST.json",
        json.dumps(
            {
                "docs": [{"path": "README.md"}],
                "truth_invariants": {
                    "forbidden_phrases": [
                        {"id": "no_local_jev", "pattern": r"\blocal\s+Jev\b", "message": "Jev is hosted-only."},
                        {"id": "no_zero_dollar_jev", "pattern": r"\$0\s+Jev\b", "message": "Jev is not $0."},
                        {"id": "no_in_process_jev", "pattern": r"\bJev\s+in-process\b", "message": "Jev is not in-process."},
                    ]
                },
            }
        ),
    )
    _write(
        repo / "docs" / "GUIDE.md",
        "\n".join(
            [
                "# Guide",
                "",
                "Do not claim local Jev support.",
                "Do not claim $0 Jev execution.",
                "Do not claim Jev in-process triage.",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "reports" / "archive.md",
        "# Archive\n\nHistorical note mentioning local Jev.\n",
    )

    result = parity_mod.check_release_parity(repo)
    assert result["exit_code"] == 1

    jev_findings = [
        item
        for item in result["mismatches"]
        if str(item.get("label", "")).startswith("doc.truth_invariant.")
    ]
    guide_labels = {item["label"] for item in jev_findings if item["file"] == "docs/GUIDE.md"}
    assert "doc.truth_invariant.no_local_jev" in guide_labels
    assert "doc.truth_invariant.no_zero_dollar_jev" in guide_labels
    assert "doc.truth_invariant.no_in_process_jev" in guide_labels
    assert all(not item["file"].startswith("docs/reports/") for item in jev_findings)


def test_cli_command_discovery_parity_inline_and_cells(tmp_path: Path) -> None:
    sync_mod = _load_script_module("sync_living_docs")
    hygiene_mod = _load_script_module("check_public_hygiene")
    repo = tmp_path / "repo"
    cli_path = _write(
        repo / "scripts" / "fractalpus_cli.py",
        "\n".join(
            [
                "import argparse",
                "",
                "def build_parser():",
                "    parser = argparse.ArgumentParser(prog='fractalpus')",
                "    sub = parser.add_subparsers(dest='command')",
                "    sub.add_parser('alpha')",
                "    sub.add_parser('beta')",
                "    return parser",
                "",
            ]
        ),
    )
    _write(
        repo / "fractalpus" / "commands" / "gamma_cmd.py",
        "\n".join(
            [
                "def CommandSpec(**kwargs):",
                "    return kwargs",
                "",
                "SPEC = CommandSpec(name='gamma', help='gamma command')",
                "",
            ]
        ),
    )

    sync_cmds = sync_mod.discover_top_level_cli_commands(repo)
    hygiene_cmds, err = hygiene_mod._extract_cli_subcommands_ast(cli_path)
    assert err is None
    assert sync_cmds == ["alpha", "beta", "gamma"]
    assert hygiene_cmds == sync_cmds

    _write(
        repo / "fractalpus" / "commands" / "delta_cmd.py",
        "\n".join(
            [
                "def CommandSpec(name, help=''):",
                "    return {'name': name, 'help': help}",
                "",
                "SPEC = CommandSpec('delta', 'delta command')",
                "",
            ]
        ),
    )

    sync_cmds_after = sync_mod.discover_top_level_cli_commands(repo)
    hygiene_cmds_after, err_after = hygiene_mod._extract_cli_subcommands_ast(cli_path)
    assert err_after is None
    assert sync_cmds_after == ["alpha", "beta", "delta", "gamma"]
    assert hygiene_cmds_after == sync_cmds_after
    assert len(hygiene_cmds_after) == len(sync_cmds_after)


def test_roadmap_milestones_reflect_v360_shipped_and_v370_planned(tmp_path: Path) -> None:
    sync_mod = _load_script_module("sync_living_docs")
    repo = tmp_path / "repo"
    _write(repo / "pyproject.toml", '[project]\nname = "fractalpus"\nversion = "3.6.0"\n')

    facts = sync_mod.collect_canonical_facts(repo, expected_version="3.6.0")
    roadmap_block = str(facts["roadmap_block"])

    def _row_for(version_tag: str) -> str:
        for line in roadmap_block.splitlines():
            if version_tag in line and line.lstrip().startswith("|"):
                return line
        raise AssertionError(f"Missing roadmap table row for {version_tag} in:\n{roadmap_block}")

    v360_row = _row_for("v3.6.0")
    v400_row = _row_for("v4.0.0")
    v500_row = _row_for("v5.0.0")

    assert "Shipped (Current)" in v360_row
    assert "Shipped" not in v400_row
    assert ("In Progress" in v400_row) or ("Planned" in v400_row)
    assert "Shipped" not in v500_row
    assert ("In Progress" in v500_row) or ("Planned" in v500_row)


def test_cli_command_discovery_includes_cli_cells_direct_and_loop_registrations(tmp_path: Path) -> None:
    sync_mod = _load_script_module("sync_living_docs")
    repo = tmp_path / "repo"
    _write(
        repo / "scripts" / "fractalpus_cli.py",
        "\n".join(
            [
                "import argparse",
                "",
                "def build_parser():",
                "    parser = argparse.ArgumentParser(prog='fractalpus')",
                "    sub = parser.add_subparsers(dest='command')",
                "    return parser",
                "",
            ]
        ),
    )
    _write(
        repo / "fractalpus" / "commands" / "root_cmd.py",
        "def CommandSpec(**kwargs): return kwargs\nSPEC = CommandSpec(name='root-spec')\n",
    )
    _write(
        repo / "fractalpus" / "commands" / "cli_cells" / "alpha_cell.py",
        "\n".join(
            [
                "MODULE_SPECS = (('mod-loop', 'help'),)",
                "def register_parser(subparsers, skip_cmds=None):",
                "    p = subparsers.add_parser('direct', help='direct cmd')",
                "    nested = p.add_subparsers(dest='nested')",
                "    nested.add_parser('nested-should-ignore')",
                "    for cmd, desc in (('inline-a', 'a'), ('inline-b', 'b')):",
                "        subparsers.add_parser(cmd, help=desc)",
                "    local_specs = (('local-x', 'x', False), ('root-spec', 'dup', True))",
                "    for name, desc, _skip in local_specs:",
                "        subparsers.add_parser(name, help=desc)",
                "    for name, desc in MODULE_SPECS:",
                "        subparsers.add_parser(name, help=desc)",
                "",
            ]
        ),
    )
    _write(
        repo / "fractalpus" / "commands" / "cli_cells" / "_private_helper.py",
        "def register_parser(subparsers):\n    subparsers.add_parser('private-ignore')\n",
    )

    cmds = sync_mod.discover_top_level_cli_commands(repo)
    assert cmds == ["direct", "inline-a", "inline-b", "local-x", "mod-loop", "root-spec"]


def _build_parity_clean_synthetic_repo(tmp_path: Path) -> Path:
    """Build a synthetic repo where full release parity starts at exit_code == 0."""
    sync_mod = _load_script_module("sync_living_docs")
    repo = _build_synthetic_repo(tmp_path)
    # Create target docs referenced by autogen blocks so relative-link checks pass.
    _write(repo / "docs" / "JEV-SETUP.md", "# Jev Setup\n")
    _write(repo / "docs" / "PEER-REVIEWERS.md", "# Peer Reviewers\n")
    # Sync README badge & wheel URL to the fixture version (sync_living_docs owns autogen/headings).
    version = sync_mod.collect_canonical_facts(repo)["version"]
    readme_path = repo / "README.md"
    readme_text = readme_path.read_text(encoding="utf-8").replace("0.1.0", version)
    readme_path.write_text(readme_text, encoding="utf-8", newline="\n")
    assert sync_mod.sync_living_docs(repo, write=True)["exit_code"] == 0
    return repo


def test_long_architecture_snapshot_additive_module_count_advisory_and_strict(
    tmp_path: Path,
) -> None:
    """Long (>600 char) docs/ARCHITECTURE.md autogen line downgrades additive count drift in PR mode."""
    parity_mod = _load_script_module("check_release_parity")
    repo = _build_parity_clean_synthetic_repo(tmp_path)

    arch_text = (repo / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    snapshot_lines = [line for line in arch_text.splitlines() if "Synced Snapshot" in line]
    assert len(snapshot_lines) == 1
    assert len(snapshot_lines[0]) > 600

    # Add 5 new bundled skills so the count past char 600 increases monotonically
    # (exact .py module counts are normalized as volatile advisories in s0_facts).
    for idx in range(5):
        _write(repo / "skills" / f"extra_skill_{idx}" / "SKILL.md", f"# Extra Skill {idx}\n")

    default_res = parity_mod.check_release_parity(repo, strict=False)
    assert default_res["exit_code"] == 0, default_res["mismatches"]
    assert default_res["mismatches"] == []
    arch_advisories = [
        item for item in default_res["advisories"] if item["file"] == "docs/ARCHITECTURE.md"
    ]
    assert len(arch_advisories) == 1
    assert arch_advisories[0]["code"] == parity_mod.ADVISORY_SYNC_PENDING
    assert arch_advisories[0]["label"] == "living_doc.autogen.architecture_runtime_snapshot"
    # Internal block comparison keys must not leak into public JSON output.
    for bucket in (default_res["advisories"], default_res["mismatches"]):
        for entry in bucket:
            assert all(not key.startswith("_") for key in entry)

    strict_res = parity_mod.check_release_parity(repo, strict=True)
    assert strict_res["exit_code"] == 1
    assert any(
        item["file"] == "docs/ARCHITECTURE.md"
        and item["label"] == "living_doc.autogen.architecture_runtime_snapshot"
        for item in strict_res["mismatches"]
    )


def test_long_architecture_snapshot_regression_and_tail_prose_drift_fail_closed(
    tmp_path: Path,
) -> None:
    """Count regressions and non-numeric prose drift past char 160 fail closed in both modes."""
    sync_mod = _load_script_module("sync_living_docs")
    parity_mod = _load_script_module("check_release_parity")
    repo = _build_parity_clean_synthetic_repo(tmp_path)
    for idx in range(5):
        _write(repo / "skills" / f"skill_{idx}" / "SKILL.md", f"# Skill {idx}\n")
    assert sync_mod.sync_living_docs(repo, write=True)["exit_code"] == 0

    # 1. Regression: remove a bundled skill so live_count < doc_count.
    (repo / "skills" / "skill_0" / "SKILL.md").unlink()
    for strict_flag in (False, True):
        reg_res = parity_mod.check_release_parity(repo, strict=strict_flag)
        assert reg_res["exit_code"] == 1
        assert any(
            item["file"] == "docs/ARCHITECTURE.md"
            and item["label"] == "living_doc.autogen.architecture_runtime_snapshot"
            for item in reg_res["mismatches"]
        )

    # Restore and re-sync, then mutate non-numeric prose past char 600 alongside an additive skill.
    _write(repo / "skills" / "skill_0" / "SKILL.md", "# Skill 0\n")
    assert sync_mod.sync_living_docs(repo, write=True)["exit_code"] == 0
    _write(repo / "skills" / "skill_extra" / "SKILL.md", "# Skill Extra\n")
    arch_path = repo / "docs" / "ARCHITECTURE.md"
    arch_text = arch_path.read_text(encoding="utf-8")
    assert "Deterministically synced via" in arch_text
    assert arch_text.index("Deterministically synced via") > 600
    arch_path.write_text(
        arch_text.replace("Deterministically synced via", "Manually edited via"),
        encoding="utf-8",
        newline="\n",
    )

    for strict_flag in (False, True):
        prose_res = parity_mod.check_release_parity(repo, strict=strict_flag)
        assert prose_res["exit_code"] == 1
        assert any(
            item["file"] == "docs/ARCHITECTURE.md"
            and item["label"] == "living_doc.autogen.architecture_runtime_snapshot"
            for item in prose_res["mismatches"]
        )


def test_multiline_autogen_block_line1_additive_line2_non_numeric_fails_closed(
    tmp_path: Path,
) -> None:
    """Multi-line autogen block with additive line 1 and non-numeric drift on a later line fails."""
    parity_mod = _load_script_module("check_release_parity")
    repo = _build_parity_clean_synthetic_repo(tmp_path)

    # Add a CLI command so an early table row in README.md has additive count drift,
    # while corrupting non-numeric text on a later row in the same autogen block.
    _write(
        repo / "fractalpus" / "commands" / "extra_cmd.py",
        "def CommandSpec(**kw):\n    return kw\nCOMMAND = CommandSpec(name='extra')\n",
    )
    readme_path = repo / "README.md"
    readme_text = readme_path.read_text(encoding="utf-8")
    assert "| **Core Python Modules** |" in readme_text
    readme_path.write_text(
        readme_text.replace("| **Core Python Modules** |", "| **Core Python Stuff** |"),
        encoding="utf-8",
        newline="\n",
    )

    res = parity_mod.check_release_parity(repo, strict=False)
    assert res["exit_code"] == 1
    assert any(
        item["file"] == "README.md" and item["label"] == "living_doc.autogen.readme_live_metrics"
        for item in res["mismatches"]
    )
    assert not any(
        item["file"] == "README.md" and item["label"] == "living_doc.autogen.readme_live_metrics"
        for item in res["advisories"]
    )


def test_llms_additive_capability_counts_advisory_and_config_drift_fails_closed(
    tmp_path: Path,
) -> None:
    """llms.txt additive cli/skill/snapshot counts become advisory in PR mode; config drift still fails."""
    parity_mod = _load_script_module("check_release_parity")
    repo = _build_parity_clean_synthetic_repo(tmp_path)

    # Exclude cli_commands_index from the synthetic manifest because inserting a new command
    # name adds non-numeric text inside that block (tracked separately from count-only drift).
    manifest_path = repo / "docs" / "LIVING_DOCS_MANIFEST.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for doc in manifest["docs"]:
        doc["autogen_blocks"] = [
            b for b in doc.get("autogen_blocks", []) if b.get("id") != "cli_commands_index"
        ]
    _write(manifest_path, json.dumps(manifest, indent=2) + "\n")

    # Add 1 CLI command, 1 bundled skill, and 1 script (script count is normalized as
    # volatile advisory in s0_facts._VOLATILE_MODULE_COUNT_SPEC_IDS).
    _write(
        repo / "fractalpus" / "commands" / "extra_cmd.py",
        "def CommandSpec(**kw):\n    return kw\nCOMMAND = CommandSpec(name='extra')\n",
    )
    _write(repo / "skills" / "extra" / "SKILL.md", "# Extra Skill\n")
    _write(repo / "scripts" / "extra_helper.py", "# helper\n")

    default_res = parity_mod.check_release_parity(repo, strict=False)
    assert default_res["exit_code"] == 0, default_res["mismatches"]
    assert default_res["mismatches"] == []
    llms_advisory_labels = {
        item["label"] for item in default_res["advisories"] if item["file"] == "llms.txt"
    }
    assert {
        "living_doc.version_replacement.top_level_cli_heading",
        "living_doc.llms.bundled_skills_heading",
        "living_doc.autogen.llms_live_snapshot",
    }.issubset(llms_advisory_labels)

    strict_res = parity_mod.check_release_parity(repo, strict=True)
    assert strict_res["exit_code"] == 1
    llms_strict_labels = {
        item["label"] for item in strict_res["mismatches"] if item["file"] == "llms.txt"
    }
    assert {
        "living_doc.version_replacement.top_level_cli_heading",
        "living_doc.llms.bundled_skills_heading",
        "living_doc.autogen.llms_live_snapshot",
    }.issubset(llms_strict_labels)

    # Mutating pcp_rotation_compactions (even monotonically 1 -> 2) MUST still fail in default mode.
    cfg_path = repo / "fractalpus.config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["shift_budgets"]["pcp_rotation_compactions"] = 2
    _write(cfg_path, json.dumps(cfg, indent=2) + "\n")

    cfg_res = parity_mod.check_release_parity(repo, strict=False)
    assert cfg_res["exit_code"] == 1
    assert any(
        item["file"] == "llms.txt"
        and item["label"] == "living_doc.llms.pcp_rotation_compactions"
        for item in cfg_res["mismatches"]
    )
