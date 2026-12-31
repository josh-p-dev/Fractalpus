"""Tests for `fractalpus-native autopilot hub-run --help` probe (#7227)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from fractalpus.autopilot.native_hub_bridge import probe_native_hub_run_support

REPO_ROOT = Path(__file__).resolve().parent.parent
MAIN_BLOOD = REPO_ROOT / "fractalpus-native" / "autopilot" / "main.blood"


def test_hub_run_main_blood_handles_help_before_loop() -> None:
    src = MAIN_BLOOD.read_text(encoding="utf-8")
    marker = 'if cmd == "hub-run"'
    idx = src.find(marker)
    assert idx != -1, "hub-run handler missing in autopilot/main.blood"
    block = src[idx : idx + 4000]
    help_idx = block.find('flag == "--help" || flag == "-h"')
    loop_idx = block.find("while true {")
    prio_idx = block.find("RawSys.set_background_priority")
    assert help_idx != -1, "hub-run must check --help and -h flags"
    assert loop_idx != -1 and help_idx < loop_idx, "--help must return before entering while true"
    assert prio_idx != -1 and help_idx < prio_idx, "--help must return before set_background_priority"
    help_slice = block[help_idx : help_idx + 400]
    assert "hub-run" in help_slice
    assert "return 0u8" in help_slice
    lower = help_slice.lower()
    assert "unknown_subcommand" not in lower
    assert "unrecognized" not in lower


def test_probe_native_hub_run_support_with_python_shim(tmp_path: Path) -> None:
    shim = tmp_path / ("hub_shim.cmd" if os.name == "nt" else "hub_shim.sh")
    if os.name == "nt":
        shim.write_text(
            f'@"{sys.executable}" -c "print(\'Usage: fractalpus-native autopilot hub-run --once --help\')"\r\n',
            encoding="utf-8",
        )
    else:
        shim.write_text(
            "#!/bin/sh\necho 'Usage: fractalpus-native autopilot hub-run [--once] [--help|-h]'\n",
            encoding="utf-8",
        )
        shim.chmod(0o755)
    ok, reason = probe_native_hub_run_support(shim, timeout_sec=5.0)
    assert ok is True
    assert reason is None


def test_probe_native_hub_run_support_rejects_unknown_subcommand(tmp_path: Path) -> None:
    shim = tmp_path / ("bad_shim.cmd" if os.name == "nt" else "bad_shim.sh")
    if os.name == "nt":
        shim.write_text(
            f'@"{sys.executable}" -c "print(\'unknown_subcommand\')"\r\n',
            encoding="utf-8",
        )
    else:
        shim.write_text("#!/bin/sh\necho 'unknown_subcommand'\n", encoding="utf-8")
        shim.chmod(0o755)
    ok, reason = probe_native_hub_run_support(shim, timeout_sec=5.0)
    assert ok is False
    assert reason == "unsupported_subcommand"


def test_native_binary_help_if_present() -> None:
    for candidate in (
        REPO_ROOT / "fractalpus-native" / "target" / "release" / "fractalpus-native.exe",
        REPO_ROOT / "fractalpus-native" / "target" / "release" / "fractalpus-native",
    ):
        if candidate.is_file():
            proc = subprocess.run(
                [str(candidate), "autopilot", "hub-run", "--help"],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            assert proc.returncode == 0
            assert "hub-run" in proc.stdout
            break
