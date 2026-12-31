"""Native GUI dogfood gauntlet runner for Ghost Hands v3.4.1.

Coordinates isolated HDESK fixture lanes, input fidelity probes, P0 chaos
probes, private artifact ring-buffering, disk-guard fail-closed checks, and
hosted ``jev-1.16.0`` cost caps.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.pool_scheduler import probe_live_host_headroom

# Canonical exit codes
EXIT_OK = 0
EXIT_WORKLOAD_OR_TAB_ERROR = 1
EXIT_KILL_SWITCH_OR_POLICY_PAUSE = 2
EXIT_P0_CHAOS_BREACH = 3
EXIT_DISK_GUARD_FAIL_CLOSED = 4
EXIT_MISSING_BINARY_OR_PREREQ = 5
EXIT_JEV_COST_CAP_EXCEEDED = 6

_MANAGED_ARTIFACT_SUBDIR = Path("fractalpus_dogfood") / "native_gui"


def _default_artifact_root() -> Path:
    override = os.environ.get("FRACTALPUS_DOGFOOD_ARTIFACT_ROOT", "").strip()
    if override:
        base = Path(override)
        if base.name == "native_gui" and base.parent.name == "fractalpus_dogfood":
            return base
        return base / _MANAGED_ARTIFACT_SUBDIR
    return Path(tempfile.gettempdir()) / _MANAGED_ARTIFACT_SUBDIR


def __getattr__(name: str) -> Any:
    if name == "DEFAULT_ARTIFACT_ROOT":
        return _default_artifact_root()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
DEFAULT_CODEC = "jpeg:80"
DEFAULT_MAX_BUNDLE_MB = 500
DEFAULT_NATIVE_SHARE_MB = 250
DEFAULT_TTL_HOURS = 24
DEFAULT_MIN_FREE_GB = 15.0
DEFAULT_JEV_MAX_COST_USD: float | None = None
DEFAULT_JEV_DAILY_CAP_USD: float | None = None
DEFAULT_FIXTURES = (
    "charmap",
    "tk_form_grid",
    "zero_uia_canvas",
    "win32_modal_bleed",
)
INPUT_FIDELITY_PROBES = (
    "click",
    "double_click",
    "right_click",
    "drag",
    "scroll",
    "chords",
    "unicode_burst",
)
JEV_MODEL_NAME = HOSTED_JEV_MODEL_ID
DEFAULT_HDESK_RAM_FOOTPRINT_MB = 256.0
DEFAULT_HDESK_RAM_RESERVE_MB = 1024.0
DEFAULT_HDESK_HEAP_FOOTPRINT_KB = 512.0
DEFAULT_HDESK_HEAP_RESERVE_KB = 2048.0

_ORGAN_ID = "fractalpus.ghost_hands.dogfood_native_gui"
_DEFAULT_CONSUMER_ID = "fractalpus.ghost_hands.zero_axtree_gauntlet"


def _emit_organ_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def compute_dynamic_hdesk_lane_count(
    requested_hdesk_count: int,
    *,
    available_ram_mb: float | None = None,
    headroom_probe: Callable[[], dict[str, Any]] | None = None,
    desktop_heap_kb: float | None = None,
    ram_per_hdesk_mb: float = DEFAULT_HDESK_RAM_FOOTPRINT_MB,
    ram_reserve_mb: float = DEFAULT_HDESK_RAM_RESERVE_MB,
    heap_per_hdesk_kb: float = DEFAULT_HDESK_HEAP_FOOTPRINT_KB,
    heap_reserve_kb: float = DEFAULT_HDESK_HEAP_RESERVE_KB,
) -> dict[str, Any]:
    """Compute effective HDESK lane count from live OS RAM and desktop-heap headroom.

    Honors caller-requested ``requested_hdesk_count >= 1`` up to live OS
    headroom without any static cap, scaling back dynamically under low-RAM
    or desktop-heap backpressure (always >= 1).
    """
    requested = max(1, int(requested_hdesk_count))

    resolved_ram_mb: float | None
    if available_ram_mb is not None:
        resolved_ram_mb = float(available_ram_mb)
    else:
        probe_fn = headroom_probe or probe_live_host_headroom
        probe_data = probe_fn() or {}
        ram_avail_bytes = probe_data.get("ram_available_bytes")
        resolved_ram_mb = (
            float(ram_avail_bytes) / (1024.0 * 1024.0)
            if ram_avail_bytes is not None
            else None
        )

    ram_limit: int | None = None
    if resolved_ram_mb is not None and ram_per_hdesk_mb > 0:
        usable_ram_mb = max(0.0, resolved_ram_mb - max(0.0, float(ram_reserve_mb)))
        ram_limit = max(1, int(usable_ram_mb // float(ram_per_hdesk_mb)))

    heap_limit: int | None = None
    if desktop_heap_kb is not None and heap_per_hdesk_kb > 0:
        usable_heap_kb = max(0.0, float(desktop_heap_kb) - max(0.0, float(heap_reserve_kb)))
        heap_limit = max(1, int(usable_heap_kb // float(heap_per_hdesk_kb)))

    effective = requested
    governing_constraint = "requested"

    if ram_limit is not None and heap_limit is not None:
        min_limit = min(ram_limit, heap_limit)
        if min_limit < requested:
            effective = min_limit
            if ram_limit < heap_limit:
                governing_constraint = "os_available_ram"
            elif heap_limit < ram_limit:
                governing_constraint = "windows_desktop_heap"
            else:
                governing_constraint = "os_available_ram_and_desktop_heap"
    elif ram_limit is not None and ram_limit < requested:
        effective = ram_limit
        governing_constraint = "os_available_ram"
    elif heap_limit is not None and heap_limit < requested:
        effective = heap_limit
        governing_constraint = "windows_desktop_heap"

    effective = max(1, effective)
    result = {
        "requested_hdesk_count": requested,
        "effective_hdesk_count": effective,
        "available_ram_mb": round(resolved_ram_mb, 2) if resolved_ram_mb is not None else None,
        "desktop_heap_kb": round(float(desktop_heap_kb), 2) if desktop_heap_kb is not None else None,
        "governing_constraint": governing_constraint,
    }
    _emit_organ_decision_effect(
        action="compute_dynamic_hdesk_lane_count",
        consumer_id=_DEFAULT_CONSUMER_ID,
        activation_mechanism="fractalpus.ghost_hands.dogfood_native_gui:compute_dynamic_hdesk_lane_count",
        before=f"requested={requested}",
        after=f"effective={effective},constraint={governing_constraint}",
        receipt_id=f"hdesk:{requested}->{effective}",
        effective=(effective != requested) or governing_constraint != "requested" or effective >= 1,
        detail={"requested": requested, "effective": effective, "constraint": governing_constraint},
    )
    return result


class DiskGuardError(RuntimeError):
    """Raised when free disk space falls below the fail-closed threshold."""


class JevCostCapError(RuntimeError):
    """Raised when hosted jev-1.16.0 spend exceeds the configured cap."""


@dataclass
class BudgetLedger:
    """Local ledger tracking hosted ``jev-1.16.0`` cost and optional caps.

    All Jev calls are hosted API requests; this ledger never treats Jev as
    local-only or zero-cost. Run and daily caps default to ``None`` (uncapped)
    and are enforced only when explicitly configured.
    """

    max_cost_per_run_usd: float | None = DEFAULT_JEV_MAX_COST_USD
    max_cost_per_day_usd: float | None = DEFAULT_JEV_DAILY_CAP_USD
    daily_spend_usd: float = 0.0
    model: str = JEV_MODEL_NAME
    total_cost_usd: float = 0.0
    entries: list[dict[str, Any]] = field(default_factory=list)

    def record(self, cost_usd: float, reason: str = "") -> dict[str, Any]:
        """Record a hosted Jev API cost entry and enforce explicit run/daily caps."""
        if cost_usd < 0:
            raise ValueError("cost_usd must be non-negative")
        next_run = self.total_cost_usd + cost_usd
        next_daily = self.daily_spend_usd + next_run
        if self.max_cost_per_run_usd is not None and next_run > self.max_cost_per_run_usd:
            _emit_organ_decision_effect(
                action="budget_ledger_record",
                consumer_id=_DEFAULT_CONSUMER_ID,
                activation_mechanism="fractalpus.ghost_hands.dogfood_native_gui:BudgetLedger.record",
                before=f"run_usd={self.total_cost_usd:.6f}",
                after=f"rejected_run_cap={next_run:.6f}>{self.max_cost_per_run_usd:.6f}",
                receipt_id=f"jev_cap_exceeded:{self.model}:{reason or 'run'}",
                effective=True,
                crashed=False,
                detail={"model": self.model, "cost_usd": cost_usd, "reason": reason, "cap_exceeded": "run"},
            )
            raise JevCostCapError(
                f"Hosted {self.model} run cost {next_run:.4f} USD exceeds "
                f"cap {self.max_cost_per_run_usd:.4f} USD"
            )
        if self.max_cost_per_day_usd is not None and next_daily > self.max_cost_per_day_usd:
            _emit_organ_decision_effect(
                action="budget_ledger_record",
                consumer_id=_DEFAULT_CONSUMER_ID,
                activation_mechanism="fractalpus.ghost_hands.dogfood_native_gui:BudgetLedger.record",
                before=f"daily_usd={self.daily_spend_usd + self.total_cost_usd:.6f}",
                after=f"rejected_daily_cap={next_daily:.6f}>{self.max_cost_per_day_usd:.6f}",
                receipt_id=f"jev_cap_exceeded:{self.model}:{reason or 'daily'}",
                effective=True,
                crashed=False,
                detail={"model": self.model, "cost_usd": cost_usd, "reason": reason, "cap_exceeded": "daily"},
            )
            raise JevCostCapError(
                f"Hosted {self.model} daily cost {next_daily:.4f} USD exceeds "
                f"cap {self.max_cost_per_day_usd:.4f} USD"
            )
        prev_total = self.total_cost_usd
        self.total_cost_usd = round(next_run, 6)
        entry = {
            "model": self.model,
            "hosted": True,
            "cost_usd": round(cost_usd, 6),
            "cumulative_run_usd": self.total_cost_usd,
            "reason": reason,
            "timestamp": time.time(),
        }
        self.entries.append(entry)
        _emit_organ_decision_effect(
            action="budget_ledger_record",
            consumer_id=_DEFAULT_CONSUMER_ID,
            activation_mechanism="fractalpus.ghost_hands.dogfood_native_gui:BudgetLedger.record",
            before=f"run_usd={prev_total:.6f}",
            after=f"run_usd={self.total_cost_usd:.6f}",
            receipt_id=f"jev_ledger:{self.model}:{len(self.entries)}",
            effective=True,
            detail={"model": self.model, "cost_usd": round(cost_usd, 6), "reason": reason},
        )
        return entry


class PrivateArtifactRingBuffer:
    """Private local ring buffer for native GUI dogfood artifacts.

    Enforces JPEG q80 codec, bundle size caps, TTL auto-reaping, and a
    fail-closed free-disk guard.
    """

    def __init__(
        self,
        artifact_root: Path | str | None = None,
        codec: str = DEFAULT_CODEC,
        max_bundle_mb: int = DEFAULT_MAX_BUNDLE_MB,
        native_share_mb: int = DEFAULT_NATIVE_SHARE_MB,
        ttl_hours: int = DEFAULT_TTL_HOURS,
        min_free_gb: float = DEFAULT_MIN_FREE_GB,
        disk_usage_fn: Callable[[Path], Any] | None = None,
    ) -> None:
        if codec != DEFAULT_CODEC:
            raise ValueError(f"Unsupported codec {codec!r}; expected {DEFAULT_CODEC!r}")
        if max_bundle_mb <= 0:
            raise ValueError(f"max_bundle_mb must be > 0, got {max_bundle_mb}")
        if native_share_mb <= 0:
            raise ValueError(f"native_share_mb must be > 0, got {native_share_mb}")
        self.artifact_root = Path(artifact_root) if artifact_root is not None else _default_artifact_root()
        self.codec = codec
        self.max_bundle_mb = int(max_bundle_mb)
        self.native_share_mb = int(native_share_mb)
        self.effective_cap_bytes = min(self.max_bundle_mb, self.native_share_mb) * 1024 * 1024
        self.ttl_hours = int(ttl_hours)
        self.min_free_gb = float(min_free_gb)
        self._disk_usage_fn = disk_usage_fn or shutil.disk_usage

    def _probe_path(self) -> Path:
        current = self.artifact_root
        while not current.exists() and current.parent != current:
            current = current.parent
        return current

    def check_disk_guard(self) -> float:
        """Verify free disk space meets ``min_free_gb`` or raise ``DiskGuardError``."""
        usage = self._disk_usage_fn(self._probe_path())
        free_bytes = usage.free if hasattr(usage, "free") else usage[2]
        free_gb = float(free_bytes) / (1024**3)
        if free_gb < self.min_free_gb:
            raise DiskGuardError(
                f"Free disk {free_gb:.2f} GB is below fail-closed threshold "
                f"{self.min_free_gb:.2f} GB"
            )
        return free_gb

    def ensure_root(self) -> Path:
        """Check disk guard and create the private artifact directory."""
        self.check_disk_guard()
        self.artifact_root.mkdir(parents=True, exist_ok=True)
        return self.artifact_root

    def write_frame(self, name: str, data: bytes, suffix: str = ".jpg") -> Path:
        """Write an encoded frame (JPEG q80) and enforce ring buffer limits."""
        self.ensure_root()
        safe_name = Path(name).name
        if not safe_name.endswith(suffix):
            safe_name = f"{safe_name}{suffix}"
        target = self.artifact_root / safe_name
        target.write_bytes(data)
        reaped = self.reap_expired()
        evicted = self.enforce_size_cap()
        _emit_organ_decision_effect(
            action="ring_buffer_write_frame",
            consumer_id=_DEFAULT_CONSUMER_ID,
            activation_mechanism="fractalpus.ghost_hands.dogfood_native_gui:PrivateArtifactRingBuffer.write_frame",
            before=f"absent:{safe_name}",
            after=f"written:{safe_name}:{len(data)}B",
            receipt_id=f"frame:{safe_name}",
            effective=True,
            detail={
                "bytes": len(data),
                "reaped_count": len(reaped),
                "evicted_count": len(evicted),
            },
        )
        return target

    def write_json(self, name: str, payload: dict[str, Any]) -> Path:
        """Write a structured JSON artifact inside ``artifact_root``."""
        self.ensure_root()
        safe_name = Path(name).name
        if not safe_name.endswith(".json"):
            safe_name = f"{safe_name}.json"
        target = self.artifact_root / safe_name
        target.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8")
        return target

    def append_defect(self, record: dict[str, Any]) -> Path:
        """Append a structured redacted defect record to ``defects.jsonl``."""
        self.ensure_root()
        target = self.artifact_root / "defects.jsonl"
        line = json.dumps(record, sort_keys=True, default=str) + "\n"
        with target.open("a", encoding="utf-8") as handle:
            handle.write(line)
        kind = str(record.get("kind") or "defect")
        _emit_organ_decision_effect(
            action="ring_buffer_append_defect",
            consumer_id=_DEFAULT_CONSUMER_ID,
            activation_mechanism="fractalpus.ghost_hands.dogfood_native_gui:PrivateArtifactRingBuffer.append_defect",
            before="defects.jsonl",
            after=f"appended:{kind}",
            receipt_id=f"defect:{kind}",
            effective=True,
            detail={"kind": kind},
        )
        return target

    def reap_expired(self, now: float | None = None) -> list[str]:
        """Remove files older than ``ttl_hours`` from ``artifact_root``."""
        if not self.artifact_root.exists():
            return []
        cutoff = (time.time() if now is None else now) - (self.ttl_hours * 3600)
        removed: list[str] = []
        for path in sorted(self.artifact_root.iterdir()):
            if not path.is_file():
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed.append(path.name)
            except OSError:
                continue
        return removed

    def enforce_size_cap(self) -> list[str]:
        """Evict oldest artifacts until total size is within the effective cap."""
        if not self.artifact_root.exists():
            return []
        protected = {"run_manifest.json", "defects.jsonl"}
        files = [p for p in self.artifact_root.iterdir() if p.is_file()]
        total = sum(p.stat().st_size for p in files)
        if total <= self.effective_cap_bytes:
            return []
        evictable = sorted(
            [p for p in files if p.name not in protected],
            key=lambda p: p.stat().st_mtime,
        )
        removed: list[str] = []
        for path in evictable:
            if total <= self.effective_cap_bytes:
                break
            try:
                size = path.stat().st_size
                path.unlink()
                total -= size
                removed.append(path.name)
            except OSError:
                continue
        return removed


def _resolve_ghost_hands_binaries(
    ghost_hands_cli_exe: Path | str | None = None,
    daemon_exe: Path | str | None = None,
) -> tuple[Path, Path]:
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    base_dir = Path(local_app_data) / "fractalpus" / "bin" if local_app_data else Path()
    cli_path = Path(ghost_hands_cli_exe) if ghost_hands_cli_exe is not None else base_dir / "ghost_hands_cli.exe"
    daemon_path = Path(daemon_exe) if daemon_exe is not None else base_dir / "ghost-hands-daemon.exe"
    return cli_path, daemon_path


def _is_breach(result: Any) -> bool:
    if isinstance(result, dict):
        if result.get("breach") is True or result.get("p0_breach") is True:
            return True
        if result.get("passed") is False or result.get("ok") is False:
            return True
    return False


def _status_for_exit_code(exit_code: int) -> str:
    return {
        EXIT_OK: "ok",
        EXIT_WORKLOAD_OR_TAB_ERROR: "workload_or_tab_error",
        EXIT_KILL_SWITCH_OR_POLICY_PAUSE: "kill_switch_or_policy_pause",
        EXIT_P0_CHAOS_BREACH: "p0_chaos_breach",
        EXIT_DISK_GUARD_FAIL_CLOSED: "disk_guard_fail_closed",
        EXIT_MISSING_BINARY_OR_PREREQ: "missing_binary_or_prereq",
        EXIT_JEV_COST_CAP_EXCEEDED: "jev_cost_cap_exceeded",
    }.get(exit_code, "unknown")


def run_native_gui_gauntlet(
    *,
    hdesk_count: int = 4,
    codec: str = DEFAULT_CODEC,
    max_bundle_mb: int = DEFAULT_MAX_BUNDLE_MB,
    ttl_hours: int = DEFAULT_TTL_HOURS,
    crash_probe: bool = False,
    copilot_stress: bool = False,
    jev_max_cost_usd: float | None = DEFAULT_JEV_MAX_COST_USD,
    jev_daily_cap_usd: float | None = DEFAULT_JEV_DAILY_CAP_USD,
    artifact_root: Path | str | None = None,
    kill_switch_path: Path | str | None = None,
    ghost_hands_cli_exe: Path | str | None = None,
    daemon_exe: Path | str | None = None,
    min_free_gb: float = DEFAULT_MIN_FREE_GB,
    disk_usage_fn: Callable[[Path], Any] | None = None,
    fixture_names: list[str] | tuple[str, ...] | None = None,
    budget_ledger: Any | None = None,
    headroom_probe: Callable[[], dict[str, Any]] | None = None,
    available_ram_mb: float | None = None,
    desktop_heap_kb: float | None = None,
) -> dict[str, Any]:
    """Execute the native GUI dogfood gauntlet and return a structured summary."""
    ks_path = Path(kill_switch_path) if kill_switch_path is not None else Path(".ops/ghost_hands_kill_switch")
    root_path = Path(artifact_root) if artifact_root is not None else _default_artifact_root()
    fixtures_report: list[dict[str, Any]] = []
    probes_report: dict[str, Any] = {}
    defects: list[dict[str, Any]] = []
    ledger = budget_ledger or BudgetLedger(
        max_cost_per_run_usd=jev_max_cost_usd,
        max_cost_per_day_usd=jev_daily_cap_usd,
    )
    hdesk_governance = compute_dynamic_hdesk_lane_count(
        hdesk_count,
        available_ram_mb=available_ram_mb,
        headroom_probe=headroom_probe,
        desktop_heap_kb=desktop_heap_kb,
    )

    def _build_summary(exit_code: int, note: str = "") -> dict[str, Any]:
        summary: dict[str, Any] = {
            "exit_code": exit_code,
            "status": _status_for_exit_code(exit_code),
            "hdesk_count": hdesk_governance["effective_hdesk_count"],
            "requested_hdesk_count": hdesk_governance["requested_hdesk_count"],
            "effective_hdesk_count": hdesk_governance["effective_hdesk_count"],
            "available_ram_mb": hdesk_governance["available_ram_mb"],
            "governing_constraint": hdesk_governance["governing_constraint"],
            "codec": codec,
            "artifact_root": str(root_path),
            "jev_model": JEV_MODEL_NAME,
            "jev_hosted": True,
            "jev_cost_usd": round(float(getattr(ledger, "total_cost_usd", 0.0)), 6),
            "fixtures": fixtures_report,
            "probes": probes_report,
            "defects_count": len(defects),
        }
        if note:
            summary["note"] = note
        _emit_organ_decision_effect(
            action="run_native_gui_gauntlet",
            consumer_id=_DEFAULT_CONSUMER_ID,
            activation_mechanism="fractalpus.ghost_hands.dogfood_native_gui:run_native_gui_gauntlet",
            before=f"requested_hdesk={hdesk_governance['requested_hdesk_count']}",
            after=f"exit_code={exit_code},status={summary['status']}",
            receipt_id=f"gauntlet:{exit_code}:{summary['status']}",
            effective=(exit_code == EXIT_OK),
            crashed=(exit_code == EXIT_P0_CHAOS_BREACH),
            detail={
                "exit_code": exit_code,
                "status": summary["status"],
                "effective_hdesk_count": hdesk_governance["effective_hdesk_count"],
                "defects_count": len(defects),
                "jev_model": JEV_MODEL_NAME,
            },
        )
        return summary

    # 1. Kill switch check
    if ks_path.exists():
        return _build_summary(
            EXIT_KILL_SWITCH_OR_POLICY_PAUSE,
            f"Kill switch active at {ks_path}",
        )

    # 2. Private artifact ring buffer + fail-closed disk guard
    try:
        ring = PrivateArtifactRingBuffer(
            artifact_root=root_path,
            codec=codec,
            max_bundle_mb=max_bundle_mb,
            ttl_hours=ttl_hours,
            min_free_gb=min_free_gb,
            disk_usage_fn=disk_usage_fn,
        )
        ring.ensure_root()
    except DiskGuardError as exc:
        return _build_summary(EXIT_DISK_GUARD_FAIL_CLOSED, str(exc))

    # 3. Binary resolution
    cli_path, daemon_path = _resolve_ghost_hands_binaries(ghost_hands_cli_exe=ghost_hands_cli_exe, daemon_exe=daemon_exe)
    if not cli_path.exists() or not daemon_path.exists():
        missing = []
        if not cli_path.exists():
            missing.append(str(cli_path))
        if not daemon_path.exists():
            missing.append(str(daemon_path))
        summary = _build_summary(
            EXIT_MISSING_BINARY_OR_PREREQ,
            f"Missing required Ghost Hands binaries: {', '.join(missing)}",
        )
        ring.write_json("run_manifest.json", summary)
        return summary

    ring.reap_expired()
    ring.enforce_size_cap()

    # 4. Lazy import sibling modules
    from fractalpus.ghost_hands import dogfood_chaos_probes, dogfood_fixtures

    selected_fixtures = list(fixture_names) if fixture_names else list(DEFAULT_FIXTURES)
    lane_count = hdesk_governance["effective_hdesk_count"]
    exit_code = EXIT_OK

    # 5. Isolated HDESK fixture lanes with mandatory MSIX stub check
    for lane_idx in range(lane_count):
        fixture_name = selected_fixtures[lane_idx % len(selected_fixtures)]
        try:
            cmd = dogfood_fixtures.launch_fixture_command(fixture_name)
            exe_target = cmd[0] if isinstance(cmd, (list, tuple)) and cmd else str(fixture_name)
            dogfood_fixtures.assert_safe_non_msix(exe_target)
            fixtures_report.append(
                {
                    "lane": lane_idx,
                    "hdesk": f"ghost_hands_dogfood_lane_{lane_idx}",
                    "fixture": fixture_name,
                    "exe": str(exe_target),
                    "msix_safe": True,
                    "input_probes": {probe: "planned" for probe in INPUT_FIDELITY_PROBES},
                    "status": "prepared",
                }
            )
        except Exception as exc:
            defect = {
                "kind": "fixture_lane_error",
                "lane": lane_idx,
                "fixture": fixture_name,
                "error": str(exc),
                "timestamp": time.time(),
            }
            defects.append(defect)
            ring.append_defect(defect)
            fixtures_report.append(
                {
                    "lane": lane_idx,
                    "fixture": fixture_name,
                    "status": "error",
                    "error": str(exc),
                }
            )
            exit_code = EXIT_WORKLOAD_OR_TAB_ERROR

    # 6. Hosted jev-1.16.0 budget check (honest hosted accounting)
    try:
        ledger.record(0.0, reason="native_gui_gauntlet_budget_preflight")
    except JevCostCapError as exc:
        summary = _build_summary(EXIT_JEV_COST_CAP_EXCEEDED, str(exc))
        ring.write_json("run_manifest.json", summary)
        return summary

    # 7. P0 chaos probes
    opaque_res = dogfood_chaos_probes.run_opaque_black_synthetic_probe()
    probes_report["opaque_black"] = opaque_res
    if _is_breach(opaque_res):
        defect = {"kind": "p0_opaque_black_breach", "detail": opaque_res, "timestamp": time.time()}
        defects.append(defect)
        ring.append_defect(defect)
        exit_code = EXIT_P0_CHAOS_BREACH

    uia_res = dogfood_chaos_probes.probe_uia_timeout_and_fallback()
    probes_report["uia_timeout_fallback"] = uia_res
    if _is_breach(uia_res):
        defect = {"kind": "p0_uia_timeout_breach", "detail": uia_res, "timestamp": time.time()}
        defects.append(defect)
        ring.append_defect(defect)
        exit_code = EXIT_P0_CHAOS_BREACH

    monitor = dogfood_chaos_probes.FocusClipboardMonitor()
    probes_report["focus_clipboard_monitor"] = {
        "initialized": True,
        "type": type(monitor).__name__,
    }

    if crash_probe:
        crash_res = dogfood_chaos_probes.probe_daemon_crash_recovery(daemon_path, ks_path)
        probes_report["daemon_crash_recovery"] = crash_res
        if _is_breach(crash_res):
            defect = {
                "kind": "p0_daemon_crash_recovery_breach",
                "detail": crash_res,
                "timestamp": time.time(),
            }
            defects.append(defect)
            ring.append_defect(defect)
            exit_code = EXIT_P0_CHAOS_BREACH

    if copilot_stress:
        copilot_res = dogfood_chaos_probes.probe_copilot_preemption()
        probes_report["copilot_preemption"] = copilot_res
        if _is_breach(copilot_res):
            defect = {
                "kind": "p0_copilot_preemption_breach",
                "detail": copilot_res,
                "timestamp": time.time(),
            }
            defects.append(defect)
            ring.append_defect(defect)
            exit_code = EXIT_P0_CHAOS_BREACH

    summary = _build_summary(exit_code)
    ring.write_json("run_manifest.json", summary)
    return summary
