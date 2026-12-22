"""Read-only frontier holdout promotion gate with deterministic auto-revert receipts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

DEFAULT_HOLDOUT_PACK_PATH = Path("benchmarks/frontier_holdout_pack.json")
FORBIDDEN_LEAK_FIELDS = frozenset(
    {
        "expected_behavior",
        "counterexample",
        "scoring_criteria",
    }
)
ALLOWED_ACTIONS = frozenset({"allow", "auto_revert", "blocked"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def compute_holdout_sha256(pack_path: Path | str = DEFAULT_HOLDOUT_PACK_PATH) -> str:
    """Return the SHA-256 hex digest of the holdout pack file (read-only)."""
    path = Path(pack_path)
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_holdout_pack_readonly(
    pack_path: Path | str = DEFAULT_HOLDOUT_PACK_PATH,
) -> tuple[list[dict[str, Any]], str]:
    """Load the holdout pack read-only and return ``(tasks, sha256_hex)``."""
    path = Path(pack_path)
    raw_bytes = path.read_bytes()
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    data = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ValueError(f"Holdout pack must be a JSON list of task objects: {path}")
    return data, sha256_hex


def sanitize_tasks_for_candidate(
    tasks: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Strip answer/rubric fields so holdout answers never leak into candidate generation."""
    sanitized: list[dict[str, Any]] = []
    for task in tasks:
        sanitized.append(
            {k: v for k, v in task.items() if k not in FORBIDDEN_LEAK_FIELDS}
        )
    return sanitized


@dataclass(frozen=True)
class HoldoutGateReceipt:
    """Deterministic receipt emitted by the read-only holdout promotion gate."""

    action: str
    allowed: bool
    baseline_score: float
    candidate_score: float
    regression_delta: float
    holdout_regressed: bool
    astra_status: str
    holdout_sha256: str
    holdout_pack_path: str
    reasons: tuple[str, ...]
    evaluated_utc: str
    schema_version: str = "1.0"
    proposal_id: str | None = None
    proposal_digest: str | None = None
    trial_digest: str | None = None
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if self.action not in ALLOWED_ACTIONS:
            raise ValueError(f"Invalid action {self.action!r}; expected one of {sorted(ALLOWED_ACTIONS)}")
        if self.allowed and self.action != "allow":
            raise ValueError("allowed=True requires action='allow'")
        if not self.allowed and self.action == "allow":
            raise ValueError("allowed=False cannot use action='allow'")
        if not self.receipt_sha256:
            object.__setattr__(self, "receipt_sha256", self.compute_receipt_sha256())

    def compute_receipt_sha256(self) -> str:
        """Compute canonical SHA-256 over receipt fields excluding ``receipt_sha256``."""
        payload = self.to_dict()
        payload.pop("receipt_sha256", None)
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "action": self.action,
            "allowed": self.allowed,
            "baseline_score": self.baseline_score,
            "candidate_score": self.candidate_score,
            "regression_delta": self.regression_delta,
            "holdout_regressed": self.holdout_regressed,
            "astra_status": self.astra_status,
            "holdout_sha256": self.holdout_sha256,
            "holdout_pack_path": self.holdout_pack_path,
            "reasons": list(self.reasons),
            "evaluated_utc": self.evaluated_utc,
            "proposal_id": self.proposal_id,
            "proposal_digest": self.proposal_digest,
            "trial_digest": self.trial_digest,
            "receipt_sha256": self.receipt_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HoldoutGateReceipt:
        """Deserialize a receipt from a mapping."""
        reasons_raw = data.get("reasons", ())
        if isinstance(reasons_raw, str):
            reasons = (reasons_raw,)
        else:
            reasons = tuple(str(r) for r in reasons_raw)
        raw_sha = data.get("receipt_sha256")
        if not isinstance(raw_sha, str) or not raw_sha.strip():
            raise ValueError("holdout_receipt_tampered")
        return cls(
            action=str(data["action"]),
            allowed=bool(data["allowed"]),
            baseline_score=float(data["baseline_score"]),
            candidate_score=float(data["candidate_score"]),
            regression_delta=float(data["regression_delta"]),
            holdout_regressed=bool(data["holdout_regressed"]),
            astra_status=str(data["astra_status"]),
            holdout_sha256=str(data["holdout_sha256"]),
            holdout_pack_path=str(data["holdout_pack_path"]),
            reasons=reasons,
            evaluated_utc=str(data["evaluated_utc"]),
            schema_version=str(data.get("schema_version", "1.0")),
            proposal_id=str(data["proposal_id"]) if data.get("proposal_id") is not None else None,
            proposal_digest=str(data["proposal_digest"]) if data.get("proposal_digest") is not None else None,
            trial_digest=str(data["trial_digest"]) if data.get("trial_digest") is not None else None,
            receipt_sha256=raw_sha.strip(),
        )


def evaluate_holdout_gate(
    baseline_score: float,
    candidate_score: float,
    *,
    astra_passed: bool = True,
    astra_status: str | None = None,
    holdout_pack_path: Path | str = DEFAULT_HOLDOUT_PACK_PATH,
    expected_holdout_sha256: str | None = None,
    tolerance: float = 0.0,
    action_on_fail: str = "auto_revert",
    evaluated_utc: str | None = None,
    proposal_id: str | None = None,
    proposal_digest: str | None = None,
    trial_digest: str | None = None,
) -> HoldoutGateReceipt:
    """Evaluate a candidate promotion against the read-only holdout pack and Pass-1 Astra."""
    if action_on_fail not in {"auto_revert", "blocked"}:
        raise ValueError(f"action_on_fail must be 'auto_revert' or 'blocked', got {action_on_fail!r}")

    base_val = float(baseline_score)
    cand_val = float(candidate_score)
    tol_val = float(tolerance)
    if not math.isfinite(base_val):
        raise ValueError(f"baseline_score must be finite, got {baseline_score!r}")
    if not math.isfinite(cand_val):
        raise ValueError(f"candidate_score must be finite, got {candidate_score!r}")
    if not math.isfinite(tol_val) or tol_val < 0.0:
        raise ValueError(f"tolerance must be finite and non-negative, got {tolerance!r}")

    path = Path(holdout_pack_path)
    _, actual_sha256 = load_holdout_pack_readonly(path)

    reasons: list[str] = []
    if expected_holdout_sha256 is not None and actual_sha256 != expected_holdout_sha256:
        reasons.append("holdout_sha256_mismatch")

    delta = round(cand_val - base_val, 12)
    regressed = delta < -tol_val
    if regressed:
        reasons.append(f"holdout_regression:{delta:+.6f}")

    resolved_astra_status = (
        astra_status.strip().lower()
        if isinstance(astra_status, str) and astra_status.strip()
        else ("pass" if astra_passed else "fail")
    )
    if not astra_passed or resolved_astra_status != "pass":
        reasons.append("pass1_astra_failed")

    allowed = len(reasons) == 0
    action = "allow" if allowed else action_on_fail

    return HoldoutGateReceipt(
        action=action,
        allowed=allowed,
        baseline_score=base_val,
        candidate_score=cand_val,
        regression_delta=delta,
        holdout_regressed=regressed,
        astra_status=resolved_astra_status,
        holdout_sha256=actual_sha256,
        holdout_pack_path=path.as_posix(),
        reasons=tuple(reasons),
        evaluated_utc=evaluated_utc or _utc_now_iso(),
        proposal_id=proposal_id,
        proposal_digest=proposal_digest,
        trial_digest=trial_digest,
    )


def verify_holdout_receipt(
    receipt: HoldoutGateReceipt | Mapping[str, Any] | None,
    *,
    proposal_id: str | None = None,
    proposal_digest: str | None = None,
    trial_digest: str | None = None,
    holdout_pack_path: Path | str | None = None,
    require_binding: bool = True,
) -> HoldoutGateReceipt:
    """Strictly verify a holdout gate receipt before allowing promotion."""
    if receipt is None:
        raise ValueError("missing_holdout_receipt")
    if isinstance(receipt, Mapping):
        raw_sha = receipt.get("receipt_sha256")
        if not isinstance(raw_sha, str) or not raw_sha.strip():
            raise ValueError("holdout_receipt_tampered")
        try:
            parsed = HoldoutGateReceipt.from_dict(receipt)
        except Exception as exc:
            raise ValueError(f"invalid_holdout_receipt: {exc}") from exc
    elif isinstance(receipt, HoldoutGateReceipt):
        parsed = receipt
    else:
        raise ValueError("invalid_holdout_receipt")

    if not parsed.allowed or parsed.action != "allow":
        raise ValueError(
            f"Holdout promotion gate {parsed.action}: {', '.join(parsed.reasons)}"
        )

    if parsed.receipt_sha256 != parsed.compute_receipt_sha256():
        raise ValueError("holdout_receipt_tampered")

    if proposal_id is not None:
        if (require_binding and not parsed.proposal_id) or (
            parsed.proposal_id is not None and parsed.proposal_id != proposal_id
        ) or (require_binding and parsed.proposal_id != proposal_id):
            raise ValueError("holdout_receipt_proposal_id_mismatch")

    if proposal_digest is not None:
        if (require_binding and not parsed.proposal_digest) or (
            parsed.proposal_digest is not None and parsed.proposal_digest != proposal_digest
        ) or (require_binding and parsed.proposal_digest != proposal_digest):
            raise ValueError("holdout_receipt_proposal_digest_mismatch")

    if trial_digest is not None:
        if (require_binding and not parsed.trial_digest) or (
            parsed.trial_digest is not None and parsed.trial_digest != trial_digest
        ) or (require_binding and parsed.trial_digest != trial_digest):
            raise ValueError("holdout_receipt_trial_digest_mismatch")

    if holdout_pack_path is not None:
        if compute_holdout_sha256(holdout_pack_path) != parsed.holdout_sha256:
            raise ValueError("holdout_receipt_stale_pack_sha256")

    return parsed


def emit_holdout_gate_receipt(receipt: HoldoutGateReceipt, output_path: Path | str) -> Path:
    """Write a deterministic JSON holdout gate receipt to disk."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(receipt.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path
