"""Adversarial falsification tests for `hooks/guards/gh_issue_author_guard.py` (#8262)."""

from __future__ import annotations

import time
from pathlib import Path

from hooks.guards import GuardContext, discover_guards, run_phase
from hooks.guards.gh_issue_author_guard import check_gh_issue_author_guard


def _make_ctx(cmd_text: str, *, ws_root: Path | None = None, is_cmd: bool = True) -> GuardContext:
    return GuardContext(
        payload={"tool_name": "run_command", "tool_input": {"CommandLine": cmd_text}},
        ws_root=ws_root,
        topo={},
        tool_name="run_command",
        args={"CommandLine": cmd_text},
        harness="antigravity",
        level="L3",
        velocity_tier="standard",
        forbid_edit_levels=set(),
        law_val="",
        l2_mode="strict",
        sniper_max_files=0,
        is_cmd=is_cmd,
        cmd_text=cmd_text,
    )


def _extract_reason(resp: dict | None) -> str:
    if not isinstance(resp, dict):
        return ""
    return str(resp.get("reason") or resp.get("message") or "")


def test_guard_auto_discovered_without_init_edits() -> None:
    specs = discover_guards()
    names = [spec.name for spec in specs]
    assert any(name.startswith("gh_issue_author_guard:") for name in names), (
        f"gh_issue_author_guard not auto-discovered in {names}"
    )


def test_intercepts_raw_hollow_gh_issue_create() -> None:
    ctx = _make_ctx('gh issue create -R josh-p-dev/Fractalpus --title "foo" --body "bar"')
    resp = run_phase("PreToolUse", ctx)
    assert resp is not None
    assert resp.get("decision") == "deny"
    reason = _extract_reason(resp)
    assert "fractalpus board create" in reason
    assert "--auto-enrich" in reason


def test_allows_board_create_and_readonly_gh_commands() -> None:
    commands = [
        'fractalpus board create -R josh-p-dev/Fractalpus --title "Rich" --auto-enrich',
        "gh issue list -R josh-p-dev/Fractalpus --limit 10",
        "gh issue view 123 -R josh-p-dev/Fractalpus",
    ]
    for cmd in commands:
        ctx = _make_ctx(cmd)
        t0 = time.perf_counter()
        resp = check_gh_issue_author_guard(ctx)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert resp is None, f"Unexpectedly blocked: {cmd} -> {resp}"
        assert elapsed_ms < 2.0, f"Fast path too slow for {cmd}: {elapsed_ms:.3f}ms"


def test_allows_hotfix_and_rich_body_file(tmp_path: Path) -> None:
    hotfix_ctx = _make_ctx('gh issue create --title "urgent" --body "fix" --hotfix')
    assert check_gh_issue_author_guard(hotfix_ctx) is None

    rich_body = tmp_path / "issue_body.md"
    rich_body.write_text(
        "## Objective\n"
        "- Implement the self-registering guard cell for Living Spec hygiene.\n"
        "- Keep the fast path under 2ms with zero subprocesses.\n\n"
        "## Verification\n"
        "- Run pytest and ruff on the new guard and tests.\n",
        encoding="utf-8",
    )
    body_ctx = _make_ctx(f'gh issue create --title "Rich spec" --body-file "{rich_body}"')
    assert check_gh_issue_author_guard(body_ctx) is None


def test_blocks_hollow_or_secret_body_file(tmp_path: Path) -> None:
    hollow = tmp_path / "hollow.md"
    hollow.write_text("short body", encoding="utf-8")
    resp_hollow = check_gh_issue_author_guard(
        _make_ctx(f'gh issue create --title "x" --body-file "{hollow}"')
    )
    assert resp_hollow is not None and resp_hollow.get("decision") == "deny"

    fake_token = "ghp_" + ("A" * 24)
    secret_body = tmp_path / "secret.md"
    secret_body.write_text(
        "## Objective\n"
        "- This body accidentally includes a secret token that must be blocked.\n"
        f"- Token: {fake_token}\n",
        encoding="utf-8",
    )
    resp_secret = check_gh_issue_author_guard(
        _make_ctx(f'gh issue create --title "x" --body-file "{secret_body}"')
    )
    assert resp_secret is not None and resp_secret.get("decision") == "deny"
