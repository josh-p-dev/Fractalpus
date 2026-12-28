"""4-Rung Taste-the-Sauce Crystallizer & Jev 1.16 Semantic Boundary Portal Compiler.

Composes with Fractalpus primitives (zero duplicate wheels, zero invented caps):
- :mod:`fractalpus.smartscripts.jev_s1_adapter`: ``ConformalGate``, ``ask_s1_pack``,
  ``HOSTED_JEV_MODEL_ID``, ``HOSTED_JEV_ENDPOINT``, ``estimate_hosted_jev_cost_usd``,
  ``validate_wire_questions``
- :mod:`fractalpus.smartscripts.dag`: ``PLAN_SCHEMA_VERSION``,
  ``DEFAULT_EMBEDDED_S2_MODEL``, ``DagNode``, ``DagPlan``, ``compile_dag``
- :mod:`fractalpus.crystallizer.differential_oracle`: ``MIN_E_VALUE_FLOOR``,
  ``DEFAULT_E_VALUE_THRESHOLD``, ``canonical_json_bytes``, ``run_differential_oracle``
- :mod:`fractalpus.eval_firewall`: ``SymmetricEProcess``

Pure Python 3.10+ standard library plus internal Fractalpus primitives.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Literal

from fractalpus.crystallizer.differential_oracle import (
    DEFAULT_E_VALUE_THRESHOLD,
    MIN_E_VALUE_FLOOR,
    canonical_json_bytes,
    run_differential_oracle,
)
from fractalpus.eval_firewall import SymmetricEProcess
from fractalpus.smartscripts.dag import (
    DEFAULT_EMBEDDED_S2_MODEL,
    PLAN_SCHEMA_VERSION,
    DagNode,
    DagPlan,
    DagValidationError,
    canonical_hash,
    compile_dag,
)
from fractalpus.smartscripts.jev_s1_adapter import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    ConformalGate,
    TriState,
    ask_s1_pack,
    estimate_hosted_jev_cost_usd,
    validate_wire_questions,
)

__all__ = [
    "ALL_RUNGS",
    "DEFAULT_ACT_THRESHOLD",
    "DEFAULT_E_VALUE_THRESHOLD",
    "DEFAULT_HOLD_THRESHOLD",
    "DEFAULT_MIN_OCCURRENCES",
    "DEFAULT_TRACES_PATH",
    "MIN_E_VALUE_FLOOR",
    "RUNG_0_BLOOD_DETERMINISTIC",
    "RUNG_1_JEV_CALIBRATED_GATE",
    "RUNG_2_EMBEDDED_DEEPSEEK_S2",
    "RUNG_3_FRONTIER_AGENTIC_S2",
    "CrystallizationReport",
    "EquivalenceVerification",
    "MinedTrajectory",
    "MotifCluster",
    "PortalManifest",
    "RungAssignment",
    "compile_portal_manifest",
    "crystallize_traces",
    "mine_expensive_success_trajectories",
    "partition_step_to_rung",
    "partition_trajectory_rungs",
    "redact_payload",
    "redact_secrets",
    "verify_portal_equivalence",
]

RUNG_0_BLOOD_DETERMINISTIC = "rung_0_blood_deterministic"
RUNG_1_JEV_CALIBRATED_GATE = "rung_1_jev_calibrated_gate"
RUNG_2_EMBEDDED_DEEPSEEK_S2 = "rung_2_embedded_deepseek_s2"
RUNG_3_FRONTIER_AGENTIC_S2 = "rung_3_frontier_agentic_s2"

ALL_RUNGS: tuple[str, ...] = (
    RUNG_0_BLOOD_DETERMINISTIC,
    RUNG_1_JEV_CALIBRATED_GATE,
    RUNG_2_EMBEDDED_DEEPSEEK_S2,
    RUNG_3_FRONTIER_AGENTIC_S2,
)

RungId = Literal[
    "rung_0_blood_deterministic",
    "rung_1_jev_calibrated_gate",
    "rung_2_embedded_deepseek_s2",
    "rung_3_frontier_agentic_s2",
]

DEFAULT_TRACES_PATH = Path(".ops") / "cognitive_traces.jsonl"
DEFAULT_MIN_OCCURRENCES: int = 2
DEFAULT_ACT_THRESHOLD: float = 0.80
DEFAULT_HOLD_THRESHOLD: float = 0.40

# ---------------------------------------------------------------------------
# Secret redaction (before any Jev egress or manifest serialization)
# ---------------------------------------------------------------------------

_SECRET_KEY_RE = re.compile(
    r"(?i)(?:^|[_.-])(?:api[_-]?key|access[_-]?key|secret[_-]?key|private[_-]?key|"
    r"auth[_-]?token|access[_-]?token|refresh[_-]?token|id[_-]?token|client[_-]?secret|"
    r"token|secret|password|passwd|pwd|credential|credentials|"
    r"authorization|bearer|cookie|set[_-]?cookie)(?:$|[_.-])"
)
_SECRET_ARG_RE = re.compile(
    r"(?i)((?:--?(?:password|passwd|pwd|token|secret|api[-_]?key|access[-_]?key|"
    r"private[-_]?key|credential|credentials|authorization|auth|cookie)|"
    r"\b(?:password|passwd|pwd|token|secret|api[-_]?key|access[-_]?key|"
    r"private[-_]?key|credential|credentials|authorization|cookie))"
    r"[\"']?\s*[:= ]\s*(?:Bearer\s+)?)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s'\"`,;]+)"
)
_SECRET_VALUE_RE = re.compile(
    r"(?i)(\bbearer\s+)(?!<REDACTED>)[^\s'\"`,;]+"
    r"|\b(?:sk-[A-Za-z0-9_-]{4,}|gh[pousr]_[A-Za-z0-9_]{8,}|AKIA[0-9A-Z]{16})\b"
)


def redact_secrets(text: str) -> str:
    """Redact credentials, API keys, and bearer tokens from free-form text."""
    redacted = _SECRET_ARG_RE.sub(r"\1<REDACTED>", text)
    redacted = _SECRET_VALUE_RE.sub(
        lambda m: f"{m.group(1)}<REDACTED>" if m.group(1) else "<REDACTED>",
        redacted,
    )
    return redacted


def redact_payload(value: Any) -> Any:
    """Recursively redact secrets from nested dicts/lists/strings."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _SECRET_KEY_RE.search(key_str):
                out[key_str] = "<REDACTED>"
            else:
                out[key_str] = redact_payload(v)
        return out
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    if isinstance(value, tuple):
        return [redact_payload(item) for item in value]
    return value


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _validate_gate_thresholds(act_threshold: float, hold_threshold: float) -> ConformalGate:
    if isinstance(act_threshold, bool) or isinstance(hold_threshold, bool):
        raise ValueError("act_threshold and hold_threshold must be floats, not bools")
    act = float(act_threshold)
    hold = float(hold_threshold)
    if not (0.0 <= hold < act <= 1.0):
        raise ValueError(
            f"ConformalGate thresholds must satisfy 0.0 <= hold_threshold < act_threshold <= 1.0 "
            f"(got hold_threshold={hold}, act_threshold={act})"
        )
    return ConformalGate(act_threshold=act, hold_threshold=hold)


def _validate_e_value_threshold(e_value_threshold: float) -> float:
    if isinstance(e_value_threshold, bool):
        raise ValueError("e_value_threshold must be a float, not bool")
    val = float(e_value_threshold)
    if math.isnan(val) or math.isinf(val) or val < MIN_E_VALUE_FLOOR:
        raise ValueError(
            f"e_value_threshold must be >= MIN_E_VALUE_FLOOR ({MIN_E_VALUE_FLOOR}), got {e_value_threshold!r}"
        )
    return val


# ---------------------------------------------------------------------------
# 1. Expensive-Success S2 Trace Mining
# ---------------------------------------------------------------------------

_SUCCESS_STATUSES: frozenset[str] = frozenset(
    {"ok", "success", "succeeded", "completed", "passed", "green", "done"}
)
_FAILURE_STATUSES: frozenset[str] = frozenset(
    {"fail", "failed", "error", "errored", "aborted", "cancelled", "timeout", "crash"}
)
_NON_SUCCESS_STATUSES: frozenset[str] = frozenset(
    {
        "running",
        "in_progress",
        "pending",
        "queued",
        "waiting",
        "skipped",
        "skip",
        "unknown",
        "none",
        "partial",
        "incomplete",
    }
)
_UNCERTAIN_STATUSES: frozenset[str] = frozenset(
    {"cannot-tell", "cannot_tell", "uncertain"}
)


@dataclass(frozen=True)
class MinedTrajectory:
    """Normalized S2 trajectory mined from JSONL traces."""

    trajectory_id: str
    motif_key: str
    steps: tuple[dict[str, Any], ...]
    succeeded: bool
    expensive: bool
    cost_score: float
    cost_signals: tuple[str, ...]
    io_vectors: tuple[dict[str, Any], ...]
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trajectory_id": self.trajectory_id,
            "motif_key": self.motif_key,
            "steps": list(self.steps),
            "succeeded": self.succeeded,
            "expensive": self.expensive,
            "cost_score": round(self.cost_score, 6),
            "cost_signals": list(self.cost_signals),
            "io_vector_count": len(self.io_vectors),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class MotifCluster:
    """Repeated Expensive-Success trajectory motif cluster."""

    motif_key: str
    occurrences: int
    representative: MinedTrajectory
    trajectory_ids: tuple[str, ...]
    mean_cost_score: float
    all_io_vectors: tuple[dict[str, Any], ...]
    trajectories: tuple[MinedTrajectory, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "motif_key": self.motif_key,
            "occurrences": self.occurrences,
            "trajectory_ids": list(self.trajectory_ids),
            "mean_cost_score": round(self.mean_cost_score, 6),
            "io_vector_count": len(self.all_io_vectors),
            "representative": self.representative.to_dict(),
        }


def _is_row_succeeded(row: Mapping[str, Any]) -> bool:
    if "succeeded" in row and isinstance(row["succeeded"], bool):
        return row["succeeded"]
    if "exit_code" in row and row["exit_code"] is not None:
        if isinstance(row["exit_code"], bool):
            return False
        try:
            if int(row["exit_code"]) != 0:
                return False
        except (TypeError, ValueError):
            return False
    status = str(row.get("status") or row.get("outcome") or "").strip().lower()
    if status in _FAILURE_STATUSES or status in _NON_SUCCESS_STATUSES:
        return False
    if status in _SUCCESS_STATUSES:
        return True
    if "exit_code" in row and row["exit_code"] == 0:
        return True
    return False


def _step_signature(step: Mapping[str, Any]) -> str:
    tool = str(step.get("tool_name") or step.get("kind") or step.get("type") or "step").strip().lower()
    cmd = str(
        step.get("command_skeleton")
        or step.get("signature")
        or step.get("command")
        or step.get("action")
        or ""
    ).strip()
    if not cmd and isinstance(step.get("argv_template"), Sequence) and not isinstance(
        step.get("argv_template"), (str, bytes)
    ):
        cmd = " ".join(str(x) for x in step["argv_template"])
    cmd_head = " ".join(cmd.split()[:3]).lower() if cmd else ""
    return f"{tool}:{cmd_head}" if cmd_head else tool


def _compute_motif_key(steps: Sequence[Mapping[str, Any]]) -> str:
    sigs = [_step_signature(s) for s in steps]
    digest = hashlib.sha256("|".join(sigs).encode("utf-8")).hexdigest()[:16]
    return f"motif-{digest}"


def _extract_io_vectors(row: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    vectors: list[dict[str, Any]] = []
    raw_vecs = row.get("io_vectors")
    if isinstance(raw_vecs, Sequence) and not isinstance(raw_vecs, (str, bytes)):
        for item in raw_vecs:
            if isinstance(item, Mapping) and "input" in item and "output" in item:
                entry: dict[str, Any] = {
                    "input": redact_payload(item["input"]),
                    "output": redact_payload(item["output"]),
                }
                if "candidate_output" in item:
                    entry["candidate_output"] = redact_payload(item["candidate_output"])
                step_idx_val = item.get("step_index")
                if isinstance(step_idx_val, int) and not isinstance(step_idx_val, bool) and step_idx_val >= 0:
                    entry["step_index"] = step_idx_val
                vectors.append(entry)
    if "input" in row and "output" in row:
        row_entry: dict[str, Any] = {
            "input": redact_payload(row["input"]),
            "output": redact_payload(row["output"]),
        }
        if "candidate_output" in row:
            row_entry["candidate_output"] = redact_payload(row["candidate_output"])
        row_step_idx = row.get("step_index")
        if isinstance(row_step_idx, int) and not isinstance(row_step_idx, bool) and row_step_idx >= 0:
            row_entry["step_index"] = row_step_idx
        vectors.append(row_entry)
    for step_idx, step in enumerate(steps):
        if "input" in step and "output" in step:
            step_entry: dict[str, Any] = {
                "input": redact_payload(step["input"]),
                "output": redact_payload(step["output"]),
                "step_index": step_idx,
            }
            if "candidate_output" in step:
                step_entry["candidate_output"] = redact_payload(step["candidate_output"])
            vectors.append(step_entry)
    if not vectors:
        sources: list[Mapping[str, Any]] = [s for s in steps if isinstance(s, Mapping)]
        if not sources:
            sources = [row]
        output_derived_keys = frozenset(
            {
                "fingerprint",
                "stdout_sha256",
                "stderr_sha256",
                "output_sha256",
                "exit_code",
                "status",
                "duration_ms",
                "outcome",
                "stdout",
                "stderr",
                "output",
                "result",
                "digest",
            }
        )
        allowed_pre_exec_metadata_keys = frozenset(
            {"input_keys", "workspace_present", "trace_kind"}
        )
        payload_output_keys = frozenset(
            {"stdout_sha256", "stderr_sha256", "output_sha256", "digest", "result", "stdout", "output"}
        )
        input_keys = ("tool_name", "signature", "command_skeleton", "argv_template", "cwd_rel", "metadata")
        output_keys = ("status", "exit_code", "duration_ms", "stdout_sha256", "stderr_sha256", "output_sha256", "digest", "result", "stdout", "stderr", "output")
        for step_idx, src in enumerate(sources):
            event_type = str(src.get("event_type") or "").strip().lower()
            if event_type.startswith("pre"):
                continue
            raw_status = str(src.get("status") or src.get("outcome") or "").strip().lower()
            if raw_status in _NON_SUCCESS_STATUSES or raw_status in _FAILURE_STATUSES:
                continue
            has_real_exit_code = src.get("exit_code") is not None
            has_real_status = raw_status not in {""}
            if not (has_real_exit_code or has_real_status):
                continue
            raw_exit_code = src.get("exit_code")
            if isinstance(raw_exit_code, bool) or raw_exit_code not in (None, 0) or not _is_row_succeeded(src):
                continue
            obs_input = {
                k: src[k]
                for k in input_keys
                if k in src and k not in output_derived_keys and src[k] is not None
            }
            if isinstance(obs_input.get("metadata"), Mapping):
                filtered_meta: dict[str, Any] = {}
                for mk, mv in obs_input["metadata"].items():
                    key_str = str(mk)
                    if key_str not in allowed_pre_exec_metadata_keys:
                        continue
                    if isinstance(mv, (Mapping, set)):
                        continue
                    if isinstance(mv, (list, tuple)) and not (
                        key_str == "input_keys" and all(isinstance(item, str) for item in mv)
                    ):
                        continue
                    filtered_meta[mk] = mv
                if filtered_meta:
                    obs_input["metadata"] = filtered_meta
                else:
                    obs_input.pop("metadata", None)
            obs_output = {k: src[k] for k in output_keys if k in src and src[k] is not None}
            has_meaningful_payload = any(
                obs_output.get(pk) not in (None, "", [], {})
                for pk in payload_output_keys
            )
            if not has_meaningful_payload:
                continue
            if obs_input and obs_output:
                vectors.append(
                    {
                        "input": redact_payload(obs_input),
                        "output": redact_payload(obs_output),
                        "source": "observed_trace_v2",
                        "step_index": step_idx,
                    }
                )
    return vectors


def _compute_cost_metrics(row: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]) -> tuple[float, list[str], bool]:
    signals: list[str] = []
    explicit_expensive = bool(row.get("expensive") is True)
    if explicit_expensive:
        signals.append("explicit_expensive")

    retries = int(row.get("retries") or 0)
    if retries > 0:
        signals.append(f"retries:{retries}")

    turns = int(row.get("turns") or len(steps))
    if turns >= 5:
        signals.append(f"high_turns:{turns}")

    tokens = int(row.get("tokens") or row.get("total_tokens") or 0)
    if tokens >= 4000:
        signals.append(f"high_tokens:{tokens}")

    cost_usd = float(row.get("cost_usd") or 0.0)
    if cost_usd >= 0.05:
        signals.append(f"high_cost_usd:{cost_usd:.4f}")

    duration_ms = float(row.get("duration_ms") or 0.0)
    if duration_ms == 0.0:
        duration_ms = sum(float(s.get("duration_ms") or 0.0) for s in steps)
    if duration_ms >= 10_000.0:
        signals.append(f"high_latency_ms:{duration_ms:.0f}")

    # Detect redundant repeated commands within a single trajectory.
    sigs = [_step_signature(s) for s in steps]
    redundant_count = len(sigs) - len(set(sigs))
    if redundant_count > 0:
        signals.append(f"redundant_steps:{redundant_count}")

    cost_score = (
        retries * 2.5
        + redundant_count * 1.5
        + turns * 0.4
        + (tokens / 2000.0)
        + (cost_usd * 40.0)
        + (duration_ms / 15_000.0)
        + (5.0 if explicit_expensive else 0.0)
    )
    intrinsic_expensive = explicit_expensive or bool(signals)
    return cost_score, signals, intrinsic_expensive


def _reconstruct_step_from_event(event: Mapping[str, Any]) -> dict[str, Any]:
    step: dict[str, Any] = {
        "tool_name": event.get("tool_name") or event.get("tool") or event.get("kind") or "shell",
        "signature": event.get("signature"),
        "command_skeleton": event.get("command_skeleton") or event.get("command"),
        "argv_template": event.get("argv_template"),
        "status": event.get("status"),
        "exit_code": event.get("exit_code"),
        "duration_ms": event.get("duration_ms"),
        "metadata": event.get("metadata") if isinstance(event.get("metadata"), Mapping) else {},
    }
    for passthrough in (
        "code",
        "source",
        "expression",
        "input",
        "output",
        "input_schema",
        "output_schema",
        "side_effects",
        "kind",
        "cwd_rel",
        "fingerprint",
        "event_type",
        "stdout_sha256",
        "stderr_sha256",
        "output_sha256",
        "digest",
        "result",
        "stdout",
        "stderr",
    ):
        if passthrough in event:
            step[passthrough] = event[passthrough]
    return redact_payload(step)


def _iter_raw_records(
    traces_path: Path | str | None,
    records: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    raw_rows: list[dict[str, Any]] = []
    if records is not None:
        for rec in records:
            if isinstance(rec, Mapping):
                raw_rows.append(dict(rec))
    if traces_path is not None:
        path = Path(traces_path)
        if not path.exists():
            raise FileNotFoundError(f"Traces file not found: {path}")
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, Mapping):
                    raw_rows.append(dict(parsed))
    return raw_rows


def _normalize_records_to_trajectories(raw_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    structured: list[dict[str, Any]] = []
    event_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for idx, row in enumerate(raw_rows):
        if isinstance(row.get("steps"), Sequence) and not isinstance(row.get("steps"), (str, bytes)):
            traj = dict(row)
            traj.setdefault("trajectory_id", str(row.get("trajectory_id") or row.get("id") or f"traj-{idx}"))
            traj["steps"] = [redact_payload(dict(s)) for s in row["steps"] if isinstance(s, Mapping)]
            structured.append(traj)
        else:
            group_id = str(
                row.get("session_id")
                or row.get("conversation_id")
                or row.get("trajectory_id")
                or f"session-{idx}"
            )
            event_groups[group_id].append(dict(row))

    for group_id, events in event_groups.items():
        steps = [_reconstruct_step_from_event(ev) for ev in events]
        retries = sum(1 for ev in events if ev.get("exit_code") not in (None, 0) or str(ev.get("status", "")).lower() in _FAILURE_STATUSES)
        last_ev = events[-1] if events else {}
        succeeded = _is_row_succeeded(last_ev)
        total_tokens = sum(int(ev.get("tokens") or ev.get("total_tokens") or 0) for ev in events)
        total_cost = sum(float(ev.get("cost_usd") or 0.0) for ev in events)
        total_duration = sum(float(ev.get("duration_ms") or 0.0) for ev in events)
        structured.append(
            {
                "trajectory_id": group_id,
                "steps": steps,
                "succeeded": succeeded,
                "retries": retries,
                "turns": len(steps),
                "tokens": total_tokens,
                "cost_usd": total_cost,
                "duration_ms": total_duration,
                "expensive": any(bool(ev.get("expensive") is True) for ev in events),
                "metadata": {"source_format": "cognitive_traces_event_stream", "event_count": len(events)},
            }
        )

    return structured


def mine_expensive_success_trajectories(
    traces_path: Path | str | None = DEFAULT_TRACES_PATH,
    *,
    records: Sequence[Mapping[str, Any]] | None = None,
    min_occurrences: int = DEFAULT_MIN_OCCURRENCES,
) -> list[MotifCluster]:
    """Mine repeated Expensive-Success S2 trajectories with zero invented caps."""
    if min_occurrences < 1:
        raise ValueError(f"min_occurrences must be >= 1, got {min_occurrences}")

    effective_path = None if (records is not None and traces_path == DEFAULT_TRACES_PATH) else traces_path
    raw_rows = _iter_raw_records(effective_path, records)
    normalized = _normalize_records_to_trajectories(raw_rows)
    if not normalized:
        return []

    scored: list[tuple[dict[str, Any], float, list[str], bool, bool]] = []
    for traj in normalized:
        steps = traj.get("steps") or []
        if not steps:
            continue
        succeeded = _is_row_succeeded(traj)
        cost_score, signals, intrinsic_expensive = _compute_cost_metrics(traj, steps)
        scored.append((traj, cost_score, signals, intrinsic_expensive, succeeded))

    if not scored:
        return []

    # Data-driven Pareto p75 threshold across all succeeded trajectories.
    succeeded_costs = sorted(item[1] for item in scored if item[4])
    p75_threshold = 0.0
    if succeeded_costs:
        p75_idx = min(len(succeeded_costs) - 1, max(0, int(math.ceil(0.75 * len(succeeded_costs))) - 1))
        p75_threshold = succeeded_costs[p75_idx]

    grouped: dict[str, list[MinedTrajectory]] = defaultdict(list)
    for traj, cost_score, signals, intrinsic_expensive, succeeded in scored:
        if not succeeded:
            continue
        is_pareto_expensive = cost_score >= p75_threshold and cost_score > 0.0
        if not (intrinsic_expensive or is_pareto_expensive):
            continue
        final_signals = list(signals)
        if is_pareto_expensive and "pareto_p75" not in final_signals:
            final_signals.append("pareto_p75")
        steps_tuple = tuple(redact_payload(dict(s)) for s in traj["steps"])
        motif_key = _compute_motif_key(steps_tuple)
        io_vecs = tuple(_extract_io_vectors(traj, steps_tuple))
        mined = MinedTrajectory(
            trajectory_id=str(traj["trajectory_id"]),
            motif_key=motif_key,
            steps=steps_tuple,
            succeeded=True,
            expensive=True,
            cost_score=cost_score,
            cost_signals=tuple(final_signals),
            io_vectors=io_vecs,
            metadata=redact_payload(dict(traj.get("metadata") or {})),
        )
        grouped[motif_key].append(mined)

    clusters: list[MotifCluster] = []
    for motif_key, items in grouped.items():
        if len(items) < min_occurrences:
            continue
        all_vecs: list[dict[str, Any]] = []
        for item in items:
            all_vecs.extend(item.io_vectors)
        mean_cost = sum(item.cost_score for item in items) / len(items)
        clusters.append(
            MotifCluster(
                motif_key=motif_key,
                occurrences=len(items),
                representative=items[0],
                trajectory_ids=tuple(item.trajectory_id for item in items),
                mean_cost_score=mean_cost,
                all_io_vectors=tuple(all_vecs),
                trajectories=tuple(items),
            )
        )

    clusters.sort(key=lambda c: (-c.occurrences, -c.mean_cost_score, c.motif_key))
    return clusters


# ---------------------------------------------------------------------------
# 2. 4-Rung Partitioning with 3-Outcome Conformal Gate
# ---------------------------------------------------------------------------

_DESTRUCTIVE_RE = re.compile(
    r"(?i)(?:rm\s+-rf|git\s+push\s+--force|git\s+reset\s+--hard|drop\s+table|"
    r"delete\s+from|format\s+[a-z]:|mkfs\.|shutdown|reboot|chmod\s+777)"
)
_SHELL_CHAIN_RE = re.compile(r"(&&|\|\||;|\||\$\(|`)")
_JUDGMENT_RE = re.compile(
    r"(?i)\b(review|approve|merge|decide|diagnose|triage|architecture|schema|"
    r"migration|security|escalate|rollback|refactor|policy|budget|release|deploy|classify|verify)\b"
)
_SYNTHESIS_RE = re.compile(
    r"(?i)\b(synthesize|summarize|extract|plan|generate_json|structured_extract|parse_report)\b"
)
_FRONTIER_RE = re.compile(
    r"(?i)\b(multi_file|multi-file|open_ended|open-ended|cross_repo|redesign|agentic|debug_unknown)\b"
)
_NONDETERMINISTIC_MODULES: frozenset[str] = frozenset(
    {"subprocess", "os", "random", "time", "datetime", "socket", "urllib", "http", "requests", "shutil", "pathlib"}
)
_NONDETERMINISTIC_CALLS: frozenset[str] = frozenset(
    {"open", "exec", "eval", "__import__", "input", "system", "popen", "run", "Popen"}
)


@dataclass(frozen=True)
class RungAssignment:
    """4-rung partitioning result for a single trajectory step."""

    step_index: int
    step_id: str
    rung: RungId
    gate_decision: TriState
    confidence: float | None
    receipt_source: Literal["hosted_jev", "deterministic_fallback"]
    receipt: dict[str, Any]
    reason: str
    redacted_step: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "step_id": self.step_id,
            "rung": self.rung,
            "gate_decision": self.gate_decision,
            "confidence": self.confidence,
            "receipt_source": self.receipt_source,
            "receipt": dict(self.receipt),
            "reason": self.reason,
            "redacted_step": dict(self.redacted_step),
        }


def _analyze_python_ast_determinism(code: str) -> dict[str, Any]:
    """Run real Python AST analysis to detect purity vs side-effects/nondeterminism."""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return {
            "ast_parsed": False,
            "is_pure": False,
            "impure_signals": [f"syntax_error:{exc.msg}"],
            "determinism_score": 0.45,
        }

    impure: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in _NONDETERMINISTIC_MODULES:
                    impure.append(f"import:{root}")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in _NONDETERMINISTIC_MODULES:
                impure.append(f"import_from:{root}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                if node.func.id in _NONDETERMINISTIC_CALLS:
                    impure.append(f"call:{node.func.id}")
            elif isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                if isinstance(node.func.value, ast.Name) and node.func.value.id in _NONDETERMINISTIC_MODULES:
                    impure.append(f"attr_call:{node.func.value.id}.{attr}")
                elif attr in {"write", "write_text", "write_bytes", "unlink", "rmdir", "remove", "system", "popen"}:
                    impure.append(f"io_attr:{attr}")

    is_pure = len(impure) == 0
    score = 0.92 if is_pure else max(0.20, 0.60 - 0.15 * len(impure))
    return {
        "ast_parsed": True,
        "is_pure": is_pure,
        "impure_signals": sorted(set(impure)),
        "determinism_score": round(score, 4),
    }


def _is_hosted_jev_configured() -> bool:
    if os.environ.get("JEV_API_KEY") or os.environ.get("JEV_ENDPOINT") or os.environ.get("JEV_API_KEY_FILE"):
        return True
    try:
        from fractalpus.smartscripts import jev_s1_adapter

        is_configured = jev_s1_adapter._resolve_adapter_helper("is_configured")
        if callable(is_configured):
            return bool(is_configured())
    except Exception:
        return False
    return False


_DETERMINISM_SCORE_CRITERIA: tuple[str, ...] = (
    "0: unsafe, destructive, or requires full frontier agentic reasoning",
    "1: low confidence; ambiguous or significant side-effects",
    "2: moderate confidence; bounded judgment or partial nondeterminism",
    "3: high confidence; mostly deterministic with clear schema/contract",
    "4: very high confidence; pure, idempotent, and fully deterministic",
)
_DETERMINISM_SCORE_MAX: float = float(len(_DETERMINISM_SCORE_CRITERIA) - 1)


def _build_jev_partition_questions(step_summary: str) -> list[dict[str, Any]]:
    return validate_wire_questions(
        [
            {
                "id": "rung_choice",
                "type": "choice",
                "instructions": f"Select execution rung for step: {step_summary}",
                "criteria": {
                    RUNG_0_BLOOD_DETERMINISTIC: "Pure deterministic computation or idempotent tool call with zero semantic judgment needed.",
                    RUNG_1_JEV_CALIBRATED_GATE: "Bounded classification, verification, or safety gate suited for a calibrated hosted Jev S1 decision.",
                    RUNG_2_EMBEDDED_DEEPSEEK_S2: "Structured synthesis, extraction, or bounded multi-step reasoning suited for embedded S2.",
                    RUNG_3_FRONTIER_AGENTIC_S2: "Open-ended, high-risk, destructive, or cross-file agentic work requiring frontier S2 escalation.",
                },
            },
            {
                "id": "determinism_score",
                "type": "score",
                "instructions": f"Score confidence that this step can safely execute at its assigned rung without frontier escalation: {step_summary}",
                "criteria": list(_DETERMINISM_SCORE_CRITERIA),
            },
            {
                "id": "safety_veto",
                "type": "noul",
                "instructions": f"Does this step pose a destructive or policy safety veto risk? {step_summary}",
            },
        ]
    )


def _extract_jev_fields(
    answer: Any,
    *,
    is_hosted_answers: bool = False,
) -> tuple[str | None, float | None, bool, bool]:
    """Extract (rung_hint, confidence, safety_veto, uncertain) from Jev answer."""
    if not isinstance(answer, Mapping):
        return None, None, False, True

    has_nested_answers = isinstance(answer.get("answers"), Mapping)
    is_hosted_nested = is_hosted_answers or has_nested_answers
    answers_map: Mapping[str, Any] = answer["answers"] if has_nested_answers else answer

    rung_hint: str | None = None
    raw_rung = answers_map.get("rung_choice") or answers_map.get("rung") or answers_map.get("choice")
    if raw_rung is None:
        raw_rung = answer.get("rung_choice") or answer.get("rung") or answer.get("choice")
    if isinstance(raw_rung, str) and raw_rung in ALL_RUNGS:
        rung_hint = raw_rung
    elif isinstance(raw_rung, Mapping):
        for rkey in ("choice", "answer", "pick"):
            rv = raw_rung.get(rkey)
            if isinstance(rv, str) and rv in ALL_RUNGS:
                rung_hint = rv
                break
        if rung_hint is None and isinstance(raw_rung.get("probabilities"), Mapping):
            probs_map = raw_rung["probabilities"]
            best_k: str | None = None
            best_v: float = -1.0
            total_rung_p = 0.0
            for pk, pv in probs_map.items():
                if (
                    pk in ALL_RUNGS
                    and isinstance(pv, (int, float))
                    and not isinstance(pv, bool)
                    and math.isfinite(float(pv))
                    and 0.0 <= float(pv) <= 1.0
                ):
                    fv = float(pv)
                    total_rung_p += fv
                    if fv > best_v:
                        best_v = fv
                        best_k = pk
            if best_k is not None and total_rung_p > 0.0:
                rung_hint = best_k

    confidence: float | None = None
    invalid_score = False
    det_entry = answers_map.get("determinism_score")
    if isinstance(det_entry, (int, float)) and not isinstance(det_entry, bool):
        val = float(det_entry)
        if not math.isfinite(val):
            invalid_score = True
        elif is_hosted_nested:
            if val < 0.0 or val > _DETERMINISM_SCORE_MAX:
                invalid_score = True
            else:
                confidence = val / _DETERMINISM_SCORE_MAX
        else:
            if val < 0.0 or val > 1.0:
                invalid_score = True
            else:
                confidence = val
    elif isinstance(det_entry, Mapping):
        raw_val: float | None = None
        probs = det_entry.get("probabilities")
        if isinstance(probs, Mapping) and probs:
            total_p = 0.0
            expected = 0.0
            probs_valid = True
            for pk, pv in probs.items():
                if (
                    isinstance(pv, bool)
                    or not isinstance(pv, (int, float))
                    or not math.isfinite(float(pv))
                    or float(pv) < 0.0
                    or float(pv) > 1.0
                ):
                    probs_valid = False
                    break
                try:
                    k_num = float(pk)
                except (TypeError, ValueError):
                    probs_valid = False
                    break
                if not math.isfinite(k_num) or k_num < 0.0 or k_num > _DETERMINISM_SCORE_MAX:
                    probs_valid = False
                    break
                fpv = float(pv)
                expected += k_num * fpv
                total_p += fpv
            if not probs_valid or not math.isfinite(total_p) or total_p <= 0.0:
                invalid_score = True
        for key in ("score", "probability", "p", "value", "noul"):
            if invalid_score:
                break
            v = det_entry.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                raw_val = float(v)
                if not math.isfinite(raw_val):
                    invalid_score = True
                    raw_val = None
                elif key == "score":
                    # Structured ordinal score responses follow the 0..(N-1) rubric
                    # regardless of whether a probabilities map is present.
                    if raw_val < 0.0 or raw_val > _DETERMINISM_SCORE_MAX:
                        invalid_score = True
                        raw_val = None
                    else:
                        raw_val = raw_val / _DETERMINISM_SCORE_MAX
                else:
                    if raw_val < 0.0 or raw_val > 1.0:
                        invalid_score = True
                        raw_val = None
                break
        if raw_val is None and not invalid_score and isinstance(probs, Mapping) and probs:
            total_p = 0.0
            expected = 0.0
            for pk, pv in probs.items():
                k_num = float(pk)
                fpv = float(pv)
                expected += k_num * fpv
                total_p += fpv
            if total_p <= 0.0 or not math.isfinite(total_p):
                invalid_score = True
            else:
                # Always normalize ordinal probability expectations against the
                # rubric maximum (len(rubric) - 1), regardless of sparsity.
                cand_val = (expected / total_p) / _DETERMINISM_SCORE_MAX
                if not math.isfinite(cand_val) or cand_val < 0.0 or cand_val > 1.0:
                    invalid_score = True
                else:
                    raw_val = cand_val
        if raw_val is not None and not invalid_score:
            confidence = raw_val

    if confidence is None and not invalid_score:
        for src_map in (answers_map, answer):
            for key in ("confidence", "score", "probability", "p"):
                val = src_map.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    fval = float(val)
                    if key == "score" and is_hosted_nested:
                        if fval < 0.0 or fval > _DETERMINISM_SCORE_MAX:
                            invalid_score = True
                            break
                        confidence = fval / _DETERMINISM_SCORE_MAX
                    else:
                        if fval < 0.0 or fval > 1.0:
                            invalid_score = True
                            break
                        confidence = fval
                    break
            if confidence is not None or invalid_score:
                break

    veto_raw = answers_map.get("safety_veto")
    if veto_raw is None:
        veto_raw = answer.get("safety_veto")
    safety_veto = False
    veto_present = False
    uncertain = invalid_score
    if isinstance(veto_raw, bool):
        safety_veto = veto_raw
        veto_present = True
    elif isinstance(veto_raw, str):
        low = veto_raw.strip().lower()
        if low in {"yes", "true", "hold", "veto"}:
            safety_veto = True
            veto_present = True
        elif low in {"no", "false", "allow", "pass", "safe"}:
            safety_veto = False
            veto_present = True
        elif low in {"cannot-tell", "cannot_tell", "uncertain"}:
            uncertain = True
    elif isinstance(veto_raw, (int, float)) and not isinstance(veto_raw, bool):
        fval = float(veto_raw)
        if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
            uncertain = True
        else:
            if fval >= 0.70:
                safety_veto = True
            veto_present = True
    elif isinstance(veto_raw, Mapping):
        for vkey in ("noul", "p", "prob", "probability", "yes", "value", "score"):
            vv = veto_raw.get(vkey)
            if isinstance(vv, bool):
                safety_veto = vv
                veto_present = True
                break
            if isinstance(vv, (int, float)):
                fval = float(vv)
                if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
                    uncertain = True
                else:
                    if fval >= 0.70:
                        safety_veto = True
                    veto_present = True
                break
            if isinstance(vv, str):
                low = vv.strip().lower()
                if low in {"yes", "true", "hold", "veto"}:
                    safety_veto = True
                    veto_present = True
                    break
                if low in {"no", "false", "allow", "pass", "safe"}:
                    safety_veto = False
                    veto_present = True
                    break
                if low in {"cannot-tell", "cannot_tell", "uncertain"}:
                    uncertain = True
                    break

    for src_map in (answers_map, answer):
        for key in ("verdict", "status", "rung_choice", "determinism_score", "safety_veto"):
            v = src_map.get(key)
            if isinstance(v, str) and v.strip().lower() in _UNCERTAIN_STATUSES:
                uncertain = True
            elif isinstance(v, Mapping):
                for nk in ("choice", "answer", "pick", "verdict", "status", "noul", "score"):
                    nv = v.get(nk)
                    if isinstance(nv, str) and nv.strip().lower() in _UNCERTAIN_STATUSES:
                        uncertain = True

    if rung_hint is None or confidence is None or not veto_present:
        uncertain = True

    return rung_hint, confidence, safety_veto, uncertain


def partition_step_to_rung(
    step: Mapping[str, Any],
    *,
    step_index: int = 0,
    conformal_gate: ConformalGate | None = None,
    act_threshold: float = DEFAULT_ACT_THRESHOLD,
    hold_threshold: float = DEFAULT_HOLD_THRESHOLD,
    offline: bool = False,
    ask_pack_fn: Callable[..., Any] | None = None,
) -> RungAssignment:
    """Partition a single trajectory step into one of the 4 rungs using 3-outcome ConformalGate."""
    gate = conformal_gate or _validate_gate_thresholds(act_threshold, hold_threshold)
    redacted = redact_payload(dict(step))
    step_id = str(redacted.get("id") or redacted.get("step_id") or f"step_{step_index}")

    cmd_text = " ".join(
        str(x)
        for x in (
            redacted.get("command_skeleton") or "",
            redacted.get("command") or "",
            redacted.get("signature") or "",
            redacted.get("tool_name") or "",
            redacted.get("description") or "",
            " ".join(str(a) for a in (redacted.get("argv_template") or []))
            if isinstance(redacted.get("argv_template"), Sequence)
            and not isinstance(redacted.get("argv_template"), (str, bytes))
            else "",
        )
        if x
    ).strip()

    # Hard safety veto check (never silently calcify destructive operations to Rung 0).
    explicit_veto = bool(
        redacted.get("safety_veto") is True
        or redacted.get("destructive") is True
        or _DESTRUCTIVE_RE.search(cmd_text)
    )

    use_hosted = (not offline) and (ask_pack_fn is not None or _is_hosted_jev_configured())
    hosted_jev_error: str | None = None
    hosted_jev_status: str | None = None

    if use_hosted:
        questions = _build_jev_partition_questions(cmd_text or step_id)
        t0 = time.perf_counter()
        decision = None
        try:
            decision = ask_s1_pack(
                state={"step": redacted},
                questions=questions,
                model=HOSTED_JEV_MODEL_ID,
                ask_pack_fn=ask_pack_fn,
                conformal_gate=gate,
                act_threshold=gate.act_threshold,
                hold_threshold=gate.hold_threshold,
            )
        except Exception as exc:
            hosted_jev_error = f"{type(exc).__name__}: {exc}"

        if decision is not None and (decision.status != "ok" and decision.answer is None):
            hosted_jev_status = str(decision.status)
            decision = None

        if decision is not None:
            elapsed_ms = decision.latency_ms if decision.latency_ms is not None else round((time.perf_counter() - t0) * 1000.0, 3)
            decision_status_norm = str(decision.status or "").strip().lower()
            raw_decision_status = (
                str(decision.raw_decision.get("status") or decision.raw_decision.get("verdict") or "").strip().lower()
                if isinstance(decision.raw_decision, Mapping)
                else ""
            )
            is_hosted_answers = isinstance(decision.raw_decision, Mapping) and "answers" in decision.raw_decision
            rung_hint, raw_conf, jev_veto, uncertain = _extract_jev_fields(
                decision.answer,
                is_hosted_answers=is_hosted_answers,
            )
            if (
                decision_status_norm in _UNCERTAIN_STATUSES
                or raw_decision_status in _UNCERTAIN_STATUSES
                or (decision_status_norm and decision_status_norm != "ok")
            ):
                uncertain = True

            if explicit_veto or jev_veto:
                gate_decision: TriState = "hold"
                assigned_rung: RungId = RUNG_3_FRONTIER_AGENTIC_S2
                reason = "safety_veto_hold"
            elif uncertain or raw_conf is None:
                gate_decision = "escalate"
                assigned_rung = RUNG_3_FRONTIER_AGENTIC_S2 if rung_hint in (None, RUNG_0_BLOOD_DETERMINISTIC) else rung_hint  # type: ignore[assignment]
                reason = "jev_uncertain_fail_closed_escalate"
            else:
                gate_decision = gate.decide(raw_conf)
                if gate_decision == "hold":
                    assigned_rung = RUNG_3_FRONTIER_AGENTIC_S2
                    reason = f"conformal_hold_score_{raw_conf:.3f}"
                elif gate_decision == "escalate":
                    # Fail closed upward: never calcify to Rung 0 on escalate.
                    if rung_hint in (RUNG_1_JEV_CALIBRATED_GATE, RUNG_2_EMBEDDED_DEEPSEEK_S2, RUNG_3_FRONTIER_AGENTIC_S2):
                        assigned_rung = rung_hint  # type: ignore[assignment]
                    else:
                        assigned_rung = RUNG_2_EMBEDDED_DEEPSEEK_S2
                    reason = f"conformal_escalate_score_{raw_conf:.3f}"
                else:
                    assigned_rung = (rung_hint if rung_hint in ALL_RUNGS else RUNG_0_BLOOD_DETERMINISTIC)  # type: ignore[assignment]
                    reason = f"conformal_act_score_{raw_conf:.3f}"

            est_cost = decision.estimated_cost_usd
            if est_cost is None:
                est_cost = estimate_hosted_jev_cost_usd(
                    decision.input_tokens or 120,
                    decision.output_tokens or 32,
                )
            receipt = {
                "receipt_source": "hosted_jev",
                "model": decision.answered_model or HOSTED_JEV_MODEL_ID,
                "endpoint": HOSTED_JEV_ENDPOINT,
                "estimated_cost_usd": float(est_cost),
                "latency_ms": float(elapsed_ms),
                "wire_types": [q["type"] for q in questions],
                "raw_confidence": raw_conf,
                "status": decision.status,
            }
            return RungAssignment(
                step_index=step_index,
                step_id=step_id,
                rung=assigned_rung,
                gate_decision=gate_decision,
                confidence=raw_conf,
                receipt_source="hosted_jev",
                receipt=receipt,
                reason=reason,
                redacted_step=redacted,
            )

    # Offline / unconfigured structural AST + schema determinism fallback.
    ast_signals: dict[str, Any] | None = None
    code_blob = redacted.get("code") or redacted.get("source") or redacted.get("expression")
    if isinstance(code_blob, str) and code_blob.strip():
        ast_signals = _analyze_python_ast_determinism(code_blob)

    side_effects = redacted.get("side_effects")
    has_side_effects = bool(side_effects) and str(side_effects).lower() not in {"none", "pure", "false"}
    has_shell_chain = bool(_SHELL_CHAIN_RE.search(cmd_text))
    has_judgment = bool(_JUDGMENT_RE.search(cmd_text)) or str(redacted.get("kind") or "").lower() in {"jev_s1", "gate", "judgment"}
    has_synthesis = bool(_SYNTHESIS_RE.search(cmd_text)) or str(redacted.get("kind") or "").lower() in {"embedded_s2", "synthesis", "json_extract"}
    has_frontier = bool(_FRONTIER_RE.search(cmd_text)) or str(redacted.get("kind") or "").lower() in {"escalate_s2", "frontier", "agentic"}

    if explicit_veto:
        det_score = 0.10
        gate_decision = "hold"
        assigned_rung = RUNG_3_FRONTIER_AGENTIC_S2
        reason = "offline_safety_veto_hold"
    elif has_frontier:
        det_score = 0.55
        gate_decision = gate.decide(det_score)
        assigned_rung = RUNG_3_FRONTIER_AGENTIC_S2
        reason = "offline_frontier_agentic_indicator"
    elif has_synthesis:
        det_score = 0.62
        gate_decision = gate.decide(det_score)
        assigned_rung = RUNG_2_EMBEDDED_DEEPSEEK_S2 if gate_decision != "hold" else RUNG_3_FRONTIER_AGENTIC_S2
        reason = "offline_embedded_s2_synthesis_indicator"
    elif has_judgment:
        det_score = 0.65
        gate_decision = gate.decide(det_score)
        assigned_rung = RUNG_1_JEV_CALIBRATED_GATE if gate_decision != "hold" else RUNG_3_FRONTIER_AGENTIC_S2
        reason = "offline_jev_gate_judgment_indicator"
    else:
        base_score = ast_signals["determinism_score"] if ast_signals is not None else 0.88
        if has_side_effects:
            base_score -= 0.30
        if has_shell_chain:
            base_score -= 0.25
        if isinstance(redacted.get("input_schema"), Mapping) and isinstance(redacted.get("output_schema"), Mapping):
            base_score += 0.05
        det_score = round(max(0.0, min(1.0, base_score)), 4)
        gate_decision = gate.decide(det_score)
        if gate_decision == "act":
            assigned_rung = RUNG_0_BLOOD_DETERMINISTIC
            reason = "offline_pure_deterministic_act"
        elif gate_decision == "escalate":
            assigned_rung = RUNG_1_JEV_CALIBRATED_GATE
            reason = "offline_uncertain_escalate_to_jev_gate"
        else:
            assigned_rung = RUNG_3_FRONTIER_AGENTIC_S2
            reason = "offline_low_determinism_hold"

    fallback_reason = (
        "hosted_jev_failed_fallback"
        if (hosted_jev_error is not None or hosted_jev_status is not None)
        else ("offline_mode_requested" if offline else "hosted_jev_unconfigured")
    )
    receipt = {
        "receipt_source": "deterministic_fallback",
        "reason": fallback_reason,
        "ast_determinism_signals": ast_signals or {"ast_parsed": False, "is_pure": None, "impure_signals": []},
        "schema_signals": {
            "has_input_schema": isinstance(redacted.get("input_schema"), Mapping),
            "has_output_schema": isinstance(redacted.get("output_schema"), Mapping),
            "has_side_effects": has_side_effects,
            "has_shell_chain": has_shell_chain,
        },
        "determinism_score": det_score,
    }
    if hosted_jev_error is not None:
        receipt["hosted_jev_error"] = hosted_jev_error
    if hosted_jev_status is not None:
        receipt["hosted_jev_status"] = hosted_jev_status
    return RungAssignment(
        step_index=step_index,
        step_id=step_id,
        rung=assigned_rung,
        gate_decision=gate_decision,
        confidence=det_score,
        receipt_source="deterministic_fallback",
        receipt=receipt,
        reason=reason,
        redacted_step=redacted,
    )


def partition_trajectory_rungs(
    steps: Sequence[Mapping[str, Any]],
    *,
    conformal_gate: ConformalGate | None = None,
    act_threshold: float = DEFAULT_ACT_THRESHOLD,
    hold_threshold: float = DEFAULT_HOLD_THRESHOLD,
    offline: bool = False,
    ask_pack_fn: Callable[..., Any] | None = None,
) -> list[RungAssignment]:
    """Partition every step of a trajectory into the 4-rung hierarchy."""
    gate = conformal_gate or _validate_gate_thresholds(act_threshold, hold_threshold)
    return [
        partition_step_to_rung(
            step,
            step_index=idx,
            conformal_gate=gate,
            offline=offline,
            ask_pack_fn=ask_pack_fn,
        )
        for idx, step in enumerate(steps)
    ]


# ---------------------------------------------------------------------------
# 3. Graduated smartscript.v2 Portal Manifest Compiler
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PortalManifest:
    """Validated ``smartscript.v2`` portal manifest compiled from 4-rung assignments."""

    plan_id: str
    motif_key: str
    schema_version: str
    dag_sha256: str
    dag: dict[str, Any]
    rung_counts: dict[str, int]
    has_blocking_hold: bool
    assignments: tuple[RungAssignment, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "motif_key": self.motif_key,
            "schema_version": self.schema_version,
            "dag_sha256": self.dag_sha256,
            "dag": dict(self.dag),
            "rung_counts": dict(self.rung_counts),
            "has_blocking_hold": self.has_blocking_hold,
            "assignments": [a.to_dict() for a in self.assignments],
        }


def compile_portal_manifest(
    plan_id: str,
    assignments: Sequence[RungAssignment],
    *,
    motif_key: str = "custom",
    act_threshold: float = DEFAULT_ACT_THRESHOLD,
    hold_threshold: float = DEFAULT_HOLD_THRESHOLD,
) -> PortalManifest:
    """Compile 4-rung assignments into a validated ``smartscript.v2`` DAG manifest."""
    if not assignments:
        raise DagValidationError("Cannot compile portal manifest from empty assignments")
    _validate_gate_thresholds(act_threshold, hold_threshold)

    nodes: list[DagNode] = []
    rung_counts: dict[str, int] = {r: 0 for r in ALL_RUNGS}
    prev_id: str | None = None

    for idx, assign in enumerate(assignments):
        rung_counts[assign.rung] = rung_counts.get(assign.rung, 0) + 1
        node_id = f"{assign.step_id}_{idx}"
        deps: tuple[str, ...] = (prev_id,) if prev_id is not None else ()
        step = assign.redacted_step
        cmd_ref = str(
            step.get("command_skeleton")
            or step.get("command")
            or step.get("signature")
            or step.get("tool_name")
            or node_id
        )

        if assign.rung == RUNG_0_BLOOD_DETERMINISTIC:
            node = DagNode(
                id=node_id,
                kind="det",
                depends_on=deps,
                spec={
                    "command": cmd_ref,
                    "effect_class": "pure",
                    "idempotent": True,
                    "rung": RUNG_0_BLOOD_DETERMINISTIC,
                },
            )
        elif assign.rung == RUNG_1_JEV_CALIBRATED_GATE:
            node = DagNode(
                id=node_id,
                kind="jev_s1",
                depends_on=deps,
                spec={
                    "wire_type": "choice",
                    "model": HOSTED_JEV_MODEL_ID,
                    "rung": RUNG_1_JEV_CALIBRATED_GATE,
                    "questions": [
                        {
                            "id": f"gate_{idx}",
                            "type": "choice",
                            "question": f"Verify semantic boundary for {cmd_ref}",
                            "choices": ["act", "escalate", "hold"],
                        }
                    ],
                    "conformal_gate": {
                        "act_threshold": act_threshold,
                        "hold_threshold": hold_threshold,
                        "outcomes": ["act", "escalate", "hold"],
                    },
                },
            )
        elif assign.rung == RUNG_2_EMBEDDED_DEEPSEEK_S2:
            node = DagNode(
                id=node_id,
                kind="embedded_s2",
                depends_on=deps,
                spec={
                    "model": DEFAULT_EMBEDDED_S2_MODEL,
                    "prompt_template": f"Execute structured S2 synthesis for step: {cmd_ref}",
                    "output_schema": "json_object",
                    "output_mode": "json_object",
                    "fallback_kind": "escalate_s2",
                    "rung": RUNG_2_EMBEDDED_DEEPSEEK_S2,
                },
            )
        else:
            node = DagNode(
                id=node_id,
                kind="escalate_s2",
                depends_on=deps,
                spec={
                    "tier": "peer_sniper",
                    "ordering": "size_before_cost",
                    "reason": assign.reason,
                    "gate_decision": assign.gate_decision,
                    "rung": RUNG_3_FRONTIER_AGENTIC_S2,
                },
            )

        nodes.append(node)
        prev_id = node_id

    plan: DagPlan = compile_dag(
        plan_id=plan_id,
        nodes=nodes,
        metadata={
            "motif_key": motif_key,
            "compiler": "taste_sauce_crystallizer.v1",
            "rung_counts": rung_counts,
        },
    )
    # Round-trip validation through DagPlan.from_dict to guarantee strict schema compliance.
    dag_dict = plan.to_dict()
    validated_plan = DagPlan.from_dict(dag_dict)
    dag_sha = canonical_hash(validated_plan.to_dict())
    has_hold = any(a.gate_decision == "hold" for a in assignments)

    return PortalManifest(
        plan_id=validated_plan.plan_id,
        motif_key=motif_key,
        schema_version=PLAN_SCHEMA_VERSION,
        dag_sha256=dag_sha,
        dag=validated_plan.to_dict(),
        rung_counts=rung_counts,
        has_blocking_hold=has_hold,
        assignments=tuple(assignments),
    )


# ---------------------------------------------------------------------------
# 4. Differential I/O Equivalence & Sequential e_value >= 20.0 Auto-Promotion
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EquivalenceVerification:
    """Result of differential I/O equivalence + sequential e-value verification."""

    total_vectors: int
    exact_matches: int
    mismatch_count: int
    canonical_equivalence: bool
    e_value: float
    e_value_threshold: float
    e_value_passed: bool
    auto_promoted: bool
    promotion_status: Literal["auto_promoted", "candidate_unverified", "held"]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_vectors": self.total_vectors,
            "exact_matches": self.exact_matches,
            "mismatch_count": self.mismatch_count,
            "canonical_equivalence": self.canonical_equivalence,
            "e_value": round(self.e_value, 6),
            "e_value_threshold": self.e_value_threshold,
            "e_value_passed": self.e_value_passed,
            "auto_promoted": self.auto_promoted,
            "promotion_status": self.promotion_status,
            "reason": self.reason,
        }


def verify_portal_equivalence(
    *,
    recorded_io_vectors: Sequence[Mapping[str, Any]] = (),
    candidate_outputs: Sequence[Any] | None = None,
    legacy_fn: Callable[[Any], Any] | None = None,
    candidate_fn: Callable[[Any], Any] | None = None,
    e_value_threshold: float = DEFAULT_E_VALUE_THRESHOLD,
    has_blocking_hold: bool = False,
    min_vectors: int = 200,
    expected_step_count: int | None = None,
    has_incomplete_step_chain: bool = False,
) -> EquivalenceVerification:
    """Verify 100% canonical I/O equivalence and sequential ``e_value >= 20.0``."""
    threshold = _validate_e_value_threshold(e_value_threshold)

    if has_blocking_hold:
        return EquivalenceVerification(
            total_vectors=len(recorded_io_vectors),
            exact_matches=0,
            mismatch_count=0,
            canonical_equivalence=False,
            e_value=1.0,
            e_value_threshold=threshold,
            e_value_passed=False,
            auto_promoted=False,
            promotion_status="held",
            reason="blocking_hold_veto_present",
        )

    if has_incomplete_step_chain:
        return EquivalenceVerification(
            total_vectors=len(recorded_io_vectors),
            exact_matches=0,
            mismatch_count=0,
            canonical_equivalence=False,
            e_value=1.0,
            e_value_threshold=threshold,
            e_value_passed=False,
            auto_promoted=False,
            promotion_status="candidate_unverified",
            reason="incomplete_multi_step_evidence",
        )

    if expected_step_count is not None and expected_step_count > 1:
        verified_step_indices: set[int] = set()
        for vec in recorded_io_vectors:
            if isinstance(vec, Mapping) and "step_index" in vec:
                idx = vec.get("step_index")
                if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < expected_step_count:
                    verified_step_indices.add(idx)
        if len(verified_step_indices) < expected_step_count:
            return EquivalenceVerification(
                total_vectors=len(recorded_io_vectors),
                exact_matches=0,
                mismatch_count=0,
                canonical_equivalence=False,
                e_value=1.0,
                e_value_threshold=threshold,
                e_value_passed=False,
                auto_promoted=False,
                promotion_status="candidate_unverified",
                reason="incomplete_multi_step_evidence",
            )

    if legacy_fn is not None and candidate_fn is not None:
        inputs = [v["input"] for v in recorded_io_vectors if isinstance(v, Mapping) and "input" in v]
        oracle_report = run_differential_oracle(
            legacy_fn,
            candidate_fn,
            recorded_vectors=inputs,
            min_vectors=min_vectors,
            e_value_threshold=threshold,
        )
        promoted = bool(
            oracle_report.canonical_equivalence
            and oracle_report.e_value >= threshold
            and oracle_report.e_value_passed
        )
        return EquivalenceVerification(
            total_vectors=oracle_report.total_vectors,
            exact_matches=oracle_report.exact_matches,
            mismatch_count=len(oracle_report.mismatches),
            canonical_equivalence=oracle_report.canonical_equivalence,
            e_value=oracle_report.e_value,
            e_value_threshold=threshold,
            e_value_passed=oracle_report.e_value >= threshold,
            auto_promoted=promoted,
            promotion_status="auto_promoted" if promoted else "candidate_unverified",
            reason="oracle_verified" if promoted else "oracle_equivalence_or_e_value_not_met",
        )

    # Recorded S2 trace I/O vector comparison via SymmetricEProcess.
    e_proc = SymmetricEProcess(alpha=1.0 / threshold)
    total = len(recorded_io_vectors)
    exact_matches = 0
    mismatches = 0

    if candidate_outputs is not None:
        extra_or_missing = abs(len(candidate_outputs) - total)
        for idx, vec in enumerate(recorded_io_vectors):
            expected = vec.get("output")
            if idx >= len(candidate_outputs):
                mismatches += 1
                e_proc.update(losses=1)
                continue
            actual = candidate_outputs[idx]
            if canonical_json_bytes(expected) == canonical_json_bytes(actual):
                exact_matches += 1
                e_proc.update(wins=1)
            else:
                mismatches += 1
                e_proc.update(losses=1)
        if len(candidate_outputs) > total:
            mismatches += extra_or_missing
            for _ in range(extra_or_missing):
                e_proc.update(losses=1)
    else:
        for vec in recorded_io_vectors:
            expected = vec.get("output")
            if candidate_fn is not None and "input" in vec:
                actual = candidate_fn(vec["input"])
            elif "candidate_output" in vec:
                actual = vec["candidate_output"]
            else:
                return EquivalenceVerification(
                    total_vectors=total,
                    exact_matches=exact_matches,
                    mismatch_count=mismatches,
                    canonical_equivalence=False,
                    e_value=1.0,
                    e_value_threshold=threshold,
                    e_value_passed=False,
                    auto_promoted=False,
                    promotion_status="candidate_unverified",
                    reason="missing_candidate_output_for_differential_verification",
                )

            if canonical_json_bytes(expected) == canonical_json_bytes(actual):
                exact_matches += 1
                e_proc.update(wins=1)
            else:
                mismatches += 1
                e_proc.update(losses=1)

    e_val = float(e_proc.promotion_e_value)
    canon_eq = total > 0 and mismatches == 0
    e_passed = e_val >= threshold
    promoted = canon_eq and e_passed

    if total == 0:
        reason = "no_io_vectors_recorded"
    elif mismatches > 0:
        reason = f"canonical_mismatch_count_{mismatches}"
    elif not e_passed:
        reason = f"insufficient_e_value_{e_val:.4f}_below_{threshold}"
    else:
        reason = "sequential_e_value_and_canonical_equivalence_verified"

    return EquivalenceVerification(
        total_vectors=total,
        exact_matches=exact_matches,
        mismatch_count=mismatches,
        canonical_equivalence=canon_eq,
        e_value=e_val,
        e_value_threshold=threshold,
        e_value_passed=e_passed,
        auto_promoted=promoted,
        promotion_status="auto_promoted" if promoted else "candidate_unverified",
        reason=reason,
    )


# ---------------------------------------------------------------------------
# End-to-End Crystallization Pipeline
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CrystallizationReport:
    """Structured end-to-end report emitted by :func:`crystallize_traces`."""

    traces_source: str
    clusters_mined: int
    portals_compiled: int
    auto_promoted_count: int
    held_count: int
    portals: tuple[dict[str, Any], ...]
    decision_effect: dict[str, Any]
    exported_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "traces_source": self.traces_source,
            "clusters_mined": self.clusters_mined,
            "portals_compiled": self.portals_compiled,
            "auto_promoted_count": self.auto_promoted_count,
            "held_count": self.held_count,
            "portals": list(self.portals),
            "decision_effect": dict(self.decision_effect),
            "exported_files": list(self.exported_files),
        }


def crystallize_traces(
    traces_path: Path | str | None = DEFAULT_TRACES_PATH,
    *,
    records: Sequence[Mapping[str, Any]] | None = None,
    min_occurrences: int = DEFAULT_MIN_OCCURRENCES,
    act_threshold: float = DEFAULT_ACT_THRESHOLD,
    hold_threshold: float = DEFAULT_HOLD_THRESHOLD,
    e_value_threshold: float = DEFAULT_E_VALUE_THRESHOLD,
    offline: bool = False,
    ask_pack_fn: Callable[..., Any] | None = None,
    legacy_fn: Callable[[Any], Any] | None = None,
    candidate_fn: Callable[[Any], Any] | None = None,
    out_dir: Path | str | None = None,
    promote: bool = False,
) -> CrystallizationReport:
    """Mine, 4-rung partition, compile, and verify Expensive-Success S2 traces."""
    gate = _validate_gate_thresholds(act_threshold, hold_threshold)
    threshold = _validate_e_value_threshold(e_value_threshold)

    clusters = mine_expensive_success_trajectories(
        traces_path,
        records=records,
        min_occurrences=min_occurrences,
    )

    portal_entries: list[dict[str, Any]] = []
    exported: list[str] = []
    auto_promoted_count = 0
    held_count = 0

    for idx, cluster in enumerate(clusters):
        assignments = partition_trajectory_rungs(
            cluster.representative.steps,
            conformal_gate=gate,
            offline=offline,
            ask_pack_fn=ask_pack_fn,
        )
        manifest = compile_portal_manifest(
            plan_id=f"portal-{cluster.motif_key}-{idx}",
            assignments=assignments,
            motif_key=cluster.motif_key,
            act_threshold=gate.act_threshold,
            hold_threshold=gate.hold_threshold,
        )
        def _trajectory_step_chain_complete(traj: MinedTrajectory) -> bool:
            traj_steps = traj.steps
            if not traj_steps:
                return False
            for step in traj_steps:
                has_step_status = any(
                    k in step and step[k] is not None
                    for k in ("succeeded", "exit_code", "status", "outcome")
                )
                step_ok = _is_row_succeeded(step) if has_step_status else bool(traj.succeeded)
                if not step_ok:
                    return False
            if len(traj_steps) > 1:
                covered = {
                    vec["step_index"]
                    for vec in traj.io_vectors
                    if isinstance(vec, Mapping)
                    and isinstance(vec.get("step_index"), int)
                    and not isinstance(vec.get("step_index"), bool)
                    and 0 <= vec["step_index"] < len(traj_steps)
                }
                if len(covered) < len(traj_steps):
                    return False
            return True

        cluster_trajs = cluster.trajectories if cluster.trajectories else (cluster.representative,)
        expected_steps = len(cluster.representative.steps) if len(cluster.representative.steps) > 1 else None
        incomplete_chain = not all(_trajectory_step_chain_complete(t) for t in cluster_trajs)
        verification = verify_portal_equivalence(
            recorded_io_vectors=cluster.all_io_vectors,
            legacy_fn=legacy_fn,
            candidate_fn=candidate_fn,
            e_value_threshold=threshold,
            has_blocking_hold=manifest.has_blocking_hold,
            expected_step_count=expected_steps,
            has_incomplete_step_chain=incomplete_chain,
        )
        if verification.auto_promoted:
            auto_promoted_count += 1
        if verification.promotion_status == "held":
            held_count += 1

        entry = {
            "motif_key": cluster.motif_key,
            "occurrences": cluster.occurrences,
            "mean_cost_score": round(cluster.mean_cost_score, 6),
            "manifest": manifest.to_dict(),
            "verification": verification.to_dict(),
            "promoted_applied": bool(promote and verification.auto_promoted),
        }
        portal_entries.append(entry)

        if out_dir is not None:
            out_root = Path(out_dir)
            out_root.mkdir(parents=True, exist_ok=True)
            out_file = out_root / f"{manifest.plan_id}.json"
            out_file.write_text(
                json.dumps(entry, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            exported.append(str(out_file))

    effect = {
        "action": "auto_promote" if auto_promoted_count > 0 else ("hold" if held_count > 0 else "candidate_only"),
        "auto_promoted_count": auto_promoted_count,
        "held_count": held_count,
        "e_value_threshold": threshold,
        "conformal_gate": {
            "act_threshold": gate.act_threshold,
            "hold_threshold": gate.hold_threshold,
        },
    }

    return CrystallizationReport(
        traces_source=str(traces_path) if traces_path is not None else "<in-memory>",
        clusters_mined=len(clusters),
        portals_compiled=len(portal_entries),
        auto_promoted_count=auto_promoted_count,
        held_count=held_count,
        portals=tuple(portal_entries),
        decision_effect=effect,
        exported_files=tuple(exported),
    )
