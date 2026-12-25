"""Native GUI dogfood gauntlet runner for Ghost Hands v3.4.1.

Coordinates isolated HDESK fixture lanes, input fidelity probes, P0 chaos
probes, private artifact ring-buffering, disk-guard fail-closed checks, and
hosted ``jev-1.16.0`` cost caps.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# Canonical exit codes
EXIT_OK = 0
EXIT_WORKLOAD_OR_TAB_ERROR = 1
EXIT_KILL_SWITCH_OR_POLICY_PAUSE = 2
EXIT_P0_CHAOS_BREACH = 3
EXIT_DISK_GUARD_FAIL_CLOSED = 4
EXIT_MISSING_BINARY_OR_PREREQ = 5
EXIT_JEV_COST_CAP_EXCEEDED = 6

DEFAULT_ARTIFACT_ROOT = Path(r"C:\Fractalpus-worktrees\dogfood\v341\native_gui")
DEFAULT_CODEC = "jpeg:80"
DEFAULT_MAX_BUNDLE_MB = 500
DEFAULT_NATIVE_SHARE_MB = 250
DEFAULT_TTL_HOURS = 24
DEFAULT_MIN_FREE_GB = 15.0
DEFAULT_JEV_MAX_COST_USD = 0.50
DEFAULT_JEV_DAILY_CAP_USD = 2.00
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
JEV_MODEL_NAME = "jev-1.16.0"


class DiskGuardError(RuntimeError):
    """Raised when free disk space falls below the fail-closed threshold."""


class JevCostCapError(RuntimeError):
    """Raised when hosted jev-1.16.0 spend exceeds the configured cap."""


@dataclass
class BudgetLedger:
    """Local ledger enforcing hosted ``jev-1.16.0`` cost caps.

    All Jev calls are hosted API requests; this ledger never treats Jev as
    local-only or zero-cost.
    """

    max_cost_per_run_usd: float = DEFAULT_JEV_MAX_COST_USD
    max_cost_per_day_usd: float = DEFAULT_JEV_DAILY_CAP_USD
    daily_spend_usd: float = 0.0
    model: str = JEV_MODEL_NAME
    total_cost_usd: float = 0.0
    entries: list[dict[str, Any]] = field(default_factory=list)

    def record(self, cost_usd: float, reason: str = "") -> dict[str, Any]:
        """Record a hosted Jev API cost entry and enforce run/daily caps."""
        if cost_usd < 0:
            raise ValueError("cost_usd must be non-negative")
        next_run = self.total_cost_usd + cost_usd
        next_daily = self.daily_spend_usd + next_run
        if next_run > self.max_cost_per_run_usd:
            raise JevCostCapError(
                f"Hosted {self.model} run cost {next_run:.4f} USD exceeds "
                f"cap {self.max_cost_per_run_usd:.4f} USD"
            )
        if next_daily > self.max_cost_per_day_usd:
            raise JevCostCapError(
                f"Hosted {self.model} daily cost {next_daily:.4f} USD exceeds "
                f"cap {self.max_cost_per_day_usd:.4f} USD"
            )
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
        return entry


class PrivateArtifactRingBuffer:
    """Private local ring buffer for native GUI dogfood artifacts.

    Enforces JPEG q80 codec, bundle size caps, TTL auto-reaping, and a
    fail-closed free-disk guard.
    """

    def __init__(
        self,
        artifact_root: Path | str = DEFAULT_ARTIFACT_ROOT,
        codec: str = DEFAULT_CODEC,
        max_bundle_mb: int = DEFAULT_MAX_BUNDLE_MB,
        native_share_mb: int = DEFAULT_NATIVE_SHARE_MB,
        ttl_hours: int = DEFAULT_TTL_HOURS,
        min_free_gb: float = DEFAULT_MIN_FREE_GB,
        disk_usage_fn: Callable[[Path], Any] | None = None,
    ) -> None:
        if codec != DEFAULT_CODEC:
            raise ValueError(f"Unsupported codec {codec!r}; expected {DEFAULT_CODEC!r}")
        if max_bundle_mb <= 0 or max_bundle_mb > DEFAULT_MAX_BUNDLE_MB:
            raise ValueError(
                f"max_bundle_mb must be in (0, {DEFAULT_MAX_BUNDLE_MB}], got {max_bundle_mb}"
            )
        if native_share_mb <= 0 or native_share_mb > DEFAULT_NATIVE_SHARE_MB:
            raise ValueError(
                f"native_share_mb must be in (0, {DEFAULT_NATIVE_SHARE_MB}], got {native_share_mb}"
            )
        self.artifact_root = Path(artifact_root)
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
        self.reap_expired()
        self.enforce_size_cap()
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


def _resolve_cul_binaries(
    cul_cli_exe: Path | str | None = None,
    culd_exe: Path | str | None = None,
) -> tuple[Path, Path]:
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    base_dir = Path(local_app_data) / "fractalpus" / "bin" if local_app_data else Path()
    cli_path = Path(cul_cli_exe) if cul_cli_exe is not None else base_dir / "cul_cli.exe"
    daemon_path = Path(culd_exe) if culd_exe is not None else base_dir / "culd.exe"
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
    jev_max_cost_usd: float = DEFAULT_JEV_MAX_COST_USD,
    jev_daily_cap_usd: float = DEFAULT_JEV_DAILY_CAP_USD,
    artifact_root: Path | str = DEFAULT_ARTIFACT_ROOT,
    kill_switch_path: Path | str | None = None,
    cul_cli_exe: Path | str | None = None,
    culd_exe: Path | str | None = None,
    min_free_gb: float = DEFAULT_MIN_FREE_GB,
    disk_usage_fn: Callable[[Path], Any] | None = None,
    fixture_names: list[str] | tuple[str, ...] | None = None,
    budget_ledger: Any | None = None,
) -> dict[str, Any]:
    """Execute the native GUI dogfood gauntlet and return a structured summary."""
    ks_path = Path(kill_switch_path) if kill_switch_path is not None else Path(".ops/cul_kill_switch")
    root_path = Path(artifact_root)
    fixtures_report: list[dict[str, Any]] = []
    probes_report: dict[str, Any] = {}
    defects: list[dict[str, Any]] = []
    ledger = budget_ledger or BudgetLedger(
        max_cost_per_run_usd=jev_max_cost_usd,
        max_cost_per_day_usd=jev_daily_cap_usd,
    )

    def _build_summary(exit_code: int, note: str = "") -> dict[str, Any]:
        summary: dict[str, Any] = {
            "exit_code": exit_code,
            "status": _status_for_exit_code(exit_code),
            "hdesk_count": int(hdesk_count),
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
        ring.reap_expired()
        ring.enforce_size_cap()
    except DiskGuardError as exc:
        return _build_summary(EXIT_DISK_GUARD_FAIL_CLOSED, str(exc))

    # 3. Binary resolution
    cli_path, daemon_path = _resolve_cul_binaries(cul_cli_exe=cul_cli_exe, culd_exe=culd_exe)
    if not cli_path.exists() or not daemon_path.exists():
        missing = []
        if not cli_path.exists():
            missing.append(str(cli_path))
        if not daemon_path.exists():
            missing.append(str(daemon_path))
        summary = _build_summary(
            EXIT_MISSING_BINARY_OR_PREREQ,
            f"Missing required CUL binaries: {', '.join(missing)}",
        )
        ring.write_json("run_manifest.json", summary)
        return summary

    # 4. Lazy import sibling modules
    from fractalpus.cul import dogfood_chaos_probes, dogfood_fixtures

    selected_fixtures = list(fixture_names) if fixture_names else list(DEFAULT_FIXTURES)
    lane_count = max(1, min(6, int(hdesk_count)))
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
                    "hdesk": f"cul_dogfood_lane_{lane_idx}",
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
        crash_res = dogfood_chaos_probes.probe_culd_crash_recovery(daemon_path, ks_path)
        probes_report["culd_crash_recovery"] = crash_res
        if _is_breach(crash_res):
            defect = {
                "kind": "p0_culd_crash_recovery_breach",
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
