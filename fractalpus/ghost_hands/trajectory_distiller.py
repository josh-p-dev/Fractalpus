"""Pure-stdlib trajectory distiller targeting ``smartscript.v2`` Hybrid DAGs.

Converts redacted Ghost Hands trajectories (``TrajectoryRecord`` or raw
mappings passed through ``redact_trajectory_record``) into deterministic,
schema-validated ``smartscript.v2`` packs with:

- Zero plaintext secret bytes on disk or in emitted packs.
- Parameterized ``{{param}}`` and runtime-only ``{{secret_param}}`` templates.
- Automatic Tier B hard-wall pause enforcement via ``detect_hard_wall``.
- Deterministic ``$0.00`` local dry-run replay with post-state verification
  and drift fallback metadata pointing at hosted ``jev-1.16.0``.
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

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

SMARTSCRIPT_SCHEMA_VERSION = "smartscript.v2"
COST_TIER_LOCAL = "$0.00_local_deterministic"
DRIFT_HEAL_FALLBACK: dict[str, str] = {
    "provider": "hosted_jev_1.16.0",
    "trigger": "ui_layout_drift",
}

_MUTATING_ACTIONS: frozenset[str] = frozenset(
    {
        "act",
        "submit",
        "click",
        "double_click",
        "right_click",
        "type",
        "fill",
        "input",
        "delete",
        "remove",
        "post",
        "send",
        "write",
        "press",
        "hotkey",
        "select",
        "check",
        "uncheck",
        "upload",
        "navigate",
        "goto",
        "open",
        "purchase",
        "pay",
        "publish",
    }
)
_PURE_ACTIONS: frozenset[str] = frozenset(
    {
        "observe",
        "ground",
        "verify_delta",
        "verify",
        "read",
        "inspect",
        "snapshot",
        "assert",
        "check_state",
        "find",
        "locate",
    }
)
_PURE_PHASES: frozenset[str] = frozenset({"observe", "ground", "verify_delta"})
_IDEMPOTENT_MUTATING_ACTIONS: frozenset[str] = frozenset(
    {"fill", "input", "type", "navigate", "goto", "open", "select", "check", "uncheck"}
)
_INPUT_ACTIONS: frozenset[str] = frozenset({"input", "type", "fill", "navigate", "goto", "open"})
_URL_ACTIONS: frozenset[str] = frozenset({"navigate", "goto", "open", "visit", "load_url"})

_PARAM_TOKEN_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
_EXACT_TOKEN_RE = re.compile(r"^\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}$")
_SECRET_KEY_RE = re.compile(
    r"(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|ssh[_-]?key|cookie|set[_-]?cookie|authorization|"
    r"bearer|jwt|credential|auth[_-]?code|otp|totp|mfa|cvv|pin|ssn)",
    re.IGNORECASE,
)


def _slugify(value: str, fallback: str = "workflow") -> str:
    slug = re.sub(r"[^a-z0-9_]+", "_", str(value).strip().lower())
    slug = re.sub(r"_+", "_", slug).strip("_")
    return slug or fallback


def _is_secret_key(name: str) -> bool:
    if not name:
        return False
    return bool(_SECRET_KEY_RE.search(name))


def _normalize_secret_param_name(name: str) -> str:
    base = _slugify(name, fallback="value")
    while base.startswith("secret_"):
        base = base[len("secret_") :]
    base = base or "value"
    return f"secret_{base}"


def _normalize_non_secret_param_name(name: str, fallback: str = "value") -> str:
    return _slugify(name, fallback=fallback)


def _determine_effect_class(action_slug: str, phase: str) -> tuple[str, bool]:
    if action_slug in _PURE_ACTIONS:
        return "pure", True
    if action_slug in _MUTATING_ACTIONS:
        return "mutating", action_slug in _IDEMPOTENT_MUTATING_ACTIONS
    if phase in _PURE_PHASES:
        return "pure", True
    return "mutating", False


def _validate_output_path(path: str | Path) -> Path:
    raw = str(path)
    if "\x00" in raw:
        raise ValueError("Output path must not contain NUL bytes")
    if raw.startswith(("\\\\", "//")):
        raise ValueError(f"Output path must not be a UNC or device path: {raw!r}")
    candidate = Path(raw)
    if ".." in candidate.parts:
        raise ValueError(f"Output path must not contain '..' traversal segments: {raw!r}")
    return candidate


def _step_to_dict(step: Any) -> dict[str, Any]:
    if hasattr(step, "to_dict") and callable(step.to_dict):
        data = step.to_dict()
        if isinstance(data, Mapping):
            return dict(data)
    if isinstance(step, Mapping):
        return dict(step)
    raise TypeError(f"Unsupported trajectory step type: {type(step).__name__}")


def _extract_redacted_record(trajectory: Any) -> TrajectoryRecord:
    if isinstance(trajectory, TrajectoryRecord):
        return redact_trajectory_record(trajectory)
    if isinstance(trajectory, Mapping):
        record = TrajectoryRecord.from_dict(dict(trajectory))
        return redact_trajectory_record(record)
    raise TypeError(
        f"trajectory must be a TrajectoryRecord or Mapping, got {type(trajectory).__name__}"
    )


def _register_param(
    params_by_name: dict[str, dict[str, Any]],
    name: str,
    *,
    is_secret: bool,
    sample_value: Any = None,
) -> dict[str, Any]:
    existing = params_by_name.get(name)
    if is_secret:
        entry: dict[str, Any] = {
            "name": name,
            "type": "string",
            "required": True,
            "default": None,
            "secret": True,
            "runtime_only": True,
        }
        params_by_name[name] = entry
        return entry

    if existing is not None:
        if existing.get("secret"):
            return existing
        if existing.get("default") is None and sample_value is not None:
            existing["default"] = str(sample_value)
        return existing

    entry = {
        "name": name,
        "type": "string",
        "required": True,
        "default": str(sample_value) if sample_value is not None else "",
        "secret": False,
        "runtime_only": False,
    }
    params_by_name[name] = entry
    return entry


def _render_template(template: str, resolved_inputs: Mapping[str, Any]) -> str:
    if not template:
        return ""

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in resolved_inputs and resolved_inputs[key] is not None:
            return str(resolved_inputs[key])
        return match.group(0)

    return _PARAM_TOKEN_RE.sub(_replace, template)


def _is_redacted_placeholder(text: str) -> bool:
    return text.strip() in {"[REDACTED_SECRET]", "[REDACTED]", "[REDACTED_IMAGE]"}


def validate_smartscript_v2_pack(pack: Mapping[str, Any]) -> tuple[bool, str]:
    """Validate a ``smartscript.v2`` pack using ``DagPlan.from_dict``."""
    if not isinstance(pack, Mapping):
        return False, f"Expected mapping for smartscript.v2 pack, got {type(pack).__name__}"
    try:
        DagPlan.from_dict(pack)
        return True, "ok"
    except (DagValidationError, KeyError, TypeError, ValueError) as exc:
        return False, f"{type(exc).__name__}: {exc}"


class TrajectoryDistiller:
    """Compile redacted Ghost Hands trajectories into ``smartscript.v2`` DAG packs."""

    def distill_v2(
        self,
        trajectory: Any,
        *,
        pack_name: str | None = None,
        loop_policy: Any = None,
        extra_params: Mapping[str, Any] | None = None,
    ) -> Any:
        """Delegate compilation to :class:`TrajectoryCompilerV2`."""
        from fractalpus.ghost_hands.trajectory_compiler_v2 import TrajectoryCompilerV2

        return TrajectoryCompilerV2().compile(
            trajectory,
            pack_name=pack_name,
            loop_policy=loop_policy,
            extra_params=extra_params,
        )

    def distill(
        self,
        trajectory: Any,
        *,
        pack_name: str | None = None,
    ) -> dict[str, Any]:
        """Distill a ``TrajectoryRecord`` or raw mapping into a ``smartscript.v2`` pack."""
        redacted = _extract_redacted_record(trajectory)
        redaction_summary = (
            copy.deepcopy(dict(redacted.redaction_summary))
            if isinstance(redacted.redaction_summary, Mapping)
            else {}
        )
        known_secret_names: set[str] = set()
        for raw_secret_name in redaction_summary.get("secret_param_names", ()):
            if isinstance(raw_secret_name, str) and raw_secret_name.strip():
                slug = _slugify(raw_secret_name, fallback="")
                if slug:
                    known_secret_names.add(slug)
                    stripped = slug
                    while stripped.startswith("secret_"):
                        stripped = stripped[len("secret_") :]
                    if stripped:
                        known_secret_names.add(stripped)

        resolved_pack_name = (
            pack_name.strip()
            if isinstance(pack_name, str) and pack_name.strip()
            else (redacted.name.strip() or redacted.trajectory_id.strip() or "smartscript_pack")
        )
        plan_id = _slugify(resolved_pack_name, fallback="smartscript_pack")

        params_by_name: dict[str, dict[str, Any]] = {}
        nodes: list[dict[str, Any]] = []
        topo_order: list[str] = []
        tier_b_pause_steps: list[str] = []
        used_node_ids: set[str] = set()
        prev_node_id: str | None = None

        for pos, step in enumerate(redacted.steps):
            step_data = _step_to_dict(step)
            idx_raw = step_data.get("index", pos)
            try:
                step_index = int(idx_raw)
            except (TypeError, ValueError):
                step_index = pos

            phase = str(step_data.get("phase") or "act").strip().lower()
            action = str(step_data.get("action") or phase or "step").strip()
            action_slug = _slugify(action, fallback="step")
            effect_class, idempotent = _determine_effect_class(action_slug, phase)

            node_id = f"step_{step_index:03d}_{action_slug}"
            if node_id in used_node_ids:
                node_id = f"step_{pos:03d}_{action_slug}_{len(used_node_ids)}"
            used_node_ids.add(node_id)

            raw_input_name = str(step_data.get("input_name") or "").strip()
            input_slug = _slugify(raw_input_name, fallback="") if raw_input_name else ""
            raw_value = step_data.get("value")
            value_str = "" if raw_value is None else str(raw_value)
            raw_url = step_data.get("url")
            url_str = "" if raw_url is None else str(raw_url)

            is_secret = bool(step_data.get("is_secret", False))
            if input_slug and (input_slug in known_secret_names or _is_secret_key(input_slug)):
                is_secret = True

            # Parameterize value.
            value_template = ""
            resolved_input_name = input_slug or raw_input_name
            if value_str:
                exact_match = _EXACT_TOKEN_RE.match(value_str.strip())
                if exact_match:
                    tok = exact_match.group(1)
                    if tok.startswith("secret_") or is_secret or _is_secret_key(tok):
                        param_name = _normalize_secret_param_name(tok)
                        is_secret = True
                        value_template = f"{{{{{param_name}}}}}"
                        resolved_input_name = param_name
                        _register_param(params_by_name, param_name, is_secret=True, sample_value=None)
                    else:
                        param_name = _normalize_non_secret_param_name(tok)
                        value_template = f"{{{{{param_name}}}}}"
                        resolved_input_name = param_name
                        _register_param(params_by_name, param_name, is_secret=False, sample_value=None)
                elif _is_redacted_placeholder(value_str) or is_secret:
                    base_name = input_slug or action_slug or f"step_{step_index}"
                    param_name = _normalize_secret_param_name(base_name)
                    is_secret = True
                    value_template = f"{{{{{param_name}}}}}"
                    resolved_input_name = param_name
                    _register_param(params_by_name, param_name, is_secret=True, sample_value=None)
                elif raw_input_name or action_slug in _INPUT_ACTIONS or phase == "act":
                    base_name = input_slug or f"step_{step_index}_{action_slug}_value"
                    if _is_secret_key(base_name) or base_name in known_secret_names:
                        param_name = _normalize_secret_param_name(base_name)
                        is_secret = True
                        value_template = f"{{{{{param_name}}}}}"
                        resolved_input_name = param_name
                        _register_param(params_by_name, param_name, is_secret=True, sample_value=None)
                    else:
                        param_name = _normalize_non_secret_param_name(base_name)
                        value_template = f"{{{{{param_name}}}}}"
                        resolved_input_name = param_name
                        _register_param(
                            params_by_name,
                            param_name,
                            is_secret=False,
                            sample_value=value_str,
                        )
                else:
                    value_template = value_str
            elif is_secret:
                base_name = input_slug or action_slug or f"step_{step_index}"
                param_name = _normalize_secret_param_name(base_name)
                value_template = f"{{{{{param_name}}}}}"
                resolved_input_name = param_name
                _register_param(params_by_name, param_name, is_secret=True, sample_value=None)

            # Parameterize URL.
            url_template = ""
            if url_str:
                url_tokens = _PARAM_TOKEN_RE.findall(url_str)
                if url_tokens:
                    url_template = url_str
                    for tok in url_tokens:
                        tok_is_secret = tok.startswith("secret_") or _is_secret_key(tok)
                        p_name = (
                            _normalize_secret_param_name(tok)
                            if tok_is_secret
                            else _normalize_non_secret_param_name(tok)
                        )
                        _register_param(
                            params_by_name,
                            p_name,
                            is_secret=tok_is_secret,
                            sample_value=None,
                        )
                elif action_slug in _URL_ACTIONS or not value_template:
                    base_url_name = (
                        input_slug
                        if (input_slug and not value_template and not is_secret)
                        else f"step_{step_index}_url"
                    )
                    url_param_name = _normalize_non_secret_param_name(base_url_name)
                    url_template = f"{{{{{url_param_name}}}}}"
                    if not resolved_input_name:
                        resolved_input_name = url_param_name
                    _register_param(
                        params_by_name,
                        url_param_name,
                        is_secret=False,
                        sample_value=url_str,
                    )
                else:
                    url_template = url_str

            # Auto-enforce Tier B hard walls.
            wall_hit, wall_id = detect_hard_wall(step_data)
            requires_tier_b = bool(step_data.get("requires_tier_b_pause", False) or wall_hit)
            hard_wall_id = str(wall_id or step_data.get("hard_wall_id") or "")
            if requires_tier_b:
                tier_b_pause_steps.append(node_id)

            depends_on = [prev_node_id] if prev_node_id is not None else []
            spec: dict[str, Any] = {
                "callable": f"ghost_hands.step.{action_slug}",
                "effect_class": effect_class,
                "idempotent": idempotent,
                "index": step_index,
                "phase": phase,
                "action": action,
                "selector": str(step_data.get("selector") or ""),
                "uia_anchor": copy.deepcopy(dict(step_data.get("uia_anchor") or {})),
                "dom_anchor": copy.deepcopy(dict(step_data.get("dom_anchor") or {})),
                "hotkey": str(step_data.get("hotkey") or ""),
                "url_template": url_template,
                "value_template": value_template,
                "input_name": resolved_input_name,
                "is_secret": is_secret,
                "expected_post_state": copy.deepcopy(
                    dict(step_data.get("expected_post_state") or {})
                ),
                "verified_delta": copy.deepcopy(dict(step_data.get("verified_delta") or {})),
                "requires_tier_b_pause": requires_tier_b,
                "hard_wall_id": hard_wall_id,
            }

            nodes.append(
                {
                    "id": node_id,
                    "kind": "det",
                    "depends_on": depends_on,
                    "optional_stub": False,
                    "spec": spec,
                }
            )
            topo_order.append(node_id)
            prev_node_id = node_id

        parameters_list = [copy.deepcopy(v) for v in params_by_name.values()]
        inputs_dict = {k: copy.deepcopy(v) for k, v in params_by_name.items()}

        metadata: dict[str, Any] = {
            "pack_name": resolved_pack_name,
            "source_trajectory_id": str(redacted.trajectory_id or ""),
            "source_provenance_sha256": str(redacted.provenance_sha256 or ""),
            "cost_tier": COST_TIER_LOCAL,
            "replay_cost_usd": 0.0,
            "drift_heal_fallback": dict(DRIFT_HEAL_FALLBACK),
            "redaction_summary": redaction_summary,
            "tier_b_pause_steps": tier_b_pause_steps,
        }

        pack: dict[str, Any] = {
            "schema_version": SMARTSCRIPT_SCHEMA_VERSION,
            "plan_id": plan_id,
            "topo_order": topo_order,
            "nodes": nodes,
            "metadata": metadata,
            "inputs": inputs_dict,
            "parameters": parameters_list,
        }
        metadata["provenance_sha256"] = canonical_hash(pack)

        # Validate emitted pack strictly through smartscript.v2 DagPlan.from_dict.
        DagPlan.from_dict(pack)
        return pack

    def distill_to_file(
        self,
        trajectory: Any,
        path: str | Path | None = None,
        *,
        pack_name: str | None = None,
    ) -> Path:
        """Distill ``trajectory`` and atomically write the pack JSON to disk."""
        pack = self.distill(trajectory, pack_name=pack_name)
        if path is None:
            target = (
                Path(".ops")
                / "captures"
                / "smartscripts"
                / f"{pack['plan_id']}.smartscript.json"
            )
        else:
            target = _validate_output_path(path)

        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(pack, indent=2, sort_keys=True, ensure_ascii=True) + "\n"

        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return target

    def dry_run_replay(
        self,
        pack: Mapping[str, Any],
        *,
        inputs: Mapping[str, Any] | None = None,
        executor: Callable[[dict[str, Any], dict[str, Any]], Mapping[str, Any]] | None = None,
        approved_steps: Iterable[str | int] | None = None,
    ) -> dict[str, Any]:
        """Deterministically replay a validated ``smartscript.v2`` pack at $0.00 local cost."""
        plan = DagPlan.from_dict(pack)
        node_by_id = {node.id: node for node in plan.nodes}

        resolved_inputs: dict[str, Any] = {}
        raw_inputs_schema = pack.get("inputs")
        if isinstance(raw_inputs_schema, Mapping):
            for name, meta in raw_inputs_schema.items():
                if isinstance(meta, Mapping) and not meta.get("secret", False) and meta.get("default") is not None:
                    resolved_inputs[str(name)] = meta["default"]
        raw_params = pack.get("parameters")
        if isinstance(raw_params, Sequence) and not isinstance(raw_params, (str, bytes)):
            for meta in raw_params:
                if isinstance(meta, Mapping) and not meta.get("secret", False):
                    p_name = meta.get("name")
                    if p_name and str(p_name) not in resolved_inputs and meta.get("default") is not None:
                        resolved_inputs[str(p_name)] = meta["default"]

        if isinstance(inputs, Mapping):
            for key, value in inputs.items():
                resolved_inputs[str(key)] = value

        approved_set: set[str] = set()
        if approved_steps is not None:
            approved_set = {str(item) for item in approved_steps}

        step_results: list[dict[str, Any]] = []
        steps_executed = 0

        for node_id in plan.topo_order:
            node = node_by_id[node_id]
            step_spec = copy.deepcopy(dict(node.spec))
            step_index = step_spec.get("index", steps_executed)

            url_template = str(step_spec.get("url_template") or "")
            value_template = str(step_spec.get("value_template") or "")
            rendered_url = _render_template(url_template, resolved_inputs)
            rendered_value = _render_template(value_template, resolved_inputs)
            step_spec["rendered_url"] = rendered_url
            step_spec["rendered_value"] = rendered_value

            if bool(step_spec.get("requires_tier_b_pause", False)):
                is_approved = (node_id in approved_set) or (str(step_index) in approved_set)
                if not is_approved:
                    return {
                        "status": "paused_tier_b",
                        "paused_step_id": node_id,
                        "hard_wall_id": str(step_spec.get("hard_wall_id") or ""),
                        "requires_human_confirmation": True,
                        "replay_cost_usd": 0.0,
                        "cost_tier": COST_TIER_LOCAL,
                        "steps_executed": steps_executed,
                        "step_results": step_results,
                        "verified": False,
                    }

            expected_post_state = (
                dict(step_spec.get("expected_post_state") or {})
                if isinstance(step_spec.get("expected_post_state"), Mapping)
                else {}
            )
            expected_verified_delta = (
                dict(step_spec.get("verified_delta") or {})
                if isinstance(step_spec.get("verified_delta"), Mapping)
                else {}
            )

            if executor is not None:
                raw_result = executor(step_spec, dict(resolved_inputs))
                result = dict(raw_result) if isinstance(raw_result, Mapping) else {"ok": bool(raw_result)}
            else:
                result = {
                    "ok": True,
                    "post_state": copy.deepcopy(expected_post_state),
                    "verified_delta": copy.deepcopy(expected_verified_delta),
                }

            steps_executed += 1
            step_results.append(
                {
                    "node_id": node_id,
                    "index": step_index,
                    "action": step_spec.get("action", ""),
                    "rendered_url": rendered_url,
                    "rendered_value": "[SECRET_RUNTIME]" if step_spec.get("is_secret") else rendered_value,
                    "ok": bool(result.get("ok", True)),
                    "result": copy.deepcopy(result),
                }
            )

            # Verify expected_post_state keys/values against observed post_state / verified_delta / outputs.
            observed_post = result.get("post_state") if isinstance(result.get("post_state"), Mapping) else {}
            observed_delta = result.get("verified_delta") if isinstance(result.get("verified_delta"), Mapping) else {}
            observed_outputs = result.get("outputs") if isinstance(result.get("outputs"), Mapping) else {}

            mismatches: dict[str, dict[str, Any]] = {}
            for exp_key, exp_val in expected_post_state.items():
                if exp_key in observed_post:
                    actual_val = observed_post[exp_key]
                elif exp_key in observed_delta:
                    actual_val = observed_delta[exp_key]
                elif exp_key in observed_outputs:
                    actual_val = observed_outputs[exp_key]
                else:
                    mismatches[exp_key] = {"expected": exp_val, "actual": None, "reason": "missing_key"}
                    continue
                if actual_val != exp_val:
                    mismatches[exp_key] = {"expected": exp_val, "actual": actual_val, "reason": "value_mismatch"}

            if (result.get("ok") is False) or mismatches:
                return {
                    "status": "delta_mismatch",
                    "failed_step_id": node_id,
                    "verified": False,
                    "drift_detected": True,
                    "fallback_hint": dict(DRIFT_HEAL_FALLBACK),
                    "mismatches": mismatches,
                    "replay_cost_usd": 0.0,
                    "cost_tier": COST_TIER_LOCAL,
                    "steps_executed": steps_executed,
                    "step_results": step_results,
                }

        return {
            "status": "completed",
            "verified": True,
            "drift_detected": False,
            "replay_cost_usd": 0.0,
            "cost_tier": COST_TIER_LOCAL,
            "steps_executed": steps_executed,
            "step_results": step_results,
        }


__all__ = [
    "COST_TIER_LOCAL",
    "DRIFT_HEAL_FALLBACK",
    "SMARTSCRIPT_SCHEMA_VERSION",
    "TrajectoryDistiller",
    "validate_smartscript_v2_pack",
]
