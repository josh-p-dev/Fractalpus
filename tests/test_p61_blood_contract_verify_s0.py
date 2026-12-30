"""Behavioral tests for Pure-Blood S0 contract_verify_s0 and Python wiring."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from fractalpus.contracts.schema_contracts import (
    ContractMismatch,
    find_contract_verify_s0_binary,
    freeze_contract,
    publish_contract,
    validate_contract,
    verify_contract_envelope_s0,
)
from fractalpus.contracts.z3_fixedpoint_verifier import (
    RoundingMode,
    blood_s0_available,
    verify_conservation_invariant,
    verify_monotonicity,
    verify_mul_div_equivalence,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


@dataclass
class _OrderPayload:
    order_id: str
    amount_cents: int
    memo: str = ""


def _require_s0_binary() -> Path:
    binary = find_contract_verify_s0_binary()
    if binary is None:
        pytest.skip("contract_verify_s0 binary not compiled in this environment")
    return binary


def _run_s0(args: list[str], payload: str | None = None) -> subprocess.CompletedProcess[str]:
    binary = _require_s0_binary()
    return subprocess.run(
        [str(binary), *args],
        input=payload,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


class TestBinaryDiscovery:
    def test_version_and_self_test(self) -> None:
        ver = _run_s0(["--version"])
        assert ver.returncode == 0
        assert "contract_verify_s0" in ver.stdout
        assert "0.1.0" in ver.stdout

        health = _run_s0(["self-test"])
        assert health.returncode == 0
        data = json.loads(health.stdout)
        assert data["ok"] is True
        assert data["crate"] == "contract_verify_s0"
        assert data["version"] == "0.1.0"

    def test_env_var_empty_disables_binary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FRACTALPUS_CONTRACT_VERIFY_S0_BIN", "")
        assert find_contract_verify_s0_binary() is None
        assert blood_s0_available() is False


class TestSchemaContractsS0:
    def test_valid_roundtrip_json_abi_and_dataclass(self, tmp_path: Path) -> None:
        _require_s0_binary()

        json_schema = {"type": "object", "properties": {"id": {"type": "string"}}}
        pin_json = publish_contract(tmp_path, "orders.v1", "lane-a", "json", json_schema)
        assert (
            validate_contract(
                tmp_path,
                "orders.v1",
                "lane-a",
                "lane-b",
                "json",
                json_schema,
                expected_sha256=pin_json,
            )
            == pin_json
        )

        abi_schema = "fn execute(x: i64) -> i64;"
        pin_abi = publish_contract(tmp_path, "abi.v1", "lane-a", "abi", abi_schema)
        assert (
            validate_contract(
                tmp_path,
                "abi.v1",
                "lane-a",
                "lane-b",
                "abi",
                abi_schema,
                expected_sha256=pin_abi,
            )
            == pin_abi
        )

        pin_dc = publish_contract(tmp_path, "dc.v1", "lane-a", "dataclass", _OrderPayload)
        assert (
            validate_contract(
                tmp_path,
                "dc.v1",
                "lane-a",
                "lane-b",
                "dataclass",
                _OrderPayload,
                expected_sha256=pin_dc,
            )
            == pin_dc
        )

    @pytest.mark.parametrize(
        ("name", "producer", "consumer", "kind", "expected_pin", "expected_code"),
        [
            ("INVALID_NAME!", "lane-a", "lane-b", "json", "a" * 64, "INVALID_NAME"),
            ("ok.v1", "  lane-a  ", "lane-b", "json", "a" * 64, "INVALID_PRODUCER"),
            ("ok.v1", "lane-a", "lane-a", "json", "a" * 64, "INVALID_CONSUMER"),
            ("ok.v1", "lane-a", "lane-b", "yaml", "a" * 64, "INVALID_KIND"),
            ("ok.v1", "lane-a", "lane-b", "json", "not-a-sha256", "INVALID_PIN"),
        ],
    )
    def test_malformed_contract_receipts(
        self,
        name: str,
        producer: str,
        consumer: str,
        kind: str,
        expected_pin: str,
        expected_code: str,
    ) -> None:
        _require_s0_binary()
        resp = verify_contract_envelope_s0(
            name=name,
            producer=producer,
            consumer=consumer,
            kind=kind,
            expected_sha256=expected_pin,
            published_sha256=expected_pin,
            local_sha256=expected_pin,
            has_published=True,
        )
        assert resp is not None
        assert resp["ok"] is True
        assert resp["valid"] is False
        assert resp["status"] == "REJECTED"
        assert resp["code"] == expected_code

    def test_violation_receipts_and_contract_mismatch(self, tmp_path: Path) -> None:
        _require_s0_binary()
        schema = {"field": "value"}
        pin = freeze_contract("snap.v1", "lane-a", "json", schema)

        missing = verify_contract_envelope_s0(
            name="snap.v1",
            producer="lane-a",
            consumer="lane-b",
            kind="json",
            expected_sha256=pin,
            published_sha256="",
            local_sha256=pin,
            has_published=False,
        )
        assert missing is not None
        assert missing["code"] == "MISSING_SNAPSHOT"
        assert missing["reason"] == "missing snapshot"

        with pytest.raises(ContractMismatch, match="missing snapshot"):
            validate_contract(
                tmp_path,
                "snap.v1",
                "lane-a",
                "lane-b",
                "json",
                schema,
                expected_sha256=pin,
            )

        published_pin = publish_contract(tmp_path, "snap.v1", "lane-a", "json", schema)
        bad_pin = "0" * 64
        with pytest.raises(ContractMismatch, match="snapshot pin mismatch"):
            validate_contract(
                tmp_path,
                "snap.v1",
                "lane-a",
                "lane-b",
                "json",
                schema,
                expected_sha256=bad_pin,
            )

        drifted_schema = {"field": "drifted"}
        with pytest.raises(ContractMismatch, match="consumer schema drift"):
            validate_contract(
                tmp_path,
                "snap.v1",
                "lane-a",
                "lane-b",
                "json",
                drifted_schema,
                expected_sha256=published_pin,
            )

    def test_python_fallback_matches_s0_behavior(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRACTALPUS_CONTRACT_VERIFY_S0_BIN", "")
        schema = {"k": "v"}
        pin = publish_contract(tmp_path, "fb.v1", "lane-a", "json", schema)
        assert (
            validate_contract(
                tmp_path,
                "fb.v1",
                "lane-a",
                "lane-b",
                "json",
                schema,
                expected_sha256=pin,
            )
            == pin
        )
        with pytest.raises(ContractMismatch, match="consumer schema drift"):
            validate_contract(
                tmp_path,
                "fb.v1",
                "lane-a",
                "lane-b",
                "json",
                {"k": "other"},
                expected_sha256=pin,
            )


class TestFixedPointVerifierS0:
    @pytest.mark.parametrize(
        "mode",
        [RoundingMode.FLOOR, RoundingMode.CEIL, RoundingMode.HALF_UP, RoundingMode.TRUNC],
    )
    def test_conservation_proved_and_counterexample_parity(self, mode: RoundingMode) -> None:
        _require_s0_binary()

        s0_proved = verify_conservation_invariant(
            total_min=-50,
            total_max=50,
            weights=(1, 1),
            max_dust=1,
            rounding_mode=mode,
            backend="blood_s0",
        )
        py_proved = verify_conservation_invariant(
            total_min=-50,
            total_max=50,
            weights=(1, 1),
            max_dust=1,
            rounding_mode=mode,
            backend="python_fallback",
        )
        assert s0_proved.backend == "blood_s0"
        assert s0_proved.status == "PROVED"
        assert s0_proved.status == py_proved.status

        s0_ce = verify_conservation_invariant(
            total_min=-50,
            total_max=50,
            weights=(1, 1),
            max_dust=0,
            rounding_mode=mode,
            backend="blood_s0",
        )
        py_ce = verify_conservation_invariant(
            total_min=-50,
            total_max=50,
            weights=(1, 1),
            max_dust=0,
            rounding_mode=mode,
            backend="python_fallback",
        )
        assert s0_ce.backend == "blood_s0"
        assert s0_ce.status == "COUNTEREXAMPLE"
        assert s0_ce.status == py_ce.status
        assert s0_ce.counterexample is not None
        assert abs(s0_ce.counterexample["dust"]) > 0

    def test_mul_div_equivalence_and_inequalities(self) -> None:
        _require_s0_binary()

        proved = verify_mul_div_equivalence(
            "mul_then_div",
            "mul_then_floor",
            a_range=(-10, 10),
            b_range=(-5, 5),
            d_range=(1, 7),
            rounding_mode=RoundingMode.FLOOR,
            backend="blood_s0",
        )
        assert proved.backend == "blood_s0"
        assert proved.status == "PROVED"

        ce = verify_mul_div_equivalence(
            "mul_then_div",
            "div_then_mul",
            a_range=(0, 10),
            b_range=(1, 5),
            d_range=(2, 5),
            rounding_mode=RoundingMode.FLOOR,
            backend="blood_s0",
        )
        assert ce.backend == "blood_s0"
        assert ce.status == "COUNTEREXAMPLE"
        assert ce.counterexample is not None
        assert ce.counterexample["lhs"] != ce.counterexample["rhs"]

        le_res = verify_mul_div_equivalence(
            "div_then_mul",
            "mul_then_div",
            relation="<=",
            a_range=(0, 10),
            b_range=(0, 5),
            d_range=(1, 5),
            rounding_mode=RoundingMode.FLOOR,
            backend="blood_s0",
        )
        assert le_res.backend == "blood_s0"
        assert le_res.status == "PROVED"

        ge_res = verify_mul_div_equivalence(
            "mul_then_div",
            "div_then_mul",
            relation=">=",
            a_range=(0, 10),
            b_range=(0, 5),
            d_range=(1, 5),
            rounding_mode=RoundingMode.FLOOR,
            backend="blood_s0",
        )
        assert ge_res.backend == "blood_s0"
        assert ge_res.status == "PROVED"

    def test_monotonicity_proved_and_counterexample(self) -> None:
        _require_s0_binary()

        proved = verify_monotonicity(
            "mul_then_div",
            x_range=(-10, 10),
            b_range=(0, 5),
            d_range=(1, 5),
            rounding_mode=RoundingMode.FLOOR,
            backend="blood_s0",
        )
        assert proved.backend == "blood_s0"
        assert proved.status == "PROVED"

        ce = verify_monotonicity(
            "mul_then_div",
            x_range=(0, 10),
            b_range=(-3, 3),
            d_range=(1, 5),
            rounding_mode=RoundingMode.FLOOR,
            backend="blood_s0",
        )
        assert ce.backend == "blood_s0"
        assert ce.status == "COUNTEREXAMPLE"
        assert ce.counterexample is not None
        assert ce.counterexample["y1"] > ce.counterexample["y2"]

    def test_auto_backend_uses_s0_when_available_and_falls_back_when_disabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _require_s0_binary()

        auto_s0 = verify_conservation_invariant(
            total_min=0,
            total_max=20,
            weights=(1, 1),
            max_dust=1,
            backend="auto",
        )
        assert auto_s0.backend == "blood_s0"
        assert auto_s0.status == "PROVED"

        monkeypatch.setenv("FRACTALPUS_CONTRACT_VERIFY_S0_BIN", "")

        auto_fb = verify_conservation_invariant(
            total_min=0,
            total_max=20,
            weights=(1, 1),
            max_dust=1,
            backend="auto",
        )
        assert auto_fb.backend in ("z3", "python_fallback")
        assert auto_fb.status == "PROVED"

        with pytest.raises(RuntimeError, match="contract_verify_s0"):
            verify_conservation_invariant(
                total_min=0,
                total_max=20,
                weights=(1, 1),
                max_dust=1,
                backend="blood_s0",
            )
