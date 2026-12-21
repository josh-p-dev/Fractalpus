from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hooks import fractal_topology_guard as guard  # noqa: E402


def test_is_exempt_readonly_meta_cmd_allows_ps_backtick_continuation_and_local_redirect() -> None:
    cmd = "git `\n  status"
    assert guard._is_exempt_readonly_meta_cmd(cmd) is True

    cmd_redir = "git status > .local/status.txt"
    assert guard._is_exempt_readonly_meta_cmd(cmd_redir) is True

    cmd_redir_dot = "git log -n 5 >> ./.local/logs/git.log"
    assert guard._is_exempt_readonly_meta_cmd(cmd_redir_dot) is True


def test_is_exempt_readonly_meta_cmd_blocks_injection_and_unsafe_redirects() -> None:
    assert guard._is_exempt_readonly_meta_cmd("git status $(whoami)") is False
    assert guard._is_exempt_readonly_meta_cmd("git status `whoami`") is False
    assert guard._is_exempt_readonly_meta_cmd("git status > /tmp/out.txt") is False
    assert guard._is_exempt_readonly_meta_cmd("git status > .local/../escape.txt") is False
    assert guard._is_exempt_readonly_meta_cmd("git status > out.txt") is False


def test_l0_ops_guard_exempts_bus_retire_archive_and_keys_per_pattern(tmp_path: Path) -> None:
    state_path = tmp_path / "l0_ops.json"
    guard.reset_l0_ops_guard_state("sess-1299")

    # bus retire --archive must be allowed per rules/AGENTS.md
    dec_arch = guard.l0_ops_guard_decision(
        "fractalpus bus retire --id abc123 --archive",
        session_id="sess-1299",
        state_path=state_path,
    )
    assert dec_arch["level"] == "allow"
    assert dec_arch["block"] is False

    # Bare bus retire (without --archive) is still guarded
    dec_bare = guard.l0_ops_guard_decision(
        "fractalpus bus retire --id abc123",
        session_id="sess-1299",
        state_path=state_path,
    )
    assert dec_bare["level"] == "whisper"
    assert dec_bare["count"] == 1

    # Different pattern labels have independent counters per session
    dec_pytest = guard.l0_ops_guard_decision(
        "pytest tests/test_foo.py",
        session_id="sess-1299",
        state_path=state_path,
    )
    assert dec_pytest["level"] == "whisper"
    assert dec_pytest["count"] == 1

    dec_push = guard.l0_ops_guard_decision(
        "git push origin main",
        session_id="sess-1299",
        state_path=state_path,
    )
    assert dec_push["level"] == "whisper"
    assert dec_push["count"] == 1

    data = json.loads(state_path.read_text(encoding="utf-8"))
    assert "sess-1299::bus retire" in data
    assert "sess-1299::pytest" in data
    assert "sess-1299::git push" in data


def test_l2_readonly_does_not_burn_step_cap_and_denial_mentions_launch_one_and_sniper(
    tmp_path: Path,
) -> None:
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)

    # Execute 10 read-only commands at L2 — none should trigger the 8-step hard block
    for _ in range(10):
        payload = {
            "hook_event_name": "PreToolUse",
            "conversationId": "l2-ro-test",
            "artifactDirectoryPath": str(art_dir),
            "workspaceRoots": [str(ROOT)],
            "tool_name": "run_command",
            "tool_input": {"CommandLine": "git status"},
            "role": "builder",
            "level": "L2",
        }
        res = guard.handle_payload(payload)
        assert res.get("decision") != "deny"

    # Now verify 8 non-exempt commands at L2 trigger the updated denial text
    deny_res: dict[str, object] = {}
    for _ in range(8):
        payload = {
            "hook_event_name": "PreToolUse",
            "conversationId": "l2-mut-test",
            "artifactDirectoryPath": str(art_dir),
            "workspaceRoots": [str(ROOT)],
            "tool_name": "run_command",
            "tool_input": {"CommandLine": "python scripts/do_work.py"},
            "role": "builder",
            "level": "L2",
        }
        deny_res = guard.handle_payload(payload)
    hso = deny_res.get("hookSpecificOutput") if isinstance(deny_res, dict) else None
    if isinstance(hso, dict):
        assert hso.get("permissionDecision") == "deny"
        reason = str(hso.get("permissionDecisionReason") or "")
    else:
        assert deny_res.get("decision") == "deny"
        reason = str(deny_res.get("reason") or "")
    assert "launch-one --level L3" in reason
    assert "sniper mode" in reason
