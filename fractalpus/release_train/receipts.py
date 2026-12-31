# cli-only-intentional: reason=pre-existing release_train receipts helper re-checked by deferring top-level CLI import in cleanroom_release_cmd.py (#5694) expiry=2027-03-31
"""Auditable JSON receipt persistence for release train runs."""

from __future__ import annotations

import datetime
import json
import os
import tempfile
from pathlib import Path
from typing import Any


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_receipt(
    repo_root: Path,
    payload: dict[str, Any],
    *,
    receipt_dir: str = ".ops/release_train",
    prefix: str = "release_train",
) -> Path:
    """Write a timestamped JSON receipt and update `latest.json` atomically."""
    out_dir = Path(repo_root) / receipt_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    receipt_path = out_dir / f"{prefix}_{ts}.json"
    _atomic_write_json(receipt_path, payload)
    _atomic_write_json(out_dir / "latest.json", payload)
    return receipt_path


def load_latest_receipt(
    repo_root: Path,
    *,
    receipt_dir: str = ".ops/release_train",
) -> dict[str, Any] | None:
    """Load `latest.json` from *receipt_dir*, returning None if missing/invalid."""
    latest = Path(repo_root) / receipt_dir / "latest.json"
    if not latest.is_file():
        return None
    try:
        loaded = json.loads(latest.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def write_behavioral_delta_receipt(
    repo_root: Path,
    payload: dict[str, Any],
    *,
    receipt_dir: str = ".ops/release_train",
    prefix: str = "behavioral_delta",
) -> Path:
    """Write a timestamped behavioral-delta receipt and update `behavioral_delta_latest.json`."""
    out_dir = Path(repo_root) / receipt_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    receipt_path = out_dir / f"{prefix}_{ts}.json"
    _atomic_write_json(receipt_path, payload)
    _atomic_write_json(out_dir / "behavioral_delta_latest.json", payload)
    return receipt_path


def load_latest_behavioral_delta_receipt(
    repo_root: Path,
    *,
    receipt_dir: str = ".ops/release_train",
) -> dict[str, Any] | None:
    """Load `behavioral_delta_latest.json` from *receipt_dir*, or None if missing/invalid."""
    latest = Path(repo_root) / receipt_dir / "behavioral_delta_latest.json"
    if not latest.is_file():
        return None
    try:
        loaded = json.loads(latest.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def write_latest_notification(
    repo_root: Path,
    payload: dict[str, Any],
    *,
    relative_path: str = ".ops/release_train_latest.json",
) -> Path:
    """Atomically write the local auto-upgrade notification receipt."""
    target = Path(repo_root) / relative_path
    _atomic_write_json(target, payload)
    return target


def record_clean_micro_release(
    repo_root: Path,
    *,
    tag: str,
    rolled_back: bool = False,
    verified: bool = True,
    state_relative_path: str = ".ops/release_train_state.json",
) -> dict[str, Any]:
    """Monotonically update `clean_micro_releases` in `.ops/release_train_state.json`."""
    state_path = Path(repo_root) / state_relative_path
    existing: dict[str, Any] = {}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError, ValueError):
            existing = {}

    prev_clean = existing.get("clean_micro_releases", 0)
    if not isinstance(prev_clean, int) or isinstance(prev_clean, bool):
        prev_clean = 0
    prev_rollbacks = existing.get("rollbacks", 0)
    if not isinstance(prev_rollbacks, int) or isinstance(prev_rollbacks, bool):
        prev_rollbacks = 0

    recorded_tags = existing.get("recorded_tags", [])
    if not isinstance(recorded_tags, list):
        recorded_tags = []

    already_recorded = tag in recorded_tags
    clean_count = prev_clean
    rollbacks_count = prev_rollbacks
    if rolled_back:
        rollbacks_count += 1
    elif verified and not already_recorded:
        clean_count += 1
        recorded_tags = [*recorded_tags, tag]

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    updated: dict[str, Any] = {
        **existing,
        "clean_micro_releases": clean_count,
        "rollbacks": rollbacks_count,
        "last_tag": tag,
        "last_verified": bool(verified),
        "last_release_timestamp": now_iso,
        "recorded_tags": recorded_tags,
    }
    _atomic_write_json(state_path, updated)
    return updated
