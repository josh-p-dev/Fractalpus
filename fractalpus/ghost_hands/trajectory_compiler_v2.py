"""Trajectory-to-SmartScript $0 Compiler v2.

Orchestrates the self-registering drop-in cell pipeline from
:mod:`fractalpus.ghost_hands.trajectory_cells` to compile redacted Ghost Hands
trajectories into schema-validated ``smartscript.v2`` Hybrid DAG packs with:

- Automatic parameterization of dynamic inputs and URL segments (zero plaintext secrets).
- Loop synthesis with explicit bounded ``loop_predicate`` specs.
- Hosted ``jev-1.16.0`` drift fallback hook wiring keyed by emitted ``node_id``.
- Deterministic replay verification and parity receipt generation.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.trajectory_cells import (
    CellContext,
    CellRegistry,
    get_default_registry,
    list_cells,
)
from fractalpus.ghost_hands.trajectory_cells.jev_fallback_hook import (
    JevFallbackHookCell,
    build_fallback_hooks,
    dispatch_jev_fallback,
)
from fractalpus.ghost_hands.trajectory_cells.loop_synthesizer import (
    LoopPolicy,
    LoopSynthesizerCell,
    synthesize_loops,
)
from fractalpus.ghost_hands.trajectory_cells.parameterizer import (
    ParameterizerCell,
    parameterize_trajectory,
)
from fractalpus.ghost_hands.trajectory_cells.replay_verifier import (
    ReplayParityReceipt,
    ReplayVerifierCell,
    verify_compiled_pack,
)
from fractalpus.ghost_hands.trajectory_distiller import (
    COST_TIER_LOCAL,
    DRIFT_HEAL_FALLBACK,
    SMARTSCRIPT_SCHEMA_VERSION,
    _determine_effect_class,
    _slugify,
    validate_smartscript_v2_pack,
)
from fractalpus.ghost_hands.trajectory_recorder import (
    TrajectoryRecord,
    detect_hard_wall,
    redact_trajectory_record,
)
from fractalpus.smartscripts.dag import (
    DagPlan,
    DagValidationError,
    canonical_hash,
)

COMPILER_VERSION = "2.0.0"

_STAGE_ORDER: tuple[str, ...] = ("parameterize", "synthesize_loops", "fallback_hooks")

_BUILTIN_CELL_TYPES = (
    ParameterizerCell,
    LoopSynthesizerCell,
    JevFallbackHookCell,
    ReplayVerifierCell,
)


def _extract_redacted_record(trajectory: Any) -> TrajectoryRecord:
    """Normalize a ``TrajectoryRecord`` or raw mapping into a redacted record."""
    if isinstance(trajectory, TrajectoryRecord):
        return redact_trajectory_record(trajectory)
    if isinstance(trajectory, Mapping):
        return redact_trajectory_record(dict(trajectory))
    raise TypeError(
        f"Expected TrajectoryRecord or Mapping, got {type(trajectory).__name__}"
    )


def _validate_output_path(path: str | Path) -> Path:
    """Reject paths containing NUL bytes, UNC prefixes, or ``..`` traversal."""
    raw = str(path)
    if "\x00" in raw:
        raise ValueError("Output path must not contain NUL bytes.")
    if raw.startswith(("\\\\", "//")):
        raise ValueError("UNC output paths are not allowed.")
    parts = Path(raw).parts
    if ".." in parts:
        raise ValueError("Output path must not contain '..' traversal segments.")
    return Path(raw)


def _extract_node_id(step: Mapping[str, Any], pos: int, used_node_ids: set[str]) -> str:
    idx_raw = step.get("index", pos)
    try:
        step_index = int(idx_raw)
    except (TypeError, ValueError):
        step_index = pos

    phase = str(step.get("phase") or "act").strip().lower()
    action = str(step.get("action") or phase or "step").strip()
    action_slug = _slugify(action, fallback="step")

    node_id = f"step_{step_index:03d}_{action_slug}"
    if node_id in used_node_ids:
        node_id = f"step_{pos:03d}_{action_slug}_{len(used_node_ids)}"
    used_node_ids.add(node_id)
    return node_id


def _normalize_fallback_hooks(
    raw_hooks: Mapping[str, Any],
    node_id_by_step_index: Mapping[int, str],
    valid_node_ids: set[str],
    nodes: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Ensure ``fallback_hooks`` is keyed by emitted ``node_id``."""
    normalized: dict[str, dict[str, Any]] = {}
    for key, value in raw_hooks.items():
        if not isinstance(value, Mapping):
            continue
        hook = copy.deepcopy(dict(value))
        target_id = str(key)
        if target_id not in valid_node_ids:
            try:
                idx = int(target_id)
            except (TypeError, ValueError):
                idx = None
            if idx is not None and idx in node_id_by_step_index:
                target_id = node_id_by_step_index[idx]
            elif "step_index" in hook:
                try:
                    hook_idx = int(hook["step_index"])
                except (TypeError, ValueError):
                    hook_idx = None
                if hook_idx is not None and hook_idx in node_id_by_step_index:
                    target_id = node_id_by_step_index[hook_idx]
        if target_id in valid_node_ids:
            hook["node_id"] = target_id
            normalized[target_id] = hook

    for node in nodes:
        node_id = str(node["id"])
        spec = node.get("spec") if isinstance(node.get("spec"), dict) else node
        existing_hook = spec.get("fallback_hook")
        if node_id not in normalized and isinstance(existing_hook, Mapping):
            hook_copy = copy.deepcopy(dict(existing_hook))
            hook_copy["node_id"] = node_id
            normalized[node_id] = hook_copy
        elif node_id in normalized and not isinstance(spec.get("fallback_hook"), Mapping):
            hook_copy = copy.deepcopy(normalized[node_id])
            spec["fallback_hook"] = hook_copy
            node["fallback_hook"] = copy.deepcopy(hook_copy)

    return normalized


@dataclass
class CompiledSmartScriptV2:
    """Result of compiling a trajectory with :class:`TrajectoryCompilerV2`."""

    pack: dict[str, Any]
    parameters: dict[str, dict[str, Any]]
    loop_specs: list[dict[str, Any]]
    fallback_hooks: dict[str, dict[str, Any]]
    provenance_sha256: str
    compiler_version: str = COMPILER_VERSION
    registered_cells: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable deep copy of this compilation result."""
        return {
            "pack": copy.deepcopy(self.pack),
            "parameters": copy.deepcopy(self.parameters),
            "loop_specs": copy.deepcopy(self.loop_specs),
            "fallback_hooks": copy.deepcopy(self.fallback_hooks),
            "provenance_sha256": self.provenance_sha256,
            "compiler_version": self.compiler_version,
            "registered_cells": list(self.registered_cells),
        }


class TrajectoryCompilerV2:
    """Self-registering cell-pipeline compiler targeting ``smartscript.v2``."""

    def __init__(self, *, registry: CellRegistry | None = None) -> None:
        self._registry = registry if registry is not None else get_default_registry()

    def compile(
        self,
        trajectory: Any,
        *,
        pack_name: str | None = None,
        loop_policy: LoopPolicy | None = None,
        extra_params: Mapping[str, Any] | None = None,
    ) -> CompiledSmartScriptV2:
        """Compile a ``TrajectoryRecord`` or raw mapping into a validated ``smartscript.v2`` pack."""
        redacted = _extract_redacted_record(trajectory)
        resolved_pack_name = (
            pack_name.strip()
            if isinstance(pack_name, str) and pack_name.strip()
            else (
                redacted.name.strip()
                or redacted.trajectory_id.strip()
                or "smartscript_pack"
            )
        )
        plan_id = _slugify(resolved_pack_name, fallback="smartscript_pack")

        context = CellContext(
            trajectory=redacted,
            pack_name=resolved_pack_name,
            parameters={},
            steps=[],
            loop_specs=[],
            fallback_hooks={},
            metadata={"loop_policy": loop_policy},
            extra_params=dict(extra_params) if extra_params is not None else {},
        )

        # Keep direct cell helpers statically reachable while honoring dynamic registry execution.
        _ = (
            _BUILTIN_CELL_TYPES,
            list_cells,
            parameterize_trajectory,
            synthesize_loops,
            build_fallback_hooks,
            dispatch_jev_fallback,
        )

        registered_cells: list[str] = []
        for stage in _STAGE_ORDER:
            for cell in self._registry.list_cells(stage=stage):
                cell.apply(context)
                registered_cells.append(str(cell.cell_id))

        nodes: list[dict[str, Any]] = []
        topo_order: list[str] = []
        tier_b_pause_steps: list[str] = []
        used_node_ids: set[str] = set()
        node_id_by_step_index: dict[int, str] = {}
        prev_node_id: str | None = None

        for pos, raw_step in enumerate(context.steps):
            step = dict(raw_step) if isinstance(raw_step, Mapping) else {}
            idx_raw = step.get("index", pos)
            try:
                step_index = int(idx_raw)
            except (TypeError, ValueError):
                step_index = pos

            phase = str(step.get("phase") or "act").strip().lower()
            action = str(step.get("action") or phase or "step").strip()
            action_slug = _slugify(action, fallback="step")
            effect_class, idempotent = _determine_effect_class(action_slug, phase)

            node_id = _extract_node_id(step, pos, used_node_ids)
            node_id_by_step_index[step_index] = node_id

            wall_hit, wall_id = detect_hard_wall(step)
            requires_tier_b_pause = bool(step.get("requires_tier_b_pause", False) or wall_hit)
            hard_wall_id = str(wall_id or step.get("hard_wall_id") or "")
            if requires_tier_b_pause:
                tier_b_pause_steps.append(node_id)

            depends_on = [prev_node_id] if prev_node_id is not None else []
            prev_node_id = node_id

            spec: dict[str, Any] = {
                "callable": f"ghost_hands.step.{action_slug}",
                "effect_class": effect_class,
                "idempotent": idempotent,
                "index": step_index,
                "phase": phase,
                "action": action,
                "loop_predicate": copy.deepcopy(step.get("loop_predicate")),
                "fallback_hook": copy.deepcopy(step.get("fallback_hook")),
                "requires_tier_b_pause": requires_tier_b_pause,
                "hard_wall_id": hard_wall_id,
                "expected_post_state": copy.deepcopy(
                    dict(step.get("expected_post_state") or {})
                    if isinstance(step.get("expected_post_state"), Mapping)
                    else {}
                ),
                "verified_delta": copy.deepcopy(
                    dict(step.get("verified_delta") or {})
                    if isinstance(step.get("verified_delta"), Mapping)
                    else {}
                ),
                "url_template": str(step.get("url_template") or ""),
                "value_template": str(step.get("value_template") or ""),
                "selector": str(step.get("selector") or ""),
                "uia_anchor": copy.deepcopy(step.get("uia_anchor")),
                "dom_anchor": copy.deepcopy(step.get("dom_anchor")),
                "hotkey": str(step.get("hotkey") or ""),
                "input_name": str(step.get("input_name") or ""),
                "is_secret": bool(step.get("is_secret", False)),
            }
            node: dict[str, Any] = {
                "id": node_id,
                "kind": "det",
                "depends_on": depends_on,
                "optional_stub": False,
                "spec": spec,
                # Mirror key fields at top level for consumers reading node directly.
                **{k: copy.deepcopy(v) for k, v in spec.items() if k != "callable"},
            }
            nodes.append(node)
            topo_order.append(node_id)

        valid_node_ids = set(topo_order)
        fallback_hooks = _normalize_fallback_hooks(
            context.fallback_hooks,
            node_id_by_step_index,
            valid_node_ids,
            nodes,
        )

        parameters = copy.deepcopy(context.parameters)
        inputs: dict[str, Any] = {}
        for param_name, spec in parameters.items():
            if not isinstance(spec, Mapping):
                continue
            inputs[param_name] = None if spec.get("secret") else copy.deepcopy(spec.get("default"))

        loop_specs = copy.deepcopy(context.loop_specs)
        redaction_summary = (
            copy.deepcopy(dict(redacted.redaction_summary))
            if isinstance(redacted.redaction_summary, Mapping)
            else {}
        )

        pack_body_for_hash = {
            "schema_version": SMARTSCRIPT_SCHEMA_VERSION,
            "plan_id": plan_id,
            "name": resolved_pack_name,
            "nodes": nodes,
            "topo_order": topo_order,
            "inputs": inputs,
            "parameters": parameters,
            "loop_specs": loop_specs,
            "fallback_hooks": fallback_hooks,
            "compiler_version": COMPILER_VERSION,
        }
        provenance_sha256 = canonical_hash(pack_body_for_hash)

        pack: dict[str, Any] = {
            "schema_version": SMARTSCRIPT_SCHEMA_VERSION,
            "plan_id": plan_id,
            "name": resolved_pack_name,
            "nodes": nodes,
            "topo_order": topo_order,
            "inputs": inputs,
            "parameters": parameters,
            "metadata": {
                "compiler_version": COMPILER_VERSION,
                "cost_tier": COST_TIER_LOCAL,
                "replay_cost_usd": 0.0,
                "drift_heal_fallback": dict(DRIFT_HEAL_FALLBACK),
                "loop_specs": loop_specs,
                "fallback_hooks": fallback_hooks,
                "registered_cells": list(registered_cells),
                "tier_b_pause_steps": tier_b_pause_steps,
                "redaction_summary": redaction_summary,
                "provenance_sha256": provenance_sha256,
            },
        }

        # Strict schema validation.
        DagPlan.from_dict(pack)
        is_valid, reason = validate_smartscript_v2_pack(pack)
        if not is_valid:
            raise DagValidationError(f"Invalid smartscript.v2 pack: {reason}")

        return CompiledSmartScriptV2(
            pack=pack,
            parameters=parameters,
            loop_specs=loop_specs,
            fallback_hooks=fallback_hooks,
            provenance_sha256=provenance_sha256,
            compiler_version=COMPILER_VERSION,
            registered_cells=registered_cells,
        )

    def compile_to_file(
        self,
        trajectory: Any,
        path: str | Path | None = None,
        *,
        pack_name: str | None = None,
        loop_policy: LoopPolicy | None = None,
        extra_params: Mapping[str, Any] | None = None,
    ) -> Path:
        """Compile a trajectory and atomically write the ``smartscript.v2`` JSON pack to disk."""
        compiled = self.compile(
            trajectory,
            pack_name=pack_name,
            loop_policy=loop_policy,
            extra_params=extra_params,
        )
        target_path = (
            _validate_output_path(path)
            if path is not None
            else Path(f"{compiled.pack['plan_id']}.smartscript.v2.json")
        )
        target_path.parent.mkdir(parents=True, exist_ok=True)

        payload = json.dumps(compiled.pack, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            dir=str(target_path.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return target_path

    def verify_replay(
        self,
        compiled_or_pack: CompiledSmartScriptV2 | Mapping[str, Any],
        *,
        trajectory: Any = None,
        inputs: Mapping[str, Any] | None = None,
        executor: Callable[..., Any] | None = None,
        jev_fallback_fn: Callable[..., Any] | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
        approved_steps: Iterable[str | int] | None = None,
    ) -> ReplayParityReceipt:
        """Verify replay parity of a compiled SmartScript v2 pack."""
        pack = (
            compiled_or_pack.pack
            if isinstance(compiled_or_pack, CompiledSmartScriptV2)
            else compiled_or_pack
        )
        return verify_compiled_pack(
            pack,
            trajectory=trajectory,
            inputs=inputs,
            executor=executor,
            jev_fallback_fn=jev_fallback_fn,
            ask_pack_fn=ask_pack_fn,
            approved_steps=approved_steps,
        )


def compile_trajectory_v2(
    trajectory: Any,
    *,
    pack_name: str | None = None,
    loop_policy: LoopPolicy | None = None,
    extra_params: Mapping[str, Any] | None = None,
) -> CompiledSmartScriptV2:
    """Convenience wrapper around :meth:`TrajectoryCompilerV2.compile`."""
    return TrajectoryCompilerV2().compile(
        trajectory,
        pack_name=pack_name,
        loop_policy=loop_policy,
        extra_params=extra_params,
    )


def verify_trajectory_replay_v2(
    compiled_or_pack: CompiledSmartScriptV2 | Mapping[str, Any],
    **kwargs: Any,
) -> ReplayParityReceipt:
    """Convenience wrapper around :meth:`TrajectoryCompilerV2.verify_replay`."""
    return TrajectoryCompilerV2().verify_replay(compiled_or_pack, **kwargs)


__all__ = [
    "COMPILER_VERSION",
    "CompiledSmartScriptV2",
    "TrajectoryCompilerV2",
    "compile_trajectory_v2",
    "verify_trajectory_replay_v2",
]
