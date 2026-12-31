"""Contract tests for the consent-gated depot-contribute skill (#5952)."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_PATH = REPO_ROOT / "skills" / "depot-contribute" / "SKILL.md"


def _read_skill() -> tuple[str, str]:
    assert SKILL_PATH.is_file(), f"Missing skill file: {SKILL_PATH}"
    text = SKILL_PATH.read_text(encoding="utf-8")
    m = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", text, re.DOTALL)
    assert m is not None, "skills/depot-contribute/SKILL.md missing YAML frontmatter"
    return m.group(1), text


def test_depot_contribute_frontmatter_contract() -> None:
    fm, _text = _read_skill()

    name_match = re.search(r"^name\s*:\s*(.+)$", fm, re.MULTILINE)
    assert name_match is not None, "Missing name field in frontmatter"
    assert name_match.group(1).strip().strip('"').strip("'") == "depot-contribute"

    desc_match = re.search(r"^description\s*:\s*(.+)$", fm, re.MULTILINE)
    assert desc_match is not None, "Missing description field in frontmatter"
    desc = desc_match.group(1).strip().strip('"').strip("'")
    assert not desc.startswith("Fractalpus"), f"Description must not start with 'Fractalpus': {desc!r}"
    assert desc.endswith("(Fractalpus)"), f"Description must end with '(Fractalpus)': {desc!r}"
    prefix = desc[: -len("(Fractalpus)")].rstrip()
    assert len(prefix) <= 80, f"Description prefix exceeds 80 chars ({len(prefix)}): {desc!r}"

    assert not re.search(r"^disable-slash-command\s*:\s*true", fm, re.MULTILINE | re.IGNORECASE)


def test_depot_contribute_four_stages_and_consent_invariants() -> None:
    _fm, text = _read_skill()

    # 4 required workflow stages
    assert "Create / Recombine" in text
    assert "smartscript.v2.1" in text
    assert "depot://" in text
    assert "Anti-Slop Quality & Bucket-A Scrub Gate" in text
    assert "Full Diff Preview + Verbatim Typed Repo-Name Consent" in text
    assert "Signed Local PR Package Prep" in text

    # Exact verbatim consent phrase
    assert "I CONSENT TO SHARE SMARTSCRIPTS FROM <source_repo_name> TO <target_repo>" in text

    # Zero-bypass rule & no auto-push / auto-merge guarantee
    assert "--yes" in text
    assert "--force" in text
    lower = text.lower()
    assert "zero bypasses" in lower or "no `--yes`" in lower
    assert "never auto-push" in lower
    assert "auto-merge" in lower

    # 1-Tap Handoffs section with visible skill links
    assert "## 1-Tap Handoffs" in text
    assert "[guide](slashCommand;guide)" in text
    assert "[feedback](slashCommand;feedback)" in text
    assert "[anti-monkey-paw](slashCommand;anti-monkey-paw)" in text
    assert "[swarm-status](slashCommand;swarm-status)" in text


def test_depot_contribute_has_no_machine_local_paths() -> None:
    _fm, text = _read_skill()
    win_drive = re.compile(r"[A-Za-z]:\\")
    mac_home = "/" + "Users/"
    linux_home = "/" + "home/"
    assert win_drive.search(text) is None, "Found Windows drive path in SKILL.md"
    assert mac_home not in text, "Found macOS home path in SKILL.md"
    assert linux_home not in text, "Found Linux home path in SKILL.md"
