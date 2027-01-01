"""Behavioral tests for GB-2 (#9076): native-shell hook probe and native PATH parity sync."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from fractalpus.upgrade_cells.local_main_sync import sync_native_binary_to_local_bin
from fractalpus.upgrade_cells.native_bin_parity import sha256_file
from fractalpus.upgrade_cells.native_path_parity import (
    default_native_binary_names,
    sync_native_binary_path_parity,
)
from fractalpus.vitals.census_hook_probe import (
    check_hooks_native_shell_execution,
    extract_pre_invocation_command,
    run_native_shell_command,
)
from fractalpus.vitals.live_reality_census import run_live_reality_census


def _write_hooks(repo_root: Path, payload: dict) -> Path:
    hooks_path = repo_root / "hooks.json"
    hooks_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return hooks_path


def _py_cmd(snippet: str) -> str:
    return f'"{sys.executable}" -c "{snippet}"'


def test_extract_pre_invocation_skips_disabled_section() -> None:
    data = {
        "disabled-hook": {
            "enabled": False,
            "PreInvocation": [{"type": "command", "command": "echo disabled"}],
        },
        "active-hook": {
            "enabled": True,
            "PreInvocation": [{"type": "command", "command": "echo active"}],
        },
    }
    assert extract_pre_invocation_command(data) == "echo active"


def test_extract_pre_invocation_supports_top_level_list() -> None:
    data = {
        "PreInvocation": [
            {"type": "other", "command": "ignored"},
            {"type": "command", "command": "echo top"},
        ]
    }
    assert extract_pre_invocation_command(data) == "echo top"


def test_hooks_probe_passes_valid_json_in_native_shell(tmp_path: Path) -> None:
    cmd = _py_cmd("import json, sys; d = json.loads(sys.stdin.read() or '{}'); print(json.dumps({'ok': True, 'in': d}))")
    _write_hooks(
        tmp_path,
        {
            "pre-inv": {
                "enabled": True,
                "PreInvocation": [{"type": "command", "command": cmd}],
            }
        },
    )

    result = check_hooks_native_shell_execution(tmp_path)
    assert result["id"] == "hooks_native_shell_execution"
    assert result["status"] == "pass"
    assert result["evidence"]["exit_code"] == 0
    assert result["evidence"]["valid_json"] is True
    assert result["evidence"]["shell"] == ("cmd.exe" if os.name == "nt" else "sh")


def test_hooks_probe_fails_on_nonzero_exit_with_diagnostics(tmp_path: Path) -> None:
    cmd = _py_cmd("import sys; sys.stderr.write('boom_err'); sys.exit(7)")
    _write_hooks(
        tmp_path,
        {"PreInvocation": [{"type": "command", "command": cmd}]},
    )

    result = check_hooks_native_shell_execution(tmp_path)
    assert result["status"] == "fail"
    assert result["evidence"]["exit_code"] == 7
    assert "7" in result["detail"]
    assert "boom_err" in result["detail"]


def test_hooks_probe_fails_on_non_json_stdout(tmp_path: Path) -> None:
    cmd = _py_cmd("print('not-json-output')")
    _write_hooks(
        tmp_path,
        {"PreInvocation": [{"type": "command", "command": cmd}]},
    )

    result = check_hooks_native_shell_execution(tmp_path)
    assert result["status"] == "fail"
    assert result["evidence"]["exit_code"] == 0
    assert result["evidence"]["valid_json"] is False
    assert "not valid JSON" in result["detail"]
    assert "not-json-output" in result["detail"]


def test_hooks_probe_fails_on_empty_stdout(tmp_path: Path) -> None:
    cmd = _py_cmd("pass")
    _write_hooks(
        tmp_path,
        {"PreInvocation": [{"type": "command", "command": cmd}]},
    )

    result = check_hooks_native_shell_execution(tmp_path)
    assert result["status"] == "fail"
    assert result["evidence"]["exit_code"] == 0
    assert "empty stdout" in result["detail"]


def test_hooks_probe_fails_on_posix_only_syntax_or_bad_command(tmp_path: Path) -> None:
    if os.name == "nt":
        # Exact POSIX-only command shape that previously broke Windows cmd.exe hooks.
        cmd = "command -v fractalpus-native >/dev/null 2>&1 && exec fractalpus-native hooks pre-invocation"
    else:
        cmd = "fractalpus_nonexistent_cmd_gb2_9076 --invalid"

    _write_hooks(
        tmp_path,
        {"PreInvocation": [{"type": "command", "command": cmd}]},
    )

    result = check_hooks_native_shell_execution(tmp_path)
    assert result["status"] == "fail"
    assert result["evidence"]["exit_code"] not in (None, 0)


def test_hooks_probe_unobserved_when_missing(tmp_path: Path) -> None:
    result = check_hooks_native_shell_execution(tmp_path)
    assert result["id"] == "hooks_native_shell_execution"
    assert result["status"] == "unobserved"


def test_hooks_probe_timeout_reported_cleanly(tmp_path: Path) -> None:
    cmd = _py_cmd("import time; time.sleep(5)")
    outcome = run_native_shell_command(cmd, cwd=tmp_path, timeout_s=0.2)
    assert outcome["timed_out"] is True
    assert outcome["error"] is not None


def test_live_reality_census_includes_hook_probe_and_fails_on_broken_hook(tmp_path: Path) -> None:
    cmd = _py_cmd("import sys; sys.exit(3)")
    _write_hooks(
        tmp_path,
        {"PreInvocation": [{"type": "command", "command": cmd}]},
    )

    report = run_live_reality_census(tmp_path)
    by_id = {c["id"]: c for c in report["checks"]}
    assert "hooks_native_shell_execution" in by_id
    assert by_id["hooks_native_shell_execution"]["status"] == "fail"
    assert report["overall_ok"] is False
    assert report["failed"] >= 1


def test_path_parity_syncs_stale_shadow_earlier_on_path(tmp_path: Path) -> None:
    bin_name = default_native_binary_names()[0]
    shadow_dir = tmp_path / "env" / "Scripts"
    canonical_dir = tmp_path / ".local" / "bin"
    shadow_dir.mkdir(parents=True)
    canonical_dir.mkdir(parents=True)

    canonical_bin = canonical_dir / bin_name
    shadow_bin = shadow_dir / bin_name
    canonical_bin.write_bytes(b"fresh-native-binary-v2")
    shadow_bin.write_bytes(b"stale-v1")

    path_env = os.pathsep.join([str(shadow_dir), str(canonical_dir)])
    receipt = sync_native_binary_path_parity(canonical_bin, path_env=path_env)

    assert receipt["ok"] is True
    assert receipt["resolved_first_on_path"] == str(shadow_bin)
    assert receipt["resolved_first_matches_canonical"] is True
    assert len(receipt["synced"]) == 1
    assert receipt["synced"][0]["path"] == str(shadow_bin)
    assert sha256_file(shadow_bin) == sha256_file(canonical_bin)
    assert shadow_bin.read_bytes() == b"fresh-native-binary-v2"

    # Second pass reports already_current with no rewrite.
    second = sync_native_binary_path_parity(canonical_bin, path_env=path_env)
    assert second["ok"] is True
    assert second["synced"] == []
    assert len(second["already_current"]) == 1
    assert second["already_current"][0]["path"] == str(shadow_bin)


def test_path_parity_skips_unwritable_directory_gracefully(tmp_path: Path) -> None:
    bin_name = default_native_binary_names()[0]
    readonly_dir = tmp_path / "system" / "bin"
    canonical_dir = tmp_path / ".local" / "bin"
    readonly_dir.mkdir(parents=True)
    canonical_dir.mkdir(parents=True)

    canonical_bin = canonical_dir / bin_name
    stale_bin = readonly_dir / bin_name
    canonical_bin.write_bytes(b"fresh-native-binary-v2")
    stale_bin.write_bytes(b"stale-system")

    path_env = os.pathsep.join([str(readonly_dir), str(canonical_dir)])
    receipt = sync_native_binary_path_parity(
        canonical_bin,
        path_env=path_env,
        writable_check_fn=lambda _d: False,
    )

    assert receipt["ok"] is True
    assert receipt["synced"] == []
    assert len(receipt["skipped_unwritable"]) == 1
    assert receipt["skipped_unwritable"][0]["path"] == str(stale_bin)
    assert receipt["resolved_first_matches_canonical"] is False
    assert stale_bin.read_bytes() == b"stale-system"


def test_path_parity_dry_run_does_not_mutate_stale_shadow(tmp_path: Path) -> None:
    bin_name = default_native_binary_names()[0]
    shadow_dir = tmp_path / "shadow"
    canonical_dir = tmp_path / "canonical"
    shadow_dir.mkdir(parents=True)
    canonical_dir.mkdir(parents=True)

    canonical_bin = canonical_dir / bin_name
    shadow_bin = shadow_dir / bin_name
    canonical_bin.write_bytes(b"fresh-binary-bytes")
    shadow_bin.write_bytes(b"old-bytes")

    path_env = os.pathsep.join([str(shadow_dir), str(canonical_dir)])
    receipt = sync_native_binary_path_parity(
        canonical_bin,
        path_env=path_env,
        dry_run=True,
    )

    assert receipt["ok"] is True
    assert receipt["dry_run"] is True
    assert len(receipt["synced"]) == 1
    assert receipt["synced"][0]["dry_run"] is True
    assert shadow_bin.read_bytes() == b"old-bytes"


def test_sync_native_binary_to_local_bin_attaches_and_heals_path_parity(
    tmp_path: Path,
    monkeypatch,
) -> None:
    bin_name = default_native_binary_names()[0]
    home_dir = tmp_path / "home"
    build_dir = tmp_path / "build"
    shadow_dir = tmp_path / "miniconda" / "Scripts"
    build_dir.mkdir(parents=True)
    shadow_dir.mkdir(parents=True)

    fresh_src = build_dir / bin_name
    shadow_bin = shadow_dir / bin_name
    fresh_src.write_bytes(b"built-release-binary-v3")
    shadow_bin.write_bytes(b"stale-shadow-v1")

    monkeypatch.setenv("PATH", str(shadow_dir))

    res = sync_native_binary_to_local_bin(fresh_src, home_dir=home_dir)
    assert res["ok"] is True
    assert "path_parity" in res
    parity = res["path_parity"]
    assert parity["ok"] is True
    assert parity["resolved_first_matches_canonical"] is True
    assert len(parity["synced"]) == 1
    assert shadow_bin.read_bytes() == b"built-release-binary-v3"
