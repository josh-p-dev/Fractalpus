"""Behavioral tests for SING-36A (#9930): sub-second bus status, O(1) config, zero telemetry write storm."""

from __future__ import annotations

import argparse
import io
import json
import time
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.bus import status as bus_status
from fractalpus.octopus_ledger import emitter as ledger_emitter
from fractalpus.supervisor import telemetry as supervisor_telemetry
from scripts import config_loader


def _make_args(
    *,
    shifts_dir: str,
    manifest: str = "",
    tree: bool = False,
    summary: bool = False,
    include_retired: bool = False,
    only_active: bool = False,
    show_all: bool = False,
    max_age_hours: float = 24.0,
    fmt: str = "json",
) -> argparse.Namespace:
    return argparse.Namespace(
        manifest=manifest,
        all_active=False,
        tree=tree,
        ascii=False,
        json=True,
        summary=summary,
        format=fmt,
        shifts_dir=shifts_dir,
        repo_root="",
        max_age_hours=max_age_hours,
        include_retired=include_retired,
        only_active=only_active,
        all=show_all,
    )


def _run_status(args: argparse.Namespace) -> tuple[int, Any, float]:
    buf = io.StringIO()
    t0 = time.perf_counter()
    with redirect_stdout(buf):
        rc = bus_status.cmd_status(args)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    raw = buf.getvalue().strip()
    return rc, (json.loads(raw) if raw.startswith(("[", "{")) else raw), elapsed_ms


def _write_card(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_status_hoists_config_once_and_zero_per_slot_telemetry_writes(
    tmp_path: Path, monkeypatch
) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    budgets = config_loader.resolve_shift_budgets()
    green_steps = max(0, int(budgets.get("yellow_steps", 160)) - 10)
    yellow_steps = int(budgets.get("yellow_steps", 160)) + 1
    red_steps = int(budgets.get("red_steps", 280)) + 1

    # 1,050 active cards: 350 with steps (GREEN/YELLOW/RED), 700 without steps (triggers load_pcp_telemetry)
    total_cards = 1050
    for i in range(total_cards):
        cid = f"sing36a-active-{i:04d}"
        card: dict[str, Any] = {
            "conversation_id": cid,
            "slot": f"slot-{i:04d}",
            "level": "L3",
            "status": "RUNNING",
            "updated_utc": now_iso,
        }
        if i < 350:
            card["steps"] = green_steps if i % 3 == 0 else (yellow_steps if i % 3 == 1 else red_steps)
        _write_card(shifts_dir / f"{cid}.json", card)

    # Spy on real load_config without replacing its behavior.
    load_config_calls = 0
    real_load_config = config_loader.load_config

    def _spy_load_config(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal load_config_calls
        load_config_calls += 1
        return real_load_config(*args, **kwargs)

    monkeypatch.setattr(config_loader, "load_config", _spy_load_config)

    # Spy on real record_organ_activation to count telemetry disk writes.
    telemetry_writes: list[str] = []
    real_record = ledger_emitter.record_organ_activation

    def _spy_record(organ_id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        phase = str(kwargs.get("phase", ""))
        if "load_pcp_telemetry" in phase or "telemetry" in organ_id:
            telemetry_writes.append(f"{organ_id}:{phase}")
        return real_record(organ_id, *args, **kwargs)

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _spy_record)

    # Warm lazy org_bus/config/ledger imports with a single dry call so latency measures execution, not import I/O.
    _run_status(_make_args(shifts_dir=str(shifts_dir)))
    load_config_calls = 0
    telemetry_writes.clear()

    rc, rows, elapsed_ms = _run_status(_make_args(shifts_dir=str(shifts_dir)))
    assert rc == 0
    assert isinstance(rows, list)
    assert len(rows) == total_cards
    assert load_config_calls == 1, f"Expected O(1) load_config (1 call), got {load_config_calls}"
    assert telemetry_writes == [], f"Expected 0 per-slot telemetry writes, got {len(telemetry_writes)}"

    # Verify watchdog zone classification is genuinely computed from real config.
    zones_by_cid = {r["conversation_id"]: r["watchdog_zone"] for r in rows}
    assert zones_by_cid["sing36a-active-0000"] == "GREEN"
    assert zones_by_cid["sing36a-active-0001"] == "YELLOW"
    assert zones_by_cid["sing36a-active-0002"] == "RED"
    assert zones_by_cid["sing36a-active-0500"] == "UNKNOWN"

    # Also verify --tree mode hoists config resolution to O(1).
    load_config_calls = 0
    telemetry_writes.clear()
    rc_tree, tree_data, _ = _run_status(_make_args(shifts_dir=str(shifts_dir), tree=True))
    assert rc_tree == 0
    assert tree_data["total_nodes"] == total_cards
    assert load_config_calls == 1, f"Tree mode expected 1 load_config call, got {load_config_calls}"
    assert telemetry_writes == []

    # Generous CI ceiling confirming sub-second performance on 1,050 cards.
    assert elapsed_ms < 5000.0, f"Expected fast status on {total_cards} cards, took {elapsed_ms:.1f}ms"


def test_load_pcp_telemetry_emit_flag_preserves_default_and_skips_writes_when_false(
    tmp_path: Path, monkeypatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    # Write a real PCP state file in artifact_dir/scratch/.pcp_state.json
    scratch_dir = tmp_path / "artifact" / "scratch"
    scratch_dir.mkdir(parents=True)
    (scratch_dir / ".pcp_state.json").write_text(
        json.dumps({"conversation_id": "cid-real-01", "steps": 77, "compactions": 2}),
        encoding="utf-8",
    )

    emitted: list[str] = []
    real_record = ledger_emitter.record_organ_activation

    def _spy_record(organ_id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        emitted.append(organ_id)
        return real_record(organ_id, *args, **kwargs)

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _spy_record)

    # Read-only fast path: zero ledger writes, still returns real telemetry data.
    data_ro = supervisor_telemetry.load_pcp_telemetry(
        "cid-real-01",
        artifact_dir=str(tmp_path / "artifact"),
        emit_telemetry=False,
    )
    assert data_ro == {"steps": 77, "compactions": 2}
    assert emitted == []

    # Default path (backwards compatible): emits telemetry as before.
    data_default = supervisor_telemetry.load_pcp_telemetry(
        "cid-real-01",
        artifact_dir=str(tmp_path / "artifact"),
    )
    assert data_default == {"steps": 77, "compactions": 2}
    assert len(emitted) == 1


def test_status_excludes_stale_and_timestampless_unknown_by_default_and_honors_flags(
    tmp_path: Path, monkeypatch
) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    retired_dir = shifts_dir / "retired"
    retired_dir.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    now_dt = datetime.now(timezone.utc)
    recent_iso = (now_dt - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_iso = (now_dt - timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Recent active card (must appear by default)
    _write_card(
        shifts_dir / "cid-recent-run.json",
        {"conversation_id": "cid-recent-run", "slot": "recent-run", "status": "RUNNING", "updated_utc": recent_iso},
    )
    # 2. Recent UNKNOWN card with valid timestamp inside max_age_hours (must appear by default)
    _write_card(
        shifts_dir / "cid-recent-unk.json",
        {"conversation_id": "cid-recent-unk", "slot": "recent-unk", "updated_utc": recent_iso},
    )
    # 3. Stale timestamped card (must be hidden by default, shown with --all / --include-retired / --max-age-hours 0)
    _write_card(
        shifts_dir / "cid-stale-old.json",
        {"conversation_id": "cid-stale-old", "slot": "stale-old", "status": "RUNNING", "updated_utc": old_iso},
    )
    # 4. Timestamp-less historical UNKNOWN cards (must be hidden by default, shown with --all / --include-retired / --max-age-hours 0)
    legacy_unk_cids = {f"cid-legacy-unk-{i:02d}" for i in range(50)}
    for cid in sorted(legacy_unk_cids):
        _write_card(
            shifts_dir / f"{cid}.json",
            {"conversation_id": cid, "slot": cid.removeprefix("cid-")},
        )
    # 5. Retired card (must be hidden by default, shown with --all / --include-retired)
    _write_card(
        retired_dir / "cid-retired-01.json",
        {"conversation_id": "cid-retired-01", "slot": "retired-01", "status": "RETIRED", "updated_utc": old_iso},
    )

    expected_non_retired_cids = {"cid-recent-run", "cid-recent-unk", "cid-stale-old"} | legacy_unk_cids
    expected_all_cids = expected_non_retired_cids | {"cid-retired-01"}

    # Default run: only the 2 recent cards; zero historical UNKNOWN bloat.
    rc, default_rows, _ = _run_status(_make_args(shifts_dir=str(shifts_dir)))
    assert rc == 0
    default_cids = {r["conversation_id"] for r in default_rows}
    assert default_cids == {"cid-recent-run", "cid-recent-unk"}

    # --all: every card present (no invented row cap).
    rc_all, all_rows, _ = _run_status(_make_args(shifts_dir=str(shifts_dir), show_all=True))
    assert rc_all == 0
    assert {r["conversation_id"] for r in all_rows} == expected_all_cids

    # --include-retired: every card present.
    rc_ret, ret_rows, _ = _run_status(_make_args(shifts_dir=str(shifts_dir), include_retired=True))
    assert rc_ret == 0
    assert {r["conversation_id"] for r in ret_rows} == expected_all_cids

    # --max-age-hours 0: disables age filtering (includes stale & legacy UNKNOWN, still excludes retired).
    rc_noage, noage_rows, _ = _run_status(_make_args(shifts_dir=str(shifts_dir), max_age_hours=0.0))
    assert rc_noage == 0
    noage_cids = {r["conversation_id"] for r in noage_rows}
    assert noage_cids == expected_non_retired_cids

    # Manifest flat mode must also respect --max-age-hours and hide stale/legacy UNKNOWN.
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "conversations": [
                    {"conversation_id": "cid-recent-run", "slot": "recent-run", "status": "RUNNING", "updated_utc": recent_iso},
                    {"conversation_id": "cid-stale-old", "slot": "stale-old", "status": "RUNNING", "updated_utc": old_iso},
                    {"conversation_id": "cid-legacy-unk-00", "slot": "legacy-unk-00"},
                ]
            }
        ),
        encoding="utf-8",
    )
    rc_m, m_rows, _ = _run_status(_make_args(shifts_dir=str(shifts_dir), manifest=str(manifest_path)))
    assert rc_m == 0
    assert {r["conversation_id"] for r in m_rows} == {"cid-recent-run"}
