"""Focused behavioral tests for v5.4.7 P0 hook stability fixes (Sniper A, #4269).

Covers:
  1. P0 #20: wall-clock watchdog & OS memory ceiling in hooks/pre_tool_use_dispatcher.py
  2. P0 #17: spillover worktree normalization for sniper_files in l2_delegation.py & shell_bypass.py
  3. P0 #13: L1 chief_of_staff non-source merge/release/worktree ops vs blocked source edits
  4. False-positive fix for fractalpus-architect-scan on benign read-only diagnostics
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.adhoc_interceptor import (
    clear_health_cache,
    evaluate_shell_command,
)
from hooks import pre_tool_use_dispatcher as dispatcher
from hooks.guards import GuardContext
from hooks.guards.l2_delegation import check_edits_swarm_and_l2_delegation
from hooks.guards.ops_guards import (
    check_command_ops_guards,
    l1_execution_guard_decision,
    reset_l1_execution_guard_state,
)
from hooks.guards.shell_bypass import check_shell_file_write_bypass

_REPO_ROOT = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _is_denied(resp: dict[str, Any] | None) -> bool:
    if not isinstance(resp, dict):
        return False
    if str(resp.get("decision") or "").lower() in {"deny", "block"}:
        return True
    hso = resp.get("hookSpecificOutput")
    return isinstance(hso, dict) and str(hso.get("permissionDecision") or "").lower() in {
        "deny",
        "block",
    }


def _make_edit_ctx(
    ws_root: Path,
    target_path: str,
    *,
    level: str = "L2",
    sniper: bool = True,
    sniper_files: list[str] | None = None,
    cwd: str | None = None,
    cid: str = "sniper-a-wt-test",
    forbid_edit_levels: set[str] | None = None,
) -> GuardContext:
    payload: dict[str, Any] = {
        "cwd": cwd if cwd is not None else str(ws_root),
        "conversationId": cid,
        "workspacePaths": [str(ws_root)],
        "sniper": sniper,
        "tool_name": "edit_file",
        "tool_input": {"Path": target_path},
    }
    if sniper_files is not None:
        payload["sniper_files"] = sniper_files
    return GuardContext(
        payload=payload,
        ws_root=ws_root,
        topo={"enforce_topology_hook": True, "sniper_max_files": 20},
        tool_name="edit_file",
        args={"Path": target_path},
        harness="antigravity",
        level=level,
        velocity_tier="S" if sniper else "L",
        forbid_edit_levels=set(forbid_edit_levels or ()),
        law_val="",
        l2_mode="strict",
        sniper_max_files=20,
        is_cmd=False,
        cmd_text="",
        is_direct_edit=True,
        extracted_targets=[target_path],
    )


# ---------------------------------------------------------------------------
# 1. P0 #20: Wall-clock watchdog & OS memory ceiling
# ---------------------------------------------------------------------------


def test_pre_tool_use_wall_watchdog_fails_open_on_hang() -> None:
    """A wedged dispatcher stdin read triggers the watchdog -> exit 0 + stderr warning + {}."""
    script = (
        "import sys, time\n"
        f"sys.path.insert(0, {str(_REPO_ROOT)!r})\n"
        "from hooks import pre_tool_use_dispatcher as d\n"
        "d._read_stdin_raw = lambda: (time.sleep(5.0) or '')\n"
        "raise SystemExit(d.main())\n"
    )
    env = os.environ.copy()
    env["FRACTALPUS_HOOK_WALL_TIMEOUT_S"] = "0.25"
    env["FRACTALPUS_HOOK_MAX_RSS_MB"] = "1024"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=4.0,
        env=env,
        creationflags=_NO_WINDOW,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip()) == {}
    assert "wall-clock timeout" in proc.stderr.lower()
    assert len([ln for ln in proc.stderr.splitlines() if ln.strip()]) == 1


def test_pre_tool_use_normal_dispatch_with_watchdog_and_memory_ceiling() -> None:
    """Normal main() execution with watchdog + OS memory ceiling returns valid JSON."""
    env = os.environ.copy()
    env["FRACTALPUS_HOOK_WALL_TIMEOUT_S"] = "10"
    env["FRACTALPUS_HOOK_MAX_RSS_MB"] = "1024"
    proc = subprocess.run(
        [sys.executable, "-B", str(_REPO_ROOT / "hooks" / "pre_tool_use_dispatcher.py")],
        check=False,
        input="{}",
        capture_output=True,
        text=True,
        timeout=5.0,
        env=env,
        creationflags=_NO_WINDOW,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip()) == {}


def test_memory_ceiling_handles_windows_or_posix_fail_open() -> None:
    """_install_memory_ceiling runs in a fresh subprocess and never raises."""
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(_REPO_ROOT)!r})\n"
        "from hooks import pre_tool_use_dispatcher as d\n"
        "res = d._install_memory_ceiling(1024)\n"
        "print('OK:' + str(bool(res)))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=5.0,
        creationflags=_NO_WINDOW,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() in {"OK:True", "OK:False"}


def test_parse_watchdog_env_defaults_on_invalid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_HOOK_WALL_TIMEOUT_S", "-5")
    assert dispatcher._parse_positive_float_env("FRACTALPUS_HOOK_WALL_TIMEOUT_S", 15.0) == 15.0
    monkeypatch.setenv("FRACTALPUS_HOOK_WALL_TIMEOUT_S", "nan")
    assert dispatcher._parse_positive_float_env("FRACTALPUS_HOOK_WALL_TIMEOUT_S", 15.0) == 15.0
    monkeypatch.setenv("FRACTALPUS_HOOK_MAX_RSS_MB", "notanumber")
    assert dispatcher._parse_positive_int_env("FRACTALPUS_HOOK_MAX_RSS_MB", 1024) == 1024


# ---------------------------------------------------------------------------
# 2. P0 #17: Spillover worktree normalization for sniper_files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level,forbid", [("L1", {"L0", "L1"}), ("L2", set())])
def test_sniper_files_normalized_in_spillover_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    forbid: set[str],
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    repo_root = tmp_path / "Fractalpus"
    repo_root.mkdir()
    wt_root = tmp_path / "Fractalpus-worktrees" / "deadbeef"
    target = wt_root / "hooks" / "sample_hook.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")
    unowned = wt_root / "hooks" / "unowned.py"
    unowned.write_text("y = 2\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("z = 3\n", encoding="utf-8")

    # Relative forward-slash declaration matches absolute spillover worktree target.
    ctx_ok = _make_edit_ctx(
        repo_root,
        str(target),
        level=level,
        sniper_files=["hooks/sample_hook.py"],
        cwd=str(wt_root),
        cid=f"wt-ok-{level}",
        forbid_edit_levels=forbid,
    )
    assert not _is_denied(check_edits_swarm_and_l2_delegation(ctx_ok))

    # Backslash + leading ./ declaration matches Windows upper-case spillover path.
    target_str = str(target).upper() if os.name == "nt" else str(target)
    ctx_norm = _make_edit_ctx(
        repo_root,
        target_str,
        level=level,
        sniper_files=[r".\hooks\sample_hook.py"],
        cwd=str(wt_root),
        cid=f"wt-norm-{level}",
        forbid_edit_levels=forbid,
    )
    assert not _is_denied(check_edits_swarm_and_l2_delegation(ctx_norm))

    # Unowned file in the same spillover worktree is still strictly denied.
    ctx_unowned = _make_edit_ctx(
        repo_root,
        str(unowned),
        level=level,
        sniper_files=["hooks/sample_hook.py"],
        cwd=str(wt_root),
        cid=f"wt-unowned-{level}",
        forbid_edit_levels=forbid,
    )
    assert _is_denied(check_edits_swarm_and_l2_delegation(ctx_unowned))

    # Path escaping spillover worktree is strictly denied even if listed.
    ctx_escape = _make_edit_ctx(
        repo_root,
        str(outside),
        level=level,
        sniper_files=["../outside.py", "hooks/sample_hook.py"],
        cwd=str(wt_root),
        cid=f"wt-escape-{level}",
        forbid_edit_levels=forbid,
    )
    assert _is_denied(check_edits_swarm_and_l2_delegation(ctx_escape))


def test_shell_bypass_allows_declared_l1_sniper_in_spillover_worktree(tmp_path: Path) -> None:
    repo_root = tmp_path / "Fractalpus"
    repo_root.mkdir()
    wt_root = tmp_path / "Fractalpus-worktrees" / "cafebabe"
    target = wt_root / "hooks" / "sample.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")
    unowned = wt_root / "hooks" / "other.py"

    def _ctx(cmd: str) -> GuardContext:
        return GuardContext(
            payload={
                "cwd": str(wt_root),
                "workspacePaths": [str(repo_root)],
                "sniper": True,
                "sniper_files": ["hooks/sample.py"],
                "role": "sniper",
                "tool_name": "run_command",
                "tool_input": {"CommandLine": cmd},
            },
            ws_root=repo_root,
            topo={"enforce_topology_hook": True, "allowed_coordinator_edit_globs": [".ops/**"]},
            tool_name="run_command",
            args={"CommandLine": cmd},
            harness="antigravity",
            level="L1",
            velocity_tier="S",
            forbid_edit_levels={"L0", "L1"},
            law_val="",
            l2_mode="strict",
            sniper_max_files=20,
            is_cmd=True,
            cmd_text=cmd,
            is_direct_edit=False,
            extracted_targets=[],
        )

    assert check_shell_file_write_bypass(_ctx(f'Set-Content -Path "{target}" -Value "ok"')) is None
    assert _is_denied(
        check_shell_file_write_bypass(_ctx(f'Set-Content -Path "{unowned}" -Value "bad"'))
    )


# ---------------------------------------------------------------------------
# 3. P0 #13: L1 chief_of_staff ops allowlist vs blocked source edits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr merge 4265 --squash --delete-branch",
        "git pull --ff-only origin main",
        'git tag -a v5.4.7 -m "release v5.4.7"',
        "git push origin v5.4.7",
        "git worktree remove D:/Fractalpus-ops/worktrees/wt-4265",
        "git worktree prune",
    ],
)
def test_l1_chief_of_staff_permits_release_and_merge_ops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cmd: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    reset_l1_execution_guard_state()

    # Direct helper call respects role="chief_of_staff".
    direct = l1_execution_guard_decision(cmd, session_id="cos-direct", role="chief_of_staff")
    assert direct["level"] == "allow"
    assert direct["block"] is False

    # Guard cell permits L1 chief_of_staff via verified non-central shift card (pcp_card_path).
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir(exist_ok=True)
    cid = "cos-l1-nc-card"
    card_path = art_dir / "pcp_card.json"
    card_path.write_text(
        json.dumps({"conversation_id": cid, "level": "L1", "role": "chief_of_staff"}),
        encoding="utf-8",
    )
    for idx in range(4):
        ctx = GuardContext(
            payload={
                "cwd": str(tmp_path),
                "conversationId": cid,
                "artifactDirectoryPath": str(art_dir),
                "pcp_card_path": str(card_path),
                "tool_name": "run_command",
                "tool_input": {"CommandLine": cmd},
            },
            ws_root=tmp_path,
            topo={"enforce_topology_hook": True, "direct_l1_cos_ops": True},
            tool_name="run_command",
            args={"CommandLine": cmd},
            harness="antigravity",
            level="L1",
            velocity_tier="L",
            forbid_edit_levels={"L0", "L1"},
            law_val="",
            l2_mode="strict",
            sniper_max_files=20,
            is_cmd=True,
            cmd_text=cmd,
            is_direct_edit=False,
            extracted_targets=[],
        )
        res = check_command_ops_guards(ctx)
        assert not _is_denied(res), f"call {idx} blocked for {cmd!r}: {res}"


def test_l1_chief_of_staff_still_blocks_source_edits_and_non_cos_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    reset_l1_execution_guard_state()

    src_file = tmp_path / "fractalpus" / "core.py"
    src_file.parent.mkdir(parents=True)
    src_file.write_text("a = 1\n", encoding="utf-8")

    # Source edit remains blocked for L1 chief_of_staff.
    edit_ctx = GuardContext(
        payload={
            "cwd": str(tmp_path),
            "conversationId": "cos-edit-denied",
            "role": "chief_of_staff",
            "tool_name": "edit_file",
            "tool_input": {"Path": str(src_file)},
        },
        ws_root=tmp_path,
        topo={"enforce_topology_hook": True, "allowed_coordinator_edit_globs": [".ops/**"]},
        tool_name="edit_file",
        args={"Path": str(src_file)},
        harness="antigravity",
        level="L1",
        velocity_tier="L",
        forbid_edit_levels={"L0", "L1"},
        law_val="",
        l2_mode="strict",
        sniper_max_files=20,
        is_cmd=False,
        cmd_text="",
        is_direct_edit=True,
        extracted_targets=[str(src_file)],
    )
    assert _is_denied(check_edits_swarm_and_l2_delegation(edit_ctx))

    # Non-CoS L1 calling gh pr merge still escalates to block.
    for expected in ("whisper", "yell", "block"):
        dec = l1_execution_guard_decision("gh pr merge 123 --squash", session_id="non-cos")
        assert dec["level"] == expected


# ---------------------------------------------------------------------------
# 4. adhoc_interceptor: benign diagnostics never trigger fractalpus-architect-scan
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "benign_cmd",
    [
        "git status",
        "git log -n 10 --oneline",
        "git worktree list",
        "gh pr list --limit 20",
        'git status -- "*.py" | Measure-Object -Line',
        'git log -n 20 --oneline -- "*.py" | Measure-Object -Line; git status',
        'git log --grep="imports" -n 10 | Measure-Object -Line; git worktree list',
        "git -C D:/Fractalpus worktree list | Measure-Object -Line",
        'gh pr list --state open --json number,title | Measure-Object -Line; git status -- "*.py"',
        'git status -- "*.py"; Get-Content notes.txt | Measure-Object -Line',
    ],
)
def test_architect_scan_never_blocks_benign_diagnostics(tmp_path: Path, benign_cmd: str) -> None:
    clear_health_cache()
    (tmp_path / ".ops").mkdir(exist_ok=True)
    decision = evaluate_shell_command(benign_cmd, ws_root=tmp_path, write_ledger=False)
    assert decision.action == "allow", f"False positive on {benign_cmd!r}: {decision}"
    assert decision.rule_id != "fractalpus-architect-scan"


@pytest.mark.parametrize(
    "arch_cmd",
    [
        "wc -l src/*.py",
        "Get-ChildItem -Recurse -Filter *.py | Measure-Object -Line",
        "git status; Get-ChildItem -Recurse -Filter *.py | Measure-Object -Line",
    ],
)
def test_architect_scan_still_catches_real_loc_scans(tmp_path: Path, arch_cmd: str) -> None:
    clear_health_cache()
    (tmp_path / ".ops").mkdir(exist_ok=True)
    decision = evaluate_shell_command(arch_cmd, ws_root=tmp_path, write_ledger=False)
    assert decision.action == "deny", f"Missed arch scan {arch_cmd!r}: {decision}"
    assert decision.rule_id == "fractalpus-architect-scan"
