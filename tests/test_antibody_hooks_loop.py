"""Tests for hooks/dogfood_telemetry_hook.py v2.0 telemetry & antibody loop."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / "hooks" / "dogfood_telemetry_hook.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks import dogfood_telemetry_hook as hook  # noqa: E402

_HEX_RE = re.compile(r"^[0-9a-f]+$")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines]


def _seed_v2_scars_index(ops_dir: Path) -> tuple[str, str]:
    """Write a v2.0 inverted graveyard_scars_index.json with one active and one hardened scar."""
    active_id = "scar-active-rm-rf"
    hardened_id = "scar-hardened-pytest"
    index = {
        "schema_version": "2.0",
        "scars": {
            active_id: {
                "scar_id": active_id,
                "antibody_state": "active",
                "trigger_matcher": "pytest",
                "title": "Pytest cache corruption",
                "antibody_advice": "Clear stale pytest cache before retrying.",
                "tools": ["run_command"],
            },
            hardened_id: {
                "scar_id": hardened_id,
                "antibody_state": "hardened_by_test",
                "trigger_matcher": "pytest",
                "title": "Hardened scar should never fire",
                "antibody_advice": "Should never be emitted.",
                "tools": ["run_command"],
            },
        },
        "by_tool": {
            "run_command": [active_id, hardened_id],
        },
        "by_token": {
            "pytest": [active_id, hardened_id],
        },
        "by_glob_prefix": {},
        "regex_candidates": [],
    }
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "graveyard_scars_index.json").write_text(
        json.dumps(index, indent=2),
        encoding="utf-8",
    )
    return active_id, hardened_id


def _invoke_main_inproc(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_stdin: str,
    argv: list[str],
    ops_dir: Path,
) -> tuple[int, str]:
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    fake_stdin = io.TextIOWrapper(io.BytesIO(raw_stdin.encode("utf-8")), encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", fake_stdin)
    rc = hook.main(argv)
    captured = capsys.readouterr()
    return rc, captured.out


def _run_hook_subprocess(
    payload_str: str,
    args: list[str],
    ops_dir: Path,
) -> tuple[subprocess.CompletedProcess[str], float]:
    env = os.environ.copy()
    env["FRACTALPUS_OPS_DIR"] = str(ops_dir)
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, str(HOOK_PATH), *args],
        input=payload_str,
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return proc, elapsed_ms


def test_cognitive_traces_v2_schema_from_antigravity_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    sub_cwd = tmp_path / "sub"
    sub_cwd.mkdir(parents=True, exist_ok=True)

    payload = {
        "event_type": "PostToolUse",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "pytest tests/test_foo.py -q"},
        },
        "toolResult": {
            "exit_code": 0,
            "duration_ms": 42.5,
            "status": "ok",
        },
        "conversationId": "conv-abc-123",
        "session_id": "sess-xyz",
        "cwd": str(sub_cwd),
    }

    hook.process_hook_event(payload, ops_dir=ops_dir)

    traces = _read_jsonl(ops_dir / "cognitive_traces.jsonl")
    assert len(traces) == 1
    rec = traces[0]

    assert rec["schema_version"] == "2.0"
    assert isinstance(rec["ts_utc"], str) and rec["ts_utc"].endswith("Z")
    assert rec["event_type"] == "PostToolUse"
    assert rec["session_id"] == "sess-xyz"
    assert rec["conversation_id"] == "conv-abc-123"
    assert isinstance(rec["cwd_rel"], str)
    assert isinstance(rec["argv_template"], list) and len(rec["argv_template"]) >= 1
    assert isinstance(rec["command_skeleton"], str) and rec["command_skeleton"]
    assert rec["exit_code"] == 0
    assert rec["duration_ms"] == 42.5
    assert rec["status"] == "ok"
    assert "hook_decision" in rec
    assert isinstance(rec["fingerprint"], str) and _HEX_RE.match(rec["fingerprint"])
    assert rec["redacted"] is True


def test_secret_and_home_path_redaction_in_trace_and_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    secret_key = "sk-" + "FAKEKEY0123456789abcdef"
    bearer_tok = "tok_SUPER_SECRET_BEARER_999"
    win_home = "C:\\" + "Users\\" + "alice\\project"
    unix_home = "/ho" + "me/bob/project"

    cmd = (
        f'curl -H "Authorization: Bearer {bearer_tok}" '
        f"--api-key {secret_key} {win_home} {unix_home}"
    )

    payload = {
        "event_type": "PostToolUse",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": cmd},
        },
        "toolResult": {
            "exit_code": 1,
            "error": f"Failed with {secret_key}",
            "status": "error",
        },
        "conversationId": "conv-redact-1",
        "session_id": "sess-redact-1",
    }

    hook.process_hook_event(payload, ops_dir=ops_dir)

    trace_raw = (ops_dir / "cognitive_traces.jsonl").read_text(encoding="utf-8")
    cand_path = ops_dir / "runtime" / "friction_candidates.jsonl"
    cand_raw = cand_path.read_text(encoding="utf-8") if cand_path.is_file() else ""

    for blob in (trace_raw, cand_raw):
        assert secret_key not in blob
        assert bearer_tok not in blob
        assert "alice" not in blob
        assert "bob" not in blob

    traces = _read_jsonl(ops_dir / "cognitive_traces.jsonl")
    assert traces[0]["redacted"] is True


def test_post_tool_use_spools_error_and_deny_but_skips_clean_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    cand_path = ops_dir / "runtime" / "friction_candidates.jsonl"

    # 1. Clean passing call -> NO candidate appended.
    clean_payload = {
        "event_type": "PostToolUse",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "pytest tests/test_ok.py -q"},
        },
        "toolResult": {
            "exit_code": 0,
            "duration_ms": 12.0,
            "status": "ok",
        },
        "hook_decision": "allow",
        "conversationId": "conv-clean",
        "session_id": "sess-clean",
    }
    hook.process_hook_event(clean_payload, ops_dir=ops_dir)
    assert _read_jsonl(cand_path) == []

    # 2. Failing Antigravity toolResult -> candidate appended with matching fingerprint.
    err_payload = {
        "event_type": "PostToolUse",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "pytest tests/test_fail.py -q"},
        },
        "toolResult": {
            "exit_code": 1,
            "error": "AssertionError",
        },
        "conversationId": "conv-err",
        "session_id": "sess-err",
    }
    err_record = hook.process_hook_event(err_payload, ops_dir=ops_dir)

    cands = _read_jsonl(cand_path)
    assert len(cands) == 1
    assert cands[0]["fingerprint"] == err_record["fingerprint"]
    assert cands[0]["exit_code"] == 1
    assert cands[0]["status"] == "error"

    # 3. hook_decision: "deny" -> candidate appended with hook_decision == "deny".
    deny_payload = {
        "event_type": "PostToolUse",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "git status"},
        },
        "toolResult": {
            "exit_code": 0,
            "status": "ok",
        },
        "hook_decision": "deny",
        "conversationId": "conv-deny",
        "session_id": "sess-deny",
    }
    hook.process_hook_event(deny_payload, ops_dir=ops_dir)

    cands = _read_jsonl(cand_path)
    assert len(cands) == 2
    assert cands[1]["hook_decision"] == "deny"


def test_pre_tool_use_antibody_lookup_cooldown_and_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / ".ops"
    active_id, hardened_id = _seed_v2_scars_index(ops_dir)

    base_payload = {
        "event_type": "PreToolUse",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "pytest tests/test_sample.py -q"},
        },
        "conversationId": "conv-pre-1",
        "session_id": "sess-pre-1",
    }
    raw_1 = json.dumps(base_payload)

    # First call: active scar fires, hardened scar does NOT, never denies, exit 0.
    rc, out = _invoke_main_inproc(monkeypatch, capsys, raw_1, ["--event", "pre"], ops_dir)
    assert rc == 0
    data = json.loads(out)
    assert "additionalContext" in data
    assert f"[ANTIBODY scar_id={active_id}]" in data["additionalContext"]
    assert hardened_id not in out
    assert "deny" not in out.lower()

    # Second call within 1800s cooldown in same conversationId -> {}.
    rc, out = _invoke_main_inproc(monkeypatch, capsys, raw_1, ["--event", "pre"], ops_dir)
    assert rc == 0
    assert json.loads(out) == {}

    # Different conversationId -> independent cooldown, fires immediately.
    other_payload = dict(base_payload, conversationId="conv-pre-2", session_id="sess-pre-2")
    rc, out = _invoke_main_inproc(
        monkeypatch, capsys, json.dumps(other_payload), ["--event", "pre"], ops_dir
    )
    assert rc == 0
    data = json.loads(out)
    assert f"[ANTIBODY scar_id={active_id}]" in data["additionalContext"]

    # Advance cooldown timestamp for conv-pre-1 past 1800s -> fires again.
    cooldown_file = ops_dir / "runtime" / f"antibody_cooldown_{hook.safe_cid('conv-pre-1')}.json"
    assert cooldown_file.is_file()
    cd_data = json.loads(cooldown_file.read_text(encoding="utf-8"))
    cd_data[active_id] = time.time() - 1801.0
    cooldown_file.write_text(json.dumps(cd_data), encoding="utf-8")

    rc, out = _invoke_main_inproc(monkeypatch, capsys, raw_1, ["--event", "pre"], ops_dir)
    assert rc == 0
    data = json.loads(out)
    assert f"[ANTIBODY scar_id={active_id}]" in data["additionalContext"]


def test_pre_tool_use_fail_open_on_malformed_json_and_missing_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / ".ops"

    # Malformed stdin JSON -> exit 0, never denies.
    rc, out = _invoke_main_inproc(
        monkeypatch, capsys, "{not-valid-json", ["--event", "pre"], ops_dir
    )
    assert rc == 0
    assert "deny" not in out.lower()

    # Valid stdin JSON with missing index file -> exit 0, never denies.
    payload = {
        "event_type": "PreToolUse",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "git status"},
        },
        "conversationId": "conv-missing-idx",
    }
    rc, out = _invoke_main_inproc(
        monkeypatch, capsys, json.dumps(payload), ["--event", "pre"], ops_dir
    )
    assert rc == 0
    assert "deny" not in out.lower()
    assert json.loads(out) == {}


def test_pre_tool_use_latency_budget_inproc_and_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / ".ops"
    _seed_v2_scars_index(ops_dir)

    payload = {
        "event_type": "PreToolUse",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "pytest tests/test_perf.py -q"},
        },
        "conversationId": "conv-perf-warm",
    }
    raw = json.dumps(payload)

    # Warm call.
    rc, _ = _invoke_main_inproc(monkeypatch, capsys, raw, ["--event", "pre"], ops_dir)
    assert rc == 0

    # Timed in-process call (<25ms budget).
    t0 = time.perf_counter()
    rc, out = _invoke_main_inproc(monkeypatch, capsys, raw, ["--event", "pre"], ops_dir)
    elapsed_inproc_ms = (time.perf_counter() - t0) * 1000.0
    assert rc == 0
    assert json.loads(out) == {}
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert elapsed_inproc_ms < 25.0, f"In-process PreToolUse took {elapsed_inproc_ms:.2f}ms (>25ms)"

    # Timed subprocess call (generous CI margin for Windows Python startup under load).
    sub_payload = dict(payload, conversationId="conv-perf-sub")
    proc, elapsed_sub_ms = _run_hook_subprocess(
        json.dumps(sub_payload), ["--event", "pre"], ops_dir
    )
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert isinstance(data, dict)
    assert "deny" not in proc.stdout.lower()
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert elapsed_sub_ms < 3000.0, f"Subprocess PreToolUse took {elapsed_sub_ms:.2f}ms (>3000ms)"
