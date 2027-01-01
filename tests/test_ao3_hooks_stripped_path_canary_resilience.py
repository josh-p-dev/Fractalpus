"""Behavioral regression tests for hooks.stripped_path_canary load resilience (AO-3 #8035)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.doctor_cells import hooks_canary


def _make_installed_plugin(tmp_path: Path, hooks_manifest: dict[str, Any]) -> tuple[Path, Path]:
    plugins_dir = tmp_path / "plugins"
    installed = plugins_dir / "fractalpus"
    installed.mkdir(parents=True)
    hooks_dir = installed / "hooks"
    hooks_dir.mkdir(parents=True)
    (hooks_dir / "pre_tool_use_dispatcher.py").write_text("# dummy hook\n", encoding="utf-8")
    hooks_json = installed / "hooks.json"
    hooks_json.write_text(json.dumps(hooks_manifest, indent=2), encoding="utf-8")
    return plugins_dir, hooks_json


def _valid_manifest() -> dict[str, Any]:
    return {
        "fractalpus": {
            "enabled": True,
            "PreToolUse": [
                {
                    "command": f'"{sys.executable}" hooks/pre_tool_use_dispatcher.py',
                    "timeout": 10.0,
                }
            ],
        }
    }


def _ok_result(hooks_json: Path, *, elapsed_s: float = 1.2) -> dict[str, Any]:
    return {
        "ok": True,
        "hooks_json": str(hooks_json),
        "stripped_path": "/usr/bin:/bin",
        "checked_count": 1,
        "failed_count": 0,
        "transient_timeout_retries": 0,
        "all_failures_transient_timeout": False,
        "failure_classification": "ok",
        "results": [
            {
                "entry": "fractalpus",
                "event": "PreToolUse",
                "command": f'"{sys.executable}" hooks/pre_tool_use_dispatcher.py',
                "ok": True,
                "attempts": 1,
                "failure_kind": None,
                "elapsed_s": elapsed_s,
            }
        ],
    }


def _timeout_result(hooks_json: Path) -> dict[str, Any]:
    return {
        "ok": False,
        "hooks_json": str(hooks_json),
        "stripped_path": "/usr/bin:/bin",
        "checked_count": 1,
        "failed_count": 1,
        "transient_timeout_retries": 2,
        "all_failures_transient_timeout": True,
        "failure_classification": "transient_cpu_load_timeout",
        "results": [
            {
                "entry": "fractalpus",
                "event": "PreToolUse",
                "command": f'"{sys.executable}" hooks/pre_tool_use_dispatcher.py',
                "ok": False,
                "attempts": 3,
                "error": "TimeoutExpired",
                "failure_kind": "transient_cpu_load_timeout",
            }
        ],
    }


def _broken_hook_result(hooks_json: Path, *, failure_kind: str, error: str) -> dict[str, Any]:
    return {
        "ok": False,
        "hooks_json": str(hooks_json),
        "stripped_path": "/usr/bin:/bin",
        "checked_count": 1,
        "failed_count": 1,
        "transient_timeout_retries": 0,
        "all_failures_transient_timeout": False,
        "failure_classification": "genuine_breakage",
        "results": [
            {
                "entry": "fractalpus",
                "event": "PreToolUse",
                "command": "python3 hooks/pre_tool_use_dispatcher.py",
                "ok": False,
                "attempts": 1,
                "error": error,
                "failure_kind": failure_kind,
            }
        ],
    }


def test_load_factor_scales_timeout_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(tmp_path / "cache"))
    plugins_dir, _hooks_json = _make_installed_plugin(tmp_path, _valid_manifest())
    seen_timeouts: list[float] = []

    def _fake_canary(_root: Path, *, hooks_json_path: Path, timeout: float) -> dict[str, Any]:
        seen_timeouts.append(timeout)
        return _ok_result(hooks_json_path, elapsed_s=0.4)

    with (
        patch("os.getloadavg", create=True, return_value=(8.0, 6.0, 4.0)),
        patch("os.cpu_count", return_value=4),
        patch(
            "fractalpus.hook_isolation_canary.run_stripped_path_hook_canary",
            side_effect=_fake_canary,
        ),
    ):
        check = hooks_canary._check_hooks_stripped_path_canary(
            tmp_path, {"plugins_dir": str(plugins_dir)}
        )

    assert check["status"] == "ok"
    assert seen_timeouts == [40.0]
    ev = check["evidence"]
    assert ev["load_factor"] == 2.0
    assert ev["timeout_floor_s"] == 40.0
    assert ev["failure_kind"] == "ok"
    assert ev["slowest_hook"] == "PreToolUse:fractalpus"
    assert len(ev["hook_timings"]) == 1
    assert ev["hook_timings"][0]["elapsed_s"] == 0.4


def test_transient_timeout_retries_once_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(tmp_path / "cache"))
    plugins_dir, _hooks_json = _make_installed_plugin(tmp_path, _valid_manifest())
    calls: list[float] = []

    def _fake_canary(_root: Path, *, hooks_json_path: Path, timeout: float) -> dict[str, Any]:
        calls.append(timeout)
        if len(calls) == 1:
            return _timeout_result(hooks_json_path)
        return _ok_result(hooks_json_path, elapsed_s=3.1)

    with (
        patch("os.getloadavg", create=True, return_value=(1.0, 1.0, 1.0)),
        patch("os.cpu_count", return_value=4),
        patch(
            "fractalpus.hook_isolation_canary.run_stripped_path_hook_canary",
            side_effect=_fake_canary,
        ),
    ):
        check = hooks_canary._check_hooks_stripped_path_canary(
            tmp_path, {"plugins_dir": str(plugins_dir)}
        )

    assert check["status"] == "ok"
    assert len(calls) == 2
    assert calls[0] == 20.0
    assert calls[1] == 30.0
    ev = check["evidence"]
    assert ev["retried_on_load_timeout"] is True
    assert ev["failure_kind"] == "ok"
    assert ev["slowest_hook"] == "PreToolUse:fractalpus"


def test_persistent_timeout_fails_closed_and_invalidates_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(cache_dir))
    plugins_dir, _hooks_json = _make_installed_plugin(tmp_path, _valid_manifest())
    cache_file = cache_dir / "fractalpus-doctor-cache-hooks_canary_v2.json"

    def _ok_canary(_root: Path, *, hooks_json_path: Path, timeout: float) -> dict[str, Any]:
        return _ok_result(hooks_json_path, elapsed_s=0.2)

    def _fail_timeout(_root: Path, *, hooks_json_path: Path, timeout: float) -> dict[str, Any]:
        return _timeout_result(hooks_json_path)

    with (
        patch("os.getloadavg", create=True, return_value=(1.0, 1.0, 1.0)),
        patch("os.cpu_count", return_value=4),
    ):
        with patch(
            "fractalpus.hook_isolation_canary.run_stripped_path_hook_canary",
            side_effect=_ok_canary,
        ):
            warm = hooks_canary._check_hooks_stripped_path_canary(
                tmp_path, {"plugins_dir": str(plugins_dir)}
            )
        assert warm["status"] == "ok"
        assert cache_file.is_file()
        assert json.loads(cache_file.read_text(encoding="utf-8"))

        with patch(
            "fractalpus.hook_isolation_canary.run_stripped_path_hook_canary",
            side_effect=_fail_timeout,
        ):
            check = hooks_canary._check_hooks_stripped_path_canary(
                tmp_path, {"plugins_dir": str(plugins_dir)}
            )

    assert check["status"] == "error"
    assert check["evidence"]["failure_kind"] == "transient_cpu_load_timeout"
    assert check["evidence"]["retried_on_load_timeout"] is True
    assert json.loads(cache_file.read_text(encoding="utf-8")) == {}


@pytest.mark.parametrize(
    ("failure_kind", "error"),
    [
        ("nonzero_exit", "exit_status_2"),
        ("bare_python_executable", "bare_python_executable: hook command must use absolute path"),
        ("os_error", "FileNotFoundError"),
    ],
)
def test_genuine_breakage_fails_closed_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_kind: str, error: str
) -> None:
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(tmp_path / "cache"))
    plugins_dir, _hooks_json = _make_installed_plugin(tmp_path, _valid_manifest())
    calls: list[float] = []

    def _fake_canary(_root: Path, *, hooks_json_path: Path, timeout: float) -> dict[str, Any]:
        calls.append(timeout)
        return _broken_hook_result(hooks_json_path, failure_kind=failure_kind, error=error)

    with (
        patch("os.getloadavg", create=True, return_value=(1.0, 1.0, 1.0)),
        patch("os.cpu_count", return_value=4),
        patch(
            "fractalpus.hook_isolation_canary.run_stripped_path_hook_canary",
            side_effect=_fake_canary,
        ),
    ):
        check = hooks_canary._check_hooks_stripped_path_canary(
            tmp_path, {"plugins_dir": str(plugins_dir)}
        )

    assert check["status"] == "error"
    assert len(calls) == 1
    assert check["evidence"]["failure_kind"] == "genuine_breakage"
    assert check["evidence"]["retried_on_load_timeout"] is False


def test_cache_hit_skips_canary_on_unchanged_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(tmp_path / "cache"))
    plugins_dir, _hooks_json = _make_installed_plugin(tmp_path, _valid_manifest())
    calls = 0

    def _fake_canary(_root: Path, *, hooks_json_path: Path, timeout: float) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return _ok_result(hooks_json_path, elapsed_s=0.3)

    with (
        patch("os.getloadavg", create=True, return_value=(1.0, 1.0, 1.0)),
        patch("os.cpu_count", return_value=4),
        patch(
            "fractalpus.hook_isolation_canary.run_stripped_path_hook_canary",
            side_effect=_fake_canary,
        ),
    ):
        first = hooks_canary._check_hooks_stripped_path_canary(
            tmp_path, {"plugins_dir": str(plugins_dir), "fast_default_run": True}
        )
        second = hooks_canary._check_hooks_stripped_path_canary(
            tmp_path, {"plugins_dir": str(plugins_dir), "fast_default_run": True}
        )

    assert first["status"] == "ok"
    assert second["status"] == "ok"
    assert calls == 1
    assert second["evidence"]["cached"] is True
    assert second["evidence"]["failure_kind"] == "ok"
