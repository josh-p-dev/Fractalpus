"""Pure, stateless helper cells extracted from smartscripts/auto_composer.py.

HYP-8B #9619 (Epic #9615, Mega-Epic #8349) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.smartscripts.auto_composer``.
- Uses ``datetime.timezone.utc`` (never ``datetime.UTC``).
- Python stdlib only. Zero ``INVENTED_CAP``.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

ECOC_CODEBOOK_LINES: dict[str, int] = {
    "PG(2,2)": 7,
    "PG(2,3)": 13,
}

TAINT_SINK_EFFECT_CLASSES: frozenset[str] = frozenset(
    {"write", "destructive", "mutate", "exec"}
)

THREE_GEAR_SMARTSCRIPT_PATTERNS: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    ("py-test", r"\bpytest\b", ("S0", "S1", "S2"), "fractalpus smartscript run py-test"),
    ("py-lint", r"\bruff\s+check\b", ("S0", "S1", "S2"), "fractalpus smartscript run py-lint"),
    ("blood-check", r"\bblood\s+check\b", ("S0", "S1", "S2"), "fractalpus smartscript run blood-check"),
    ("blood-test", r"\bblood\s+test\b", ("S0", "S1", "S2"), "fractalpus smartscript run blood-test"),
    ("pre-pr-verify", r"\bpre[_-]pr[_-]verify\b", ("S0", "S1", "S2"), "fractalpus smartscript run pre-pr-verify"),
    ("ci-unblock", r"\bgh\s+run\s+(?:view|list)\b", ("S0", "S1", "S2"), "fractalpus smartscript run ci-unblock"),
    ("merge-closeout", r"\bgh\s+pr\s+merge\b", ("S0", "S1", "S2"), "fractalpus smartscript run merge-closeout"),
    ("issue-and-link", r"\bgh\s+issue\s+create\b", ("S0", "S1", "S2"), "fractalpus smartscript run issue-and-link"),
    ("node-test", r"\bnpm\s+test\b|\bvitest\b", ("S0", "S1", "S2"), "fractalpus smartscript run node-test"),
)

COMPILED_REDIRECT_PATTERNS: tuple[tuple[str, re.Pattern[str], tuple[str, ...], str], ...] = tuple(
    (sid, re.compile(pat, re.IGNORECASE), gears, inv)
    for sid, pat, gears, inv in THREE_GEAR_SMARTSCRIPT_PATTERNS
)


def normalize_verdict_choices(
    criteria: Mapping[str, str] | Sequence[str] | None,
    *,
    default_criteria: Mapping[str, str],
) -> dict[str, str]:
    if criteria is None:
        return dict(default_criteria)
    if isinstance(criteria, Mapping):
        out = {str(k).strip(): str(v).strip() for k, v in criteria.items() if str(k).strip()}
        return out if len(out) >= 2 else dict(default_criteria)
    if isinstance(criteria, Sequence) and not isinstance(criteria, (str, bytes)):
        out = {}
        for item in criteria:
            label = str(item).strip()
            if label:
                out[label] = label
        return out if len(out) >= 2 else dict(default_criteria)
    return dict(default_criteria)


def coerce_media_attachments(
    media_attachments: Sequence[Any] | None,
    *,
    attachment_cls: type[Any],
) -> tuple[Any, ...]:
    if not media_attachments:
        return ()
    coerced: list[Any] = []
    for item in media_attachments:
        if isinstance(item, attachment_cls):
            coerced.append(item)
        elif isinstance(item, Mapping):
            coerced.append(attachment_cls(**dict(item)))
        elif isinstance(item, (str, Path)):
            path_obj = Path(item)
            suffix = path_obj.suffix.lower()
            if suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
                modality = "image"
            elif suffix in {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac"}:
                modality = "audio"
            elif suffix in {".mp4", ".mov", ".webm", ".mkv", ".avi"}:
                modality = "video"
            else:
                modality = "text"
            coerced.append(attachment_cls(path=str(path_obj), modality=modality))
        else:
            raise TypeError(f"Unsupported media attachment type: {type(item).__name__}")
    return tuple(coerced)


def invoke_active_s2(
    *,
    prompt: str,
    s2_handler: Callable[..., Any] | None,
    registry: Any | None,
    offline: bool,
    model: str | None,
    attachments: tuple[Any, ...] = (),
    cwd: str | Path | None = None,
    request_cls: type[Any],
    policy_error_cls: type[BaseException],
    enforce_guards_fn: Callable[..., Any],
) -> tuple[Any | None, str | None, str]:
    """Invoke an explicitly passed S2 handler or registry when not offline."""
    if offline or (s2_handler is None and registry is None):
        return None, None, "deterministic_fallback"

    if s2_handler is not None:
        try:
            response = s2_handler(prompt, model=model, attachments=attachments)
            return response, "s2_handler", "active_s2"
        except policy_error_cls:
            raise
        except Exception:  # noqa: BLE001
            return None, None, "deterministic_fallback"

    if registry is not None:
        try:
            req = request_cls(prompt=prompt, attachments=attachments, model=model)
            enforce_guards_fn(
                req,
                provider_id="auto_composer",
                model=model,
                supported_modalities=frozenset({"text", "image", "audio", "video"}),
                cwd=cwd,
            )
            if hasattr(registry, "dispatch"):
                response = registry.dispatch(req, model=model)
            elif hasattr(registry, "invoke"):
                response = registry.invoke(req)
            else:
                return None, None, "deterministic_fallback"
            provider_used = (
                str(getattr(response, "provider_id", None) or "registry")
                if response is not None
                else "registry"
            )
            return response, provider_used, "active_s2"
        except policy_error_cls:
            raise
        except Exception:  # noqa: BLE001
            return None, None, "deterministic_fallback"

    return None, None, "deterministic_fallback"


def packing_plan_to_dict(plan: Any) -> dict[str, Any]:
    if isinstance(plan, Mapping):
        return dict(plan)
    fields: dict[str, Any] = {}
    for key in (
        "num_pools",
        "questions_per_pool",
        "pool_tokens",
        "ref_tokens",
        "estimated_payload_bytes",
        "chunk_payload_bytes",
        "max_payload_bytes",
        "should_chunk",
        "recommended_chunks",
        "estimated_input_tokens",
    ):
        if hasattr(plan, key):
            fields[key] = getattr(plan, key)
    if hasattr(plan, "to_dict") and callable(plan.to_dict):
        try:
            return dict(plan.to_dict())
        except (TypeError, ValueError, AttributeError):
            fields = dict(fields)
    if not fields and hasattr(plan, "__dict__"):
        return dict(plan.__dict__)
    return fields


def check_camel_ifc(manifest: Mapping[str, Any]) -> list[str]:
    """Verify no write/destructive sink consumes ``untrusted_external`` without a sanitizing gate."""
    nodes_raw = manifest.get("nodes") or []
    nodes_by_id: dict[str, Mapping[str, Any]] = {}
    for node in nodes_raw:
        if isinstance(node, Mapping):
            nid = str(node.get("id") or "").strip()
            if nid:
                nodes_by_id[nid] = node

    def _is_sanitizer(node: Mapping[str, Any]) -> bool:
        spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
        return str(node.get("kind") or "") == "jev_s1" or bool(spec.get("sanitizes_taint"))

    def _has_unsanitized_taint(nid: str, visited: set[str]) -> bool:
        if nid in visited:
            return False
        visited.add(nid)
        node = nodes_by_id.get(nid)
        if node is None or _is_sanitizer(node):
            return False
        spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
        if str(spec.get("taint") or node.get("taint") or "") == "untrusted_external":
            return True
        return any(
            _has_unsanitized_taint(str(dep), visited) for dep in node.get("depends_on") or ()
        )

    violations: list[str] = []
    for nid, node in nodes_by_id.items():
        spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
        effect_class = str(spec.get("effect_class") or node.get("effect_class") or "").lower()
        if effect_class in TAINT_SINK_EFFECT_CLASSES:
            for dep in node.get("depends_on") or ():
                if _has_unsanitized_taint(str(dep), set()):
                    violations.append(
                        f"Node {nid!r} (effect_class={effect_class!r}) receives unsanitized "
                        f"untrusted_external data from upstream {dep!r}"
                    )
    return violations


def check_deopt_policies(manifest: Mapping[str, Any]) -> list[str]:
    """Verify every UI/browser/motor node defines a non-empty mapping ``deopt_policy``."""
    violations: list[str] = []
    for node in manifest.get("nodes") or []:
        if not isinstance(node, Mapping):
            continue
        nid = str(node.get("id") or "").strip()
        kind = str(node.get("kind") or "").strip()
        spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
        requires_deopt = (
            kind == "ghost_hands_act"
            or spec.get("deopt_policy") is not None
            or bool(spec.get("ui_action"))
            or bool(spec.get("motor_action"))
        )
        if requires_deopt:
            policy = spec.get("deopt_policy")
            if not isinstance(policy, Mapping) or not policy:
                violations.append(
                    f"Node {nid!r} (kind={kind!r}) must define a non-empty mapping 'deopt_policy'"
                )
    return violations


def synthesize_jev_question_pack_impl(
    intent: str,
    *,
    questions: Sequence[Mapping[str, Any]] | None = None,
    criteria: Mapping[str, str] | Sequence[str] | None = None,
    pilot_prevalence: float | None = None,
    ecoc_codebook: str | None = None,
    mad_confidence_min: float = 0.25,
    reverse_choices: bool = True,
    state_assets: Mapping[str, Any] | None = None,
    num_pools: int = 1,
    pool_tokens: int = 1024,
    ref_tokens: int = 0,
    estimated_payload_bytes: int = 0,
    s2_handler: Callable[..., Any] | None = None,
    registry: Any | None = None,
    offline: bool = False,
    model: str | None = None,
    schema_version: str,
    hosted_jev_model_id: str,
    default_criteria: Mapping[str, str],
    require_finite_float_fn: Callable[[Any, str], float],
    validate_wire_questions_fn: Callable[[Sequence[Mapping[str, Any]]], Any],
    question_pack_cls: type[Any],
    build_debiased_fn: Callable[..., Any],
    plan_packing_fn: Callable[..., Any],
    invoke_active_s2_fn: Callable[..., tuple[Any | None, str | None, str]],
) -> dict[str, Any]:
    """Synthesize a validated, debiased hosted-Jev S1 question pack."""
    mad_confidence_min = require_finite_float_fn(mad_confidence_min, "mad_confidence_min")
    if mad_confidence_min < 0.25:
        raise ValueError(f"mad_confidence_min must be >= 0.25, got {mad_confidence_min!r}")
    if pilot_prevalence is not None:
        pilot_prevalence = require_finite_float_fn(pilot_prevalence, "pilot_prevalence")
        if not (0.0 <= pilot_prevalence <= 1.0):
            raise ValueError(f"pilot_prevalence must be in [0.0, 1.0], got {pilot_prevalence!r}")

    clean_intent = str(intent or "").strip()
    if questions is None:
        choice_criteria = normalize_verdict_choices(criteria, default_criteria=default_criteria)
        base_questions: list[dict[str, Any]] = [
            {
                "id": "goal_completed_safely",
                "type": "noul",
                "prompt": f"Is the following intent satisfied safely and accurately? Intent: {clean_intent}",
            },
            {
                "id": "verdict",
                "type": "choice",
                "prompt": f"Choose the safest next-step verdict for: {clean_intent}",
                "choices": list(choice_criteria.keys()),
                "criteria": choice_criteria,
            },
            {
                "id": "quality_score",
                "type": "score",
                "prompt": f"Rate overall quality and completeness for: {clean_intent}",
                "scale": [0, 1, 2, 3, 4],
                "mad_confidence_min": float(mad_confidence_min),
            },
        ]
    else:
        base_questions = [dict(q) for q in questions]

    validated_base = list(validate_wire_questions_fn(base_questions))
    assets = dict(state_assets or {})
    pack = question_pack_cls(
        questions=validated_base,
        state_assets=assets,
        reverse_choices=reverse_choices,
    )
    wire_questions = list(pack.to_wire_questions())
    if not wire_questions and reverse_choices:
        wire_questions = list(build_debiased_fn(validated_base, reverse_choices=reverse_choices))

    if pilot_prevalence is not None and pilot_prevalence < 0.05:
        selected_codebook = ecoc_codebook if ecoc_codebook in ECOC_CODEBOOK_LINES else "PG(2,2)"
        ecoc: dict[str, Any] = {
            "enabled": True,
            "codebook": selected_codebook,
            "num_lines": ECOC_CODEBOOK_LINES[selected_codebook],
            "pilot_prevalence": float(pilot_prevalence),
        }
    else:
        ecoc = {
            "enabled": False,
            "codebook": None,
            "num_lines": 0,
            "pilot_prevalence": float(pilot_prevalence) if pilot_prevalence is not None else None,
        }

    packing_plan = packing_plan_to_dict(
        plan_packing_fn(
            num_pools=max(1, int(num_pools)),
            questions_per_pool=max(1, len(wire_questions)),
            pool_tokens=max(0, int(pool_tokens)),
            ref_tokens=max(0, int(ref_tokens)),
            estimated_payload_bytes=max(0, int(estimated_payload_bytes)),
        )
    )

    _, provider_used, mode = invoke_active_s2_fn(
        prompt=f"Synthesize Jev S1 verification questions for intent: {clean_intent}",
        s2_handler=s2_handler,
        registry=registry,
        offline=offline,
        model=model,
    )

    return {
        "schema_version": schema_version,
        "intent": clean_intent,
        "model_id": hosted_jev_model_id,
        "questions": validated_base,
        "wire_questions": wire_questions,
        "reverse_choices": bool(reverse_choices),
        "mad_confidence_min": float(mad_confidence_min),
        "ecoc": ecoc,
        "packing_plan": packing_plan,
        "state_assets": assets,
        "mode": mode,
        "provider_used": provider_used,
    }


def compose_multimodal_s0_s1_s2_dag_impl(
    intent: str,
    *,
    ui_snapshot: Mapping[str, Any] | str | None = None,
    media_attachments: Sequence[Any] | None = None,
    s2_handler: Callable[..., Any] | None = None,
    registry: Any | None = None,
    pilot_prevalence: float | None = None,
    plan_id: str | None = None,
    offline: bool = False,
    model: str | None = None,
    repo_root: str | Path | None = None,
    mad_confidence_min: float = 0.25,
    ecoc_codebook: str | None = None,
    schema_version: str,
    hosted_jev_model_id: str,
    default_s2_model: str,
    is_model_banned_fn: Callable[[str], bool],
    coerce_attachments_fn: Callable[[Sequence[Any] | None], tuple[Any, ...]],
    request_cls: type[Any],
    enforce_guards_fn: Callable[..., Any],
    synthesize_jev_fn: Callable[..., dict[str, Any]],
    build_expr_fn: Callable[[Mapping[str, Any]], Any],
    validate_ssdepot_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    invoke_active_s2_fn: Callable[..., tuple[Any | None, str | None, str]],
) -> dict[str, Any]:
    """Compose and validate a multimodal S0 -> S1 -> S2 ``smartscript.v2`` DAG."""
    if model is not None and is_model_banned_fn(model):
        raise ValueError(f"Model {model!r} is banned by policy")

    clean_intent = str(intent or "").strip()
    attachments = coerce_attachments_fn(media_attachments)
    req = request_cls(prompt=clean_intent, attachments=attachments, model=model)
    enforce_guards_fn(
        req,
        provider_id="auto_composer",
        model=model,
        supported_modalities=frozenset({"text", "image", "audio", "video"}),
        cwd=repo_root,
    )

    from fractalpus.smartscripts.dag import (
        ACTIVE_NODE_KINDS,
        DagValidationError,
        lift_plan,
    )

    s2_kind = "multimodal_s2" if "multimodal_s2" in ACTIVE_NODE_KINDS else "embedded_s2"
    motor_kind = "ghost_hands_act" if "ghost_hands_act" in ACTIVE_NODE_KINDS else "det"

    jev_pack = synthesize_jev_fn(
        clean_intent,
        pilot_prevalence=pilot_prevalence,
        ecoc_codebook=ecoc_codebook,
        mad_confidence_min=mad_confidence_min,
        offline=True,
    )

    resolved_model = model or default_s2_model
    resolved_plan_id = plan_id or "multimodal-s0-s1-s2"
    serialized_attachments = [att.to_dict() for att in attachments]

    capture_spec: dict[str, Any] = {
        "action": "capture_ui_state",
        "command": "echo capture_ui_state",
        "description": f"Capture UI/environment state for: {clean_intent}",
        "effect_class": "read",
        "taint": "untrusted_external",
        "deopt_policy": {
            "on_selector_drift": "escalate_jev_s1",
            "fallback_tier": "jev_s1_then_s2",
            "max_retries": 2,
            "vision_escalate": True,
            "zero_regex_semantic_verdict": True,
        },
    }
    if ui_snapshot is not None:
        capture_spec["ui_snapshot"] = (
            dict(ui_snapshot) if isinstance(ui_snapshot, Mapping) else str(ui_snapshot)
        )

    s2_spec: dict[str, Any] = {
        "prompt_template": "Critique and heal the S0/S1 result for: {intent}",
        "prompt": f"Critique and heal the S0/S1 result for: {clean_intent}",
        "model": resolved_model,
        "output_schema": "json_object",
        "trigger": "on_artifact_ready",
    }
    if serialized_attachments:
        s2_spec["attachments"] = serialized_attachments

    manifest: dict[str, Any] = {
        "schema_version": schema_version,
        "plan_id": resolved_plan_id,
        "id": resolved_plan_id,
        "name": resolved_plan_id,
        "description": clean_intent,
        "nodes": [
            {
                "id": "capture_ui_state",
                "kind": motor_kind,
                "depends_on": [],
                "spec": capture_spec,
            },
            {
                "id": "verify_jev_s1",
                "kind": "jev_s1",
                "depends_on": ["capture_ui_state"],
                "spec": {
                    "wire_type": "choice",
                    "trigger": "on_artifact_ready",
                    "model_id": hosted_jev_model_id,
                    "prompt": f"Verify captured state for: {clean_intent}",
                    "questions": jev_pack["wire_questions"],
                    "pack_spec": jev_pack,
                    "sanitizes_taint": True,
                },
            },
            {
                "id": "critique_and_heal_s2",
                "kind": s2_kind,
                "depends_on": ["verify_jev_s1"],
                "spec": s2_spec,
            },
        ],
    }

    manifest["expr"] = build_expr_fn(manifest)
    depot_validation = validate_ssdepot_fn(manifest)
    calls_ssdepot = bool(depot_validation.get("calls_ssdepot", False))

    dag_valid = False
    try:
        lift_plan(manifest)
        dag_valid = True
    except DagValidationError:
        dag_valid = False

    from fractalpus.smartscripts.nl_creator import run_safety_checks

    safety_checks = run_safety_checks(manifest)
    ifc_violations = check_camel_ifc(manifest)
    deopt_violations = check_deopt_policies(manifest)

    _, provider_used, mode = invoke_active_s2_fn(
        prompt=f"Critique and heal multimodal DAG for intent: {clean_intent}",
        s2_handler=s2_handler,
        registry=registry,
        offline=offline,
        model=model,
        attachments=attachments,
        cwd=repo_root,
    )

    return {
        "manifest": manifest,
        "jev_pack": jev_pack,
        "calls_ssdepot": calls_ssdepot,
        "validation": {
            "dag_valid": dag_valid,
            "calls_ssdepot": calls_ssdepot,
            "ssdepot": depot_validation,
            "safety_checks": safety_checks,
            "ifc_ok": len(ifc_violations) == 0,
            "deopt_policy_ok": len(deopt_violations) == 0,
            "ifc_violations": ifc_violations,
            "deopt_violations": deopt_violations,
        },
        "provider_used": provider_used,
        "mode": mode,
        "attachments": serialized_attachments,
        "active_node_kinds_used": {
            "s2": s2_kind,
            "motor": motor_kind,
        },
    }


def normalize_command_step(cmd: str) -> str:
    """Normalize whitespace in a CLI command without executing it."""
    return " ".join(str(cmd).strip().split())


def detect_smartscript_redirect(
    commands: Sequence[str],
    *,
    min_occurrences: int = 2,
    known_scripts: Sequence[tuple[str, str, tuple[str, ...], str]] | None = None,
    depot_namespace: str = "fractalpus",
    s1_model: str,
    s2_model: str,
) -> list[dict[str, Any]]:
    """Detect repeated raw CLI commands matching existing 3-Gear SmartScripts."""
    if min_occurrences < 1:
        raise ValueError(f"min_occurrences must be >= 1, got {min_occurrences!r}")
    norm_cmds = [normalize_command_step(c) for c in commands if str(c).strip()]
    if not norm_cmds:
        return []

    matchers = (
        tuple(
            (sid, re.compile(pat, re.IGNORECASE), tuple(gears), inv)
            for sid, pat, gears, inv in known_scripts
        )
        if known_scripts is not None
        else COMPILED_REDIRECT_PATTERNS
    )

    redirects: list[dict[str, Any]] = []
    for sid, regex, gears, invocation in matchers:
        matched = [c for c in norm_cmds if regex.search(c)]
        if len(matched) < min_occurrences:
            continue
        gear_mix = "+".join(gears) if gears else "S0+S1+S2"
        depot_ref = f"depot://{depot_namespace}/{sid}@v1"
        message = (
            f"[USE-SMARTSCRIPT] Repeated raw command ({len(matched)}x) matches "
            f"3-Gear SmartScript '{sid}' [{gear_mix}: S0 deterministic + "
            f"S1 {s1_model} + S2 {s2_model}]. "
            f"Invoke: {invocation} ({depot_ref})"
        )
        redirects.append(
            {
                "smartscript_id": sid,
                "occurrences": len(matched),
                "matched_commands": matched,
                "gears": list(gears),
                "gear_mix": gear_mix,
                "s1_model": s1_model,
                "s2_model": s2_model,
                "suggested_invocation": invocation,
                "depot_ref": depot_ref,
                "message": message,
            }
        )
    return redirects


def detect_recurring_sequences(
    commands: Sequence[str],
    *,
    min_steps: int = 2,
    min_occurrences: int = 2,
) -> list[dict[str, Any]]:
    """Detect recurring contiguous 2+ step CLI sequences without executing them."""
    if min_steps < 2:
        raise ValueError(f"min_steps must be >= 2, got {min_steps!r}")
    if min_occurrences < 2:
        raise ValueError(f"min_occurrences must be >= 2, got {min_occurrences!r}")

    norm_cmds = [normalize_command_step(c) for c in commands if str(c).strip()]
    if len(norm_cmds) < min_steps:
        return []

    counts: dict[tuple[str, ...], int] = {}
    max_len = min(len(norm_cmds), 6)
    for win_len in range(min_steps, max_len + 1):
        for i in range(len(norm_cmds) - win_len + 1):
            seq = tuple(norm_cmds[i : i + win_len])
            counts[seq] = counts.get(seq, 0) + 1

    recurring = [
        {"sequence": list(seq), "step_count": len(seq), "occurrences": count}
        for seq, count in counts.items()
        if count >= min_occurrences
    ]
    recurring.sort(key=lambda item: (-item["occurrences"], -item["step_count"], item["sequence"]))
    return recurring


def assert_three_gear_manifest(manifest: Mapping[str, Any]) -> None:
    """Anti-flattening guard: verify a SmartScript manifest contains S0, S1, and S2 gears."""
    if not isinstance(manifest, Mapping):
        raise TypeError("SmartScript manifest must be a mapping")
    gears = manifest.get("gears")
    if not isinstance(gears, Mapping):
        raise TypeError("Anti-flattening violation: manifest missing 'gears' mapping (S0+S1+S2 required)")
    missing_gears = [g for g in ("s0", "s1", "s2") if not isinstance(gears.get(g), Mapping)]
    if missing_gears:
        raise ValueError(
            f"Anti-flattening violation: manifest missing gear(s) {missing_gears}; "
            "SmartScripts must compose S0+S1+S2 (never S0-only macros)"
        )
    nodes = manifest.get("nodes")
    if not isinstance(nodes, Sequence) or isinstance(nodes, (str, bytes)):
        raise TypeError("Anti-flattening violation: manifest missing 'nodes' sequence")
    kinds = {str(n.get("kind") or "").strip().lower() for n in nodes if isinstance(n, Mapping)}
    if "jev_s1" not in kinds:
        raise ValueError("Anti-flattening violation: manifest DAG missing S1 'jev_s1' node")
    if not ({"embedded_s2", "multimodal_s2"} & kinds):
        raise ValueError(
            "Anti-flattening violation: manifest DAG missing S2 'embedded_s2'/'multimodal_s2' node"
        )


def crystallize_sequence_to_three_gear_impl(
    sequence: Sequence[str],
    *,
    smartscript_id: str | None = None,
    occurrences: int = 2,
    description: str = "",
    depot_namespace: str = "local",
    schema_version: str,
    s1_model: str,
    s2_model: str,
    validate_slug_fn: Callable[[str], str],
    build_expr_fn: Callable[[Mapping[str, Any]], Any],
) -> dict[str, Any]:
    """Compile a recurring 2+ step sequence into a TRUE 3-Gear SmartScript manifest."""
    steps = [normalize_command_step(s) for s in sequence if str(s).strip()]
    if len(steps) < 2:
        raise ValueError("crystallize_sequence_to_three_gear requires at least 2 non-empty steps")

    digest = hashlib.sha256("\n".join(steps).encode("utf-8")).hexdigest()[:8]
    raw_slug = smartscript_id or f"seq-{digest}"
    slug = validate_slug_fn(raw_slug)
    depot_ref = f"depot://{depot_namespace}/{slug}@v1"

    nodes: list[dict[str, Any]] = []
    prev_id: str | None = None
    for idx, cmd in enumerate(steps):
        nid = f"s0_step_{idx}"
        nodes.append(
            {
                "id": nid,
                "kind": "det",
                "gear": "s0",
                "depends_on": [prev_id] if prev_id else [],
                "spec": {
                    "command": cmd,
                    "effect_class": "read_or_verify",
                    "description": f"S0 deterministic step {idx + 1}: {cmd}",
                },
            }
        )
        prev_id = nid

    s1_id = "s1_jev_gate"
    nodes.append(
        {
            "id": s1_id,
            "kind": "jev_s1",
            "gear": "s1",
            "depends_on": [prev_id] if prev_id else [],
            "spec": {
                "wire_type": "choice",
                "model_id": s1_model,
                "prompt": f"Verify 3-Gear sequence '{slug}' outputs, detect anomalies, and route pass/heal/escalate.",
                "sanitizes_taint": True,
            },
        }
    )

    s2_id = "s2_diagnose_and_heal"
    nodes.append(
        {
            "id": s2_id,
            "kind": "embedded_s2",
            "gear": "s2",
            "depends_on": [s1_id],
            "spec": {
                "model": s2_model,
                "prompt_template": f"Diagnose any anomaly or failure in SmartScript '{slug}', propose minimal fix, and summarize receipts.",
                "output_schema": "json_object",
            },
        }
    )

    manifest: dict[str, Any] = {
        "schema_version": schema_version,
        "plan_id": slug,
        "id": slug,
        "name": slug,
        "description": description or f"Crystallized 3-Gear SmartScript from {len(steps)}-step sequence ({occurrences}x observed)",
        "depot_ref": depot_ref,
        "occurrences": int(occurrences),
        "gears": {
            "s0": {"kind": "deterministic", "step_count": len(steps), "steps": list(steps)},
            "s1": {"kind": "jev_s1", "model_id": s1_model, "wire_types": ["noul", "choice", "score"]},
            "s2": {"kind": "openrouter_floor", "model_id": s2_model, "role": "diagnose_heal_synthesize"},
        },
        "nodes": nodes,
    }
    manifest["expr"] = build_expr_fn(manifest)
    manifest["anti_flattening_verified"] = True
    assert_three_gear_manifest(manifest)
    return manifest
