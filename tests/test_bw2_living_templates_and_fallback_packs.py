"""Behavioral tests for BW-2 living issue form templates, project templates, and offline fallback packs."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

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


def _parse_yaml_scalar(raw: str) -> str | bool:
    val = raw.strip()
    if val in ("true", "True"):
        return True
    if val in ("false", "False"):
        return False
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        return val[1:-1]
    return val


def _parse_issue_template_yaml(text: str) -> dict[str, object]:
    """Parse the GitHub Issue Form / config YAML subset using only stdlib."""
    data: dict[str, object] = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent != 0 or ":" not in stripped:
            i += 1
            continue
        key, _, raw_val = stripped.partition(":")
        key = key.strip()
        raw_val = raw_val.strip()
        if raw_val:
            data[key] = _parse_yaml_scalar(raw_val)
            i += 1
            continue

        # Block value (list of scalars or list of dicts)
        i += 1
        items: list[object] = []
        current_item: dict[str, object] | None = None
        current_section: str | None = None
        block_scalar_indent: int | None = None
        while i < len(lines):
            bline = lines[i]
            bstripped = bline.strip()
            if not bstripped or bstripped.startswith("#"):
                i += 1
                continue
            bindent = len(bline) - len(bline.lstrip(" "))
            if bindent == 0:
                break
            if block_scalar_indent is not None:
                if bindent >= block_scalar_indent:
                    i += 1
                    continue
                block_scalar_indent = None
            if bindent == 2 and bstripped.startswith("- "):
                if current_item is not None:
                    items.append(current_item)
                    current_item = None
                current_section = None
                entry = bstripped[2:].strip()
                if ":" in entry:
                    ek, _, ev = entry.partition(":")
                    current_item = {ek.strip(): _parse_yaml_scalar(ev)}
                else:
                    items.append(_parse_yaml_scalar(entry))
            elif current_item is not None and bindent == 4 and ":" in bstripped:
                sk, _, sv = bstripped.partition(":")
                sk = sk.strip()
                sv = sv.strip()
                if sv:
                    current_item[sk] = _parse_yaml_scalar(sv)
                    current_section = None
                else:
                    current_item[sk] = {}
                    current_section = sk
            elif (
                current_item is not None
                and current_section is not None
                and bindent == 6
                and ":" in bstripped
            ):
                nk, _, nv = bstripped.partition(":")
                nk = nk.strip()
                nv = nv.strip()
                section_map = current_item[current_section]
                assert isinstance(section_map, dict)
                if nv == "|":
                    # Consume indented block scalar lines
                    buf: list[str] = []
                    block_scalar_indent = bindent + 2
                    j = i + 1
                    while j < len(lines):
                        sline = lines[j]
                        if not sline.strip():
                            buf.append("")
                            j += 1
                            continue
                        sindent = len(sline) - len(sline.lstrip(" "))
                        if sindent < block_scalar_indent:
                            break
                        buf.append(sline[block_scalar_indent:])
                        j += 1
                    section_map[nk] = "\n".join(buf).strip()
                    block_scalar_indent = None
                    i = j - 1
                else:
                    section_map[nk] = _parse_yaml_scalar(nv)
            i += 1
        if current_item is not None:
            items.append(current_item)
        data[key] = items
    return data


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
        data = _parse_issue_template_yaml(path.read_text(encoding="utf-8"))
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
            for item in body:
                assert isinstance(item, dict)
                assert item.get("type"), f"{filename} body item missing type"
                if item.get("type") != "markdown":
                    assert item.get("id"), f"{filename} body item missing id"
                    attrs = item.get("attributes")
                    assert isinstance(attrs, dict) and attrs.get("label"), (
                        f"{filename} body item {item.get('id')} missing attributes.label"
                    )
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
