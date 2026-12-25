"""Specialization selector, calibration metrics, DyLAN importance, and outcome store.

Pure Python 3.10+ stdlib module depending only on ``fractalpus.topology_ledger``
and (optionally) ``fractalpus.storage_io`` with a clean atomic stdlib fallback.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Callable, Mapping, Sequence
import uuid

from fractalpus.topology_ledger import (
    LeakageError,
    canonical_json_sha256,
    validate_dispatch_features,
)

# Optional sibling storage_io with clean local stdlib fallback.
_STORAGE_LOCKS_GUARD = threading.Lock()
_STORAGE_LOCKS: dict[str, threading.Lock] = {}


def _get_path_lock(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _STORAGE_LOCKS_GUARD:
        lock = _STORAGE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _STORAGE_LOCKS[key] = lock
        return lock


def _fallback_locked_read_jsonl(path: Path) -> list[dict[str, Any]]:
    target = Path(path)
    lock = _get_path_lock(target)
    with lock:
        if not target.exists():
            return []
        rows: list[dict[str, Any]] = []
        with target.open("r", encoding="utf-8") as fh:
            for lineno, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Malformed JSON in {target} line {lineno}: {exc}") from exc
                if not isinstance(parsed, dict):
                    raise ValueError(
                        f"Expected JSON object in {target} line {lineno}, got {type(parsed).__name__}"
                    )
                rows.append(parsed)
        return rows


def _fallback_locked_append_jsonl(path: Path, record: Mapping[str, Any]) -> Path:
    target = Path(path)
    lock = _get_path_lock(target)
    line = json.dumps(dict(record), sort_keys=True, ensure_ascii=False) + "\n"
    with lock:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
    return target


def _fallback_locked_rewrite_jsonl(path: Path, records: Sequence[Mapping[str, Any]]) -> Path:
    target = Path(path)
    lock = _get_path_lock(target)
    payload = "".join(
        json.dumps(dict(rec), sort_keys=True, ensure_ascii=False) + "\n" for rec in records
    )
    with lock:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    return target


try:  # pragma: no cover - optional sibling import
    from fractalpus.storage_io import (
        locked_append_jsonl as _locked_append_jsonl,
        locked_read_jsonl as _locked_read_jsonl,
        locked_rewrite_jsonl as _locked_rewrite_jsonl,
    )
except ImportError:
    _locked_append_jsonl = _fallback_locked_append_jsonl
    _locked_read_jsonl = _fallback_locked_read_jsonl
    _locked_rewrite_jsonl = _fallback_locked_rewrite_jsonl

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_ABSTAIN_THRESHOLD: float = 0.55
DEFAULT_BASELINE_COST_USD: float = 0.05
MAX_RATIONALE_CHARS: int = 400
DEFAULT_STORE_DIR: Path = Path(".ops") / "specialization"

_WILSON_Z_95: float = 1.959963984540054
_STALE_STATUSES: frozenset[str] = frozenset(
    {"superseded", "expired", "deprecated", "inactive", "archived"}
)
_TOKEN_RE = re.compile(r"[a-z0-9]+")

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    if not math.isfinite(value):
        return low
    if value < low:
        return low
    if value > high:
        return high
    return float(value)


def _clamp_rationale(text: str) -> str:
    raw = str(text or "")
    if len(raw) <= MAX_RATIONALE_CHARS:
        return raw
    if MAX_RATIONALE_CHARS <= 3:
        return raw[:MAX_RATIONALE_CHARS]
    return raw[: MAX_RATIONALE_CHARS - 3] + "..."


def _as_str_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(str(item) for item in value if str(item))
    return (str(value),)


def _as_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _tokenize(text: str) -> set[str]:
    return {tok for tok in _TOKEN_RE.findall(text.lower()) if len(tok) >= 2}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _scale_dylan_to_unit(dylan_importance: float) -> float:
    """Smoothly map unbounded/bounded DyLAN importance into [0.0, 1.0] (0.0 -> 0.5)."""
    if not math.isfinite(dylan_importance):
        return 0.5
    return 0.5 + 0.5 * math.tanh(dylan_importance)


def _validate_prob_bool_pairs(pairs: Sequence[tuple[float, bool]]) -> list[tuple[float, bool]]:
    validated: list[tuple[float, bool]] = []
    for idx, item in enumerate(pairs):
        if len(item) != 2:
            raise ValueError(f"Expected (probability, outcome_bool) tuple at index {idx}")
        prob, outcome = item
        if not isinstance(outcome, bool):
            raise TypeError(
                f"Outcome at index {idx} must be a bool, got {type(outcome).__name__} ({outcome!r})"
            )
        if isinstance(prob, bool) or not isinstance(prob, (int, float)):
            raise TypeError(
                f"Probability at index {idx} must be a finite float/int, got {type(prob).__name__}"
            )
        p = float(prob)
        if not math.isfinite(p) or p < 0.0 or p > 1.0:
            raise ValueError(f"Probability at index {idx} must be finite in [0.0, 1.0], got {p!r}")
        validated.append((p, outcome))
    return validated


# ---------------------------------------------------------------------------
# Frozen Dataclasses (V1 Contracts)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SelectionCandidateV1:
    role: str
    overlay_ids: tuple[str, ...]
    fit_score: float
    prior_outcome_score: float
    dylan_importance: float
    uncertainty: float
    combined_score: float
    eligible: bool
    reject_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "overlay_ids": list(self.overlay_ids),
            "fit_score": float(self.fit_score),
            "prior_outcome_score": float(self.prior_outcome_score),
            "dylan_importance": float(self.dylan_importance),
            "uncertainty": float(self.uncertainty),
            "combined_score": float(self.combined_score),
            "eligible": bool(self.eligible),
            "reject_reason": self.reject_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SelectionCandidateV1:
        return cls(
            role=str(data.get("role", "")),
            overlay_ids=_as_str_tuple(data.get("overlay_ids")),
            fit_score=_as_float(data.get("fit_score"), 0.0),
            prior_outcome_score=_as_float(data.get("prior_outcome_score"), 0.0),
            dylan_importance=_as_float(data.get("dylan_importance"), 0.0),
            uncertainty=_as_float(data.get("uncertainty"), 1.0),
            combined_score=_as_float(data.get("combined_score"), 0.0),
            eligible=bool(data.get("eligible", False)),
            reject_reason=str(data.get("reject_reason", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class SelectionReceiptV1:
    schema_version: str = "1.0"
    receipt_id: str = ""
    outcome_link_id: str = ""
    conversation_id: str = ""
    task_signature: str = ""
    task_family: str = ""
    selection_arm: str = "specialist"
    level: str = "L3"
    candidates: tuple[SelectionCandidateV1, ...] = ()
    chosen_role: str = ""
    chosen_overlay_ids: tuple[str, ...] = ()
    native_agent_type: str = "self"
    confidence: float = 0.0
    abstain_threshold: float = DEFAULT_ABSTAIN_THRESHOLD
    abstained_to_generalist: bool = False
    abstention_reason: str = ""
    rationale: str = ""
    scorer_backend: str = "local_fallback"
    fallback_reason: str = ""
    prompt_version: str = "1.0"
    delivered_prompt_sha256: str = ""
    boundary_check_passed: bool = False
    created_utc: str = ""
    receipt_sha256: str = ""

    def _payload_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "outcome_link_id": self.outcome_link_id,
            "conversation_id": self.conversation_id,
            "task_signature": self.task_signature,
            "task_family": self.task_family,
            "selection_arm": self.selection_arm,
            "level": self.level,
            "candidates": [c.to_dict() for c in self.candidates],
            "chosen_role": self.chosen_role,
            "chosen_overlay_ids": list(self.chosen_overlay_ids),
            "native_agent_type": self.native_agent_type,
            "confidence": float(self.confidence),
            "abstain_threshold": float(self.abstain_threshold),
            "abstained_to_generalist": bool(self.abstained_to_generalist),
            "abstention_reason": self.abstention_reason,
            "rationale": self.rationale,
            "scorer_backend": self.scorer_backend,
            "fallback_reason": self.fallback_reason,
            "prompt_version": self.prompt_version,
            "delivered_prompt_sha256": self.delivered_prompt_sha256,
            "boundary_check_passed": bool(self.boundary_check_passed),
            "created_utc": self.created_utc,
        }

    def __post_init__(self) -> None:
        object.__setattr__(self, "rationale", _clamp_rationale(self.rationale))
        if not self.receipt_sha256:
            object.__setattr__(
                self,
                "receipt_sha256",
                canonical_json_sha256(self._payload_dict()),
            )

    def to_dict(self) -> dict[str, Any]:
        payload = self._payload_dict()
        payload["receipt_sha256"] = self.receipt_sha256
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SelectionReceiptV1:
        if not isinstance(data, Mapping) or not data:
            raise ValueError("SelectionReceiptV1.from_dict requires a non-empty mapping")

        str_fields = (
            "schema_version",
            "receipt_id",
            "outcome_link_id",
            "conversation_id",
            "task_signature",
            "task_family",
            "selection_arm",
            "level",
            "chosen_role",
            "native_agent_type",
            "abstention_reason",
            "rationale",
            "scorer_backend",
            "fallback_reason",
            "prompt_version",
            "delivered_prompt_sha256",
            "created_utc",
            "receipt_sha256",
        )
        bool_fields = ("abstained_to_generalist", "boundary_check_passed")
        float_fields = ("confidence", "abstain_threshold")
        seq_fields = ("candidates", "chosen_overlay_ids")
        required_keys = frozenset(str_fields + bool_fields + float_fields + seq_fields)

        missing = required_keys - data.keys()
        if missing:
            raise ValueError(
                f"SelectionReceiptV1 missing required field(s): {sorted(missing)}"
            )
        extra = set(data.keys()) - required_keys
        if extra:
            raise ValueError(
                f"SelectionReceiptV1 contains unknown field(s): {sorted(extra)}"
            )

        if data["schema_version"] != "1.0":
            raise ValueError(
                f"SelectionReceiptV1 unsupported schema_version: {data['schema_version']!r}"
            )

        for key in str_fields:
            if not isinstance(data[key], str):
                raise ValueError(
                    f"SelectionReceiptV1 field {key!r} must be str, got {type(data[key]).__name__}"
                )
        if not data["receipt_sha256"]:
            raise ValueError("SelectionReceiptV1 field 'receipt_sha256' must be non-empty")

        for key in bool_fields:
            if not isinstance(data[key], bool):
                raise ValueError(
                    f"SelectionReceiptV1 field {key!r} must be bool, got {type(data[key]).__name__}"
                )

        parsed_floats: dict[str, float] = {}
        for key in float_fields:
            val = data[key]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(
                    f"SelectionReceiptV1 field {key!r} must be finite float, got {type(val).__name__}"
                )
            fval = float(val)
            if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
                raise ValueError(
                    f"SelectionReceiptV1 field {key!r} must be finite in [0.0, 1.0], got {val!r}"
                )
            parsed_floats[key] = fval

        raw_overlay_ids = data["chosen_overlay_ids"]
        if not isinstance(raw_overlay_ids, (list, tuple)) or not all(
            isinstance(x, str) for x in raw_overlay_ids
        ):
            raise ValueError(
                "SelectionReceiptV1 field 'chosen_overlay_ids' must be a list/tuple of str"
            )

        raw_candidates = data["candidates"]
        if not isinstance(raw_candidates, (list, tuple)):
            raise ValueError(
                "SelectionReceiptV1 field 'candidates' must be a list/tuple"
            )
        parsed_candidates = tuple(
            c if isinstance(c, SelectionCandidateV1) else SelectionCandidateV1.from_dict(c)
            for c in raw_candidates
        )

        receipt = cls(
            schema_version=data["schema_version"],
            receipt_id=data["receipt_id"],
            outcome_link_id=data["outcome_link_id"],
            conversation_id=data["conversation_id"],
            task_signature=data["task_signature"],
            task_family=data["task_family"],
            selection_arm=data["selection_arm"],
            level=data["level"],
            candidates=parsed_candidates,
            chosen_role=data["chosen_role"],
            chosen_overlay_ids=tuple(raw_overlay_ids),
            native_agent_type=data["native_agent_type"],
            confidence=parsed_floats["confidence"],
            abstain_threshold=parsed_floats["abstain_threshold"],
            abstained_to_generalist=data["abstained_to_generalist"],
            abstention_reason=data["abstention_reason"],
            rationale=_clamp_rationale(data["rationale"]),
            scorer_backend=data["scorer_backend"],
            fallback_reason=data["fallback_reason"],
            prompt_version=data["prompt_version"],
            delivered_prompt_sha256=data["delivered_prompt_sha256"],
            boundary_check_passed=data["boundary_check_passed"],
            created_utc=data["created_utc"],
            receipt_sha256=data["receipt_sha256"],
        )

        expected_sha = canonical_json_sha256(receipt._payload_dict())
        if data["receipt_sha256"] != expected_sha:
            raise ValueError(
                f"SelectionReceiptV1 receipt_sha256 mismatch: "
                f"got {data['receipt_sha256']!r}, expected {expected_sha!r}"
            )
        return receipt

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class RoleOutcomeEventV1:
    schema_version: str = "1.0"
    event_id: str = ""
    outcome_link_id: str = ""
    receipt_id: str = ""
    conversation_id: str = ""
    role_id: str = ""
    overlay_ids: tuple[str, ...] = ()
    prompt_sha256: str = ""
    task_family: str = ""
    verified_pass: bool = False
    first_pass_merge: bool = False
    ci_passed: bool = False
    independent_verifier_passed: bool = False
    rework_cycles: float = 0.0
    coordination_overhead_steps: float = 0.0
    token_cost_usd: float = 0.0
    latency_sec: float = 0.0
    predicted_confidence: float = 0.5
    utilized_behavior_verified: bool = True
    recorded_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "outcome_link_id": self.outcome_link_id,
            "receipt_id": self.receipt_id,
            "conversation_id": self.conversation_id,
            "role_id": self.role_id,
            "overlay_ids": list(self.overlay_ids),
            "prompt_sha256": self.prompt_sha256,
            "task_family": self.task_family,
            "verified_pass": bool(self.verified_pass),
            "first_pass_merge": bool(self.first_pass_merge),
            "ci_passed": bool(self.ci_passed),
            "independent_verifier_passed": bool(self.independent_verifier_passed),
            "rework_cycles": float(self.rework_cycles),
            "coordination_overhead_steps": float(self.coordination_overhead_steps),
            "token_cost_usd": float(self.token_cost_usd),
            "latency_sec": float(self.latency_sec),
            "predicted_confidence": float(self.predicted_confidence),
            "utilized_behavior_verified": bool(self.utilized_behavior_verified),
            "recorded_utc": self.recorded_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RoleOutcomeEventV1:
        return cls(
            schema_version=str(data.get("schema_version", "1.0")),
            event_id=str(data.get("event_id", "")),
            outcome_link_id=str(data.get("outcome_link_id", "")),
            receipt_id=str(data.get("receipt_id", "")),
            conversation_id=str(data.get("conversation_id", "")),
            role_id=str(data.get("role_id", "")),
            overlay_ids=_as_str_tuple(data.get("overlay_ids")),
            prompt_sha256=str(data.get("prompt_sha256", "")),
            task_family=str(data.get("task_family", "")),
            verified_pass=bool(data.get("verified_pass", False)),
            first_pass_merge=bool(data.get("first_pass_merge", False)),
            ci_passed=bool(data.get("ci_passed", False)),
            independent_verifier_passed=bool(data.get("independent_verifier_passed", False)),
            rework_cycles=_as_float(data.get("rework_cycles"), 0.0),
            coordination_overhead_steps=_as_float(data.get("coordination_overhead_steps"), 0.0),
            token_cost_usd=_as_float(data.get("token_cost_usd"), 0.0),
            latency_sec=_as_float(data.get("latency_sec"), 0.0),
            predicted_confidence=_as_float(data.get("predicted_confidence"), 0.5),
            utilized_behavior_verified=bool(data.get("utilized_behavior_verified", True)),
            recorded_utc=str(data.get("recorded_utc", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class RoleScorecardV1:
    schema_version: str = "1.0"
    role_id: str = ""
    prompt_sha256: str = ""
    task_family: str = ""
    n_attempts: int = 0
    n_verified: int = 0
    first_pass_merge_rate: float = 0.0
    ci_pass_rate: float = 0.0
    independent_verifier_pass_rate: float = 0.0
    mean_rework_cycles: float = 0.0
    mean_coordination_overhead_steps: float = 0.0
    mean_token_cost: float = 0.0
    mean_latency_sec: float = 0.0
    wilson_ci_low: float = 0.0
    wilson_ci_high: float = 1.0
    brier_score: float = 0.0
    ece_10bin: float = 0.0
    epistemic_uncertainty: float = 1.0
    dylan_importance: float = 0.0
    utilized_behavior_verified: bool = True
    saturation_flagged: bool = False
    updated_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "role_id": self.role_id,
            "prompt_sha256": self.prompt_sha256,
            "task_family": self.task_family,
            "n_attempts": int(self.n_attempts),
            "n_verified": int(self.n_verified),
            "first_pass_merge_rate": float(self.first_pass_merge_rate),
            "ci_pass_rate": float(self.ci_pass_rate),
            "independent_verifier_pass_rate": float(self.independent_verifier_pass_rate),
            "mean_rework_cycles": float(self.mean_rework_cycles),
            "mean_coordination_overhead_steps": float(self.mean_coordination_overhead_steps),
            "mean_token_cost": float(self.mean_token_cost),
            "mean_latency_sec": float(self.mean_latency_sec),
            "wilson_ci_low": float(self.wilson_ci_low),
            "wilson_ci_high": float(self.wilson_ci_high),
            "brier_score": float(self.brier_score),
            "ece_10bin": float(self.ece_10bin),
            "epistemic_uncertainty": float(self.epistemic_uncertainty),
            "dylan_importance": float(self.dylan_importance),
            "utilized_behavior_verified": bool(self.utilized_behavior_verified),
            "saturation_flagged": bool(self.saturation_flagged),
            "updated_utc": self.updated_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RoleScorecardV1:
        return cls(
            schema_version=str(data.get("schema_version", "1.0")),
            role_id=str(data.get("role_id", "")),
            prompt_sha256=str(data.get("prompt_sha256", "")),
            task_family=str(data.get("task_family", "")),
            n_attempts=_as_int(data.get("n_attempts"), 0),
            n_verified=_as_int(data.get("n_verified"), 0),
            first_pass_merge_rate=_as_float(data.get("first_pass_merge_rate"), 0.0),
            ci_pass_rate=_as_float(data.get("ci_pass_rate"), 0.0),
            independent_verifier_pass_rate=_as_float(
                data.get("independent_verifier_pass_rate"), 0.0
            ),
            mean_rework_cycles=_as_float(data.get("mean_rework_cycles"), 0.0),
            mean_coordination_overhead_steps=_as_float(
                data.get("mean_coordination_overhead_steps"), 0.0
            ),
            mean_token_cost=_as_float(data.get("mean_token_cost"), 0.0),
            mean_latency_sec=_as_float(data.get("mean_latency_sec"), 0.0),
            wilson_ci_low=_as_float(data.get("wilson_ci_low"), 0.0),
            wilson_ci_high=_as_float(data.get("wilson_ci_high"), 1.0),
            brier_score=_as_float(data.get("brier_score"), 0.0),
            ece_10bin=_as_float(data.get("ece_10bin"), 0.0),
            epistemic_uncertainty=_as_float(data.get("epistemic_uncertainty"), 1.0),
            dylan_importance=_as_float(data.get("dylan_importance"), 0.0),
            utilized_behavior_verified=bool(data.get("utilized_behavior_verified", True)),
            saturation_flagged=bool(data.get("saturation_flagged", False)),
            updated_utc=str(data.get("updated_utc", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


# ---------------------------------------------------------------------------
# Calibration & DyLAN Importance Math
# ---------------------------------------------------------------------------


def wilson_ci_95(successes: int, total: int) -> tuple[float, float]:
    """Compute the exact 95% Wilson score confidence interval clamped to [0, 1]."""
    if isinstance(successes, bool) or isinstance(total, bool):
        raise TypeError("successes and total must be integers, not bool")
    if total <= 0:
        return (0.0, 1.0)
    if successes < 0 or successes > total:
        raise ValueError(f"successes ({successes}) must satisfy 0 <= successes <= total ({total})")

    p_hat = successes / total
    z = _WILSON_Z_95
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p_hat + z2 / (2.0 * total)) / denom
    radicand = (p_hat * (1.0 - p_hat) + z2 / (4.0 * total)) / total
    half = (z * math.sqrt(max(0.0, radicand))) / denom
    low = _clamp(center - half, 0.0, 1.0)
    high = _clamp(center + half, 0.0, 1.0)
    return (low, high)


def compute_brier_score(pairs: Sequence[tuple[float, bool]]) -> float:
    """Compute Brier score over (predicted_probability, bool_outcome) pairs."""
    validated = _validate_prob_bool_pairs(pairs)
    if not validated:
        return 0.0
    total = sum((p - (1.0 if y else 0.0)) ** 2 for p, y in validated)
    return _clamp(total / len(validated), 0.0, 1.0)


def compute_ece_10bin(pairs: Sequence[tuple[float, bool]]) -> float:
    """Compute 10-bin Expected Calibration Error over (prob, bool_outcome) pairs."""
    validated = _validate_prob_bool_pairs(pairs)
    if not validated:
        return 0.0

    n = len(validated)
    bin_confs: list[list[float]] = [[] for _ in range(10)]
    bin_accs: list[list[float]] = [[] for _ in range(10)]
    for p, y in validated:
        idx = min(int(p * 10.0), 9)
        bin_confs[idx].append(p)
        bin_accs[idx].append(1.0 if y else 0.0)

    ece = 0.0
    for confs, accs in zip(bin_confs, bin_accs):
        if not confs:
            continue
        avg_conf = sum(confs) / len(confs)
        avg_acc = sum(accs) / len(accs)
        ece += (len(confs) / n) * abs(avg_conf - avg_acc)
    return _clamp(ece, 0.0, 1.0)


def compute_dylan_importance(
    role_scorecard: RoleScorecardV1,
    baseline_pass_rate: float,
    baseline_cost_usd: float = DEFAULT_BASELINE_COST_USD,
) -> float:
    """Compute cost-adjusted marginal verified-pass lift relative to baseline.

    Safely guards against zero-cost division and returns a finite float in [-10, 10].
    """
    base_rate = _as_float(baseline_pass_rate, 0.5)
    if role_scorecard.n_attempts > 0:
        pass_rate = role_scorecard.n_verified / role_scorecard.n_attempts
    else:
        pass_rate = base_rate
    delta = pass_rate - base_rate
    cost = max(_as_float(role_scorecard.mean_token_cost, 0.0), 1e-6)
    base_cost = max(_as_float(baseline_cost_usd, DEFAULT_BASELINE_COST_USD), 1e-6)
    cost_ratio = min(max(base_cost / cost, 0.1), 10.0)
    raw = delta * cost_ratio
    if not math.isfinite(raw):
        return 0.0
    return _clamp(raw, -10.0, 10.0)


# ---------------------------------------------------------------------------
# Candidate Scoring & Selection Engine
# ---------------------------------------------------------------------------


def _local_fit_score(
    *,
    task_text: str,
    task_family: str,
    task_tags: Sequence[str],
    candidate: Mapping[str, Any],
) -> float:
    """Deterministic lexical and task-family fit score in [0.0, 1.0]."""
    task_family_norm = task_family.strip().lower()
    combined_task_text = " ".join([task_text, task_family, " ".join(task_tags)]).lower()
    task_tokens = _tokenize(combined_task_text)
    task_tag_set = {t.strip().lower() for t in task_tags if str(t).strip()}

    cand_families = [
        str(f).strip().lower() for f in (candidate.get("task_families") or ()) if str(f).strip()
    ]
    family_match = 0.0
    if cand_families and task_family_norm:
        if task_family_norm in cand_families:
            family_match = 1.0
        elif any(
            (task_family_norm in cf or cf in task_family_norm) for cf in cand_families
        ):
            family_match = 0.5

    raw_tags: list[str] = []
    for key in ("tags", "keywords"):
        val = candidate.get(key)
        if isinstance(val, str):
            raw_tags.append(val)
        elif isinstance(val, (list, tuple, set, frozenset)):
            raw_tags.extend(str(item) for item in val)
    cand_role = str(candidate.get("role", "")).strip().lower()
    if cand_role:
        raw_tags.append(cand_role)

    tag_items = [t.strip().lower() for t in raw_tags if t.strip()]
    tag_hits = 0.0
    for tag in tag_items:
        if tag in task_tag_set:
            tag_hits += 1.0
        elif len(tag) >= 2 and tag in combined_task_text:
            tag_hits += 1.0
        else:
            tag_toks = _tokenize(tag)
            if tag_toks and tag_toks.issubset(task_tokens):
                tag_hits += 1.0

    # Also reward overlay_id token overlap lightly if no explicit tags matched.
    overlay_toks = _tokenize(" ".join(_as_str_tuple(candidate.get("overlay_ids"))))
    if not tag_items and overlay_toks:
        tag_items = list(overlay_toks)
        tag_hits = float(len(overlay_toks & task_tokens))

    if tag_items:
        denom = max(min(len(tag_items), 3), 1)
        tag_score = min(1.0, tag_hits / denom)
    else:
        tag_score = 0.0

    if cand_families:
        fit = 0.45 * family_match + 0.55 * tag_score
    else:
        fit = tag_score
    return _clamp(fit, 0.0, 1.0)


def _lookup_scorecard(
    scorecards: Mapping[tuple[str, str, str], RoleScorecardV1] | None,
    role: str,
    prompt_sha256: str,
    task_family: str,
) -> RoleScorecardV1 | None:
    if not scorecards:
        return None
    exact = scorecards.get((role, prompt_sha256, task_family))
    if exact is not None:
        return exact
    empty_sha = scorecards.get((role, "", task_family))
    if empty_sha is not None:
        return empty_sha
    best: RoleScorecardV1 | None = None
    for (r, _sha, fam), sc in scorecards.items():
        if r == role and fam == task_family:
            if best is None or sc.n_attempts > best.n_attempts:
                best = sc
    return best


def _resolve_jev_scorer(
    jev_scorer: Callable[[str, Mapping[str, Any]], float] | None,
    use_jev: bool,
) -> tuple[Callable[[str, Mapping[str, Any]], float] | None, str, str]:
    if jev_scorer is not None:
        return jev_scorer, "jev_local", ""
    if use_jev:
        try:
            import scripts.jev_gates as jev_gates  # type: ignore[import-not-found]
        except Exception as exc:
            return None, "local_fallback", f"jev_import_error:{type(exc).__name__}:{exc}"
        for attr in ("score_candidate_fit", "score_fit"):
            fn = getattr(jev_gates, attr, None)
            if callable(fn):
                return fn, "jev_local", ""
        return None, "local_fallback", "jev_gates_missing_fit_scorer"
    return None, "local_fallback", "jev_disabled_offline_default"


def select_specialist(
    task_text: str,
    task_family: str,
    candidates: Sequence[Mapping[str, Any]],
    *,
    scorecards: Mapping[tuple[str, str, str], RoleScorecardV1] | None = None,
    task_features: Mapping[str, Any] | None = None,
    task_tags: Sequence[str] = (),
    task_signature: str = "",
    conversation_id: str = "",
    outcome_link_id: str = "",
    level: str = "L3",
    selection_arm: str = "specialist",
    abstain_threshold: float = DEFAULT_ABSTAIN_THRESHOLD,
    generalist_role: str = "coordinator",
    generalist_overlay_ids: tuple[str, ...] = (),
    generalist_native_agent_type: str = "self",
    jev_scorer: Callable[[str, Mapping[str, Any]], float] | None = None,
    use_jev: bool = False,
    baseline_pass_rate: float = 0.5,
    baseline_cost_usd: float = DEFAULT_BASELINE_COST_USD,
    prompt_version: str = "1.0",
    delivered_prompt_text: str = "",
    delivered_prompt_sha256: str = "",
) -> SelectionReceiptV1:
    """Select a specialist role from candidates with zero-leakage and OOS abstention."""
    if task_features is not None:
        validate_dispatch_features(
            task_features,
            context="select_specialist.task_features",
            allow_extra=True,
        )

    active_jev, scorer_backend, fallback_reason = _resolve_jev_scorer(jev_scorer, use_jev)

    # Compute fit scores (if jev_scorer fails for any candidate, explicitly fall back for all).
    fit_scores: list[float] = []
    if active_jev is not None:
        try:
            for cand in candidates:
                raw_score = active_jev(task_text, cand)
                if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                    raise TypeError(
                        f"jev_scorer must return a finite int/float, got {type(raw_score).__name__}"
                    )
                numeric_score = float(raw_score)
                if not math.isfinite(numeric_score):
                    raise ValueError(
                        f"jev_scorer returned non-finite score: {raw_score!r}"
                    )
                fit_scores.append(_clamp(numeric_score, 0.0, 1.0))
        except Exception as exc:
            scorer_backend = "local_fallback"
            fallback_reason = f"jev_scorer_error:{type(exc).__name__}:{exc}"
            fit_scores = [
                _local_fit_score(
                    task_text=task_text,
                    task_family=task_family,
                    task_tags=task_tags,
                    candidate=cand,
                )
                for cand in candidates
            ]
    else:
        fit_scores = [
            _local_fit_score(
                task_text=task_text,
                task_family=task_family,
                task_tags=task_tags,
                candidate=cand,
            )
            for cand in candidates
        ]

    combined_task_lower = " ".join([task_text, task_family, " ".join(task_tags)]).lower()
    task_tags_norm = {str(t).strip().lower() for t in task_tags if str(t).strip()}

    evaluated: list[SelectionCandidateV1] = []
    native_agent_types: dict[tuple[str, tuple[str, ...]], str] = {}
    any_boundary_violation = False

    for cand, fit_score in zip(candidates, fit_scores):
        role = str(cand.get("role", ""))
        overlay_ids = _as_str_tuple(cand.get("overlay_ids"))
        prompt_sha = str(cand.get("prompt_sha256", ""))
        native_agent_types[(role, overlay_ids)] = str(cand.get("native_agent_type", "self") or "self")

        eligible = True
        reject_reason = ""

        # 1. Stale / superseded check
        status = str(cand.get("status", "active") or "active").strip().lower()
        if status in _STALE_STATUSES:
            eligible = False
            reject_reason = f"stale_overlay_status:{status}"

        # 2. Non-applicability bounds check
        if eligible:
            bounds = _as_str_tuple(cand.get("non_applicability_bounds"))
            for bound in bounds:
                bound_norm = bound.strip().lower()
                if not bound_norm:
                    continue
                if bound_norm in combined_task_lower or bound_norm in task_tags_norm:
                    eligible = False
                    reject_reason = f"non_applicability_violation:{bound}"
                    any_boundary_violation = True
                    break

        # 3. Prior outcome, DyLAN importance, uncertainty, combined score
        sc = _lookup_scorecard(scorecards, role, prompt_sha, task_family)
        if sc is not None:
            prior_outcome = (sc.n_verified + 1.0) / (sc.n_attempts + 2.0)
            dylan_imp = compute_dylan_importance(sc, baseline_pass_rate, baseline_cost_usd)
            uncertainty = _clamp(sc.epistemic_uncertainty, 0.0, 1.0)
        else:
            prior_outcome = _clamp(_as_float(cand.get("base_prior"), 0.5), 0.0, 1.0)
            dylan_imp = 0.0
            uncertainty = 1.0

        combined = _clamp(
            0.50 * fit_score + 0.35 * prior_outcome + 0.15 * _scale_dylan_to_unit(dylan_imp),
            0.0,
            1.0,
        )

        evaluated.append(
            SelectionCandidateV1(
                role=role,
                overlay_ids=overlay_ids,
                fit_score=round(fit_score, 6),
                prior_outcome_score=round(prior_outcome, 6),
                dylan_importance=round(dylan_imp, 6),
                uncertainty=round(uncertainty, 6),
                combined_score=round(combined, 6),
                eligible=eligible,
                reject_reason=reject_reason,
            )
        )

    eligible_candidates = [c for c in evaluated if c.eligible]
    eligible_candidates.sort(
        key=lambda c: (
            -c.combined_score,
            -c.fit_score,
            -c.prior_outcome_score,
            c.uncertainty,
            c.role,
        )
    )

    boundary_check_passed = True
    if not eligible_candidates:
        chosen_role = generalist_role
        chosen_overlay_ids = tuple(generalist_overlay_ids)
        chosen_native = generalist_native_agent_type
        abstained = True
        confidence = 0.0
        reasons = [c.reject_reason for c in evaluated if c.reject_reason]
        abstention_reason = (
            f"all_candidates_ineligible:{';'.join(reasons[:3])}"
            if reasons
            else "all_candidates_ineligible:no_candidates"
        )
        if any_boundary_violation:
            boundary_check_passed = False
        rationale = f"Abstained to {generalist_role}: {abstention_reason}"
    else:
        top = eligible_candidates[0]
        confidence = round(top.combined_score, 4)
        if top.combined_score < abstain_threshold:
            chosen_role = generalist_role
            chosen_overlay_ids = tuple(generalist_overlay_ids)
            chosen_native = generalist_native_agent_type
            abstained = True
            abstention_reason = (
                f"below_abstain_threshold:{top.combined_score:.4f}<{abstain_threshold:.4f}"
            )
            rationale = (
                f"Abstained to {generalist_role}: best eligible {top.role} "
                f"scored {top.combined_score:.4f} < {abstain_threshold:.4f} "
                f"(backend={scorer_backend})."
            )
        else:
            chosen_role = top.role
            chosen_overlay_ids = top.overlay_ids
            chosen_native = native_agent_types.get((top.role, top.overlay_ids), "self")
            abstained = False
            abstention_reason = ""
            rationale = (
                f"Selected {top.role} (score={top.combined_score:.4f}, "
                f"fit={top.fit_score:.3f}, prior={top.prior_outcome_score:.3f}, "
                f"dylan={top.dylan_importance:.3f}, backend={scorer_backend})."
            )

    final_prompt_sha = delivered_prompt_sha256 or (
        _sha256_text(delivered_prompt_text) if delivered_prompt_text else ""
    )
    final_receipt_id = f"sel-{uuid.uuid4().hex[:16]}"
    final_link_id = outcome_link_id or f"lnk-{uuid.uuid4().hex[:16]}"

    return SelectionReceiptV1(
        schema_version="1.0",
        receipt_id=final_receipt_id,
        outcome_link_id=final_link_id,
        conversation_id=conversation_id,
        task_signature=task_signature,
        task_family=task_family,
        selection_arm=selection_arm,
        level=level,
        candidates=tuple(evaluated),
        chosen_role=chosen_role,
        chosen_overlay_ids=chosen_overlay_ids,
        native_agent_type=chosen_native,
        confidence=confidence,
        abstain_threshold=float(abstain_threshold),
        abstained_to_generalist=abstained,
        abstention_reason=abstention_reason,
        rationale=_clamp_rationale(rationale),
        scorer_backend=scorer_backend,
        fallback_reason=fallback_reason,
        prompt_version=prompt_version,
        delivered_prompt_sha256=final_prompt_sha,
        boundary_check_passed=boundary_check_passed,
        created_utc=_utc_now_iso(),
    )


# ---------------------------------------------------------------------------
# Persistence Store
# ---------------------------------------------------------------------------


def _recompute_scorecard(
    key: tuple[str, str, str],
    events: Sequence[RoleOutcomeEventV1],
    *,
    baseline_pass_rate: float = 0.5,
    baseline_cost_usd: float = DEFAULT_BASELINE_COST_USD,
) -> RoleScorecardV1:
    role_id, prompt_sha256, task_family = key
    n_attempts = len(events)
    if n_attempts == 0:
        return RoleScorecardV1(
            role_id=role_id,
            prompt_sha256=prompt_sha256,
            task_family=task_family,
            updated_utc=_utc_now_iso(),
        )

    n_verified = sum(1 for e in events if e.verified_pass)
    first_pass_merge_rate = sum(1 for e in events if e.first_pass_merge) / n_attempts
    ci_pass_rate = sum(1 for e in events if e.ci_passed) / n_attempts
    independent_verifier_pass_rate = (
        sum(1 for e in events if e.independent_verifier_passed) / n_attempts
    )
    mean_rework_cycles = sum(e.rework_cycles for e in events) / n_attempts
    mean_coordination_overhead_steps = (
        sum(e.coordination_overhead_steps for e in events) / n_attempts
    )
    mean_token_cost = sum(e.token_cost_usd for e in events) / n_attempts
    mean_latency_sec = sum(e.latency_sec for e in events) / n_attempts

    ci_low, ci_high = wilson_ci_95(n_verified, n_attempts)
    pairs = [
        (_clamp(e.predicted_confidence, 0.0, 1.0), bool(e.verified_pass)) for e in events
    ]
    brier = compute_brier_score(pairs)
    ece = compute_ece_10bin(pairs)
    epistemic_uncertainty = _clamp(ci_high - ci_low, 0.0, 1.0)
    utilized_verified = all(e.utilized_behavior_verified for e in events)
    saturation_flagged = n_attempts >= 10 and ci_low >= 0.90

    temp_card = RoleScorecardV1(
        role_id=role_id,
        prompt_sha256=prompt_sha256,
        task_family=task_family,
        n_attempts=n_attempts,
        n_verified=n_verified,
        mean_token_cost=mean_token_cost,
    )
    dylan_imp = compute_dylan_importance(temp_card, baseline_pass_rate, baseline_cost_usd)

    return RoleScorecardV1(
        schema_version="1.0",
        role_id=role_id,
        prompt_sha256=prompt_sha256,
        task_family=task_family,
        n_attempts=n_attempts,
        n_verified=n_verified,
        first_pass_merge_rate=round(first_pass_merge_rate, 6),
        ci_pass_rate=round(ci_pass_rate, 6),
        independent_verifier_pass_rate=round(independent_verifier_pass_rate, 6),
        mean_rework_cycles=round(mean_rework_cycles, 6),
        mean_coordination_overhead_steps=round(mean_coordination_overhead_steps, 6),
        mean_token_cost=round(mean_token_cost, 6),
        mean_latency_sec=round(mean_latency_sec, 6),
        wilson_ci_low=round(ci_low, 6),
        wilson_ci_high=round(ci_high, 6),
        brier_score=round(brier, 6),
        ece_10bin=round(ece, 6),
        epistemic_uncertainty=round(epistemic_uncertainty, 6),
        dylan_importance=round(dylan_imp, 6),
        utilized_behavior_verified=utilized_verified,
        saturation_flagged=saturation_flagged,
        updated_utc=_utc_now_iso(),
    )


class SpecializationStore:
    """Atomic JSONL store for selection receipts, outcome events, and scorecards."""

    def __init__(self, store_dir: Path | str = DEFAULT_STORE_DIR) -> None:
        self.store_dir = Path(store_dir)
        self.receipts_path = self.store_dir / "selection_receipts.jsonl"
        self.outcomes_path = self.store_dir / "role_outcomes.jsonl"
        self.scorecards_path = self.store_dir / "role_scorecards.jsonl"

    def record_selection_receipt(self, receipt: SelectionReceiptV1) -> Path:
        _locked_append_jsonl(self.receipts_path, receipt.to_dict())
        return self.receipts_path

    def load_receipts(self) -> list[SelectionReceiptV1]:
        rows = _fallback_locked_read_jsonl(self.receipts_path)
        return [SelectionReceiptV1.from_dict(r) for r in rows]

    def load_outcomes(self) -> list[RoleOutcomeEventV1]:
        rows = _locked_read_jsonl(self.outcomes_path)
        return [RoleOutcomeEventV1.from_dict(r) for r in rows]

    def load_scorecards(self) -> dict[tuple[str, str, str], RoleScorecardV1]:
        rows = _locked_read_jsonl(self.scorecards_path)
        result: dict[tuple[str, str, str], RoleScorecardV1] = {}
        for row in rows:
            sc = RoleScorecardV1.from_dict(row)
            result[(sc.role_id, sc.prompt_sha256, sc.task_family)] = sc
        return result

    def ingest_outcome_event(
        self,
        event: RoleOutcomeEventV1,
        *,
        baseline_pass_rate: float = 0.5,
        baseline_cost_usd: float = DEFAULT_BASELINE_COST_USD,
    ) -> RoleScorecardV1:
        _locked_append_jsonl(self.outcomes_path, event.to_dict())

        target_key = (event.role_id, event.prompt_sha256, event.task_family)
        all_outcomes = self.load_outcomes()
        matching = [
            e
            for e in all_outcomes
            if (e.role_id, e.prompt_sha256, e.task_family) == target_key
        ]

        updated = _recompute_scorecard(
            target_key,
            matching,
            baseline_pass_rate=baseline_pass_rate,
            baseline_cost_usd=baseline_cost_usd,
        )

        scorecards = self.load_scorecards()
        scorecards[target_key] = updated
        ordered = [scorecards[k].to_dict() for k in sorted(scorecards.keys())]
        _locked_rewrite_jsonl(self.scorecards_path, ordered)
        return updated


__all__ = [
    "DEFAULT_ABSTAIN_THRESHOLD",
    "DEFAULT_BASELINE_COST_USD",
    "DEFAULT_STORE_DIR",
    "MAX_RATIONALE_CHARS",
    "LeakageError",
    "RoleOutcomeEventV1",
    "RoleScorecardV1",
    "SelectionCandidateV1",
    "SelectionReceiptV1",
    "SpecializationStore",
    "compute_brier_score",
    "compute_dylan_importance",
    "compute_ece_10bin",
    "select_specialist",
    "wilson_ci_95",
]
