"""Thin fail-open integration adapters for Wave-2 org_bus wiring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from ._io import atomic_write_json, utc_now_iso
from .consult import enrich_launch_brief
from .harvest import harvest_wave
from .retire import audit_retirements

RETIRE_AUDIT_EVERY_N_WAVES = 3
_ADAPTER_STATE_REL = Path("rsi") / "adapter_state.json"


def on_launch_brief(
    *,
    repo_root: Path | str,
    ops_dir: Path | str,
    slot: str,
    level: str,
    role: str,
    owned_globs: Sequence[str] | str,
    tags: Sequence[str] | str,
    brief_text: str,
    wave_id: str | None = None,
) -> str:
    """Enrich a launch brief with pre-flight RSI context. Always fail-open."""
    try:
        return enrich_launch_brief(
            repo_root=repo_root,
            ops_dir=ops_dir,
            slot=slot,
            level=level,
            role=role,
            owned_globs=owned_globs,
            tags=tags,
            brief_text=brief_text,
            wave_id=wave_id,
        )
    except Exception:
        return brief_text


def _load_wave_count(state_path: Path) -> int:
    if not state_path.is_file():
        return 0
    try:
        data = json.loads(state_path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, dict):
            return max(0, int(data.get("wave_count") or 0))
    except (OSError, ValueError, TypeError):
        pass
    return 0


def on_retire_closeout(
    *,
    repo_root: Path | str,
    ops_dir: Path | str,
    wave_id: str | None = None,
    retire_every_n: int = RETIRE_AUDIT_EVERY_N_WAVES,
    emit_patches: bool = True,
) -> dict[str, Any]:
    """Run wave harvest and periodic retirement audit on closeout. Fail-open."""
    errors: list[str] = []
    harvest_result: dict[str, Any] | None = None
    retire_result: dict[str, Any] | None = None
    wave_count = 0

    try:
        ops_path = Path(ops_dir)
        state_path = ops_path / _ADAPTER_STATE_REL
        wave_count = _load_wave_count(state_path) + 1

        try:
            harvest_result = harvest_wave(ops_path, wave_id=wave_id, dry_run=False)
        except Exception as exc:
            errors.append(f"harvest: {type(exc).__name__}: {exc}")

        try:
            atomic_write_json(
                state_path,
                {
                    "schema_version": "1.0",
                    "wave_count": wave_count,
                    "last_wave_id": wave_id,
                    "updated_utc": utc_now_iso(),
                },
            )
        except Exception as exc:
            errors.append(f"state: {type(exc).__name__}: {exc}")

        cadence = max(1, int(retire_every_n)) if retire_every_n else RETIRE_AUDIT_EVERY_N_WAVES
        if wave_count % cadence == 0:
            try:
                retire_result = audit_retirements(
                    repo_root=repo_root,
                    ops_dir=ops_path,
                    emit_patches=emit_patches,
                    dry_run=False,
                )
            except Exception as exc:
                errors.append(f"retire: {type(exc).__name__}: {exc}")
    except Exception as exc:
        errors.append(f"adapter: {type(exc).__name__}: {exc}")

    return {
        "ok": len(errors) == 0,
        "harvest": harvest_result,
        "retire": retire_result,
        "wave_count": wave_count,
        "errors": errors,
    }
