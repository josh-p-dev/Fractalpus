"""Verify ONB-TRUTH-1 / EMERG-4: README copy-paste fence and onboarding CLI truth."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
README_PATH = REPO_ROOT / "README.md"
GUIDE_PATH = REPO_ROOT / "docs" / "guide" / "EMERGENT-ONBOARDING.md"
AGENT_SETUP_PATH = REPO_ROOT / "docs" / "AGENT-SETUP.md"
LLMS_PATH = REPO_ROOT / "llms.txt"

README_INTRO = (
    "Paste this into any coding agent chat inside your workspace. "
    "It stays read-only and asks before installing or changing anything."
)

EXPECTED_PROMPT = (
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


def _extract_first_text_fence(markdown: str) -> tuple[str, str]:
    """Return (text_before_fence, content_inside_first_text_fence)."""
    match = re.search(r"```text\r?\n(.*?)\r?\n```", markdown, flags=re.DOTALL)
    assert match is not None, "Expected a ```text fenced code block in README.md"
    return markdown[: match.start()], match.group(1)


def test_readme_preserves_clean_intro_above_copy_paste_fence() -> None:
    readme = README_PATH.read_text(encoding="utf-8")
    before_fence, fence_body = _extract_first_text_fence(readme)

    assert README_INTRO in before_fence, (
        "Clean minimal onboarding intro must stay above the text code fence."
    )
    assert README_INTRO not in fence_body, (
        "Intro meta-prose must be outside the copy-paste code fence."
    )

    stripped = fence_body.strip()
    assert stripped == EXPECTED_PROMPT, (
        "README onboarding prompt fence must match the exact adaptive prompt block."
    )
    assert not stripped.startswith(('"', "'", "\u201c", "\u201d")), (
        "Copy-paste onboarding prompt must not start with a stray quote wrapper."
    )
    assert not stripped.endswith(('"', "'", "\u201c", "\u201d")), (
        "Copy-paste onboarding prompt must not end with a stray quote wrapper."
    )


def test_onboarding_docs_have_no_broken_cli_gear_or_mcp_snippets() -> None:
    for doc_path in (GUIDE_PATH, AGENT_SETUP_PATH, LLMS_PATH):
        text = doc_path.read_text(encoding="utf-8")
        assert "config gear cruise" not in text, f"Broken gear snippet in {doc_path.name}"
        assert not re.search(r"config gear <eco\\?\|cruise", text), (
            f"Broken gear syntax in {doc_path.name}"
        )
        assert 'args: `["mcp"]`' not in text, f"Broken mcp args snippet in {doc_path.name}"
        assert "args: [mcp]" not in text, f"Broken mcp args snippet in {doc_path.name}"


def test_agent_setup_and_llms_document_gear_mcp_and_connect_commands() -> None:
    for doc_path in (AGENT_SETUP_PATH, LLMS_PATH):
        text = doc_path.read_text(encoding="utf-8")
        assert "fractalpus gear" in text, f"Missing 'fractalpus gear' in {doc_path.name}"
        assert "fractalpus mcp" in text, f"Missing 'fractalpus mcp' in {doc_path.name}"
        assert "fractalpus connect" in text, f"Missing 'fractalpus connect' in {doc_path.name}"


def test_emergent_onboarding_install_facts_match_release_wheel_contract() -> None:
    guide = GUIDE_PATH.read_text(encoding="utf-8")

    assert "https://github.com/josh-p-dev/Fractalpus/releases/latest" in guide
    assert "fractalpus install --mode copy" in guide
    assert "fractalpus init" in guide
    assert "fractalpus doctor" in guide
    assert "fractalpus start" in guide
    assert "fractalpus keys set --both --prompt --whitelist-recommended --verify-live" in guide
