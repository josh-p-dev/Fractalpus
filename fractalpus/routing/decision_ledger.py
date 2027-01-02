"""Append-only JSONL ledger for DecisionContractV1 -> DecisionEffectV1 tracking."""

from __future__ import annotations

import json
import math
import os
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DECISION_LEDGER_FILENAME = "decision_ledger.jsonl"
ROUTING_LEDGER_FILENAME = "routing_ledger.jsonl"
SCHEMA_CONTRACT = "DecisionContractV1"
SCHEMA_EFFECT = "DecisionEffectV1"

_WRITE_LOCK = threading.Lock()
_READ_LOCK = threading.Lock()


@dataclass
class _LedgerCursorState:
    """Incremental append-only read cursor for a JSONL ledger file."""

    inode: int = 0
    size: int = 0
    mtime_ns: int = 0
    offset: int = 0
    total_lines: int = 0
    corrupt_lines: int = 0
    contracts: list[dict[str, Any]] = field(default_factory=list)
    effects: list[dict[str, Any]] = field(default_factory=list)
    contracts_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    latest_effect_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    joined_cache: dict[str, Any] | None = None
    last_read_mode: str = "full"  # "full" | "incremental" | "cached"


_LEDGER_CACHE: dict[str, _LedgerCursorState] = {}


def reset_decision_ledger_cache(path: Path | str | None = None) -> None:
    """Clear incremental read cache for one ledger path or all paths."""
    with _READ_LOCK:
        if path is None:
            _LEDGER_CACHE.clear()
        else:
            _LEDGER_CACHE.pop(str(Path(path).resolve(strict=False)), None)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _resolve_conversation_id(
    conversation_id: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Resolve conversation_id from explicit arg, metadata, or environment."""
    resolved = _clean_str(conversation_id)
    if resolved:
        return resolved
    if isinstance(metadata, Mapping):
        resolved = _clean_str(metadata.get("conversation_id"))
        if resolved:
            return resolved
    for env_key in ("FRACTALPUS_CONVERSATION_ID", "FRACTALPUS_CID", "CONVERSATION_ID"):
        resolved = _clean_str(os.environ.get(env_key))
        if resolved:
            return resolved
    return ""


def _optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    return None


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"non-finite JSON constant rejected: {token}")


def _require_non_negative_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite non-negative float")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite non-negative float") from exc
    if not math.isfinite(parsed) or parsed < 0.0:
        raise ValueError(f"{name} must be a finite non-negative float")
    return parsed


def _optional_strict_finite_float(
    value: Any,
    name: str,
    *,
    non_negative: bool = False,
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite float")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite float") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be a finite float")
    if non_negative and parsed < 0.0:
        raise ValueError(f"{name} must be a finite non-negative float")
    return parsed


def _optional_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _copy_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(metadata, Mapping):
        return {}
    return dict(metadata)


def resolve_decision_ledger_path(
    ops_dir: Path | str | None = None,
    *,
    ledger_path: Path | str | None = None,
) -> Path:
    """Resolve the path to the append-only decision ledger JSONL file."""
    if ledger_path is not None and str(ledger_path).strip():
        return Path(ledger_path)
    if ops_dir is not None and str(ops_dir).strip():
        return Path(ops_dir) / DECISION_LEDGER_FILENAME
    env_ops_dir = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops_dir:
        return Path(env_ops_dir) / DECISION_LEDGER_FILENAME
    return Path.cwd() / ".ops" / DECISION_LEDGER_FILENAME


def resolve_routing_ledger_path(
    ops_dir: Path | str | None = None,
    *,
    ledger_path: Path | str | None = None,
) -> Path:
    """Resolve the path to the append-only routing ledger JSONL file."""
    if ledger_path is not None and str(ledger_path).strip():
        return Path(ledger_path)
    if ops_dir is not None and str(ops_dir).strip():
        return Path(ops_dir) / ROUTING_LEDGER_FILENAME
    env_ops_dir = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops_dir:
        return Path(env_ops_dir) / ROUTING_LEDGER_FILENAME
    return Path.cwd() / ".ops" / ROUTING_LEDGER_FILENAME


def record_routing_ledger_outcome(
    *,
    source: str,
    passed: bool,
    role: str = "builder",
    model_tier: str = "worker",
    model: str = "",
    task_family: str = "*",
    token_cost_usd: float = 0.0,
    conversation_id: str = "",
    wave_id: str = "",
    branches: Sequence[str] = (),
    metadata: Mapping[str, Any] | None = None,
    ops_dir: Path | str | None = None,
    ledger_path: Path | str | None = None,
    pr_number: int | str | None = None,
    candidate_sha: str = "",
    outcome_verified: bool | None = None,
    verified_non_pr_outcome: bool = False,
    verifier_verdict: str = "",
    overlay_id: str = "",
    propensity: float | None = None,
    candidate_probs: Mapping[str, float] | None = None,
    pass_at_1: bool | None = None,
    ci_bounces: int | None = None,
    sniper_rescued: bool | None = None,
    stalled: bool | None = None,
) -> dict[str, Any]:
    """Append a routing outcome record to ``routing_ledger.jsonl`` and return its dict."""
    ok = bool(passed)
    cost = _require_non_negative_finite_float(token_cost_usd, "token_cost_usd")
    validated_propensity: float | None = None
    if propensity is not None:
        if isinstance(propensity, bool):
            raise ValueError("propensity must be a finite float in (0.0, 1.0], not bool")
        try:
            parsed_prop = float(propensity)
        except (TypeError, ValueError) as exc:
            raise ValueError("propensity must be a finite float in (0.0, 1.0]") from exc
        if not math.isfinite(parsed_prop) or parsed_prop <= 0.0 or parsed_prop > 1.0:
            raise ValueError(f"propensity must be in (0.0, 1.0], got {parsed_prop}")
        validated_propensity = parsed_prop

    validated_candidate_probs: dict[str, float] | None = None
    if candidate_probs is not None:
        if not isinstance(candidate_probs, Mapping):
            raise ValueError("candidate_probs must be a mapping")
        validated_candidate_probs = {}
        for k, v in candidate_probs.items():
            clean_key = _clean_str(k)
            if not clean_key:
                raise ValueError("candidate_probs keys must be non-empty strings")
            if isinstance(v, bool):
                raise ValueError(  # noqa: TRY004
                    f"candidate_probs[{clean_key!r}] must be a finite float in [0.0, 1.0], not bool"
                )
            try:
                parsed_p = float(v)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"candidate_probs[{clean_key!r}] must be a finite float in [0.0, 1.0]"
                ) from exc
            if not math.isfinite(parsed_p) or parsed_p < 0.0 or parsed_p > 1.0:
                raise ValueError(
                    f"candidate_probs[{clean_key!r}] must be in [0.0, 1.0], got {parsed_p}"
                )
            validated_candidate_probs[clean_key] = parsed_p

    clean_model = _clean_str(model)
    clean_sha = _clean_str(candidate_sha)
    clean_verdict = _clean_str(verifier_verdict)
    clean_pr: int | None = None
    if pr_number is not None and str(pr_number).strip():
        try:
            parsed_pr = int(str(pr_number).strip().lstrip("#"))
            if parsed_pr > 0:
                clean_pr = parsed_pr
        except ValueError:
            clean_pr = None
    non_pr_ok = bool(verified_non_pr_outcome)
    if outcome_verified is None:
        eff_verified = bool((clean_pr is not None and clean_sha) or (non_pr_ok and clean_verdict))
    else:
        eff_verified = bool(outcome_verified)
    now_iso = _utc_now_iso()
    eff_role = _clean_str(role) or "builder"
    eff_tier = _clean_str(model_tier) or "worker"
    eff_family = _clean_str(task_family) or "*"
    meta_dict = _copy_metadata(metadata)
    if pass_at_1 is None:
        raw_pass_at_1 = meta_dict.get("pass_at_1")
        eff_pass_at_1 = raw_pass_at_1 if isinstance(raw_pass_at_1, bool) else ok
    else:
        eff_pass_at_1 = bool(pass_at_1)
    if ci_bounces is None:
        raw_bounces = meta_dict.get("ci_bounces", meta_dict.get("ci_retries", meta_dict.get("ci_failures", 0)))
        try:
            eff_ci_bounces = max(0, int(raw_bounces)) if not isinstance(raw_bounces, bool) else 0
        except (TypeError, ValueError):
            eff_ci_bounces = 0
    else:
        eff_ci_bounces = max(0, int(ci_bounces)) if not isinstance(ci_bounces, bool) else 0
    if sniper_rescued is None:
        raw_sniper_n = meta_dict.get("sniper_interventions", meta_dict.get("sniper_fixes", meta_dict.get("sniper_rescues", 0)))
        try:
            sniper_n = int(raw_sniper_n) if not isinstance(raw_sniper_n, bool) else 0
        except (TypeError, ValueError):
            sniper_n = 0
        eff_sniper_rescued = bool(
            meta_dict.get("sniper_rescued")
            or meta_dict.get("sniper_fix")
            or meta_dict.get("required_sniper")
            or sniper_n >= 1
        )
    else:
        eff_sniper_rescued = bool(sniper_rescued)
    if stalled is None:
        eff_stalled = bool(
            meta_dict.get("stalled")
            or meta_dict.get("lane_stalled")
            or meta_dict.get("timed_out")
        )
    else:
        eff_stalled = bool(stalled)
    is_first_pass_green = bool(
        eff_verified
        and ok
        and eff_pass_at_1
        and eff_ci_bounces == 0
        and not eff_sniper_rescued
        and not eff_stalled
    )
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "event": "routing_outcome",
        "source": _clean_str(source),
        "role": eff_role,
        "model_tier": eff_tier,
        "model": clean_model,
        "task_family": eff_family,
        "status": "passed" if ok else "failed",
        "outcome": "pass" if ok else "fail",
        "passed": ok,
        "pass_at_1": is_first_pass_green,
        "verified_pass": is_first_pass_green,
        "ci_passed": (ok and eff_ci_bounces == 0) if (clean_pr is not None and clean_sha) else False,
        "first_pass_merge": is_first_pass_green if (clean_pr is not None and clean_sha) else False,
        "independent_verifier_passed": is_first_pass_green if (non_pr_ok and clean_verdict) else False,
        "utilized_behavior_verified": eff_verified,
        "outcome_verified": eff_verified,
        "verified_non_pr_outcome": non_pr_ok,
        "verifier_verdict": clean_verdict,
        "pr_number": clean_pr,
        "candidate_sha": clean_sha,
        "ci_bounces": eff_ci_bounces,
        "sniper_rescued": eff_sniper_rescued,
        "stalled": eff_stalled,
        "reward": 1.0 if is_first_pass_green else 0.0,
        "token_cost_usd": cost,
        "conversation_id": _resolve_conversation_id(conversation_id, metadata),
        "wave_id": _clean_str(wave_id),
        "overlay_id": _clean_str(overlay_id),
        "branches": [str(b) for b in branches],
        "timestamp_utc": now_iso,
        "metadata": meta_dict,
    }
    if validated_propensity is not None:
        payload["propensity"] = validated_propensity
    if validated_candidate_probs is not None:
        payload["candidate_probs"] = validated_candidate_probs
    target = resolve_routing_ledger_path(ops_dir, ledger_path=ledger_path)
    _append_record(target, payload)
    if eff_verified:
        _persist_verified_tier_outcome(
            target.parent,
            payload=payload,
            ok=is_first_pass_green,
            role=eff_role,
            tier=eff_tier,
            model=clean_model,
            task_family=eff_family,
            cost=cost,
            now_iso=now_iso,
        )
    return payload


def _persist_verified_tier_outcome(
    ops_root: Path,
    *,
    payload: Mapping[str, Any],
    ok: bool,
    role: str,
    tier: str,
    model: str,
    task_family: str,
    cost: float,
    now_iso: str,
) -> None:
    """Dual-write verified outcomes to tier_outcomes.jsonl and routing/thompson_state.json."""
    from fractalpus.fs_atomic import (
        atomic_file_lock,
        atomic_write_json,
        atomic_write_text,
    )

    tier_outcomes_path = ops_root / "tier_outcomes.jsonl"
    thompson_path = ops_root / "routing" / "thompson_state.json"
    tier_row = {
        "schema_version": "1.0",
        "source": payload.get("source", ""),
        "role": role,
        "model_tier": tier,
        "model": model,
        "task_family": task_family,
        "passed": ok,
        "pass_at_1": bool(payload.get("pass_at_1", ok)),
        "reward": float(payload.get("reward", 1.0 if ok else 0.0)),
        "ci_bounces": int(payload.get("ci_bounces", 0)),
        "sniper_rescued": bool(payload.get("sniper_rescued", False)),
        "stalled": bool(payload.get("stalled", False)),
        "outcome_verified": True,
        "pr_number": payload.get("pr_number"),
        "candidate_sha": payload.get("candidate_sha", ""),
        "verified_non_pr_outcome": bool(payload.get("verified_non_pr_outcome")),
        "verifier_verdict": payload.get("verifier_verdict", ""),
        "token_cost_usd": cost,
        "timestamp_utc": now_iso,
    }
    tier_line = json.dumps(tier_row, sort_keys=True, ensure_ascii=False) + "\n"
    ops_root.mkdir(parents=True, exist_ok=True)
    with atomic_file_lock(tier_outcomes_path):
        existing = (
            tier_outcomes_path.read_text(encoding="utf-8", errors="replace")
            if tier_outcomes_path.is_file()
            else ""
        )
        atomic_write_text(tier_outcomes_path, existing + tier_line)

    thompson_path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_file_lock(thompson_path):
        state: dict[str, Any] = {}
        if thompson_path.is_file():
            try:
                loaded = json.loads(thompson_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state = loaded
            except (OSError, ValueError):
                state = {}
        arms = state.get("arms")
        if not isinstance(arms, dict):
            arms = {}
        arm_key = f"{role}|{tier}|{task_family}"
        arm = arms.get(arm_key)
        if not isinstance(arm, dict):
            arm = {"alpha": 1.0, "beta": 1.0, "n_observations": 0, "model": model}
        arm["alpha"] = round(float(arm.get("alpha", 1.0)) + (1.0 if ok else 0.0), 6)
        arm["beta"] = round(float(arm.get("beta", 1.0)) + (0.0 if ok else 1.0), 6)
        arm["n_observations"] = int(arm.get("n_observations", 0)) + 1
        if model:
            arm["model"] = model
        arm["updated_utc"] = now_iso
        arms[arm_key] = arm
        state["schema_version"] = "1.0"
        state["arms"] = arms
        state["total_verified_samples"] = int(state.get("total_verified_samples", 0)) + 1
        state["updated_utc"] = now_iso
        atomic_write_json(thompson_path, state)


def compute_behavioral_delta_score(
    *,
    ci_passed: bool | None = None,
    latency_ms: float | None = None,
    token_cost_usd: float | None = None,
    rework_reopen: bool = False,
    effective: bool | None = None,
    outcome_verified: bool | None = None,
    ci_bounces: int = 0,
    sniper_rescued: bool = False,
    stalled: bool = False,
) -> float:
    """Compute a smooth, bounded behavioral-delta score in ``[-1.0, 1.0]``."""
    if outcome_verified is False:
        return 0.0

    if stalled or sniper_rescued or int(ci_bounces or 0) >= 1:
        score = 0.0
    elif ci_passed is True:
        score = 1.0
    elif ci_passed is False:
        score = -0.75
    elif effective is True:
        score = 0.5
    elif effective is False:
        score = -0.25
    else:
        score = 0.0

    if rework_reopen:
        score -= 0.6

    lat = _optional_finite_float(latency_ms)
    if lat is not None and lat > 0.0:
        score -= 0.15 * (lat / (lat + 60_000.0))

    cost = _optional_finite_float(token_cost_usd)
    if cost is not None and cost > 0.0:
        score -= 0.15 * (cost / (cost + 1.0))

    clamped = max(-1.0, min(1.0, score))
    return round(clamped, 6)


@dataclass(frozen=True)
class DecisionContractV1:
    """Immutable record emitted when a routing/BAI decision is made."""

    decision_id: str
    race_key: str = ""
    arm_id: str = ""
    producer_id: str = ""
    identified_consumer: str = ""
    activation_mechanism: str = ""
    default_on: bool = True
    conversation_id: str = ""
    timestamp_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA_CONTRACT
    record_type: str = "contract"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "record_type": self.record_type,
            "decision_id": self.decision_id,
            "race_key": self.race_key,
            "arm_id": self.arm_id,
            "producer_id": self.producer_id,
            "identified_consumer": self.identified_consumer,
            "activation_mechanism": self.activation_mechanism,
            "default_on": self.default_on,
            "conversation_id": self.conversation_id,
            "timestamp_utc": self.timestamp_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DecisionContractV1:
        decision_id = _clean_str(raw.get("decision_id"))
        if not decision_id:
            raise ValueError("decision_id must be non-empty")
        return cls(
            decision_id=decision_id,
            race_key=_clean_str(raw.get("race_key")),
            arm_id=_clean_str(raw.get("arm_id")),
            producer_id=_clean_str(raw.get("producer_id")),
            identified_consumer=_clean_str(raw.get("identified_consumer")),
            activation_mechanism=_clean_str(raw.get("activation_mechanism")),
            default_on=bool(raw.get("default_on", True)),
            conversation_id=_clean_str(raw.get("conversation_id")),
            timestamp_utc=_clean_str(raw.get("timestamp_utc")),
            metadata=_copy_metadata(raw.get("metadata")),
            schema_version=_clean_str(raw.get("schema_version")) or SCHEMA_CONTRACT,
            record_type="contract",
        )


@dataclass(frozen=True)
class DecisionEffectV1:
    """Immutable record emitted when a decision's downstream effect is observed."""

    decision_id: str
    ci_passed: bool | None = None
    latency_ms: float | None = None
    token_cost_usd: float | None = None
    rework_reopen: bool = False
    behavioral_delta_score: float = 0.0
    claimed_state: str = "INVOKED"
    provenance: str = "live_execution"
    conversation_id: str = ""
    timestamp_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA_EFFECT
    record_type: str = "effect"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "record_type": self.record_type,
            "decision_id": self.decision_id,
            "ci_passed": self.ci_passed,
            "latency_ms": self.latency_ms,
            "token_cost_usd": self.token_cost_usd,
            "rework_reopen": self.rework_reopen,
            "behavioral_delta_score": self.behavioral_delta_score,
            "claimed_state": self.claimed_state,
            "provenance": self.provenance,
            "conversation_id": self.conversation_id,
            "timestamp_utc": self.timestamp_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DecisionEffectV1:
        decision_id = _clean_str(raw.get("decision_id"))
        if not decision_id:
            raise ValueError("decision_id must be non-empty")
        score = _optional_finite_float(raw.get("behavioral_delta_score"))
        return cls(
            decision_id=decision_id,
            ci_passed=_optional_bool(raw.get("ci_passed")),
            latency_ms=_optional_finite_float(raw.get("latency_ms")),
            token_cost_usd=_optional_finite_float(raw.get("token_cost_usd")),
            rework_reopen=bool(raw.get("rework_reopen", False)),
            behavioral_delta_score=round(max(-1.0, min(1.0, score if score is not None else 0.0)), 6),
            claimed_state=_clean_str(raw.get("claimed_state")) or "INVOKED",
            provenance=_clean_str(raw.get("provenance")) or "live_execution",
            conversation_id=_clean_str(raw.get("conversation_id")),
            timestamp_utc=_clean_str(raw.get("timestamp_utc")),
            metadata=_copy_metadata(raw.get("metadata")),
            schema_version=_clean_str(raw.get("schema_version")) or SCHEMA_EFFECT,
            record_type="effect",
        )


def _append_record(path: Path, payload: Mapping[str, Any]) -> None:
    line = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    with _WRITE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)


def record_decision_contract(
    *,
    decision_id: str,
    race_key: str = "",
    arm_id: str = "",
    producer_id: str = "",
    identified_consumer: str = "",
    activation_mechanism: str = "",
    default_on: bool = True,
    conversation_id: str = "",
    timestamp_utc: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    ops_dir: Path | str | None = None,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Append a ``DecisionContractV1`` record to the decision ledger and return its dict."""
    clean_id = _clean_str(decision_id)
    if not clean_id:
        raise ValueError("decision_id must be non-empty")

    record = DecisionContractV1(
        decision_id=clean_id,
        race_key=_clean_str(race_key),
        arm_id=_clean_str(arm_id),
        producer_id=_clean_str(producer_id),
        identified_consumer=_clean_str(identified_consumer),
        activation_mechanism=_clean_str(activation_mechanism),
        default_on=bool(default_on),
        conversation_id=_resolve_conversation_id(conversation_id, metadata),
        timestamp_utc=_clean_str(timestamp_utc) or _utc_now_iso(),
        metadata=_copy_metadata(metadata),
    )
    payload = record.to_dict()
    target = resolve_decision_ledger_path(ops_dir, ledger_path=ledger_path)
    _append_record(target, payload)
    return payload


def record_decision_effect(
    *,
    decision_id: str,
    ci_passed: bool | None = None,
    latency_ms: float | None = None,
    token_cost_usd: float | None = None,
    rework_reopen: bool = False,
    behavioral_delta_score: float | None = None,
    effective: bool | None = None,
    claimed_state: str = "INVOKED",
    provenance: str = "live_execution",
    conversation_id: str = "",
    timestamp_utc: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    ops_dir: Path | str | None = None,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Append a ``DecisionEffectV1`` record to the decision ledger and return its dict."""
    clean_id = _clean_str(decision_id)
    if not clean_id:
        raise ValueError("decision_id must be non-empty")

    lat = _optional_strict_finite_float(latency_ms, "latency_ms", non_negative=True)
    cost = _optional_strict_finite_float(token_cost_usd, "token_cost_usd", non_negative=True)
    parsed_score = _optional_strict_finite_float(behavioral_delta_score, "behavioral_delta_score")
    if parsed_score is None:
        final_score = compute_behavioral_delta_score(
            ci_passed=ci_passed,
            latency_ms=lat,
            token_cost_usd=cost,
            rework_reopen=bool(rework_reopen),
            effective=effective,
        )
    else:
        final_score = round(max(-1.0, min(1.0, parsed_score)), 6)

    record = DecisionEffectV1(
        decision_id=clean_id,
        ci_passed=ci_passed if isinstance(ci_passed, bool) else None,
        latency_ms=lat,
        token_cost_usd=cost,
        rework_reopen=bool(rework_reopen),
        behavioral_delta_score=final_score,
        claimed_state=_clean_str(claimed_state) or "INVOKED",
        provenance=_clean_str(provenance) or "live_execution",
        conversation_id=_resolve_conversation_id(conversation_id, metadata),
        timestamp_utc=_clean_str(timestamp_utc) or _utc_now_iso(),
        metadata=_copy_metadata(metadata),
    )
    payload = record.to_dict()
    target = resolve_decision_ledger_path(ops_dir, ledger_path=ledger_path)
    _append_record(target, payload)
    return payload


def _classify_record(raw: dict[str, Any]) -> str | None:
    record_type = _clean_str(raw.get("record_type")).lower()
    schema_version = _clean_str(raw.get("schema_version"))
    if record_type == "contract" or schema_version == SCHEMA_CONTRACT:
        if record_type and record_type != "contract":
            return None
        if schema_version and schema_version != SCHEMA_CONTRACT:
            return None
        return "contract"
    if record_type == "effect" or schema_version == SCHEMA_EFFECT:
        if record_type and record_type != "effect":
            return None
        if schema_version and schema_version != SCHEMA_EFFECT:
            return None
        return "effect"
    return None


def _build_joined_payload(target: Path, state: _LedgerCursorState) -> dict[str, Any]:
    joined: list[dict[str, Any]] = []
    pending_contracts: list[dict[str, Any]] = []
    for decision_id, contract in state.contracts_by_id.items():
        effect = state.latest_effect_by_id.get(decision_id)
        if effect is None:
            pending_contracts.append(contract)
            continue
        joined.append(
            {
                "decision_id": decision_id,
                "race_key": contract.get("race_key", ""),
                "arm_id": contract.get("arm_id", ""),
                "contract": contract,
                "effect": effect,
                "behavioral_delta_score": effect.get("behavioral_delta_score", 0.0),
                "timestamp_utc": effect.get("timestamp_utc") or contract.get("timestamp_utc") or "",
            }
        )

    orphaned_effects = [
        effect
        for decision_id, effect in state.latest_effect_by_id.items()
        if decision_id not in state.contracts_by_id
    ]

    return {
        "ledger_path": str(target),
        "total_lines": state.total_lines,
        "corrupt_lines": state.corrupt_lines,
        "contracts_count": len(state.contracts),
        "effects_count": len(state.effects),
        "joined_count": len(joined),
        "pending_contracts_count": len(pending_contracts),
        "orphaned_effects_count": len(orphaned_effects),
        "contracts": list(state.contracts),
        "effects": list(state.effects),
        "joined": joined,
        "pending_contracts": pending_contracts,
        "orphaned_effects": orphaned_effects,
    }


def _ingest_ledger_line(raw_line: str, state: _LedgerCursorState) -> None:
    stripped = raw_line.strip()
    if not stripped:
        return
    state.total_lines += 1
    try:
        raw = json.loads(stripped, parse_constant=_reject_json_constant)
    except ValueError:
        state.corrupt_lines += 1
        return
    if not isinstance(raw, dict):
        state.corrupt_lines += 1
        return
    decision_id = _clean_str(raw.get("decision_id"))
    if not decision_id:
        state.corrupt_lines += 1
        return
    kind = _classify_record(raw)
    if kind == "contract":
        try:
            normalized = DecisionContractV1.from_dict(raw).to_dict()
        except ValueError:
            state.corrupt_lines += 1
            return
        state.contracts.append(normalized)
        state.contracts_by_id[decision_id] = normalized
    elif kind == "effect":
        try:
            normalized = DecisionEffectV1.from_dict(raw).to_dict()
        except ValueError:
            state.corrupt_lines += 1
            return
        state.effects.append(normalized)
        state.latest_effect_by_id[decision_id] = normalized
    else:
        state.corrupt_lines += 1


def join_decision_ledger(
    ops_dir: Path | str | None = None,
    *,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Read and join ``DecisionContractV1`` and ``DecisionEffectV1`` records by ``decision_id``.

    Uses an O(1) incremental append-only cursor keyed by ``(inode, size, mtime_ns, offset)``
    so unchanged ledgers are served without re-reading the file and appended records are
    parsed incrementally. Truncation or file rotation resets the cursor cleanly.
    """
    target = resolve_decision_ledger_path(ops_dir, ledger_path=ledger_path)
    cache_key = str(target.resolve(strict=False))

    with _READ_LOCK:
        if not target.is_file():
            _LEDGER_CACHE.pop(cache_key, None)
            return _build_joined_payload(target, _LedgerCursorState())

        st = target.stat()
        inode = int(getattr(st, "st_ino", 0))
        size = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)

        state = _LEDGER_CACHE.get(cache_key)
        if (
            state is not None
            and state.joined_cache is not None
            and state.inode == inode
            and state.size == size
            and state.mtime_ns == mtime_ns
        ):
            state.last_read_mode = "cached"
            return dict(state.joined_cache)

        reset_needed = (
            state is None
            or state.inode != inode
            or size < state.offset
            or size < state.size
        )
        if reset_needed:
            state = _LedgerCursorState(inode=inode, size=size, mtime_ns=mtime_ns, offset=0)
            state.last_read_mode = "full"
            _LEDGER_CACHE[cache_key] = state
        else:
            state.last_read_mode = "incremental"

        with target.open("rb") as fh:
            fh.seek(state.offset)
            chunk = fh.read()

        if chunk:
            lines = chunk.splitlines(keepends=True)
            bytes_consumed = 0
            for raw_bytes in lines:
                if raw_bytes.endswith((b"\n", b"\r")):
                    bytes_consumed += len(raw_bytes)
                    _ingest_ledger_line(raw_bytes.decode("utf-8", errors="replace"), state)
                else:
                    # Leave incomplete trailing line un-advanced for next read; parse transiently
                    # only if file is not mid-write? Wait for newline so state stays exact.
                    pass
            state.offset += bytes_consumed

        state.inode = inode
        state.size = size
        state.mtime_ns = mtime_ns
        payload = _build_joined_payload(target, state)
        state.joined_cache = payload
        return dict(payload)


def evaluate_routing_ledger_policy(
    target_policy_prob: Any = None,
    *,
    reward_model: Any = None,
    estimator: str = "ips",
    clip_weight: float = 10.0,
    confidence_level: float = 0.95,
    ops_dir: Path | str | None = None,
    ledger_path: Path | str | None = None,
    strict: bool = False,
) -> Any:
    """Evaluate a target policy against propensity-logged rows in ``routing_ledger.jsonl``."""
    from fractalpus.routing.ips_policy_evaluator import (
        evaluate_doubly_robust_policy,
        evaluate_ips_policy,
        load_propensity_records,
    )

    target = resolve_routing_ledger_path(ops_dir, ledger_path=ledger_path)
    records = load_propensity_records(target, strict=strict)
    if estimator == "dr":
        return evaluate_doubly_robust_policy(
            records,
            target_policy_prob,
            reward_model,
            clip_weight=clip_weight,
            confidence_level=confidence_level,
        )
    return evaluate_ips_policy(
        records,
        target_policy_prob,
        clip_weight=clip_weight,
        confidence_level=confidence_level,
        estimator=estimator,
    )


__all__ = [
    "DECISION_LEDGER_FILENAME",
    "ROUTING_LEDGER_FILENAME",
    "SCHEMA_CONTRACT",
    "SCHEMA_EFFECT",
    "DecisionContractV1",
    "DecisionEffectV1",
    "compute_behavioral_delta_score",
    "evaluate_routing_ledger_policy",
    "join_decision_ledger",
    "record_decision_contract",
    "record_decision_effect",
    "record_routing_ledger_outcome",
    "resolve_decision_ledger_path",
    "resolve_routing_ledger_path",
]
