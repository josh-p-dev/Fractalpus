"""Unmocked integration tests for ``fractalpus frontier-pcc`` CLI and F3 wiring.

Covers:
1. Cellular auto-discovery of ``frontier-pcc`` with zero discovery errors.
2. Live ``frontier-pcc status --json`` organ and consumer wiring checks.
3. Live ``frontier-pcc verify`` built-in self-verification crucible.
4. Full file pipeline: ``ach-synth`` -> ``compile-pcc`` -> ``verify --envelope``.
5. 1-byte TOCTOU tamper rejection against a compiled PCC envelope.
6. Effect-escape rejection (undeclared ``subprocess``) during ``compile-pcc``.
7. Standardized exit code ``2`` for invalid CLI inputs.
8. Strict Borax stub audit gate on ``fractalpus/commands/frontier_pcc_cmd.py``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from fractalpus.commands import (
    CommandSpec,
    discover_commands,
    get_command_spec,
    get_discovery_errors,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

_BOUNDARY_VALIDATOR_SOURCE = '''"""Pure-Python boundary validator for Frontier F3 CLI integration tests."""


def clamp_window(value: int, low: int = 0, high: int = 100) -> int:
    """Clamp value into the closed interval [low, high]."""
    if low > high:
        raise ValueError("low must not exceed high")
    return max(low, min(high, value))


def next_budget_step(current: int, limit: int = 10) -> int:
    """Advance a counter by one while remaining strictly below limit."""
    if current < 0:
        raise ValueError("current must be non-negative")
    if limit <= 0:
        raise ValueError("limit must be positive")
    candidate = current + 1
    if candidate > limit:
        return limit - 1
    return candidate


def is_within_bounds(score: int, min_score: int = 5, is_active: bool = True) -> bool:
    """Fail-closed admission check requiring active state and threshold."""
    if not is_active:
        return False
    if score < 0 or min_score < 0:
        return False
    if score >= min_score and is_active:
        return True
    return False
'''

_EFFECT_ESCAPE_SOURCE = '''"""Target module containing an undeclared subprocess effect."""

import subprocess


def run() -> object:
    return subprocess.run(["echo", "hi"], check=False)
'''


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-m", "fractalpus.cli", "frontier-pcc", *args]
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=dict(os.environ),
        capture_output=True,
        text=True,
        check=False,
    )


def _parse_json_stdout(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    raw = proc.stdout.strip()
    assert raw, f"Expected JSON stdout, got empty output (stderr={proc.stderr!r})"
    payload = json.loads(raw)
    assert isinstance(payload, dict), f"Expected JSON object, got {type(payload).__name__}"
    return payload


def _write_validator(tmp_path: Path) -> Path:
    target = tmp_path / "validator.py"
    target.write_text(_BOUNDARY_VALIDATOR_SOURCE, encoding="utf-8")
    return target


def test_cellular_auto_discovery() -> None:
    registry = discover_commands(reload=True)
    errors = get_discovery_errors()
    assert errors == [], f"Unexpected discovery errors: {errors!r}"
    assert "frontier-pcc" in registry

    spec = get_command_spec("frontier-pcc")
    assert isinstance(spec, CommandSpec)
    assert spec.name == "frontier-pcc"
    assert spec.register_parser is not None
    assert spec.handler is not None


def test_cli_status_reports_organs_and_consumer_wiring() -> None:
    proc = _run_cli("status", "--json")
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = _parse_json_stdout(proc)
    serialized = json.dumps(payload)

    assert "ach_mutation_synthesizer" in serialized
    assert "proof_carrying_smartscript" in serialized
    assert "CHECKER_VERSION" in serialized
    assert "S0_CONTRACT_IR_SCHEMA" in serialized
    assert "SCHEMA_VERSION" in serialized

    for consumer in ("runner", "theater_to_pbt_rewriter", "patch_tournament"):
        assert consumer in serialized, f"Missing consumer wiring {consumer!r} in status output"


def test_cli_verify_self_verify_crucible() -> None:
    proc = _run_cli(
        "verify",
        "--strict-binding",
        "--no-cache",
        "--json",
        "--fail-on-violation",
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = _parse_json_stdout(proc)

    assert payload["ok"] is True
    assert payload["mode"] == "self_verify_crucible"
    assert payload["positive_probe"]["valid"] is True
    assert payload["negative_probes"]["tamper_1byte"]["rejected"] is True
    assert payload["negative_probes"]["effect_escape_subprocess"]["rejected"] is True
    assert payload["ach_witness"]
    assert payload["binding_hash"]
    assert payload["canonical_ir_sha256"]
    assert payload["activation_recorded"] is True


def test_full_file_pipeline_and_tamper_rejection(tmp_path: Path) -> None:
    target = _write_validator(tmp_path)
    ach_out = tmp_path / "ach.json"
    env_out = tmp_path / "env.json"

    ach_proc = _run_cli("ach-synth", "--target", str(target), "--out", str(ach_out), "--json")
    assert ach_proc.returncode == 0, f"stderr={ach_proc.stderr!r} stdout={ach_proc.stdout!r}"
    ach_payload = _parse_json_stdout(ach_proc)
    assert ach_payload["ok"] is True
    assert ach_out.is_file()
    ach_file_payload = json.loads(ach_out.read_text(encoding="utf-8"))
    assert ach_file_payload["ok"] is True

    compile_proc = _run_cli("compile-pcc", "--target", str(target), "--out", str(env_out), "--json")
    assert compile_proc.returncode == 0, (
        f"stderr={compile_proc.stderr!r} stdout={compile_proc.stdout!r}"
    )
    compile_payload = _parse_json_stdout(compile_proc)
    assert compile_payload["ok"] is True
    assert env_out.is_file()
    env_file_payload = json.loads(env_out.read_text(encoding="utf-8"))
    assert isinstance(env_file_payload, dict)

    verify_proc = _run_cli(
        "verify",
        "--envelope",
        str(env_out),
        "--target",
        str(target),
        "--strict-binding",
        "--no-cache",
        "--json",
        "--fail-on-violation",
    )
    assert verify_proc.returncode == 0, (
        f"stderr={verify_proc.stderr!r} stdout={verify_proc.stdout!r}"
    )
    verify_payload = _parse_json_stdout(verify_proc)
    assert verify_payload["ok"] is True
    assert verify_payload["mode"] == "envelope_verify"
    assert verify_payload["verification"]["valid"] is True

    # 1-byte TOCTOU tamper test: flip a single byte in the validator source.
    original_bytes = target.read_bytes()
    needle = b"100"
    idx = original_bytes.index(needle)
    tampered_bytes = original_bytes[: idx + 2] + b"1" + original_bytes[idx + 3 :]
    assert len(tampered_bytes) == len(original_bytes)
    assert tampered_bytes != original_bytes
    target.write_bytes(tampered_bytes)

    tamper_proc = _run_cli(
        "verify",
        "--envelope",
        str(env_out),
        "--target",
        str(target),
        "--no-cache",
        "--json",
        "--fail-on-violation",
    )
    assert tamper_proc.returncode == 1, (
        f"Expected exit 1 on tampered target, got {tamper_proc.returncode}; "
        f"stdout={tamper_proc.stdout!r} stderr={tamper_proc.stderr!r}"
    )
    tamper_payload = _parse_json_stdout(tamper_proc)
    assert tamper_payload["ok"] is False


def test_compile_pcc_rejects_effect_escape(tmp_path: Path) -> None:
    bad_target = tmp_path / "bad.py"
    bad_target.write_text(_EFFECT_ESCAPE_SOURCE, encoding="utf-8")

    proc = _run_cli("compile-pcc", "--target", str(bad_target), "--json")
    assert proc.returncode == 1, (
        f"Expected exit 1 for effect escape, got {proc.returncode}; "
        f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )
    payload = _parse_json_stdout(proc)
    assert payload["ok"] is False


def test_invalid_inputs_exit_code_2(tmp_path: Path) -> None:
    missing_target = tmp_path / "does_not_exist.py"
    syntax_error_target = tmp_path / "syntax_error.py"
    syntax_error_target.write_text("def broken(:\n    return 1\n", encoding="utf-8")
    missing_envelope = tmp_path / "missing_env.json"
    malformed_envelope = tmp_path / "malformed_env.json"
    malformed_envelope.write_text("{not valid json", encoding="utf-8")

    cases = [
        ("ach-synth", "--target", str(missing_target), "--json"),
        ("compile-pcc", "--target", str(missing_target), "--json"),
        ("ach-synth", "--target", str(syntax_error_target), "--json"),
        ("verify", "--envelope", str(missing_envelope), "--json"),
        ("verify", "--envelope", str(malformed_envelope), "--json"),
    ]
    for args in cases:
        proc = _run_cli(*args)
        assert proc.returncode == 2, (
            f"Expected exit 2 for {args}, got {proc.returncode}; "
            f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
        )


def test_borax_stub_audit_clean() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "scripts/borax_stub_audit.py",
            "--repo-root",
            str(REPO_ROOT),
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=dict(os.environ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Stub audit failed (rc={proc.returncode}): "
        f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )
    report = json.loads(proc.stdout)
    target_rel = "fractalpus/commands/frontier_pcc_cmd.py"
    target_alarms = [
        alarm
        for alarm in report.get("alarms", [])
        if str(alarm.get("path", "")).replace("\\", "/").endswith(target_rel)
    ]
    assert target_alarms == [], f"Unexpected stub audit alarms for {target_rel}: {target_alarms!r}"
