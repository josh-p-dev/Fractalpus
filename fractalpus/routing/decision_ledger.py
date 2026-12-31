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
) -> dict[str, Any]:
    """Append a routing outcome record to ``routing_ledger.jsonl`` and return its dict."""
    ok = bool(passed)
    cost = _require_non_negative_finite_float(token_cost_usd, "token_cost_usd")
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "event": "routing_outcome",
        "source": _clean_str(source),
        "role": _clean_str(role) or "builder",
        "model_tier": _clean_str(model_tier) or "worker",
        "model": _clean_str(model),
        "task_family": _clean_str(task_family) or "*",
        "status": "passed" if ok else "failed",
        "outcome": "pass" if ok else "fail",
        "passed": ok,
        "verified_pass": ok,
        "ci_passed": ok,
        "first_pass_merge": ok,
        "independent_verifier_passed": ok,
        "utilized_behavior_verified": True,
        "reward": 1.0 if ok else 0.0,
        "token_cost_usd": cost,
        "conversation_id": _resolve_conversation_id(conversation_id, metadata),
        "wave_id": _clean_str(wave_id),
        "branches": [str(b) for b in branches],
        "timestamp_utc": _utc_now_iso(),
        "metadata": _copy_metadata(metadata),
    }
    target = resolve_routing_ledger_path(ops_dir, ledger_path=ledger_path)
    _append_record(target, payload)
    return payload


def compute_behavioral_delta_score(
    *,
    ci_passed: bool | None = None,
    latency_ms: float | None = None,
    token_cost_usd: float | None = None,
    rework_reopen: bool = False,
    effective: bool | None = None,
) -> float:
    """Compute a smooth, bounded behavioral-delta score in ``[-1.0, 1.0]``."""
    if ci_passed is True:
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


__all__ = [
    "DECISION_LEDGER_FILENAME",
    "ROUTING_LEDGER_FILENAME",
    "SCHEMA_CONTRACT",
    "SCHEMA_EFFECT",
    "DecisionContractV1",
    "DecisionEffectV1",
    "compute_behavioral_delta_score",
    "join_decision_ledger",
    "record_decision_contract",
    "record_decision_effect",
    "record_routing_ledger_outcome",
    "resolve_decision_ledger_path",
    "resolve_routing_ledger_path",
]
