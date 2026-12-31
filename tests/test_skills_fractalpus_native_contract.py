"""Contract tests for Fractalpus-native SKILL.md files (UA-2 #6736)."""

from __future__ import annotations

import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"

_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)
_JSON_PATCH_QUOTED_RE = re.compile(r"""--json-patch\s+['"]""")
_BUCKET_A_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\|/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/)"
)


def _discover_skill_files() -> list[pathlib.Path]:
    return sorted(SKILLS_DIR.glob("*/SKILL.md"))


def _parse_frontmatter(text: str) -> dict[str, str] | None:
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        return None
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" in line:
            key, _, val = line.partition(":")
            fields[key.strip()] = val.strip()
    return fields


def test_skills_exist_dynamically() -> None:
    skill_files = _discover_skill_files()
    assert skill_files, "Expected at least one skills/*/SKILL.md file"


def test_all_skills_have_valid_frontmatter() -> None:
    missing: list[str] = []
    for path in _discover_skill_files():
        fm = _parse_frontmatter(path.read_text(encoding="utf-8"))
        if fm is None or not fm.get("name") or not fm.get("description"):
            missing.append(str(path.relative_to(REPO_ROOT)))
    assert not missing, f"SKILL.md files missing valid name/description frontmatter: {missing}"


def test_all_skills_have_delegate_by_level_contract() -> None:
    failures: list[str] = []
    for path in _discover_skill_files():
        text = path.read_text(encoding="utf-8")
        if "## Delegate-By-Level" not in text:
            failures.append(f"{path.relative_to(REPO_ROOT)}: missing '## Delegate-By-Level'")
            continue
        section_idx = text.index("## Delegate-By-Level")
        section_slice = text[section_idx : section_idx + 800]
        has_delegation = any(
            token in section_slice for token in ("@cos-", "`L1`", "SmartScript")
        )
        if not has_delegation:
            failures.append(
                f"{path.relative_to(REPO_ROOT)}: Delegate-By-Level missing L0 delegation target"
            )
    assert not failures, "\n".join(failures)


def test_all_skills_use_quote_proof_cli_flags() -> None:
    hits: list[str] = []
    for path in _discover_skill_files():
        text = path.read_text(encoding="utf-8")
        for line_no, line in enumerate(text.splitlines(), start=1):
            if _JSON_PATCH_QUOTED_RE.search(line):
                hits.append(f"{path.relative_to(REPO_ROOT)}:{line_no}: {line.strip()}")
    assert not hits, "Found quoted --json-patch examples (use --set key=value):\n" + "\n".join(hits)


def test_all_skills_pass_bucket_a_hygiene() -> None:
    hits: list[str] = []
    for path in _discover_skill_files():
        text = path.read_text(encoding="utf-8")
        for line_no, line in enumerate(text.splitlines(), start=1):
            if _BUCKET_A_PATH_RE.search(line):
                hits.append(f"{path.relative_to(REPO_ROOT)}:{line_no}: {line.strip()}")
    assert not hits, "Found hardcoded host paths in SKILL.md:\n" + "\n".join(hits)
