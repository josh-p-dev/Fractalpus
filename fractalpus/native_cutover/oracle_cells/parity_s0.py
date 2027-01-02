"""Pure-Blood S0 shadow parity diff and fallback tripwire cell."""
from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.circuit_breaker import (
    discover_cutover_oracle_s0_binary,
)
from fractalpus.native_cutover.oracle_cells.common import (
    _reject_json_constant,
    _sha256_canonical,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


@dataclass(frozen=True)
class ParityDiffReceipt:
    """Verifiable shadow-parity diff and fallback-tripwire receipt."""

    ok: bool
    engine: str
    target: str
    total: int
    passed: int
    mismatches: int
    parity_rate: float
    exact_match: bool
    fallback_triggered: bool
    tripwire_reason: str
    mismatched_vector_ids: tuple[str, ...]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "engine": self.engine,
            "target": self.target,
            "total": self.total,
            "passed": self.passed,
            "mismatches": self.mismatches,
            "parity_rate": self.parity_rate,
            "exact_match": self.exact_match,
            "fallback_triggered": self.fallback_triggered,
            "tripwire_reason": self.tripwire_reason,
            "mismatched_vector_ids": list(self.mismatched_vector_ids),
            "receipt_sha256": self.receipt_sha256,
        }


def evaluate_shadow_parity_s0(
    target: str,
    pairs: Sequence[Mapping[str, Any]],
    *,
    min_parity_rate: float = 1.0,
    max_mismatch_count: int = 0,
    binary_path: Path | str | None = None,
    timeout_s: float = 5.0,
) -> ParityDiffReceipt:
    """Evaluate shadow parity pairs via ``cutover_oracle_s0 parity-eval`` or Python fallback."""
    normalized_pairs: list[dict[str, Any]] = []
    for idx, pair in enumerate(pairs):
        normalized_pairs.append(
            {
                "vector_id": str(pair.get("vector_id", f"vec_{idx}")),
                "baseline_exit_code": int(pair.get("baseline_exit_code", 0)),
                "baseline_verdict": pair.get("baseline_verdict"),
                "baseline_ok": bool(pair.get("baseline_ok", True)),
                "candidate_exit_code": int(pair.get("candidate_exit_code", 0)),
                "candidate_verdict": pair.get("candidate_verdict"),
                "candidate_ok": bool(pair.get("candidate_ok", True)),
            }
        )

    bin_path: Path | None
    if binary_path is not None:
        cand = Path(binary_path)
        try:
            bin_path = cand if cand.is_file() else None
        except OSError:
            bin_path = None
    else:
        bin_path = discover_cutover_oracle_s0_binary()

    if bin_path is not None:
        payload = {
            "target": str(target),
            "min_parity_rate": float(min_parity_rate),
            "max_mismatch_count": int(max_mismatch_count),
            "pairs": normalized_pairs,
        }
        try:
            proc = subprocess.run(
                [str(bin_path), "parity-eval"],
                input=json.dumps(payload, separators=(",", ":")),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = json.loads(proc.stdout, parse_constant=_reject_json_constant)
                if isinstance(parsed, dict) and parsed.get("ok"):
                    raw_ids = parsed.get("mismatched_vector_ids") or ()
                    return ParityDiffReceipt(
                        ok=bool(parsed.get("ok", True)),
                        engine=str(parsed.get("engine") or "blood_s0"),
                        target=str(parsed.get("target") or target),
                        total=int(parsed.get("total", len(normalized_pairs))),
                        passed=int(parsed.get("passed", 0)),
                        mismatches=int(parsed.get("mismatches", 0)),
                        parity_rate=float(parsed.get("parity_rate", 0.0)),
                        exact_match=bool(parsed.get("exact_match", False)),
                        fallback_triggered=bool(parsed.get("fallback_triggered", True)),
                        tripwire_reason=str(parsed.get("tripwire_reason") or ""),
                        mismatched_vector_ids=tuple(str(v) for v in raw_ids),
                        receipt_sha256=str(parsed.get("receipt_sha256") or ""),
                    )
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            pass

    total = len(normalized_pairs)
    mismatched_ids: list[str] = []
    for pair in normalized_pairs:
        matched = (
            pair["baseline_ok"]
            and pair["candidate_ok"]
            and pair["baseline_exit_code"] == pair["candidate_exit_code"]
            and pair["baseline_verdict"] == pair["candidate_verdict"]
        )
        if not matched:
            mismatched_ids.append(pair["vector_id"])

    mismatches = len(mismatched_ids)
    passed = total - mismatches
    parity_rate = (passed / total) if total > 0 else 0.0
    exact_match = total > 0 and mismatches == 0

    if total == 0:
        fallback_triggered = True
        tripwire_reason = "empty_parity_set"
    elif mismatches > int(max_mismatch_count):
        fallback_triggered = True
        tripwire_reason = f"mismatch_count_exceeded:{mismatches}>{int(max_mismatch_count)}"
    elif parity_rate < float(min_parity_rate):
        fallback_triggered = True
        tripwire_reason = (
            f"parity_rate_below_threshold:{parity_rate:.6f}<{float(min_parity_rate):.6f}"
        )
    else:
        fallback_triggered = False
        tripwire_reason = "ok"

    canonical_body = {
        "ok": True,
        "engine": "python_fallback",
        "target": str(target),
        "total": total,
        "passed": passed,
        "mismatches": mismatches,
        "parity_rate": parity_rate,
        "exact_match": exact_match,
        "fallback_triggered": fallback_triggered,
        "tripwire_reason": tripwire_reason,
        "mismatched_vector_ids": mismatched_ids,
    }
    receipt_sha256 = _sha256_canonical(canonical_body)
    return ParityDiffReceipt(
        ok=True,
        engine="python_fallback",
        target=str(target),
        total=total,
        passed=passed,
        mismatches=mismatches,
        parity_rate=parity_rate,
        exact_match=exact_match,
        fallback_triggered=fallback_triggered,
        tripwire_reason=tripwire_reason,
        mismatched_vector_ids=tuple(mismatched_ids),
        receipt_sha256=receipt_sha256,
    )
