"""Lean behavioral tests for sub-wave scoping in ``fractalpus.disk_guard``."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from fractalpus.disk_guard import PROTECTED_WAVE_NAMES, audit_and_reap_ops


def _write_aged_file(path: Path, payload: bytes, age_hours: float, now_epoch: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    ts = now_epoch - age_hours * 3600.0
    os.utime(path, (ts, ts))
    os.utime(path.parent, (ts, ts))


def test_subwave_reap_preserves_active_latest_and_shift_refs(tmp_path: Path) -> None:
    assert "v3_foom" in PROTECTED_WAVE_NAMES

    now = time.time()
    repo_root = tmp_path / "repo"
    ops_root = tmp_path / "ops"
    (repo_root / ".ops").mkdir(parents=True)
    (ops_root / "shifts").mkdir(parents=True)
    (ops_root / "bus").mkdir(parents=True)
    (ops_root / "briefs").mkdir(parents=True)

    # MISSION.json marks wave7 as active_wave.phase.
    (repo_root / ".ops" / "MISSION.json").write_text(
        json.dumps({"active_wave": {"wave": "v3_foom", "phase": "wave7_v340_polish"}}),
        encoding="utf-8",
    )

    old_w3_scratch = ops_root / "waves" / "v3_foom" / "wave3" / "lane_a" / "scratch" / "blob.bin"
    old_w5_ref = ops_root / "waves" / "v3_foom" / "wave5" / "lane_live" / "out.txt"
    old_w7_active = ops_root / "waves" / "v3_foom" / "wave7" / "lane_now" / "state.json"

    _write_aged_file(old_w3_scratch, b"x" * 4096, age_hours=72.0, now_epoch=now)
    _write_aged_file(old_w5_ref, b"y" * 2048, age_hours=72.0, now_epoch=now)
    _write_aged_file(old_w7_active, b"z" * 1024, age_hours=72.0, now_epoch=now)

    # Ensure sub-wave dirs themselves are also aged past min_age_hours.
    old_ts = now - 72.0 * 3600.0
    for d in (
        ops_root / "waves" / "v3_foom" / "wave3",
        ops_root / "waves" / "v3_foom" / "wave3" / "lane_a",
        ops_root / "waves" / "v3_foom" / "wave5",
        ops_root / "waves" / "v3_foom" / "wave5" / "lane_live",
        ops_root / "waves" / "v3_foom" / "wave7",
        ops_root / "waves" / "v3_foom" / "wave7" / "lane_now",
    ):
        os.utime(d, (old_ts, old_ts))

    # Active (non-terminal) shift card references wave5/lane_live.
    (ops_root / "shifts" / "live_shift.json").write_text(
        json.dumps(
            {
                "status": "active",
                "output_dir": str(ops_root / "waves" / "v3_foom" / "wave5" / "lane_live"),
            }
        ),
        encoding="utf-8",
    )

    dry = audit_and_reap_ops(
        ops_root,
        apply=False,
        min_age_hours=24.0,
        repo_root=repo_root,
        now_epoch=now,
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    cand_paths = {Path(item["path"]).name for item in dry["candidates"]}
    assert cand_paths == {"wave3"}

    prot_by_name = {Path(item["path"]).name: item["reason_code"] for item in dry["protected"]}
    assert prot_by_name["wave7"] == "active_subwave"
    assert prot_by_name["wave5"] == "active_shift_ref"

    applied = audit_and_reap_ops(
        ops_root,
        apply=True,
        min_age_hours=24.0,
        repo_root=repo_root,
        now_epoch=now,
    )
    assert applied["ok"] is True
    assert not (ops_root / "waves" / "v3_foom" / "wave3").exists()
    assert old_w5_ref.exists()
    assert old_w7_active.exists()
    assert (ops_root / "shifts" / "live_shift.json").exists()
    assert (ops_root / "bus").exists()
    assert (ops_root / "briefs").exists()


def test_protected_wave_without_subwaves_stays_protected(tmp_path: Path) -> None:
    now = time.time()
    ops_root = tmp_path / "ops"
    flat_file = ops_root / "waves" / "v3_foom" / "notes.txt"
    _write_aged_file(flat_file, b"keep-me", age_hours=72.0, now_epoch=now)
    old_ts = now - 72.0 * 3600.0
    os.utime(ops_root / "waves" / "v3_foom", (old_ts, old_ts))

    res = audit_and_reap_ops(ops_root, apply=False, min_age_hours=24.0, now_epoch=now)
    assert res["candidates"] == []
    assert any(
        Path(p["path"]).name == "v3_foom" and p["reason_code"] == "protected_name"
        for p in res["protected"]
    )
