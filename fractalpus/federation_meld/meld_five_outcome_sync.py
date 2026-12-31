"""MELD 5-Outcome Consent-Gated Federated ``.ops/`` Patch Sync Engine.

Pure Python 3.10+ stdlib plus existing Fractalpus consent, hygiene-scrubber,
and hard-privacy-rail modules. Zero network calls.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any, Iterator

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from fractalpus.federation_consent.consent_store import (
    ConsentRecord,
    canonicalize_repo_ref,
    load_consent_record,
)
from fractalpus.merkle_provenance import scan_hard_privacy_rail
from fractalpus.tablets_federated.scrubber import (
    scan_tablet_hygiene,
    scrub_tablet_payload,
)

DECISION_CONTRACT_SCHEMA: str = "DecisionContractV1"
DECISION_EFFECT_SCHEMA: str = "DecisionEffectV1"
MELD_PRODUCER_ID: str = "fractalpus.federation_meld.meld_five_outcome_sync"
MELD_LEDGER_FILENAME: str = "meld_knowledge_ledger.json"
MELD_LOCK_FILENAME: str = ".meld_knowledge_ledger.lock"
MELD_LEDGER_SCHEMA: str = "MeldKnowledgeLedgerV1"
DEFAULT_MIN_CONFIDENCE: float = 0.6

_DEFAULT_LOCK_TIMEOUT_SECONDS: float = 15.0
_REPLACE_MAX_RETRIES: int = 8
_REPLACE_BASE_BACKOFF_S: float = 0.01

_POSITIVE_POLARITIES: frozenset[str] = frozenset(
    {"allow", "true", "pass", "yes", "enable", "accept"}
)
_NEGATIVE_POLARITIES: frozenset[str] = frozenset(
    {"deny", "false", "fail", "no", "disable", "reject"}
)

_PRIVACY_RAIL_RE = re.compile(
    r"^Hard privacy rail violation \((?P<rule>[^)]+)\) at (?P<path>.+)$"
)

_MODULE_LOCK = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}

__all__ = [
    "DECISION_CONTRACT_SCHEMA",
    "DECISION_EFFECT_SCHEMA",
    "DEFAULT_MIN_CONFIDENCE",
    "MELD_LEDGER_FILENAME",
    "MELD_LEDGER_SCHEMA",
    "MELD_LOCK_FILENAME",
    "MELD_PRODUCER_ID",
    "ConsentGateDecision",
    "MeldCandidate",
    "MeldClassification",
    "MeldOutcome",
    "MeldSyncResult",
    "apply_meld_candidate_atomic",
    "build_meld_decision_pair",
    "check_meld_consent_gate",
    "classify_meld_candidate",
    "read_meld_ledger",
    "scan_and_scrub_patch",
    "sync_worktree_ledgers",
]


class MeldOutcome(str, Enum):
    """Exact 5-outcome classification enum for MELD federated knowledge patches."""

    FAST_ACCEPT = "FAST_ACCEPT"
    SEMANTIC_MERGE = "SEMANTIC_MERGE"
    QUARANTINE_CONFLICT = "QUARANTINE_CONFLICT"
    REJECT_REGRESSION = "REJECT_REGRESSION"
    HOLD_NEEDS_EVIDENCE = "HOLD_NEEDS_EVIDENCE"


@dataclass(frozen=True)
class MeldCandidate:
    """Immutable candidate patch for MELD ledger ingestion."""

    key: str
    value: Any
    kind: str = "knowledge_capsule"
    version: int = 1
    confidence: float | None = None
    provenance_digest: str | None = None
    receipts: tuple[str, ...] = ()
    source_id: str = "local"
    metadata: dict[str, Any] = field(default_factory=dict)
    claim_polarity: str | None = None
    timestamp_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this candidate to a JSON-compatible dictionary."""
        return {
            "key": self.key,
            "value": copy.deepcopy(self.value),
            "kind": self.kind,
            "version": self.version,
            "confidence": self.confidence,
            "provenance_digest": self.provenance_digest,
            "receipts": list(self.receipts)
            if isinstance(self.receipts, (list, tuple))
            else self.receipts,
            "source_id": self.source_id,
            "metadata": copy.deepcopy(self.metadata)
            if isinstance(self.metadata, Mapping)
            else self.metadata,
            "claim_polarity": self.claim_polarity,
            "timestamp_utc": self.timestamp_utc,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> MeldCandidate:
        """Construct a candidate from a mapping, preserving raw fields for validation."""
        if not isinstance(data, Mapping):
            raise ValueError(f"Expected mapping for MeldCandidate, got {type(data).__name__}")

        raw_receipts = data.get("receipts", ())
        if raw_receipts is None:
            receipts: Any = ()
        elif isinstance(raw_receipts, tuple):
            receipts = raw_receipts
        elif isinstance(raw_receipts, list):
            receipts = tuple(raw_receipts)
        else:
            receipts = (str(raw_receipts),) if isinstance(raw_receipts, str) and raw_receipts else ()

        raw_meta = data.get("metadata", {})
        metadata: Any = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}

        return cls(
            key=data.get("key", ""),  # type: ignore[arg-type]
            value=copy.deepcopy(data.get("value")),
            kind=data.get("kind", "knowledge_capsule"),  # type: ignore[arg-type]
            version=data.get("version", 1),  # type: ignore[arg-type]
            confidence=data.get("confidence"),  # type: ignore[arg-type]
            provenance_digest=data.get("provenance_digest"),  # type: ignore[arg-type]
            receipts=receipts,
            source_id=data.get("source_id", "local"),  # type: ignore[arg-type]
            metadata=metadata,
            claim_polarity=data.get("claim_polarity"),  # type: ignore[arg-type]
            timestamp_utc=data.get("timestamp_utc", ""),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class MeldClassification:
    """Result of classifying a single MELD candidate against ledger state."""

    candidate_key: str
    outcome: MeldOutcome
    reason: str
    merged_record: dict[str, Any] | None = None
    conflict_record: dict[str, Any] | None = None
    privacy_violations: tuple[str, ...] = ()
    decision_contract: dict[str, Any] = field(default_factory=dict)
    decision_effect: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this classification to a JSON-compatible dictionary."""
        return {
            "candidate_key": self.candidate_key,
            "outcome": self.outcome.value if isinstance(self.outcome, MeldOutcome) else str(self.outcome),
            "reason": self.reason,
            "merged_record": copy.deepcopy(self.merged_record)
            if self.merged_record is not None
            else None,
            "conflict_record": copy.deepcopy(self.conflict_record)
            if self.conflict_record is not None
            else None,
            "privacy_violations": list(self.privacy_violations),
            "decision_contract": copy.deepcopy(self.decision_contract),
            "decision_effect": copy.deepcopy(self.decision_effect),
        }


@dataclass(frozen=True)
class ConsentGateDecision:
    """Fail-closed consent gate evaluation for cross-project ledger sync."""

    allowed: bool
    reason: str
    consent_state: str
    enabled: bool
    scope: str
    source: str
    target_peer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this consent decision to a JSON-compatible dictionary."""
        return {
            "allowed": bool(self.allowed),
            "reason": self.reason,
            "consent_state": self.consent_state,
            "enabled": bool(self.enabled),
            "scope": self.scope,
            "source": self.source,
            "target_peer": self.target_peer,
        }


@dataclass(frozen=True)
class MeldSyncResult:
    """Aggregate result of synchronizing MELD candidates across worktrees."""

    status: str
    consent: ConsentGateDecision
    classifications: tuple[MeldClassification, ...] = ()
    counts: dict[str, int] = field(default_factory=dict)
    exported_bytes: int = 0
    ledger_path: str | None = None
    quarantine_count: int = 0
    decision_contract: dict[str, Any] = field(default_factory=dict)
    decision_effect: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this sync result to a JSON-compatible dictionary."""
        return {
            "status": self.status,
            "consent": self.consent.to_dict(),
            "classifications": [c.to_dict() for c in self.classifications],
            "counts": dict(self.counts),
            "exported_bytes": int(self.exported_bytes),
            "ledger_path": self.ledger_path,
            "quarantine_count": int(self.quarantine_count),
            "decision_contract": copy.deepcopy(self.decision_contract),
            "decision_effect": copy.deepcopy(self.decision_effect),
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def _short_sha256(payload: Any, *, length: int = 16) -> str:
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()[:length]


def _empty_ledger() -> dict[str, Any]:
    return {
        "schema_version": MELD_LEDGER_SCHEMA,
        "revision": 0,
        "entries": {},
        "quarantine": [],
        "history": [],
    }


def _empty_outcome_counts() -> dict[str, int]:
    return {outcome.value: 0 for outcome in MeldOutcome}


def _normalize_slug(value: str) -> str:
    return value.strip().replace("\\", "/").strip("/")


def _is_valid_int_version(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _is_valid_confidence(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    fval = float(value)
    return math.isfinite(fval) and 0.0 <= fval <= 1.0


def _normalize_str_list(items: Any) -> list[str]:
    if not items:
        return []
    if isinstance(items, str):
        stripped = items.strip()
        return [stripped] if stripped else []
    if not isinstance(items, (list, tuple, set, frozenset)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            text = item.strip()
            if text and text not in seen:
                seen.add(text)
                out.append(text)
    return out


def _dedupe_merge_strings(*groups: Any) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in _normalize_str_list(group):
            if item not in seen:
                seen.add(item)
                merged.append(item)
    return merged


def _normalize_polarity(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    if cleaned in _POSITIVE_POLARITIES:
        return "positive"
    if cleaned in _NEGATIVE_POLARITIES:
        return "negative"
    return cleaned


def _values_strictly_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if set(left.keys()) != set(right.keys()):
            return False
        return all(_values_strictly_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return False
        return all(_values_strictly_equal(a, b) for a, b in zip(left, right))
    return left == right


def _is_list_prefix(prefix: list[Any], full: list[Any]) -> bool:
    if len(prefix) > len(full):
        return False
    return all(_values_strictly_equal(a, b) for a, b in zip(prefix, full))


def _contains_item(seq: list[Any], item: Any) -> bool:
    return any(_values_strictly_equal(existing, item) for existing in seq)


def _is_list_subset(subset: list[Any], superset: list[Any]) -> bool:
    return all(_contains_item(superset, item) for item in subset)


def _merge_lists_preserve_order(existing: list[Any], incoming: list[Any]) -> list[Any]:
    result = [copy.deepcopy(item) for item in existing]
    for item in incoming:
        if not _contains_item(result, item):
            result.append(copy.deepcopy(item))
    return result


def _merge_values(
    existing: Any,
    incoming: Any,
    *,
    merge_mode: str | None = None,
) -> tuple[bool, Any, str]:
    """Attempt deterministic compatible merge.

    Returns ``(compatible, merged_value_or_none, detail)``.
    """
    if existing is None:
        return True, copy.deepcopy(incoming), "filled_null_value"
    if incoming is None:
        return True, copy.deepcopy(existing), "retained_non_null_value"

    if isinstance(existing, bool) != isinstance(incoming, bool):
        return False, None, "incompatible_bool_type"

    if isinstance(existing, Mapping) and isinstance(incoming, Mapping):
        merged: dict[str, Any] = {}
        all_keys = sorted(set(existing.keys()) | set(incoming.keys()), key=str)
        for key in all_keys:
            in_existing = key in existing
            in_incoming = key in incoming
            if in_existing and not in_incoming:
                merged[key] = copy.deepcopy(existing[key])
            elif in_incoming and not in_existing:
                merged[key] = copy.deepcopy(incoming[key])
            else:
                e_val = existing[key]
                i_val = incoming[key]
                if e_val is None:
                    merged[key] = copy.deepcopy(i_val)
                elif i_val is None:
                    merged[key] = copy.deepcopy(e_val)
                elif isinstance(e_val, Mapping) and isinstance(i_val, Mapping):
                    ok, sub_merged, sub_detail = _merge_values(
                        e_val,
                        i_val,
                        merge_mode=merge_mode,
                    )
                    if not ok:
                        return False, None, f"dict_conflict:{key}:{sub_detail}"
                    merged[key] = sub_merged
                elif isinstance(e_val, list) and isinstance(i_val, list):
                    ok, sub_merged, sub_detail = _merge_values(
                        e_val,
                        i_val,
                        merge_mode=merge_mode,
                    )
                    if not ok:
                        return False, None, f"list_conflict:{key}:{sub_detail}"
                    merged[key] = sub_merged
                elif not _values_strictly_equal(e_val, i_val):
                    return False, None, f"scalar_conflict:{key}"
                else:
                    merged[key] = copy.deepcopy(e_val)
        return True, merged, "dict_compatible_merge"

    if isinstance(existing, list) and isinstance(incoming, list):
        if _values_strictly_equal(existing, incoming):
            return True, copy.deepcopy(existing), "list_identical"
        if _is_list_prefix(existing, incoming):
            return True, copy.deepcopy(incoming), "list_prefix_extension"
        if _is_list_prefix(incoming, existing):
            return True, copy.deepcopy(existing), "list_prefix_retained"
        if _is_list_subset(existing, incoming):
            return True, _merge_lists_preserve_order(existing, incoming), "list_subset_extension"
        if _is_list_subset(incoming, existing):
            return True, copy.deepcopy(existing), "list_subset_retained"
        if merge_mode == "union":
            return True, _merge_lists_preserve_order(existing, incoming), "list_union_merge"
        return False, None, "list_incompatible_values"

    if _values_strictly_equal(existing, incoming):
        return True, copy.deepcopy(existing), "equal_value"

    return False, None, "scalar_value_conflict"


def _dict_has_new_keys(existing: Any, incoming: Any) -> bool:
    if not isinstance(existing, Mapping) or not isinstance(incoming, Mapping):
        return False
    for key, inc_val in incoming.items():
        if key not in existing:
            return True
        ex_val = existing[key]
        if ex_val is None and inc_val is not None:
            return True
        if isinstance(ex_val, Mapping) and isinstance(inc_val, Mapping):
            if _dict_has_new_keys(ex_val, inc_val):
                return True
    return False


def _validate_min_confidence(min_confidence: float) -> float:
    if isinstance(min_confidence, bool) or not isinstance(min_confidence, (int, float)):
        raise ValueError(
            f"min_confidence must be a finite number in [0.0, 1.0], got {min_confidence!r}"
        )
    fval = float(min_confidence)
    if not math.isfinite(fval) or not (0.0 <= fval <= 1.0):
        raise ValueError(
            f"min_confidence must be a finite number in [0.0, 1.0], got {min_confidence!r}"
        )
    return fval


def _redacted_key_placeholder(raw_key: str) -> str:
    return f"redacted:{_short_sha256(raw_key, length=12)}"


def _build_entry_record(
    candidate: MeldCandidate,
    *,
    updated_utc: str,
) -> dict[str, Any]:
    meta = candidate.metadata if isinstance(candidate.metadata, Mapping) else {}
    prov_digests = _dedupe_merge_strings(
        [candidate.provenance_digest] if candidate.provenance_digest else [],
        meta.get("provenance_digests", []),
    )
    receipts = _dedupe_merge_strings(candidate.receipts)
    sources = _dedupe_merge_strings(
        [candidate.source_id] if candidate.source_id else [],
        meta.get("sources", []),
    )
    ts = candidate.timestamp_utc.strip() if isinstance(candidate.timestamp_utc, str) and candidate.timestamp_utc.strip() else updated_utc
    return {
        "key": candidate.key,
        "value": copy.deepcopy(candidate.value),
        "kind": candidate.kind,
        "version": int(candidate.version),
        "confidence": float(candidate.confidence) if candidate.confidence is not None else None,
        "provenance_digest": prov_digests[0] if prov_digests else None,
        "provenance_digests": prov_digests,
        "receipts": receipts,
        "sources": sources,
        "metadata": copy.deepcopy(dict(meta)),
        "claim_polarity": candidate.claim_polarity,
        "timestamp_utc": ts,
        "updated_utc": updated_utc,
    }


def _collect_violations(
    payload: Any,
    *,
    forbidden_patterns: Sequence[str] = (),
) -> tuple[str, ...]:
    violations: list[str] = []
    seen: set[str] = set()

    report = scan_tablet_hygiene(payload, forbidden_patterns=forbidden_patterns)
    for item in report.violations:
        code = f"{item.code}@{item.field_path}"
        if code not in seen:
            seen.add(code)
            violations.append(code)

    for finding in scan_hard_privacy_rail(payload):
        match = _PRIVACY_RAIL_RE.match(finding)
        if match:
            code = f"{match.group('rule')}@{match.group('path')}"
        else:
            code = "hard_privacy_rail@$"
        if code not in seen:
            seen.add(code)
            violations.append(code)

    return tuple(violations)


def _get_thread_lock(path: Path) -> threading.Lock:
    key = os.path.normcase(str(path.resolve()))
    with _MODULE_LOCK:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> int:
    """Atomically write *payload* as UTF-8 JSON and return written byte count."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        last_err: OSError | None = None
        for attempt in range(_REPLACE_MAX_RETRIES):
            try:
                os.replace(tmp_path, path)
                last_err = None
                break
            except (PermissionError, OSError) as exc:
                last_err = exc
                if attempt + 1 >= _REPLACE_MAX_RETRIES:
                    break
                time.sleep(_REPLACE_BASE_BACKOFF_S * (2 ** attempt))
        if last_err is not None:
            raise last_err
        return len(raw)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _try_lock_fd(fd: int) -> bool:
    """Attempt a non-blocking exclusive kernel-managed lock on *fd*."""
    if sys.platform == "win32":
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    else:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        except OSError:
            return False


def _unlock_fd(fd: int) -> None:
    """Release a kernel-managed lock on *fd*."""
    if sys.platform == "win32":
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


@contextmanager
def _acquire_ledger_lock(
    ledger_path: Path,
    *,
    timeout_s: float = _DEFAULT_LOCK_TIMEOUT_SECONDS,
) -> Iterator[None]:
    """Acquire per-path thread lock plus persistent kernel-managed OS file lock.

    The lock file is never unlinked so concurrent waiters always contend on the
    same inode/handle without stale-lock deletion races.
    """
    resolved = ledger_path.resolve()
    thread_lock = _get_thread_lock(resolved)
    lock_path = resolved.parent / MELD_LOCK_FILENAME
    resolved.parent.mkdir(parents=True, exist_ok=True)

    with thread_lock:
        deadline = time.monotonic() + max(0.1, float(timeout_s))
        backoff = 0.005
        lock_fd = os.open(
            str(lock_path),
            os.O_RDWR | os.O_CREAT,
            0o600,
        )
        locked = False
        try:
            if sys.platform == "win32":
                try:
                    stat_info = os.fstat(lock_fd)
                    if stat_info.st_size == 0:
                        os.write(lock_fd, b"\0")
                        os.fsync(lock_fd)
                except OSError:
                    pass

            while True:
                if _try_lock_fd(lock_fd):
                    locked = True
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out waiting for MELD ledger lock: {lock_path.name}"
                    )
                time.sleep(min(backoff, 0.1))
                backoff = min(backoff * 1.5, 0.1)

            yield
        finally:
            if locked:
                _unlock_fd(lock_fd)
            try:
                os.close(lock_fd)
            except OSError:
                pass


def build_meld_decision_pair(
    *,
    action: str,
    consumer_id: str,
    before: str,
    after: str,
    receipt_id: str,
    effective: bool = True,
    claimed_state: str = "EFFECTIVE",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build a DecisionContractV1 / DecisionEffectV1 telemetry pair."""
    contract: dict[str, Any] = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": MELD_PRODUCER_ID,
        "identified_consumer": str(consumer_id),
        "activation_mechanism": f"meld.{action}",
        "default_on": True,
    }
    effect: dict[str, Any] = {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "producer_id": MELD_PRODUCER_ID,
        "claimed_state": str(claimed_state),
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(before != after),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    return contract, effect


def _is_bare_slug(value: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return False
    if "/" in stripped or "\\" in stripped:
        return False
    if len(stripped) >= 2 and stripped[0].isalpha() and stripped[1] == ":":
        return False
    if Path(stripped).is_absolute():
        return False
    return True


def _peer_matches_allowlist(target_peer: str | Path, allowed_peer_repos: Sequence[str]) -> bool:
    peer_canon = canonicalize_repo_ref(target_peer)
    peer_name = _normalize_slug(Path(target_peer).name)
    peer_raw_slug = _normalize_slug(str(target_peer))

    for raw_entry in allowed_peer_repos:
        if not isinstance(raw_entry, str) or not raw_entry.strip():
            continue
        entry_canon = canonicalize_repo_ref(raw_entry)
        if _is_bare_slug(raw_entry):
            entry_slug = _normalize_slug(raw_entry)
            if (
                (peer_name and entry_slug == peer_name)
                or (peer_raw_slug and entry_slug == peer_raw_slug)
                or (peer_canon and entry_canon and entry_canon == peer_canon)
            ):
                return True
        elif peer_canon and entry_canon and peer_canon == entry_canon:
            return True
    return False


def _is_distinct_cross_project(
    source_ops_dir: Path,
    target_ops_dir: Path,
    *,
    repo_root: str | Path | None = None,
    target_peer: str | Path | None = None,
    cross_project: bool = False,
) -> bool:
    if cross_project or target_peer is not None:
        return True
    src_repo = Path(repo_root).resolve() if repo_root is not None else source_ops_dir.resolve().parent
    dst_repo = target_ops_dir.resolve().parent
    if src_repo != dst_repo:
        if (src_repo / ".git").exists() and (dst_repo / ".git").exists():
            return True
    return False


def check_meld_consent_gate(
    repo_root: str | Path,
    *,
    target_peer: str | Path | None = None,
    global_consent_path: str | Path | None = None,
    require_cross_project: bool = True,
) -> ConsentGateDecision:
    """Evaluate fail-closed consent policy for MELD ledger synchronization."""
    resolved_root = Path(repo_root).resolve()
    record: ConsentRecord = load_consent_record(
        resolved_root,
        global_consent_path=global_consent_path,
    )
    target_str = str(target_peer) if target_peer is not None else None

    if record.source in {"fail_closed_corrupt", "airgap_override"}:
        return ConsentGateDecision(
            allowed=False,
            reason=f"blocked_by_{record.source}",
            consent_state=record.consent_state,
            enabled=record.enabled,
            scope=record.scope,
            source=record.source,
            target_peer=target_str,
        )

    if record.consent_state == "declined":
        return ConsentGateDecision(
            allowed=False,
            reason="consent_not_granted:declined",
            consent_state=record.consent_state,
            enabled=record.enabled,
            scope=record.scope,
            source=record.source,
            target_peer=target_str,
        )

    if not require_cross_project:
        return ConsentGateDecision(
            allowed=True,
            reason="same_project_sync_allowed",
            consent_state=record.consent_state,
            enabled=record.enabled,
            scope=record.scope,
            source=record.source,
            target_peer=target_str,
        )

    if record.consent_state != "granted" or record.enabled is not True:
        return ConsentGateDecision(
            allowed=False,
            reason=f"consent_not_granted:{record.consent_state}",
            consent_state=record.consent_state,
            enabled=record.enabled,
            scope=record.scope,
            source=record.source,
            target_peer=target_str,
        )

    if record.scope == "all_local_repos":
        return ConsentGateDecision(
            allowed=True,
            reason="consent_granted_all_local_repos",
            consent_state=record.consent_state,
            enabled=record.enabled,
            scope=record.scope,
            source=record.source,
            target_peer=target_str,
        )

    if record.scope == "selected_peer_repos":
        if target_peer is None or not str(target_peer).strip():
            return ConsentGateDecision(
                allowed=False,
                reason="missing_target_peer_for_selected_scope",
                consent_state=record.consent_state,
                enabled=record.enabled,
                scope=record.scope,
                source=record.source,
                target_peer=target_str,
            )
        if _peer_matches_allowlist(target_peer, record.allowed_peer_repos):
            return ConsentGateDecision(
                allowed=True,
                reason="consent_granted_selected_peer",
                consent_state=record.consent_state,
                enabled=record.enabled,
                scope=record.scope,
                source=record.source,
                target_peer=target_str,
            )
        return ConsentGateDecision(
            allowed=False,
            reason="target_peer_not_in_allowlist",
            consent_state=record.consent_state,
            enabled=record.enabled,
            scope=record.scope,
            source=record.source,
            target_peer=target_str,
        )

    return ConsentGateDecision(
        allowed=False,
        reason=f"unsupported_consent_scope:{record.scope}",
        consent_state=record.consent_state,
        enabled=record.enabled,
        scope=record.scope,
        source=record.source,
        target_peer=target_str,
    )


def scan_and_scrub_patch(
    payload: Any,
    *,
    mode: str = "reject",
    forbidden_patterns: Sequence[str] = (),
) -> tuple[Any, tuple[str, ...]]:
    """Run hygiene + hard-privacy-rail scans and reject or scrub violations."""
    if mode not in {"reject", "scrub"}:
        raise ValueError(f"mode must be 'reject' or 'scrub', got {mode!r}")

    violations = _collect_violations(payload, forbidden_patterns=forbidden_patterns)
    if not violations:
        return payload, ()

    if mode == "reject":
        return None, violations

    scrubbed, _report = scrub_tablet_payload(
        payload,
        forbidden_patterns=forbidden_patterns,
        fail_closed=False,
    )
    remaining = _collect_violations(scrubbed, forbidden_patterns=forbidden_patterns)
    if not remaining:
        return scrubbed, violations
    return None, remaining


def _make_classification(
    *,
    candidate_key: str,
    outcome: MeldOutcome,
    reason: str,
    action: str,
    before: str,
    after: str,
    effective: bool = True,
    claimed_state: str = "EFFECTIVE",
    merged_record: dict[str, Any] | None = None,
    conflict_record: dict[str, Any] | None = None,
    privacy_violations: tuple[str, ...] = (),
) -> MeldClassification:
    receipt_id = f"meld-{_short_sha256({'k': candidate_key, 'o': outcome.value, 'r': reason, 'a': after})}"
    contract, effect = build_meld_decision_pair(
        action=action,
        consumer_id="fractalpus.federation_meld.ledger",
        before=before,
        after=after,
        receipt_id=receipt_id,
        effective=effective,
        claimed_state=claimed_state,
    )
    return MeldClassification(
        candidate_key=candidate_key,
        outcome=outcome,
        reason=reason,
        merged_record=merged_record,
        conflict_record=conflict_record,
        privacy_violations=privacy_violations,
        decision_contract=contract,
        decision_effect=effect,
    )


def classify_meld_candidate(
    candidate: MeldCandidate | Mapping[str, Any],
    existing_entry: Mapping[str, Any] | None = None,
    *,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    privacy_mode: str = "reject",
    forbidden_patterns: Sequence[str] = (),
) -> MeldClassification:
    """Deterministically classify a candidate into one of the 5 MELD outcomes."""
    min_conf = _validate_min_confidence(min_confidence)
    if isinstance(candidate, MeldCandidate):
        cand = candidate
    elif isinstance(candidate, Mapping):
        cand = MeldCandidate.from_mapping(candidate)
    else:
        return _make_classification(
            candidate_key="",
            outcome=MeldOutcome.REJECT_REGRESSION,
            reason="invalid_candidate_type",
            action="classify.reject",
            before="absent",
            after="rejected:invalid_candidate_type",
            effective=False,
            claimed_state="REJECTED",
        )

    raw_key = cand.key if isinstance(cand.key, str) else ""

    # 1. Structure validation
    if not isinstance(cand.key, str) or not cand.key.strip():
        return _make_classification(
            candidate_key=raw_key,
            outcome=MeldOutcome.REJECT_REGRESSION,
            reason="invalid_candidate_key",
            action="classify.reject",
            before="absent",
            after="rejected:invalid_candidate_key",
            effective=False,
            claimed_state="REJECTED",
        )

    # Privacy check on candidate_key first so raw secrets/paths are never persisted
    _clean_key, key_violations = scan_and_scrub_patch(
        cand.key,
        mode="reject",
        forbidden_patterns=forbidden_patterns,
    )
    if key_violations:
        safe_key = _redacted_key_placeholder(cand.key)
        return _make_classification(
            candidate_key=safe_key,
            outcome=MeldOutcome.REJECT_REGRESSION,
            reason="privacy_hygiene_violation_in_key",
            action="classify.reject_privacy",
            before="existing" if existing_entry is not None else "absent",
            after="rejected:privacy_hygiene_violation_in_key",
            effective=True,
            claimed_state="REJECTED",
            privacy_violations=key_violations,
        )

    if not _is_valid_int_version(cand.version):
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.REJECT_REGRESSION,
            reason="invalid_candidate_version",
            action="classify.reject",
            before="absent",
            after="rejected:invalid_candidate_version",
            effective=False,
            claimed_state="REJECTED",
        )
    if not isinstance(cand.kind, str) or not cand.kind.strip():
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.REJECT_REGRESSION,
            reason="invalid_candidate_kind",
            action="classify.reject",
            before="absent",
            after="rejected:invalid_candidate_kind",
            effective=False,
            claimed_state="REJECTED",
        )
    if not _is_valid_confidence(cand.confidence):
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.REJECT_REGRESSION,
            reason="invalid_candidate_confidence",
            action="classify.reject",
            before="absent",
            after="rejected:invalid_candidate_confidence",
            effective=False,
            claimed_state="REJECTED",
        )

    # 2. Privacy and secret hygiene scan
    candidate_dict = cand.to_dict()
    scrubbed_payload, privacy_violations = scan_and_scrub_patch(
        candidate_dict,
        mode=privacy_mode,
        forbidden_patterns=forbidden_patterns,
    )
    if privacy_mode == "reject" and privacy_violations:
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.REJECT_REGRESSION,
            reason="privacy_hygiene_violation",
            action="classify.reject_privacy",
            before="existing" if existing_entry is not None else "absent",
            after="rejected:privacy_hygiene_violation",
            effective=True,
            claimed_state="REJECTED",
            privacy_violations=privacy_violations,
        )
    if privacy_mode == "scrub" and scrubbed_payload is None:
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.REJECT_REGRESSION,
            reason="privacy_scrub_failed",
            action="classify.reject_privacy",
            before="existing" if existing_entry is not None else "absent",
            after="rejected:privacy_scrub_failed",
            effective=True,
            claimed_state="REJECTED",
            privacy_violations=privacy_violations,
        )
    if privacy_mode == "scrub" and isinstance(scrubbed_payload, Mapping):
        cand = MeldCandidate.from_mapping(scrubbed_payload)

    # 3. Regression flag & evidence/confidence gate
    meta = cand.metadata if isinstance(cand.metadata, Mapping) else {}
    if meta.get("regression") is True:
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.REJECT_REGRESSION,
            reason="explicit_regression_marker",
            action="classify.reject",
            before="existing" if existing_entry is not None else "absent",
            after="rejected:explicit_regression_marker",
            effective=True,
            claimed_state="REJECTED",
            privacy_violations=privacy_violations,
        )

    has_provenance = bool(
        (isinstance(cand.provenance_digest, str) and cand.provenance_digest.strip())
        or _normalize_str_list(meta.get("provenance_digests", []))
    )
    has_receipts = bool(_normalize_str_list(cand.receipts))
    if not has_provenance and not has_receipts:
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.HOLD_NEEDS_EVIDENCE,
            reason="missing_provenance_and_receipts",
            action="classify.hold",
            before="existing" if existing_entry is not None else "absent",
            after="held:missing_provenance_and_receipts",
            effective=True,
            claimed_state="HELD",
            privacy_violations=privacy_violations,
        )
    if cand.confidence is not None and float(cand.confidence) < min_conf:
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.HOLD_NEEDS_EVIDENCE,
            reason="confidence_below_threshold",
            action="classify.hold",
            before="existing" if existing_entry is not None else "absent",
            after="held:confidence_below_threshold",
            effective=True,
            claimed_state="HELD",
            privacy_violations=privacy_violations,
        )

    now_utc = _utc_now_iso()
    incoming_record = _build_entry_record(cand, updated_utc=now_utc)

    # 4. New key -> FAST_ACCEPT
    if existing_entry is None:
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.FAST_ACCEPT,
            reason="new_verified_entry",
            action="classify.fast_accept",
            before="absent",
            after=f"accepted:v{incoming_record['version']}",
            effective=True,
            claimed_state="EFFECTIVE",
            merged_record=incoming_record,
            privacy_violations=privacy_violations,
        )

    # 5. Compare against existing entry
    existing_version_raw = existing_entry.get("version", 1)
    existing_version = (
        existing_version_raw
        if _is_valid_int_version(existing_version_raw)
        else 1
    )
    if int(cand.version) < int(existing_version):
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.REJECT_REGRESSION,
            reason="version_regression",
            action="classify.reject",
            before=f"v{existing_version}",
            after=f"rejected:v{cand.version}<v{existing_version}",
            effective=True,
            claimed_state="REJECTED",
            privacy_violations=privacy_violations,
        )

    # Strict kind compatibility check
    existing_kind_raw = existing_entry.get("kind")
    existing_kind = existing_kind_raw.strip() if isinstance(existing_kind_raw, str) else ""
    incoming_kind = cand.kind.strip() if isinstance(cand.kind, str) else ""
    if existing_kind and incoming_kind and existing_kind != incoming_kind:
        conflict_reason = f"kind_conflict:{existing_kind}_vs_{incoming_kind}"
        conflict_id = _short_sha256(
            {
                "key": cand.key,
                "reason": conflict_reason,
                "existing": dict(existing_entry),
                "incoming": incoming_record,
            }
        )
        conflict_record = {
            "conflict_id": conflict_id,
            "key": cand.key,
            "reason": conflict_reason,
            "detected_utc": now_utc,
            "existing": copy.deepcopy(dict(existing_entry)),
            "incoming": incoming_record,
        }
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.QUARANTINE_CONFLICT,
            reason=conflict_reason,
            action="classify.quarantine",
            before=f"v{existing_version}:{existing_kind}",
            after=f"quarantined:{conflict_id}",
            effective=True,
            claimed_state="QUARANTINED",
            merged_record=None,
            conflict_record=conflict_record,
            privacy_violations=privacy_violations,
        )

    existing_polarity = _normalize_polarity(existing_entry.get("claim_polarity"))
    incoming_polarity = _normalize_polarity(cand.claim_polarity)
    if existing_polarity and incoming_polarity and existing_polarity != incoming_polarity:
        conflict_reason = f"polarity_conflict:{existing_polarity}_vs_{incoming_polarity}"
        conflict_id = _short_sha256(
            {
                "key": cand.key,
                "reason": conflict_reason,
                "existing": dict(existing_entry),
                "incoming": incoming_record,
            }
        )
        conflict_record: dict[str, Any] = {
            "conflict_id": conflict_id,
            "key": cand.key,
            "reason": conflict_reason,
            "detected_utc": now_utc,
            "existing": copy.deepcopy(dict(existing_entry)),
            "incoming": incoming_record,
        }
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.QUARANTINE_CONFLICT,
            reason=conflict_reason,
            action="classify.quarantine",
            before=f"v{existing_version}:{existing_polarity}",
            after=f"quarantined:{conflict_id}",
            effective=True,
            claimed_state="QUARANTINED",
            merged_record=None,
            conflict_record=conflict_record,
            privacy_violations=privacy_violations,
        )

    merge_mode = meta.get("merge_mode") if isinstance(meta.get("merge_mode"), str) else None
    existing_value = existing_entry.get("value")
    compatible, merged_value, merge_detail = _merge_values(
        existing_value,
        cand.value,
        merge_mode=merge_mode,
    )
    if not compatible:
        conflict_id = _short_sha256(
            {
                "key": cand.key,
                "reason": merge_detail,
                "existing": dict(existing_entry),
                "incoming": incoming_record,
            }
        )
        conflict_record = {
            "conflict_id": conflict_id,
            "key": cand.key,
            "reason": merge_detail,
            "detected_utc": now_utc,
            "existing": copy.deepcopy(dict(existing_entry)),
            "incoming": incoming_record,
        }
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.QUARANTINE_CONFLICT,
            reason=merge_detail,
            action="classify.quarantine",
            before=f"v{existing_version}",
            after=f"quarantined:{conflict_id}",
            effective=True,
            claimed_state="QUARANTINED",
            merged_record=None,
            conflict_record=conflict_record,
            privacy_violations=privacy_violations,
        )

    existing_prov = _dedupe_merge_strings(
        [existing_entry.get("provenance_digest")]
        if isinstance(existing_entry.get("provenance_digest"), str)
        else [],
        existing_entry.get("provenance_digests", []),
    )
    existing_receipts = _dedupe_merge_strings(existing_entry.get("receipts", []))
    existing_sources = _dedupe_merge_strings(existing_entry.get("sources", []))

    incoming_prov = incoming_record["provenance_digests"]
    incoming_receipts = incoming_record["receipts"]
    incoming_sources = incoming_record["sources"]

    merged_prov = _dedupe_merge_strings(existing_prov, incoming_prov)
    merged_receipts = _dedupe_merge_strings(existing_receipts, incoming_receipts)
    merged_sources = _dedupe_merge_strings(existing_sources, incoming_sources)

    has_new_provenance = any(p not in existing_prov for p in incoming_prov)
    has_new_receipts = any(r not in existing_receipts for r in incoming_receipts)
    has_new_keys = _dict_has_new_keys(existing_value, cand.value)

    existing_conf_raw = existing_entry.get("confidence")
    existing_conf = (
        float(existing_conf_raw)
        if not isinstance(existing_conf_raw, bool)
        and isinstance(existing_conf_raw, (int, float))
        and math.isfinite(float(existing_conf_raw))
        else None
    )
    incoming_conf = float(cand.confidence) if cand.confidence is not None else None

    if (
        int(cand.version) == int(existing_version)
        and existing_conf is not None
        and incoming_conf is not None
        and incoming_conf < existing_conf
        and not has_new_keys
        and not has_new_receipts
        and not has_new_provenance
    ):
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.REJECT_REGRESSION,
            reason="confidence_regression_without_new_evidence",
            action="classify.reject",
            before=f"v{existing_version}:conf={existing_conf}",
            after=f"rejected:conf={incoming_conf}<{existing_conf}",
            effective=True,
            claimed_state="REJECTED",
            privacy_violations=privacy_violations,
        )

    if existing_conf is not None and incoming_conf is not None:
        merged_conf: float | None = max(existing_conf, incoming_conf)
    else:
        merged_conf = existing_conf if existing_conf is not None else incoming_conf

    merged_version = max(int(existing_version), int(cand.version))
    existing_meta_raw = existing_entry.get("metadata")
    existing_meta: dict[str, Any] = (
        copy.deepcopy(dict(existing_meta_raw))
        if isinstance(existing_meta_raw, Mapping)
        else {}
    )
    incoming_meta: dict[str, Any] = (
        copy.deepcopy(dict(meta)) if isinstance(meta, Mapping) else {}
    )
    # Forwarding keys (provenance_digests, sources) are merged additively below
    ex_meta_prov = existing_meta.pop("provenance_digests", None)
    in_meta_prov = incoming_meta.pop("provenance_digests", None)
    ex_meta_sources = existing_meta.pop("sources", None)
    in_meta_sources = incoming_meta.pop("sources", None)

    meta_ok, merged_meta_val, meta_detail = _merge_values(
        existing_meta,
        incoming_meta,
        merge_mode=merge_mode,
    )
    if not meta_ok:
        conflict_reason = f"metadata_conflict:{meta_detail}"
        conflict_id = _short_sha256(
            {
                "key": cand.key,
                "reason": conflict_reason,
                "existing": dict(existing_entry),
                "incoming": incoming_record,
            }
        )
        conflict_record = {
            "conflict_id": conflict_id,
            "key": cand.key,
            "reason": conflict_reason,
            "detected_utc": now_utc,
            "existing": copy.deepcopy(dict(existing_entry)),
            "incoming": incoming_record,
        }
        return _make_classification(
            candidate_key=cand.key,
            outcome=MeldOutcome.QUARANTINE_CONFLICT,
            reason=conflict_reason,
            action="classify.quarantine",
            before=f"v{existing_version}",
            after=f"quarantined:{conflict_id}",
            effective=True,
            claimed_state="QUARANTINED",
            merged_record=None,
            conflict_record=conflict_record,
            privacy_violations=privacy_violations,
        )

    merged_meta: dict[str, Any] = merged_meta_val if isinstance(merged_meta_val, dict) else {}
    if ex_meta_prov is not None or in_meta_prov is not None:
        merged_meta["provenance_digests"] = _dedupe_merge_strings(
            merged_prov, ex_meta_prov, in_meta_prov
        )
        merged_prov = _dedupe_merge_strings(merged_prov, ex_meta_prov, in_meta_prov)
    if ex_meta_sources is not None or in_meta_sources is not None:
        merged_meta["sources"] = _dedupe_merge_strings(
            merged_sources, ex_meta_sources, in_meta_sources
        )
        merged_sources = _dedupe_merge_strings(merged_sources, ex_meta_sources, in_meta_sources)

    merged_record: dict[str, Any] = {
        "key": cand.key,
        "value": merged_value,
        "kind": existing_kind or incoming_kind,
        "version": merged_version,
        "confidence": merged_conf,
        "provenance_digest": merged_prov[0] if merged_prov else None,
        "provenance_digests": merged_prov,
        "receipts": merged_receipts,
        "sources": merged_sources,
        "metadata": merged_meta,
        "claim_polarity": cand.claim_polarity
        if cand.claim_polarity is not None
        else existing_entry.get("claim_polarity"),
        "timestamp_utc": existing_entry.get("timestamp_utc") or incoming_record["timestamp_utc"],
        "updated_utc": now_utc,
    }
    return _make_classification(
        candidate_key=cand.key,
        outcome=MeldOutcome.SEMANTIC_MERGE,
        reason=merge_detail,
        action="classify.semantic_merge",
        before=f"v{existing_version}",
        after=f"merged:v{merged_version}",
        effective=True,
        claimed_state="EFFECTIVE",
        merged_record=merged_record,
        privacy_violations=privacy_violations,
    )


def _read_ledger_strict(path: Path) -> dict[str, Any]:
    """Read and strictly validate a MELD ledger JSON file, failing closed."""
    if not path.exists():
        return _empty_ledger()
    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"Corrupt or unreadable MELD ledger: {path.name}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"MELD ledger root must be a JSON object: {path.name}")

    if "schema_version" in data and data["schema_version"] != MELD_LEDGER_SCHEMA:
        raise ValueError(f"Unsupported MELD ledger schema_version: {path.name}")

    if "revision" not in data:
        raise ValueError(f"MELD ledger missing required 'revision': {path.name}")
    rev = data["revision"]
    if not isinstance(rev, int) or isinstance(rev, bool) or rev < 0:
        raise ValueError(f"MELD ledger 'revision' must be a non-negative integer: {path.name}")

    if "entries" not in data or not isinstance(data["entries"], dict):
        raise ValueError(f"MELD ledger 'entries' must be a JSON object: {path.name}")
    for entry_key, entry_val in data["entries"].items():
        if not isinstance(entry_key, str) or not isinstance(entry_val, dict):
            raise ValueError(f"MELD ledger 'entries' must map strings to objects: {path.name}")

    if "quarantine" not in data or not isinstance(data["quarantine"], list):
        raise ValueError(f"MELD ledger 'quarantine' must be a JSON array: {path.name}")
    if not all(isinstance(item, dict) for item in data["quarantine"]):
        raise ValueError(f"MELD ledger 'quarantine' items must be objects: {path.name}")

    if "history" not in data or not isinstance(data["history"], list):
        raise ValueError(f"MELD ledger 'history' must be a JSON array: {path.name}")
    if not all(isinstance(item, dict) for item in data["history"]):
        raise ValueError(f"MELD ledger 'history' items must be objects: {path.name}")

    return {
        "schema_version": data.get("schema_version", MELD_LEDGER_SCHEMA),
        "revision": rev,
        "entries": copy.deepcopy(data["entries"]),
        "quarantine": copy.deepcopy(data["quarantine"]),
        "history": copy.deepcopy(data["history"]),
    }


def read_meld_ledger(ledger_path: str | Path) -> dict[str, Any]:
    """Read a MELD ledger JSON file or return a fresh empty schema dict."""
    path = Path(ledger_path)
    if not path.is_file():
        return _empty_ledger()
    try:
        return _read_ledger_strict(path)
    except ValueError:
        return _empty_ledger()


def apply_meld_candidate_atomic(
    ledger_path: str | Path,
    candidate: MeldCandidate | Mapping[str, Any],
    *,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    privacy_mode: str = "reject",
    forbidden_patterns: Sequence[str] = (),
    lock_timeout_s: float = _DEFAULT_LOCK_TIMEOUT_SECONDS,
) -> MeldClassification:
    """Thread-safe and process-safe atomic read-classify-write for one candidate."""
    path = Path(ledger_path)
    min_conf = _validate_min_confidence(min_confidence)
    with _acquire_ledger_lock(path, timeout_s=lock_timeout_s):
        ledger = _read_ledger_strict(path)
        expected_revision = int(ledger.get("revision", 0))

        cand_key = ""
        if isinstance(candidate, MeldCandidate) and isinstance(candidate.key, str):
            cand_key = candidate.key
        elif isinstance(candidate, Mapping) and isinstance(candidate.get("key"), str):
            cand_key = candidate["key"]

        existing_entry = ledger["entries"].get(cand_key) if cand_key else None
        classification = classify_meld_candidate(
            candidate,
            existing_entry,
            min_confidence=min_conf,
            privacy_mode=privacy_mode,
            forbidden_patterns=forbidden_patterns,
        )

        outcome = classification.outcome
        if outcome in (MeldOutcome.FAST_ACCEPT, MeldOutcome.SEMANTIC_MERGE):
            if classification.merged_record is not None:
                _ok, persist_violations = scan_and_scrub_patch(
                    classification.merged_record,
                    mode="reject",
                    forbidden_patterns=forbidden_patterns,
                )
                if persist_violations:
                    raise ValueError(
                        "Refusing to persist merged_record containing hygiene violations"
                    )
                ledger["entries"][classification.candidate_key] = classification.merged_record
        elif outcome == MeldOutcome.QUARANTINE_CONFLICT:
            if classification.conflict_record is not None:
                _ok, persist_violations = scan_and_scrub_patch(
                    classification.conflict_record,
                    mode="reject",
                    forbidden_patterns=forbidden_patterns,
                )
                if persist_violations:
                    raise ValueError(
                        "Refusing to persist conflict_record containing hygiene violations"
                    )
                conflict_id = classification.conflict_record.get("conflict_id")
                existing_ids = {
                    item.get("conflict_id")
                    for item in ledger["quarantine"]
                    if isinstance(item, Mapping)
                }
                if conflict_id not in existing_ids:
                    ledger["quarantine"].append(classification.conflict_record)
        else:
            history_event = {
                "candidate_key": classification.candidate_key,
                "outcome": outcome.value,
                "reason": classification.reason,
                "timestamp_utc": _utc_now_iso(),
                "privacy_violations": list(classification.privacy_violations),
            }
            _ok, persist_violations = scan_and_scrub_patch(
                history_event,
                mode="reject",
                forbidden_patterns=forbidden_patterns,
            )
            if persist_violations:
                history_event["candidate_key"] = _redacted_key_placeholder(
                    classification.candidate_key
                )
            ledger["history"].append(history_event)

        # Compare-and-swap sanity check on revision before atomic write
        current_check = _read_ledger_strict(path)
        if int(current_check.get("revision", 0)) != expected_revision:
            raise RuntimeError("Concurrent ledger revision mismatch detected under lock")

        ledger["schema_version"] = MELD_LEDGER_SCHEMA
        ledger["revision"] = expected_revision + 1
        _atomic_write_json(path, ledger)
        return classification


def _load_candidates_from_ledger(ledger_path: Path) -> list[MeldCandidate]:
    ledger = _read_ledger_strict(ledger_path)
    entries = ledger.get("entries", {})
    if not isinstance(entries, Mapping):
        return []
    candidates: list[MeldCandidate] = []
    for key in sorted(entries.keys(), key=str):
        entry = entries[key]
        if not isinstance(entry, Mapping):
            continue
        prov_list = _dedupe_merge_strings(
            [entry.get("provenance_digest")]
            if isinstance(entry.get("provenance_digest"), str)
            else [],
            entry.get("provenance_digests", []),
        )
        prov_digest = prov_list[0] if prov_list else None
        sources = _normalize_str_list(entry.get("sources", []))
        source_id = sources[0] if sources else "local"
        meta = (
            copy.deepcopy(dict(entry.get("metadata", {})))
            if isinstance(entry.get("metadata"), Mapping)
            else {}
        )
        if len(prov_list) > 1 or (prov_list and "provenance_digests" in meta):
            meta["provenance_digests"] = prov_list
        if len(sources) > 1 or (sources and "sources" in meta):
            meta["sources"] = sources
        candidates.append(
            MeldCandidate(
                key=str(entry.get("key", key)),
                value=copy.deepcopy(entry.get("value")),
                kind=str(entry.get("kind", "knowledge_capsule")),
                version=entry.get("version", 1),
                confidence=entry.get("confidence"),
                provenance_digest=prov_digest,
                receipts=tuple(_normalize_str_list(entry.get("receipts", []))),
                source_id=source_id,
                metadata=meta,
                claim_polarity=entry.get("claim_polarity"),
                timestamp_utc=str(entry.get("timestamp_utc", "")),
            )
        )
    return candidates


def sync_worktree_ledgers(
    source_ops_dir: str | Path,
    target_ops_dir: str | Path,
    *,
    candidates: Sequence[MeldCandidate | Mapping[str, Any]] | None = None,
    repo_root: str | Path | None = None,
    target_peer: str | Path | None = None,
    cross_project: bool = False,
    global_consent_path: str | Path | None = None,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    privacy_mode: str = "reject",
    forbidden_patterns: Sequence[str] = (),
) -> MeldSyncResult:
    """Sync MELD candidates from source ``.ops/`` to target ``.ops/`` ledger."""
    min_conf = _validate_min_confidence(min_confidence)
    src_ops = Path(source_ops_dir)
    dst_ops = Path(target_ops_dir)
    effective_root = Path(repo_root).resolve() if repo_root is not None else src_ops.resolve().parent
    effective_peer = target_peer if target_peer is not None else dst_ops.resolve().parent

    require_cross = _is_distinct_cross_project(
        src_ops,
        dst_ops,
        repo_root=effective_root,
        target_peer=target_peer,
        cross_project=cross_project,
    )
    consent = check_meld_consent_gate(
        effective_root,
        target_peer=effective_peer,
        global_consent_path=global_consent_path,
        require_cross_project=require_cross,
    )

    counts = _empty_outcome_counts()
    if not consent.allowed:
        contract, effect = build_meld_decision_pair(
            action="sync.blocked",
            consumer_id="fractalpus.federation_meld.sync",
            before="sync_requested",
            after=f"blocked:{consent.reason}",
            receipt_id=f"meld-block-{_short_sha256({'r': consent.reason, 'p': str(effective_peer)})}",
            effective=True,
            claimed_state="BLOCKED",
        )
        return MeldSyncResult(
            status="blocked",
            consent=consent,
            classifications=(),
            counts=counts,
            exported_bytes=0,
            ledger_path=None,
            quarantine_count=0,
            decision_contract=contract,
            decision_effect=effect,
        )

    if candidates is None:
        items: Sequence[MeldCandidate | Mapping[str, Any]] = _load_candidates_from_ledger(
            src_ops / MELD_LEDGER_FILENAME
        )
    else:
        items = candidates

    target_ledger_path = dst_ops / MELD_LEDGER_FILENAME
    classifications: list[MeldClassification] = []
    exported_bytes = 0

    for item in items:
        classification = apply_meld_candidate_atomic(
            target_ledger_path,
            item,
            min_confidence=min_conf,
            privacy_mode=privacy_mode,
            forbidden_patterns=forbidden_patterns,
        )
        classifications.append(classification)
        counts[classification.outcome.value] = counts.get(classification.outcome.value, 0) + 1
        if classification.merged_record is not None:
            exported_bytes += len(_canonical_json_bytes(classification.merged_record))
        elif classification.conflict_record is not None:
            exported_bytes += len(_canonical_json_bytes(classification.conflict_record))

    quarantine_count = counts.get(MeldOutcome.QUARANTINE_CONFLICT.value, 0)
    from fractalpus.federation_meld.native_meld_sync_bridge import evaluate_meld_sync

    verdict = evaluate_meld_sync(
        {
            "fast_accept": counts.get(MeldOutcome.FAST_ACCEPT.value, 0),
            "semantic_merge": counts.get(MeldOutcome.SEMANTIC_MERGE.value, 0),
            "quarantine_conflict": quarantine_count,
            "reject_regression": counts.get(MeldOutcome.REJECT_REGRESSION.value, 0),
            "hold_needs_evidence": counts.get(MeldOutcome.HOLD_NEEDS_EVIDENCE.value, 0),
            "expected_revision": 0,
            "current_revision": 0,
            "consent_allowed": consent.allowed,
        }
    )
    status = str(verdict.get("status", "ok"))
    if status not in {"ok", "partial", "quarantined", "blocked"}:
        status = "ok"

    contract, effect = build_meld_decision_pair(
        action="sync.complete",
        consumer_id="fractalpus.federation_meld.sync",
        before=f"candidates:{len(items)}",
        after=f"status:{status}:bytes:{exported_bytes}",
        receipt_id=f"meld-sync-{_short_sha256({'s': status, 'c': counts, 'b': exported_bytes})}",
        effective=True,
        claimed_state="EFFECTIVE",
    )

    return MeldSyncResult(
        status=status,
        consent=consent,
        classifications=tuple(classifications),
        counts=counts,
        exported_bytes=exported_bytes,
        ledger_path=str(target_ledger_path) if classifications else (
            str(target_ledger_path) if target_ledger_path.is_file() else None
        ),
        quarantine_count=quarantine_count,
        decision_contract=contract,
        decision_effect=effect,
    )
