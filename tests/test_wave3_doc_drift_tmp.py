"""Mechanical doc-drift guards for Wave-3 v1.1.0 documentation parity.

Note: Designed to be folded cleanly into ``tests/test_wave3_release_and_cli.py``
during integration. Uses pure Python 3.10+ stdlib introspection against live
repository manifests, CLI parser choices, skills, and PCP role definitions.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_public_hygiene  # noqa: E402
from scripts import fractalpus_cli  # noqa: E402

DOC_PATHS = {
    "README.md": REPO_ROOT / "README.md",
    "llms.txt": REPO_ROOT / "llms.txt",
    "docs/AGENT-SETUP.md": REPO_ROOT / "docs" / "AGENT-SETUP.md",
}


def _read_docs() -> dict[str, str]:
    return {name: path.read_text(encoding="utf-8") for name, path in DOC_PATHS.items()}


def _discover_cli_subcommands() -> list[str]:
    parser = fractalpus_cli.build_parser()
    subcommands: list[str] = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction) and isinstance(action.choices, dict):
            for name in action.choices:
                if not name.startswith("_") and name not in subcommands:
                    subcommands.append(name)
    assert subcommands, "Expected build_parser() to register at least one CLI subcommand"
    return sorted(subcommands)


def test_cli_subcommands_documented_without_drift() -> None:
    """Every registered CLI subcommand and `fractalpus metrics` must appear in core docs."""
    docs = _read_docs()
    subcommands = _discover_cli_subcommands()

    for doc_name, content in docs.items():
        missing = [cmd for cmd in subcommands if f"fractalpus {cmd}" not in content]
        assert not missing, f"{doc_name} is missing CLI subcommands: {missing}"
        assert "fractalpus metrics" in content, f"{doc_name} must document `fractalpus metrics`"


def test_version_and_changelog_parity() -> None:
    """Live version must match between plugin.json, pyproject.toml, and CHANGELOG.md."""
    plugin_data = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
    plugin_version = str(plugin_data["version"]).strip()

    pyproject_version, err = check_public_hygiene._read_pyproject_version(REPO_ROOT / "pyproject.toml")
    assert err is None, f"Failed to read pyproject.toml version: {err}"
    assert pyproject_version == plugin_version, (
        f"Version mismatch: plugin.json={plugin_version!r} vs pyproject.toml={pyproject_version!r}"
    )

    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    expected_heading = f"## [{plugin_version}]"
    assert expected_heading in changelog, (
        f"CHANGELOG.md is missing heading {expected_heading!r} for live version {plugin_version!r}"
    )


def test_all_skills_documented_in_core_docs() -> None:
    """Every bundled skill under skills/*/SKILL.md must be listed in llms.txt and core docs."""
    skill_names = sorted(p.parent.name for p in (REPO_ROOT / "skills").glob("*/SKILL.md"))
    assert len(skill_names) == 13, f"Expected 13 bundled skills, found {len(skill_names)}: {skill_names}"

    docs = _read_docs()
    for doc_name in ("llms.txt", "README.md", "docs/AGENT-SETUP.md"):
        content = docs[doc_name]
        missing = [name for name in skill_names if name not in content]
        assert not missing, f"{doc_name} is missing bundled skills: {missing}"


def test_all_pcp_roles_documented_in_core_docs() -> None:
    """Every DRY role in pcp/roles/*.md must be documented in llms.txt, README.md, and AGENT-SETUP.md."""
    role_names = sorted(p.stem for p in (REPO_ROOT / "pcp" / "roles").glob("*.md"))
    assert len(role_names) == 8, f"Expected 8 PCP roles, found {len(role_names)}: {role_names}"

    docs = _read_docs()
    for doc_name in ("llms.txt", "README.md", "docs/AGENT-SETUP.md"):
        content = docs[doc_name]
        missing = [role for role in role_names if role not in content]
        assert not missing, f"{doc_name} is missing PCP roles: {missing}"


def test_wave3_key_capabilities_documented() -> None:
    """Core docs must cover Wave-3 v1.1.0 capabilities and key runtime modules."""
    docs = _read_docs()
    required_terms = (
        "fractalpus metrics",
        "1.1.0",
        "fractal_topology_guard.py",
        "pcp_recovery_hook.py",
        "rsi_metrics.py",
        "pcp_engine.py",
    )
    for doc_name, content in docs.items():
        missing = [term for term in required_terms if term not in content]
        assert not missing, f"{doc_name} is missing Wave-3 terms: {missing}"
