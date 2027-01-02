"""Atomic, at-most-once auto-drain cell for ``.ops/bus_inbox/``."""
from __future__ import annotations

import json
import os
import pathlib
import time
from typing import Any

_CORRUPT_DIRNAME = ".corrupt"
_DRAINING_DIRNAME = ".draining"
_DRAINED_DIRNAME = ".drained"


def resolve_inbox_dir(
    *,
    ops_dir: pathlib.Path | str | None = None,
    inbox_dir: pathlib.Path | str | None = None,
) -> pathlib.Path:
    """Resolve the bus inbox directory honoring explicit args and env overrides."""
    if inbox_dir is not None and str(inbox_dir).strip():
        return pathlib.Path(inbox_dir)
    if ops_dir is not None and str(ops_dir).strip():
        return pathlib.Path(ops_dir) / "bus_inbox"
    env_inbox = os.environ.get("FRACTALPUS_BUS_INBOX_DIR", "").strip()
    if env_inbox:
        return pathlib.Path(env_inbox)
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        return pathlib.Path(env_ops) / "bus_inbox"
    return pathlib.Path(".ops") / "bus_inbox"


def _unique_dest(directory: pathlib.Path, filename: str) -> pathlib.Path:
    """Return a collision-free destination path inside ``directory``."""
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    p = pathlib.Path(filename)
    stem = p.stem
    suffix = p.suffix
    idx = 1
    while True:
        alt = directory / f"{stem}_{idx}{suffix}"
        if not alt.exists():
            return alt
        idx += 1


def _quarantine_file(src: pathlib.Path, corrupt_dir: pathlib.Path, original_name: str) -> pathlib.Path:
    """Move a corrupt or non-dict inbox file into ``.corrupt/`` atomically."""
    dest = _unique_dest(corrupt_dir, original_name)
    src.replace(dest)
    return dest


def _extract_recipient(payload: dict[str, Any]) -> str:
    """Extract the target recipient CID from an inbox message dict."""
    for key in ("recipient_cid", "conversation_id", "target_cid", "to"):
        val = str(payload.get(key) or "").strip()
        if val:
            return val
    return ""


def _parse_json_dict(path: pathlib.Path) -> tuple[dict[str, Any] | None, bool]:
    """Read and parse a JSON object file. Returns ``(data, is_corrupt)``."""
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError:
        return None, False
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None, True
    if not isinstance(parsed, dict):
        return None, True
    return parsed, False


def _claim_file(path: pathlib.Path, draining_dir: pathlib.Path) -> pathlib.Path | None:
    """Atomically rename ``path`` into ``draining_dir`` before reading/returning.

    Returns the claimed path, or ``None`` if another concurrent reader claimed it first.
    """
    draining_dir.mkdir(parents=True, exist_ok=True)
    claim_name = f"{path.stem}.{os.getpid()}.{time.time_ns()}.draining"
    claim_path = draining_dir / claim_name
    try:
        path.replace(claim_path)
    except FileNotFoundError:
        return None
    except OSError:
        return None
    return claim_path


def drain_bus_inbox(
    *,
    ops_dir: pathlib.Path | str | None = None,
    inbox_dir: pathlib.Path | str | None = None,
    recipient_cid: str | None = None,
) -> dict[str, Any]:
    """Atomically drain queued JSON message files from ``.ops/bus_inbox/``.

    Guarantees at-most-once delivery across concurrent readers by renaming each
    file to ``.draining/`` before reading and returning it. Corrupt JSON or
    non-dict payloads are quarantined under ``.corrupt/`` without crashing.
    When ``recipient_cid`` is provided, messages addressed to other recipients
    are left untouched in place.
    """
    target_dir = resolve_inbox_dir(ops_dir=ops_dir, inbox_dir=inbox_dir)
    if not target_dir.is_dir():
        return {
            "drained_inbox_count": 0,
            "drained_messages": [],
            "quarantined_count": 0,
            "inbox_dir": str(target_dir),
        }

    clean_recipient = str(recipient_cid or "").strip()
    draining_dir = target_dir / _DRAINING_DIRNAME
    drained_dir = target_dir / _DRAINED_DIRNAME
    corrupt_dir = target_dir / _CORRUPT_DIRNAME

    drained_messages: list[dict[str, Any]] = []
    quarantined_count = 0

    try:
        candidates = sorted(target_dir.glob("*.json"))
    except OSError:
        candidates = []

    for candidate in candidates:
        if not candidate.is_file():
            continue

        if clean_recipient:
            peek_data, peek_corrupt = _parse_json_dict(candidate)
            if not peek_corrupt and peek_data is None:
                continue
            if not peek_corrupt and peek_data is not None:
                msg_recipient = _extract_recipient(peek_data)
                if msg_recipient and msg_recipient != clean_recipient:
                    continue
                if not msg_recipient:
                    continue

        claimed = _claim_file(candidate, draining_dir)
        if claimed is None:
            continue

        data, is_corrupt = _parse_json_dict(claimed)
        if is_corrupt or data is None:
            try:
                _quarantine_file(claimed, corrupt_dir, candidate.name)
                quarantined_count += 1
            except OSError:
                pass
            continue

        if clean_recipient:
            msg_recipient = _extract_recipient(data)
            if msg_recipient != clean_recipient:
                try:
                    claimed.replace(candidate)
                except OSError:
                    pass
                continue

        try:
            dest = _unique_dest(drained_dir, candidate.name)
            claimed.replace(dest)
        except OSError:
            pass

        drained_messages.append(data)

    return {
        "drained_inbox_count": len(drained_messages),
        "drained_messages": drained_messages,
        "quarantined_count": quarantined_count,
        "inbox_dir": str(target_dir),
    }


__all__ = ["drain_bus_inbox", "resolve_inbox_dir"]
