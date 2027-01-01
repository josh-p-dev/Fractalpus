"""Behavioral tests for EJ-3 SmartScripts store GC defaults and strict 4KB squads.jsonl cap."""

from __future__ import annotations

import json
import os
from pathlib import Path

from fractalpus.smartscripts.store_gc import run_store_gc
from fractalpus.specialization.store import SpecializationStore, compact_squads_jsonl


def _count_files(root: Path) -> int:
    return sum(1 for p in root.rglob("*") if p.is_file())


def _build_278_file_store(store: Path) -> list[str]:
    """Build a 278-file SmartScripts fixture:
    - 13 skills x (5 version pairs + active/health/receipt = 13 files) = 169
    - 12 canary receipts = 12
    - 7 migration backups = 7
    - 89 pack files = 89
    - 1 capability_index.json = 1
    Total = 278
    """
    store.mkdir(parents=True, exist_ok=True)

    canary = store / ".canary_receipts"
    canary.mkdir()
    for i in range(12):
        f = canary / f"receipt_{i:02d}.json"
        f.write_text(json.dumps({"idx": i}), encoding="utf-8")
        os.utime(f, (1700000000 + i, 1700000000 + i))

    mig = store / ".migration_backups"
    mig.mkdir()
    for i in range(7):
        f = mig / f"backup_{i:02d}.json"
        f.write_text(json.dumps({"idx": i}), encoding="utf-8")
        os.utime(f, (1700000000 + i, 1700000000 + i))

    packs = store / "packs"
    packs.mkdir()
    for i in range(89):
        (packs / f"pack_{i:02d}.json").write_text("{}", encoding="utf-8")

    skill_ids: list[str] = []
    versions = (263, 264, 265, 266, 267)
    for s in range(13):
        sid = f"skill-{s:02d}"
        skill_ids.append(sid)
        sdir = store / sid
        sdir.mkdir()
        for v in versions:
            (sdir / f"v{v}.manifest.json").write_text(
                json.dumps({"skill_id": sid, "version": v}),
                encoding="utf-8",
            )
            (sdir / f"v{v}_script.py").write_text(f"# {sid} v{v}\n", encoding="utf-8")
        (sdir / "active.json").write_text(
            json.dumps(
                {
                    "skill_id": sid,
                    "active_version": 267,
                    "active": True,
                    "versions": list(versions),
                }
            ),
            encoding="utf-8",
        )
        (sdir / "health.json").write_text(
            json.dumps({"health_state": "healthy"}),
            encoding="utf-8",
        )
        (sdir / "receipt.json").write_text(
            json.dumps({"ok": True}),
            encoding="utf-8",
        )

    (store / "capability_index.json").write_text(
        json.dumps({"skills": {sid: {"active": True} for sid in skill_ids}}),
        encoding="utf-8",
    )
    return skill_ids


def _build_sized_squad_row(squad_id: str, target_bytes: int) -> dict[str, object]:
    """Construct a squad dict whose compact UTF-8 JSON representation is target_bytes long."""
    row: dict[str, object] = {
        "squad_id": squad_id,
        "schema_version": "1.0",
        "name": f"Squad {squad_id}",
        "role": "builder",
        "status": "active",
        "description": "",
    }
    base_len = len(json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    pad_len = max(0, target_bytes - base_len)
    row["description"] = "a" * pad_len
    actual_len = len(json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    assert actual_len == target_bytes
    return row


def test_278_file_store_compacts_under_200_preserving_active(tmp_path: Path) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    skill_ids = _build_278_file_store(store)
    assert _count_files(store) == 278

    report = run_store_gc(store, repair_hashes=False, rebuild_index=False)
    assert report["ok"] is True
    assert report["total_files_before"] == 278
    assert report["canary_receipts_pruned"] == 10
    assert report["migration_backups_pruned"] == 5

    after = _count_files(store)
    assert after < 200
    assert report["total_files_after"] == after

    for sid in skill_ids:
        sdir = store / sid
        active_path = sdir / "active.json"
        assert active_path.is_file()
        active_ver = json.loads(active_path.read_text(encoding="utf-8"))["active_version"]
        assert active_ver == 267
        assert (sdir / f"v{active_ver}.manifest.json").is_file()
        assert (sdir / f"v{active_ver}_script.py").is_file()
        for stale_ver in (263, 264, 265, 266):
            assert not (sdir / f"v{stale_ver}.manifest.json").exists()
            assert not (sdir / f"v{stale_ver}_script.py").exists()


def test_version_snapshot_pruning_default_and_keep_versions_alias(tmp_path: Path) -> None:
    versions = (263, 264, 265, 266, 267)

    # Default retain_versions=1 keeps only active version 267.
    store_default = tmp_path / "default_store"
    sdir_default = store_default / "alpha"
    sdir_default.mkdir(parents=True)
    for v in versions:
        (sdir_default / f"v{v}.manifest.json").write_text(
            json.dumps({"skill_id": "alpha", "version": v}),
            encoding="utf-8",
        )
        (sdir_default / f"v{v}_script.py").write_text(f"# v{v}\n", encoding="utf-8")
    (sdir_default / "active.json").write_text(
        json.dumps({"skill_id": "alpha", "active_version": 267, "active": True}),
        encoding="utf-8",
    )
    (store_default / "capability_index.json").write_text(
        json.dumps({"skills": {"alpha": {"active": True}}}),
        encoding="utf-8",
    )

    rep_default = run_store_gc(store_default, repair_hashes=False, rebuild_index=False)
    assert rep_default["ok"] is True
    assert (sdir_default / "v267.manifest.json").is_file()
    assert (sdir_default / "v267_script.py").is_file()
    for stale_ver in (263, 264, 265, 266):
        assert not (sdir_default / f"v{stale_ver}.manifest.json").exists()
        assert not (sdir_default / f"v{stale_ver}_script.py").exists()

    # Optional keep_versions=2 alias keeps 266 and 267, deleting 263..265.
    store_alias = tmp_path / "alias_store"
    sdir_alias = store_alias / "beta"
    sdir_alias.mkdir(parents=True)
    for v in versions:
        (sdir_alias / f"v{v}.manifest.json").write_text(
            json.dumps({"skill_id": "beta", "version": v}),
            encoding="utf-8",
        )
        (sdir_alias / f"v{v}_script.py").write_text(f"# v{v}\n", encoding="utf-8")
    (sdir_alias / "active.json").write_text(
        json.dumps({"skill_id": "beta", "active_version": 267, "active": True}),
        encoding="utf-8",
    )
    (store_alias / "capability_index.json").write_text(
        json.dumps({"skills": {"beta": {"active": True}}}),
        encoding="utf-8",
    )

    rep_alias = run_store_gc(
        store_alias,
        keep_versions=2,
        repair_hashes=False,
        rebuild_index=False,
    )
    assert rep_alias["ok"] is True
    for kept_ver in (266, 267):
        assert (sdir_alias / f"v{kept_ver}.manifest.json").is_file()
        assert (sdir_alias / f"v{kept_ver}_script.py").is_file()
    for stale_ver in (263, 264, 265):
        assert not (sdir_alias / f"v{stale_ver}.manifest.json").exists()
        assert not (sdir_alias / f"v{stale_ver}_script.py").exists()


def test_dot_dirs_keep_latest_two_by_default(tmp_path: Path) -> None:
    store = tmp_path / "dot_store"
    canary = store / ".canary_receipts"
    mig = store / ".migration_backups"
    canary.mkdir(parents=True)
    mig.mkdir(parents=True)

    for i in range(12):
        f = canary / f"receipt_{i:02d}.json"
        f.write_text(json.dumps({"idx": i}), encoding="utf-8")
        os.utime(f, (1700001000 + i, 1700001000 + i))

    for i in range(7):
        f = mig / f"backup_{i:02d}.json"
        f.write_text(json.dumps({"idx": i}), encoding="utf-8")
        os.utime(f, (1700002000 + i, 1700002000 + i))

    (store / "capability_index.json").write_text(json.dumps({"skills": {}}), encoding="utf-8")

    report = run_store_gc(store, repair_hashes=False, rebuild_index=False)
    assert report["ok"] is True
    assert report["canary_receipts_pruned"] == 10
    assert report["migration_backups_pruned"] == 5

    remaining_canaries = sorted(p.name for p in canary.iterdir() if p.is_file())
    remaining_backups = sorted(p.name for p in mig.iterdir() if p.is_file())
    assert remaining_canaries == ["receipt_10.json", "receipt_11.json"]
    assert remaining_backups == ["backup_05.json", "backup_06.json"]


def test_save_squads_jsonl_clamps_oversized_rows_to_4096_bytes(tmp_path: Path) -> None:
    store = SpecializationStore(
        tmp_path / "specialization",
        resolve_worktree=False,
        auto_evolve=False,
    )
    row_4197 = _build_sized_squad_row("sq-4197", 4197)
    row_4226 = _build_sized_squad_row("sq-4226", 4226)
    heavy = 'quote"\\slash\nline\tend\n' * 160 + "日本語🚀" * 120
    row_utf8 = {
        "squad_id": "sq-utf8",
        "schema_version": "1.0",
        "name": "Unicode Squad",
        "role": "verifier",
        "status": "active",
        "notes": heavy,
        "extras": [heavy[:300]] * 8,
    }

    out_path = store.save_squads_jsonl([row_4197, row_4226, row_utf8])
    raw = out_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")

    lines = raw.decode("utf-8").splitlines()
    assert len(lines) == 3

    expected_meta = [
        ("sq-4197", "1.0", "Squad sq-4197", "builder", "active"),
        ("sq-4226", "1.0", "Squad sq-4226", "builder", "active"),
        ("sq-utf8", "1.0", "Unicode Squad", "verifier", "active"),
    ]
    for line, (sid, ver, name, role, status) in zip(lines, expected_meta, strict=True):
        assert len(line.encode("utf-8")) <= 4096
        parsed = json.loads(line)
        assert parsed["squad_id"] == sid
        assert parsed["schema_version"] == ver
        assert parsed["name"] == name
        assert parsed["role"] == role
        assert parsed["status"] == status


def test_compact_squads_jsonl_compacts_handles_missing_and_is_idempotent(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.jsonl"
    missing_res = compact_squads_jsonl(missing)
    assert missing_res == {
        "ok": True,
        "path": str(missing),
        "rows_total": 0,
        "rows_compacted": 0,
        "max_row_bytes_before": 0,
        "max_row_bytes_after": 0,
        "bytes_before": 0,
        "bytes_after": 0,
        "invalid_lines": 0,
    }
    assert not missing.exists()

    target = tmp_path / "squads.jsonl"
    row_4197 = _build_sized_squad_row("sq-4197", 4197)
    row_4226 = _build_sized_squad_row("sq-4226", 4226)
    row_small = {
        "squad_id": "sq-small",
        "schema_version": "1.0",
        "name": "Small Squad",
        "role": "reviewer",
        "status": "active",
    }
    raw_input = (
        "\ufeff"
        + json.dumps(row_4197, ensure_ascii=False)
        + "\n\n"
        + json.dumps(row_4226, ensure_ascii=False)
        + "\n   \n"
        + json.dumps(row_small, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    )
    target.write_bytes(raw_input.encode("utf-8"))

    first = compact_squads_jsonl(target)
    assert first["ok"] is True
    assert first["rows_total"] == 3
    assert first["rows_compacted"] == 2
    assert first["max_row_bytes_before"] > 4096
    assert first["max_row_bytes_after"] <= 4096
    assert first["invalid_lines"] == 0

    after_first_bytes = target.read_bytes()
    after_first_mtime_ns = target.stat().st_mtime_ns
    assert not after_first_bytes.startswith(b"\xef\xbb\xbf")

    parsed_rows = []
    for line in after_first_bytes.decode("utf-8").splitlines():
        assert len(line.encode("utf-8")) <= 4096
        parsed_rows.append(json.loads(line))
    assert [r["squad_id"] for r in parsed_rows] == ["sq-4197", "sq-4226", "sq-small"]
    assert all(r["schema_version"] == "1.0" for r in parsed_rows)

    second = compact_squads_jsonl(target)
    assert second["ok"] is True
    assert second["rows_total"] == 3
    assert second["rows_compacted"] == 0
    assert second["max_row_bytes_after"] <= 4096
    assert second["bytes_before"] == second["bytes_after"]
    assert target.read_bytes() == after_first_bytes
    assert target.stat().st_mtime_ns == after_first_mtime_ns
