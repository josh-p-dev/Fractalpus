"""Fail-closed edge tests for schema_contracts and z3_fixedpoint_verifier."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.contracts import schema_contracts, z3_fixedpoint_verifier
from fractalpus.contracts.schema_contracts import (
    ContractMismatch,
    freeze_contract,
    publish_contract,
    validate_contract,
)
from fractalpus.contracts.z3_fixedpoint_verifier import (
    verify_conservation_invariant,
    verify_monotonicity,
    verify_mul_div_equivalence,
)


class TestSchemaContractsEdges:
    """Fail-closed validation edges in schema_contracts."""

    @pytest.mark.parametrize("bad_float", [math.nan, math.inf, -math.inf])
    def test_freeze_rejects_non_finite_float_in_schema(self, bad_float: float) -> None:
        with pytest.raises(ValueError, match="non-finite float"):
            freeze_contract(
                "edge_nonfinite",
                "producer-a",
                "json",
                {"type": "object", "limit": bad_float},
            )

    def test_freeze_rejects_non_json_nested_value(self) -> None:
        with pytest.raises(ValueError, match="non-JSON schema value"):
            freeze_contract(
                "edge_nested",
                "producer-a",
                "json",
                {"type": "object", "items": [object()]},
            )

    def test_freeze_rejects_non_string_key(self) -> None:
        with pytest.raises(ValueError, match="schema keys must be strings"):
            freeze_contract(
                "edge_key",
                "producer-a",
                "json",
                {1: "bad"},  # type: ignore[dict-item]
            )

    @pytest.mark.parametrize("bad_name", ["", "UPPER", "has space", "-leading", "a" * 121])
    def test_freeze_rejects_invalid_contract_name(self, bad_name: str) -> None:
        with pytest.raises(ValueError, match="invalid contract name"):
            freeze_contract(bad_name, "producer-a", "json", {"ok": True})

    @pytest.mark.parametrize("bad_producer", ["", "  ", " producer", "producer "])
    def test_freeze_rejects_invalid_producer(self, bad_producer: str) -> None:
        with pytest.raises(ValueError, match="invalid producer"):
            freeze_contract("edge_prod", bad_producer, "json", {"ok": True})

    @pytest.mark.parametrize("bad_consumer", ["", "  ", " consumer", "consumer ", "producer-a"])
    def test_validate_rejects_invalid_or_padded_consumer(
        self, tmp_path: Path, bad_consumer: str
    ) -> None:
        pin = freeze_contract("edge_cons", "producer-a", "json", {"ok": True})
        with pytest.raises(ValueError, match="distinct consumer lane"):
            validate_contract(
                tmp_path,
                "edge_cons",
                "producer-a",
                bad_consumer,
                "json",
                {"ok": True},
                expected_sha256=pin,
            )

    @pytest.mark.parametrize("bad_pin", ["", "abc", "Z" * 64, "a" * 63, "a" * 65])
    def test_validate_rejects_invalid_sha256_pin(
        self, tmp_path: Path, bad_pin: str
    ) -> None:
        with pytest.raises(ValueError, match="invalid SHA-256 pin"):
            validate_contract(
                tmp_path,
                "edge_pin",
                "producer-a",
                "consumer-b",
                "json",
                {"ok": True},
                expected_sha256=bad_pin,
            )

    def test_validate_blocks_when_s0_falsely_claims_valid_on_missing_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        schema = {"type": "object", "v": 1}
        pin = freeze_contract("edge_s0_lie", "producer-a", "json", schema)
        monkeypatch.setattr(
            schema_contracts,
            "verify_contract_envelope_s0",
            lambda **_kwargs: {"ok": True, "valid": True},
        )
        with pytest.raises(ContractMismatch, match="missing snapshot"):
            validate_contract(
                tmp_path,
                "edge_s0_lie",
                "producer-a",
                "consumer-b",
                "json",
                schema,
                expected_sha256=pin,
            )

    def test_validate_blocks_when_s0_falsely_claims_valid_on_consumer_drift(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        schema = {"type": "object", "v": 1}
        pin = publish_contract(tmp_path, "edge_s0_drift", "producer-a", "json", schema)
        monkeypatch.setattr(
            schema_contracts,
            "verify_contract_envelope_s0",
            lambda **_kwargs: {"ok": True, "valid": True},
        )
        with pytest.raises(ContractMismatch, match="consumer schema drift"):
            validate_contract(
                tmp_path,
                "edge_s0_drift",
                "producer-a",
                "consumer-b",
                "json",
                {"type": "object", "v": 2},
                expected_sha256=pin,
            )


class TestZ3FixedpointVerifierEdges:
    """Fail-closed validation and corrupt S0 payload edges."""

    def test_resolve_weights_rejects_bytes_and_str(self) -> None:
        with pytest.raises(ValueError, match="sequence of integers"):
            verify_conservation_invariant(
                weights=b"\x01\x02",  # type: ignore[arg-type]
                backend="python_fallback",
            )
        with pytest.raises(ValueError, match="sequence of integers"):
            verify_conservation_invariant(
                weights="12",  # type: ignore[arg-type]
                backend="python_fallback",
            )

    def test_conservation_rejects_non_finite_and_invalid_bounds(self) -> None:
        with pytest.raises(ValueError, match="must be an integer"):
            verify_conservation_invariant(
                total_min=math.inf,  # type: ignore[arg-type]
                backend="python_fallback",
            )
        with pytest.raises(ValueError, match="lower bound"):
            verify_conservation_invariant(
                total_min=10,
                total_max=5,
                backend="python_fallback",
            )

    @pytest.mark.parametrize(
        "corrupt_payload",
        [
            {"ok": True, "status": "COUNTEREXAMPLE", "has_counterexample": True},
            {"ok": True, "status": "COUNTEREXAMPLE", "has_counterexample": False},
            {"ok": True, "status": "PROVED", "has_counterexample": True},
            {
                "ok": True,
                "status": "COUNTEREXAMPLE",
                "has_counterexample": True,
                "ce_total": True,
                "ce_parts_sum": 1,
                "ce_dust": 0,
            },
            {
                "ok": True,
                "status": "COUNTEREXAMPLE",
                "has_counterexample": True,
                "ce_total": 1,
                "ce_parts_sum": 1,
                "ce_dust": 0,
                "ce_parts": "not-a-list",
            },
            {
                "ok": True,
                "status": "PROVED",
                "has_counterexample": False,
                "checked_points": -5,
            },
        ],
    )
    def test_conservation_blood_s0_fails_closed_on_corrupt_payload(
        self, monkeypatch: pytest.MonkeyPatch, corrupt_payload: dict[str, Any]
    ) -> None:
        monkeypatch.setattr(z3_fixedpoint_verifier, "blood_s0_available", lambda: True)
        monkeypatch.setattr(
            z3_fixedpoint_verifier,
            "_invoke_contract_verify_s0",
            lambda _cmd, _payload: corrupt_payload,
        )
        verdict = verify_conservation_invariant(
            total_min=0,
            total_max=10,
            weights=(1, 1),
            backend="blood_s0",
        )
        assert verdict.status == "UNKNOWN"
        assert verdict.backend == "blood_s0"

    @pytest.mark.parametrize(
        "corrupt_payload",
        [
            {"ok": True, "status": "COUNTEREXAMPLE", "has_counterexample": True},
            {"ok": True, "status": "PROVED", "has_counterexample": True},
            {
                "ok": True,
                "status": "PROVED",
                "has_counterexample": False,
                "checked_points": True,
            },
        ],
    )
    def test_equivalence_and_monotonicity_blood_s0_fail_closed_on_corrupt_payload(
        self, monkeypatch: pytest.MonkeyPatch, corrupt_payload: dict[str, Any]
    ) -> None:
        monkeypatch.setattr(z3_fixedpoint_verifier, "blood_s0_available", lambda: True)
        monkeypatch.setattr(
            z3_fixedpoint_verifier,
            "_invoke_contract_verify_s0",
            lambda _cmd, _payload: corrupt_payload,
        )
        eq_verdict = verify_mul_div_equivalence(backend="blood_s0")
        assert eq_verdict.status == "UNKNOWN"
        assert eq_verdict.backend == "blood_s0"

        mono_verdict = verify_monotonicity(backend="blood_s0")
        assert mono_verdict.status == "UNKNOWN"
        assert mono_verdict.backend == "blood_s0"
