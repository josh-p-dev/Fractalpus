#!/usr/bin/env python3
"""Build and verify windowless (IMAGE_SUBSYSTEM_WINDOWS_GUI = 2) PE32/PE32+ binaries.

Pure Python stdlib-only tool that patches a PE executable's Optional Header
Subsystem field to Windows GUI (2) and recomputes the standard Win32 PE
CheckSum, with verification and /SUBSYSTEM:WINDOWS linker metadata helpers.
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
import tempfile
from pathlib import Path
from typing import Any

DOS_MAGIC = 0x5A4D  # "MZ"
NT_SIGNATURE = 0x00004550  # "PE\0\0"
PE32_MAGIC = 0x010B
PE32_PLUS_MAGIC = 0x020B

IMAGE_SUBSYSTEM_WINDOWS_GUI = 2
IMAGE_SUBSYSTEM_WINDOWS_CUI = 3

OPTIONAL_HEADER_CHECKSUM_OFFSET = 64
OPTIONAL_HEADER_SUBSYSTEM_OFFSET = 68

LINKER_SUBSYSTEM_WINDOWS_FLAGS = ("/SUBSYSTEM:WINDOWS", "/ENTRY:mainCRTStartup")


def get_windows_subsystem_linker_flags() -> list[str]:
    """Return MSVC/LLD linker flags for building a windowless GUI subsystem PE."""
    return list(LINKER_SUBSYSTEM_WINDOWS_FLAGS)


def parse_pe_headers(data: bytes) -> dict[str, Any]:
    """Parse DOS, NT/COFF, and PE32/PE32+ Optional Header fields needed for patching."""
    if len(data) < 0x40:
        raise ValueError(f"File too small for DOS header: {len(data)} bytes")

    (dos_magic,) = struct.unpack_from("<H", data, 0)
    if dos_magic != DOS_MAGIC:
        raise ValueError(f"Invalid DOS magic: 0x{dos_magic:04X} (expected 0x{DOS_MAGIC:04X})")

    (e_lfanew,) = struct.unpack_from("<I", data, 0x3C)
    if e_lfanew + 24 > len(data):
        raise ValueError(
            f"Invalid e_lfanew 0x{e_lfanew:X}: NT/COFF headers exceed file length {len(data)}"
        )

    (nt_sig,) = struct.unpack_from("<I", data, e_lfanew)
    if nt_sig != NT_SIGNATURE:
        raise ValueError(f"Invalid NT signature: 0x{nt_sig:08X} (expected 0x{NT_SIGNATURE:08X})")

    # COFF File Header starts at e_lfanew + 4; SizeOfOptionalHeader is at offset +16 within COFF.
    (size_of_optional_header,) = struct.unpack_from("<H", data, e_lfanew + 20)
    opt_offset = e_lfanew + 24
    if size_of_optional_header < 70 or opt_offset + size_of_optional_header > len(data):
        raise ValueError(
            f"Invalid Optional Header size {size_of_optional_header} at offset 0x{opt_offset:X} "
            f"for file length {len(data)}"
        )

    (opt_magic,) = struct.unpack_from("<H", data, opt_offset)
    if opt_magic == PE32_MAGIC:
        pe_type = "PE32"
    elif opt_magic == PE32_PLUS_MAGIC:
        pe_type = "PE32+"
    else:
        raise ValueError(
            f"Unsupported Optional Header magic: 0x{opt_magic:04X} "
            f"(expected 0x{PE32_MAGIC:04X} or 0x{PE32_PLUS_MAGIC:04X})"
        )

    checksum_offset = opt_offset + OPTIONAL_HEADER_CHECKSUM_OFFSET
    subsystem_offset = opt_offset + OPTIONAL_HEADER_SUBSYSTEM_OFFSET
    (checksum,) = struct.unpack_from("<I", data, checksum_offset)
    (subsystem,) = struct.unpack_from("<H", data, subsystem_offset)

    return {
        "pe_type": pe_type,
        "magic": opt_magic,
        "e_lfanew": e_lfanew,
        "size_of_optional_header": size_of_optional_header,
        "opt_offset": opt_offset,
        "checksum_offset": checksum_offset,
        "checksum": checksum,
        "subsystem_offset": subsystem_offset,
        "subsystem": subsystem,
        "file_size": len(data),
    }


def compute_pe_checksum(data: bytes, checksum_offset: int) -> int:
    """Compute standard Win32 PE CheckSum with the 4-byte checksum field zeroed."""
    if checksum_offset < 0 or checksum_offset + 4 > len(data):
        raise ValueError(
            f"checksum_offset {checksum_offset} out of range for data length {len(data)}"
        )

    buf = bytearray(data)
    buf[checksum_offset : checksum_offset + 4] = b"\x00\x00\x00\x00"
    length = len(buf)
    checksum = 0

    even_len = length & ~1
    for i in range(0, even_len, 2):
        checksum += buf[i] | (buf[i + 1] << 8)
        checksum = (checksum & 0xFFFF) + (checksum >> 16)

    if length & 1:
        checksum += buf[-1]
        checksum = (checksum & 0xFFFF) + (checksum >> 16)

    checksum = (checksum & 0xFFFF) + (checksum >> 16)
    checksum = (checksum & 0xFFFF) + (checksum >> 16)
    return (checksum + length) & 0xFFFFFFFF


def patch_pe_subsystem(
    data: bytes,
    subsystem: int = IMAGE_SUBSYSTEM_WINDOWS_GUI,
) -> tuple[bytes, dict[str, Any]]:
    """Patch a PE image's Subsystem field and update its Win32 PE CheckSum."""
    info = parse_pe_headers(data)
    buf = bytearray(data)
    struct.pack_into("<H", buf, info["subsystem_offset"], subsystem)
    new_checksum = compute_pe_checksum(buf, info["checksum_offset"])
    struct.pack_into("<I", buf, info["checksum_offset"], new_checksum)

    receipt: dict[str, Any] = {
        "ok": True,
        "pe_type": info["pe_type"],
        "subsystem": subsystem,
        "old_subsystem": info["subsystem"],
        "new_subsystem": subsystem,
        "old_checksum": info["checksum"],
        "new_checksum": new_checksum,
        "checksum_valid": True,
        "checksum_offset": info["checksum_offset"],
        "subsystem_offset": info["subsystem_offset"],
        "file_size": len(buf),
        "linker_flags": get_windows_subsystem_linker_flags(),
    }
    return bytes(buf), receipt


def build_windowless_pe(
    input_path: Path | str,
    output_path: Path | str,
    subsystem: int = IMAGE_SUBSYSTEM_WINDOWS_GUI,
) -> dict[str, Any]:
    """Read input PE, patch to windowless subsystem, and atomically write output PE."""
    src = Path(input_path)
    dst = Path(output_path)
    raw = src.read_bytes()
    patched, receipt = patch_pe_subsystem(raw, subsystem=subsystem)

    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dst.parent), prefix=f".{dst.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as tmp_file:
            tmp_file.write(patched)
        os.replace(tmp_name, dst)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

    receipt["input"] = str(src)
    receipt["output"] = str(dst)
    return receipt


def verify_windowless_pe(
    path: Path | str,
    expected_subsystem: int = IMAGE_SUBSYSTEM_WINDOWS_GUI,
) -> dict[str, Any]:
    """Verify that a PE binary has the expected subsystem and a valid Win32 PE CheckSum."""
    target = Path(path)
    raw = target.read_bytes()
    info = parse_pe_headers(raw)
    expected_checksum = compute_pe_checksum(raw, info["checksum_offset"])
    subsystem_valid = info["subsystem"] == expected_subsystem
    checksum_valid = info["checksum"] == expected_checksum
    ok = subsystem_valid and checksum_valid

    return {
        "ok": ok,
        "path": str(target),
        "pe_type": info["pe_type"],
        "subsystem": info["subsystem"],
        "expected_subsystem": expected_subsystem,
        "subsystem_valid": subsystem_valid,
        "checksum": info["checksum"],
        "expected_checksum": expected_checksum,
        "checksum_valid": checksum_valid,
        "file_size": info["file_size"],
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build or verify a windowless (SUBSYSTEM=2) PE32/PE32+ binary."
    )
    parser.add_argument("--input", dest="input_path", help="Input PE executable path.")
    parser.add_argument("--output", dest="output_path", help="Output windowless PE path.")
    parser.add_argument(
        "--verify",
        nargs="?",
        const=True,
        default=None,
        metavar="PATH",
        help="Verify mode: pass PATH directly or combine with --input PATH.",
    )
    parser.add_argument(
        "--expected-subsystem",
        type=int,
        default=IMAGE_SUBSYSTEM_WINDOWS_GUI,
        help="Expected PE Optional Header Subsystem value (default: 2).",
    )
    parser.add_argument(
        "--json",
        dest="emit_json",
        action="store_true",
        help="Emit machine-readable JSON receipt to stdout.",
    )
    parser.add_argument(
        "--linker-flags",
        action="store_true",
        help="Print /SUBSYSTEM:WINDOWS linker flag metadata and exit.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.linker_flags:
        flags = get_windows_subsystem_linker_flags()
        if args.emit_json:
            print(json.dumps({"linker_flags": flags}, indent=2))
        else:
            print(" ".join(flags))
        return 0

    if args.verify is not None:
        target = args.input_path if args.verify is True else args.verify
        if not target:
            parser.error("--verify requires either a path argument or --input <path>")
        result = verify_windowless_pe(target, expected_subsystem=args.expected_subsystem)
        if args.emit_json:
            print(json.dumps(result, indent=2))
        else:
            status = "OK" if result["ok"] else "FAIL"
            print(
                f"{status}: {result['path']} ({result['pe_type']}) "
                f"subsystem={result['subsystem']} (expected {result['expected_subsystem']}) "
                f"checksum=0x{result['checksum']:08X} "
                f"(expected 0x{result['expected_checksum']:08X})"
            )
        return 0 if result["ok"] else 1

    if not args.input_path or not args.output_path:
        parser.error("Build mode requires both --input and --output")

    receipt = build_windowless_pe(
        args.input_path,
        args.output_path,
        subsystem=args.expected_subsystem,
    )
    if args.emit_json:
        print(json.dumps(receipt, indent=2))
    else:
        print(
            f"Built {receipt['output']} ({receipt['pe_type']}): "
            f"subsystem {receipt['old_subsystem']} -> {receipt['new_subsystem']}, "
            f"checksum 0x{receipt['old_checksum']:08X} -> 0x{receipt['new_checksum']:08X}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
