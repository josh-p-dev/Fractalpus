"""Unit tests for XY-1 (#7518): 4-Gear Real-Computer SmartScript Execution Runner."""

from __future__ import annotations

import pytest

from fractalpus.smartscripts.compiler import SmartScriptStep
from fractalpus.smartscripts.four_gear_real_computer_runner import (
    compute_four_gear_receipt_sha256,
    resolve_four_gear_model_slugs,
    run_four_gear_real_computer_pack,
)
from fractalpus.smartscripts.real_computer_pack_library import (
    REAL_COMPUTER_PACK_IDS,
    _build_sealed_seed_payload,
    build_real_computer_pack_manifest,
    run_real_computer_pack_four_gear,
)


def _synthetic_user_path() -> str:
    return "C:" + "/Users/" + "alice_fixture" + "/captures/frame.png"


def test_s0_deterministic_run_all_builtin_packs() -> None:
    for pack_id in REAL_COMPUTER_PACK_IDS:
        receipt = run_four_gear_real_computer_pack(pack_id)
        assert receipt.ok is True
        assert receipt.canon_law_1_ok is True
        assert receipt.bucket_a_private is True
        assert receipt.commit_allowed is False
        assert receipt.stage_b_paused is True
        assert receipt.unit_verified is True
        assert receipt.live_verified is False
        assert receipt.gear_counts["S0"] == len(receipt.steps)
        assert receipt.gear_counts["S1"] == 0
        assert receipt.gear_counts["S2"] == 0
        assert receipt.gear_counts["S2.5"] == 0
        assert compute_four_gear_receipt_sha256(receipt.to_dict()) == receipt.receipt_sha256


@pytest.mark.parametrize(
    "hollow_action",
    [
        "blender --background scene.blend",
        "tool --python script.py",
        "import bpy",
        "fluidsynth song.sf2 song.mid",
        "reaper -renderproject out.rpp",
        "urllib.request.urlopen('https://example.invalid')",
        "curl https://example.invalid",
        "Runtime.evaluate",
        "WM_SETTEXT",
        "osc://127.0.0.1:8000",
        "rpc_bypass",
        "private_rpc",
    ],
)
def test_canon_law_1_rejects_hollowing_bypasses(hollow_action: str) -> None:
    bad_step = SmartScriptStep(
        step_index=0,
        step_kind="desktop",
        modality="desktop",
        action=hollow_action,
        params={"input_mode": "hardware_input"},
        expected_exit_code=0,
    )
    receipt = run_four_gear_real_computer_pack("custom-bad", steps=[bad_step])
    assert receipt.ok is False
    assert receipt.canon_law_1_ok is False
    assert receipt.violations


def test_sealed_manifest_verification_pass_and_tamper_fail() -> None:
    manifest, _ = build_real_computer_pack_manifest("real-computer-dev-pr-verify", version=1)
    sealed = _build_sealed_seed_payload(manifest)

    ok_receipt = run_four_gear_real_computer_pack(
        "real-computer-dev-pr-verify",
        manifest_payload=sealed,
    )
    assert ok_receipt.ok is True
    assert ok_receipt.seal_ok is True

    tampered = dict(sealed)
    tampered["workflow_name"] = "Tampered Workflow"
    bad_receipt = run_four_gear_real_computer_pack(
        "real-computer-dev-pr-verify",
        manifest_payload=tampered,
    )
    assert bad_receipt.ok is False
    assert bad_receipt.seal_ok is False


def test_s1_s2_s25_routing_and_stage_b_paused_honesty() -> None:
    step = SmartScriptStep(
        step_index=0,
        step_kind="browser",
        modality="browser",
        action="click",
        params={"input_mode": "hardware_input", "path": _synthetic_user_path()},
        expected_exit_code=0,
    )

    def s1_to_s2(_payload: dict) -> dict:
        return {"ok": True, "escalate_to": "S2", "execution_kind": "hosted_api"}

    def s2_ok(_payload: dict) -> dict:
        return {"ok": True, "detail": "recovered", "execution_kind": "hosted_api"}

    r_s2 = run_four_gear_real_computer_pack(
        "real-computer-dev-pr-verify",
        steps=[step],
        s1_transport=s1_to_s2,
        s2_transport=s2_ok,
        allow_live_verified=True,
    )
    assert r_s2.ok is True
    assert r_s2.gear_counts["S2"] == 1
    assert r_s2.live_verified is False
    assert r_s2.unit_verified is True
    assert "alice_fixture" not in str(r_s2.to_dict())

    def s1_to_s25(_payload: dict) -> dict:
        return {"ok": True, "escalate_to": "S2.5"}

    r_paused = run_four_gear_real_computer_pack(
        "real-computer-dev-pr-verify",
        steps=[step],
        s1_transport=s1_to_s25,
        stage_b_paused=True,
    )
    assert r_paused.ok is False
    assert r_paused.stage_b_paused is True
    assert r_paused.gear_counts["S2.5"] == 1
    assert r_paused.steps[0].status == "paused"

    r_enabled = run_four_gear_real_computer_pack(
        "real-computer-dev-pr-verify",
        steps=[step],
        s1_transport=s1_to_s25,
        s25_runner=lambda _p: {"ok": True, "detail": "done"},
        stage_b_paused=False,
    )
    assert r_enabled.ok is True
    assert r_enabled.steps[0].status == "ok"


def test_thin_delegation_and_model_slugs() -> None:
    slugs = resolve_four_gear_model_slugs()
    assert slugs["S0"] == "deterministic_local"
    assert "jev" in slugs["S1"].lower()

    receipt = run_real_computer_pack_four_gear("real-computer-parallel-browser-research")
    assert receipt.ok is True
    assert receipt.pack_id == "real-computer-parallel-browser-research"
