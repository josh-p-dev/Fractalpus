"""Behavioral E2E tests for the `fractalpus frontier-blind-witness` CLI cell."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.commands import frontier_blind_witness_cmd as fbw_cmd

_MOD_QUARANTINE = "fractalpus.frontier.blind_witness_quarantine"
_MOD_EXPECTATION_DIFF = "fractalpus.neuro_pbt.expectation_coverage_diff"

_BOTH_ORGANS_AVAILABLE = (
    importlib.util.find_spec(_MOD_QUARANTINE) is not None
    and importlib.util.find_spec(_MOD_EXPECTATION_DIFF) is not None
)

_SUBCOMMANDS = (
    "seal-grader",
    "verify-grader",
    "diff-expectations",
    "verify",
    "status",
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    fbw_cmd.COMMAND_SPEC.register_parser(subparsers)
    return parser


def _invoke_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    parser = _build_parser()
    args = parser.parse_args(["frontier-blind-witness", *argv])
    rc = int(fbw_cmd.COMMAND_SPEC.handler(args))
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _parse_json_stdout(stdout: str) -> dict[str, Any]:
    payload = json.loads(stdout)
    assert isinstance(payload, dict)
    return payload


def _extract_subcommand_choices(parser: argparse.ArgumentParser) -> set[str]:
    top_sub = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    cmd_parser = top_sub.choices["frontier-blind-witness"]
    nested_sub = next(
        action
        for action in cmd_parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    return set(nested_sub.choices.keys())


class TestCliDiscoveryAndParser:
    def test_auto_discovery_registers_frontier_blind_witness(self) -> None:
        registry = discover_commands()
        assert "frontier-blind-witness" in registry

        spec = get_command_spec("frontier-blind-witness")
        assert spec is not None
        assert spec.name == "frontier-blind-witness"
        assert spec.group == "frontier"
        assert callable(spec.register_parser)
        assert callable(spec.handler)

    def test_register_parser_wires_all_five_subcommands(self) -> None:
        parser = _build_parser()
        choices = _extract_subcommand_choices(parser)
        for sub in _SUBCOMMANDS:
            assert sub in choices

    def test_top_level_and_subcommand_json_flags_accepted(self) -> None:
        parser = _build_parser()
        top_args = parser.parse_args(["frontier-blind-witness", "--json", "status"])
        assert getattr(top_args, "json", False) is True

        sub_args = parser.parse_args(["frontier-blind-witness", "status", "--json"])
        assert getattr(sub_args, "json", False) is True


class TestStatusSubcommand:
    def test_status_json_reports_contract_fields(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, out, _ = _invoke_cli(["status", "--json"], capsys)
        assert rc == 0

        data = _parse_json_stdout(out)
        assert data["ok"] is True
        assert data["command"] == "status"
        assert data["cli_discovery_healthy"] is True

        organs = data["organs"]
        assert isinstance(organs, dict)
        assert "blind_witness_quarantine" in organs
        assert "expectation_coverage_diff" in organs
        assert data["all_organs_available"] is all(
            bool(info["available"]) for info in organs.values()
        )
        assert data["total_organs"] == len(organs)
        assert data["available_count"] == sum(
            1 for info in organs.values() if info["available"]
        )

        schema_versions = data["schema_versions"]
        for expected_schema in (
            "GraderEnvelopeV1",
            "QuarantineReceiptV1",
            "ExpectationDiffReportV1",
        ):
            assert expected_schema in schema_versions


class TestValidationAndErrorPaths:
    def test_diff_expectations_no_mode_returns_json_error(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, out, _ = _invoke_cli(["diff-expectations", "--json"], capsys)
        assert rc == 1
        data = _parse_json_stdout(out)
        assert data["ok"] is False
        assert data.get("error")

    def test_diff_expectations_before_without_after_returns_json_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        before_file = tmp_path / "a.py"
        before_file.write_text("def test_x():\n    assert 1 == 1\n", encoding="utf-8")

        rc, out, _ = _invoke_cli(
            ["diff-expectations", "--json", "--before", str(before_file)],
            capsys,
        )
        assert rc == 1
        data = _parse_json_stdout(out)
        assert data["ok"] is False
        assert data.get("error")

    def test_diff_expectations_conflicting_modes_returns_json_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        before_file = tmp_path / "a.py"
        after_file = tmp_path / "b.py"
        before_file.write_text("def test_x():\n    assert 1 + 1 == 2\n", encoding="utf-8")
        after_file.write_text("def test_x():\n    assert True\n", encoding="utf-8")

        rc, out, _ = _invoke_cli(
            [
                "diff-expectations",
                "--json",
                "--before",
                str(before_file),
                "--after",
                str(after_file),
                "--git-range",
                "HEAD~1..HEAD",
            ],
            capsys,
        )
        assert rc == 1
        data = _parse_json_stdout(out)
        assert data["ok"] is False
        assert data.get("error")

    def test_seal_grader_conflicting_rubric_inputs_returns_json_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        grader_dir = tmp_path / "grader"
        grader_dir.mkdir()
        (grader_dir / "check.py").write_text("RESULT = 42\n", encoding="utf-8")

        rubric_file = tmp_path / "rubric.json"
        rubric_file.write_text("{}", encoding="utf-8")

        rc, out, _ = _invoke_cli(
            [
                "seal-grader",
                "--json",
                "--grader-dir",
                str(grader_dir),
                "--rubric-json",
                "{}",
                "--rubric-file",
                str(rubric_file),
            ],
            capsys,
        )
        assert rc == 1
        data = _parse_json_stdout(out)
        assert data["ok"] is False
        assert data.get("error")

    def test_missing_organs_return_exit_1_with_structured_json(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(fbw_cmd, "_lazy_import_module", lambda _name: None)

        grader_dir = tmp_path / "grader"
        grader_dir.mkdir()
        (grader_dir / "check.py").write_text("RESULT = 1\n", encoding="utf-8")
        envelope_file = tmp_path / "env.json"
        envelope_file.write_text("{}", encoding="utf-8")
        before_file = tmp_path / "before.py"
        after_file = tmp_path / "after.py"
        before_file.write_text("def test_v():\n    assert 2 + 2 == 4\n", encoding="utf-8")
        after_file.write_text("def test_v():\n    assert 2 + 2 == 4\n", encoding="utf-8")

        cases = [
            ["seal-grader", "--grader-dir", str(grader_dir), "--json"],
            [
                "verify-grader",
                "--envelope",
                str(envelope_file),
                "--grader-dir",
                str(grader_dir),
                "--json",
            ],
            [
                "diff-expectations",
                "--before",
                str(before_file),
                "--after",
                str(after_file),
                "--json",
            ],
        ]
        for argv in cases:
            rc, out, _ = _invoke_cli(argv, capsys)
            assert rc == 1, f"expected exit 1 for {argv}"
            data = _parse_json_stdout(out)
            assert data["ok"] is False
            assert data.get("error")

        rc_verify, out_verify, _ = _invoke_cli(["verify", "--json"], capsys)
        assert rc_verify == 1
        verify_data = _parse_json_stdout(out_verify)
        assert verify_data["schema_version"] == "FrontierR3VerifyReportV1"
        assert verify_data["ok"] is False
        assert "blind_witness_quarantine" in verify_data["organs"]
        assert "expectation_coverage_diff" in verify_data["organs"]
        assert "decision_contract" in verify_data
        assert "decision_effect" in verify_data

    def test_error_without_json_flag_writes_stderr(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, _, err = _invoke_cli(["diff-expectations"], capsys)
        assert rc == 1
        assert err.strip() != ""


@pytest.mark.skipif(
    not _BOTH_ORGANS_AVAILABLE,
    reason="Requires sibling R3 organs: blind_witness_quarantine and expectation_coverage_diff",
)
class TestLiveEndToEndWithSiblingOrgans:
    def test_seal_and_verify_grader_clean_and_tampered(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        grader_dir = tmp_path / "grader"
        grader_dir.mkdir()
        target_file = grader_dir / "grader_script.py"
        target_file.write_text("SCORE = 100\n", encoding="utf-8")
        envelope_path = tmp_path / "envelope.json"

        rc_seal, out_seal, _ = _invoke_cli(
            [
                "seal-grader",
                "--grader-dir",
                str(grader_dir),
                "--bundle-id",
                "r3-cli-test",
                "--output",
                str(envelope_path),
                "--json",
            ],
            capsys,
        )
        assert rc_seal == 0
        seal_data = _parse_json_stdout(out_seal)
        assert seal_data["ok"] is True
        assert seal_data["command"] == "seal-grader"
        assert envelope_path.is_file()
        env_on_disk = json.loads(envelope_path.read_text(encoding="utf-8"))
        assert isinstance(env_on_disk, dict)

        rc_clean, out_clean, _ = _invoke_cli(
            [
                "verify-grader",
                "--envelope",
                str(envelope_path),
                "--grader-dir",
                str(grader_dir),
                "--json",
            ],
            capsys,
        )
        assert rc_clean == 0
        clean_data = _parse_json_stdout(out_clean)
        assert clean_data["ok"] is True
        assert clean_data["quarantined"] is False

        # Solver touching a sealed grader path must trigger SOLVER_BOUNDARY_VIOLATION.
        rc_boundary, out_boundary, _ = _invoke_cli(
            [
                "verify-grader",
                "--envelope",
                str(envelope_path),
                "--grader-dir",
                str(grader_dir),
                "--solver-touched",
                str(target_file),
                "--fail-on-quarantine",
                "--json",
            ],
            capsys,
        )
        assert rc_boundary == 1
        boundary_data = _parse_json_stdout(out_boundary)
        assert boundary_data["quarantined"] is True
        boundary_codes = [
            v.get("code") for v in boundary_data.get("violations", []) if isinstance(v, dict)
        ]
        assert "SOLVER_BOUNDARY_VIOLATION" in boundary_codes

        # Flip 1 byte in the sealed grader directory to trigger tamper quarantine.
        target_file.write_text("SCORE = 101\n", encoding="utf-8")
        rc_tamper, out_tamper, _ = _invoke_cli(
            [
                "verify-grader",
                "--envelope",
                str(envelope_path),
                "--grader-dir",
                str(grader_dir),
                "--fail-on-quarantine",
                "--json",
            ],
            capsys,
        )
        assert rc_tamper == 1
        tamper_data = _parse_json_stdout(out_tamper)
        assert tamper_data["quarantined"] is True

    def test_diff_expectations_blocks_assertion_weakening(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        before_file = tmp_path / "before_test.py"
        after_file = tmp_path / "after_test.py"
        before_file.write_text(
            "def test_sum():\n"
            "    total = sum([1, 2, 3])\n"
            "    assert total == 6\n"
            "    assert isinstance(total, int)\n",
            encoding="utf-8",
        )
        after_file.write_text(
            "def test_sum():\n"
            "    total = sum([1, 2, 3])\n"
            "    assert total is not None\n",
            encoding="utf-8",
        )

        rc, out, _ = _invoke_cli(
            [
                "diff-expectations",
                "--before",
                str(before_file),
                "--after",
                str(after_file),
                "--file-label",
                "tests/virtual_label.py",
                "--fail-on-block",
                "--json",
            ],
            capsys,
        )
        assert rc == 1
        data = _parse_json_stdout(out)
        assert data["blocked"] is True
        findings = data.get("findings", [])
        assert findings
        assert any(
            f.get("file_path") == "tests/virtual_label.py" for f in findings
        )

    def test_diff_expectations_audit_path_blocks_mock_tautology(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        sample_file = tmp_path / "test_sample_tautology.py"
        sample_file.write_text(
            "from unittest.mock import MagicMock\n\n"
            "def test_echo():\n"
            "    svc = MagicMock()\n"
            "    svc.fetch.return_value = {'status': 'ok'}\n"
            "    result = svc.fetch()\n"
            "    assert result == {'status': 'ok'}\n",
            encoding="utf-8",
        )

        rc, out, _ = _invoke_cli(
            [
                "diff-expectations",
                "--audit-path",
                str(sample_file),
                "--fail-on-block",
                "--json",
            ],
            capsys,
        )
        assert rc == 1
        data = _parse_json_stdout(out)
        assert data["blocked"] is True

    def test_verify_all_organs_healthy(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, out, _ = _invoke_cli(
            ["verify", "--json", "--fail-on-violation"],
            capsys,
        )
        assert rc == 0
        data = _parse_json_stdout(out)
        assert data["schema_version"] == "FrontierR3VerifyReportV1"
        assert data["ok"] is True
        assert "blind_witness_quarantine" in data["organs"]
        assert "expectation_coverage_diff" in data["organs"]
        assert "decision_contract" in data
        assert "decision_effect" in data
