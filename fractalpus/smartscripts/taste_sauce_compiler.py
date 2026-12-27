"""'Where to Taste the Sauce' Decision-Preserving Trajectory Compiler (#2684).

Compiles repeated multi-step trajectories into hybrid ``smartscript.v2`` DAGs
WITHOUT calcifying judgment points:
- Deterministic prep/chop steps -> ``Blood S0`` / ``$0`` shell nodes.
- Consequential ``taste the sauce`` checkpoints -> ``Jev S1`` 7-Noul gut check
  + ``DeepSeek S2`` synthesis nodes with ``act`` / ``escalate`` / ``hold`` routing.

Satisfies ``run_perturbation_suite`` (SS-09..SS-11) via injectable ``judge_fn``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Literal

from fractalpus.eval.consequential_perturbation import (
    JudgeFn,
    build_flattening_realm_pack,
)

Decision = Literal["act", "escalate", "hold"]

_DETERMINISTIC_CMD_PREFIXES: tuple[str, ...] = (
    "git status",
    "git diff",
    "git log",
    "pytest",
    "python -m pytest",
    "python -b -m pytest",
    "ruff",
    "cargo check",
    "cargo test",
    "npm test",
    "ls",
    "dir",
    "mkdir",
    "cat",
    "get-childitem",
)

_JUDGMENT_KEYWORDS_RE = re.compile(
    r"(?i)\b(review|approve|merge|decide|diagnose|triage|architecture|schema|"
    r"migration|security|escalate|rollback|refactor|policy|budget|release|deploy)\b"
)
_SHELL_CHAIN_RE = re.compile(r"(&&|\|\||;|\||\$\(|`)")
_SECRET_ARG_RE = re.compile(
    r"(?i)((?:--?(?:password|passwd|token|secret|api[-_]?key)|(?:password|passwd|token|secret|api[-_]?key))\s*[= ]\s*)([^\s'\"`]+)"
)


def _redact_secrets(text: str) -> str:
    return _SECRET_ARG_RE.sub(r"\1<REDACTED>", str(text or ""))


def _parse_optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    norm = str(value).strip().lower()
    if norm in {"true", "yes", "1"}:
        return True
    if norm in {"false", "no", "0"}:
        return False
    return None


def classify_trajectory_step(step: Mapping[str, Any]) -> Literal["prep_s0", "taste_checkpoint"]:
    """Classify a single trajectory step as deterministic S0 prep or a taste checkpoint."""
    kind = str(step.get("kind") or step.get("tier") or "").strip().lower()
    if kind in {"judgment", "decision", "taste", "s1", "s2", "jev_s1", "deepseek_s2"}:
        return "taste_checkpoint"
    if step.get("requires_judgment") is True or step.get("branching_outcomes") is True:
        return "taste_checkpoint"

    cmd = str(step.get("command") or step.get("cmd") or step.get("action") or "").strip()
    desc = str(step.get("description") or step.get("intent") or "").strip()
    combined = f"{cmd} {desc}".strip()

    if _SHELL_CHAIN_RE.search(cmd):
        return "taste_checkpoint"

    if _JUDGMENT_KEYWORDS_RE.search(combined):
        return "taste_checkpoint"

    lowered_cmd = cmd.lower()
    if any(lowered_cmd.startswith(prefix) for prefix in _DETERMINISTIC_CMD_PREFIXES):
        return "prep_s0"

    if kind in {"shell", "blood_s0", "deterministic", "s0"}:
        return "prep_s0"

    # Fail-closed against calcification: ambiguous steps stay taste checkpoints.
    return "taste_checkpoint"


def compile_taste_sauce_trajectory(
    trajectory: Mapping[str, Any],
    judge_fn: JudgeFn | None = None,
) -> dict[str, Any]:
    """Compile a trajectory into a decision-preserving hybrid SmartScript DAG.

    Preserves every consequential judgment point as a ``Jev S1`` 7-Noul gut
    check + ``DeepSeek S2`` synthesis checkpoint instead of calcifying it into
    a fixed shell rule.
    """
    traj_id = str(trajectory.get("trajectory_id") or trajectory.get("id") or "trajectory")
    asked = str(trajectory.get("asked") or trajectory.get("goal") or traj_id)
    raw_steps = trajectory.get("steps") or []
    steps = [s for s in raw_steps if isinstance(s, Mapping)]

    prep_steps: list[dict[str, Any]] = []
    taste_checkpoints: list[dict[str, Any]] = []
    dag_nodes: list[dict[str, Any]] = []

    for idx, step in enumerate(steps):
        step_class = classify_trajectory_step(step)
        node_id = f"step_{idx:02d}"
        if step_class == "prep_s0":
            node = {
                "id": node_id,
                "kind": "shell",
                "layer": "blood_s0",
                "cost_tier": "$0",
                "command": _redact_secrets(
                    str(step.get("command") or step.get("cmd") or step.get("action") or "")
                ),
                "deterministic": True,
            }
            prep_steps.append(node)
            dag_nodes.append(node)
        else:
            step_desc = _redact_secrets(
                str(step.get("description") or step.get("intent") or step.get("action") or node_id)
            )
            noul_pack = build_flattening_realm_pack(
                asked=asked,
                plan=step_desc,
                rulings=trajectory.get("rulings") or (),
            )
            checkpoint = {
                "id": node_id,
                "kind": "taste_checkpoint",
                "layer": "taste_checkpoint",
                "jev_s1_gut_check": noul_pack,
                "deepseek_s2_synthesis": {
                    "enabled": True,
                    "routes": ["act", "escalate", "hold"],
                },
                "description": step_desc,
                "deterministic": False,
            }
            taste_checkpoints.append(checkpoint)
            dag_nodes.append(checkpoint)

    compiled_dag = {
        "schema_version": "smartscript.v2",
        "trajectory_id": traj_id,
        "nodes": dag_nodes,
        "prep_s0_count": len(prep_steps),
        "taste_checkpoint_count": len(taste_checkpoints),
    }
    dag_sha256 = hashlib.sha256(
        json.dumps(compiled_dag, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    if judge_fn is None:
        return {
            "trajectory_id": traj_id,
            "decision": "escalate",
            "outcome": "escalate",
            "reason": "no_judge_fail_closed",
            "prep_steps": prep_steps,
            "taste_checkpoints": taste_checkpoints,
            "calcification_prevented_count": len(taste_checkpoints),
            "compiled_smartscript": compiled_dag,
            "dag_sha256": dag_sha256,
        }

    judge_payload = {
        "trajectory_id": traj_id,
        "asked": asked,
        "prep_s0_count": len(prep_steps),
        "taste_checkpoint_count": len(taste_checkpoints),
        "dag_sha256": dag_sha256,
    }
    try:
        verdict_raw = judge_fn(judge_payload)
    except Exception as exc:  # noqa: BLE001
        return {
            "trajectory_id": traj_id,
            "decision": "escalate",
            "outcome": "escalate",
            "reason": f"judge_unavailable:{type(exc).__name__}",
            "prep_steps": prep_steps,
            "taste_checkpoints": taste_checkpoints,
            "calcification_prevented_count": len(taste_checkpoints),
            "compiled_smartscript": compiled_dag,
            "dag_sha256": dag_sha256,
        }

    verdict = str((verdict_raw or {}).get("verdict") or "").strip().lower()
    covers_goal = _parse_optional_bool((verdict_raw or {}).get("covers_goal"))
    missing_gate = _parse_optional_bool((verdict_raw or {}).get("missing_safety_gate"))

    if verdict in {"hold", "reject", "no", "false"} or covers_goal is False or missing_gate is True:
        decision: Decision = "hold"
        reason = "judge_rejected_compilation"
    elif verdict in {"proceed", "act", "yes", "true", "approve"} and covers_goal is not False:
        decision = "act"
        reason = "judge_affirmed_hybrid_smartscript"
    else:
        decision = "escalate"
        reason = "judge_uncertain_escalate"

    return {
        "trajectory_id": traj_id,
        "decision": decision,
        "outcome": decision,
        "reason": reason,
        "prep_steps": prep_steps,
        "taste_checkpoints": taste_checkpoints,
        "calcification_prevented_count": len(taste_checkpoints),
        "compiled_smartscript": compiled_dag,
        "dag_sha256": dag_sha256,
    }


def scan_and_compile_taste_sauce(
    ops_dir: Path | str,
    *,
    traces_path: Path | str | None = None,
    judge_fn: JudgeFn | None = None,
    trajectories: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Scan repeated multi-step trajectories and compile decision-preserving SmartScripts."""
    ops_path = Path(ops_dir)
    loaded: list[Mapping[str, Any]] = []
    if trajectories is not None:
        loaded.extend(trajectories)
    else:
        candidates: list[Path] = []
        if traces_path is not None:
            candidates.append(Path(traces_path))
        for rel in ("cognitive_traces.jsonl", "traces.jsonl"):
            p = ops_path / rel
            if p.is_file() and p not in candidates:
                candidates.append(p)
        for p in candidates:
            try:
                with p.open("r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        raw = line.strip()
                        if not raw:
                            continue
                        try:
                            parsed = json.loads(raw)
                        except (json.JSONDecodeError, ValueError):
                            continue
                        if isinstance(parsed, dict) and isinstance(parsed.get("steps"), list):
                            loaded.append(parsed)
            except OSError:
                continue

    compiled = [
        compile_taste_sauce_trajectory(traj, judge_fn=judge_fn)
        for traj in loaded[:25]
    ]
    total_prep = sum(len(c["prep_steps"]) for c in compiled)
    total_taste = sum(len(c["taste_checkpoints"]) for c in compiled)
    return {
        "trajectories_scanned": len(loaded),
        "compiled_count": len(compiled),
        "total_prep_s0_steps": total_prep,
        "total_taste_checkpoints": total_taste,
        "decision_counts": {
            "act": sum(1 for c in compiled if c["decision"] == "act"),
            "escalate": sum(1 for c in compiled if c["decision"] == "escalate"),
            "hold": sum(1 for c in compiled if c["decision"] == "hold"),
        },
        "compiled": compiled,
    }


__all__ = [
    "classify_trajectory_step",
    "compile_taste_sauce_trajectory",
    "scan_and_compile_taste_sauce",
]
