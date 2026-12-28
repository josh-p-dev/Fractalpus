"""Fast S0 trajectory & telemetry motif miner with security airlock gating.

Streams bounded tails of JSONL operational logs, normalizes volatile tokens
into canonical placeholders, fingerprints repeated steps/sequences, and runs
every candidate through Fractalpus's constitutional security organs before
exposing any sample trace downstream.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.constitution_kernel import (
    AirlockViolationError,
    check_airlock,
    detect_prompt_injection,
    fence_untrusted_content,
)

SECURITY_PROMOTION_DENIED = "SECURITY_PROMOTION_DENIED"

DEFAULT_LOG_PATHS: tuple[Path, ...] = (
    Path(".ops/rsi/events.jsonl"),
    Path(".ops/capability_gaps.jsonl"),
    Path(".ops/trajectories.wal.jsonl"),
)
DEFAULT_TELEMETRY_DIR = Path(".ops/telemetry")

_STEP_FIELDS: tuple[str, ...] = (
    "normalized_signature",
    "command",
    "cmd",
    "argv",
    "tool",
    "action",
    "event",
    "step",
    "steps",
    "error",
    "message",
    "workflow",
    "gap",
    "reason",
)

# Precompiled normalization regexes (applied in order).
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\(?:[^\s\"'<>|*?]+\\?)*")
_POSIX_PATH_RE = re.compile(r"(?<![A-Za-z0-9:<>])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*")
_HEX_SHA_RE = re.compile(r"\b(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,40}\b")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_WHITESPACE_RE = re.compile(r"\s+")

# Fast supplemental local airlock check for common secrets & forbidden paths.
_LOCAL_SECRET_OR_PATH_RE = re.compile(
    r"(?:"
    r"\bsk-[A-Za-z0-9_-]{8,}\b"
    r"|\bgh[pousr]_[A-Za-z0-9]{12,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|-----BEGIN\s+(?:[A-Z0-9 ]+\s+)?PRIVATE KEY-----"
    r"|(?<![A-Za-z0-9_-])\.env(?:\.[A-Za-z0-9_-]+)?(?![A-Za-z0-9_-])"
    r")",
    re.IGNORECASE,
)

_FAILURE_STATUSES = frozenset(
    {"error", "err", "fail", "failed", "failure", "timeout", "timed_out", "crash", "exception", "denied", "blocked"}
)


@dataclass
class MotifCandidate:
    """A recurring normalized step or multi-step sequence mined from logs."""

    motif_id: str
    fingerprint: str
    occurrences: int
    sample_steps: list[str]
    failure_rate: float
    avg_latency_ms: float
    fenced_trace: str
    airlock_clean: bool
    injection_detected: bool
    security_reason: str | None
    source_files: list[str]
    mining_ms: float


class _Bucket:
    __slots__ = (
        "normalized_steps",
        "raw_samples",
        "occurrences",
        "failures",
        "latency_sum",
        "latency_count",
        "source_files",
    )

    def __init__(self, normalized_steps: tuple[str, ...]) -> None:
        self.normalized_steps = normalized_steps
        self.raw_samples: list[str] = []
        self.occurrences = 0
        self.failures = 0
        self.latency_sum = 0.0
        self.latency_count = 0
        self.source_files: set[str] = set()

    def record(
        self,
        *,
        raw_steps: Sequence[str],
        failed: bool,
        latency_ms: float | None,
        source_file: str,
    ) -> None:
        self.occurrences += 1
        if failed:
            self.failures += 1
        if latency_ms is not None:
            self.latency_sum += latency_ms
            self.latency_count += 1
        self.source_files.add(source_file)
        if not self.raw_samples:
            self.raw_samples = [str(s) for s in raw_steps]


def _compute_fingerprint(normalized_steps: Sequence[str]) -> str:
    payload = "\n".join(normalized_steps).encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()[:16]


def _is_failed_record(record: Mapping[str, Any]) -> bool:
    if record.get("error") or record.get("exception"):
        return True
    if record.get("ok") is False or record.get("success") is False:
        return True
    exit_code = record.get("exit_code")
    if isinstance(exit_code, int) and exit_code != 0:
        return True
    status = record.get("status")
    if isinstance(status, str) and status.strip().lower() in _FAILURE_STATUSES:
        return True
    return False


def _extract_latency_ms(record: Mapping[str, Any]) -> float | None:
    for key in ("latency_ms", "duration_ms", "elapsed_ms", "ms"):
        val = record.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            return float(val)
    for key in ("duration_s", "elapsed_s", "latency_s"):
        val = record.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            return float(val) * 1000.0
    return None


def _extract_raw_steps(record: Mapping[str, Any]) -> list[str]:
    steps_val = record.get("steps")
    if isinstance(steps_val, list) and steps_val:
        extracted: list[str] = []
        for item in steps_val:
            if isinstance(item, str) and item.strip():
                extracted.append(item.strip())
            elif isinstance(item, Mapping):
                sub = _extract_single_step(item)
                if sub:
                    extracted.append(sub)
        if extracted:
            return extracted

    single = _extract_single_step(record)
    return [single] if single else []


def _extract_single_step(record: Mapping[str, Any]) -> str:
    for field in _STEP_FIELDS:
        if field == "steps":
            continue
        val = record.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, Mapping):
            nested = val.get("command") or val.get("cmd") or val.get("name") or val.get("action")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return ""


def _read_tail_lines(path: Path, max_tail_bytes: int) -> list[str]:
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size <= 0:
        return []

    offset = max(0, size - max(1, max_tail_bytes))
    try:
        with path.open("rb") as fh:
            if offset > 0:
                fh.seek(offset)
            data = fh.read()
    except OSError:
        return []

    lines = data.splitlines()
    if offset > 0 and lines:
        # Discard potentially truncated first line after seeking mid-file.
        lines = lines[1:]

    return [line.decode("utf-8", errors="replace") for line in lines if line.strip()]


class MotifMiner:
    """Mine recurring operational motifs from bounded JSONL log tails."""

    def __init__(
        self,
        log_paths: Sequence[str | Path] | None = None,
        *,
        max_tail_bytes: int = 131072,
        min_occurrences: int = 2,
        max_candidates: int = 20,
    ) -> None:
        if log_paths is None:
            resolved: list[Path] = list(DEFAULT_LOG_PATHS)
            if DEFAULT_TELEMETRY_DIR.is_dir():
                resolved.extend(sorted(DEFAULT_TELEMETRY_DIR.glob("*.jsonl")))
            self.log_paths: list[Path] = resolved
        else:
            self.log_paths = [Path(p) for p in log_paths]

        self.max_tail_bytes = max(1, int(max_tail_bytes))
        self.min_occurrences = max(1, int(min_occurrences))
        self.max_candidates = max(0, int(max_candidates))

    def normalize_step(self, raw_step: str) -> str:
        """Replace volatile tokens (UUID, TS, path, SHA, number) with placeholders."""
        text = str(raw_step)
        text = _UUID_RE.sub("<UUID>", text)
        text = _ISO_TS_RE.sub("<TS>", text)
        text = _WIN_PATH_RE.sub("<PATH>", text)
        text = _POSIX_PATH_RE.sub("<PATH>", text)
        text = _HEX_SHA_RE.sub("<SHA>", text)
        text = _NUM_RE.sub("<NUM>", text)
        return _WHITESPACE_RE.sub(" ", text).strip()

    def _inspect_security(self, raw_text: str) -> tuple[bool, bool]:
        """Return ``(airlock_clean, injection_detected)`` for raw candidate text."""
        airlock_clean = True
        try:
            check_airlock(raw_text)
        except AirlockViolationError:
            airlock_clean = False
        if airlock_clean and _LOCAL_SECRET_OR_PATH_RE.search(raw_text):
            airlock_clean = False

        injection_hits = detect_prompt_injection(raw_text)
        injection_detected = bool(injection_hits)
        return airlock_clean, injection_detected

    def mine(self) -> list[MotifCandidate]:
        """Stream configured JSONL logs and return ranked ``MotifCandidate`` entries."""
        t0 = time.perf_counter()
        buckets: dict[str, _Bucket] = {}

        for path in self.log_paths:
            if not path.is_file():
                continue
            source_label = str(path)
            for line in _read_tail_lines(path, self.max_tail_bytes):
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(record, Mapping):
                    continue

                raw_steps = _extract_raw_steps(record)
                if not raw_steps:
                    continue

                norm_steps = tuple(s for s in (self.normalize_step(r) for r in raw_steps) if s)
                if not norm_steps:
                    continue

                fp = _compute_fingerprint(norm_steps)
                bucket = buckets.get(fp)
                if bucket is None:
                    bucket = _Bucket(norm_steps)
                    buckets[fp] = bucket

                bucket.record(
                    raw_steps=raw_steps,
                    failed=_is_failed_record(record),
                    latency_ms=_extract_latency_ms(record),
                    source_file=source_label,
                )

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        candidates: list[MotifCandidate] = []
        for fp, bucket in buckets.items():
            if bucket.occurrences < self.min_occurrences:
                continue

            raw_text = "\n".join(bucket.raw_samples)
            airlock_clean, injection_detected = self._inspect_security(raw_text)
            failure_rate = round(bucket.failures / bucket.occurrences, 4)
            avg_latency_ms = (
                round(bucket.latency_sum / bucket.latency_count, 3)
                if bucket.latency_count > 0
                else 0.0
            )

            if not airlock_clean or injection_detected:
                security_reason: str | None = SECURITY_PROMOTION_DENIED
                safe_steps = ["[REDACTED]"]
                fenced_trace = fence_untrusted_content(
                    f"[REDACTED: {SECURITY_PROMOTION_DENIED}]",
                    label="motif_trace",
                )
            else:
                security_reason = None
                safe_steps = list(bucket.raw_samples)
                fenced_trace = fence_untrusted_content(raw_text, label="motif_trace")

            candidates.append(
                MotifCandidate(
                    motif_id=f"motif-{fp[:12]}",
                    fingerprint=fp,
                    occurrences=bucket.occurrences,
                    sample_steps=safe_steps,
                    failure_rate=failure_rate,
                    avg_latency_ms=avg_latency_ms,
                    fenced_trace=fenced_trace,
                    airlock_clean=airlock_clean,
                    injection_detected=injection_detected,
                    security_reason=security_reason,
                    source_files=sorted(bucket.source_files),
                    mining_ms=elapsed_ms,
                )
            )

        candidates.sort(
            key=lambda c: (
                not (c.airlock_clean and not c.injection_detected),
                -c.occurrences,
                -c.failure_rate,
                -c.avg_latency_ms,
                c.fingerprint,
            )
        )
        if self.max_candidates > 0:
            return candidates[: self.max_candidates]
        return [] if self.max_candidates == 0 else candidates


def _iter_existing_logs(paths: Iterable[Path]) -> list[Path]:
    return [p for p in paths if p.is_file()]


__all__ = [
    "DEFAULT_LOG_PATHS",
    "DEFAULT_TELEMETRY_DIR",
    "MotifCandidate",
    "MotifMiner",
    "SECURITY_PROMOTION_DENIED",
]
