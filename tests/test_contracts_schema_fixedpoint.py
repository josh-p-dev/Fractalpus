"""Behavioral tests for pure-stdlib schema contracts and fixed-point verifier."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from fractalpus.contracts import schema_contracts as sc
from fractalpus.contracts import z3_fixedpoint_verifier as fp


@dataclass
class _Alpha:
    id: int
    label: str
    tags: list[str] = field(default_factory=list)


@dataclass
class _UnionA:
    value: int | str


@dataclass
class _UnionB:
    value: str | int


@dataclass
class _Recursive:
    next_item: _Recursive | None = None


def test_freeze_contract_deterministic_and_union_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(sc.CONTRACT_VERIFY_S0_ENV_VAR, "")
    pin_a = sc.freeze_contract("union.v1", "producer-a", "dataclass", _UnionA)
    pin_b = sc.freeze_contract("union.v1", "producer-a", "dataclass", _UnionB)
    assert pin_a == pin_b
    assert len(pin_a) == 64


def test_freeze_contract_rejects_malformed_inputs() -> None:
    with pytest.raises(ValueError, match="invalid contract name"):
        sc.freeze_contract("BAD NAME!", "producer", "json", {"a": 1})
    with pytest.raises(ValueError, match="invalid producer"):
        sc.freeze_contract("ok.v1", "  producer  ", "json", {"a": 1})
    with pytest.raises(ValueError, match="invalid contract kind or empty schema"):
        sc.freeze_contract("ok.v1", "producer", "json", {})
    with pytest.raises(ValueError, match="non-JSON schema value"):
        sc.freeze_contract("ok.v1", "producer", "json", {"bad": object()})
    with pytest.raises(ValueError, match="expected a dataclass type"):
        sc.freeze_contract("ok.v1", "producer", "dataclass", {"a": 1})
    with pytest.raises(ValueError, match="recursive dataclass"):
        sc.freeze_contract("ok.v1", "producer", "dataclass", _Recursive)
    with pytest.raises(ValueError):
        sc.freeze_contract("ok.v1", "producer", "json", {"x": float("nan")})


def test_publish_and_validate_contract_happy_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(sc.CONTRACT_VERIFY_S0_ENV_VAR, "")
    schema = {"type": "object", "properties": {"id": {"type": "integer"}}}
    pin1 = sc.publish_contract(tmp_path, "orders.v1", "producer-lane", "json", schema)
    pin2 = sc.publish_contract(tmp_path, "orders.v1", "producer-lane", "json", schema)
    assert pin1 == pin2

    verified = sc.validate_contract(
        tmp_path,
        "orders.v1",
        "producer-lane",
        "consumer-lane",
        "json",
        schema,
        expected_sha256=pin1,
    )
    assert verified == pin1


def test_publish_conflict_and_validate_mismatch_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(sc.CONTRACT_VERIFY_S0_ENV_VAR, "")
    sc.publish_contract(tmp_path, "items.v1", "producer", "json", {"v": 1})
    with pytest.raises(sc.ContractMismatch, match="publication conflict"):
        sc.publish_contract(tmp_path, "items.v1", "producer", "json", {"v": 2})

    valid_pin = sc.freeze_contract("missing.v1", "producer", "json", {"v": 1})
    with pytest.raises(sc.ContractMismatch, match="missing snapshot"):
        sc.validate_contract(
            tmp_path,
            "missing.v1",
            "producer",
            "consumer",
            "json",
            {"v": 1},
            expected_sha256=valid_pin,
        )

    other_pin = sc.freeze_contract("items.v1", "producer", "json", {"v": 99})
    with pytest.raises(sc.ContractMismatch, match="snapshot pin mismatch"):
        sc.validate_contract(
            tmp_path,
            "items.v1",
            "producer",
            "consumer",
            "json",
            {"v": 1},
            expected_sha256=other_pin,
        )

    item_pin = sc.freeze_contract("items.v1", "producer", "json", {"v": 1})
    with pytest.raises(sc.ContractMismatch, match="consumer schema drift"):
        sc.validate_contract(
            tmp_path,
            "items.v1",
            "producer",
            "consumer",
            "json",
            {"v": 2},
            expected_sha256=item_pin,
        )

    with pytest.raises(ValueError, match="distinct consumer lane"):
        sc.validate_contract(
            tmp_path,
            "items.v1",
            "producer",
            "producer",
            "json",
            {"v": 1},
            expected_sha256=item_pin,
        )

    with pytest.raises(ValueError, match="invalid SHA-256 pin"):
        sc.validate_contract(
            tmp_path,
            "items.v1",
            "producer",
            "consumer",
            "json",
            {"v": 1},
            expected_sha256=None,  # type: ignore[arg-type]
        )


def test_int_div_round_and_mul_div_modes() -> None:
    assert fp.int_div_round(7, 2, "floor") == 3
    assert fp.int_div_round(7, 2, "ceil") == 4
    assert fp.int_div_round(7, 2, "trunc") == 3
    assert fp.int_div_round(7, 2, "half_up") == 4
    assert fp.int_div_round(-7, 2, fp.RoundingMode.FLOOR) == -4
    assert fp.int_div_round(-7, 2, fp.RoundingMode.CEIL) == -3
    assert fp.int_div_round(-7, 2, fp.RoundingMode.TRUNC) == -3
    assert fp.int_div_round(-7, 2, fp.RoundingMode.HALF_UP) == -3
    assert fp.mul_div(3, 5, 2, "half_up") == 8

    with pytest.raises(ValueError, match="denominator must be > 0"):
        fp.int_div_round(10, 0)
    with pytest.raises(ValueError, match="must be an integer"):
        fp.int_div_round(True, 2)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="invalid rounding_mode"):
        fp.normalize_rounding_mode("bankers")


def test_resolve_backend_and_invalid_inputs() -> None:
    assert fp.resolve_backend("python_fallback") == "python_fallback"
    with pytest.raises(ValueError, match="invalid backend"):
        fp.resolve_backend("nonexistent")  # type: ignore[arg-type]


def test_verify_conservation_invariant_deterministic() -> None:
    verdict = fp.verify_conservation_invariant(
        total_min=0,
        total_max=100,
        weights=(1, 1, 1),
        max_dust=2,
        allow_over_allocation=False,
        rounding_mode="FLOOR",
        backend="python_fallback",
    )
    assert verdict.status == "PROVED"
    assert verdict.backend == "python_fallback"
    assert verdict.counterexample is None

    ce_verdict = fp.verify_conservation_invariant(
        total_min=0,
        total_max=10,
        weights=(1, 1),
        max_dust=0,
        rounding_mode="FLOOR",
        backend="python_fallback",
    )
    assert ce_verdict.status == "COUNTEREXAMPLE"
    assert ce_verdict.counterexample is not None
    assert ce_verdict.counterexample["dust"] == 1

    with pytest.raises(ValueError, match="lower bound"):
        fp.verify_conservation_invariant(total_min=10, total_max=1, backend="python_fallback")


def test_verify_mul_div_equivalence_and_monotonicity() -> None:
    eq = fp.verify_mul_div_equivalence(
        lhs="mul_then_div",
        rhs="div_then_mul",
        relation="==",
        a_range=(0, 10),
        b_range=(0, 10),
        d_range=(1, 5),
        rounding_mode="FLOOR",
        backend="python_fallback",
    )
    assert eq.status == "COUNTEREXAMPLE"
    assert eq.counterexample is not None

    ge = fp.verify_mul_div_equivalence(
        lhs="mul_then_div",
        rhs="div_then_mul",
        relation=">=",
        a_range=(0, 10),
        b_range=(0, 10),
        d_range=(1, 5),
        rounding_mode="FLOOR",
        backend="python_fallback",
    )
    assert ge.status == "PROVED"

    mono = fp.verify_monotonicity(
        operation="mul_then_div",
        x_range=(0, 50),
        b_value=3,
        d_value=7,
        rounding_mode="FLOOR",
        backend="python_fallback",
    )
    assert mono.status == "PROVED"
    assert mono.to_dict()["status"] == "PROVED"
