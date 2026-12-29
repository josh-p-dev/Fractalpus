"""Behavioral tests for universal Windows headless subprocess helpers and AST gate."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from fractalpus.infra.subprocess_util import (
    WIN32_CREATE_BREAKAWAY_FROM_JOB,
    WIN32_CREATE_NEW_CONSOLE,
    WIN32_CREATE_NEW_PROCESS_GROUP,
    WIN32_CREATE_NO_WINDOW,
    WIN32_DETACHED_PROCESS,
    WIN32_STARTF_USESHOWWINDOW,
    WIN32_SW_HIDE,
    headless_creationflags,
    headless_subprocess_kwargs,
    main,
    popen_hidden,
    run_hidden,
    scan_paths_for_unprotected_subprocesses,
    scan_source_for_unprotected_subprocesses,
)


def test_run_hidden_and_popen_hidden_real_subprocess() -> None:
    """Execute real Python child processes via run_hidden and popen_hidden."""
    res = run_hidden([sys.executable, "-c", "print('ok')"], timeout=15)
    assert res.returncode == 0
    assert res.stdout.strip() == "ok"

    proc = popen_hidden(
        [sys.executable, "-c", "print('ok')"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out, err = proc.communicate(timeout=15)
    assert proc.returncode == 0
    assert out.strip() == "ok"
    assert err == ""


def test_headless_creationflags_and_kwargs_win32_and_linux() -> None:
    """Verify Win32 conflict stripping, daemon/breakaway flags, and POSIX behavior."""
    base_flags = headless_creationflags(platform="win32")
    assert base_flags == WIN32_CREATE_NO_WINDOW

    stripped = headless_creationflags(
        WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_CONSOLE,
        daemon=True,
        breakaway_from_job=True,
        platform="win32",
    )
    assert stripped & WIN32_CREATE_NO_WINDOW
    assert stripped & WIN32_CREATE_NEW_PROCESS_GROUP
    assert stripped & WIN32_CREATE_BREAKAWAY_FROM_JOB
    assert not (stripped & WIN32_DETACHED_PROCESS)
    assert not (stripped & WIN32_CREATE_NEW_CONSOLE)

    win_kw = headless_subprocess_kwargs(
        WIN32_DETACHED_PROCESS,
        daemon=True,
        breakaway_from_job=True,
        platform="win32",
    )
    assert win_kw["creationflags"] == stripped
    si = win_kw["startupinfo"]
    assert si.dwFlags & WIN32_STARTF_USESHOWWINDOW
    assert si.wShowWindow == WIN32_SW_HIDE

    assert headless_creationflags(
        WIN32_CREATE_NO_WINDOW,
        daemon=True,
        breakaway_from_job=True,
        platform="linux",
    ) == 0
    assert headless_subprocess_kwargs(platform="linux") == {}
    assert headless_subprocess_kwargs(daemon=True, platform="linux") == {
        "start_new_session": True
    }


def test_scan_source_flags_unprotected_and_passes_guarded() -> None:
    """Verify AST scanner catches unprotected/inverted/conflicting calls and allows guarded ones."""
    bad_source = "\n".join(
        [
            "import subprocess",
            "from subprocess import Popen",
            "subprocess.run(['echo', 'hi'])",
            "Popen(['echo', 'hi'])",
            "flags = 0",
            "subprocess.run(['echo', 'hi'], creationflags=flags & ~subprocess.CREATE_NO_WINDOW)",
            "subprocess.run(['echo', 'hi'], creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_CONSOLE)",
        ]
    )
    bad_violations = scan_source_for_unprotected_subprocesses(bad_source, path="bad.py")
    assert len(bad_violations) == 4
    assert [v.line for v in bad_violations] == [3, 4, 6, 7]
    assert bad_violations[0].call_name == "subprocess.run"
    assert bad_violations[1].call_name == "subprocess.Popen"
    assert "CREATE_NO_WINDOW" in bad_violations[2].reason
    assert "Conflicting" in bad_violations[3].reason

    good_source = "\n".join(
        [
            "import subprocess",
            "from fractalpus.infra.subprocess_util import (",
            "    headless_creationflags,",
            "    headless_subprocess_kwargs,",
            "    popen_hidden,",
            "    run_hidden,",
            ")",
            "subprocess.run(['echo', '1'], **headless_subprocess_kwargs())",
            "subprocess.Popen(['echo', '2'], creationflags=headless_creationflags())",
            "subprocess.check_output(['echo', '3'])  # headless-spawn-ok",
            "run_hidden(['echo', '4'])",
            "popen_hidden(['echo', '5'])",
        ]
    )
    good_violations = scan_source_for_unprotected_subprocesses(good_source, path="good.py")
    assert good_violations == []


def test_scan_paths_baseline_suppression_and_new_regression(tmp_path: Path, capsys) -> None:
    """Verify baseline allowlist suppresses legacy files while failing closed on new regressions."""
    legacy_file = tmp_path / "pkg" / "legacy.py"
    legacy_file.parent.mkdir(parents=True)
    legacy_file.write_text("import subprocess\nsubprocess.run(['echo', 'legacy'])\n", encoding="utf-8")

    # Baseline suppresses legacy file -> passes.
    report_ok = scan_paths_for_unprotected_subprocesses(
        tmp_path,
        baseline_paths={"pkg/legacy.py"},
        repo_root=tmp_path,
    )
    assert report_ok.scanned_files == 1
    assert len(report_ok.violations) == 1
    assert report_ok.baseline_suppressed == 1
    assert report_ok.new_violations == []
    assert report_ok.passed is True

    # Adding a new unprotected file fails closed.
    new_file = tmp_path / "pkg" / "new_mod.py"
    new_file.write_text("import subprocess\nsubprocess.run(['echo', 'new'])\n", encoding="utf-8")

    report_fail = scan_paths_for_unprotected_subprocesses(
        tmp_path,
        baseline_paths={"pkg/legacy.py"},
        repo_root=tmp_path,
    )
    assert report_fail.scanned_files == 2
    assert len(report_fail.violations) == 2
    assert report_fail.baseline_suppressed == 1
    assert len(report_fail.new_violations) == 1
    assert report_fail.new_violations[0].path == "pkg/new_mod.py"
    assert report_fail.passed is False

    # Verify CLI --check --json exit code and structured output.
    baseline_txt = tmp_path / "baseline.txt"
    baseline_txt.write_text("pkg/legacy.py\n", encoding="utf-8")
    exit_code = main(
        [
            str(tmp_path),
            "--check",
            "--json",
            "--baseline",
            str(baseline_txt),
            "--repo-root",
            str(tmp_path),
        ]
    )
    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is False
    assert payload["baseline_suppressed"] == 1
    assert payload["new_violations_count"] == 1
