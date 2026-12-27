"""Failure immune reflex backed by causal replay, sanitization, and capability ledger.

Pure Python 3.10+ standard library implementation (`python -I` compatible).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any, Mapping, Sequence
import uuid

from fractalpus.causal_replay import (
    CAUSAL_BLAME_LEDGER_FILENAME,
    CAUSAL_BLAME_SCHEMA_VERSION,
    BlameScore,
    CausalNode,
    CausalSCM,
    ExecutionDAG,
    append_causal_blame_record,
    compute_failure_signature,
    load_causal_blame_records,
    sanitize_text,
)
from fractalpus.octopus_reflexes.ledger import (
    build_decision_contract,
    evaluate_decision_effect,
)
from fractalpus.octopus_reflexes.paths import repo_path
from fractalpus.smartscripts.recorder import (
    PROVENANCE_LIVE,
    emit_capability_ledger_event,
)

__all__ = [
    "ImmuneReflexResult",
    "run_failure_immune_reflex",
]

_IMMUNE_CONSUMER_ID = "octopus_reflexes.immune_reflex.consumer"
_IMMUNE_ACTIVATION_MECHANISM = "post_failure:fractalpus.octopus_reflexes.immune_reflex"

_EXCEPTION_RE = re.compile(
    r"\b("
    r"AssertionError|ImportError|ModuleNotFoundError|SyntaxError|IndentationError|"
    r"NameError|TypeError|ValueError|KeyError|AttributeError|IndexError|"
    r"FileNotFoundError|PermissionError|TimeoutError|OSError|RuntimeError|"
    r"ZeroDivisionError|RecursionError|StopIteration|UnicodeDecodeError|"
    r"UnicodeEncodeError"
    r")\b(?::\s*(.*))?"
)
_PYTEST_FAILED_RE = re.compile(r"^\s*(FAILED|ERROR)\s+(\S+)(?:\s*-\s*(.+))?$")
_PYTEST_E_LINE_RE = re.compile(r"^\s*E\s+(.+)$")
_TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\):")
_TRACEBACK_FILE_RE = re.compile(r'File\s+"([^"]+)",\s+line\s+(\d+)(?:,\s+in\s+(\S+))?')
_HOOK_GUARD_RE = re.compile(
    r"(?i)\b(?:hook|guard|pre-commit|pre_tool|blocked|denied|policy(?:\s+violation|\s+block)?)\b"
)
_GENERIC_ERROR_RE = re.compile(r"(?i)^\s*(?:ERROR|FATAL|CRITICAL|PANIC)\b[:\s-]*(.*)$")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _repo_root_variants(repo_root: Path) -> tuple[str, ...]:
    variants: list[str] = []
    for raw in (str(repo_root), repo_root.as_posix()):
        cleaned = raw.rstrip("\\/")
        if len(cleaned) >= 3 and cleaned not in variants:
            variants.append(cleaned)
    return tuple(variants)


def _sanitize_str(text: str, root_variants: Sequence[str] = ()) -> str:
    if not isinstance(text, str):
        text = str(text)
    cleaned = text
    for variant in root_variants:
        if variant in cleaned:
            cleaned = cleaned.replace(variant, "<WORKSPACE>")
        # Also catch backslash/forward-slash mismatch if present.
        alt = variant.replace("/", "\\") if "/" in variant else variant.replace("\\", "/")
        if alt in cleaned:
            cleaned = cleaned.replace(alt, "<WORKSPACE>")
    return sanitize_text(cleaned)


def _sanitize_value(value: Any, root_variants: Sequence[str] = ()) -> Any:
    if isinstance(value, str):
        return _sanitize_str(value, root_variants)
    if isinstance(value, Path):
        return _sanitize_str(value.as_posix(), root_variants)
    if isinstance(value, Mapping):
        return {
            _sanitize_str(str(k), root_variants): _sanitize_value(v, root_variants)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, root_variants) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _sanitize_str(str(value), root_variants)


def _sanitize_changed_file(item: str | Path, repo_root: Path, root_variants: Sequence[str]) -> str:
    rel = repo_path(repo_root, item).relative_to(repo_root)
    return _sanitize_str(rel.as_posix(), root_variants)


def _is_trace_event_failure(event: Mapping[str, Any]) -> bool:
    if event.get("ok") is False or event.get("succeeded") is False:
        return True
    status = str(event.get("status", "")).strip().lower()
    if status in {"error", "err", "failed", "fail", "failure", "blocked", "denied", "timeout"}:
        return True
    if event.get("error"):
        return True
    exit_code = event.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
        return True
    return False


def _trace_event_label(event: Mapping[str, Any], index: int) -> str:
    for key in ("name", "step", "action", "event", "type", "kind", "tool"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:80]
    return f"trace_step_{index}"


def _extract_error_signals(
    *,
    failure_source: str,
    stdout: str,
    stderr: str,
    trace_events: Sequence[Mapping[str, Any]],
    exit_code: int,
) -> tuple[str, list[dict[str, str]]]:
    """Classify the failure and extract deduplicated, sanitized error signals."""
    combined = "\n".join(part for part in (stderr, stdout) if part)
    lines = combined.splitlines()
    signals: list[dict[str, str]] = []
    seen_summaries: set[str] = set()

    def add_signal(kind: str, summary: str) -> None:
        compact = " ".join(summary.split())[:200]
        if not compact or compact in seen_summaries:
            return
        seen_summaries.add(compact)
        signals.append({"kind": kind, "summary": compact})

    has_syntax = False
    has_import = False
    has_assertion = False
    has_traceback = bool(_TRACEBACK_RE.search(combined))
    has_pytest_failure = False
    has_hook_block = bool(_HOOK_GUARD_RE.search(failure_source))

    for line in lines:
        if m_pytest := _PYTEST_FAILED_RE.match(line):
            has_pytest_failure = True
            detail = f" - {m_pytest.group(3).strip()}" if m_pytest.group(3) else ""
            add_signal("pytest_failure", f"{m_pytest.group(1)} {m_pytest.group(2)}{detail}")
            continue

        if m_exc := _EXCEPTION_RE.search(line):
            exc_name = m_exc.group(1)
            exc_msg = (m_exc.group(2) or "").strip()
            if exc_name in {"SyntaxError", "IndentationError"}:
                has_syntax = True
            elif exc_name in {"ImportError", "ModuleNotFoundError"}:
                has_import = True
            elif exc_name == "AssertionError":
                has_assertion = True
            summary = f"{exc_name}: {exc_msg}" if exc_msg else exc_name
            add_signal("exception", summary)
            continue

        if m_e := _PYTEST_E_LINE_RE.match(line):
            add_signal("assertion_detail", m_e.group(1))
            continue

        if m_tb := _TRACEBACK_FILE_RE.search(line):
            loc = f"{m_tb.group(1)}:{m_tb.group(2)}"
            if m_tb.group(3):
                loc = f"{loc} in {m_tb.group(3)}"
            add_signal("traceback_frame", loc)
            continue

        if _HOOK_GUARD_RE.search(line) and (
            "block" in line.lower() or "denied" in line.lower() or "guard" in line.lower()
        ):
            has_hook_block = True
            add_signal("hook_guard", line)
            continue

        if _GENERIC_ERROR_RE.match(line):
            add_signal("error_line", line)
            continue

    failing_trace_count = 0
    for idx, event in enumerate(trace_events):
        if _is_trace_event_failure(event):
            failing_trace_count += 1
            label = _trace_event_label(event, idx)
            err_detail = event.get("error") or event.get("message") or event.get("status") or "failed"
            add_signal("trace_error", f"{label}: {err_detail}")

    if has_syntax:
        category = "syntax_error"
    elif has_import:
        category = "import_error"
    elif has_assertion or (has_pytest_failure and "assert" in combined.lower()):
        category = "pytest_assertion"
    elif has_pytest_failure:
        category = "pytest_failure"
    elif has_hook_block and not has_traceback:
        category = "hook_guard_block"
    elif has_traceback:
        category = "traceback"
    elif failing_trace_count > 0:
        category = "trace_error"
    elif exit_code != 0:
        category = "command_failure"
    else:
        category = "observed_event"

    if not signals and exit_code != 0:
        add_signal("exit_code", f"non-zero exit code {exit_code}")

    return category, signals[:8]


def _or_mechanism(parent_values: dict[str, Any], _noise: dict[str, Any]) -> float:
    if not parent_values:
        return 0.0
    for val in parent_values.values():
        if isinstance(val, bool) and val:
            return 1.0
        if isinstance(val, (int, float)) and float(val) > 0.0:
            return 1.0
    return 0.0


def _build_execution_dag(
    *,
    replay_id: str,
    failure_source: str,
    command: str | None,
    exit_code: int,
    changed_files: Sequence[str],
    trace_events: Sequence[Mapping[str, Any]],
    error_signals: Sequence[Mapping[str, str]],
    max_file_nodes: int = 3,
    max_trace_nodes: int = 2,
    max_signal_nodes: int = 2,
) -> ExecutionDAG:
    """Build a deterministic ExecutionDAG with propagating causal mechanisms."""
    file_limit = max(0, int(max_file_nodes))
    trace_limit = max(0, int(max_trace_nodes))
    signal_limit = max(0, int(max_signal_nodes))

    nodes: dict[str, CausalNode] = {}
    root_input_ids: list[str] = []

    for idx, rel_path in enumerate(changed_files[:file_limit]):
        nid = f"change_{idx}"
        nodes[nid] = CausalNode(
            node_id=nid,
            parents=(),
            mechanism=None,
            value=1.0,
            metadata={"kind": "changed_file", "label": rel_path},
        )
        root_input_ids.append(nid)

    failing_traces: list[tuple[int, Mapping[str, Any]]] = [
        (idx, ev) for idx, ev in enumerate(trace_events) if _is_trace_event_failure(ev)
    ]
    trace_node_ids: list[str] = []
    for slot, (orig_idx, ev) in enumerate(failing_traces[:trace_limit]):
        nid = f"trace_{slot}"
        parents = tuple(root_input_ids)
        nodes[nid] = CausalNode(
            node_id=nid,
            parents=parents,
            mechanism=_or_mechanism if parents else None,
            value=1.0,
            metadata={
                "kind": "trace_event",
                "trace_index": orig_idx,
                "label": _trace_event_label(ev, orig_idx),
                "event": dict(ev),
            },
        )
        trace_node_ids.append(nid)

    signal_parents = tuple(root_input_ids + trace_node_ids)
    signal_node_ids: list[str] = []
    for idx, sig in enumerate(error_signals[:signal_limit]):
        nid = f"signal_{idx}"
        nodes[nid] = CausalNode(
            node_id=nid,
            parents=signal_parents,
            mechanism=_or_mechanism if signal_parents else None,
            value=1.0,
            metadata={
                "kind": "error_signal",
                "signal_kind": str(sig.get("kind", "error")),
                "label": str(sig.get("summary", "error signal")),
            },
        )
        signal_node_ids.append(nid)

    command_node_ids: list[str] = []
    if command is not None or exit_code != 0:
        cmd_parents = tuple(root_input_ids)
        cmd_active = 1.0 if exit_code != 0 else 0.0
        nodes["command_exec"] = CausalNode(
            node_id="command_exec",
            parents=cmd_parents,
            mechanism=_or_mechanism if (cmd_parents and cmd_active > 0.0) else None,
            value=cmd_active,
            metadata={
                "kind": "command_exec",
                "label": command if command else f"exit_code={exit_code}",
                "exit_code": int(exit_code),
            },
        )
        command_node_ids.append("command_exec")

    outcome_parents = tuple(signal_node_ids + trace_node_ids + command_node_ids)
    if not outcome_parents:
        fallback_active = 1.0 if (exit_code != 0 or error_signals or failing_traces) else 0.0
        nodes["source_event"] = CausalNode(
            node_id="source_event",
            parents=(),
            mechanism=None,
            value=fallback_active,
            metadata={"kind": "failure_source", "label": failure_source},
        )
        outcome_parents = ("source_event",)

    is_failure = any(float(nodes[p].value or 0.0) > 0.0 for p in outcome_parents)
    nodes["failure_outcome"] = CausalNode(
        node_id="failure_outcome",
        parents=outcome_parents,
        mechanism=_or_mechanism,
        value=1.0 if is_failure else 0.0,
        metadata={"kind": "outcome", "label": f"{failure_source} failure_outcome"},
    )

    return ExecutionDAG(
        nodes=nodes,
        trace_id=replay_id,
        metadata={
            "failure_source": failure_source,
            "exit_code": int(exit_code),
            "changed_file_count": len(changed_files),
            "trace_event_count": len(trace_events),
        },
    )


def _blame_score_to_dict(score: BlameScore, dag: ExecutionDAG) -> dict[str, Any]:
    node = dag.nodes.get(score.node_id)
    meta = node.metadata if node and node.metadata else {}
    return {
        "node_id": score.node_id,
        "responsibility": round(float(score.responsibility), 6),
        "shapley_value": round(float(score.shapley_value), 6),
        "interventional_delta": round(float(score.interventional_delta), 6),
        "is_root_cause": bool(score.is_root_cause),
        "kind": str(meta.get("kind", "")),
        "label": str(meta.get("label", score.node_id)),
    }


def _build_triage(
    *,
    failure_source: str,
    failure_category: str,
    command: str | None,
    exit_code: int,
    error_signals: Sequence[Mapping[str, str]],
    changed_files: Sequence[str],
    blame_dicts: Sequence[Mapping[str, Any]],
    root_causes: Sequence[str],
    reproduced: bool,
) -> tuple[str, list[str]]:
    """Build actionable, non-empty root cause summary and recommended actions."""
    top_signal = error_signals[0]["summary"] if error_signals else f"exit code {exit_code}"
    root_labels = [
        str(b.get("label", b.get("node_id", "")))
        for b in blame_dicts
        if b.get("node_id") in set(root_causes)
    ]
    cause_hint = ", ".join(root_labels[:3]) if root_labels else failure_source
    repro_note = "counterfactually reproduced" if reproduced else "captured (not reduced counterfactually)"
    root_cause_summary = (
        f"[{failure_category}] {failure_source} failed ({repro_note}): "
        f"{top_signal}. Top causal driver(s): {cause_hint}."
    )

    actions: list[str] = []
    if failure_category == "pytest_assertion":
        actions.append("Inspect the failing assertion expression and compare actual vs expected values.")
        actions.append("Re-run the single failing test target in isolation before running the full suite.")
    elif failure_category == "pytest_failure":
        actions.append("Re-run the failing pytest target with verbose traceback output (-vv --tb=short).")
        actions.append("Check fixtures, test setup, and recent edits tied to the failing test node.")
    elif failure_category == "syntax_error":
        actions.append("Fix the reported syntax or indentation error at the exact file and line.")
        actions.append("Run python -m py_compile on modified files before re-running tests.")
    elif failure_category == "import_error":
        actions.append("Verify the missing module name, package __init__.py exports, and PYTHONPATH/venv.")
        actions.append("Check for circular imports or renamed symbols introduced by recent edits.")
    elif failure_category == "hook_guard_block":
        actions.append("Review the hook/guard policy message and resolve the violation instead of bypassing hooks.")
        actions.append("Confirm staged/changed files contain no secrets, disallowed paths, or rule violations.")
    elif failure_category == "traceback":
        actions.append("Start at the deepest application frame in the traceback and inspect local inputs.")
        actions.append("Add a minimal regression test reproducing the exception path before patching.")
    elif failure_category == "trace_error":
        actions.append("Inspect the failing trace event payload and verify preconditions for that step.")
        actions.append("Check upstream step outputs feeding into the failing trace step.")
    else:
        actions.append(
            f"Inspect stderr/stdout from {command or failure_source} (exit code {exit_code}) to isolate the root trigger."
        )
        actions.append("Reproduce the failure with a minimal command and verify the fix with a targeted check.")

    if changed_files:
        actions.append(f"Audit high-blame changed file(s): {', '.join(changed_files[:3])}.")
    if root_causes:
        actions.append(f"Validate intervention on ranked root cause node(s): {', '.join(root_causes[:3])}.")

    return root_cause_summary, actions


def _render_triage_markdown(
    *,
    replay_id: str,
    failure_source: str,
    failure_category: str,
    command: str | None,
    exit_code: int,
    reproduced: bool,
    root_cause_summary: str,
    recommended_actions: Sequence[str],
    blame_dicts: Sequence[Mapping[str, Any]],
) -> str:
    lines = [
        f"# Immune Reflex Triage Summary ({replay_id})",
        "",
        f"- **Failure Source:** `{failure_source}`",
        f"- **Category:** `{failure_category}`",
        f"- **Command:** `{command or 'N/A'}`",
        f"- **Exit Code:** `{exit_code}`",
        f"- **Counterfactually Reproduced:** `{str(reproduced).lower()}`",
        "",
        "## Root Cause Summary",
        "",
        root_cause_summary,
        "",
        "## Ranked Causal Blame",
        "",
        "| Node | Kind | Responsibility | Shapley | Interventional Delta | Root Cause | Label |",
        "| --- | --- | ---: | ---: | ---: | :---: | --- |",
    ]
    for item in blame_dicts:
        safe_label = str(item.get("label", "")).replace("|", "\\|")
        lines.append(
            f"| `{item['node_id']}` | `{item.get('kind', '')}` | "
            f"{item['responsibility']:.4f} | {item['shapley_value']:.4f} | "
            f"{item['interventional_delta']:.4f} | "
            f"{'yes' if item['is_root_cause'] else 'no'} | {safe_label} |"
        )
    lines.extend(["", "## Recommended Actions", ""])
    for idx, action in enumerate(recommended_actions, start=1):
        lines.append(f"{idx}. {action}")
    lines.append("")
    return "\n".join(lines)


@dataclass(frozen=True)
class ImmuneReflexResult:
    """Result returned by :func:`run_failure_immune_reflex`."""

    captured: bool
    reproduced: bool
    elapsed_ms: float
    replay_id: str
    bundle_dir: str
    bundle_sha256: str
    root_cause_summary: str
    recommended_actions: list[str]
    causal_replay: dict[str, Any]
    ledger_events: list[dict[str, Any]]
    recurring_blame: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "captured": bool(self.captured),
            "reproduced": bool(self.reproduced),
            "elapsed_ms": float(self.elapsed_ms),
            "replay_id": str(self.replay_id),
            "bundle_dir": str(self.bundle_dir),
            "bundle_sha256": str(self.bundle_sha256),
            "root_cause_summary": str(self.root_cause_summary),
            "recommended_actions": list(self.recommended_actions),
            "causal_replay": json.loads(json.dumps(self.causal_replay, default=str)),
            "ledger_events": json.loads(json.dumps(self.ledger_events, default=str)),
            "recurring_blame": json.loads(json.dumps(self.recurring_blame, default=str)),
        }


def _aggregate_recurring_blame(
    *,
    failure_signature: str,
    prior_records: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Summarize historical causal blame records sharing ``failure_signature``."""
    label_totals: dict[str, float] = {}
    prior_ids: list[str] = []
    for rec in prior_records:
        bid = str(rec.get("blame_id") or "").strip()
        if bid:
            prior_ids.append(bid)
        scores = rec.get("blame_scores")
        if isinstance(scores, list):
            for s in scores:
                if not isinstance(s, Mapping):
                    continue
                key = str(s.get("label") or s.get("node_id") or "").strip()
                if not key:
                    continue
                try:
                    resp = float(s.get("responsibility") or 0.0)
                except (TypeError, ValueError):
                    continue
                if resp > 0.0:
                    label_totals[key] = label_totals.get(key, 0.0) + resp
    ranked = sorted(label_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    recurring_roots = [
        {"cause": cause, "cumulative_responsibility": round(total, 6)}
        for cause, total in ranked[:5]
    ]
    prior_count = len(prior_records)
    return {
        "failure_signature": failure_signature,
        "prior_count": prior_count,
        "repeat_count": prior_count + 1,
        "is_repeated_signature": prior_count > 0,
        "prior_blame_ids": prior_ids[-20:],
        "recurring_root_causes": recurring_roots,
    }


def run_failure_immune_reflex(
    *,
    repo_root: Path | str,
    failure_source: str,
    command: str | None = None,
    exit_code: int = 1,
    stdout: str = "",
    stderr: str = "",
    changed_files: list[str | Path] | None = None,
    trace_events: list[dict[str, Any]] | None = None,
    replay_out_dir: Path | str | None = None,
    ledger_path: Path | str | None = None,
    blame_ledger_path: Path | str | None = None,
    execution_id: str | None = None,
    max_file_nodes: int = 3,
    max_trace_nodes: int = 2,
    max_signal_nodes: int = 2,
) -> ImmuneReflexResult:
    """Capture, sanitize, causally analyze, bundle, and ledger-log a failure."""
    start_ns = time.perf_counter_ns()
    root_path = Path(repo_root).resolve()
    ledger_target = repo_path(root_path, ledger_path or ".ops/capability_ledger.jsonl")
    root_variants = _repo_root_variants(root_path)

    sanitized_source = _sanitize_str(failure_source, root_variants)
    sanitized_command = _sanitize_str(command, root_variants) if command is not None else None
    sanitized_stdout = _sanitize_str(stdout, root_variants)
    sanitized_stderr = _sanitize_str(stderr, root_variants)
    sanitized_files = [
        _sanitize_changed_file(item, root_path, root_variants)
        for item in (changed_files or [])
    ]
    sanitized_traces = [
        _sanitize_value(ev, root_variants)
        for ev in (trace_events or [])
        if isinstance(ev, Mapping)
    ]

    canonical_inputs: dict[str, Any] = {
        "failure_source": sanitized_source,
        "command": sanitized_command,
        "exit_code": int(exit_code),
        "stdout": sanitized_stdout,
        "stderr": sanitized_stderr,
        "changed_files": sanitized_files,
        "trace_events": sanitized_traces,
    }
    digest = _sha256_text(_canonical_json(canonical_inputs))
    replay_id = f"immune-{digest[:16]}"

    failure_category, error_signals = _extract_error_signals(
        failure_source=sanitized_source,
        stdout=sanitized_stdout,
        stderr=sanitized_stderr,
        trace_events=sanitized_traces,
        exit_code=int(exit_code),
    )

    dag = _build_execution_dag(
        replay_id=replay_id,
        failure_source=sanitized_source,
        command=sanitized_command,
        exit_code=int(exit_code),
        changed_files=sanitized_files,
        trace_events=sanitized_traces,
        error_signals=error_signals,
        max_file_nodes=max_file_nodes,
        max_trace_nodes=max_trace_nodes,
        max_signal_nodes=max_signal_nodes,
    )
    topo_order = dag.topological_order()
    blame_scores = CausalSCM.attribute_causal_blame(
        dag,
        outcome_node="failure_outcome",
        failure_predicate=lambda v: float(v) > 0.0 if isinstance(v, (int, float, bool)) else bool(v),
    )
    blame_dicts = [_blame_score_to_dict(score, dag) for score in blame_scores]
    root_causes = [score.node_id for score in blame_scores if score.is_root_cause]

    do_intervention = {nid: 0.0 for nid in root_causes}
    cf_result = CausalSCM.counterfactual_replay(
        dag,
        do=do_intervention,
        outcome_node="failure_outcome",
    )
    factual_val = cf_result.get("factual_outcome")
    cf_val = cf_result.get("counterfactual_outcome")
    reproduced = bool(
        isinstance(factual_val, (int, float))
        and isinstance(cf_val, (int, float))
        and float(factual_val) > 0.0
        and float(cf_val) < float(factual_val)
    )

    root_cause_summary, recommended_actions = _build_triage(
        failure_source=sanitized_source,
        failure_category=failure_category,
        command=sanitized_command,
        exit_code=int(exit_code),
        error_signals=error_signals,
        changed_files=sanitized_files,
        blame_dicts=blame_dicts,
        root_causes=root_causes,
        reproduced=reproduced,
    )

    causal_replay_payload: dict[str, Any] = {
        "replay_id": replay_id,
        "failure_category": failure_category,
        "dag": dag.to_dict(),
        "topological_order": topo_order,
        "blame_scores": blame_dicts,
        "root_causes": root_causes,
        "counterfactual_replay": cf_result,
        "reproduced": reproduced,
    }

    failure_signature = compute_failure_signature(
        failure_category=failure_category,
        failure_source=sanitized_source,
        error_signals=error_signals,
        command=sanitized_command,
    )
    blame_target = repo_path(
        root_path,
        blame_ledger_path or (ledger_target.parent / CAUSAL_BLAME_LEDGER_FILENAME),
    )
    prior_blame_records = load_causal_blame_records(
        blame_target.parent,
        failure_signature=failure_signature,
        ledger_path=blame_target,
    )
    recurring_blame = _aggregate_recurring_blame(
        failure_signature=failure_signature,
        prior_records=prior_blame_records,
    )

    base_out = repo_path(root_path, replay_out_dir or ".ops/causal_replays")
    bundle_dir = repo_path(root_path, base_out / replay_id)

    failure_context_payload: dict[str, Any] = {
        "schema_version": "1.0",
        "replay_id": replay_id,
        "failure_category": failure_category,
        "error_signals": error_signals,
        **canonical_inputs,
    }
    triage_md = _render_triage_markdown(
        replay_id=replay_id,
        failure_source=sanitized_source,
        failure_category=failure_category,
        command=sanitized_command,
        exit_code=int(exit_code),
        reproduced=reproduced,
        root_cause_summary=root_cause_summary,
        recommended_actions=recommended_actions,
        blame_dicts=blame_dicts,
    )

    artifact_contents: dict[str, str] = {
        "failure_context.json": json.dumps(
            failure_context_payload, indent=2, sort_keys=True, ensure_ascii=False
        ) + "\n",
        "causal_chain.json": json.dumps(
            causal_replay_payload, indent=2, sort_keys=True, ensure_ascii=False
        ) + "\n",
        "triage_summary.md": triage_md,
    }

    outputs = {
        name: repo_path(root_path, bundle_dir / name)
        for name in (*artifact_contents, "manifest.json")
    }
    bundle_dir.mkdir(parents=True, exist_ok=True)
    artifact_hashes: dict[str, str] = {}
    for filename, content in sorted(artifact_contents.items()):
        encoded = content.encode("utf-8")
        outputs[filename].write_bytes(encoded)
        artifact_hashes[filename] = _sha256_bytes(encoded)

    bundle_sha256 = _sha256_text(
        _canonical_json({"replay_id": replay_id, "artifacts": artifact_hashes})
    )
    manifest_payload: dict[str, Any] = {
        "schema_version": "1.0",
        "replay_id": replay_id,
        "artifacts": artifact_hashes,
        "bundle_sha256": bundle_sha256,
    }
    manifest_bytes = (
        json.dumps(manifest_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    outputs["manifest.json"].write_bytes(manifest_bytes)

    primary_blame = blame_dicts[0] if blame_dicts else None
    blame_record = {
        "schema_version": CAUSAL_BLAME_SCHEMA_VERSION,
        "blame_id": replay_id,
        "recorded_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": sanitized_source,
        "failure_category": failure_category,
        "failure_signature": failure_signature,
        "exit_code": int(exit_code),
        "outcome_verified": True,
        "actual_defect": int(exit_code) != 0,
        "blame_scores": blame_dicts,
        "root_causes": root_causes,
        "primary_blame_node": primary_blame["node_id"] if primary_blame else "",
        "primary_blame_responsibility": primary_blame["responsibility"] if primary_blame else 0.0,
        "counterfactual_reproduced": reproduced,
    }
    append_causal_blame_record(blame_target.parent, blame_record, ledger_path=blame_target)
    if recurring_blame["is_repeated_signature"]:
        (bundle_dir / "recurring_blame.json").write_text(
            json.dumps(recurring_blame, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        top_causes = [r["cause"] for r in recurring_blame["recurring_root_causes"][:3]]
        cause_hint = ", ".join(top_causes) if top_causes else sanitized_source
        recommended_actions.append(
            f"Repeated failure signature {failure_signature} (seen {recurring_blame['repeat_count']}x): "
            f"prioritize recurring causal driver(s): {cause_hint}."
        )

    elapsed_ms = round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 3)
    tokens_saved_est = max(
        0,
        (
            len(sanitized_stdout)
            + len(sanitized_stderr)
            + sum(len(f) for f in sanitized_files)
        )
        // 4,
    )

    exec_id = (
        str(execution_id)
        if execution_id is not None
        else f"{replay_id}-{uuid.uuid4().hex[:8]}"
    )

    decision_contract = build_decision_contract(
        organ="causal_replay",
        consumer_id=_IMMUNE_CONSUMER_ID,
        activation_mechanism=_IMMUNE_ACTIVATION_MECHANISM,
        default_on=True,
        provenance=PROVENANCE_LIVE,
    )

    invoked_detail: dict[str, Any] = {
        "replay_id": replay_id,
        "failure_source": sanitized_source,
        "failure_category": failure_category,
        "exit_code": int(exit_code),
        "ms": elapsed_ms,
        "identified_consumer": _IMMUNE_CONSUMER_ID,
        "activation_mechanism": _IMMUNE_ACTIVATION_MECHANISM,
        "default_on": True,
        "decision_contract": decision_contract,
    }
    inv_effect = evaluate_decision_effect(
        organ="causal_replay",
        state="invoked",
        execution_id=exec_id,
        decision_contract=decision_contract,
        behavioral_delta={"changed": False},
        detail=invoked_detail,
        provenance=PROVENANCE_LIVE,
    )
    invoked_detail["decision_effect"] = inv_effect
    invoked_detail["decision_effect_state"] = "INVOKED"
    invoked_detail["operational_credit"] = 0.0

    invoked_event = emit_capability_ledger_event(
        ledger_target,
        capability_id="causal_replay",
        state="invoked",
        kind="octopus_reflex",
        execution_id=exec_id,
        provenance=PROVENANCE_LIVE,
        detail=invoked_detail,
    )

    behavioral_delta: dict[str, Any] = {
        "changed": True,
        "receipt_id": f"{exec_id}:causal_replay:{replay_id}",
        "bundle_sha256": bundle_sha256,
        "reproduced": reproduced,
        "provenance": PROVENANCE_LIVE,
    }
    # Gate 3: omit exit_code/crashed/error_type/crash_reason from effective_detail
    # because the analyzed failure's non-zero exit_code is not an organ crash.
    effective_detail: dict[str, Any] = {
        "replay_id": replay_id,
        "bundle_sha256": bundle_sha256,
        "reproduced": reproduced,
        "root_causes": root_causes,
        "ms": elapsed_ms,
        "tokens_saved_est": tokens_saved_est,
        "identified_consumer": _IMMUNE_CONSUMER_ID,
        "activation_mechanism": _IMMUNE_ACTIVATION_MECHANISM,
        "default_on": True,
        "behavioral_delta": behavioral_delta,
        "decision_contract": decision_contract,
    }
    eff_effect = evaluate_decision_effect(
        organ="causal_replay",
        state="effective",
        execution_id=exec_id,
        decision_contract=decision_contract,
        behavioral_delta=behavioral_delta,
        detail=effective_detail,
        provenance=PROVENANCE_LIVE,
    )
    eff_state = eff_effect["effective_state"]
    effective_detail["decision_effect"] = eff_effect
    effective_detail["decision_effect_state"] = eff_state
    effective_detail["operational_credit"] = 1.0 if eff_state == "EFFECTIVE" else 0.0

    effective_event = emit_capability_ledger_event(
        ledger_target,
        capability_id="causal_replay",
        state="effective",
        kind="octopus_reflex",
        execution_id=exec_id,
        parent_event_id=invoked_event["event_id"],
        provenance=PROVENANCE_LIVE,
        detail=effective_detail,
    )

    return ImmuneReflexResult(
        captured=True,
        reproduced=reproduced,
        elapsed_ms=elapsed_ms,
        replay_id=replay_id,
        bundle_dir=str(bundle_dir),
        bundle_sha256=bundle_sha256,
        root_cause_summary=root_cause_summary,
        recommended_actions=recommended_actions,
        causal_replay=causal_replay_payload,
        ledger_events=[invoked_event, effective_event],
        recurring_blame=recurring_blame,
    )
