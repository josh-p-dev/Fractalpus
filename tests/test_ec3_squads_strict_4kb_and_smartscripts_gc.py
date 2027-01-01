"""Behavioral tests for strict <=4KB squads.jsonl compaction and SmartScripts <200 file GC."""

from __future__ import annotations

import json
import os
from pathlib import Path

from fractalpus.smartscripts.store_gc import run_store_gc
from fractalpus.vitals.bom_and_jsonl_compactor import (
    compact_jsonl_rows,
    run_bom_and_jsonl_compaction,
)


def _count_files(root: Path) -> int:
    return sum(1 for p in root.rglob("*") if p.is_file())


def _build_ssdepot_like_store(store: Path) -> list[str]:
    """Create a 290-file fixture mirroring SSDEPOT/.ops/smartscripts."""
    store.mkdir(parents=True, exist_ok=True)
    # 12 canary receipts
    canary = store / ".canary_receipts"
    canary.mkdir()
    for i in range(12):
        f = canary / f"receipt_{i:02d}.json"
        f.write_text(json.dumps({"idx": i}), encoding="utf-8")
        os.utime(f, (1700000000 + i, 1700000000 + i))

    # 7 migration backups
    mig = store / ".migration_backups"
    mig.mkdir()
    for i in range(7):
        f = mig / f"backup_{i:02d}.json"
        f.write_text(json.dumps({"idx": i}), encoding="utf-8")
        os.utime(f, (1700000000 + i, 1700000000 + i))

    # 9 history files
    history = store / "history"
    history.mkdir()
    for i in range(9):
        (history / f"hist_{i:02d}.json").write_text("{}", encoding="utf-8")

    # 64 packs files
    packs = store / "packs"
    packs.mkdir()
    for i in range(64):
        (packs / f"pack_{i:02d}.json").write_text("{}", encoding="utf-8")

    # 12 skill dirs x 11 files = 132 files (v1..v4 manifest+script + active/health/receipts)
    skill_ids: list[str] = []
    for s in range(12):
        sid = f"core-skill-{s:02d}"
        skill_ids.append(sid)
        sdir = store / sid
        sdir.mkdir()
        for v in (1, 2, 3, 4):
            (sdir / f"v{v}.manifest.json").write_text(
                json.dumps({"skill_id": sid, "version": v}), encoding="utf-8"
            )
            (sdir / f"v{v}_script.py").write_text(f"# v{v}\n", encoding="utf-8")
        (sdir / "active.json").write_text(
            json.dumps({"skill_id": sid, "active_version": 4, "active": True, "versions": [1, 2, 3, 4]}),
            encoding="utf-8",
        )
        (sdir / "health.json").write_text(json.dumps({"health_state": "healthy"}), encoding="utf-8")
        (sdir / "receipt.json").write_text(json.dumps({"ok": True}), encoding="utf-8")

    # 4 dirs x 7 files = 28 files
    for s in range(4):
        sid = f"util-skill-{s:02d}"
        skill_ids.append(sid)
        sdir = store / sid
        sdir.mkdir()
        for v in (1, 2):
            (sdir / f"v{v}.manifest.json").write_text(
                json.dumps({"skill_id": sid, "version": v}), encoding="utf-8"
            )
            (sdir / f"v{v}_script.py").write_text(f"# v{v}\n", encoding="utf-8")
        (sdir / "active.json").write_text(
            json.dumps({"skill_id": sid, "active_version": 2, "active": True, "versions": [1, 2]}),
            encoding="utf-8",
        )
        (sdir / "health.json").write_text(json.dumps({"health_state": "healthy"}), encoding="utf-8")
        (sdir / "receipt.json").write_text(json.dumps({"ok": True}), encoding="utf-8")

    # 4 dirs x 5 files = 20 files
    for s in range(4):
        sid = f"mini-skill-{s:02d}"
        skill_ids.append(sid)
        sdir = store / sid
        sdir.mkdir()
        (sdir / "v1.manifest.json").write_text(
            json.dumps({"skill_id": sid, "version": 1}), encoding="utf-8"
        )
        (sdir / "v1_script.py").write_text("# v1\n", encoding="utf-8")
        (sdir / "active.json").write_text(
            json.dumps({"skill_id": sid, "active_version": 1, "active": True, "versions": [1]}),
            encoding="utf-8",
        )
        (sdir / "health.json").write_text(json.dumps({"health_state": "healthy"}), encoding="utf-8")
        (sdir / "receipt.json").write_text(json.dumps({"ok": True}), encoding="utf-8")

    # 1 staged file + 1 index file + 16 extra filler files in staged? No, keep exact structure:
    staged = store / "staged"
    staged.mkdir()
    (staged / "pending.json").write_text("{}", encoding="utf-8")

    # Top-level capability_index.json (total = 12+7+9+64+132+28+20+1+1 = 274; pad history to 290)
    for i in range(9, 25):
        (history / f"hist_{i:02d}.json").write_text("{}", encoding="utf-8")
    (store / "capability_index.json").write_text(
        json.dumps({"skills": {sid: {"active": True} for sid in skill_ids}}),
        encoding="utf-8",
    )
    return skill_ids


def test_compact_jsonl_rows_strips_pretty_whitespace_over_4kb(tmp_path: Path) -> None:
    target = tmp_path / "squads.jsonl"
    # Construct rows where compact JSON <= 4096B, but default json.dumps (with spaces) > 4096B.
    row1 = {"squad_id": "sq-6", "schema_version": "1.0", **{f"k{i:03d}": f"v{i:03d}" for i in range(260)}}
    row2 = {"squad_id": "sq-14", "schema_version": "1.0", **{f"m{i:03d}": f"x{i:03d}" for i in range(262)}}
    pretty1 = json.dumps(row1, ensure_ascii=False)
    pretty2 = json.dumps(row2, ensure_ascii=False)
    compact1 = json.dumps(row1, separators=(",", ":"), ensure_ascii=False)
    compact2 = json.dumps(row2, separators=(",", ":"), ensure_ascii=False)
    assert len(compact1.encode("utf-8")) <= 4096 < len(pretty1.encode("utf-8"))
    assert len(compact2.encode("utf-8")) <= 4096 < len(pretty2.encode("utf-8"))

    target.write_text(pretty1 + "\n" + pretty2 + "\n", encoding="utf-8")

    res = compact_jsonl_rows(target, max_row_bytes=4096)
    assert res["ok"] is True
    assert res["rows_total"] == 2
    assert res["rows_compacted"] == 2
    assert res["max_row_bytes_before"] > 4096
    assert res["max_row_bytes_after"] <= 4096

    for line in target.read_text(encoding="utf-8").splitlines():
        assert len(line.encode("utf-8")) <= 4096
        parsed = json.loads(line)
        assert "squad_id" in parsed
        assert parsed["schema_version"] == "1.0"


def test_compact_jsonl_rows_heavy_escaping_converges_under_4kb(tmp_path: Path) -> None:
    target = tmp_path / "squads.jsonl"
    heavy_text = 'line\n"quoted"\\path\tend\n' * 180 + "日本語🚀" * 120
    row = {
        "squad_id": "sq-escaped",
        "schema_version": "1.0",
        "role": "builder",
        "notes": heavy_text,
        "extra_list": [heavy_text[:400]] * 10,
    }
    target.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")

    res = compact_jsonl_rows(target, max_row_bytes=4096)
    assert res["ok"] is True
    assert res["rows_compacted"] == 1
    assert res["max_row_bytes_after"] <= 4096

    out_line = target.read_text(encoding="utf-8").strip()
    assert len(out_line.encode("utf-8")) <= 4096
    parsed = json.loads(out_line)
    assert parsed["squad_id"] == "sq-escaped"
    assert parsed["schema_version"] == "1.0"
    assert parsed["role"] == "builder"


def test_run_bom_and_jsonl_compaction_scans_squads_jsonl(tmp_path: Path) -> None:
    squads = tmp_path / ".ops" / "specialization" / "squads.jsonl"
    squads.parent.mkdir(parents=True)
    row = {"squad_id": "sq-top", "schema_version": "1.0", **{f"k{i:03d}": f"v{i:03d}" for i in range(260)}}
    squads.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")

    report = run_bom_and_jsonl_compaction(tmp_path, max_row_bytes=4096)
    assert report["ok"] is True
    assert ".ops/specialization/squads.jsonl" in report["jsonl_compaction"]
    entry = report["jsonl_compaction"][".ops/specialization/squads.jsonl"]
    assert entry["rows_compacted"] == 1
    assert entry["max_row_bytes_after"] <= 4096
    assert len(squads.read_text(encoding="utf-8").strip().encode("utf-8")) <= 4096


def test_run_store_gc_prunes_ssdepot_like_store_under_200_preserving_active(tmp_path: Path) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    skill_ids = _build_ssdepot_like_store(store)
    before = _count_files(store)
    assert before == 290

    report = run_store_gc(store, repair_hashes=False, rebuild_index=False, max_total_files=199)
    assert report["ok"] is True
    assert report["total_files_before"] == 290
    assert report["migration_backups_pruned"] == 5
    assert report["canary_receipts_pruned"] == 10
    after = _count_files(store)
    assert after < 200
    assert report["total_files_after"] == after

    # Every active skill retains active.json and its active version manifest + script.
    for sid in skill_ids:
        sdir = store / sid
        active_path = sdir / "active.json"
        assert active_path.is_file()
        active_ver = json.loads(active_path.read_text(encoding="utf-8"))["active_version"]
        assert (sdir / f"v{active_ver}.manifest.json").is_file()
        assert (sdir / f"v{active_ver}_script.py").is_file()


def test_run_store_gc_dry_run_does_not_delete_files(tmp_path: Path) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    _build_ssdepot_like_store(store)
    before = _count_files(store)
    assert before == 290

    report = run_store_gc(
        store,
        dry_run=True,
        repair_hashes=False,
        rebuild_index=False,
        max_total_files=199,
    )
    assert report["ok"] is True
    assert report["migration_backups_pruned"] == 5
    assert report["canary_receipts_pruned"] == 10
    assert report["total_files_after"] < 200
    assert _count_files(store) == before
