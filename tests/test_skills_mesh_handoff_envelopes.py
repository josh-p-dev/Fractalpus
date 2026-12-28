"""Behavioral tests for fractalpus.skills_mesh.artifact_handoff."""

from __future__ import annotations

import copy
import json

import pytest

from fractalpus.skills_mesh.artifact_handoff import (
    EnvelopeSchema,
    EnvelopeValidationError,
    assert_valid_envelope,
    build_envelope,
    compute_payload_sha256,
    list_envelope_schemas,
    register_envelope_schema,
    unregister_envelope_schema,
    validate_envelope,
)

SAMPLE_PAYLOADS: dict[str, dict] = {
    "IntentGapBundleV1": {
        "repo_root": "D:/example",
        "intent_summary": "Recover missing CLI wiring intent",
        "gaps": [{"id": "gap-1", "summary": "Missing subcommand"}],
        "confidence": 0.87,
    },
    "UnhollowPlanV1": {
        "target_scope": "fractalpus/skills_mesh",
        "findings": [{"file": "demo.py", "issue": "placeholder return"}],
        "steps": ["Implement real validator", "Add behavioral tests"],
        "estimated_files": 2,
    },
    "SquadForgeManifestV1": {
        "squad_id": "mesh-core",
        "roles": ["builder", "verifier"],
        "mission": "Deliver typed artifact envelopes",
        "owned_globs": ["fractalpus/skills_mesh/**"],
    },
    "ShatterSlicePlanV1": {
        "slices": [{"slice_id": "s1", "files": ["a.py"]}],
        "base_sha": "0f4e4ad7",
        "disjoint_verified": True,
        "epic_number": 3492,
    },
    "TruthCheckReceiptV1": {
        "claim": "All envelope schemas validate fail-closed",
        "verdict": "verified",
        "evidence": ["pytest exited 0"],
        "checked_utc": "2026-12-28T04:30:00Z",
        "exit_code": 0,
    },
    "HuntedToolManifestV1": {
        "tool_name": "ruff",
        "entrypoint": "python -m ruff",
        "capabilities": ["lint", "format"],
        "version": "0.9.0",
    },
    "TrialBriefV1": {
        "hypothesis": "Typed envelopes prevent malformed reflex handoffs",
        "metrics": ["validation_reject_rate"],
        "pass_criteria": "100% of malformed payloads rejected with diffs",
        "timeout_seconds": 60,
    },
    "MicroMindBlueprintV1": {
        "model_id": "mesh-router-v1",
        "objective": "Predict next capability from envelope metadata",
        "input_schema": {"schema_type": "str"},
        "output_schema": {"capability": "str"},
    },
}


@pytest.mark.parametrize("schema_type", sorted(SAMPLE_PAYLOADS))
def test_round_trip_build_and_validate(schema_type: str) -> None:
    payload = SAMPLE_PAYLOADS[schema_type]
    envelope = build_envelope(
        schema_type,
        producer="unit-test-producer",
        payload=payload,
        envelope_id=f"env-{schema_type.lower()}",
        parent_envelope_id="env-parent",
        root_id="root-3497",
        created_utc="2026-12-28T04:30:00Z",
    )

    assert envelope["schema_type"] == schema_type
    assert envelope["schema_version"] == "V1"
    assert envelope["parent_envelope_id"] == "env-parent"
    assert envelope["payload_sha256"] == compute_payload_sha256(payload)

    # JSON round-trip preserves validity and deterministic digest.
    restored = json.loads(json.dumps(envelope))
    result = validate_envelope(restored, expected_type=schema_type)
    assert result.ok is True
    assert result.diffs == ()
    assert result.missing_fields == ()
    assert result.type_mismatches == ()
    assert result.version_mismatch is None


def test_payload_sha256_is_order_independent_and_detects_tampering() -> None:
    first = {"b": 2, "a": {"z": True, "y": "ok"}}
    second = {"a": {"y": "ok", "z": True}, "b": 2}
    assert compute_payload_sha256(first) == compute_payload_sha256(second)

    env = build_envelope(
        "TruthCheckReceiptV1",
        producer="checker",
        payload=SAMPLE_PAYLOADS["TruthCheckReceiptV1"],
    )
    tampered = copy.deepcopy(env)
    tampered["payload"]["verdict"] = "forged"

    result = validate_envelope(tampered, expected_type="TruthCheckReceiptV1")
    assert result.ok is False
    assert "payload_sha256_mismatch" in result.extra_info
    assert any("payload_sha256 mismatch" in diff for diff in result.diffs)


def test_missing_required_field_fails_closed_with_exact_path() -> None:
    env = build_envelope(
        "IntentGapBundleV1",
        producer="recover-intent",
        payload=SAMPLE_PAYLOADS["IntentGapBundleV1"],
    )
    del env["payload"]["gaps"]

    result = validate_envelope(env, expected_type="IntentGapBundleV1")
    assert result.ok is False
    assert "payload.gaps" in result.missing_fields
    assert any("payload.gaps" in diff for diff in result.diffs)

    with pytest.raises(EnvelopeValidationError) as exc_info:
        assert_valid_envelope(env, expected_type="IntentGapBundleV1")
    assert "payload.gaps" in str(exc_info.value)


def test_version_mismatch_fails_closed_with_actionable_diff() -> None:
    env = build_envelope(
        "ShatterSlicePlanV1",
        producer="shatter",
        payload=SAMPLE_PAYLOADS["ShatterSlicePlanV1"],
    )
    env["schema_version"] = "V2"

    result = validate_envelope(env, expected_type="ShatterSlicePlanV1")
    assert result.ok is False
    assert result.version_mismatch == {"expected": "V1", "actual": "V2"}
    assert any("schema_version mismatch" in diff for diff in result.diffs)
    assert any("V2" in diff and "V1" in diff for diff in result.diffs)

    with pytest.raises(EnvelopeValidationError) as exc_info:
        assert_valid_envelope(env, expected_type="ShatterSlicePlanV1")
    assert "V2" in str(exc_info.value)


def test_wrong_field_type_and_bool_as_int_fail_closed() -> None:
    env = build_envelope(
        "UnhollowPlanV1",
        producer="unhollow",
        payload=SAMPLE_PAYLOADS["UnhollowPlanV1"],
    )
    env["payload"]["steps"] = "not-a-list"
    env["payload"]["estimated_files"] = True  # bool must NOT pass as int
    env["payload_sha256"] = compute_payload_sha256(env["payload"])

    result = validate_envelope(env, expected_type="UnhollowPlanV1")
    assert result.ok is False
    mismatch_fields = {item["field"]: item for item in result.type_mismatches}
    assert mismatch_fields["payload.steps"] == {
        "field": "payload.steps",
        "expected": "list",
        "actual": "str",
    }
    assert mismatch_fields["payload.estimated_files"] == {
        "field": "payload.estimated_files",
        "expected": "int",
        "actual": "bool",
    }
    assert any("payload.steps" in diff for diff in result.diffs)
    assert any("payload.estimated_files" in diff for diff in result.diffs)


def test_wrong_expected_type_and_unknown_schema_fail_closed() -> None:
    env = build_envelope(
        "TrialBriefV1",
        producer="trial-runner",
        payload=SAMPLE_PAYLOADS["TrialBriefV1"],
    )
    mismatch = validate_envelope(env, expected_type="MicroMindBlueprintV1")
    assert mismatch.ok is False
    assert any("schema_type mismatch" in diff for diff in mismatch.diffs)

    unknown = validate_envelope(
        {
            "schema_type": "NonExistentEnvelopeV99",
            "schema_version": "V99",
            "envelope_id": "env-x",
            "root_id": "root-x",
            "producer": "tester",
            "created_utc": "2026-12-28T04:30:00Z",
            "payload_sha256": compute_payload_sha256({}),
            "payload": {},
        }
    )
    assert unknown.ok is False
    assert unknown.extra_info.get("unknown_schema_type") == "NonExistentEnvelopeV99"


def test_dynamic_schema_registration_and_discovery() -> None:
    custom_name = "CustomProbeSignalV1"
    unregister_envelope_schema(custom_name)
    schema = EnvelopeSchema(
        schema_type=custom_name,
        schema_version="V1",
        description="Dynamic test envelope registered at runtime.",
        required_fields={
            "signal": "str",
            "score": "number",
        },
        optional_fields={
            "tags": "list",
        },
    )
    try:
        register_envelope_schema(schema)
        descriptors = {item["schema_type"]: item for item in list_envelope_schemas()}
        assert custom_name in descriptors
        assert descriptors[custom_name]["schema_version"] == "V1"
        assert descriptors[custom_name]["required_fields"]["signal"] == "str"

        # Duplicate registration fails unless replace=True.
        with pytest.raises(ValueError, match="already registered"):
            register_envelope_schema(schema)

        envelope = build_envelope(
            custom_name,
            producer="dynamic-emitter",
            payload={"signal": "drift_detected", "score": 0.42, "tags": ["runtime"]},
        )
        assert assert_valid_envelope(envelope, expected_type=custom_name).ok is True

        broken = copy.deepcopy(envelope)
        broken["payload"]["score"] = "high"
        broken["payload_sha256"] = compute_payload_sha256(broken["payload"])
        bad = validate_envelope(broken, expected_type=custom_name)
        assert bad.ok is False
        assert bad.type_mismatches[0]["field"] == "payload.score"
    finally:
        unregister_envelope_schema(custom_name)

    remaining = {item["schema_type"] for item in list_envelope_schemas()}
    assert custom_name not in remaining
