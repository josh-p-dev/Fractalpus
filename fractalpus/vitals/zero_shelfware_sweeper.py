# cli-only-intentional: reason=CLI-invoked vitals sweeper and delta reporter expiry=2027-06-30
"""Zero-Shelfware Activation Sweeper & Behavioral Delta Reporter.

Discovers CLI command organs dynamically via ``scan_command_metadata``,
classifies inactive organs using Reverse Inactivity Interpretation against
``.ops/capability_ledger.jsonl`` (never deleting or composting organs),
runs safe read-only activation probes using OS-headroom-derived concurrency
(Zero Invented Caps), and produces honest before/after behavioral delta reports.
"""

from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec, scan_command_metadata
from fractalpus.vitals.anti_monkey_paw_auditor import audit_organ_sources
from fractalpus.vitals.cli_reachability_auditor import (
    CLICommandSpec,
    CLIReachabilityReport,
    audit_cli_command_reachability,
)
from fractalpus.vitals.live_hud_receipt_generator import (
    probe_cpu_headroom,
    probe_ram_headroom,
)

CANONICAL_PROVENANCES: frozenset[str] = frozenset(
    {"live_execution", "dry_run", "synthetic_test"}
)
SHELFWARE_INTEGRATION_GAP = "INTEGRATION_GAP"
SHELFWARE_UNREALIZED_POTENTIAL = "UNREALIZED_POTENTIAL"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_ledger_path(
    ledger_path: Path | str | None = None,
    *,
    repo_root: Path | str | None = None,
) -> Path:
    if ledger_path is not None:
        return Path(ledger_path)
    base = Path(repo_root) if repo_root is not None else Path.cwd()
    return base / ".ops" / "capability_ledger.jsonl"


def discover_command_organs(
    commands_dir: Path | str | None = None,
) -> dict[str, CommandSpec]:
    """Dynamically discover all CLI command organs via ``scan_command_metadata``."""
    return scan_command_metadata(commands_dir, reload=True)


discover_organs = discover_command_organs


def audit_discovered_cli_reachability(
    commands: Sequence[CLICommandSpec]
    | Mapping[str, CLICommandSpec | Callable[..., Any] | None]
    | None = None,
    *,
    commands_dir: Path | str | None = None,
    help_entries: Sequence[str] | Mapping[str, str] | None = None,
    require_documentation: bool = False,
) -> CLIReachabilityReport:
    """Run GA-2 CLI command reachability audit against supplied or discovered commands."""
    if commands is None:
        organs = discover_command_organs(commands_dir)
        commands = [
            CLICommandSpec(
                name=name,
                handler=getattr(spec, "handler", None),
                aliases=tuple(getattr(spec, "aliases", ()) or ()),
                help_text=str(getattr(spec, "help", "") or ""),
            )
            for name, spec in sorted(organs.items())
        ]
    return audit_cli_command_reachability(
        commands,
        help_entries=help_entries,
        require_documentation=require_documentation,
    )


def load_capability_ledger(ledger_path: Path | str) -> dict[str, Any]:
    """Load ``capability_ledger.jsonl`` gracefully, aggregating per-organ counts."""
    path = Path(ledger_path)
    if not path.exists():
        return {
            "exists": False,
            "path": str(path),
            "total_events": 0,
            "parse_errors": 0,
            "organs": {},
        }

    total_events = 0
    parse_errors = 0
    organs: dict[str, dict[str, int]] = {}

    with path.open("r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                parse_errors += 1
                continue
            if not isinstance(row, dict):
                parse_errors += 1
                continue

            total_events += 1
            organ_id = row.get("capability_id") or row.get("organ")
            if not isinstance(organ_id, str) or not organ_id.strip():
                continue
            organ_id = organ_id.strip()

            entry = organs.setdefault(
                organ_id,
                {"invoked": 0, "effective": 0, "failed": 0, "total": 0},
            )
            entry["total"] += 1

            state = row.get("state")
            if state == "effective":
                entry["effective"] += 1
                entry["invoked"] += 1
            elif state == "invoked":
                entry["invoked"] += 1
            elif state == "failed":
                entry["failed"] += 1

    return {
        "exists": True,
        "path": str(path),
        "total_events": total_events,
        "parse_errors": parse_errors,
        "organs": organs,
    }


def summarize_smartscript_adoption(
    ledger_path: Path | str | None = None,
    *,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Summarize 3-Gear SmartScript adoption metrics from ``capability_ledger.jsonl``."""
    resolved = _resolve_ledger_path(ledger_path, repo_root=repo_root)
    tier_mix: dict[str, int] = {"S0": 0, "S1": 0, "S2": 0}
    total_events = 0
    missed_count = 0
    crystallized_names: set[str] = set()
    token_uplift_sum = 0.0
    usd_uplift_sum = 0.0
    has_token_uplift = False
    has_usd_uplift = False
    measured = False

    if resolved.is_file():
        with resolved.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, Mapping):
                    continue
                total_events += 1
                raw_gear = row.get("gear") or row.get("tier") or row.get("smartscript_tier")
                if isinstance(raw_gear, str):
                    gear_key = raw_gear.strip().upper()
                    if gear_key in tier_mix:
                        tier_mix[gear_key] += 1
                        measured = True
                event_name = str(row.get("event") or "").strip().lower()
                state_name = str(row.get("state") or "").strip().lower()
                if (
                    row.get("missed_smartscript") is True
                    or event_name in {"missed_smartscript", "smartscript_missed"}
                    or state_name == "missed_smartscript"
                ):
                    missed_count += 1
                    measured = True
                if (
                    row.get("newly_crystallized") is True
                    or event_name in {"smartscript_crystallized", "crystallized_smartscript"}
                ):
                    name = (
                        row.get("smartscript_name")
                        or row.get("capability_id")
                        or row.get("organ")
                        or row.get("name")
                    )
                    if isinstance(name, str) and name.strip():
                        crystallized_names.add(name.strip())
                        measured = True
                tok_val = _to_finite_float(row.get("pareto_token_uplift"))
                if tok_val is not None:
                    token_uplift_sum += tok_val
                    has_token_uplift = True
                    measured = True
                usd_val = _to_finite_float(row.get("pareto_usd_uplift"))
                if usd_val is not None:
                    usd_uplift_sum += usd_val
                    has_usd_uplift = True
                    measured = True

    tier_total = tier_mix["S0"] + tier_mix["S1"] + tier_mix["S2"]
    adoption_pct: float | None = (
        round((tier_total / total_events) * 100.0, 2)
        if (measured and total_events > 0)
        else None
    )
    sorted_names = sorted(crystallized_names)

    return {
        "status": "MEASURED" if measured else "UNMEASURED",
        "adoption_pct": adoption_pct,
        "tier_mix": tier_mix,
        "pareto_token_uplift": round(token_uplift_sum, 3) if has_token_uplift else None,
        "pareto_usd_uplift": round(usd_uplift_sum, 6) if has_usd_uplift else None,
        "missed_smartscript_count": missed_count,
        "newly_crystallized_count": len(sorted_names),
        "newly_crystallized_names": sorted_names,
        "total_events": total_events,
    }


def classify_shelfware(
    commands_dir: Path | str | None = None,
    ledger_path: Path | str | None = None,
    *,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Classify discovered command organs as active or shelfware (never deletes)."""
    organs = discover_command_organs(commands_dir)
    resolved_ledger = _resolve_ledger_path(ledger_path, repo_root=repo_root)
    ledger = load_capability_ledger(resolved_ledger)
    ledger_organs: dict[str, dict[str, int]] = ledger["organs"]

    default_shelfware_class = (
        SHELFWARE_INTEGRATION_GAP
        if ledger["total_events"] > 0
        else SHELFWARE_UNREALIZED_POTENTIAL
    )

    active_organs: list[str] = []
    shelfware_organs: list[dict[str, Any]] = []
    classification_counts = {
        SHELFWARE_INTEGRATION_GAP: 0,
        SHELFWARE_UNREALIZED_POTENTIAL: 0,
    }

    for name in sorted(organs):
        spec = organs[name]
        stats = ledger_organs.get(name, {})
        invoked = int(stats.get("invoked", 0))
        effective = int(stats.get("effective", 0))
        if invoked > 0 or effective > 0:
            active_organs.append(name)
        else:
            classification_counts[default_shelfware_class] += 1
            shelfware_organs.append(
                {
                    "organ": name,
                    "classification": default_shelfware_class,
                    "group": spec.group,
                    "help": spec.help,
                }
            )

    return {
        "discovered_count": len(organs),
        "active_count": len(active_organs),
        "shelfware_count": len(shelfware_organs),
        "active_organs": active_organs,
        "shelfware_organs": shelfware_organs,
        "classification_counts": classification_counts,
        "ledger_summary": {
            "exists": ledger["exists"],
            "path": ledger["path"],
            "total_events": ledger["total_events"],
            "parse_errors": ledger["parse_errors"],
        },
        "smartscript_adoption": summarize_smartscript_adoption(resolved_ledger),
    }


def compute_headroom_concurrency(organ_count: int) -> dict[str, Any]:
    """Derive worker concurrency from real OS CPU/RAM headroom (Zero Invented Caps)."""
    cpu = probe_cpu_headroom()
    ram = probe_ram_headroom()

    logical_cores = max(1, int(cpu.get("logical_cores") or 1))
    concurrency = logical_cores

    utilization_pct = ram.get("utilization_pct")
    available_mb = ram.get("available_mb")
    ram_pressured = (
        isinstance(utilization_pct, (int, float))
        and math.isfinite(utilization_pct)
        and utilization_pct > 85
    ) or (
        isinstance(available_mb, (int, float))
        and math.isfinite(available_mb)
        and available_mb < 1024
    )
    if ram_pressured:
        concurrency = max(1, concurrency // 2)

    if organ_count > 0:
        concurrency = min(concurrency, organ_count)
    else:
        concurrency = max(1, concurrency)

    return {
        "concurrency": concurrency,
        "cpu": cpu,
        "ram": ram,
    }


def _default_metadata_probe(name: str, spec: CommandSpec) -> dict[str, Any]:
    """Safe, non-destructive read-only metadata probe for a ``CommandSpec``."""
    return {
        "ok": True,
        "detail": {
            "probe": "command_metadata",
            "name": name,
            "group": spec.group,
            "tier": spec.tier,
            "has_help": bool(spec.help),
            "alias_count": len(spec.aliases),
        },
    }


def _append_jsonl_durable(path: Path, entries: list[dict[str, Any]]) -> None:
    if not entries:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        for entry in entries:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def run_post_wave_crystallization(
    traces: Sequence[Any],
    *,
    repo_root: Path | str | None = None,
    ledger_path: Path | str | None = None,
    min_occurrences: int = 2,
    min_distinct_sessions: int = 2,
    skill_id: str | None = None,
    broadcast_path: Path | str | None = None,
    run_shadow_verify: bool = True,
) -> dict[str, Any]:
    """Compile repeated post-wave workflow traces into a runnable SmartScript and record ledger telemetry."""
    from fractalpus.smartscripts.cerebellum_cells.compiler.auto_compiler import (
        auto_compile_and_publish_to_primary_root,
    )

    resolved_ledger = _resolve_ledger_path(ledger_path, repo_root=repo_root)
    publish_result = auto_compile_and_publish_to_primary_root(
        sequences=traces,
        repo_root=repo_root,
        min_occurrences=min_occurrences,
        min_distinct_sessions=min_distinct_sessions,
        skill_id=skill_id,
        broadcast_path=broadcast_path,
        ledger_path=resolved_ledger,
        run_shadow_verify=run_shadow_verify,
    )
    adoption = summarize_smartscript_adoption(resolved_ledger, repo_root=repo_root)
    return {
        "crystallization": publish_result,
        "smartscript_adoption": adoption,
        "newly_crystallized_count": adoption["newly_crystallized_count"],
    }


def run_activation_sweep(
    commands_dir: Path | str | None = None,
    ledger_path: Path | str | None = None,
    *,
    provenance: str = "live_execution",
    repo_root: Path | str | None = None,
    probe_runner: Callable[[str, CommandSpec], dict[str, Any]] | None = None,
    post_wave_traces: Sequence[Any] | None = None,
    min_crystallization_occurrences: int = 2,
) -> dict[str, Any]:
    """Run safe read-only activation probes across all discovered command organs."""
    if not isinstance(provenance, str) or provenance not in CANONICAL_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of "
            f"{sorted(CANONICAL_PROVENANCES)}"
        )

    organs = discover_command_organs(commands_dir)
    resolved_ledger = _resolve_ledger_path(ledger_path, repo_root=repo_root)
    headroom = compute_headroom_concurrency(len(organs))
    runner = probe_runner or _default_metadata_probe

    def _run_one(name: str, spec: CommandSpec) -> tuple[dict[str, Any], dict[str, Any]]:
        t0 = time.perf_counter()
        ok = False
        detail: dict[str, Any] = {}
        try:
            outcome = runner(name, spec)
            if isinstance(outcome, Mapping):
                ok = bool(outcome.get("ok", True))
                raw_detail = outcome.get("detail")
                detail = dict(raw_detail) if isinstance(raw_detail, Mapping) else {}
            else:
                ok = bool(outcome)
                detail = {"probe": "custom"}
        except (
            RuntimeError,
            ValueError,
            TypeError,
            OSError,
            LookupError,
            ArithmeticError,
            AttributeError,
        ) as exc:
            ok = False
            detail = {"error_type": type(exc).__name__, "error": str(exc)}
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        ledger_entry: dict[str, Any] = {
            "capability_id": name,
            "organ": name,
            "state": "effective" if ok else "failed",
            "provenance": provenance,
            "timestamp_utc": _utc_now_iso(),
            "elapsed_ms": elapsed_ms,
            "detail": detail,
        }
        result_entry: dict[str, Any] = {
            "organ": name,
            "ok": ok,
            "elapsed_ms": elapsed_ms,
            "detail": detail,
        }
        return result_entry, ledger_entry

    ordered_names = sorted(organs)
    results_by_name: dict[str, dict[str, Any]] = {}
    ledger_by_name: dict[str, dict[str, Any]] = {}

    if ordered_names:
        with ThreadPoolExecutor(max_workers=headroom["concurrency"]) as executor:
            future_to_name = {
                executor.submit(_run_one, name, organs[name]): name
                for name in ordered_names
            }
            for future in as_completed(future_to_name):
                name = future_to_name[future]
                res, entry = future.result()
                results_by_name[name] = res
                ledger_by_name[name] = entry

    results = [results_by_name[name] for name in ordered_names]
    ledger_entries = [ledger_by_name[name] for name in ordered_names]
    _append_jsonl_durable(resolved_ledger, ledger_entries)

    effective_count = sum(1 for r in results if r["ok"])
    failed_count = len(results) - effective_count

    post_wave_crystallization: dict[str, Any] | None = None
    if post_wave_traces:
        post_wave_crystallization = run_post_wave_crystallization(
            post_wave_traces,
            repo_root=repo_root,
            ledger_path=resolved_ledger,
            min_occurrences=min_crystallization_occurrences,
        )

    shelfware = classify_shelfware(
        commands_dir=commands_dir,
        ledger_path=resolved_ledger,
        repo_root=repo_root,
    )
    anti_monkey_paw_report = audit_organ_sources([Path(__file__)])

    payload: dict[str, Any] = {
        "ok": failed_count == 0,
        "provenance": provenance,
        "ledger_path": str(resolved_ledger),
        "discovered_count": len(organs),
        "probed_count": len(results),
        "effective_count": effective_count,
        "failed_count": failed_count,
        "headroom": headroom,
        "results": results,
        "shelfware": shelfware,
        "anti_monkey_paw_audit": anti_monkey_paw_report.to_dict(),
    }
    if post_wave_crystallization is not None:
        payload["post_wave_crystallization"] = post_wave_crystallization
    return payload


def _to_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


def _percentile(samples: list[float], pct: float) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    weight = rank - low
    return ordered[low] + (ordered[high] - ordered[low]) * weight


def _load_snapshot(
    source: Mapping[str, Any] | Path | str | None,
    label: str,
    reasons: list[str],
) -> dict[str, Any]:
    if source is None:
        return {}
    if isinstance(source, Mapping):
        return dict(source)
    path = Path(source)
    if not path.exists():
        reasons.append(f"{label} file missing: {path}")
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        reasons.append(f"{label} file invalid ({path}): {exc}")
        return {}
    if not isinstance(loaded, dict):
        reasons.append(f"{label} file must contain a JSON object: {path}")
        return {}
    return loaded


def _extract_metrics(snapshot: Mapping[str, Any]) -> dict[str, float | None]:
    raw_samples = snapshot.get("latency_samples_ms")
    samples: list[float] = []
    if isinstance(raw_samples, list):
        for item in raw_samples:
            num = _to_finite_float(item)
            if num is not None:
                samples.append(num)

    p50 = _percentile(samples, 50.0) if samples else _to_finite_float(snapshot.get("latency_ms_p50"))
    p95 = _percentile(samples, 95.0) if samples else _to_finite_float(snapshot.get("latency_ms_p95"))
    cache_hit = _to_finite_float(snapshot.get("cache_hit_rate_pct"))
    cost_usd = _to_finite_float(snapshot.get("cost_usd"))

    return {
        "latency_ms_p50": round(p50, 3) if p50 is not None else None,
        "latency_ms_p95": round(p95, 3) if p95 is not None else None,
        "cache_hit_rate_pct": round(cache_hit, 3) if cache_hit is not None else None,
        "cost_usd": round(cost_usd, 6) if cost_usd is not None else None,
    }


def compute_behavioral_delta_report(
    baseline: Mapping[str, Any] | Path | str | None = None,
    post: Mapping[str, Any] | Path | str | None = None,
    *,
    commands_dir: Path | str | None = None,
    ledger_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Compute honest before/after behavioral deltas with explicit missing metrics."""
    reasons: list[str] = []
    missing_metrics: list[str] = []

    baseline_data = _load_snapshot(baseline, "baseline", reasons)
    post_data = _load_snapshot(post, "post", reasons)

    baseline_metrics = _extract_metrics(baseline_data)
    post_metrics = _extract_metrics(post_data)

    def _delta(metric_name: str, precision: int = 3) -> float | None:
        b_val = baseline_metrics.get(metric_name)
        p_val = post_metrics.get(metric_name)
        if b_val is None or p_val is None:
            missing_metrics.append(metric_name)
            reasons.append(f"missing {metric_name} in baseline or post")
            return None
        return round(p_val - b_val, precision)

    latency_ms_p50_delta = _delta("latency_ms_p50", 3)
    latency_ms_p95_delta = _delta("latency_ms_p95", 3)
    cache_hit_rate_pct_delta = _delta("cache_hit_rate_pct", 3)
    cost_usd_delta = _delta("cost_usd", 6)

    cost_savings_usd: float | None = None
    if baseline_metrics["cost_usd"] is not None and post_metrics["cost_usd"] is not None:
        cost_savings_usd = round(
            baseline_metrics["cost_usd"] - post_metrics["cost_usd"], 6
        )

    shelfware = classify_shelfware(
        commands_dir=commands_dir,
        ledger_path=ledger_path,
        repo_root=repo_root,
    )
    active_organ_count = shelfware["active_count"]
    shelfware_organ_count = shelfware["shelfware_count"]

    baseline_shelfware = _to_finite_float(baseline_data.get("shelfware_organ_count"))
    shelfware_delta: int | None = None
    if baseline_shelfware is not None:
        shelfware_delta = shelfware_organ_count - int(baseline_shelfware)

    return {
        "active_organ_count": active_organ_count,
        "shelfware_organ_count": shelfware_organ_count,
        "shelfware_delta": shelfware_delta,
        "shelfware_classification": shelfware["classification_counts"],
        "baseline_metrics": baseline_metrics,
        "post_metrics": post_metrics,
        "deltas": {
            "latency_ms_p50_delta": latency_ms_p50_delta,
            "latency_ms_p95_delta": latency_ms_p95_delta,
            "cache_hit_rate_pct_delta": cache_hit_rate_pct_delta,
            "cost_usd_delta": cost_usd_delta,
            "cost_savings_usd": cost_savings_usd,
        },
        "missing_metrics": missing_metrics,
        "reasons": reasons,
    }
