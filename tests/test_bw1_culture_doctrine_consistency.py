"""Behavioral consistency and PCP budget tests for Living GitHub Memory doctrine."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import pcp_engine

LIVING_MEMORY_ANCHORS = (
    "living-issue-author",
    "living-issue-auditor",
    "living-issue-memory-sync",
    "living-issue-context-packer",
)

LEVELS = ("L0", "L1", "L2", "L3", "worker")
ROLES = ("architect", "coordinator", "builder", "chief_of_staff", "verifier")

DOCTRINE_FILES = (
    REPO_ROOT / "rules" / "AGENTS.md",
    REPO_ROOT / "skills" / "gh-board" / "SKILL.md",
    REPO_ROOT / "skills" / "gh-portal" / "SKILL.md",
    REPO_ROOT / "skills" / "init-org" / "SKILL.md",
    REPO_ROOT / "skills" / "plan" / "SKILL.md",
    REPO_ROOT / "skills" / "research-plan" / "SKILL.md",
)


def _load_max_pcp_chars() -> int:
    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    val = cfg["shift_budgets"]["max_pcp_chars"]
    assert isinstance(val, int) and val > 0
    return val


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("role", ROLES)
def test_pcp_render_within_budget_and_carries_living_memory_anchors(level: str, role: str) -> None:
    max_pcp_chars = _load_max_pcp_chars()
    card = {
        "level": level.lower(),
        "role": role,
        "slot": f"test-{level.lower()}-{role}",
        "title": f"Consistency check {level} {role}",
        "workspace_root": str(REPO_ROOT),
    }

    rendered = pcp_engine.render_pcp(
        card=card,
        plugin_root=REPO_ROOT,
        workspace_root=REPO_ROOT,
    )
    assert isinstance(rendered, dict)
    text = rendered.get("rendered_text") or rendered.get("text") or rendered.get("markdown") or ""
    assert isinstance(text, str) and text.strip(), f"Empty PCP render for {level}/{role}"
    assert len(text) <= max_pcp_chars, (
        f"PCP render for {level}/{role} exceeded max_pcp_chars "
        f"({len(text)} > {max_pcp_chars})"
    )

    missing = [anchor for anchor in LIVING_MEMORY_ANCHORS if anchor not in text]
    assert not missing, (
        f"PCP render for {level}/{role} missing Living GitHub Memory anchors: {missing}"
    )


@pytest.mark.parametrize("doc_path", DOCTRINE_FILES, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_doctrine_files_concise_and_reference_living_memory_anchors(doc_path: Path) -> None:
    assert doc_path.is_file(), f"Missing doctrine file: {doc_path}"
    content = doc_path.read_text(encoding="utf-8")
    assert content.strip(), f"Doctrine file is empty: {doc_path}"

    max_pcp_chars = _load_max_pcp_chars()
    assert len(content) <= max_pcp_chars, (
        f"Doctrine file {doc_path.relative_to(REPO_ROOT)} is bloated "
        f"({len(content)} > {max_pcp_chars} chars)"
    )

    present = [anchor for anchor in LIVING_MEMORY_ANCHORS if anchor in content]
    assert present, (
        f"Doctrine file {doc_path.relative_to(REPO_ROOT)} does not reference any "
        f"Living GitHub Memory anchor ({', '.join(LIVING_MEMORY_ANCHORS)})"
    )
