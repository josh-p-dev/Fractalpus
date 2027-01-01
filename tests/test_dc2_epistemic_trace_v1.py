"""Unit tests for the live 6-tuple epistemic capability chain trace-v1 runtime."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.epistemic.capability_chain_trace import (
    GENESIS_PREV_HASH,
    REQUIRED_STAGES,
    TRACE_SCHEMA_VERSION,
    ActionPlan,
    DiffVerdict,
    EvidenceSnapshot,
    ExecutionReceipt,
    Hypothesis,
    IndependentWitness,
    append_trace_tuple,
    main,
    validate_trace_chain,
)


def _sample_tuple(suffix: str = "1") -> tuple[
    EvidenceSnapshot,
    Hypothesis,
    ActionPlan,
    ExecutionReceipt,
    DiffVerdict,
    IndependentWitness,
]:
    return (
        EvidenceSnapshot(
            snapshot_id=f"ev-{suffix}",
            source="unit_test",
            summary="Captured state snapshot",
            captured_utc="2027-01-01T00:00:00Z",
            digest=f"dig-ev-{suffix}",
        ),
        Hypothesis(
            hypothesis_id=f"hyp-{suffix}",
            snapshot_id=f"ev-{suffix}",
            statement="Applying fix resolves issue",
            confidence=0.9,
            falsification_test="pytest -q tests/test_dc2_epistemic_trace_v1.py",
        ),
        ActionPlan(
            plan_id=f"plan-{suffix}",
            hypothesis_id=f"hyp-{suffix}",
            action="apply_patch",
            target="fractalpus/epistemic/capability_chain_trace.py",
            rationale="Enforce trace-v1 hash chaining",
        ),
        ExecutionReceipt(
            receipt_id=f"rcpt-{suffix}",
            plan_id=f"plan-{suffix}",
            exit_code=0,
            stdout_digest=f"dig-out-{suffix}",
            executed_utc="2027-01-01T00:00:01Z",
            artifacts=("fractalpus/epistemic/capability_chain_trace.py",),
        ),
        DiffVerdict(
            verdict_id=f"verd-{suffix}",
            receipt_id=f"rcpt-{suffix}",
            passed=True,
            summary="All invariants hold",
            diff_digest=f"dig-diff-{suffix}",
        ),
        IndependentWitness(
            witness_id=f"wit-{suffix}",
            verdict_id=f"verd-{suffix}",
            witness_role="verifier",
            attested=True,
            notes="Verified independently",
        ),
    )


def test_full_six_tuple_round_trip(tmp_path: Path) -> None:
    trace_path = tmp_path / "nested" / "trace.ndjson"
    records = append_trace_tuple(trace_path, *_sample_tuple("1"))

    assert len(records) == len(REQUIRED_STAGES)
    assert [r["stage"] for r in records] == list(REQUIRED_STAGES)
    assert records[0]["prev_hash"] == GENESIS_PREV_HASH
    assert records[0]["schema_version"] == TRACE_SCHEMA_VERSION

    result = validate_trace_chain(trace_path)
    assert result.ok is True
    assert result.records_validated == 6
    assert result.missing_stage is None
    assert result.hash_chain_broken is False
    assert result.corrupt_line is None


def test_multi_tuple_chain_continuity(tmp_path: Path) -> None:
    trace_path = tmp_path / "trace.ndjson"
    append_trace_tuple(trace_path, *_sample_tuple("1"))
    append_trace_tuple(trace_path, *_sample_tuple("2"))

    result = validate_trace_chain(trace_path)
    assert result.ok is True
    assert result.records_validated == 12
    assert result.hash_chain_broken is False


def test_missing_execution_receipt_rejected(tmp_path: Path) -> None:
    trace_path = tmp_path / "trace.ndjson"
    append_trace_tuple(trace_path, *_sample_tuple("1"))

    lines = trace_path.read_text(encoding="utf-8").splitlines()
    # Drop ExecutionReceipt (index 3, 4th line)
    del lines[3]
    trace_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = validate_trace_chain(trace_path)
    assert result.ok is False
    assert result.missing_stage == "ExecutionReceipt"


def test_tampered_evidence_snapshot_breaks_hash_chain(tmp_path: Path) -> None:
    trace_path = tmp_path / "trace.ndjson"
    append_trace_tuple(trace_path, *_sample_tuple("1"))

    lines = trace_path.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first["payload"]["summary"] = "tampered after witness"
    lines[0] = json.dumps(first, sort_keys=True, separators=(",", ":"))
    trace_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = validate_trace_chain(trace_path)
    assert result.ok is False
    assert result.hash_chain_broken is True


def test_corrupt_ndjson_line_reports_exact_line_number(tmp_path: Path) -> None:
    trace_path = tmp_path / "trace.ndjson"
    append_trace_tuple(trace_path, *_sample_tuple("1"))

    lines = trace_path.read_text(encoding="utf-8").splitlines()
    lines.insert(2, '{"schema_version":"trace-v1","broken":')
    trace_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = validate_trace_chain(trace_path)
    assert result.ok is False
    assert result.corrupt_line == 3


def test_cli_validate_exit_codes(tmp_path: Path) -> None:
    trace_path = tmp_path / "trace.ndjson"
    append_trace_tuple(trace_path, *_sample_tuple("1"))

    assert main(["--validate", str(trace_path)]) == 0

    trace_path.write_text("{not valid json\n", encoding="utf-8")
    assert main(["--validate", str(trace_path)]) != 0


def test_epistemic_cmd_trace_validate_live_entrypoint(
    tmp_path: Path, monkeypatch: object, capsys: object
) -> None:
    from fractalpus.commands import epistemic_cmd

    trace_path = tmp_path / "trace.ndjson"
    append_trace_tuple(trace_path, *_sample_tuple("1"))
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)

    rc = epistemic_cmd.main(["trace-validate", "trace.ndjson", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["records_validated"] == 6

    trace_path.write_text("{not valid json\n", encoding="utf-8")
    rc_bad = epistemic_cmd.main(["trace-validate", "trace.ndjson", "--json"])
    assert rc_bad == 1
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["ok"] is False
    assert bad_payload["corrupt_line"] == 1
