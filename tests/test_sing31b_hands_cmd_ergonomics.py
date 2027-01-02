"""Adversarial & ergonomic tests for SING-31B (#9832): hands_cmd strangler & pre-flight errors."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.commands import get_command_spec, hands_cmd
from fractalpus.commands.hands_cells import preflight_errors


def _build_parser(command_name: str = "hands") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    hands_cmd._register_hands_subparser(sub, command_name=command_name)
    return parser


def test_hands_cmd_strangler_loc_ceiling() -> None:
    hands_cmd_path = Path(hands_cmd.__file__).resolve()
    line_count = len(hands_cmd_path.read_text(encoding="utf-8").splitlines())
    assert line_count <= 900, f"hands_cmd.py exceeded 900 LOC ceiling: {line_count}"


def test_cold_isolated_import_no_circular_errors() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-I", "-c", "import fractalpus.commands.hands_cmd"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={"PYTHONPATH": str(repo_root)},
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "Traceback" not in proc.stderr


def test_all_backward_compat_exports_and_subcommands_present() -> None:
    for symbol in hands_cmd.BACKWARD_COMPAT_EXPORTS:
        assert hasattr(hands_cmd, symbol), f"Missing backward-compat export: {symbol}"

    spec = get_command_spec("hands")
    assert spec is not None
    assert spec.handler is hands_cmd.cmd_hands

    parser = _build_parser("hands")
    hands_action = next(
        a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
    )
    hands_parser = hands_action.choices["hands"]
    sub_action = next(
        a for a in hands_parser._actions if isinstance(a, argparse._SubParsersAction)
    )
    expected_subcommands = {
        "status",
        "desktop",
        "act",
        "windows",
        "capture",
        "browse",
        "attach",
        "policy",
        "chaos-probes",
        "facade",
        "backends",
        "seats",
        "spine",
        "topology",
        "probe",
        "operator",
        "replay",
        "auth",
        "kill-switch",
        "visual-qa",
        "find",
        "index",
        "pool",
        "dispatch",
        "hunt",
        "counterfactual",
        "ab-diff",
        "validate-trace",
        "scout",
        "defect",
        "visual-gate",
        "cdp",
        "modality",
        "review-ux",
        "check-frames",
        "compare",
        "digest",
    }
    missing = expected_subcommands - set(sub_action.choices.keys())
    assert not missing, f"Missing hands subcommands: {sorted(missing)}"


@pytest.mark.parametrize(
    ("exc", "expected_category", "expected_hint_token"),
    [
        (PermissionError("Access is denied for UIAutomation"), "missing_permissions", "permissions"),
        (RuntimeError("No display found: WAYLAND_DISPLAY and DISPLAY are unset"), "unavailable_display", "DISPLAY"),
        (RuntimeError("Target window not found for hwnd 0x9999"), "missing_target", "windows"),
    ],
)
def test_preflight_failures_emit_actionable_remediation_without_tracebacks(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    exc: Exception,
    expected_category: str,
    expected_hint_token: str,
) -> None:
    def _boom(**_kwargs: Any) -> dict[str, Any]:
        raise exc

    fake_bootstrap = SimpleNamespace(capture_desktop_surface=_boom)
    monkeypatch.setattr(hands_cmd, "_load_autonomic_bootstrap", lambda: fake_bootstrap)

    parser = _build_parser("hands")
    args_json = parser.parse_args(
        ["hands", "capture", "--hwnd", "0x9999", "--repo", str(tmp_path), "--json"]
    )
    rc_json = hands_cmd.cmd_hands(args_json)
    captured_json = capsys.readouterr()
    assert rc_json != 0
    assert "Traceback (most recent call last):" not in captured_json.out
    assert "Traceback (most recent call last):" not in captured_json.err
    payload = json.loads(captured_json.out)
    assert payload["ok"] is False
    assert payload["category"] == expected_category
    assert payload["remediation_hint"]
    assert expected_hint_token.lower() in payload["remediation_hint"].lower()

    args_human = parser.parse_args(
        ["hands", "capture", "--hwnd", "0x9999", "--repo", str(tmp_path)]
    )
    rc_human = hands_cmd.cmd_hands(args_human)
    captured_human = capsys.readouterr()
    assert rc_human != 0
    assert "Traceback (most recent call last):" not in captured_human.out
    assert "Traceback (most recent call last):" not in captured_human.err
    assert "remediation:" in captured_human.err.lower()
    assert expected_hint_token.lower() in captured_human.err.lower()


def test_preflight_failure_receipt_from_bootstrap_is_enriched_with_remediation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    fake_bootstrap = SimpleNamespace(
        capture_desktop_surface=lambda **_kw: {
            "ok": False,
            "captured": False,
            "error": "monitor not found in headless session",
        }
    )
    monkeypatch.setattr(hands_cmd, "_load_autonomic_bootstrap", lambda: fake_bootstrap)

    parser = _build_parser("hands")
    args_json = parser.parse_args(["hands", "capture", "--repo", str(tmp_path), "--json"])
    rc_json = hands_cmd.cmd_hands(args_json)
    out = capsys.readouterr()
    assert rc_json == 1
    data = json.loads(out.out)
    assert data["ok"] is False
    assert data["error_category"] == "unavailable_display"
    assert "display" in data["remediation_hint"].lower()

    args_human = parser.parse_args(["hands", "capture", "--repo", str(tmp_path)])
    rc_human = hands_cmd.cmd_hands(args_human)
    out_human = capsys.readouterr()
    assert rc_human == 1
    assert "remediation:" in out_human.err.lower()
    assert "Traceback" not in out_human.err


def test_traceback_text_is_stripped_in_preflight_formatter() -> None:
    raw = (
        "Traceback (most recent call last):\n"
        "  File 'demo.py', line 1, in <module>\n"
        "PermissionError: Screen Recording permission denied\n"
    )
    payload = preflight_errors.format_preflight_error_payload("capture", raw)
    assert payload["ok"] is False
    assert "Traceback" not in payload["error"]
    assert payload["category"] == "missing_permissions"
    assert "permissions" in payload["remediation_hint"].lower()
