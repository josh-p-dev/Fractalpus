"""Behavioral tests for WN3-02: Zero Windows Console Popups.

Covers:
- ``headless_popen_kwargs`` on simulated ``win32`` and POSIX (``linux``/``darwin``)
- Real subprocess execution via ``run_headless`` on the current OS
- Real background daemon execution via ``popen_headless_daemon`` on the current OS
- Graceful ``CREATE_BREAKAWAY_FROM_JOB`` fallback on ``PermissionError`` / ``winerror=5``
  without swallowing ``FileNotFoundError``
- AST scanner ``audit_windows_console_popups`` on real ``.py`` fixture files
- CLI integration for ``fractalpus headless-audit`` (discovery, ``scan``, ``self-test``)
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.commands import discover_commands
from fractalpus.infra.win_headless_spawn import (
    WIN32_CREATE_BREAKAWAY_FROM_JOB,
    WIN32_CREATE_NEW_CONSOLE,
    WIN32_CREATE_NEW_PROCESS_GROUP,
    WIN32_CREATE_NO_WINDOW,
    WIN32_DETACHED_PROCESS,
    WIN32_STARTF_USESHOWWINDOW,
    WIN32_SW_HIDE,
    audit_windows_console_popups,
    headless_popen_kwargs,
    popen_headless_daemon,
    run_headless,
)


# ---------------------------------------------------------------------------
# 1. headless_popen_kwargs (simulated win32 & POSIX)
# ---------------------------------------------------------------------------


def test_headless_popen_kwargs_win32_sets_create_no_window() -> None:
    kwargs = headless_popen_kwargs(platform="win32")
    flags = kwargs["creationflags"]

    assert flags & WIN32_CREATE_NO_WINDOW == WIN32_CREATE_NO_WINDOW
    assert flags & WIN32_CREATE_NEW_CONSOLE == 0
    assert flags & WIN32_DETACHED_PROCESS == 0
    assert flags & WIN32_CREATE_NEW_PROCESS_GROUP == 0
    assert flags & WIN32_CREATE_BREAKAWAY_FROM_JOB == 0
    assert "start_new_session" not in kwargs


def test_headless_popen_kwargs_win32_strips_conflicting_flags() -> None:
    benign_flag = 0x00000040  # IDLE_PRIORITY_CLASS
    incoming = WIN32_CREATE_NEW_CONSOLE | WIN32_DETACHED_PROCESS | benign_flag

    kwargs = headless_popen_kwargs(creationflags=incoming, platform="win32")
    flags = kwargs["creationflags"]

    assert flags & WIN32_CREATE_NO_WINDOW == WIN32_CREATE_NO_WINDOW
    assert flags & WIN32_CREATE_NEW_CONSOLE == 0
    assert flags & WIN32_DETACHED_PROCESS == 0
    assert flags & benign_flag == benign_flag


def test_headless_popen_kwargs_win32_daemon_adds_process_group() -> None:
    kwargs = headless_popen_kwargs(daemon=True, platform="win32")
    flags = kwargs["creationflags"]

    assert flags & WIN32_CREATE_NO_WINDOW == WIN32_CREATE_NO_WINDOW
    assert flags & WIN32_CREATE_NEW_PROCESS_GROUP == WIN32_CREATE_NEW_PROCESS_GROUP
    assert flags & WIN32_CREATE_BREAKAWAY_FROM_JOB == 0


def test_headless_popen_kwargs_win32_breakaway_from_job() -> None:
    kwargs = headless_popen_kwargs(
        daemon=True,
        breakaway_from_job=True,
        platform="win32",
    )
    flags = kwargs["creationflags"]

    assert flags & WIN32_CREATE_NO_WINDOW == WIN32_CREATE_NO_WINDOW
    assert flags & WIN32_CREATE_NEW_PROCESS_GROUP == WIN32_CREATE_NEW_PROCESS_GROUP
    assert flags & WIN32_CREATE_BREAKAWAY_FROM_JOB == WIN32_CREATE_BREAKAWAY_FROM_JOB


def test_headless_popen_kwargs_win32_startupinfo_default_and_preserves_caller() -> None:
    default_kwargs = headless_popen_kwargs(platform="win32")
    si = default_kwargs["startupinfo"]
    assert si is not None
    assert si.dwFlags & WIN32_STARTF_USESHOWWINDOW == WIN32_STARTF_USESHOWWINDOW
    assert si.wShowWindow == WIN32_SW_HIDE

    custom_flag = 0x00000002
    caller_si = SimpleNamespace(dwFlags=custom_flag, wShowWindow=5, lpTitle="custom")
    preserved_kwargs = headless_popen_kwargs(platform="win32", startupinfo=caller_si)

    assert preserved_kwargs["startupinfo"] is caller_si
    assert caller_si.dwFlags & custom_flag == custom_flag
    assert caller_si.dwFlags & WIN32_STARTF_USESHOWWINDOW == WIN32_STARTF_USESHOWWINDOW
    assert caller_si.wShowWindow == WIN32_SW_HIDE
    assert caller_si.lpTitle == "custom"


@pytest.mark.parametrize("posix_platform", ["linux", "darwin"])
def test_headless_popen_kwargs_posix_behavior(posix_platform: str) -> None:
    non_daemon = headless_popen_kwargs(
        creationflags=WIN32_CREATE_NEW_CONSOLE,
        daemon=False,
        breakaway_from_job=True,
        platform=posix_platform,
    )
    assert non_daemon == {}
    assert "creationflags" not in non_daemon
    assert "startupinfo" not in non_daemon

    daemon_kwargs = headless_popen_kwargs(
        daemon=True,
        breakaway_from_job=True,
        platform=posix_platform,
    )
    assert daemon_kwargs == {"start_new_session": True}
    assert "creationflags" not in daemon_kwargs
    assert "startupinfo" not in daemon_kwargs


# ---------------------------------------------------------------------------
# 2. Real subprocess execution via run_headless
# ---------------------------------------------------------------------------


def test_run_headless_real_subprocess_captures_stdout_and_exit_code() -> None:
    result = run_headless([sys.executable, "-c", "print('ok')"], timeout=15)

    assert result.returncode == 0
    assert result.stdout.strip() == "ok"


def test_run_headless_nonzero_exit_code_and_check_true() -> None:
    res = run_headless([sys.executable, "-c", "import sys; sys.exit(7)"], timeout=15)
    assert res.returncode == 7

    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        run_headless(
            [sys.executable, "-c", "import sys; sys.exit(3)"],
            timeout=15,
            check=True,
        )
    assert exc_info.value.returncode == 3


# ---------------------------------------------------------------------------
# 3. Real background daemon execution via popen_headless_daemon
# ---------------------------------------------------------------------------


def test_popen_headless_daemon_real_background_writes_marker_file(tmp_path: Path) -> None:
    marker = tmp_path / "daemon_marker.txt"
    script = (
        "from pathlib import Path; "
        f"Path({str(marker)!r}).write_text('daemon-alive', encoding='utf-8')"
    )

    proc = popen_headless_daemon([sys.executable, "-c", script])
    rc = proc.wait(timeout=15)

    assert rc == 0
    assert marker.exists()
    assert marker.read_text(encoding="utf-8") == "daemon-alive"


# ---------------------------------------------------------------------------
# 4. Graceful fallback on CREATE_BREAKAWAY_FROM_JOB denial
# ---------------------------------------------------------------------------


def test_popen_headless_daemon_fallback_on_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_calls: list[dict[str, Any]] = []
    sentinel_proc = SimpleNamespace(pid=4242)

    def fake_popen(cmd: Any, **kwargs: Any) -> Any:
        recorded_calls.append({"cmd": cmd, "kwargs": dict(kwargs)})
        if len(recorded_calls) == 1:
            raise PermissionError("Job object denies breakaway")
        return sentinel_proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    proc = popen_headless_daemon(
        [sys.executable, "-c", "pass"],
        breakaway_from_job=True,
        platform="win32",
    )

    assert proc is sentinel_proc
    assert len(recorded_calls) == 2

    first_flags = recorded_calls[0]["kwargs"]["creationflags"]
    second_flags = recorded_calls[1]["kwargs"]["creationflags"]

    assert first_flags & WIN32_CREATE_BREAKAWAY_FROM_JOB == WIN32_CREATE_BREAKAWAY_FROM_JOB
    assert second_flags & WIN32_CREATE_BREAKAWAY_FROM_JOB == 0
    assert second_flags & WIN32_CREATE_NO_WINDOW == WIN32_CREATE_NO_WINDOW
    assert second_flags & WIN32_CREATE_NEW_PROCESS_GROUP == WIN32_CREATE_NEW_PROCESS_GROUP
    assert recorded_calls[1]["kwargs"]["startupinfo"] is not None


def test_popen_headless_daemon_fallback_on_winerror_5(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_calls: list[dict[str, Any]] = []
    sentinel_proc = SimpleNamespace(pid=5151)

    def fake_popen(cmd: Any, **kwargs: Any) -> Any:
        recorded_calls.append({"cmd": cmd, "kwargs": dict(kwargs)})
        if len(recorded_calls) == 1:
            err = OSError("Access is denied")
            err.winerror = 5  # type: ignore[attr-defined]
            raise err
        return sentinel_proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    proc = popen_headless_daemon(
        [sys.executable, "-c", "pass"],
        breakaway_from_job=True,
        platform="win32",
    )

    assert proc is sentinel_proc
    assert len(recorded_calls) == 2
    retry_flags = recorded_calls[1]["kwargs"]["creationflags"]
    assert retry_flags & WIN32_CREATE_BREAKAWAY_FROM_JOB == 0
    assert retry_flags & WIN32_CREATE_NO_WINDOW == WIN32_CREATE_NO_WINDOW
    assert retry_flags & WIN32_CREATE_NEW_PROCESS_GROUP == WIN32_CREATE_NEW_PROCESS_GROUP


def test_popen_headless_daemon_does_not_swallow_file_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_count = 0

    def fake_popen(cmd: Any, **kwargs: Any) -> Any:
        nonlocal call_count
        call_count += 1
        raise FileNotFoundError("no such binary")

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    with pytest.raises(FileNotFoundError):
        popen_headless_daemon(
            ["nonexistent_binary_wn3_02"],
            breakaway_from_job=True,
            platform="win32",
        )

    assert call_count == 1


# ---------------------------------------------------------------------------
# 5. AST scanner: audit_windows_console_popups
# ---------------------------------------------------------------------------


def _write_fixture(tmp_path: Path, rel_path: str, source: str) -> Path:
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")
    return target


def test_audit_flags_unguarded_popen_start_new_session(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        "pkg/bad_daemon.py",
        (
            "import subprocess\n"
            "def launch():\n"
            "    return subprocess.Popen(['python', '-c', 'pass'], start_new_session=True)\n"
        ),
    )

    report = audit_windows_console_popups(tmp_path, emit_ledger=False)

    assert report["passed"] is False
    assert report["findings_count"] >= 1
    codes = [f["code"] for f in report["findings"]]
    assert "MISSING_CREATE_NO_WINDOW" in codes


def test_audit_flags_unsafe_detached_flag(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        "pkg/bad_detached.py",
        (
            "import subprocess\n"
            "def launch():\n"
            "    return subprocess.Popen(\n"
            "        ['python', '-c', 'pass'],\n"
            "        creationflags=subprocess.DETACHED_PROCESS,\n"
            "    )\n"
        ),
    )

    report = audit_windows_console_popups(tmp_path, emit_ledger=False)

    assert report["passed"] is False
    codes = [f["code"] for f in report["findings"]]
    assert "UNSAFE_DETACHED_FLAG" in codes


def test_audit_flags_conflicting_creation_flags(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        "pkg/bad_conflict.py",
        (
            "import subprocess\n"
            "def launch():\n"
            "    return subprocess.Popen(\n"
            "        ['python', '-c', 'pass'],\n"
            "        creationflags=subprocess.CREATE_NEW_CONSOLE | subprocess.CREATE_NO_WINDOW,\n"
            "    )\n"
        ),
    )

    report = audit_windows_console_popups(tmp_path, emit_ledger=False)

    assert report["passed"] is False
    codes = [f["code"] for f in report["findings"]]
    assert "CONFLICTING_CREATION_FLAGS" in codes


def test_audit_passes_headless_popen_kwargs(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        "pkg/good_kwargs.py",
        (
            "import subprocess\n"
            "from fractalpus.infra.win_headless_spawn import headless_popen_kwargs\n"
            "def launch():\n"
            "    return subprocess.Popen(\n"
            "        ['python', '-c', 'pass'],\n"
            "        **headless_popen_kwargs(daemon=True),\n"
            "    )\n"
        ),
    )

    report = audit_windows_console_popups(tmp_path, emit_ledger=False)

    assert report["passed"] is True
    assert report["findings_count"] == 0


def test_audit_passes_windows_silent_subprocess_kwargs(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        "pkg/good_silent.py",
        (
            "import subprocess\n"
            "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
            "def launch():\n"
            "    return subprocess.Popen(\n"
            "        ['python', '-c', 'pass'],\n"
            "        **windows_silent_subprocess_kwargs(),\n"
            "    )\n"
        ),
    )

    report = audit_windows_console_popups(tmp_path, emit_ledger=False)

    assert report["passed"] is True
    assert report["findings_count"] == 0


def test_audit_passes_explicit_create_no_window(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        "pkg/good_explicit.py",
        (
            "import subprocess\n"
            "def launch():\n"
            "    return subprocess.Popen(\n"
            "        ['python', '-c', 'pass'],\n"
            "        creationflags=subprocess.CREATE_NO_WINDOW,\n"
            "    )\n"
        ),
    )

    report = audit_windows_console_popups(tmp_path, emit_ledger=False)

    assert report["passed"] is True
    assert report["findings_count"] == 0


def test_audit_passes_popen_headless_daemon_and_run_headless(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        "pkg/good_helpers.py",
        (
            "from fractalpus.infra.win_headless_spawn import (\n"
            "    popen_headless_daemon,\n"
            "    run_headless,\n"
            ")\n"
            "def launch():\n"
            "    run_headless(['python', '-c', 'pass'])\n"
            "    return popen_headless_daemon(['python', '-c', 'pass'])\n"
        ),
    )

    report = audit_windows_console_popups(tmp_path, emit_ledger=False)

    assert report["passed"] is True
    assert report["findings_count"] == 0


def test_audit_respects_headless_spawn_ok_pragma(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        "pkg/pragma_ok.py",
        (
            "import subprocess\n"
            "def launch():\n"
            "    return subprocess.Popen(['python', '-c', 'pass'], start_new_session=True)  # headless-spawn-ok\n"
        ),
    )

    report = audit_windows_console_popups(tmp_path, emit_ledger=False)

    assert report["passed"] is True
    assert report["findings_count"] == 0


def test_audit_flags_negated_create_no_window_flag(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        "pkg/bad_negated.py",
        (
            "import subprocess\n"
            "def launch(flags: int = 0):\n"
            "    return subprocess.Popen(\n"
            "        ['python', '-c', 'pass'],\n"
            "        start_new_session=True,\n"
            "        creationflags=flags & ~subprocess.CREATE_NO_WINDOW,\n"
            "    )\n"
        ),
    )

    report = audit_windows_console_popups(tmp_path, emit_ledger=False)

    assert report["passed"] is False
    codes = [f["code"] for f in report["findings"]]
    assert "MISSING_CREATE_NO_WINDOW" in codes


def test_audit_catches_unsafe_detached_in_utf8_bom_file(tmp_path: Path) -> None:
    target = tmp_path / "pkg/bom_detached.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "\ufeffimport subprocess\n"
        "def launch():\n"
        "    return subprocess.Popen(\n"
        "        ['python', '-c', 'pass'],\n"
        "        creationflags=subprocess.DETACHED_PROCESS,\n"
        "    )\n",
        encoding="utf-8",
    )

    report = audit_windows_console_popups(tmp_path, emit_ledger=False)

    assert report["passed"] is False
    codes = [f["code"] for f in report["findings"]]
    assert "UNSAFE_DETACHED_FLAG" in codes


def test_audit_emits_valid_decision_contract_and_effect(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        "pkg/clean.py",
        "x = 1\n",
    )

    report = audit_windows_console_popups(tmp_path, emit_ledger=False)

    assert report["schema_version"] == "1.0"
    assert report["scanned_files"] == 1
    assert report["passed"] is True

    contract = report["decision_contract"]
    effect = report["decision_effect"]
    assert isinstance(contract, dict)
    assert isinstance(effect, dict)
    assert contract.get("schema_version") or contract.get("contract_version") or "decision_id" in contract or "organ" in contract
    assert effect.get("schema_version") or effect.get("effect_version") or "decision_id" in effect or "outcome" in effect


# ---------------------------------------------------------------------------
# 6. CLI integration tests
# ---------------------------------------------------------------------------


def test_cli_command_spec_discovery_headless_audit() -> None:
    registry = discover_commands()
    assert "headless-audit" in registry

    spec = registry["headless-audit"]
    assert spec.name == "headless-audit"
    assert spec.register_parser is not None


def test_cli_headless_audit_scan_json_and_strict_exit_codes(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        "pkg/clean.py",
        (
            "import subprocess\n"
            "from fractalpus.infra.win_headless_spawn import headless_popen_kwargs\n"
            "subprocess.Popen(['python', '-c', 'pass'], **headless_popen_kwargs(daemon=True))\n"
        ),
    )

    clean_res = run_headless(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "headless-audit",
            "scan",
            "--repo-root",
            str(tmp_path),
            "--strict",
            "--json",
        ],
        timeout=30,
    )
    assert clean_res.returncode == 0, clean_res.stderr
    clean_payload = json.loads(clean_res.stdout)
    assert clean_payload["passed"] is True
    assert clean_payload["findings_count"] == 0

    _write_fixture(
        tmp_path,
        "pkg/bad.py",
        (
            "import subprocess\n"
            "subprocess.Popen(['python', '-c', 'pass'], start_new_session=True)\n"
        ),
    )

    non_strict_res = run_headless(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "headless-audit",
            "scan",
            "--repo-root",
            str(tmp_path),
            "--json",
        ],
        timeout=30,
    )
    assert non_strict_res.returncode == 0, non_strict_res.stderr
    non_strict_payload = json.loads(non_strict_res.stdout)
    assert non_strict_payload["passed"] is False
    assert non_strict_payload["findings_count"] >= 1

    strict_res = run_headless(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "headless-audit",
            "scan",
            "--repo-root",
            str(tmp_path),
            "--strict",
            "--json",
        ],
        timeout=30,
    )
    assert strict_res.returncode == 1
    strict_payload = json.loads(strict_res.stdout)
    assert strict_payload["passed"] is False
    assert strict_payload["findings_count"] >= 1


def test_cli_headless_audit_self_test_json() -> None:
    res = run_headless(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "headless-audit",
            "self-test",
            "--json",
        ],
        timeout=30,
    )

    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["passed"] is True
