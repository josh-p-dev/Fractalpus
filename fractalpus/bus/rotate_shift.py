"""Atomic shift rotation with single-snapshot handoffs and rollback."""
from __future__ import annotations

import datetime as _dt
import json
import os
import pathlib
import tempfile
from typing import Any

from fractalpus.consolidation.rotation_hydration_verifier import (
    RotationHydrationError,
    verify_rotation_hydration,
)

TERMINAL_CHILD_STATUSES = frozenset({"archived", "retired", "closed"})
_PROTECTED_NEW_CARD_KEYS = frozenset({"conversation_id", "rotated_from"})
FORWARDING_ALIASES_FILENAME = "forwarding_aliases.json"


def register_forwarding_alias(
    shifts_dir: pathlib.Path | str,
    old_cid: str,
    new_cid: str,
) -> dict[str, Any]:
    """Delegate to ``fractalpus.bus.directory.register_forwarding_alias`` lazily."""
    from fractalpus.bus.directory import register_forwarding_alias as _impl

    return _impl(shifts_dir, old_cid, new_cid)


def _validate_cid(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a non-empty string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{label} must be a non-empty string")
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise ValueError(f"{label} must not contain path-traversal characters")
    return cleaned


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _atomic_write_json(path: pathlib.Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _load_json_dict(path: pathlib.Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _iter_shift_card_paths(shifts_path: pathlib.Path) -> list[pathlib.Path]:
    if not shifts_path.exists() or not shifts_path.is_dir():
        return []
    return sorted(
        p
        for p in shifts_path.iterdir()
        if p.is_file()
        and p.name.endswith(".json")
        and p.name != "DONE.json"
        and not p.name.startswith(".")
        and not p.name.lower().endswith((".staleness", ".staleness.json"))
    )


def _find_card_by_cid(
    shifts_path: pathlib.Path, cid: str
) -> tuple[pathlib.Path, dict[str, Any]] | None:
    for path in _iter_shift_card_paths(shifts_path):
        card = _load_json_dict(path)
        if card is None:
            continue
        if card.get("conversation_id") == cid or path.stem == cid:
            return path, card
    return None


def _is_live_child(card: dict[str, Any], old_cid: str) -> bool:
    if card.get("parent_conversation_id") != old_cid:
        return False
    if card.get("archived") is True:
        return False
    status = str(card.get("status", "")).lower()
    return status not in TERMINAL_CHILD_STATUSES


def build_shift_handoff_snapshot(
    *,
    old_cid: str,
    new_cid: str,
    old_card: dict[str, Any],
    handoff_capsule: dict[str, Any],
    rebound_children: list[str],
    rotated_utc: str | None = None,
) -> dict[str, Any]:
    """Build the single canonical handoff snapshot shared by JSON and Markdown."""
    return {
        "schema_version": "1.0",
        "old_cid": old_cid,
        "new_cid": new_cid,
        "role": str(old_card.get("role", "")),
        "level": str(old_card.get("level", "")),
        "slot": str(old_card.get("slot", "")),
        "goal_mode": old_card.get("goal_mode"),
        "handoff_capsule": handoff_capsule,
        "rebound_children": sorted(rebound_children),
        "rotated_utc": rotated_utc or _utc_now_iso(),
    }


def render_shift_handoff_markdown(snapshot: dict[str, Any]) -> str:
    """Render ``SHIFT_HANDOFF.md`` strictly from ``snapshot``."""
    rebound = snapshot.get("rebound_children") or []
    rebound_lines = (
        "\n".join(f"- `{cid}`" for cid in rebound) if rebound else "- _(none)_"
    )
    capsule = snapshot.get("handoff_capsule") or {}
    capsule_json = json.dumps(capsule, indent=2, sort_keys=True)
    return (
        f"# Shift Handoff\n\n"
        f"- **Schema Version:** `{snapshot.get('schema_version', '')}`\n"
        f"- **Old CID:** `{snapshot.get('old_cid', '')}`\n"
        f"- **New CID:** `{snapshot.get('new_cid', '')}`\n"
        f"- **Role:** `{snapshot.get('role', '')}`\n"
        f"- **Level:** `{snapshot.get('level', '')}`\n"
        f"- **Slot:** `{snapshot.get('slot', '')}`\n"
        f"- **Goal Mode:** `{snapshot.get('goal_mode')}`\n"
        f"- **Rotated UTC:** `{snapshot.get('rotated_utc', '')}`\n\n"
        f"## Rebound Children\n\n{rebound_lines}\n\n"
        f"## Handoff Capsule\n\n```json\n{capsule_json}\n```\n"
    )


def _restore_backups(
    backups: dict[pathlib.Path, bytes | None],
) -> list[tuple[pathlib.Path, Exception]]:
    errors: list[tuple[pathlib.Path, Exception]] = []
    for path, previous in backups.items():
        try:
            if previous is None:
                if path.exists():
                    path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(
                    dir=str(path.parent),
                    prefix=f".{path.name}.rollback.",
                    suffix=".tmp",
                )
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(previous)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(tmp_name, path)
                except BaseException:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
                    raise
        except Exception as exc:  # noqa: BLE001 - best-effort rollback must restore all remaining files
            errors.append((path, exc))
    return errors


def rotate_shift(
    shifts_dir: pathlib.Path | str,
    old_cid: str,
    new_cid: str,
    *,
    handoff_capsule: dict[str, Any] | None = None,
    prewarm_handoff: dict[str, Any] | None = None,
    handoff_dir: pathlib.Path | str | None = None,
    new_card_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically rotate ``old_cid`` to ``new_cid`` inside ``shifts_dir``.

    Preserves ``goal_mode``, injects ``handoff_capsule`` into the new card,
    rebinds live child ``parent_conversation_id`` references, writes
    ``SHIFT_HANDOFF.json`` and ``SHIFT_HANDOFF.md`` from one snapshot dict,
    and registers a forwarding alias in ``fractalpus/bus/directory.py``.
    On any exception, all modified and newly created files are rolled back.
    """
    old_cid = _validate_cid(old_cid, "old_cid")
    new_cid = _validate_cid(new_cid, "new_cid")
    if old_cid == new_cid:
        raise ValueError("old_cid and new_cid must differ")
    if handoff_capsule is not None and not isinstance(handoff_capsule, dict):
        raise TypeError("handoff_capsule must be a dict or None")
    if new_card_overrides is not None and not isinstance(new_card_overrides, dict):
        raise TypeError("new_card_overrides must be a dict or None")

    shifts_path = pathlib.Path(shifts_dir)
    found = _find_card_by_cid(shifts_path, old_cid)
    if found is None:
        raise FileNotFoundError(f"Shift card not found for old_cid={old_cid!r}")
    old_card_path, old_card = found

    out_dir = pathlib.Path(handoff_dir) if handoff_dir is not None else shifts_path
    new_card_path = shifts_path / f"{new_cid}.json"
    if new_card_path.exists():
        raise FileExistsError(
            f"Shift card already exists for new_cid={new_cid!r}: {new_card_path}"
        )
    handoff_json_path = out_dir / "SHIFT_HANDOFF.json"
    handoff_md_path = out_dir / "SHIFT_HANDOFF.md"
    alias_path = shifts_path / FORWARDING_ALIASES_FILENAME

    live_children: list[tuple[pathlib.Path, dict[str, Any]]] = []
    for path in _iter_shift_card_paths(shifts_path):
        if path == old_card_path or path == new_card_path:
            continue
        card = _load_json_dict(path)
        if card is not None and _is_live_child(card, old_cid):
            live_children.append((path, card))

    capsule = dict(handoff_capsule) if handoff_capsule is not None else {}
    rebound_cids = [
        str(card.get("conversation_id") or path.stem) for path, card in live_children
    ]
    snapshot = build_shift_handoff_snapshot(
        old_cid=old_cid,
        new_cid=new_cid,
        old_card=old_card,
        handoff_capsule=capsule,
        rebound_children=rebound_cids,
    )
    handoff_md = render_shift_handoff_markdown(snapshot)

    touched_paths = [
        old_card_path,
        new_card_path,
        handoff_json_path,
        handoff_md_path,
        alias_path,
        *(path for path, _ in live_children),
    ]
    backups: dict[pathlib.Path, bytes | None] = {}
    for path in touched_paths:
        if path not in backups:
            backups[path] = path.read_bytes() if path.exists() else None

    try:
        updated_old = dict(old_card)
        updated_old["status"] = "rotated"
        updated_old["rotated_to"] = new_cid
        updated_old["rotated_utc"] = snapshot["rotated_utc"]

        new_card: dict[str, Any] = {
            "conversation_id": new_cid,
            "parent_conversation_id": old_card.get("parent_conversation_id"),
            "role": old_card.get("role"),
            "level": old_card.get("level"),
            "slot": old_card.get("slot"),
            "status": "active",
            "rotated_from": old_cid,
            "rotated_utc": snapshot["rotated_utc"],
            "handoff_capsule": capsule,
        }
        if "goal_mode" in old_card:
            new_card["goal_mode"] = old_card["goal_mode"]
        if new_card_overrides:
            for key, val in new_card_overrides.items():
                if key not in _PROTECTED_NEW_CARD_KEYS:
                    new_card[key] = val

        _atomic_write_json(old_card_path, updated_old)
        _atomic_write_json(new_card_path, new_card)

        for child_path, child_card in live_children:
            updated_child = dict(child_card)
            updated_child["parent_conversation_id"] = new_cid
            _atomic_write_json(child_path, updated_child)

        _atomic_write_json(handoff_json_path, snapshot)
        _atomic_write_text(handoff_md_path, handoff_md)
        hydration_source = prewarm_handoff if prewarm_handoff is not None else capsule
        hydration_receipt = verify_rotation_hydration(
            hydration_source,
            snapshot,
            rotated_card=new_card,
            old_cid=old_cid,
            new_cid=new_cid,
        )
        if not hydration_receipt.passed:
            raise RotationHydrationError(hydration_receipt)
        alias_result = register_forwarding_alias(shifts_path, old_cid, new_cid)
    except BaseException as exc:
        rollback_errors = _restore_backups(backups)
        if rollback_errors and hasattr(exc, "add_note"):
            details = "; ".join(f"{path}: {err}" for path, err in rollback_errors)
            exc.add_note(f"rollback errors during rotate_shift: {details}")
        raise

    return {
        "ok": True,
        "old_cid": old_cid,
        "new_cid": new_cid,
        "new_card_path": str(new_card_path),
        "handoff_json_path": str(handoff_json_path),
        "handoff_md_path": str(handoff_md_path),
        "rebound_children": snapshot["rebound_children"],
        "alias": alias_result,
        "snapshot": snapshot,
        "hydration_receipt": hydration_receipt.to_dict(),
    }


__all__ = [
    "build_shift_handoff_snapshot",
    "render_shift_handoff_markdown",
    "rotate_shift",
]
