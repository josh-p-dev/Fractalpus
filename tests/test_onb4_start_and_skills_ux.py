"""Behavioral tests for ONB-4 (#9846): warm, jargon-free, harness-aware start & onboarding skills."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pytest

from fractalpus.commands.start_cmd import (
    _format_warm_start_output,
    cmd_start,
    register_parser,
)
from fractalpus.onboarding.quickstart_v2 import (
    detect_active_harness,
    format_quickstart_summary,
    run_quickstart,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
ONBOARDING_SKILLS = (
    REPO_ROOT / "skills" / "setup" / "SKILL.md",
    REPO_ROOT / "skills" / "init-org" / "SKILL.md",
    REPO_ROOT / "skills" / "guide" / "SKILL.md",
)
_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)
_HARNESS_ENV_VARS = (
    "ANTIGRAVITY_PROJECT_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_SESSION_ID",
    "CLAUDE_CODE",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_HOME",
    "CODEX_SANDBOX",
    "CODEX_THREAD_ID",
    "CODEX_CI",
    "CURSOR_TRACE_ID",
    "CURSOR_SESSION_ID",
    "CURSOR_IDE",
    "WINDSURF_SESSION_ID",
    "CODEIUM_APP_DATA",
    "WINDSURF_API_KEY",
    "GEMINI_CLI",
    "GEMINI_CLI_SESSION",
)


def _clear_harness_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _HARNESS_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def _parse_frontmatter(text: str) -> dict[str, str]:
    match = _FRONTMATTER_RE.match(text)
    assert match is not None, "Missing YAML frontmatter"
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" in line:
            key, _, val = line.partition(":")
            fields[key.strip()] = val.strip()
    return fields


def test_start_dry_run_json_preserves_required_keys(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_parser(subparsers)
    args = parser.parse_args(
        ["start", "--dry-run", "--non-interactive", "--skip-demo", "--json", "--repo-root", str(tmp_path)]
    )
    rc = cmd_start(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    required_keys = {
        "schema_version",
        "ok",
        "dry_run",
        "offline",
        "cost_usd",
        "network_calls",
        "mode",
        "repo_root",
        "environment",
        "capability_cards",
        "config",
        "hooks",
        "health",
        "demo",
        "next_command",
        "cli_pointers",
        "elapsed_ms",
        "warnings",
        "dry_run_preview",
        "next_steps",
    }
    assert required_keys.issubset(payload.keys())
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["offline"] is True
    assert payload["cost_usd"] == 0
    assert payload["network_calls"] == 0
    assert not (tmp_path / ".ops" / "fractalpus.json").exists()


@pytest.mark.parametrize(
    ("env_var", "expected_id", "expected_label"),
    [
        ("ANTIGRAVITY_PROJECT_ID", "antigravity", "Antigravity"),
        ("CLAUDE_CODE", "claude_code", "Claude Code"),
        ("CODEX_HOME", "codex", "Codex"),
        ("CURSOR_TRACE_ID", "cursor", "Cursor"),
        ("WINDSURF_SESSION_ID", "windsurf", "Windsurf"),
        ("GEMINI_CLI", "gemini_cli", "Gemini CLI"),
    ],
)
def test_detect_active_harness_variants(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    expected_id: str,
    expected_label: str,
) -> None:
    _clear_harness_env(monkeypatch)
    monkeypatch.setenv(env_var, "1")
    detected = detect_active_harness()
    assert detected["id"] == expected_id
    assert detected["label"] == expected_label
    assert detected["tip"]


def test_detect_active_harness_terminal_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_harness_env(monkeypatch)
    detected = detect_active_harness()
    assert detected["id"] == "terminal"
    assert detected["label"] == "Standalone terminal"


def test_start_human_output_warm_harness_aware_and_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_harness_env(monkeypatch)
    monkeypatch.setenv("CURSOR_TRACE_ID", "cursor-test")

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_parser(subparsers)
    args = parser.parse_args(
        ["start", "--dry-run", "--non-interactive", "--skip-demo", "--repo-root", str(tmp_path)]
    )
    rc = cmd_start(args)
    assert rc == 0

    output = capsys.readouterr().out
    assert "Cursor" in output
    assert "Post-Install Quickstart" in output
    assert "builds itself continuously" in output
    assert "any project you point it at" in output
    assert "slashCommand;" not in output
    assert "pip install fractalpus" not in output.lower()
    assert "cid=" not in output.lower()
    assert "slot=" not in output.lower()
    assert "conflict-cone" not in output.lower()


def test_quickstart_summary_warm_and_harness_aware(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_harness_env(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE", "1")
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'sample'\n", encoding="utf-8")

    result = run_quickstart(tmp_path, non_interactive=True, dry_run=True)
    summary = format_quickstart_summary(result)
    assert "Claude Code" in summary
    assert "no files changed" in summary.lower()
    assert "slashCommand;" not in summary
    assert "pip install fractalpus" not in summary.lower()


def test_warm_start_formatter_handles_optional_tools_without_jargon() -> None:
    text = _format_warm_start_output(
        receipt={
            "dry_run": False,
            "repo_root": ".",
            "environment": {
                "os": "Linux",
                "python_version": "3.12",
                "git": {"is_git_repo": True, "branch": "main"},
                "languages": ["Python"],
                "test_runners": ["pytest"],
            },
            "config": {"status": "created", "path": ".ops/fractalpus.json"},
            "health": {"status": "ok"},
            "demo": {"skipped": True},
            "capability_cards": [
                {"id": "gh", "name": "GitHub CLI (gh)", "detected": True},
                {"id": "blood", "name": "Blood Runtime", "detected": False},
            ],
            "warnings": [],
        },
        dry_run_preview={"ready_tools": ["gh"], "planned_actions": ["Check local setup"]},
        next_steps=[{"command": "fractalpus status", "why": "Check workspace health."}],
        harness={"id": "codex", "label": "Codex", "tip": "Ask Codex to get started."},
    )
    assert "Fractalpus — Post-Install Quickstart & Readiness Check" in text
    assert "Codex" in text
    assert "Ready now: GitHub CLI (gh)" in text
    assert "Not installed (optional): Blood Runtime" in text
    assert "slashCommand;" not in text
    assert "pip install fractalpus" not in text.lower()


@pytest.mark.parametrize("skill_path", ONBOARDING_SKILLS)
def test_onboarding_skills_frontmatter_harness_guidance_and_hygiene(skill_path: Path) -> None:
    raw = skill_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{skill_path} must be BOM-less UTF-8"
    assert b"\r\n" not in raw and b"\r" not in raw, f"{skill_path} must use LF-only line endings"

    text = raw.decode("utf-8")
    fm = _parse_frontmatter(text)
    assert fm.get("name") == skill_path.parent.name
    assert fm.get("description", "").endswith("(Fractalpus)")
    assert "## Delegate-By-Level" in text
    assert "GitHub Releases" in text
    assert "builds itself continuously" in text
    for harness_name in ("Antigravity", "Claude Code", "Codex", "Cursor", "Windsurf", "Gemini CLI"):
        assert harness_name in text, f"{skill_path} missing harness guidance for {harness_name}"
    assert "pip install fractalpus" not in text.lower()
    assert "`slashCommand;" not in text
    assert "fractalpus init --interactive" not in text
    assert not re.search(r"^#\s+\[[^\]]+\]\(slashCommand;", text, re.MULTILINE)
