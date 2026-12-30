"""Behavioral tests for Canon Law 1 runtime auditor and CLI command cell."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands, register_all_commands
from fractalpus.commands.gh_canon_audit_cmd import (
    COMMAND_SPEC,
    cmd_gh_canon_audit,
    register_parser,
)
from fractalpus.ghost_hands.canon_law_runtime_auditor import (
    INPUT_PURITY_EXIT_CODE,
    CanonLawAuditChain,
    CanonLawAuditReceipt,
    CanonLawExecutionGuard,
    CanonLawViolation,
    CanonLawViolationError,
    ProcessNode,
    audit_action_envelope,
    audit_command_line,
    audit_process_tree,
    audit_trace_bundle,
    redact_secrets,
    run_audited_subprocess,
    verify_receipt_chain,
)

# ---------------------------------------------------------------------------
# 1. Exhaustive fail-closed detection of banned hollowing vectors & redaction
# ---------------------------------------------------------------------------

BANNED_COMMAND_CASES: list[tuple[str, str]] = [
    ("blender --background scene.blend", "SHORTCUT_BLENDER_BG"),
    ("blender -b scene.blend", "SHORTCUT_BLENDER_BG"),
    ("blender --python script.py", "SHORTCUT_BLENDER_PY"),
    ("python -c \"import bpy\"", "SHORTCUT_BPY_IMPORT"),
    ("python -c \"bpy.ops.mesh.primitive_cube_add()\"", "SHORTCUT_BPY_OPS"),
    ("fluidsynth -ni soundfont.sf2 song.mid", "SHORTCUT_FLUIDSYNTH"),
    ("reaper -renderproject session.rpp", "SHORTCUT_REAPER_RENDER"),
    ("daw_runner -renderproject out.rpp", "SHORTCUT_REAPER_RENDER"),
    ("curl https://example.com/api/state", "SHORTCUT_HTTP_API"),
    ("python -c \"import urllib.request\"", "SHORTCUT_HTTP_API"),
    ("wget https://example.com/payload", "SHORTCUT_HTTP_API"),
    ("python -c \"requests.get('https://example.com')\"", "SHORTCUT_HTTP_API"),
    ("python -c \"requests.post('https://example.com')\"", "SHORTCUT_HTTP_API"),
    ("python -c \"import httpx\"", "SHORTCUT_HTTP_API"),
    ("powershell -Command Invoke-WebRequest https://example.com", "SHORTCUT_HTTP_API"),
    ("cdp Runtime.evaluate document.title", "SHORTCUT_CDP_EVAL"),
    ("node -e \"Page.addScriptToEvaluateOnNewDocument()\"", "SHORTCUT_CDP_INJECT"),
    ("runner page.evaluate('1+1')", "SHORTCUT_CDP_EVAL"),
    ("runner cdp_evaluate('1+1')", "SHORTCUT_CDP_EVAL"),
    ("inject WM_SETTEXT target", "SHORTCUT_WIN_MSG"),
    ("ctypes.windll.user32.SendMessage(hwnd, 12, 0, 0)", "SHORTCUT_WIN_MSG"),
    ("ctypes.windll.user32.SendMessageW(hwnd, 12, 0, 0)", "SHORTCUT_WIN_MSG"),
    ("ctypes.windll.user32.PostMessage(hwnd, 12, 0, 0)", "SHORTCUT_WIN_MSG"),
    ("ctypes.windll.user32.PostMessageW(hwnd, 12, 0, 0)", "SHORTCUT_WIN_MSG"),
    ("python -c \"from pythonosc import udp_client\"", "SHORTCUT_OSC_RPC"),
    ("sendosc osc://127.0.0.1:9000/track/1", "SHORTCUT_OSC_RPC"),
    ("python -c \"import xmlrpc.client\"", "SHORTCUT_OSC_RPC"),
    ("python -c \"import jsonrpc\"", "SHORTCUT_OSC_RPC"),
]


@pytest.mark.parametrize(("command", "expected_code"), BANNED_COMMAND_CASES)
def test_audit_command_line_rejects_every_banned_vector(
    command: str, expected_code: str
) -> None:
    receipt = audit_command_line(command)
    assert isinstance(receipt, CanonLawAuditReceipt)
    assert receipt.ok is False
    assert receipt.exit_code == INPUT_PURITY_EXIT_CODE == 3
    codes = {v.code for v in receipt.violations}
    assert expected_code in codes, f"Expected {expected_code} in {codes} for {command!r}"


@pytest.mark.parametrize(("command", "expected_code"), BANNED_COMMAND_CASES)
def test_audit_action_envelope_rejects_every_banned_vector(
    command: str, expected_code: str
) -> None:
    envelope = {
        "backend": "sendinput",
        "action": "mouse_click",
        "command": command,
    }
    receipt = audit_action_envelope(envelope)
    assert receipt.ok is False
    assert receipt.exit_code == 3
    codes = {v.code for v in receipt.violations}
    assert expected_code in codes, f"Expected {expected_code} in {codes} for {command!r}"


def test_secret_redaction_in_violations_and_helper() -> None:
    fake_openai_key = "sk-" + "1234567890" + "abcdefghijklmnop"
    raw = (
        "curl --token super_secret_tok_123 --api-key key_abc_999 "
        "-H 'Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig' "
        f"SECRET=top_secret_val {fake_openai_key} https://example.com"
    )
    redacted = redact_secrets(raw)
    for leak in (
        "super_secret_tok_123",
        "key_abc_999",
        "eyJhbGciOiJIUzI1NiJ9.payload.sig",
        "top_secret_val",
        fake_openai_key,
    ):
        assert leak not in redacted, f"Secret leaked in redact_secrets: {leak}"

    receipt = audit_command_line(raw)
    assert receipt.ok is False
    assert receipt.exit_code == 3
    assert receipt.violations
    snippet = receipt.violations[0].redacted_snippet
    for leak in (
        "super_secret_tok_123",
        "key_abc_999",
        "eyJhbGciOiJIUzI1NiJ9.payload.sig",
        "top_secret_val",
        fake_openai_key,
    ):
        assert leak not in snippet, f"Secret leaked in redacted_snippet: {leak}"


# ---------------------------------------------------------------------------
# 2. Clean hardware-input envelopes & read-only perception vs banned backends
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("backend", "action"),
    [
        ("sendinput", "mouse_move"),
        ("xtest", "mouse_click"),
        ("uinput", "key_press"),
        ("cgevent", "mouse_move"),
        ("evdev", "key_press"),
    ],
)
def test_clean_hardware_envelopes_pass_exit_zero(backend: str, action: str) -> None:
    envelope = {
        "backend": backend,
        "action": action,
        "x": 120,
        "y": 240,
    }
    receipt = audit_action_envelope(envelope)
    assert receipt.ok is True
    assert receipt.exit_code == 0
    assert receipt.violations == ()


def test_benign_readonly_perception_envelope_passes() -> None:
    envelope = {
        "read_only": True,
        "source": "uia_vision",
        "note": "Read bounding boxes from accessibility tree",
    }
    receipt = audit_action_envelope(envelope)
    assert receipt.ok is True
    assert receipt.exit_code == 0
    assert receipt.violations == ()


@pytest.mark.parametrize("banned_backend", ["cdp", "mock", "osc", "bpy", "wm_settext"])
def test_banned_backends_fail_closed_exit_three(banned_backend: str) -> None:
    envelope = {
        "backend": banned_backend,
        "action": "mouse_click",
    }
    receipt = audit_action_envelope(envelope)
    assert receipt.ok is False
    assert receipt.exit_code == 3
    assert len(receipt.violations) >= 1


# ---------------------------------------------------------------------------
# 3. Live subprocess / process-tree auditing & execution guard
# ---------------------------------------------------------------------------


def test_live_clean_process_tree_audit() -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        receipt = audit_process_tree(proc.pid)
        assert receipt.ok is True
        assert receipt.exit_code == 0
        assert receipt.verification_level == "live_verified"
        assert receipt.processes_audited >= 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_live_subprocess_catches_banned_cmdline_in_os_tree() -> None:
    _completed, receipt = run_audited_subprocess(
        [
            sys.executable,
            "-c",
            "import time; x='blender --background'; time.sleep(60)",
        ],
        check_pre_dispatch=False,
        timeout=30,
    )
    assert receipt.ok is False
    assert receipt.exit_code == 3
    assert receipt.verification_level == "live_verified"
    codes = {v.code for v in receipt.violations}
    assert "SHORTCUT_BLENDER_BG" in codes


def test_canon_law_execution_guard_clean_and_raising() -> None:
    clean_nodes = [
        ProcessNode(pid=10, ppid=1, name="app.exe", cmdline="app.exe --gui"),
    ]
    with CanonLawExecutionGuard(
        root_pid=10,
        process_provider=lambda: clean_nodes,
        raise_on_violation=True,
    ) as guard:
        r = guard.audit_command("echo hello")
        assert r.ok is True
    ok, errors = guard.chain.verify_chain()
    assert ok is True, errors
    assert len(guard.receipts) >= 2

    dirty_nodes = [
        ProcessNode(pid=20, ppid=1, name="python.exe", cmdline="blender --background x.blend"),
    ]
    with pytest.raises(CanonLawViolationError) as exc_info, CanonLawExecutionGuard(
        root_pid=20,
        process_provider=lambda: dirty_nodes,
        raise_on_violation=True,
    ):
        pass
    assert exc_info.value.exit_code == 3
    assert exc_info.value.receipt.ok is False


# ---------------------------------------------------------------------------
# 4. Cryptographic CanonLawAuditChain integrity & tamper detection
# ---------------------------------------------------------------------------


def test_audit_chain_and_trace_bundle_json_and_jsonl(tmp_path: Path) -> None:
    chain = CanonLawAuditChain()
    r1 = audit_command_line("echo clean-one")
    chain.append(r1)
    r2 = audit_action_envelope(
        {"backend": "sendinput", "action": "mouse_move", "x": 10, "y": 20},
        prev_hash=r1.chain_hash,
    )
    chain.append(r2)

    ok, errors = chain.verify_chain()
    assert ok is True, errors
    ok2, errors2 = verify_receipt_chain(chain.receipts)
    assert ok2 is True, errors2

    json_path = tmp_path / "trace.json"
    json_path.write_text(json.dumps(chain.to_list()), encoding="utf-8")
    bundle_json = audit_trace_bundle(json_path)
    assert bundle_json.ok is True
    assert bundle_json.exit_code == 0

    jsonl_path = tmp_path / "trace.jsonl"
    jsonl_path.write_text(chain.to_jsonl(), encoding="utf-8")
    bundle_jsonl = audit_trace_bundle(jsonl_path)
    assert bundle_jsonl.ok is True
    assert bundle_jsonl.exit_code == 0


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("ok", False),
        ("processes_audited", 999),
        ("mode", "tampered_mode"),
        (
            "violations",
            [
                CanonLawViolation(
                    code="SHORTCUT_BPY_IMPORT",
                    vector="bpy",
                    detail="injected",
                    redacted_snippet="import bpy",
                ).to_dict()
            ],
        ),
        ("chain_hash", "0" * 64),
    ],
)
def test_audit_chain_detects_field_tampering_and_reordering(
    tmp_path: Path, field: str, bad_value: object
) -> None:
    chain = CanonLawAuditChain()
    r1 = audit_command_line("echo step-1")
    chain.append(r1)
    r2 = audit_command_line("echo step-2", prev_hash=r1.chain_hash)
    chain.append(r2)

    tampered = chain.to_list()
    tampered[0][field] = bad_value
    ok, errors = verify_receipt_chain(tampered)
    assert ok is False
    assert errors

    tampered_path = tmp_path / "tampered.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    receipt = audit_trace_bundle(tampered_path)
    assert receipt.ok is False
    assert receipt.exit_code == 3

    reordered = list(reversed(chain.to_list()))
    ok_reorder, errors_reorder = verify_receipt_chain(reordered)
    assert ok_reorder is False
    assert errors_reorder


# ---------------------------------------------------------------------------
# 5. Unbounded large process tree audit (>500 nodes, zero invented caps)
# ---------------------------------------------------------------------------


def test_large_process_tree_600_nodes_catches_violation_at_leaf() -> None:
    nodes: list[ProcessNode] = []
    for i in range(600):
        pid = 1000 + i
        ppid = 1 if i == 0 else 1000 + ((i - 1) // 2)
        cmdline = (
            "reaper -renderproject secret.rpp"
            if i == 599
            else f"worker.exe --id {i}"
        )
        nodes.append(ProcessNode(pid=pid, ppid=ppid, name="worker.exe", cmdline=cmdline))

    receipt = audit_process_tree(1000, process_provider=lambda: nodes)
    assert receipt.processes_audited == 600
    assert receipt.ok is False
    assert receipt.exit_code == 3
    codes = {v.code for v in receipt.violations}
    assert "SHORTCUT_REAPER_RENDER" in codes


# ---------------------------------------------------------------------------
# 6. Live CLI command cell invocation
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    register_parser(subparsers)
    return parser


def test_cli_command_spec_and_modes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert COMMAND_SPEC.name == "gh-canon-audit"
    assert COMMAND_SPEC.group == "ghost-hands"

    parser = _build_parser()

    # Missing mode -> fail closed exit 3
    args_empty = parser.parse_args(["gh-canon-audit", "--json"])
    assert cmd_gh_canon_audit(args_empty) == 3
    capsys.readouterr()

    # --command clean -> exit 0
    args_clean_cmd = parser.parse_args(["gh-canon-audit", "--command", "echo ok", "--json"])
    assert cmd_gh_canon_audit(args_clean_cmd) == 0
    out_clean = json.loads(capsys.readouterr().out)
    assert out_clean["ok"] is True
    assert out_clean["exit_code"] == 0

    # --command banned -> exit 3
    args_bad_cmd = parser.parse_args(
        ["gh-canon-audit", "--command", "fluidsynth a.sf2 b.mid", "--json"]
    )
    assert cmd_gh_canon_audit(args_bad_cmd) == 3
    out_bad = json.loads(capsys.readouterr().out)
    assert out_bad["ok"] is False
    assert out_bad["exit_code"] == 3

    # --envelope clean -> exit 0
    env_path = tmp_path / "env.json"
    env_path.write_text(
        json.dumps({"backend": "sendinput", "action": "mouse_click"}),
        encoding="utf-8",
    )
    args_env = parser.parse_args(["gh-canon-audit", "--envelope", str(env_path), "--json"])
    assert cmd_gh_canon_audit(args_env) == 0
    capsys.readouterr()

    # --self-tree -> exit 0
    args_self = parser.parse_args(["gh-canon-audit", "--self-tree", "--json"])
    assert cmd_gh_canon_audit(args_self) == 0
    out_self = json.loads(capsys.readouterr().out)
    assert out_self["ok"] is True
    assert out_self["processes_audited"] >= 1

    # --trace clean -> exit 0
    chain = CanonLawAuditChain()
    chain.append(audit_command_line("echo trace-ok"))
    trace_path = tmp_path / "trace.jsonl"
    trace_path.write_text(chain.to_jsonl(), encoding="utf-8")
    args_trace = parser.parse_args(["gh-canon-audit", "--trace", str(trace_path), "--json"])
    assert cmd_gh_canon_audit(args_trace) == 0
    out_trace = json.loads(capsys.readouterr().out)
    assert out_trace["ok"] is True


def test_live_commands_registry_discovers_and_executes_gh_canon_audit(
    capsys: pytest.CaptureFixture[str],
) -> None:
    discovered = discover_commands()
    assert "gh-canon-audit" in discovered

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    registered = register_all_commands(subparsers)
    assert "gh-canon-audit" in registered

    args_clean = parser.parse_args(
        ["gh-canon-audit", "--command", "echo live-entrypoint-ok", "--json"]
    )
    assert args_clean.func(args_clean) == 0
    out_clean = json.loads(capsys.readouterr().out)
    assert out_clean["ok"] is True
    assert out_clean["exit_code"] == 0

    args_banned = parser.parse_args(
        ["gh-canon-audit", "--command", "blender --background scene.blend", "--json"]
    )
    assert args_banned.func(args_banned) == 3
    out_banned = json.loads(capsys.readouterr().out)
    assert out_banned["ok"] is False
    assert out_banned["exit_code"] == 3
    violation_codes = {v["code"] for v in out_banned["violations"]}
    assert "SHORTCUT_BLENDER_BG" in violation_codes
