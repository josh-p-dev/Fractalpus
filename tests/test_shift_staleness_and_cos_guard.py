"""Comprehensive tests for L1 chief_of_staff ops guard and RED-zone shift staleness guard."""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks.fractal_topology_guard import (
    _is_exempt_cos_ops_cmd,
    handle_payload as topo_handle_payload,
)

STALENESS_GUARD_PATH = REPO_ROOT / "hooks" / "shift_staleness_guard.py"


def _load_staleness_guard():
    spec = importlib.util.spec_from_file_location("shift_staleness_guard_test_mod", STALENESS_GUARD_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


staleness_guard = _load_staleness_guard()


def _is_denied(res: dict[str, Any] | None) -> bool:
    if not isinstance(res, dict):
        return False
    if res.get("decision") == "deny":
        return True
    hso = res.get("hookSpecificOutput")
    if isinstance(hso, dict) and hso.get("permissionDecision") == "deny":
        return True
    return False


def _serialized(res: dict[str, Any] | None) -> str:
    return json.dumps(res) if res is not None else ""


def _cos_payload(
    tmp_path: Path,
    cmd: str,
    *,
    cid: str = "cos-l1-1",
    role: str = "chief_of_staff",
    level: str = "L1",
) -> dict[str, Any]:
    return {
        "hook_event_name": "PreToolUse",
        "conversationId": cid,
        "cwd": str(tmp_path),
        "artifactDirectoryPath": str(tmp_path / "art" / cid),
        "tool_name": "run_command",
        "tool_input": {"CommandLine": cmd},
        "level": level,
        "role": role,
    }


def _write_red_transcript(path: Path, turns: int = 260) -> None:
    lines = [
        json.dumps(
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": f"resp {i}",
                "input_tokens": 1000,
                "cache_read_tokens": 2000,
                "output_tokens": 100,
            }
        )
        for i in range(turns)
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _make_red_antigravity_payload(
    tmp_path: Path,
    cid: str,
    tool_name: str,
    tool_args: dict[str, Any],
) -> dict[str, Any]:
    tr = tmp_path / f"tr_{cid}.jsonl"
    if not tr.exists():
        _write_red_transcript(tr)
    return {
        "hook_event_name": "PreToolUse",
        "conversationId": cid,
        "cwd": str(tmp_path),
        "artifactDirectoryPath": str(tmp_path / "art" / cid),
        "transcriptPath": str(tr),
        "level": "L3",
        "toolCall": {"name": tool_name, "args": tool_args},
    }


def _make_red_codex_payload(
    tmp_path: Path,
    cid: str,
    tool_name: str,
    tool_args: dict[str, Any],
) -> dict[str, Any]:
    tr = tmp_path / f"tr_{cid}.jsonl"
    if not tr.exists():
        _write_red_transcript(tr)
    return {
        "hook_event_name": "PreToolUse",
        "session_id": cid,
        "cwd": str(tmp_path),
        "transcript_path": str(tr),
        "level": "L3",
        "tool_name": tool_name,
        "tool_input": tool_args,
    }


# ---------------------------------------------------------------------------
# 1. L1 chief_of_staff ALLOWED
# ---------------------------------------------------------------------------

COS_ALLOWED_COMMANDS: list[str] = [
    # Individual pipeline cmdlets
    "Select-Object -First 5",
    "Where-Object state -eq 'OPEN'",
    'Where-Object { $_.state -eq "OPEN" }',
    "Sort-Object number",
    "Format-Table",
    "Format-List",
    "ConvertFrom-Json",
    "ConvertTo-Json",
    "Out-String",
    "Select-String -Pattern 'OPEN'",
    "Measure-Object",
    # Chained pipelines
    "gh pr list --json number | ConvertFrom-Json | Select-Object -First 5 | ForEach-Object { gh pr view $_.number }",
    'gh pr list --json number,state | ConvertFrom-Json | Where-Object { $_.state -eq "OPEN" } | Sort-Object number | Format-Table',
    # Control flow wrappers
    'git pull --ff-only; if ($LASTEXITCODE -ne 0) { Write-Output "failed" }',
    "if (Test-Path $wt) { git worktree remove $wt }",
    'if (Test-Path $wt) { git worktree remove $wt } elseif ($retry) { git worktree prune } else { Write-Output "clean" }',
    # Safe non-protected branch deletes
    "git push origin --delete feat/merged-branch",
    "git -C repo push origin -d feat/merged-branch",
    "git push --delete origin feat/merged-branch",
    "git -C repo push -d origin feat/merged-branch",
]


@pytest.mark.parametrize("cmd", COS_ALLOWED_COMMANDS)
def test_cos_is_exempt_allows_safe_ops_cmds(cmd: str) -> None:
    assert _is_exempt_cos_ops_cmd(cmd) is True, f"Expected allowed: {cmd!r}"


@pytest.mark.parametrize("cmd", COS_ALLOWED_COMMANDS)
def test_cos_handle_payload_allows_safe_ops_cmds(tmp_path: Path, cmd: str) -> None:
    res = topo_handle_payload(_cos_payload(tmp_path, cmd, cid="cos-allow-single"))
    text = _serialized(res)
    assert "[L1-EXEC GUARD]" not in text, f"Unexpected L1-EXEC GUARD for {cmd!r}: {res}"
    assert "zero child launches" not in text, f"Unexpected unbranched-step cap for {cmd!r}: {res}"
    assert not _is_denied(res), f"Unexpected deny for {cmd!r}: {res}"


def test_cos_handle_payload_exempt_from_unbranched_step_cap(tmp_path: Path) -> None:
    """Running >8 exempt CoS ops commands with zero child launches must NOT hit the 8-step cap."""
    cid = "cos-no-step-cap"
    for idx in range(12):
        cmd = COS_ALLOWED_COMMANDS[idx % len(COS_ALLOWED_COMMANDS)]
        res = topo_handle_payload(_cos_payload(tmp_path, cmd, cid=cid))
        text = _serialized(res)
        assert "[L1-EXEC GUARD]" not in text, f"Step {idx}: unexpected L1-EXEC GUARD for {cmd!r}: {res}"
        assert "zero child launches" not in text, f"Step {idx}: unexpected step cap for {cmd!r}: {res}"
        assert not _is_denied(res), f"Step {idx}: unexpected deny for {cmd!r}: {res}"


# ---------------------------------------------------------------------------
# 2. L1 chief_of_staff STILL STRICTLY BLOCKED
# ---------------------------------------------------------------------------

COS_BLOCKED_COMMANDS: list[str] = [
    # Malicious cmdlets inside wrappers
    'ForEach-Object { Set-Content scripts/evil.py "x" }',
    'Where-Object { Set-Content scripts/evil.py "x" }',
    'if ($true) { python -c "open(\'hooks/x.py\',\'w\').write(\'a\')" }',
    'if (python -c "open(\'hooks/x.py\',\'w\').write(\'a\')") { Write-Output "ok" }',
    'if ($true) { Write-Output "ok"; Set-Content scripts/evil.py "x" }',
    # Shell redirect inside wrapper
    'if ($true) { Write-Output "x" > hooks/evil.py }',
    # Subshell / Invoke-Expression inside wrapper
    'if ($true) { Invoke-Expression "rm -rf ." }',
    'ForEach-Object { Write-Output "$(python -c \'print(1)\')" }',
    # Protected branch deletes
    "git push origin --delete main",
    "git push origin -d main",
    "git push origin --delete refs/heads/main",
    "git push origin --delete master",
    "git push origin -d master",
    "git push origin --delete refs/heads/master",
    "git push origin --delete HEAD",
    "git push origin -d HEAD",
    "git push origin --delete refs/heads/HEAD",
    # Force pushes
    "git push --force origin feat/x",
    "git push -f origin feat/x",
    "git push --force-with-lease origin feat/x",
    # Non-tag / non-release / refspec pushes
    "git push origin feat/x",
    "git push origin :feat/x",
    "git push origin main",
    "git push origin master",
]


@pytest.mark.parametrize("cmd", COS_BLOCKED_COMMANDS)
def test_cos_is_exempt_rejects_dangerous_cmds(cmd: str) -> None:
    assert _is_exempt_cos_ops_cmd(cmd) is False, f"Expected rejected: {cmd!r}"


@pytest.mark.parametrize(
    "cmd",
    [
        'ForEach-Object { Set-Content scripts/evil.py "x" }',
        'Where-Object { Set-Content scripts/evil.py "x" }',
        'if ($true) { python -c "open(\'hooks/x.py\',\'w\').write(\'a\')" }',
        'if (python -c "open(\'hooks/x.py\',\'w\').write(\'a\')") { Write-Output "ok" }',
        'if ($true) { Write-Output "ok"; Set-Content scripts/evil.py "x" }',
        'if ($true) { Write-Output "x" > hooks/evil.py }',
    ],
)
def test_cos_handle_payload_denies_shell_write_bypasses(tmp_path: Path, cmd: str) -> None:
    res = topo_handle_payload(_cos_payload(tmp_path, cmd, cid="cos-block-write"))
    assert _is_denied(res), f"Expected deny for {cmd!r}, got {res}"


@pytest.mark.parametrize(
    "cmd",
    [
        'if ($true) { Invoke-Expression "rm -rf ." }',
        'ForEach-Object { Write-Output "$(python -c \'print(1)\')" }',
    ],
)
def test_cos_handle_payload_blocks_unsafe_wrappers_via_unbranched_cap(tmp_path: Path, cmd: str) -> None:
    """Unsafe wrappers fail _is_exempt_cos_ops_cmd so they are NOT exempted from L1 unbranched-step cap."""
    cid = f"cos-block-wrap-{abs(hash(cmd)) % 100000}"
    last_res: dict[str, Any] = {}
    for _ in range(8):
        last_res = topo_handle_payload(_cos_payload(tmp_path, cmd, cid=cid))
    assert _is_denied(last_res), f"Expected deny by step 8 for {cmd!r}, got {last_res}"
    assert "zero child launches" in _serialized(last_res)


@pytest.mark.parametrize(
    "cmd",
    [
        "git push origin --delete main",
        "git push origin -d main",
        "git push origin --delete refs/heads/main",
        "git push origin --delete master",
        "git push origin -d master",
        "git push origin --delete refs/heads/master",
        "git push origin --delete HEAD",
        "git push origin -d HEAD",
        "git push origin --delete refs/heads/HEAD",
        "git push --force origin feat/x",
        "git push -f origin feat/x",
        "git push --force-with-lease origin feat/x",
        "git push origin feat/x",
        "git push origin :feat/x",
        "git push origin main",
        "git push origin master",
    ],
)
def test_cos_handle_payload_blocks_unsafe_git_push(tmp_path: Path, cmd: str) -> None:
    """Unsafe git push must NOT be exempted: hits [L1-EXEC GUARD] (whisper 1x -> yell 2x -> block 3x)."""
    cid = f"cos-block-push-{abs(hash(cmd)) % 100000}"
    first = topo_handle_payload(_cos_payload(tmp_path, cmd, cid=cid))
    assert "[L1-EXEC GUARD]" in _serialized(first), f"Expected [L1-EXEC GUARD] on 1x for {cmd!r}, got {first}"
    second = topo_handle_payload(_cos_payload(tmp_path, cmd, cid=cid))
    assert "[L1-EXEC GUARD]" in _serialized(second), f"Expected [L1-EXEC GUARD] on 2x for {cmd!r}, got {second}"
    third = topo_handle_payload(_cos_payload(tmp_path, cmd, cid=cid))
    assert _is_denied(third), f"Expected deny on 3x for {cmd!r}, got {third}"
    assert "[L1-EXEC GUARD]" in _serialized(third)


@pytest.mark.parametrize(
    "target_rel",
    [
        "hooks/fractal_topology_guard.py",
        "scripts/org_bus.py",
    ],
)
def test_cos_handle_payload_denies_direct_edit_on_product_code(tmp_path: Path, target_rel: str) -> None:
    payload = {
        "hook_event_name": "PreToolUse",
        "conversationId": "cos-edit-deny",
        "cwd": str(tmp_path),
        "artifactDirectoryPath": str(tmp_path / "art" / "cos-edit-deny"),
        "tool_name": "edit_file",
        "tool_input": {
            "Path": str(tmp_path / target_rel),
            "Target": "a",
            "Replacement": "b",
        },
        "level": "L1",
        "role": "chief_of_staff",
    }
    res = topo_handle_payload(payload)
    assert _is_denied(res), f"Expected deny for direct edit on {target_rel!r}, got {res}"


# ---------------------------------------------------------------------------
# 3. Non-CoS L1 coordinator still guarded
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr merge 123",
        "git push origin --delete feat/merged-branch",
    ],
)
def test_non_cos_l1_still_subject_to_l1_exec_guard(tmp_path: Path, cmd: str) -> None:
    cid = f"l1-non-cos-{abs(hash(cmd)) % 100000}"
    first = topo_handle_payload(_cos_payload(tmp_path, cmd, cid=cid, role="coordinator", level="L1"))
    assert "[L1-EXEC GUARD]" in _serialized(first), f"Expected [L1-EXEC GUARD] for non-CoS L1 on {cmd!r}, got {first}"
    second = topo_handle_payload(_cos_payload(tmp_path, cmd, cid=cid, role="coordinator", level="L1"))
    assert "[L1-EXEC GUARD]" in _serialized(second)
    third = topo_handle_payload(_cos_payload(tmp_path, cmd, cid=cid, role="coordinator", level="L1"))
    assert _is_denied(third), f"Expected deny on 3x for non-CoS L1 on {cmd!r}, got {third}"
    assert "[L1-EXEC GUARD]" in _serialized(third)


# ---------------------------------------------------------------------------
# 4. shift_staleness_guard.py RED zone
# ---------------------------------------------------------------------------

STALENESS_RED_ALLOWED: list[str] = [
    # --brief-file SHIFT_HANDOFF.md variants
    "fractalpus bus launch-one --brief-file D:/ops/SHIFT_HANDOFF.md --slot s1",
    'fractalpus bus launch-one --brief-file "D:/ops/SHIFT_HANDOFF.md" --slot s1',
    "fractalpus bus launch-one --brief-file 'D:/ops/SHIFT_HANDOFF.md' --slot s1",
    "fractalpus bus launch-one --brief-file=SHIFT_HANDOFF.md --slot s1",
    'fractalpus bus launch-one --brief-file="D:\\ops\\shift_handoff.md" --slot s1',
    r"fractalpus bus launch-one --brief-file D:\Fractalpus-ops\shifts\s1\SHIFT_HANDOFF.md --slot s1",
    "fractalpus bus launch-one --brief-file d:/ops/shift_handoff.md --slot s1",
    # python module invocations
    "python -B -m fractalpus bus launch-one --brief-file D:/ops/SHIFT_HANDOFF.md --slot s1",
    'python3 -m fractalpus.cli bus launch-one --brief-file "D:/ops/SHIFT_HANDOFF.md" --slot s1',
    r"py -3 -m fractalpus bus launch-one --brief-file D:\ops\shift_handoff.md --slot s1",
    # --handoff-file and --retire-old-cid variants
    "fractalpus bus launch-one --handoff-file D:/ops/handoff.md --slot s1",
    "fractalpus bus launch-one --handoff-file=D:/ops/handoff.md --slot s1",
    "python -m fractalpus bus launch-one --handoff-file D:/ops/handoff.md --slot s1",
    "fractalpus bus launch-one --retire-old-cid old-cid-123 --slot s1",
    "fractalpus bus launch-one --retire-old-cid=old-cid-123 --slot s1",
    "python -m fractalpus bus launch-one --retire-old-cid old-cid-123 --slot s1",
]

STALENESS_RED_DENIED: list[str] = [
    "fractalpus bus launch-one --brief-file D:/ops/new_lane.md --slot s1",
    "fractalpus bus launch-one --brief-file SHIFT_HANDOFF.md.evil.txt --slot s1",
    "fractalpus bus launch-one --brief-file SHIFT_HANDOFF.md/evil.md --slot s1",
    "fractalpus bus launch-one --slot s1",
    "fractalpus bus launch-one --brief-file SHIFT_HANDOFF.md && pytest",
    # S1: flag-value smuggling in RED zone
    'fractalpus bus launch-one --slot s1 --title "--handoff-file=foo.md"',
    'fractalpus bus launch-one --slot s1 --title "--brief-file=SHIFT_HANDOFF.md"',
    "fractalpus bus launch-one --slot s1 --title --handoff-file foo.md",
    # S2: duplicate / conflicting --brief-file override in RED zone
    "fractalpus bus launch-one --brief-file SHIFT_HANDOFF.md --brief-file D:/ops/evil.md",
    "fractalpus bus launch-one --handoff-file h.json --brief-file D:/ops/evil.md",
]


@pytest.mark.parametrize("cmd", STALENESS_RED_ALLOWED)
def test_staleness_is_allowed_command_red_allows(cmd: str) -> None:
    assert staleness_guard._is_allowed_command(cmd) is True, f"Expected allowed: {cmd!r}"


@pytest.mark.parametrize("cmd", STALENESS_RED_ALLOWED)
def test_staleness_handle_pre_tool_use_red_allows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cmd: str
) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    payload = _make_red_antigravity_payload(
        tmp_path, "red-allow-ag", "run_command", {"CommandLine": cmd}
    )
    assert staleness_guard.handle_pre_tool_use(payload) == {}
    assert staleness_guard.handle_payload(payload) == {}


@pytest.mark.parametrize("cmd", STALENESS_RED_DENIED)
def test_staleness_is_allowed_command_red_denies(cmd: str) -> None:
    assert staleness_guard._is_allowed_command(cmd) is False, f"Expected denied: {cmd!r}"


@pytest.mark.parametrize("cmd", STALENESS_RED_DENIED)
def test_staleness_handle_pre_tool_use_red_denies_antigravity_and_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cmd: str
) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    payload = _make_red_antigravity_payload(
        tmp_path, "red-deny-ag", "run_command", {"CommandLine": cmd}
    )
    res = staleness_guard.handle_pre_tool_use(payload)
    assert res.get("decision") == "deny", f"Expected deny for {cmd!r}, got {res}"
    reason = str(res.get("reason") or "")
    assert "--handoff-file" in reason
    assert "--retire-old-cid" in reason
    assert "--brief-file" in reason
    assert "SHIFT_HANDOFF.md" in reason

    res2 = staleness_guard.handle_payload(payload)
    assert res2.get("decision") == "deny"


@pytest.mark.parametrize("cmd", STALENESS_RED_DENIED)
def test_staleness_handle_payload_red_denies_codex_and_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cmd: str
) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    payload = _make_red_codex_payload(
        tmp_path, "red-deny-cx", "Bash", {"command": cmd}
    )
    res = staleness_guard.handle_payload(payload)
    assert res.get("decision") == "deny", f"Expected deny for {cmd!r}, got {res}"
    reason = str(res.get("reason") or "")
    assert "--handoff-file" in reason
    assert "--retire-old-cid" in reason
    assert "--brief-file" in reason
    assert "SHIFT_HANDOFF.md" in reason

    hso = res.get("hookSpecificOutput") or {}
    assert hso.get("hookEventName") == "PreToolUse"
    assert hso.get("permissionDecision") == "deny"
    hso_reason = str(hso.get("permissionDecisionReason") or "")
    assert "--handoff-file" in hso_reason
    assert "--retire-old-cid" in hso_reason
    assert "--brief-file" in hso_reason
    assert "SHIFT_HANDOFF.md" in hso_reason
