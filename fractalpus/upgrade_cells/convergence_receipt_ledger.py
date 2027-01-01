"""Multi-Repo Atomic Upgrade Convergence Receipt Ledger.

Pure ``fractalpus.*`` and stdlib module (wheel/site-packages safe; zero
``scripts.*`` imports and zero invented history/worker caps).
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "convergence_receipt_ledger.v1"
DEFAULT_LEDGER_RELPATH = Path(".ops") / "upgrade_convergence_ledger.json"
GENESIS_PREV_DIGEST_SHA384 = "0" * 96


def compute_receipt_entry_digest_sha384(entry: dict[str, Any]) -> str:
    """Compute canonical 96-char lowercase hex SHA-384 digest for a receipt entry.

    Excludes ``entry_digest_sha384`` itself so digests can be verified
    deterministically against stamped ledger rows.
    """
    payload = {k: v for k, v in entry.items() if k != "entry_digest_sha384"}
    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha384(serialized).hexdigest()


def normalize_version(version: str) -> str:
    """Strip surrounding whitespace and any leading ``v``/``V`` prefix."""
    text = version.strip()
    if text[:1] in {"v", "V"}:
        text = text[1:].strip()
    return text


def _normalize_optional_version(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = normalize_version(value)
    return normalized if normalized else None


def _normalize_optional_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else None


def atomic_write_json(path: str | Path, payload: Any) -> Path:
    """Atomically write *payload* as UTF-8 JSON to *path*.

    Writes to a sibling temporary file, flushes and ``os.fsync()``s it, closes
    it, and replaces *path* via ``os.replace()``. Cleans up the temporary file
    on any error.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return target


def detect_split_brain(
    receipt: dict[str, Any],
    *,
    require_native_binary: bool = False,
) -> dict[str, Any]:
    """Perform fail-closed split-brain and partial-upgrade detection on *receipt*."""
    raw_target = receipt.get("target_version")
    norm_target = _normalize_optional_version(raw_target)
    repos = receipt.get("repos")
    if not isinstance(repos, list):
        return {
            "split_brain": True,
            "partial_upgrade": False,
            "reasons": ["receipt missing valid repos list"],
            "distinct_wheel_versions": [],
            "distinct_plugin_versions": [],
            "distinct_native_versions": [],
            "distinct_native_shas": [],
        }

    reasons: list[str] = []
    wheel_versions: set[str] = set()
    plugin_versions: set[str] = set()
    native_versions: set[str] = set()
    native_shas: set[str] = set()

    converged_flags: list[bool] = []
    missing_wheel = False
    missing_plugin = False
    missing_native_version = False
    missing_native_sha = False
    mismatch_target = False

    for entry in repos:
        if not isinstance(entry, dict):
            reasons.append("malformed repo entry in receipt")
            converged_flags.append(False)
            continue

        wheel_ver = _normalize_optional_version(entry.get("wheel_version"))
        plugin_ver = _normalize_optional_version(entry.get("plugin_version"))
        native_ver = _normalize_optional_version(entry.get("native_binary_version"))
        native_sha = _normalize_optional_text(entry.get("native_binary_sha256"))

        if wheel_ver is None:
            missing_wheel = True
        else:
            wheel_versions.add(wheel_ver)

        if plugin_ver is None:
            missing_plugin = True
        else:
            plugin_versions.add(plugin_ver)

        if native_ver is None:
            missing_native_version = True
        else:
            native_versions.add(native_ver)

        if native_sha is None:
            missing_native_sha = True
        else:
            native_shas.add(native_sha)

        entry_target = _normalize_optional_version(entry.get("target_version")) or norm_target
        if entry_target is not None and (
            (wheel_ver is not None and wheel_ver != entry_target)
            or (plugin_ver is not None and plugin_ver != entry_target)
        ):
            mismatch_target = True

        converged = entry.get("converged")
        if converged is None:
            converged = bool(entry.get("ok", False))
        converged_flags.append(bool(converged))

    if len(wheel_versions) > 1:
        reasons.append(
            f"multiple wheel versions detected: {sorted(wheel_versions)}"
        )
    if len(plugin_versions) > 1:
        reasons.append(
            f"multiple plugin versions detected: {sorted(plugin_versions)}"
        )
    if len(native_versions) > 1:
        reasons.append(
            f"multiple native binary versions detected: {sorted(native_versions)}"
        )
    if len(native_shas) > 1:
        reasons.append(
            f"multiple native binary sha256 hashes detected: {sorted(native_shas)}"
        )
    if missing_wheel:
        reasons.append("missing wheel_version in one or more repos")
    if missing_plugin:
        reasons.append("missing plugin_version in one or more repos")
    if require_native_binary and missing_native_version:
        reasons.append("missing native_binary_version in one or more repos")
    if require_native_binary and missing_native_sha:
        reasons.append("missing native_binary_sha256 in one or more repos")
    if mismatch_target:
        reasons.append(f"repo version mismatch against target {norm_target}")

    partial_upgrade = (
        len(converged_flags) >= 2
        and any(converged_flags)
        and not all(converged_flags)
    )

    return {
        "split_brain": len(reasons) > 0,
        "partial_upgrade": partial_upgrade,
        "reasons": reasons,
        "distinct_wheel_versions": sorted(wheel_versions),
        "distinct_plugin_versions": sorted(plugin_versions),
        "distinct_native_versions": sorted(native_versions),
        "distinct_native_shas": sorted(native_shas),
    }


def build_convergence_receipt(
    target_version: str,
    repos: Sequence[dict[str, Any]],
    *,
    native_binary_version: str | None = None,
    native_binary_sha256: str | None = None,
    require_native_binary: bool = False,
    receipt_id: str | None = None,
) -> dict[str, Any]:
    """Build a canonical multi-repo upgrade convergence receipt."""
    norm_target = normalize_version(str(target_version))
    now_iso = datetime.now(timezone.utc).isoformat()
    resolved_id = receipt_id or uuid.uuid4().hex

    canonical_repos: list[dict[str, Any]] = []
    for entry in repos:
        entry_target = _normalize_optional_version(entry.get("target_version")) or norm_target
        entry_native_ver = entry.get("native_binary_version")
        if entry_native_ver is None:
            entry_native_ver = native_binary_version
        entry_native_sha = entry.get("native_binary_sha256")
        if entry_native_sha is None:
            entry_native_sha = native_binary_sha256

        converged = entry.get("converged")
        if converged is None:
            converged = bool(entry.get("ok", False))

        raw_errors = entry.get("errors", [])
        errors = [str(item) for item in raw_errors] if isinstance(raw_errors, list) else [str(raw_errors)]

        canonical_repos.append(
            {
                "repo": str(entry.get("repo", "")),
                "target_version": entry_target,
                "wheel_version": _normalize_optional_version(entry.get("wheel_version")),
                "plugin_version": _normalize_optional_version(entry.get("plugin_version")),
                "native_binary_version": _normalize_optional_version(entry_native_ver),
                "native_binary_sha256": _normalize_optional_text(entry_native_sha),
                "converged": bool(converged),
                "errors": errors,
                "recorded_at": str(entry.get("recorded_at") or now_iso),
            }
        )

    fleet_size = len(canonical_repos)
    converged_count = sum(1 for item in canonical_repos if item["converged"])
    drifted_count = fleet_size - converged_count

    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "receipt_id": resolved_id,
        "target_version": norm_target,
        "checked_at": now_iso,
        "fleet_size": fleet_size,
        "converged_count": converged_count,
        "drifted_count": drifted_count,
        "repos": canonical_repos,
    }
    sb = detect_split_brain(receipt, require_native_binary=require_native_binary)
    receipt["split_brain_detected"] = sb["split_brain"]
    receipt["split_brain_reasons"] = sb["reasons"]
    receipt["partial_upgrade"] = sb["partial_upgrade"]
    receipt["ok"] = drifted_count == 0 and not sb["split_brain"]
    return receipt


def load_convergence_ledger(ledger_path: str | Path) -> dict[str, Any]:
    """Load and validate an existing convergence receipt ledger from *ledger_path*."""
    path = Path(ledger_path)
    if not path.exists():
        return {
            "ok": False,
            "exists": False,
            "schema_version": SCHEMA_VERSION,
            "latest": None,
            "history": [],
            "error": f"ledger file does not exist: {path}",
        }
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "ok": False,
            "exists": True,
            "schema_version": SCHEMA_VERSION,
            "latest": None,
            "history": [],
            "error": f"failed to read ledger {path}: {exc}",
        }
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "exists": True,
            "schema_version": SCHEMA_VERSION,
            "latest": None,
            "history": [],
            "error": f"malformed JSON in ledger {path}: {exc}",
        }
    if not isinstance(parsed, dict):
        return {
            "ok": False,
            "exists": True,
            "schema_version": SCHEMA_VERSION,
            "latest": None,
            "history": [],
            "error": f"expected JSON object in ledger {path}",
        }
    latest = parsed.get("latest")
    history = parsed.get("history")
    if latest is not None and not isinstance(latest, dict):
        return {
            "ok": False,
            "exists": True,
            "schema_version": SCHEMA_VERSION,
            "latest": None,
            "history": [],
            "error": f"invalid latest receipt in ledger {path}: expected object or null",
        }
    if not isinstance(history, list) or not all(isinstance(item, dict) for item in history):
        return {
            "ok": False,
            "exists": True,
            "schema_version": SCHEMA_VERSION,
            "latest": None,
            "history": [],
            "error": f"invalid history in ledger {path}: expected list of objects",
        }
    return {
        "ok": True,
        "exists": True,
        "schema_version": str(parsed.get("schema_version") or SCHEMA_VERSION),
        "latest": latest,
        "history": history,
        "error": None,
    }


def append_convergence_receipt(
    ledger_path: str | Path,
    receipt: dict[str, Any],
) -> dict[str, Any]:
    """Append *receipt* to the ledger at *ledger_path* and write atomically.

    Fails closed by raising ``ValueError`` if an existing ledger file is
    malformed or fails schema validation.
    """
    path = Path(ledger_path)
    history: list[dict[str, Any]] = []
    if path.exists():
        loaded = load_convergence_ledger(path)
        if not loaded["ok"]:
            raise ValueError(loaded["error"] or f"invalid convergence ledger: {path}")
        history = list(loaded["history"])

    entry = dict(receipt)
    if not history:
        chain_epoch = 1
        prev_digest_sha384 = GENESIS_PREV_DIGEST_SHA384
    else:
        prev_entry = history[-1]
        prev_epoch = prev_entry.get("chain_epoch")
        if isinstance(prev_epoch, int) and not isinstance(prev_epoch, bool) and prev_epoch >= 1:
            chain_epoch = prev_epoch + 1
        else:
            chain_epoch = len(history) + 1
        prev_digest = prev_entry.get("entry_digest_sha384")
        if isinstance(prev_digest, str) and len(prev_digest) == 96:
            prev_digest_sha384 = prev_digest
        else:
            prev_digest_sha384 = compute_receipt_entry_digest_sha384(prev_entry)

    entry["chain_epoch"] = chain_epoch
    entry["prev_digest_sha384"] = prev_digest_sha384
    entry["entry_digest_sha384"] = compute_receipt_entry_digest_sha384(entry)

    history.append(entry)
    ledger: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "latest": entry,
        "history": history,
    }
    atomic_write_json(path, ledger)
    return ledger


def check_convergence_receipt_health(
    ledger_path: str | Path,
    *,
    expected_version: str | None = None,
    require_native_binary: bool = False,
) -> dict[str, Any]:
    """Read the latest receipt from *ledger_path* and return fail-closed health status."""
    loaded = load_convergence_ledger(ledger_path)
    if not loaded["ok"]:
        return {
            "ok": False,
            "split_brain": False,
            "partial_upgrade": False,
            "stale_or_missing": True,
            "reasons": [loaded["error"] or "ledger unavailable"],
            "target_version": None,
            "latest_receipt_id": None,
        }

    latest = loaded.get("latest")
    if not isinstance(latest, dict):
        return {
            "ok": False,
            "split_brain": False,
            "partial_upgrade": False,
            "stale_or_missing": True,
            "reasons": ["ledger contains no latest receipt"],
            "target_version": None,
            "latest_receipt_id": None,
        }

    sb = detect_split_brain(latest, require_native_binary=require_native_binary)
    reasons = list(sb["reasons"])
    target_version = _normalize_optional_version(latest.get("target_version"))
    stale_or_missing = False

    if expected_version is not None:
        norm_expected = normalize_version(expected_version)
        if target_version != norm_expected:
            stale_or_missing = True
            reasons.append(
                f"latest receipt target_version {target_version!r} does not match expected {norm_expected!r}"
            )

    drifted_count = latest.get("drifted_count", 0)
    receipt_ok = bool(latest.get("ok", False))
    if not receipt_ok and not reasons:
        reasons.append(f"latest receipt marked ok=False (drifted_count={drifted_count})")

    ok = receipt_ok and not sb["split_brain"] and not stale_or_missing
    return {
        "ok": ok,
        "split_brain": sb["split_brain"],
        "partial_upgrade": sb["partial_upgrade"],
        "stale_or_missing": stale_or_missing,
        "reasons": reasons,
        "target_version": target_version,
        "latest_receipt_id": latest.get("receipt_id"),
    }


def verify_convergence_ledger_chain(
    ledger_path: str | Path,
    expected_entry_count: int | None = None,
) -> dict[str, Any]:
    """Verify the full append-only SHA-384 hash chain of *ledger_path*."""
    from fractalpus.upgrade_cells.convergence_ledger_chain_verifier import (
        verify_convergence_ledger_chain as _verify_chain,
    )

    return _verify_chain(ledger_path, expected_entry_count=expected_entry_count)


__all__ = [
    "DEFAULT_LEDGER_RELPATH",
    "GENESIS_PREV_DIGEST_SHA384",
    "SCHEMA_VERSION",
    "append_convergence_receipt",
    "atomic_write_json",
    "build_convergence_receipt",
    "check_convergence_receipt_health",
    "compute_receipt_entry_digest_sha384",
    "detect_split_brain",
    "load_convergence_ledger",
    "normalize_version",
    "verify_convergence_ledger_chain",
]
