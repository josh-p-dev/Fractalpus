"""Tests for hooks/shift_staleness_guard.py and hooks.json wiring."""
from __future__ import annotations

import base64
import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_PATH = REPO_ROOT / "hooks" / "shift_staleness_guard.py"
SAFETY_GUARD_PATH = REPO_ROOT / "hooks" / "guard_universal_safety.py"
HOOKS_JSON_PATH = REPO_ROOT / "hooks.json"


def _load_guard():
    spec = importlib.util.spec_from_file_location("shift_staleness_guard", GUARD_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_guard_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_safety_guard(payload: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(SAFETY_GUARD_PATH)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Safety guard exited {proc.returncode}: stderr={proc.stderr!r}"
    stdout = proc.stdout.strip()
    return json.loads(stdout) if stdout else {}


guard = _load_guard()


def _write_turns(path: Path, count: int, *, start_idx: int = 0) -> None:
    lines = [
        json.dumps(
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": f"resp {i}",
                "input_tokens": 1000 + i,
                "cache_read_tokens": 2000,
                "output_tokens": 100,
            }
        )
        for i in range(start_idx, start_idx + count)
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_incremental_byte_offset_scan_and_state_cache(tmp_path: Path) -> None:
    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    _write_turns(tr, 3)

    # First call via PreInvocation populates scan_meta in .fractalpus_shift_state.json
    res1 = guard.handle_payload(
        {
            "invocationNum": 0,
            "initialNumSteps": 5,
            "conversationId": "inc-1",
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
        }
    )
    assert res1 == {}

    sf = art / "scratch" / ".fractalpus_shift_state.json"
    assert sf.is_file()
    state = json.loads(sf.read_text(encoding="utf-8"))
    scan = state["inc-1"]["scan"]
    assert scan["turns_offset"] == tr.stat().st_size
    assert scan["planner_responses"] == 3
    assert scan["user_inputs"] == 0
    assert scan["latest_token_total"] == 3102.0
    assert scan["total_text_bytes"] == tr.stat().st_size
    assert scan["fingerprint"]

    # Append 2 more turns and invoke via PreToolUse -> should resume from turns_offset
    with tr.open("a", encoding="utf-8") as fh:
        for i in range(3, 5):
            fh.write(
                json.dumps(
                    {
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "content": f"resp {i}",
                        "input_tokens": 5000,
                        "cache_read_tokens": 1000,
                        "output_tokens": 200,
                    }
                )
                + "\n"
            )

    res2 = guard.handle_payload(
        {
            "hook_event_name": "PreToolUse",
            "conversationId": "inc-1",
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
            "toolCall": {"name": "edit_file", "args": {"Path": str(tmp_path / "a.py")}},
        }
    )
    assert res2 == {}

    state2 = json.loads(sf.read_text(encoding="utf-8"))
    scan2 = state2["inc-1"]["scan"]
    assert scan2["turns_offset"] == tr.stat().st_size
    assert scan2["planner_responses"] == 5
    assert scan2["latest_token_total"] == 6200.0
    assert scan2["total_text_bytes"] == tr.stat().st_size


def test_truncation_resets_incremental_scan(tmp_path: Path) -> None:
    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    _write_turns(tr, 10)

    guard.handle_payload(
        {
            "invocationNum": 0,
            "initialNumSteps": 5,
            "conversationId": "trunc-1",
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
        }
    )
    sf = art / "scratch" / ".fractalpus_shift_state.json"
    old_offset = json.loads(sf.read_text(encoding="utf-8"))["trunc-1"]["scan"]["turns_offset"]
    assert old_offset > 0

    # Truncate file to 2 turns (st_size < old_offset)
    _write_turns(tr, 2)
    assert tr.stat().st_size < old_offset

    guard.handle_payload(
        {
            "hook_event_name": "PreToolUse",
            "conversationId": "trunc-1",
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
            "toolCall": {"name": "read_file", "args": {"Path": str(tmp_path / "a.py")}},
        }
    )
    scan_after = json.loads(sf.read_text(encoding="utf-8"))["trunc-1"]["scan"]
    assert scan_after["planner_responses"] == 2
    assert scan_after["turns_offset"] == tr.stat().st_size


def test_turns_vs_steps_not_skipped_when_has_transcript(tmp_path: Path) -> None:
    tr = tmp_path / "transcript.jsonl"
    _write_turns(tr, 2)  # Low turns (2), well below yellow/red turns
    art = tmp_path / "art"

    # High steps (450 >= red_steps=400) MUST trigger RED even though has_transcript=True
    res = guard.handle_payload(
        {
            "invocationNum": 0,
            "initialNumSteps": 450,
            "conversationId": "steps-1",
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
        }
    )
    msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "RED" in msg
    assert "steps=450" in msg


def test_pre_tool_use_red_hard_block_and_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    art = tmp_path / "art"
    tr = tmp_path / "transcript_red.jsonl"
    # 250 turns >= red_turns for L3 (with initialNumSteps=0, or 250+ turns)
    _write_turns(tr, 260)

    base: dict[str, Any] = {
        "hook_event_name": "PreToolUse",
        "conversationId": "red-1",
        "cwd": str(tmp_path),
        "artifactDirectoryPath": str(art),
        "transcriptPath": str(tr),
        "level": "L3",
    }

    # Blocked: product edit, arbitrary command, compound bypass, new wave
    for tc in (
        {"name": "edit_file", "args": {"Path": str(tmp_path / "src" / "app.py")}},
        {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
        {"name": "run_command", "args": {"CommandLine": "git status && rm -rf src"}},
        {"name": "invoke_subagent", "args": {"prompt": "new"}},
        {"name": "swarm", "args": {"action": "add", "name": "w1"}},
    ):
        res = guard.handle_payload({**base, "toolCall": tc})
        assert res.get("decision") == "deny", f"Expected deny for {tc}, got {res}"
        assert bool(res.get("reason")), f"Expected reason for {tc}, got {res}"
        assert "permissionReason" not in str(res)

    # Allowed: read_file, manage_task list/status, swarm status/kill
    for tc in (
        {"name": "read_file", "args": {"Path": str(tmp_path / "src" / "app.py")}},
        {"name": "manage_task", "args": {"Action": "list"}},
        {"name": "manage_task", "args": {"Action": "status"}},
        {"name": "swarm", "args": {"action": "status"}},
        {"name": "swarm", "args": {"action": "kill", "name": "w1"}},
    ):
        res = guard.handle_payload({**base, "toolCall": tc})
        assert res == {}, f"Expected allow for {tc}, got {res}"

    # Allowed: handoff & continuity files
    for rel in (
        ".ops/CURRENT.md",
        ".ops/shifts/s1/SHIFT_HANDOFF.md",
        ".ops/shifts/s1/SHIFT_HANDOFF.json",
        ".ops/shifts/s1/HANDOFF_ACK.json",
        ".ops/shifts/s1/brief.md",
        ".ops/runs/r1/DONE.json",
        ".ops/runs/r1/deliverable.md",
    ):
        res = guard.handle_payload(
            {**base, "toolCall": {"name": "write_file", "args": {"Path": str(tmp_path / rel)}}}
        )
        assert res == {}, f"Expected allow for {rel}, got {res}"

    # Allowed: safe commands
    for cmd in (
        "git status",
        "git diff HEAD",
        "git rev-parse --abbrev-ref HEAD",
        "git branch",
        "git log -n 5",
        "gh issue list",
        "gh issue view 12",
        "gh issue comment 12 --body ok",
        "fractalpus board comment 12 ok",
        "fractalpus board transition 12 done",
        "fractalpus bus status",
        "fractalpus bus watch",
        "fractalpus bus inbox",
        "fractalpus bus rotate",
        "fractalpus bus rotate-shift",
        "fractalpus bus retire",
        "fractalpus bus rebind",
        "fractalpus bus launch-one --handoff-file .ops/shifts/s1/brief.md",
        "fractalpus bus launch-one --retire-old-cid abc",
    ):
        res = guard.handle_payload(
            {**base, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
        )
        assert res == {}, f"Expected allow for {cmd!r}, got {res}"

    # Codex format (omit Antigravity-only artifactDirectoryPath so harness is detected as Codex)
    codex_res = guard.handle_payload(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "red-cx",
            "transcript_path": str(tr),
            "level": "L3",
            "tool_name": "write_file",
            "tool_input": {"Path": str(tmp_path / "hooks" / "foo.py")},
        }
    )
    assert codex_res.get("decision") == "deny"
    assert bool(codex_res.get("reason"))
    assert "permissionReason" not in str(codex_res)
    hso = codex_res.get("hookSpecificOutput", {})
    assert hso.get("hookEventName") == "PreToolUse"
    assert hso.get("permissionDecision") == "deny"
    assert bool(hso.get("permissionDecisionReason"))


def test_hooks_json_wiring() -> None:
    data = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    staleness = data["fractalpus-shift-staleness"]
    assert "PreInvocation" in staleness
    assert "PreToolUse" in staleness
    matchers = {entry["matcher"] for entry in staleness["PreToolUse"]}
    assert {"edit_file", "write_file", "run_command", "swarm", "invoke_subagent"}.issubset(matchers)


def _make_red_base(tmp_path: Path, cid: str = "red-reg-1") -> dict[str, Any]:
    art = tmp_path / "art"
    tr = tmp_path / f"transcript_{cid}.jsonl"
    _write_turns(tr, 260)
    return {
        "hook_event_name": "PreToolUse",
        "conversationId": cid,
        "cwd": str(tmp_path),
        "artifactDirectoryPath": str(art),
        "transcriptPath": str(tr),
        "level": "L3",
    }


@pytest.mark.parametrize(
    "cmd",
    [
        'gh issue comment 123 --body "A & B"',
        'gh issue list --title "A & B"',
        'git log --grep="foo; bar"',
        'fractalpus bus status --note "a|b"',
    ],
)
def test_red_allows_quoted_shell_metacharacters(tmp_path: Path, cmd: str) -> None:
    base = _make_red_base(tmp_path, cid="red-quoted")
    res = guard.handle_payload({**base, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
    assert res == {}, f"Expected allow for quoted command {cmd!r}, got {res}"


def test_red_denies_unquoted_ampersand_chaining(tmp_path: Path) -> None:
    base = _make_red_base(tmp_path, cid="red-unquoted-amp")
    res = guard.handle_payload(
        {**base, "toolCall": {"name": "run_command", "args": {"CommandLine": "git status & rm -rf src"}}}
    )
    assert res.get("decision") == "deny", f"Expected deny for unquoted &, got {res}"
    assert bool(res.get("reason"))
    assert "permissionReason" not in str(res)


def test_red_mixed_case_bash_tool_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    base = _make_red_base(tmp_path, cid="red-bash-case")
    codex_base = {
        "hook_event_name": "PreToolUse",
        "session_id": "red-bash-case",
        "cwd": base["cwd"],
        "transcript_path": base["transcriptPath"],
        "level": "L3",
    }
    allow_res = guard.handle_payload({**codex_base, "tool_name": "Bash", "tool_input": {"command": "git status"}})
    assert allow_res == {}, f"Expected allow for Bash git status, got {allow_res}"

    deny_res = guard.handle_payload({**codex_base, "tool_name": "Bash", "tool_input": {"command": "pytest -q"}})
    assert deny_res.get("decision") == "deny"
    assert bool(deny_res.get("reason"))
    assert "permissionReason" not in str(deny_res)
    hso = deny_res.get("hookSpecificOutput", {})
    assert hso.get("hookEventName") == "PreToolUse"
    assert hso.get("permissionDecision") == "deny"
    assert bool(hso.get("permissionDecisionReason"))


def test_session_id_only_payload_does_not_collide_into_default_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    state_path = guard._state_path({"session_id": "cx-unique-123"})
    assert state_path.name != "fractalpus_shift_state_default.json"
    assert "cx-unique-123" in state_path.name or "default" not in state_path.name


def test_staleness_guard_handles_null_toolcall_args(tmp_path: Path) -> None:
    base = _make_red_base(tmp_path, cid="red-null-args")
    res = guard.handle_payload({**base, "toolCall": {"name": "run_command", "args": None}})
    assert isinstance(res, dict)


_ENCODED_STOP_PROCESS = base64.b64encode("Stop-Process -Name python -Force".encode("utf-16le")).decode("ascii")


@pytest.mark.parametrize(
    "cmd",
    [
        r"Remove-Item -Path C:\repo\_wt -Recurse -Force",
        r"ri C:\repo\_wt -r -fo",
        r"rd /s /q C:\repo\_wt",
        r"del /s /q C:\repo\_wt",
        r"Remove-It`em -Recur`se C:\repo\_wt",
        r"Stop-Pro`cess -Name python -Force",
        'iex "git push --force origin main"',
        'Invoke-Expression "Stop-Process -Name python -Force"',
        '& "git" push --force origin main',
        f"powershell -EncodedCommand {_ENCODED_STOP_PROCESS}",
        'powershell -Command "Stop-Process -Name python -Force"',
        'cmd /c "rm -rf /tmp/my_worktree"',
        "g`it push --force origin feat/x",
        'bash -c "git push --force origin main"',
        'pwsh -c "Stop-Process -Name python -Force"',
        "powershell -EncodedCommand NOT_VALID_BASE64!!!",
        'rm -rf "/tmp/my_worktree',
    ],
)
def test_safety_guard_denies_powershell_wrapper_and_unmatched_quote_bypasses(cmd: str) -> None:
    res = _run_safety_guard({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
    assert res.get("decision") == "deny", f"Expected deny for bypass {cmd!r}, got {res}"
    assert bool(res.get("reason")), f"Expected reason for bypass {cmd!r}, got {res}"
    assert "permissionReason" not in str(res)


@pytest.mark.parametrize(
    "tool_name",
    [
        "read_file",
        "edit_file",
        "write_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "Read",
        "Edit",
        "Write",
        "MultiEdit",
    ],
)
@pytest.mark.parametrize("key", ["Path", "TargetFile", "AbsolutePath", "file_path", "path"])
def test_safety_guard_blocks_dotenv_across_tools_and_keys(tool_name: str, key: str) -> None:
    res = _run_safety_guard({"toolCall": {"name": tool_name, "args": {key: "/repo/.env"}}})
    assert res.get("decision") == "deny", f"Expected deny for {tool_name}({key}=.env), got {res}"
    assert bool(res.get("reason"))
    assert "permissionReason" not in str(res)


def test_safety_guard_non_shell_tool_ignores_commandline_arg() -> None:
    for tool_name, args in (
        ("manage_task", {"Action": "status", "CommandLine": "git push --force origin main"}),
        ("read_file", {"Path": "src/app.py", "CommandLine": "git push --force origin main"}),
    ):
        res = _run_safety_guard({"toolCall": {"name": tool_name, "args": args}})
        assert res.get("decision") == "allow", f"Expected allow for non-shell tool {tool_name}, got {res}"


def test_safety_guard_handles_null_args() -> None:
    res = _run_safety_guard({"toolCall": {"name": "run_command", "args": None}})
    assert isinstance(res, dict)


@pytest.mark.parametrize(
    "cmd",
    [
        "git status",
        "echo hello",
        'Write-Output "safe"',
        r"Remove-Item C:\tmp\safe.txt",
        "git worktree remove /tmp/my_worktree",
        "Stop-Process -Id 12345 -Force",
        'git grep "rd /s /q _wt"',
        'rg "rd /s /q _wt"',
        'echo "rd /s /q _wt"',
    ],
)
def test_safety_guard_allows_safe_commands(cmd: str) -> None:
    res = _run_safety_guard({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
    assert res.get("decision") == "allow", f"Expected allow for safe command {cmd!r}, got {res}"
