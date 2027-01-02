"""Dirty-install heal & stale-metadata eviction parity verifier (stdlib-only).

Verifies that dirty-install healing and stale ``.egg-info`` / ``.dist-info`` /
``.egg`` / pip-debris / shadow-plugin eviction converge cleanly to the
authoritative Fractalpus version while preserving active package metadata,
importable code, and unrelated third-party packages.

Emits deterministic canonical-JSON ``SHA-384`` heal parity receipts with
zero ``#8277`` ETA fields or strings.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.dirty_install_healer import (
    _DIST_EGG_RE,
    _PIP_DEBRIS_RE,
    _has_surviving_importable_code,
    _has_valid_surviving_dist_metadata,
    _read_authoritative_version,
    _write_bytes_atomic,
    heal_dirty_install,
    scan_site_packages_conflicts,
)

SCHEMA_VERSION = "1.0"
_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")

_FORBIDDEN_ETA_KEYS = frozenset(
    {
        "eta",
        "eta_s",
        "eta_sec",
        "eta_seconds",
        "eta_ms",
        "eta_str",
        "estimated_time",
        "estimated_time_remaining",
        "estimated_completion",
        "remaining_seconds",
        "time_remaining",
    }
)

_SHADOW_PLUGIN_NAME_RE = re.compile(
    r"^(?:~+fractalpus|fractalpus\.(?:shadow|bak|old|tmp)|fractalpus-.*\.bak)",
    re.IGNORECASE,
)

_REQUIRED_RECEIPT_KEYS = (
    "schema_version",
    "authoritative_version",
    "ok",
    "converged",
    "evicted_paths",
    "preserved_active_paths",
    "preserved_third_party_paths",
    "violations",
    "timestamp_utc",
    "payload_sha384",
)


def _utc_now_iso() -> str:
    """Return current UTC timestamp in compact ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    """Serialize ``payload`` into canonical ASCII JSON bytes."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def _contains_forbidden_eta_key(obj: Any, *, _path: str = "$") -> str | None:
    """Return the path of the first forbidden ``#8277`` ETA key found, or None."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            key_str = str(key).strip().lower()
            if key_str in _FORBIDDEN_ETA_KEYS:
                return f"{_path}.{key}"
            nested = _contains_forbidden_eta_key(value, _path=f"{_path}.{key}")
            if nested is not None:
                return nested
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            nested = _contains_forbidden_eta_key(item, _path=f"{_path}[{idx}]")
            if nested is not None:
                return nested
    return None


def _hash_path_sha384(path: Path) -> str:
    """Compute a deterministic SHA-384 digest for a file or directory tree."""
    digest = hashlib.sha384()
    if path.is_symlink():
        digest.update(b"SYMLINK:")
        digest.update(os.readlink(path).encode("utf-8", errors="replace"))
        return digest.hexdigest()
    if path.is_file():
        digest.update(b"FILE:")
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    if path.is_dir():
        digest.update(b"DIR:")
        children: list[Path] = []
        for root_dir, dirnames, filenames in os.walk(path, topdown=True, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
            root_path = Path(root_dir)
            for fname in sorted(filenames):
                if fname.endswith(".pyc"):
                    continue
                children.append(root_path / fname)
        for child in sorted(children, key=lambda p: p.relative_to(path).as_posix()):
            rel = child.relative_to(path).as_posix()
            digest.update(rel.encode("utf-8", errors="replace"))
            digest.update(b"\0")
            try:
                digest.update(child.read_bytes())
            except OSError:
                digest.update(b"<UNREADABLE>")
            digest.update(b"\n")
        return digest.hexdigest()
    digest.update(b"MISSING")
    return digest.hexdigest()


def _normalize_path_str(path: Path | str) -> str:
    """Normalize path separators for deterministic receipt comparison."""
    return str(Path(path)).replace("\\", "/")


def _is_fractalpus_entry_name(name: str) -> bool:
    """Return True if a site-packages entry belongs to Fractalpus."""
    lower = name.lower()
    if lower == "fractalpus":
        return True
    if _DIST_EGG_RE.match(name) or _PIP_DEBRIS_RE.match(name):
        return True
    return lower.startswith("fractalpus-") and lower.endswith(
        (".dist-info", ".egg-info", ".egg")
    )


def _find_shadow_plugin_dirs(plugins_dir: Path | None) -> list[str]:
    """Return sorted shadow plugin directory paths under ``plugins_dir``."""
    if plugins_dir is None or not plugins_dir.is_dir():
        return []
    found: list[str] = []
    try:
        entries = sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir():
            continue
        name = entry.name
        if name == "fractalpus":
            continue
        if _SHADOW_PLUGIN_NAME_RE.match(name):
            found.append(_normalize_path_str(entry))
    live_plugin = plugins_dir / "fractalpus"
    if live_plugin.is_dir():
        try:
            for entry in sorted(live_plugin.iterdir(), key=lambda p: p.name.lower()):
                if entry.is_dir() and entry.name.startswith("~"):
                    found.append(_normalize_path_str(entry))
        except OSError:
            pass
    return sorted(set(found))


def capture_site_packages_snapshot(
    site_packages_dirs: list[Path | str],
    *,
    authoritative_version: str = "",
    plugins_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Capture a deterministic snapshot of site-packages and optional plugins dir."""
    dirs = [Path(p) for p in site_packages_dirs]
    auth_ver = str(authoritative_version or "").strip()
    resolved_plugins = Path(plugins_dir) if plugins_dir is not None else None

    dist_entries: list[dict[str, str]] = []
    pip_debris: list[str] = []
    active_paths: dict[str, str] = {}
    third_party_paths: dict[str, str] = {}
    has_valid_active_metadata = False
    has_valid_active_code = False

    for sp_dir in dirs:
        if not sp_dir.is_dir():
            continue
        try:
            entries = sorted(sp_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue

        fractalpus_dists: list[Path] = []
        for entry in entries:
            name = entry.name
            norm_path = _normalize_path_str(entry)

            if _PIP_DEBRIS_RE.match(name):
                pip_debris.append(norm_path)
                continue

            match = _DIST_EGG_RE.match(name)
            if match:
                fractalpus_dists.append(entry)
                dist_entries.append(
                    {
                        "name": name,
                        "path": norm_path,
                        "version": match.group("ver"),
                        "suffix": entry.suffix.lower(),
                    }
                )
                if auth_ver and match.group("ver") == auth_ver and entry.suffix.lower() == ".dist-info":
                    active_paths[norm_path] = _hash_path_sha384(entry)
                continue

            if name.lower() == "fractalpus" and entry.is_dir():
                active_paths[norm_path] = _hash_path_sha384(entry)
                continue

            if not _is_fractalpus_entry_name(name) and name != "__pycache__":
                third_party_paths[norm_path] = _hash_path_sha384(entry)

        if fractalpus_dists:
            if auth_ver:
                matching = [
                    p
                    for p in fractalpus_dists
                    if (m := _DIST_EGG_RE.match(p.name)) and m.group("ver") == auth_ver
                ]
            else:
                matching = list(fractalpus_dists)
            if matching and _has_valid_surviving_dist_metadata(matching, auth_ver):
                has_valid_active_metadata = True
            if matching and _has_surviving_importable_code(sp_dir, matching, auth_ver):
                has_valid_active_code = True

    shadow_plugin_dirs = _find_shadow_plugin_dirs(resolved_plugins)

    return {
        "site_packages_dirs": sorted(_normalize_path_str(d) for d in dirs),
        "authoritative_version": auth_ver,
        "dist_entries": sorted(dist_entries, key=lambda d: d["path"]),
        "pip_debris": sorted(set(pip_debris)),
        "shadow_plugin_dirs": shadow_plugin_dirs,
        "active_paths": dict(sorted(active_paths.items())),
        "third_party_paths": dict(sorted(third_party_paths.items())),
        "has_valid_active_metadata": has_valid_active_metadata,
        "has_valid_active_code": has_valid_active_code,
    }


def compute_heal_receipt_sha384(receipt_payload: dict[str, Any]) -> str:
    """Compute canonical-JSON SHA-384 hex digest excluding ``payload_sha384``."""
    body = {k: v for k, v in receipt_payload.items() if k != "payload_sha384"}
    return hashlib.sha384(_canonical_json_bytes(body)).hexdigest()


def build_heal_receipt(
    *,
    authoritative_version: str,
    ok: bool,
    converged: bool,
    evicted_paths: list[str],
    preserved_active_paths: list[str],
    preserved_third_party_paths: list[str],
    violations: list[dict[str, str]],
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    """Build a deterministic SHA-384 heal parity receipt with zero ETA fields."""
    sorted_violations = sorted(
        (
            {
                "code": str(v.get("code", "")),
                "path": str(v.get("path", "")),
                "detail": str(v.get("detail", "")),
            }
            for v in violations
        ),
        key=lambda v: (v["code"], v["path"], v["detail"]),
    )
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "authoritative_version": str(authoritative_version or ""),
        "ok": bool(ok),
        "converged": bool(converged),
        "evicted_paths": sorted(set(evicted_paths)),
        "preserved_active_paths": sorted(set(preserved_active_paths)),
        "preserved_third_party_paths": sorted(set(preserved_third_party_paths)),
        "violations": sorted_violations,
        "timestamp_utc": str(timestamp_utc) if timestamp_utc is not None else _utc_now_iso(),
    }
    payload["payload_sha384"] = compute_heal_receipt_sha384(payload)
    return payload


def verify_heal_receipt(receipt: Any) -> dict[str, Any]:
    """Fail-closed verification of a SHA-384 heal parity receipt."""
    errors: list[str] = []
    if not isinstance(receipt, dict):
        return {
            "ok": False,
            "errors": ["receipt must be a dict"],
            "expected_sha384": "",
            "actual_sha384": "",
        }

    eta_hit = _contains_forbidden_eta_key(receipt)
    if eta_hit is not None:
        errors.append(f"forbidden ETA field present: {eta_hit}")

    for key in _REQUIRED_RECEIPT_KEYS:
        if key not in receipt:
            errors.append(f"missing required field: {key}")

    actual_raw = receipt.get("payload_sha384")
    actual_sha = actual_raw if isinstance(actual_raw, str) else ""
    if not _SHA384_HEX_RE.match(actual_sha):
        errors.append("payload_sha384 missing or not a 96-char lowercase hex SHA-384 digest")

    expected_sha = ""
    if not errors or (actual_sha and _SHA384_HEX_RE.match(actual_sha)):
        try:
            expected_sha = compute_heal_receipt_sha384(receipt)
        except (TypeError, ValueError) as exc:
            errors.append(f"canonical serialization failed: {exc}")
        else:
            if actual_sha != expected_sha:
                errors.append("payload_sha384 mismatch (receipt tampered or corrupted)")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "expected_sha384": expected_sha,
        "actual_sha384": actual_sha,
    }


def write_heal_receipt_atomic(receipt_path: Path | str, receipt: dict[str, Any]) -> Path:
    """Atomically write a verified canonical heal parity receipt to disk."""
    check = verify_heal_receipt(receipt)
    if not check["ok"]:
        raise ValueError(f"Refusing to write invalid heal receipt: {'; '.join(check['errors'])}")
    target = Path(receipt_path)
    raw = _canonical_json_bytes(receipt) + b"\n"
    _write_bytes_atomic(target, raw)
    return target


def _dirty_paths_from_snapshot(snapshot: dict[str, Any], authoritative_version: str) -> set[str]:
    """Return all stale/dirty paths present in ``snapshot``."""
    dirty: set[str] = set()
    dirty.update(snapshot.get("pip_debris") or [])
    dirty.update(snapshot.get("shadow_plugin_dirs") or [])
    auth_ver = str(authoritative_version or "").strip()
    dist_entries = list(snapshot.get("dist_entries") or [])
    for item in dist_entries:
        suffix = str(item.get("suffix") or "").lower()
        ver = str(item.get("version") or "")
        path = str(item.get("path") or "")
        if suffix in (".egg-info", ".egg") or (auth_ver and ver != auth_ver):
            dirty.add(path)
    if not auth_ver:
        dist_infos = [d for d in dist_entries if str(d.get("suffix") or "").lower() == ".dist-info"]
        if len(dist_infos) > 1:
            for item in dist_infos:
                dirty.add(str(item.get("path") or ""))
    return {p for p in dirty if p}


def verify_dirty_install_heal_parity(
    *,
    site_packages_dirs: list[Path | str],
    before_snapshot: dict[str, Any],
    after_snapshot: dict[str, Any] | None = None,
    authoritative_version: str = "",
    plugins_dir: Path | str | None = None,
    timestamp_utc: str | None = None,
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    """Verify dirty-install heal convergence and emit a SHA-384 parity receipt."""
    auth_ver = str(
        authoritative_version
        or before_snapshot.get("authoritative_version")
        or ""
    ).strip()

    post = (
        after_snapshot
        if after_snapshot is not None
        else capture_site_packages_snapshot(
            site_packages_dirs,
            authoritative_version=auth_ver,
            plugins_dir=plugins_dir,
        )
    )

    violations: list[dict[str, str]] = []

    def _add_violation(code: str, path: str, detail: str) -> None:
        violations.append({"code": code, "path": path, "detail": detail})

    # 1. Eviction delta between before and after snapshots.
    before_dirty = _dirty_paths_from_snapshot(before_snapshot, auth_ver)
    after_dirty = _dirty_paths_from_snapshot(post, auth_ver)
    evicted_paths = sorted(before_dirty - after_dirty)

    # 2. Fail-closed residual dirty-artifact checks on post-heal snapshot.
    post_dists = list(post.get("dist_entries") or [])
    matching_dist_infos = [
        d
        for d in post_dists
        if str(d.get("suffix") or "").lower() == ".dist-info"
        and (not auth_ver or str(d.get("version") or "") == auth_ver)
    ]

    for item in post_dists:
        suffix = str(item.get("suffix") or "").lower()
        ver = str(item.get("version") or "")
        path = str(item.get("path") or "")
        if suffix == ".egg-info":
            _add_violation(
                "RESIDUAL_STALE_EGG_INFO",
                path,
                f"stale .egg-info retained after heal (version={ver})",
            )
        elif suffix == ".egg":
            _add_violation(
                "RESIDUAL_STALE_EGG",
                path,
                f"stale .egg retained after heal (version={ver})",
            )
        elif suffix == ".dist-info" and auth_ver and ver != auth_ver:
            _add_violation(
                "VERSION_DRIFT",
                path,
                f"expected authoritative version {auth_ver}, found {ver}",
            )
            _add_violation(
                "RESIDUAL_STALE_DIST_INFO",
                path,
                f"stale .dist-info retained after heal (version={ver})",
            )

    if not auth_ver:
        dist_infos = [d for d in post_dists if str(d.get("suffix") or "").lower() == ".dist-info"]
        if len(dist_infos) > 1:
            for item in dist_infos:
                _add_violation(
                    "RESIDUAL_STALE_DIST_INFO",
                    str(item.get("path") or ""),
                    "duplicate .dist-info metadata retained after heal",
                )

    for debris_path in post.get("pip_debris") or []:
        _add_violation(
            "RESIDUAL_PIP_DEBRIS",
            str(debris_path),
            "pip debris directory retained after heal",
        )

    for shadow_path in post.get("shadow_plugin_dirs") or []:
        _add_violation(
            "RESIDUAL_SHADOW_PLUGIN_DIR",
            str(shadow_path),
            "shadow plugin directory retained after heal",
        )

    # 3. Active-package metadata and importable code preservation proof.
    if not matching_dist_infos or not bool(post.get("has_valid_active_metadata")):
        _add_violation(
            "MISSING_ACTIVE_METADATA",
            ",".join(post.get("site_packages_dirs") or []),
            f"valid active fractalpus metadata missing (expected={auth_ver or 'any'})",
        )

    if not bool(post.get("has_valid_active_code")):
        _add_violation(
            "MISSING_ACTIVE_CODE",
            ",".join(post.get("site_packages_dirs") or []),
            "surviving importable fractalpus package code missing or incomplete",
        )

    preserved_active_paths = sorted((post.get("active_paths") or {}).keys())

    # 4. Unrelated third-party package integrity proof (SHA-384 equality).
    pre_tp: dict[str, str] = dict(before_snapshot.get("third_party_paths") or {})
    post_tp: dict[str, str] = dict(post.get("third_party_paths") or {})
    preserved_third_party_paths: list[str] = []
    for tp_path in sorted(pre_tp):
        if tp_path not in post_tp:
            _add_violation(
                "MISSING_THIRD_PARTY_PACKAGE",
                tp_path,
                "third-party package missing after heal",
            )
        elif post_tp[tp_path] != pre_tp[tp_path]:
            _add_violation(
                "CORRUPTED_THIRD_PARTY_PACKAGE",
                tp_path,
                "third-party package SHA-384 digest changed during heal",
            )
        else:
            preserved_third_party_paths.append(tp_path)

    violations_sorted = sorted(
        violations,
        key=lambda v: (v["code"], v["path"], v["detail"]),
    )
    ok = len(violations_sorted) == 0
    converged = ok

    receipt = build_heal_receipt(
        authoritative_version=auth_ver,
        ok=ok,
        converged=converged,
        evicted_paths=evicted_paths,
        preserved_active_paths=preserved_active_paths,
        preserved_third_party_paths=preserved_third_party_paths,
        violations=violations_sorted,
        timestamp_utc=timestamp_utc,
    )

    if receipt_path is not None:
        write_heal_receipt_atomic(receipt_path, receipt)

    return {
        "ok": ok,
        "converged": converged,
        "authoritative_version": auth_ver,
        "violations": violations_sorted,
        "evicted_paths": evicted_paths,
        "preserved_active_paths": preserved_active_paths,
        "preserved_third_party_paths": preserved_third_party_paths,
        "receipt": receipt,
    }


def run_and_verify_dirty_install_heal(
    *,
    repo_root: Path | str,
    site_packages_dirs: list[Path | str],
    plugins_dir: Path | str | None = None,
    authoritative_version: str = "",
    run_doctor_check: bool = False,
    receipt_path: Path | str | None = None,
    timestamp_utc: str | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    remove_fn: Callable[[Path], Any] | None = None,
    move_fn: Callable[[Path, Path], Any] | None = None,
) -> dict[str, Any]:
    """Capture pre-heal snapshot, run ``heal_dirty_install``, and verify parity."""
    resolved_repo = Path(repo_root)
    auth_ver = str(authoritative_version or _read_authoritative_version(resolved_repo)).strip()
    pre_scan = scan_site_packages_conflicts(
        site_packages_dirs=site_packages_dirs,
        authoritative_version=auth_ver,
        plugins_dir=plugins_dir,
    )
    before_snapshot = capture_site_packages_snapshot(
        site_packages_dirs,
        authoritative_version=auth_ver,
        plugins_dir=plugins_dir,
    )
    heal_result = heal_dirty_install(
        repo_root=resolved_repo,
        plugins_dir=plugins_dir,
        site_packages_dirs=site_packages_dirs,
        run_doctor_check=run_doctor_check,
        process_lister=process_lister,
        remove_fn=remove_fn,
        move_fn=move_fn,
    )
    after_snapshot = capture_site_packages_snapshot(
        site_packages_dirs,
        authoritative_version=auth_ver,
        plugins_dir=plugins_dir,
    )
    parity = verify_dirty_install_heal_parity(
        site_packages_dirs=site_packages_dirs,
        before_snapshot=before_snapshot,
        after_snapshot=after_snapshot,
        authoritative_version=auth_ver,
        plugins_dir=plugins_dir,
        timestamp_utc=timestamp_utc,
        receipt_path=receipt_path,
    )
    return {
        **parity,
        "pre_scan": pre_scan,
        "heal_result": heal_result,
    }


__all__ = [
    "SCHEMA_VERSION",
    "build_heal_receipt",
    "capture_site_packages_snapshot",
    "compute_heal_receipt_sha384",
    "run_and_verify_dirty_install_heal",
    "verify_dirty_install_heal_parity",
    "verify_heal_receipt",
    "write_heal_receipt_atomic",
]
