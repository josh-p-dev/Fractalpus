"""Behavioral tests for AC-3 #7949 code-generates-prose skill manifest renderer."""

from __future__ import annotations

import re
from pathlib import Path

from fractalpus.docs_sync.pipeline import run_living_docs_pipeline
from fractalpus.docs_sync.skill_manifest_renderer import (
    SKILL_MANIFEST_END,
    SKILL_MANIFEST_START,
    discover_skill_manifest,
    render_skill_manifest_block,
    sync_skill_manifest_docs,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _skill_present(text: str, skill_id: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_-]){re.escape(skill_id)}(?![A-Za-z0-9_-])", text) is not None


def _write_skill(repo_root: Path, skill_id: str, description: str) -> None:
    skill_dir = repo_root / "skills" / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {skill_id}\ndescription: \"{description}\"\n---\n\n# {skill_id}\n",
        encoding="utf-8",
    )


def test_dynamic_discovery_and_write_check_idempotency(tmp_path: Path) -> None:
    _write_skill(tmp_path, "alpha-skill", "Alpha synthetic skill.")
    _write_skill(tmp_path, "beta-skill", "Beta synthetic skill.")
    llms = tmp_path / "llms.txt"
    agent_setup = tmp_path / "docs" / "AGENT-SETUP.md"
    agent_setup.parent.mkdir(parents=True, exist_ok=True)
    llms.write_text(f"# LLMS\n\n{SKILL_MANIFEST_START}\n{SKILL_MANIFEST_END}\n", encoding="utf-8")
    agent_setup.write_text(f"# Agent Setup\n\n{SKILL_MANIFEST_START}\n{SKILL_MANIFEST_END}\n", encoding="utf-8")

    check_before = sync_skill_manifest_docs(tmp_path, write=False)
    assert check_before["ok"] is False
    assert check_before["skills_discovered"] == 2
    assert len(check_before["mismatches"]) == 2
    assert "alpha-skill" not in llms.read_text(encoding="utf-8")

    write_res = sync_skill_manifest_docs(tmp_path, write=True)
    assert write_res["ok"] is True
    assert set(write_res["updated_files"]) == {"llms.txt", "docs/AGENT-SETUP.md"}

    llms_text = llms.read_text(encoding="utf-8")
    agent_text = agent_setup.read_text(encoding="utf-8")
    for text in (llms_text, agent_text):
        assert SKILL_MANIFEST_START in text
        assert SKILL_MANIFEST_END in text
        assert _skill_present(text, "alpha-skill")
        assert _skill_present(text, "beta-skill")

    # Idempotent second write
    second_write = sync_skill_manifest_docs(tmp_path, write=True)
    assert second_write["ok"] is True
    assert second_write["updated_files"] == []

    check_after = sync_skill_manifest_docs(tmp_path, write=False)
    assert check_after["ok"] is True
    assert check_after["mismatches"] == []


def test_empty_repo_and_missing_targets_graceful(tmp_path: Path) -> None:
    empty_res = sync_skill_manifest_docs(tmp_path, write=False)
    assert empty_res["ok"] is True
    assert empty_res["skills_discovered"] == 0
    assert empty_res["checked_files"] == []

    _write_skill(tmp_path, "solo-skill", "Solo skill with no docs.")
    no_docs_res = sync_skill_manifest_docs(tmp_path, write=True)
    assert no_docs_res["ok"] is True
    assert no_docs_res["skills_discovered"] == 1
    assert no_docs_res["checked_files"] == []
    assert no_docs_res["updated_files"] == []


def test_render_skill_manifest_formats() -> None:
    skills = [
        {"id": "gamma-skill", "name": "gamma-skill", "description": "Gamma desc.", "rel_path": "skills/gamma-skill/SKILL.md"}
    ]
    llms_block = render_skill_manifest_block(skills, fmt="llms")
    agent_block = render_skill_manifest_block(skills, fmt="agent_setup")
    assert "`gamma-skill`" in llms_block
    assert "`gamma-skill`" in agent_block
    assert "../skills/gamma-skill/SKILL.md" in agent_block


def test_pipeline_wires_skill_manifest_sync() -> None:
    res = run_living_docs_pipeline(_REPO_ROOT, write=False, offline=True)
    assert "skill_manifest" in res
    sm = res["skill_manifest"]
    assert sm["ok"] is True
    assert sm["skills_discovered"] > 0
    assert sm["checked_files"] == ["llms.txt", "docs/AGENT-SETUP.md"]


def test_live_repo_docs_contain_all_discovered_skills() -> None:
    manifest = discover_skill_manifest(_REPO_ROOT)
    assert len(manifest) > 0
    llms_text = (_REPO_ROOT / "llms.txt").read_text(encoding="utf-8")
    agent_text = (_REPO_ROOT / "docs" / "AGENT-SETUP.md").read_text(encoding="utf-8")
    for item in manifest:
        sid = item["id"]
        assert _skill_present(llms_text, sid), f"llms.txt missing skill '{sid}'"
        assert _skill_present(agent_text, sid), f"docs/AGENT-SETUP.md missing skill '{sid}'"
