"""Verify ONB-TRUTH-1 (#9947): README copy-paste fence and onboarding CLI truth."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
README_PATH = REPO_ROOT / "README.md"
GUIDE_PATH = REPO_ROOT / "docs" / "guide" / "AGENT-ONBOARDING-INTERVIEW.md"

FOUNDER_INTRO = (
    "Fractalpus's official install process is to give this prompt to whatever AI "
    "you already use. Your AI will go step by step explaining how the custom swarm "
    "plugin could help with your specific projects. It can automate the whole "
    "install and user preference setup flow right from the same chat. It won't "
    "install anything until you give explicit consent. it's just that easy \u2728"
)


def _extract_first_text_fence(markdown: str) -> tuple[str, str]:
    """Return (text_before_fence, content_inside_first_text_fence)."""
    match = re.search(r"```text\r?\n(.*?)\r?\n```", markdown, flags=re.DOTALL)
    assert match is not None, "Expected a ```text fenced code block in README.md"
    return markdown[: match.start()], match.group(1)


def test_readme_preserves_founder_intro_above_clean_copy_paste_fence() -> None:
    readme = README_PATH.read_text(encoding="utf-8")
    before_fence, fence_body = _extract_first_text_fence(readme)

    assert FOUNDER_INTRO in before_fence, (
        "Founder's exact #9918 intro sentence with sparkles must stay above the text code fence."
    )
    assert FOUNDER_INTRO not in fence_body, (
        "Intro meta-prose must be outside the copy-paste code fence."
    )

    stripped = fence_body.strip()
    assert stripped, "Onboarding prompt code fence must not be empty."
    assert not stripped.startswith(('"', "'", "\u201c", "\u201d")), (
        "Copy-paste onboarding prompt must not start with a stray quote wrapper."
    )
    assert not stripped.endswith(('"', "'", "\u201c", "\u201d")), (
        "Copy-paste onboarding prompt must not end with a stray quote wrapper."
    )


def test_onboarding_guide_fixes_cli_gear_and_mcp_serve_syntax() -> None:
    guide = GUIDE_PATH.read_text(encoding="utf-8")

    # Old broken snippets must be gone.
    assert "config gear cruise" not in guide
    assert not re.search(r"config gear <eco\\?\|cruise", guide)
    assert 'args: `["mcp"]`' not in guide
    assert "args: [mcp]" not in guide

    # Correct CLI syntax must be present.
    assert "fractalpus config gear set cruise" in guide
    assert "fractalpus config gear set <eco\\|cruise\\|high\\|overdrive>" in guide
    assert 'args: `["mcp", "serve"]`' in guide


def test_onboarding_guide_documents_mcp_install_and_six_harness_wiring() -> None:
    guide = GUIDE_PATH.read_text(encoding="utf-8")

    assert "fractalpus mcp install" in guide
    assert "fractalpus harness sync --all" in guide
    assert "fractalpus connect" in guide


def test_onboarding_guide_includes_pep668_and_windows_py_fallbacks() -> None:
    guide = GUIDE_PATH.read_text(encoding="utf-8")

    assert "externally-managed-environment" in guide
    assert "uv tool install" in guide
    assert "pipx install" in guide
    assert "venv" in guide
    assert "py -m pip" in guide
