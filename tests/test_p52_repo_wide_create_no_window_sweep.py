"""Regression tests for P52 repo-wide CREATE_NO_WINDOW sweep and AST gate."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from scripts import windows_no_window_gate

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE_SCRIPT = REPO_ROOT / "scripts" / "windows_no_window_gate.py"

_SWEPT_BUS_MODULES: tuple[str, ...] = (
    "fleet_resurrection",
    "restart_recovery",
    "self_cleaning_lease",
    "machine_pressure_broker",
    "handoff_verifier",
    "session_pool",
)
_SWEPT_OTHER_MODULES: tuple[tuple[str, str], ...] = (
    ("fractalpus/upgrade_cells", "downstream_auto_upgrade"),
    ("fractalpus/release_train", "runner"),
)
SWEPT_RUNTIME_FILES: tuple[str, ...] = (
    *(f"fractalpus/bus/{mod}.py" for mod in _SWEPT_BUS_MODULES),
    *(f"{pkg}/{mod}.py" for pkg, mod in _SWEPT_OTHER_MODULES),
)

EXPECTED_STRICT_ROOTS: tuple[str, ...] = (
    "fractalpus/bus",
    "fractalpus/autopilot",
    "fractalpus/upgrade_cells",
    "fractalpus/release_train",
)


def test_strict_runtime_roots_constant_contains_expected_packages() -> None:
    assert windows_no_window_gate.STRICT_RUNTIME_ROOTS == EXPECTED_STRICT_ROOTS


@pytest.mark.parametrize("rel_path", SWEPT_RUNTIME_FILES)
def test_swept_runtime_file_has_zero_bare_subprocess_violations(rel_path: str) -> None:
    target = REPO_ROOT / rel_path
    assert target.is_file(), f"Missing swept runtime file: {target}"
    violations = windows_no_window_gate.scan_file(target)
    assert violations == [], f"Unexpected violations in {rel_path}: {violations}"


def test_gate_main_strict_roots_and_default_no_args_behavior(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_strict = windows_no_window_gate.main(["--strict-roots", "--json"])
    strict_payload = json.loads(capsys.readouterr().out)
    assert strict_payload["scanned_files"] >= len(SWEPT_RUNTIME_FILES)
    assert isinstance(strict_payload["violations"], list)
    assert rc_strict == (0 if strict_payload["ok"] else 1)

    rc_default = windows_no_window_gate.main(["--json"])
    default_payload = json.loads(capsys.readouterr().out)
    assert default_payload["scanned_files"] == strict_payload["scanned_files"]
    assert default_payload["violation_count"] == strict_payload["violation_count"]
    assert rc_default == rc_strict


def test_gate_rejects_synthetic_bare_subprocess_calls_and_passes_clean_code(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bad_file = tmp_path / "bad_subprocess.py"
    bad_file.write_text(
        'import subprocess\n'
        '\n'
        'def trigger_all():\n'
        '    subprocess.run(["echo", "a"], check=False)\n'
        '    subprocess.Popen(["echo", "b"])\n'
        '    subprocess.check_output(["echo", "c"])\n',
        encoding="utf-8",
    )

    rc_bad = windows_no_window_gate.main(["--paths", str(bad_file), "--json"])
    bad_payload = json.loads(capsys.readouterr().out)
    assert rc_bad == 1
    assert bad_payload["ok"] is False
    assert bad_payload["violation_count"] == 3
    reported_calls = {v["call"] for v in bad_payload["violations"]}
    assert {"subprocess.run", "subprocess.Popen", "subprocess.check_output"}.issubset(
        reported_calls
    )

    clean_file = tmp_path / "clean_subprocess.py"
    clean_file.write_text(
        'import subprocess\n'
        'from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n'
        '\n'
        'def trigger_clean():\n'
        '    subprocess.run(["echo", "a"], check=False, **windows_silent_subprocess_kwargs())\n'
        '    subprocess.Popen(["echo", "b"], **windows_silent_subprocess_kwargs())\n'
        '    subprocess.check_output(["echo", "c"], **windows_silent_subprocess_kwargs())\n',
        encoding="utf-8",
    )

    rc_clean = windows_no_window_gate.main(["--paths", str(clean_file), "--json"])
    clean_payload = json.loads(capsys.readouterr().out)
    assert rc_clean == 0
    assert clean_payload["ok"] is True
    assert clean_payload["violation_count"] == 0


def test_gate_cli_live_subprocess_dispatch(tmp_path: Path) -> None:
    bad_file = tmp_path / "cli_bad.py"
    bad_file.write_text(
        'import subprocess\nsubprocess.run(["echo", "hi"], check=False)\n',
        encoding="utf-8",
    )

    bad_proc = subprocess.run(
        [sys.executable, str(GATE_SCRIPT), "--paths", str(bad_file), "--json"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert bad_proc.returncode == 1
    bad_payload = json.loads(bad_proc.stdout)
    assert bad_payload["ok"] is False
    assert bad_payload["violation_count"] == 1

    swept_proc = subprocess.run(
        [
            sys.executable,
            str(GATE_SCRIPT),
            "--paths",
            *[str(REPO_ROOT / rel) for rel in SWEPT_RUNTIME_FILES],
            "--json",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert swept_proc.returncode == 0, swept_proc.stdout + swept_proc.stderr
    swept_payload = json.loads(swept_proc.stdout)
    assert swept_payload["ok"] is True
    assert swept_payload["scanned_files"] == len(SWEPT_RUNTIME_FILES)
    assert swept_payload["violation_count"] == 0
