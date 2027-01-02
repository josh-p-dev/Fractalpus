"""Tests for HS-2 (#9360) Ghost Hands DCC/DAW hardware-pack Canon Law 1 verifier."""

from __future__ import annotations

import hashlib

import pytest

from fractalpus.ghost_hands.closed_loop_agent import (
    CanonLawViolationError,
    ObservationFrame,
)
from fractalpus.ghost_hands.dcc_daw_hardware_pack import (
    StudioStep,
    StudioWorkflowPack,
    build_daw_audio_scoring_pack,
    build_dcc_3d_staging_pack,
    run_studio_hardware_pack,
    validate_studio_step_purity,
)
from fractalpus.ghost_hands.dcc_daw_pack_canon_verifier import (
    RECEIPT_SCHEMA_VERSION,
    VERIFIER_ID,
    compute_pack_manifest_sha384,
    enforce_studio_pack_canon,
    scan_step_canon_bypasses,
    verify_pack_canon_receipt,
    verify_studio_pack_canon,
)


def _clean_step(**overrides: object) -> StudioStep:
    data: dict[str, object] = {
        "step_id": "step_1",
        "app": "dcc_3d",
        "action_type": "mouse_click",
        "intent": "Click viewport add button",
    }
    data.update(overrides)
    return StudioStep(**data)  # type: ignore[arg-type]


def _single_step_pack(step: StudioStep) -> StudioWorkflowPack:
    return StudioWorkflowPack(
        pack_id="test-pack",
        app=step.app if step.app in {"dcc_3d", "daw_audio"} else "dcc_3d",
        title="Test Pack",
        steps=(step,),
    )


def test_canonical_packs_pass_and_produce_valid_receipts() -> None:
    for pack in (
        build_dcc_3d_staging_pack("hero_stage", output_path="out/hero_stage.blend"),
        build_daw_audio_scoring_pack("main_theme", output_path="out/main_theme.rpp"),
    ):
        receipt = verify_studio_pack_canon(pack, created_utc="2027-01-01T00:00:00+00:00")
        assert receipt.schema_version == RECEIPT_SCHEMA_VERSION
        assert receipt.verifier == VERIFIER_ID
        assert receipt.passed is True
        assert receipt.steps_checked == len(pack.steps)
        assert receipt.bypass_findings == ()
        assert len(receipt.manifest_digest_sha384) == 96
        assert len(receipt.payload_digest_sha384) == 96
        assert verify_pack_canon_receipt(receipt) is True
        assert verify_pack_canon_receipt(receipt.to_dict()) is True


@pytest.mark.parametrize(
    "payload",
    [
        "import bpy",
        "bpy.ops.mesh.primitive_cube_add()",
        "blender --background scene.blend --python build.py",
        "blender -b scene.blend -P build.py",
        "fluidsynth -ni font.sf2 song.mid",
        "reaper -renderproject score.rpp",
        "Runtime.evaluate",
        "runtime_evaluate",
        "page.evaluate('1+1')",
        "cdp_js",
        "Chrome DevTools Protocol",
        "WM_SETTEXT",
        "osc_bypass",
        "rpc_bypass",
        "private_rpc",
        "python-osc",
        "cli_bypass",
    ],
)
def test_banned_shortcuts_rejected_in_command_intent_and_metadata(payload: str) -> None:
    for step in (
        _clean_step(command=payload),
        _clean_step(intent=f"Run {payload}"),
        _clean_step(metadata={"nested": {"deep": [payload]}}),
    ):
        findings = scan_step_canon_bypasses(step)
        assert len(findings) >= 1, f"Expected violation for {payload!r} in {step}"
        with pytest.raises(CanonLawViolationError):
            validate_studio_step_purity(step)
        with pytest.raises(CanonLawViolationError):
            enforce_studio_pack_canon(_single_step_pack(step))


@pytest.mark.parametrize(
    "obfuscated",
    [
        "b\u200bp\u200cy",
        "fl\u200buidsynth",
        "WM_\u2060SETTEXT",
        "Run\u200dtime.evaluate",
        "o\u200bsc_bypass",
        "blender%20--background%20--python%20x.py",
        "reaper%20-renderproject%20a.rpp",
        "Runtime%2Eevaluate",
        "python%2Dosc",
    ],
)
def test_obfuscated_and_url_encoded_bypasses_rejected(obfuscated: str) -> None:
    step = _clean_step(command=obfuscated)
    findings = scan_step_canon_bypasses(step)
    assert len(findings) >= 1
    with pytest.raises(CanonLawViolationError):
        validate_studio_step_purity(step)


def test_unsupported_app_and_non_hardware_action_rejected() -> None:
    bad_app = _clean_step(app="headless_cli")
    assert any(f.family == "unsupported_studio_app" for f in scan_step_canon_bypasses(bad_app))
    with pytest.raises(CanonLawViolationError):
        enforce_studio_pack_canon(_single_step_pack(bad_app))

    bad_action = _clean_step(action_type="exec_shell")
    assert any(f.family == "non_hardware_action" for f in scan_step_canon_bypasses(bad_action))
    with pytest.raises(CanonLawViolationError):
        enforce_studio_pack_canon(_single_step_pack(bad_action))


def test_manifest_digest_determinism_and_mismatch_detection() -> None:
    pack = build_dcc_3d_staging_pack("determinism_test")
    d1 = compute_pack_manifest_sha384(pack)
    d2 = compute_pack_manifest_sha384(pack)
    assert d1 == d2
    assert len(d1) == hashlib.sha384().digest_size * 2

    ok_receipt = verify_studio_pack_canon(pack, expected_manifest_sha384=d1)
    assert ok_receipt.passed is True

    bad_digest = "0" * 96
    bad_receipt = verify_studio_pack_canon(pack, expected_manifest_sha384=bad_digest)
    assert bad_receipt.passed is False
    assert any(f["family"] == "manifest_digest_mismatch" for f in bad_receipt.bypass_findings)
    with pytest.raises(CanonLawViolationError):
        enforce_studio_pack_canon(pack, expected_manifest_sha384=bad_digest)


def test_receipt_tamper_detection() -> None:
    pack = build_daw_audio_scoring_pack("tamper_test")
    receipt = verify_studio_pack_canon(pack, created_utc="2027-01-01T00:00:00+00:00")
    base = receipt.to_dict()
    assert verify_pack_canon_receipt(base) is True

    for field, bad_val in (
        ("passed", False),
        ("pack_id", "evil-pack"),
        ("manifest_digest_sha384", "a" * 96),
        ("bypass_findings", [{"step_id": "x", "family": "y", "evidence": "z", "field_name": "f"}]),
        ("payload_digest_sha384", "b" * 96),
    ):
        tampered = dict(base)
        tampered[field] = bad_val
        assert verify_pack_canon_receipt(tampered) is False

    assert verify_pack_canon_receipt({}) is False
    assert verify_pack_canon_receipt("not-a-receipt") is False  # type: ignore[arg-type]


def test_run_studio_hardware_pack_manifest_verification_integration() -> None:
    pack = build_dcc_3d_staging_pack("integration_scene")
    digest = compute_pack_manifest_sha384(pack)

    frame_counter = {"n": 0}

    def observer() -> ObservationFrame:
        frame_counter["n"] += 1
        return ObservationFrame(
            window_title="dcc_3d",
            frame_png=b"",
        )

    def executor(step: StudioStep, obs: ObservationFrame) -> dict[str, object]:
        return {"ok": True, "hardware_write": True}

    with pytest.raises(CanonLawViolationError):
        run_studio_hardware_pack(
            pack,
            executor=executor,
            observer=observer,
            verify_manifest_sha384="f" * 96,
        )

    # Matching digest passes pre-flight canon check and executes step 0.
    result = run_studio_hardware_pack(
        pack,
        executor=executor,
        observer=observer,
        verify_manifest_sha384=digest,
    )
    assert len(result.step_results) >= 1
    assert result.step_results[0].step_id == "dcc_3d_focus_window"

    bad_pack = _single_step_pack(_clean_step(command="fluidsynth -ni a.sf2 b.mid"))
    with pytest.raises(CanonLawViolationError):
        run_studio_hardware_pack(
            bad_pack,
            executor=executor,
            observer=observer,
        )
