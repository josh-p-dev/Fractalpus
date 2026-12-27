"""Deterministic SmartScript Canary Auto-Healer.

Scans degraded SmartScripts in ``.ops/smartscripts/``, runs ``--dry-run`` and
CLI schema verification, applies deterministic repairs (CLI flag/positional-arg
drift and adaptive timeout bumps) via ``mint_patched_version()``, verifies that
the canary probe passes, resets ``health.json -> healthy``, and refreshes
``capability_index.json``.

Pure Python 3.10+ stdlib only; zero import-time side effects.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from fractalpus.smartscripts._primitives import _utc_now_iso
from fractalpus.smartscripts.breakers import extract_cli_subcommands
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    mint_patched_version,
    validate_step_safety,
)
from fractalpus.smartscripts.healer import (
    StepFailureContext,
    _health_lock,
    _health_snapshot,
    _read_state_file,
    propose_cli_flag_drift_repair,
    propose_deterministic_repair,
)
from fractalpus.smartscripts.runtime import (
    SmartScriptRuntime,
    SmartScriptStore,
    _atomic_write_json,
    update_capability_index,
)

__all__ = [
    "CanarySkillReport",
    "SmartScriptCanary",
    "run_smartscript_canary",
]


@dataclass
class CanarySkillReport:
    """Structured outcome for a single skill evaluated by ``SmartScriptCanary``."""

    skill_id: str
    previous_state: str
    new_state: str
    previous_version: int | None = None
    new_version: int | None = None
    repaired: bool = False
    recovered: bool = False
    dry_run_passed: bool = False
    cli_schema_passed: bool = False
    repair_reason: str = ""
    error: str = ""
    patch_diff: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "previous_state": self.previous_state,
            "new_state": self.new_state,
            "previous_version": self.previous_version,
            "new_version": self.new_version,
            "repaired": self.repaired,
            "recovered": self.recovered,
            "dry_run_passed": self.dry_run_passed,
            "cli_schema_passed": self.cli_schema_passed,
            "repair_reason": self.repair_reason,
            "error": self.error,
            "patch_diff": copy.deepcopy(self.patch_diff),
        }


def _default_probe_value(param_type: str, name: str, repo_root: Path) -> Any:
    if name == "repo_root":
        return str(repo_root)
    if name == "dry_run":
        return True
    if name in ("lane_id", "conversation_id"):
        return "00000000-0000-4000-8000-000000000000"
    if name == "old_shift_id":
        return "00000000-0000-4000-8000-000000000001"
    if name == "new_shift_id":
        return "00000000-0000-4000-8000-000000000002"
    ptype = str(param_type).strip().lower()
    if ptype == "bool":
        return False
    if ptype == "int":
        return 0
    if ptype == "float":
        return 0.0
    if ptype == "list":
        return []
    if ptype == "dict":
        return {}
    return "canary"


def _build_dry_run_inputs(manifest: SmartScriptManifest, repo_root: Path) -> dict[str, Any]:
    inputs: dict[str, Any] = {}
    for spec in manifest.input_schema:
        if spec.name == "repo_root":
            inputs[spec.name] = str(repo_root)
        elif spec.name == "dry_run":
            inputs[spec.name] = True
        elif spec.default is not None:
            inputs[spec.name] = copy.deepcopy(spec.default)
        elif spec.allowed_values:
            inputs[spec.name] = copy.deepcopy(spec.allowed_values[0])
        elif spec.required:
            inputs[spec.name] = _default_probe_value(spec.param_type, spec.name, repo_root)
    return inputs


def _check_step_cli_schema(
    step: SmartScriptStep,
    *,
    known_subcommands: set[str],
    repo_root: Path,
) -> tuple[bool, str]:
    """Validate CLI subcommand and flag/positional schema for a step."""
    ok, reason = validate_step_safety(step)
    if not ok:
        return False, f"unsafe_step: {reason}"
    if step.step_kind != "shell":
        return True, "ok"
    params = step.params if isinstance(step.params, dict) else {}
    argv = params.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        return False, "invalid_shell_argv"

    # Detect known drifted CLI invocations that require repair before passing schema check.
    dummy_ctx = StepFailureContext(
        skill_id="canary-check",
        version=1,
        failed_step_index=step.step_index,
        failed_step=step,
        resolved_params=params,
        inputs={},
        prior_step_outputs=[],
        jit_root=repo_root,
    )
    drift = propose_cli_flag_drift_repair(dummy_ctx, repo_root=repo_root)
    if drift is not None:
        return False, f"cli_drift_detected: {drift.reason}"

    if known_subcommands:
        for idx, tok in enumerate(argv):
            if tok == "fractalpus" and idx + 1 < len(argv):
                sub = str(argv[idx + 1])
                if not sub.startswith("-") and sub not in known_subcommands:
                    return False, f"unknown_fractalpus_subcommand: {sub}"
    return True, "ok"


class SmartScriptCanary:
    """Scans degraded SmartScripts, applies deterministic repairs, and restores health."""

    def __init__(
        self,
        repo_root: Path | str,
        *,
        store_dir: Path | str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.store_dir = (
            Path(store_dir).resolve()
            if store_dir is not None
            else (self.repo_root / ".ops" / "smartscripts")
        )
        self.store = SmartScriptStore(self.store_dir, include_builtin=False)

    def _discover_known_cli_subcommands(self) -> set[str]:
        cli_path = self.repo_root / "fractalpus" / "cli.py"
        if not cli_path.is_file():
            return set()
        try:
            return set(extract_cli_subcommands(cli_path))
        except Exception:
            return set()

    def _load_canary_queue(self) -> dict[str, Any]:
        queue_path = self.store_dir / "canary_queue.json"
        if not queue_path.is_file():
            return {}
        try:
            data = json.loads(queue_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("skills"), dict):
                return dict(data["skills"])
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def _dequeue_skill(self, skill_id: str) -> None:
        queue_path = self.store_dir / "canary_queue.json"
        if not queue_path.is_file():
            return
        try:
            data = json.loads(queue_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            skills = data.get("skills")
            if isinstance(skills, dict) and skill_id in skills:
                skills.pop(skill_id, None)
                data["updated_utc"] = _utc_now_iso()
                _atomic_write_json(queue_path, data)
        except (OSError, json.JSONDecodeError):
            pass

    def _collect_degraded_skill_ids(
        self,
        skill_ids: Sequence[str] | None = None,
    ) -> list[str]:
        if not self.store_dir.is_dir():
            return []
        queued = self._load_canary_queue()
        candidates: list[str] = []
        if skill_ids is not None:
            raw_ids = [str(s) for s in skill_ids]
        else:
            disk_ids = [
                entry.name
                for entry in sorted(self.store_dir.iterdir(), key=lambda p: p.name)
                if entry.is_dir()
                and ((entry / "active.json").is_file() or any(entry.glob("v*.manifest.json")))
            ]
            raw_ids = list(dict.fromkeys([*disk_ids, *sorted(queued.keys())]))

        for sid in raw_ids:
            sdir = self.store_dir / sid
            if not sdir.is_dir():
                continue
            with _health_lock(sdir):
                state, health, active = _health_snapshot(sdir)
            if state in ("retired", "quarantined"):
                continue
            if (
                state in ("degraded", "cooling")
                or bool(health.get("degraded"))
                or bool(active.get("degraded"))
                or sid in queued
            ):
                candidates.append(sid)
        return candidates

    def _propose_manifest_repair(
        self,
        manifest: SmartScriptManifest,
        health: Mapping[str, Any],
    ) -> tuple[list[SmartScriptStep] | None, str, dict[str, Any]]:
        """Attempt deterministic zero-token repair across manifest steps."""
        last_reason = str(health.get("last_failure_reason") or "")
        last_class = str(health.get("last_failure_class") or "")
        inferred_exit: int | None = None
        if "124" in last_reason:
            inferred_exit = 124
        elif "exit_code 2" in last_reason:
            inferred_exit = 2

        fleet_hints: dict[str, str] = {}
        try:
            from fractalpus.smartscripts.fleet_ops import get_fleet_catalog

            spec = get_fleet_catalog().get(manifest.skill_id)
            if spec is not None:
                fleet_hints = dict(spec.default_flag_hints)
        except Exception:
            fleet_hints = {}

        patched_steps = copy.deepcopy(manifest.steps)
        reasons: list[str] = []
        combined_diff: dict[str, Any] = {}
        any_changed = False

        for idx, step in enumerate(patched_steps):
            ctx = StepFailureContext(
                skill_id=manifest.skill_id,
                version=manifest.version,
                failed_step_index=step.step_index,
                failed_step=step,
                resolved_params=step.params if isinstance(step.params, dict) else {},
                inputs={},
                prior_step_outputs=[],
                exit_code=inferred_exit,
                stderr=last_reason,
                error_message=f"{last_class} {last_reason}".strip(),
                jit_root=self.repo_root,
            )
            proposal = propose_cli_flag_drift_repair(ctx, repo_root=self.repo_root)
            if proposal is None:
                proposal = propose_deterministic_repair(ctx, flag_hints=fleet_hints)
            if proposal is not None:
                ok_safe, _ = validate_step_safety(proposal.patched_step)
                if ok_safe:
                    patched_steps[idx] = proposal.patched_step
                    reasons.append(f"step[{step.step_index}]: {proposal.reason}")
                    combined_diff[f"step_{step.step_index}"] = proposal.patch_diff
                    any_changed = True

        if not any_changed:
            return None, "", {}
        return patched_steps, "; ".join(reasons), combined_diff

    def _reset_skill_health(
        self,
        skill_id: str,
        active_version: int,
        manifest_path: Path,
        *,
        repaired: bool,
    ) -> None:
        sdir = self.store.skill_dir(skill_id)
        with _health_lock(sdir):
            health = _read_state_file(sdir / "health.json")
            health.update(
                {
                    "skill_id": skill_id,
                    "version": active_version,
                    "health_state": "healthy",
                    "degraded": False,
                    "consecutive_failures": 0,
                    "transient_failures": 0,
                    "structural_failures": 0,
                    "cooling_until_utc": "",
                    "half_open_probe": False,
                    "last_recovery_utc": _utc_now_iso(),
                    "healed_by": "smartscript_canary",
                    "canary_repaired": bool(repaired),
                }
            )
            _atomic_write_json(sdir / "health.json", health)

            active_path = sdir / "active.json"
            if active_path.is_file():
                try:
                    active_data = json.loads(active_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    active_data = {"skill_id": skill_id}
                active_data["active_version"] = active_version
                active_data["health_state"] = "healthy"
                active_data["degraded"] = False
                active_data["consecutive_failures"] = 0
                _atomic_write_json(active_path, active_data)

            if manifest_path.is_file():
                try:
                    m_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                    m_raw["degraded"] = False
                    m_raw["consecutive_failures"] = 0
                    _atomic_write_json(manifest_path, m_raw)
                except (OSError, json.JSONDecodeError):
                    pass

        self._dequeue_skill(skill_id)

    def probe_and_heal_skill(
        self,
        skill_id: str,
        *,
        heal: bool = True,
        known_subcommands: set[str] | None = None,
    ) -> CanarySkillReport:
        sdir = self.store.skill_dir(skill_id)
        with _health_lock(sdir):
            prev_state, health, _ = _health_snapshot(sdir)
        if prev_state in ("retired", "quarantined"):
            return CanarySkillReport(
                skill_id=skill_id,
                previous_state=prev_state,
                new_state=prev_state,
                error=f"skipped_{prev_state}_skill",
            )

        try:
            manifest, manifest_path, script_path = self.store.load_manifest(skill_id)
        except (FileNotFoundError, ValueError) as exc:
            return CanarySkillReport(
                skill_id=skill_id,
                previous_state=prev_state,
                new_state=prev_state,
                error=f"load_failed: {exc}",
            )

        prev_version = int(manifest.version)
        active_manifest = manifest
        active_manifest_path = manifest_path
        active_script_path = script_path
        repaired = False
        repair_reason = ""
        patch_diff: dict[str, Any] = {}

        subcommands = (
            known_subcommands
            if known_subcommands is not None
            else self._discover_known_cli_subcommands()
        )

        # 1. Attempt deterministic repair when heal=True
        if heal:
            patched_steps, r_reason, r_diff = self._propose_manifest_repair(manifest, health)
            if patched_steps is not None:
                active_manifest, active_script_path, active_manifest_path = mint_patched_version(
                    manifest,
                    patched_steps,
                    out_dir=self.store_dir,
                    heal_reason=r_reason or "canary_deterministic_repair",
                    heal_patch=r_diff,
                )
                repaired = True
                repair_reason = r_reason
                patch_diff = r_diff

        # 2. Verify SHA-256 integrity + CLI schema on active version
        integrity_ok, integrity_err = active_manifest.verify_integrity(active_script_path)
        if not integrity_ok:
            return CanarySkillReport(
                skill_id=skill_id,
                previous_state=prev_state,
                new_state=prev_state,
                previous_version=prev_version,
                new_version=int(active_manifest.version),
                repaired=repaired,
                repair_reason=repair_reason,
                patch_diff=patch_diff,
                error=f"integrity_failed: {integrity_err}",
            )

        schema_errors: list[str] = []
        for step in active_manifest.steps:
            ok_schema, schema_msg = _check_step_cli_schema(
                step,
                known_subcommands=subcommands,
                repo_root=self.repo_root,
            )
            if not ok_schema:
                schema_errors.append(f"step[{step.step_index}]: {schema_msg}")
        cli_schema_passed = len(schema_errors) == 0

        # 3. Run --dry-run canary probe through SmartScriptRuntime
        probe_inputs = _build_dry_run_inputs(active_manifest, self.repo_root)
        runtime = SmartScriptRuntime(store_dir=self.store_dir)
        probe_receipt = runtime.run(
            skill_id,
            probe_inputs,
            version=active_manifest.version,
            dry_run=True,
            auto_heal=False,
            repo_root=self.repo_root,
        )
        dry_run_passed = bool(probe_receipt.success)

        if cli_schema_passed and dry_run_passed and heal:
            self._reset_skill_health(
                skill_id,
                int(active_manifest.version),
                active_manifest_path,
                repaired=repaired,
            )
            return CanarySkillReport(
                skill_id=skill_id,
                previous_state=prev_state,
                new_state="healthy",
                previous_version=prev_version,
                new_version=int(active_manifest.version),
                repaired=repaired,
                recovered=True,
                dry_run_passed=True,
                cli_schema_passed=True,
                repair_reason=repair_reason,
                patch_diff=patch_diff,
            )

        err_parts: list[str] = []
        if not cli_schema_passed:
            err_parts.append("; ".join(schema_errors))
        if not dry_run_passed:
            err_parts.append(f"dry_run_failed: {probe_receipt.fallback_reason or 'unknown'}")
        return CanarySkillReport(
            skill_id=skill_id,
            previous_state=prev_state,
            new_state=prev_state,
            previous_version=prev_version,
            new_version=int(active_manifest.version),
            repaired=repaired,
            recovered=False,
            dry_run_passed=dry_run_passed,
            cli_schema_passed=cli_schema_passed,
            repair_reason=repair_reason,
            patch_diff=patch_diff,
            error="; ".join(err_parts),
        )

    def run(
        self,
        *,
        heal: bool = True,
        skill_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        known_subcommands = self._discover_known_cli_subcommands()
        targets = self._collect_degraded_skill_ids(skill_ids)
        reports: list[CanarySkillReport] = []
        for sid in targets:
            reports.append(
                self.probe_and_heal_skill(
                    sid,
                    heal=heal,
                    known_subcommands=known_subcommands,
                )
            )

        index_data = update_capability_index(self.store_dir) if self.store_dir.is_dir() else {"skills": []}
        return {
            "repo_root": str(self.repo_root),
            "store_dir": str(self.store_dir),
            "heal": bool(heal),
            "scanned": len(targets),
            "healed": [r.skill_id for r in reports if r.repaired and r.recovered],
            "recovered": [r.skill_id for r in reports if r.recovered],
            "still_degraded": [r.skill_id for r in reports if not r.recovered],
            "reports": [r.to_dict() for r in reports],
            "capability_index_refreshed": self.store_dir.is_dir(),
            "healthy_skills_count": len(index_data.get("skills", [])),
        }


def run_smartscript_canary(
    repo_root: Path | str,
    *,
    store_dir: Path | str | None = None,
    heal: bool = True,
    skill_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Scan degraded SmartScripts, run deterministic repairs + probes, and refresh capability index."""
    canary = SmartScriptCanary(repo_root=repo_root, store_dir=store_dir)
    return canary.run(heal=heal, skill_ids=skill_ids)
