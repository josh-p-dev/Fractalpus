"""Deterministic guard suite for emergent onboarding (EMERG-4, #10012).

Verifies five real invariants with zero mocks or tautologies:
1. Exact byte-for-byte README.md universal octopus prompt (and FIRST-5-MINUTES.md match).
2. Read-only informed-consent wall and GitHub-Release-wheel-only install safety.
3. Every raw GitHub URL in llms.txt and EMERGENT-ONBOARDING.md resolves in git ls-files.
4. Anti-script / anti-example-leakage guard across all production onboarding surfaces.
5. Built wheel packages docs/guide/EMERGENT-ONBOARDING.md and omits the retired doc.
"""

from __future__ import annotations

import re
import subprocess
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

EXACT_UNIVERSAL_PROMPT = (
    "\U0001f419 Help me get started with Fractalpus.\n"
    "\n"
    "Read https://raw.githubusercontent.com/josh-p-dev/Fractalpus/main/llms.txt\n"
    "and follow its adaptive onboarding instructions.\n"
    "\n"
    "Get to know me and my workspace. Show me what's possible.\n"
    "Keep it short, conversational, and relevant to me.\n"
    "\n"
    "Don't install or change anything without my explicit approval."
)

RELEASES_LATEST_URL = "https://github.com/josh-p-dev/Fractalpus/releases/latest"
RAW_URL_PREFIX = "https://raw.githubusercontent.com/josh-p-dev/Fractalpus/main/"
RAW_URL_RE = re.compile(
    r"https://raw\.githubusercontent\.com/josh-p-dev/Fractalpus/main/([^\s)\]`>\"',]+)"
)
FENCED_BLOCK_RE = re.compile(r"```([^\n]*)\n(.*?)```", re.DOTALL)
SHELL_LANGS = frozenset({"", "sh", "bash", "shell", "zsh", "powershell", "ps1", "console"})
GIT_CLONE_RE = re.compile(r"(?im)\bgit\s+clone\b")
BARE_PIP_INSTALL_RE = re.compile(r"(?im)\bpip3?\s+install\s+fractalpus\b(?!\s*@)")

def _onboarding_surfaces() -> tuple[str, ...]:
    """Derive all guide and skill surfaces dynamically without hardcoded inventory tuples."""
    surfaces = ["README.md", "llms.txt"]
    for pattern in ("docs/guide/*.md", "skills/*/SKILL.md"):
        surfaces.extend(
            sorted(
                p.relative_to(REPO_ROOT).as_posix()
                for p in REPO_ROOT.glob(pattern)
                if p.is_file()
            )
        )
    return tuple(surfaces)


def _strict_onboarding_entry_surfaces() -> tuple[str, ...]:
    """Derive onboarding-specific surfaces dynamically via their EMERGENT-ONBOARDING / adaptive link."""
    selected: list[str] = ["llms.txt"]
    for rel_path in _onboarding_surfaces():
        if rel_path in ("README.md", "llms.txt"):
            continue
        if rel_path.endswith(("EMERGENT-ONBOARDING.md", "FIRST-5-MINUTES.md")):
            selected.append(rel_path)
            continue
        text = _read_utf8(rel_path)
        if "EMERGENT-ONBOARDING.md" in text or "adaptive onboarding instructions" in text.lower():
            selected.append(rel_path)
    return tuple(dict.fromkeys(selected))

RETIRED_DOC_TOKEN = "AGENT-ONBOARDING-" + "INTERVIEW"

# Forbidden scripted onboarding patterns across all production onboarding surfaces.
ANTI_SCRIPT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("canned_dialogue", re.compile(r"^\s*(?:User|Assistant)\s*:", re.MULTILINE)),
    ("retired_doc_name", re.compile(RETIRED_DOC_TOKEN, re.IGNORECASE)),
    ("three_question_interview", re.compile(r"3-question\s+interview", re.IGNORECASE)),
    (
        "scripted_onboarding_phase",
        re.compile(
            r"(?:\bPhase\s+0\b|##\s*Phase\s+[012]\b|\*\*Phase\s+[012]\b|"
            r"\bPhase\s+[12]\s*\((?:Explain|Interview|Consent|Install))",
            re.IGNORECASE,
        ),
    ),
    (
        "archetype_or_bucket_template",
        re.compile(r"\b(?:user\s+archetype|personality\s+bucket)s?\b", re.IGNORECASE),
    ),
    (
        "eval_scenario_leakage",
        re.compile(r"\b(?:counterfactual\s+pair|transplant\s+test|eval\s+scenario)\b", re.IGNORECASE),
    ),
)


def _first_text_fence(markdown: str) -> str:
    match = re.search(r"```text\r?\n(.*?)\r?\n```", markdown, flags=re.DOTALL)
    assert match is not None, "Expected a fenced ```text prompt block"
    return match.group(1)


def _read_utf8(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


def _tracked_files() -> set[str]:
    out = subprocess.check_output(
        ["git", "ls-files"],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
    )
    return {line.strip().replace("\\", "/") for line in out.splitlines() if line.strip()}


def test_exact_universal_prompt_in_readme_and_first_five_minutes() -> None:
    readme_prompt = _first_text_fence(_read_utf8("README.md"))
    first5_prompt = _first_text_fence(_read_utf8("docs/guide/FIRST-5-MINUTES.md"))

    assert readme_prompt == EXACT_UNIVERSAL_PROMPT, (
        "README.md onboarding prompt must match the exact universal entry point byte-for-byte."
    )
    assert first5_prompt == EXACT_UNIVERSAL_PROMPT, (
        "docs/guide/FIRST-5-MINUTES.md prompt must match README.md byte-for-byte."
    )


def test_read_only_consent_wall_and_release_wheel_only_install_safety() -> None:
    for rel_path in (
        "README.md",
        "llms.txt",
        "docs/guide/EMERGENT-ONBOARDING.md",
        "docs/guide/FIRST-5-MINUTES.md",
    ):
        text = _read_utf8(rel_path)
        assert RELEASES_LATEST_URL in text, f"{rel_path} must link to {RELEASES_LATEST_URL}"
        assert "read-only" in text.lower(), f"{rel_path} must state read-only discovery boundary"

        for lang, block in FENCED_BLOCK_RE.findall(text):
            if lang.strip().lower() not in SHELL_LANGS:
                continue
            for line in block.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                assert not GIT_CLONE_RE.search(stripped), (
                    f"{rel_path} instructs git clone in shell block: {stripped!r}"
                )
                assert not BARE_PIP_INSTALL_RE.search(stripped), (
                    f"{rel_path} contains bare pip install fractalpus in shell block: {stripped!r}"
                )

    llms_lower = _read_utf8("llms.txt").lower()
    emergent_lower = _read_utf8("docs/guide/EMERGENT-ONBOARDING.md").lower()
    assert "explicit scoped approval" in llms_lower
    assert "explicit scoped approval" in emergent_lower


def test_all_raw_github_urls_resolve_to_tracked_files() -> None:
    tracked = _tracked_files()
    missing: list[str] = []

    for doc in ("llms.txt", "docs/guide/EMERGENT-ONBOARDING.md"):
        text = _read_utf8(doc)
        for rel_target in sorted(set(RAW_URL_RE.findall(text))):
            if rel_target not in tracked:
                missing.append(f"{doc} -> {RAW_URL_PREFIX}{rel_target}")

    assert missing == [], f"Unresolved raw GitHub URLs found: {missing}"


def test_anti_script_and_anti_example_leakage_across_onboarding_surfaces() -> None:
    violations: list[str] = []

    # Non-phase anti-script patterns apply across every guide and skill surface.
    core_rules = tuple(
        item for item in ANTI_SCRIPT_PATTERNS if item[0] != "scripted_onboarding_phase"
    )
    for rel_path in _onboarding_surfaces():
        text = _read_utf8(rel_path)
        for rule_name, pattern in core_rules:
            for match in pattern.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                snippet = text.splitlines()[line_no - 1].strip()
                violations.append(f"{rel_path}:{line_no} [{rule_name}] {snippet}")

    # Phase 0/1/2 scripted-stage checks apply to onboarding entry surfaces (excluding README workflow phases).
    phase_rules = tuple(
        item for item in ANTI_SCRIPT_PATTERNS if item[0] == "scripted_onboarding_phase"
    )
    phase_re = re.compile(r"\bPhase\s+[012]\b")
    for rel_path in _strict_onboarding_entry_surfaces():
        text = _read_utf8(rel_path)
        for rule_name, pattern in phase_rules:
            for match in pattern.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                snippet = text.splitlines()[line_no - 1].strip()
                violations.append(f"{rel_path}:{line_no} [{rule_name}] {snippet}")
        for match in phase_re.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            snippet = text.splitlines()[line_no - 1].strip()
            violations.append(f"{rel_path}:{line_no} [phase_012_in_onboarding] {snippet}")

    assert violations == [], "Anti-script / anti-example guard violations:\n" + "\n".join(violations)


def test_onboarding_surfaces_use_lf_line_endings() -> None:
    bad: list[str] = []
    for rel_path in ("README.md", *_strict_onboarding_entry_surfaces()):
        raw = (REPO_ROOT / rel_path).read_bytes()
        if b"\r" in raw:
            bad.append(rel_path)
    assert bad == [], f"CRLF/CR line endings detected in onboarding surfaces: {bad}"


def test_emergent_onboarding_compactness_light_inspection_and_natural_register() -> None:
    text = _read_utf8("docs/guide/EMERGENT-ONBOARDING.md")
    lines = text.splitlines()
    assert len(lines) <= 60, f"EMERGENT-ONBOARDING.md must stay compact (<= 60 lines), got {len(lines)}"

    lower = text.lower()
    # Light Turn-1 inspection rather than reading every file upfront.
    assert "glance lightly" in lower or "top-level context" in lower
    assert "rather than reading every file" in lower

    # Natural brevity without defensive read-only self-narration.
    assert "defensive self-narration" in lower
    assert "not a disclaimer" in lower

    # Balanced scale framing: solo/small-repo value alongside multi-tier fleets.
    assert "isolated git worktrees" in lower
    assert "pcp compaction recovery" in lower
    assert "careful" in lower and "balanced" in lower


def test_llms_txt_documents_solo_and_small_repo_value_alongside_multi_agent() -> None:
    opening = _read_utf8("llms.txt")[:4500].lower()

    assert "solo and small repos" in opening or "solo/small-repo" in opening
    assert "isolated git worktrees" in opening
    assert "pcp compaction recovery" in opening
    assert "careful" in opening and "balanced" in opening
    assert "multi-tier agent fleets" in opening
    assert "defensive self-narration" in opening


def test_release_wheel_packages_emergent_onboarding_and_excludes_retired_doc(
    tmp_path: Path,
) -> None:
    pytest.importorskip("setuptools")
    from fractalpus import _build_backend

    wheel_name = _build_backend.build_wheel(tmp_path)
    wheel_path = tmp_path / wheel_name
    assert wheel_path.is_file(), f"Expected built wheel at {wheel_path}"

    with zipfile.ZipFile(wheel_path, "r") as zf:
        members = {name.replace("\\", "/") for name in zf.namelist()}

    assert "fractalpus/_plugin_root/docs/guide/EMERGENT-ONBOARDING.md" in members, (
        "Built wheel must bundle docs/guide/EMERGENT-ONBOARDING.md under fractalpus/_plugin_root/"
    )
    retired = [m for m in members if RETIRED_DOC_TOKEN in m]
    assert retired == [], f"Built wheel must not include retired onboarding doc: {retired}"
