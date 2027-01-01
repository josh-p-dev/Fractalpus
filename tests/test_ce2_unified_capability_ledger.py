"""Tests for CE-2 #8354 unified capability_ledger schema v2 and exec_receipt_guard."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.octopus_ledger.ledger_schema_v2 import (
    CapabilityLedgerEventV2,
    append_capability_event,
    normalize_legacy_row,
)
from fractalpus.smartscripts.exec_receipt_guard import (
    DEFAULT_STDERR_TAIL_CHARS,
    validate_skill_id,
    write_exec_receipt,
)


class TestCapabilityLedgerV2Validation:
    """Strict validation rejects malformed rows without writing corrupt JSON."""

    @pytest.mark.parametrize("bad_cap", ["", "   ", None])
    def test_missing_or_blank_capability_id_raises_and_writes_nothing(
        self, tmp_path: Path, bad_cap: object
    ) -> None:
        ledger = tmp_path / "capability_ledger.jsonl"
        with pytest.raises(ValueError, match="capability_id"):
            append_capability_event(
                ledger,
                capability_id=bad_cap,  # type: ignore[arg-type]
                stage="invoked",
            )
        assert not ledger.exists() or ledger.read_text(encoding="utf-8") == ""

    @pytest.mark.parametrize("bad_stage", ["", "   ", None])
    def test_missing_or_blank_stage_raises_and_writes_nothing(
        self, tmp_path: Path, bad_stage: object
    ) -> None:
        ledger = tmp_path / "capability_ledger.jsonl"
        with pytest.raises(ValueError, match="stage"):
            append_capability_event(
                ledger,
                capability_id="smartscript.pre_pr_verify",
                stage=bad_stage,  # type: ignore[arg-type]
            )
        assert not ledger.exists() or ledger.read_text(encoding="utf-8") == ""

    def test_valid_event_appends_canonical_v2_json(self, tmp_path: Path) -> None:
        ledger = tmp_path / "capability_ledger.jsonl"
        ev = append_capability_event(
            ledger,
            capability_id="smartscript.pre_pr_verify",
            stage="effective",
            ok=True,
            tokens_saved_est=420,
            latency_ms=12.5,
            verified=True,
            metadata={"repo": "Fractalpus"},
        )
        assert isinstance(ev, CapabilityLedgerEventV2)
        lines = ledger.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        parsed = json.loads(lines[0])
        assert parsed["schema_version"] == "2.0"
        assert parsed["capability_id"] == "smartscript.pre_pr_verify"
        assert parsed["stage"] == "effective"
        assert parsed["ok"] is True
        assert parsed["tokens_saved_est"] == 420
        assert parsed["latency_ms"] == 12.5
        assert parsed["verified"] is True
        assert parsed["metadata"] == {"repo": "Fractalpus"}


class TestConcurrencyStress:
    """16 threads x 50 events = 800/800 valid JSON lines with 0 corrupt rows."""

    def test_16_threads_50_events_each_zero_corrupt_rows(self, tmp_path: Path) -> None:
        ledger = tmp_path / "capability_ledger.jsonl"
        num_threads = 16
        events_per_thread = 50

        def _worker(tid: int) -> None:
            for i in range(events_per_thread):
                append_capability_event(
                    ledger,
                    capability_id=f"organ.worker_{tid}",
                    stage="invoked",
                    ok=True,
                    tokens_saved_est=i,
                    latency_ms=float(i) * 0.1,
                    metadata={"tid": tid, "seq": i},
                )

        with ThreadPoolExecutor(max_workers=num_threads) as pool:
            futures = [pool.submit(_worker, tid) for tid in range(num_threads)]
            for fut in futures:
                fut.result()

        raw_lines = ledger.read_text(encoding="utf-8").splitlines()
        assert len(raw_lines) == num_threads * events_per_thread
        corrupt = 0
        seen: set[tuple[int, int]] = set()
        for line in raw_lines:
            try:
                obj = json.loads(line)
                seen.add((obj["metadata"]["tid"], obj["metadata"]["seq"]))
            except (json.JSONDecodeError, KeyError, TypeError):
                corrupt += 1
        assert corrupt == 0
        assert len(seen) == num_threads * events_per_thread


class TestLegacyNormalizer:
    """Normalizes all 4 historical ledger shapes into CapabilityLedgerEventV2."""

    def test_jit_wal_post_omitting_capability_id(self) -> None:
        row = {
            "event": "jit_wal_post",
            "ok": True,
            "latency_ms": 4.2,
            "ts_utc": "2027-01-01T00:00:00Z",
        }
        ev = normalize_legacy_row(row)
        assert ev.capability_id == "jit_wal_post"
        assert ev.stage == "jit_wal_post"
        assert ev.ok is True
        assert ev.latency_ms == 4.2
        assert ev.utc == "2027-01-01T00:00:00Z"

    def test_s2_deepseek_floor_omitting_stage(self) -> None:
        row = {
            "capability_id": "s2_deepseek_floor",
            "status": "success",
            "tokens_saved_est": 150,
            "timestamp": "2027-01-01T01:00:00Z",
        }
        ev = normalize_legacy_row(row)
        assert ev.capability_id == "s2_deepseek_floor"
        assert ev.stage == "effective"
        assert ev.ok is True
        assert ev.tokens_saved_est == 150
        assert ev.utc == "2027-01-01T01:00:00Z"

    def test_rev49_v1_schema(self) -> None:
        row = {
            "schema_version": "1.0",
            "organ_id": "fractalpus.comms.envelope",
            "event_type": "invoked",
            "ts_utc": "2027-01-01T02:00:00Z",
            "latency_ms": 1.5,
            "tokens_saved_est": 30,
            "detail": {"verified": True},
        }
        ev = normalize_legacy_row(row)
        assert ev.capability_id == "fractalpus.comms.envelope"
        assert ev.stage == "invoked"
        assert ev.ok is True
        assert ev.tokens_saved_est == 30
        assert ev.verified is True
        assert ev.metadata["detail"] == {"verified": True}

    def test_minimal_legacy_row(self) -> None:
        row = {
            "skill_id": "pre-pr-verify",
            "success": False,
            "savings_tokens": 0,
            "ts": "2027-01-01T03:00:00Z",
        }
        ev = normalize_legacy_row(row)
        assert ev.capability_id == "pre-pr-verify"
        assert ev.stage == "invoked"
        assert ev.ok is False
        assert ev.tokens_saved_est == 0
        assert ev.utc == "2027-01-01T03:00:00Z"


class TestExecReceiptGuard:
    """Exec receipts reject unknown/blank skill_id and bound stderr_tail on failure."""

    @pytest.mark.parametrize("bad_skill", ["", "   ", "unknown", "UNKNOWN", " Unknown "])
    def test_rejects_blank_or_unknown_skill_id(
        self, tmp_path: Path, bad_skill: str
    ) -> None:
        receipt_file = tmp_path / "exec_receipts.jsonl"
        with pytest.raises(ValueError, match="skill_id"):
            validate_skill_id(bad_skill)
        with pytest.raises(ValueError, match="skill_id"):
            write_exec_receipt(receipt_file, skill_id=bad_skill, ok=True)
        assert not receipt_file.exists() or receipt_file.read_text(encoding="utf-8") == ""

    def test_valid_receipt_persists_positive_tokens_saved(self, tmp_path: Path) -> None:
        receipt_file = tmp_path / "exec_receipts.jsonl"
        rec = write_exec_receipt(
            receipt_file,
            skill_id="ci-unblock",
            ok=True,
            tokens_saved_est=375,
            latency_ms=42.0,
        )
        assert rec["skill_id"] == "ci-unblock"
        assert rec["tokens_saved_est"] == 375
        lines = receipt_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        parsed = json.loads(lines[0])
        assert parsed["skill_id"] == "ci-unblock"
        assert parsed["tokens_saved_est"] == 375
        assert parsed["ok"] is True

    def test_failure_attaches_bounded_stderr_tail(self, tmp_path: Path) -> None:
        receipt_file = tmp_path / "exec_receipts.jsonl"
        long_stderr = "X" * 1200 + "FINAL_ERROR_MARKER"
        rec = write_exec_receipt(
            receipt_file,
            skill_id="pre-pr-verify",
            ok=False,
            tokens_saved_est=0,
            stderr=long_stderr,
        )
        assert "stderr_tail" in rec
        assert len(rec["stderr_tail"]) == DEFAULT_STDERR_TAIL_CHARS
        assert rec["stderr_tail"].endswith("FINAL_ERROR_MARKER")
        parsed = json.loads(receipt_file.read_text(encoding="utf-8").splitlines()[0])
        assert parsed["ok"] is False
        assert parsed["stderr_tail"].endswith("FINAL_ERROR_MARKER")

    def test_smartscripts_entrypoint_reexports_and_enforces_guard(
        self, tmp_path: Path
    ) -> None:
        from fractalpus import smartscripts

        receipt_file = tmp_path / "entrypoint_receipts.jsonl"
        assert smartscripts.validate_skill_id("merge-closeout") == "merge-closeout"
        with pytest.raises(ValueError, match="skill_id"):
            smartscripts.write_exec_receipt(receipt_file, skill_id="unknown", ok=True)
        assert not receipt_file.exists()

        rec = smartscripts.write_exec_receipt(
            receipt_file,
            skill_id="merge-closeout",
            ok=False,
            tokens_saved_est=120,
            stderr="E" * (smartscripts.DEFAULT_STDERR_TAIL_CHARS + 50) + "END",
        )
        assert rec["schema_version"] == "exec_receipt.v2"
        assert rec["tokens_saved_est"] == 120
        assert len(rec["stderr_tail"]) == smartscripts.DEFAULT_STDERR_TAIL_CHARS
        assert rec["stderr_tail"].endswith("END")
        persisted = json.loads(receipt_file.read_text(encoding="utf-8").splitlines()[0])
        assert persisted["skill_id"] == "merge-closeout"
        assert persisted["ok"] is False
        assert persisted["stderr_tail"].endswith("END")
