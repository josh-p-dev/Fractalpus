"""Autopilot Tick Organ Wiring.

Wires three core live organs into a single crash-safe Autopilot tick:
1. ``hud_refresh`` — refreshes live HUD receipts via
   ``refresh_live_hud_receipts(...)`` and verifies ``unavailable_count == 0``.
2. ``smartscript_auto_heal`` — detects and auto-heals degraded SmartScripts
   via ``detect_degraded_smartscripts`` / ``auto_heal_degraded_smartscripts``.
3. ``s2_floor_arbitrage`` — probes live OS RAM & CPU headroom, computes
   adaptive concurrency via ``AdaptiveConcurrencyGovernor``, and dispatches
   workloads through ``S2FloorArbitrageActivator``.

Honors:
- Wheel-safe ``fractalpus.*`` and stdlib imports only (zero ``scripts.*``).
- Zero invented concurrency caps (computed dynamically from OS headroom).
- Honesty Ladder provenance (``live`` / ``live_verified`` only when both
  ``live=True`` and an explicit ``executor`` is supplied).
- Atomic receipt persistence via ``atomic_write_json`` + compact JSONL history.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ci.autonomous_ci_healer import run_ci_self_heal_tick
from fractalpus.routing.s2_floor_arbitrage import (
    AdaptiveConcurrencyGovernor,
    HeadroomSnapshot,
    S2FloorArbitrageActivator,
)
from fractalpus.smartscripts.deopt_auto_healer import (
    ShadowChecker,
    auto_heal_degraded_smartscripts,
    detect_degraded_smartscripts,
)
from fractalpus.smartscripts.fleet_pack_healer import (
    run_autopilot_smartscript_heal_tick,
)
from fractalpus.vitals.live_hud_receipt_generator import (
    atomic_write_json,
    probe_cpu_headroom,
    probe_ram_headroom,
    refresh_live_hud_receipts,
)

SCHEMA_VERSION = "1.0"
DEFAULT_RECEIPT_REL = Path(".ops") / "autopilot_tick_organ_wiring_receipt.json"
DEFAULT_HISTORY_REL = Path(".ops") / "autopilot_tick_organ_wiring_history.jsonl"


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _compute_cpu_idle_pct(cpu_probe: Mapping[str, Any]) -> float:
    """Derive an approximate CPU idle percentage from live OS load telemetry."""
    cores = max(1, int(cpu_probe.get("logical_cores") or 1))
    load_1m = cpu_probe.get("load_avg_1m")
    if load_1m is None:
        return 80.0
    try:
        busy_pct = (float(load_1m) / float(cores)) * 100.0
    except (TypeError, ValueError):
        return 80.0
    idle = 100.0 - busy_pct
    if idle < 0.0:
        return 0.0
    if idle > 100.0:
        return 100.0
    return round(idle, 2)


def _build_live_headroom_snapshot() -> tuple[HeadroomSnapshot, dict[str, Any]]:
    """Probe live OS RAM/CPU headroom and construct a ``HeadroomSnapshot``."""
    ram_probe = probe_ram_headroom()
    cpu_probe = probe_cpu_headroom()
    avail_raw = ram_probe.get("available_mb")
    try:
        available_ram_mb = float(avail_raw) if avail_raw is not None else 4096.0
    except (TypeError, ValueError):
        available_ram_mb = 4096.0
    cpu_idle_pct = _compute_cpu_idle_pct(cpu_probe)
    snapshot = HeadroomSnapshot(
        available_ram_mb=available_ram_mb,
        cpu_idle_pct=cpu_idle_pct,
    )
    details: dict[str, Any] = {
        "ram": dict(ram_probe),
        "cpu": dict(cpu_probe),
        "logical_cores": int(cpu_probe.get("logical_cores") or 1),
        "available_ram_mb": snapshot.available_ram_mb,
        "cpu_idle_pct": snapshot.cpu_idle_pct,
        "ram_per_dispatch_mb": snapshot.ram_per_dispatch_mb,
    }
    return snapshot, details


def _normalize_workload(item: TickWorkload | Mapping[str, Any]) -> TickWorkload:
    if isinstance(item, TickWorkload):
        return item
    if isinstance(item, Mapping):
        workload = str(item.get("workload") or "").strip()
        prompt = str(item.get("prompt") or "")
        meta_raw = item.get("metadata")
        metadata = dict(meta_raw) if isinstance(meta_raw, Mapping) else {}
        return TickWorkload(workload=workload, prompt=prompt, metadata=metadata)
    raise TypeError(f"Unsupported workload entry type: {type(item).__name__}")


def _append_history_line(path: Path, summary: Mapping[str, Any]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(summary), sort_keys=True, separators=(",", ":")) + "\n"
    with target.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
    return target


@dataclass(frozen=True)
class TickWorkload:
    """Workload descriptor dispatched during the ``s2_floor_arbitrage`` phase."""

    workload: str
    prompt: str
    metadata: dict[str, Any] = field(default_factory=dict)


class AutopilotTickOrganWiring:
    """Executes one Autopilot tick across HUD refresh, SmartScript heal, and S2 arbitrage."""

    def __init__(
        self,
        repo_root: Path | str,
        *,
        worktree: Path | str | None = None,
        smartscript_store_dir: Path | str | None = None,
        receipt_path: Path | str | None = None,
        history_path: Path | str | None = None,
        s2_cache_dir: Path | str | None = None,
        s2_receipts_path: Path | str | None = None,
        s2_model_slug: str | None = None,
        governor: AdaptiveConcurrencyGovernor | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.worktree = Path(worktree).resolve() if worktree is not None else self.repo_root
        self.smartscript_store_dir = (
            Path(smartscript_store_dir)
            if smartscript_store_dir is not None
            else self.repo_root / ".ops" / "smartscripts"
        )
        self.receipt_path = (
            Path(receipt_path)
            if receipt_path is not None
            else self.repo_root / DEFAULT_RECEIPT_REL
        )
        self.history_path = (
            Path(history_path)
            if history_path is not None
            else self.repo_root / DEFAULT_HISTORY_REL
        )
        self.s2_cache_dir = Path(s2_cache_dir) if s2_cache_dir is not None else None
        self.s2_receipts_path = Path(s2_receipts_path) if s2_receipts_path is not None else None
        self.s2_model_slug = s2_model_slug
        self.governor = governor or AdaptiveConcurrencyGovernor()

    def run_tick(
        self,
        *,
        workloads: Sequence[TickWorkload | Mapping[str, Any]] | None = None,
        gpu_preference: str | None = None,
        nvidia_smi_runner: Callable[..., Any] | None = None,
        dry_run: bool = False,
        shadow_checker: ShadowChecker | None = None,
        executor: Callable[..., Any] | None = None,
        live: bool = False,
        now_utc: datetime | None = None,
        ci_pending_failures: Sequence[Mapping[str, Any]] | None = None,
        ci_command_runner: Callable[..., Any] | None = None,
        ci_shadow_verifier: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Run all 3 wired organ phases, persist receipts atomically, and return the receipt."""
        now = _utc_now(now_utc)
        tick_start = time.perf_counter()
        is_live = bool(live and executor is not None)
        execution_mode = "live" if is_live else "unit_local"
        verification_tier = "live_verified" if is_live else "unit_verified"

        # Phase 1: HUD refresh
        p1_start = time.perf_counter()
        hud_result = refresh_live_hud_receipts(
            self.repo_root,
            gpu_preference=gpu_preference,
            nvidia_smi_runner=nvidia_smi_runner,
            ensure_ledgers=True,
            now_utc=now,
        )
        hud_latency_ms = round((time.perf_counter() - p1_start) * 1000.0, 3)
        hud_unavailable_count = int(hud_result.get("unavailable_count", -1))
        hud_phase: dict[str, Any] = {
            **hud_result,
            "ok": hud_unavailable_count == 0,
            "unavailable_count": hud_unavailable_count,
            "latency_ms": hud_latency_ms,
        }

        # Phase 2: SmartScript auto-heal
        p2_start = time.perf_counter()
        store_dir = self.smartscript_store_dir
        if store_dir.is_dir():
            detected_skills = detect_degraded_smartscripts(store_dir)
            outcomes = auto_heal_degraded_smartscripts(
                store_dir=store_dir,
                worktree=self.worktree,
                repo_root=self.repo_root,
                dry_run=dry_run,
                shadow_checker=shadow_checker,
            )
            fleet_heal_summary = run_autopilot_smartscript_heal_tick(
                self.repo_root,
                worktrees=[self.worktree],
                store_dir=store_dir,
                dry_run=dry_run,
            )
        else:
            detected_skills = []
            outcomes = []
            fleet_heal_summary = {
                "ok": True,
                "skipped_fast_path": True,
                "crystallized_ci_skills": [],
            }
        heal_latency_ms = round((time.perf_counter() - p2_start) * 1000.0, 3)
        healed_count = sum(1 for o in outcomes if o.healed)
        promoted_count = sum(1 for o in outcomes if o.promoted)
        rejected_count = sum(1 for o in outcomes if str(o.status).startswith("rejected"))
        heal_phase: dict[str, Any] = {
            "store_dir": str(store_dir),
            "detected_count": len(detected_skills),
            "detected_skills": list(detected_skills),
            "healed_count": healed_count,
            "promoted_count": promoted_count,
            "rejected_count": rejected_count,
            "dry_run": bool(dry_run),
            "outcomes": [o.to_dict() for o in outcomes],
            "fleet_heal": fleet_heal_summary,
            "latency_ms": heal_latency_ms,
        }

        # Phase 3: S2 :floor arbitrage
        p3_start = time.perf_counter()
        activator = S2FloorArbitrageActivator(
            repo_root=self.repo_root,
            cache_dir=self.s2_cache_dir,
            receipts_path=self.s2_receipts_path,
            model_slug=self.s2_model_slug,
            governor=self.governor,
        )
        headroom, headroom_details = _build_live_headroom_snapshot()
        recommended_concurrency = self.governor.recommended_concurrency(headroom)

        if workloads:
            normalized_workloads = [_normalize_workload(w) for w in workloads]
        else:
            summary_prompt = (
                f"hud_ok={hud_phase['ok']} "
                f"hud_unavailable={hud_unavailable_count} "
                f"smartscripts_detected={heal_phase['detected_count']} "
                f"smartscripts_healed={healed_count} "
                f"smartscripts_promoted={promoted_count} "
                f"smartscripts_rejected={rejected_count}"
            )
            normalized_workloads = [
                TickWorkload(
                    workload="log_compression",
                    prompt=summary_prompt,
                    metadata={"source": "autopilot_tick_organ_wiring"},
                )
            ]

        dispatches: list[dict[str, Any]] = []
        for item in normalized_workloads:
            result = activator.dispatch(
                item.workload,
                item.prompt,
                executor=executor,
                metadata=item.metadata,
                headroom=headroom,
                live=is_live,
            )
            dispatches.append(result)
        s2_latency_ms = round((time.perf_counter() - p3_start) * 1000.0, 3)
        s2_phase: dict[str, Any] = {
            "dispatches": dispatches,
            "scorecard": activator.scorecard(),
            "recommended_concurrency": recommended_concurrency,
            "headroom": headroom_details,
            "latency_ms": s2_latency_ms,
        }

        # Phase 4: Autonomous CI self-heal & SmartScript crystallization (fail-open)
        p4_start = time.perf_counter()
        try:
            ci_raw = run_ci_self_heal_tick(
                self.repo_root,
                store_dir=self.smartscript_store_dir,
                pending_failures=ci_pending_failures,
                activator=activator,
                executor=executor,
                command_runner=ci_command_runner,
                shadow_verifier=ci_shadow_verifier,
                live=is_live,
                dry_run=dry_run,
            )
            if hasattr(ci_raw, "to_dict"):
                ci_phase: dict[str, Any] = dict(ci_raw.to_dict())
            elif isinstance(ci_raw, Mapping):
                ci_phase = dict(ci_raw)
            else:
                ci_phase = {"result": ci_raw}
        except Exception as exc:  # noqa: BLE001 — fail-open organ phase
            ci_phase = {
                "ok": False,
                "error": str(exc),
                "processed_count": 0,
                "crystallized_count": 0,
            }
        ci_phase["latency_ms"] = round((time.perf_counter() - p4_start) * 1000.0, 3)

        total_latency_ms = round((time.perf_counter() - tick_start) * 1000.0, 3)
        receipt: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "generated_utc": now.isoformat(),
            "repo_root": str(self.repo_root),
            "execution_mode": execution_mode,
            "verification_tier": verification_tier,
            "ok": bool(hud_phase["ok"]),
            "latency_ms": total_latency_ms,
            "receipt_path": str(self.receipt_path),
            "history_path": str(self.history_path),
            "hud_refresh": hud_phase,
            "smartscript_auto_heal": heal_phase,
            "s2_floor_arbitrage": s2_phase,
            "ci_self_heal_crystallization": ci_phase,
            "phases": {
                "hud_refresh": hud_phase,
                "smartscript_auto_heal": heal_phase,
                "s2_floor_arbitrage": s2_phase,
                "ci_self_heal_crystallization": ci_phase,
            },
        }

        atomic_write_json(self.receipt_path, receipt)
        history_summary: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "generated_utc": now.isoformat(),
            "execution_mode": execution_mode,
            "verification_tier": verification_tier,
            "ok": receipt["ok"],
            "latency_ms": total_latency_ms,
            "hud_unavailable_count": hud_unavailable_count,
            "smartscript_detected_count": heal_phase["detected_count"],
            "smartscript_healed_count": healed_count,
            "s2_dispatch_count": len(dispatches),
            "recommended_concurrency": recommended_concurrency,
            "ci_self_heal_processed_count": int(ci_phase.get("processed_count", 0) or 0),
            "ci_self_heal_crystallized_count": int(ci_phase.get("crystallized_count", 0) or 0),
        }
        _append_history_line(self.history_path, history_summary)
        return receipt


def run_autopilot_tick_wiring(repo_root: Path | str, **kwargs: Any) -> dict[str, Any]:
    """Convenience wrapper to instantiate ``AutopilotTickOrganWiring`` and run one tick."""
    init_keys = {
        "worktree",
        "smartscript_store_dir",
        "receipt_path",
        "history_path",
        "s2_cache_dir",
        "s2_receipts_path",
        "s2_model_slug",
        "governor",
    }
    if "store_dir" in kwargs and "smartscript_store_dir" not in kwargs:
        kwargs = {**kwargs, "smartscript_store_dir": kwargs.pop("store_dir")}
    elif "store_dir" in kwargs:
        kwargs = {k: v for k, v in kwargs.items() if k != "store_dir"}
    init_kwargs = {k: v for k, v in kwargs.items() if k in init_keys}
    run_kwargs = {k: v for k, v in kwargs.items() if k not in init_keys}
    wiring = AutopilotTickOrganWiring(repo_root, **init_kwargs)
    return wiring.run_tick(**run_kwargs)


def read_last_tick_receipt(
    repo_root: Path | str,
    *,
    receipt_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Read and parse the last persisted tick receipt JSON, or return ``None``."""
    target = (
        Path(receipt_path)
        if receipt_path is not None
        else Path(repo_root).resolve() / DEFAULT_RECEIPT_REL
    )
    if not target.is_file():
        return None
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def verify_tick_wiring(repo_root: Path | str, **kwargs: Any) -> dict[str, Any]:
    """Execute one tick and validate HUD health and atomic receipt persistence."""
    receipt = run_autopilot_tick_wiring(repo_root, **kwargs)
    hud_phase = receipt.get("phases", {}).get("hud_refresh", {})
    hud_unavailable_count = int(hud_phase.get("unavailable_count", -1))
    hud_ok = hud_unavailable_count == 0

    receipt_path = Path(str(receipt.get("receipt_path") or ""))
    receipt_exists = receipt_path.is_file()
    receipt_valid_json = False
    if receipt_exists:
        try:
            loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
            receipt_valid_json = isinstance(loaded, dict)
        except (OSError, ValueError):
            receipt_valid_json = False

    ok = bool(hud_ok and receipt_exists and receipt_valid_json)
    return {
        "ok": ok,
        "hud_ok": hud_ok,
        "hud_unavailable_count": hud_unavailable_count,
        "receipt_path": str(receipt_path),
        "receipt_exists": receipt_exists,
        "receipt_valid_json": receipt_valid_json,
        "receipt": receipt,
    }


__all__ = [
    "DEFAULT_HISTORY_REL",
    "DEFAULT_RECEIPT_REL",
    "SCHEMA_VERSION",
    "AutopilotTickOrganWiring",
    "TickWorkload",
    "read_last_tick_receipt",
    "run_autopilot_tick_wiring",
    "verify_tick_wiring",
]
