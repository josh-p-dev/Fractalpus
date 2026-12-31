#!/usr/bin/env python3
"""Build helper for the thin (<100 KB) Win32 GUI trampoline (`fractalpus-nativew.exe`).

Detects `x86_64-w64-mingw32-gcc`, `gcc`, `clang`, or `cl`. When no C compiler is
installed, skips cleanly with JSON `{"status": "skipped", ...}` and exit code 0.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

MAX_TRAMPOLINE_BYTES = 100 * 1024
DEFAULT_SOURCE = Path(__file__).resolve().parent / "nativew_trampoline.c"
COMPILER_CANDIDATES: tuple[str, ...] = (
    "x86_64-w64-mingw32-gcc",
    "gcc",
    "clang",
    "cl",
)


def detect_compiler(candidates: tuple[str, ...] = COMPILER_CANDIDATES) -> tuple[str, str] | None:
    """Return `(compiler_name, resolved_path)` for the first available Win32 C compiler.

    On non-Windows hosts, only MinGW cross-compilers (name containing ``mingw``) are
    selected so native host ``gcc``/``clang`` is not used for ``windows.h``.
    """
    for name in candidates:
        if sys.platform != "win32" and "mingw" not in name.lower():
            continue
        path = shutil.which(name)
        if path:
            return (name, path)
    return None


def build_command(compiler_name: str, compiler_path: str, source: Path, output: Path) -> list[str]:
    """Build the size-optimized Win32 GUI-subsystem compile command."""
    if compiler_name == "cl":
        return [
            compiler_path,
            "/nologo",
            "/O1",
            "/Os",
            str(source),
            f"/Fe:{output}",
            "/link",
            "/SUBSYSTEM:WINDOWS",
            "/OPT:REF",
            "/OPT:ICF",
            "kernel32.lib",
        ]
    return [
        compiler_path,
        "-Os",
        "-s",
        "-municode",
        "-ffunction-sections",
        "-fdata-sections",
        "-Wl,--gc-sections",
        "-Wl,--subsystem,windows",
        str(source),
        "-o",
        str(output),
        "-lkernel32",
    ]


def verify_trampoline_output(output: Path, max_bytes: int = MAX_TRAMPOLINE_BYTES) -> dict[str, Any]:
    """Verify the compiled binary exists, has PE magic (`MZ`), and is <= max_bytes."""
    if not output.exists():
        return {"ok": False, "reason": "missing", "exists": False, "pe_magic": False, "size_bytes": 0}
    size_bytes = output.stat().st_size
    try:
        raw_bytes = output.read_bytes()
        magic = raw_bytes[:2]
    except OSError as exc:
        return {
            "ok": False,
            "reason": f"read_error:{exc}",
            "exists": True,
            "pe_magic": False,
            "size_bytes": size_bytes,
        }
    pe_magic = magic == b"MZ"
    if not pe_magic:
        return {
            "ok": False,
            "reason": "not_pe",
            "exists": True,
            "pe_magic": False,
            "size_bytes": size_bytes,
        }
    if size_bytes > max_bytes:
        return {
            "ok": False,
            "reason": "oversized",
            "exists": True,
            "pe_magic": True,
            "size_bytes": size_bytes,
            "max_bytes": max_bytes,
        }
    return {
        "ok": True,
        "reason": "ok",
        "exists": True,
        "pe_magic": True,
        "size_bytes": size_bytes,
        "max_bytes": max_bytes,
        "sha256": hashlib.sha256(raw_bytes).hexdigest().lower(),
    }


def build_trampoline(
    *,
    source: Path = DEFAULT_SOURCE,
    output: Path,
    max_bytes: int = MAX_TRAMPOLINE_BYTES,
) -> dict[str, Any]:
    """Compile `nativew_trampoline.c` to `output`, skipping cleanly if no compiler exists."""
    detected = detect_compiler()
    if detected is None:
        return {
            "status": "skipped",
            "reason": "no_c_compiler_installed",
            "checked": list(COMPILER_CANDIDATES),
        }

    compiler_name, compiler_path = detected
    output.parent.mkdir(parents=True, exist_ok=True)
    cmd = build_command(compiler_name, compiler_path, source, output)
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return {
            "status": "failed",
            "reason": "compile_error",
            "compiler": compiler_name,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }

    check = verify_trampoline_output(output, max_bytes=max_bytes)
    if not check["ok"]:
        return {
            "status": "failed",
            "compiler": compiler_name,
            **check,
        }

    return {
        "status": "ok",
        "compiler": compiler_name,
        "output": str(output),
        **check,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build thin Win32 GUI trampoline.")
    parser.add_argument(
        "--source",
        type=Path,
        default=DEFAULT_SOURCE,
        help="Path to nativew_trampoline.c",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Output path for fractalpus-nativew.exe",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=MAX_TRAMPOLINE_BYTES,
        help=f"Maximum allowed PE size in bytes (default: {MAX_TRAMPOLINE_BYTES})",
    )
    parser.add_argument(
        "--require-compiler",
        action="store_true",
        help="Fail with non-zero exit code if no C compiler is installed (status=skipped).",
    )
    args = parser.parse_args(argv)
    result = build_trampoline(source=args.source, output=args.output, max_bytes=args.max_bytes)
    print(json.dumps(result, indent=2))
    if result["status"] == "ok":
        return 0
    if result["status"] == "skipped" and not args.require_compiler:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
