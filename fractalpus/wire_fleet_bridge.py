"""Shadow-mode Gen-3/4 FractalWire fleet bridge.

Wraps ``fractalpus.wire_protocol`` to observe fleet state transitions through:
- Gen-4 stigmergic event elimination (``EventSubscriptionBus`` standing rules)
- Gen-3 shared semantic delta references (``!FWP3`` via ``EvidenceGraph``)
- Deterministic sidecar flattening & safety auditing (``SidecarDecoderSentinel``)
- Fail-open JSONL shadow telemetry accounting (zero Gen-2 shorthand encoding)

CLI: ``python -m fractalpus.wire_fleet_bridge --replay-sample``
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, NamedTuple
import uuid

from fractalpus import wire_protocol
from fractalpus.wire_protocol import (
    ConceptRegistry,
    EventSubscriptionBus,
    EvidenceGraph,
    LexiconRegistry,
    SidecarDecoderSentinel,
    StigmergicTrigger,
    SubscriptionRule,
    WireProtocolError,
    count_tokens,
    decode_delta_ref,
    default_concept_registry,
    default_lexicon_v1,
    encode_delta_ref,
)

DEFAULT_TELEMETRY_PATH = Path(".ops") / "wire_shadow_telemetry.jsonl"


# ---------------------------------------------------------------------------
# Configuration & Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ShadowBridgeConfig:
    """Configuration for ``Gen34ShadowFleetBridge``."""

    enable_gen2_shorthand: bool = False
    telemetry_path: Path | None = None
    tokenizer_model: str = "cl100k_base"
    fail_open: bool = True


@dataclass(frozen=True)
class ShadowTraceRecord:
    """Per-message shadow observation record emitted by the fleet bridge."""

    trace_id: str
    timestamp_utc: str
    msg_type: str
    entity_id: str
    register_used: str  # "EVENT_ELIMINATED" | "FWP3" | "FALLBACK_ERROR"
    gen2_enabled: bool
    prose_tokens: int
    compact_json_tokens: int
    wire_tokens: int
    zero_token_eliminated: bool
    triggers_fired: tuple[dict[str, Any], ...]
    roundtrip_ok: bool
    flattened_english: str
    sidecar_decode_tokens: int
    spooky_alert_count: int
    spooky_alerts: tuple[dict[str, Any], ...]
    tokenizer: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary of all 18 trace fields."""
        return {
            "trace_id": self.trace_id,
            "timestamp_utc": self.timestamp_utc,
            "msg_type": self.msg_type,
            "entity_id": self.entity_id,
            "register_used": self.register_used,
            "gen2_enabled": self.gen2_enabled,
            "prose_tokens": self.prose_tokens,
            "compact_json_tokens": self.compact_json_tokens,
            "wire_tokens": self.wire_tokens,
            "zero_token_eliminated": self.zero_token_eliminated,
            "triggers_fired": list(self.triggers_fired),
            "roundtrip_ok": self.roundtrip_ok,
            "flattened_english": self.flattened_english,
            "sidecar_decode_tokens": self.sidecar_decode_tokens,
            "spooky_alert_count": self.spooky_alert_count,
            "spooky_alerts": list(self.spooky_alerts),
            "tokenizer": self.tokenizer,
            "error": self.error,
        }


@dataclass(frozen=True)
class ShadowTelemetrySummary:
    """Aggregate telemetry summary over observed shadow trace records."""

    total_messages: int
    zero_token_eliminated_count: int
    fwp3_encoded_count: int
    fallback_error_count: int
    gen2_enabled: bool
    total_prose_tokens: int
    total_compact_json_tokens: int
    total_wire_tokens: int
    wire_reduction_pct_vs_prose: float
    roundtrip_fidelity: float
    total_spooky_alerts: int
    tokenizer: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary of all 12 summary fields."""
        return {
            "total_messages": self.total_messages,
            "zero_token_eliminated_count": self.zero_token_eliminated_count,
            "fwp3_encoded_count": self.fwp3_encoded_count,
            "fallback_error_count": self.fallback_error_count,
            "gen2_enabled": self.gen2_enabled,
            "total_prose_tokens": self.total_prose_tokens,
            "total_compact_json_tokens": self.total_compact_json_tokens,
            "total_wire_tokens": self.total_wire_tokens,
            "wire_reduction_pct_vs_prose": self.wire_reduction_pct_vs_prose,
            "roundtrip_fidelity": self.roundtrip_fidelity,
            "total_spooky_alerts": self.total_spooky_alerts,
            "tokenizer": self.tokenizer,
        }


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _detect_tokenizer_name(model: str) -> str:
    if wire_protocol._tiktoken is not None:
        return f"tiktoken:{model}"
    return "fallback_bpe"


def _default_lexicon_registry() -> LexiconRegistry:
    registry = LexiconRegistry()
    registry.register(default_lexicon_v1())
    return registry


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        # Fail-open: shadow telemetry I/O errors must never disrupt fleet flow.
        return


# ---------------------------------------------------------------------------
# Standing Rules
# ---------------------------------------------------------------------------


def default_fractalpus_standing_rules() -> list[SubscriptionRule]:
    """Return the 7 standing deterministic Fractalpus stigmergic rules."""
    return [
        SubscriptionRule(
            rule_id="issue_in_review",
            entity_pattern="issue:*",
            predicate_spec={"status": "in_review"},
            action_trigger="notify_reviewer_and_sync_board",
        ),
        SubscriptionRule(
            rule_id="issue_ci_green",
            entity_pattern="issue:*",
            predicate_spec={"ci_status": "green"},
            action_trigger="eligible_for_stream_merge",
        ),
        SubscriptionRule(
            rule_id="issue_blocked",
            entity_pattern="issue:*",
            predicate_spec={"status": "blocked"},
            action_trigger="escalate_blocker_to_parent",
        ),
        SubscriptionRule(
            rule_id="pr_merged",
            entity_pattern="pr:*",
            predicate_spec={"status": "merged"},
            action_trigger="archive_lane_and_pull_main",
        ),
        SubscriptionRule(
            rule_id="premature_closure_guard",
            entity_pattern="*",
            predicate_spec={"builtin": "premature_closure"},
            action_trigger="block_premature_closure",
        ),
        SubscriptionRule(
            rule_id="stale_receipt_guard",
            entity_pattern="*",
            predicate_spec={"builtin": "stale_receipt_drift"},
            action_trigger="flag_stale_receipt_drift",
        ),
        SubscriptionRule(
            rule_id="lane_completed",
            entity_pattern="lane:*",
            predicate_spec={"status": "completed"},
            action_trigger="collect_done_and_retire_lane",
        ),
    ]


def default_federation_standing_rules() -> list[SubscriptionRule]:
    """Return the 3 standing deterministic federation stigmergic rules."""
    return [
        SubscriptionRule(
            rule_id="federation_repo_release",
            entity_pattern="repo:*#release",
            predicate_spec={"event": "release"},
            action_trigger="wake_downstream_federation_repos",
        ),
        SubscriptionRule(
            rule_id="federation_repo_contract_change",
            entity_pattern="repo:*#contract-change",
            predicate_spec={"event": "contract-change"},
            action_trigger="propagate_contract_change",
        ),
        SubscriptionRule(
            rule_id="federation_repo_blocker",
            entity_pattern="repo:*#blocker",
            predicate_spec={"event": "blocker"},
            action_trigger="escalate_federated_blocker",
        ),
    ]


class FederatedTransitionResult(NamedTuple):
    """Result of evaluating a federated transition through Gen-3/4 FractalWire."""

    fwp3_wire_ref: str
    triggers: list[StigmergicTrigger]
    llm_tokens_used: int = 0


def evaluate_federated_transition(
    entity_id: str,
    state_delta: dict[str, Any],
    *,
    rules: Sequence[SubscriptionRule] | None = None,
    graph: EvidenceGraph | None = None,
    msg_type: str = "FEDERATION_EVENT",
) -> FederatedTransitionResult:
    """Evaluate a federated state transition with fail-closed !FWP3 and safety checks."""
    if not isinstance(entity_id, str) or not entity_id.strip():
        raise ValueError("entity_id must be a non-empty string")
    if not isinstance(state_delta, dict):
        raise TypeError("state_delta must be a dict")
    if not isinstance(msg_type, str) or not msg_type.strip():
        raise ValueError("msg_type must be a non-empty string")

    eid = entity_id.strip()
    mt = msg_type.strip().upper()
    lex_reg = _default_lexicon_registry()
    concept_reg = default_concept_registry()
    active_rules = list(default_federation_standing_rules() if rules is None else rules)

    if graph is not None:
        probe_graph = EvidenceGraph()
        probe_bus = EventSubscriptionBus(probe_graph)
        for rule in active_rules:
            probe_bus.subscribe(rule)
        probe_triggers = probe_bus.publish_state_transition(eid, state_delta)
        for trig in probe_triggers:
            if trig.llm_tokens_used != 0:
                raise WireProtocolError(
                    f"Non-zero LLM token usage ({trig.llm_tokens_used}) in trigger {trig.rule_id!r}"
                )
        probe_wire_ref = encode_delta_ref(mt, eid, probe_graph)
        probe_decoded = decode_delta_ref(probe_wire_ref, probe_graph, concept_registry=concept_reg)
        probe_state = probe_decoded.payload.get("state", {})
        if not isinstance(probe_state, dict) or not all(
            k in probe_state and probe_state[k] == v for k, v in state_delta.items()
        ):
            raise WireProtocolError("Pre-flight !FWP3 state roundtrip mismatch")
        probe_sentinel = SidecarDecoderSentinel(lex_reg, concept_reg, probe_graph)
        probe_flatten = probe_sentinel.flatten_to_english(probe_wire_ref)
        if (
            not probe_flatten.roundtrip_ok
            or probe_flatten.used_sidecar_llm
            or probe_flatten.sidecar_decode_tokens != 0
            or len(probe_flatten.alerts) > 0
        ):
            reasons = "; ".join(a.reason for a in probe_flatten.alerts) or "safety/roundtrip check failed"
            raise WireProtocolError(f"Federated transition rejected fail-closed: {reasons}")

    active_graph = graph if graph is not None else EvidenceGraph()
    bus = EventSubscriptionBus(active_graph)
    for rule in active_rules:
        bus.subscribe(rule)

    triggers = bus.publish_state_transition(eid, state_delta)
    for trig in triggers:
        if trig.llm_tokens_used != 0:
            raise WireProtocolError(
                f"Non-zero LLM token usage ({trig.llm_tokens_used}) in trigger {trig.rule_id!r}"
            )

    fwp3_wire_ref = encode_delta_ref(mt, eid, active_graph)
    decoded = decode_delta_ref(fwp3_wire_ref, active_graph, concept_registry=concept_reg)
    decoded_state = decoded.payload.get("state", {})
    if not isinstance(decoded_state, dict) or not all(
        k in decoded_state and decoded_state[k] == v for k, v in state_delta.items()
    ):
        raise WireProtocolError("!FWP3 state roundtrip mismatch")

    sentinel = SidecarDecoderSentinel(lex_reg, concept_reg, active_graph)
    flatten_res = sentinel.flatten_to_english(fwp3_wire_ref)
    if (
        not flatten_res.roundtrip_ok
        or flatten_res.used_sidecar_llm
        or flatten_res.sidecar_decode_tokens != 0
        or len(flatten_res.alerts) > 0
    ):
        reasons = "; ".join(a.reason for a in flatten_res.alerts) or "safety/roundtrip check failed"
        raise WireProtocolError(f"Federated transition rejected fail-closed: {reasons}")

    return FederatedTransitionResult(
        fwp3_wire_ref=fwp3_wire_ref,
        triggers=triggers,
        llm_tokens_used=0,
    )


# ---------------------------------------------------------------------------
# Bridge
# ---------------------------------------------------------------------------


class Gen34ShadowFleetBridge:
    """Shadow-mode bridge combining Gen-4 event elimination and Gen-3 ``!FWP3``.

    Never emits Gen-2 ``!FWP1`` or ``!FWP1T`` shorthand frames. All errors are
    caught and recorded as ``FALLBACK_ERROR`` traces when ``fail_open=True``.
    """

    def __init__(
        self,
        config: ShadowBridgeConfig | None = None,
        *,
        graph: EvidenceGraph | None = None,
        bus: EventSubscriptionBus | None = None,
        registry: LexiconRegistry | None = None,
        concept_registry: ConceptRegistry | None = None,
        sentinel: SidecarDecoderSentinel | None = None,
    ) -> None:
        self.config = config or ShadowBridgeConfig()
        self.graph = graph or EvidenceGraph()
        self.bus = bus or EventSubscriptionBus(self.graph)
        self.registry = registry or _default_lexicon_registry()
        self.concept_registry = concept_registry or default_concept_registry()
        self.sentinel = sentinel or SidecarDecoderSentinel(
            self.registry,
            self.concept_registry,
            self.graph,
        )
        self._tokenizer_name = _detect_tokenizer_name(self.config.tokenizer_model)
        self._records: list[ShadowTraceRecord] = []

    def subscribe_rule(self, rule: SubscriptionRule) -> None:
        """Register a standing deterministic rule on the underlying bus."""
        self.bus.subscribe(rule)

    def _record_and_persist(self, record: ShadowTraceRecord, *, write_telemetry: bool) -> ShadowTraceRecord:
        self._records.append(record)
        if write_telemetry:
            target = self.config.telemetry_path or DEFAULT_TELEMETRY_PATH
            _append_jsonl(target, record.to_dict())
        return record

    def _safe_count_tokens(self, text: str) -> int:
        try:
            return count_tokens(text, model=self.config.tokenizer_model)
        except Exception:
            return 0

    def _build_error_record(
        self,
        trace_id: str,
        timestamp_utc: str,
        msg_type: Any,
        entity_id: Any,
        prose_text: Any,
        exc: Exception,
    ) -> ShadowTraceRecord:
        # Never retry the tokenizer when constructing a fallback error record:
        # persistent tokenizer failures (e.g. OSError) must not escape fail_open=True.
        return ShadowTraceRecord(
            trace_id=trace_id,
            timestamp_utc=timestamp_utc,
            msg_type=msg_type if isinstance(msg_type, str) else str(msg_type),
            entity_id=entity_id if isinstance(entity_id, str) else str(entity_id),
            register_used="FALLBACK_ERROR",
            gen2_enabled=bool(self.config.enable_gen2_shorthand),
            prose_tokens=0,
            compact_json_tokens=0,
            wire_tokens=0,
            zero_token_eliminated=False,
            triggers_fired=(),
            roundtrip_ok=False,
            flattened_english="",
            sidecar_decode_tokens=0,
            spooky_alert_count=0,
            spooky_alerts=(),
            tokenizer=self._tokenizer_name,
            error=f"{type(exc).__name__}: {exc}",
        )

    def shadow_observe(
        self,
        msg_type: str,
        entity_id: str,
        state_delta: dict[str, Any],
        *,
        prose_text: str = "",
        expected_action: str | None = None,
        event_eliminable: bool = True,
        write_telemetry: bool = True,
    ) -> ShadowTraceRecord:
        """Observe one fleet state transition in Gen-3/4 shadow mode."""
        trace_id = f"fwp-shadow-{uuid.uuid4().hex[:12]}"
        ts = _utc_now_iso()
        try:
            if not isinstance(msg_type, str) or not msg_type.strip():
                raise ValueError("msg_type must be a non-empty string")
            if not isinstance(entity_id, str) or not entity_id.strip():
                raise ValueError("entity_id must be a non-empty string")
            if not isinstance(state_delta, dict):
                raise TypeError("state_delta must be a dict")

            mt = msg_type.strip().upper()
            eid = entity_id.strip()

            # Pre-flight validation on an isolated probe graph so rejected
            # observations never mutate self.graph or self.bus state.
            probe_graph = EvidenceGraph()
            probe_graph.upsert(eid, state_delta)
            probe_wire = encode_delta_ref(mt, eid, probe_graph)
            decode_delta_ref(probe_wire, probe_graph, concept_registry=self.concept_registry)

            triggers = self.bus.publish_state_transition(eid, state_delta)
            serialized_triggers = tuple(
                {
                    "rule_id": t.rule_id,
                    "entity_id": t.entity_id,
                    "delta_rev": t.delta_rev,
                    "action_trigger": t.action_trigger,
                    "llm_tokens_used": t.llm_tokens_used,
                    "matched_state": dict(t.matched_state),
                }
                for t in triggers
            )

            if event_eliminable and triggers:
                zero_token_eliminated = (
                    True
                    if expected_action is None
                    else any(t.action_trigger == expected_action for t in triggers)
                )
            else:
                zero_token_eliminated = False

            # Always encode and verify !FWP3 (never !FWP1 / !FWP1T shorthand).
            wire_str = encode_delta_ref(mt, eid, self.graph)
            decoded = decode_delta_ref(wire_str, self.graph, concept_registry=self.concept_registry)
            decoded_state = decoded.payload.get("state", {})
            state_roundtrip_ok = isinstance(decoded_state, dict) and all(
                k in decoded_state and decoded_state[k] == v for k, v in state_delta.items()
            )

            flatten_res = self.sentinel.flatten_to_english(wire_str)
            flattened_english = flatten_res.english
            sidecar_decode_tokens = int(flatten_res.sidecar_decode_tokens)
            alerts = tuple(a.to_sse_event() for a in flatten_res.alerts)
            spooky_alert_count = len(alerts)
            roundtrip_ok = state_roundtrip_ok and bool(flatten_res.roundtrip_ok)

            compact_json = json.dumps(
                {"msg_type": mt, "entity_id": eid, "delta": state_delta},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            compact_json_tokens = self._safe_count_tokens(compact_json)
            prose_tokens = (
                self._safe_count_tokens(prose_text)
                if prose_text
                else compact_json_tokens
            )
            register_used = "EVENT_ELIMINATED" if zero_token_eliminated else "FWP3"
            wire_tokens = (
                0
                if zero_token_eliminated
                else self._safe_count_tokens(wire_str)
            )

            record = ShadowTraceRecord(
                trace_id=trace_id,
                timestamp_utc=ts,
                msg_type=mt,
                entity_id=eid,
                register_used=register_used,
                gen2_enabled=bool(self.config.enable_gen2_shorthand),
                prose_tokens=prose_tokens,
                compact_json_tokens=compact_json_tokens,
                wire_tokens=wire_tokens,
                zero_token_eliminated=zero_token_eliminated,
                triggers_fired=serialized_triggers,
                roundtrip_ok=roundtrip_ok,
                flattened_english=flattened_english,
                sidecar_decode_tokens=sidecar_decode_tokens,
                spooky_alert_count=spooky_alert_count,
                spooky_alerts=alerts,
                tokenizer=self._tokenizer_name,
                error=None,
            )
            return self._record_and_persist(record, write_telemetry=write_telemetry)
        except Exception as exc:
            if not self.config.fail_open:
                raise
            err_record = self._build_error_record(trace_id, ts, msg_type, entity_id, prose_text, exc)
            return self._record_and_persist(err_record, write_telemetry=write_telemetry)

    def replay_traces(
        self,
        traces: Sequence[Mapping[str, Any]],
        *,
        write_telemetry: bool = True,
    ) -> tuple[list[ShadowTraceRecord], ShadowTelemetrySummary]:
        """Replay a sequence of trace mappings through ``shadow_observe``.

        Note: the returned ``ShadowTelemetrySummary`` comes from ``summarize()``,
        which aggregates all records accumulated on this bridge instance.
        """
        records: list[ShadowTraceRecord] = []
        for item in traces:
            if not isinstance(item, Mapping):
                exc = TypeError(f"Expected Mapping trace entry, got {type(item).__name__}")
                if not self.config.fail_open:
                    raise exc
                err_record = self._build_error_record(
                    f"fwp-shadow-{uuid.uuid4().hex[:12]}",
                    _utc_now_iso(),
                    "INVALID_TRACE",
                    "",
                    "",
                    exc,
                )
                records.append(self._record_and_persist(err_record, write_telemetry=write_telemetry))
                continue

            state_delta = item.get("state_delta")
            if state_delta is None and "delta" in item:
                state_delta = item.get("delta")
            rec = self.shadow_observe(
                item.get("msg_type", ""),  # type: ignore[arg-type]
                item.get("entity_id", ""),  # type: ignore[arg-type]
                state_delta,  # type: ignore[arg-type]
                prose_text=str(item.get("prose_text", "") or ""),
                expected_action=item.get("expected_action"),
                event_eliminable=bool(item.get("event_eliminable", True)),
                write_telemetry=write_telemetry,
            )
            records.append(rec)
        return records, self.summarize()

    def summarize(self) -> ShadowTelemetrySummary:
        """Aggregate telemetry metrics across all records on this bridge instance."""
        total_messages = len(self._records)
        zero_token_eliminated_count = sum(1 for r in self._records if r.register_used == "EVENT_ELIMINATED")
        fwp3_encoded_count = sum(1 for r in self._records if r.register_used == "FWP3")
        fallback_error_count = sum(1 for r in self._records if r.register_used == "FALLBACK_ERROR")
        total_prose = sum(r.prose_tokens for r in self._records)
        total_compact = sum(r.compact_json_tokens for r in self._records)
        total_wire = sum(r.wire_tokens for r in self._records)
        total_alerts = sum(r.spooky_alert_count for r in self._records)
        ok_count = sum(1 for r in self._records if r.roundtrip_ok)

        wire_reduction_pct = (
            round((1.0 - total_wire / total_prose) * 100.0, 2) if total_prose > 0 else 0.0
        )
        roundtrip_fidelity = (
            round(ok_count / total_messages, 4) if total_messages > 0 else 1.0
        )
        return ShadowTelemetrySummary(
            total_messages=total_messages,
            zero_token_eliminated_count=zero_token_eliminated_count,
            fwp3_encoded_count=fwp3_encoded_count,
            fallback_error_count=fallback_error_count,
            gen2_enabled=bool(self.config.enable_gen2_shorthand),
            total_prose_tokens=total_prose,
            total_compact_json_tokens=total_compact,
            total_wire_tokens=total_wire,
            wire_reduction_pct_vs_prose=wire_reduction_pct,
            roundtrip_fidelity=roundtrip_fidelity,
            total_spooky_alerts=total_alerts,
            tokenizer=self._tokenizer_name,
        )


def default_fleet_bridge(telemetry_path: Path | None = None) -> Gen34ShadowFleetBridge:
    """Create a shadow Gen-3/4 fleet bridge pre-loaded with standing rules."""
    config = ShadowBridgeConfig(
        enable_gen2_shorthand=False,
        telemetry_path=telemetry_path,
        tokenizer_model="cl100k_base",
        fail_open=True,
    )
    bridge = Gen34ShadowFleetBridge(config=config)
    for rule in default_fractalpus_standing_rules():
        bridge.subscribe_rule(rule)
    return bridge


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _sample_traces() -> list[dict[str, Any]]:
    return [
        {
            "msg_type": "STATUS_UPDATE",
            "entity_id": "issue:476",
            "state_delta": {"status": "in_review"},
            "prose_text": (
                "Issue 476 has moved into in_review status and is ready for reviewer "
                "notification and GitHub board synchronization."
            ),
            "expected_action": "notify_reviewer_and_sync_board",
            "event_eliminable": True,
        },
        {
            "msg_type": "CI_STATUS",
            "entity_id": "issue:476",
            "state_delta": {"ci_status": "green"},
            "prose_text": (
                "Continuous integration checks for issue 476 are green, so the branch "
                "is eligible for stream merge."
            ),
            "expected_action": "eligible_for_stream_merge",
            "event_eliminable": True,
        },
        {
            "msg_type": "PR_EVENT",
            "entity_id": "pr:501",
            "state_delta": {"status": "merged"},
            "prose_text": (
                "Pull request 501 has been merged into main. Archive the lane and "
                "fast-forward main."
            ),
            "expected_action": "archive_lane_and_pull_main",
            "event_eliminable": True,
        },
        {
            "msg_type": "PROGRESS",
            "entity_id": "lane:l2_w18d_bridge",
            "state_delta": {"progress_pct": 65},
            "prose_text": (
                "Lane l2_w18d_bridge progress update: implementation is 65 percent "
                "complete and shadow telemetry checks are running."
            ),
            "event_eliminable": False,
        },
        {
            "msg_type": "NOTE",
            "entity_id": "issue:478",
            "state_delta": {"note": "Pilot calibration pending review"},
            "prose_text": "Note for issue 478: Pilot calibration pending review.",
            "event_eliminable": False,
        },
    ]


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for replaying sample traces through the shadow bridge."""
    parser = argparse.ArgumentParser(prog="python -m fractalpus.wire_fleet_bridge")
    parser.add_argument(
        "--replay-sample",
        action="store_true",
        help="Replay built-in synthetic fleet traces and print JSON summary and records.",
    )
    parser.add_argument(
        "--telemetry-path",
        default=None,
        help="Optional JSONL telemetry output path. When omitted, telemetry is not written.",
    )
    args = parser.parse_args(argv)

    if not args.replay_sample:
        parser.print_help()
        return 1

    telemetry_path = Path(args.telemetry_path) if args.telemetry_path else None
    bridge = default_fleet_bridge(telemetry_path=telemetry_path)
    records, summary = bridge.replay_traces(
        _sample_traces(),
        write_telemetry=(telemetry_path is not None),
    )
    print(
        json.dumps(
            {
                "summary": summary.to_dict(),
                "records": [r.to_dict() for r in records],
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
