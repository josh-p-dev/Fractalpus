"""Behavioral hardening tests for SmartScript v2 hybrid workflows and input forms."""

from __future__ import annotations

from fractalpus.smartscripts.hybrid_workflows import (
    HYBRID_WORKFLOW_SCHEMA,
    MODEL_SLUG_JEV_1_16_0,
    HybridStepResult,
    HybridWorkflowReceipt,
    VisualVerificationReceipt,
    validate_hybrid_workflow_pack,
)
from fractalpus.smartscripts.input_forms import (
    RECOMMENDED_PREFIX,
    build_input_form,
    validate_ask_question_payload,
)


def _valid_hybrid_pack() -> dict[str, object]:
    return {
        "schema": HYBRID_WORKFLOW_SCHEMA,
        "id": "hybrid-test-pack",
        "stages": ["extract", "handoff"],
        "steps": [
            {
                "id": "extract_step",
                "modality": "browser_cdp",
                "primary_selector": "#invoice-total",
                "fallback_selectors": [".invoice-total", "[data-testid='invoice-total']"],
            },
            {
                "id": "handoff_step",
                "modality": "native_os",
            },
        ],
        "deopt_policy": {
            "on_selector_drift": "heal_or_bail",
            "on_visual_mismatch": "bail_before_submit",
            "on_native_os_error": "bail_with_receipt",
            "emit_receipt": True,
        },
        "visual_verification_gate": {
            "model": MODEL_SLUG_JEV_1_16_0,
            "execution_kind": "hosted_api",
            "local_zero_cost": False,
        },
    }


def _sample_receipt() -> HybridWorkflowReceipt:
    return HybridWorkflowReceipt(
        workflow_id="hybrid-test-pack",
        schema_version=HYBRID_WORKFLOW_SCHEMA,
        status="completed",
        verification_scope="unit_verified",
        target_url="https://example.invalid/invoice",
        steps=[
            HybridStepResult(
                step_id="extract_step",
                modality="browser_cdp",
                action="extract_selector",
                status="ok",
                selector_used="#invoice-total",
            )
        ],
        selector_migrations=[],
        visual_verification=VisualVerificationReceipt(verified=True, confidence=0.95),
        deopt_policy={
            "on_selector_drift": "heal_or_bail",
            "on_visual_mismatch": "bail_before_submit",
            "on_native_os_error": "bail_with_receipt",
            "emit_receipt": True,
        },
        deopt_triggered=False,
        deopt_reason="",
        os_handoff_file="handoff.json",
        clipboard_roundtrip_ok=True,
        extracted_text="$42.00",
        submitted_payload={},
        total_latency_ms=12.5,
        completed_at_utc="2026-12-31T00:00:00Z",
    )


def test_hybrid_pack_valid_roundtrip() -> None:
    assert validate_hybrid_workflow_pack(_valid_hybrid_pack()) == []


def test_hybrid_pack_rejects_bad_deopt_policy_types() -> None:
    pack = _valid_hybrid_pack()
    pack["deopt_policy"] = {
        "on_selector_drift": "",
        "on_visual_mismatch": 123,
        "on_native_os_error": "   ",
        "emit_receipt": "yes",
    }
    errors = validate_hybrid_workflow_pack(pack)
    assert any("deopt_policy.on_selector_drift" in e for e in errors)
    assert any("deopt_policy.on_visual_mismatch" in e for e in errors)
    assert any("deopt_policy.on_native_os_error" in e for e in errors)
    assert any("deopt_policy.emit_receipt" in e for e in errors)


def test_hybrid_pack_rejects_invalid_step_modality_and_selectors() -> None:
    pack = _valid_hybrid_pack()
    pack["steps"] = [
        "not-a-mapping",
        {
            "id": "bad_mod",
            "modality": "telepathy",
            "primary_selector": "div > span:nth-child(2)",
            "fallback_selectors": ["", 42],
        },
        {"id": "empty_mod", "modality": "  "},
    ]
    errors = validate_hybrid_workflow_pack(pack)
    assert any("steps[0] must be a mapping" in e for e in errors)
    assert any("steps[1].modality" in e for e in errors)
    assert any("steps[1].primary_selector" in e for e in errors)
    assert any("steps[1].fallback_selectors[0]" in e for e in errors)
    assert any("steps[1].fallback_selectors[1]" in e for e in errors)
    assert any("steps[2].modality" in e for e in errors)


def test_hybrid_pack_rejects_forbidden_cap_key_in_tuple() -> None:
    pack = _valid_hybrid_pack()
    pack["extra"] = ({"max_workers": 4},)
    errors = validate_hybrid_workflow_pack(pack)
    assert any("Forbidden invented-cap key" in e for e in errors)


def test_hybrid_receipt_verify_sha256_detects_tampering() -> None:
    receipt = _sample_receipt()
    assert receipt.verify_sha256() is False
    receipt.receipt_sha256 = receipt.compute_sha256()
    assert receipt.verify_sha256() is True
    receipt.extracted_text = "$99.99"
    assert receipt.verify_sha256() is False
    receipt.receipt_sha256 = "not-a-sha256"
    assert receipt.verify_sha256() is False


def test_ask_question_payload_rejects_top_level_secret_key() -> None:
    payload = {
        "api_key": "placeholder",
        "questions": [
            {
                "question": "Choose mode?",
                "options": [f"{RECOMMENDED_PREFIX}Fast", "Thorough"],
                "is_multi_select": False,
            }
        ],
    }
    errors = validate_ask_question_payload(payload)
    assert any("forbidden secret-like key" in e for e in errors)


def test_ask_question_payload_rejects_control_characters() -> None:
    payload = {
        "questions": [
            {
                "question": "Choose\nmode?",
                "options": [f"{RECOMMENDED_PREFIX}Fast\r\nnow", "Safe"],
                "is_multi_select": False,
            }
        ]
    }
    errors = validate_ask_question_payload(payload)
    assert any("question must not contain control characters" in e for e in errors)
    assert any("options[0] must not contain control characters" in e for e in errors)


def test_build_input_form_skips_blank_runtime_choice_lists() -> None:
    manifest = {
        "id": "runtime-blank-test",
        "runtime": {
            "providers": ["valid_one", "   "],
            "engines": ["engine_a", "engine_b"],
        },
    }
    form = build_input_form(manifest)
    assert validate_ask_question_payload(form) == []
    assert form["metadata"]["keys"] == ["engine"]
