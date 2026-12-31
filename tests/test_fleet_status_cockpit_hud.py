"""Behavioral tests for compact fleet status cockpit and HUD organ audit."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.status_reader import format_fleet, read_fleet_status
from fractalpus.status_reader import main as status_main
from fractalpus.vitals.live_hud_receipt_generator import generate_organ_activation_audit


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_fleet_status_reports_lanes_prs_leases_and_stalled_children(tmp_path: Path, capsys) -> None:
    ops = tmp_path / ".ops"
    shifts = ops / "shifts"
    now_dt = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
    now_epoch = now_dt.timestamp()

    # Active L0, L1, L2, and a silent >20m stalled L3 child
    _write_json(
        shifts / "l0_main.json",
        {
            "level": "L0",
            "slot": "l0-exec",
            "role": "orchestrator",
            "status": "active",
            "updated_utc": (now_dt - timedelta(minutes=2)).isoformat(),
        },
    )
    _write_json(
        shifts / "l1_core.json",
        {
            "level": "L1",
            "slot": "l1-core",
            "status": "working",
            "updated_utc": (now_dt - timedelta(minutes=5)).isoformat(),
        },
    )
    _write_json(
        shifts / "l2_lf.json",
        {
            "level": "L2",
            "slot": "l2-lf",
            "status": "active",
            "updated_utc": (now_dt - timedelta(minutes=10)).isoformat(),
        },
    )
    _write_json(
        shifts / "l3_stalled.json",
        {
            "level": "L3",
            "slot": "lf1-stalled",
            "status": "working",
            "updated_utc": (now_dt - timedelta(minutes=35)).isoformat(),
        },
    )
    # Completed lane should be excluded from active fleet table
    _write_json(
        shifts / "l3_done.json",
        {
            "level": "L3",
            "slot": "lf0-done",
            "status": "completed",
            "updated_utc": (now_dt - timedelta(minutes=60)).isoformat(),
        },
    )
    # Debris file must be ignored / never scanned
    (shifts / "old_card.staleness.json").write_text("{not valid json", encoding="utf-8")

    _write_json(
        ops / "open_prs.json",
        [{"number": 6055, "title": "Fleet status cockpit", "status": "open"}],
    )
    _write_json(
        ops / "leases.json",
        {"leases": [{"owner": "lf1-6055", "path": "fractalpus/status_reader.py"}]},
    )

    t0 = time.perf_counter()
    fleet = read_fleet_status(tmp_path, now_epoch=now_epoch)
    elapsed_s = time.perf_counter() - t0

    assert elapsed_s < 2.0
    assert fleet["schema_version"] == "fleet_status.v1"
    slots = [ln["slot"] for ln in fleet["lanes"]]
    assert slots == ["l0-exec", "l1-core", "l2-lf", "lf1-stalled"]
    assert "lf0-done" not in slots
    assert "old_card.staleness" not in slots
    assert len(fleet["stalled_children"]) == 1
    assert fleet["stalled_children"][0]["slot"] == "lf1-stalled"
    assert len(fleet["open_prs"]) == 1
    assert len(fleet["leases"]) == 1

    rendered = format_fleet(fleet)
    assert "FLEET |" in rendered
    assert "L0 | l0-exec" in rendered
    assert "L1 | l1-core" in rendered
    assert "L2 | l2-lf" in rendered
    assert "L3 | lf1-stalled" in rendered
    assert "[STALLED >20m]" in rendered
    assert "#6055" in rendered
    assert "lf1-6055 -> fractalpus/status_reader.py" in rendered

    rc = status_main(["--fleet", "--repo", str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "FLEET |" in out
    assert "l0-exec" in out
    assert "old_card.staleness" not in out


def test_organ_activation_audit_no_vacuous_fallback_in_downstream_repo(tmp_path: Path) -> None:
    audit = generate_organ_activation_audit(tmp_path)
    assert audit["total_count"] == 0
    assert audit["active_count"] == 0
    assert audit["ratio"] == 0.0
    assert audit["organs"] == []


def test_organ_activation_audit_counts_real_cells(tmp_path: Path) -> None:
    cmds = tmp_path / "fractalpus" / "commands"
    cmds.mkdir(parents=True)
    (cmds / "alpha_cmd.py").write_text("COMMAND_SPEC = {'name': 'alpha'}\n", encoding="utf-8")
    (cmds / "empty_cmd.py").write_text("# placeholder without spec\n", encoding="utf-8")

    vitals = tmp_path / "fractalpus" / "vitals"
    vitals.mkdir(parents=True)
    (vitals / "heartbeat.py").write_text("ok = True\n", encoding="utf-8")
    (vitals / "_internal.py").write_text("ignored = True\n", encoding="utf-8")

    audit = generate_organ_activation_audit(tmp_path)
    assert audit["total_count"] == 3
    assert audit["active_count"] == 2
    assert audit["ratio"] == round(2 / 3, 4)
