"""Behavioral and performance tests for Track P-1 sub-1s fractalpus status."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

from fractalpus import status_reader as sr


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _seed_minimal_ops(root: Path) -> Path:
    ops = root / ".ops"
    _write_json(
        ops / "MISSION.json",
        {"title": "Warp Status", "status": "active", "schema_version": "1.0"},
    )
    (ops / "CURRENT.md").write_text("# Current\nActive.\n", encoding="utf-8")
    _write_json(ops / "fractalpus.json", {"org": "test"})
    return ops


def test_scandir_discovery_parity_and_filtering(tmp_path: Path) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True)

    # Valid top-level shift cards
    _write_json(shifts / "b_card.json", {"status": "done", "model": "m"})
    _write_json(shifts / "a_card.json", {"status": "working", "model": "m"})

    # Filtered top-level files
    for bad in (
        ".hidden.json",
        "card.staleness.json",
        "card.lock.json",
        "card.tmp.json",
        "card.bak.json",
        "card.backup.json",
        "card~.json",
        "notes.txt",
    ):
        (shifts / bad).write_text("{}", encoding="utf-8")

    # Valid depth-1 files
    sub_b = shifts / "lane_b"
    sub_a = shifts / "lane_a"
    _write_json(sub_b / "DONE.json", {"status": "completed", "model": "m"})
    _write_json(sub_b / "pcp_card.json", {"status": "active", "model": "m"})
    _write_json(sub_b / "manifest_telemetry_1.json", {"status": "done", "model": "m"})
    _write_json(sub_b / "manifest_telemetry_ignored.txt", {"status": "done"})
    _write_json(sub_b / "other.json", {"status": "done"})
    _write_json(sub_a / "DONE.json", {"status": "completed", "model": "m"})

    # Depth-2 file MUST be ignored
    _write_json(sub_a / "nested" / "DONE.json", {"status": "completed", "model": "m"})

    found = sr._discover_shift_files(shifts)
    rel = [(kind, p.relative_to(shifts).as_posix()) for kind, p in found]
    assert rel == [
        ("shift_card", "a_card.json"),
        ("shift_card", "b_card.json"),
        ("DONE.json", "lane_a/DONE.json"),
        ("DONE.json", "lane_b/DONE.json"),
        ("manifest_telemetry_1.json", "lane_b/manifest_telemetry_1.json"),
        ("pcp_card.json", "lane_b/pcp_card.json"),
    ]


def test_read_bytes_no_stat_enforces_oversized_cap(tmp_path: Path) -> None:
    small = tmp_path / "small.json"
    small.write_bytes(b'{"ok": true}')
    data, state, detail, trunc, skey = sr._read_bytes_with_retry(
        small, max_bytes=64, need_stat=False
    )
    assert state == "ok"
    assert data == b'{"ok": true}'
    assert detail is None
    assert trunc is False
    assert skey is None

    big = tmp_path / "big.json"
    big.write_bytes(b"x" * 65)
    data, state, detail, trunc, skey = sr._read_bytes_with_retry(
        big, max_bytes=64, need_stat=False
    )
    assert state == "oversized"
    assert data is None
    assert detail is not None
    assert "64" in detail


def test_receipt_stream_parsing_and_caching(tmp_path: Path) -> None:
    jev = tmp_path / "jev_receipts.jsonl"
    jev.write_text(
        "\n".join(
            [
                json.dumps({"cost_usd_est": 0.002}),
                json.dumps({"cost_usd_est": 0.0}),
                json.dumps({"cost_usd_est": -1.0}),
                json.dumps({"cost_usd_est": "bad"}),
                "{not-json",
                json.dumps([1, 2, 3]),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    calls, cost, priced, state, detail = sr._read_jev_receipts(jev)
    assert calls == 4
    assert cost == 0.002
    assert priced == 2
    assert state == "corrupt"
    assert detail is not None

    # Clean file with cache hit
    exec_log = tmp_path / "exec_receipts.jsonl"
    exec_log.write_text(
        "\n".join([json.dumps({"ok": True}), json.dumps({"ok": True})]) + "\n",
        encoding="utf-8",
    )
    cache: dict[str, tuple[tuple[int, int], object]] = {}
    assert sr._count_jsonl_receipts(exec_log, cache=cache) == (2, "ok", None)
    assert sr._count_jsonl_receipts(exec_log, cache=cache) == (2, "ok", None)
    assert any(k.startswith("count:") for k in cache)


def test_sqlite_budget_prefers_window_spend_and_falls_back_to_reservations(
    tmp_path: Path,
) -> None:
    db = tmp_path / "budget_ledger.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE window_spend (spent_usd REAL)")
    conn.execute("CREATE TABLE reservations (state TEXT, actual_usd REAL)")
    conn.execute("INSERT INTO window_spend VALUES (1.25)")
    conn.execute("INSERT INTO reservations VALUES ('COMMITTED', 99.0)")
    conn.commit()
    conn.close()

    info, state, detail = sr._read_sqlite_budget(db)
    assert state == "ok"
    assert detail is None
    assert info["total_cost_usd"] == 1.25

    # When window_spend has no positive spend, fall back to committed reservations
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM window_spend")
    conn.execute("INSERT INTO window_spend VALUES (0.0)")
    conn.commit()
    conn.close()

    info2, state2, _ = sr._read_sqlite_budget(db)
    assert state2 == "ok"
    assert info2["total_cost_usd"] == 99.0


def test_resolve_ops_dir_fast_path_without_worktree(tmp_path: Path, monkeypatch) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    monkeypatch.delitem(sys.modules, "fractalpus.config_loader", raising=False)
    monkeypatch.delitem(sys.modules, "scripts.config_loader", raising=False)
    assert sr._resolve_ops_dir(tmp_path) == ops
    assert "fractalpus.config_loader" not in sys.modules
    assert "scripts.config_loader" not in sys.modules


def test_read_status_schema_and_readonly_multi_hundred_shifts(tmp_path: Path) -> None:
    ops = _seed_minimal_ops(tmp_path)
    shifts = ops / "shifts"
    for i in range(250):
        _write_json(
            shifts / f"lane_{i:03d}" / "DONE.json",
            {
                "status": "completed",
                "model": "test-model",
                "cost_usd": 0.001,
                "lane": f"lane_{i:03d}",
                "timestamp": f"2026-12-28T12:{i % 60:02d}:00Z",
            },
        )

    before_files = sorted(p.relative_to(ops).as_posix() for p in ops.rglob("*"))
    view = sr.read_status(tmp_path)
    t0 = time.perf_counter()
    view_warm = sr.read_status(tmp_path)
    warm_ms = (time.perf_counter() - t0) * 1000.0
    after_files = sorted(p.relative_to(ops).as_posix() for p in ops.rglob("*"))

    assert before_files == after_files, "read_status must not write to disk"
    assert view["schema_version"] == sr.SCHEMA_VERSION
    assert view_warm["exit_code"] == 0
    assert view_warm["progress"]["total"] == 250
    assert view_warm["progress"]["done"] == 250
    assert view_warm["cost"]["state"] == "measured"
    assert round(view_warm["cost"]["total_cost_usd"], 6) == 0.25
    assert warm_ms < 1000.0, f"expected warm read_status <1000ms, got {warm_ms:.1f}ms"
