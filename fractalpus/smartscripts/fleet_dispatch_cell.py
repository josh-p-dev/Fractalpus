"""Fleet dispatch, catalog, manifest, materialization, and receipt-aggregation cell.

Extracted from ``fractalpus.smartscripts.fleet_ops`` via Strangler-Fig refactoring
so that ``fleet_ops`` remains a thin, backwards-compatible facade with zero circular
imports. This module MUST NOT import ``fleet_ops``.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import (
    InputParamSpec,
    SkillCondition,
    _utc_now_iso,
)
from fractalpus.smartscripts.compiler import (
    DEFAULT_FRACTALPUS_VERSION_COMPAT,
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
    generate_script_source,
    refresh_capability_index,
)
from fractalpus.smartscripts.healer import (
    RepairProposal,
    RepairStrategy,
    SelfHealingEngine,
    StepFailureContext,
    _health_lock,
    _health_snapshot,
    _read_state_file,
    propose_deterministic_repair,
    sync_health_record_fields,
)
from fractalpus.smartscripts.pack_loader import load_declarative_packs_in_category
from fractalpus.smartscripts.pre_pr_reachability_cell import (
    format_anti_theater_failure,
    format_reachability_failure,
    make_skipped_anti_theater_verdict,
    run_pre_pr_anti_theater_gate,
    run_pre_pr_reachability_gate,
)
from fractalpus.smartscripts.runtime import (
    SmartScriptExecutionReceipt,
    SmartScriptRuntime,
    SmartScriptStore,
)
from fractalpus.smartscripts.sandbox_replay_verifier import (
    ReplayVerdictReceipt,
    verify_sandbox_replay,
)
from fractalpus.smartscripts.unified_dispatcher import (
    UnifiedDispatchReceipt,
    UnifiedSmartScriptDispatcher,
)

__all__ = [
    "FLEET_OPS_SCHEMA_VERSION",
    "FLEET_SKILL_IDS",
    "FleetScriptSpec",
    "audit_fleet_pack_reachability",
    "build_fleet_manifest",
    "build_fleet_repair_callback",
    "dispatch_smartscript",
    "get_fleet_catalog",
    "get_fleet_spec",
    "heal_fleet_scripts",
    "materialize_fleet_scripts",
    "materialize_fleet_skill",
    "run_fleet_script",
    "verify_fleet_script_replay",
]

FLEET_OPS_SCHEMA_VERSION: str = "2.1"

logger = logging.getLogger(__name__)

FLEET_SKILL_IDS: tuple[str, ...] = (
    "merge-closeout",
    "ci-unblock",
    "seed-epic-tree",
    "retire-and-prune",
    "pre-pr-verify",
    "shift-rotate",
    "worktree-forge",
    "issue-and-link",
    "worktree-and-bus-hygiene",
    "roadmap-replenish",
    "live-dogfood-crucible",
    "release-verify-upgrade",
)


@dataclass(frozen=True)
class FleetScriptSpec:
    """Frozen specification for a compiled Fleet-Ops SmartScript."""

    skill_id: str
    workflow_name: str
    description: str
    category: str
    mutating: bool
    input_schema: tuple[InputParamSpec, ...]
    preconditions: tuple[SkillCondition, ...]
    steps: tuple[SmartScriptStep, ...]
    postconditions: tuple[SkillCondition, ...]
    default_flag_hints: dict[str, str] = field(default_factory=dict)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "workflow_name": self.workflow_name,
            "description": self.description,
            "category": self.category,
            "mutating": self.mutating,
            "input_schema": [s.to_dict() for s in self.input_schema],
            "preconditions": [c.to_dict() for c in self.preconditions],
            "step_count": len(self.steps),
            "postconditions": [c.to_dict() for c in self.postconditions],
            "default_flag_hints": dict(self.default_flag_hints),
        }


# ---------------------------------------------------------------------------
# Atomic file helpers (local copy to avoid circular imports with fleet_ops)
# ---------------------------------------------------------------------------


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


# ---------------------------------------------------------------------------
# Catalog & Manifest Builder
# ---------------------------------------------------------------------------


def _spec_from_manifest(data: dict[str, Any]) -> FleetScriptSpec:
    return FleetScriptSpec(
        skill_id=str(data["skill_id"]),
        workflow_name=str(data["workflow_name"]),
        description=str(data["description"]),
        category=str(data["category"]),
        mutating=bool(data.get("mutating", False)),
        input_schema=tuple(
            InputParamSpec(
                name=str(p["name"]),
                param_type=str(p.get("param_type", "str")),
                required=bool(p.get("required", False)),
                default=p.get("default"),
            )
            for p in data.get("input_schema", ())
        ),
        preconditions=tuple(
            SkillCondition(
                name=str(c["name"]),
                field_path=str(c["field_path"]),
                operator=str(c["operator"]),
                expected=c.get("expected"),
            )
            for c in data.get("preconditions", ())
        ),
        steps=tuple(
            SmartScriptStep(
                step_index=int(s["step_index"]),
                step_kind=str(s["step_kind"]),
                modality=str(s.get("modality", "cli")),
                action=str(s["action"]),
                params=dict(s.get("params") or {}),
            )
            for s in data.get("steps", ())
        ),
        postconditions=tuple(
            SkillCondition(
                name=str(c["name"]),
                field_path=str(c["field_path"]),
                operator=str(c["operator"]),
                expected=c.get("expected"),
            )
            for c in data.get("postconditions", ())
        ),
        default_flag_hints=dict(data.get("default_flag_hints") or {}),
    )


def _build_fleet_specs() -> dict[str, FleetScriptSpec]:
    """Return built-in ``FleetScriptSpec`` definitions not backed by JSON pack files."""
    return {
        "worktree-forge": FleetScriptSpec(
            skill_id="worktree-forge",
            workflow_name="Fleet Worktree Forge",
            description=(
                "Create, auto-lock, integrity-verify, and junction-wire a linked git worktree "
                "using pure-stdlib primary repo resolution and declarative worktree.junction_dirs."
            ),
            category="worktree",
            mutating=True,
            input_schema=(
                InputParamSpec(name="repo_root", param_type="str", required=False, default=""),
                InputParamSpec(name="branch", param_type="str", required=True),
                InputParamSpec(name="worktree_path", param_type="str", required=True),
                InputParamSpec(name="base", param_type="str", required=False, default="origin/main"),
                InputParamSpec(name="reason", param_type="str", required=False, default=""),
                InputParamSpec(name="junction_dirs", param_type="list", required=False, default=[]),
                InputParamSpec(name="existing_branch", param_type="bool", required=False, default=False),
                InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
            ),
            preconditions=(
                SkillCondition(name="branch_non_empty", field_path="inputs.branch", operator="non_empty"),
                SkillCondition(
                    name="worktree_path_non_empty",
                    field_path="inputs.worktree_path",
                    operator="non_empty",
                ),
            ),
            steps=(
                SmartScriptStep(
                    step_index=0,
                    step_kind="python_callable",
                    modality="cli",
                    action="fleet.worktree_forge",
                    params={
                        "repo_root": "{{repo_root}}",
                        "branch": "{{branch}}",
                        "worktree_path": "{{worktree_path}}",
                        "base": "{{base}}",
                        "reason": "{{reason}}",
                        "junction_dirs": "{{junction_dirs}}",
                        "existing_branch": "{{existing_branch}}",
                        "dry_run": "{{dry_run}}",
                    },
                ),
            ),
            postconditions=(
                SkillCondition(name="worktree_ok", field_path="outputs.ok", operator="equals", expected=True),
            ),
            default_flag_hints={"--worktree-path": "--path"},
        ),
        "issue-and-link": FleetScriptSpec(
            skill_id="issue-and-link",
            workflow_name="Fleet Issue And Link",
            description=(
                "Create a GitHub issue via gh (shell=False) and optionally link it as a native "
                "sub-issue to a parent epic via fractalpus board link."
            ),
            category="board",
            mutating=True,
            input_schema=(
                InputParamSpec(name="repo_root", param_type="str", required=True),
                InputParamSpec(name="repo", param_type="str", required=False, default=""),
                InputParamSpec(name="title", param_type="str", required=True),
                InputParamSpec(name="body", param_type="str", required=False, default=""),
                InputParamSpec(name="labels", param_type="list", required=False, default=[]),
                InputParamSpec(name="parent_epic", param_type="str", required=False, default=""),
                InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
            ),
            preconditions=(
                SkillCondition(name="repo_root_non_empty", field_path="inputs.repo_root", operator="non_empty"),
                SkillCondition(name="title_non_empty", field_path="inputs.title", operator="non_empty"),
            ),
            steps=(
                SmartScriptStep(
                    step_index=0,
                    step_kind="python_callable",
                    modality="cli",
                    action="fleet.issue_and_link",
                    params={
                        "repo_root": "{{repo_root}}",
                        "repo": "{{repo}}",
                        "title": "{{title}}",
                        "body": "{{body}}",
                        "labels": "{{labels}}",
                        "parent_epic": "{{parent_epic}}",
                        "dry_run": "{{dry_run}}",
                    },
                ),
            ),
            postconditions=(
                SkillCondition(name="issue_ok", field_path="outputs.ok", operator="equals", expected=True),
            ),
            default_flag_hints={"--labels": "--label"},
        ),
        "worktree-and-bus-hygiene": FleetScriptSpec(
            skill_id="worktree-and-bus-hygiene",
            workflow_name="Fleet Worktree And Bus Hygiene",
            description=(
                "Run fractalpus bus tidy alongside safe git worktree list audit and "
                "stale worktree prune (dry-run by default)."
            ),
            category="hygiene",
            mutating=False,
            input_schema=(
                InputParamSpec(name="repo_root", param_type="str", required=True),
                InputParamSpec(name="unpin_non_l0", param_type="bool", required=False, default=False),
                InputParamSpec(name="archive_done", param_type="bool", required=False, default=False),
                InputParamSpec(name="prune_worktrees", param_type="bool", required=False, default=False),
                InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
            ),
            preconditions=(
                SkillCondition(name="repo_root_non_empty", field_path="inputs.repo_root", operator="non_empty"),
            ),
            steps=(
                SmartScriptStep(
                    step_index=0,
                    step_kind="python_callable",
                    modality="cli",
                    action="fleet.worktree_and_bus_hygiene",
                    params={
                        "repo_root": "{{repo_root}}",
                        "unpin_non_l0": "{{unpin_non_l0}}",
                        "archive_done": "{{archive_done}}",
                        "prune_worktrees": "{{prune_worktrees}}",
                        "dry_run": "{{dry_run}}",
                    },
                ),
            ),
            postconditions=(
                SkillCondition(name="hygiene_ok", field_path="outputs.ok", operator="equals", expected=True),
            ),
            default_flag_hints={"--prune": "--prune-worktrees"},
        ),
        "roadmap-replenish": FleetScriptSpec(
            skill_id="roadmap-replenish",
            workflow_name="Fleet Roadmap Replenish",
            description=(
                "Check open issue runway and emit deterministic fractalpus board and "
                "reopen-radar summaries ($0 local steps)."
            ),
            category="roadmap",
            mutating=False,
            input_schema=(
                InputParamSpec(name="repo_root", param_type="str", required=True),
                InputParamSpec(name="repo", param_type="str", required=False, default=""),
                InputParamSpec(name="limit", param_type="int", required=False, default=20),
                InputParamSpec(name="include_reopen_radar", param_type="bool", required=False, default=True),
                InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
            ),
            preconditions=(
                SkillCondition(name="repo_root_non_empty", field_path="inputs.repo_root", operator="non_empty"),
            ),
            steps=(
                SmartScriptStep(
                    step_index=0,
                    step_kind="python_callable",
                    modality="cli",
                    action="fleet.roadmap_replenish",
                    params={
                        "repo_root": "{{repo_root}}",
                        "repo": "{{repo}}",
                        "limit": "{{limit}}",
                        "include_reopen_radar": "{{include_reopen_radar}}",
                        "dry_run": "{{dry_run}}",
                    },
                ),
            ),
            postconditions=(
                SkillCondition(name="roadmap_ok", field_path="outputs.ok", operator="equals", expected=True),
            ),
            default_flag_hints={"--radar": "--include-reopen-radar"},
        ),
        "live-dogfood-crucible": FleetScriptSpec(
            skill_id="live-dogfood-crucible",
            workflow_name="Fleet Live Dogfood Crucible",
            description=(
                "Run the fast core live-verification smoke suite (--version, doctor --json, "
                "autopilot status, cascade report --json, smartscripts list) and emit a structured receipt."
            ),
            category="verification",
            mutating=False,
            input_schema=(
                InputParamSpec(name="repo_root", param_type="str", required=True),
                InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
            ),
            preconditions=(
                SkillCondition(name="repo_root_non_empty", field_path="inputs.repo_root", operator="non_empty"),
            ),
            steps=(
                SmartScriptStep(
                    step_index=0,
                    step_kind="python_callable",
                    modality="cli",
                    action="fleet.live_dogfood_crucible",
                    params={
                        "repo_root": "{{repo_root}}",
                        "dry_run": "{{dry_run}}",
                    },
                ),
            ),
            postconditions=(
                SkillCondition(name="crucible_ok", field_path="outputs.ok", operator="equals", expected=True),
            ),
            default_flag_hints={},
        ),
        "release-verify-upgrade": FleetScriptSpec(
            skill_id="release-verify-upgrade",
            workflow_name="Fleet Release Verify Upgrade",
            description=(
                "Verify published GitHub Release tag/assets, run upgrade --local-main -y "
                "--non-interactive --skip-native, and verify post-upgrade CLI version with zero RuntimeWarnings."
            ),
            category="release",
            mutating=True,
            input_schema=(
                InputParamSpec(name="repo_root", param_type="str", required=True),
                InputParamSpec(name="tag", param_type="str", required=False, default=""),
                InputParamSpec(name="repo", param_type="str", required=False, default=""),
                InputParamSpec(name="run_upgrade", param_type="bool", required=False, default=True),
                InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
            ),
            preconditions=(
                SkillCondition(name="repo_root_non_empty", field_path="inputs.repo_root", operator="non_empty"),
            ),
            steps=(
                SmartScriptStep(
                    step_index=0,
                    step_kind="python_callable",
                    modality="cli",
                    action="fleet.release_verify_upgrade",
                    params={
                        "repo_root": "{{repo_root}}",
                        "tag": "{{tag}}",
                        "repo": "{{repo}}",
                        "run_upgrade": "{{run_upgrade}}",
                        "dry_run": "{{dry_run}}",
                    },
                ),
            ),
            postconditions=(
                SkillCondition(name="release_verify_ok", field_path="outputs.ok", operator="equals", expected=True),
            ),
            default_flag_hints={"--no-upgrade": "--run-upgrade=false"},
        ),
    }


def _build_catalog() -> dict[str, FleetScriptSpec]:
    raw_packs = load_declarative_packs_in_category("fleet")
    builtin_specs = _build_fleet_specs()
    catalog: dict[str, FleetScriptSpec] = {}
    for skill_id in FLEET_SKILL_IDS:
        if skill_id in raw_packs:
            catalog[skill_id] = _spec_from_manifest(raw_packs[skill_id])
        elif skill_id in builtin_specs:
            catalog[skill_id] = builtin_specs[skill_id]
    for skill_id, data in raw_packs.items():
        if skill_id not in catalog:
            catalog[skill_id] = _spec_from_manifest(data)
    return catalog


_CATALOG: dict[str, FleetScriptSpec] | None = None


def _get_catalog() -> dict[str, FleetScriptSpec]:
    global _CATALOG
    if _CATALOG is None:
        _CATALOG = _build_catalog()
    return _CATALOG


def get_fleet_catalog() -> dict[str, FleetScriptSpec]:
    """Return a copy of the Fleet-Ops catalog."""
    return dict(_get_catalog())


def get_fleet_spec(skill_id: str) -> FleetScriptSpec:
    """Return the ``FleetScriptSpec`` for ``skill_id`` or raise ``KeyError``."""
    catalog = _get_catalog()
    if skill_id not in catalog:
        raise KeyError(f"Unknown fleet skill_id: {skill_id!r}")
    return catalog[skill_id]


def _build_fleet_manifest_with_timestamp(
    skill_id: str,
    *,
    version: int = 1,
    compiled_at_utc: str | None = None,
) -> tuple[SmartScriptManifest, str]:
    spec = get_fleet_spec(skill_id)
    script_filename = f"v{int(version)}_script.py"
    manifest = SmartScriptManifest(
        skill_id=spec.skill_id,
        workflow_name=spec.workflow_name,
        version=int(version),
        schema_version=FLEET_OPS_SCHEMA_VERSION,
        manifest_schema_version=FLEET_OPS_SCHEMA_VERSION,
        fractalpus_version_compat=DEFAULT_FRACTALPUS_VERSION_COMPAT,
        input_schema=list(spec.input_schema),
        preconditions=list(spec.preconditions),
        steps=copy.deepcopy(list(spec.steps)),
        postconditions=list(spec.postconditions),
        source_trajectory_ids=[f"fleet:{spec.skill_id}:v{int(version)}"],
        provenance="seeded",
        verified_run_count=0,
        enabled=True,
        compiled_at_utc=compiled_at_utc if compiled_at_utc is not None else _utc_now_iso(),
        script_filename=script_filename,
    )
    script_source = generate_script_source(manifest)
    manifest.script_sha256 = _sha256_hex(script_source)
    manifest.manifest_sha256 = manifest.compute_sha256()
    return manifest, script_source


def build_fleet_manifest(skill_id: str, *, version: int = 1) -> tuple[SmartScriptManifest, str]:
    """Build and SHA-256-seal a ``SmartScriptManifest`` and its standalone script source."""
    return _build_fleet_manifest_with_timestamp(skill_id, version=version)


def _seed_manifest_payload(manifest: SmartScriptManifest) -> dict[str, Any]:
    # Runtime uses the optional provenance field for execution events, where
    # only live_execution and synthetic_test are valid. Keep seed status
    # separate and seal against the exact representation the loader reads.
    payload = manifest.to_dict()
    payload.pop("provenance")
    payload["seed_status"] = "seeded_unverified"
    payload["manifest_sha256"] = SmartScriptManifest.from_dict(payload).compute_sha256()
    return payload


def _is_v1_manifest_up_to_date(
    existing: SmartScriptManifest,
    script_path: Path,
    skill_id: str,
) -> bool:
    if int(existing.version) != 1:
        return False
    if existing.schema_version != FLEET_OPS_SCHEMA_VERSION:
        return False
    if existing.manifest_schema_version != FLEET_OPS_SCHEMA_VERSION:
        return False
    ok, _reason = existing.verify_integrity(script_path)
    if not ok:
        return False
    expected_manifest, _expected_source = _build_fleet_manifest_with_timestamp(
        skill_id,
        version=1,
        compiled_at_utc=existing.compiled_at_utc,
    )
    return (
        existing.manifest_sha256 == _seed_manifest_payload(expected_manifest)["manifest_sha256"]
        and existing.script_sha256 == expected_manifest.script_sha256
    )


# ---------------------------------------------------------------------------
# Materialization
# ---------------------------------------------------------------------------

_SKILL_LOCKS_GUARD = threading.Lock()
_SKILL_LOCKS: dict[tuple[str, str], threading.Lock] = {}


def _get_skill_lock(store_dir: Path, skill_id: str) -> threading.Lock:
    key = (str(store_dir.resolve()), skill_id)
    with _SKILL_LOCKS_GUARD:
        lock = _SKILL_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SKILL_LOCKS[key] = lock
        return lock


def materialize_fleet_skill(
    skill_id: str,
    store_dir: Path | str,
    *,
    overwrite: bool = False,
    refresh_if_stale: bool = False,
    auto_enable_verified: bool | None = None,
) -> tuple[SmartScriptManifest, Path, Path]:
    """Atomically materialize ``v1_script.py``, ``v1.manifest.json``, and ``active.json``.

    When ``overwrite=False`` and ``refresh_if_stale=True``:
    - Custom ``v2+`` active versions are preserved. Unresolved versions raise.
    - Up-to-date ``v1`` manifests are left untouched (no rewrite, ``mtime_ns`` preserved).
    - Refresh retains operator controls, health counters and rollback history.
    """
    manifest, manifest_path, script_path, _ = _materialize_fleet_skill(
        skill_id,
        Path(store_dir),
        overwrite=overwrite,
        refresh_if_stale=refresh_if_stale,
        auto_enable_verified=(
            (not refresh_if_stale) if auto_enable_verified is None else bool(auto_enable_verified)
        ),
    )
    return manifest, manifest_path, script_path


def _materialize_fleet_skill(
    skill_id: str,
    store_dir: Path,
    *,
    overwrite: bool,
    refresh_if_stale: bool,
    auto_enable_verified: bool = True,
) -> tuple[SmartScriptManifest, Path, Path, bool]:
    """Return the artifacts and whether this call installed or refreshed them."""
    get_fleet_spec(skill_id)
    skill_dir = store_dir / skill_id
    manifest_path = skill_dir / "v1.manifest.json"
    script_path = skill_dir / "v1_script.py"
    active_path = skill_dir / "active.json"

    with _get_skill_lock(store_dir, skill_id):
        existing = None
        if not overwrite and (active_path.exists() or any(skill_dir.glob("v*.manifest.json"))):
            store = SmartScriptStore(store_dir, include_builtin=False)
            try:
                if active_path.exists():
                    active = json.loads(active_path.read_text(encoding="utf-8"))
                    if not isinstance(active, dict) or active.get("skill_id", skill_id) != skill_id:
                        raise ValueError("invalid active pointer")
                    raw_version = active.get("active_version")
                    if not str(raw_version).isdigit():
                        raise ValueError("invalid active version")
                    version = int(raw_version)
                else:
                    version = store.get_active_version(skill_id)
                existing, current_path, current_script = store.load_manifest(skill_id, version)
                if version < 1 or existing.skill_id != skill_id or existing.version != version:
                    raise ValueError("active manifest identity mismatch")
                if version > 1:
                    valid, reason = existing.verify_integrity(current_script)
                    if not valid:
                        raise ValueError(reason)
                    return existing, current_path, current_script, False
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                raise ValueError(f"Cannot resolve active fleet skill {skill_id}: {exc}") from exc

            has_operator_hold = bool(existing.rollback_disabled) or bool(
                (existing.rollback_reason or "").strip()
            )
            if not refresh_if_stale or _is_v1_manifest_up_to_date(existing, script_path, skill_id):
                if (
                    auto_enable_verified
                    and not existing.enabled
                    and not has_operator_hold
                    and not existing.degraded
                ):
                    with _health_lock(skill_dir):
                        locked_state, _, _ = _health_snapshot(skill_dir, version)
                        if locked_state not in (
                            "retired",
                            "quarantined",
                            "invalid",
                            "degraded",
                            "stale_version",
                        ):
                            try:
                                locked_manifest, _, locked_script = store.load_manifest(
                                    skill_id, version
                                )
                                locked_ok, _ = locked_manifest.verify_integrity(locked_script)
                                raw_manifest = json.loads(
                                    current_path.read_text(encoding="utf-8")
                                )
                            except (OSError, ValueError, UnicodeDecodeError):
                                locked_ok = False
                                raw_manifest = None
                            if (
                                locked_ok
                                and not locked_manifest.degraded
                                and not locked_manifest.enabled
                                and isinstance(raw_manifest, dict)
                                and not raw_manifest.get("rollback_disabled")
                                and not str(raw_manifest.get("rollback_reason") or "").strip()
                            ):
                                raw_manifest["enabled"] = True
                                _atomic_write_json(current_path, raw_manifest)
                                try:
                                    refresh_capability_index(store_dir)
                                except (OSError, ValueError, RuntimeError) as exc:
                                    logger.warning(
                                        "refresh_capability_index failed for %s: %s",
                                        store_dir,
                                        exc,
                                    )
                                existing.enabled = True
                                return existing, current_path, current_script, True
                return existing, current_path, current_script, False

        manifest, script_source = build_fleet_manifest(skill_id, version=1)
        if existing is not None:
            with _health_lock(skill_dir):
                cur_state, _, _ = _health_snapshot(skill_dir, int(existing.version))
                try:
                    locked_existing, _, locked_script = store.load_manifest(
                        skill_id, int(existing.version)
                    )
                    existing_integrity_ok, _existing_reason = locked_existing.verify_integrity(
                        locked_script
                    )
                except (OSError, ValueError, UnicodeDecodeError):
                    locked_existing = existing
                    existing_integrity_ok = False
                has_operator_hold = bool(locked_existing.rollback_disabled) or bool(
                    (locked_existing.rollback_reason or "").strip()
                )
                if (
                    auto_enable_verified
                    and not locked_existing.enabled
                    and existing_integrity_ok
                    and not has_operator_hold
                    and cur_state
                    not in ("retired", "quarantined", "invalid", "degraded", "stale_version")
                    and not locked_existing.degraded
                ):
                    manifest.enabled = True
                else:
                    manifest.enabled = locked_existing.enabled
                manifest.rollback_disabled = locked_existing.rollback_disabled
                manifest.rollback_reason = locked_existing.rollback_reason
                if overwrite:
                    manifest.degraded = False
                    manifest.consecutive_failures = 0
                else:
                    manifest.degraded = locked_existing.degraded
                    manifest.consecutive_failures = locked_existing.consecutive_failures
                _atomic_write_text(script_path, script_source)
                payload = _seed_manifest_payload(manifest)
                _atomic_write_json(manifest_path, payload)
        else:
            _atomic_write_text(script_path, script_source)
            payload = _seed_manifest_payload(manifest)
            _atomic_write_json(manifest_path, payload)
        if overwrite or not active_path.exists():
            with _health_lock(skill_dir):
                active_payload: dict[str, Any] = {
                    "skill_id": skill_id,
                    "active_version": 1,
                    "consecutive_failures": 0,
                }
                sync_health_record_fields(active_payload, "healthy", skill_id=skill_id)
                _atomic_write_json(active_path, active_payload)
                health_path = skill_dir / "health.json"
                if overwrite and health_path.is_file():
                    try:
                        health_data = _read_state_file(health_path)
                    except (OSError, ValueError):
                        health_data = {}
                    sync_health_record_fields(health_data, "healthy", skill_id=skill_id)
                    health_data.update(
                        {
                            "version": 1,
                            "consecutive_failures": 0,
                            "transient_failures": 0,
                            "structural_failures": 0,
                            "cooling_until_utc": "",
                            "half_open_probe": False,
                            "last_recovery_utc": _utc_now_iso(),
                        }
                    )
                    versions_map = health_data.get("versions")
                    if isinstance(versions_map, dict):
                        v1_entry = versions_map.get("1")
                        if not isinstance(v1_entry, dict):
                            v1_entry = {}
                        v1_entry["consecutive_failures"] = 0
                        v1_entry["degraded"] = False
                        versions_map["1"] = v1_entry
                    _atomic_write_json(health_path, health_data)
                if overwrite:
                    try:
                        refresh_capability_index(store_dir)
                    except (OSError, ValueError, RuntimeError) as exc:
                        logger.warning(
                            "refresh_capability_index failed for %s: %s",
                            store_dir,
                            exc,
                        )
        return SmartScriptManifest.from_dict(payload), manifest_path, script_path, True


def materialize_fleet_scripts(
    store_dir: Path | str,
    *,
    skill_id: str | None = None,
    skill_ids: Sequence[str] | None = None,
    overwrite: bool = False,
    refresh_if_stale: bool = False,
    auto_enable_verified: bool | None = None,
) -> dict[str, dict[str, Any]]:
    """Materialize all (or selected) fleet SmartScripts into ``store_dir``."""
    if skill_id is not None and skill_ids is not None:
        raise ValueError("Pass either skill_id or skill_ids, not both")
    if skill_id is not None:
        targets = [skill_id]
    elif skill_ids is not None:
        targets = list(skill_ids)
    else:
        targets = list(FLEET_SKILL_IDS)
    effective_auto_enable = (
        (not refresh_if_stale) if auto_enable_verified is None else bool(auto_enable_verified)
    )
    summary: dict[str, dict[str, Any]] = {}
    for sid in targets:
        manifest, manifest_path, script_path, changed = _materialize_fleet_skill(
            sid,
            Path(store_dir),
            overwrite=overwrite,
            refresh_if_stale=refresh_if_stale,
            auto_enable_verified=effective_auto_enable,
        )
        summary[sid] = {
            "changed": changed,
            "enabled": manifest.enabled and not manifest.rollback_disabled and not manifest.degraded,
            "version": manifest.version,
            "manifest_path": str(manifest_path),
            "script_path": str(script_path),
            "manifest_sha256": manifest.manifest_sha256,
            "script_sha256": manifest.script_sha256,
        }
    return summary


# ---------------------------------------------------------------------------
# Deterministic 0-token repair strategy
# ---------------------------------------------------------------------------


def build_fleet_repair_callback(
    flag_hints: dict[str, str] | None = None,
    *,
    catalog_fn: Callable[[], dict[str, FleetScriptSpec]] | None = None,
) -> RepairStrategy:
    """Return a deterministic 0-token ``RepairStrategy`` for drifted flags, timeouts, and retries."""
    merged_hints: dict[str, str] = {}
    get_cat = catalog_fn if catalog_fn is not None else _get_catalog
    for spec in get_cat().values():
        merged_hints.update(spec.default_flag_hints)
    if flag_hints:
        merged_hints.update(flag_hints)

    def _repair(ctx: StepFailureContext, manifest: SmartScriptManifest) -> RepairProposal | None:
        return propose_deterministic_repair(
            ctx,
            flag_hints=merged_hints,
            strategy_name="fleet_deterministic_repair",
        )

    return _repair


# ---------------------------------------------------------------------------
# Guarded execution entrypoint & receipt aggregation
# ---------------------------------------------------------------------------


def heal_fleet_scripts(
    repo_root: Path | str,
    *,
    store_dir: Path | str | None = None,
    heal: bool = True,
) -> dict[str, Any]:
    """Run deterministic SmartScriptCanary recovery across the built-in fleet skills."""
    from fractalpus.smartscripts.canary import run_smartscript_canary

    return run_smartscript_canary(
        repo_root,
        store_dir=store_dir,
        heal=heal,
        skill_ids=FLEET_SKILL_IDS,
    )


def _evaluate_pre_pr_anti_theater_gate(
    effective_inputs: Mapping[str, Any],
    *,
    dry_run: bool,
) -> dict[str, Any] | None:
    if dry_run:
        return None
    if effective_inputs.get("skip_anti_theater") is True:
        return make_skipped_anti_theater_verdict(skip_reason="skip_anti_theater=True")
    gate_root = effective_inputs.get("repo_root") or "."
    gate_base = effective_inputs.get("base_ref") or None
    return run_pre_pr_anti_theater_gate(
        gate_root,
        base_ref=str(gate_base) if gate_base else None,
        include_tests=effective_inputs.get("include_tests") is True,
    )


def run_fleet_script(
    skill_id: str,
    inputs: dict[str, Any] | None = None,
    *,
    store_dir: Path | str = ".ops/smartscripts",
    sandbox: Path | str | None = None,
    dry_run: bool = False,
    auto_heal: bool = False,
    flag_hints: dict[str, str] | None = None,
    version: int | None = None,
    callable_registry: dict[str, Callable[..., Any]] | None = None,
    materialize_skill_fn: Callable[..., Any] | None = None,
    repair_callback_fn: Callable[..., RepairStrategy] | None = None,
    runtime_cls: type[SmartScriptRuntime] | None = None,
    healer_cls: type[SelfHealingEngine] | None = None,
) -> SmartScriptExecutionReceipt:
    """Materialize (if needed) and execute a Fleet-Ops SmartScript via ``SmartScriptRuntime``."""
    mat_fn = materialize_skill_fn if materialize_skill_fn is not None else materialize_fleet_skill
    mat_fn(skill_id, store_dir, overwrite=False)

    effective_inputs: dict[str, Any] = dict(inputs or {})
    if sandbox is not None:
        resolved_sandbox = Path(sandbox).resolve()
        if effective_inputs.get("repo_root") and Path(effective_inputs["repo_root"]).resolve() != resolved_sandbox:
            raise ValueError(
                f"repo_root {effective_inputs['repo_root']!r} conflicts with sandbox {str(resolved_sandbox)!r}"
            )
        effective_inputs["repo_root"] = str(resolved_sandbox)
    effective_dry_run = bool(dry_run) or (effective_inputs.get("dry_run") is True)
    if effective_dry_run or "dry_run" not in effective_inputs:
        effective_inputs["dry_run"] = effective_dry_run

    reachability_verdict: dict[str, Any] | None = None
    anti_theater_verdict: dict[str, Any] | None = None
    if skill_id == "pre-pr-verify" and not effective_dry_run:
        if effective_inputs.get("skip_reachability_gate") is not True:
            gate_root = effective_inputs.get("repo_root") or "."
            gate_base = effective_inputs.get("base_ref") or None
            reachability_verdict = run_pre_pr_reachability_gate(
                gate_root,
                base_ref=str(gate_base) if gate_base else None,
            )
            if not reachability_verdict["ok"]:
                msg = format_reachability_failure(reachability_verdict)
                return SmartScriptExecutionReceipt(
                    receipt_id=f"reachability-{uuid.uuid4().hex[:12]}",
                    timestamp_utc=_utc_now_iso(),
                    skill_id=skill_id,
                    version=int(version or 1),
                    workflow_name="pre-pr-verify",
                    execution_mode="pre_pr_reachability_gate",
                    hit_or_miss="miss",
                    success=False,
                    fallback_reason=msg,
                    error_details={
                        "error_code": "reachability_gate_failed",
                        "message": msg,
                        "unreachable_modules": list(reachability_verdict["unreachable_modules"]),
                        "reachability_gate": reachability_verdict,
                    },
                    outputs={
                        "ok": False,
                        "reachability_gate": reachability_verdict,
                    },
                    latency_ms=float(reachability_verdict["elapsed_ms"]),
                )

        anti_theater_verdict = _evaluate_pre_pr_anti_theater_gate(
            effective_inputs,
            dry_run=effective_dry_run,
        )
        if (
            anti_theater_verdict is not None
            and not anti_theater_verdict["skipped"]
            and not anti_theater_verdict["ok"]
        ):
            msg = format_anti_theater_failure(anti_theater_verdict)
            failed_outputs: dict[str, Any] = {
                "ok": False,
                "anti_theater_gate": anti_theater_verdict,
            }
            if reachability_verdict is not None:
                failed_outputs["reachability_gate"] = reachability_verdict
            return SmartScriptExecutionReceipt(
                receipt_id=f"anti-theater-{uuid.uuid4().hex[:12]}",
                timestamp_utc=_utc_now_iso(),
                skill_id=skill_id,
                version=int(version or 1),
                workflow_name="pre-pr-verify",
                execution_mode="pre_pr_anti_theater_gate",
                hit_or_miss="miss",
                success=False,
                fallback_reason=msg,
                error_details={
                    "error_code": "anti_theater_gate_failed",
                    "message": msg,
                    "findings": list(anti_theater_verdict["findings"]),
                    "anti_theater_gate": anti_theater_verdict,
                },
                outputs=failed_outputs,
                latency_ms=float(anti_theater_verdict["elapsed_ms"]),
            )

    repair_fn = repair_callback_fn if repair_callback_fn is not None else build_fleet_repair_callback
    h_cls = healer_cls if healer_cls is not None else SelfHealingEngine
    r_cls = runtime_cls if runtime_cls is not None else SmartScriptRuntime

    healer = (
        h_cls(
            repair_callback=repair_fn(flag_hints),
            flag_hints=flag_hints,
        )
        if auto_heal
        else None
    )
    runtime = r_cls(
        store_dir=store_dir,
        callable_registry=dict(callable_registry or {}),
        healer=healer,
    )
    receipt = runtime.run(
        skill_id,
        effective_inputs,
        version=version,
        auto_heal=auto_heal,
        dry_run=effective_dry_run,
    )
    if reachability_verdict is not None:
        receipt.outputs["reachability_gate"] = reachability_verdict
    if anti_theater_verdict is not None:
        receipt.outputs["anti_theater_gate"] = anti_theater_verdict
    return receipt


def dispatch_smartscript(
    pack_id: str,
    inputs: dict[str, Any] | None = None,
    *,
    store_dir: Path | str = ".ops/smartscripts",
    dry_run: bool = False,
    persist_receipt: bool = False,
    dispatcher_cls: type[UnifiedSmartScriptDispatcher] | None = None,
) -> UnifiedDispatchReceipt:
    """Dispatch any compiled, declarative ``smartscript.v2``, or ``ops_pack`` skill via one contract."""
    effective_inputs: dict[str, Any] = dict(inputs or {})
    effective_dry_run = bool(dry_run) or (effective_inputs.get("dry_run") is True)

    reachability_verdict: dict[str, Any] | None = None
    anti_theater_verdict: dict[str, Any] | None = None
    if pack_id == "pre-pr-verify" and not effective_dry_run:
        if effective_inputs.get("skip_reachability_gate") is not True:
            gate_root = effective_inputs.get("repo_root") or "."
            gate_base = effective_inputs.get("base_ref") or None
            reachability_verdict = run_pre_pr_reachability_gate(
                gate_root,
                base_ref=str(gate_base) if gate_base else None,
            )
            if not reachability_verdict["ok"]:
                msg = format_reachability_failure(reachability_verdict)
                return UnifiedDispatchReceipt(
                    ok=False,
                    skill_id=pack_id,
                    requested_id=pack_id,
                    pack_format="compiled_skill",
                    status="failed",
                    error_code="reachability_gate_failed",
                    error=msg,
                    dry_run=False,
                    latency_ms=float(reachability_verdict["elapsed_ms"]),
                    output={
                        "ok": False,
                        "reachability_gate": reachability_verdict,
                    },
                )

        anti_theater_verdict = _evaluate_pre_pr_anti_theater_gate(
            effective_inputs,
            dry_run=effective_dry_run,
        )
        if (
            anti_theater_verdict is not None
            and not anti_theater_verdict["skipped"]
            and not anti_theater_verdict["ok"]
        ):
            msg = format_anti_theater_failure(anti_theater_verdict)
            failed_output: dict[str, Any] = {
                "ok": False,
                "anti_theater_gate": anti_theater_verdict,
            }
            if reachability_verdict is not None:
                failed_output["reachability_gate"] = reachability_verdict
            return UnifiedDispatchReceipt(
                ok=False,
                skill_id=pack_id,
                requested_id=pack_id,
                pack_format="compiled_skill",
                status="failed",
                error_code="anti_theater_gate_failed",
                error=msg,
                dry_run=False,
                latency_ms=float(anti_theater_verdict["elapsed_ms"]),
                output=failed_output,
            )

    d_cls = dispatcher_cls if dispatcher_cls is not None else UnifiedSmartScriptDispatcher
    dispatcher = d_cls(store_dir=store_dir)
    receipt = dispatcher.run(
        pack_id,
        inputs,
        dry_run=dry_run,
        persist_receipt=persist_receipt,
    )
    if reachability_verdict is not None or anti_theater_verdict is not None:
        merged_output = dict(receipt.output or {})
        if reachability_verdict is not None:
            merged_output["reachability_gate"] = reachability_verdict
        if anti_theater_verdict is not None:
            merged_output["anti_theater_gate"] = anti_theater_verdict
        return replace(receipt, output=merged_output)
    return receipt


def audit_fleet_pack_reachability(
    *,
    store_dir: Path | str = ".ops/smartscripts",
    receipt_log_path: Path | str | None = None,
    dispatcher_cls: type[UnifiedSmartScriptDispatcher] | None = None,
) -> dict[str, Any]:
    """Audit active, runnable_dormant, broken, and quarantined SmartScript packs."""
    d_cls = dispatcher_cls if dispatcher_cls is not None else UnifiedSmartScriptDispatcher
    dispatcher = d_cls(
        store_dir=store_dir,
        receipt_log_path=receipt_log_path,
    )
    return dispatcher.audit_pack_reachability(receipt_log_path=receipt_log_path)


def verify_fleet_script_replay(
    skill_id: str,
    runner: Callable[[Path, Mapping[str, Any]], Any],
    *,
    baseline_profile: Mapping[str, Any] | None = None,
    replay_profile: Mapping[str, Any] | None = None,
    normalize_line_endings: bool = True,
    work_root: Path | str | None = None,
) -> ReplayVerdictReceipt:
    """Run paired sandbox determinism and SHA-384 replay verification for a fleet SmartScript."""
    return verify_sandbox_replay(
        skill_id,
        runner,
        baseline_profile=baseline_profile,
        replay_profile=replay_profile,
        normalize_line_endings=normalize_line_endings,
        work_root=work_root,
    )
