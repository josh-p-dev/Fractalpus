"""Behavioral tests for BW-2 living issue form templates, project templates, and offline fallback packs."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from fractalpus.commands.cli_cells._shared import find_plugin_root
from fractalpus.smartscripts.pack_loader import (
    clear_pack_cache,
    discover_declarative_packs,
    load_declarative_pack,
    validate_pack_manifest,
)

EXPECTED_ISSUE_FORMS = ("epic.yml", "sub_issue.yml", "decision.yml", "config.yml")
EXPECTED_PACK_IDS = (
    "living-issue-author",
    "living-issue-auditor",
    "living-issue-memory-sync",
    "living-issue-context-packer",
)

_INVENTED_CAP_RE = re.compile(
    r"\b(?:HARD_CAP_|MAX_TABS|MAX_WORKERS|clamp_[a-z_]*concurrency)\b"
)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\")
_MAC_HOME_RE = re.compile(r"/Users/[^/\s]+")


def _worktree_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_issue_templates_parse_and_resolve_via_find_plugin_root() -> None:
    """All 4 GitHub Issue Form templates parse as valid YAML with required fields and resolve via find_plugin_root()."""
    root = find_plugin_root()
    template_dir = root / "templates" / "github" / "ISSUE_TEMPLATE"
    if not template_dir.is_dir():
        template_dir = _worktree_root() / "templates" / "github" / "ISSUE_TEMPLATE"
    assert template_dir.is_dir(), f"Missing ISSUE_TEMPLATE directory: {template_dir}"

    for filename in EXPECTED_ISSUE_FORMS:
        path = template_dir / filename
        assert path.is_file(), f"Missing template file: {path}"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(data, dict), f"{filename} must parse to a YAML mapping"
        if filename == "config.yml":
            assert "contact_links" in data
            assert isinstance(data["contact_links"], list) and len(data["contact_links"]) >= 1
            for link in data["contact_links"]:
                assert isinstance(link, dict)
                assert link.get("name") and link.get("url") and link.get("about")
        else:
            assert data.get("name"), f"{filename} missing name"
            assert data.get("description"), f"{filename} missing description"
            body = data.get("body")
            assert isinstance(body, list) and len(body) >= 1, f"{filename} missing body items"
            has_required_field = any(
                isinstance(item, dict)
                and isinstance(item.get("validations"), dict)
                and item["validations"].get("required") is True
                for item in body
            )
            assert has_required_field, f"{filename} must define at least one required field"


def test_project_templates_include_living_github_memory_pointers() -> None:
    """AGENTS.project.md.tmpl and CURRENT.md.tmpl include Living GitHub Memory pointers."""
    root = _worktree_root()
    agents_text = (root / "templates" / "AGENTS.project.md.tmpl").read_text(encoding="utf-8")
    current_text = (root / "templates" / "CURRENT.md.tmpl").read_text(encoding="utf-8")

    assert "Living GitHub Memory" in agents_text
    assert "templates/github/ISSUE_TEMPLATE/" in agents_text
    assert "Living GitHub Memory" in current_text
    assert "Epic" in current_text and "Sub-Issue" in current_text


@pytest.mark.parametrize("pack_id", EXPECTED_PACK_IDS)
def test_living_issue_fallback_packs_discover_and_validate(pack_id: str) -> None:
    """Each bundled living_issue pack is auto-discovered, validates as smartscript.v2.1, and stays read-only/offline-honest."""
    clear_pack_cache()
    discovered = discover_declarative_packs(category="living_issue")
    assert pack_id in discovered, f"{pack_id} not discovered under smartscripts/packs/living_issue"

    manifest = load_declarative_pack(pack_id, category="living_issue")
    result = validate_pack_manifest(manifest)
    assert result["ok"] is True, f"{pack_id} failed validation: {result}"

    assert manifest["schema_version"] == "smartscript.v2.1"
    assert manifest["extends"] == "depot://bases/3gear-core"
    assert manifest["effect_row"] == ["read_only"]

    metadata = manifest.get("metadata", {})
    assert metadata.get("provenance") == "s0_deterministic"
    assert metadata.get("offline_fallback") is True
    assert metadata.get("unkeyed_status") == "UNVERIFIED_OFFLINE"

    raw_text = json.dumps(manifest)
    assert not _INVENTED_CAP_RE.search(raw_text), f"{pack_id} contains INVENTED_CAP pattern"
    assert not _WIN_PATH_RE.search(raw_text), f"{pack_id} contains Windows path prefix"
    assert not _MAC_HOME_RE.search(raw_text), f"{pack_id} contains macOS home path prefix"
