"""Tests for P51 windowless Blood PE32/PE32+ binary builder and verifier."""

from __future__ import annotations

import json
import struct
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "fractalpus-native" / "scripts" / "build_windowless_pe.py"
SYS_WIN32_C = REPO_ROOT / "fractalpus-native" / "sys_ffi" / "c" / "sys_win32.c"
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release.yml"


def _independent_pe_checksum(data: bytes, checksum_offset: int) -> int:
    buf = bytearray(data)
    buf[checksum_offset : checksum_offset + 4] = b"\x00\x00\x00\x00"
    total = 0
    even_len = len(buf) & ~1
    for i in range(0, even_len, 2):
        total += buf[i] | (buf[i + 1] << 8)
        total = (total & 0xFFFF) + (total >> 16)
    if len(buf) & 1:
        total += buf[-1]
        total = (total & 0xFFFF) + (total >> 16)
    total = (total & 0xFFFF) + (total >> 16)
    total = (total & 0xFFFF) + (total >> 16)
    return (total + len(buf)) & 0xFFFFFFFF


def _build_synthetic_pe(
    *,
    pe_plus: bool,
    subsystem: int = 3,
    trailing_payload: bytes = b"\x90\x90\xC3\x00",
) -> tuple[bytes, int, int]:
    """Construct a minimal valid PE32 or PE32+ byte image.

    Returns (image_bytes, checksum_offset, subsystem_offset).
    """
    e_lfanew = 0x80
    opt_size = 240 if pe_plus else 224
    opt_magic = 0x020B if pe_plus else 0x010B
    opt_offset = e_lfanew + 24
    checksum_offset = opt_offset + 64
    subsystem_offset = opt_offset + 68

    buf = bytearray(opt_offset + opt_size)
    # DOS header
    struct.pack_into("<H", buf, 0, 0x5A4D)
    struct.pack_into("<I", buf, 0x3C, e_lfanew)
    # NT signature
    struct.pack_into("<I", buf, e_lfanew, 0x00004550)
    # COFF FileHeader: SizeOfOptionalHeader at e_lfanew + 20
    struct.pack_into("<H", buf, e_lfanew + 20, opt_size)
    # Optional Header magic & subsystem
    struct.pack_into("<H", buf, opt_offset, opt_magic)
    struct.pack_into("<H", buf, subsystem_offset, subsystem)

    buf.extend(trailing_payload)
    checksum = _independent_pe_checksum(buf, checksum_offset)
    struct.pack_into("<I", buf, checksum_offset, checksum)
    return bytes(buf), checksum_offset, subsystem_offset


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_build_and_verify_pe32_and_pe32_plus_including_odd_length(tmp_path: Path) -> None:
    cases = (
        ("pe32_even", False, b"\x90\xC3\xCC\x00"),
        ("pe32_odd", False, b"\x90\xC3\xAA"),
        ("pe32_plus_even", True, b"\x48\x31\xC0\xC3"),
        ("pe32_plus_odd", True, b"\x48\x31\xC0\xC3\x7F"),
    )
    for name, pe_plus, payload in cases:
        raw, checksum_off, subsystem_off = _build_synthetic_pe(
            pe_plus=pe_plus,
            subsystem=3,
            trailing_payload=payload,
        )
        src = tmp_path / f"{name}.exe"
        dst = tmp_path / f"{name}w.exe"
        src.write_bytes(raw)

        # Build windowless PE via real CLI subprocess
        build_proc = _run_cli("--input", str(src), "--output", str(dst), "--json")
        assert build_proc.returncode == 0, build_proc.stderr
        receipt = json.loads(build_proc.stdout)
        assert receipt["ok"] is True
        assert receipt["subsystem"] == 2
        assert receipt["checksum_valid"] is True
        assert receipt["old_subsystem"] == 3
        assert receipt["new_subsystem"] == 2
        assert receipt["pe_type"] == ("PE32+" if pe_plus else "PE32")

        out_bytes = dst.read_bytes()
        assert len(out_bytes) == len(raw)

        # Independent struct.unpack_from verification
        (actual_subsystem,) = struct.unpack_from("<H", out_bytes, subsystem_off)
        (actual_checksum,) = struct.unpack_from("<I", out_bytes, checksum_off)
        assert actual_subsystem == 2
        assert actual_checksum == _independent_pe_checksum(out_bytes, checksum_off)

        # Verify passes with both `--verify --input <path>` and `--verify <path>`
        v1 = _run_cli("--verify", "--input", str(dst), "--json")
        assert v1.returncode == 0, v1.stderr
        assert json.loads(v1.stdout)["ok"] is True

        v2 = _run_cli("--verify", str(dst), "--json")
        assert v2.returncode == 0, v2.stderr
        assert json.loads(v2.stdout)["ok"] is True


def test_verify_fails_on_cui_and_tampered_checksum(tmp_path: Path) -> None:
    cui_bytes, checksum_off, _ = _build_synthetic_pe(pe_plus=True, subsystem=3)
    cui_path = tmp_path / "cui.exe"
    cui_path.write_bytes(cui_bytes)

    cui_res = _run_cli("--verify", str(cui_path), "--json")
    assert cui_res.returncode == 1
    cui_payload = json.loads(cui_res.stdout)
    assert cui_payload["ok"] is False
    assert cui_payload["subsystem"] == 3
    assert cui_payload["subsystem_valid"] is False

    gui_path = tmp_path / "gui.exe"
    build_res = _run_cli("--input", str(cui_path), "--output", str(gui_path))
    assert build_res.returncode == 0, build_res.stderr

    # Tamper checksum
    tampered = bytearray(gui_path.read_bytes())
    (orig_sum,) = struct.unpack_from("<I", tampered, checksum_off)
    struct.pack_into("<I", tampered, checksum_off, orig_sum ^ 0x1)
    tampered_path = tmp_path / "tampered.exe"
    tampered_path.write_bytes(tampered)

    tamper_res = _run_cli("--verify", "--input", str(tampered_path), "--json")
    assert tamper_res.returncode == 1
    tamper_payload = json.loads(tamper_res.stdout)
    assert tamper_payload["ok"] is False
    assert tamper_payload["checksum_valid"] is False


def test_linker_flags_cli() -> None:
    text_proc = _run_cli("--linker-flags")
    assert text_proc.returncode == 0, text_proc.stderr
    assert "/SUBSYSTEM:WINDOWS" in text_proc.stdout
    assert "/ENTRY:mainCRTStartup" in text_proc.stdout

    json_proc = _run_cli("--linker-flags", "--json")
    assert json_proc.returncode == 0, json_proc.stderr
    payload = json.loads(json_proc.stdout)
    assert "/SUBSYSTEM:WINDOWS" in payload["linker_flags"]
    assert "/ENTRY:mainCRTStartup" in payload["linker_flags"]


def test_sys_win32_c_enforces_windowless_spawn_flags() -> None:
    src = SYS_WIN32_C.read_text(encoding="utf-8")
    assert "CREATE_NO_WINDOW" in src
    assert "DETACHED_PROCESS" in src
    assert "CREATE_NEW_CONSOLE" in src
    assert "STARTF_USESHOWWINDOW" in src
    assert "SW_HIDE" in src


def test_release_workflow_packages_and_verifies_windowless_nativew() -> None:
    yml = RELEASE_YML.read_text(encoding="utf-8")
    assert "build_windowless_pe.py" in yml
    assert "--verify" in yml
    assert "fractalpus-nativew.exe" in yml
    assert "fractalpus-nativew-windows-x86_64.exe" in yml
    assert "fractalpus-native-windows-x86_64.exe" in yml
    assert "SHA256SUMS.txt" in yml
