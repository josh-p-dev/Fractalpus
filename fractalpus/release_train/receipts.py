# cli-only-intentional: reason=pre-existing release_train receipts helper re-checked by deferring top-level CLI import in cleanroom_release_cmd.py (#5694) expiry=2027-03-31
"""Auditable JSON receipt persistence for release train runs."""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("github_token", re.compile(r"\b(?:ghp_|github_pat_)[A-Za-z0-9_]{16,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{16,}\b")),
)
_HOST_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows_user_path", re.compile(r"(?i)\b[A-Z]:[\\/]+Users[\\/]+[^\\/\s]+")),
    ("macos_user_path", re.compile(r"/Users/[^/\s]+")),
    ("linux_home_path", re.compile(r"/home/[^/\s]+")),
)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _reject_non_finite(value: Any, *, path: str = "$") -> None:
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise ValueError(f"Non-finite float not allowed at {path}")
    if isinstance(value, dict):
        for k, v in value.items():
            _reject_non_finite(v, path=f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _reject_non_finite(item, path=f"{path}[{idx}]")


def _scan_bucket_a(value: Any, *, allow_local_paths: bool, path: str = "$") -> None:
    if isinstance(value, str):
        for label, pattern in _SECRET_PATTERNS:
            if pattern.search(value):
                raise ValueError(f"Bucket-A violation at {path}: detected {label}")
        if not allow_local_paths:
            for label, pattern in _HOST_PATH_PATTERNS:
                if pattern.search(value):
                    raise ValueError(f"Bucket-A violation at {path}: detected {label}")
    elif isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str):
                _scan_bucket_a(k, allow_local_paths=allow_local_paths, path=f"{path}.<key:{k}>")
            _scan_bucket_a(v, allow_local_paths=allow_local_paths, path=f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_bucket_a(item, allow_local_paths=allow_local_paths, path=f"{path}[{idx}]")


def validate_receipt_payload(
    payload: Any,
    *,
    required_fields: tuple[str, ...] = (),
    allow_local_paths: bool = True,
) -> dict[str, Any]:
    """Fail-closed validation for receipt dictionaries (schema, finiteness, Bucket-A)."""
    if not isinstance(payload, dict):
        raise TypeError("Receipt payload must be a dict")
    _reject_non_finite(payload)
    for field in required_fields:
        if field not in payload:
            raise ValueError(f"Receipt payload missing required field: {field}")
    _scan_bucket_a(payload, allow_local_paths=allow_local_paths)
    return payload


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    validate_receipt_payload(payload, allow_local_paths=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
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
        loaded = json.loads(latest.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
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
        loaded = json.loads(latest.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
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
    if not isinstance(tag, str) or not tag.strip():
        raise ValueError("tag must be a non-empty string")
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


def write_stream_batch_receipt(
    repo_root: Path,
    payload: dict[str, Any],
    *,
    receipt_dir: str = ".ops/release_train",
    prefix: str = "stream_batch",
    require_chain_continuity: bool = False,
) -> Path:
    """Delegate to `stream_batch_receipt.write_stream_batch_receipt` (deferred import)."""
    from fractalpus.release_train.stream_batch_receipt import (
        write_stream_batch_receipt as _write_stream_batch_receipt,
    )

    return _write_stream_batch_receipt(
        repo_root,
        payload,
        receipt_dir=receipt_dir,
        prefix=prefix,
        require_chain_continuity=require_chain_continuity,
    )


def load_latest_stream_batch_receipt(
    repo_root: Path,
    *,
    receipt_dir: str = ".ops/release_train",
) -> dict[str, Any] | None:
    """Delegate to `stream_batch_receipt.load_latest_stream_batch_receipt` (deferred import)."""
    from fractalpus.release_train.stream_batch_receipt import (
        load_latest_stream_batch_receipt as _load_latest_stream_batch_receipt,
    )

    return _load_latest_stream_batch_receipt(repo_root, receipt_dir=receipt_dir)
