"""Tests for HJ-1 (#9282): UTF-8 BOM-free DONE.json auto-stripper & guard."""

from __future__ import annotations

import inspect
import json
from datetime import datetime
from pathlib import Path

import pytest

from fractalpus.board_cells import discover_cell_names, load_cell
from fractalpus.board_cells.__main__ import main as board_cells_main
from fractalpus.board_cells.self_test import _execute_self_test_section, _run_self_test
from fractalpus.board_cells.utf8_bom_done_guard import (
    UTF8_BOM,
    _run_utf8_bom_done_guard_self_test,
    guard_done_json_directory,
    guard_json_paths,
    has_utf8_bom,
    inspect_json_bom,
    strip_utf8_bom_bytes,
    strip_utf8_bom_from_json,
)


def _assert_utc_iso(ts: str) -> None:
    parsed = datetime.fromisoformat(ts)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() is not None
    assert parsed.utcoffset().total_seconds() == 0


def test_bom_detection_and_strip_bytes() -> None:
    assert has_utf8_bom(UTF8_BOM + b"{}") is True
    assert has_utf8_bom(b"{}") is False
    clean, count = strip_utf8_bom_bytes(b'{"a": 1}')
    assert clean == b'{"a": 1}'
    assert count == 0
    clean_multi, count_multi = strip_utf8_bom_bytes(UTF8_BOM * 3 + b'{"a": 1}')
    assert clean_multi == b'{"a": 1}'
    assert count_multi == 3


def test_atomic_strip_preserves_json_and_is_idempotent(tmp_path: Path) -> None:
    done = tmp_path / "DONE.json"
    raw_json = b'{\n  "status": "done",\n  "emoji": "\xe2\x9c\x85"\n}\n'
    done.write_bytes(UTF8_BOM + raw_json)

    inspected = inspect_json_bom(done)
    assert inspected["exists"] is True
    assert inspected["had_bom"] is True
    assert inspected["bom_count"] == 1
    assert inspected["stripped"] is False
    assert inspected["valid_json"] is True
    assert inspected["error"] is None
    _assert_utc_iso(inspected["timestamp"])

    dry = strip_utf8_bom_from_json(done, dry_run=True)
    assert dry["had_bom"] is True
    assert dry["stripped"] is False
    assert done.read_bytes().startswith(UTF8_BOM)

    stripped = strip_utf8_bom_from_json(done)
    assert stripped["had_bom"] is True
    assert stripped["bom_count"] == 1
    assert stripped["stripped"] is True
    assert stripped["valid_json"] is True
    assert stripped["error"] is None
    _assert_utc_iso(stripped["timestamp"])
    assert done.read_bytes() == raw_json
    assert json.loads(done.read_text(encoding="utf-8")) == {"status": "done", "emoji": "\u2705"}

    # Idempotent on already BOM-free file.
    again = strip_utf8_bom_from_json(done)
    assert again["had_bom"] is False
    assert again["bom_count"] == 0
    assert again["stripped"] is False
    assert again["valid_json"] is True
    assert again["error"] is None
    assert done.read_bytes() == raw_json

    # No leftover temp files in directory.
    assert [p.name for p in tmp_path.iterdir()] == ["DONE.json"]


def test_multi_bom_strip(tmp_path: Path) -> None:
    target = tmp_path / "DONE.json"
    payload = b'{"multi": true}\n'
    target.write_bytes(UTF8_BOM * 2 + payload)

    res = strip_utf8_bom_from_json(target)
    assert res["had_bom"] is True
    assert res["bom_count"] == 2
    assert res["stripped"] is True
    assert res["valid_json"] is True
    assert res["error"] is None
    assert target.read_bytes() == payload


def test_invalid_json_and_non_utf8_fail_safely_without_mutating(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad.json"
    bad_json_bytes = UTF8_BOM + b'{"unterminated": '
    bad_json.write_bytes(bad_json_bytes)

    res_json = strip_utf8_bom_from_json(bad_json)
    assert res_json["exists"] is True
    assert res_json["had_bom"] is True
    assert res_json["stripped"] is False
    assert res_json["valid_json"] is False
    assert res_json["error"] is not None and res_json["error"].startswith("invalid_json:")
    assert bad_json.read_bytes() == bad_json_bytes

    bad_utf8 = tmp_path / "bad_utf8.json"
    bad_utf8_bytes = UTF8_BOM + b"\xff\xfe\x00"
    bad_utf8.write_bytes(bad_utf8_bytes)

    res_utf8 = strip_utf8_bom_from_json(bad_utf8)
    assert res_utf8["exists"] is True
    assert res_utf8["had_bom"] is True
    assert res_utf8["stripped"] is False
    assert res_utf8["valid_json"] is False
    assert res_utf8["error"] is not None and res_utf8["error"].startswith("invalid_utf8:")
    assert bad_utf8.read_bytes() == bad_utf8_bytes


def test_missing_file_and_directory_target(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.json"
    res_missing = strip_utf8_bom_from_json(missing)
    assert res_missing["exists"] is False
    assert res_missing["stripped"] is False
    assert res_missing["valid_json"] is False
    assert res_missing["error"] == "file_not_found"
    _assert_utc_iso(res_missing["timestamp"])

    res_dir = strip_utf8_bom_from_json(tmp_path)
    assert res_dir["exists"] is False
    assert res_dir["error"] == "not_a_file"


def test_guard_json_paths_and_directory_scan(tmp_path: Path) -> None:
    sub_a = tmp_path / "lane_a"
    sub_b = tmp_path / "lane_b"
    sub_a.mkdir()
    sub_b.mkdir()
    done_a = sub_a / "DONE.json"
    done_b = sub_b / "DONE.json"
    done_a.write_bytes(UTF8_BOM + b'{"lane": "a"}\n')
    done_b.write_bytes(b'{"lane": "b"}\n')

    # Read-only check flags unremediated BOM.
    check_only = guard_done_json_directory(tmp_path, strip=False)
    assert check_only["ok"] is False
    assert check_only["checked"] == 2
    assert check_only["bom_detected"] == 1
    assert check_only["bom_stripped"] == 0
    _assert_utc_iso(check_only["timestamp"])

    # Auto-strip fixes it cleanly.
    fixed = guard_done_json_directory(tmp_path, strip=True)
    assert fixed["ok"] is True
    assert fixed["checked"] == 2
    assert fixed["bom_detected"] == 1
    assert fixed["bom_stripped"] == 1
    assert fixed["invalid_json"] == 0
    assert fixed["errors"] == 0
    assert not done_a.read_bytes().startswith(UTF8_BOM)

    # Non-recursive root scan sees 0 DONE.json directly under tmp_path.
    non_rec = guard_done_json_directory(tmp_path, recursive=False)
    assert non_rec["ok"] is True
    assert non_rec["checked"] == 0

    # Direct path guard.
    direct = guard_json_paths([done_a, done_b], strip=False)
    assert direct["ok"] is True
    assert direct["checked"] == 2

    # Missing/non-directory root handled safely.
    missing_root = guard_done_json_directory(tmp_path / "nope")
    assert missing_root["ok"] is False
    assert missing_root["error"] == "root_not_found"
    file_root = guard_done_json_directory(done_a)
    assert file_root["ok"] is False
    assert file_root["error"] == "root_not_directory"


def test_board_cells_self_test_check_and_wiring() -> None:
    _execute_self_test_section("utf8_bom_done_guard", _run_utf8_bom_done_guard_self_test)
    src = inspect.getsource(_run_self_test)
    assert '"utf8_bom_done_guard"' in src
    assert "_run_utf8_bom_done_guard_self_test" in src


def test_live_board_cells_entrypoint_discovers_and_invokes_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "utf8_bom_done_guard" in discover_cell_names()
    cell = load_cell("utf8_bom_done_guard")
    done = tmp_path / "DONE.json"
    payload = b'{"status": "done"}\n'
    done.write_bytes(cell.UTF8_BOM + payload)
    res = cell.strip_utf8_bom_from_json(done)
    assert res["had_bom"] is True
    assert res["stripped"] is True
    assert res["valid_json"] is True
    assert done.read_bytes() == payload

    try:
        rc = board_cells_main(["--help"])
    except SystemExit as exc:
        rc = 0 if exc.code is None else int(exc.code)
    assert rc == 0
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower() or "board" in captured.out.lower()
