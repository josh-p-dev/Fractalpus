"""Downstream migration verifier for context compaction thresholds, lockfile parity, shadow binaries, and doctor exit parity.

Pure Python stdlib + ``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

TARGET_WARN_PCT = 75
TARGET_ROTATE_PCT = 85

_THRESHOLD_SECTIONS: tuple[str, ...] = (
    "shift_budgets",
    "context_compaction",
    "compaction_thresholds",
)
_WARN_KEYS: tuple[str, ...] = (
    "warn_pct",
    "soft_pct",
    "warn_threshold",
    "soft_threshold",
    "warn",
    "soft",
    "compaction_warn_pct",
)
_ROTATE_KEYS: tuple[str, ...] = (
    "rotate_pct",
    "hard_pct",
    "rotate_threshold",
    "hard_threshold",
    "rotate",
    "hard",
    "compaction_rotate_pct",
)
_LOCKFILE_VERSION_KEYS: tuple[str, ...] = (
    "installed_version",
    "version",
    "plugin_version",
)
_BINARY_NAMES: tuple[str, ...] = (
    "fractalpus",
    "fractalpus.exe",
    "fractalpus.cmd",
    "fractalpus.bat",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_version(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] in ("v", "V") and text[1].isdigit():
        return text[1:]
    return text


def _normalize_pct(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if val <= 0:
        return None
    if val <= 1.0:
        val *= 100.0
    return val


def _pct_matches(value: float | None, target: int) -> bool:
    return value is not None and abs(value - float(target)) < 1e-6


def _read_json_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.exists():
        return None, "missing"
    if not path.is_file():
        return None, "not_a_file"
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return None, f"read_error:{type(exc).__name__}"
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return None, f"malformed_json:{exc}"
    if not isinstance(data, dict):
        return None, "not_a_json_object"
    return data, None


def _extract_thresholds(data: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(matches, stale)`` entries found across known threshold sections."""
    found_warn: list[tuple[str, str, float | None]] = []
    found_rotate: list[tuple[str, str, float | None]] = []
    for section_name in _THRESHOLD_SECTIONS:
        section = data.get(section_name)
        if not isinstance(section, dict):
            continue
        for key in _WARN_KEYS:
            if key in section:
                found_warn.append((section_name, key, _normalize_pct(section[key])))
        for key in _ROTATE_KEYS:
            if key in section:
                found_rotate.append((section_name, key, _normalize_pct(section[key])))

    entries: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    for section_name, key, val in found_warn:
        ok = _pct_matches(val, TARGET_WARN_PCT)
        entry = {
            "section": section_name,
            "key": key,
            "kind": "warn",
            "value": val,
            "target": TARGET_WARN_PCT,
            "ok": ok,
        }
        entries.append(entry)
        if not ok:
            stale.append(entry)
    for section_name, key, val in found_rotate:
        ok = _pct_matches(val, TARGET_ROTATE_PCT)
        entry = {
            "section": section_name,
            "key": key,
            "kind": "rotate",
            "value": val,
            "target": TARGET_ROTATE_PCT,
            "ok": ok,
        }
        entries.append(entry)
        if not ok:
            stale.append(entry)
    return entries, stale


def _apply_threshold_migration(data: dict[str, Any]) -> dict[str, Any]:
    migrated = json.loads(json.dumps(data))
    touched_any = False
    for section_name in _THRESHOLD_SECTIONS:
        section = migrated.get(section_name)
        if not isinstance(section, dict):
            continue
        section_touched = False
        for key in _WARN_KEYS:
            if key in section:
                section[key] = TARGET_WARN_PCT
                section_touched = True
        for key in _ROTATE_KEYS:
            if key in section:
                section[key] = TARGET_ROTATE_PCT
                section_touched = True
        if section_touched:
            touched_any = True

    if not touched_any:
        section = migrated.get("shift_budgets")
        if not isinstance(section, dict):
            section = {}
            migrated["shift_budgets"] = section
        section["warn_pct"] = TARGET_WARN_PCT
        section["rotate_pct"] = TARGET_ROTATE_PCT

    return migrated


def _check_thresholds(
    root: Path,
    *,
    user_config_path: Path | None,
    apply_migration: bool,
) -> dict[str, Any]:
    repo_cfg_path = root / ".ops" / "fractalpus.json"
    source_path = repo_cfg_path
    data, err = _read_json_object(repo_cfg_path)

    if err == "missing" and user_config_path is not None:
        user_data, user_err = _read_json_object(Path(user_config_path))
        if user_err is None and user_data is not None:
            source_path = Path(user_config_path)
            data = user_data
            err = None

    if err is not None and err != "missing":
        return {
            "ok": False,
            "path": str(source_path),
            "target_warn_pct": TARGET_WARN_PCT,
            "target_rotate_pct": TARGET_ROTATE_PCT,
            "migrated": False,
            "rolled_back": False,
            "reason": err,
        }

    if data is None:
        if not apply_migration:
            return {
                "ok": False,
                "path": str(repo_cfg_path),
                "target_warn_pct": TARGET_WARN_PCT,
                "target_rotate_pct": TARGET_ROTATE_PCT,
                "migrated": False,
                "rolled_back": False,
                "reason": "missing_config",
            }
        data = {}

    entries, stale = _extract_thresholds(data)
    has_warn = any(e["kind"] == "warn" for e in entries)
    has_rotate = any(e["kind"] == "rotate" for e in entries)
    compliant = has_warn and has_rotate and not stale

    if compliant:
        return {
            "ok": True,
            "path": str(source_path),
            "target_warn_pct": TARGET_WARN_PCT,
            "target_rotate_pct": TARGET_ROTATE_PCT,
            "migrated": False,
            "rolled_back": False,
            "entries": entries,
        }

    if not apply_migration:
        reason = "missing_thresholds" if not (has_warn and has_rotate) else "stale_thresholds"
        return {
            "ok": False,
            "path": str(source_path),
            "target_warn_pct": TARGET_WARN_PCT,
            "target_rotate_pct": TARGET_ROTATE_PCT,
            "migrated": False,
            "rolled_back": False,
            "reason": reason,
            "entries": entries,
            "stale": stale,
        }

    target_path = repo_cfg_path
    existed_before = target_path.is_file()
    backup_bytes: bytes | None = None
    if existed_before:
        try:
            backup_bytes = target_path.read_bytes()
        except OSError as exc:
            return {
                "ok": False,
                "path": str(target_path),
                "target_warn_pct": TARGET_WARN_PCT,
                "target_rotate_pct": TARGET_ROTATE_PCT,
                "migrated": False,
                "rolled_back": False,
                "reason": f"backup_failed:{type(exc).__name__}",
            }

    migrated_data = _apply_threshold_migration(data)
    try:
        atomic_write_json(target_path, migrated_data, indent=2, sort_keys=False)
        post_data, post_err = _read_json_object(target_path)
        if post_err is not None or post_data is None:
            raise RuntimeError(f"post_check_read_failed:{post_err}")
        post_entries, post_stale = _extract_thresholds(post_data)
        post_ok = (
            any(e["kind"] == "warn" for e in post_entries)
            and any(e["kind"] == "rotate" for e in post_entries)
            and not post_stale
        )
        if not post_ok:
            raise RuntimeError("post_check_thresholds_not_compliant")
    except Exception as exc:  # noqa: BLE001
        rolled_back = False
        try:
            if existed_before and backup_bytes is not None:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(backup_bytes)
                rolled_back = True
            elif not existed_before and target_path.exists():
                target_path.unlink()
                rolled_back = True
        except OSError:
            rolled_back = False
        return {
            "ok": False,
            "path": str(target_path),
            "target_warn_pct": TARGET_WARN_PCT,
            "target_rotate_pct": TARGET_ROTATE_PCT,
            "migrated": False,
            "rolled_back": rolled_back,
            "reason": f"migration_failed:{type(exc).__name__}:{exc}",
        }

    return {
        "ok": True,
        "path": str(target_path),
        "target_warn_pct": TARGET_WARN_PCT,
        "target_rotate_pct": TARGET_ROTATE_PCT,
        "migrated": True,
        "rolled_back": False,
        "entries": post_entries,
    }


def _check_lockfile(root: Path, *, expected_version: str | None) -> dict[str, Any]:
    lock_path = root / ".ops" / "fractalpus.lock.json"
    data, err = _read_json_object(lock_path)
    if err is not None or data is None:
        return {
            "ok": False,
            "path": str(lock_path),
            "expected_version": expected_version,
            "versions": {},
            "reason": err or "unreadable_lockfile",
        }

    present_versions: dict[str, str] = {}
    for key in _LOCKFILE_VERSION_KEYS:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            present_versions[key] = _normalize_version(val)

    if not present_versions:
        return {
            "ok": False,
            "path": str(lock_path),
            "expected_version": expected_version,
            "versions": {},
            "reason": "missing_version_fields",
        }

    if expected_version is not None:
        norm_expected = _normalize_version(expected_version)
        mismatches = {
            k: v for k, v in present_versions.items() if v != norm_expected
        }
        if mismatches:
            return {
                "ok": False,
                "path": str(lock_path),
                "expected_version": norm_expected,
                "versions": present_versions,
                "mismatches": mismatches,
                "reason": "version_mismatch",
            }
        return {
            "ok": True,
            "path": str(lock_path),
            "expected_version": norm_expected,
            "versions": present_versions,
        }

    return {
        "ok": True,
        "path": str(lock_path),
        "expected_version": None,
        "versions": present_versions,
    }


def _resolve_candidate_path(candidate: Path | str) -> str:
    p = Path(candidate)
    try:
        return str(p.resolve(strict=False))
    except OSError:
        return os.path.abspath(str(p))


def _scan_path_for_binaries() -> list[Path]:
    path_env = os.environ.get("PATH", "")
    if not path_env:
        return []
    found: list[Path] = []
    for raw_dir in path_env.split(os.pathsep):
        if not raw_dir:
            continue
        directory = Path(raw_dir)
        for name in _BINARY_NAMES:
            candidate = directory / name
            if candidate.is_file():
                found.append(candidate)
    return found


def _check_shadow_binaries(
    *,
    candidate_binaries: Sequence[Path | str] | None,
    canonical_binary: Path | str | None,
) -> dict[str, Any]:
    raw_candidates = (
        list(candidate_binaries)
        if candidate_binaries is not None
        else _scan_path_for_binaries()
    )
    resolved_unique: list[str] = []
    seen: set[str] = set()
    for item in raw_candidates:
        resolved = _resolve_candidate_path(item)
        key = os.path.normcase(resolved)
        if key not in seen:
            seen.add(key)
            resolved_unique.append(resolved)

    if canonical_binary is not None:
        canon_resolved = _resolve_candidate_path(canonical_binary)
        canon_key = os.path.normcase(canon_resolved)
        shadows = [
            p for p in resolved_unique if os.path.normcase(p) != canon_key
        ]
        if shadows:
            return {
                "ok": False,
                "canonical_binary": canon_resolved,
                "candidates": resolved_unique,
                "shadows": shadows,
                "reason": "shadow_binary_detected",
            }
        return {
            "ok": True,
            "canonical_binary": canon_resolved,
            "candidates": resolved_unique,
            "shadows": [],
        }

    if len(resolved_unique) > 1:
        return {
            "ok": False,
            "canonical_binary": None,
            "candidates": resolved_unique,
            "shadows": resolved_unique[1:],
            "reason": "multiple_binaries_detected",
        }

    return {
        "ok": True,
        "canonical_binary": None,
        "candidates": resolved_unique,
        "shadows": [],
    }


def _check_doctor_parity(
    root: Path,
    *,
    doctor_runner: Callable[..., int] | None,
) -> dict[str, Any]:
    if doctor_runner is None:
        return {
            "ok": True,
            "skipped": True,
            "exit_code": 0,
            "reason": "no_doctor_runner_injected",
        }
    try:
        try:
            exit_code = doctor_runner(root)
        except TypeError:
            exit_code = doctor_runner()
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "skipped": False,
            "exit_code": -1,
            "reason": f"doctor_runner_error:{type(exc).__name__}:{exc}",
        }
    ok = exit_code == 0
    result: dict[str, Any] = {
        "ok": ok,
        "skipped": False,
        "exit_code": int(exit_code),
    }
    if not ok:
        result["reason"] = "doctor_nonzero_exit"
    return result


def verify_downstream_repo_migration(
    repo_root: Path | str,
    *,
    expected_version: str | None = None,
    user_config_path: Path | str | None = None,
    apply_migration: bool = False,
    candidate_binaries: Sequence[Path | str] | None = None,
    canonical_binary: Path | str | None = None,
    doctor_runner: Callable[..., int] | None = None,
    receipt_path: Path | str | None = None,
    verification_level: str = "unit_verified",
) -> dict[str, Any]:
    """Verify (and optionally migrate) a single downstream repository."""
    root = Path(repo_root)
    u_cfg = Path(user_config_path) if user_config_path is not None else None

    checks = {
        "thresholds": _check_thresholds(
            root,
            user_config_path=u_cfg,
            apply_migration=apply_migration,
        ),
        "lockfile": _check_lockfile(root, expected_version=expected_version),
        "shadow_binaries": _check_shadow_binaries(
            candidate_binaries=candidate_binaries,
            canonical_binary=canonical_binary,
        ),
        "doctor_parity": _check_doctor_parity(root, doctor_runner=doctor_runner),
    }
    ok = all(bool(check.get("ok")) for check in checks.values())
    receipt: dict[str, Any] = {
        "ok": ok,
        "repo_root": str(root),
        "checked_at_utc": _utc_now_iso(),
        "verification_level": verification_level,
        "apply_migration": bool(apply_migration),
        "checks": checks,
    }
    if receipt_path is not None:
        atomic_write_json(Path(receipt_path), receipt, indent=2, sort_keys=False)
    return receipt


def verify_downstream_fleet_migration(
    repo_roots: Sequence[Path | str],
    *,
    expected_version: str | None = None,
    apply_migration: bool = False,
    candidate_binaries: Sequence[Path | str] | None = None,
    canonical_binary: Path | str | None = None,
    doctor_runner: Callable[..., int] | None = None,
    receipt_path: Path | str | None = None,
    verification_level: str = "unit_verified",
) -> dict[str, Any]:
    """Verify (and optionally migrate) a fleet of downstream repositories."""
    repos = [
        verify_downstream_repo_migration(
            repo_root,
            expected_version=expected_version,
            apply_migration=apply_migration,
            candidate_binaries=candidate_binaries,
            canonical_binary=canonical_binary,
            doctor_runner=doctor_runner,
            verification_level=verification_level,
        )
        for repo_root in repo_roots
    ]
    passed = sum(1 for r in repos if r["ok"])
    failed = len(repos) - passed
    receipt: dict[str, Any] = {
        "ok": failed == 0,
        "checked_at_utc": _utc_now_iso(),
        "verification_level": verification_level,
        "apply_migration": bool(apply_migration),
        "total": len(repos),
        "passed": passed,
        "failed": failed,
        "repos": repos,
    }
    if receipt_path is not None:
        atomic_write_json(Path(receipt_path), receipt, indent=2, sort_keys=False)
    return receipt


__all__ = [
    "TARGET_ROTATE_PCT",
    "TARGET_WARN_PCT",
    "verify_downstream_fleet_migration",
    "verify_downstream_repo_migration",
]
