"""Regression tests for FIELD P1-1 (HOLLOW_TELEPHONE_CHAIN retire race) and P1-6 (Godot 4 stack)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.stack_profiler import profile_repo
from fractalpus.vitals.checks_topology import _check_topology_parallelism


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8", newline="\n")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def test_four_parallel_l2s_with_three_retired_has_zero_hollow_chain_alarms(
    tmp_path: Path,
) -> None:
    """When 3 of 4 parallel L2 siblings are cleanly retired, no false alarm fires."""
    ops = tmp_path / ".ops"
    shift_dir = ops / "shifts" / "shift-wave"

    _write_json(
        shift_dir / "l1.json",
        {
            "cid": "l1-wave",
            "level": "L1",
            "role": "domain_lead",
            "status": "active",
            "children": ["l2-a", "l2-b", "l2-c", "l2-d"],
        },
    )
    for idx, cid in enumerate(("l2-a", "l2-b", "l2-c")):
        _write_json(
            shift_dir / f"{cid}.json",
            {
                "cid": cid,
                "level": "L2",
                "parent_cid": "l1-wave",
                "role": "builder",
                "status": "retired",
                "retired": True,
                "slot": f"slot-{idx}",
            },
        )
    # 4th active L2 forced into L2 -> 1 L3 under strict l2_enforce_mode.
    _write_json(
        shift_dir / "l2-d.json",
        {
            "cid": "l2-d",
            "level": "L2",
            "parent_cid": "l1-wave",
            "role": "builder",
            "status": "active",
            "children": ["l3-d1"],
        },
    )
    _write_json(
        shift_dir / "l3-d1.json",
        {
            "cid": "l3-d1",
            "level": "L3",
            "parent_cid": "l2-d",
            "role": "builder",
            "status": "active",
            "children": [],
        },
    )

    detail, alarms = _check_topology_parallelism(repo_root=tmp_path, ops_dir=ops)
    assert detail["alarm_counts"]["HOLLOW_TELEPHONE_CHAIN"] == 0
    assert not any(a["code"] == "HOLLOW_TELEPHONE_CHAIN" for a in alarms)


def test_real_serial_1_to_1_to_1_chain_still_triggers_hollow_chain_alarm(
    tmp_path: Path,
) -> None:
    """A genuine serial L1 -> L2 -> L3 chain with no fan-out still triggers the alarm."""
    ops = tmp_path / ".ops"
    shift_dir = ops / "shifts" / "shift-serial"

    _write_json(
        shift_dir / "l1.json",
        {
            "cid": "l1-serial",
            "level": "L1",
            "role": "domain_lead",
            "status": "active",
            "children": ["l2-serial"],
        },
    )
    _write_json(
        shift_dir / "l2.json",
        {
            "cid": "l2-serial",
            "level": "L2",
            "parent_cid": "l1-serial",
            "role": "builder",
            "status": "active",
            "children": ["l3-serial"],
        },
    )
    _write_json(
        shift_dir / "l3.json",
        {
            "cid": "l3-serial",
            "level": "L3",
            "parent_cid": "l2-serial",
            "role": "builder",
            "status": "active",
            "children": [],
        },
    )

    detail, alarms = _check_topology_parallelism(repo_root=tmp_path, ops_dir=ops)
    assert detail["alarm_counts"]["HOLLOW_TELEPHONE_CHAIN"] == 1
    assert any(a["code"] == "HOLLOW_TELEPHONE_CHAIN" for a in alarms)


def test_retired_siblings_via_parent_cid_only_preserve_fanout(tmp_path: Path) -> None:
    """Even when the L1 record omits explicit `children`, retired siblings keep fan-out >= 2."""
    ops = tmp_path / ".ops"
    shift_dir = ops / "shifts" / "shift-parent-ref"

    _write_json(
        shift_dir / "l1.json",
        {
            "cid": "l1-pref",
            "level": "L1",
            "role": "domain_lead",
            "status": "active",
        },
    )
    for cid in ("l2-1", "l2-2", "l2-3"):
        _write_json(
            shift_dir / f"{cid}.json",
            {
                "cid": cid,
                "level": "L2",
                "parent_cid": "l1-pref",
                "status": "retired",
                "retired": True,
            },
        )
    _write_json(
        shift_dir / "l2-4.json",
        {
            "cid": "l2-4",
            "level": "L2",
            "parent_cid": "l1-pref",
            "status": "active",
            "children": ["l3-4"],
        },
    )
    _write_json(
        shift_dir / "l3-4.json",
        {
            "cid": "l3-4",
            "level": "L3",
            "parent_cid": "l2-4",
            "status": "active",
            "children": [],
        },
    )

    detail, alarms = _check_topology_parallelism(repo_root=tmp_path, ops_dir=ops)
    assert detail["alarm_counts"]["HOLLOW_TELEPHONE_CHAIN"] == 0
    assert not any(a["code"] == "HOLLOW_TELEPHONE_CHAIN" for a in alarms)


def test_godot_project_detected_with_gdscript_and_headless_commands(
    tmp_path: Path,
) -> None:
    """A pure Godot 4 repo (`project.godot` + `src/main.gd`) detects godot & gdscript."""
    _write_text(
        tmp_path / "project.godot",
        'config_version=5\n[application]\nconfig/name="DemoGame"\n',
    )
    _write_text(
        tmp_path / "src" / "main.gd",
        "extends Node\n\nfunc _ready() -> void:\n\tpass\n",
    )
    # Cached engine directory must be pruned cleanly.
    _write_text(
        tmp_path / ".godot" / "editor" / "ignored.gd",
        "extends Node\n",
    )

    report = profile_repo(tmp_path, emit_ledger=False)
    overlay = report.to_init_overlay()["stack_profile"]

    assert "godot" in overlay["detected_stacks"]
    assert "gdscript" in report.domain_cartridges
    assert "godot-headless-check" in report.smartscripts
    assert any("godot --headless" in cmd for cmd in report.recommended_commands["verify"])
    assert any("godot --headless" in cmd for cmd in report.recommended_commands["test"])
    assert "project.godot" in report.stacks[0].evidence_files
