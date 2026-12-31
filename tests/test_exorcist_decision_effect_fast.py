"""Regression timing and durability tests for batched exorcist ledger emissions."""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest import mock

import pytest

from fractalpus.exorcist_cells.models import (
    emit_exorcist_decision_effect,
    exorcist_ops_dir_context,
)
from fractalpus.octopus_ledger import emitter as ledger_emitter


def _read_ledger_rows(ops_dir: Path) -> list[dict]:
    ledger_path = ops_dir / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return []
    return [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_batched_emit_persists_all_receipts_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    ops_dir = tmp_path / ".ops"
    count = 50
    append_calls = 0
    orig_append = ledger_emitter._atomic_append_records

    def counting_append(path: Path, records: list[dict]) -> bool:
        nonlocal append_calls
        append_calls += 1
        return orig_append(path, records)

    with mock.patch.object(
        ledger_emitter, "_atomic_append_records", side_effect=counting_append
    ):
        t0 = time.perf_counter()
        with exorcist_ops_dir_context(ops_dir):
            for idx in range(count):
                receipt = emit_exorcist_decision_effect(
                    organ_id="exorcist_cells",
                    action=f"scan_{idx}",
                    consumer_id="exorcise_cli",
                    activation_mechanism="exorcise --harvest",
                    before=idx,
                    after=idx + 1,
                    receipt_id=f"rcpt-{idx}",
                    effective=True,
                    provenance="synthetic_test",
                )
                assert receipt is not None
                assert receipt["buffered"] is True
                assert receipt["organ_id"] == "exorcist_cells"
        elapsed = time.perf_counter() - t0

    assert append_calls == 1, f"expected 1 batched write, got {append_calls}"
    assert elapsed < 5.0, f"batched emission too slow: {elapsed:.2f}s"

    rows = _read_ledger_rows(ops_dir)
    assert len(rows) == count
    seen_receipt_ids = {
        r["detail"]["decision_effect"]["behavioral_delta"]["receipt_id"]
        for r in rows
    }
    assert seen_receipt_ids == {f"rcpt-{idx}" for idx in range(count)}


def test_nested_context_flushes_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    outer_ops = tmp_path / "outer" / ".ops"
    inner_ops = tmp_path / "inner" / ".ops"

    with exorcist_ops_dir_context(outer_ops):
        emit_exorcist_decision_effect(
            organ_id="exorcist_cells",
            action="outer",
            consumer_id="exorcise_cli",
            activation_mechanism="exorcise --harvest",
            before=0,
            after=1,
            receipt_id="outer-1",
            effective=False,
            provenance="synthetic_test",
        )
        with exorcist_ops_dir_context(inner_ops):
            emit_exorcist_decision_effect(
                organ_id="exorcist_cells",
                action="inner",
                consumer_id="exorcise_cli",
                activation_mechanism="exorcise --harvest",
                before=0,
                after=1,
                receipt_id="inner-1",
                effective=False,
                provenance="synthetic_test",
            )
        # Inner flushed on exit; outer not yet flushed.
        inner_rows = _read_ledger_rows(inner_ops)
        assert len(inner_rows) == 1
        assert (
            inner_rows[0]["detail"]["decision_effect"]["behavioral_delta"]["receipt_id"]
            == "inner-1"
        )
        assert _read_ledger_rows(outer_ops) == []

    outer_rows = _read_ledger_rows(outer_ops)
    assert len(outer_rows) == 1
    assert (
        outer_rows[0]["detail"]["decision_effect"]["behavioral_delta"]["receipt_id"]
        == "outer-1"
    )


def test_flush_occurs_even_on_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    ops_dir = tmp_path / ".ops"

    with (
        pytest.raises(RuntimeError, match="boom"),
        exorcist_ops_dir_context(ops_dir),
    ):
        emit_exorcist_decision_effect(
            organ_id="exorcist_cells",
            action="before_error",
            consumer_id="exorcise_cli",
            activation_mechanism="exorcise --harvest",
            before="a",
            after="b",
            receipt_id="err-rcpt",
            effective=False,
            provenance="synthetic_test",
        )
        raise RuntimeError("boom")

    rows = _read_ledger_rows(ops_dir)
    assert len(rows) == 1
    assert (
        rows[0]["detail"]["decision_effect"]["behavioral_delta"]["receipt_id"]
        == "err-rcpt"
    )


def test_unbuffered_outside_context_writes_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    ops_dir = tmp_path / ".ops"

    receipt = emit_exorcist_decision_effect(
        organ_id="exorcist_cells",
        action="direct",
        consumer_id="exorcise_cli",
        activation_mechanism="exorcise --harvest",
        before=0,
        after=1,
        receipt_id="direct-1",
        effective=False,
        provenance="synthetic_test",
        ops_dir=ops_dir,
    )
    assert receipt is not None
    assert "buffered" not in receipt

    rows = _read_ledger_rows(ops_dir)
    assert len(rows) == 1
    assert (
        rows[0]["detail"]["decision_effect"]["behavioral_delta"]["receipt_id"]
        == "direct-1"
    )
