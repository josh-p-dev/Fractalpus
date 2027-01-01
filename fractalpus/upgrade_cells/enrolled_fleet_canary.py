# cli-only-intentional: reason=enrolled-fleet dry-run convergence canary invoked via fleet-upgrade-verify --canary CLI expiry=2027-06-30
"""Enrolled-Fleet Dry-Run Convergence Canary (ZY-3 #7916).

Pure ``fractalpus.*`` and stdlib module (wheel/site-packages safe; zero
``scripts.*`` imports and zero invented concurrency caps).

Strictly read-only dry-run audit covering:
1. Context-first compaction/warning threshold parity (75% / 85%) in
   ``.ops/fractalpus.json`` when present.
2. Lockfile version & schema parity in ``.ops/fractalpus.lock.json`` against
   ``target_version`` (reusing ``check_lockfile_version_sync``).
3. Disguised native shadow binary detection in repo ``bin/``, ``scripts/``,
   ``.local/bin/`` (and optional ``home_dir/.local/bin``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import fractalpus
from fractalpus.upgrade_cells.clean_room_upgrade_parity_crucible import (
    LOCKFILE_RELPATH,
    SHADOW_BIN_NAMES,
    check_lockfile_version_sync,
)
from fractalpus.upgrade_cells.fleet_upgrade_convergence import (
    load_fleet_repos,
    normalize_version,
)

CANARY_SCHEMA_VERSION = "enrolled_fleet_canary.v1"
EXPECTED_WARN_THRESHOLD = 0.75
EXPECTED_COMPACT_THRESHOLD = 0.85

_CONFIG_RELPATH = Path(".ops") / "fractalpus.json"
_REPO_BIN_DIRS: tuple[Path, ...] = (
    Path("bin"),
    Path("scripts"),
    Path(".local") / "bin",
)

_WARN_KEYS: tuple[str, ...] = (
    "warn_threshold",
    "warning_threshold",
    "context_warn_threshold",
    "warn",
)
_COMPACT_KEYS: tuple[str, ...] = (
    "compact_threshold",
    "compaction_threshold",
    "context_compact_threshold",
    "compact",
)
_THRESHOLD_CONTAINER_KEYS: tuple[str, ...] = (
    "context_thresholds",
    "compaction_thresholds",
    "compaction",
    "context_compaction",
    "thresholds",
)

_EXACT_SHADOW_NAMES: frozenset[str] = frozenset(name.lower() for name in SHADOW_BIN_NAMES)
_DISGUISED_SHADOW_RE = re.compile(
    r"^fractalpus(?:\.bak(?:\..*)?|\.old(?:\..*)?|\.shadow.*|-bin.*|\.cmd|\.bat)$",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _make_finding(
    repo: str,
    code: str,
    message: str,
    **details: Any,
) -> dict[str, Any]:
    finding: dict[str, Any] = {
        "repo": repo,
        "code": code,
        "severity": "error",
        "message": message,
    }
    finding.update(details)
    return finding


def _normalize_threshold_value(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if val > 1.0:
        val = val / 100.0
    return val


def _extract_thresholds(payload: dict[str, Any]) -> tuple[float | None, float | None]:
    def _from_mapping(mapping: dict[str, Any]) -> tuple[float | None, float | None]:
        warn_val: float | None = None
        compact_val: float | None = None
        for key in _WARN_KEYS:
            if key in mapping:
                warn_val = _normalize_threshold_value(mapping[key])
                break
        for key in _COMPACT_KEYS:
            if key in mapping:
                compact_val = _normalize_threshold_value(mapping[key])
                break
        return warn_val, compact_val

    warn_val, compact_val = _from_mapping(payload)
    if warn_val is not None and compact_val is not None:
        return warn_val, compact_val

    for container_key in _THRESHOLD_CONTAINER_KEYS:
        nested = payload.get(container_key)
        if isinstance(nested, dict):
            n_warn, n_compact = _from_mapping(nested)
            if warn_val is None and n_warn is not None:
                warn_val = n_warn
            if compact_val is None and n_compact is not None:
                compact_val = n_compact
            if warn_val is not None and compact_val is not None:
                break

    return warn_val, compact_val


def _check_thresholds(
    root: Path,
    repo_label: str,
) -> tuple[bool, dict[str, Any], list[dict[str, Any]]]:
    config_path = root / _CONFIG_RELPATH
    if not config_path.is_file():
        return (
            True,
            {
                "config_present": False,
                "config_path": _CONFIG_RELPATH.as_posix(),
                "warn": None,
                "compact": None,
                "expected_warn": EXPECTED_WARN_THRESHOLD,
                "expected_compact": EXPECTED_COMPACT_THRESHOLD,
            },
            [],
        )

    try:
        parsed = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError) as exc:
        finding = _make_finding(
            repo_label,
            "thresholds_malformed",
            f"Malformed JSON in {_CONFIG_RELPATH.as_posix()}: {exc}",
            path=_CONFIG_RELPATH.as_posix(),
        )
        return (
            False,
            {
                "config_present": True,
                "config_path": _CONFIG_RELPATH.as_posix(),
                "warn": None,
                "compact": None,
                "expected_warn": EXPECTED_WARN_THRESHOLD,
                "expected_compact": EXPECTED_COMPACT_THRESHOLD,
                "error": str(exc),
            },
            [finding],
        )

    if not isinstance(parsed, dict):
        finding = _make_finding(
            repo_label,
            "thresholds_malformed",
            f"Expected JSON object in {_CONFIG_RELPATH.as_posix()}",
            path=_CONFIG_RELPATH.as_posix(),
        )
        return (
            False,
            {
                "config_present": True,
                "config_path": _CONFIG_RELPATH.as_posix(),
                "warn": None,
                "compact": None,
                "expected_warn": EXPECTED_WARN_THRESHOLD,
                "expected_compact": EXPECTED_COMPACT_THRESHOLD,
            },
            [finding],
        )

    warn_val, compact_val = _extract_thresholds(parsed)
    detail: dict[str, Any] = {
        "config_present": True,
        "config_path": _CONFIG_RELPATH.as_posix(),
        "warn": warn_val,
        "compact": compact_val,
        "expected_warn": EXPECTED_WARN_THRESHOLD,
        "expected_compact": EXPECTED_COMPACT_THRESHOLD,
    }

    if warn_val is None or compact_val is None:
        finding = _make_finding(
            repo_label,
            "thresholds_missing",
            (
                f"Missing context-first warn/compact thresholds in {_CONFIG_RELPATH.as_posix()} "
                f"(expected {EXPECTED_WARN_THRESHOLD}/{EXPECTED_COMPACT_THRESHOLD})"
            ),
            warn=warn_val,
            compact=compact_val,
        )
        return False, detail, [finding]

    warn_ok = abs(warn_val - EXPECTED_WARN_THRESHOLD) < 1e-6
    compact_ok = abs(compact_val - EXPECTED_COMPACT_THRESHOLD) < 1e-6
    if not (warn_ok and compact_ok):
        finding = _make_finding(
            repo_label,
            "thresholds_drift",
            (
                f"Context-first thresholds drifted in {_CONFIG_RELPATH.as_posix()}: "
                f"got {warn_val}/{compact_val}, expected "
                f"{EXPECTED_WARN_THRESHOLD}/{EXPECTED_COMPACT_THRESHOLD}"
            ),
            warn=warn_val,
            compact=compact_val,
            expected_warn=EXPECTED_WARN_THRESHOLD,
            expected_compact=EXPECTED_COMPACT_THRESHOLD,
        )
        return False, detail, [finding]

    return True, detail, []


def _check_lockfile(
    root: Path,
    repo_label: str,
    norm_target: str,
) -> tuple[bool, dict[str, Any], list[dict[str, Any]]]:
    sync_result = check_lockfile_version_sync(root, norm_target)
    lock_path = root / LOCKFILE_RELPATH
    findings: list[dict[str, Any]] = []

    if not sync_result.get("exists"):
        findings.append(
            _make_finding(
                repo_label,
                "lockfile_missing",
                f"Missing lockfile {LOCKFILE_RELPATH.as_posix()}",
                path=LOCKFILE_RELPATH.as_posix(),
            )
        )
        return False, dict(sync_result, schema_version=None), findings

    if sync_result.get("error"):
        findings.append(
            _make_finding(
                repo_label,
                "lockfile_corrupt",
                f"Corrupt lockfile {LOCKFILE_RELPATH.as_posix()}: {sync_result['error']}",
                path=LOCKFILE_RELPATH.as_posix(),
            )
        )
        return False, dict(sync_result, schema_version=None), findings

    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError) as exc:
        findings.append(
            _make_finding(
                repo_label,
                "lockfile_corrupt",
                f"Corrupt lockfile {LOCKFILE_RELPATH.as_posix()}: {exc}",
                path=LOCKFILE_RELPATH.as_posix(),
            )
        )
        return False, dict(sync_result, schema_version=None), findings

    if not isinstance(payload, dict):
        findings.append(
            _make_finding(
                repo_label,
                "lockfile_corrupt",
                f"Expected JSON object in {LOCKFILE_RELPATH.as_posix()}",
                path=LOCKFILE_RELPATH.as_posix(),
            )
        )
        return False, dict(sync_result, schema_version=None), findings

    raw_schema = payload.get("schema_version")
    schema_ver = raw_schema.strip() if isinstance(raw_schema, str) else ""
    schema_ok = bool(schema_ver)
    if not schema_ok:
        findings.append(
            _make_finding(
                repo_label,
                "lockfile_schema_missing",
                f"Missing or empty schema_version in {LOCKFILE_RELPATH.as_posix()}",
                path=LOCKFILE_RELPATH.as_posix(),
            )
        )

    actual_raw = sync_result.get("actual_version")
    norm_actual = normalize_version(actual_raw) if isinstance(actual_raw, str) and actual_raw.strip() else None
    version_ok = norm_actual == norm_target
    if not version_ok:
        findings.append(
            _make_finding(
                repo_label,
                "lockfile_version_drift",
                (
                    f"Lockfile version mismatch in {LOCKFILE_RELPATH.as_posix()}: "
                    f"got {actual_raw!r}, expected {norm_target!r}"
                ),
                actual_version=actual_raw,
                expected_version=norm_target,
                path=LOCKFILE_RELPATH.as_posix(),
            )
        )

    detail = dict(sync_result)
    detail["schema_version"] = schema_ver or None
    detail["normalized_actual_version"] = norm_actual
    detail["ok"] = schema_ok and version_ok
    detail["drifted"] = not version_ok
    return detail["ok"], detail, findings


def _is_shadow_binary_name(filename: str) -> bool:
    lower = filename.lower()
    if lower in _EXACT_SHADOW_NAMES:
        return True
    return bool(_DISGUISED_SHADOW_RE.match(filename))


def _scan_shadow_binaries(
    root: Path,
    repo_label: str,
    *,
    home_dir: Path | None = None,
) -> tuple[bool, list[str], list[dict[str, Any]]]:
    offenders: list[str] = []

    for rel_dir in _REPO_BIN_DIRS:
        candidate_dir = root / rel_dir
        if not candidate_dir.is_dir():
            continue
        try:
            entries = sorted(candidate_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            if not (entry.is_file() or entry.is_symlink()):
                continue
            if _is_shadow_binary_name(entry.name):
                offenders.append(entry.relative_to(root).as_posix())

    if home_dir is not None:
        home_bin = Path(home_dir) / ".local" / "bin"
        if home_bin.is_dir():
            try:
                entries = sorted(home_bin.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                entries = []
            for entry in entries:
                if not (entry.is_file() or entry.is_symlink()):
                    continue
                if _is_shadow_binary_name(entry.name):
                    offenders.append(f"home:.local/bin/{entry.name}")

    offenders = sorted(set(offenders))
    if offenders:
        finding = _make_finding(
            repo_label,
            "shadow_binary_detected",
            f"Disguised native shadow binary detected: {', '.join(offenders)}",
            shadow_binaries=offenders,
        )
        return False, offenders, [finding]

    return True, [], []


def audit_repo_canary(
    repo_path: str | Path,
    target_version: str,
    *,
    home_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run a strictly read-only convergence canary audit on a single repository."""
    root = Path(repo_path)
    repo_label = str(root)
    norm_target = normalize_version(target_version)

    if not root.is_dir():
        msg = f"repository directory does not exist: {root}"
        finding = _make_finding(repo_label, "repo_missing", msg)
        return {
            "repo": repo_label,
            "ok": False,
            "repo_exists": False,
            "thresholds_ok": False,
            "lockfile_ok": False,
            "shadow_free_ok": False,
            "thresholds": {
                "config_present": False,
                "config_path": _CONFIG_RELPATH.as_posix(),
                "warn": None,
                "compact": None,
                "expected_warn": EXPECTED_WARN_THRESHOLD,
                "expected_compact": EXPECTED_COMPACT_THRESHOLD,
            },
            "lockfile": {
                "ok": False,
                "exists": False,
                "drifted": True,
                "expected_version": norm_target,
                "actual_version": None,
                "schema_version": None,
            },
            "shadow_binaries": [],
            "findings": [finding],
            "errors": [msg],
        }

    thresholds_ok, thresholds_detail, threshold_findings = _check_thresholds(root, repo_label)
    lockfile_ok, lockfile_detail, lockfile_findings = _check_lockfile(root, repo_label, norm_target)
    resolved_home = Path(home_dir) if home_dir is not None else None
    shadow_free_ok, shadow_binaries, shadow_findings = _scan_shadow_binaries(
        root,
        repo_label,
        home_dir=resolved_home,
    )

    findings = [*threshold_findings, *lockfile_findings, *shadow_findings]
    errors = [item["message"] for item in findings]
    ok = bool(thresholds_ok and lockfile_ok and shadow_free_ok and not findings)

    return {
        "repo": repo_label,
        "ok": ok,
        "repo_exists": True,
        "thresholds_ok": thresholds_ok,
        "lockfile_ok": lockfile_ok,
        "shadow_free_ok": shadow_free_ok,
        "thresholds": thresholds_detail,
        "lockfile": lockfile_detail,
        "shadow_binaries": shadow_binaries,
        "findings": findings,
        "errors": errors,
    }


def run_enrolled_fleet_canary(
    repos: Iterable[str | Path] | None = None,
    target_version: str | None = None,
    *,
    registry_path: str | Path | None = None,
    home_dir: str | Path | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Run the strictly read-only dry-run convergence canary across enrolled repos."""
    resolved_target = normalize_version(
        fractalpus.__version__ if target_version is None else str(target_version)
    )
    repo_list = load_fleet_repos(repos=repos, registry_path=registry_path)

    repo_results: list[dict[str, Any]] = []
    all_findings: list[dict[str, Any]] = []
    for repo in repo_list:
        result = audit_repo_canary(repo, resolved_target, home_dir=home_dir)
        repo_results.append(result)
        all_findings.extend(result["findings"])

    fleet_size = len(repo_results)
    passed_count = sum(1 for item in repo_results if item["ok"])
    failed_count = fleet_size - passed_count
    overall_ok = failed_count == 0 and not all_findings

    return {
        "schema_version": CANARY_SCHEMA_VERSION,
        "ok": overall_ok,
        "dry_run": bool(dry_run),
        "fleet_size": fleet_size,
        "passed_count": passed_count,
        "failed_count": failed_count,
        "target_version": resolved_target,
        "checked_at": _utc_now_iso(),
        "repos": repo_results,
        "findings": all_findings,
    }


def verify_multi_host_convergence(
    hosts: Iterable[Any],
    target_version: str,
    *,
    required_os: Iterable[str] = ("win32", "darwin", "linux"),
    checked_at: str | None = None,
) -> dict[str, Any]:
    """Delegate multi-host canary convergence verification without circular import."""
    from fractalpus.upgrade_cells.multi_host_canary_convergence_verifier import (
        verify_multi_host_canary_convergence,
    )

    return verify_multi_host_canary_convergence(
        list(hosts),
        target_version,
        required_os=required_os,
        checked_at=checked_at,
    )


__all__ = [
    "CANARY_SCHEMA_VERSION",
    "EXPECTED_COMPACT_THRESHOLD",
    "EXPECTED_WARN_THRESHOLD",
    "audit_repo_canary",
    "run_enrolled_fleet_canary",
    "verify_multi_host_convergence",
]
