"""Behavioral tests for GitHub mention-hygiene guard and release notes sanitizer."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_GUARD_PATH = _REPO_ROOT / "hooks" / "guards" / "github_mention_guard.py"
_DISPATCHER_PATH = _REPO_ROOT / "hooks" / "pre_tool_use_dispatcher.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def guard():
    return _load_module("test_github_mention_guard", _GUARD_PATH)


@pytest.fixture(scope="module")
def dispatcher():
    return _load_module("test_pre_tool_use_dispatcher_gh_mention", _DISPATCHER_PATH)


def _cmd_payload(command: str, tool_name: str = "run_command") -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": {"CommandLine": command},
        "cwd": str(_REPO_ROOT),
    }


@pytest.mark.parametrize(
    "command,expected_replacement",
    [
        ('gh pr create --title "fix(autopilot): <50ms @cos yield fast-path" --body "ok"', "chief-of-staff"),
        ('gh pr create --title "feat: wire @l0 dispatch" --body "ok"', "L0"),
        ('gh pr edit 42 --title "chore: @skeptic review"', "skeptic"),
        ('gh issue create --title "bug: @cos-1 stall" --body "details"', "chief-of-staff"),
        ('gh release create v5.9.5 --notes "Fixed @cos yield path"', "chief-of-staff"),
        ('gh pr comment 12 --body "pinging @builder for follow-up"', "builder"),
        ('git commit -m "fix(autopilot): <50ms @cos yield fast-path"', "chief-of-staff"),
        ('git commit -am "feat: @L2 coordinator update"', "L2"),
        ('git commit --message="chore: @chief_of_staff cleanup"', "chief-of-staff"),
    ],
)
def test_blocks_bare_internal_handles(guard, command: str, expected_replacement: str) -> None:
    resp = guard.evaluate_pre_tool_use(_cmd_payload(command))
    assert resp.get("decision") == "deny"
    reason = str(resp.get("reason") or "")
    assert "GITHUB-MENTION-HYGIENE" in reason
    assert expected_replacement in reason


@pytest.mark.parametrize(
    "command",
    [
        'gh pr create --title "fix: mention @josh-p-dev" --body "cc @josh-p-dev"',
        'gh pr create --title "docs: contact user@cos.com" --body "email user@cos.com"',
        'gh pr create --title "deps: bump @cloudflare/workers and @google/genai" --body "ok"',
        'gh pr create --title "docs: mention hygiene" --body "Escaped `@cos` and `@l0` in markdown"',
        'gh issue comment 99 --body "```\\n@cos @skeptic\\n```"',
        'git commit -m "fix(autopilot): chief-of-staff yield fast-path"',
        'pytest tests/test_github_mention_hygiene_guard.py',
        'echo "@cos @l0 @skeptic"',
    ],
)
def test_allows_safe_mentions_and_non_github_commands(guard, command: str) -> None:
    resp = guard.evaluate_pre_tool_use(_cmd_payload(command))
    assert resp == {} or resp.get("decision") != "deny"


@pytest.mark.parametrize(
    "command",
    [
        'gh pr create --title "fix(autopilot): `<50ms` `@cos` yield fast-path" --body "ok"',
        'git commit -m "fix(autopilot): `@cos` yield fast-path"',
        'gh issue create --title "bug: `@l0` routing" --body "ok"',
    ],
)
def test_titles_and_commit_subjects_block_even_backticked_internal_handles(guard, command: str) -> None:
    resp = guard.evaluate_pre_tool_use(_cmd_payload(command))
    assert resp.get("decision") == "deny"
    assert "GITHUB-MENTION-HYGIENE" in str(resp.get("reason") or "")


def test_release_notes_sanitizer_fixes_v594_incident_and_preserves_real_users(guard) -> None:
    raw_notes = (
        "## What's Changed\n"
        "* fix(autopilot): <50ms @cos yield fast-path by @josh-p-dev in https://github.com/josh-p-dev/Fractalpus/pull/4670\n"
        "* feat(bus): @l0 -> @l1 -> @cos-2 handoff with @skeptic gate by @josh-p-dev in #4671\n"
        "* deps: bump @google/genai and @cloudflare/sandbox (contact user@cos.com)\n"
        "* docs: keep inline `@cos` code span intact\n"
    )
    sanitized = guard.sanitize_release_notes(raw_notes)
    assert "fix(autopilot): <50ms chief-of-staff yield fast-path by @josh-p-dev" in sanitized
    assert "L0 -> L1 -> chief-of-staff handoff with skeptic gate by @josh-p-dev" in sanitized
    assert "@google/genai" in sanitized
    assert "@cloudflare/sandbox" in sanitized
    assert "user@cos.com" in sanitized
    assert "`@cos`" in sanitized
    assert "@josh-p-dev" in sanitized


def test_dispatcher_wires_github_mention_guard(dispatcher, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(dispatcher, "_run_shift_staleness_pre_tool_use", lambda _p: None)
    monkeypatch.setattr(dispatcher, "_run_plan_contract_gate", lambda _p, _e: None)
    payload = _cmd_payload('gh issue create --title "fix: @cos ping" --body "test"')
    payload["cwd"] = str(tmp_path)
    resp = dispatcher.dispatch_pre_tool_use(payload, allow_native=False)
    assert resp.get("decision") == "deny"
    assert "GITHUB-MENTION-HYGIENE" in str(resp.get("reason") or "")


def test_isolated_stdlib_import_canary() -> None:
    """Guard must import cleanly under `python -I -S -B` with zero fractalpus.* imports."""
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            (
                "import importlib.util; "
                f"spec = importlib.util.spec_from_file_location('g', {str(_GUARD_PATH)!r}); "
                "mod = importlib.util.module_from_spec(spec); "
                "spec.loader.exec_module(mod); "
                "assert mod.sanitize_release_notes('fix @cos by @josh-p-dev') == 'fix chief-of-staff by @josh-p-dev'"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Isolated import failed: stdout={proc.stdout!r}, stderr={proc.stderr!r}"
