"""Unit tests for the zero-Python direct-native hook bench & crucible (#7083)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.commands import hook_bench_cmd
from fractalpus.hooks_bench import native_hook_crucible as crucible


def test_hook_events_cover_all_five_events() -> None:
    assert crucible.HOOK_EVENTS == (
        "PreToolUse",
        "PostToolUse",
        "PreInvocation",
        "SessionStart",
        "Stop",
    )
    assert crucible.EVENT_TO_NATIVE_SUBCMD["Stop"] == "stop"
    for event_name in crucible.HOOK_EVENTS:
        assert event_name in crucible.EVENT_TO_NATIVE_SUBCMD
        payload = crucible.build_hook_event_payload(event_name)
        assert payload["hook_event_name"] == event_name


def test_default_sla_constants_preserved() -> None:
    assert crucible.DEFAULT_SLA_MS == 2.0
    assert crucible.DEFAULT_DIRECT_BINARY_SLA_MS == 10.0


def test_audit_hooks_json_clean_direct_native(tmp_path: Path) -> None:
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [{"hooks": [{"command": "fractalpus-nativew.exe hooks pre-tool-use"}]}],
                    "Stop": [{"hooks": [{"command": "/usr/local/bin/fractalpus-native hooks stop"}]}],
                }
            }
        ),
        encoding="utf-8",
    )
    result = crucible.audit_hooks_json_zero_python(hooks_file)
    assert result["passed"] is True
    assert result["status"] == "pass"
    assert result["total_commands"] == 2
    assert result["python_wrapper_count"] == 0
    assert result["violations"] == []


@pytest.mark.parametrize(
    "bad_cmd",
    [
        "python -B -c \"import hooks.stop\"",
        "python3 hooks/pre_tool_use.py",
        "C:\\Python311\\python.exe hooks/session_start.py",
    ],
)
def test_audit_hooks_json_detects_python_wrappers(tmp_path: Path, bad_cmd: str) -> None:
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text(
        json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"command": bad_cmd}]}]}}),
        encoding="utf-8",
    )
    result = crucible.audit_hooks_json_zero_python(hooks_file)
    assert result["passed"] is False
    assert result["status"] == "fail"
    assert result["python_wrapper_count"] == 1


def test_validate_protojson_stdout() -> None:
    ok = crucible.validate_protojson_stdout(b'{"continue": true}\n', 0)
    assert ok["valid"] is True
    assert ok["parsed"] == {"continue": True}

    bad_rc = crucible.validate_protojson_stdout(b"{}", 1)
    assert bad_rc["valid"] is False
    assert bad_rc["error"] == "exit_1"

    empty = crucible.validate_protojson_stdout(b"   ", 0)
    assert empty["valid"] is False
    assert empty["error"] == "empty_stdout"

    invalid = crucible.validate_protojson_stdout(b"not-json", 0)
    assert invalid["valid"] is False
    assert "invalid_json" in invalid["error"]

    non_obj = crucible.validate_protojson_stdout(b"[1, 2, 3]", 0)
    assert non_obj["valid"] is False
    assert "expected_json_object" in non_obj["error"]


def test_run_audit_reports_unavailable_honestly(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist-native"
    report = crucible.run_zero_python_native_hook_audit(
        repo_root=tmp_path,
        iterations=2,
        native_bin=missing,
    )
    assert report["status"] == "unavailable"
    assert report["sla_passed"] is None
    assert report["aggregate"]["samples"] == 0
    assert report["aggregate"]["p95_ms"] is None
    assert set(crucible.HOOK_EVENTS).issubset(report["events"])


def test_run_audit_pass_and_sla_fail(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fractalpus-native"
    fake_bin.write_bytes(b"")

    ok_proc = subprocess.CompletedProcess(
        args=[str(fake_bin)],
        returncode=0,
        stdout=b'{"ok": true}\n',
        stderr=b"",
    )
    with patch.object(crucible.subprocess, "run", return_value=ok_proc):
        passed = crucible.run_zero_python_native_hook_audit(
            repo_root=tmp_path,
            iterations=2,
            p95_sla_ms=1000.0,
            native_bin=fake_bin,
        )
    assert passed["status"] == "pass"
    assert passed["sla_passed"] is True
    assert all(ev["protojson_valid"] is True for ev in passed["events"].values())

    with patch.object(crucible.subprocess, "run", return_value=ok_proc):
        failed = crucible.run_zero_python_native_hook_audit(
            repo_root=tmp_path,
            iterations=2,
            p95_sla_ms=0.000001,
            native_bin=fake_bin,
        )
    assert failed["status"] == "fail"
    assert failed["sla_passed"] is False


def test_discover_native_binary_prefers_windows_gui_shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crucible.sys, "platform", "win32")
    monkeypatch.setattr(crucible.shutil, "which", lambda _name: None)
    monkeypatch.setattr(crucible.Path, "home", lambda: tmp_path / "empty_home")

    release_dir = tmp_path / "fractalpus-native" / "target" / "release"
    release_dir.mkdir(parents=True)
    cli_bin = release_dir / "fractalpus-native.exe"
    gui_bin = release_dir / "fractalpus-nativew.exe"
    cli_bin.write_bytes(b"")
    gui_bin.write_bytes(b"")

    found = crucible.discover_native_binary(repo_root=tmp_path)
    assert found == gui_bin.resolve()


def test_cli_hook_bench_audit_exit_code_2_when_unavailable(tmp_path: Path) -> None:
    missing = tmp_path / "missing-native"
    rc = hook_bench_cmd.main(
        [
            "audit",
            "--repo",
            str(tmp_path),
            "--native-bin",
            str(missing),
            "--iterations",
            "1",
            "--json",
        ]
    )
    assert rc == 2
