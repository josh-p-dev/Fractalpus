"""Regression tests for stripped-path hook canary timeout floor and rollback diagnostics."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus import hook_isolation_canary as hic
from fractalpus.local_self_upgrade import _format_stripped_path_canary_failures


def _write_hooks_json(tmp_path: Path, entry_timeout: float) -> Path:
    hooks_json = tmp_path / "hooks.json"
    payload = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f'"{sys.executable}" -c "print(\'{{}}\')"',
                            "timeout": entry_timeout,
                        }
                    ],
                }
            ]
        }
    }
    hooks_json.write_text(json.dumps(payload), encoding="utf-8")
    return hooks_json


def test_stripped_path_canary_min_timeout_floor_and_larger_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks_json = _write_hooks_json(tmp_path, entry_timeout=5)
    seen_timeouts: list[float] = []

    def _fake_run(
        command: str,
        plugin_root: Path,
        env: dict[str, str],
        payload: dict[str, Any],
        *,
        timeout: float,
    ) -> subprocess.CompletedProcess[bytes]:
        seen_timeouts.append(timeout)
        return subprocess.CompletedProcess(args=[command], returncode=0, stdout=b"{}", stderr=b"")

    monkeypatch.setattr(hic, "_run_shell_command_under_stripped_path", _fake_run)

    res = hic.run_stripped_path_hook_canary(
        tmp_path, hooks_json_path=hooks_json, min_timeout=20.0
    )
    assert res["ok"] is True
    assert len(seen_timeouts) == 1
    assert seen_timeouts[0] == 20.0
    assert res["results"][0]["timeout"] == 20.0

    hooks_large = _write_hooks_json(tmp_path, entry_timeout=35)
    res_large = hic.run_stripped_path_hook_canary(
        tmp_path, hooks_json_path=hooks_large, min_timeout=20.0
    )
    assert res_large["ok"] is True
    assert seen_timeouts[-1] == 35.0
    assert res_large["results"][0]["timeout"] == 35.0


def test_stripped_path_canary_min_timeout_none_honors_spec_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[float] = []

    def _fake_run(
        command: str,
        plugin_root: Path,
        env: dict[str, str],
        payload: dict[str, Any],
        *,
        timeout: float,
    ) -> subprocess.CompletedProcess[bytes]:
        seen.append(timeout)
        return subprocess.CompletedProcess(args=[command], returncode=0, stdout=b"{}", stderr=b"")

    monkeypatch.setattr(hic, "_run_shell_command_under_stripped_path", _fake_run)

    hooks_five = _write_hooks_json(tmp_path, entry_timeout=5.0)
    res_five = hic.run_stripped_path_hook_canary(tmp_path, hooks_json_path=hooks_five)
    assert res_five["ok"] is True
    assert seen[-1] == 5.0

    hooks_small = _write_hooks_json(tmp_path, entry_timeout=0.25)
    res_small = hic.run_stripped_path_hook_canary(tmp_path, hooks_json_path=hooks_small)
    assert res_small["ok"] is True
    assert seen[-1] == 0.25


def test_format_stripped_path_canary_failures_surfaces_entry_and_error() -> None:
    verify_info = {
        "stripped_path_canary_ok": False,
        "stripped_path_canary": {
            "ok": False,
            "results": [
                {"entry": "PreToolUse[0]", "ok": True, "error": None},
                {"entry": "SessionStart[0]", "ok": False, "error": "TimeoutExpired"},
            ],
        },
    }
    failures = _format_stripped_path_canary_failures(verify_info)
    assert failures == ["SessionStart[0]: TimeoutExpired"]
