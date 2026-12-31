"""R7 before/after oracle verification and Jev outcome JSONL appender."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from fractalpus.ghost_hands.visual_cells.diff_metrics import compute_image_diff_metrics
from fractalpus.ghost_hands.visual_cells.effects import _emit_ghost_hands_decision_effect
from fractalpus.ghost_hands.visual_cells.image_decode import _read_raw_bytes
from fractalpus.ghost_hands.visual_cells.models import (
    SEMVER_3_0_0,
    R7OracleResult,
    VisualPrGateConfig,
)


def append_jev_outcome(
    record: dict[str, Any],
    *,
    outcomes_path: str | Path = ".ops/jev_outcomes.jsonl",
) -> Path:
    """Safely append a single JSONL outcome record with cross-platform file locking."""
    target = Path(outcomes_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".lock")
    payload = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

    with open(lock_path, "a+b") as lock_file:
        if os.name == "nt":
            lock_file.seek(0)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                with open(target, "ab") as out_file:
                    out_file.write(payload)
                    out_file.flush()
                    os.fsync(out_file.fileno())
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                with open(target, "ab") as out_file:
                    out_file.write(payload)
                    out_file.flush()
                    os.fsync(out_file.fileno())
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    return target


def _collect_digests(value: Any, out: set[str]) -> None:
    if isinstance(value, str):
        s = value.strip().lower()
        if s:
            out.add(s)
    elif isinstance(value, dict):
        for v in value.values():
            _collect_digests(v, out)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _collect_digests(item, out)


def _get_receipt_attr(receipt: Any, key: str) -> Any:
    if receipt is None:
        return None
    if isinstance(receipt, dict):
        return receipt.get(key)
    return getattr(receipt, key, None)


def _extract_receipt_fields(receipt: Any) -> tuple[str | None, str | None, set[str], bool | None]:
    """Extract ``(call_id, parent_event_id, frame_sha256s, defect_present)`` from a receipt."""
    if receipt is None:
        return None, None, set(), None

    raw_call_id = _get_receipt_attr(receipt, "call_id")
    call_id = str(raw_call_id).strip() if isinstance(raw_call_id, str) and raw_call_id.strip() else None

    raw_parent = _get_receipt_attr(receipt, "parent_event_id")
    parent_event_id = str(raw_parent).strip() if isinstance(raw_parent, str) and raw_parent.strip() else None

    digests: set[str] = set()
    for dkey in ("image_digests", "image_sha256", "sha256", "frame_sha256"):
        _collect_digests(_get_receipt_attr(receipt, dkey), digests)

    defect_present: bool | None = None
    raw_defect = _get_receipt_attr(receipt, "defect_present")
    if isinstance(raw_defect, bool):
        defect_present = raw_defect
    else:
        raw_verdict = _get_receipt_attr(receipt, "verdict")
        if isinstance(raw_verdict, str):
            v = raw_verdict.strip().upper()
            if v in {"FAIL", "REGRESSED", "DEFECT"}:
                defect_present = True
            elif v in {"PASS", "FIXED", "CLEAN"}:
                defect_present = False
        if defect_present is None:
            raw_score = _get_receipt_attr(receipt, "score")
            if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
                defect_present = float(raw_score) >= 0.5
        if defect_present is None:
            raw_answer = _get_receipt_attr(receipt, "answer")
            if isinstance(raw_answer, bool):
                defect_present = raw_answer
            elif isinstance(raw_answer, (int, float)):
                defect_present = float(raw_answer) >= 0.5
            elif isinstance(raw_answer, str):
                a = raw_answer.strip().upper()
                if a in {"FAIL", "REGRESSED", "DEFECT", "YES", "TRUE"}:
                    defect_present = True
                elif a in {"PASS", "FIXED", "CLEAN", "NO", "FALSE"}:
                    defect_present = False

    return call_id, parent_event_id, digests, defect_present


def verify_r7_before_after(
    before_frame: bytes | str | Path,
    after_frame: bytes | str | Path,
    *,
    before_receipt: Any = None,
    after_receipt: Any = None,
    before_call_id: str | None = None,
    after_call_id: str | None = None,
    parent_event_id: str | None = None,
    expected_before_sha256: str | None = None,
    expected_after_sha256: str | None = None,
    defect_before: bool = True,
    ask_pack_fn: Callable[..., Any] | None = None,
    config: VisualPrGateConfig | None = None,
    outcomes_path: str | Path = ".ops/jev_outcomes.jsonl",
    emit_outcome: bool = True,
    caller_scope: str = "ghost_hands.visual_pr_gate",
) -> R7OracleResult:
    """Verify a before/after visual frame pair with fail-closed R7 provenance checks."""
    del ask_pack_fn
    cfg = config or VisualPrGateConfig()
    ts = datetime.now(timezone.utc).isoformat()

    raw_before = _read_raw_bytes(before_frame)
    raw_after = _read_raw_bytes(after_frame)
    before_sha = hashlib.sha256(raw_before).hexdigest()
    after_sha = hashlib.sha256(raw_after).hexdigest()

    r_b_call_id, _r_b_parent, r_b_digests, _r_b_defect = _extract_receipt_fields(before_receipt)
    r_a_call_id, r_a_parent, r_a_digests, r_a_defect = _extract_receipt_fields(after_receipt)

    effective_before_call_id = (
        before_call_id.strip()
        if isinstance(before_call_id, str) and before_call_id.strip()
        else r_b_call_id
    )
    effective_after_call_id = (
        after_call_id.strip()
        if isinstance(after_call_id, str) and after_call_id.strip()
        else r_a_call_id
    )
    effective_parent_event_id = (
        parent_event_id.strip()
        if isinstance(parent_event_id, str) and parent_event_id.strip()
        else r_a_parent
    )

    exp_before = (
        expected_before_sha256.strip().lower()
        if isinstance(expected_before_sha256, str) and expected_before_sha256.strip()
        else None
    )
    exp_after = (
        expected_after_sha256.strip().lower()
        if isinstance(expected_after_sha256, str) and expected_after_sha256.strip()
        else None
    )

    before_digest_present = bool(r_b_digests) or exp_before is not None
    before_digest_ok = before_digest_present
    if exp_before is not None and exp_before != before_sha:
        before_digest_ok = False
    if r_b_digests and before_sha not in r_b_digests:
        before_digest_ok = False

    after_digest_present = bool(r_a_digests) or exp_after is not None
    after_digest_ok = after_digest_present
    if exp_after is not None and exp_after != after_sha:
        after_digest_ok = False
    if r_a_digests and after_sha not in r_a_digests:
        after_digest_ok = False

    provenance_verified = bool(
        effective_before_call_id
        and effective_after_call_id
        and effective_parent_event_id
        and effective_parent_event_id == effective_before_call_id
        and before_digest_ok
        and after_digest_ok
    )

    diff_metrics = compute_image_diff_metrics(
        raw_before,
        raw_after,
        tile_grid=cfg.tile_grid,
        overlap_ratio=cfg.overlap_ratio,
        tile_diff_threshold=cfg.tile_diff_threshold,
        ssim_min_threshold=cfg.ssim_min_threshold,
    )

    def _r7(
        verdict: str,
        reason: str,
        *,
        prov_ok: bool = True,
        effective: bool = False,
        outcome_emitted: bool = False,
        outcome_path_str: str | None = None,
        extra_detail: dict[str, Any] | None = None,
    ) -> R7OracleResult:
        detail = {"verdict": verdict, "reason": reason, **(extra_detail or {})}
        _emit_ghost_hands_decision_effect(
            action="verify_r7_before_after",
            consumer_id=caller_scope,
            activation_mechanism="verify_r7_before_after",
            before=before_sha[:16],
            after=f"{verdict}:{reason}:{after_sha[:16]}",
            receipt_id=effective_after_call_id or after_sha[:16],
            effective=effective,
            detail=detail,
        )
        return R7OracleResult(
            verdict=verdict,
            reason=reason,
            provenance_verified=prov_ok,
            before_sha256=before_sha,
            after_sha256=after_sha,
            before_call_id=effective_before_call_id,
            after_call_id=effective_after_call_id,
            parent_event_id=effective_parent_event_id,
            diff_metrics=diff_metrics,
            outcome_emitted=outcome_emitted,
            outcome_path=outcome_path_str,
            timestamp_utc=ts,
        )

    if not provenance_verified:
        return _r7("UNRESOLVED", "unverified_provenance", prov_ok=False)

    # Clean-pair negative control (NC-P4-03)
    if (
        not defect_before
        and not diff_metrics["blank_frame_collapse"]
        and not diff_metrics["dimension_mismatch"]
        and (diff_metrics["short_circuited"] or diff_metrics["mutated_tiles_count"] == 0)
    ):
        return _r7("UNRESOLVED", "clean_pair_no_defect")

    if diff_metrics["blank_frame_collapse"]:
        return _r7("REGRESSED", "blank_frame_collapse")

    if diff_metrics["dimension_mismatch"]:
        return _r7("REGRESSED", "dimension_mismatch")

    if r_a_defect is True:
        return _r7("REGRESSED", "defect_persists_or_regressed")

    if defect_before and diff_metrics["short_circuited"]:
        return _r7("UNRESOLVED", "no_visual_change")

    if defect_before and not diff_metrics["short_circuited"] and r_a_defect is False:
        outcome_emitted = False
        outcome_path_str: str | None = None
        if emit_outcome and provenance_verified:
            record = {
                "schema_version": SEMVER_3_0_0,
                "event_type": "outcome",
                "label_type": "defect_confirmed_fixed",
                "y_true": 1,
                "caller_scope": caller_scope,
                "call_id": effective_before_call_id,
                "after_call_id": effective_after_call_id,
                "parent_event_id": effective_before_call_id,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "verdict": "FIXED",
                "timestamp_utc": ts,
            }
            written_path = append_jev_outcome(record, outcomes_path=outcomes_path)
            outcome_emitted = True
            outcome_path_str = str(written_path)
        return _r7(
            "FIXED",
            "defect_confirmed_fixed",
            effective=True,
            outcome_emitted=outcome_emitted,
            outcome_path_str=outcome_path_str,
            extra_detail={"outcome_emitted": outcome_emitted},
        )

    return _r7("UNRESOLVED", "awaiting_pass2_confirmation")
