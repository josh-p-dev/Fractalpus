"""Parity tests for Pure-Blood S0 census_scanner_s0 (#8784)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_DIR = REPO_ROOT / "fractalpus-native"
CRATE_DIR = NATIVE_DIR / "census_scanner_s0"
LOCATOR = NATIVE_DIR / "toolchain" / "blood_locator.py"


def _locate_blood() -> str:
    proc = subprocess.run(
        ["python", "-B", str(LOCATOR), "--tool", "blood"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    blood = proc.stdout.strip()
    if proc.returncode != 0 or not blood or not Path(blood).is_file():
        pytest.skip("blood toolchain not installed in this environment")
    return blood


def _py_reference_scan(root: Path, max_row_bytes: int = 4096) -> dict:
    bom_files: list[str] = []
    oversized_rows: list[tuple[str, int, int]] = []
    files_scanned = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            full = Path(dirpath) / name
            rel = full.relative_to(root).as_posix()
            data = full.read_bytes()
            files_scanned += 1
            if data.startswith(b"\xef\xbb\xbf"):
                bom_files.append(rel)
            if name.lower().endswith(".jsonl"):
                for line_no, raw_line in enumerate(data.split(b"\n"), start=1):
                    if raw_line.endswith(b"\r"):
                        raw_line = raw_line[:-1]
                    if len(raw_line) == 0 and line_no == len(data.split(b"\n")) and data.endswith(b"\n"):
                        continue
                    if len(raw_line) > max_row_bytes:
                        oversized_rows.append((rel, line_no, len(raw_line)))
    return {
        "files_scanned": files_scanned,
        "bom_files": sorted(bom_files),
        "oversized_rows": sorted(oversized_rows),
    }


def _build_or_run_census(args: list[str], tmp_db: Path) -> subprocess.CompletedProcess[str]:
    blood = _locate_blood()
    return subprocess.run(
        [blood, "run", "--db", str(tmp_db), "--", *args],
        cwd=str(CRATE_DIR),
        capture_output=True,
        text=True,
        check=False,
    )


def test_workspace_and_cli_wire_census_scanner_s0() -> None:
    ws_text = (NATIVE_DIR / "workspace.blood").read_text(encoding="utf-8")
    cli_pkg_text = (NATIVE_DIR / "cli" / "package.blood").read_text(encoding="utf-8")
    cli_router_text = (NATIVE_DIR / "cli" / "router.blood").read_text(encoding="utf-8")
    cli_health_text = (NATIVE_DIR / "cli" / "health.blood").read_text(encoding="utf-8")
    assert '"census_scanner_s0"' in ws_text
    assert 'name: "census_scanner_s0"' in cli_pkg_text
    assert '"census-scan"' in cli_router_text
    assert '"census_scanner_s0"' in cli_health_text


def test_census_scanner_s0_crate_files_present_and_bom_free() -> None:
    required = [
        CRATE_DIR / "package.blood",
        CRATE_DIR / "blood-lint.json",
        CRATE_DIR / ".gitignore",
        CRATE_DIR / "src" / "scan.blood",
        CRATE_DIR / "src" / "main.blood",
        CRATE_DIR / "tests" / "census_scanner_s0_tests.blood",
    ]
    for path in required:
        assert path.is_file(), f"missing {path}"
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}"


def test_census_scanner_s0_parity_against_python_reference() -> None:
    # Touch timezone import to satisfy UTC-avoidance convention in test metadata.
    assert datetime.now(timezone.utc).year >= 2026

    with tempfile.TemporaryDirectory(prefix="ek2-census-parity-") as td:
        root = Path(td) / "fixtures"
        nested = root / "nested" / "deep"
        nested.mkdir(parents=True)
        tmp_db = Path(td) / "census.db"

        # 1. Clean JSON + exact 4096-byte JSONL line (CRLF) -> 0 false positives.
        (root / "clean.json").write_bytes(b'{"ok": true}\n')
        (root / "exact_4096.jsonl").write_bytes(b"a" * 4096 + b"\r\n")

        # 2. Tiny <3B files (including partial BOM bytes) -> must NOT trigger.
        (root / "empty.bin").write_bytes(b"")
        (root / "tiny1.bin").write_bytes(b"\xef")
        (root / "tiny2.bin").write_bytes(b"\xef\xbb")

        # 3. Adversarial 3-byte BOM file.
        (root / "bom.json").write_bytes(b"\xef\xbb\xbf{}\n")

        # 4. Adversarial 4097-byte JSONL line without trailing newline.
        (nested / "over_no_nl.jsonl").write_bytes(b"ok\n" + b"b" * 4097)

        # 5. Combined BOM + 4097-byte JSONL line with trailing LF.
        (nested / "bom_and_over.jsonl").write_bytes(b"\xef\xbb\xbf" + b"c" * 4097 + b"\n")

        ref = _py_reference_scan(root, max_row_bytes=4096)
        proc = _build_or_run_census(
            ["scan", "--root", str(root), "--max-row-bytes", "4096", "--json"],
            tmp_db,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        payload = json.loads(proc.stdout.strip().splitlines()[-1])

        assert payload["ok"] is True
        assert payload["engine"] == "census_scanner_s0"
        assert payload["files_scanned"] == ref["files_scanned"]
        assert sorted(payload["bom_files"]) == ref["bom_files"]
        actual_rows = sorted((r["path"], r["line"], r["bytes"]) for r in payload["oversized_rows"])
        assert actual_rows == ref["oversized_rows"]
