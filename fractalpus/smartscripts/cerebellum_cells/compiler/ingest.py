"""Outcome label loading and multi-source trace ingestion."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
import copy
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import (
    _slugify,
    _utc_now_iso,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    ActionTrajectory,
    BrowserAnchor,
    CliAnchor,
    DesktopAnchor,
    HybridNodeAnchor,
    SubPlaybookAnchor,
    TrajectoryStep,
)

from .constants import (
    _NEGATIVE_STEP_STATUSES,
    _POSITIVE_OUTCOME_STATUSES,
    _POSITIVE_STEP_STATUSES,
)
from .io_templates import (
    _auto_populate_step_anchor_ring,
    _normalize_outcome_labels,
    _read_json_or_jsonl,
)
from .models import OutcomeLabel


def _extract_outcome_label_from_dict(data: Mapping[str, Any], *, source: str = "") -> OutcomeLabel | None:
    sid = str(
        data.get("session_id")
        or data.get("conversation_id")
        or data.get("trace_id")
        or data.get("id")
        or ""
    ).strip()
    if not sid:
        return None
    rolled_back = bool(data.get("rolled_back") is True)
    if rolled_back:
        return OutcomeLabel(
            session_id=sid,
            succeeded=False,
            verified=False,
            rolled_back=True,
            source=source,
            metadata=copy.deepcopy(dict(data)),
        )

    status_val = str(data.get("status") or "").strip().lower()
    reward_val = data.get("reward_scalar")
    positive_reward = (
        isinstance(reward_val, (int, float))
        and not isinstance(reward_val, bool)
        and float(reward_val) > 0.0
    )
    positive = (
        data.get("verified") is True
        or data.get("merged") is True
        or data.get("first_pass_ci") is True
        or data.get("succeeded") is True
        or status_val in _POSITIVE_OUTCOME_STATUSES
        or positive_reward
    )
    explicit_negative = (
        data.get("verified") is False
        or data.get("succeeded") is False
        or status_val in _NEGATIVE_STEP_STATUSES
        or (
            isinstance(reward_val, (int, float))
            and not isinstance(reward_val, bool)
            and float(reward_val) <= 0.0
            and not positive
        )
    )
    if explicit_negative and not positive:
        verified = False
        succeeded = False
    else:
        verified = bool(positive)
        succeeded = bool(positive)

    return OutcomeLabel(
        session_id=sid,
        succeeded=succeeded,
        verified=verified,
        rolled_back=False,
        source=source,
        metadata=copy.deepcopy(dict(data)),
    )


def _extract_step_from_ghost_dict(raw_step: Mapping[str, Any], idx: int) -> tuple[TrajectoryStep, bool | None]:
    """Convert a raw GhostTraceV2 step mapping into ``(TrajectoryStep, succeeded)``."""
    raw_status = str(raw_step.get("status", "SUCCEEDED")).strip().lower()
    if raw_status in _POSITIVE_STEP_STATUSES:
        step_ok: bool | None = True
    elif raw_status in _NEGATIVE_STEP_STATUSES:
        step_ok = False
    else:
        exit_code = raw_step.get("exit_code")
        if type(exit_code) is int:
            step_ok = exit_code == 0
        elif "succeeded" in raw_step and isinstance(raw_step.get("succeeded"), bool):
            step_ok = raw_step["succeeded"]
        else:
            step_ok = None

    modality = str(raw_step.get("modality") or "").strip().lower()
    action = str(raw_step.get("action") or "").strip().lower()
    if not modality:
        if raw_step.get("browser_anchor") is not None or raw_step.get("selector") or raw_step.get("url"):
            modality = "browser"
        elif raw_step.get("desktop_anchor") is not None or raw_step.get("uia_automation_id"):
            modality = "desktop"
        else:
            modality = "cli"
    if not action:
        action = "exec" if modality == "cli" else "click"

    desktop_anchor: DesktopAnchor | None = None
    if isinstance(raw_step.get("desktop_anchor"), Mapping):
        desktop_anchor = DesktopAnchor.from_dict(raw_step["desktop_anchor"])
    elif modality == "desktop":
        desktop_anchor = DesktopAnchor(
            window_title_pattern=str(raw_step.get("window_title_pattern", "")),
            process_name=str(raw_step.get("process_name", "")),
            app_id=str(raw_step.get("app_id", "")),
            uia_automation_id=str(raw_step.get("uia_automation_id", "")),
            uia_name=str(raw_step.get("uia_name", "")),
            uia_control_type=str(raw_step.get("uia_control_type", "")),
            uia_path=[str(p) for p in (raw_step.get("uia_path") or [])],
            pixel_hash_anchor=str(raw_step.get("pixel_hash_anchor", "")),
            roi_norm_milli=raw_step.get("roi_norm_milli"),
            inner_ring_dhash=str(raw_step.get("inner_ring_dhash", "")),
            outer_ring_dhash=str(raw_step.get("outer_ring_dhash", "")),
            sibling_offsets=raw_step.get("sibling_offsets"),
        )

    browser_anchor: BrowserAnchor | None = None
    if isinstance(raw_step.get("browser_anchor"), Mapping):
        browser_anchor = BrowserAnchor.from_dict(raw_step["browser_anchor"])
    elif modality == "browser":
        browser_anchor = BrowserAnchor(
            url_pattern=str(raw_step.get("url_pattern") or raw_step.get("url") or ""),
            css_selector=str(raw_step.get("css_selector") or raw_step.get("selector") or ""),
            ax_role=str(raw_step.get("ax_role", "")),
            ax_name=str(raw_step.get("ax_name", "")),
            data_testid=str(raw_step.get("data_testid", "")),
            dom_assertion=copy.deepcopy(dict(raw_step.get("dom_assertion") or {})),
            pixel_hash_anchor=str(raw_step.get("pixel_hash_anchor", "")),
        )

    cli_anchor: CliAnchor | None = None
    if isinstance(raw_step.get("cli_anchor"), Mapping):
        cli_anchor = CliAnchor.from_dict(raw_step["cli_anchor"])
    elif modality == "cli":
        raw_argv = raw_step.get("argv")
        if isinstance(raw_argv, (list, tuple)):
            argv = [str(x) for x in raw_argv]
        elif isinstance(raw_step.get("command"), str) and raw_step["command"].strip():
            argv = raw_step["command"].split()
        else:
            argv = [action]
        raw_exit = raw_step.get("expected_exit_code", raw_step.get("exit_code", 0))
        expected_exit = raw_exit if type(raw_exit) is int else 0
        cli_anchor = CliAnchor(
            argv=argv,
            cwd_pattern=str(raw_step.get("cwd_pattern") or raw_step.get("cwd") or ""),
            expected_exit_code=expected_exit,
            stdout_contains=str(raw_step.get("stdout_contains", "")),
            stdout_regex=str(raw_step.get("stdout_regex", "")),
        )

    sub_anchor: SubPlaybookAnchor | None = None
    if isinstance(raw_step.get("sub_playbook_anchor"), Mapping):
        sub_anchor = SubPlaybookAnchor.from_dict(raw_step["sub_playbook_anchor"])

    hybrid_anchor: HybridNodeAnchor | None = None
    if isinstance(raw_step.get("hybrid_anchor"), Mapping):
        hybrid_anchor = HybridNodeAnchor.from_dict(raw_step["hybrid_anchor"])

    raw_params = raw_step.get("params")
    params = copy.deepcopy(dict(raw_params)) if isinstance(raw_params, Mapping) else {}
    raw_outputs = raw_step.get("outputs")
    outputs = copy.deepcopy(dict(raw_outputs)) if isinstance(raw_outputs, Mapping) else {}
    raw_expected = raw_step.get("expected_outputs")
    expected_outputs = copy.deepcopy(dict(raw_expected)) if isinstance(raw_expected, Mapping) else {}
    raw_meta = raw_step.get("metadata")
    metadata = copy.deepcopy(dict(raw_meta)) if isinstance(raw_meta, Mapping) else {}

    step = TrajectoryStep(
        step_index=idx,
        modality=modality,
        action=action,
        params=params,
        desktop_anchor=desktop_anchor,
        browser_anchor=browser_anchor,
        cli_anchor=cli_anchor,
        sub_playbook_anchor=sub_anchor,
        hybrid_anchor=hybrid_anchor,
        expected_outputs=expected_outputs,
        outputs=outputs,
        latency_ms=float(raw_step.get("latency_ms", raw_step.get("duration_ms", 0.0)) or 0.0),
        tokens_used=int(raw_step.get("tokens_used", 0) or 0),
        succeeded=step_ok,
        sensitive_redacted=bool(raw_step.get("sensitive_redacted", False)),
        metadata=metadata,
    )
    _auto_populate_step_anchor_ring(step, raw_step)
    return step, step_ok


# ---------------------------------------------------------------------------
# Outcome Labels
# ---------------------------------------------------------------------------


def load_outcome_labels(
    sources: Path | str | Mapping[str, Any] | Sequence[Any],
) -> dict[str, OutcomeLabel]:
    """Load outcome labels from JSON/JSONL paths, mappings, or sequences of those."""
    labels: dict[str, OutcomeLabel] = {}

    def _ingest_one(src: Any) -> None:
        if src is None:
            return
        if isinstance(src, OutcomeLabel):
            labels[src.session_id] = src
            return
        if isinstance(src, (Path, str)):
            path = Path(src)
            if not path.is_file():
                return
            for item in _read_json_or_jsonl(path):
                if isinstance(item, list):
                    for sub in item:
                        if isinstance(sub, Mapping):
                            lbl = _extract_outcome_label_from_dict(sub, source=str(path))
                            if lbl is not None:
                                labels[lbl.session_id] = lbl
                elif isinstance(item, Mapping):
                    lbl = _extract_outcome_label_from_dict(item, source=str(path))
                    if lbl is not None:
                        labels[lbl.session_id] = lbl
            return
        if isinstance(src, Mapping):
            # Could be a single outcome record or {session_id: bool | dict | OutcomeLabel}.
            if any(k in src for k in ("session_id", "conversation_id")) and not all(
                isinstance(v, (bool, dict, OutcomeLabel)) for v in src.values()
            ):
                lbl = _extract_outcome_label_from_dict(src, source="mapping")
                if lbl is not None:
                    labels[lbl.session_id] = lbl
                return
            for key, val in src.items():
                sid = str(key).strip()
                if not sid:
                    continue
                if isinstance(val, OutcomeLabel):
                    labels[sid] = val
                elif isinstance(val, bool):
                    labels[sid] = OutcomeLabel(
                        session_id=sid,
                        succeeded=val,
                        verified=val,
                        rolled_back=False,
                        source="mapping",
                    )
                elif isinstance(val, Mapping):
                    merged = dict(val)
                    merged.setdefault("session_id", sid)
                    lbl = _extract_outcome_label_from_dict(merged, source="mapping")
                    if lbl is not None:
                        labels[sid] = lbl
            return
        if isinstance(src, Sequence) and not isinstance(src, (bytes, bytearray)):
            for elem in src:
                _ingest_one(elem)

    _ingest_one(sources)
    return labels


# ---------------------------------------------------------------------------
# Multi-Source Trace Ingestion
# ---------------------------------------------------------------------------


def ingest_ghost_trace_v2(
    source: Any,
    *,
    outcome_labels: Mapping[str, OutcomeLabel] | Path | str | Sequence[Any] | None = None,
    require_verified: bool = True,
) -> list[ActionTrajectory]:
    """Ingest ``GhostTraceV2`` objects, dicts, lists, wrappers, or JSON/JSONL files."""
    labels = _normalize_outcome_labels(outcome_labels)
    raw_items: list[Any] = []

    def _collect(obj: Any) -> None:
        if obj is None:
            return
        if isinstance(obj, ActionTrajectory):
            raw_items.append(obj)
            return
        if isinstance(obj, (Path, str)):
            path = Path(obj)
            if not path.is_file():
                return
            for entry in _read_json_or_jsonl(path):
                _collect(entry)
            return
        if hasattr(obj, "to_action_trajectory") and callable(obj.to_action_trajectory):
            raw_items.append(obj.to_action_trajectory())
            return
        if hasattr(obj, "to_dict") and callable(obj.to_dict):
            raw_items.append(obj.to_dict())
            return
        if isinstance(obj, Mapping):
            if "traces" in obj and isinstance(obj["traces"], Sequence) and not isinstance(obj["traces"], (str, bytes)):
                for sub in obj["traces"]:
                    _collect(sub)
                return
            raw_items.append(obj)
            return
        if isinstance(obj, Sequence) and not isinstance(obj, (bytes, bytearray)):
            for elem in obj:
                _collect(elem)

    _collect(source)

    results: list[ActionTrajectory] = []
    for item in raw_items:
        if isinstance(item, ActionTrajectory):
            traj = copy.deepcopy(item)
            sid = traj.session_id or traj.trajectory_id
            label = labels.get(sid)
            if label is not None:
                if label.rolled_back or not label.verified or not label.succeeded:
                    traj.verified = False
                else:
                    traj.verified = traj.verified and True
            if require_verified and (not traj.verified or not traj.steps or any(not s.succeeded for s in traj.steps)):
                continue
            results.append(traj)
            continue

        if not isinstance(item, Mapping):
            continue
        raw_steps = item.get("steps") or []
        if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)):
            continue
        steps: list[TrajectoryStep] = []
        all_steps_ok = True
        for idx, rs in enumerate(raw_steps):
            if not isinstance(rs, Mapping):
                all_steps_ok = False
                continue
            step, ok = _extract_step_from_ghost_dict(rs, idx)
            steps.append(step)
            if not ok:
                all_steps_ok = False

        trace_id = str(item.get("trace_id") or item.get("trajectory_id") or item.get("id") or f"ghost-{len(results)}")
        session_id = str(item.get("session_id") or item.get("conversation_id") or trace_id)
        workflow_name = str(item.get("workflow_name") or item.get("plan_id") or "ghost_workflow")
        raw_verified = item.get("verified")
        raw_status = str(item.get("status") or "").strip().lower()
        trace_status_ok = (raw_status in _POSITIVE_STEP_STATUSES) if raw_status else True
        verified = (raw_verified is not False) and trace_status_ok and all_steps_ok and len(steps) > 0

        label = labels.get(session_id) or labels.get(trace_id)
        if label is not None:
            if label.rolled_back or not label.verified or not label.succeeded:
                verified = False
            elif all_steps_ok and len(steps) > 0 and raw_verified is not False:
                verified = True

        if require_verified and (not verified or not steps or not all_steps_ok):
            continue

        results.append(
            ActionTrajectory(
                trajectory_id=trace_id,
                workflow_name=workflow_name,
                steps=steps,
                inputs=copy.deepcopy(dict(item.get("inputs") or {})),
                outputs=copy.deepcopy(dict(item.get("outputs") or {})),
                verified=verified,
                provenance=str(item.get("provenance") or "live_execution"),
                source_tier=str(item.get("source_tier") or "system2_llm"),
                session_id=session_id,
                total_latency_ms=sum(s.latency_ms for s in steps),
                total_tokens=sum(s.tokens_used for s in steps),
                timestamp_utc=str(item.get("timestamp_utc") or item.get("ts_utc") or _utc_now_iso()),
                metadata=copy.deepcopy(dict(item.get("metadata") or {"source": "ghost_trace_v2"})),
            )
        )
    return results


def ingest_cognitive_traces(
    source: Path | str | Sequence[Mapping[str, Any]],
    *,
    outcome_labels: Mapping[str, OutcomeLabel] | Path | str | Sequence[Any] | None = None,
    require_verified: bool = True,
    min_steps: int = 2,
    max_events: int | None = None,
) -> list[ActionTrajectory]:
    """Ingest ``cognitive_traces.jsonl`` (schema 1.0 & 2.0) or in-memory events."""
    labels = _normalize_outcome_labels(outcome_labels)
    events: list[Mapping[str, Any]] = []

    if isinstance(source, (Path, str)):
        path = Path(source)
        if not path.is_file():
            return []
        for idx, item in enumerate(_read_json_or_jsonl(path)):
            if max_events is not None and idx >= max_events:
                break
            if isinstance(item, Mapping):
                events.append(item)
    elif isinstance(source, Sequence) and not isinstance(source, (bytes, bytearray)):
        for idx, item in enumerate(source):
            if max_events is not None and idx >= max_events:
                break
            if isinstance(item, Mapping):
                events.append(item)

    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for ev in events:
        sid = str(ev.get("session_id") or ev.get("conversation_id") or "").strip()
        if not sid:
            continue
        grouped[sid].append(ev)

    trajectories: list[ActionTrajectory] = []
    for sid in sorted(grouped.keys()):
        session_events = grouped[sid]
        # Deduplicate PreToolUse/PostToolUse pairs by matching signature/tool/fingerprint.
        deduped: list[dict[str, Any]] = []
        pending_pre: dict[tuple[str, str, str], int] = {}

        for ev in session_events:
            ev_type = str(ev.get("event_type") or "").strip()
            tool_name = str(ev.get("tool_name") or ev.get("tool") or "cli").strip()
            signature = str(ev.get("signature") or tool_name).strip()
            fp = str(ev.get("fingerprint") or "").strip()
            key = (tool_name, signature, fp)
            if ev_type == "PreToolUse":
                pending_pre[key] = len(deduped)
                deduped.append(dict(ev))
            elif ev_type == "PostToolUse" and key in pending_pre:
                pre_idx = pending_pre.pop(key)
                merged = dict(deduped[pre_idx])
                merged.update(ev)
                deduped[pre_idx] = merged
            else:
                deduped.append(dict(ev))

        if len(deduped) < min_steps:
            continue

        steps: list[TrajectoryStep] = []
        any_explicit_failure = False
        all_steps_positively_ok = True

        for idx, ev in enumerate(deduped):
            tool_name = str(ev.get("tool_name") or ev.get("tool") or "cli").strip()
            signature = str(ev.get("signature") or tool_name).strip()
            cwd_rel = str(ev.get("cwd_rel") or ".")
            skeleton = str(ev.get("command_skeleton") or "")
            raw_argv = ev.get("argv_template")
            if isinstance(raw_argv, (list, tuple)) and raw_argv:
                argv = [str(a) for a in raw_argv]
            elif skeleton:
                argv = skeleton.split()
            else:
                argv = [tool_name, signature]

            exit_code = ev.get("exit_code")
            raw_status = str(ev.get("status") or "").strip().lower()
            duration_ms = float(ev.get("duration_ms") or 0.0)

            step_explicit_fail = (
                (type(exit_code) is int and exit_code != 0)
                or raw_status in _NEGATIVE_STEP_STATUSES
            )
            step_positive_ok = (
                (type(exit_code) is int and exit_code == 0)
                or raw_status in _POSITIVE_STEP_STATUSES
            )
            if step_explicit_fail:
                any_explicit_failure = True
            if not step_positive_ok:
                all_steps_positively_ok = False

            expected_exit = exit_code if type(exit_code) is int else 0
            params: dict[str, Any] = {
                "tool_name": tool_name,
                "signature": signature,
                "cwd_rel": cwd_rel,
            }
            if skeleton:
                params["command_skeleton"] = skeleton
            if isinstance(raw_argv, (list, tuple)) and raw_argv:
                params["argv_template"] = [str(a) for a in raw_argv]
            if ev.get("fingerprint"):
                params["fingerprint"] = str(ev["fingerprint"])

            steps.append(
                TrajectoryStep(
                    step_index=idx,
                    modality="cli",
                    action="exec",
                    params=params,
                    cli_anchor=CliAnchor(
                        argv=argv,
                        cwd_pattern=cwd_rel,
                        expected_exit_code=expected_exit,
                    ),
                    latency_ms=duration_ms,
                    tokens_used=0,
                    succeeded=not step_explicit_fail,
                    metadata={
                        "source": "cognitive_traces",
                        "schema_version": str(ev.get("schema_version") or "1.0"),
                        "event_type": str(ev.get("event_type") or ""),
                    },
                )
            )

        label = labels.get(sid)
        if label is not None:
            if label.rolled_back or not label.verified or not label.succeeded:
                verified = False
            elif any_explicit_failure:
                verified = False
            else:
                verified = True
        else:
            verified = all_steps_positively_ok and not any_explicit_failure

        if require_verified and not verified:
            continue

        workflow_sig = "_".join(
            _slugify(str(s.params.get("tool_name") or s.action)) for s in steps[:3]
        )
        trajectories.append(
            ActionTrajectory(
                trajectory_id=f"cog-{sid}",
                workflow_name=f"cognitive-{workflow_sig or 'workflow'}",
                steps=steps,
                inputs={},
                outputs={},
                verified=verified,
                provenance="live_execution",
                source_tier="system2_llm",
                session_id=sid,
                total_latency_ms=sum(s.latency_ms for s in steps),
                total_tokens=0,
                timestamp_utc=str(session_events[0].get("ts_utc") or _utc_now_iso()),
                metadata={"source": "cognitive_traces", "event_count": len(session_events)},
            )
        )

    return trajectories


def ingest_multi_source_traces(
    *,
    ghost_traces: Sequence[Any] | Any = (),
    cognitive_traces: Sequence[Any] | Path | str = (),
    trajectories: Sequence[ActionTrajectory] = (),
    outcome_labels: Mapping[str, OutcomeLabel] | Path | str | Sequence[Any] | None = None,
    require_verified: bool = True,
) -> list[ActionTrajectory]:
    """Unify GhostTraceV2, cognitive_traces, and direct ``ActionTrajectory`` lists."""
    labels = _normalize_outcome_labels(outcome_labels)
    unified: list[ActionTrajectory] = []

    if ghost_traces:
        unified.extend(
            ingest_ghost_trace_v2(
                ghost_traces,
                outcome_labels=labels,
                require_verified=require_verified,
            )
        )

    if cognitive_traces:
        if isinstance(cognitive_traces, (Path, str)):
            unified.extend(
                ingest_cognitive_traces(
                    cognitive_traces,
                    outcome_labels=labels,
                    require_verified=require_verified,
                )
            )
        elif isinstance(cognitive_traces, Sequence) and not isinstance(cognitive_traces, (bytes, bytearray)):
            if all(isinstance(x, (Path, str)) for x in cognitive_traces):
                for p in cognitive_traces:
                    unified.extend(
                        ingest_cognitive_traces(
                            p,
                            outcome_labels=labels,
                            require_verified=require_verified,
                        )
                    )
            else:
                unified.extend(
                    ingest_cognitive_traces(
                        cognitive_traces,  # type: ignore[arg-type]
                        outcome_labels=labels,
                        require_verified=require_verified,
                    )
                )

    for traj in trajectories:
        copy_traj = copy.deepcopy(traj)
        sid = copy_traj.session_id or copy_traj.trajectory_id
        label = labels.get(sid)
        if label is not None:
            if label.rolled_back or not label.verified or not label.succeeded:
                copy_traj.verified = False
        if require_verified and not copy_traj.is_verified_deterministic():
            continue
        unified.append(copy_traj)

    return unified
