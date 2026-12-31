"""Append-only JSONL calibration store and threshold optimization.

Records evaluator predictions alongside ground-truth outcomes in strict
RFC-8259 JSONL format, flags malformed or out-of-range confidence scores as
suspicious without discarding the raw record, and computes an optimal
classification threshold maximizing F1 and Youden's J statistic once enough
accepted samples are collected.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any, Iterator, Mapping, Sequence
import warnings

if sys.platform == "win32":
    import msvcrt
else:  # pragma: no cover - POSIX branch
    import fcntl

from fractalpus.eval_firewall import SymmetricEProcess

__all__ = [
    "CalibrationRecord",
    "CalibrationStatus",
    "CalibrationStore",
    "EProcessVerdict",
    "OutcomeLabel",
    "SymmetricEProcess",
    "ThresholdUpdateResult",
    "brier_score",
    "check_saturation_confidence",
    "ece_10bin",
    "evaluate_paired_eprocess",
    "fit_bradley_terry_elo",
    "fit_irt_2pl",
]

_ISO_UTC_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]00:00)$"
)


class OutcomeLabel(str, Enum):
    """Confusion-matrix outcome label for a single evaluation record."""

    TP = "TP"
    FP = "FP"
    FN = "FN"
    TN = "TN"


class CalibrationStatus(str, Enum):
    """Validation status assigned to a recorded calibration entry."""

    ACCEPTED = "ACCEPTED"
    SUSPICIOUS = "SUSPICIOUS"


def _validate_iso_utc(timestamp_utc: Any, *, allow_none: bool = False) -> str:
    """Validate an ISO-8601 UTC timestamp string, optionally synthesizing now when None."""
    if timestamp_utc is None:
        if allow_none:
            return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        raise ValueError("timestamp_utc is required and must be an ISO-8601 UTC string.")
    if not isinstance(timestamp_utc, str):
        raise ValueError("timestamp_utc must be a string in ISO-8601 UTC format.")
    if not _ISO_UTC_RE.fullmatch(timestamp_utc):
        raise ValueError(f"Invalid ISO-8601 UTC timestamp format: {timestamp_utc!r}")
    normalized = (
        f"{timestamp_utc[:-1]}+00:00"
        if timestamp_utc.endswith("Z")
        else timestamp_utc
    )
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO-8601 UTC timestamp value: {timestamp_utc!r}") from exc
    if parsed.utcoffset() != timedelta(0):
        raise ValueError(f"timestamp_utc must have zero UTC offset: {timestamp_utc!r}")
    return timestamp_utc


def _is_valid_confidence(value: Any) -> bool:
    """Return True iff value is a non-bool finite number in [0.0, 1.0]."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and 0.0 <= value <= 1.0


def _validate_probability_outcomes(
    predictions: Sequence[float],
    outcomes: Sequence[int | float],
) -> tuple[list[float], list[float]]:
    """Validate non-empty, equal-length probability predictions and binary outcomes."""
    n_pred = len(predictions)
    n_out = len(outcomes)
    if n_pred == 0:
        raise ValueError("predictions and outcomes must be non-empty.")
    if n_pred != n_out:
        raise ValueError(
            f"predictions and outcomes must have equal length, got {n_pred} and {n_out}."
        )

    preds: list[float] = []
    for idx, p in enumerate(predictions):
        if isinstance(p, bool):
            raise ValueError(f"predictions[{idx}] must be a numeric probability, not bool.")
        if not isinstance(p, (int, float)):
            raise ValueError(
                f"predictions[{idx}] must be a float in [0.0, 1.0], got {type(p).__name__}."
            )
        try:
            pf = float(p)
        except OverflowError as exc:
            raise ValueError(f"predictions[{idx}] must be finite.") from exc
        if not math.isfinite(pf) or not (0.0 <= pf <= 1.0):
            raise ValueError(f"predictions[{idx}] must be finite and in [0.0, 1.0], got {p!r}.")
        preds.append(pf)

    ys: list[float] = []
    for idx, y in enumerate(outcomes):
        if isinstance(y, bool):
            raise ValueError(f"outcomes[{idx}] must be 0 or 1, not bool.")
        if not isinstance(y, (int, float)):
            raise ValueError(
                f"outcomes[{idx}] must be 0 or 1, got {type(y).__name__}."
            )
        try:
            yf = float(y)
        except OverflowError as exc:
            raise ValueError(f"outcomes[{idx}] must be finite.") from exc
        if not math.isfinite(yf) or yf not in (0.0, 1.0):
            raise ValueError(f"outcomes[{idx}] must be 0 or 1, got {y!r}.")
        ys.append(yf)

    return preds, ys


def brier_score(
    predictions: Sequence[float],
    outcomes: Sequence[int | float],
) -> float:
    """Compute the mean squared error (Brier score) for probability predictions."""
    preds, ys = _validate_probability_outcomes(predictions, outcomes)
    return sum((p - y) ** 2 for p, y in zip(preds, ys)) / len(preds)


def ece_10bin(
    predictions: Sequence[float],
    outcomes: Sequence[int | float],
    n_bins: int = 10,
) -> dict[str, Any]:
    """Compute Expected Calibration Error across equal-width bins in [0.0, 1.0]."""
    if isinstance(n_bins, bool) or not isinstance(n_bins, int) or n_bins < 1:
        raise ValueError(f"n_bins must be an integer >= 1, got {n_bins!r}.")
    preds, ys = _validate_probability_outcomes(predictions, outcomes)
    n = len(preds)

    bin_preds: list[list[float]] = [[] for _ in range(n_bins)]
    bin_ys: list[list[float]] = [[] for _ in range(n_bins)]
    for p, y in zip(preds, ys):
        idx = n_bins - 1 if p == 1.0 else min(n_bins - 1, int(p * n_bins))
        bin_preds[idx].append(p)
        bin_ys[idx].append(y)

    ece = 0.0
    bins: list[dict[str, Any]] = []
    for i in range(n_bins):
        lower = i / n_bins
        upper = (i + 1) / n_bins
        count = len(bin_preds[i])
        if count == 0:
            bins.append(
                {
                    "bin_idx": i,
                    "lower": lower,
                    "upper": upper,
                    "count": 0,
                    "mean_pred": None,
                    "empirical_rate": None,
                    "abs_gap": None,
                }
            )
            continue
        mean_pred = sum(bin_preds[i]) / count
        empirical_rate = sum(bin_ys[i]) / count
        abs_gap = abs(mean_pred - empirical_rate)
        ece += (count / n) * abs_gap
        bins.append(
            {
                "bin_idx": i,
                "lower": lower,
                "upper": upper,
                "count": count,
                "mean_pred": mean_pred,
                "empirical_rate": empirical_rate,
                "abs_gap": abs_gap,
            }
        )

    return {"ece": ece, "n": n, "bins": bins}


@contextmanager
def _advisory_file_lock(lock_path: Path, timeout: float = 2.0) -> Iterator[None]:
    """Acquire a cross-process advisory lock using a sidecar lock file."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_handle:
        fd = lock_handle.fileno()
        acquired = False
        try:
            if sys.platform == "win32":
                deadline = time.monotonic() + timeout
                delay = 0.005
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        acquired = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Timed out acquiring lock {lock_path} after {timeout:.2f}s."
                            )
                        time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
                        delay = min(delay * 2.0, 0.05)
            else:  # pragma: no cover - POSIX branch
                fcntl.flock(fd, fcntl.LOCK_EX)
                acquired = True
            yield
        finally:
            if acquired:
                if sys.platform == "win32":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:  # pragma: no cover - POSIX branch
                    fcntl.flock(fd, fcntl.LOCK_UN)


def _parse_outcome(outcome: OutcomeLabel | str) -> OutcomeLabel:
    """Parse an outcome label from an ``OutcomeLabel`` instance or string."""
    if isinstance(outcome, OutcomeLabel):
        return outcome
    if isinstance(outcome, str):
        try:
            return OutcomeLabel(outcome)
        except ValueError as exc:
            raise ValueError(f"Invalid outcome label: {outcome!r}") from exc
    raise ValueError(f"outcome must be OutcomeLabel or str, got {type(outcome).__name__}.")


def _serialize_confidence(value: float) -> tuple[float | None, str | None]:
    """Convert a float confidence to strict RFC-8259 JSON fields."""
    if math.isfinite(value):
        return value, None
    if math.isnan(value):
        return None, "nan"
    return None, "inf" if value > 0.0 else "-inf"


def _deserialize_confidence(data: Mapping[str, Any]) -> tuple[float, bool]:
    """Restore a float confidence and whether it was invalid/suspicious on load."""
    raw = data.get("confidence")
    if raw is None:
        raw_str = data.get("confidence_raw")
        if isinstance(raw_str, str):
            try:
                value = float(raw_str)
            except OverflowError:
                return (float("-inf") if raw_str.lstrip().startswith("-") else float("inf")), True
            except ValueError:
                return float("nan"), True
            return value, not _is_valid_confidence(value)
        raise ValueError("Record missing valid 'confidence' or 'confidence_raw' field.")
    if isinstance(raw, bool):
        return float("nan"), True
    if not isinstance(raw, (int, float)):
        raise ValueError(f"Invalid serialized confidence value: {raw!r}")
    try:
        value = float(raw)
    except OverflowError:
        return (float("-inf") if raw < 0 else float("inf")), True
    return value, not _is_valid_confidence(value)


@dataclass(frozen=True)
class CalibrationRecord:
    """Immutable record of a single evaluator prediction and its outcome."""

    evaluator_id: str
    raw_output: str
    confidence: float
    outcome: OutcomeLabel
    timestamp_utc: str
    status: CalibrationStatus
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this record to a strict RFC-8259 JSON-compatible dictionary."""
        conf_value, conf_raw = _serialize_confidence(self.confidence)
        payload: dict[str, Any] = {
            "evaluator_id": self.evaluator_id,
            "raw_output": self.raw_output,
            "confidence": conf_value,
            "outcome": self.outcome.value,
            "timestamp_utc": self.timestamp_utc,
            "status": self.status.value,
            "metadata": dict(self.metadata),
        }
        if conf_raw is not None:
            payload["confidence_raw"] = conf_raw
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CalibrationRecord:
        """Deserialize a ``CalibrationRecord`` from a mapping."""
        if not isinstance(data, Mapping):
            raise ValueError("Record data must be a mapping.")
        evaluator_id = data.get("evaluator_id")
        if not isinstance(evaluator_id, str) or not evaluator_id.strip():
            raise ValueError("Record 'evaluator_id' must be a non-empty string.")
        raw_output = data.get("raw_output")
        if not isinstance(raw_output, str):
            raise ValueError("Record 'raw_output' must be a string.")
        confidence, confidence_invalid = _deserialize_confidence(data)
        outcome = _parse_outcome(data.get("outcome"))  # type: ignore[arg-type]
        timestamp_utc = _validate_iso_utc(data.get("timestamp_utc"), allow_none=False)
        status_raw = data.get("status")
        if isinstance(status_raw, CalibrationStatus):
            status = status_raw
        elif isinstance(status_raw, str):
            status = CalibrationStatus(status_raw)
        else:
            raise ValueError(f"Invalid record 'status': {status_raw!r}")
        if confidence_invalid and status == CalibrationStatus.ACCEPTED:
            status = CalibrationStatus.SUSPICIOUS
        metadata_raw = data.get("metadata")
        if metadata_raw is None:
            metadata: dict[str, Any] = {}
        elif isinstance(metadata_raw, Mapping):
            metadata = dict(metadata_raw)
        else:
            raise ValueError("Record 'metadata' must be a mapping.")
        return cls(
            evaluator_id=evaluator_id,
            raw_output=raw_output,
            confidence=confidence,
            outcome=outcome,
            timestamp_utc=timestamp_utc,
            status=status,
            metadata=metadata,
        )


@dataclass(frozen=True)
class ThresholdUpdateResult:
    """Outcome of a threshold calibration pass."""

    updated: bool
    threshold: float
    sample_count: int
    min_samples: int
    reason: str


class CalibrationStore:
    """Append-only JSONL store for calibration data and threshold selection."""

    def __init__(
        self,
        jsonl_path: Path | str,
        baseline_threshold: float = 0.5,
        min_samples: int = 20,
    ) -> None:
        if (
            isinstance(baseline_threshold, bool)
            or not isinstance(baseline_threshold, (int, float))
        ):
            raise ValueError("baseline_threshold must be a finite float in [0.0, 1.0].")
        try:
            baseline_f = float(baseline_threshold)
        except OverflowError as exc:
            raise ValueError("baseline_threshold must be a finite float in [0.0, 1.0].") from exc
        if not math.isfinite(baseline_f) or baseline_f < 0.0 or baseline_f > 1.0:
            raise ValueError("baseline_threshold must be a finite float in [0.0, 1.0].")

        if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 1:
            raise ValueError("min_samples must be an integer >= 1.")

        self.jsonl_path: Path = Path(jsonl_path)
        self._lock_path: Path = Path(f"{self.jsonl_path}.lock")
        self.baseline_threshold: float = baseline_f
        self.min_samples: int = min_samples
        self.current_threshold: float = baseline_f
        self._lock: threading.RLock = threading.RLock()
        self.last_skipped_lines: list[tuple[int, str]] = []

    def record(
        self,
        evaluator_id: str,
        raw_output: str,
        confidence: float,
        outcome: OutcomeLabel | str,
        timestamp_utc: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> CalibrationRecord:
        """Validate, append, and fsync a single calibration record."""
        if not isinstance(evaluator_id, str) or not evaluator_id.strip():
            raise ValueError("evaluator_id must be a non-empty string.")
        if not isinstance(raw_output, str):
            raise ValueError("raw_output must be a string.")

        parsed_outcome = _parse_outcome(outcome)
        validated_ts = _validate_iso_utc(timestamp_utc, allow_none=True)
        record_metadata: dict[str, Any] = dict(metadata) if metadata is not None else {}

        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            conf_f = float("nan")
            status = CalibrationStatus.SUSPICIOUS
        else:
            try:
                conf_f = float(confidence)
            except OverflowError:
                conf_f = float("-inf") if confidence < 0 else float("inf")
                status = CalibrationStatus.SUSPICIOUS
            else:
                if not math.isfinite(conf_f) or conf_f < 0.0 or conf_f > 1.0:
                    status = CalibrationStatus.SUSPICIOUS
                else:
                    status = CalibrationStatus.ACCEPTED

        entry = CalibrationRecord(
            evaluator_id=evaluator_id.strip(),
            raw_output=raw_output,
            confidence=conf_f,
            outcome=parsed_outcome,
            timestamp_utc=validated_ts,
            status=status,
            metadata=record_metadata,
        )

        line = json.dumps(entry.to_dict(), allow_nan=False, separators=(",", ":"))
        with self._lock, _advisory_file_lock(self._lock_path):
            self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            if self.jsonl_path.exists() and self.jsonl_path.stat().st_size > 0:
                with self.jsonl_path.open("rb+") as raw_handle:
                    raw_handle.seek(-1, os.SEEK_END)
                    if raw_handle.read(1) != b"\n":
                        raw_handle.seek(0, os.SEEK_END)
                        raw_handle.write(b"\n")
                        raw_handle.flush()
                        os.fsync(raw_handle.fileno())
            with self.jsonl_path.open("a", encoding="utf-8") as handle:
                handle.write(f"{line}\n")
                handle.flush()
                os.fsync(handle.fileno())

        return entry

    def _read_records_unlocked(self, include_suspicious: bool = False) -> list[CalibrationRecord]:
        """Read records assuming both thread and advisory file locks are already held."""
        self.last_skipped_lines = []
        if not self.jsonl_path.exists():
            return []
        records: list[CalibrationRecord] = []
        with self.jsonl_path.open("r", encoding="utf-8") as handle:
            for lineno, line in enumerate(handle, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    payload = json.loads(stripped)
                    rec = CalibrationRecord.from_dict(payload)
                except (json.JSONDecodeError, ValueError, TypeError, OverflowError) as exc:
                    self.last_skipped_lines.append((lineno, str(exc)))
                    warnings.warn(
                        f"Skipping corrupted JSONL line {lineno} in {self.jsonl_path}: {exc}",
                        RuntimeWarning,
                        stacklevel=2,
                    )
                    continue
                if include_suspicious or (
                    rec.status == CalibrationStatus.ACCEPTED
                    and _is_valid_confidence(rec.confidence)
                ):
                    records.append(rec)
        return records

    def _atomic_write_jsonl_unlocked(self, records: Sequence[CalibrationRecord]) -> None:
        """Atomically rewrite the JSONL store via same-dir temp file + fsync + os.replace."""
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.jsonl_path.parent,
                prefix=f".{self.jsonl_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                for rec in records:
                    line = json.dumps(rec.to_dict(), allow_nan=False, separators=(",", ":"))
                    tmp.write(f"{line}\n")
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self.jsonl_path)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def compact(self, *, keep_suspicious: bool = False) -> int:
        """Rewrite the JSONL store atomically, dropping corrupted (and optionally suspicious) lines."""
        with self._lock, _advisory_file_lock(self._lock_path):
            if not self.jsonl_path.exists():
                return 0
            records = self._read_records_unlocked(include_suspicious=keep_suspicious)
            self._atomic_write_jsonl_unlocked(records)
            return len(records)

    def load_records(self, include_suspicious: bool = False) -> list[CalibrationRecord]:
        """Load records from the JSONL store, filtering out suspicious entries by default."""
        with self._lock, _advisory_file_lock(self._lock_path):
            return self._read_records_unlocked(include_suspicious=include_suspicious)

    def compute_threshold(
        self, evaluator_id: str | None = None
    ) -> ThresholdUpdateResult:
        """Compute and apply the optimal confidence threshold from accepted records."""
        records = self.load_records(include_suspicious=False)
        if evaluator_id is not None:
            target_id = evaluator_id.strip()
            records = [r for r in records if r.evaluator_id == target_id]

        n = len(records)
        if n < self.min_samples:
            return ThresholdUpdateResult(
                updated=False,
                threshold=self.baseline_threshold,
                sample_count=n,
                min_samples=self.min_samples,
                reason=f"insufficient_samples:{n}<{self.min_samples}",
            )

        sorted_confs = sorted({r.confidence for r in records})
        candidates: set[float] = {0.0, 1.0, self.baseline_threshold}
        candidates.update(sorted_confs)
        for i in range(len(sorted_confs) - 1):
            candidates.add((sorted_confs[i] + sorted_confs[i + 1]) / 2.0)

        best_key: tuple[float, float, float, float] | None = None
        best_t = self.baseline_threshold
        best_f1 = 0.0
        best_j = 0.0

        for t in sorted(candidates):
            tp = 0
            fp = 0
            fn = 0
            tn = 0
            for r in records:
                actual_pos = r.outcome in (OutcomeLabel.TP, OutcomeLabel.FN)
                pred_pos = r.confidence >= t
                if actual_pos and pred_pos:
                    tp += 1
                elif not actual_pos and pred_pos:
                    fp += 1
                elif actual_pos and not pred_pos:
                    fn += 1
                else:
                    tn += 1

            f1_denom = 2 * tp + fp + fn
            f1 = (2.0 * tp) / f1_denom if f1_denom > 0 else 0.0
            tpr = tp / (tp + fn) if (tp + fn) > 0 else 0.0
            fpr = fp / (fp + tn) if (fp + tn) > 0 else 0.0
            youden_j = tpr - fpr

            key = (
                round(f1, 12),
                round(youden_j, 12),
                -abs(t - self.baseline_threshold),
                -t,
            )
            if best_key is None or key > best_key:
                best_key = key
                best_t = t
                best_f1 = f1
                best_j = youden_j

        if not _is_valid_confidence(best_t):
            raise ValueError(
                f"Computed threshold must be a finite float in [0.0, 1.0], got {best_t!r}."
            )
        self.current_threshold = best_t
        return ThresholdUpdateResult(
            updated=True,
            threshold=best_t,
            sample_count=n,
            min_samples=self.min_samples,
            reason=f"calibrated_f1={best_f1:.4f}_youden={best_j:.4f}",
        )


@dataclass(frozen=True)
class EProcessVerdict:
    """Anytime-valid sequential e-process verdict for paired policy evaluation."""

    verdict: str
    e_value: float
    demotion_e_value: float
    p_anytime: float
    wins: int
    losses: int
    ties: int
    effect_size: float
    ci_95: tuple[float, float]

    def to_dict(self) -> dict[str, Any]:
        """Serialize verdict to a JSON-compatible dictionary."""
        return {
            "verdict": self.verdict,
            "e_value": self.e_value,
            "demotion_e_value": self.demotion_e_value,
            "p_anytime": self.p_anytime,
            "wins": self.wins,
            "losses": self.losses,
            "ties": self.ties,
            "effect_size": self.effect_size,
            "ci_95": [self.ci_95[0], self.ci_95[1]],
        }


def _wilson_ci_95(wins: int, losses: int) -> tuple[float, float]:
    """Compute the 95% Wilson score confidence interval on win-rate among decisive pairs."""
    n = wins + losses
    if n <= 0:
        return (0.0, 1.0)
    z = 1.959963984540054
    z2 = z * z
    p_hat = wins / n
    denom = 1.0 + z2 / n
    center = (p_hat + z2 / (2.0 * n)) / denom
    half = (z * math.sqrt((p_hat * (1.0 - p_hat) + z2 / (4.0 * n)) / n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def evaluate_paired_eprocess(
    outcomes: Sequence[tuple[bool, bool, bool]],
    *,
    alpha: float = 0.05,
    p1: float = 0.75,
) -> EProcessVerdict:
    """Evaluate paired ``(win, loss, tie)`` outcomes using ``SymmetricEProcess``."""
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) or not math.isfinite(float(alpha)) or not (0.0 < float(alpha) < 1.0):
        raise ValueError(f"alpha must be a finite float in (0.0, 1.0), got {alpha!r}.")
    if isinstance(p1, bool) or not isinstance(p1, (int, float)) or not math.isfinite(float(p1)) or not (0.5 < float(p1) < 1.0):
        raise ValueError(f"p1 must be a finite float in (0.5, 1.0), got {p1!r}.")
    proc = SymmetricEProcess(alpha=float(alpha), p1=float(p1))
    for win, loss, tie in outcomes:
        proc.update(wins=int(bool(win)), losses=int(bool(loss)), ties=int(bool(tie)))

    e_value = proc.promotion_e_value
    demotion_e_value = proc.demotion_e_value
    if not (math.isfinite(e_value) and math.isfinite(demotion_e_value)):
        raise ValueError("E-process produced non-finite e-values.")
    p_anytime = min(1.0, 2.0 / max(max(e_value, demotion_e_value), 1e-12))

    if proc.promote_ready and not proc.demote_ready:
        verdict = "PROMOTE"
    elif proc.demote_ready:
        verdict = "REJECT"
    else:
        verdict = "INCONCLUSIVE"

    decisive = proc.wins + proc.losses
    effect_size = (proc.wins - proc.losses) / max(decisive, 1)
    ci_95 = _wilson_ci_95(proc.wins, proc.losses)

    return EProcessVerdict(
        verdict=verdict,
        e_value=e_value,
        demotion_e_value=demotion_e_value,
        p_anytime=p_anytime,
        wins=proc.wins,
        losses=proc.losses,
        ties=proc.ties,
        effect_size=effect_size,
        ci_95=ci_95,
    )


def _sigmoid(x: float) -> float:
    """Numerically stable logistic sigmoid."""
    if x >= 0.0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


@dataclass(frozen=True)
class IRT2PLResult:
    """Result of fitting a 2-parameter logistic Item Response Theory model."""

    arm_abilities: dict[str, float]
    suite_difficulties: dict[str, float]
    suite_discriminations: dict[str, float]
    converged: bool
    iterations: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize IRT 2PL result to a JSON-compatible dictionary."""
        return {
            "arm_abilities": dict(self.arm_abilities),
            "suite_difficulties": dict(self.suite_difficulties),
            "suite_discriminations": dict(self.suite_discriminations),
            "converged": self.converged,
            "iterations": self.iterations,
        }


def fit_irt_2pl(
    observations: Sequence[tuple[str, str, float | int | bool]]
    | Mapping[str, Mapping[str, float | int | bool]],
    *,
    max_iter: int = 200,
    tol: float = 1e-6,
    lr: float = 0.05,
    l2_reg: float = 1e-2,
    min_discrimination: float = 0.1,
    max_discrimination: float = 5.0,
) -> IRT2PLResult:
    """Fit a 2-parameter logistic IRT model using regularized gradient ascent.

    Models P(y_ij = 1 | theta_i, a_j, b_j) = sigmoid(a_j * (theta_i - b_j)).
    """
    if isinstance(max_iter, bool) or not isinstance(max_iter, int) or max_iter < 1:
        raise ValueError(f"max_iter must be an integer >= 1, got {max_iter!r}.")
    for name, val in (
        ("tol", tol),
        ("lr", lr),
        ("l2_reg", l2_reg),
        ("min_discrimination", min_discrimination),
        ("max_discrimination", max_discrimination),
    ):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"{name} must be a finite number, got {val!r}.")
    if tol <= 0.0:
        raise ValueError(f"tol must be > 0, got {tol!r}.")
    if lr <= 0.0:
        raise ValueError(f"lr must be > 0, got {lr!r}.")
    if l2_reg < 0.0:
        raise ValueError(f"l2_reg must be >= 0, got {l2_reg!r}.")
    if min_discrimination <= 0.0:
        raise ValueError(f"min_discrimination must be > 0, got {min_discrimination!r}.")
    if max_discrimination < min_discrimination:
        raise ValueError(
            f"max_discrimination ({max_discrimination!r}) must be >= min_discrimination ({min_discrimination!r})."
        )

    def _validate_irt_outcome(raw_outcome: float | int | bool) -> float:
        if isinstance(raw_outcome, bool):
            return 1.0 if raw_outcome else 0.0
        if not isinstance(raw_outcome, (int, float)):
            raise ValueError(f"IRT outcome must be numeric in [0.0, 1.0], got {type(raw_outcome).__name__}.")
        yf = float(raw_outcome)
        if not math.isfinite(yf) or not (0.0 <= yf <= 1.0):
            raise ValueError(f"IRT outcome must be finite and in [0.0, 1.0], got {raw_outcome!r}.")
        return yf

    records: list[tuple[str, str, float]] = []
    if isinstance(observations, Mapping):
        for arm_id, suites in observations.items():
            for suite_id, outcome in suites.items():
                records.append((str(arm_id), str(suite_id), _validate_irt_outcome(outcome)))
    else:
        for arm_id, suite_id, outcome in observations:
            records.append((str(arm_id), str(suite_id), _validate_irt_outcome(outcome)))

    if not records:
        return IRT2PLResult(
            arm_abilities={},
            suite_difficulties={},
            suite_discriminations={},
            converged=True,
            iterations=0,
        )

    arms = sorted({arm for arm, _, _ in records})
    suites = sorted({suite for _, suite, _ in records})
    theta: dict[str, float] = {arm: 0.0 for arm in arms}
    b: dict[str, float] = {suite: 0.0 for suite in suites}
    a: dict[str, float] = {suite: 1.0 for suite in suites}

    converged = False
    iterations = 0
    for it in range(1, max_iter + 1):
        iterations = it
        grad_theta: dict[str, float] = {arm: -l2_reg * theta[arm] for arm in arms}
        grad_b: dict[str, float] = {suite: -l2_reg * b[suite] for suite in suites}
        grad_a: dict[str, float] = {suite: -l2_reg * (a[suite] - 1.0) for suite in suites}

        for arm, suite, y in records:
            diff = theta[arm] - b[suite]
            p = _sigmoid(a[suite] * diff)
            err = y - p
            grad_theta[arm] += err * a[suite]
            grad_b[suite] -= err * a[suite]
            grad_a[suite] += err * diff

        max_delta = 0.0
        for arm in arms:
            delta = lr * grad_theta[arm]
            theta[arm] += delta
            max_delta = max(max_delta, abs(delta))

        # Center arm abilities for scale/location identifiability.
        mean_theta = sum(theta.values()) / len(theta)
        for arm in arms:
            theta[arm] -= mean_theta

        for suite in suites:
            delta_b = lr * grad_b[suite]
            b[suite] += delta_b
            max_delta = max(max_delta, abs(delta_b))

            new_a = min(max_discrimination, max(min_discrimination, a[suite] + lr * grad_a[suite]))
            max_delta = max(max_delta, abs(new_a - a[suite]))
            a[suite] = new_a

        if max_delta < tol:
            converged = True
            break

    return IRT2PLResult(
        arm_abilities=theta,
        suite_difficulties=b,
        suite_discriminations=a,
        converged=converged,
        iterations=iterations,
    )


@dataclass(frozen=True)
class BradleyTerryEloResult:
    """Result of Bradley-Terry / Elo rating estimation from pairwise outcomes."""

    ratings: dict[str, float]
    abilities: dict[str, float]
    converged: bool
    iterations: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize Bradley-Terry / Elo result to a JSON-compatible dictionary."""
        return {
            "ratings": dict(self.ratings),
            "abilities": dict(self.abilities),
            "converged": self.converged,
            "iterations": self.iterations,
        }


def fit_bradley_terry_elo(
    outcomes: Sequence[tuple[str, str] | tuple[str, str, float]],
    *,
    base_elo: float = 1500.0,
    scale: float = 400.0,
    max_iter: int = 200,
    tol: float = 1e-6,
    lr: float = 0.1,
    l2_reg: float = 1e-4,
) -> BradleyTerryEloResult:
    """Estimate Bradley-Terry abilities and Elo ratings from pairwise outcomes.

    Each outcome may be ``(winner, loser)`` or ``(arm_a, arm_b, score_a)`` where
    ``score_a`` is in ``[0.0, 1.0]`` (1.0 = A wins, 0.5 = tie, 0.0 = B wins).
    """
    if isinstance(max_iter, bool) or not isinstance(max_iter, int) or max_iter < 1:
        raise ValueError(f"max_iter must be an integer >= 1, got {max_iter!r}.")
    for name, val in (
        ("base_elo", base_elo),
        ("scale", scale),
        ("tol", tol),
        ("lr", lr),
        ("l2_reg", l2_reg),
    ):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"{name} must be a finite number, got {val!r}.")
    if scale <= 0.0:
        raise ValueError(f"scale must be > 0, got {scale!r}.")
    if tol <= 0.0:
        raise ValueError(f"tol must be > 0, got {tol!r}.")
    if lr <= 0.0:
        raise ValueError(f"lr must be > 0, got {lr!r}.")
    if l2_reg < 0.0:
        raise ValueError(f"l2_reg must be >= 0, got {l2_reg!r}.")

    pairs: list[tuple[str, str, float]] = []
    for item in outcomes:
        if len(item) == 2:
            pairs.append((str(item[0]), str(item[1]), 1.0))
        elif len(item) == 3:
            raw_score = item[2]
            if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                raise ValueError(f"Pairwise score_a must be numeric in [0.0, 1.0], got {raw_score!r}.")
            score_f = float(raw_score)
            if not math.isfinite(score_f) or not (0.0 <= score_f <= 1.0):
                raise ValueError(f"Pairwise score_a must be finite and in [0.0, 1.0], got {raw_score!r}.")
            pairs.append((str(item[0]), str(item[1]), score_f))
        else:
            raise ValueError(f"Expected 2-tuple or 3-tuple outcome, got length {len(item)}.")

    if not pairs:
        return BradleyTerryEloResult(
            ratings={},
            abilities={},
            converged=True,
            iterations=0,
        )

    arms = sorted({a for a, _, _ in pairs} | {b for _, b, _ in pairs})
    beta: dict[str, float] = {arm: 0.0 for arm in arms}

    step_lr = min(lr, 1.0 / len(pairs))
    converged = False
    iterations = 0
    for it in range(1, max_iter + 1):
        iterations = it
        grad: dict[str, float] = {arm: -l2_reg * beta[arm] for arm in arms}
        for arm_a, arm_b, score_a in pairs:
            p_a = _sigmoid(beta[arm_a] - beta[arm_b])
            err = score_a - p_a
            grad[arm_a] += err
            grad[arm_b] -= err

        max_delta = 0.0
        for arm in arms:
            delta = step_lr * grad[arm]
            beta[arm] += delta
            max_delta = max(max_delta, abs(delta))

        mean_beta = sum(beta.values()) / len(beta)
        for arm in arms:
            beta[arm] -= mean_beta

        if max_delta < tol:
            converged = True
            break

    elo_factor = scale / math.log(10.0)
    ratings = {arm: base_elo + elo_factor * val for arm, val in beta.items()}
    return BradleyTerryEloResult(
        ratings=ratings,
        abilities=beta,
        converged=converged,
        iterations=iterations,
    )


@dataclass(frozen=True)
class SaturationCheckResult:
    """Result of Wilson-bound and discrimination saturation check."""

    saturated: bool
    point_rate: float
    wilson_lower: float
    wilson_upper: float
    rate_saturated: bool
    discrimination_saturated: bool
    total: int
    wins: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize saturation check result to a JSON-compatible dictionary."""
        return {
            "saturated": self.saturated,
            "point_rate": self.point_rate,
            "wilson_lower": self.wilson_lower,
            "wilson_upper": self.wilson_upper,
            "rate_saturated": self.rate_saturated,
            "discrimination_saturated": self.discrimination_saturated,
            "total": self.total,
            "wins": self.wins,
        }


def check_saturation_confidence(
    wins: int,
    total: int,
    *,
    threshold: float = 0.90,
    discrimination: float | None = None,
    min_discrimination: float = 0.25,
) -> SaturationCheckResult:
    """Check suite saturation via 95% Wilson lower bound, point rate, and discrimination."""
    if isinstance(wins, bool) or not isinstance(wins, int) or isinstance(total, bool) or not isinstance(total, int):
        raise ValueError(f"wins and total must be non-bool integers, got wins={wins!r}, total={total!r}.")
    if total < 0 or wins < 0 or wins > total:
        raise ValueError(f"Invalid wins/total counts: wins={wins}, total={total}")
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(float(threshold))
        or not (0.0 <= float(threshold) <= 1.0)
    ):
        raise ValueError(f"threshold must be a finite float in [0.0, 1.0], got {threshold!r}.")
    if (
        isinstance(min_discrimination, bool)
        or not isinstance(min_discrimination, (int, float))
        or not math.isfinite(float(min_discrimination))
        or float(min_discrimination) < 0.0
    ):
        raise ValueError(
            f"min_discrimination must be a finite non-negative float, got {min_discrimination!r}."
        )
    if discrimination is not None and (
        isinstance(discrimination, bool)
        or not isinstance(discrimination, (int, float))
        or not math.isfinite(float(discrimination))
    ):
        raise ValueError(
            f"discrimination must be a finite float or None, got {discrimination!r}."
        )

    point_rate = (wins / total) if total > 0 else 0.0
    wilson_lower, wilson_upper = _wilson_ci_95(wins, total - wins)
    rate_saturated = total > 0 and wilson_lower >= float(threshold)
    discrimination_saturated = (
        discrimination is not None and float(discrimination) < float(min_discrimination)
    )
    saturated = rate_saturated or discrimination_saturated
    return SaturationCheckResult(
        saturated=saturated,
        point_rate=point_rate,
        wilson_lower=wilson_lower,
        wilson_upper=wilson_upper,
        rate_saturated=rate_saturated,
        discrimination_saturated=discrimination_saturated,
        total=total,
        wins=wins,
    )
