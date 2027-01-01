"""Behavioral acceptance & adversarial tests for the canonical 5-harness hook compiler."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.harness_cmd import cmd_harness, register_parser
from fractalpus.native_cutover.harness_hook_compiler import (
    SUPPORTED_TARGETS,
    TARGET_RELATIVE_PATHS,
    HookSpecError,
    compile_all_harnesses,
    default_canonical_spec,
    sync_harnesses,
)


def _run_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    register_parser(sub)
    args = parser.parse_args(argv)
    return int(cmd_harness(args))


def test_compile_all_harnesses_produces_valid_json_for_all_5_targets() -> None:
    spec = default_canonical_spec()
    compiled = compile_all_harnesses(spec)
    for target in SUPPORTED_TARGETS:
        assert target in compiled
        payload = compiled[target]
        encoded = json.dumps(payload)
        decoded = json.loads(encoded)
        assert isinstance(decoded, dict), target
        assert decoded.get("hooks"), target


def test_harness_command_auto_discovered_via_commands_registry() -> None:
    specs = discover_commands()
    assert "harness" in specs


def test_non_destructive_merge_preserves_user_settings_and_writes_bak(tmp_path: Path) -> None:
    claude_path = tmp_path / TARGET_RELATIVE_PATHS["claude-code"]
    claude_path.parent.mkdir(parents=True, exist_ok=True)
    claude_path.write_text(
        json.dumps({"permissions": {"allow": ["Bash(pytest *)"]}, "theme": "dark"}, indent=2) + "\n",
        encoding="utf-8",
    )

    gemini_path = tmp_path / TARGET_RELATIVE_PATHS["gemini-cli"]
    gemini_path.parent.mkdir(parents=True, exist_ok=True)
    gemini_path.write_text(
        json.dumps({"selectedAuthType": "oauth-personal"}, indent=2) + "\n",
        encoding="utf-8",
    )

    report = sync_harnesses(
        default_canonical_spec(),
        tmp_path,
        targets=("claude-code", "gemini-cli"),
    )
    assert report.ok is True
    assert set(report.written) == {"claude-code", "gemini-cli"}
    assert len(report.backups) == 2

    merged_claude = json.loads(claude_path.read_text(encoding="utf-8"))
    assert merged_claude["permissions"] == {"allow": ["Bash(pytest *)"]}
    assert merged_claude["theme"] == "dark"
    assert "hooks" in merged_claude
    assert (claude_path.with_name(f"{claude_path.name}.bak")).exists()

    merged_gemini = json.loads(gemini_path.read_text(encoding="utf-8"))
    assert merged_gemini["selectedAuthType"] == "oauth-personal"
    assert "hooks" in merged_gemini
    assert (gemini_path.with_name(f"{gemini_path.name}.bak")).exists()


def test_cli_sync_all_and_byte_exact_check_drift_detection(tmp_path: Path) -> None:
    rc_sync = _run_cli(["harness", "sync", "--output-dir", str(tmp_path), "--all"])
    assert rc_sync == 0
    for rel_path in TARGET_RELATIVE_PATHS.values():
        assert (tmp_path / rel_path).is_file()

    rc_check_ok = _run_cli(["harness", "sync", "--output-dir", str(tmp_path), "--all", "--check"])
    assert rc_check_ok == 0

    # Mutate a single byte in one target file and confirm --check fails closed.
    cursor_path = tmp_path / TARGET_RELATIVE_PATHS["cursor"]
    original = cursor_path.read_bytes()
    cursor_path.write_bytes(original + b" ")
    rc_check_drift = _run_cli(["harness", "sync", "--output-dir", str(tmp_path), "--all", "--check"])
    assert rc_check_drift != 0


def test_invalid_target_and_invalid_spec_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(HookSpecError):
        compile_all_harnesses(default_canonical_spec(), targets=("unknown-harness",))

    rc_bad_target = _run_cli(
        ["harness", "sync", "--output-dir", str(tmp_path), "--targets", "unknown-harness"]
    )
    assert rc_bad_target != 0

    bad_spec = tmp_path / "bad.spec.json"
    bad_spec.write_text(json.dumps({"schema_version": "1.0"}), encoding="utf-8")
    rc_bad_spec = _run_cli(
        ["harness", "sync", "--output-dir", str(tmp_path), "--spec", str(bad_spec)]
    )
    assert rc_bad_spec != 0
