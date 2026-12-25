"""Shift-card, sniper context, velocity tier, CoS role, and compaction helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ._context import _extract_caller_id, _get_pcp_engine
from ._paths import _strip_extended_length_prefix


_UNSET = object()


def _resolve_shift_card_dict(payload: dict[str, Any], ws_root: Path | None) -> dict[str, Any] | None:
    """Resolve the caller's shift card dictionary via `pcp_engine.resolve_shift_card`."""
    conv_id = _extract_caller_id(payload)
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None
    if not conv_id and art_path is None:
        return None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else (str(ws_root) if ws_root else None)
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    try:
        result = _get_pcp_engine().resolve_shift_card(
            conversation_id=conv_id,
            artifact_dir=art_path,
            cwd=cwd,
            workspace_paths=ws_paths,
        )
        card = result[0] if isinstance(result, tuple) and result else result
        return card if isinstance(card, dict) else None
    except Exception:
        return None


def _resolve_sniper_context(
    payload: dict[str, Any],
    ws_root: Path | None,
    *,
    card: Any = _UNSET,
) -> tuple[bool, list[str]]:
    """Return `(is_sniper, sniper_files)` from payload and/or shift card.

    Recognizes explicit `sniper: true` as well as `role == "sniper"` (or
    `composable_role == "sniper"`, case-insensitive). An explicit
    `payload["sniper"] is False` override always disables sniper mode.
    """
    if payload.get("sniper") is False:
        return False, []
    if card is _UNSET:
        card = _resolve_shift_card_dict(payload, ws_root)
    payload_role = str(payload.get("role") or "").strip().lower()
    payload_comp_role = str(payload.get("composable_role") or "").strip().lower()
    card_role = str(card.get("role") or "").strip().lower() if isinstance(card, dict) else ""
    card_comp_role = str(card.get("composable_role") or "").strip().lower() if isinstance(card, dict) else ""
    is_sniper = (
        payload.get("sniper") is True
        or payload_role == "sniper"
        or payload_comp_role == "sniper"
        or (
            payload.get("sniper") is None
            and isinstance(card, dict)
            and (
                card.get("sniper") is True
                or card_role == "sniper"
                or card_comp_role == "sniper"
            )
        )
    )
    if not is_sniper:
        return False, []
    raw_files = payload.get("sniper_files")
    if not isinstance(raw_files, list) and isinstance(card, dict):
        raw_files = card.get("sniper_files")
    sniper_files = [
        str(f).strip() for f in (raw_files or []) if isinstance(f, str) and str(f).strip()
    ] if isinstance(raw_files, list) else []
    return True, sniper_files


def _resolve_is_sniper(payload: dict[str, Any], ws_root: Path | None) -> bool:
    """Return True if payload or caller's shift card indicates sniper mode."""
    is_sniper, _ = _resolve_sniper_context(payload, ws_root)
    return is_sniper


def _resolve_velocity_tier(payload: dict[str, Any], ws_root: Path | None) -> str:
    """Resolve Adaptive Velocity Gearing tier: 'S', 'M', or 'L' (default 'L')."""
    card = _resolve_shift_card_dict(payload, ws_root)
    raw_tier = str(payload.get("tier") or (card.get("tier") if isinstance(card, dict) else "") or "").strip().upper()
    is_sniper, _ = _resolve_sniper_context(payload, ws_root, card=card)
    if raw_tier == "S" or is_sniper:
        return "S"
    if (
        raw_tier == "M"
        or payload.get("single_slice") is True
        or (isinstance(card, dict) and card.get("single_slice") is True)
    ):
        return "M"
    return "L"


def _is_cos_role_value(val: Any) -> bool:
    """Return True if `val` normalizes to `chief_of_staff` (case-insensitive, `-` -> `_`)."""
    return str(val or "").strip().lower().replace("-", "_") == "chief_of_staff"


def _resolve_is_chief_of_staff(payload: dict[str, Any], ws_root: Path | None) -> bool:
    """Return True if payload or a non-default shift card has role `chief_of_staff` / `chief-of-staff`."""
    if _is_cos_role_value(payload.get("role")) or _is_cos_role_value(payload.get("composable_role")):
        return True
    conv_id = _extract_caller_id(payload)
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None
    if not conv_id and art_path is None:
        return False
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else (str(ws_root) if ws_root else None)
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    try:
        result = _get_pcp_engine().resolve_shift_card(
            conversation_id=conv_id,
            artifact_dir=art_path,
            cwd=cwd,
            workspace_paths=ws_paths,
        )
        if isinstance(result, tuple):
            card = result[0] if len(result) > 0 else None
            source = str(result[1]) if len(result) > 1 else ""
        else:
            card = result
            source = ""
        if source != "interactive_default" and isinstance(card, dict):
            if _is_cos_role_value(card.get("role")) or _is_cos_role_value(card.get("composable_role")):
                return True
    except Exception:
        return False
    return False


def _is_post_compaction(payload: dict[str, Any]) -> bool:
    """Return True when payload signals a post-compaction / checkpoint resumption turn."""
    for flag in ("postCompaction", "compacted", "isPostCompaction"):
        if payload.get(flag) is True:
            return True
    ckpt = payload.get("checkpointNum")
    if isinstance(ckpt, int) and not isinstance(ckpt, bool) and ckpt > 0:
        return True
    return False
