"""Natural-language SmartScript compiler producing valid ``smartscript.v2`` Hybrid DAGs.

Supports both:
- Importable Python API (``compile_nl_to_smartscript``, ``preview_smartscript_diff``,
  ``save_custom_smartscript``, ``dry_run_plan``, ``main``).
- CLI invocation:
  ``python -m fractalpus.smartscripts.nl_creator "<description>" [--name SLUG] [--preview-diff] [--save] [--json] [--repo-root PATH] [--offline]``
  (also accepts an optional leading ``create`` subcommand so
  ``fractalpus smartscripts create ...`` can delegate straight to ``main(argv)``).

Design invariants:
- Every generated manifest is validated with ``fractalpus.smartscripts.dag.lift_plan``.
- Prefers ``$0`` deterministic S0 (``det``) steps first; adds ``jev_s1``
  (``jev-1.16.0``, valid wire types ``noul``/``choice``/``score``/``box``,
  no clock/timer triggers) or ``embedded_s2`` (``deepseek/deepseek-v4.1-flash-1214``)
  only when semantic judgment or summarization is requested.
- OpenRouter ``:floor`` integration reuses ``OpenRouterClient`` /
  ``resolve_openrouter_key`` with ZERO invented caps (``daily_budget_usd=None``,
  no ``max_tokens``, no forced ``reasoning.effort=none``).
- Never writes to ``.ops/smartscripts/custom/`` unless ``--save`` (or
  ``save_custom_smartscript``) is explicitly invoked.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import json
import math
import os
import re
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.smartscripts.dag import (
    ALLOWED_JEV_WIRE_TYPES,
    DEFAULT_EMBEDDED_S2_MODEL,
    PLAN_SCHEMA_VERSION,
    DagPlan,
    DagValidationError,
    lift_plan,
)

DEFAULT_NL_CREATOR_MODEL: str = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"
CUSTOM_SMARTSCRIPTS_REL_DIR = Path(".ops") / "smartscripts" / "custom"

# Patterns rejected or flagged by static safety validation.
_FORBIDDEN_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("forbidden_eval", re.compile(r"\beval\s*\(", re.IGNORECASE)),
    ("forbidden_exec", re.compile(r"\bexec\s*\(", re.IGNORECASE)),
    ("forbidden_shell_true", re.compile(r"\bshell\s*=\s*True\b", re.IGNORECASE)),
    ("forbidden_rm_rf_root", re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+/(?:\s|$|\*)")),
    ("forbidden_force_push", re.compile(r"\bgit\s+push\b.*(?:--force(?:-with-lease)?|\s-f\b)", re.IGNORECASE)),
    ("forbidden_no_verify", re.compile(r"\bgit\s+(?:commit|push)\b.*--no-verify\b", re.IGNORECASE)),
    (
        "forbidden_secret_read",
        re.compile(
            r"(?:cat|type|Get-Content|head|tail|more|less)\s+.*(?:\.env\b|secrets\.json\b|credentials(?:\.json)?\b|id_rsa\b)",
            re.IGNORECASE,
        ),
    ),
    ("embedded_sk_secret", re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")),
    ("embedded_ghp_secret", re.compile(r"\bghp_[A-Za-z0-9]{16,}\b")),
    ("embedded_aiza_secret", re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b")),
)

# Bucket-A hygiene: detect machine-local host paths without embedding literal prefixes.
_HOST_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "host_path_windows_users",
        re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:\\+" + "Users" + r"\\+[^\s'\"<>|]+", re.IGNORECASE),
    ),
    (
        "host_path_macos_users",
        re.compile(r"(?<![A-Za-z0-9])/" + "Users" + r"/[A-Za-z0-9._-]+/"),
    ),
    (
        "host_path_linux_home",
        re.compile(r"(?<![A-Za-z0-9])/" + "home" + r"/[A-Za-z0-9._-]+/"),
    ),
)

_TIMER_TRIGGER_TOKENS: frozenset[str] = frozenset(
    {
        "clock",
        "timer",
        "cron",
        "interval",
        "schedule",
        "scheduled",
        "sleep",
        "delay",
        "timeout_poll",
        "poll_timer",
        "wall_clock",
        "heartbeat",
        "periodic",
    }
)
_TIMER_GATE_KEYS: frozenset[str] = frozenset(
    {
        "cron",
        "interval",
        "interval_s",
        "interval_ms",
        "schedule",
        "scheduled_at",
        "sleep_s",
        "delay_s",
        "timeout_poll",
        "timer",
        "timer_s",
        "clock_trigger",
        "wall_clock_trigger",
        "tick_s",
    }
)

_S2_SYSTEM_PROMPT = """You compile plain-English workflow requests into a valid Fractalpus smartscript.v2 Hybrid DAG JSON object.

Output ONLY a single JSON object with keys:
- "schema_version": "smartscript.v2"
- "plan_id": lowercase hyphenated slug
- "id": same slug
- "name": concise human title
- "description": original request
- "inputs": optional object mapping param_name -> {"type": "string"|"boolean"|"integer"|"array", "description": "...", "required": bool, "default": optional}
- "nodes": non-empty array of node objects, each with:
  - "id": unique snake_case string
  - "kind": one of "det", "jev_s1", "embedded_s2", "escalate_s2", "seq", "parallel", "branch"
  - "depends_on": array of upstream node ids (acyclic)
  - "spec": object matching kind:
    - "det": {"command": "...", "effect_class": "pure"|"read"|"write", "idempotent": true|false, "description": "..."}
    - "jev_s1": {"wire_type": "noul"|"choice"|"score"|"box", "trigger": "on_artifact_ready", "prompt": "...", "model_id": "jev-1.16.0"}
    - "embedded_s2": {"prompt_template": "...", "model": "deepseek/deepseek-v4.1-flash-1214", "output_schema": "text"|"json_object", "trigger": "on_artifact_ready", "input_bindings": {...}}
    - "escalate_s2": {"tier": "peer_sniper", "ordering": "size_before_cost"}

Rules:
1. Prefer $0 deterministic "det" steps first. Use "jev_s1" only for semantic gates/classification and "embedded_s2" only for semantic summarization/synthesis/review.
2. NEVER put clock/timer/cron/interval/schedule triggers on "jev_s1" or "embedded_s2".
3. NEVER emit eval(, exec(, shell=True, rm -rf /, git push --force, --no-verify, secret file reads, or API keys.
4. Keep node ids unique and dependencies strictly acyclic.
"""


def _slugify(text: str, *, max_len: int = 48) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", (text or "").strip().lower()).strip("-")
    if not cleaned:
        return "custom-smartscript"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("-")
    return cleaned or "custom-smartscript"


def _make_node_id(prefix: str, used: set[str]) -> str:
    base = re.sub(r"[^a-z0-9_]+", "_", prefix.strip().lower()).strip("_") or "step"
    candidate = base
    idx = 2
    while candidate in used:
        candidate = f"{base}_{idx}"
        idx += 1
    used.add(candidate)
    return candidate


def _infer_inputs(description: str) -> dict[str, dict[str, Any]]:
    lower = description.lower()
    inputs: dict[str, dict[str, Any]] = {}
    if any(tok in lower for tok in ("changed", "diff", "staged", "modified", "git")):
        inputs["base_ref"] = {
            "type": "string",
            "description": "Git reference to diff against for changed-file discovery.",
            "required": False,
            "default": "HEAD",
        }
    if any(tok in lower for tok in ("pytest", "test", "tests")):
        inputs["test_args"] = {
            "type": "string",
            "description": "Optional extra arguments passed to pytest.",
            "required": False,
            "default": "-q",
        }
    if any(tok in lower for tok in ("lint", "ruff", "format", "mypy", "type check", "typecheck")):
        inputs["target_paths"] = {
            "type": "string",
            "description": "Optional space-separated paths to check instead of changed files.",
            "required": False,
            "default": "",
        }
    return inputs


def _compute_edges(nodes: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    edges: list[dict[str, str]] = []
    for node in nodes:
        dst = str(node.get("id") or "")
        for dep in sorted({str(d) for d in (node.get("depends_on") or ())}):
            edges.append({"from": dep, "to": dst})
    edges.sort(key=lambda e: (e["from"], e["to"]))
    return edges


def _compute_cost_estimate(nodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    s0_steps = 0
    s1_steps = 0
    s2_steps = 0
    for node in nodes:
        kind = str(node.get("kind") or "").lower()
        if kind == "jev_s1":
            s1_steps += 1
        elif kind in {"embedded_s2", "llm_s2", "escalate_s2", "agentic_explore"}:
            s2_steps += 1
        else:
            s0_steps += 1

    if s2_steps > 0:
        tier = "S0+S1+S2" if s1_steps > 0 else "S0+S2"
    elif s1_steps > 0:
        tier = "S0+S1"
    else:
        tier = "S0 ($0)"
    return {
        "s0_steps": s0_steps,
        "s1_steps": s1_steps,
        "s2_steps": s2_steps,
        "estimated_tier": tier,
    }


def _scan_spec_for_forbidden(value: Any, *, prefix: str, hits: list[str]) -> None:
    if isinstance(value, str):
        for label, pattern in _FORBIDDEN_COMMAND_PATTERNS:
            if pattern.search(value):
                hits.append(f"{prefix}:{label}")
    elif isinstance(value, Mapping):
        for k, v in value.items():
            _scan_spec_for_forbidden(v, prefix=f"{prefix}.{k}", hits=hits)
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_spec_for_forbidden(item, prefix=f"{prefix}[{idx}]", hits=hits)


def _scan_spec_for_host_paths(value: Any, *, prefix: str, hits: list[str]) -> None:
    if isinstance(value, str):
        for label, pattern in _HOST_PATH_PATTERNS:
            if pattern.search(value):
                hits.append(f"{prefix}:{label}")
    elif isinstance(value, Mapping):
        for k, v in value.items():
            _scan_spec_for_host_paths(v, prefix=f"{prefix}.{k}", hits=hits)
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_spec_for_host_paths(item, prefix=f"{prefix}[{idx}]", hits=hits)


def _validate_unit_float(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite float in [0.0, 1.0], got {value!r}")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
        raise ValueError(f"{name} must be a finite float in [0.0, 1.0], got {value!r}")
    return fval


def run_safety_checks(manifest: Mapping[str, Any]) -> list[dict[str, str]]:
    """Run static safety checks on a candidate ``smartscript.v2`` manifest."""
    from fractalpus.smartscripts.s2_providers import is_model_banned_safe

    checks: list[dict[str, str]] = []
    if not isinstance(manifest, Mapping):
        return [
            {
                "check": "smartscript_v2_dag_valid",
                "status": "fail",
                "detail": f"Manifest must be a mapping, got {type(manifest).__name__}",
            }
        ]
    raw_nodes = manifest.get("nodes")
    nodes = list(raw_nodes) if isinstance(raw_nodes, Sequence) and not isinstance(raw_nodes, (str, bytes)) else []

    forbidden_hits: list[str] = []
    host_path_hits: list[str] = []
    timer_hits: list[str] = []
    wire_type_hits: list[str] = []
    banned_model_hits: list[str] = []
    deopt_policy_hits: list[str] = []
    ui_tools = {"ghost_hands", "browser", "desktop"}

    for top_key in ("description", "name"):
        top_val = manifest.get(top_key)
        if isinstance(top_val, str):
            _scan_spec_for_host_paths(top_val, prefix=top_key, hits=host_path_hits)

    for idx, node in enumerate(nodes):
        if not isinstance(node, Mapping):
            forbidden_hits.append(f"nodes[{idx}]:non_mapping:{type(node).__name__}")
            continue
        nid = str(node.get("id") or "<unknown>")
        kind = str(node.get("kind") or "").lower()
        spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}

        # Recursively inspect spec values for forbidden commands/secrets and host paths.
        _scan_spec_for_forbidden(spec, prefix=f"{nid}:spec", hits=forbidden_hits)
        _scan_spec_for_host_paths(spec, prefix=f"{nid}:spec", hits=host_path_hits)

        # Verify no clock/timer triggers on S1/S2 nodes (G9).
        if kind in {"jev_s1", "embedded_s2", "llm_s2", "agentic_explore"}:
            for k in spec:
                if str(k).strip().lower() in _TIMER_GATE_KEYS:
                    timer_hits.append(f"{nid}:key:{k}")
            trigger_val = spec.get("trigger")
            if isinstance(trigger_val, str):
                norm = re.sub(r"[^a-z0-9_]+", "_", trigger_val.strip().lower()).strip("_")
                if norm in _TIMER_TRIGGER_TOKENS or any(
                    tok == norm or f"{tok}_" in norm or f"_{tok}" in norm
                    for tok in _TIMER_TRIGGER_TOKENS
                ):
                    timer_hits.append(f"{nid}:trigger:{trigger_val}")

        if kind == "jev_s1":
            wt = spec.get("wire_type")
            if wt not in ALLOWED_JEV_WIRE_TYPES:
                wire_type_hits.append(f"{nid}:wire_type={wt!r}")

        # Verify no banned models on any node.
        for model_key in ("model", "model_id"):
            model_val = spec.get(model_key)
            if isinstance(model_val, str) and model_val.strip() and is_model_banned_safe(model_val):
                banned_model_hits.append(f"{nid}:{model_key}={model_val}")

        # GATE-05: UI/motor action nodes must declare a non-empty mapping deopt_policy.
        is_ui_motor = (
            kind == "ghost_hands_act"
            or spec.get("effect_class") == "ui"
            or bool(spec.get("ui_action"))
            or bool(spec.get("motor_action"))
            or str(spec.get("tool") or "").lower() in ui_tools
        )
        if is_ui_motor:
            deopt = spec.get("deopt_policy")
            if not (isinstance(deopt, Mapping) and bool(deopt)):
                deopt_policy_hits.append(nid)

    checks.append(
        {
            "check": "no_forbidden_commands_or_secrets",
            "status": "fail" if forbidden_hits else "pass",
            "detail": (
                f"Detected forbidden patterns: {', '.join(forbidden_hits)}"
                if forbidden_hits
                else "No eval/exec/shell=True/force-push/rm-rf-root/secret patterns found."
            ),
        }
    )
    checks.append(
        {
            "check": "no_host_path_leakage",
            "status": "fail" if host_path_hits else "pass",
            "detail": (
                f"Detected machine-local host path leakage: {', '.join(host_path_hits)}"
                if host_path_hits
                else "No machine-local host paths found."
            ),
        }
    )
    checks.append(
        {
            "check": "no_clock_triggers_on_s1_s2",
            "status": "fail" if timer_hits else "pass",
            "detail": (
                f"Detected G9 clock/timer triggers: {', '.join(timer_hits)}"
                if timer_hits
                else "No clock or timer triggers on S1/S2 nodes."
            ),
        }
    )
    checks.append(
        {
            "check": "valid_jev_wire_types",
            "status": "fail" if wire_type_hits else "pass",
            "detail": (
                f"Invalid jev_s1 wire_type: {', '.join(wire_type_hits)}"
                if wire_type_hits
                else "All jev_s1 nodes use allowed wire types (noul/choice/score/box)."
            ),
        }
    )

    # Check DAG validity via lift_plan.
    try:
        plan = lift_plan(manifest)
        checks.append(
            {
                "check": "smartscript_v2_dag_valid",
                "status": "pass",
                "detail": f"Validated smartscript.v2 DAG with {len(plan.nodes)} nodes (acyclic).",
            }
        )
    except DagValidationError as exc:
        checks.append(
            {
                "check": "smartscript_v2_dag_valid",
                "status": "fail",
                "detail": str(exc),
            }
        )

    checks.append(
        {
            "check": "no_banned_models",
            "status": "fail" if banned_model_hits else "pass",
            "detail": (
                f"Detected banned models: {', '.join(banned_model_hits)}"
                if banned_model_hits
                else "No banned models referenced on any node."
            ),
        }
    )
    checks.append(
        {
            "check": "ui_motor_deopt_policy",
            "status": "fail" if deopt_policy_hits else "pass",
            "detail": (
                f"Missing non-empty deopt_policy on UI/motor nodes: {', '.join(deopt_policy_hits)}"
                if deopt_policy_hits
                else "All UI/motor nodes declare a non-empty deopt_policy."
            ),
        }
    )

    return checks


def _safety_checks_passed(checks: Sequence[Mapping[str, Any]]) -> bool:
    return all(str(c.get("status")) != "fail" for c in checks)


def _split_clauses(description: str) -> list[str]:
    """Split a plain-English multi-step description into ordered intent clauses."""
    text = re.sub(r"\s+", " ", (description or "").strip())
    if not text:
        return []
    parts = re.split(
        r"\s*(?:\band\s+then\b|\bafter\s+that\b|\bthen\b|->|;|\band\b|,)\s*",
        text,
        flags=re.IGNORECASE,
    )
    cleaned = [p.strip(" .") for p in parts if p and p.strip(" .")]
    return cleaned or [text]


def _compile_clause_to_nodes(
    clause: str,
    *,
    prev_id: str | None,
    used_ids: set[str],
    context_flags: dict[str, bool],
) -> list[dict[str, Any]]:
    """Map a single plain-English clause to one or more safe ``smartscript.v2`` nodes."""
    lower = clause.lower()
    deps = [prev_id] if prev_id else []
    emitted: list[dict[str, Any]] = []

    def _push(node_prefix: str, kind: str, spec: dict[str, Any]) -> str:
        nid = _make_node_id(node_prefix, used_ids)
        cur_deps = [emitted[-1]["id"]] if emitted else list(deps)
        emitted.append({"id": nid, "kind": kind, "depends_on": cur_deps, "spec": spec})
        return nid

    # Intent 1: Discover changed files (git diff --name-only)
    wants_changed = any(tok in lower for tok in ("changed", "modified", "touched", "staged"))
    wants_python = any(tok in lower for tok in ("python", ".py", "py file", "py files"))
    wants_lint = any(tok in lower for tok in ("lint", "ruff", "flake8", "style"))
    wants_format = "format" in lower and "json" not in lower
    wants_typecheck = any(tok in lower for tok in ("typecheck", "type check", "mypy", "pyright"))
    wants_pytest = any(tok in lower for tok in ("pytest", "unit test", "tests", "run test"))
    wants_diff = "diff" in lower
    wants_status = "git status" in lower or (re.search(r"\bstatus\b", lower) is not None and "http" not in lower)
    wants_build = any(tok in lower for tok in ("py_compile", "syntax check", "compile check"))
    wants_summary = any(
        tok in lower for tok in ("summarize", "summary", "explain", "digest", "tldr", "review", "report")
    )
    wants_gate = any(
        tok in lower for tok in ("classify", "triage", "semantic gate", "jev", "judge", "score", "risk check")
    )

    if wants_changed and not context_flags.get("has_changed_files"):
        if wants_python:
            cmd = "git diff --name-only --diff-filter=ACMRTUXB HEAD -- '*.py'"
            _push(
                "find_changed_py",
                "det",
                {
                    "command": cmd,
                    "effect_class": "read",
                    "idempotent": True,
                    "description": "List changed Python files relative to HEAD.",
                },
            )
            context_flags["has_changed_py"] = True
        else:
            cmd = "git diff --name-only --diff-filter=ACMRTUXB HEAD"
            _push(
                "find_changed_files",
                "det",
                {
                    "command": cmd,
                    "effect_class": "read",
                    "idempotent": True,
                    "description": "List changed files relative to HEAD.",
                },
            )
        context_flags["has_changed_files"] = True

    if wants_lint:
        target = "fractalpus" if not context_flags.get("has_changed_py") else "$(find_changed_py)"
        cmd = f"ruff check {target}".strip() if target != "$(find_changed_py)" else "ruff check ."
        _push(
            "ruff_lint",
            "det",
            {
                "command": cmd,
                "effect_class": "read",
                "idempotent": True,
                "description": f"Lint files for clause: {clause}",
                "uses_changed_files": bool(context_flags.get("has_changed_py")),
            },
        )
        context_flags["ran_check"] = True

    if wants_format:
        _push(
            "ruff_format_check",
            "det",
            {
                "command": "ruff format --check .",
                "effect_class": "read",
                "idempotent": True,
                "description": f"Check formatting for clause: {clause}",
            },
        )
        context_flags["ran_check"] = True

    if wants_typecheck:
        _push(
            "typecheck",
            "det",
            {
                "command": "mypy .",
                "effect_class": "read",
                "idempotent": True,
                "description": f"Run static type checks for clause: {clause}",
            },
        )
        context_flags["ran_check"] = True

    if wants_pytest:
        cmd = "pytest -q" if not wants_changed else "pytest -q --lf"
        _push(
            "run_pytest",
            "det",
            {
                "command": cmd,
                "effect_class": "read",
                "idempotent": True,
                "description": f"Run tests for clause: {clause}",
                "uses_changed_files": bool(context_flags.get("has_changed_files")),
            },
        )
        context_flags["ran_check"] = True

    if wants_build:
        _push(
            "syntax_compile_check",
            "det",
            {
                "command": "python -m compileall -q .",
                "effect_class": "read",
                "idempotent": True,
                "description": f"Run syntax compilation check for clause: {clause}",
            },
        )

    if wants_status:
        _push(
            "git_status",
            "det",
            {
                "command": "git status --short",
                "effect_class": "read",
                "idempotent": True,
                "description": "Collect concise git working tree status.",
            },
        )

    if wants_diff and not context_flags.get("has_diff_stat"):
        _push(
            "git_diff_stat",
            "det",
            {
                "command": "git diff --stat",
                "effect_class": "read",
                "idempotent": True,
                "description": "Collect git diff summary statistics.",
            },
        )
        context_flags["has_diff_stat"] = True

    if wants_gate:
        upstream_id = emitted[-1]["id"] if emitted else (prev_id or "input")
        _push(
            "semantic_gate",
            "jev_s1",
            {
                "wire_type": "choice",
                "trigger": "on_artifact_ready",
                "model_id": HOSTED_JEV_MODEL_ID,
                "prompt": f"Classify outcome for step '{upstream_id}': {clause}",
                "choices": ["proceed", "hold", "revise", "escalate"],
                "description": f"System-1 semantic gate for clause: {clause}",
            },
        )

    if wants_summary:
        if wants_diff and not context_flags.get("has_diff_stat"):
            _push(
                "git_diff_stat",
                "det",
                {
                    "command": "git diff --stat",
                    "effect_class": "read",
                    "idempotent": True,
                    "description": "Collect git diff summary statistics prior to summarization.",
                },
            )
            context_flags["has_diff_stat"] = True
        upstream_id = emitted[-1]["id"] if emitted else (prev_id or "input")
        _push(
            "summarize_output",
            "embedded_s2",
            {
                "prompt_template": (
                    "Summarize the upstream output concisely and accurately.\n"
                    f"User intent: {clause}\n"
                    "Upstream node: {upstream_node}\n"
                    "Content:\n{upstream_output}"
                ),
                "model": DEFAULT_EMBEDDED_S2_MODEL,
                "output_schema": "text",
                "trigger": "on_artifact_ready",
                "input_bindings": {
                    "upstream_node": upstream_id,
                    "upstream_output": f"${{{upstream_id}.output}}",
                },
                "description": f"Embedded S2 summarization for clause: {clause}",
            },
        )

    # Generic fallback for clauses that didn't match a specialized template.
    if not emitted:
        step_slug = _slugify(clause, max_len=28).replace("-", "_")
        safe_clause = clause.replace('"', "'")
        _push(
            step_slug or "step",
            "det",
            {
                "command": f'python -c "print({safe_clause!r})"',
                "effect_class": "pure",
                "idempotent": True,
                "description": clause,
            },
        )

    return emitted


def _compile_deterministic_s0(
    description: str,
    *,
    plan_id: str,
    name: str,
    fallback_reason: str | None = None,
) -> dict[str, Any]:
    """Deterministically compile plain English into a valid ``smartscript.v2`` manifest."""
    clauses = _split_clauses(description)
    used_ids: set[str] = set()
    context_flags: dict[str, bool] = {}
    nodes: list[dict[str, Any]] = []
    prev_id: str | None = None

    for clause in clauses:
        new_nodes = _compile_clause_to_nodes(
            clause,
            prev_id=prev_id,
            used_ids=used_ids,
            context_flags=context_flags,
        )
        nodes.extend(new_nodes)
        if new_nodes:
            prev_id = new_nodes[-1]["id"]

    if not nodes:
        nodes.append(
            {
                "id": "step_1",
                "kind": "det",
                "depends_on": [],
                "spec": {
                    "command": 'python -c "print(\'ready\')"',
                    "effect_class": "pure",
                    "idempotent": True,
                    "description": description or "Generated SmartScript step",
                },
            }
        )

    inputs = _infer_inputs(description)
    return _finalize_manifest(
        plan_id=plan_id,
        name=name,
        description=description,
        nodes=nodes,
        inputs=inputs,
        compiler_mode="deterministic_s0",
        compiler_model=None,
        compiler_fallback_reason=fallback_reason,
    )


def _finalize_manifest(
    *,
    plan_id: str,
    name: str,
    description: str,
    nodes: Sequence[Mapping[str, Any]],
    inputs: Mapping[str, Any],
    compiler_mode: str,
    compiler_model: str | None,
    compiler_fallback_reason: str | None,
) -> dict[str, Any]:
    node_dicts = [copy.deepcopy(dict(n)) for n in nodes]
    edges = _compute_edges(node_dicts)
    cost_estimate = _compute_cost_estimate(node_dicts)

    metadata: dict[str, Any] = {
        "name": name,
        "description": description,
        "compiler_mode": compiler_mode,
        "compiler_model": compiler_model,
        "compiler_fallback_reason": compiler_fallback_reason,
        "inputs": copy.deepcopy(dict(inputs)),
        "cost_estimate": cost_estimate,
    }
    draft: dict[str, Any] = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "plan_id": plan_id,
        "id": plan_id,
        "name": name,
        "description": description,
        "compiler_mode": compiler_mode,
        "compiler_model": compiler_model,
        "compiler_fallback_reason": compiler_fallback_reason,
        "inputs": copy.deepcopy(dict(inputs)),
        "nodes": node_dicts,
        "edges": edges,
        "cost_estimate": cost_estimate,
        "metadata": metadata,
    }

    safety_checks = run_safety_checks(draft)
    draft["safety_checks"] = safety_checks
    metadata["safety_checks"] = copy.deepcopy(safety_checks)

    plan: DagPlan = lift_plan(draft)
    draft["topo_order"] = list(plan.topo_order)
    draft["nodes"] = [n.to_dict() for n in plan.nodes]
    draft["edges"] = _compute_edges(draft["nodes"])
    draft["cost_estimate"] = _compute_cost_estimate(draft["nodes"])
    metadata["cost_estimate"] = copy.deepcopy(draft["cost_estimate"])
    return draft


def _try_compile_openrouter_s2(
    description: str,
    *,
    plan_id: str,
    name: str,
    repo_root: Path | None = None,
    openrouter_client: Any = None,
    model: str = DEFAULT_NL_CREATOR_MODEL,
    allow_registry_fallback: bool = True,
) -> tuple[dict[str, Any] | None, str | None]:
    """Attempt NL -> ``smartscript.v2`` compilation via OpenRouter ``:floor`` (zero invented caps)."""
    client = openrouter_client
    if client is None:
        try:
            from fractalpus.intel.openrouter_client import (
                OpenRouterClient,
                resolve_openrouter_key,
            )
        except ImportError as exc:
            return None, f"openrouter_import_error:{type(exc).__name__}"

        local_cfg = (repo_root / ".ops" / "fractalpus.local.json") if repo_root else None
        api_key = resolve_openrouter_key(
            local_config_path=local_cfg,
            allow_registry_fallback=allow_registry_fallback,
        )
        if not api_key:
            return None, "openrouter_key_missing"

        # ZERO invented caps: daily_budget_usd=None, no max_tokens, no forced reasoning.effort=none.
        client = OpenRouterClient(
            api_key=api_key,
            local_config_path=local_cfg,
            allow_registry_fallback=allow_registry_fallback,
            default_model=model,
            daily_budget_usd=None,
            fail_open=True,
        )

    prompt = (
        f"Compile this plain-English workflow description into a smartscript.v2 Hybrid DAG JSON.\n"
        f"Requested slug: {plan_id}\n"
        f"Requested name: {name}\n"
        f"Description: {description}\n"
    )
    try:
        # ZERO invented caps: intentionally omit max_tokens and reasoning overrides.
        res = client.ask_json(
            prompt,
            system=_S2_SYSTEM_PROMPT,
            model=model,
            temperature=0.0,
        )
    except (OSError, RuntimeError, TimeoutError, TypeError, ValueError) as exc:
        return None, f"openrouter_exception:{type(exc).__name__}: {exc}"

    if not getattr(res, "ok", False):
        return None, f"openrouter_error:{getattr(res, 'error', None) or 'unknown'}"

    parsed = getattr(res, "parsed_json", None)
    if not isinstance(parsed, Mapping):
        return None, "openrouter_invalid_json_object"

    raw_nodes = parsed.get("nodes")
    if not isinstance(raw_nodes, Sequence) or isinstance(raw_nodes, (str, bytes)) or not raw_nodes:
        return None, "openrouter_empty_nodes"

    resolved_plan_id = _slugify(str(parsed.get("plan_id") or parsed.get("id") or plan_id))
    resolved_name = str(parsed.get("name") or name).strip() or name
    raw_inputs = parsed.get("inputs")
    inputs = dict(raw_inputs) if isinstance(raw_inputs, Mapping) else _infer_inputs(description)

    try:
        candidate = _finalize_manifest(
            plan_id=resolved_plan_id,
            name=resolved_name,
            description=description,
            nodes=raw_nodes,
            inputs=inputs,
            compiler_mode="openrouter_s2",
            compiler_model=str(getattr(res, "model", None) or model),
            compiler_fallback_reason=None,
        )
    except DagValidationError as exc:
        return None, f"invalid_s2_dag:{exc}"

    if not _safety_checks_passed(candidate["safety_checks"]):
        failed = [c["check"] for c in candidate["safety_checks"] if c["status"] == "fail"]
        return None, f"s2_safety_check_failed:{','.join(failed)}"

    return candidate, None


def compile_nl_to_smartscript(
    description: str,
    *,
    name: str | None = None,
    repo_root: Path | str | None = None,
    offline: bool = False,
    use_s2: bool = True,
    openrouter_client: Any = None,
    model: str = DEFAULT_NL_CREATOR_MODEL,
    allow_registry_fallback: bool = True,
) -> dict[str, Any]:
    """Compile a plain-English description into a validated ``smartscript.v2`` manifest.

    Uses OpenRouter ``:floor`` (``deepseek/deepseek-v4.1-flash-1214:floor``) when
    configured and ``offline=False``/``use_s2=True``, falling back transparently
    to the deterministic S0 compiler if no key is present, offline mode is set,
    or the LLM response fails ``smartscript.v2`` or safety validation.
    """
    if not isinstance(description, str) or not description.strip():
        raise ValueError("description must be a non-empty string")
    cleaned_desc = description.strip()

    resolved_root = Path(repo_root) if repo_root is not None else None
    plan_id = _slugify(name if name else cleaned_desc)
    display_name = name.strip() if isinstance(name, str) and name.strip() else cleaned_desc[:64]

    fallback_reason: str | None = None
    if offline:
        fallback_reason = "offline_mode"
    elif not use_s2:
        fallback_reason = "s2_disabled"
    else:
        s2_manifest, s2_reason = _try_compile_openrouter_s2(
            cleaned_desc,
            plan_id=plan_id,
            name=display_name,
            repo_root=resolved_root,
            openrouter_client=openrouter_client,
            model=model,
            allow_registry_fallback=allow_registry_fallback,
        )
        if s2_manifest is not None:
            return s2_manifest
        fallback_reason = s2_reason or "openrouter_unavailable"

    return _compile_deterministic_s0(
        cleaned_desc,
        plan_id=plan_id,
        name=display_name,
        fallback_reason=fallback_reason,
    )


def compile_nl_to_smartscript_v2(
    description: str,
    *,
    name: str | None = None,
    repo_root: Path | str | None = None,
    offline: bool = False,
    use_s2: bool = True,
    openrouter_client: Any = None,
    model: str = DEFAULT_NL_CREATOR_MODEL,
    allow_registry_fallback: bool = True,
    ui_snapshot: Mapping[str, Any] | str | None = None,
    media_attachments: Sequence[Any] | None = None,
    s2_handler: Callable[..., Any] | None = None,
    registry: Any = None,
    pilot_prevalence: float | None = None,
    include_jev_pack: bool | None = None,
    mad_confidence_min: float = 0.25,
    ecoc_codebook: str | None = None,
) -> dict[str, Any]:
    """Compile plain English into a ``smartscript.v2`` result bundle with active S2 support."""
    from fractalpus.smartscripts.s2_providers import is_model_banned_safe

    if not isinstance(description, str) or not description.strip():
        raise ValueError("description must be a non-empty string")
    cleaned_desc = description.strip()
    mad_confidence_min = _validate_unit_float(mad_confidence_min, name="mad_confidence_min")
    if pilot_prevalence is not None:
        pilot_prevalence = _validate_unit_float(pilot_prevalence, name="pilot_prevalence")
    if is_model_banned_safe(model):
        raise ValueError(f"Model is banned by policy: {model!r}")

    plan_id = _slugify(name if name else cleaned_desc)

    if media_attachments or ui_snapshot is not None or s2_handler is not None or registry is not None:
        from fractalpus.smartscripts.auto_composer import (
            compose_multimodal_s0_s1_s2_dag,
        )

        result = compose_multimodal_s0_s1_s2_dag(
            cleaned_desc,
            ui_snapshot=ui_snapshot,
            media_attachments=media_attachments,
            s2_handler=s2_handler,
            registry=registry,
            pilot_prevalence=pilot_prevalence,
            plan_id=plan_id,
            offline=offline,
            model=model if not is_model_banned_safe(model) else None,
            repo_root=repo_root,
            mad_confidence_min=mad_confidence_min,
            ecoc_codebook=ecoc_codebook,
        )
        validation = result.setdefault("validation", {})
        if isinstance(validation, dict) and isinstance(result.get("manifest"), Mapping):
            safety_checks = run_safety_checks(result["manifest"])
            validation["safety_checks"] = safety_checks
            validation["safety_passed"] = _safety_checks_passed(safety_checks)
        return result

    manifest = compile_nl_to_smartscript(
        cleaned_desc,
        name=name,
        repo_root=repo_root,
        offline=offline,
        use_s2=use_s2,
        openrouter_client=openrouter_client,
        model=model,
        allow_registry_fallback=allow_registry_fallback,
    )
    should_pack = (
        include_jev_pack
        if include_jev_pack is not None
        else any(n.get("kind") == "jev_s1" for n in manifest.get("nodes", ()))
    )
    jev_pack: Any = None
    if should_pack:
        from fractalpus.smartscripts.auto_composer import synthesize_jev_question_pack

        jev_pack = synthesize_jev_question_pack(
            cleaned_desc,
            mad_confidence_min=mad_confidence_min,
            ecoc_codebook=ecoc_codebook,
        )

    safety_checks = run_safety_checks(manifest)
    return {
        "manifest": manifest,
        "jev_pack": jev_pack,
        "validation": {
            "dag_valid": all(
                c["status"] == "pass" for c in safety_checks if c["check"] == "smartscript_v2_dag_valid"
            ),
            "safety_checks": safety_checks,
            "safety_passed": _safety_checks_passed(safety_checks),
        },
        "provider_used": manifest.get("compiler_model"),
        "mode": manifest.get("compiler_mode", "deterministic_s0"),
    }


def custom_smartscript_path(manifest: Mapping[str, Any], *, repo_root: Path | str | None = None) -> Path:
    """Return the canonical target path under ``<repo_root>/.ops/smartscripts/custom/``."""
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    script_id = _slugify(str(manifest.get("id") or manifest.get("plan_id") or "custom-smartscript"))
    return root / CUSTOM_SMARTSCRIPTS_REL_DIR / f"{script_id}.smartscript.json"


def dry_run_plan(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and return a topological dry-run execution plan using ``dag.lift_plan``."""
    plan = lift_plan(manifest)
    by_id = {node.id: node for node in plan.nodes}
    steps: list[dict[str, Any]] = []
    for idx, node_id in enumerate(plan.topo_order, start=1):
        node = by_id[node_id]
        tier = (
            "S1"
            if node.kind == "jev_s1"
            else ("S2" if node.kind in {"embedded_s2", "escalate_s2", "agentic_explore"} else "S0")
        )
        steps.append(
            {
                "order": idx,
                "id": node.id,
                "kind": node.kind,
                "tier": tier,
                "depends_on": list(node.depends_on),
                "action": (
                    node.spec.get("command")
                    or node.spec.get("ref")
                    or node.spec.get("prompt")
                    or node.spec.get("prompt_template")
                    or node.kind
                ),
            }
        )
    cost = _compute_cost_estimate([n.to_dict() for n in plan.nodes])
    return {
        "schema_version": plan.schema_version,
        "plan_id": plan.plan_id,
        "canonical_hash": plan.canonical_hash(),
        "topo_order": list(plan.topo_order),
        "step_count": len(steps),
        "cost_estimate": cost,
        "steps": steps,
    }


def _build_unified_diff(
    manifest: Mapping[str, Any],
    *,
    repo_root: Path | str | None = None,
) -> tuple[str, Path, bool]:
    target = custom_smartscript_path(manifest, repo_root=repo_root)
    rel_display = (CUSTOM_SMARTSCRIPTS_REL_DIR / target.name).as_posix()
    new_text = json.dumps(manifest, indent=2, sort_keys=False) + "\n"
    existed = target.is_file()
    old_text = target.read_text(encoding="utf-8") if existed else ""
    fromfile = rel_display if existed else "/dev/null"
    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=fromfile,
            tofile=rel_display,
        )
    )
    return "".join(diff_lines), target, existed


def preview_smartscript_diff(
    result: Mapping[str, Any],
    *,
    repo_root: Path | str | None = None,
) -> str:
    """Render a human-readable diff, cost breakdown, safety summary, and dry-run plan."""
    diff_text, target, existed = _build_unified_diff(result, repo_root=repo_root)
    plan_summary = dry_run_plan(result)
    cost = result.get("cost_estimate") or plan_summary["cost_estimate"]
    checks = list(result.get("safety_checks") or run_safety_checks(result))
    compiler_mode = result.get("compiler_mode", "unknown")
    fallback_reason = result.get("compiler_fallback_reason")

    lines = [
        f"SmartScript Preview: {result.get('id') or result.get('plan_id')} ({result.get('schema_version')})",
        f"Target path: {target} ({'overwrite' if existed else 'new file'}; NOT written)",
        f"Compiler mode: {compiler_mode}" + (f" [fallback: {fallback_reason}]" if fallback_reason else ""),
        (
            f"Cost estimate: {cost.get('estimated_tier')} "
            f"(S0={cost.get('s0_steps')}, S1={cost.get('s1_steps')}, S2={cost.get('s2_steps')})"
        ),
        "",
        "Dry-run execution order:",
    ]
    for step in plan_summary["steps"]:
        dep_note = f" <- {', '.join(step['depends_on'])}" if step["depends_on"] else ""
        lines.append(f"  {step['order']}. [{step['tier']}:{step['kind']}] {step['id']}{dep_note}")

    lines.append("")
    lines.append("Safety checks:")
    for chk in checks:
        lines.append(f"  [{str(chk.get('status', 'unknown')).upper()}] {chk.get('check')}: {chk.get('detail')}")

    lines.append("")
    lines.append("Unified diff:")
    lines.append(diff_text.rstrip("\n") if diff_text else "(no changes)")
    return "\n".join(lines)


def save_custom_smartscript(
    manifest: Mapping[str, Any],
    *,
    repo_root: Path | str | None = None,
) -> Path:
    """Validate and atomically persist a custom SmartScript manifest under ``.ops/smartscripts/custom/``."""
    if not isinstance(manifest, Mapping):
        raise DagValidationError(
            f"Refusing to save non-mapping SmartScript manifest: {type(manifest).__name__}"
        )
    checks = run_safety_checks(manifest)
    if not _safety_checks_passed(checks):
        failed = [f"{c['check']}: {c['detail']}" for c in checks if c["status"] == "fail"]
        raise DagValidationError(f"Refusing to save unsafe SmartScript: {'; '.join(failed)}")

    # Re-validate DAG structure before persisting.
    lift_plan(manifest)

    target = custom_smartscript_path(manifest, repo_root=repo_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(manifest, indent=2, sort_keys=False) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.stem[:16]}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(str(tmp_path), str(target))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return target


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.smartscripts.nl_creator",
        description="Compile a plain-English workflow description into a smartscript.v2 Hybrid DAG.",
    )
    parser.add_argument(
        "description",
        help="Plain-English description of the workflow to compile into a SmartScript.",
    )
    parser.add_argument(
        "--name",
        default=None,
        help="Optional slug/name override for the generated SmartScript.",
    )
    parser.add_argument(
        "--preview-diff",
        action="store_true",
        help="Show unified diff, cost estimate, dry-run order, and safety checks without writing files.",
    )
    parser.add_argument(
        "--save",
        action="store_true",
        help="Atomically write the validated SmartScript to <repo_root>/.ops/smartscripts/custom/<id>.smartscript.json.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON output.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repository root path for .ops/smartscripts/custom/ target resolution (defaults to cwd).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Disable OpenRouter S2 compilation and use the deterministic S0 compiler directly.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(argv) if argv is not None else list(sys.argv[1:])
    if raw_argv and raw_argv[0] == "create":
        raw_argv = raw_argv[1:]

    parser = _build_parser()
    args = parser.parse_args(raw_argv)

    repo_root = Path(args.repo_root) if args.repo_root else Path.cwd()
    manifest = compile_nl_to_smartscript(
        args.description,
        name=args.name,
        repo_root=repo_root,
        offline=bool(args.offline),
    )
    plan_summary = dry_run_plan(manifest)
    diff_text, target_path, existed = _build_unified_diff(manifest, repo_root=repo_root)

    saved_path: Path | None = None
    if args.save:
        saved_path = save_custom_smartscript(manifest, repo_root=repo_root)

    if args.json:
        payload: dict[str, Any] = {
            "status": "ok",
            "saved": saved_path is not None,
            "target_path": str(saved_path or target_path),
            "existed": existed,
            "manifest": manifest,
            "dry_run": plan_summary,
            "cost_estimate": manifest.get("cost_estimate"),
            "safety_checks": manifest.get("safety_checks"),
        }
        if args.preview_diff or not args.save:
            payload["diff"] = diff_text
        print(json.dumps(payload, indent=2, sort_keys=False))
        return 0

    if args.preview_diff or not args.save:
        print(preview_smartscript_diff(manifest, repo_root=repo_root))
    if saved_path is not None:
        action = "Overwrote" if existed else "Saved"
        print(f"{action} SmartScript: {saved_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "CUSTOM_SMARTSCRIPTS_REL_DIR",
    "DEFAULT_NL_CREATOR_MODEL",
    "compile_nl_to_smartscript",
    "compile_nl_to_smartscript_v2",
    "custom_smartscript_path",
    "dry_run_plan",
    "main",
    "preview_smartscript_diff",
    "run_safety_checks",
    "save_custom_smartscript",
]
