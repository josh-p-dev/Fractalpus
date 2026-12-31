# cli-only-intentional: reason=precut_hard_gate is invoked by release_train CLI commands and pre-cut orchestration; runner seam wiring tracked separately expiry=2027-06-30
"""Release Train Hard Pre-Cut Gate.

Composes three fail-closed verification sub-gates before cutting a release:
1. ``wheel_import_purity``: clean-room wheel import purity via
   ``fractalpus.wheel_import_bridge.audit_clean_room_imports``.
2. ``packaging_parity``: zero-drift packaging parity across wheel, plugin
   mirror, native manifest, and lockfile via
   ``fractalpus.release_train.packaging_parity_auditor.audit_packaging_parity``.
3. ``nul_byte_canary``: NUL-byte / zero-fill corruption scan via
   ``fractalpus.doctor_repair.atomic_durability.scan_nul_corruptions`` and
   ``is_nul_corrupted``.

All three sub-gates always execute (no short-circuiting) and any unhandled
exception fails closed with ``status="block"`` and actionable remediation.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.benchmarks.continuous_e2e_suite import (
    BenchmarkReceipt,
    RegressionTolerances,
    run_continuous_e2e_benchmark_gate,
)
from fractalpus.doctor_repair.atomic_durability import (
    SHADOW_SUFFIX,
    is_nul_corrupted,
    scan_nul_corruptions,
)
from fractalpus.release_train.packaging_parity_auditor import (
    audit_packaging_parity,
    resolve_release_verify_s0_binary,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.wheel_import_bridge import audit_clean_room_imports

SCHEMA_VERSION = "1.0"

_PRUNED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".venv",
        "venv",
        "node_modules",
        "target",
        "dist",
        "build",
        ".worktrees",
        "quarantine",
    }
)

_BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".whl",
        ".zip",
        ".tar",
        ".gz",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".exe",
        ".dll",
        ".pyd",
        ".so",
        ".dylib",
        ".pyc",
        ".pyo",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".wasm",
        ".mp3",
        ".mp4",
        ".wav",
        ".ogg",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".bin",
        ".pkl",
        ".pickle",
    }
)


@dataclass(frozen=True)
class PrecutCheckResult:
    """Result of a single pre-cut hard gate sub-check."""

    name: str
    passed: bool
    status: str
    elapsed_ms: float
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    remediation: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this check result to a JSON-friendly dictionary."""
        return {
            "name": self.name,
            "passed": self.passed,
            "status": self.status,
            "elapsed_ms": self.elapsed_ms,
            "summary": self.summary,
            "details": dict(self.details),
            "remediation": list(self.remediation),
        }


@dataclass(frozen=True)
class PrecutHardGateReport:
    """Aggregated report across all three pre-cut hard gate sub-checks."""

    schema_version: str
    verdict: str
    passed: bool
    repo_root: str
    elapsed_ms: float
    checks: dict[str, PrecutCheckResult]
    failed_checks: list[str]
    remediation: list[str]

    def to_dict(self) -> dict[str, Any]:
        """Serialize this report to a JSON-friendly dictionary."""
        return {
            "schema_version": self.schema_version,
            "verdict": self.verdict,
            "passed": self.passed,
            "repo_root": self.repo_root,
            "elapsed_ms": self.elapsed_ms,
            "checks": {name: result.to_dict() for name, result in self.checks.items()},
            "failed_checks": list(self.failed_checks),
            "remediation": list(self.remediation),
        }


def _dedupe_preserve_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _is_valid_native_s0_receipt(parsed: Mapping[str, Any]) -> bool:
    """Strictly validate required fields, types, and logical consistency from native S0."""
    ok_val = parsed.get("ok")
    verdict = parsed.get("verdict")
    corrupted_count = parsed.get("corrupted_count")
    version_ok = parsed.get("version_ok")
    if not (
        isinstance(ok_val, bool)
        and isinstance(version_ok, bool)
        and isinstance(corrupted_count, int)
        and not isinstance(corrupted_count, bool)
        and corrupted_count >= 0
        and verdict in ("pass", "block")
    ):
        return False
    if ok_val != (verdict == "pass"):
        return False
    return not (ok_val and (not version_ok or corrupted_count != 0))


def _elapsed_ms(start_ns: int) -> float:
    return round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 3)


def verify_precut_invariants_s0(
    expected_version: str,
    actual_version: str,
    nul_scan_paths: Sequence[str | Path],
    *,
    repo_root: Path | None = None,
    force_python_fallback: bool = False,
) -> dict[str, Any]:
    """Verify pre-cut version and NUL-byte invariants via S0 native binary or Python fallback."""
    path_strs = [str(p) for p in nul_scan_paths]
    fallback_reason = ""
    if force_python_fallback:
        fallback_reason = "forced_python_fallback"
    else:
        binary = resolve_release_verify_s0_binary(repo_root)
        if binary is None:
            fallback_reason = "binary_not_available"
        else:
            payload = {
                "expected_version": expected_version,
                "actual_version": actual_version,
                "nul_scan_paths": path_strs,
            }
            try:
                proc = subprocess.run(
                    [str(binary), "precut-verify"],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                if proc.returncode == 0:
                    parsed = json.loads((proc.stdout or "").strip())
                    if isinstance(parsed, dict) and _is_valid_native_s0_receipt(parsed):
                        parsed["used_native"] = True
                        parsed["fallback_reason"] = ""
                        return parsed
                    fallback_reason = (
                        "native_invalid_schema"
                        if isinstance(parsed, dict)
                        else "native_non_object_json"
                    )
                else:
                    fallback_reason = f"native_exit_{proc.returncode}"
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
                fallback_reason = f"native_exec_error:{type(exc).__name__}"

    exp_ver = expected_version.strip() if isinstance(expected_version, str) else ""
    act_ver = actual_version.strip() if isinstance(actual_version, str) else ""
    version_ok = bool(exp_ver) and exp_ver == act_ver
    corrupted_files: list[dict[str, str]] = []
    manifest_entries: list[tuple[str, str]] = []
    errors: list[str] = []
    scanned_files = 0

    for raw_path in path_strs:
        target = Path(raw_path)
        if not target.is_file():
            errors.append(f"file_not_found:{raw_path}")
            continue
        try:
            data = target.read_bytes()
        except OSError as exc:
            errors.append(f"read_error:{raw_path}:{exc}")
            continue
        scanned_files += 1
        digest = hashlib.sha256(data).hexdigest()
        manifest_entries.append((raw_path, digest))
        if len(data) > 0 and all(b == 0 for b in data):
            corrupted_files.append({"path": raw_path, "reason": "zero_fill_corrupted"})
        elif b"\x00" in data:
            corrupted_files.append({"path": raw_path, "reason": "nul_byte_detected"})

    corrupted_files.sort(key=lambda item: item["path"])
    manifest_entries.sort(key=lambda item: item[0])
    canonical = "".join(f"{p}:{h}\n" for p, h in manifest_entries)
    manifest_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    ok = version_ok and len(corrupted_files) == 0 and len(errors) == 0

    return {
        "ok": ok,
        "verdict": "pass" if ok else "block",
        "version_ok": version_ok,
        "scanned_files": scanned_files,
        "corrupted_count": len(corrupted_files),
        "corrupted_files": corrupted_files,
        "manifest_sha256": manifest_sha256,
        "errors": errors,
        "used_native": False,
        "fallback_reason": fallback_reason,
    }


def scan_nul_canary(scan_roots: Sequence[str | Path]) -> dict[str, Any]:
    """Scan target roots for NUL-byte or zero-fill corruption without file caps.

    Composes ``scan_nul_corruptions(root)`` for each existing root and also
    walks every file under each root while pruning VCS/build/cache directories,
    ``.prev_known_good`` shadow files, and known binary extensions.
    """
    resolved_roots: list[Path] = []
    seen_roots: set[Path] = set()
    for raw_root in scan_roots:
        root_path = Path(raw_root).resolve()
        if root_path not in seen_roots:
            seen_roots.add(root_path)
            resolved_roots.append(root_path)

    scanned_files: set[Path] = set()
    corrupted_by_path: dict[str, str] = {}
    missing_roots: list[str] = []

    for root in resolved_roots:
        if not root.exists():
            missing_roots.append(str(root))
            continue

        if root.is_file():
            if not root.name.endswith(SHADOW_SUFFIX) and root.suffix.lower() not in _BINARY_EXTENSIONS:
                scanned_files.add(root)
                corrupted, reason = is_nul_corrupted(root)
                if corrupted:
                    corrupted_by_path[str(root)] = reason
            continue

        if not root.is_dir():
            continue

        ops_scan = scan_nul_corruptions(root)
        for finding in ops_scan.get("findings", []):
            fpath = finding.get("path")
            reason = str(finding.get("reason") or "nul_corrupted")
            if fpath:
                resolved_fpath = str(Path(fpath).resolve())
                corrupted_by_path[resolved_fpath] = reason

        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in _PRUNED_DIR_NAMES)
            base = Path(dirpath)
            for fname in sorted(filenames):
                if fname.endswith(SHADOW_SUFFIX):
                    continue
                fpath = base / fname
                if fpath.suffix.lower() in _BINARY_EXTENSIONS:
                    continue
                resolved_fpath = fpath.resolve()
                if resolved_fpath in scanned_files:
                    continue
                scanned_files.add(resolved_fpath)
                corrupted, reason = is_nul_corrupted(resolved_fpath)
                if corrupted:
                    corrupted_by_path[str(resolved_fpath)] = reason

    corrupted_files = [
        {"path": path, "reason": corrupted_by_path[path]}
        for path in sorted(corrupted_by_path)
    ]

    s0_receipt = verify_precut_invariants_s0(
        "canary",
        "canary",
        sorted(str(p) for p in scanned_files),
    )

    return {
        "scanned_roots": [str(r) for r in resolved_roots],
        "missing_roots": missing_roots,
        "scanned_files": len(scanned_files),
        "corrupted_count": len(corrupted_files),
        "corrupted_files": corrupted_files,
        "s0_receipt": s0_receipt,
    }


def _run_wheel_import_purity_check(
    repo_root: Path,
    *,
    commands_dir: str | Path | None,
    static_only: bool,
    timeout_seconds: float,
) -> PrecutCheckResult:
    start_ns = time.perf_counter_ns()
    name = "wheel_import_purity"
    try:
        if commands_dir is not None:
            resolved_commands_dir: str | Path | None = Path(commands_dir).resolve()
        else:
            default_dir = repo_root / "fractalpus" / "commands"
            resolved_commands_dir = default_dir if default_dir.is_dir() else None

        report = audit_clean_room_imports(
            commands_dir=resolved_commands_dir,
            static_only=static_only,
            timeout_seconds=timeout_seconds,
        )
        clean_room_passed = bool(report.get("clean_room_passed") is True)
        static_violations = list(report.get("static_violations") or [])
        scripts_warnings = list(report.get("scripts_runtime_warnings") or [])
        passed = (
            clean_room_passed
            and len(static_violations) == 0
            and len(scripts_warnings) == 0
        )

        if passed:
            return PrecutCheckResult(
                name=name,
                passed=True,
                status="pass",
                elapsed_ms=_elapsed_ms(start_ns),
                summary=(
                    f"clean-room import purity passed "
                    f"({report.get('scanned_modules', 0)} modules scanned)"
                ),
                details=dict(report),
                remediation=[],
            )

        remediation = [
            "Run `fractalpus wheel-purity --strict` to inspect and resolve scripts.* imports or clean-room failures.",
        ]
        summary = (
            f"wheel import purity blocked "
            f"(static_violations={len(static_violations)}, "
            f"scripts_runtime_warnings={len(scripts_warnings)}, "
            f"clean_room_passed={clean_room_passed})"
        )
        return PrecutCheckResult(
            name=name,
            passed=False,
            status="block",
            elapsed_ms=_elapsed_ms(start_ns),
            summary=summary,
            details=dict(report),
            remediation=remediation,
        )
    except Exception as exc:  # noqa: BLE001
        return PrecutCheckResult(
            name=name,
            passed=False,
            status="block",
            elapsed_ms=_elapsed_ms(start_ns),
            summary=f"wheel import purity check failed closed: {type(exc).__name__}: {exc}",
            details={"error_type": type(exc).__name__, "error": str(exc)},
            remediation=[
                "Fix the error and re-run `fractalpus wheel-purity --strict` before cutting a release.",
            ],
        )


def _run_packaging_parity_check(
    repo_root: Path,
    *,
    wheel_path: str | Path | None,
    plugin_dir: str | Path | None,
    native_manifest: str | Path | None,
    lockfile_path: str | Path | None,
) -> PrecutCheckResult:
    start_ns = time.perf_counter_ns()
    name = "packaging_parity"
    try:
        report = audit_packaging_parity(
            repo_root,
            wheel_path=Path(wheel_path) if wheel_path is not None else None,
            plugin_dir=Path(plugin_dir) if plugin_dir is not None else None,
            native_manifest=Path(native_manifest) if native_manifest is not None else None,
            lockfile_path=Path(lockfile_path) if lockfile_path is not None else None,
        )
        details = report.to_dict() if hasattr(report, "to_dict") else {"ok": bool(report.ok)}
        if report.ok is True:
            return PrecutCheckResult(
                name=name,
                passed=True,
                status="pass",
                elapsed_ms=_elapsed_ms(start_ns),
                summary=f"packaging parity passed (expected_version={report.expected_version})",
                details=details,
                remediation=[],
            )

        remediation = [
            "Run `fractalpus packaging-parity` to inspect surface drift and rebuild mismatched artifacts.",
        ]
        return PrecutCheckResult(
            name=name,
            passed=False,
            status="block",
            elapsed_ms=_elapsed_ms(start_ns),
            summary=f"packaging parity blocked (expected_version={report.expected_version})",
            details=details,
            remediation=remediation,
        )
    except Exception as exc:  # noqa: BLE001
        return PrecutCheckResult(
            name=name,
            passed=False,
            status="block",
            elapsed_ms=_elapsed_ms(start_ns),
            summary=f"packaging parity check failed closed: {type(exc).__name__}: {exc}",
            details={"error_type": type(exc).__name__, "error": str(exc)},
            remediation=[
                "Fix packaging parity inputs and re-run `fractalpus packaging-parity`.",
            ],
        )


def _run_nul_byte_canary_check(
    repo_root: Path,
    *,
    plugin_dir: str | Path | None,
    scan_roots: Sequence[str | Path] | None,
) -> PrecutCheckResult:
    start_ns = time.perf_counter_ns()
    name = "nul_byte_canary"
    try:
        if scan_roots is not None:
            roots: list[Path] = [Path(r).resolve() for r in scan_roots]
        else:
            roots = [repo_root]
            if plugin_dir is not None:
                roots.append(Path(plugin_dir).resolve())

        result = scan_nul_canary(roots)
        missing_roots = list(result.get("missing_roots") or [])
        if missing_roots:
            return PrecutCheckResult(
                name=name,
                passed=False,
                status="block",
                elapsed_ms=_elapsed_ms(start_ns),
                summary=f"NUL-byte canary blocked ({len(missing_roots)} missing scan root(s))",
                details=result,
                remediation=[
                    f"Ensure scan root exists before running pre-cut gate: {root}"
                    for root in missing_roots
                ],
            )
        raw_corrupted_count = result.get("corrupted_count")
        s0_receipt = result.get("s0_receipt")
        if (
            isinstance(raw_corrupted_count, bool)
            or not isinstance(raw_corrupted_count, int)
            or raw_corrupted_count < 0
        ):
            return PrecutCheckResult(
                name=name,
                passed=False,
                status="block",
                elapsed_ms=_elapsed_ms(start_ns),
                summary="NUL-byte canary blocked (missing or invalid corrupted_count)",
                details=result,
                remediation=[
                    f"Run `fractalpus doctor-repair-nul --root {repo_root}` after resolving the scan error.",
                ],
            )
        if not isinstance(s0_receipt, Mapping) or s0_receipt.get("ok") is not True:
            return PrecutCheckResult(
                name=name,
                passed=False,
                status="block",
                elapsed_ms=_elapsed_ms(start_ns),
                summary="NUL-byte canary blocked (S0 receipt missing or failed)",
                details=result,
                remediation=[
                    f"Run `fractalpus doctor-repair-nul --root {repo_root}` to inspect unreadable or corrupted files.",
                ],
            )
        corrupted_count = raw_corrupted_count
        if corrupted_count == 0:
            return PrecutCheckResult(
                name=name,
                passed=True,
                status="pass",
                elapsed_ms=_elapsed_ms(start_ns),
                summary=(
                    f"NUL-byte canary passed "
                    f"({result.get('scanned_files', 0)} files scanned, 0 corrupted)"
                ),
                details=result,
                remediation=[],
            )

        remediation = [
            f"Run `fractalpus doctor-repair-nul --root {root}` to inspect and heal NUL-corrupted files."
            for root in result.get("scanned_roots", [str(repo_root)])
        ]
        return PrecutCheckResult(
            name=name,
            passed=False,
            status="block",
            elapsed_ms=_elapsed_ms(start_ns),
            summary=(
                f"NUL-byte canary blocked "
                f"({corrupted_count} corrupted file(s) detected)"
            ),
            details=result,
            remediation=remediation,
        )
    except Exception as exc:  # noqa: BLE001
        return PrecutCheckResult(
            name=name,
            passed=False,
            status="block",
            elapsed_ms=_elapsed_ms(start_ns),
            summary=f"NUL-byte canary check failed closed: {type(exc).__name__}: {exc}",
            details={"error_type": type(exc).__name__, "error": str(exc)},
            remediation=[
                f"Run `fractalpus doctor-repair-nul --root {repo_root}` after resolving the scan error.",
            ],
        )


def _run_continuous_e2e_benchmark_check(
    repo_root: Path,
    *,
    benchmark_current: BenchmarkReceipt | Mapping[str, Any] | str | Path | None,
    benchmark_baseline: BenchmarkReceipt | Mapping[str, Any] | str | Path | None,
    benchmark_tolerances: RegressionTolerances | None,
    require_live_benchmark: bool,
) -> PrecutCheckResult:
    start_ns = time.perf_counter_ns()
    name = "continuous_e2e_benchmark"
    try:
        report = run_continuous_e2e_benchmark_gate(
            benchmark_current,
            benchmark_baseline,
            tolerances=benchmark_tolerances,
            repo_root=repo_root,
            require_live=require_live_benchmark,
        )
        passed = report.passed is True
        return PrecutCheckResult(
            name=name,
            passed=passed,
            status="pass" if passed else "block",
            elapsed_ms=_elapsed_ms(start_ns),
            summary=report.summary,
            details=report.to_dict(),
            remediation=list(report.remediation),
        )
    except Exception as exc:  # noqa: BLE001
        return PrecutCheckResult(
            name=name,
            passed=False,
            status="block",
            elapsed_ms=_elapsed_ms(start_ns),
            summary=f"continuous E2E benchmark check failed closed: {type(exc).__name__}: {exc}",
            details={"error_type": type(exc).__name__, "error": str(exc)},
            remediation=[
                "Fix the continuous E2E benchmark gate error and re-run the pre-cut gate.",
            ],
        )


def _invalid_repo_root_report(repo_root: str, elapsed_ms: float) -> PrecutHardGateReport:
    error_msg = f"repo_root does not exist or is not a directory: {repo_root}"
    details = {"error": error_msg, "repo_root": repo_root}
    checks = {
        "wheel_import_purity": PrecutCheckResult(
            name="wheel_import_purity",
            passed=False,
            status="block",
            elapsed_ms=0.0,
            summary=error_msg,
            details=dict(details),
            remediation=[
                "Provide a valid repo_root directory and re-run `fractalpus wheel-purity --strict`.",
            ],
        ),
        "packaging_parity": PrecutCheckResult(
            name="packaging_parity",
            passed=False,
            status="block",
            elapsed_ms=0.0,
            summary=error_msg,
            details=dict(details),
            remediation=[
                "Provide a valid repo_root directory and re-run `fractalpus packaging-parity`.",
            ],
        ),
        "nul_byte_canary": PrecutCheckResult(
            name="nul_byte_canary",
            passed=False,
            status="block",
            elapsed_ms=0.0,
            summary=error_msg,
            details=dict(details),
            remediation=[
                f"Provide a valid repo_root directory and re-run `fractalpus doctor-repair-nul --root {repo_root}`.",
            ],
        ),
    }
    failed_checks = list(checks.keys())
    remediation = _dedupe_preserve_order(
        [step for res in checks.values() for step in res.remediation]
    )
    return PrecutHardGateReport(
        schema_version=SCHEMA_VERSION,
        verdict="block",
        passed=False,
        repo_root=repo_root,
        elapsed_ms=elapsed_ms,
        checks=checks,
        failed_checks=failed_checks,
        remediation=remediation,
    )


def run_precut_hard_gate(
    repo_root: str | Path = ".",
    *,
    commands_dir: str | Path | None = None,
    static_only: bool = False,
    timeout_seconds: float = 120.0,
    wheel_path: str | Path | None = None,
    plugin_dir: str | Path | None = None,
    native_manifest: str | Path | None = None,
    lockfile_path: str | Path | None = None,
    scan_roots: Sequence[str | Path] | None = None,
    benchmark_current: BenchmarkReceipt | Mapping[str, Any] | str | Path | None = None,
    benchmark_baseline: BenchmarkReceipt | Mapping[str, Any] | str | Path | None = None,
    benchmark_tolerances: RegressionTolerances | None = None,
    require_live_benchmark: bool = False,
) -> PrecutHardGateReport:
    """Execute all release train pre-cut hard gate checks fail-closed."""
    start_ns = time.perf_counter_ns()
    root_path = Path(repo_root).resolve()

    if not root_path.exists() or not root_path.is_dir():
        return _invalid_repo_root_report(str(root_path), _elapsed_ms(start_ns))

    wheel_check = _run_wheel_import_purity_check(
        root_path,
        commands_dir=commands_dir,
        static_only=static_only,
        timeout_seconds=timeout_seconds,
    )
    parity_check = _run_packaging_parity_check(
        root_path,
        wheel_path=wheel_path,
        plugin_dir=plugin_dir,
        native_manifest=native_manifest,
        lockfile_path=lockfile_path,
    )
    nul_check = _run_nul_byte_canary_check(
        root_path,
        plugin_dir=plugin_dir,
        scan_roots=scan_roots,
    )

    checks = {
        "wheel_import_purity": wheel_check,
        "packaging_parity": parity_check,
        "nul_byte_canary": nul_check,
    }
    if (
        benchmark_current is not None
        or benchmark_baseline is not None
        or require_live_benchmark
    ):
        checks["continuous_e2e_benchmark"] = _run_continuous_e2e_benchmark_check(
            root_path,
            benchmark_current=benchmark_current,
            benchmark_baseline=benchmark_baseline,
            benchmark_tolerances=benchmark_tolerances,
            require_live_benchmark=require_live_benchmark,
        )
    failed_checks = [name for name, res in checks.items() if not res.passed]
    passed = len(failed_checks) == 0
    remediation = _dedupe_preserve_order(
        [step for res in checks.values() if not res.passed for step in res.remediation]
    )

    return PrecutHardGateReport(
        schema_version=SCHEMA_VERSION,
        verdict="pass" if passed else "block",
        passed=passed,
        repo_root=str(root_path),
        elapsed_ms=_elapsed_ms(start_ns),
        checks=checks,
        failed_checks=failed_checks,
        remediation=remediation,
    )


class PrecutHardGate:
    """Reusable Release Train Hard Pre-Cut Gate runner."""

    def __init__(
        self,
        repo_root: str | Path = ".",
        *,
        commands_dir: str | Path | None = None,
        static_only: bool = False,
        timeout_seconds: float = 120.0,
        wheel_path: str | Path | None = None,
        plugin_dir: str | Path | None = None,
        native_manifest: str | Path | None = None,
        lockfile_path: str | Path | None = None,
        scan_roots: Sequence[str | Path] | None = None,
        benchmark_current: BenchmarkReceipt | Mapping[str, Any] | str | Path | None = None,
        benchmark_baseline: BenchmarkReceipt | Mapping[str, Any] | str | Path | None = None,
        benchmark_tolerances: RegressionTolerances | None = None,
        require_live_benchmark: bool = False,
    ) -> None:
        self.repo_root = repo_root
        self.commands_dir = commands_dir
        self.static_only = static_only
        self.timeout_seconds = timeout_seconds
        self.wheel_path = wheel_path
        self.plugin_dir = plugin_dir
        self.native_manifest = native_manifest
        self.lockfile_path = lockfile_path
        self.scan_roots = list(scan_roots) if scan_roots is not None else None
        self.benchmark_current = benchmark_current
        self.benchmark_baseline = benchmark_baseline
        self.benchmark_tolerances = benchmark_tolerances
        self.require_live_benchmark = require_live_benchmark

    def run(
        self,
        *,
        repo_root: str | Path | None = None,
        commands_dir: str | Path | None = None,
        static_only: bool | None = None,
        timeout_seconds: float | None = None,
        wheel_path: str | Path | None = None,
        plugin_dir: str | Path | None = None,
        native_manifest: str | Path | None = None,
        lockfile_path: str | Path | None = None,
        scan_roots: Sequence[str | Path] | None = None,
        benchmark_current: BenchmarkReceipt | Mapping[str, Any] | str | Path | None = None,
        benchmark_baseline: BenchmarkReceipt | Mapping[str, Any] | str | Path | None = None,
        benchmark_tolerances: RegressionTolerances | None = None,
        require_live_benchmark: bool | None = None,
    ) -> PrecutHardGateReport:
        """Run all pre-cut hard gate checks using configured defaults or overrides."""
        return run_precut_hard_gate(
            repo_root if repo_root is not None else self.repo_root,
            commands_dir=commands_dir if commands_dir is not None else self.commands_dir,
            static_only=self.static_only if static_only is None else static_only,
            timeout_seconds=(
                self.timeout_seconds if timeout_seconds is None else timeout_seconds
            ),
            wheel_path=wheel_path if wheel_path is not None else self.wheel_path,
            plugin_dir=plugin_dir if plugin_dir is not None else self.plugin_dir,
            native_manifest=(
                native_manifest if native_manifest is not None else self.native_manifest
            ),
            lockfile_path=lockfile_path if lockfile_path is not None else self.lockfile_path,
            scan_roots=scan_roots if scan_roots is not None else self.scan_roots,
            benchmark_current=(
                benchmark_current if benchmark_current is not None else self.benchmark_current
            ),
            benchmark_baseline=(
                benchmark_baseline if benchmark_baseline is not None else self.benchmark_baseline
            ),
            benchmark_tolerances=(
                benchmark_tolerances
                if benchmark_tolerances is not None
                else self.benchmark_tolerances
            ),
            require_live_benchmark=(
                self.require_live_benchmark
                if require_live_benchmark is None
                else require_live_benchmark
            ),
        )


def format_precut_gate_report(report: PrecutHardGateReport) -> str:
    """Format a ``PrecutHardGateReport`` as concise human-readable text."""
    lines = [
        f"precut-hard-gate: {report.verdict.upper()} (elapsed={report.elapsed_ms:.1f}ms)",
        f"repo_root: {report.repo_root}",
    ]
    for name in (
        "wheel_import_purity",
        "packaging_parity",
        "nul_byte_canary",
        "continuous_e2e_benchmark",
    ):
        check = report.checks.get(name)
        if check is None:
            continue
        lines.append(f"  [{check.status.upper()}] {check.name}: {check.summary}")
    if report.remediation:
        lines.append("remediation:")
        for step in report.remediation:
            lines.append(f"  - {step}")
    return "\n".join(lines)


__all__ = [
    "SCHEMA_VERSION",
    "PrecutCheckResult",
    "PrecutHardGate",
    "PrecutHardGateReport",
    "format_precut_gate_report",
    "run_precut_hard_gate",
    "scan_nul_canary",
    "verify_precut_invariants_s0",
]
