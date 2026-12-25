"""Read-only frontier holdout promotion gate with deterministic auto-revert receipts."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Callable, Mapping, Sequence

from fractalpus.eval_firewall import SymmetricEProcess

DEFAULT_HOLDOUT_PACK_PATH = Path("benchmarks/frontier_holdout_pack.json")
FORBIDDEN_LEAK_FIELDS = frozenset(
    {
        "expected_behavior",
        "counterexample",
        "scoring_criteria",
        "witness_solution",
        "contamination_canary",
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
    if len(data) == 0:
        raise ValueError(f"Holdout pack must not be empty: {path}")
    seen_ids: set[str] = set()
    for item in data:
        task_id = item.get("id")
        if isinstance(task_id, str) and task_id.strip():
            norm_id = task_id.strip()
            if norm_id in seen_ids:
                raise ValueError(f"Duplicate holdout task id {norm_id!r} in pack: {path}")
            seen_ids.add(norm_id)
    return data, sha256_hex


def _sanitize_value(value: Any) -> Any:
    """Recursively strip forbidden leak fields from nested mappings and sequences."""
    if isinstance(value, Mapping):
        return {
            k: _sanitize_value(v)
            for k, v in value.items()
            if k not in FORBIDDEN_LEAK_FIELDS
        }
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    return value


def sanitize_tasks_for_candidate(
    tasks: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Recursively strip answer/rubric fields so holdout answers never leak into candidate generation."""
    return [_sanitize_value(task) for task in tasks]


_BASE64_TOKEN_RE = re.compile(r"[A-Za-z0-9+/_-]{4,}={0,2}")
_BASE64_ONLY_RE = re.compile(r"^[A-Za-z0-9+/=_\-\s]+$")


def _decode_base64_candidate(token: str) -> str | None:
    """Best-effort strict decode of a standard or URL-safe base64 token (padded or unpadded)."""
    cleaned = token.strip()
    if len(cleaned) < 4:
        return None
    if "=" in cleaned:
        data_part, sep, pad_part = cleaned.partition("=")
        if sep and (set(pad_part) - {"="}):
            return None
        raw = data_part
    else:
        raw = cleaned
    if len(raw) < 2 or len(raw) % 4 == 1:
        return None
    pad_len = (-len(raw)) % 4
    padded = raw + ("=" * pad_len)
    for candidate in (padded, padded.replace("-", "+").replace("_", "/")):
        try:
            decoded = base64.b64decode(candidate, validate=True)
        except Exception:
            continue
        if decoded:
            return decoded.decode("utf-8", errors="ignore")
    return None


def check_holdout_contamination(
    payload: Any,
    holdout_tasks: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Recursively scan ``payload`` for exact, case-insensitive, or base64-encoded holdout markers."""
    markers: set[str] = set()
    for task in holdout_tasks:
        for key in ("id", "canary_hash", "contamination_canary", "witness_solution"):
            val = task.get(key)
            if isinstance(val, str) and val.strip():
                markers.add(val.strip())

    if not markers:
        return []

    marker_specs: list[tuple[str, str, tuple[str, ...]]] = []
    for marker in sorted(markers):
        raw_bytes = marker.encode("utf-8")
        std_b64 = base64.b64encode(raw_bytes).decode("ascii")
        url_b64 = base64.urlsafe_b64encode(raw_bytes).decode("ascii")
        needles: list[str] = [std_b64]
        if url_b64 != std_b64:
            needles.append(url_b64)
        for enc in (std_b64, url_b64):
            unpadded = enc.rstrip("=")
            if len(unpadded) >= 4 and unpadded not in needles:
                needles.append(unpadded)
        marker_specs.append((marker, marker.lower(), tuple(needles)))

    matches: set[str] = set()

    def _check_plain(text: str) -> None:
        if not text:
            return
        lowered = text.lower()
        for marker, marker_lower, _ in marker_specs:
            if marker not in matches and (marker in text or marker_lower in lowered):
                matches.add(marker)

    def _scan_text(text: str) -> None:
        if not text or len(matches) == len(marker_specs):
            return
        _check_plain(text)
        if len(matches) == len(marker_specs):
            return
        for marker, _, b64_needles in marker_specs:
            if marker in matches:
                continue
            for needle in b64_needles:
                if needle in text:
                    matches.add(marker)
                    break
        if len(matches) == len(marker_specs):
            return
        for tok in _BASE64_TOKEN_RE.findall(text):
            decoded = _decode_base64_candidate(tok)
            if decoded:
                _check_plain(decoded)
                if len(matches) == len(marker_specs):
                    return
        if _BASE64_ONLY_RE.match(text):
            compact = "".join(text.split())
            if len(compact) >= 4:
                decoded = _decode_base64_candidate(compact)
                if decoded:
                    _check_plain(decoded)

    def _walk(node: Any) -> None:
        if len(matches) == len(marker_specs):
            return
        if isinstance(node, str):
            _scan_text(node)
        elif isinstance(node, (bytes, bytearray)):
            _scan_text(bytes(node).decode("utf-8", errors="replace"))
        elif isinstance(node, Mapping):
            for k, v in node.items():
                _walk(k)
                _walk(v)
        elif isinstance(node, (list, tuple, set, frozenset)):
            for item in node:
                _walk(item)

    _walk(payload)
    return sorted(matches)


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
    execution_mode: str = "unexecuted"
    executed_tasks_count: int = 0
    hmac_signature: str | None = None
    receipt_sha256: str = ""
    critical_checks_ok: bool = True
    monotonic_improvement: bool = False
    e_value_regression: float = 1.0
    e_value_improvement: float = 1.0
    e_value_threshold: float = 40.0
    e_value_rejected: bool = False
    e_value_certified: bool = False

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

    def compute_receipt_hmac(self, secret_key: str) -> str:
        """Compute HMAC-SHA256 hex digest over canonical payload excluding ``receipt_sha256`` and ``hmac_signature``."""
        payload = self.to_dict()
        payload.pop("receipt_sha256", None)
        payload.pop("hmac_signature", None)
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        return hmac.new(secret_key.encode("utf-8"), encoded, hashlib.sha256).hexdigest()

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
            "execution_mode": self.execution_mode,
            "executed_tasks_count": self.executed_tasks_count,
            "hmac_signature": self.hmac_signature,
            "receipt_sha256": self.receipt_sha256,
            "critical_checks_ok": self.critical_checks_ok,
            "monotonic_improvement": self.monotonic_improvement,
            "e_value_regression": self.e_value_regression,
            "e_value_improvement": self.e_value_improvement,
            "e_value_threshold": self.e_value_threshold,
            "e_value_rejected": self.e_value_rejected,
            "e_value_certified": self.e_value_certified,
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
        raw_hmac = data.get("hmac_signature")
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
            execution_mode=str(data.get("execution_mode", "unexecuted")),
            executed_tasks_count=int(data.get("executed_tasks_count", 0)),
            hmac_signature=str(raw_hmac).strip() if isinstance(raw_hmac, str) and raw_hmac.strip() else None,
            receipt_sha256=raw_sha.strip(),
            critical_checks_ok=bool(data.get("critical_checks_ok", True)),
            monotonic_improvement=bool(data.get("monotonic_improvement", False)),
            e_value_regression=float(data.get("e_value_regression", 1.0)),
            e_value_improvement=float(data.get("e_value_improvement", 1.0)),
            e_value_threshold=float(data.get("e_value_threshold", 40.0)),
            e_value_rejected=bool(data.get("e_value_rejected", False)),
            e_value_certified=bool(data.get("e_value_certified", False)),
        )


def evaluate_holdout_gate(
    baseline_score: float,
    candidate_score: float,
    *,
    astra_passed: bool = False,
    astra_status: str | None = None,
    holdout_pack_path: Path | str = DEFAULT_HOLDOUT_PACK_PATH,
    expected_holdout_sha256: str | None = None,
    tolerance: float = 0.0,
    action_on_fail: str = "auto_revert",
    evaluated_utc: str | None = None,
    proposal_id: str | None = None,
    proposal_digest: str | None = None,
    trial_digest: str | None = None,
    evaluator: Callable[[dict[str, Any]], bool] | None = None,
    require_execution: bool = True,
    secret_key: str | None = None,
    critical_checks_ok: bool = True,
    critical_checks: Mapping[str, bool] | None = None,
    baseline_outcomes: Sequence[bool] | None = None,
    candidate_outcomes: Sequence[bool] | None = None,
    e_alpha: float = 0.05,
    e_p1: float = 0.85,
    require_monotonic: bool = False,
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

    alpha_val = float(e_alpha)
    p1_val = float(e_p1)
    if isinstance(e_alpha, bool) or not math.isfinite(alpha_val) or not (0.0 < alpha_val < 1.0):
        raise ValueError(f"e_alpha must be finite and in (0, 1), got {e_alpha!r}")
    if isinstance(e_p1, bool) or not math.isfinite(p1_val) or not (0.5 < p1_val < 1.0):
        raise ValueError(f"e_p1 must be finite and in (0.5, 1), got {e_p1!r}")

    if baseline_outcomes is not None or candidate_outcomes is not None:
        if baseline_outcomes is None or candidate_outcomes is None:
            raise ValueError("baseline_outcomes and candidate_outcomes must both be provided")
        base_seq = list(baseline_outcomes)
        cand_seq = list(candidate_outcomes)
        if len(base_seq) != len(cand_seq):
            raise ValueError(
                f"baseline_outcomes and candidate_outcomes must have equal length "
                f"({len(base_seq)} != {len(cand_seq)})"
            )
        if not all(type(x) is bool for x in base_seq):
            raise ValueError("baseline_outcomes elements must be strict bool")
        if not all(type(x) is bool for x in cand_seq):
            raise ValueError("candidate_outcomes elements must be strict bool")
        paired_outcomes: tuple[list[bool], list[bool]] | None = (base_seq, cand_seq)
    else:
        paired_outcomes = None

    path = Path(holdout_pack_path)
    tasks, actual_sha256 = load_holdout_pack_readonly(path)
    if len(tasks) == 0:
        raise ValueError(f"Holdout pack must not be empty: {path}")
    seen_ids: set[str] = set()
    for task in tasks:
        task_id = task.get("id")
        if isinstance(task_id, str) and task_id.strip():
            norm_id = task_id.strip()
            if norm_id in seen_ids:
                raise ValueError(f"Duplicate holdout task id {norm_id!r} in pack: {path}")
            seen_ids.add(norm_id)

    reasons: list[str] = []
    if expected_holdout_sha256 is not None and actual_sha256 != expected_holdout_sha256:
        reasons.append("holdout_sha256_mismatch")

    if evaluator is not None:
        sanitized = sanitize_tasks_for_candidate(tasks)
        passed = sum(1 for t in sanitized if bool(evaluator(t)))
        cand_val = (passed / len(sanitized)) if sanitized else 0.0
        execution_mode = "evaluated"
        executed_tasks_count = len(sanitized)
    else:
        execution_mode = "unexecuted"
        executed_tasks_count = 0
        if require_execution:
            reasons.append("holdout_tasks_unexecuted")

    delta = round(cand_val - base_val, 12)
    regressed = delta < -tol_val
    if regressed:
        reasons.append(f"holdout_regression:{delta:+.6f}")

    eff_critical_ok = True
    if critical_checks_ok is not True:
        eff_critical_ok = False
        reasons.append("critical_checks_failed")
    if critical_checks is not None:
        for k, v in sorted(critical_checks.items(), key=lambda kv: str(kv[0])):
            if v is not True:
                eff_critical_ok = False
                if "critical_checks_failed" not in reasons:
                    reasons.append("critical_checks_failed")
                reasons.append(f"critical_check_failed:{k}")

    if paired_outcomes is not None:
        base_seq, cand_seq = paired_outcomes
        ep = SymmetricEProcess(alpha=alpha_val, p1=p1_val)
        wins = sum(1 for b, c in zip(base_seq, cand_seq) if c and not b)
        losses = sum(1 for b, c in zip(base_seq, cand_seq) if b and not c)
        ties = sum(1 for b, c in zip(base_seq, cand_seq) if b == c)
        ep.update(wins=wins, losses=losses, ties=ties)
        e_value_regression = ep.demotion_e_value
        e_value_improvement = ep.promotion_e_value
        e_value_threshold = ep.threshold
        e_value_rejected = ep.demote_ready
        e_value_certified = ep.promote_ready
        if e_value_rejected:
            reasons.append("e_value_regression_rejected")
    else:
        e_value_threshold = 2.0 / alpha_val
        e_value_regression = 1.0
        e_value_improvement = 1.0
        e_value_rejected = False
        e_value_certified = False

    monotonic_improvement = (
        eff_critical_ok and (not regressed) and (not e_value_rejected) and (delta > 0.0)
    )
    if require_monotonic and not monotonic_improvement:
        reasons.append("monotonic_improvement_required")

    resolved_astra_status = (
        astra_status.strip().lower()
        if isinstance(astra_status, str) and astra_status.strip()
        else ("pass" if astra_passed else "fail")
    )
    if not astra_passed or resolved_astra_status != "pass":
        reasons.append("pass1_astra_failed")

    allowed = len(reasons) == 0
    action = "allow" if allowed else action_on_fail

    draft_receipt = HoldoutGateReceipt(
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
        execution_mode=execution_mode,
        executed_tasks_count=executed_tasks_count,
        critical_checks_ok=eff_critical_ok,
        monotonic_improvement=monotonic_improvement,
        e_value_regression=e_value_regression,
        e_value_improvement=e_value_improvement,
        e_value_threshold=e_value_threshold,
        e_value_rejected=e_value_rejected,
        e_value_certified=e_value_certified,
    )

    resolved_key = secret_key if secret_key is not None else os.environ.get("FRACTALPUS_HOLDOUT_HMAC_KEY")
    if resolved_key:
        sig = draft_receipt.compute_receipt_hmac(resolved_key)
        return HoldoutGateReceipt(
            action=draft_receipt.action,
            allowed=draft_receipt.allowed,
            baseline_score=draft_receipt.baseline_score,
            candidate_score=draft_receipt.candidate_score,
            regression_delta=draft_receipt.regression_delta,
            holdout_regressed=draft_receipt.holdout_regressed,
            astra_status=draft_receipt.astra_status,
            holdout_sha256=draft_receipt.holdout_sha256,
            holdout_pack_path=draft_receipt.holdout_pack_path,
            reasons=draft_receipt.reasons,
            evaluated_utc=draft_receipt.evaluated_utc,
            schema_version=draft_receipt.schema_version,
            proposal_id=draft_receipt.proposal_id,
            proposal_digest=draft_receipt.proposal_digest,
            trial_digest=draft_receipt.trial_digest,
            execution_mode=draft_receipt.execution_mode,
            executed_tasks_count=draft_receipt.executed_tasks_count,
            hmac_signature=sig,
            critical_checks_ok=draft_receipt.critical_checks_ok,
            monotonic_improvement=draft_receipt.monotonic_improvement,
            e_value_regression=draft_receipt.e_value_regression,
            e_value_improvement=draft_receipt.e_value_improvement,
            e_value_threshold=draft_receipt.e_value_threshold,
            e_value_rejected=draft_receipt.e_value_rejected,
            e_value_certified=draft_receipt.e_value_certified,
        )

    return draft_receipt


def evaluate_ghost_hands_holdout(
    baseline: Mapping[str, Any] | Any | None = None,
    candidate: Mapping[str, Any] | Any | None = None,
    *,
    astra_passed: bool = True,
    astra_status: str | None = None,
    holdout_pack_path: Path | str = DEFAULT_HOLDOUT_PACK_PATH,
    expected_holdout_sha256: str | None = None,
    action_on_fail: str = "auto_revert",
    evaluated_utc: str | None = None,
    proposal_id: str | None = None,
    proposal_digest: str | None = None,
    trial_digest: str | None = None,
    alpha: float = 0.05,
    p1: float = 0.85,
    max_latency_ratio: float = 2.0,
    require_monotonic: bool = False,
    holdout_canaries: Sequence[str] = (),
    secret_key: str | None = None,
    extra_wins: int = 0,
    extra_losses: int = 0,
) -> tuple[HoldoutGateReceipt, Any]:
    """Evaluate baseline vs candidate via the Ghost Hands Holdout Arena and emit a gate receipt."""
    from fractalpus.arena.ghost_hands_arena import (
        GhostHandsArenaReceipt,
        compare_ghost_hands_receipts,
        run_ghost_hands_arena,
    )

    if action_on_fail not in {"auto_revert", "blocked"}:
        raise ValueError(f"action_on_fail must be 'auto_revert' or 'blocked', got {action_on_fail!r}")

    base_obj = (
        run_ghost_hands_arena(
            release_tag="baseline",
            secret_key=secret_key,
            holdout_canaries=holdout_canaries,
        )
        if baseline is None
        else baseline
    )
    cand_obj = (
        run_ghost_hands_arena(
            release_tag="candidate",
            secret_key=secret_key,
            holdout_canaries=holdout_canaries,
        )
        if candidate is None
        else candidate
    )

    comparison = compare_ghost_hands_receipts(
        base_obj,
        cand_obj,
        alpha=alpha,
        p1=p1,
        max_latency_ratio=max_latency_ratio,
        require_strict_gain=require_monotonic,
        holdout_canaries=holdout_canaries,
        secret_key=secret_key,
        extra_wins=extra_wins,
        extra_losses=extra_losses,
    )

    path = Path(holdout_pack_path)
    _tasks, actual_sha256 = load_holdout_pack_readonly(path)

    base_invalidated = any(
        str(item).startswith("baseline:") for item in comparison.leakage_findings
    )
    cand_invalidated = any(
        str(item).startswith("candidate:") for item in comparison.leakage_findings
    )

    def _extract_pass_rate(obj: Any, *, invalidated: bool) -> float:
        if invalidated:
            return 0.0
        raw: Any
        if isinstance(obj, GhostHandsArenaReceipt):
            raw = obj.aggregate_pass_rate
        elif isinstance(obj, Mapping):
            raw = obj.get("aggregate_pass_rate")
        else:
            return 0.0
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return 0.0
        val = float(raw)
        return val if math.isfinite(val) else 0.0

    def _count_receipt_tasks(obj: Any, *, invalidated: bool) -> int:
        if invalidated:
            return 0
        if isinstance(obj, GhostHandsArenaReceipt):
            return sum(len(dom.tasks) for dom in obj.domains.values())
        if isinstance(obj, Mapping):
            domains = obj.get("domains")
            if not isinstance(domains, Mapping):
                return 0
            total = 0
            for dom in domains.values():
                if isinstance(dom, Mapping):
                    dom_tasks = dom.get("tasks")
                    if isinstance(dom_tasks, Sequence) and not isinstance(
                        dom_tasks, (str, bytes, bytearray)
                    ):
                        total += len(dom_tasks)
            return total
        return 0

    base_score = _extract_pass_rate(base_obj, invalidated=base_invalidated)
    cand_score = _extract_pass_rate(cand_obj, invalidated=cand_invalidated)
    delta = round(cand_score - base_score, 12)

    executed_tasks_count = _count_receipt_tasks(
        cand_obj, invalidated=(cand_invalidated or bool(comparison.leakage_findings))
    )
    execution_mode = "evaluated" if executed_tasks_count > 0 else "unexecuted"

    reasons: list[str] = []
    seen_reasons: set[str] = set()

    def _add_reason(reason: str) -> None:
        if reason and reason not in seen_reasons:
            seen_reasons.add(reason)
            reasons.append(reason)

    if expected_holdout_sha256 is not None and actual_sha256 != expected_holdout_sha256:
        _add_reason("holdout_sha256_mismatch")

    has_regression_reason = False
    if comparison.leakage_findings:
        _add_reason("ghost_hands_leakage_detected")
        has_regression_reason = True
        for item in comparison.leakage_findings:
            _add_reason(str(item))
    if not comparison.critical_checks_ok:
        _add_reason("critical_checks_failed")
        has_regression_reason = True
    if comparison.e_regression_triggered:
        _add_reason("e_value_regression_rejected")
        has_regression_reason = True
    for item in comparison.critical_regressions:
        item_str = str(item)
        if item_str:
            _add_reason(item_str)
            has_regression_reason = True
    if comparison.regressed and not has_regression_reason:
        _add_reason("ghost_hands_regressed")
    if require_monotonic and not comparison.monotonic_improvement:
        _add_reason("monotonic_improvement_required")

    resolved_astra_status = (
        astra_status.strip().lower()
        if isinstance(astra_status, str) and astra_status.strip()
        else ("pass" if astra_passed else "fail")
    )
    if not astra_passed or resolved_astra_status != "pass":
        _add_reason("pass1_astra_failed")

    allowed = (
        len(reasons) == 0
        and not comparison.regressed
        and bool(comparison.critical_checks_ok)
        and comparison.exit_code == 0
    )
    action = "allow" if allowed else action_on_fail

    draft_receipt = HoldoutGateReceipt(
        action=action,
        allowed=allowed,
        baseline_score=base_score,
        candidate_score=cand_score,
        regression_delta=delta,
        holdout_regressed=bool(comparison.regressed),
        astra_status=resolved_astra_status,
        holdout_sha256=actual_sha256,
        holdout_pack_path=path.as_posix(),
        reasons=tuple(reasons),
        evaluated_utc=evaluated_utc or _utc_now_iso(),
        proposal_id=proposal_id,
        proposal_digest=proposal_digest,
        trial_digest=trial_digest,
        execution_mode=execution_mode,
        executed_tasks_count=executed_tasks_count,
        critical_checks_ok=bool(comparison.critical_checks_ok),
        monotonic_improvement=bool(comparison.monotonic_improvement),
        e_value_regression=float(comparison.e_value_regression),
        e_value_improvement=float(comparison.e_value_improvement),
        e_value_threshold=float(comparison.e_value_threshold),
        e_value_rejected=bool(comparison.e_regression_triggered),
        e_value_certified=bool(comparison.e_improvement_certified),
    )

    resolved_key = secret_key if secret_key is not None else os.environ.get("FRACTALPUS_HOLDOUT_HMAC_KEY")
    if resolved_key:
        sig = draft_receipt.compute_receipt_hmac(resolved_key)
        signed_receipt = HoldoutGateReceipt(
            action=draft_receipt.action,
            allowed=draft_receipt.allowed,
            baseline_score=draft_receipt.baseline_score,
            candidate_score=draft_receipt.candidate_score,
            regression_delta=draft_receipt.regression_delta,
            holdout_regressed=draft_receipt.holdout_regressed,
            astra_status=draft_receipt.astra_status,
            holdout_sha256=draft_receipt.holdout_sha256,
            holdout_pack_path=draft_receipt.holdout_pack_path,
            reasons=draft_receipt.reasons,
            evaluated_utc=draft_receipt.evaluated_utc,
            schema_version=draft_receipt.schema_version,
            proposal_id=draft_receipt.proposal_id,
            proposal_digest=draft_receipt.proposal_digest,
            trial_digest=draft_receipt.trial_digest,
            execution_mode=draft_receipt.execution_mode,
            executed_tasks_count=draft_receipt.executed_tasks_count,
            hmac_signature=sig,
            critical_checks_ok=draft_receipt.critical_checks_ok,
            monotonic_improvement=draft_receipt.monotonic_improvement,
            e_value_regression=draft_receipt.e_value_regression,
            e_value_improvement=draft_receipt.e_value_improvement,
            e_value_threshold=draft_receipt.e_value_threshold,
            e_value_rejected=draft_receipt.e_value_rejected,
            e_value_certified=draft_receipt.e_value_certified,
        )
        return signed_receipt, comparison

    return draft_receipt, comparison


def verify_holdout_receipt(
    receipt: HoldoutGateReceipt | Mapping[str, Any] | None,
    *,
    proposal_id: str | None = None,
    proposal_digest: str | None = None,
    trial_digest: str | None = None,
    holdout_pack_path: Path | str | None = None,
    require_binding: bool = True,
    secret_key: str | None = None,
    require_monotonic: bool = False,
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

    if not hmac.compare_digest(parsed.receipt_sha256, parsed.compute_receipt_sha256()):
        raise ValueError("holdout_receipt_tampered")

    if parsed.execution_mode != "evaluated" or parsed.executed_tasks_count <= 0:
        raise ValueError("holdout_receipt_unexecuted")

    if not parsed.critical_checks_ok:
        raise ValueError("holdout_receipt_critical_checks_failed")

    if parsed.e_value_rejected:
        raise ValueError("holdout_receipt_e_value_rejected")

    if require_monotonic and not parsed.monotonic_improvement:
        raise ValueError("holdout_receipt_not_monotonic")

    resolved_key = secret_key if secret_key is not None else os.environ.get("FRACTALPUS_HOLDOUT_HMAC_KEY")
    if resolved_key:
        if (
            not isinstance(parsed.hmac_signature, str)
            or not parsed.hmac_signature
            or not hmac.compare_digest(parsed.hmac_signature, parsed.compute_receipt_hmac(resolved_key))
        ):
            raise ValueError("holdout_receipt_hmac_invalid")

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
