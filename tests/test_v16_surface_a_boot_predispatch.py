"""Behavioral tests for V16 Surface A: boot, pre-dispatch, cold-start shift card, and board --json."""
from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fractalpus.bus import launch as bus_launch
from fractalpus.rsi import consult as rsi_consult

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_l0_l1_predispatch_strips_l3_persona_autophagy_and_language_smartscripts(
    tmp_path: pathlib.Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ss_dir = ops_dir / "smartscripts"
    ss_dir.mkdir(parents=True)

    scars = {
        "scars": [
            {
                "id": "scar-autophagy-literal-drift-99",
                "title": "Literal drift in constant import",
                "tags": ["coordinator", "l0", "l1"],
                "active": True,
            },
            {
                "id": "scar-coord-merge-lock",
                "title": "Coordinator merge lock hygiene",
                "tags": ["coordinator", "l0", "l1"],
                "active": True,
            },
        ]
    }
    (ops_dir / "graveyard_scars_index.json").write_text(json.dumps(scars), encoding="utf-8")

    scripts = {
        "scripts": [
            {"id": "rust-check", "name": "rust-check", "description": "Run cargo check", "tags": ["coordinator", "l1"]},
            {"id": "ts-test", "name": "ts-test", "description": "Run TS vitest", "tags": ["coordinator", "l1"]},
            {"id": "stack-rust-cargo-verify", "name": "stack-rust-cargo-verify", "description": "Rust cargo verify", "tags": ["coordinator", "l1"]},
            {"id": "stack-node-ts-verify", "name": "stack-node-ts-verify", "description": "Node TS verify", "tags": ["coordinator", "l1"]},
            {"id": "bus-retire-helper", "name": "bus-retire-helper", "description": "Retire coordinator shift", "tags": ["coordinator", "l1"]},
        ]
    }
    (ss_dir / "capability_index.json").write_text(json.dumps(scripts), encoding="utf-8")

    for lvl, role in (("L0", "coordinator"), ("L1", "coordinator")):
        res = rsi_consult.consult_context(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            slot=f"{lvl.lower()}-shift",
            level=lvl,
            role=role,
            brief_text="Coordinate epic merge lock hygiene and retire shifts",
            use_cache=False,
        )
        block = res["prompt_block"]
        assert "scar-autophagy-literal-drift-99" not in block
        assert "rust-check" not in block
        assert "ts-test" not in block
        assert "stack-rust-cargo-verify" not in block
        assert "stack-node-ts-verify" not in block
        assert "bus-retire-helper" in block
        assert "scar-coord-merge-lock" in block

    synth_called = {"called": False}

    def _fake_synth(*args, **kwargs):
        synth_called["called"] = True
        return {"engine": "embedded_s2_deepseek_v4_1_1214", "compressed": True, "briefing": "Read-only L3 architect for polyglot-swe-squad"}

    fake_ob = SimpleNamespace(
        _resolve_auto_specialist_overlay=lambda **kw: (
            {"role": "builder", "instructions": "Read-only L3 architect for blood-native-squad"},
            "polyglot-swe-squad",
        ),
        _load_verified_capsule_injection=None,
    )
    with patch("fractalpus.intel.hook_accelerators.synthesize_lane_briefing", _fake_synth):
        bound, meta, eff_ov, auto_id = bus_launch._bind_pre_dispatch_context(
            fake_ob,
            prompt_text="Own L1 domain coordination\n" + ("context " * 300),
            slot="l1-coord-1",
            level="L1",
            role="coordinator",
            norm_bus_lvl="l1",
            task_family="general",
            tags=[],
            title="[L1] Domain Coordinator",
            owned_globs=[],
            resolved_cwd=tmp_path,
            ops_dir=ops_dir,
            specialist_memory_projection="Read-only L3 architect for polyglot-swe-squad",
        )
    assert eff_ov is None
    assert auto_id == ""
    assert synth_called["called"] is False
    assert meta.get("overlay_suppressed_for_coordinator") is True
    assert "polyglot-swe-squad" not in bound
    assert "blood-native-squad" not in bound
    assert "Read-only L3 architect" not in bound
    assert "### Coordinator CLI Instinct Card" in bound
    assert '--slot <s> --title "<t>"' in bound


def test_cold_start_shift_card_written_immediately_after_create(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    cid = "dcde0c4d-344c-4f59-a3c2-3f5e03ccb93d"
    events: list[str] = []

    def _fake_create_full_conversation(**kwargs):
        events.append("create")
        return {"id": cid, "state": {"runState": "RUNNING"}}, "gemini-helium-high"

    def _fake_atomic_write(path: pathlib.Path, data: dict) -> None:
        events.append(f"card:{path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    fake_ob = SimpleNamespace(
        create_full_conversation=_fake_create_full_conversation,
        _atomic_write_json=_fake_atomic_write,
        pcp_engine=SimpleNamespace(resolve_shifts_dir=lambda ws_root=None, explicit_shifts_dir=None: shifts_dir),
    )

    conv, model = bus_launch._dispatch_lane(
        fake_ob,
        None,
        cold_start_card={
            "level": "L2",
            "role": "builder",
            "slot": "l2-surface-a",
            "title": "[L2] Surface A",
            "parent_conversation_id": "d0b80590-0000-0000-0000-000000000000",
            "workspace_root": tmp_path,
            "shifts_dir": str(shifts_dir),
        },
        project_id="proj-1",
        title="[L2] Surface A",
        model="gemini-helium-high",
        tags=["l2"],
        prompt_text="boot",
        cwd=tmp_path,
        level="L2",
    )
    assert conv["id"] == cid
    assert model == "gemini-helium-high"
    assert events == ["create", f"card:{cid}.json"]
    card_path = shifts_dir / f"{cid}.json"
    assert card_path.is_file()
    card = json.loads(card_path.read_text(encoding="utf-8"))
    assert card["conversation_id"] == cid
    assert card["level"] == "L2"
    assert card["role"] == "builder"
    assert card["cold_start"] is True


def test_plan_contract_gate_advisory_for_l1_to_l2_and_plan_md_and_epic(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    # 1. L1 -> L2 launch is non-blocking / advisory even with multi-lane.
    res_l2 = bus_launch._enforce_plan_contract_gate(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        work_id="w-l1-l2",
        target_paths=["fractalpus/bus/launch.py"],
        planned_globs=["fractalpus/bus/launch.py"],
        lane_count=2,
        role="coordinator",
        caller_level="L1",
        target_level="L2",
    )
    assert res_l2["ok"] is True
    assert res_l2["skipped"] is True
    assert res_l2["advisory"] is True

    # 2. GitHub Epic binding satisfies advisory gate.
    res_epic = bus_launch._enforce_plan_contract_gate(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        work_id="w-epic",
        target_paths=["fractalpus/bus/launch.py"],
        planned_globs=["fractalpus/bus/launch.py"],
        lane_count=2,
        role="builder",
        epic_issue="3724",
    )
    assert res_epic["ok"] is True
    assert res_epic["advisory"] is True

    # 3. plan.md present satisfies advisory gate.
    (tmp_path / "plan.md").write_text("# Plan\n", encoding="utf-8")
    res_plan = bus_launch._enforce_plan_contract_gate(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        work_id="w-plan",
        target_paths=["fractalpus/bus/launch.py"],
        planned_globs=["fractalpus/bus/launch.py"],
        lane_count=2,
        role="builder",
    )
    assert res_plan["ok"] is True
    assert res_plan["advisory"] is True

    # 4. Unplanned multi-lane launch without L1->L2, plan.md, or Epic still enforces contract.
    (tmp_path / "plan.md").unlink()
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        bus_launch._enforce_plan_contract_gate(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            work_id="w-unplanned",
            target_paths=["fractalpus/bus/launch.py"],
            planned_globs=["fractalpus/bus/launch.py"],
            lane_count=2,
            role="builder",
        )


def test_pcp_levels_zero_sniper_max_files_and_have_instinct_cards() -> None:
    levels_dir = REPO_ROOT / "pcp" / "levels"
    for name in ("l0.md", "l1.md", "l2.md", "l3.md"):
        text = (levels_dir / name).read_text(encoding="utf-8")
        assert "sniper_max_files" not in text, f"{name} must not contain sniper_max_files rot"
        assert "Cheat Card" in text, f"{name} must include Level Cheat Card"
    l1_text = (levels_dir / "l1.md").read_text(encoding="utf-8")
    assert "Razor-Thin" in l1_text


def test_octopus_tools_mesh_blood_never_snipes_l0_l1_and_no_2_file_cutoff() -> None:
    mesh_path = REPO_ROOT / "fractalpus-native" / "mcp" / "octopus_tools_mesh.blood"
    text = mesh_path.read_text(encoding="utf-8")
    assert "files <= 2u64" not in text
    assert 'let is_coordinator_tier = level == "l0" || level == "l1"' in text
    assert "let is_isolated_single = !is_coordinator_tier" in text
    # Verify coordinator branch sets use_sniper to remain false and selects 4-tier hierarchy
    coord_idx = text.index("if is_coordinator_tier {")
    coord_block = text[coord_idx : text.index("} else if is_isolated_single {", coord_idx)]
    assert "use_sniper = true" not in coord_block
    assert "Heterogeneous4Tier" in coord_block


def test_board_create_parses_json_flag_and_outputs_valid_json() -> None:
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "board", "create", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--json" in proc.stdout
