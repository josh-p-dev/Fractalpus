"""Behavioral tests for Issue #4504 Lane B: Jev receipt chain locking & diagnostics."""

from __future__ import annotations

import json
import multiprocessing
import types
from pathlib import Path

import pytest

from fractalpus.cost_arbitrage import (
    _verify_jev_hash_chain,
    collect_cost_arbitrage,
    format_cost_summary,
)
from fractalpus.jev_receipt_lock import (
    GENESIS_PREV_SHA256,
    append_chained_jev_receipt,
    canonical_json,
    compute_receipt_hash,
    ensure_locked_receipt_writer,
    read_tail_receipt_sha256,
)


def _mp_append_worker(ledger_path: str, worker_id: int, count: int) -> None:
    """Subprocess worker that appends ``count`` chained receipts concurrently."""
    target = Path(ledger_path)
    for idx in range(count):
        append_chained_jev_receipt(
            target,
            {
                "schema_version": "3.0.0",
                "call_id": f"mp-{worker_id}-{idx}",
                "ts_utc": "2026-12-29T17:00:00.000Z",
                "caller_scope": "test.multiprocess",
                "worker_id": worker_id,
                "seq": idx,
                "cost_usd_est": 0.0001,
            },
            timeout_s=20.0,
        )


def _make_chained_record(
    call_id: str,
    prev_sha: str,
    *,
    ts_utc: str = "2026-12-29T17:00:00.000Z",
    cost_usd_est: float = 0.0001,
) -> dict[str, object]:
    rec: dict[str, object] = {
        "schema_version": "3.0.0",
        "call_id": call_id,
        "ts_utc": ts_utc,
        "caller_scope": "test.chain_diag",
        "cost_usd_est": cost_usd_est,
        "prev_receipt_sha256": prev_sha,
    }
    rec["receipt_sha256"] = compute_receipt_hash(rec)
    return rec


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(canonical_json(rec) + "\n" for rec in records)
    path.write_text(text, encoding="utf-8")


def test_multiprocess_concurrent_appends_produce_valid_chain(tmp_path: Path) -> None:
    ledger = tmp_path / ".ops" / "jev_receipts.jsonl"
    num_workers = 4
    per_worker = 8
    ctx = multiprocessing.get_context("spawn")
    procs = [
        ctx.Process(target=_mp_append_worker, args=(str(ledger), wid, per_worker))
        for wid in range(num_workers)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=30.0)
        assert p.exitcode == 0

    expected_total = num_workers * per_worker
    lines = [ln for ln in ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == expected_total

    chain = _verify_jev_hash_chain(ledger)
    assert chain["observed"] is True
    assert chain["total_chained"] == expected_total
    assert chain["verified_links"] == expected_total
    assert chain["broken_links"] == 0
    assert chain["concurrent_append_forks"] == 0
    assert chain["tampered_records"] == 0
    assert chain["orphan_links"] == 0
    assert chain["diagnosis"] == "valid"
    assert chain["valid"] is True
    assert chain["head_sha256"] == read_tail_receipt_sha256(ledger)


def test_read_tail_receipt_sha256_missing_empty_and_valid(tmp_path: Path) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    assert read_tail_receipt_sha256(ledger) == GENESIS_PREV_SHA256

    ledger.write_text("", encoding="utf-8")
    assert read_tail_receipt_sha256(ledger) == GENESIS_PREV_SHA256

    rec = append_chained_jev_receipt(ledger, {"call_id": "tail-1"})
    assert read_tail_receipt_sha256(ledger) == rec["receipt_sha256"]


def test_distinguishes_concurrent_append_fork_from_tamper(tmp_path: Path) -> None:
    ledger = tmp_path / ".ops" / "jev_receipts.jsonl"
    r1 = _make_chained_record("c1", GENESIS_PREV_SHA256)
    r2 = _make_chained_record("c2", str(r1["receipt_sha256"]))
    # Pre-lock concurrent writer also read r1's hash as tail and appended r3.
    r3_fork = _make_chained_record("c3", str(r1["receipt_sha256"]))
    _write_jsonl(ledger, [r1, r2, r3_fork])

    report = collect_cost_arbitrage(tmp_path, since="all")
    chain = report["jev_chain"]
    assert chain["observed"] is True
    assert chain["total_chained"] == 3
    assert chain["verified_links"] == 2
    assert chain["broken_links"] == 1
    assert chain["concurrent_append_forks"] == 1
    assert chain["tampered_records"] == 0
    assert chain["orphan_links"] == 0
    assert chain["diagnosis"] == "concurrent_append_forks"
    assert chain["valid"] is False
    assert chain["head_sha256"] == r3_fork["receipt_sha256"]

    summary = format_cost_summary(report)
    assert "forks=1" in summary
    assert "diagnosis=concurrent_append_forks" in summary


def test_detects_genuine_payload_tamper(tmp_path: Path) -> None:
    ledger = tmp_path / ".ops" / "jev_receipts.jsonl"
    r1 = _make_chained_record("c1", GENESIS_PREV_SHA256)
    r2 = _make_chained_record("c2", str(r1["receipt_sha256"]))
    # Tamper payload after receipt_sha256 was computed.
    r2_tampered = dict(r2)
    r2_tampered["cost_usd_est"] = 99.99
    _write_jsonl(ledger, [r1, r2_tampered])

    chain = _verify_jev_hash_chain(ledger)
    assert chain["observed"] is True
    assert chain["total_chained"] == 2
    assert chain["verified_links"] == 1
    assert chain["broken_links"] == 1
    assert chain["tampered_records"] == 1
    assert chain["concurrent_append_forks"] == 0
    assert chain["orphan_links"] == 0
    assert chain["diagnosis"] == "payload_tamper"
    assert chain["valid"] is False


def test_detects_orphan_link_and_mixed_integrity_issues(tmp_path: Path) -> None:
    orphan_ledger = tmp_path / "orphan.jsonl"
    r1 = _make_chained_record("c1", GENESIS_PREV_SHA256)
    r2_orphan = _make_chained_record("c2", "f" * 64)
    _write_jsonl(orphan_ledger, [r1, r2_orphan])

    orphan_chain = _verify_jev_hash_chain(orphan_ledger)
    assert orphan_chain["orphan_links"] == 1
    assert orphan_chain["concurrent_append_forks"] == 0
    assert orphan_chain["tampered_records"] == 0
    assert orphan_chain["diagnosis"] == "orphan_links"
    assert orphan_chain["valid"] is False

    mixed_ledger = tmp_path / "mixed.jsonl"
    r2_valid = _make_chained_record("c2", str(r1["receipt_sha256"]))
    r3_fork = _make_chained_record("c3", str(r1["receipt_sha256"]))
    r4_tampered = _make_chained_record("c4", str(r3_fork["receipt_sha256"]))
    r4_tampered["caller_scope"] = "tampered.scope"
    _write_jsonl(mixed_ledger, [r1, r2_valid, r3_fork, r4_tampered])

    mixed_chain = _verify_jev_hash_chain(mixed_ledger)
    assert mixed_chain["concurrent_append_forks"] == 1
    assert mixed_chain["tampered_records"] == 1
    assert mixed_chain["diagnosis"] == "mixed_integrity_issues"
    assert mixed_chain["valid"] is False


def test_ensure_locked_receipt_writer_idempotent_and_retries(tmp_path: Path) -> None:
    calls = {"n": 0}
    target = tmp_path / "jev_receipts.jsonl"

    def _flaky_append(receipt: dict[str, object], path: Path | str = target) -> dict[str, object]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("simulated lock contention")
        return {"ok": True, "path": str(path), "call_id": receipt.get("call_id")}

    fake_mod = types.SimpleNamespace(
        DEFAULT_RECEIPT_LEDGER_PATH=target,
        append_receipt=_flaky_append,
    )
    assert ensure_locked_receipt_writer(fake_mod, timeout_s=2.0) is True
    first_wrapper = fake_mod.append_receipt
    assert ensure_locked_receipt_writer(fake_mod, timeout_s=2.0) is True
    assert fake_mod.append_receipt is first_wrapper

    out = fake_mod.append_receipt({"call_id": "retry-1"}, path=target)
    assert out["ok"] is True
    assert calls["n"] == 2


def test_jev_writers_wire_receipt_lock() -> None:
    from fractalpus import auto_transmission, jev_adapter, jev_triage_reflex

    assert callable(jev_adapter.append_chained_jev_receipt)
    assert callable(auto_transmission._ensure_locked_receipt_writer)
    # Verify underlying receipt module wrapped by jev_adapter import.
    assert getattr(jev_adapter._jev_receipts_mod.append_receipt, "_jev_receipt_lock_wrapped", False) is True
    # Confirm jev_triage_reflex imports cleanly and exposes run_jev_triage_reflex.
    assert callable(jev_triage_reflex.run_jev_triage_reflex)


def test_hash_matches_scripts_jev_receipts_canonical_formula(tmp_path: Path) -> None:
    from fractalpus import jev_receipts

    ledger = tmp_path / "jev_receipts.jsonl"
    rec = append_chained_jev_receipt(
        ledger,
        {
            "schema_version": "3.0.0",
            "call_id": "compat-1",
            "ts_utc": "2026-12-29T17:00:00.000Z",
            "caller_scope": "test.compat",
        },
    )
    raw = json.loads(ledger.read_text(encoding="utf-8").strip())
    assert raw["prev_receipt_sha256"] == GENESIS_PREV_SHA256
    assert raw["receipt_sha256"] == rec["receipt_sha256"]
    assert raw["receipt_sha256"] == compute_receipt_hash(raw)

    chain_res = jev_receipts.verify_receipt_chain(ledger)
    assert chain_res["ok"] is True
    assert chain_res["count"] == 1
    assert chain_res["head_sha256"] == rec["receipt_sha256"]

    with pytest.raises(ValueError):
        append_chained_jev_receipt(ledger, {"bad": float("nan")})
    # Failed append must not corrupt the existing ledger.
    assert jev_receipts.verify_receipt_chain(ledger)["ok"] is True
