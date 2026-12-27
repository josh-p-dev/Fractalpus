"""Lifecycle, capability index, shadow verification, and deterministic replay helpers."""

from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import _utc_now_iso
from fractalpus.smartscripts.compiler import refresh_capability_index
from fractalpus.smartscripts.healer import _health_lock, _health_snapshot, _read_state_file
from fractalpus.smartscripts.recorder import PROVENANCE_SYNTHETIC, emit_capability_ledger_event
from fractalpus.smartscripts.runtime_cells.failure_classifier import (
    _has_live_work,
    _is_trivial_noop_step,
)
from fractalpus.smartscripts.runtime_cells.store import (
    SmartScriptStore,
    _atomic_write_json,
    _discover_versions,
)


def update_capability_index(
    store_dir: Path | str,
    *,
    fractalpus_version: str = "3.1.0",
) -> dict[str, Any]:
    """Rebuild `<store_dir>/capability_index.json` via canonical compiler helper."""
    index_path = refresh_capability_index(
        store_dir,
        fractalpus_version=fractalpus_version,
    )
    return json.loads(index_path.read_text(encoding="utf-8"))


def shadow_verify_skill(
    skill_id: str,
    *,
    store_dir: Path | str = ".ops/smartscripts",
    version: int | None = None,
    fixtures: list[dict[str, Any]] | None = None,
    auto_activate: bool = False,
    allow_synthetic: bool = False,
    check_shadowing: bool = True,
) -> dict[str, Any]:
    """Validate a SmartScript against AG-RSI-1 and NC-RSI-2 before activation."""
    root = Path(store_dir)
    store = SmartScriptStore(root, include_builtin=False)
    try:
        manifest, _, script_path = store.load_manifest(skill_id, version)
    except (FileNotFoundError, ValueError) as exc:
        return {"skill_id": skill_id, "verified": False, "reason": f"load_failed: {exc}"}

    ok, integrity_reason = manifest.verify_integrity(script_path)
    if not ok:
        return {"skill_id": skill_id, "verified": False, "reason": f"integrity_failed: {integrity_reason}"}

    # NC-RSI-2: reject synthetic provenance unless explicitly allowed
    if not allow_synthetic and manifest.provenance == PROVENANCE_SYNTHETIC:
        return {
            "skill_id": skill_id,
            "verified": False,
            "reason": "synthetic_provenance_rejected",
            "policy": "NC-RSI-2",
        }

    # AG-RSI-1: reject steps < 2, trivial no-op commands, or missing pre/postconditions
    if len(manifest.steps) < 2:
        return {
            "skill_id": skill_id,
            "verified": False,
            "reason": "insufficient_steps",
            "policy": "AG-RSI-1",
            "step_count": len(manifest.steps),
        }
    if any(_is_trivial_noop_step(s, s.params if isinstance(s.params, dict) else {}) for s in manifest.steps):
        return {
            "skill_id": skill_id,
            "verified": False,
            "reason": "trivial_noop_step_rejected",
            "policy": "AG-RSI-1",
        }
    if not manifest.preconditions or not manifest.postconditions:
        return {
            "skill_id": skill_id,
            "verified": False,
            "reason": "missing_pre_or_postconditions",
            "policy": "AG-RSI-1",
        }

    if check_shadowing:
        try:
            from fractalpus.smartscripts.fleet_ops import FLEET_SKILL_IDS

            if skill_id in FLEET_SKILL_IDS:
                return {
                    "skill_id": skill_id,
                    "verified": False,
                    "reason": "shadows_builtin_fleet_skill",
                }
        except ImportError:
            pass

    fixture_results: list[dict[str, Any]] = []
    if fixtures:
        from fractalpus.smartscripts.runtime import SmartScriptRuntime

        rt = SmartScriptRuntime(root)
        for idx, fx in enumerate(fixtures):
            fx_inputs = fx.get("inputs", {}) if isinstance(fx, dict) else {}
            fx_expected = fx.get("expected_outputs") if isinstance(fx, dict) else None
            rec = rt.run(
                skill_id,
                fx_inputs,
                version=manifest.version,
                auto_heal=False,
                dry_run=False,
                provenance=manifest.provenance,
            )
            matched = (
                bool(rec.success)
                and not bool(rec.healed)
                and rec.version == manifest.version
                and (
                    fx_expected is None
                    or all(k in rec.outputs and rec.outputs[k] == v for k, v in fx_expected.items())
                )
            )
            fixture_results.append({"index": idx, "passed": matched, "receipt_id": rec.receipt_id})
            if not matched:
                return {
                    "skill_id": skill_id,
                    "version": manifest.version,
                    "verified": False,
                    "reason": f"fixture_{idx}_failed",
                    "fixtures": fixture_results,
                }

    if auto_activate:
        sdir = store.skill_dir(skill_id)
        active_path = sdir / "active.json"
        existing: dict[str, Any] = {}
        if active_path.is_file():
            try:
                existing = json.loads(active_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = {}
        prev_v = existing.get("active_version")
        versions = sorted(set(_discover_versions(sdir)) | set(existing.get("versions", [])) | {manifest.version})
        updated: dict[str, Any] = {
            **existing,
            "skill_id": skill_id,
            "active_version": manifest.version,
            "previous_version": prev_v if prev_v != manifest.version else existing.get("previous_version"),
            "versions": versions,
            "health_state": "healthy",
            "consecutive_failures": 0,
        }
        _atomic_write_json(active_path, updated)
        update_capability_index(root)

    return {
        "skill_id": skill_id,
        "version": manifest.version,
        "verified": True,
        "reason": "ok",
        "auto_activated": auto_activate,
        "fixtures": fixture_results,
    }


def retire_skill(
    skill_id: str,
    *,
    store_dir: Path | str = ".ops/smartscripts",
    reason: str = "",
) -> dict[str, Any]:
    """Mark a skill as retired, persist `health.json`, and strip it from `capability_index.json`."""
    root = Path(store_dir)
    store = SmartScriptStore(root, include_builtin=False)
    sdir = store.skill_dir(skill_id)
    if not sdir.is_dir():
        return {"skill_id": skill_id, "retired": False, "reason": "skill_not_found"}

    with _health_lock(sdir):
        health = _read_state_file(sdir / "health.json")
        health.update(
            {
                "skill_id": skill_id,
                "health_state": "retired",
                "degraded": True,
                "retired_reason": reason,
                "retired_utc": _utc_now_iso(),
            }
        )
        _atomic_write_json(sdir / "health.json", health)

        active_path = sdir / "active.json"
        if active_path.is_file():
            try:
                active_data = json.loads(active_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                active_data = {"skill_id": skill_id}
            active_data["health_state"] = "retired"
            _atomic_write_json(active_path, active_data)

        update_capability_index(root)
    return {"skill_id": skill_id, "retired": True, "reason": reason}


def get_skill_status(
    skill_id: str | None = None,
    *,
    store_dir: Path | str = ".ops/smartscripts",
) -> dict[str, Any]:
    """Return status dict for a single skill or all skills in `store_dir`."""
    root = Path(store_dir)
    store = SmartScriptStore(root, include_builtin=False)
    if skill_id is not None:
        sdir = store.skill_dir(skill_id)
        if not sdir.is_dir():
            return {"skill_id": skill_id, "exists": False}
        with _health_lock(sdir):
            state, health, active_data = _health_snapshot(sdir)
        return {
            "skill_id": skill_id,
            "exists": True,
            "active_version": active_data.get("active_version"),
            "previous_version": active_data.get("previous_version"),
            "versions": _discover_versions(sdir),
            "health_state": state,
            "consecutive_failures": int(health.get("consecutive_failures", 0)),
            "degraded": bool(health.get("degraded", False)),
        }

    skills = [
        get_skill_status(str(s["skill_id"]), store_dir=root)
        for s in store.list_skills()
    ]
    return {"store_dir": str(root), "count": len(skills), "skills": skills}


def verify_deterministic_replay(
    runtime: Any,
    skill_id: str,
    inputs: dict[str, Any] | None = None,
    *,
    expected_outputs: dict[str, Any] | None = None,
    ledger_path: Path | str | None = None,
    provenance: str | None = None,
    require_live_provenance: bool = True,
) -> dict[str, Any]:
    """Run ``skill_id`` deterministically, verify outputs, and record ledger events."""
    target_ledger = Path(ledger_path) if ledger_path is not None else runtime.ledger_path
    exec_id = uuid.uuid4().hex
    runtime._last_effective_event_id = None
    replay_inputs = dict(inputs or {})
    effective_replay_dry_run = replay_inputs.get("dry_run") is True
    if not effective_replay_dry_run and "dry_run" not in replay_inputs:
        try:
            loaded_manifest, _, _ = runtime.store.load_manifest(skill_id)
            for spec in (loaded_manifest.input_schema or ()):
                if getattr(spec, "name", None) == "dry_run" and getattr(spec, "default", None) is True:
                    effective_replay_dry_run = True
                    break
        except (FileNotFoundError, ValueError):
            pass
    if effective_replay_dry_run:
        return {
            "skill_id": skill_id,
            "execution_id": exec_id,
            "verified": False,
            "succeeded": False,
            "outputs_match": False,
            "receipt_id": None,
            "outputs": {},
            "ledger_path": str(target_ledger),
            "reason": "dry_run_not_allowed_for_replay_verification",
        }
    receipt = runtime.run(
        skill_id,
        replay_inputs,
        auto_heal=False,
        dry_run=False,
        execution_id=exec_id,
        provenance=provenance,
        ledger_path=target_ledger,
        require_live_provenance=require_live_provenance,
    )
    is_live_executed = (
        receipt.execution_mode != "dry_run"
        and _has_live_work(receipt.step_outputs)
    )
    succeeded = bool(receipt.success) and is_live_executed
    if expected_outputs is None:
        outputs_match = True
    else:
        outputs_match = all(
            k in receipt.outputs and receipt.outputs[k] == v
            for k, v in expected_outputs.items()
        )
    effective_event_id = getattr(runtime, "_last_effective_event_id", None)
    verified = succeeded and outputs_match and (effective_event_id is not None)
    if verified:
        verified_provenance = receipt.provenance or provenance
        verified_kwargs: dict[str, Any] = {
            "capability_id": skill_id,
            "state": "verified",
            "kind": "smartscript",
            "execution_id": exec_id,
            "parent_event_id": effective_event_id,
            "detail": {
                "mode": "deterministic_replay",
                "receipt_id": receipt.receipt_id,
            },
        }
        if verified_provenance is not None:
            verified_kwargs["provenance"] = verified_provenance
        emit_capability_ledger_event(target_ledger, **verified_kwargs)
    return {
        "skill_id": skill_id,
        "execution_id": exec_id,
        "verified": verified,
        "succeeded": succeeded,
        "outputs_match": outputs_match,
        "receipt_id": receipt.receipt_id,
        "outputs": copy.deepcopy(receipt.outputs),
        "ledger_path": str(target_ledger),
    }
