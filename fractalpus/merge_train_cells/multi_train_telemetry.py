"""Multi-train merge throughput, conflict-free ratio, and queue-drain latency telemetry."""
from __future__ import annotations

import json
import math
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
TELEMETRY_SUBPATH = Path("merge_train") / "multi_train_telemetry.json"
DEFAULT_HONESTY_LEVEL = "unit_verified"


def _normalize_train_id(train_id: str | None) -> str:
    if train_id is None:
        return "default"
    cleaned = str(train_id).strip()
    return cleaned or "default"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _percentile_nearest_rank(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    rank = max(1, math.ceil((pct / 100.0) * len(ordered)))
    return float(ordered[min(rank, len(ordered)) - 1])


@dataclass
class TrainRunRecord:
    """Telemetry record for a single merge-train execution."""

    train_id: str
    run_id: str
    status: str
    pr_count: int
    merged_pr_count: int
    culprit_pr_count: int
    conflict_count: int
    conflict_free: bool
    queue_drain_latency_ms: float
    failure_stage: str | None = None
    bisect_steps: int = 0
    timestamp_utc: str = ""
    base: str = "main"
    branches: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "train_id": self.train_id,
            "run_id": self.run_id,
            "status": self.status,
            "pr_count": self.pr_count,
            "merged_pr_count": self.merged_pr_count,
            "culprit_pr_count": self.culprit_pr_count,
            "conflict_count": self.conflict_count,
            "conflict_free": self.conflict_free,
            "queue_drain_latency_ms": self.queue_drain_latency_ms,
            "failure_stage": self.failure_stage,
            "bisect_steps": self.bisect_steps,
            "timestamp_utc": self.timestamp_utc,
            "base": self.base,
            "branches": list(self.branches),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> TrainRunRecord:
        status = str(raw.get("status", "unknown"))
        conflict_count = max(0, int(raw.get("conflict_count", 0) or 0))
        conflict_free_val = raw.get("conflict_free")
        if conflict_free_val is None:
            conflict_free = conflict_count == 0 and status == "pass"
        else:
            conflict_free = bool(conflict_free_val)
        latency = max(0.0, float(raw.get("queue_drain_latency_ms", 0.0) or 0.0))
        raw_branches = raw.get("branches") or []
        branches = [str(b) for b in raw_branches if str(b).strip()]
        failure_stage = raw.get("failure_stage")
        return cls(
            train_id=_normalize_train_id(raw.get("train_id")),
            run_id=str(raw.get("run_id", "")),
            status=status,
            pr_count=max(0, int(raw.get("pr_count", len(branches)) or 0)),
            merged_pr_count=max(0, int(raw.get("merged_pr_count", 0) or 0)),
            culprit_pr_count=max(0, int(raw.get("culprit_pr_count", 0) or 0)),
            conflict_count=conflict_count,
            conflict_free=conflict_free,
            queue_drain_latency_ms=latency,
            failure_stage=str(failure_stage) if failure_stage is not None else None,
            bisect_steps=max(0, int(raw.get("bisect_steps", 0) or 0)),
            timestamp_utc=str(raw.get("timestamp_utc", "")),
            base=str(raw.get("base", "main") or "main"),
            branches=branches,
        )


def _compute_group_metrics(records: Sequence[TrainRunRecord]) -> dict[str, Any]:
    runs = len(records)
    passed_runs = sum(1 for r in records if r.status == "pass")
    failed_runs = sum(1 for r in records if r.status == "fail")
    total_prs = sum(r.pr_count for r in records)
    merged_prs = sum(r.merged_pr_count for r in records)
    culprit_prs = sum(r.culprit_pr_count for r in records)
    conflict_runs = sum(1 for r in records if r.conflict_count > 0)
    conflict_free_runs = sum(1 for r in records if r.conflict_free)
    latencies = [max(0.0, float(r.queue_drain_latency_ms)) for r in records]
    total_latency_ms = sum(latencies)
    return {
        "runs": runs,
        "passed_runs": passed_runs,
        "failed_runs": failed_runs,
        "total_prs": total_prs,
        "merged_prs": merged_prs,
        "culprit_prs": culprit_prs,
        "conflict_runs": conflict_runs,
        "conflict_free_runs": conflict_free_runs,
        "conflict_free_ratio": (conflict_free_runs / runs) if runs > 0 else 0.0,
        "avg_queue_drain_latency_ms": (total_latency_ms / runs) if runs > 0 else 0.0,
        "p95_queue_drain_latency_ms": _percentile_nearest_rank(latencies, 95.0),
        "throughput_prs_per_min": (
            (merged_prs / (total_latency_ms / 60000.0)) if total_latency_ms > 0.0 else 0.0
        ),
    }


@dataclass
class MultiTrainSummary:
    """Per-train and global rollup of merge-train telemetry."""

    by_train: dict[str, dict[str, Any]]
    total_runs: int
    total_prs: int
    total_merged_prs: int
    total_culprit_prs: int
    conflict_free_runs: int
    conflict_free_ratio: float
    avg_queue_drain_latency_ms: float
    p95_queue_drain_latency_ms: float
    throughput_prs_per_min: float
    honesty_level: str = DEFAULT_HONESTY_LEVEL

    def to_dict(self) -> dict[str, Any]:
        return {
            "by_train": dict(self.by_train),
            "total_runs": self.total_runs,
            "total_prs": self.total_prs,
            "total_merged_prs": self.total_merged_prs,
            "total_culprit_prs": self.total_culprit_prs,
            "conflict_free_runs": self.conflict_free_runs,
            "conflict_free_ratio": self.conflict_free_ratio,
            "avg_queue_drain_latency_ms": self.avg_queue_drain_latency_ms,
            "p95_queue_drain_latency_ms": self.p95_queue_drain_latency_ms,
            "throughput_prs_per_min": self.throughput_prs_per_min,
            "honesty_level": self.honesty_level,
        }


def summarize_train_records(
    records: Sequence[TrainRunRecord | Mapping[str, Any]],
    *,
    honesty_level: str = DEFAULT_HONESTY_LEVEL,
) -> MultiTrainSummary:
    """Aggregate per-train and global throughput, latency, and conflict-free metrics."""
    normalized: list[TrainRunRecord] = [
        r if isinstance(r, TrainRunRecord) else TrainRunRecord.from_mapping(r)
        for r in records
    ]
    grouped: dict[str, list[TrainRunRecord]] = {}
    for rec in normalized:
        grouped.setdefault(rec.train_id, []).append(rec)

    by_train = {tid: _compute_group_metrics(recs) for tid, recs in grouped.items()}
    overall = _compute_group_metrics(normalized)
    return MultiTrainSummary(
        by_train=by_train,
        total_runs=overall["runs"],
        total_prs=overall["total_prs"],
        total_merged_prs=overall["merged_prs"],
        total_culprit_prs=overall["culprit_prs"],
        conflict_free_runs=overall["conflict_free_runs"],
        conflict_free_ratio=overall["conflict_free_ratio"],
        avg_queue_drain_latency_ms=overall["avg_queue_drain_latency_ms"],
        p95_queue_drain_latency_ms=overall["p95_queue_drain_latency_ms"],
        throughput_prs_per_min=overall["throughput_prs_per_min"],
        honesty_level=honesty_level or DEFAULT_HONESTY_LEVEL,
    )


def _empty_payload(honesty_level: str = DEFAULT_HONESTY_LEVEL) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "honesty_level": honesty_level,
        "records": [],
        "summary": summarize_train_records([], honesty_level=honesty_level).to_dict(),
    }


def _telemetry_path(ops_dir: Path) -> Path:
    return Path(ops_dir) / TELEMETRY_SUBPATH


def load_multi_train_telemetry(ops_dir: Path) -> dict[str, Any]:
    """Load persisted multi-train telemetry payload, returning an empty default if missing/corrupt."""
    path = _telemetry_path(ops_dir)
    if not path.is_file():
        return _empty_payload()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return _empty_payload()
    if not isinstance(data, dict):
        return _empty_payload()
    raw_records = data.get("records")
    if not isinstance(raw_records, list):
        return _empty_payload()
    honesty_level = str(data.get("honesty_level") or DEFAULT_HONESTY_LEVEL)
    valid_records = [r for r in raw_records if isinstance(r, Mapping)]
    summary = summarize_train_records(valid_records, honesty_level=honesty_level)
    return {
        "schema_version": SCHEMA_VERSION,
        "honesty_level": honesty_level,
        "records": [dict(r) for r in valid_records],
        "summary": summary.to_dict(),
    }


def record_train_run_telemetry(
    receipt: Mapping[str, Any],
    *,
    ops_dir: Path,
    train_id: str | None = None,
    run_id: str = "",
    queue_drain_latency_ms: float = 0.0,
    honesty_level: str = DEFAULT_HONESTY_LEVEL,
) -> dict[str, Any]:
    """Atomically append a merge-train run receipt to multi-train telemetry storage."""
    resolved_train_id = _normalize_train_id(train_id)
    branches = [str(b) for b in (receipt.get("branches") or ()) if str(b).strip()]
    clean_branches = [str(b) for b in (receipt.get("clean_branches") or ()) if str(b).strip()]
    culprit_branches = [str(b) for b in (receipt.get("culprit_branches") or ()) if str(b).strip()]
    conflict_files = receipt.get("conflict_files")
    if isinstance(conflict_files, Sequence) and not isinstance(conflict_files, (str, bytes)):
        conflict_count = len(conflict_files)
    else:
        conflict_count = max(0, int(receipt.get("conflict_count", 0) or 0))
    status = str(receipt.get("status", "unknown"))
    conflict_free = conflict_count == 0 and status == "pass"
    failure_stage = receipt.get("failure_stage")
    timestamp_utc = str(receipt.get("timestamp_utc") or _utc_now_iso())
    record = TrainRunRecord(
        train_id=resolved_train_id,
        run_id=str(run_id or receipt.get("run_id", "")),
        status=status,
        pr_count=len(branches),
        merged_pr_count=len(clean_branches),
        culprit_pr_count=len(culprit_branches),
        conflict_count=conflict_count,
        conflict_free=conflict_free,
        queue_drain_latency_ms=max(0.0, float(queue_drain_latency_ms or 0.0)),
        failure_stage=str(failure_stage) if failure_stage is not None else None,
        bisect_steps=max(0, int(receipt.get("bisect_steps", 0) or 0)),
        timestamp_utc=timestamp_utc,
        base=str(receipt.get("base", "main") or "main"),
        branches=branches,
    )

    path = _telemetry_path(ops_dir)
    tmp_path: Path | None = None
    try:
        existing = load_multi_train_telemetry(ops_dir)
        all_records = list(existing["records"])
        all_records.append(record.to_dict())
        summary = summarize_train_records(all_records, honesty_level=honesty_level)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "honesty_level": honesty_level or DEFAULT_HONESTY_LEVEL,
            "records": all_records,
            "summary": summary.to_dict(),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        encoded = json.dumps(payload, indent=2, sort_keys=False) + "\n"
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(encoded)
        os.replace(tmp_path, path)
        tmp_path = None
        return {
            "recorded": True,
            "path": str(path),
            "train_id": resolved_train_id,
            "run_id": record.run_id,
            "record": record.to_dict(),
            "summary": summary.to_dict(),
        }
    except (OSError, TypeError, ValueError) as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return {"recorded": False, "error": f"{type(exc).__name__}: {exc}"}
