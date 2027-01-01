"""Read-only live autonomous RSI proof observer.

Observes real-time RSI flywheel proof receipts (``scar -> diagnose -> fix ->
gate -> release -> hot_swap -> re_measure``) from ``.ops/rsi/`` or a custom
proof directory, builds Honesty Ladder stage timelines and pass/fail
verification witnesses, aggregates multi-cycle compounding deltas (latency,
cost, effectiveness), and renders both canonical JSON snapshots and concise
plain-English reports.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

RSI_STAGES: tuple[str, ...] = (
    "scar",
    "diagnose",
    "fix",
    "gate",
    "release",
    "hot_swap",
    "re_measure",
)

_STAGE_ALIASES: dict[str, str] = {
    "scar": "scar",
    "diagnose": "diagnose",
    "diagnosis": "diagnose",
    "fix": "fix",
    "patch": "fix",
    "gate": "gate",
    "verify": "gate",
    "release": "release",
    "hot_swap": "hot_swap",
    "hotswap": "hot_swap",
    "hot-swap": "hot_swap",
    "re_measure": "re_measure",
    "remeasure": "re_measure",
    "re-measure": "re_measure",
}

_PASS_STATUSES: frozenset[str] = frozenset(
    {"pass", "passed", "ok", "success", "succeeded", "completed", "verified", "green"}
)
_FAIL_STATUSES: frozenset[str] = frozenset(
    {"fail", "failed", "error", "errored", "blocked", "aborted", "red", "timeout"}
)

SCHEMA_VERSION: str = "rsi.live_proof_observer.v1"


@dataclass(frozen=True)
class CycleStageWitness:
    """Verification witness for a single RSI flywheel stage within a cycle."""

    stage: str
    observed: bool
    passed: bool
    status: str
    timestamp: str | None = None
    source: str = ""
    latency_ms: float | None = None
    cost_usd: float | None = None
    effectiveness: float | None = None
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CycleObservation:
    """Honesty Ladder timeline and verification summary for one RSI cycle."""

    cycle_id: str
    stages: dict[str, dict[str, Any]]
    missing_stages: list[str]
    failed_stages: list[str]
    verified: bool
    honesty_level: str
    witnesses: list[dict[str, Any]]
    latency_ms: float | None = None
    cost_usd: float | None = None
    effectiveness: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CompoundingDeltas:
    """Multi-cycle compounding deltas across observed RSI cycles."""

    cycles_observed: int = 0
    cycles_verified: int = 0
    cycles_failed: int = 0
    cycles_incomplete: int = 0
    cycle_pass_rate: float = 0.0
    first_cycle_id: str | None = None
    latest_cycle_id: str | None = None
    latency_ms_first: float | None = None
    latency_ms_latest: float | None = None
    latency_ms_delta: float | None = None
    cost_usd_first: float | None = None
    cost_usd_latest: float | None = None
    cost_usd_delta: float | None = None
    effectiveness_first: float | None = None
    effectiveness_latest: float | None = None
    effectiveness_delta: float | None = None
    compounding_positive: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LiveProofSnapshot:
    """Canonical snapshot emitted by the live RSI proof observer."""

    schema_version: str
    observed_utc: str
    proof_dir_present: bool
    files_scanned: list[str]
    run_state: dict[str, Any] | None
    heartbeats_count: int
    canonical_stages: list[str]
    cycles: list[dict[str, Any]]
    compounding_deltas: dict[str, Any]
    honesty_verdict: str
    parse_warnings: list[str] = field(default_factory=list)
    plain_english_summary: str = ""
    live_seat_snapshot: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_stage(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    key = raw.strip().lower().replace(" ", "_")
    return _STAGE_ALIASES.get(key)


def _coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_passed(record: Mapping[str, Any]) -> bool:
    if isinstance(record.get("passed"), bool):
        return bool(record["passed"])
    if isinstance(record.get("ok"), bool):
        return bool(record["ok"])
    if isinstance(record.get("verified"), bool):
        return bool(record["verified"])
    status = str(record.get("status", "")).strip().lower()
    if status in _FAIL_STATUSES:
        return False
    return status in _PASS_STATUSES


def _extract_timestamp(record: Mapping[str, Any]) -> str | None:
    for key in ("timestamp", "captured_utc", "utc", "completed_utc", "ts"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_metrics(record: Mapping[str, Any]) -> tuple[float | None, float | None, float | None]:
    latency = _coerce_float(record.get("latency_ms"))
    cost = _coerce_float(record.get("cost_usd"))
    if cost is None:
        cost = _coerce_float(record.get("token_cost"))
    effectiveness = _coerce_float(record.get("effectiveness"))
    if effectiveness is None:
        effectiveness = _coerce_float(record.get("pass_rate"))
    if effectiveness is None:
        cap = record.get("capability_effectiveness")
        if isinstance(cap, Mapping):
            counts = cap.get("counts")
            if isinstance(counts, Mapping):
                invoked = _coerce_float(counts.get("invoked"))
                effective = _coerce_float(counts.get("effective"))
                if invoked and invoked > 0 and effective is not None:
                    effectiveness = effective / invoked
    return latency, cost, effectiveness


def _extract_evidence(record: Mapping[str, Any]) -> str:
    for key in ("evidence", "witness", "reason", "detail", "message", "error"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _record_stage_event(
    cycle_buckets: dict[str, dict[str, Any]],
    *,
    cycle_id: str,
    stage: str,
    record: Mapping[str, Any],
    source: str,
) -> None:
    bucket = cycle_buckets.setdefault(
        cycle_id,
        {
            "stages": {},
            "cycle_latency_ms": None,
            "cycle_cost_usd": None,
            "cycle_effectiveness": None,
        },
    )
    passed = _extract_passed(record)
    latency, cost, effectiveness = _extract_metrics(record)
    witness = CycleStageWitness(
        stage=stage,
        observed=True,
        passed=passed,
        status="passed" if passed else "failed",
        timestamp=_extract_timestamp(record),
        source=source,
        latency_ms=latency,
        cost_usd=cost,
        effectiveness=effectiveness,
        evidence=_extract_evidence(record),
    )
    bucket["stages"][stage] = witness


def _ingest_record(
    record: Mapping[str, Any],
    *,
    source: str,
    cycle_buckets: dict[str, dict[str, Any]],
) -> None:
    cycle_id_raw = record.get("cycle_id") or record.get("cycle")
    cycle_id = str(cycle_id_raw).strip() if cycle_id_raw is not None else ""

    stage = _normalize_stage(record.get("stage"))
    if stage is not None:
        cid = cycle_id or "cycle-0"
        _record_stage_event(cycle_buckets, cycle_id=cid, stage=stage, record=record, source=source)
        return

    stages_payload = record.get("stages")
    if isinstance(stages_payload, Mapping):
        cid = cycle_id or "cycle-0"
        bucket = cycle_buckets.setdefault(
            cid,
            {
                "stages": {},
                "cycle_latency_ms": None,
                "cycle_cost_usd": None,
                "cycle_effectiveness": None,
            },
        )
        lat, cost, eff = _extract_metrics(record)
        if lat is not None:
            bucket["cycle_latency_ms"] = lat
        if cost is not None:
            bucket["cycle_cost_usd"] = cost
        if eff is not None:
            bucket["cycle_effectiveness"] = eff
        for raw_stage, stage_entry in stages_payload.items():
            norm = _normalize_stage(raw_stage)
            if norm is None:
                continue
            if isinstance(stage_entry, Mapping):
                _record_stage_event(
                    cycle_buckets,
                    cycle_id=cid,
                    stage=norm,
                    record=stage_entry,
                    source=source,
                )
            elif isinstance(stage_entry, bool):
                _record_stage_event(
                    cycle_buckets,
                    cycle_id=cid,
                    stage=norm,
                    record={"passed": stage_entry},
                    source=source,
                )
        return

    if isinstance(stages_payload, list):
        cid = cycle_id or "cycle-0"
        for item in stages_payload:
            if isinstance(item, Mapping):
                item_stage = _normalize_stage(item.get("stage"))
                if item_stage is not None:
                    _record_stage_event(
                        cycle_buckets,
                        cycle_id=str(item.get("cycle_id") or cid),
                        stage=item_stage,
                        record=item,
                        source=source,
                    )

    cycles_payload = record.get("cycles")
    if isinstance(cycles_payload, list):
        for entry in cycles_payload:
            if isinstance(entry, Mapping):
                _ingest_record(entry, source=source, cycle_buckets=cycle_buckets)


def _finalize_cycle(cycle_id: str, bucket: Mapping[str, Any]) -> CycleObservation:
    observed_stages: Mapping[str, CycleStageWitness] = bucket["stages"]
    stages_dict: dict[str, dict[str, Any]] = {}
    missing_stages: list[str] = []
    failed_stages: list[str] = []
    witnesses: list[dict[str, Any]] = []

    stage_latencies: list[float] = []
    stage_costs: list[float] = []
    stage_effectiveness: list[float] = []

    for stage_name in RSI_STAGES:
        witness = observed_stages.get(stage_name)
        if witness is None:
            missing_stages.append(stage_name)
            placeholder = CycleStageWitness(
                stage=stage_name,
                observed=False,
                passed=False,
                status="missing",
            )
            stages_dict[stage_name] = placeholder.to_dict()
        else:
            stages_dict[stage_name] = witness.to_dict()
            witnesses.append(witness.to_dict())
            if not witness.passed:
                failed_stages.append(stage_name)
            if witness.latency_ms is not None:
                stage_latencies.append(witness.latency_ms)
            if witness.cost_usd is not None:
                stage_costs.append(witness.cost_usd)
            if witness.effectiveness is not None:
                stage_effectiveness.append(witness.effectiveness)

    verified = len(missing_stages) == 0 and len(failed_stages) == 0
    if verified:
        honesty_level = "live_verified"
    elif failed_stages:
        honesty_level = "failed"
    elif len(missing_stages) < len(RSI_STAGES):
        honesty_level = "partial_observed"
    else:
        honesty_level = "unobserved"

    cycle_latency = bucket.get("cycle_latency_ms")
    if cycle_latency is None and stage_latencies:
        cycle_latency = round(sum(stage_latencies), 4)

    cycle_cost = bucket.get("cycle_cost_usd")
    if cycle_cost is None and stage_costs:
        cycle_cost = round(sum(stage_costs), 6)

    cycle_eff = bucket.get("cycle_effectiveness")
    if cycle_eff is None and stage_effectiveness:
        cycle_eff = round(stage_effectiveness[-1], 6)

    return CycleObservation(
        cycle_id=cycle_id,
        stages=stages_dict,
        missing_stages=missing_stages,
        failed_stages=failed_stages,
        verified=verified,
        honesty_level=honesty_level,
        witnesses=witnesses,
        latency_ms=cycle_latency,
        cost_usd=cycle_cost,
        effectiveness=cycle_eff,
    )


def _compute_compounding_deltas(cycles: list[CycleObservation]) -> CompoundingDeltas:
    if not cycles:
        return CompoundingDeltas()

    verified_count = sum(1 for c in cycles if c.verified)
    failed_count = sum(1 for c in cycles if c.failed_stages)
    incomplete_count = sum(1 for c in cycles if not c.verified and not c.failed_stages)
    pass_rate = round(verified_count / len(cycles), 4)

    verified_cycles = [c for c in cycles if c.verified]
    metric_cycles = verified_cycles if len(verified_cycles) >= 2 else []

    lat_series = [c.latency_ms for c in metric_cycles if c.latency_ms is not None]
    cost_series = [c.cost_usd for c in metric_cycles if c.cost_usd is not None]
    eff_series = [c.effectiveness for c in metric_cycles if c.effectiveness is not None]

    lat_first = lat_series[0] if lat_series else None
    lat_latest = lat_series[-1] if lat_series else None
    lat_delta = round(lat_latest - lat_first, 4) if len(lat_series) >= 2 else None

    cost_first = cost_series[0] if cost_series else None
    cost_latest = cost_series[-1] if cost_series else None
    cost_delta = round(cost_latest - cost_first, 6) if len(cost_series) >= 2 else None

    eff_first = eff_series[0] if eff_series else None
    eff_latest = eff_series[-1] if eff_series else None
    eff_delta = round(eff_latest - eff_first, 6) if len(eff_series) >= 2 else None

    improvements = 0
    regressions = 0
    if lat_delta is not None:
        if lat_delta < 0:
            improvements += 1
        elif lat_delta > 0:
            regressions += 1
    if cost_delta is not None:
        if cost_delta < 0:
            improvements += 1
        elif cost_delta > 0:
            regressions += 1
    if eff_delta is not None:
        if eff_delta > 0:
            improvements += 1
        elif eff_delta < 0:
            regressions += 1

    compounding_positive = improvements > 0 and regressions == 0 and verified_count >= 1

    return CompoundingDeltas(
        cycles_observed=len(cycles),
        cycles_verified=verified_count,
        cycles_failed=failed_count,
        cycles_incomplete=incomplete_count,
        cycle_pass_rate=pass_rate,
        first_cycle_id=cycles[0].cycle_id,
        latest_cycle_id=cycles[-1].cycle_id,
        latency_ms_first=lat_first,
        latency_ms_latest=lat_latest,
        latency_ms_delta=lat_delta,
        cost_usd_first=cost_first,
        cost_usd_latest=cost_latest,
        cost_usd_delta=cost_delta,
        effectiveness_first=eff_first,
        effectiveness_latest=eff_latest,
        effectiveness_delta=eff_delta,
        compounding_positive=compounding_positive,
    )


def render_plain_english_report(snapshot: Mapping[str, Any]) -> str:
    """Render a concise plain-English summary from a live proof snapshot."""
    verdict = str(snapshot.get("honesty_verdict", "no_data"))
    deltas = snapshot.get("compounding_deltas")
    deltas_map = deltas if isinstance(deltas, Mapping) else {}
    observed = int(deltas_map.get("cycles_observed", 0) or 0)
    verified = int(deltas_map.get("cycles_verified", 0) or 0)
    failed = int(deltas_map.get("cycles_failed", 0) or 0)
    incomplete = int(deltas_map.get("cycles_incomplete", 0) or 0)

    if observed == 0:
        return (
            "RSI Live Proof Observer: no RSI proof cycles observed yet "
            f"(verdict={verdict}, files_scanned={len(snapshot.get('files_scanned', []))})."
        )

    lines = [
        (
            f"RSI Live Proof Observer [{verdict}]: {verified}/{observed} cycles live-verified "
            f"(failed={failed}, incomplete={incomplete}, "
            f"pass_rate={float(deltas_map.get('cycle_pass_rate', 0.0)) * 100:.1f}%)."
        )
    ]

    delta_parts: list[str] = []
    if deltas_map.get("latency_ms_delta") is not None:
        delta_parts.append(
            f"latency {deltas_map['latency_ms_first']}ms -> {deltas_map['latency_ms_latest']}ms "
            f"({deltas_map['latency_ms_delta']:+g}ms)"
        )
    if deltas_map.get("cost_usd_delta") is not None:
        delta_parts.append(
            f"cost ${deltas_map['cost_usd_first']:.4f} -> ${deltas_map['cost_usd_latest']:.4f} "
            f"({deltas_map['cost_usd_delta']:+.4f})"
        )
    if deltas_map.get("effectiveness_delta") is not None:
        delta_parts.append(
            f"effectiveness {deltas_map['effectiveness_first']:.2%} -> "
            f"{deltas_map['effectiveness_latest']:.2%} "
            f"({deltas_map['effectiveness_delta']:+.2%})"
        )
    if delta_parts:
        lines.append("Compounding deltas: " + "; ".join(delta_parts) + ".")

    cycles = snapshot.get("cycles")
    if isinstance(cycles, list):
        for cycle in cycles:
            if not isinstance(cycle, Mapping):
                continue
            cid = cycle.get("cycle_id", "unknown")
            level = cycle.get("honesty_level", "unobserved")
            missing = cycle.get("missing_stages") or []
            failed_s = cycle.get("failed_stages") or []
            detail_bits: list[str] = []
            if failed_s:
                detail_bits.append(f"failed={','.join(str(s) for s in failed_s)}")
            if missing:
                detail_bits.append(f"missing={','.join(str(s) for s in missing)}")
            suffix = f" ({'; '.join(detail_bits)})" if detail_bits else " (all 7 stages passed)"
            lines.append(f"- {cid}: {level}{suffix}")

    return "\n".join(lines)


def observe_live_rsi_proof(
    repo_root: Path | str,
    *,
    proof_dir: Path | str | None = None,
    seat_proof_dir: Path | str | None = None,
    seat_receipts: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Observe RSI proof receipts under ``.ops/rsi/`` (or ``proof_dir``) read-only."""
    root = Path(repo_root).resolve()
    target_dir = Path(proof_dir).resolve() if proof_dir is not None else (root / ".ops" / "rsi")

    parse_warnings: list[str] = []
    files_scanned: list[str] = []
    run_state: dict[str, Any] | None = None
    heartbeats_count = 0
    cycle_buckets: dict[str, dict[str, Any]] = {}

    if target_dir.is_dir():
        candidates = sorted(
            (
                p
                for p in target_dir.iterdir()
                if p.is_file()
                and not p.name.startswith(".")
                and p.suffix.lower() in {".json", ".jsonl"}
            ),
            key=lambda p: p.name,
        )
        for path in candidates:
            files_scanned.append(path.name)
            if path.suffix.lower() == ".jsonl":
                try:
                    raw_text = path.read_text(encoding="utf-8-sig")
                except (OSError, UnicodeDecodeError) as exc:
                    parse_warnings.append(f"{path.name}: read error ({exc})")
                    continue
                for line_no, line in enumerate(raw_text.splitlines(), start=1):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except ValueError as exc:
                        parse_warnings.append(f"{path.name}:{line_no}: invalid JSON ({exc})")
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if path.name == "proof_heartbeats.jsonl":
                        heartbeats_count += 1
                    _ingest_record(obj, source=path.name, cycle_buckets=cycle_buckets)
            else:
                try:
                    obj = json.loads(path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError, UnicodeDecodeError) as exc:
                    parse_warnings.append(f"{path.name}: invalid JSON ({exc})")
                    continue
                if not isinstance(obj, dict):
                    continue
                if path.name == "proof_run_state.json":
                    run_state = obj
                _ingest_record(obj, source=path.name, cycle_buckets=cycle_buckets)

    cycles = [
        _finalize_cycle(cycle_id, cycle_buckets[cycle_id]) for cycle_id in sorted(cycle_buckets)
    ]
    deltas = _compute_compounding_deltas(cycles)

    if not cycles:
        honesty_verdict = "no_data"
    elif deltas.cycles_verified == deltas.cycles_observed:
        honesty_verdict = "live_verified"
    elif deltas.cycles_failed > 0:
        honesty_verdict = "failed"
    else:
        honesty_verdict = "partial_observed"

    snapshot = LiveProofSnapshot(
        schema_version=SCHEMA_VERSION,
        observed_utc=_utc_now_iso(),
        proof_dir_present=target_dir.is_dir(),
        files_scanned=files_scanned,
        run_state=run_state,
        heartbeats_count=heartbeats_count,
        canonical_stages=list(RSI_STAGES),
        cycles=[c.to_dict() for c in cycles],
        compounding_deltas=deltas.to_dict(),
        honesty_verdict=honesty_verdict,
        parse_warnings=parse_warnings,
    )
    payload = snapshot.to_dict()
    payload["plain_english_summary"] = render_plain_english_report(payload)
    if seat_proof_dir is not None or seat_receipts is not None:
        from fractalpus.rsi_cockpit.live_seat_observer import observe_live_seat_receipts

        seat_snapshot = observe_live_seat_receipts(
            seat_receipts,
            seat_proof_dir=seat_proof_dir,
        )
        payload["live_seat_snapshot"] = seat_snapshot.to_dict()
    return payload
