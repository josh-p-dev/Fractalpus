"""Automated Live ``.ops/SCOREBOARD.md`` Wave-Outcome Publisher.

Pure Python 3.10+ stdlib. Streams real local ``.ops/`` ledgers read-only:
  - ``capability_ledger.jsonl``
  - ``budget_ledger.db``
  - ``wave_scorecard.jsonl`` (or ``rsi/wave_scorecard.jsonl``)
  - ``jev_receipts.jsonl``
  - ``gravity_well_interventions.jsonl`` (or ``eval/gravity_well_interventions.jsonl``)

Missing or empty dimensions are always reported honestly as ``UNMEASURED``.
Never fabricates baselines, savings multipliers, or green values.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

UNMEASURED = "UNMEASURED"
SCOREBOARD_SCHEMA_VERSION = "1.0"
DEFAULT_SCOREBOARD_FILENAME = "SCOREBOARD.md"

_WAVE_SCORECARD_CANDIDATES = (
    "wave_scorecard.jsonl",
    "rsi/wave_scorecard.jsonl",
)
_GRAVITY_WELL_CANDIDATES = (
    "gravity_well_interventions.jsonl",
    "eval/gravity_well_interventions.jsonl",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _format_decimal(value: Decimal | None, places: int = 6) -> str:
    if value is None:
        return UNMEASURED
    quant = Decimal(10) ** (-places)
    return f"{value.quantize(quant):.6f}" if places == 6 else str(value.quantize(quant))


def _first_existing(ops_dir: Path, candidates: tuple[str, ...]) -> Path | None:
    for rel in candidates:
        candidate = ops_dir / rel
        if candidate.is_file():
            return candidate
    return None


def _pick_ts(row: Mapping[str, Any]) -> str | None:
    for key in (
        "timestamp_utc",
        "computed_utc",
        "ts_utc",
        "recorded_at",
        "timestamp",
        "created_at",
        "ts",
    ):
        raw = row.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _is_live_capability_event(row: Mapping[str, Any]) -> bool:
    """Mirror canonical live-event eligibility (excludes synthetic/dry_run/{})."""
    cap_id = str(row.get("capability_id") or row.get("organ") or "").strip()
    state = str(row.get("state") or "").strip()
    if not cap_id or not state:
        return False
    provenance = row.get("provenance")
    source = provenance.get("source") if isinstance(provenance, Mapping) else provenance
    if source != "live_execution":
        return False
    return not any(
        data.get(flag)
        for data in (row, provenance, row.get("detail"))
        if isinstance(data, Mapping)
        for flag in ("dry_run", "fixture", "synthetic_test")
    )


def _finite_float(
    value: Any,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (ValueError, TypeError):
        return None
    if not math.isfinite(num):
        return None
    if min_value is not None and num < min_value:
        return None
    if max_value is not None and num > max_value:
        return None
    return num


def _update_latest_ts(current: str | None, candidate: str | None) -> str | None:
    if not candidate:
        return current
    if not current or candidate > current:
        return candidate
    return current


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _scan_capability_ledger(ops_dir: Path) -> dict[str, Any]:
    path = ops_dir / "capability_ledger.jsonl"
    if not path.is_file():
        return {
            "status": UNMEASURED,
            "source_path": None,
            "total_events": 0,
            "eligible_live_events": 0,
            "excluded_non_live_events": 0,
            "parse_errors": 0,
            "state_counts": {},
            "provenance_counts": {},
            "invoked_count": 0,
            "effective_count": 0,
            "failed_count": 0,
            "distinct_capabilities": 0,
            "distinct_invoked": 0,
            "distinct_effective": 0,
            "effective_ratio": None,
            "latest_timestamp_utc": None,
        }

    total_events = 0
    eligible_live_events = 0
    parse_errors = 0
    state_counts: Counter[str] = Counter()
    provenance_counts: Counter[str] = Counter()
    distinct_caps: set[str] = set()
    distinct_invoked: set[str] = set()
    distinct_effective: set[str] = set()
    latest_ts: str | None = None

    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                parse_errors += 1
                continue
            if not isinstance(obj, Mapping):
                parse_errors += 1
                continue
            total_events += 1
            if not _is_live_capability_event(obj):
                prov = obj.get("provenance")
                prov_str = (
                    str(prov.get("source") if isinstance(prov, Mapping) else prov or "unknown")
                    .strip()
                    .lower()
                )
                provenance_counts[prov_str] += 1
                continue
            eligible_live_events += 1
            cap_id = str(obj.get("capability_id") or obj.get("organ") or "").strip()
            distinct_caps.add(cap_id)
            state = str(obj.get("state") or "unknown").strip().lower()
            state_counts[state] += 1
            provenance_counts["live_execution"] += 1
            if state == "invoked":
                distinct_invoked.add(cap_id)
            elif state == "effective":
                distinct_effective.add(cap_id)
            latest_ts = _update_latest_ts(latest_ts, _pick_ts(obj))

    invoked_count = state_counts.get("invoked", 0)
    effective_count = state_counts.get("effective", 0)
    failed_count = state_counts.get("failed", 0) + state_counts.get("error", 0)
    effective_ratio: float | None = None
    if distinct_invoked:
        effective_ratio = round(len(distinct_effective) / len(distinct_invoked), 4)
    elif invoked_count > 0:
        effective_ratio = round(effective_count / invoked_count, 4)

    return {
        "status": "MEASURED" if eligible_live_events > 0 else UNMEASURED,
        "source_path": str(path),
        "total_events": total_events,
        "eligible_live_events": eligible_live_events,
        "excluded_non_live_events": total_events - eligible_live_events,
        "parse_errors": parse_errors,
        "state_counts": dict(sorted(state_counts.items())),
        "provenance_counts": dict(sorted(provenance_counts.items())),
        "invoked_count": invoked_count,
        "effective_count": effective_count,
        "failed_count": failed_count,
        "distinct_capabilities": len(distinct_caps),
        "distinct_invoked": len(distinct_invoked),
        "distinct_effective": len(distinct_effective),
        "effective_ratio": effective_ratio,
        "latest_timestamp_utc": latest_ts,
    }


def _scan_budget_ledger(ops_dir: Path) -> dict[str, Any]:
    path = ops_dir / "budget_ledger.db"
    if not path.is_file():
        return {
            "status": UNMEASURED,
            "source_path": None,
            "reservation_count": 0,
            "state_counts": {},
            "estimated_usd_total": None,
            "actual_usd_total": None,
            "refund_usd_total": None,
            "window_spend_rows": 0,
            "window_spend_usd_total": None,
            "scope_caps_count": 0,
            "error": None,
        }

    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
        conn.execute("BEGIN")
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        state_counts: dict[str, int] = {}
        reservation_count = 0
        estimated_total = Decimal("0")
        actual_total = Decimal("0")
        refund_total = Decimal("0")
        has_actual = False
        has_refund = False

        if "reservations" in tables:
            for state, cnt in conn.execute(
                "SELECT state, COUNT(*) FROM reservations GROUP BY state"
            ):
                key = str(state or "UNKNOWN").strip().upper()
                count_val = int(cnt)
                state_counts[key] = count_val
                reservation_count += count_val
            for est_raw, act_raw, ref_raw in conn.execute(
                "SELECT estimated_usd, actual_usd, refund_usd FROM reservations"
            ):
                est_dec = _safe_decimal(est_raw)
                if est_dec is not None:
                    estimated_total += est_dec
                act_dec = _safe_decimal(act_raw)
                if act_dec is not None:
                    actual_total += act_dec
                    has_actual = True
                ref_dec = _safe_decimal(ref_raw)
                if ref_dec is not None:
                    refund_total += ref_dec
                    has_refund = True

        window_spend_rows = 0
        window_spend_total = Decimal("0")
        if "window_spend" in tables:
            for (spent_raw,) in conn.execute("SELECT spent_usd FROM window_spend"):
                window_spend_rows += 1
                dec = _safe_decimal(spent_raw)
                if dec is not None:
                    window_spend_total += dec

        scope_caps_count = 0
        if "scope_caps" in tables:
            row = conn.execute("SELECT COUNT(*) FROM scope_caps").fetchone()
            scope_caps_count = int(row[0]) if row else 0

        has_data = reservation_count > 0 or window_spend_rows > 0
        return {
            "status": "MEASURED" if has_data else UNMEASURED,
            "source_path": str(path),
            "reservation_count": reservation_count,
            "state_counts": dict(sorted(state_counts.items())),
            "estimated_usd_total": str(estimated_total.quantize(Decimal("0.000001")))
            if reservation_count > 0
            else None,
            "actual_usd_total": str(actual_total.quantize(Decimal("0.000001")))
            if has_actual
            else None,
            "refund_usd_total": str(refund_total.quantize(Decimal("0.000001")))
            if has_refund
            else None,
            "window_spend_rows": window_spend_rows,
            "window_spend_usd_total": str(
                window_spend_total.quantize(Decimal("0.000001"))
            )
            if window_spend_rows > 0
            else None,
            "scope_caps_count": scope_caps_count,
            "error": None,
        }
    except (sqlite3.Error, OSError, ValueError) as exc:
        return {
            "status": UNMEASURED,
            "source_path": str(path),
            "reservation_count": 0,
            "state_counts": {},
            "estimated_usd_total": None,
            "actual_usd_total": None,
            "refund_usd_total": None,
            "window_spend_rows": 0,
            "window_spend_usd_total": None,
            "scope_caps_count": 0,
            "error": str(exc),
        }
    finally:
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            conn.close()


def _scan_wave_scorecards(ops_dir: Path) -> dict[str, Any]:
    path = _first_existing(ops_dir, _WAVE_SCORECARD_CANDIDATES)
    if path is None:
        return {
            "status": UNMEASURED,
            "source_path": None,
            "wave_count": 0,
            "parse_errors": 0,
            "latest_wave_id": None,
            "latest_timestamp_utc": None,
            "perturbation_pass_rate": None,
            "hook_latency_ms_p50": None,
            "prevented_disaster_credits": None,
            "generational_e_value": None,
            "verified_pr_merges": None,
            "invalid_fields": [],
        }

    wave_count = 0
    parse_errors = 0
    latest_row: Mapping[str, Any] | None = None
    latest_ts: str | None = None
    total_prevented = 0
    has_prevented = False
    total_merges = 0
    has_merges = False

    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                parse_errors += 1
                continue
            if not isinstance(obj, Mapping):
                parse_errors += 1
                continue
            wave_count += 1
            row_ts = _pick_ts(obj)
            # Select row and timestamp from the SAME chronologically latest record.
            if latest_row is None:
                latest_row = obj
                latest_ts = row_ts
            elif row_ts is not None and (latest_ts is None or row_ts >= latest_ts):
                latest_row = obj
                latest_ts = row_ts
            elif row_ts is None and latest_ts is None:
                latest_row = obj

            if isinstance(obj.get("prevented_disaster_credits"), (int, float)) and not isinstance(
                obj.get("prevented_disaster_credits"), bool
            ):
                total_prevented += int(obj["prevented_disaster_credits"])
                has_prevented = True
            merge_val = obj.get("merged_pr_count")
            if merge_val is None:
                merge_val = obj.get("verified_pr_merges")
            if isinstance(merge_val, (int, float)) and not isinstance(merge_val, bool):
                total_merges += int(merge_val)
                has_merges = True

    if latest_row is None:
        return {
            "status": UNMEASURED,
            "source_path": str(path),
            "wave_count": 0,
            "parse_errors": parse_errors,
            "latest_wave_id": None,
            "latest_timestamp_utc": None,
            "perturbation_pass_rate": None,
            "hook_latency_ms_p50": None,
            "prevented_disaster_credits": None,
            "generational_e_value": None,
            "verified_pr_merges": None,
            "invalid_fields": [],
        }

    kpis = latest_row.get("kpis") if isinstance(latest_row.get("kpis"), Mapping) else {}
    invalid_fields: list[str] = []

    def _raw_field(key: str) -> Any:
        return latest_row.get(key) if key in latest_row else kpis.get(key)

    def _domain_num(
        key: str,
        *,
        min_value: float | None = None,
        max_value: float | None = None,
    ) -> float | None:
        raw = _raw_field(key)
        if raw is None:
            return None
        val = _finite_float(raw, min_value=min_value, max_value=max_value)
        if val is None:
            invalid_fields.append(key)
        return val

    pass_rate = _domain_num("perturbation_pass_rate", min_value=0.0, max_value=1.0)
    latency_ms = _domain_num("hook_latency_ms_p50", min_value=0.0)
    e_val = _domain_num("generational_e_value", min_value=0.0)
    if e_val is None and _raw_field("generational_e_value") is None:
        e_val = _domain_num("e_value", min_value=0.0)

    return {
        "status": "MEASURED",
        "source_path": str(path),
        "wave_count": wave_count,
        "parse_errors": parse_errors,
        "latest_wave_id": str(latest_row.get("wave_id") or "") or None,
        "latest_timestamp_utc": latest_ts,
        "perturbation_pass_rate": pass_rate,
        "hook_latency_ms_p50": latency_ms,
        "prevented_disaster_credits": total_prevented if has_prevented else None,
        "generational_e_value": e_val,
        "verified_pr_merges": total_merges if has_merges else None,
        "invalid_fields": invalid_fields,
    }


def _scan_jev_receipts(ops_dir: Path) -> dict[str, Any]:
    path = ops_dir / "jev_receipts.jsonl"
    if not path.is_file():
        return {
            "status": UNMEASURED,
            "source_path": None,
            "total_calls": 0,
            "eligible_call_count": 0,
            "skipped_anchor_rows": 0,
            "parse_errors": 0,
            "error_calls": 0,
            "cache_hits": 0,
            "answered_models": [],
            "caller_scopes": {},
            "cost_usd_est_total": None,
            "latest_timestamp_utc": None,
        }

    total_calls = 0
    eligible_calls = 0
    skipped_anchors = 0
    parse_errors = 0
    error_calls = 0
    cache_hits = 0
    models: set[str] = set()
    scopes: Counter[str] = Counter()
    cost_total = Decimal("0")
    has_cost = False
    latest_ts: str | None = None

    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                parse_errors += 1
                continue
            if not isinstance(obj, Mapping):
                parse_errors += 1
                continue
            if str(obj.get("record_type") or "").strip().lower() == "rotation_anchor":
                skipped_anchors += 1
                continue
            model = str(obj.get("answered_model") or "").strip()
            scope = str(obj.get("caller_scope") or "").strip()
            call_id = str(obj.get("call_id") or "").strip()
            # Reject empty/unidentified metadata rows (e.g. {}).
            if not (model or scope or call_id):
                parse_errors += 1
                continue
            total_calls += 1
            eligible_calls += 1
            if obj.get("error_code") is not None or obj.get("http_error_summary"):
                error_calls += 1
            if obj.get("cache_hit") is True:
                cache_hits += 1
            if model:
                models.add(model)
            if scope:
                scopes[scope] += 1
            cost_dec = _safe_decimal(obj.get("cost_usd_est"))
            if cost_dec is not None:
                cost_total += cost_dec
                has_cost = True
            latest_ts = _update_latest_ts(latest_ts, _pick_ts(obj))

    return {
        "status": "MEASURED" if eligible_calls > 0 else UNMEASURED,
        "source_path": str(path),
        "total_calls": total_calls,
        "eligible_call_count": eligible_calls,
        "skipped_anchor_rows": skipped_anchors,
        "parse_errors": parse_errors,
        "error_calls": error_calls,
        "cache_hits": cache_hits,
        "answered_models": sorted(models),
        "caller_scopes": dict(sorted(scopes.items())),
        "cost_usd_est_total": _format_decimal(cost_total if has_cost else None),
        "latest_timestamp_utc": latest_ts,
    }


def _scan_gravity_well_interventions(ops_dir: Path) -> dict[str, Any]:
    path = _first_existing(ops_dir, _GRAVITY_WELL_CANDIDATES)
    if path is None:
        return {
            "status": UNMEASURED,
            "source_path": None,
            "total_interventions": 0,
            "parse_errors": 0,
            "prevented_count": 0,
            "trigger_counts": {},
            "latest_timestamp_utc": None,
        }

    total = 0
    parse_errors = 0
    prevented_ids: set[str] = set()
    triggers: Counter[str] = Counter()
    latest_ts: str | None = None

    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line_idx, raw_line in enumerate(handle):
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                parse_errors += 1
                continue
            if not isinstance(obj, Mapping):
                parse_errors += 1
                continue
            total += 1
            outcome = str(obj.get("outcome") or "").strip().lower()
            is_prevented = (
                obj.get("prevented") is True
                or obj.get("plan_delta_detected") is True
                or outcome in {"prevented", "aborted", "rerouted", "pivoted"}
            )
            if is_prevented:
                # One SS-31 credit per unique warning_id challenge (bridge contract).
                wid = str(obj.get("warning_id") or "").strip() or f"__row_{line_idx}"
                prevented_ids.add(wid)
            trig = str(obj.get("trigger") or obj.get("reason") or "").strip()
            if trig:
                triggers[trig] += 1
            latest_ts = _update_latest_ts(latest_ts, _pick_ts(obj))

    return {
        "status": "MEASURED" if total > 0 else UNMEASURED,
        "source_path": str(path),
        "total_interventions": total,
        "parse_errors": parse_errors,
        "prevented_count": len(prevented_ids),
        "trigger_counts": dict(sorted(triggers.items())),
        "latest_timestamp_utc": latest_ts,
    }


def collect_scoreboard_metrics(
    ops_dir: Path | str,
    *,
    head_sha: str | None = None,
) -> dict[str, Any]:
    """Aggregate real measured telemetry from ``.ops/`` ledgers read-only."""
    resolved_ops = Path(ops_dir).expanduser()
    capability = _scan_capability_ledger(resolved_ops)
    budget = _scan_budget_ledger(resolved_ops)
    waves = _scan_wave_scorecards(resolved_ops)
    jev = _scan_jev_receipts(resolved_ops)
    gravity = _scan_gravity_well_interventions(resolved_ops)

    dimensions = {
        "capability_ledger": capability["status"],
        "budget_ledger": budget["status"],
        "wave_scorecard": waves["status"],
        "jev_receipts": jev["status"],
        "gravity_well_interventions": gravity["status"],
    }
    measured_count = sum(1 for v in dimensions.values() if v == "MEASURED")
    unmeasured_dimensions = sorted(k for k, v in dimensions.items() if v != "MEASURED")

    return {
        "schema_version": SCOREBOARD_SCHEMA_VERSION,
        "generated_at_utc": _utc_now_iso(),
        "head_sha": head_sha.strip() if isinstance(head_sha, str) and head_sha.strip() else None,
        "ops_dir": str(resolved_ops),
        "dimensions": dimensions,
        "measured_dimensions_count": measured_count,
        "total_dimensions_count": len(dimensions),
        "unmeasured_dimensions": unmeasured_dimensions,
        "capability_ledger": capability,
        "budget_ledger": budget,
        "wave_scorecard": waves,
        "jev_receipts": jev,
        "gravity_well_interventions": gravity,
    }


def _fmt(val: Any) -> str:
    if val is None or val == "":
        return UNMEASURED
    return str(val)


def render_scoreboard_markdown(metrics: Mapping[str, Any]) -> str:
    """Render honest Markdown ``SCOREBOARD.md`` strictly from measured metrics."""
    cap = metrics.get("capability_ledger") if isinstance(metrics.get("capability_ledger"), Mapping) else {}
    bud = metrics.get("budget_ledger") if isinstance(metrics.get("budget_ledger"), Mapping) else {}
    wav = metrics.get("wave_scorecard") if isinstance(metrics.get("wave_scorecard"), Mapping) else {}
    jev = metrics.get("jev_receipts") if isinstance(metrics.get("jev_receipts"), Mapping) else {}
    grv = metrics.get("gravity_well_interventions") if isinstance(metrics.get("gravity_well_interventions"), Mapping) else {}

    lines = [
        "# Fractalpus Live Wave Scoreboard (`.ops/SCOREBOARD.md`)",
        "",
        "> Auto-generated read-only from real `.ops/` receipts. Missing telemetry is marked `UNMEASURED`.",
        "",
        f"- **Generated UTC:** `{_fmt(metrics.get('generated_at_utc'))}`",
        f"- **HEAD SHA:** `{_fmt(metrics.get('head_sha'))}`",
        f"- **Measured Dimensions:** `{metrics.get('measured_dimensions_count', 0)}/{metrics.get('total_dimensions_count', 5)}`",
        f"- **Unmeasured Dimensions:** `{', '.join(metrics.get('unmeasured_dimensions') or []) or 'none'}`",
        "",
        "## Source Dimension Matrix",
        "",
        "| Dimension | Status | Key Measured Values | Parse Errors |",
        "| :--- | :---: | :--- | :---: |",
        (
            f"| `capability_ledger.jsonl` | `{_fmt(cap.get('status'))}` | "
            f"events={cap.get('total_events', 0)}, invoked={cap.get('invoked_count', 0)}, "
            f"effective={cap.get('effective_count', 0)}, failed={cap.get('failed_count', 0)}, "
            f"distinct_caps={cap.get('distinct_capabilities', 0)}, "
            f"effective_ratio={_fmt(cap.get('effective_ratio'))} | "
            f"{cap.get('parse_errors', 0)} |"
        ),
        (
            f"| `budget_ledger.db` | `{_fmt(bud.get('status'))}` | "
            f"reservations={bud.get('reservation_count', 0)}, "
            f"estimated_usd={_fmt(bud.get('estimated_usd_total'))}, "
            f"actual_usd={_fmt(bud.get('actual_usd_total'))}, "
            f"window_spend_rows={bud.get('window_spend_rows', 0)} | "
            f"{'err' if bud.get('error') else 0} |"
        ),
        (
            f"| `wave_scorecard.jsonl` | `{_fmt(wav.get('status'))}` | "
            f"waves={wav.get('wave_count', 0)}, "
            f"latest_wave={_fmt(wav.get('latest_wave_id'))}, "
            f"merges={_fmt(wav.get('verified_pr_merges'))}, "
            f"perturbation_pass_rate={_fmt(wav.get('perturbation_pass_rate'))}, "
            f"hook_latency_ms_p50={_fmt(wav.get('hook_latency_ms_p50'))}, "
            f"e_value={_fmt(wav.get('generational_e_value'))} | "
            f"{wav.get('parse_errors', 0)} |"
        ),
        (
            f"| `jev_receipts.jsonl` | `{_fmt(jev.get('status'))}` | "
            f"calls={jev.get('total_calls', 0)}, "
            f"errors={jev.get('error_calls', 0)}, "
            f"cache_hits={jev.get('cache_hits', 0)}, "
            f"cost_usd_est={_fmt(jev.get('cost_usd_est_total'))} | "
            f"{jev.get('parse_errors', 0)} |"
        ),
        (
            f"| `gravity_well_interventions.jsonl` | `{_fmt(grv.get('status'))}` | "
            f"interventions={grv.get('total_interventions', 0)}, "
            f"prevented={grv.get('prevented_count', 0)} | "
            f"{grv.get('parse_errors', 0)} |"
        ),
        "",
        "## Wave-Outcome KPIs",
        "",
        f"- **Verified PR Merges:** `{_fmt(wav.get('verified_pr_merges'))}`",
        f"- **Perturbation Pass Rate:** `{_fmt(wav.get('perturbation_pass_rate'))}`",
        f"- **Native Hook Latency p50 (ms):** `{_fmt(wav.get('hook_latency_ms_p50'))}`",
        f"- **SS-31 Prevented-Disaster Credits:** `{_fmt(wav.get('prevented_disaster_credits'))}`",
        f"- **Generational e-value:** `{_fmt(wav.get('generational_e_value'))}`",
        f"- **Jev Models Observed:** `{', '.join(jev.get('answered_models') or []) or UNMEASURED}`",
        "",
    ]
    return "\n".join(lines)


def publish_scoreboard(
    ops_dir: Path | str | None = None,
    *,
    repo_root: Path | str | None = None,
    out_path: Path | str | None = None,
    head_sha: str | None = None,
) -> dict[str, Any]:
    """Collect real ``.ops/`` metrics and atomically write ``.ops/SCOREBOARD.md``."""
    resolved_root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    resolved_ops = Path(ops_dir).expanduser() if ops_dir is not None else (resolved_root / ".ops")
    target = (
        Path(out_path).expanduser()
        if out_path is not None
        else (resolved_ops / DEFAULT_SCOREBOARD_FILENAME)
    )
    metrics = collect_scoreboard_metrics(resolved_ops, head_sha=head_sha)
    markdown = render_scoreboard_markdown(metrics)
    _atomic_write_text(target, markdown)
    return {
        "status": "ok",
        "out_path": str(target),
        "metrics": metrics,
        "bytes_written": len(markdown.encode("utf-8")),
    }
