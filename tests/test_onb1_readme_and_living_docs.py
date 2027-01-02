"""Behavioral verification for ONB-1 (#9840): README.md onboarding overhaul & living docs."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parents[1]
README_PATH = REPO_ROOT / "README.md"
SYNC_SCRIPT_PATH = REPO_ROOT / "scripts" / "sync_living_docs.py"

REQUIRED_HARNESSES = (
    "Antigravity",
    "Claude Code",
    "Codex",
    "Cursor",
    "Windsurf",
    "Gemini CLI",
)


def _read_readme() -> str:
    return README_PATH.read_text(encoding="utf-8")


def _load_sync_module() -> ModuleType:
    key = "_test_onb1_sync_living_docs"
    existing = sys.modules.get(key)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(key, str(SYNC_SCRIPT_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(key, None)
        raise
    return mod


def _first_prompt_block(markdown: str) -> tuple[int, str]:
    match = re.search(r"```text\r?\n(.*?)\r?\n```", markdown, flags=re.DOTALL)
    assert match is not None, "README.md must include a fenced ```text 1-click copy prompt"
    return match.start(), match.group(1)


def test_one_click_agent_prompt_appears_before_fractalpus_start() -> None:
    content = _read_readme()
    prompt_pos, prompt_text = _first_prompt_block(content)

    # Prompt sits near the very top (above hero body / manual install).
    assert prompt_pos < 2000, f"Onboarding prompt is too far down README.md (offset={prompt_pos})"

    # Strictly before any fenced shell/bash `fractalpus start` CLI call.
    cli_start_match = re.search(
        r"```(?:bash|sh|shell|powershell|ps1|console)\r?\n[^`]*\bfractalpus\s+start\b",
        content,
        flags=re.DOTALL,
    )
    assert cli_start_match is not None, "Expected manual/quickstart `fractalpus start` block below prompt"
    assert prompt_pos < cli_start_match.start(), (
        "Onboarding prompt must appear strictly before `fractalpus start` CLI calls"
    )

    # Every non-URL line must wrap cleanly <= 78 chars (no horizontal scrollbar on GitHub).
    long_lines = [
        (i, len(line), line)
        for i, line in enumerate(prompt_text.splitlines(), start=1)
        if "http://" not in line and "https://" not in line and len(line) > 78
    ]
    assert long_lines == [], f"README.md prompt has unwrapped lines > 78 chars: {long_lines}"

    # Read-only first -> explain & interview -> explicit consent BEFORE install.
    lower_prompt = prompt_text.lower()
    assert "do not install anything or modify any files" in lower_prompt
    assert "first (read-only):" in lower_prompt
    assert "llms.txt" in lower_prompt
    assert "docs/guide/agent-onboarding-interview.md" in lower_prompt
    assert "antigravity" in lower_prompt
    assert "codex" in lower_prompt
    assert "claude code" in lower_prompt
    assert "never git cloning" in lower_prompt
    assert "explicit consent" in lower_prompt

    readonly_pos = lower_prompt.find("first (read-only):")
    explain_pos = lower_prompt.find("explain in plain english")
    interview_pos = lower_prompt.find("interactive interview")
    consent_pos = lower_prompt.find("wait for my explicit consent")
    setup_pos = lower_prompt.find("handle setup with me")
    assert -1 not in (readonly_pos, explain_pos, interview_pos, consent_pos, setup_pos)
    assert readonly_pos < explain_pos < interview_pos < consent_pos < setup_pos


def test_readme_has_zero_slash_command_leaks_and_zero_pip_install_fractalpus() -> None:
    content = _read_readme()
    assert "slashCommand;" not in content, "README.md must not contain raw `slashCommand;` syntax"
    assert not re.search(r"(?i)\bpip\s+install\s+fractalpus\b", content), (
        "README.md must not contain broken `pip install fractalpus` commands"
    )


def test_readme_explicitly_supports_all_six_harnesses() -> None:
    content = _read_readme()
    _, prompt_text = _first_prompt_block(content)

    for harness in REQUIRED_HARNESSES:
        assert harness in content, f"README.md must explicitly mention {harness!r}"

    for core in ("Antigravity", "Codex", "Claude Code"):
        assert core in prompt_text, (
            f"Onboarding prompt must explicitly name {core!r}"
        )


def test_readme_uses_github_release_install_and_bold_value_proposition() -> None:
    content = _read_readme()
    lower = content.lower()

    assert "https://github.com/josh-p-dev/fractalpus/releases/latest" in lower
    assert re.search(
        r"https://github\.com/josh-p-dev/Fractalpus/releases/download/v\d+\.\d+\.\d+/"
        r"fractalpus-\d+\.\d+\.\d+-py3-none-any\.whl",
        content,
    ), "README.md must include an exact GitHub Release wheel URL"

    # Must warn against git clone for user installs.
    assert "git clone" in lower and ("never" in lower or "do not" in lower)

    # Bold value prop: builds itself continuously AND builds any project you point it at.
    assert "builds itself continuously" in lower
    assert "builds any project you point it at" in lower or "build any project you point it at" in lower

    # Power-user depth and live-metrics markers preserved.
    assert "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->" in content
    assert "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->" in content


def test_sync_living_docs_surface_renderer_keeps_github_docs_clean() -> None:
    mod = _load_sync_module()
    facts = {"user_invocable_skills": ["fractalpus", "plan", "megaswarm"]}

    github_rendered = mod.render_slash_commands_for_surface(facts, surface="github_doc")
    assert "slashCommand;" not in github_rendered
    assert "/fractalpus" in github_rendered
    assert "/plan" in github_rendered
    assert "/megaswarm" in github_rendered

    internal_rendered = mod.render_slash_commands_for_surface(
        facts, surface="antigravity_internal"
    )
    assert "[fractalpus](slashCommand;fractalpus)" in internal_rendered


def test_sync_living_docs_check_readme_zero_mismatches() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SYNC_SCRIPT_PATH),
            "--check",
            "--json",
            "--offline",
            "--repo-root",
            str(REPO_ROOT),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.stdout.strip(), (
        f"Expected JSON output from sync_living_docs.py (rc={proc.returncode}, stderr={proc.stderr!r})"
    )
    payload = json.loads(proc.stdout)
    assert "README.md" in payload.get("docs_checked", [])
    readme_mismatches = [
        item for item in payload.get("mismatches", []) if item.get("file") == "README.md"
    ]
    assert readme_mismatches == [], (
        f"README.md has living-docs drift according to sync_living_docs.py: {readme_mismatches}"
    )
