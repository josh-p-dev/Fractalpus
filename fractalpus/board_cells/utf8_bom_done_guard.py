"""Atomic UTF-8 BOM stripper and guard for DONE.json and JSON receipts."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UTF8_BOM: bytes = b"\xef\xbb\xbf"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def has_utf8_bom(data: bytes) -> bool:
    """Return True if ``data`` begins with the UTF-8 BOM byte sequence."""
    return data.startswith(UTF8_BOM)


def strip_utf8_bom_bytes(data: bytes) -> tuple[bytes, int]:
    """Strip one or more leading UTF-8 BOM sequences, returning ``(clean, count)``."""
    count = 0
    bom_len = len(UTF8_BOM)
    offset = 0
    while data.startswith(UTF8_BOM, offset):
        count += 1
        offset += bom_len
    if count == 0:
        return data, 0
    return data[offset:], count


def _validate_utf8_json_bytes(data: bytes) -> tuple[bool, str | None]:
    """Validate that ``data`` is strict UTF-8 and decodes to valid JSON."""
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        return False, f"invalid_utf8: {exc}"
    try:
        json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        return False, f"invalid_json: {exc}"
    return True, None


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """Atomically replace ``target`` with ``data`` via same-dir temp file + fsync + os.replace."""
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _base_result(path: Path) -> dict[str, Any]:
    return {
        "path": str(path),
        "exists": False,
        "had_bom": False,
        "bom_count": 0,
        "stripped": False,
        "valid_json": False,
        "error": None,
        "timestamp": _utc_now_iso(),
    }


def inspect_json_bom(path: str | Path) -> dict[str, Any]:
    """Inspect a single JSON file for leading UTF-8 BOM and JSON validity without modifying it."""
    target = Path(path)
    result = _base_result(target)
    if not target.exists():
        result["error"] = "file_not_found"
        return result
    if not target.is_file():
        result["error"] = "not_a_file"
        return result
    result["exists"] = True
    try:
        raw = target.read_bytes()
    except OSError as exc:
        result["error"] = f"read_error: {exc}"
        return result

    clean, bom_count = strip_utf8_bom_bytes(raw)
    result["had_bom"] = bom_count > 0
    result["bom_count"] = bom_count
    valid, err = _validate_utf8_json_bytes(clean)
    result["valid_json"] = valid
    result["error"] = err
    return result


def strip_utf8_bom_from_json(path: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Atomically strip leading UTF-8 BOM(s) from a valid UTF-8 JSON file.

    Never modifies the file if it is invalid UTF-8, invalid JSON, already BOM-free,
    or when ``dry_run=True``.
    """
    target = Path(path)
    result = _base_result(target)
    if not target.exists():
        result["error"] = "file_not_found"
        return result
    if not target.is_file():
        result["error"] = "not_a_file"
        return result
    result["exists"] = True
    try:
        raw = target.read_bytes()
    except OSError as exc:
        result["error"] = f"read_error: {exc}"
        return result

    clean, bom_count = strip_utf8_bom_bytes(raw)
    result["had_bom"] = bom_count > 0
    result["bom_count"] = bom_count
    valid, err = _validate_utf8_json_bytes(clean)
    result["valid_json"] = valid
    result["error"] = err
    if not valid or bom_count == 0 or dry_run:
        return result

    try:
        _atomic_write_bytes(target, clean)
    except OSError as exc:
        result["error"] = f"write_error: {exc}"
        return result

    result["stripped"] = True
    return result


def guard_json_paths(
    paths: Sequence[str | Path],
    *,
    strip: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Inspect and optionally strip UTF-8 BOMs across a sequence of JSON file paths."""
    results: list[dict[str, Any]] = []
    bom_detected = 0
    bom_stripped = 0
    invalid_json = 0
    errors = 0

    for item in paths:
        entry = (
            strip_utf8_bom_from_json(item, dry_run=dry_run)
            if strip
            else inspect_json_bom(item)
        )
        results.append(entry)
        if entry["had_bom"]:
            bom_detected += 1
        if entry["stripped"]:
            bom_stripped += 1
        if entry["exists"] and not entry["valid_json"]:
            invalid_json += 1
        if entry["error"] is not None:
            errors += 1

    unremediated_bom = any(r["had_bom"] and not r["stripped"] for r in results)
    ok = errors == 0 and invalid_json == 0 and not unremediated_bom
    return {
        "ok": ok,
        "checked": len(results),
        "bom_detected": bom_detected,
        "bom_stripped": bom_stripped,
        "invalid_json": invalid_json,
        "errors": errors,
        "results": results,
        "timestamp": _utc_now_iso(),
    }


def guard_done_json_directory(
    root: str | Path,
    *,
    pattern: str = "DONE.json",
    recursive: bool = True,
    strip: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Scan ``root`` for JSON receipt files matching ``pattern`` and guard against UTF-8 BOM."""
    base = Path(root)
    if not base.exists():
        return {
            "ok": False,
            "checked": 0,
            "bom_detected": 0,
            "bom_stripped": 0,
            "invalid_json": 0,
            "errors": 1,
            "error": "root_not_found",
            "results": [],
            "timestamp": _utc_now_iso(),
        }
    if not base.is_dir():
        return {
            "ok": False,
            "checked": 0,
            "bom_detected": 0,
            "bom_stripped": 0,
            "invalid_json": 0,
            "errors": 1,
            "error": "root_not_directory",
            "results": [],
            "timestamp": _utc_now_iso(),
        }

    iterator = base.rglob(pattern) if recursive else base.glob(pattern)
    matched = sorted(p for p in iterator if p.is_file())
    return guard_json_paths(matched, strip=strip, dry_run=dry_run)


def _run_utf8_bom_done_guard_self_test() -> None:
    """Self-test check wired into ``fractalpus.board_cells.self_test``."""
    with tempfile.TemporaryDirectory(prefix="fp_bom_guard_") as tmp:
        root = Path(tmp)
        done = root / "DONE.json"
        payload = b'{"status": "done", "ok": true}\n'
        done.write_bytes(UTF8_BOM + payload)

        res = strip_utf8_bom_from_json(done)
        assert res["had_bom"] is True and res["stripped"] is True and res["valid_json"] is True
        assert res["error"] is None and done.read_bytes() == payload

        res_idem = strip_utf8_bom_from_json(done)
        assert res_idem["had_bom"] is False and res_idem["stripped"] is False and res_idem["valid_json"] is True

        bad = root / "bad.json"
        bad_raw = UTF8_BOM + b"{not json"
        bad.write_bytes(bad_raw)
        res_bad = strip_utf8_bom_from_json(bad)
        assert res_bad["had_bom"] is True and res_bad["stripped"] is False and res_bad["valid_json"] is False
        assert bad.read_bytes() == bad_raw

        summary = guard_done_json_directory(root, pattern="DONE.json", strip=False)
        assert summary["ok"] is True and summary["checked"] == 1 and summary["bom_detected"] == 0
