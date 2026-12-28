"""Stigmergic Bus Bridge: LinUCB topology routing, F-gate FSM bypass, and pheromone blackboard."""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Literal, Mapping, Sequence
import uuid

from fractalpus import storage_io
from fractalpus.budget.ledger import InsufficientBudgetError
from fractalpus.pheromones import (
    PheromoneBlackboard,
    PheromoneEntry,
    PheromoneSignal,
    resolve_default_repo_id,
    sanitize_public_text,
)
from fractalpus.smartscripts._primitives import (
    CompiledFSMWorkflow,
    FSMExecutionResult,
    LeakageError,
    execute_fsm,
    try_compile_fsm_smartscript,
)
from fractalpus.topology_router import (
    LinUCBBandit,
    TopologyDecision,
    get_default_state_path,
    route_topology,
    update_bandit,
)

__all__ = [
    "BridgeLaunchResult",
    "CalibratedBenchmarkConfig",
    "CalibratedMegaMReport",
    "ChoreographyArtifact",
    "ChoreographyWakeEvent",
    "StigmergicBusBridge",
    "main",
    "run_calibrated_mega_m_benchmark",
]

_DEFAULT_FREEDOM_THRESHOLD = 0.35
_SAFE_RUN_ID_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_NOISY_STIGMERGY_CMD_NAMES: frozenset[str] = frozenset({
    "set-location",
    "write-host",
    "write-output",
    "get-childitem",
    "get-content",
    "get-filehash",
    "select-string",
    "git",
    "gh",
    "echo",
    "cd",
    "ls",
    "dir",
    "cat",
    "rg",
    "grep",
    "python",
    "python3",
    "pwsh",
    "powershell",
    "cmd",
    "fractalpus",
})


def _is_noisy_stigmergy_attract_key(key: str) -> bool:
    """Return True for low-signal generic shell/tool keys suppressed as attract pheromones."""
    if not key:
        return True
    if key.startswith("tool:"):
        return True
    if key.startswith("cmd:"):
        cmd_name = key[4:].strip().lower()
        return not cmd_name or cmd_name in _NOISY_STIGMERGY_CMD_NAMES
    return False


@dataclass(frozen=True)
class ChoreographyArtifact:
    """Verified JSON-serializable artifact shared across choreography lanes."""

    artifact_id: str
    run_id: str
    topic: str
    source_lane: str
    source_surface: str
    target_lanes: tuple[str, ...]
    payload: dict[str, Any]
    content_sha256: str
    verified: bool
    fencing_token: int
    created_at: float
    ttl_s: float | None = 300.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize this artifact to a JSON-compatible dictionary."""
        return {
            "artifact_id": self.artifact_id,
            "run_id": self.run_id,
            "topic": self.topic,
            "source_lane": self.source_lane,
            "source_surface": self.source_surface,
            "target_lanes": list(self.target_lanes),
            "payload": dict(self.payload),
            "content_sha256": self.content_sha256,
            "verified": bool(self.verified),
            "fencing_token": int(self.fencing_token),
            "created_at": float(self.created_at),
            "ttl_s": float(self.ttl_s) if self.ttl_s is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ChoreographyArtifact:
        """Reconstruct a ChoreographyArtifact from a serialized mapping."""
        raw_targets = data.get("target_lanes", ())
        if isinstance(raw_targets, (list, tuple, set, frozenset)):
            target_lanes = tuple(str(item) for item in raw_targets)
        else:
            target_lanes = ()
        raw_payload = data.get("payload", {})
        payload = dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
        ttl_raw = data.get("ttl_s", 300.0)
        ttl_s = float(ttl_raw) if ttl_raw is not None else None
        return cls(
            artifact_id=str(data["artifact_id"]),
            run_id=str(data["run_id"]),
            topic=str(data["topic"]),
            source_lane=str(data["source_lane"]),
            source_surface=str(data.get("source_surface", "browser_tab_group")),
            target_lanes=target_lanes,
            payload=payload,
            content_sha256=str(data["content_sha256"]),
            verified=bool(data.get("verified", True)),
            fencing_token=int(data.get("fencing_token", 0)),
            created_at=float(data["created_at"]),
            ttl_s=ttl_s,
        )


@dataclass(frozen=True)
class ChoreographyWakeEvent:
    """Zero-polling wake notification delivered to a subscribed choreography lane."""

    event_id: str
    run_id: str
    topic: str
    artifact: ChoreographyArtifact | None
    pheromone_kind: str
    target_lane: str
    reason: str
    woke_at: float
    llm_tokens_used: int = 0


def _validate_non_empty_public_str(value: str, field_name: str) -> str:
    """Ensure ``value`` is a non-empty string and passes strict leakage checks."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return sanitize_public_text(value.strip(), strict=True)


def _validate_choreography_payload(value: Any) -> Any:
    """Recursively validate keys/values via strict public text sanitization."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return sanitize_public_text(value, strict=True)
    if isinstance(value, Mapping):
        clean: dict[str, Any] = {}
        for k, v in value.items():
            key_str = k if isinstance(k, str) else str(k)
            safe_key = sanitize_public_text(key_str, strict=True)
            clean[safe_key] = _validate_choreography_payload(v)
        return clean
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_validate_choreography_payload(item) for item in value]
    return sanitize_public_text(str(value), strict=True)


def _safe_run_filename(run_id: str) -> str:
    """Sanitize ``run_id`` into a single path-safe filename stem."""
    cleaned = _SAFE_RUN_ID_CHARS_RE.sub("_", run_id)
    cleaned = cleaned.replace("..", "_").strip("._-")
    if not cleaned:
        digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:16]
        return f"run-{digest}"
    return cleaned


@dataclass
class BridgeLaunchResult:
    """Result of pre-launch routing, F-gate FSM check, and pheromone claim."""

    decision: TopologyDecision | None
    fsm_bypassed: bool
    fsm_result: FSMExecutionResult | None
    claim_key: str | None
    pheromone_signal: PheromoneSignal | None
    bandit_state_path: Path
    fallback_reason: str | None = None


def _resolve_bandit_path(ops_dir: Path, bandit_state_path: str | Path | None) -> Path:
    if bandit_state_path is not None:
        return Path(bandit_state_path)
    repo_root = ops_dir.parent if ops_dir.name == ".ops" else ops_dir
    return get_default_state_path(repo_root)


def _compute_reward(
    *,
    passed: bool,
    tokens_used: int,
    latency_s: float,
    token_budget: int = 100_000,
    latency_budget_s: float = 300.0,
) -> float:
    base = 1.0 if passed else -0.5
    tok_penalty = 0.25 * min(1.0, max(0.0, float(tokens_used)) / max(1, token_budget))
    lat_penalty = 0.15 * min(1.0, max(0.0, float(latency_s)) / max(1.0, latency_budget_s))
    return round(base - tok_penalty - lat_penalty, 6)


class StigmergicBusBridge:
    """Coordinates LinUCB routing, deterministic FSM bypass, and pheromone signals."""

    def __init__(
        self,
        ops_dir: str | Path,
        repo_id: str = "fractalpus",
        enabled: bool = True,
        use_jev: bool = True,
        telemetry_path: str | Path | None = None,
    ) -> None:
        self.ops_dir = Path(ops_dir)
        self.repo_id = repo_id or resolve_default_repo_id(
            self.ops_dir.parent if self.ops_dir.name == ".ops" else self.ops_dir
        )
        self.enabled = bool(enabled)
        self.use_jev = bool(use_jev)
        self.telemetry_path = Path(telemetry_path) if telemetry_path is not None else None
        self.blackboard = PheromoneBlackboard(self.ops_dir / "pheromones", repo_id=self.repo_id)
        self._choreo_lock = threading.RLock()
        self._choreo_cond = threading.Condition(self._choreo_lock)
        self._subscriptions: dict[str, dict[str, Any]] = {}
        self._lane_queues: dict[str, deque[ChoreographyWakeEvent]] = {}
        self._choreo_artifacts_dir = self.ops_dir / "choreography_artifacts"

    def _load_bandit_fail_open(self, state_path: Path) -> LinUCBBandit:
        try:
            return LinUCBBandit.load(state_path)
        except (OSError, TimeoutError, json.JSONDecodeError, ValueError):
            return LinUCBBandit()

    def _append_telemetry(self, event: dict[str, Any]) -> None:
        if self.telemetry_path is None:
            return
        try:
            storage_io.locked_append_jsonl(self.telemetry_path, event)
        except (OSError, TimeoutError) as exc:
            sys.stderr.write(f"[stigmergic_bus_bridge] telemetry write failed: {exc}\n")

    def pre_launch_route_and_claim(
        self,
        task_spec: Any,
        *,
        agent_id: str = "coordinator",
        task_key: str | None = None,
        traces: Sequence[Any] | None = None,
        fsm_workflow: CompiledFSMWorkflow | None = None,
        fsm_inputs: Mapping[str, Any] | None = None,
        tool_handlers: Mapping[str, Callable[[dict[str, Any]], Any]] | None = None,
        max_freedom: float = _DEFAULT_FREEDOM_THRESHOLD,
        bandit_state_path: str | Path | None = None,
        claim_ttl_s: float = 60.0,
    ) -> BridgeLaunchResult:
        """Route topology, attempt F-gate zero-token FSM bypass, and claim task.

        When ``use_jev=False``, Jev is disabled deterministically and
        ``fallback_reason`` is always ``None``.
        """
        state_path = _resolve_bandit_path(self.ops_dir, bandit_state_path)
        if not self.enabled:
            return BridgeLaunchResult(
                decision=None,
                fsm_bypassed=False,
                fsm_result=None,
                claim_key=None,
                pheromone_signal=None,
                bandit_state_path=state_path,
                fallback_reason=None,
            )

        bandit = self._load_bandit_fail_open(state_path)
        key = task_key or (
            str(task_spec.get("task_id") or task_spec.get("id") or "default_task")
            if isinstance(task_spec, Mapping)
            else "default_task"
        )

        fallback_reason: str | None = None
        if self.use_jev:
            try:
                decision = route_topology(task_spec, bandit_state=bandit, use_jev=True)
                fallback_reason = decision.fallback_reason
            except (InsufficientBudgetError, LeakageError):
                raise
            except Exception as exc:
                decision = route_topology(task_spec, bandit_state=bandit, use_jev=False)
                fallback_reason = f"jev_error:{type(exc).__name__}:{exc}"
            if fallback_reason is not None:
                self._append_telemetry(
                    {
                        "ts": time.time(),
                        "event": "jev_fallback",
                        "repo_id": self.repo_id,
                        "task_key": key,
                        "fallback_reason": fallback_reason,
                    }
                )
        else:
            decision = route_topology(task_spec, bandit_state=bandit, use_jev=False)
            fallback_reason = None

        pheromone_signal: PheromoneSignal | None = None
        try:
            pheromone_signal = self.blackboard.sense(key)
        except (InsufficientBudgetError, LeakageError):
            raise
        except (OSError, TimeoutError, json.JSONDecodeError):
            pheromone_signal = None

        fsm_bypassed = False
        fsm_result: FSMExecutionResult | None = None
        workflow = fsm_workflow
        if workflow is None and traces:
            try:
                workflow, _ = try_compile_fsm_smartscript(traces, max_freedom=max_freedom)
            except (InsufficientBudgetError, LeakageError):
                raise
            except (OSError, TimeoutError, json.JSONDecodeError):
                workflow = None

        if workflow is not None and tool_handlers is not None:
            try:
                fsm_result = execute_fsm(workflow, fsm_inputs or {}, tool_handlers)
                if fsm_result.success and not fsm_result.escalate_to_llm:
                    fsm_bypassed = True
            except (InsufficientBudgetError, LeakageError):
                raise
            except (OSError, TimeoutError, json.JSONDecodeError):
                fsm_result = None
                fsm_bypassed = False

        claim_key: str | None = None
        if not fsm_bypassed:
            try:
                claim_key = self.blackboard.claim_task(agent_id, [key], ttl_s=claim_ttl_s)
            except (InsufficientBudgetError, LeakageError):
                raise
            except (OSError, TimeoutError, json.JSONDecodeError):
                claim_key = None

        return BridgeLaunchResult(
            decision=decision,
            fsm_bypassed=fsm_bypassed,
            fsm_result=fsm_result,
            claim_key=claim_key,
            pheromone_signal=pheromone_signal,
            bandit_state_path=state_path,
            fallback_reason=fallback_reason,
        )

    def on_watch_tick(
        self,
        keys: Sequence[str],
        *,
        now: float | None = None,
    ) -> dict[str, PheromoneSignal]:
        """Sense pheromone state across watched keys on a watch tick."""
        signals: dict[str, PheromoneSignal] = {}
        if not self.enabled:
            return signals
        for key in keys:
            try:
                signals[key] = self.blackboard.sense(key, now=now)
            except (InsufficientBudgetError, LeakageError):
                raise
            except (OSError, TimeoutError, json.JSONDecodeError):
                continue
        return signals

    def sense_pre_invocation_context(
        self,
        keys: Sequence[str] | None = None,
        *,
        max_chars: int = 400,
        now: float | None = None,
        limit: int = 6,
    ) -> dict[str, Any]:
        """Sense decayed pheromones and render a compact ``[STIGMERGY]`` advisory block."""
        empty: dict[str, Any] = {
            "block": "",
            "repel_keys": [],
            "attract_keys": [],
            "signals": {},
        }
        if not self.enabled or max_chars <= 0 or limit <= 0:
            return empty
        try:
            # Over-fetch so noisy generic shell/tool attract keys on disk do not
            # crowd out high-signal file/organ/smartscript/lane or repel entries.
            fetch_limit = max(int(limit) * 8, 64)
            raw_signals = self.blackboard.summarize_signals(keys, now=now, limit=fetch_limit)
        except (InsufficientBudgetError, LeakageError):
            raise
        except (OSError, TimeoutError, json.JSONDecodeError, ValueError):
            return empty
        if not raw_signals:
            return empty
        repel_sigs = sorted(
            (s for s in raw_signals.values() if s.repel > 0.0 and s.repel >= s.attract),
            key=lambda s: (-s.repel, s.key),
        )
        attract_sigs = sorted(
            (
                s
                for s in raw_signals.values()
                if s.attract > 0.0
                and s.attract > s.repel
                and not _is_noisy_stigmergy_attract_key(s.key)
            ),
            key=lambda s: (-s.net_score, s.key),
        )
        repel_sigs = repel_sigs[:limit]
        attract_sigs = attract_sigs[: max(0, limit - len(repel_sigs))]
        signals = {s.key: s for s in (*repel_sigs, *attract_sigs)}
        if not signals:
            return empty
        lines: list[str] = ["[STIGMERGY]"]
        used = len(lines[0])
        for label, group in (("repel", repel_sigs), ("attract", attract_sigs)):
            for sig in group:
                val = sig.repel if label == "repel" else sig.net_score
                entry = sanitize_public_text(f"- {label}:{sig.key} ({val:.2f})")
                rem = max_chars - used - 1
                if rem <= 4:
                    break
                if len(entry) > rem:
                    entry = entry[: max(1, rem - 3)].rstrip() + "..."
                lines.append(entry)
                used += 1 + len(entry)
        block = "\n".join(lines) if len(lines) > 1 else ""
        return {
            "block": block,
            "repel_keys": [s.key for s in repel_sigs],
            "attract_keys": [s.key for s in attract_sigs],
            "signals": {
                k: {
                    "attract": round(s.attract, 4),
                    "repel": round(s.repel, 4),
                    "claim": round(s.claim, 4),
                    "net_score": round(s.net_score, 4),
                    "is_claimed": bool(s.is_claimed),
                }
                for k, s in signals.items()
            },
        }

    def record_post_tool_feedback(
        self,
        key: str,
        *,
        succeeded: bool,
        agent_id: str = "hook",
        reason: str = "",
        strength: float = 0.5,
        ttl_s: float | None = 3600.0,
        decay: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Reinforce attract/repel pheromone and decay expired entries after tool execution."""
        if not self.enabled:
            return {"ok": False, "skipped": "disabled"}
        safe_key = _validate_non_empty_public_str(key, "key")
        kind = "attract" if succeeded else "repel"
        safe_reason = reason or ("tool_ok" if succeeded else "tool_failed")
        try:
            pruned = self.blackboard.decay_and_prune(now=now) if decay else 0
            self.blackboard.reinforce(
                safe_key,
                float(strength),
                kind=kind,
                agent_id=agent_id,
                reason=safe_reason,
                ttl_s=ttl_s,
                now=now,
            )
            sig = self.blackboard.sense(safe_key, now=now)
        except (InsufficientBudgetError, LeakageError):
            raise
        except (OSError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
            return {"ok": False, "key": safe_key, "error": type(exc).__name__}
        return {
            "ok": True,
            "key": safe_key,
            "kind": kind,
            "attract": round(sig.attract, 4),
            "repel": round(sig.repel, 4),
            "net_score": round(sig.net_score, 4),
            "pruned_count": pruned,
        }

    def post_retire_settle(
        self,
        task_spec: Any,
        chosen_arm: str,
        *,
        passed: bool,
        tokens_used: int = 0,
        latency_s: float = 0.0,
        agent_id: str = "coordinator",
        task_key: str | None = None,
        claim_key: str | None = None,
        bandit_state_path: str | Path | None = None,
    ) -> float:
        """Settle outcome into LinUCBBandit, update pheromones, and log telemetry."""
        reward = _compute_reward(passed=passed, tokens_used=tokens_used, latency_s=latency_s)
        if not self.enabled:
            return reward

        state_path = _resolve_bandit_path(self.ops_dir, bandit_state_path)
        bandit = self._load_bandit_fail_open(state_path)
        try:
            update_bandit(bandit, task_spec, chosen_arm, reward, state_path=state_path)
        except (InsufficientBudgetError, LeakageError):
            raise
        except (OSError, TimeoutError, json.JSONDecodeError, ValueError):
            pass

        key = task_key or claim_key or (
            str(task_spec.get("task_id") or task_spec.get("id") or "default_task")
            if isinstance(task_spec, Mapping)
            else "default_task"
        )

        try:
            if passed:
                self.blackboard.deposit(key, 1.0, kind="attract", agent_id=agent_id, reason="passed")
            else:
                self.blackboard.deposit_repulsion(key, 1.0, agent_id=agent_id, reason="failed")
            if claim_key is not None:
                self.blackboard.release_claim(agent_id, claim_key)
        except (InsufficientBudgetError, LeakageError):
            raise
        except (OSError, TimeoutError, json.JSONDecodeError):
            pass

        self._append_telemetry(
            {
                "ts": time.time(),
                "repo_id": self.repo_id,
                "task_key": key,
                "chosen_arm": chosen_arm,
                "passed": passed,
                "tokens_used": tokens_used,
                "latency_s": latency_s,
                "reward": reward,
            }
        )
        return reward

    def _choreo_artifact_path(self, safe_run_id: str) -> Path:
        base_dir = self._choreo_artifacts_dir.resolve()
        candidate = (base_dir / f"{_safe_run_filename(safe_run_id)}.jsonl").resolve()
        if candidate.parent != base_dir:
            raise ValueError(f"Invalid choreography run_id path: {safe_run_id!r}")
        return candidate

    def _dispatch_choreography_event(
        self,
        *,
        safe_run_id: str,
        safe_topic: str,
        safe_source_lane: str,
        explicit_targets: tuple[str, ...],
        artifact: ChoreographyArtifact | None,
        pheromone_kind: str,
        reason: str,
    ) -> None:
        woke_ts = time.time()
        callbacks_to_invoke: list[
            tuple[str, Callable[[ChoreographyWakeEvent], None], ChoreographyWakeEvent]
        ] = []
        with self._choreo_cond:
            matched_lanes: dict[str, None] = {lane: None for lane in explicit_targets}
            explicit_set = set(explicit_targets)
            matching_subs: list[tuple[str, dict[str, Any]]] = []
            for sub_id, sub in self._subscriptions.items():
                sub_run_id = sub["run_id"]
                if sub_run_id is not None and sub_run_id != safe_run_id:
                    continue
                sub_topics = sub["topics"]
                if safe_topic not in sub_topics and "*" not in sub_topics:
                    continue
                sub_lane = sub["lane_id"]
                if sub_lane == safe_source_lane and sub_lane not in explicit_set:
                    continue
                matched_lanes[sub_lane] = None
                matching_subs.append((sub_id, sub))

            events_by_lane: dict[str, ChoreographyWakeEvent] = {}
            for lane in matched_lanes:
                wake_event = ChoreographyWakeEvent(
                    event_id=f"wake-{uuid.uuid4().hex[:12]}",
                    run_id=safe_run_id,
                    topic=safe_topic,
                    artifact=artifact,
                    pheromone_kind=pheromone_kind,
                    target_lane=lane,
                    reason=reason,
                    woke_at=woke_ts,
                    llm_tokens_used=0,
                )
                events_by_lane[lane] = wake_event
                self._lane_queues.setdefault(lane, deque()).append(wake_event)

            for sub_id, sub in matching_subs:
                cb = sub["callback"]
                if cb is not None:
                    callbacks_to_invoke.append((sub_id, cb, events_by_lane[sub["lane_id"]]))

            self._choreo_cond.notify_all()

        for sub_id, cb, wake_event in callbacks_to_invoke:
            try:
                cb(wake_event)
            except Exception as exc:
                self._append_telemetry(
                    {
                        "ts": time.time(),
                        "event": "choreography_callback_error",
                        "repo_id": self.repo_id,
                        "run_id": safe_run_id,
                        "topic": safe_topic,
                        "subscription_id": sub_id,
                        "target_lane": wake_event.target_lane,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    }
                )

    def subscribe_lane(
        self,
        lane_id: str,
        topics: Sequence[str],
        *,
        callback: Callable[[ChoreographyWakeEvent], None] | None = None,
        run_id: str | None = None,
    ) -> str:
        """Subscribe ``lane_id`` to exact topics or wildcard ``'*'``."""
        safe_lane_id = _validate_non_empty_public_str(lane_id, "lane_id")
        if not topics:
            raise ValueError("topics must contain at least one topic")
        safe_topics = frozenset(
            _validate_non_empty_public_str(topic, "topic") for topic in topics
        )
        safe_run_id = (
            _validate_non_empty_public_str(run_id, "run_id") if run_id is not None else None
        )
        sub_id = f"sub-{uuid.uuid4().hex[:12]}"
        with self._choreo_cond:
            self._subscriptions[sub_id] = {
                "lane_id": safe_lane_id,
                "topics": safe_topics,
                "callback": callback,
                "run_id": safe_run_id,
            }
            self._lane_queues.setdefault(safe_lane_id, deque())
        return sub_id

    def unsubscribe_lane(self, subscription_id: str) -> bool:
        """Remove a lane subscription; return True if it existed."""
        with self._choreo_cond:
            return self._subscriptions.pop(subscription_id, None) is not None

    def publish_choreography_artifact(
        self,
        run_id: str,
        topic: str,
        payload: Mapping[str, Any],
        *,
        source_lane: str,
        source_surface: str = "browser_tab_group",
        target_lanes: Sequence[str] = (),
        verified: bool = True,
        fencing_token: int = 0,
        strength: float = 1.0,
        ttl_s: float | None = 300.0,
    ) -> ChoreographyArtifact:
        """Validate, persist, deposit pheromone, and notify subscribed lanes."""
        safe_run_id = _validate_non_empty_public_str(run_id, "run_id")
        safe_topic = _validate_non_empty_public_str(topic, "topic")
        safe_source_lane = _validate_non_empty_public_str(source_lane, "source_lane")
        safe_source_surface = _validate_non_empty_public_str(source_surface, "source_surface")
        safe_targets = tuple(
            dict.fromkeys(
                _validate_non_empty_public_str(lane, "target_lane") for lane in target_lanes
            )
        )
        if not isinstance(payload, Mapping):
            raise TypeError(f"payload must be a Mapping, got {type(payload).__name__}")
        clean_payload = _validate_choreography_payload(payload)
        canonical_bytes = json.dumps(
            clean_payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        content_sha256 = hashlib.sha256(canonical_bytes).hexdigest()
        artifact = ChoreographyArtifact(
            artifact_id=f"art-{uuid.uuid4().hex[:12]}",
            run_id=safe_run_id,
            topic=safe_topic,
            source_lane=safe_source_lane,
            source_surface=safe_source_surface,
            target_lanes=safe_targets,
            payload=clean_payload,
            content_sha256=content_sha256,
            verified=bool(verified),
            fencing_token=int(fencing_token),
            created_at=time.time(),
            ttl_s=float(ttl_s) if ttl_s is not None else None,
        )

        artifact_path = self._choreo_artifact_path(safe_run_id)
        try:
            storage_io.locked_append_jsonl(artifact_path, artifact.to_dict())
        except (InsufficientBudgetError, LeakageError):
            raise
        except (OSError, TimeoutError) as exc:
            sys.stderr.write(f"[stigmergic_bus_bridge] artifact persist failed: {exc}\n")

        try:
            self.blackboard.deposit(
                f"choreo:{safe_run_id}:{safe_topic}",
                float(strength),
                kind="attract",
                agent_id=safe_source_lane,
                reason=f"artifact:{artifact.artifact_id}",
                ttl_s=ttl_s,
            )
        except (InsufficientBudgetError, LeakageError):
            raise
        except (OSError, TimeoutError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"[stigmergic_bus_bridge] attract pheromone failed: {exc}\n")

        self._dispatch_choreography_event(
            safe_run_id=safe_run_id,
            safe_topic=safe_topic,
            safe_source_lane=safe_source_lane,
            explicit_targets=safe_targets,
            artifact=artifact,
            pheromone_kind="attract",
            reason=f"artifact:{artifact.artifact_id}",
        )

        self._append_telemetry(
            {
                "ts": time.time(),
                "event": "choreography_artifact_published",
                "repo_id": self.repo_id,
                "run_id": safe_run_id,
                "topic": safe_topic,
                "artifact_id": artifact.artifact_id,
                "source_lane": safe_source_lane,
                "source_surface": safe_source_surface,
                "target_lanes": list(safe_targets),
                "content_sha256": content_sha256,
                "verified": artifact.verified,
                "fencing_token": artifact.fencing_token,
            }
        )
        return artifact

    def wait_for_lane_wakeup(
        self,
        lane_id: str,
        *,
        topic: str | None = None,
        run_id: str | None = None,
        timeout_s: float = 5.0,
    ) -> ChoreographyWakeEvent | None:
        """Block on a condition variable until a matching wake event arrives or times out."""
        safe_lane_id = _validate_non_empty_public_str(lane_id, "lane_id")
        safe_topic = (
            _validate_non_empty_public_str(topic, "topic") if topic is not None else None
        )
        safe_run_id = (
            _validate_non_empty_public_str(run_id, "run_id") if run_id is not None else None
        )
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._choreo_cond:
            queue = self._lane_queues.setdefault(safe_lane_id, deque())
            while True:
                for idx, event in enumerate(queue):
                    if safe_topic is not None and event.topic != safe_topic:
                        continue
                    if safe_run_id is not None and event.run_id != safe_run_id:
                        continue
                    del queue[idx]
                    return event
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return None
                self._choreo_cond.wait(timeout=remaining)

    def deposit_choreography_hazard(
        self,
        run_id: str,
        topic: str,
        *,
        source_lane: str,
        reason: str,
        strength: float = 1.0,
        target_lanes: Sequence[str] = (),
        requires_human_handoff: bool = False,
    ) -> PheromoneEntry:
        """Deposit a repel pheromone and notify matching lanes without polling."""
        safe_run_id = _validate_non_empty_public_str(run_id, "run_id")
        safe_topic = _validate_non_empty_public_str(topic, "topic")
        safe_source_lane = _validate_non_empty_public_str(source_lane, "source_lane")
        safe_reason = _validate_non_empty_public_str(reason, "reason")
        safe_targets = tuple(
            dict.fromkeys(
                _validate_non_empty_public_str(lane, "target_lane") for lane in target_lanes
            )
        )
        effective_reason = (
            f"[HUMAN_HANDOFF] {safe_reason}" if requires_human_handoff else safe_reason
        )
        entry = self.blackboard.deposit_repulsion(
            f"choreo:{safe_run_id}:{safe_topic}",
            float(strength),
            reason=effective_reason,
            agent_id=safe_source_lane,
        )
        self._dispatch_choreography_event(
            safe_run_id=safe_run_id,
            safe_topic=safe_topic,
            safe_source_lane=safe_source_lane,
            explicit_targets=safe_targets,
            artifact=None,
            pheromone_kind="repel",
            reason=effective_reason,
        )
        self._append_telemetry(
            {
                "ts": time.time(),
                "event": "choreography_hazard_deposited",
                "repo_id": self.repo_id,
                "run_id": safe_run_id,
                "topic": safe_topic,
                "source_lane": safe_source_lane,
                "reason": effective_reason,
                "strength": float(strength),
                "target_lanes": list(safe_targets),
                "requires_human_handoff": bool(requires_human_handoff),
            }
        )
        return entry

    def list_choreography_artifacts(
        self,
        run_id: str,
        *,
        topic: str | None = None,
        verified_only: bool = False,
    ) -> list[ChoreographyArtifact]:
        """Read persisted choreography artifacts for ``run_id`` with optional filters."""
        safe_run_id = _validate_non_empty_public_str(run_id, "run_id")
        safe_topic = (
            _validate_non_empty_public_str(topic, "topic") if topic is not None else None
        )
        artifact_path = self._choreo_artifact_path(safe_run_id)
        try:
            records = storage_io.locked_read_jsonl(artifact_path)
        except (InsufficientBudgetError, LeakageError):
            raise
        except (OSError, TimeoutError):
            return []
        artifacts: list[ChoreographyArtifact] = []
        for rec in records:
            try:
                art = ChoreographyArtifact.from_dict(rec)
            except (KeyError, TypeError, ValueError):
                continue
            if safe_topic is not None and art.topic != safe_topic:
                continue
            if verified_only and not art.verified:
                continue
            artifacts.append(art)
        return artifacts

    def create_swarm_choreographer(
        self,
        pool_scheduler: Any,
        element_store: Any,
        *,
        max_workers: int | None = None,
        isolate_lane_failures: bool = True,
    ) -> Any:
        """Instantiate a live SwarmChoreographer wired to this bridge."""
        from fractalpus.cul.swarm_choreographer import SwarmChoreographer

        return SwarmChoreographer(
            pool_scheduler=pool_scheduler,
            element_store=element_store,
            bus_bridge=self,
            max_workers=max_workers,
            isolate_lane_failures=isolate_lane_failures,
        )


def _run_self_test() -> int:
    """Run deterministic self-tests for StigmergicBusBridge."""
    with tempfile.TemporaryDirectory() as tmp:
        ops_dir = Path(tmp) / ".ops"
        telemetry = ops_dir / "telemetry.jsonl"
        bridge = StigmergicBusBridge(ops_dir, repo_id="test_repo", telemetry_path=telemetry)

        # 1. Routing + claim + settle roundtrip
        task = {
            "task_id": "t1",
            "nodes": ["a", "b", "c"],
            "edges": [["a", "b"], ["a", "c"]],
            "file_count": 3,
        }
        res = bridge.pre_launch_route_and_claim(task, agent_id="worker-1", task_key="task_alpha")
        assert res.decision is not None
        assert res.claim_key == "task_alpha"
        assert not res.fsm_bypassed
        assert res.fallback_reason is None or isinstance(res.fallback_reason, str)

        watched = bridge.on_watch_tick(["task_alpha"])
        assert "task_alpha" in watched
        assert watched["task_alpha"].is_claimed

        reward = bridge.post_retire_settle(
            task,
            res.decision.arm_id,
            passed=True,
            tokens_used=1500,
            latency_s=2.5,
            agent_id="worker-1",
            task_key="task_alpha",
            claim_key=res.claim_key,
        )
        assert reward > 0.0
        assert res.bandit_state_path.is_file()
        assert telemetry.is_file()

        # 2. FSM bypass (F <= 0.35)
        traces = [
            {
                "workflow_name": "lint_check",
                "steps": [
                    {"action": "lint", "params": {"target": "{target}"}},
                ],
            },
            {
                "workflow_name": "lint_check",
                "steps": [
                    {"action": "lint", "params": {"target": "{target}"}},
                ],
            },
        ]
        bypass_res = bridge.pre_launch_route_and_claim(
            task,
            task_key="task_fsm",
            traces=traces,
            fsm_inputs={"target": "main.py"},
            tool_handlers={"lint": lambda params: {"ok": True, "target": params["target"]}},
        )
        assert bypass_res.fsm_bypassed is True
        assert bypass_res.fsm_result is not None
        assert bypass_res.fsm_result.tokens_used == 0

        # 3. Fail-open on corrupt bandit state JSON
        res.bandit_state_path.write_text("{corrupt json", encoding="utf-8")
        fail_open_res = bridge.pre_launch_route_and_claim(task, task_key="task_corrupt")
        assert fail_open_res.decision is not None

        # 4. Fail-closed on LeakageError
        try:
            bridge.pre_launch_route_and_claim(task, task_key="sk" + "-secret-1234567890abcdef")
            raise AssertionError("Expected LeakageError")
        except LeakageError:
            pass

        # 5. Fail-closed on InsufficientBudgetError
        orig_sense = bridge.blackboard.sense

        def _budget_boom(*_args: Any, **_kwargs: Any) -> Any:
            raise InsufficientBudgetError("budget exhausted")

        bridge.blackboard.sense = _budget_boom  # type: ignore[method-assign]
        try:
            bridge.pre_launch_route_and_claim(task, task_key="task_budget")
            raise AssertionError("Expected InsufficientBudgetError")
        except InsufficientBudgetError:
            pass
        finally:
            bridge.blackboard.sense = orig_sense  # type: ignore[method-assign]

        # 6. Choreography artifact bus (subscribe, zero-polling wakeup, list, hazard, unsubscribe, leakage)
        callback_events: list[ChoreographyWakeEvent] = []
        sub_ide = bridge.subscribe_lane(
            "ide_lane",
            ["research_ready"],
            callback=lambda ev: callback_events.append(ev),
            run_id="run-selftest-1",
        )
        sub_wild = bridge.subscribe_lane(
            "audit_lane",
            ["*"],
            callback=lambda _ev: (_ for _ in ()).throw(RuntimeError("listener boom")),
        )
        received: list[ChoreographyWakeEvent | None] = []

        def _waiter() -> None:
            received.append(
                bridge.wait_for_lane_wakeup(
                    "ide_lane",
                    topic="research_ready",
                    run_id="run-selftest-1",
                    timeout_s=2.0,
                )
            )

        wait_thread = threading.Thread(target=_waiter)
        wait_thread.start()
        time.sleep(0.02)

        published = bridge.publish_choreography_artifact(
            "run-selftest-1",
            "research_ready",
            {"summary": "verified", "items": [1, 2, 3]},
            source_lane="browser_lane",
            source_surface="browser_tab_group",
            fencing_token=7,
            ttl_s=120.0,
        )
        wait_thread.join(timeout=2.0)
        assert not wait_thread.is_alive()
        assert len(received) == 1 and received[0] is not None
        assert received[0].pheromone_kind == "attract"
        assert received[0].llm_tokens_used == 0
        assert received[0].artifact is not None
        assert received[0].artifact.content_sha256 == published.content_sha256
        assert len(callback_events) == 1

        # Verify persistence and filters
        bridge.publish_choreography_artifact(
            "run-selftest-1",
            "draft_note",
            {"note": "unverified"},
            source_lane="browser_lane",
            verified=False,
        )
        all_arts = bridge.list_choreography_artifacts("run-selftest-1")
        assert len(all_arts) == 2
        verified_arts = bridge.list_choreography_artifacts(
            "run-selftest-1", topic="research_ready", verified_only=True
        )
        assert len(verified_arts) == 1
        assert verified_arts[0].artifact_id == published.artifact_id

        # Non-matching event ordering preserved during filtered wakeup
        hazard_entry = bridge.deposit_choreography_hazard(
            "run-selftest-1",
            "research_ready",
            source_lane="ide_lane",
            reason="dialog blocked",
            strength=1.5,
            target_lanes=("browser_lane",),
            requires_human_handoff=True,
        )
        assert hazard_entry.kind == "repel"
        assert "[HUMAN_HANDOFF]" in hazard_entry.reason
        hz_ev = bridge.wait_for_lane_wakeup(
            "browser_lane", topic="research_ready", run_id="run-selftest-1", timeout_s=1.0
        )
        assert hz_ev is not None and hz_ev.pheromone_kind == "repel" and hz_ev.artifact is None
        assert bridge.wait_for_lane_wakeup("browser_lane", timeout_s=0.02) is None

        # Unsubscribe
        assert bridge.unsubscribe_lane(sub_ide) is True
        assert bridge.unsubscribe_lane(sub_ide) is False
        assert bridge.unsubscribe_lane(sub_wild) is True

        # Fail-closed leakage checks for secret token and machine-local user path
        synth_secret = "sk" + "-secret-1234567890abcdef"
        synth_win_path = "C:" + "\\Users\\" + "sample_user\\secret.txt"
        try:
            bridge.publish_choreography_artifact(
                "run-selftest-leak",
                "bad",
                {"token": synth_secret},
                source_lane="browser_lane",
            )
            raise AssertionError("Expected LeakageError for secret in payload")
        except LeakageError:
            pass
        try:
            bridge.publish_choreography_artifact(
                "run-selftest-leak",
                "bad",
                {"nested": [synth_win_path]},
                source_lane="browser_lane",
            )
            raise AssertionError("Expected LeakageError for local path in payload")
        except LeakageError:
            pass
        try:
            bridge.subscribe_lane(synth_win_path, ["topic_a"])
            raise AssertionError("Expected LeakageError for local path in lane_id")
        except LeakageError:
            pass

    return 0


@dataclass(frozen=True)
class CalibratedBenchmarkConfig:
    """Configuration for the calibrated non-ceiling Mega-Epic M benchmark."""

    n_tasks: int = 40
    seed: int = 42
    target_band: tuple[float, float] = (0.30, 0.65)
    mode: Literal["deterministic_calibrated", "live_model"] = "deterministic_calibrated"
    model_slug: str = "gemini-helium-low"


@dataclass(frozen=True)
class CalibratedMegaMReport:
    """Paired accuracy and cost report for the calibrated Mega-Epic M benchmark."""

    mode: str
    honesty_label: Literal["unit_verified", "live_verified"]
    n_tasks: int
    baseline_solve_rate: float
    stigmergic_solve_rate: float
    calibration_in_band: bool
    baseline_mean_cost: float
    stigmergic_mean_cost: float
    cost_reduction: float
    cost_p_value: float
    mcnemar_accuracy_p: float
    accuracy_preserved: bool
    verdict: Literal[
        "LIVE_VERIFIED",
        "MEASURED_BENEFIT",
        "INCONCLUSIVE_CALIBRATION_OUT_OF_BAND",
        "REJECTED",
    ]
    trace_jit_hits: int
    profiler_budget_blocks: int


def _exact_mcnemar_p(b: int, c: int) -> float:
    """Exact two-sided binomial McNemar p-value on discordant pairs (b, c)."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) * (0.5**n) for i in range(k + 1))
    return min(1.0, 2.0 * tail)


def _paired_cost_p_value(baseline_costs: Sequence[float], stigmergic_costs: Sequence[float]) -> float:
    """Two-sided paired test p-value for cost differences (scipy if available, else normal approx)."""
    n = len(baseline_costs)
    if n < 2:
        return 1.0
    diffs = [b - s for b, s in zip(baseline_costs, stigmergic_costs)]
    mean_d = sum(diffs) / n
    var_d = sum((d - mean_d) ** 2 for d in diffs) / (n - 1)
    if var_d <= 0.0:
        return 0.0 if mean_d != 0.0 else 1.0
    se = math.sqrt(var_d / n)
    t_stat = abs(mean_d) / se
    try:
        from scipy import stats  # type: ignore[import-not-found]

        return float(stats.t.sf(t_stat, df=n - 1) * 2.0)
    except Exception:
        return math.erfc(t_stat / math.sqrt(2.0))


def _try_live_model_step(model_slug: str, prompt: str) -> tuple[bool, int]:
    """Attempt a real model call; return (succeeded, tokens_used). Never fakes live_verified."""
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        return False, 0
    try:
        from google import genai  # type: ignore[import-not-found]

        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(model=model_slug, contents=prompt)
        text = getattr(resp, "text", "") or ""
        usage = getattr(resp, "usage_metadata", None)
        tokens = int(getattr(usage, "total_token_count", 0) or max(1, len(text.split())))
        return bool(text), tokens
    except Exception:
        return False, 0


def run_calibrated_mega_m_benchmark(
    config: CalibratedBenchmarkConfig | None = None,
) -> CalibratedMegaMReport:
    """Run paired calibrated non-ceiling benchmark of StigmergicBusBridge + TraceJIT + CognitiveProfiler."""
    from fractalpus.cognitive_profiler import (
        BindingClassification,
        CognitiveTraceLedger,
        CognitiveTraceRecord,
        SpendBudgetGate,
    )
    from fractalpus.smartscripts._primitives import GuardedTrace, IRTGuard, ReadSetMemoGraph, TraceStep

    cfg = config or CalibratedBenchmarkConfig()
    rng = random.Random(cfg.seed)
    n_tasks = max(1, int(cfg.n_tasks))
    is_live_mode = cfg.mode == "live_model"
    live_all_ok = is_live_mode

    baseline_solved: list[bool] = []
    stigmergic_solved: list[bool] = []
    baseline_costs: list[float] = []
    stigmergic_costs: list[float] = []
    trace_jit_hits = 0
    profiler_budget_blocks = 0

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        bridge = StigmergicBusBridge(ops_dir=tmp_path / ".ops", repo_id="mega_m")
        ledger = CognitiveTraceLedger(tmp_path / ".ops" / "cognitive_traces.jsonl")
        memo = ReadSetMemoGraph()

        memo.set_input("policy_version", "v1")
        memo.define_node("shared_plan", ("policy_version",), lambda inp: f"plan:{inp['policy_version']}")

        guarded_trace = GuardedTrace(
            "invariant_check_1",
            steps=(
                TraceStep(
                    name="check_policy",
                    guards=(
                        IRTGuard(
                            name="policy_v1",
                            predicate=lambda state: state.get("policy_version") == "v1",
                            expected_description="state['policy_version'] == 'v1'",
                        ),
                    ),
                    action=lambda state: {**state, "checked": True},
                ),
            ),
        )

        fsm_traces = [
            {
                "steps": [
                    {"action": "solve_step", "args": {"stage": 1}},
                    {"action": "verify_step", "args": {"stage": 2}},
                ]
            }
            for _ in range(3)
        ]
        fsm, _ = try_compile_fsm_smartscript(fsm_traces)

        budget_tokens = 580

        for idx in range(n_tasks):
            difficulty = rng.random()

            # --- Baseline arm: 5-step budgeted solver without FSM/memo/JIT/gate ---
            if is_live_mode:
                ok_p, tok_p = _try_live_model_step(
                    cfg.model_slug, f"Task {idx}: plan step (difficulty={difficulty:.2f}). Reply concisely."
                )
                ok_d, tok_d = _try_live_model_step(
                    cfg.model_slug, f"Task {idx}: solve step (difficulty={difficulty:.2f}). Reply concisely."
                )
                if not (ok_p and ok_d):
                    live_all_ok = False
                base_step_costs = [tok_p, 85, 85, tok_d, 70]
            else:
                plan_cost = 120 + int(round(difficulty * 80))
                dyn_cost = 110 + int(round(difficulty * 140))
                base_step_costs = [plan_cost, 85, 85, dyn_cost, 70]

            base_cost = float(sum(base_step_costs))
            base_ok = (base_cost <= budget_tokens) and (live_all_ok if is_live_mode else True)
            baseline_solved.append(base_ok)
            baseline_costs.append(base_cost)

            # --- Stigmergic arm: Bridge + ReadSetMemoGraph + GuardedTrace + SpendBudgetGate ---
            freedom = 0.20 if (idx % 2 == 0) else 0.45
            launch = bridge.pre_launch_route_and_claim(
                {"task_id": f"mega_m_{idx}", "difficulty": difficulty},
                task_key=f"mega_m_{idx}",
                fsm_workflow=fsm,
                fsm_inputs={"idx": idx},
                tool_handlers={
                    "solve_step": lambda inp: {"ok": True, "idx": inp.get("idx")},
                    "verify_step": lambda inp: {"ok": True, "idx": inp.get("idx")},
                },
                max_freedom=0.35 if freedom <= 0.35 else 0.10,
                bandit_state_path=tmp_path / "bandit.json",
            )

            # 1. Plan step via ReadSetMemoGraph
            hits_before = memo.total_cache_hits
            _ = memo.get("shared_plan")
            memo_hit = memo.total_cache_hits > hits_before
            stig_plan_cost = 0 if memo_hit else base_step_costs[0]

            # 2. Invariant check 1 via GuardedTrace (with real SNAP bailout on idx % 5 == 0)
            trace_state = {"policy_version": "v2" if (idx % 5 == 0) else "v1"}
            trace_res = guarded_trace.execute(
                trace_state,
                fallback_t4=lambda bailout: {**bailout.snapshot_state, "checked": True, "t4": True},
                fallback_tokens=85,
            )
            stig_inv1_cost = trace_res.tokens_used

            # 3. Invariant check 2 & Verify step via FSM bypass
            stig_inv2_cost = 0 if launch.fsm_bypassed else base_step_costs[2]
            stig_verify_cost = 0 if launch.fsm_bypassed else base_step_costs[4]

            # 4. Dynamic step gated by SpendBudgetGate
            gate = SpendBudgetGate(max_microdollars=budget_tokens, max_tokens=budget_tokens)
            pre_spent = stig_plan_cost + stig_inv1_cost + stig_inv2_cost + stig_verify_cost
            if pre_spent > 0:
                gate.check_preflight(pre_spent, pre_spent)
            dyn_est = base_step_costs[3]
            decision = gate.check_preflight(dyn_est, dyn_est)
            budget_blocked = not decision.allowed
            if budget_blocked:
                profiler_budget_blocks += 1
                stig_dyn_cost = 0
            elif is_live_mode:
                ok_sd, tok_sd = _try_live_model_step(
                    cfg.model_slug, f"Task {idx}: stigmergic solve (difficulty={difficulty:.2f}). Reply concisely."
                )
                if not ok_sd:
                    live_all_ok = False
                stig_dyn_cost = tok_sd
            else:
                stig_dyn_cost = dyn_est

            stig_cost = float(stig_plan_cost + stig_inv1_cost + stig_inv2_cost + stig_dyn_cost + stig_verify_cost)
            stig_ok = (not budget_blocked) and (stig_cost <= budget_tokens) and (live_all_ok if is_live_mode else True)

            stigmergic_solved.append(stig_ok)
            stigmergic_costs.append(stig_cost)

            ledger.record_safely(
                CognitiveTraceRecord(
                    trace_signature_hash=guarded_trace.trace_signature_hash,
                    tier="T1" if launch.fsm_bypassed else "T3",
                    perception_input_hash=f"task_{idx}",
                    perception_diff_bytes=0 if memo_hit else 64,
                    read_set_keys=("policy_version",),
                    binding_classification=BindingClassification(
                        constants=["policy_version"],
                        inputs=["difficulty"],
                        transforms=["fsm_bypass" if launch.fsm_bypassed else "guarded_trace"],
                        residual_llm_slots=0 if launch.fsm_bypassed else 1,
                    ),
                    guard_result=trace_res.guard_result,
                    bailout_reason=trace_res.bailout.guard_name if trace_res.bailout else None,
                    tokens_in=int(stig_cost),
                    tokens_out=0,
                    wall_clock_ms=trace_res.wall_clock_ms,
                    outcome_verified=stig_ok,
                )
            )

        trace_jit_hits = memo.total_cache_hits

    honesty_label: Literal["unit_verified", "live_verified"] = (
        "live_verified" if (is_live_mode and live_all_ok) else "unit_verified"
    )

    baseline_solve_rate = sum(baseline_solved) / n_tasks
    stigmergic_solve_rate = sum(stigmergic_solved) / n_tasks
    calibration_in_band = cfg.target_band[0] <= baseline_solve_rate <= cfg.target_band[1]

    baseline_mean_cost = sum(baseline_costs) / n_tasks
    stigmergic_mean_cost = sum(stigmergic_costs) / n_tasks
    cost_reduction = (
        (baseline_mean_cost - stigmergic_mean_cost) / baseline_mean_cost
        if baseline_mean_cost > 0.0
        else 0.0
    )
    cost_p_value = _paired_cost_p_value(baseline_costs, stigmergic_costs)

    b_disc = sum(1 for b_ok, s_ok in zip(baseline_solved, stigmergic_solved) if b_ok and not s_ok)
    c_disc = sum(1 for b_ok, s_ok in zip(baseline_solved, stigmergic_solved) if not b_ok and s_ok)
    mcnemar_accuracy_p = _exact_mcnemar_p(b_disc, c_disc)
    accuracy_preserved = (stigmergic_solve_rate >= baseline_solve_rate) and (b_disc <= c_disc)

    if is_live_mode and not live_all_ok:
        verdict: Literal[
            "LIVE_VERIFIED",
            "MEASURED_BENEFIT",
            "INCONCLUSIVE_CALIBRATION_OUT_OF_BAND",
            "REJECTED",
        ] = "REJECTED"
    elif not calibration_in_band:
        verdict = "INCONCLUSIVE_CALIBRATION_OUT_OF_BAND"
    elif (
        is_live_mode
        and honesty_label == "live_verified"
        and accuracy_preserved
        and cost_reduction > 0.0
        and cost_p_value < 0.05
    ):
        verdict = "LIVE_VERIFIED"
    elif accuracy_preserved and cost_reduction > 0.0 and cost_p_value < 0.05:
        verdict = "MEASURED_BENEFIT"
    else:
        verdict = "REJECTED"

    return CalibratedMegaMReport(
        mode=cfg.mode,
        honesty_label=honesty_label,
        n_tasks=n_tasks,
        baseline_solve_rate=round(baseline_solve_rate, 6),
        stigmergic_solve_rate=round(stigmergic_solve_rate, 6),
        calibration_in_band=calibration_in_band,
        baseline_mean_cost=round(baseline_mean_cost, 6),
        stigmergic_mean_cost=round(stigmergic_mean_cost, 6),
        cost_reduction=round(cost_reduction, 6),
        cost_p_value=cost_p_value,
        mcnemar_accuracy_p=mcnemar_accuracy_p,
        accuracy_preserved=accuracy_preserved,
        verdict=verdict,
        trace_jit_hits=trace_jit_hits,
        profiler_budget_blocks=profiler_budget_blocks,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stigmergic Bus Bridge CLI")
    parser.add_argument("--self-test", action="store_true", help="Run self-tests")
    args = parser.parse_args(argv)
    if args.self_test:
        return _run_self_test()
    return 0


if __name__ == "__main__":
    sys.exit(main())
