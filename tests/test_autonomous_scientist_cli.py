"""Deterministic unit tests for benchmarks.autonomous_scientist_cli."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_CLI_PATH = _REPO_ROOT / "benchmarks" / "autonomous_scientist_cli.py"
_SPEC = importlib.util.spec_from_file_location("autonomous_scientist_cli", _CLI_PATH)
assert _SPEC is not None and _SPEC.loader is not None
cli = importlib.util.module_from_spec(_SPEC)
sys.modules["autonomous_scientist_cli"] = cli
_SPEC.loader.exec_module(cli)

REQUIRED_RECEIPT_KEYS = {
    "timestamp",
    "probe",
    "executed",
    "verification_level",
    "input_sha256",
    "summary",
    "exit_code",
    "verdict",
}


def _run_cli(
    args: list[str],
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, Any]]:
    exit_code = cli.main(args)
    captured = capsys.readouterr()
    payload = json.loads(captured.out) if captured.out.strip() else {}
    return exit_code, payload


def _assert_receipt_schema(receipt: dict[str, Any], raw_bytes: bytes) -> None:
    assert REQUIRED_RECEIPT_KEYS.issubset(receipt.keys())
    assert isinstance(receipt["timestamp"], str) and receipt["timestamp"]
    assert isinstance(receipt["executed"], bool)
    assert receipt["verification_level"] != "live_verified"
    assert receipt["input_sha256"] == hashlib.sha256(raw_bytes).hexdigest()
    assert isinstance(receipt["summary"], str)
    assert isinstance(receipt["exit_code"], int)
    assert receipt["verdict"] in {"confirmed", "falsified", "inconclusive"}


class TestInputParsing:
    def test_file_input_parsing_json(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        payload = {"hypotheses": [{"statement": "Cache hit rate drops on cold start", "eig": 0.8, "cost": 1.0}]}
        raw_bytes = json.dumps(payload).encode("utf-8")
        input_file = tmp_path / "obs.json"
        input_file.write_bytes(raw_bytes)

        rc, data = _run_cli(["--input", str(input_file), "--json"], capsys)

        assert rc == 0
        receipt = data.get("receipt", data)
        _assert_receipt_schema(receipt, raw_bytes)
        assert data["hypotheses"]

    def test_stdin_input_parsing_json(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        payload = {"hypotheses": [{"statement": "Retry storm increases tail latency", "eig": 0.6, "cost": 1.0}]}
        raw_text = json.dumps(payload)
        raw_bytes = raw_text.encode("utf-8")
        monkeypatch.setattr(sys, "stdin", io.StringIO(raw_text))

        rc, data = _run_cli(["--input", "-", "--json"], capsys)

        assert rc == 0
        receipt = data.get("receipt", data)
        _assert_receipt_schema(receipt, raw_bytes)
        assert data["hypotheses"]


class TestHypothesisGenerationAndRanking:
    def test_scar_shaped_observation_input(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        payload = {
            "severity": "high",
            "title": "Flaky timeout in subprocess worker",
            "detail": "Race condition triggered timeout during shutdown",
        }
        input_file = tmp_path / "scar.json"
        input_file.write_text(json.dumps(payload), encoding="utf-8")

        rc, data = _run_cli(["--input", str(input_file), "--json"], capsys)

        assert rc == 0
        hypotheses = data["hypotheses"]
        assert len(hypotheses) >= 1
        assert all("eig_per_cost" in h and "hypothesis_hash" in h for h in hypotheses)

    def test_telemetry_shaped_observation_with_records(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        payload = {
            "records": [
                {"duration_s": 12.0, "status": "ok"},
                {"duration_s": 45.0, "status": "fail"},
                {"duration_s": 18.0, "status": "ok"},
            ]
        }
        input_file = tmp_path / "telemetry.json"
        input_file.write_text(json.dumps(payload), encoding="utf-8")

        rc, data = _run_cli(["--input", str(input_file), "--json"], capsys)

        assert rc == 0
        hypotheses = data["hypotheses"]
        assert len(hypotheses) >= 1
        assert all("eig_per_cost" in h and "hypothesis_hash" in h for h in hypotheses)

    def test_explicit_hypotheses_sorted_descending_by_eig_per_cost(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        payload = {
            "hypotheses": [
                {"title": "Low priority hypothesis", "eig": 0.2, "cost": 2.0},
                {"title": "High priority hypothesis", "eig": 0.9, "cost": 1.0},
                {"title": "Mid priority hypothesis", "eig": 0.5, "cost": 1.0},
            ]
        }
        input_file = tmp_path / "hypotheses.json"
        input_file.write_text(json.dumps(payload), encoding="utf-8")

        rc, data = _run_cli(["--input", str(input_file), "--json"], capsys)

        assert rc == 0
        ranked = data["hypotheses"]
        scores = [h["eig_per_cost"] for h in ranked]
        assert scores == sorted(scores, reverse=True)
        assert ranked[0]["title"] == "High priority hypothesis"
        assert all(isinstance(h["hypothesis_hash"], str) and h["hypothesis_hash"] for h in ranked)

    def test_numeric_observations_populate_e_value(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        payload = {
            "hypotheses": [{"statement": "Mean shift above baseline", "eig": 0.7, "cost": 1.0}],
            "observations": [0.85, 0.9, 0.92, 0.88, 0.95],
        }
        input_file = tmp_path / "numeric.json"
        input_file.write_text(json.dumps(payload), encoding="utf-8")

        rc, data = _run_cli(["--input", str(input_file), "--json"], capsys)

        assert rc == 0
        receipt = data.get("receipt", data)
        assert "e_value" in receipt
        assert isinstance(receipt["e_value"], (int, float))
        assert receipt["e_value"] > 0


class TestDryRunDefault:
    def test_dry_run_never_calls_subprocess_run(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        def _fail_subprocess(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("subprocess.run must not be called in dry-run mode")

        monkeypatch.setattr(subprocess, "run", _fail_subprocess)

        payload = {"hypotheses": [{"statement": "Dry run check", "eig": 0.5, "cost": 1.0}]}
        raw_bytes = json.dumps(payload).encode("utf-8")
        input_file = tmp_path / "dry.json"
        input_file.write_bytes(raw_bytes)

        rc, data = _run_cli(["--input", str(input_file), "--json"], capsys)

        assert rc == 0
        receipt = data.get("receipt", data)
        _assert_receipt_schema(receipt, raw_bytes)
        assert receipt["executed"] is False
        assert receipt["verification_level"] == "dry_run"
        assert receipt["verdict"] == "inconclusive"


class TestExecuteAndProbeSafety:
    def test_execute_safe_read_only_probe(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        payload = {"hypotheses": [{"statement": "Echo probe succeeds", "eig": 0.8, "cost": 1.0}]}
        raw_bytes = json.dumps(payload).encode("utf-8")
        input_file = tmp_path / "safe.json"
        input_file.write_bytes(raw_bytes)

        rc, data = _run_cli(
            [
                "--input",
                str(input_file),
                "--execute",
                "--probe",
                "git rev-parse --is-inside-work-tree",
                "--json",
            ],
            capsys,
        )

        assert rc == 0
        receipt = data.get("receipt", data)
        _assert_receipt_schema(receipt, raw_bytes)
        assert receipt["executed"] is True
        assert receipt["verification_level"] == "probe_executed"
        assert receipt["verdict"] == "confirmed"
        assert receipt["exit_code"] == 0

    @pytest.mark.parametrize(
        "unsafe_cmd",
        [
            "rm -rf /",
            "git push origin main",
            'python -c "print(1)"',
            "echo hi; whoami",
            "curl https://example.com",
        ],
    )
    def test_is_read_only_probe_rejects_unsafe_commands(self, unsafe_cmd: str) -> None:
        allowed, reason = cli.is_read_only_probe(shlex.split(unsafe_cmd))
        assert allowed is False
        assert isinstance(reason, str)

    def test_execute_rejects_unsafe_probe_without_running(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        def _fail_subprocess(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("subprocess.run must not be called for unsafe probe")

        monkeypatch.setattr(subprocess, "run", _fail_subprocess)

        payload = {"hypotheses": [{"statement": "Unsafe probe check", "eig": 0.5, "cost": 1.0}]}
        input_file = tmp_path / "unsafe.json"
        input_file.write_text(json.dumps(payload), encoding="utf-8")

        rc, data = _run_cli(
            ["--input", str(input_file), "--execute", "--probe", "rm -rf /", "--json"],
            capsys,
        )

        assert rc == 2
        receipt = data.get("receipt", data)
        assert receipt["executed"] is False


class TestReceiptOutputFile:
    def test_out_flag_writes_matching_json(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        payload = {"hypotheses": [{"statement": "Receipt file test", "eig": 0.4, "cost": 1.0}]}
        raw_bytes = json.dumps(payload).encode("utf-8")
        input_file = tmp_path / "in.json"
        out_file = tmp_path / "receipt.json"
        input_file.write_bytes(raw_bytes)

        rc, stdout_data = _run_cli(
            ["--input", str(input_file), "--out", str(out_file), "--json"],
            capsys,
        )

        assert rc == 0
        assert out_file.exists()
        file_data = json.loads(out_file.read_text(encoding="utf-8"))
        assert file_data == stdout_data
        receipt = file_data.get("receipt", file_data)
        _assert_receipt_schema(receipt, raw_bytes)


class TestErrorHandling:
    def test_malformed_json_returns_exit_code_2(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        bad_file = tmp_path / "bad.json"
        bad_file.write_text("{not valid json", encoding="utf-8")

        rc = cli.main(["--input", str(bad_file), "--json"])
        assert rc == 2

    def test_missing_input_file_returns_exit_code_2(
        self,
        tmp_path: Path,
    ) -> None:
        missing_file = tmp_path / "does_not_exist.json"

        rc = cli.main(["--input", str(missing_file), "--json"])
        assert rc == 2
