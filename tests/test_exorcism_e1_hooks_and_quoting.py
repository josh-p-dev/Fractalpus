"""Behavioral E2E tests for Exorcism E1: Windows PowerShell quoting, single-process
hook dispatchers, borax cleanup, and fail-closed safety/recovery telemetry.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
HOOKS_DIR = REPO_ROOT / "hooks"
HOOKS_JSON_PATH = REPO_ROOT / "hooks.json"


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    env.pop("FRACTALPUS_HOOK_QUIET_DEGRADED", None)
    return env


def _run_hook_subprocess(
    script_name: str,
    stdin_bytes: bytes,
    *,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    env = _clean_env()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-B", str(HOOKS_DIR / script_name)],
        input=stdin_bytes,
        capture_output=True,
        cwd=str(cwd or REPO_ROOT),
        env=env,
        timeout=15,
        check=False,
    )


def _init_temp_git_repo(repo: Path) -> str:
    subprocess.run(["git", "-C", str(repo), "init"], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test User"],
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.invalid"],
        capture_output=True,
        check=True,
    )
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], capture_output=True, check=True)
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip().lower()


# ---------------------------------------------------------------------------
# 1. Windows PowerShell Quoting (sk_07)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        r'Get-ChildItem "D:\Fractalpus\"',
        r'if (Test-Path "D:\Fractalpus\") { Get-ChildItem }',
        r'Select-String "git" "D:\Fractalpus\README.md"',
        "@'\nimport sys\nprint(\"a | b; c\")\n'@ | python -B -",
        '@"\nhello; world | pipe "quoted"\n"@ | python -B -',
    ],
)
def test_sk07_powershell_quoting_allows_legitimate_commands(command: str) -> None:
    from hooks import guard_universal_safety as gus

    res = gus.evaluate_command(command)
    assert res.get("decision") == "allow", f"Expected allow for {command!r}, got {res}"


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /tmp/my_worktree",
        "rm -rf /",
        "git push --force origin feat/x",
        "git push origin main",
        'git push --force "origin feat/x',
        "powershell -EncodedCommand NOT_VALID",
        'python -c "ctypes.windll.user32.SendInput(1, 0, 0)"',
        "ghost_hands_cli operator --json",
        "@'\ngit push --force origin main\n'@ | iex",
    ],
)
def test_sk07_destructive_and_obfuscated_commands_denied(command: str, tmp_path: Path) -> None:
    from hooks import guard_universal_safety as gus

    res = gus.evaluate_command(command, cwd=str(tmp_path))
    assert res.get("decision") == "deny", f"Expected deny for {command!r}, got {res}"


@pytest.mark.parametrize("tool_name", ["read_file", "edit_file", "write_file"])
def test_sk07_env_file_access_denied_for_file_tools(tool_name: str, tmp_path: Path) -> None:
    from hooks import _hook_envelope, guard_universal_safety as gus

    env_path = tmp_path / ".env"
    env_path.write_text("API_KEY=secret\n", encoding="utf-8")
    payload = {
        "cwd": str(tmp_path),
        "toolCall": {"name": tool_name, "args": {"Path": str(env_path)}},
    }
    event = _hook_envelope.parse_hook_event(payload, default_event=_hook_envelope.EventType.PRE_TOOL_USE)
    res = gus._evaluate_hook_event(event)
    assert res.get("decision") == "deny", f"Expected deny for {tool_name} on .env, got {res}"


def test_sk07_active_ghost_hands_kill_switch_denies_operator(tmp_path: Path) -> None:
    from hooks import guard_universal_safety as gus

    ks = tmp_path / ".ops" / "ghost_hands_kill_switch"
    ks.parent.mkdir(parents=True, exist_ok=True)
    ks.write_text("engaged\n", encoding="utf-8")

    res = gus.evaluate_command("fractalpus cul operator --json", cwd=str(tmp_path))
    assert res.get("decision") == "deny", f"Expected deny with active kill switch, got {res}"


# ---------------------------------------------------------------------------
# 2. Single-Process Hook Dispatchers (sk_10)
# ---------------------------------------------------------------------------


def test_sk10_hooks_json_single_command_per_matcher_and_no_legacy_hooks() -> None:
    raw_text = HOOKS_JSON_PATH.read_text(encoding="utf-8")
    assert "wire_lexicon_guard.py" not in raw_text

    data = json.loads(raw_text)
    for group_name, group in data.items():
        if not isinstance(group, dict):
            continue
        for event_name in ("SessionStart", "PreInvocation", "PreToolUse", "PostToolUse"):
            entries = group.get(event_name)
            if not entries:
                continue
            assert isinstance(entries, list), f"{group_name}.{event_name} must be a list"
            if event_name in ("SessionStart", "PreInvocation"):
                assert len(entries) <= 1, f"{group_name}.{event_name} has >1 command: {entries}"
            else:
                for matcher_entry in entries:
                    hooks_list = matcher_entry.get("hooks", [])
                    assert len(hooks_list) <= 1, (
                        f"{group_name}.{event_name} matcher {matcher_entry.get('matcher')!r} has >1 command"
                    )
                    if event_name == "PreToolUse":
                        for h in hooks_list:
                            cmd = str(h.get("command", ""))
                            assert "shift_staleness_guard.py" not in cmd


def test_sk10_pre_tool_use_dispatcher_short_circuits_on_safety_deny(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hooks import pre_tool_use_dispatcher as disp

    topo_mod = disp._load_sibling_module("fractal_topology_guard")
    called = {"topo": False}

    def _fail_if_called(payload: dict[str, Any]) -> dict[str, Any]:
        called["topo"] = True
        return {}

    monkeypatch.setattr(topo_mod, "handle_payload", _fail_if_called)

    payload = {
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "git push --force origin main"},
        }
    }
    res = disp.dispatch_pre_tool_use(payload)
    assert disp._is_deny_response(res), f"Expected deny, got {res}"
    assert called["topo"] is False, "fractal_topology_guard should not run after safety deny"


def test_sk10_pre_tool_use_dispatcher_subprocess_envelopes_and_edge_cases(tmp_path: Path) -> None:
    # Antigravity benign payload under PYTHONPATH=""
    ag_payload = {
        "cwd": str(tmp_path),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
    }
    p_ag = _run_hook_subprocess("pre_tool_use_dispatcher.py", json.dumps(ag_payload).encode("utf-8"))
    assert p_ag.returncode == 0
    assert b"Traceback" not in p_ag.stderr
    out_ag = json.loads(p_ag.stdout.decode("utf-8"))
    assert str(out_ag.get("decision", "")).lower() != "deny"

    # Codex benign payload under PYTHONPATH=""
    codex_payload = {
        "cwd": str(tmp_path),
        "tool_name": "bash",
        "tool_input": {"command": "git status"},
    }
    p_cx = _run_hook_subprocess("pre_tool_use_dispatcher.py", json.dumps(codex_payload).encode("utf-8"))
    assert p_cx.returncode == 0
    assert b"Traceback" not in p_cx.stderr
    out_cx = json.loads(p_cx.stdout.decode("utf-8"))
    assert not (
        isinstance(out_cx.get("hookSpecificOutput"), dict)
        and str(out_cx["hookSpecificOutput"].get("permissionDecision", "")).lower() == "deny"
    )

    # Empty stdin
    p_empty = _run_hook_subprocess("pre_tool_use_dispatcher.py", b"")
    assert p_empty.returncode == 0
    assert b"Traceback" not in p_empty.stderr
    assert json.loads(p_empty.stdout.decode("utf-8")) == {}

    # UTF-8 BOM + args: null
    bom_payload = b"\xef\xbb\xbf" + json.dumps(
        {"toolCall": {"name": "run_command", "args": None}}
    ).encode("utf-8")
    p_bom = _run_hook_subprocess("pre_tool_use_dispatcher.py", bom_payload)
    assert p_bom.returncode == 0
    assert b"Traceback" not in p_bom.stderr
    out_bom = json.loads(p_bom.stdout.decode("utf-8"))
    assert str(out_bom.get("decision", "")).lower() != "deny"

    # Invalid JSON -> fail closed with deny + stderr diagnostic, no traceback
    p_bad = _run_hook_subprocess("pre_tool_use_dispatcher.py", b"{not valid json")
    assert p_bad.returncode == 0
    assert b"Traceback" not in p_bad.stderr
    assert p_bad.stderr.strip() != b""
    out_bad = json.loads(p_bad.stdout.decode("utf-8"))
    assert str(out_bad.get("decision", "")).lower() == "deny"


def test_sk10_pre_tool_use_dispatcher_fails_closed_on_guard_exception(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from hooks import pre_tool_use_dispatcher as disp

    safety_mod = disp._load_sibling_module("guard_universal_safety")

    def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("simulated safety crash")

    monkeypatch.setattr(safety_mod, "evaluate_command", _boom)

    res = disp.dispatch_pre_tool_use(
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}
    )
    err = capsys.readouterr().err
    assert disp._is_deny_response(res)
    assert "FAIL-CLOSED" in str(res.get("reason", ""))
    assert "Traceback" not in err
    assert "guard_universal_safety failed" in err


def test_sk10_post_tool_use_dispatcher_single_process(tmp_path: Path) -> None:
    sample_file = tmp_path / "sample.py"
    sample_file.write_text("x = 1\n", encoding="utf-8")
    payload = {
        "cwd": str(tmp_path),
        "toolCall": {
            "name": "write_file",
            "args": {"Path": str(sample_file), "Content": "x = 1\n"},
        },
        "toolResult": {"exitCode": 0},
    }
    proc = _run_hook_subprocess(
        "post_tool_use_dispatcher.py",
        json.dumps(payload).encode("utf-8"),
        cwd=tmp_path,
    )
    assert proc.returncode == 0
    assert b"Traceback" not in proc.stderr
    parsed = json.loads(proc.stdout.decode("utf-8"))
    assert isinstance(parsed, dict)


def test_sk10_pre_invocation_dispatcher_merges_three_hooks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hooks import pre_invocation_dispatcher as disp

    # Real subprocess check under PYTHONPATH=""
    benign = {
        "cwd": str(tmp_path),
        "conversationId": "test-conv-e1",
        "artifactDirectoryPath": str(tmp_path / "artifacts"),
    }
    proc = _run_hook_subprocess(
        "pre_invocation_dispatcher.py",
        json.dumps(benign).encode("utf-8"),
        cwd=tmp_path,
    )
    assert proc.returncode == 0
    assert b"Traceback" not in proc.stderr
    assert isinstance(json.loads(proc.stdout.decode("utf-8")), dict)

    # In-process merge verification across all 3 hooks
    pcp_mod = disp._load_sibling_module("pcp_recovery_hook")
    stale_mod = disp._load_sibling_module("shift_staleness_guard")
    topo_mod = disp._load_sibling_module("fractal_topology_guard")

    monkeypatch.setattr(
        pcp_mod,
        "handle_pre_invocation",
        lambda _p: {"systemMessage": "PCP_MSG", "additionalContext": "PCP_CTX"},
    )
    monkeypatch.setattr(
        stale_mod,
        "handle_pre_invocation",
        lambda _p: {"systemMessage": "STALE_MSG"},
    )
    monkeypatch.setattr(
        topo_mod,
        "handle_payload",
        lambda _p: {"additionalContext": "TOPO_CTX"},
    )

    merged = disp.dispatch_pre_invocation({"conversationId": "merge-test"})
    assert set(merged.keys()) <= {"injectSteps", "terminationBehavior"}
    assert "systemMessage" not in merged and "additionalContext" not in merged
    step_texts = "\n".join(
        step["systemMessage"]["systemMessage"]
        for step in merged.get("injectSteps", [])
        if isinstance(step, dict) and isinstance(step.get("systemMessage"), dict)
    )
    assert "PCP_MSG" in step_texts
    assert "STALE_MSG" in step_texts
    assert "PCP_CTX" in step_texts
    assert "TOPO_CTX" in step_texts

    # Codex/Claude harness preserves top-level systemMessage & additionalContext
    merged_codex = disp.dispatch_pre_invocation(
        {"hook_event_name": "PreInvocation", "codex": True, "session_id": "merge-test"}
    )
    assert "PCP_MSG" in merged_codex.get("systemMessage", "")
    assert "STALE_MSG" in merged_codex.get("systemMessage", "")
    assert "PCP_CTX" in merged_codex.get("additionalContext", "")
    assert "TOPO_CTX" in merged_codex.get("additionalContext", "")


def test_sk10_single_process_dispatcher_faster_than_sequential_spawns(tmp_path: Path) -> None:
    payload_bytes = json.dumps(
        {
            "cwd": str(tmp_path),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
        }
    ).encode("utf-8")

    # Warm-up filesystem cache
    _run_hook_subprocess("pre_tool_use_dispatcher.py", payload_bytes, cwd=tmp_path)

    t0 = time.perf_counter()
    p_single = _run_hook_subprocess("pre_tool_use_dispatcher.py", payload_bytes, cwd=tmp_path)
    single_dt = time.perf_counter() - t0
    assert p_single.returncode == 0

    individual_scripts = [
        "guard_universal_safety.py",
        "fractal_topology_guard.py",
        "symbol_guard_hook.py",
        "dogfood_telemetry_hook.py",
    ]
    t1 = time.perf_counter()
    for script in individual_scripts:
        p = _run_hook_subprocess(script, payload_bytes, cwd=tmp_path)
        assert p.returncode == 0, f"{script} failed: {p.stderr}"
    seq_dt = time.perf_counter() - t1

    assert single_dt < seq_dt, (
        f"Expected single-process dispatcher ({single_dt:.3f}s) to be faster than "
        f"{len(individual_scripts)} sequential spawns ({seq_dt:.3f}s)"
    )


# ---------------------------------------------------------------------------
# 3. Borax Cleanup (sk_11)
# ---------------------------------------------------------------------------


def test_sk11_impulse_gate_has_no_keyword_whispering_or_legacy_state() -> None:
    from hooks.guards import impulse_gate

    assert not hasattr(impulse_gate, "_IMPULSE_PATTERNS")
    assert not hasattr(impulse_gate, "_IMPULSE_STATE")

    for keyword in ("fallback", "workaround", "band-aid"):
        tool_input = {
            "Path": "app.py",
            "Replacement": f"# quick {keyword} for now\nreturn None\n",
        }
        decision = impulse_gate.impulse_gate_decision("edit_file", tool_input)
        assert decision["level"] == "allow"
        assert decision["block"] is False
        assert decision["message"] == ""
        assert impulse_gate.evaluate_impulse_gate("edit_file", tool_input) == ""


def test_sk11_wire_lexicon_guard_unwired_and_safe() -> None:
    assert "wire_lexicon_guard.py" not in HOOKS_JSON_PATH.read_text(encoding="utf-8")
    assert not (REPO_ROOT / "hooks" / "wire_lexicon_guard.py").exists()


# ---------------------------------------------------------------------------
# 4. Fail-Closed Safety & Recovery Telemetry (sk_12)
# ---------------------------------------------------------------------------


def test_sk12_guard_universal_safety_config_failure_falls_back_to_env_blocking(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from hooks import _hook_envelope, guard_universal_safety as gus

    def _boom(_cwd: str | None) -> list[Any]:
        raise RuntimeError("corrupt config")

    monkeypatch.setattr(gus.config_loader, "resolve_forbidden_patterns", _boom)

    env_file = tmp_path / ".env"
    env_file.write_text("SECRET=1\n", encoding="utf-8")
    event = _hook_envelope.parse_hook_event(
        {"cwd": str(tmp_path), "toolCall": {"name": "read_file", "args": {"Path": str(env_file)}}},
        default_event=_hook_envelope.EventType.PRE_TOOL_USE,
    )
    res = gus._evaluate_hook_event(event)
    err = capsys.readouterr().err
    assert res.get("decision") == "deny"
    assert "Traceback" not in err
    assert "[guard_universal_safety:degraded:forbidden_patterns]" in err


def test_sk12_guard_universal_safety_git_failures_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from hooks import guard_universal_safety as gus

    _init_temp_git_repo(tmp_path)

    def _git_oserror(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("git binary unavailable")

    monkeypatch.setattr(gus.subprocess, "run", _git_oserror)

    # 1. Staged commit hygiene fails closed
    hygiene_msg = gus._check_staged_commit_hygiene(str(tmp_path))
    assert hygiene_msg is not None and "fail-closed" in hygiene_msg.lower()

    # 2. Merged branch push check fails closed
    merged_msg = gus._check_merged_branch_push(str(tmp_path), "origin feat/demo")
    assert merged_msg is not None and "fail-closed" in merged_msg.lower()

    # 3. Pre-PR receipt check fails closed
    pr_res = gus.evaluate_command('gh pr create --title "demo"', cwd=str(tmp_path))
    assert pr_res.get("decision") == "deny"

    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert "[guard_universal_safety:degraded:" in err


def test_sk12_guard_universal_safety_main_unexpected_exception_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from hooks import guard_universal_safety as gus

    monkeypatch.setattr(sys, "argv", ["guard_universal_safety.py"])

    class _BrokenStdin:
        def read(self, *args: Any, **kwargs: Any) -> str:
            raise RuntimeError("unexpected boom")

    monkeypatch.setattr(sys, "stdin", _BrokenStdin())

    gus.main()
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out.get("decision") == "deny"
    assert "fail-closed" in str(out.get("reason", "")).lower()
    assert "Traceback" not in captured.err
    err_lines = [ln for ln in captured.err.splitlines() if ln.strip()]
    assert len(err_lines) == 1
    assert "[guard_universal_safety:degraded:main]" in err_lines[0]


def test_sk12_pcp_recovery_hook_corrupted_state_emits_single_line_stderr_and_clean_json(
    tmp_path: Path,
) -> None:
    artifacts_dir = tmp_path / "artifacts"
    state_file = artifacts_dir / "scratch" / ".pcp_state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text("{corrupted json state!!!", encoding="utf-8")

    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("{not valid json line\n", encoding="utf-8")

    payload = {
        "cwd": str(tmp_path),
        "conversationId": "corrupt-state-test",
        "artifactDirectoryPath": str(artifacts_dir),
        "transcriptPath": str(transcript),
    }
    proc = _run_hook_subprocess(
        "pcp_recovery_hook.py",
        json.dumps(payload).encode("utf-8"),
        cwd=tmp_path,
    )
    assert proc.returncode == 0
    stdout_text = proc.stdout.decode("utf-8").strip()
    stderr_text = proc.stderr.decode("utf-8")

    parsed = json.loads(stdout_text)
    assert isinstance(parsed, dict)
    assert "Traceback" not in stderr_text
    err_lines = [ln for ln in stderr_text.splitlines() if ln.strip()]
    assert len(err_lines) >= 1
    assert all("[pcp_recovery_hook] degraded" in ln for ln in err_lines)
