"""Cryptographically signed, SHA-256-chained Release-Over-Release Pareto Leaderboard.

Pure Python 3.10+ standard library implementation with zero third-party runtime
dependencies. Records release evaluation metrics in an append-only, hash-chained
JSONL ledger, verifies chain integrity fail-closed, computes the multi-objective
Pareto frontier across ``(quality↑, latency↓, cost↓, parallelism↑)``, flags
release-over-release regressions honestly, and ingests ``singularity_arena``
``ReleaseRunReceipt`` JSON artifacts directly.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import math
import os
import re
import statistics
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from fractalpus.arena_v2.evalue_gate_v2 import (
    GateDecision,
    GateVerdictReceipt,
    MultiMetricEValueGateV2,
)
from fractalpus.arena_v2.procedural_mutator import (
    ContaminationAuditor,
    MutatedHoldoutInstance,
    OverlapReport,
    derive_release_seed,
)

GENESIS_HASH = "GENESIS"
SCHEMA_VERSION = "1.0"
DEFAULT_LEDGER_FILENAME = "pareto_leaderboard.jsonl"
HMAC_ENV_VAR = "FRACTALPUS_LEADERBOARD_HMAC_KEY"
_LOCK_TIMEOUT_SEC = 10.0
_LOCK_POLL_INTERVAL_SEC = 0.02
_REPLACE_MAX_RETRIES = 6
_REPLACE_BASE_DELAY_SEC = 0.02

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_SEMVER_RE = re.compile(
    r"^v?(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<prerelease>[0-9A-Za-z.-]+))?(?:\+(?P<build>[0-9A-Za-z.-]+))?$"
)


def _is_valid_sha256_hex(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA256_HEX_RE.fullmatch(value))


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _hmac_sha256_canonical(obj: Any, key: str) -> str:
    return hmac.new(
        key.encode("utf-8"),
        _canonical_json(obj).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def parse_semver(tag: str) -> tuple[int, int, int, int, str]:
    """Parse a SemVer tag into a sortable tuple.

    Stable releases sort after prereleases of the same ``(major, minor, patch)``.
    Raises ``ValueError`` if ``tag`` is not valid SemVer.
    """
    m = _SEMVER_RE.match(tag.strip())
    if not m:
        raise ValueError(f"Invalid SemVer release tag: {tag!r}")
    major = int(m.group("major"))
    minor = int(m.group("minor"))
    patch = int(m.group("patch"))
    prerelease = m.group("prerelease") or ""
    is_stable = 1 if not prerelease else 0
    return (major, minor, patch, is_stable, prerelease)


def _resolve_signing_key(signing_key: str | None) -> str | None:
    if signing_key is not None:
        return signing_key if signing_key else None
    env_val = os.environ.get(HMAC_ENV_VAR, "")
    return env_val if env_val else None


def _validate_finite(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return fval


def _lock_file_handle(handle: Any, timeout_sec: float = _LOCK_TIMEOUT_SEC) -> None:
    """Acquire an exclusive cross-platform lock on an open binary file handle."""
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    if os.name != "nt":
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        return
    deadline = time.monotonic() + timeout_sec
    while True:
        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out acquiring leaderboard lock after {timeout_sec:.1f}s"
                )
            time.sleep(_LOCK_POLL_INTERVAL_SEC)


def _unlock_file_handle(handle: Any) -> None:
    """Release an exclusive cross-platform lock on an open binary file handle."""
    if os.name == "nt":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _replace_with_retry(src: str, dst: Path) -> None:
    """Atomically replace ``dst`` with ``src`` with bounded retries on Windows."""
    for attempt in range(_REPLACE_MAX_RETRIES):
        try:
            os.replace(src, dst)
            return
        except (PermissionError, OSError):
            if attempt + 1 >= _REPLACE_MAX_RETRIES:
                raise
            time.sleep(_REPLACE_BASE_DELAY_SEC * (attempt + 1))


def _sign_draft(
    draft: SignedLeaderboardEntry,
    signing_key: str | None,
) -> SignedLeaderboardEntry:
    """Compute SHA-256 entry hash and optional HMAC-SHA256 for a draft entry."""
    entry_hash = draft.compute_entry_hash()
    resolved_key = _resolve_signing_key(signing_key)
    with_hash = SignedLeaderboardEntry(
        entry_index=draft.entry_index,
        release_tag=draft.release_tag,
        commit_sha=draft.commit_sha,
        recorded_utc=draft.recorded_utc,
        metrics=draft.metrics,
        evidence_sha256=draft.evidence_sha256,
        evidence_class=draft.evidence_class,
        prev_hash=draft.prev_hash,
        entry_hash=entry_hash,
        hmac_sha256=None,
    )
    if resolved_key is None:
        return with_hash
    return SignedLeaderboardEntry(
        entry_index=with_hash.entry_index,
        release_tag=with_hash.release_tag,
        commit_sha=with_hash.commit_sha,
        recorded_utc=with_hash.recorded_utc,
        metrics=with_hash.metrics,
        evidence_sha256=with_hash.evidence_sha256,
        evidence_class=with_hash.evidence_class,
        prev_hash=with_hash.prev_hash,
        entry_hash=with_hash.entry_hash,
        hmac_sha256=with_hash.compute_hmac(resolved_key),
    )


def _check_entry_integrity(
    idx: int,
    entry: SignedLeaderboardEntry,
    expected_prev: str,
    resolved_key: str | None,
    require_hmac: bool,
) -> str | None:
    """Return an error message if ``entry`` fails chain, hash, or HMAC checks."""
    if entry.entry_index != idx:
        return (
            f"Entry index mismatch at line {idx}: expected {idx}, "
            f"got {entry.entry_index} (possible deletion, insertion, or reordering)"
        )
    if not isinstance(entry.prev_hash, str) or not entry.prev_hash:
        return (
            f"Missing or empty prev_hash at index {idx} ({entry.release_tag})"
        )
    if expected_prev != GENESIS_HASH and not _is_valid_sha256_hex(entry.prev_hash):
        return (
            f"Malformed prev_hash at index {idx} ({entry.release_tag}): "
            f"expected 64-char lowercase hex SHA-256"
        )
    if not hmac.compare_digest(entry.prev_hash, expected_prev):
        return (
            f"Chain link broken at index {idx}: expected prev_hash="
            f"{expected_prev[:12]}..., got {entry.prev_hash[:12]}..."
        )
    if not _is_valid_sha256_hex(entry.entry_hash):
        return (
            f"Missing or malformed entry_hash at index {idx} ({entry.release_tag}): "
            f"expected 64-char lowercase hex SHA-256"
        )
    recomputed_hash = entry.compute_entry_hash()
    if not hmac.compare_digest(entry.entry_hash, recomputed_hash):
        return (
            f"Hash mismatch at index {idx} ({entry.release_tag}): "
            f"expected {recomputed_hash[:12]}..., got {entry.entry_hash[:12]}..."
        )
    if entry.hmac_sha256 is not None and not _is_valid_sha256_hex(entry.hmac_sha256):
        return (
            f"Malformed HMAC signature at index {idx} ({entry.release_tag}): "
            f"expected 64-char lowercase hex SHA-256"
        )
    if require_hmac and entry.hmac_sha256 is None:
        return f"Missing required HMAC signature at index {idx} ({entry.release_tag})"
    if resolved_key is not None and entry.hmac_sha256 is not None:
        expected_hmac = entry.compute_hmac(resolved_key)
        if not hmac.compare_digest(entry.hmac_sha256, expected_hmac):
            return f"HMAC verification failed at index {idx} ({entry.release_tag})"
    elif require_hmac and resolved_key is None:
        return (
            f"HMAC verification required at index {idx} but no signing key was supplied"
        )
    return None


def _check_holdout_novelty(
    prev_holdouts: Sequence[MutatedHoldoutInstance] | None,
    new_holdouts: Sequence[MutatedHoldoutInstance] | None,
    *,
    overlap_threshold: float,
    contamination_auditor: ContaminationAuditor | None,
    strict_required: bool,
) -> tuple[bool, float, str | None]:
    """Evaluate holdout novelty and fail closed when strict checks require holdouts."""
    has_holdouts = bool(prev_holdouts) and bool(new_holdouts)
    if not has_holdouts:
        if strict_required:
            return (False, 0.0, "missing_holdout_sequences")
        return (True, 0.0, None)
    auditor = (
        contamination_auditor
        if contamination_auditor is not None
        else ContaminationAuditor()
    )
    overlap: OverlapReport = auditor.measure_overlap(
        prev_holdouts,  # type: ignore[arg-type]
        new_holdouts,  # type: ignore[arg-type]
        threshold=overlap_threshold,
    )
    if not overlap.novel:
        return (False, overlap.max_jaccard, "contamination_overlap_violation")
    return (True, overlap.max_jaccard, None)


def _evaluate_promotion_verdict(
    *,
    evalue_verdict: GateVerdictReceipt | None,
    evalue_gate: MultiMetricEValueGateV2 | None,
    baseline_metrics: Mapping[str, float] | None,
    candidate_metrics: Mapping[str, float] | None,
    critical_checks_ok: bool,
) -> GateVerdictReceipt:
    """Resolve the E-Value Gate v2 verdict for a candidate promotion."""
    if evalue_verdict is not None:
        return evalue_verdict
    gate = evalue_gate if evalue_gate is not None else MultiMetricEValueGateV2()
    if baseline_metrics is not None and candidate_metrics is not None:
        gate.update_pair(baseline_metrics, candidate_metrics)
    return gate.evaluate(critical_checks_ok=critical_checks_ok)


@dataclass(frozen=True)
class ReleaseMetrics:
    """Multi-objective release performance metrics.

    Optimization directions:
      - ``quality_score``: higher is better (``0.0 <= quality_score <= 1.0``)
      - ``median_latency_ms``: lower is better (``> 0.0``)
      - ``cost_per_task_usd``: lower is better (``>= 0.0``)
      - ``effective_parallelism``: higher is better (``> 0.0``)
    """

    quality_score: float
    median_latency_ms: float
    cost_per_task_usd: float
    effective_parallelism: float
    extra_metrics: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        q = _validate_finite("quality_score", self.quality_score)
        lat = _validate_finite("median_latency_ms", self.median_latency_ms)
        cost = _validate_finite("cost_per_task_usd", self.cost_per_task_usd)
        par = _validate_finite("effective_parallelism", self.effective_parallelism)

        if not (0.0 <= q <= 1.0):
            raise ValueError(f"quality_score must be in [0.0, 1.0], got {q}")
        if lat <= 0.0:
            raise ValueError(f"median_latency_ms must be > 0, got {lat}")
        if cost < 0.0:
            raise ValueError(f"cost_per_task_usd must be >= 0, got {cost}")
        if par <= 0.0:
            raise ValueError(f"effective_parallelism must be > 0, got {par}")

        cleaned_extra: dict[str, float] = {}
        for k, v in dict(self.extra_metrics).items():
            cleaned_extra[str(k)] = _validate_finite(f"extra_metrics[{k!r}]", v)

        object.__setattr__(self, "quality_score", q)
        object.__setattr__(self, "median_latency_ms", lat)
        object.__setattr__(self, "cost_per_task_usd", cost)
        object.__setattr__(self, "effective_parallelism", par)
        object.__setattr__(self, "extra_metrics", cleaned_extra)

    def to_dict(self) -> dict[str, Any]:
        return {
            "quality_score": self.quality_score,
            "median_latency_ms": self.median_latency_ms,
            "cost_per_task_usd": self.cost_per_task_usd,
            "effective_parallelism": self.effective_parallelism,
            "extra_metrics": dict(sorted(self.extra_metrics.items())),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReleaseMetrics:
        return cls(
            quality_score=data["quality_score"],
            median_latency_ms=data["median_latency_ms"],
            cost_per_task_usd=data["cost_per_task_usd"],
            effective_parallelism=data["effective_parallelism"],
            extra_metrics={
                str(k): _validate_finite(f"extra_metrics[{k!r}]", v)
                for k, v in dict(data.get("extra_metrics") or {}).items()
            },
        )

    def dominates(self, other: ReleaseMetrics) -> bool:
        """Return True iff ``self`` Pareto-dominates ``other``.

        ``self`` dominates ``other`` when ``self`` is at least as good on all
        four primary objectives and strictly better on at least one.
        """
        at_least_as_good = (
            self.quality_score >= other.quality_score
            and self.median_latency_ms <= other.median_latency_ms
            and self.cost_per_task_usd <= other.cost_per_task_usd
            and self.effective_parallelism >= other.effective_parallelism
        )
        strictly_better = (
            self.quality_score > other.quality_score
            or self.median_latency_ms < other.median_latency_ms
            or self.cost_per_task_usd < other.cost_per_task_usd
            or self.effective_parallelism > other.effective_parallelism
        )
        return at_least_as_good and strictly_better


@dataclass(frozen=True)
class SignedLeaderboardEntry:
    """Single cryptographically chained entry in the Pareto leaderboard."""

    entry_index: int
    release_tag: str
    commit_sha: str
    recorded_utc: str
    metrics: ReleaseMetrics
    evidence_sha256: str
    evidence_class: str
    prev_hash: str
    entry_hash: str
    hmac_sha256: str | None = None

    def canonical_payload(self) -> dict[str, Any]:
        """Payload covered by ``entry_hash`` and optional ``hmac_sha256``."""
        return {
            "schema_version": SCHEMA_VERSION,
            "entry_index": self.entry_index,
            "release_tag": self.release_tag,
            "commit_sha": self.commit_sha,
            "recorded_utc": self.recorded_utc,
            "metrics": self.metrics.to_dict(),
            "evidence_sha256": self.evidence_sha256,
            "evidence_class": self.evidence_class,
            "prev_hash": self.prev_hash,
        }

    def compute_entry_hash(self) -> str:
        return _sha256_canonical(self.canonical_payload())

    def compute_hmac(self, signing_key: str) -> str:
        return _hmac_sha256_canonical(
            {
                "payload": self.canonical_payload(),
                "entry_hash": self.entry_hash,
            },
            signing_key,
        )

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "entry_index": self.entry_index,
            "release_tag": self.release_tag,
            "commit_sha": self.commit_sha,
            "recorded_utc": self.recorded_utc,
            "metrics": self.metrics.to_dict(),
            "evidence_sha256": self.evidence_sha256,
            "evidence_class": self.evidence_class,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
        }
        if self.hmac_sha256 is not None:
            data["hmac_sha256"] = self.hmac_sha256
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SignedLeaderboardEntry:
        raw_index = data["entry_index"]
        if isinstance(raw_index, bool) or not isinstance(raw_index, int):
            raise ValueError(f"entry_index must be an int, got {raw_index!r}")
        raw_hmac = data.get("hmac_sha256")
        if raw_hmac is not None and not isinstance(raw_hmac, str):
            raise ValueError(f"hmac_sha256 must be a string or None, got {raw_hmac!r}")
        return cls(
            entry_index=raw_index,
            release_tag=str(data["release_tag"]),
            commit_sha=str(data["commit_sha"]),
            recorded_utc=str(data["recorded_utc"]),
            metrics=ReleaseMetrics.from_dict(data["metrics"]),
            evidence_sha256=str(data["evidence_sha256"]),
            evidence_class=str(data["evidence_class"]),
            prev_hash=str(data["prev_hash"]),
            entry_hash=str(data["entry_hash"]),
            hmac_sha256=raw_hmac,
        )


@dataclass(frozen=True)
class ChainVerificationReport:
    """Result of fail-closed cryptographic chain verification."""

    valid: bool
    entry_count: int
    head_hash: str
    offending_index: int | None = None
    reason: str = "ok"
    checked_hmac: bool = False
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "entry_count": self.entry_count,
            "head_hash": self.head_hash,
            "offending_index": self.offending_index,
            "reason": self.reason,
            "checked_hmac": self.checked_hmac,
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class ReleaseDelta:
    """Release-over-release metric comparison between consecutive entries."""

    from_tag: str
    to_tag: str
    quality_delta: float
    latency_delta_ms: float
    cost_delta_usd: float
    parallelism_delta: float
    pareto_dominant_jump: bool
    regressed_metrics: tuple[str, ...]

    @property
    def has_regression(self) -> bool:
        return bool(self.regressed_metrics)

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_tag": self.from_tag,
            "to_tag": self.to_tag,
            "quality_delta": round(self.quality_delta, 6),
            "latency_delta_ms": round(self.latency_delta_ms, 6),
            "cost_delta_usd": round(self.cost_delta_usd, 6),
            "parallelism_delta": round(self.parallelism_delta, 6),
            "pareto_dominant_jump": self.pareto_dominant_jump,
            "has_regression": self.has_regression,
            "regressed_metrics": list(self.regressed_metrics),
        }


@dataclass(frozen=True)
class MonotonicityReport:
    """Honest release-over-release progression and regression summary."""

    monotonic_overall: bool
    total_transitions: int
    pareto_dominant_jumps: int
    regression_count: int
    deltas: tuple[ReleaseDelta, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "monotonic_overall": self.monotonic_overall,
            "total_transitions": self.total_transitions,
            "pareto_dominant_jumps": self.pareto_dominant_jumps,
            "regression_count": self.regression_count,
            "deltas": [d.to_dict() for d in self.deltas],
        }


class SignedParetoLeaderboard:
    """Append-only, SHA-256-chained Release-Over-Release Pareto Leaderboard."""

    def __init__(self, ledger_path: str | Path) -> None:
        self.ledger_path = Path(ledger_path)

    def _read_raw_lines(self) -> list[str]:
        if not self.ledger_path.exists():
            return []
        text = self.ledger_path.read_text(encoding="utf-8")
        return [line for line in text.splitlines() if line.strip()]

    def load_entries(self) -> list[SignedLeaderboardEntry]:
        """Load all entries from the JSONL ledger."""
        entries: list[SignedLeaderboardEntry] = []
        for idx, line in enumerate(self._read_raw_lines()):
            try:
                raw = json.loads(line)
                entries.append(SignedLeaderboardEntry.from_dict(raw))
            except Exception as exc:
                raise ValueError(
                    f"Malformed ledger entry at line {idx}: {type(exc).__name__}: {exc}"
                ) from exc
        return entries

    @contextlib.contextmanager
    def _ledger_lock(self) -> Iterator[None]:
        """Acquire an exclusive cross-platform lock around ledger RMW operations."""
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.ledger_path.parent / f".{self.ledger_path.name}.lock"
        with open(lock_path, "a+b") as handle:
            _lock_file_handle(handle)
            try:
                yield
            finally:
                _unlock_file_handle(handle)

    def _persist_entries_atomic(self, entries: list[SignedLeaderboardEntry]) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(_canonical_json(e.to_dict()) + "\n" for e in entries)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".pareto_leaderboard_",
            suffix=".tmp",
            dir=str(self.ledger_path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            _replace_with_retry(tmp_name, self.ledger_path)
        except BaseException:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def _verify_entries(
        self,
        entries: Sequence[SignedLeaderboardEntry],
        *,
        signing_key: str | None = None,
        require_hmac: bool = False,
    ) -> ChainVerificationReport:
        """Verify an in-memory sequence of entries without touching disk."""
        resolved_key = _resolve_signing_key(signing_key)
        checked_hmac = bool(resolved_key is not None or require_hmac)
        if not entries:
            return ChainVerificationReport(
                valid=True,
                entry_count=0,
                head_hash=GENESIS_HASH,
                offending_index=None,
                reason="ok (empty ledger)",
                checked_hmac=checked_hmac,
            )
        expected_prev = GENESIS_HASH
        head_hash = GENESIS_HASH
        for idx, entry in enumerate(entries):
            err = _check_entry_integrity(
                idx,
                entry,
                expected_prev,
                resolved_key,
                require_hmac,
            )
            if err is not None:
                return ChainVerificationReport(
                    valid=False,
                    entry_count=len(entries),
                    head_hash=head_hash,
                    offending_index=idx,
                    reason=err,
                    checked_hmac=checked_hmac,
                    errors=(err,),
                )
            expected_prev = entry.entry_hash
            head_hash = entry.entry_hash
        return ChainVerificationReport(
            valid=True,
            entry_count=len(entries),
            head_hash=head_hash,
            offending_index=None,
            reason="ok",
            checked_hmac=checked_hmac,
        )

    def _append_entry_locked(
        self,
        draft_base: SignedLeaderboardEntry,
        *,
        allow_backfill: bool,
        signing_key: str | None,
    ) -> tuple[SignedLeaderboardEntry | None, ChainVerificationReport]:
        """Validate existing chain and candidate entry in-memory before persisting.

        Caller MUST hold ``self._ledger_lock()``.
        """
        existing_report = self.verify_chain(signing_key=signing_key)
        if not existing_report.valid:
            return (None, existing_report)

        entries = self.load_entries()
        new_semver = parse_semver(draft_base.release_tag)
        if entries and not allow_backfill:
            last_tag = entries[-1].release_tag
            last_semver = parse_semver(last_tag)
            if new_semver <= last_semver:
                raise ValueError(
                    f"Non-monotonic release_tag {draft_base.release_tag!r} <= previous "
                    f"{last_tag!r}; pass allow_backfill=True to override."
                )

        prev_hash = entries[-1].entry_hash if entries else GENESIS_HASH
        draft = SignedLeaderboardEntry(
            entry_index=len(entries),
            release_tag=draft_base.release_tag,
            commit_sha=draft_base.commit_sha,
            recorded_utc=draft_base.recorded_utc,
            metrics=draft_base.metrics,
            evidence_sha256=draft_base.evidence_sha256,
            evidence_class=draft_base.evidence_class,
            prev_hash=prev_hash,
            entry_hash="",
            hmac_sha256=None,
        )
        final_entry = _sign_draft(draft, signing_key)
        candidate_entries = [*entries, final_entry]
        candidate_report = self._verify_entries(
            candidate_entries,
            signing_key=signing_key,
        )
        if not candidate_report.valid:
            return (None, candidate_report)

        self._persist_entries_atomic(candidate_entries)
        return (final_entry, candidate_report)

    def append_entry(
        self,
        *,
        release_tag: str,
        commit_sha: str,
        metrics: ReleaseMetrics,
        evidence_sha256: str,
        evidence_class: str = "sandbox_verified",
        recorded_utc: str | None = None,
        allow_backfill: bool = False,
        signing_key: str | None = None,
    ) -> SignedLeaderboardEntry:
        """Append a new signed entry to the hash-chained JSONL ledger.

        Verifies existing chain integrity (including HMAC when ``signing_key`` is
        set) and validates the candidate entry in-memory before persisting.
        """
        draft = SignedLeaderboardEntry(
            entry_index=0,
            release_tag=release_tag.strip(),
            commit_sha=commit_sha.strip(),
            recorded_utc=recorded_utc or _utc_now_iso(),
            metrics=metrics,
            evidence_sha256=evidence_sha256.strip(),
            evidence_class=evidence_class.strip(),
            prev_hash=GENESIS_HASH,
            entry_hash="",
            hmac_sha256=None,
        )
        with self._ledger_lock():
            final_entry, report = self._append_entry_locked(
                draft,
                allow_backfill=allow_backfill,
                signing_key=signing_key,
            )
        if final_entry is None:
            raise ValueError(
                f"Refusing to append to tampered ledger (offending_index="
                f"{report.offending_index}): {report.reason}"
            )
        return final_entry

    def append_verified_promotion(
        self,
        *,
        release_tag: str,
        commit_sha: str,
        metrics: ReleaseMetrics,
        evidence_sha256: str,
        baseline_metrics: Mapping[str, float] | None = None,
        candidate_metrics: Mapping[str, float] | None = None,
        evalue_gate: MultiMetricEValueGateV2 | None = None,
        evalue_verdict: GateVerdictReceipt | None = None,
        prev_holdouts: Sequence[MutatedHoldoutInstance] = (),
        new_holdouts: Sequence[MutatedHoldoutInstance] = (),
        overlap_threshold: float = 0.35,
        contamination_auditor: ContaminationAuditor | None = None,
        critical_checks_ok: bool = True,
        require_evalue_promote: bool = False,
        require_holdout_novelty: bool = False,
        evidence_class: str = "sandbox_verified",
        recorded_utc: str | None = None,
        allow_backfill: bool = False,
        signing_key: str | None = None,
    ) -> tuple[SignedLeaderboardEntry | None, dict[str, Any]]:
        """Gate a release promotion via E-Value Gate v2 and ContaminationAuditor before appending."""
        release_seed = derive_release_seed(release_tag)
        verdict = _evaluate_promotion_verdict(
            evalue_verdict=evalue_verdict,
            evalue_gate=evalue_gate,
            baseline_metrics=baseline_metrics,
            candidate_metrics=candidate_metrics,
            critical_checks_ok=critical_checks_ok,
        )
        # Keep statistical promotion and holdout novelty requirements orthogonal:
        # deterministic/native callers enforce e-value promotion without synthetic
        # holdout mutation pairs, while EvalFirewall opts into strict holdouts.
        strict_holdouts = bool(require_holdout_novelty)
        contamination_novel, overlap_max_jaccard, holdout_err = _check_holdout_novelty(
            prev_holdouts,
            new_holdouts,
            overlap_threshold=overlap_threshold,
            contamination_auditor=contamination_auditor,
            strict_required=strict_holdouts,
        )

        def _report(
            approved: bool,
            reason: str,
            chain_valid: bool | None,
            entry: SignedLeaderboardEntry | None,
        ) -> dict[str, Any]:
            return {
                "approved": approved,
                "reason": reason,
                "release_tag": release_tag,
                "release_seed": release_seed,
                "evalue_decision": verdict.decision.value,
                "evalue_receipt_sha256": verdict.receipt_sha256,
                "contamination_novel": contamination_novel,
                "overlap_max_jaccard": overlap_max_jaccard,
                "chain_valid": chain_valid,
                "entry_hash": entry.entry_hash if entry is not None else None,
            }

        if verdict.decision == GateDecision.AUTO_REVERT:
            return (None, _report(False, "evalue_gate_auto_revert", None, None))
        if require_evalue_promote and verdict.decision != GateDecision.PROMOTE:
            return (None, _report(False, "evalue_gate_not_promoted", None, None))
        if holdout_err is not None:
            return (None, _report(False, holdout_err, None, None))

        draft = SignedLeaderboardEntry(
            entry_index=0,
            release_tag=release_tag.strip(),
            commit_sha=commit_sha.strip(),
            recorded_utc=recorded_utc or _utc_now_iso(),
            metrics=metrics,
            evidence_sha256=evidence_sha256.strip(),
            evidence_class=evidence_class.strip(),
            prev_hash=GENESIS_HASH,
            entry_hash="",
            hmac_sha256=None,
        )
        with self._ledger_lock():
            entry, chain_report = self._append_entry_locked(
                draft,
                allow_backfill=allow_backfill,
                signing_key=signing_key,
            )
        if not chain_report.valid or entry is None:
            return (None, _report(False, "chain_verification_failed", False, None))
        return (entry, _report(True, "approved", chain_report.valid, entry))

    def verify_chain(
        self,
        *,
        signing_key: str | None = None,
        require_hmac: bool = False,
    ) -> ChainVerificationReport:
        """Fail-closed cryptographic verification of every link in the ledger."""
        raw_lines = self._read_raw_lines()
        resolved_key = _resolve_signing_key(signing_key)
        checked_hmac = bool(resolved_key is not None or require_hmac)
        if not raw_lines:
            return ChainVerificationReport(
                valid=True,
                entry_count=0,
                head_hash=GENESIS_HASH,
                offending_index=None,
                reason="ok (empty ledger)",
                checked_hmac=checked_hmac,
            )

        expected_prev = GENESIS_HASH
        head_hash = GENESIS_HASH
        for idx, line in enumerate(raw_lines):
            try:
                raw = json.loads(line)
                if not isinstance(raw, dict):
                    raise TypeError("Entry must be a JSON object")
                entry = SignedLeaderboardEntry.from_dict(raw)
            except Exception as exc:
                reason = f"Malformed entry at index {idx}: {type(exc).__name__}: {exc}"
                return ChainVerificationReport(
                    valid=False,
                    entry_count=len(raw_lines),
                    head_hash=head_hash,
                    offending_index=idx,
                    reason=reason,
                    checked_hmac=checked_hmac,
                    errors=(reason,),
                )
            err = _check_entry_integrity(
                idx,
                entry,
                expected_prev,
                resolved_key,
                require_hmac,
            )
            if err is not None:
                return ChainVerificationReport(
                    valid=False,
                    entry_count=len(raw_lines),
                    head_hash=head_hash,
                    offending_index=idx,
                    reason=err,
                    checked_hmac=checked_hmac,
                    errors=(err,),
                )
            expected_prev = entry.entry_hash
            head_hash = entry.entry_hash

        return ChainVerificationReport(
            valid=True,
            entry_count=len(raw_lines),
            head_hash=head_hash,
            offending_index=None,
            reason="ok",
            checked_hmac=checked_hmac,
        )

    def compute_pareto_frontier(self) -> list[SignedLeaderboardEntry]:
        """Compute the multi-objective non-dominated Pareto frontier.

        An entry is on the frontier iff no other entry in the ledger
        Pareto-dominates it across ``(quality↑, latency↓, cost↓, parallelism↑)``.
        """
        entries = self.load_entries()
        frontier: list[SignedLeaderboardEntry] = []
        for idx, candidate in enumerate(entries):
            dominated = any(
                other.metrics.dominates(candidate.metrics)
                for j, other in enumerate(entries)
                if j != idx
            )
            if not dominated:
                frontier.append(candidate)
        return frontier

    def check_monotonic_progress(self) -> MonotonicityReport:
        """Compute release-over-release deltas and honestly flag any regressions."""
        entries = self.load_entries()
        deltas: list[ReleaseDelta] = []
        pareto_jumps = 0
        regression_count = 0

        for prev, curr in zip(entries, entries[1:]):
            q_delta = curr.metrics.quality_score - prev.metrics.quality_score
            lat_delta = curr.metrics.median_latency_ms - prev.metrics.median_latency_ms
            cost_delta = curr.metrics.cost_per_task_usd - prev.metrics.cost_per_task_usd
            par_delta = (
                curr.metrics.effective_parallelism - prev.metrics.effective_parallelism
            )

            regressed: list[str] = []
            if q_delta < 0:
                regressed.append("quality_score")
            if lat_delta > 0:
                regressed.append("median_latency_ms")
            if cost_delta > 0:
                regressed.append("cost_per_task_usd")
            if par_delta < 0:
                regressed.append("effective_parallelism")

            dominant_jump = curr.metrics.dominates(prev.metrics)
            if dominant_jump:
                pareto_jumps += 1
            if regressed:
                regression_count += 1

            deltas.append(
                ReleaseDelta(
                    from_tag=prev.release_tag,
                    to_tag=curr.release_tag,
                    quality_delta=q_delta,
                    latency_delta_ms=lat_delta,
                    cost_delta_usd=cost_delta,
                    parallelism_delta=par_delta,
                    pareto_dominant_jump=dominant_jump,
                    regressed_metrics=tuple(regressed),
                )
            )

        return MonotonicityReport(
            monotonic_overall=(regression_count == 0),
            total_transitions=len(deltas),
            pareto_dominant_jumps=pareto_jumps,
            regression_count=regression_count,
            deltas=tuple(deltas),
        )

    def to_dict(
        self,
        *,
        signing_key: str | None = None,
        require_hmac: bool = False,
    ) -> dict[str, Any]:
        """Serialize the full leaderboard, verification report, frontier, and deltas."""
        verification = self.verify_chain(
            signing_key=signing_key,
            require_hmac=require_hmac,
        )
        entries = self.load_entries() if verification.valid else []
        frontier = self.compute_pareto_frontier() if verification.valid else []
        monotonicity = (
            self.check_monotonic_progress()
            if verification.valid
            else MonotonicityReport(
                monotonic_overall=False,
                total_transitions=0,
                pareto_dominant_jumps=0,
                regression_count=0,
                deltas=(),
            )
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "ledger_path": str(self.ledger_path),
            "verification": verification.to_dict(),
            "entries": [e.to_dict() for e in entries],
            "pareto_frontier": [e.to_dict() for e in frontier],
            "monotonicity": monotonicity.to_dict(),
        }

    def render_markdown(
        self,
        *,
        signing_key: str | None = None,
        require_hmac: bool = False,
    ) -> str:
        """Render a crisp Markdown leaderboard report with verification badge."""
        verification = self.verify_chain(
            signing_key=signing_key,
            require_hmac=require_hmac,
        )
        badge = "VERIFIED" if verification.valid else "TAMPERED"
        lines: list[str] = [
            "# Release-Over-Release Pareto Leaderboard",
            "",
            f"- **Chain Integrity:** `{badge}` (`{verification.entry_count}` entries, head `{verification.head_hash[:12]}`)",
        ]
        if not verification.valid:
            lines.append(
                f"- **Verification Failure:** index `{verification.offending_index}` — {verification.reason}"
            )
            return "\n".join(lines) + "\n"

        entries = self.load_entries()
        frontier = self.compute_pareto_frontier()
        frontier_hashes = {e.entry_hash for e in frontier}
        monotonicity = self.check_monotonic_progress()

        mono_label = (
            "MONOTONIC"
            if monotonicity.monotonic_overall
            else f"REGRESSIONS_DETECTED ({monotonicity.regression_count})"
        )
        lines.append(
            f"- **Progression:** `{mono_label}` "
            f"({monotonicity.pareto_dominant_jumps}/{monotonicity.total_transitions} Pareto-dominant jumps)"
        )
        lines.append("")

        if not entries:
            lines.append("_No releases recorded yet._")
            return "\n".join(lines) + "\n"

        lines.extend(
            [
                "## Pareto Frontier",
                "",
                "| Release | Commit | Quality ↑ | Latency (ms) ↓ | Cost ($/task) ↓ | Parallelism ↑ | Evidence | Hash |",
                "| :--- | :--- | ---: | ---: | ---: | ---: | :--- | :--- |",
            ]
        )
        for e in frontier:
            lines.append(
                f"| `{e.release_tag}` | `{e.commit_sha[:8]}` | "
                f"{e.metrics.quality_score:.4f} | {e.metrics.median_latency_ms:.2f} | "
                f"${e.metrics.cost_per_task_usd:.4f} | {e.metrics.effective_parallelism:.2f}x | "
                f"`{e.evidence_class}` | `{e.entry_hash[:12]}` |"
            )

        lines.extend(
            [
                "",
                "## All Recorded Releases",
                "",
                "| # | Release | Frontier | Quality ↑ | Latency (ms) ↓ | Cost ($/task) ↓ | Parallelism ↑ | Hash |",
                "| ---: | :--- | :---: | ---: | ---: | ---: | ---: | :--- |",
            ]
        )
        for e in entries:
            star = "YES" if e.entry_hash in frontier_hashes else "no"
            lines.append(
                f"| {e.entry_index} | `{e.release_tag}` | {star} | "
                f"{e.metrics.quality_score:.4f} | {e.metrics.median_latency_ms:.2f} | "
                f"${e.metrics.cost_per_task_usd:.4f} | {e.metrics.effective_parallelism:.2f}x | "
                f"`{e.entry_hash[:12]}` |"
            )

        if monotonicity.deltas:
            lines.extend(
                [
                    "",
                    "## Release-Over-Release Deltas",
                    "",
                    "| Transition | Δ Quality | Δ Latency (ms) | Δ Cost ($) | Δ Parallelism | Status |",
                    "| :--- | ---: | ---: | ---: | ---: | :--- |",
                ]
            )
            for d in monotonicity.deltas:
                if d.pareto_dominant_jump:
                    status = "PARETO_JUMP"
                elif d.has_regression:
                    status = "REGRESSION: " + ", ".join(d.regressed_metrics)
                else:
                    status = "TRADEOFF"
                lines.append(
                    f"| `{d.from_tag}` → `{d.to_tag}` | {d.quality_delta:+.4f} | "
                    f"{d.latency_delta_ms:+.2f} | {d.cost_delta_usd:+.4f} | "
                    f"{d.parallelism_delta:+.2f}x | {status} |"
                )

        return "\n".join(lines) + "\n"


def ingest_arena_receipt(
    receipt_path_or_dict: str | Path | Mapping[str, Any],
    *,
    ledger: SignedParetoLeaderboard | None = None,
    cost_per_task_usd: float | None = None,
    effective_parallelism: float | None = None,
    evidence_class: str = "sandbox_verified",
    allow_backfill: bool = False,
    signing_key: str | None = None,
) -> SignedLeaderboardEntry:
    """Ingest a ``singularity_arena.py`` ``ReleaseRunReceipt`` into a leaderboard entry.

    When ``ledger`` is provided, appends the entry atomically to ``ledger`` and
    returns the persisted ``SignedLeaderboardEntry``. When ``ledger`` is ``None``,
    returns a standalone ``GENESIS``-linked ``SignedLeaderboardEntry``.
    """
    if isinstance(receipt_path_or_dict, (str, Path)):
        raw = json.loads(Path(receipt_path_or_dict).read_text(encoding="utf-8"))
    elif isinstance(receipt_path_or_dict, Mapping):
        raw = dict(receipt_path_or_dict)
    else:
        raise TypeError(
            f"Expected path or mapping for arena receipt, got {type(receipt_path_or_dict).__name__}"
        )

    raw_version = str(raw.get("version") or raw.get("ref") or "").strip()
    if not raw_version:
        raise ValueError("Arena receipt missing 'version' / 'ref' field")
    release_tag = raw_version if raw_version.startswith("v") else f"v{raw_version}"
    commit_sha = str(raw.get("resolved_sha") or raw.get("commit_sha") or "unknown").strip()
    recorded_utc = str(raw.get("evaluated_utc") or _utc_now_iso())

    quality = float(raw.get("aggregate_pass_rate", 0.0))

    # Derive median task latency from domain task receipts when available,
    # falling back to total_wall_clock_ms.
    task_latencies: list[float] = []
    for domain in raw.get("domains") or []:
        for task in domain.get("tasks") or []:
            wc = task.get("wall_clock_ms")
            if wc is not None and float(wc) > 0:
                task_latencies.append(float(wc))
    if task_latencies:
        median_latency_ms = float(statistics.median(task_latencies))
    else:
        total_wc = float(raw.get("total_wall_clock_ms") or 1.0)
        median_latency_ms = max(total_wc, 0.001)

    resolved_cost = (
        float(cost_per_task_usd)
        if cost_per_task_usd is not None
        else float(raw.get("cost_per_task_usd", 0.0))
    )
    resolved_parallelism = (
        float(effective_parallelism)
        if effective_parallelism is not None
        else float(raw.get("effective_parallelism", 1.0))
    )

    evidence_sha256 = str(
        raw.get("receipt_sha256") or _sha256_canonical(raw)
    ).strip()

    extra: dict[str, float] = {
        "total_wall_clock_ms": float(raw.get("total_wall_clock_ms", 0.0)),
        "critical_checks_ok": 1.0 if raw.get("critical_checks_ok", True) else 0.0,
    }

    metrics = ReleaseMetrics(
        quality_score=quality,
        median_latency_ms=median_latency_ms,
        cost_per_task_usd=resolved_cost,
        effective_parallelism=resolved_parallelism,
        extra_metrics=extra,
    )

    if ledger is not None:
        return ledger.append_entry(
            release_tag=release_tag,
            commit_sha=commit_sha,
            metrics=metrics,
            evidence_sha256=evidence_sha256,
            evidence_class=evidence_class,
            recorded_utc=recorded_utc,
            allow_backfill=allow_backfill,
            signing_key=signing_key,
        )

    draft = SignedLeaderboardEntry(
        entry_index=0,
        release_tag=release_tag,
        commit_sha=commit_sha,
        recorded_utc=recorded_utc,
        metrics=metrics,
        evidence_sha256=evidence_sha256,
        evidence_class=evidence_class,
        prev_hash=GENESIS_HASH,
        entry_hash="",
        hmac_sha256=None,
    )
    entry_hash = draft.compute_entry_hash()
    resolved_key = _resolve_signing_key(signing_key)
    with_hash = SignedLeaderboardEntry(
        entry_index=draft.entry_index,
        release_tag=draft.release_tag,
        commit_sha=draft.commit_sha,
        recorded_utc=draft.recorded_utc,
        metrics=draft.metrics,
        evidence_sha256=draft.evidence_sha256,
        evidence_class=draft.evidence_class,
        prev_hash=draft.prev_hash,
        entry_hash=entry_hash,
        hmac_sha256=None,
    )
    hmac_sig = with_hash.compute_hmac(resolved_key) if resolved_key is not None else None
    return SignedLeaderboardEntry(
        entry_index=with_hash.entry_index,
        release_tag=with_hash.release_tag,
        commit_sha=with_hash.commit_sha,
        recorded_utc=with_hash.recorded_utc,
        metrics=with_hash.metrics,
        evidence_sha256=with_hash.evidence_sha256,
        evidence_class=with_hash.evidence_class,
        prev_hash=with_hash.prev_hash,
        entry_hash=with_hash.entry_hash,
        hmac_sha256=hmac_sig,
    )


__all__ = [
    "ChainVerificationReport",
    "DEFAULT_LEDGER_FILENAME",
    "GENESIS_HASH",
    "HMAC_ENV_VAR",
    "MonotonicityReport",
    "ReleaseDelta",
    "ReleaseMetrics",
    "SCHEMA_VERSION",
    "SignedLeaderboardEntry",
    "SignedParetoLeaderboard",
    "ingest_arena_receipt",
    "parse_semver",
]
