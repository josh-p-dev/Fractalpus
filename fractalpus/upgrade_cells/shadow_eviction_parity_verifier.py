"""Shadowed-binary and duplicate-shim eviction parity verifier.

Verifies stale shadow plugin directory eviction, disguised native binary
eviction, and duplicate-shim hygiene against
``fractalpus.upgrade_cells.shadow_eviction``. Produces deterministic
``SHA-384`` parity receipts with fail-closed tamper detection.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.shadow_eviction import (
    detect_disguised_native_binaries,
    evict_shadow_plugin_dirs_resilient,
    is_shadow_eviction_converged,
)

PARITY_RECEIPT_SCHEMA_VERSION: str = "1.0"
DEFAULT_SHIM_NAMES: tuple[str, ...] = (
    "fractalpus",
    "fractalpus.exe",
    "fractalpus.cmd",
    "fractalpus.bat",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def compute_file_sha384(path: Path) -> str:
    """Return the hex ``SHA-384`` digest of *path* (fails closed if missing)."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"canonical file missing: {target}")
    digest = hashlib.sha384()
    with target.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def compute_tree_sha384(root: Path) -> str:
    """Return a deterministic ``SHA-384`` digest over a file or directory tree.

    Raises ``FileNotFoundError`` if *root* does not exist.
    """
    target = Path(root)
    if not target.exists():
        raise FileNotFoundError(f"canonical path missing: {target}")
    if target.is_file():
        return compute_file_sha384(target)
    if not target.is_dir():
        raise FileNotFoundError(f"canonical path is not a file or directory: {target}")

    digest = hashlib.sha384()
    files = sorted(
        (p for p in target.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(target).as_posix(),
    )
    for fpath in files:
        rel = fpath.relative_to(target).as_posix().encode("utf-8")
        file_hash = compute_file_sha384(fpath).encode("ascii")
        digest.update(rel)
        digest.update(b"\x00")
        digest.update(file_hash)
        digest.update(b"\n")
    return digest.hexdigest()


def compute_receipt_digest(receipt: dict[str, Any]) -> str:
    """Compute the deterministic ``SHA-384`` digest of a parity receipt."""
    body = {k: v for k, v in receipt.items() if k != "receipt_sha384"}
    return hashlib.sha384(_canonical_json_bytes(body)).hexdigest()


def verify_parity_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    """Fail-closed verifier for a ``SHA-384`` shadow eviction parity receipt."""
    violations: list[str] = []
    if not isinstance(receipt, dict):
        return {"ok": False, "violations": ["receipt_not_a_dict"]}

    if receipt.get("schema_version") != PARITY_RECEIPT_SCHEMA_VERSION:
        violations.append("invalid_schema_version")

    required_keys = (
        "verified_utc",
        "ok",
        "dry_run",
        "canonical_plugin_sha384_before",
        "canonical_plugin_sha384_after",
        "converged",
        "remaining_shadows",
        "duplicate_shims",
        "disguised_natives",
        "violations",
        "receipt_sha384",
    )
    for key in required_keys:
        if key not in receipt:
            violations.append(f"missing_field:{key}")

    recorded = receipt.get("receipt_sha384")
    if not isinstance(recorded, str) or len(recorded) != 96:
        violations.append("invalid_receipt_sha384_format")
    else:
        expected = compute_receipt_digest(receipt)
        if recorded != expected:
            violations.append("receipt_sha384_mismatch")

    return {
        "ok": len(violations) == 0,
        "violations": violations,
    }


def detect_duplicate_shims(
    search_dirs: Sequence[Path | str] | None,
    *,
    shim_names: Sequence[str] = DEFAULT_SHIM_NAMES,
) -> dict[str, Any]:
    """Detect duplicate shims with the same name across *search_dirs*."""
    if not search_dirs:
        return {"ok": True, "duplicates": {}, "found": {}}

    found: dict[str, list[str]] = {}
    seen_dirs: set[str] = set()
    for raw_dir in search_dirs:
        if not raw_dir:
            continue
        directory = Path(raw_dir)
        norm_dir = str(directory.resolve()) if directory.exists() else str(directory)
        norm_key = norm_dir.lower()
        if norm_key in seen_dirs:
            continue
        seen_dirs.add(norm_key)
        if not directory.is_dir():
            continue
        for name in shim_names:
            candidate = directory / name
            if candidate.is_file():
                found.setdefault(name.lower(), []).append(str(candidate))

    duplicates = {
        name: paths for name, paths in found.items() if len(paths) > 1
    }
    return {
        "ok": len(duplicates) == 0,
        "duplicates": duplicates,
        "found": found,
    }


def verify_shadow_eviction_parity(
    plugins_dir: Path | str,
    *,
    canonical_binary: Path | str | None = None,
    search_dirs: Sequence[Path | str] | None = None,
    dry_run: bool = False,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
    retry_queue_path: Path | None = None,
    move_fn: Callable[[Path, Path], Any] | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
    version_runner: Callable[[Path], str] | None = None,
    probe_version: bool = False,
    shim_names: Sequence[str] = DEFAULT_SHIM_NAMES,
) -> dict[str, Any]:
    """Verify shadow eviction convergence and canonical binary/plugin identity.

    Fail-closed on:
    - missing or mutated canonical ``plugins_dir / 'fractalpus'``
    - missing or mutated ``canonical_binary`` (when provided)
    - residual shadow plugin directories or unconverged retry state (live mode)
    - duplicate shims across ``search_dirs``
    - disguised native binaries under wrapper names in ``search_dirs``
    """
    plugins_path = Path(plugins_dir)
    live_dir = plugins_path / "fractalpus"
    violations: list[str] = []

    plugin_before: str | None = None
    try:
        plugin_before = compute_tree_sha384(live_dir)
    except FileNotFoundError:
        violations.append("canonical_plugin_missing_before")

    binary_before: str | None = None
    binary_path = Path(canonical_binary) if canonical_binary is not None else None
    if binary_path is not None:
        try:
            binary_before = compute_file_sha384(binary_path)
        except FileNotFoundError:
            violations.append("canonical_binary_missing_before")

    eviction_result = evict_shadow_plugin_dirs_resilient(
        plugins_path,
        dry_run=dry_run,
        max_attempts=max_attempts,
        retry_delay_s=retry_delay_s,
        retry_queue_path=retry_queue_path,
        move_fn=move_fn,
        process_lister=process_lister,
        process_killer=process_killer,
    )

    if not eviction_result.get("ok", False):
        violations.append("eviction_failed")
    if eviction_result.get("deferred"):
        violations.append("eviction_deferred")

    convergence = is_shadow_eviction_converged(
        plugins_path,
        retry_queue_path=retry_queue_path,
    )
    remaining_shadows = list(convergence.get("remaining") or [])
    converged = bool(convergence.get("converged", False))
    if not dry_run and not converged:
        violations.append("shadow_eviction_not_converged")
    if not dry_run and convergence.get("retry_queue_exists"):
        violations.append("retry_queue_residual")

    plugin_after: str | None = None
    if plugin_before is not None:
        try:
            plugin_after = compute_tree_sha384(live_dir)
        except FileNotFoundError:
            violations.append("canonical_plugin_missing_after")
        else:
            if plugin_after != plugin_before:
                violations.append("canonical_plugin_sha384_mutated")

    binary_after: str | None = None
    if binary_path is not None and binary_before is not None:
        try:
            binary_after = compute_file_sha384(binary_path)
        except FileNotFoundError:
            violations.append("canonical_binary_missing_after")
        else:
            if binary_after != binary_before:
                violations.append("canonical_binary_sha384_mutated")

    shim_report = detect_duplicate_shims(search_dirs, shim_names=shim_names)
    if not shim_report["ok"]:
        violations.append("duplicate_shims_detected")

    disguised_natives: list[dict[str, Any]] = []
    if search_dirs:
        disguised_natives = detect_disguised_native_binaries(
            search_dirs,
            probe_version=probe_version,
            version_runner=version_runner,
        )
        if disguised_natives:
            violations.append("disguised_native_binaries_detected")

    receipt: dict[str, Any] = {
        "schema_version": PARITY_RECEIPT_SCHEMA_VERSION,
        "verified_utc": _utc_now_iso(),
        "ok": len(violations) == 0,
        "dry_run": bool(dry_run),
        "plugins_dir": str(plugins_path),
        "canonical_plugin_sha384_before": plugin_before,
        "canonical_plugin_sha384_after": plugin_after,
        "canonical_binary_sha384_before": binary_before,
        "canonical_binary_sha384_after": binary_after,
        "converged": converged,
        "remaining_shadows": remaining_shadows,
        "evicted_count": len(eviction_result.get("evicted") or []),
        "planned_count": len(eviction_result.get("planned") or []),
        "deferred_count": len(eviction_result.get("deferred") or []),
        "duplicate_shims": shim_report["duplicates"],
        "disguised_natives": [item["path"] for item in disguised_natives],
        "violations": violations,
    }
    receipt["receipt_sha384"] = compute_receipt_digest(receipt)
    return receipt
