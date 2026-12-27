"""Letta-style sleep-time briefing pre-computation and FadeMem adaptive scar decay.

Implements:
- ``SleepBriefingStore``: pre-compiles compact UTF-8 domain briefings
  (``S(c) -> c'``, default ``<= 1536`` bytes, hard ceiling ``4096`` bytes)
  with strict public-text privacy enforcement (zero secret/local-path/``.ops/``
  leakage) and honest Jev provenance receipts (``jev-1.16.0``).
- ``FadeMemScarManager``: Ebbinghaus adaptive retention decay
  (``exp(-dt / stability)``), reinforcement stability scaling, byte-budget
  selection that retains 100% of active P0/P1 invariants while archiving
  resolved zombie and retention-expired stale scars without deleting
  append-only ``DecisionContractV1`` / ``DecisionEffectV1`` audit history,
  and changed-file glob flagging for offline-queued re-verification.

When ``ops_dir=None``, both stores operate purely in memory with zero
filesystem writes or directory creation.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from types import MappingProxyType
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID, estimate_hosted_jev_cost_usd
from fractalpus.rsi._io import suppress_rsi_telemetry
from fractalpus.stigmergic_board.privacy import LeakageError, sanitize_public_text

SCHEMA_VERSION: str = "1.0"
DEFAULT_BRIEFING_MAX_BYTES: int = 1536
MAX_BRIEFING_MAX_BYTES: int = 4096
DEFAULT_STABILITY_SECONDS: float = 86400.0
REINFORCEMENT_FACTOR: float = 1.8
DEFAULT_RETENTION_THRESHOLD: float = 0.2
VALID_PRIORITIES: tuple[str, ...] = ("P0", "P1", "P2", "P3")

_MIN_STORE_MAX_BYTES: int = 128
_ORGAN_ID: str = "fractalpus.context_membrane.sleep_briefing_fademem"
_PRIORITY_WEIGHTS: Mapping[str, float] = MappingProxyType(
    {
        "P0": 10.0,
        "P1": 5.0,
        "P2": 2.0,
        "P3": 1.0,
    }
)
_PROTECTED_PRIORITIES: frozenset[str] = frozenset({"P0", "P1"})
_SLUG_SAFE_RE = re.compile(r"[^a-z0-9_-]+")
_MULTI_SLASH_RE = re.compile(r"/+")
_OPS_LEAK_RE = re.compile(r"(?:^|[\s\"'`(/\\])\.ops(?=$|[\s\"'`)/\\,;:.!?])", re.IGNORECASE)

__all__ = [
    "DEFAULT_BRIEFING_MAX_BYTES",
    "DEFAULT_RETENTION_THRESHOLD",
    "DEFAULT_STABILITY_SECONDS",
    "MAX_BRIEFING_MAX_BYTES",
    "REINFORCEMENT_FACTOR",
    "SCHEMA_VERSION",
    "VALID_PRIORITIES",
    "AdaptiveScar",
    "DomainBriefingPack",
    "FadeMemScarManager",
    "FadeMemSelection",
    "JevProvenanceReceipt",
    "SleepBriefingStore",
]


def _validate_int_range(
    name: str,
    value: Any,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value}")
    return value


def _validate_finite_float(
    name: str,
    value: Any,
    *,
    min_value: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {type(value).__name__}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if strictly_positive and fval <= 0.0:
        raise ValueError(f"{name} must be > 0, got {fval}")
    if min_value is not None and fval < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {fval}")
    return fval


def _resolve_now(now: float | None) -> float:
    if now is None:
        return time.time()
    return _validate_finite_float("now", now)


def _sanitize_strict(
    value: str,
    field_name: str,
    *,
    suppress_telemetry: bool = True,
) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be str, got {type(value).__name__}")
    if suppress_telemetry:
        with suppress_rsi_telemetry():
            cleaned = sanitize_public_text(value, strict=True)
    else:
        cleaned = sanitize_public_text(value, strict=True)
    lowered = cleaned.lower()
    if ".ops/" in lowered or ".ops\\" in lowered or _OPS_LEAK_RE.search(cleaned):
        raise LeakageError(f"Leakage detected in {field_name}: internal .ops path reference")
    return cleaned


def _normalize_domain(domain: str, *, suppress_telemetry: bool = True) -> str:
    cleaned = _sanitize_strict(
        domain, "domain", suppress_telemetry=suppress_telemetry
    ).strip().lower()
    if not cleaned:
        raise ValueError("domain must be a non-empty string")
    return cleaned


def _domain_slug(norm_domain: str) -> str:
    base = _SLUG_SAFE_RE.sub("-", norm_domain).strip("-") or "domain"
    digest = hashlib.sha256(norm_domain.encode("utf-8")).hexdigest()[:8]
    return f"{base[:48]}-{digest}"


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    if max_bytes >= 6:
        cut = encoded[: max_bytes - 3].decode("utf-8", errors="ignore").rstrip()
        if cut:
            candidate = f"{cut}..."
            if len(candidate.encode("utf-8")) <= max_bytes:
                return candidate
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze_value(item) for item in value)
    return value


def _thaw_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _thaw_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw_value(item) for item in value]
    if isinstance(value, list):
        return [_thaw_value(item) for item in value]
    return value


def _normalize_rel_path(path: str) -> str:
    norm = path.replace("\\", "/").strip()
    norm = _MULTI_SLASH_RE.sub("/", norm)
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    norm = _normalize_rel_path(pattern)
    parts: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        ch = norm[i]
        if ch == "*":
            if i + 1 < n and norm[i + 1] == "*":
                if i + 2 < n and norm[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                    continue
                parts.append(".*")
                i += 2
                continue
            parts.append("[^/]*")
            i += 1
            continue
        if ch == "?":
            parts.append("[^/]")
            i += 1
            continue
        if ch == "[":
            end = norm.find("]", i + 1)
            if end != -1:
                body = norm[i + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                parts.append(f"[{body}]")
                i = end + 1
                continue
        parts.append(re.escape(ch))
        i += 1
    parts.append("$")
    return re.compile("".join(parts))


def _glob_matches(pattern: str, rel_path: str) -> bool:
    norm_path = _normalize_rel_path(rel_path)
    if not norm_path:
        return False
    return _glob_to_regex(pattern).match(norm_path) is not None


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    encoded = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    try:
        with tmp_path.open("w", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _build_audit_contract(scar_id: str, mechanism: str) -> Mapping[str, Any]:
    return _freeze_value(
        {
            "schema_version": "DecisionContractV1",
            "producer_id": _ORGAN_ID,
            "identified_consumer": _ORGAN_ID,
            "activation_mechanism": mechanism,
            "default_on": True,
            "scar_id": scar_id,
        }
    )


def _build_audit_effect(
    scar_id: str,
    *,
    claimed_state: str = "EFFECTIVE",
    behavioral_delta: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    delta = dict(behavioral_delta) if behavioral_delta is not None else {"changed": True, "scar_id": scar_id}
    return _freeze_value(
        {
            "schema_version": "DecisionEffectV1",
            "producer_id": _ORGAN_ID,
            "claimed_state": claimed_state,
            "provenance": "live_execution",
            "crash_count": 0,
            "behavioral_delta": delta,
        }
    )


@dataclass(frozen=True)
class JevProvenanceReceipt:
    """Honest provenance record for briefing compilation and scar re-checks."""

    model: str = HOSTED_JEV_MODEL_ID
    mode: str = "deterministic_offline"
    live_verified: bool = False
    receipt_id: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("model must be a non-empty string")
        if not isinstance(self.mode, str) or not self.mode.strip():
            raise ValueError("mode must be a non-empty string")
        if not isinstance(self.live_verified, bool):
            raise ValueError("live_verified must be a bool")
        if self.receipt_id is not None and not isinstance(self.receipt_id, str):
            raise ValueError("receipt_id must be a string or None")
        if self.live_verified:
            if not self.receipt_id or not self.receipt_id.strip():
                raise ValueError("live_verified=True requires a non-empty receipt_id")
            if self.mode != "hosted_jev":
                raise ValueError(
                    f"live_verified=True requires mode='hosted_jev', got {self.mode!r}"
                )
        _validate_int_range("input_tokens", self.input_tokens, min_value=0)
        _validate_int_range("output_tokens", self.output_tokens, min_value=0)
        cost = _validate_finite_float(
            "estimated_cost_usd", self.estimated_cost_usd, min_value=0.0
        )
        object.__setattr__(self, "estimated_cost_usd", cost)

    def compute_estimated_cost_usd(self) -> float:
        """Estimate hosted Jev cost from token counts using canonical ledger rates."""
        if self.mode != "hosted_jev":
            return 0.0
        est = estimate_hosted_jev_cost_usd(self.input_tokens, self.output_tokens)
        return 0.0 if est is None else float(est)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "mode": self.mode,
            "live_verified": self.live_verified,
            "receipt_id": self.receipt_id,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> JevProvenanceReceipt:
        return cls(
            model=str(data.get("model", HOSTED_JEV_MODEL_ID)),
            mode=str(data.get("mode", "deterministic_offline")),
            live_verified=bool(data.get("live_verified", False)),
            receipt_id=data.get("receipt_id"),
            input_tokens=int(data.get("input_tokens", 0)),
            output_tokens=int(data.get("output_tokens", 0)),
            estimated_cost_usd=float(data.get("estimated_cost_usd", 0.0)),
        )


@dataclass(frozen=True)
class DomainBriefingPack:
    """Compiled compact UTF-8 domain briefing pack (``S(c) -> c'``)."""

    domain: str
    content: str
    byte_size: int
    max_bytes: int
    content_sha256: str
    compiled_at: float
    included_scar_ids: tuple[str, ...]
    invariants: tuple[str, ...]
    jev_receipt: JevProvenanceReceipt

    def __post_init__(self) -> None:
        if not isinstance(self.domain, str) or not self.domain.strip():
            raise ValueError("domain must be a non-empty string")
        if not isinstance(self.content, str):
            raise ValueError("content must be a string")
        _validate_int_range("max_bytes", self.max_bytes, min_value=1, max_value=MAX_BRIEFING_MAX_BYTES)
        _validate_int_range("byte_size", self.byte_size, min_value=0)
        encoded = self.content.encode("utf-8")
        actual_bytes = len(encoded)
        if self.byte_size != actual_bytes:
            raise ValueError(
                f"byte_size mismatch: declared {self.byte_size}, actual UTF-8 length {actual_bytes}"
            )
        if actual_bytes > self.max_bytes:
            raise ValueError(
                f"content exceeds max_bytes budget ({actual_bytes} > {self.max_bytes})"
            )
        expected_sha = hashlib.sha256(encoded).hexdigest()
        if not isinstance(self.content_sha256, str) or self.content_sha256 != expected_sha:
            raise ValueError("content_sha256 does not match SHA-256 of UTF-8 content")
        compiled = _validate_finite_float("compiled_at", self.compiled_at)
        object.__setattr__(self, "compiled_at", compiled)
        if not isinstance(self.included_scar_ids, tuple) or not all(
            isinstance(item, str) for item in self.included_scar_ids
        ):
            raise ValueError("included_scar_ids must be a tuple of strings")
        if not isinstance(self.invariants, tuple) or not all(
            isinstance(item, str) for item in self.invariants
        ):
            raise ValueError("invariants must be a tuple of strings")
        if not isinstance(self.jev_receipt, JevProvenanceReceipt):
            raise ValueError("jev_receipt must be a JevProvenanceReceipt instance")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "domain": self.domain,
            "content": self.content,
            "byte_size": self.byte_size,
            "max_bytes": self.max_bytes,
            "content_sha256": self.content_sha256,
            "compiled_at": self.compiled_at,
            "included_scar_ids": list(self.included_scar_ids),
            "invariants": list(self.invariants),
            "jev_receipt": self.jev_receipt.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DomainBriefingPack:
        raw_receipt = data.get("jev_receipt")
        if isinstance(raw_receipt, JevProvenanceReceipt):
            receipt = raw_receipt
        elif isinstance(raw_receipt, Mapping):
            receipt = JevProvenanceReceipt.from_dict(raw_receipt)
        else:
            receipt = JevProvenanceReceipt()
        return cls(
            domain=str(data["domain"]),
            content=str(data["content"]),
            byte_size=int(data["byte_size"]),
            max_bytes=int(data["max_bytes"]),
            content_sha256=str(data["content_sha256"]),
            compiled_at=float(data["compiled_at"]),
            included_scar_ids=tuple(str(x) for x in data.get("included_scar_ids", ())),
            invariants=tuple(str(x) for x in data.get("invariants", ())),
            jev_receipt=receipt,
        )


@dataclass(frozen=True)
class AdaptiveScar:
    """Immutable lesson scar governed by FadeMem Ebbinghaus decay."""

    scar_id: str
    summary: str
    file_glob: str
    priority: str = "P2"
    stability: float = DEFAULT_STABILITY_SECONDS
    hit_count: int = 0
    byte_size: int = 0
    created_at: float = 0.0
    last_accessed_ts: float = 0.0
    resolved: bool = False
    resolved_at: float | None = None
    needs_recheck: bool = False
    recheck_reason: str | None = None
    recheck_changed_files: tuple[str, ...] = ()
    domain: str = "general"
    audit_contract: Mapping[str, Any] = field(default_factory=dict)
    audit_effect: Mapping[str, Any] = field(default_factory=dict)
    _timestamps_explicit: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.scar_id, str) or not self.scar_id.strip():
            raise ValueError("scar_id must be a non-empty string")
        if not isinstance(self.summary, str) or not self.summary.strip():
            raise ValueError("summary must be a non-empty string")
        if not isinstance(self.file_glob, str) or not self.file_glob.strip():
            raise ValueError("file_glob must be a non-empty string")
        if not isinstance(self.domain, str) or not self.domain.strip():
            raise ValueError("domain must be a non-empty string")
        if self.priority not in VALID_PRIORITIES:
            raise ValueError(
                f"priority must be one of {VALID_PRIORITIES}, got {self.priority!r}"
            )
        stability = _validate_finite_float("stability", self.stability, strictly_positive=True)
        _validate_int_range("hit_count", self.hit_count, min_value=0)
        _validate_int_range("byte_size", self.byte_size, min_value=0)
        created_at = _validate_finite_float("created_at", self.created_at)
        last_accessed_ts = _validate_finite_float("last_accessed_ts", self.last_accessed_ts)
        if not isinstance(self.resolved, bool):
            raise ValueError("resolved must be a bool")
        resolved_at = (
            None
            if self.resolved_at is None
            else _validate_finite_float("resolved_at", self.resolved_at)
        )
        if not isinstance(self.needs_recheck, bool):
            raise ValueError("needs_recheck must be a bool")
        if self.recheck_reason is not None and not isinstance(self.recheck_reason, str):
            raise ValueError("recheck_reason must be a string or None")
        if not isinstance(self.recheck_changed_files, tuple) or not all(
            isinstance(item, str) for item in self.recheck_changed_files
        ):
            raise ValueError("recheck_changed_files must be a tuple of strings")
        if not isinstance(self.audit_contract, Mapping):
            raise ValueError("audit_contract must be a mapping")
        if not isinstance(self.audit_effect, Mapping):
            raise ValueError("audit_effect must be a mapping")

        object.__setattr__(self, "stability", stability)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "last_accessed_ts", last_accessed_ts)
        object.__setattr__(self, "resolved_at", resolved_at)
        object.__setattr__(self, "audit_contract", _freeze_value(self.audit_contract))
        object.__setattr__(self, "audit_effect", _freeze_value(self.audit_effect))

    @classmethod
    def create(
        cls,
        *,
        scar_id: str,
        summary: str,
        file_glob: str,
        priority: str = "P2",
        stability: float = DEFAULT_STABILITY_SECONDS,
        hit_count: int = 0,
        byte_size: int | None = None,
        now: float | None = None,
        resolved: bool = False,
        domain: str = "general",
    ) -> AdaptiveScar:
        """Create a sanitized, audited ``AdaptiveScar`` instance."""
        clean_id = _sanitize_strict(scar_id, "scar_id").strip()
        clean_summary = _sanitize_strict(summary, "summary").strip()
        clean_glob = _sanitize_strict(file_glob, "file_glob").strip()
        clean_domain = _normalize_domain(domain)
        ts = _resolve_now(now)
        if byte_size is None:
            computed_bytes = max(1, len(clean_summary.encode("utf-8")))
        else:
            validated_bytes = _validate_int_range("byte_size", byte_size, min_value=0)
            computed_bytes = (
                max(1, len(clean_summary.encode("utf-8")))
                if validated_bytes == 0
                else validated_bytes
            )
        contract = _build_audit_contract(
            clean_id,
            "fractalpus/context_membrane/sleep_briefing_fademem.py:AdaptiveScar.create",
        )
        effect = _build_audit_effect(
            clean_id,
            claimed_state="EFFECTIVE",
            behavioral_delta={
                "changed": True,
                "action": "create",
                "scar_id": clean_id,
                "priority": priority,
                "domain": clean_domain,
                "resolved": bool(resolved),
            },
        )
        return cls(
            scar_id=clean_id,
            summary=clean_summary,
            file_glob=clean_glob,
            priority=priority,
            stability=stability,
            hit_count=hit_count,
            byte_size=computed_bytes,
            created_at=ts,
            last_accessed_ts=ts,
            resolved=bool(resolved),
            resolved_at=ts if resolved else None,
            domain=clean_domain,
            audit_contract=contract,
            audit_effect=effect,
            _timestamps_explicit=True,
        )

    def retention(self, now: float) -> float:
        """Compute Ebbinghaus retention ``exp(-max(0, now - last_accessed_ts) / stability)``."""
        elapsed = max(0.0, _validate_finite_float("now", now) - self.last_accessed_ts)
        return math.exp(-elapsed / self.stability)

    def is_protected_invariant(self) -> bool:
        """Return True iff the scar is an active (unresolved) P0 or P1 invariant."""
        return (not self.resolved) and self.priority in _PROTECTED_PRIORITIES

    def net_value_per_byte(
        self,
        now: float,
        *,
        resolved_penalty: float = 0.05,
    ) -> float:
        """Score retention-weighted importance per UTF-8 byte for budget packing."""
        penalty_factor = _validate_finite_float(
            "resolved_penalty", resolved_penalty, min_value=0.0
        )
        weight = _PRIORITY_WEIGHTS[self.priority]
        denom = max(1, self.byte_size or len(self.summary.encode("utf-8")))
        penalty = penalty_factor if self.resolved else 1.0
        return (
            self.retention(now)
            * weight
            * (1.0 + math.log1p(self.hit_count))
            * penalty
        ) / denom

    def reinforce(
        self,
        *,
        now: float | None = None,
        factor: float = REINFORCEMENT_FACTOR,
    ) -> AdaptiveScar:
        """Return a new scar with incremented hit count and scaled Ebbinghaus stability."""
        mult = _validate_finite_float("factor", factor, strictly_positive=True)
        ts = _resolve_now(now)
        new_hits = self.hit_count + 1
        new_stability = self.stability * mult
        effect = _build_audit_effect(
            self.scar_id,
            claimed_state="EFFECTIVE",
            behavioral_delta={
                "changed": True,
                "action": "reinforce",
                "scar_id": self.scar_id,
                "hit_count_before": self.hit_count,
                "hit_count_after": new_hits,
                "stability_before": self.stability,
                "stability_after": new_stability,
            },
        )
        return replace(
            self,
            hit_count=new_hits,
            stability=new_stability,
            last_accessed_ts=max(self.last_accessed_ts, ts),
            audit_effect=effect,
            _timestamps_explicit=True,
        )

    def mark_resolved(self, *, now: float | None = None) -> AdaptiveScar:
        """Return a new scar marked resolved at ``now`` (idempotent if already resolved)."""
        if self.resolved:
            return self
        ts = _resolve_now(now)
        effect = _build_audit_effect(
            self.scar_id,
            claimed_state="EFFECTIVE",
            behavioral_delta={
                "changed": True,
                "action": "resolve",
                "scar_id": self.scar_id,
                "resolved_at": ts,
            },
        )
        return replace(
            self,
            resolved=True,
            resolved_at=ts,
            last_accessed_ts=max(self.last_accessed_ts, ts),
            audit_effect=effect,
            _timestamps_explicit=True,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "scar_id": self.scar_id,
            "summary": self.summary,
            "file_glob": self.file_glob,
            "priority": self.priority,
            "stability": self.stability,
            "hit_count": self.hit_count,
            "byte_size": self.byte_size,
            "created_at": self.created_at,
            "last_accessed_ts": self.last_accessed_ts,
            "resolved": self.resolved,
            "resolved_at": self.resolved_at,
            "needs_recheck": self.needs_recheck,
            "recheck_reason": self.recheck_reason,
            "recheck_changed_files": list(self.recheck_changed_files),
            "domain": self.domain,
            "audit_contract": _thaw_value(self.audit_contract),
            "audit_effect": _thaw_value(self.audit_effect),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AdaptiveScar:
        raw_contract = data.get("audit_contract")
        raw_effect = data.get("audit_effect")
        return cls(
            scar_id=str(data["scar_id"]),
            summary=str(data["summary"]),
            file_glob=str(data["file_glob"]),
            priority=str(data.get("priority", "P2")),
            stability=float(data.get("stability", DEFAULT_STABILITY_SECONDS)),
            hit_count=int(data.get("hit_count", 0)),
            byte_size=int(data.get("byte_size", 0)),
            created_at=float(data.get("created_at", 0.0)),
            last_accessed_ts=float(data.get("last_accessed_ts", 0.0)),
            resolved=bool(data.get("resolved", False)),
            resolved_at=(
                None if data.get("resolved_at") is None else float(data["resolved_at"])
            ),
            needs_recheck=bool(data.get("needs_recheck", False)),
            recheck_reason=data.get("recheck_reason"),
            recheck_changed_files=tuple(
                str(item) for item in data.get("recheck_changed_files", ())
            ),
            domain=str(data.get("domain", "general")),
            audit_contract=raw_contract if isinstance(raw_contract, Mapping) else {},
            audit_effect=raw_effect if isinstance(raw_effect, Mapping) else {},
            _timestamps_explicit=("created_at" in data or "last_accessed_ts" in data),
        )


@dataclass(frozen=True)
class FadeMemSelection:
    """Result of budget-bounded FadeMem scar selection."""

    active: tuple[AdaptiveScar, ...]
    archived: tuple[AdaptiveScar, ...]
    total_bytes: int
    byte_budget: int
    audit_log_count: int
    protected_retained_count: int
    stale_archived_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "active": [scar.to_dict() for scar in self.active],
            "archived": [scar.to_dict() for scar in self.archived],
            "total_bytes": self.total_bytes,
            "byte_budget": self.byte_budget,
            "audit_log_count": self.audit_log_count,
            "protected_retained_count": self.protected_retained_count,
            "stale_archived_count": self.stale_archived_count,
        }


def _effective_scar_bytes(scar: AdaptiveScar) -> int:
    if scar.byte_size > 0:
        return scar.byte_size
    return max(1, len(scar.summary.encode("utf-8")))


class SleepBriefingStore:
    """O(1) cached store for sleep-time pre-computed domain briefing packs."""

    def __init__(
        self,
        *,
        ops_dir: Path | str | None = None,
        max_bytes: int = DEFAULT_BRIEFING_MAX_BYTES,
    ) -> None:
        _validate_int_range(
            "max_bytes",
            max_bytes,
            min_value=_MIN_STORE_MAX_BYTES,
            max_value=MAX_BRIEFING_MAX_BYTES,
        )
        self.ops_dir: Path | None = Path(ops_dir) if ops_dir is not None else None
        self.max_bytes: int = max_bytes
        self._cache: dict[str, DomainBriefingPack] = {}
        self._lock = threading.RLock()

    def _pack_path(self, norm_domain: str) -> Path:
        assert self.ops_dir is not None
        return self.ops_dir / "sleep_briefings" / f"{_domain_slug(norm_domain)}.json"

    def compile_domain(
        self,
        domain: str,
        *,
        invariants: Sequence[str] = (),
        scars: Sequence[AdaptiveScar] = (),
        notes: Sequence[str] = (),
        max_bytes: int | None = None,
        now: float | None = None,
        jev_receipt: JevProvenanceReceipt | None = None,
        persist: bool = True,
    ) -> DomainBriefingPack:
        """Compile, cache, and optionally persist a bounded UTF-8 briefing pack."""
        suppress = self.ops_dir is None
        norm_domain = _normalize_domain(domain, suppress_telemetry=suppress)
        effective_max = self.max_bytes if max_bytes is None else max_bytes
        _validate_int_range(
            "max_bytes",
            effective_max,
            min_value=_MIN_STORE_MAX_BYTES,
            max_value=MAX_BRIEFING_MAX_BYTES,
        )
        ts = _resolve_now(now)
        receipt = JevProvenanceReceipt() if jev_receipt is None else jev_receipt
        if not isinstance(receipt, JevProvenanceReceipt):
            raise TypeError("jev_receipt must be a JevProvenanceReceipt or None")

        clean_invariants: list[str] = []
        seen_invariants: set[str] = set()
        for raw_inv in invariants:
            cleaned = _sanitize_strict(
                raw_inv, "invariant", suppress_telemetry=suppress
            ).strip()
            if cleaned and cleaned not in seen_invariants:
                seen_invariants.add(cleaned)
                clean_invariants.append(cleaned)

        clean_notes: list[str] = []
        for raw_note in notes:
            cleaned = _sanitize_strict(
                raw_note, "note", suppress_telemetry=suppress
            ).strip()
            if cleaned:
                clean_notes.append(cleaned)

        sanitized_scars: list[AdaptiveScar] = []
        for scar in scars:
            _sanitize_strict(scar.scar_id, "scar.scar_id", suppress_telemetry=suppress)
            _sanitize_strict(scar.summary, "scar.summary", suppress_telemetry=suppress)
            _sanitize_strict(scar.file_glob, "scar.file_glob", suppress_telemetry=suppress)
            _sanitize_strict(scar.domain, "scar.domain", suppress_telemetry=suppress)
            sanitized_scars.append(scar)

        ordered_scars = sorted(
            sanitized_scars,
            key=lambda s: (
                0 if s.is_protected_invariant() else 1,
                1 if s.resolved else 0,
                -_PRIORITY_WEIGHTS[s.priority],
                -s.net_value_per_byte(ts),
                s.scar_id,
            ),
        )

        header = f"[BRIEFING:{norm_domain}]"
        lines: list[str] = [_truncate_utf8_bytes(header, effective_max)]
        used_bytes = len(lines[0].encode("utf-8"))
        included_scar_ids: list[str] = []
        included_invariants: list[str] = []

        def _try_append_line(line: str) -> bool:
            nonlocal used_bytes
            candidate = line if not lines else f"\n{line}"
            byte_len = len(candidate.encode("utf-8"))
            if used_bytes + byte_len <= effective_max:
                lines.append(line)
                used_bytes += byte_len
                return True
            remaining = effective_max - used_bytes - (1 if lines else 0)
            if remaining >= 12:
                truncated = _truncate_utf8_bytes(line, remaining)
                if truncated:
                    add_bytes = len((f"\n{truncated}" if lines else truncated).encode("utf-8"))
                    if used_bytes + add_bytes <= effective_max:
                        lines.append(truncated)
                        used_bytes += add_bytes
                        return True
            return False

        if clean_invariants:
            for inv in clean_invariants:
                if _try_append_line(f"! {inv}"):
                    included_invariants.append(inv)
                else:
                    break

        if ordered_scars:
            for scar in ordered_scars:
                tag = f"[{scar.priority}]"
                if scar.resolved:
                    tag = f"[{scar.priority}:RES]"
                elif scar.needs_recheck:
                    tag = f"[{scar.priority}:CHK]"
                entry = f"- {tag} {scar.scar_id}: {scar.summary}"
                if _try_append_line(entry):
                    included_scar_ids.append(scar.scar_id)
                elif scar.is_protected_invariant():
                    continue
                else:
                    break

        if clean_notes:
            for note in clean_notes:
                if not _try_append_line(f"* {note}"):
                    break

        content = "\n".join(lines)
        encoded = content.encode("utf-8")
        if len(encoded) > effective_max:
            content = _truncate_utf8_bytes(content, effective_max)
            encoded = content.encode("utf-8")

        pack = DomainBriefingPack(
            domain=norm_domain,
            content=content,
            byte_size=len(encoded),
            max_bytes=effective_max,
            content_sha256=hashlib.sha256(encoded).hexdigest(),
            compiled_at=ts,
            included_scar_ids=tuple(included_scar_ids),
            invariants=tuple(included_invariants),
            jev_receipt=receipt,
        )

        with self._lock:
            self._cache[norm_domain] = pack
            if persist and self.ops_dir is not None:
                _atomic_write_json(self._pack_path(norm_domain), pack.to_dict())
        return pack

    def get(self, domain: str) -> DomainBriefingPack | None:
        """Return a cached briefing pack in O(1), falling back to disk if ``ops_dir`` is set."""
        norm_domain = _normalize_domain(domain, suppress_telemetry=(self.ops_dir is None))
        with self._lock:
            cached = self._cache.get(norm_domain)
            if cached is not None:
                return cached
            if self.ops_dir is None:
                return None
            pack_path = self._pack_path(norm_domain)
            if not pack_path.is_file():
                return None
            raw = json.loads(pack_path.read_text(encoding="utf-8"))
            pack = DomainBriefingPack.from_dict(raw)
            self._cache[norm_domain] = pack
            return pack

    def compile_all(
        self,
        specs: Mapping[str, Mapping[str, Any]],
        *,
        now: float | None = None,
        persist: bool = True,
    ) -> dict[str, DomainBriefingPack]:
        """Compile multiple domain briefing packs from a domain-keyed spec mapping."""
        results: dict[str, DomainBriefingPack] = {}
        for domain, spec in specs.items():
            pack = self.compile_domain(
                domain,
                invariants=spec.get("invariants", ()),
                scars=spec.get("scars", ()),
                notes=spec.get("notes", ()),
                max_bytes=spec.get("max_bytes"),
                now=now,
                jev_receipt=spec.get("jev_receipt"),
                persist=persist,
            )
            results[pack.domain] = pack
        return results

    def precompute_from_scars(
        self,
        scars: Sequence[AdaptiveScar],
        *,
        domain_fn: Callable[[AdaptiveScar], str] | None = None,
        now: float | None = None,
        persist: bool = True,
    ) -> dict[str, DomainBriefingPack]:
        """Group scars by domain and compile one briefing pack per domain."""
        suppress = self.ops_dir is None
        grouped: dict[str, list[AdaptiveScar]] = {}
        for scar in scars:
            raw_domain = domain_fn(scar) if domain_fn is not None else scar.domain
            norm_domain = _normalize_domain(raw_domain, suppress_telemetry=suppress)
            grouped.setdefault(norm_domain, []).append(scar)
        results: dict[str, DomainBriefingPack] = {}
        for norm_domain, group in grouped.items():
            results[norm_domain] = self.compile_domain(
                norm_domain,
                scars=group,
                now=now,
                persist=persist,
            )
        return results


class FadeMemScarManager:
    """Adaptive Ebbinghaus scar lifecycle manager with append-only audit retention."""

    def __init__(
        self,
        *,
        ops_dir: Path | str | None = None,
        retention_threshold: float = DEFAULT_RETENTION_THRESHOLD,
    ) -> None:
        threshold = _validate_finite_float(
            "retention_threshold", retention_threshold, min_value=0.0
        )
        if threshold > 1.0:
            raise ValueError(f"retention_threshold must be <= 1.0, got {threshold}")
        self.ops_dir: Path | None = Path(ops_dir) if ops_dir is not None else None
        self.retention_threshold: float = threshold
        self._active: dict[str, AdaptiveScar] = {}
        self._archived: dict[str, AdaptiveScar] = {}
        self._audit_log: list[dict[str, Any]] = []
        self._lock = threading.RLock()

    def _audit_log_path(self) -> Path:
        assert self.ops_dir is not None
        return self.ops_dir / "fademem" / "audit_log.jsonl"

    def _persist_audit_entries(
        self, entries: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """Serialize and durably persist audit entries before mutating in-memory state."""
        thawed_entries = [_thaw_value(entry) for entry in entries]
        if not thawed_entries:
            return []
        serialized_lines = [
            json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n"
            for entry in thawed_entries
        ]
        if self.ops_dir is not None:
            log_path = self._audit_log_path()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.writelines(serialized_lines)
                fh.flush()
                os.fsync(fh.fileno())
        return thawed_entries

    def add(self, scar: AdaptiveScar, *, now: float | None = None) -> AdaptiveScar:
        """Register a scar in the active pool and record its audit entry."""
        suppress = self.ops_dir is None
        _sanitize_strict(scar.scar_id, "scar.scar_id", suppress_telemetry=suppress)
        _sanitize_strict(scar.summary, "scar.summary", suppress_telemetry=suppress)
        _sanitize_strict(scar.file_glob, "scar.file_glob", suppress_telemetry=suppress)
        _sanitize_strict(scar.domain, "scar.domain", suppress_telemetry=suppress)

        ts = _resolve_now(now)
        stored = scar
        if (
            now is not None
            and not scar._timestamps_explicit
            and scar.created_at == 0.0
            and scar.last_accessed_ts == 0.0
        ):
            stored = replace(
                scar,
                created_at=ts,
                last_accessed_ts=ts,
                _timestamps_explicit=True,
            )
        if not stored.audit_contract:
            stored = replace(
                stored,
                audit_contract=_build_audit_contract(
                    stored.scar_id,
                    "fractalpus/context_membrane/sleep_briefing_fademem.py:FadeMemScarManager.add",
                ),
            )
        if not stored.audit_effect:
            stored = replace(
                stored,
                audit_effect=_build_audit_effect(
                    stored.scar_id,
                    claimed_state="EFFECTIVE",
                    behavioral_delta={
                        "changed": True,
                        "action": "add",
                        "scar_id": stored.scar_id,
                        "priority": stored.priority,
                        "domain": stored.domain,
                    },
                ),
            )

        audit_entry = {
            "schema_version": SCHEMA_VERSION,
            "event": "scar_added",
            "scar_id": stored.scar_id,
            "domain": stored.domain,
            "priority": stored.priority,
            "timestamp": ts,
            "audit_contract": stored.audit_contract,
            "audit_effect": stored.audit_effect,
        }
        with self._lock:
            persisted = self._persist_audit_entries((audit_entry,))
            self._archived.pop(stored.scar_id, None)
            self._active[stored.scar_id] = stored
            self._audit_log.extend(persisted)
        return stored

    def reinforce(
        self,
        scar_id: str,
        *,
        now: float | None = None,
        factor: float = REINFORCEMENT_FACTOR,
    ) -> AdaptiveScar:
        """Reinforce an active scar, boosting its hit count and Ebbinghaus stability."""
        ts = _resolve_now(now)
        with self._lock:
            current = self._active[scar_id]
            updated = current.reinforce(now=ts, factor=factor)
            audit_entry = {
                "schema_version": SCHEMA_VERSION,
                "event": "scar_reinforced",
                "scar_id": updated.scar_id,
                "hit_count": updated.hit_count,
                "stability": updated.stability,
                "timestamp": ts,
                "audit_contract": updated.audit_contract,
                "audit_effect": updated.audit_effect,
            }
            persisted = self._persist_audit_entries((audit_entry,))
            self._active[scar_id] = updated
            self._audit_log.extend(persisted)
        return updated

    def resolve(self, scar_id: str, *, now: float | None = None) -> AdaptiveScar:
        """Mark an active scar as resolved without deleting its audit history."""
        ts = _resolve_now(now)
        with self._lock:
            current = self._active[scar_id]
            if current.resolved:
                return current
            updated = current.mark_resolved(now=ts)
            audit_entry = {
                "schema_version": SCHEMA_VERSION,
                "event": "scar_resolved",
                "scar_id": updated.scar_id,
                "resolved_at": updated.resolved_at,
                "timestamp": ts,
                "audit_contract": updated.audit_contract,
                "audit_effect": updated.audit_effect,
            }
            persisted = self._persist_audit_entries((audit_entry,))
            self._active[scar_id] = updated
            self._audit_log.extend(persisted)
        return updated

    def select_for_budget(
        self,
        byte_budget: int,
        *,
        now: float | None = None,
        evict_stale: bool = False,
        max_resolved_age_seconds: float = 0.0,
    ) -> FadeMemSelection:
        """Select scars for a byte budget while preserving 100% of active P0/P1 invariants.

        Resolved zombie scars (age >= ``max_resolved_age_seconds``) and unreferenced
        stale scars (``retention(now) < retention_threshold``) are excluded from the
        active window. When ``evict_stale=True``, they are moved from ``_active`` to
        ``_archived`` with append-only audit records preserved intact.
        """
        _validate_int_range("byte_budget", byte_budget, min_value=0)
        max_res_age = _validate_finite_float(
            "max_resolved_age_seconds", max_resolved_age_seconds, min_value=0.0
        )
        ts = _resolve_now(now)

        with self._lock:
            protected: list[AdaptiveScar] = []
            stale_zombies: list[tuple[AdaptiveScar, str]] = []
            candidates: list[AdaptiveScar] = []

            for scar in self._active.values():
                if scar.is_protected_invariant():
                    protected.append(scar)
                elif scar.resolved:
                    resolved_ref = scar.resolved_at if scar.resolved_at is not None else scar.last_accessed_ts
                    if ts - resolved_ref >= max_res_age:
                        stale_zombies.append((scar, "resolved_zombie"))
                    else:
                        candidates.append(scar)
                elif scar.retention(ts) < self.retention_threshold:
                    stale_zombies.append((scar, "retention_expired"))
                else:
                    candidates.append(scar)

            protected.sort(
                key=lambda s: (
                    -_PRIORITY_WEIGHTS[s.priority],
                    -s.net_value_per_byte(ts),
                    s.scar_id,
                )
            )
            candidates.sort(key=lambda s: (-s.net_value_per_byte(ts), s.scar_id))

            selected_active: list[AdaptiveScar] = list(protected)
            used_bytes = sum(_effective_scar_bytes(s) for s in protected)
            budget_deferred: list[AdaptiveScar] = []

            for scar in candidates:
                eff_bytes = _effective_scar_bytes(scar)
                if used_bytes + eff_bytes <= byte_budget:
                    selected_active.append(scar)
                    used_bytes += eff_bytes
                else:
                    budget_deferred.append(scar)

            stale_scars = [scar for scar, _ in stale_zombies]
            if evict_stale and stale_zombies:
                archive_entries: list[dict[str, Any]] = []
                for scar, reason in stale_zombies:
                    archive_effect = _build_audit_effect(
                        scar.scar_id,
                        claimed_state="EFFECTIVE",
                        behavioral_delta={
                            "changed": True,
                            "action": "archive",
                            "reason": reason,
                            "scar_id": scar.scar_id,
                            "retention": scar.retention(ts),
                        },
                    )
                    archive_entries.append(
                        {
                            "schema_version": SCHEMA_VERSION,
                            "event": "scar_archived",
                            "scar_id": scar.scar_id,
                            "reason": reason,
                            "retention": scar.retention(ts),
                            "timestamp": ts,
                            "audit_contract": scar.audit_contract,
                            "audit_effect": archive_effect,
                        }
                    )
                persisted = self._persist_audit_entries(archive_entries)
                for scar, _ in stale_zombies:
                    self._active.pop(scar.scar_id, None)
                    self._archived[scar.scar_id] = scar
                self._audit_log.extend(persisted)

            archived_for_selection = tuple(stale_scars + budget_deferred)
            return FadeMemSelection(
                active=tuple(selected_active),
                archived=archived_for_selection,
                total_bytes=used_bytes,
                byte_budget=byte_budget,
                audit_log_count=len(self._audit_log),
                protected_retained_count=len(protected),
                stale_archived_count=len(stale_scars),
            )

    def flag_changed_files(
        self,
        changed_files: Sequence[str],
        *,
        now: float | None = None,
        jev_recheck_requested: bool = True,
    ) -> tuple[AdaptiveScar, ...]:
        """Flag active scars whose ``file_glob`` matches any changed file path.

        Uses honest ``recheck_mode='queued_offline'`` provenance and never
        fabricates live hosted Jev receipts.
        """
        ts = _resolve_now(now)
        suppress = self.ops_dir is None
        normalized_files: list[str] = []
        seen_files: set[str] = set()
        for raw_path in changed_files:
            if not isinstance(raw_path, str):
                continue
            cleaned = _sanitize_strict(
                raw_path, "changed_file", suppress_telemetry=suppress
            )
            norm = _normalize_rel_path(cleaned)
            if norm:
                _sanitize_strict(norm, "changed_file", suppress_telemetry=suppress)
            if norm and norm not in seen_files:
                seen_files.add(norm)
                normalized_files.append(norm)

        if not normalized_files:
            return ()

        updated_scars: list[AdaptiveScar] = []
        receipt = JevProvenanceReceipt(
            model=HOSTED_JEV_MODEL_ID,
            mode="queued_offline",
            live_verified=False,
            receipt_id=None,
        )

        with self._lock:
            pending_updates: list[tuple[str, AdaptiveScar]] = []
            pending_entries: list[dict[str, Any]] = []
            for scar_id in list(self._active.keys()):
                scar = self._active[scar_id]
                matched = [
                    rel_path
                    for rel_path in normalized_files
                    if _glob_matches(scar.file_glob, rel_path)
                ]
                if not matched:
                    continue
                merged_files = list(scar.recheck_changed_files)
                merged_seen = set(merged_files)
                for path in matched:
                    if path not in merged_seen:
                        merged_seen.add(path)
                        merged_files.append(path)
                effect = _build_audit_effect(
                    scar.scar_id,
                    claimed_state="EFFECTIVE",
                    behavioral_delta={
                        "changed": True,
                        "action": "flag_recheck",
                        "scar_id": scar.scar_id,
                        "matched_files": matched,
                        "recheck_mode": "queued_offline",
                    },
                )
                updated = replace(
                    scar,
                    needs_recheck=True,
                    recheck_reason="merged_commit_modified_file_glob",
                    recheck_changed_files=tuple(merged_files),
                    audit_effect=effect,
                )
                pending_updates.append((scar_id, updated))
                pending_entries.append(
                    {
                        "schema_version": SCHEMA_VERSION,
                        "event": "scar_flagged_recheck",
                        "scar_id": updated.scar_id,
                        "file_glob": updated.file_glob,
                        "changed_files": matched,
                        "recheck_mode": "queued_offline",
                        "jev_recheck_requested": bool(jev_recheck_requested),
                        "jev_receipt": receipt.to_dict(),
                        "timestamp": ts,
                        "audit_contract": updated.audit_contract,
                        "audit_effect": updated.audit_effect,
                    }
                )
            if pending_updates:
                persisted = self._persist_audit_entries(pending_entries)
                for scar_id, updated in pending_updates:
                    self._active[scar_id] = updated
                    updated_scars.append(updated)
                self._audit_log.extend(persisted)
        return tuple(updated_scars)

    @property
    def audit_log(self) -> tuple[dict[str, Any], ...]:
        """Immutable snapshot of the append-only audit log."""
        with self._lock:
            return tuple(_thaw_value(entry) for entry in self._audit_log)

    @property
    def active_scars(self) -> tuple[AdaptiveScar, ...]:
        """Snapshot of currently active scars."""
        with self._lock:
            return tuple(self._active.values())

    @property
    def archived_scars(self) -> tuple[AdaptiveScar, ...]:
        """Snapshot of evicted/archived scars."""
        with self._lock:
            return tuple(self._archived.values())
