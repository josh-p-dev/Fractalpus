"""Behavioral falsification tests for EO-1 #8798 canary rollback gate."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.pack_rollout_controller import (
    PackRolloutController,
    evaluate_pack_canary_receipt_gate,
)
from fractalpus.smartscripts_cells.canary_rollback_gate import (
    ACTION_HOLD_INSUFFICIENT_SAMPLES,
    ACTION_HOLD_NO_RECEIPTS,
    ACTION_PROMOTE,
    ACTION_ROLLBACK,
    CanaryGateDecision,
    evaluate_canary_receipts,
    load_exec_receipts_jsonl,
)

PREV_SHA384 = "a" * 96
CAND_SHA384 = "b" * 96
OTHER_SHA384 = "c" * 96


def _receipt(
    *,
    ok: bool = True,
    latency_ms: float = 25.0,
    pack_sha384: str = CAND_SHA384,
) -> dict[str, Any]:
    return {
        "ok": ok,
        "latency_ms": latency_ms,
        "pack_sha384": pack_sha384,
    }


def _write_lockfile(path: Path, packs: dict[str, Any]) -> Path:
    path.write_text(json.dumps({"packs": packs}, indent=2, sort_keys=True), encoding="utf-8")
    return path


def _read_lockfile(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_ten_green_receipts_promotes_and_writes_atomic_receipt(tmp_path: Path) -> None:
    receipts = [_receipt(ok=True, latency_ms=20.0 + i) for i in range(10)]
    receipt_dir = tmp_path / "receipts"
    decision = evaluate_canary_receipts(
        "alpha-pack",
        receipts,
        previous_sha384=PREV_SHA384,
        candidate_sha384=CAND_SHA384,
        receipt_dir=receipt_dir,
    )
    assert isinstance(decision, CanaryGateDecision)
    assert decision.action == ACTION_PROMOTE
    assert decision.active_sha384 == CAND_SHA384
    assert decision.valid_receipts == 10
    assert decision.passed_receipts == 10
    assert decision.failed_receipts == 0
    assert decision.pass_rate == 1.0
    assert decision.error_rate == 0.0
    assert decision.receipt_path is not None

    rpath = Path(decision.receipt_path)
    assert rpath.is_file()
    payload = json.loads(rpath.read_text(encoding="utf-8"))
    assert payload["action"] == ACTION_PROMOTE
    assert payload["active_sha384"] == CAND_SHA384
    assert payload["timestamp_utc"]


def test_three_failing_receipts_rolls_back_lockfile_and_writes_receipt(tmp_path: Path) -> None:
    lockfile = _write_lockfile(
        tmp_path / "depot.lock.json",
        {
            "alpha-pack": {"sha384": CAND_SHA384, "version": "1.2.0"},
            "beta-pack": {"sha384": OTHER_SHA384},
        },
    )
    receipt_dir = tmp_path / "receipts"
    receipts = [_receipt(ok=False, latency_ms=40.0) for _ in range(3)]
    decision = evaluate_canary_receipts(
        "alpha-pack",
        receipts,
        previous_sha384=PREV_SHA384,
        candidate_sha384=CAND_SHA384,
        lockfile_path=lockfile,
        receipt_dir=receipt_dir,
    )
    assert decision.action == ACTION_ROLLBACK
    assert decision.active_sha384 == PREV_SHA384
    assert decision.failed_receipts == 3
    assert decision.error_rate == 1.0

    lock_after = _read_lockfile(lockfile)
    assert lock_after["packs"]["alpha-pack"]["sha384"] == PREV_SHA384
    assert lock_after["packs"]["alpha-pack"]["version"] == "1.2.0"
    assert lock_after["packs"]["beta-pack"]["sha384"] == OTHER_SHA384

    assert decision.receipt_path is not None
    payload = json.loads(Path(decision.receipt_path).read_text(encoding="utf-8"))
    assert payload["action"] == ACTION_ROLLBACK
    assert payload["active_sha384"] == PREV_SHA384
    assert payload["failed_receipts"] == 3


def test_zero_receipts_holds_without_touching_lockfile(tmp_path: Path) -> None:
    lockfile = _write_lockfile(
        tmp_path / "depot.lock.json",
        {"alpha-pack": {"sha384": CAND_SHA384}},
    )
    before = lockfile.read_bytes()
    decision = evaluate_canary_receipts(
        "alpha-pack",
        [],
        previous_sha384=PREV_SHA384,
        candidate_sha384=CAND_SHA384,
        lockfile_path=lockfile,
        receipt_dir=tmp_path / "receipts",
    )
    assert decision.action == ACTION_HOLD_NO_RECEIPTS
    assert decision.valid_receipts == 0
    assert decision.receipt_path is None
    assert lockfile.read_bytes() == before


def test_mixed_receipts_promote_rollback_and_insufficient_hold(tmp_path: Path) -> None:
    lockfile = _write_lockfile(
        tmp_path / "depot.lock.json",
        {"alpha-pack": {"sha384": CAND_SHA384}},
    )
    insufficient = evaluate_canary_receipts(
        "alpha-pack",
        [_receipt(ok=True) for _ in range(4)],
        previous_sha384=PREV_SHA384,
        candidate_sha384=CAND_SHA384,
        min_samples=10,
        lockfile_path=lockfile,
    )
    assert insufficient.action == ACTION_HOLD_INSUFFICIENT_SAMPLES
    assert _read_lockfile(lockfile)["packs"]["alpha-pack"]["sha384"] == CAND_SHA384

    passing = evaluate_canary_receipts(
        "alpha-pack",
        [_receipt(ok=True) for _ in range(9)] + [_receipt(ok=False)],
        previous_sha384=PREV_SHA384,
        candidate_sha384=CAND_SHA384,
        min_samples=10,
        min_pass_rate=0.9,
        error_rate_threshold=0.5,
        lockfile_path=lockfile,
    )
    assert passing.action == ACTION_PROMOTE
    assert passing.pass_rate == 0.9

    failing = evaluate_canary_receipts(
        "alpha-pack",
        [_receipt(ok=True) for _ in range(4)] + [_receipt(ok=False) for _ in range(6)],
        previous_sha384=PREV_SHA384,
        candidate_sha384=CAND_SHA384,
        min_samples=10,
        error_rate_threshold=0.5,
        lockfile_path=lockfile,
    )
    assert failing.action == ACTION_ROLLBACK
    assert _read_lockfile(lockfile)["packs"]["alpha-pack"]["sha384"] == PREV_SHA384


def test_latency_regression_triggers_rollback(tmp_path: Path) -> None:
    lockfile = _write_lockfile(
        tmp_path / "depot.lock.json",
        {"alpha-pack": {"sha384": CAND_SHA384}},
    )
    decision_max = evaluate_canary_receipts(
        "alpha-pack",
        [_receipt(ok=True, latency_ms=250.0) for _ in range(5)],
        previous_sha384=PREV_SHA384,
        candidate_sha384=CAND_SHA384,
        max_latency_ms=100.0,
        lockfile_path=lockfile,
    )
    assert decision_max.action == ACTION_ROLLBACK
    assert "max_latency_exceeded" in decision_max.reason
    assert _read_lockfile(lockfile)["packs"]["alpha-pack"]["sha384"] == PREV_SHA384

    _write_lockfile(tmp_path / "depot.lock.json", {"alpha-pack": {"sha384": CAND_SHA384}})
    decision_factor = evaluate_canary_receipts(
        "alpha-pack",
        [_receipt(ok=True, latency_ms=180.0) for _ in range(5)],
        previous_sha384=PREV_SHA384,
        candidate_sha384=CAND_SHA384,
        baseline_latency_ms=50.0,
        latency_regression_factor=2.0,
        lockfile_path=lockfile,
    )
    assert decision_factor.action == ACTION_ROLLBACK
    assert "latency_regression" in decision_factor.reason
    assert _read_lockfile(lockfile)["packs"]["alpha-pack"]["sha384"] == PREV_SHA384


def test_malformed_receipts_and_unrelated_digests_handled_safely(tmp_path: Path) -> None:
    bad_items: list[Any] = [
        "not-a-mapping",
        {"ok": "yes", "latency_ms": 10.0, "pack_sha384": CAND_SHA384},
        {"ok": True, "latency_ms": math.nan, "pack_sha384": CAND_SHA384},
        {"ok": True, "latency_ms": math.inf, "pack_sha384": CAND_SHA384},
        {"ok": True, "latency_ms": -5.0, "pack_sha384": CAND_SHA384},
        {"ok": True, "latency_ms": 10.0, "pack_sha384": "bad-digest"},
        _receipt(ok=False, latency_ms=10.0, pack_sha384=OTHER_SHA384),
        _receipt(ok=True, latency_ms=15.0, pack_sha384=CAND_SHA384),
    ]
    decision = evaluate_canary_receipts(
        "alpha-pack",
        bad_items,
        previous_sha384=PREV_SHA384,
        candidate_sha384=CAND_SHA384,
        min_samples=1,
    )
    assert decision.action == ACTION_PROMOTE
    assert decision.total_receipts == len(bad_items)
    assert decision.valid_receipts == 1
    assert decision.malformed_receipts == 6

    jsonl_path = tmp_path / "exec_receipts.jsonl"
    jsonl_path.write_text(
        "\n".join(
            [
                json.dumps(_receipt(ok=True, latency_ms=12.0)),
                "{broken-json",
                "123",
                "",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    loaded = load_exec_receipts_jsonl(jsonl_path)
    assert len(loaded) == 3


def test_controller_and_convenience_wiring_end_to_end(tmp_path: Path) -> None:
    lockfile = _write_lockfile(
        tmp_path / "depot.lock.json",
        {"alpha-pack": {"sha384": CAND_SHA384}},
    )
    state_dir = tmp_path / "rollouts"
    controller = PackRolloutController(lockfile_path=lockfile, state_dir=state_dir)

    dec_promote = controller.evaluate_receipt_gate(
        "alpha-pack",
        [_receipt(ok=True, latency_ms=30.0) for _ in range(10)],
        previous_sha384=PREV_SHA384,
        candidate_sha384=CAND_SHA384,
    )
    assert dec_promote.action == ACTION_PROMOTE

    dec_rollback = evaluate_pack_canary_receipt_gate(
        lockfile,
        "alpha-pack",
        [_receipt(ok=False, latency_ms=30.0) for _ in range(3)],
        previous_sha384=PREV_SHA384,
        candidate_sha384=CAND_SHA384,
        state_dir=state_dir,
    )
    assert dec_rollback.action == ACTION_ROLLBACK
    assert _read_lockfile(lockfile)["packs"]["alpha-pack"]["sha384"] == PREV_SHA384
