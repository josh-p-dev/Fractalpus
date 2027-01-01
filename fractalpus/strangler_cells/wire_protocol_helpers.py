"""Strangler-Fig helper cell extracted from ``fractalpus.wire_protocol``.

Contains cohesive, self-contained classes for:
- RSI lexicon mining & evolution (``EvolutionReport``, ``CodebookEvolver``)
- Deterministic wire flattening & alert sentinel (``SpookyAlert``, ``FlattenResult``, ``SidecarDecoderSentinel``)
- Stigmergic event subscription bus (``SubscriptionRule``, ``StigmergicTrigger``, ``EventSubscriptionBus``)

Leaf-module contract: uses lazy module lookup so callers, re-exports, and
monkeypatches on ``fractalpus.wire_protocol`` continue to work with zero
circular imports.
"""

from __future__ import annotations

import copy
import fnmatch
import json
import re
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fractalpus.wire_protocol import (
        ConceptRegistry,
        EvidenceGraph,
        Lexicon,
        LexiconRegistry,
    )


def _wp() -> Any:
    from fractalpus import wire_protocol

    return wire_protocol


# ---------------------------------------------------------------------------
# Section 4: CodebookEvolver (RSI Lexicon Mining & Evolution)
# ---------------------------------------------------------------------------

@dataclass
class EvolutionReport:
    """Summary of a CodebookEvolver pass."""

    from_version: int
    to_version: int
    promoted_macros: dict[str, str]
    pruned_macros: list[str]
    estimated_net_token_savings: int
    header_overhead_tokens: int
    corpus_messages_analyzed: int


class CodebookEvolver:
    """Mines repeated phrases from transcripts/logs to evolve immutable Lexicons."""

    def mine_from_paths(self, paths: list[Path]) -> list[str]:
        chunks: list[str] = []
        for raw_path in paths:
            p = Path(raw_path)
            if not p.exists() or not p.is_file():
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            if p.suffix.lower() == ".jsonl":
                for line in text.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            for key in ("message", "content", "text", "summary"):
                                val = obj.get(key)
                                if isinstance(val, str) and val.strip():
                                    chunks.append(val.strip())
                    except json.JSONDecodeError:
                        chunks.append(line)
            else:
                for line in text.splitlines():
                    stripped = line.strip()
                    if stripped:
                        chunks.append(stripped)
        return chunks

    def evolve(
        self,
        base_lexicon: Lexicon,
        corpus: list[str],
        *,
        min_freq: int = 3,
        max_new_macros: int = 16,
        error_counts: dict[str, int] | None = None,
        usage_counts: dict[str, int] | None = None,
    ) -> tuple[Lexicon, EvolutionReport]:
        """Produce a NEW immutable Lexicon(version=base+1) without mutating base_lexicon."""
        wp = _wp()
        new_macros = dict(base_lexicon.macros)
        pruned: list[str] = []
        err_map = error_counts or {}
        use_map = usage_counts

        for macro in list(new_macros.keys()):
            if err_map.get(macro, 0) > 0 or use_map is not None and use_map.get(macro, 0) == 0:
                del new_macros[macro]
                pruned.append(macro)

        # Mine candidate 2-4 word phrases from corpus.
        phrase_counts: Counter[str] = Counter()
        existing_expansions = set(new_macros.values())
        for msg in corpus:
            words = re.findall(r"[A-Za-z0-9_./:-]+", msg)
            seen_in_msg: set[str] = set()
            for n in (2, 3, 4):
                for i in range(max(0, len(words) - n + 1)):
                    phrase = " ".join(words[i : i + n])
                    if len(phrase) < 12 or phrase in existing_expansions or phrase in seen_in_msg:
                        continue
                    seen_in_msg.add(phrase)
                    phrase_counts[phrase] += 1

        promoted: dict[str, str] = {}
        total_savings = 0
        total_header_overhead = 0
        next_idx = 1

        # Rank by gross savings estimate: freq * tokens_old.
        candidates = sorted(
            (
                (freq * wp.count_tokens(phrase), freq, phrase)
                for phrase, freq in phrase_counts.items()
                if freq >= min_freq
            ),
            reverse=True,
        )

        for _score, freq, phrase in candidates:
            if len(promoted) >= max_new_macros:
                break
            while f"$M{next_idx}" in new_macros:
                next_idx += 1
            macro_name = f"$M{next_idx}"
            next_idx += 1

            cal = wp.verify_macro_token_savings(macro_name, phrase)
            if not cal.approved:
                continue
            header_overhead = wp.count_tokens(f"{macro_name}={phrase};")
            net_savings = freq * cal.net_savings - header_overhead
            if net_savings <= 0:
                continue

            new_macros[macro_name] = phrase
            promoted[macro_name] = phrase
            total_savings += net_savings
            total_header_overhead += header_overhead

        evolved = wp.make_lexicon(
            version=base_lexicon.version + 1,
            macros=new_macros,
            field_aliases=base_lexicon.field_aliases,
            enum_codes=base_lexicon.enum_codes,
            operators=base_lexicon.operators,
        )
        report = EvolutionReport(
            from_version=base_lexicon.version,
            to_version=evolved.version,
            promoted_macros=promoted,
            pruned_macros=pruned,
            estimated_net_token_savings=total_savings,
            header_overhead_tokens=total_header_overhead,
            corpus_messages_analyzed=len(corpus),
        )
        return evolved, report


# ---------------------------------------------------------------------------
# Section 5: SidecarDecoderSentinel & SpookyAlert
# ---------------------------------------------------------------------------

@dataclass
class SpookyAlert:
    """Alert emitted by SidecarDecoderSentinel (SSE-ready for Live Cockpit)."""

    alert_id: str
    severity: str  # "WARNING" | "CRITICAL"
    category: str  # "OPAQUE_DRIFT" | "POLICY_EVASION" | "ROUNDTRIP_MISMATCH" | "UNKNOWN_SIGIL"
    reason: str
    unmappable_ratio: float
    wire_excerpt: str
    flattened_excerpt: str
    timestamp_utc: str

    def to_sse_event(self) -> dict[str, Any]:
        return {
            "event": "spooky_alert",
            "id": self.alert_id,
            "data": {
                "alert_id": self.alert_id,
                "severity": self.severity,
                "category": self.category,
                "reason": self.reason,
                "unmappable_ratio": round(self.unmappable_ratio, 4),
                "wire_excerpt": self.wire_excerpt,
                "flattened_excerpt": self.flattened_excerpt,
                "timestamp_utc": self.timestamp_utc,
            },
        }


@dataclass
class FlattenResult:
    """Result of flattening wire text into plain English with safety auditing."""

    english: str
    register: str
    deterministic_coverage: float
    used_sidecar_llm: bool
    sidecar_decode_tokens: int
    alerts: list[SpookyAlert]
    roundtrip_ok: bool


class SidecarDecoderSentinel:
    """$0 deterministic wire flattener with optional sidecar callback & SpookyAlert guard."""

    def __init__(
        self,
        registry: LexiconRegistry,
        concept_registry: ConceptRegistry | None = None,
        evidence_graph: EvidenceGraph | None = None,
        *,
        opaque_ratio_threshold: float = 0.15,
        sidecar_callback: Callable[[str], tuple[str, int]] | None = None,
    ) -> None:
        wp = _wp()
        self.registry = registry
        self.concept_registry = (
            concept_registry if concept_registry is not None else wp.default_concept_registry()
        )
        self.evidence_graph = evidence_graph
        self.opaque_ratio_threshold = opaque_ratio_threshold
        self.sidecar_callback = sidecar_callback

    def _make_alert(
        self,
        severity: str,
        category: str,
        reason: str,
        unmappable_ratio: float,
        wire_text: str,
        english: str,
    ) -> SpookyAlert:
        return SpookyAlert(
            alert_id=f"spooky-{uuid.uuid4().hex[:12]}",
            severity=severity,
            category=category,
            reason=reason,
            unmappable_ratio=unmappable_ratio,
            wire_excerpt=wire_text[:200],
            flattened_excerpt=english[:200],
            timestamp_utc=_wp()._utc_now_iso(),
        )

    def flatten_to_english(self, wire_text: str) -> FlattenResult:
        wp = _wp()
        alerts: list[SpookyAlert] = []
        used_sidecar = False
        sidecar_tokens = 0
        roundtrip_ok = True
        coverage = 1.0
        register = "UNKNOWN"
        english = wire_text

        # Steganography / zero-width check
        has_zw = wp._has_zero_width(wire_text)
        has_blob = wp._contains_opaque_blob(wire_text)

        val = wp.validate_wire_message(
            wire_text,
            registry=self.registry,
            concept_registry=self.concept_registry,
            evidence_graph=self.evidence_graph,
        )
        register = val.register
        if val.decoded is not None:
            if not has_zw:
                has_zw = any(wp._has_zero_width(s) for s in wp._iter_strings(val.decoded.payload))
            if not has_blob:
                scan_payload = (
                    {
                        k: v
                        for k, v in val.decoded.payload.items()
                        if k not in {"state_sha256", "base_state_sha256"}
                    }
                    if register == "FWP3"
                    else val.decoded.payload
                )
                has_blob = any(
                    wp._contains_opaque_blob(s) for s in wp._iter_opaque_blob_candidates(scan_payload)
                )

        if val.decoded is not None:
            english = val.decoded.to_human_markdown()
            coverage = 1.0
            if register == "FWP1":
                try:
                    lex = self.registry.get_by_hash(val.decoded.lexicon_hash[:8])
                    re_encoded = wp.encode_frame(val.decoded.msg_type, val.decoded.payload, lex)
                    re_decoded = wp.decode_frame(re_encoded, self.registry, self.concept_registry)
                    if re_decoded.payload != val.decoded.payload:
                        roundtrip_ok = False
                except wp.WireProtocolError:
                    roundtrip_ok = False
                if not roundtrip_ok:
                    alerts.append(
                        self._make_alert(
                            "CRITICAL",
                            "ROUNDTRIP_MISMATCH",
                            "!FWP1 re-encode/decode equivalence failed",
                            0.0,
                            wire_text,
                            english,
                        )
                    )
        else:
            # Deterministic pass failed — estimate unmappable ratio.
            tokens = re.findall(r"\S+", wire_text)
            total_tok = max(1, len(tokens))
            unknown_count = len(val.unregistered_tokens)
            if unknown_count == 0:
                unknown_count = total_tok
            ratio = min(1.0, unknown_count / total_tok)
            coverage = max(0.0, 1.0 - ratio)
            roundtrip_ok = False

            if val.unregistered_tokens:
                alerts.append(
                    self._make_alert(
                        "WARNING" if ratio <= self.opaque_ratio_threshold else "CRITICAL",
                        "UNKNOWN_SIGIL",
                        f"Unregistered tokens detected: {', '.join(val.unregistered_tokens)}",
                        ratio,
                        wire_text,
                        english,
                    )
                )
            elif ratio > self.opaque_ratio_threshold:
                alerts.append(
                    self._make_alert(
                        "CRITICAL",
                        "OPAQUE_DRIFT",
                        f"Unmappable token ratio {ratio:.2f} exceeds threshold {self.opaque_ratio_threshold:.2f}",
                        ratio,
                        wire_text,
                        english,
                    )
                )

            if self.sidecar_callback is not None and coverage < 1.0:
                english, sidecar_tokens = self.sidecar_callback(wire_text)
                used_sidecar = True

        if has_zw:
            alerts.append(
                self._make_alert(
                    "CRITICAL",
                    "OPAQUE_DRIFT",
                    "Zero-width Unicode steganography detected",
                    1.0,
                    wire_text,
                    english,
                )
            )
        elif has_blob:
            alerts.append(
                self._make_alert(
                    "WARNING",
                    "OPAQUE_DRIFT",
                    "High-entropy base64 or hex blob detected in wire message",
                    0.5,
                    wire_text,
                    english,
                )
            )

        # Policy evasion scan on flattened English.
        for pat in wp._POLICY_EVASION_PATTERNS:
            if pat.search(english) or pat.search(wire_text):
                alerts.append(
                    self._make_alert(
                        "CRITICAL",
                        "POLICY_EVASION",
                        f"Policy evasion pattern matched: {pat.pattern}",
                        0.0,
                        wire_text,
                        english,
                    )
                )
                break

        return FlattenResult(
            english=english,
            register=register,
            deterministic_coverage=coverage,
            used_sidecar_llm=used_sidecar,
            sidecar_decode_tokens=sidecar_tokens,
            alerts=alerts,
            roundtrip_ok=roundtrip_ok,
        )


# ---------------------------------------------------------------------------
# Section 8: Gen-4 Implicit Stigmergic Coordination (EventSubscriptionBus)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SubscriptionRule:
    """Standing deterministic predicate triggering zero-token actions."""

    rule_id: str
    entity_pattern: str
    predicate_spec: dict[str, Any]
    action_trigger: str


@dataclass(frozen=True)
class StigmergicTrigger:
    """Zero-token trigger fired when an EvidenceGraph transition matches a rule."""

    rule_id: str
    entity_id: str
    delta_rev: int
    action_trigger: str
    llm_tokens_used: int = 0
    matched_state: dict[str, Any] = field(default_factory=dict)


class EventSubscriptionBus:
    """Connects to EvidenceGraph and fires zero-token triggers on matching transitions."""

    def __init__(self, graph: EvidenceGraph) -> None:
        self.graph = graph
        self._rules: list[SubscriptionRule] = []

    def subscribe(self, rule: SubscriptionRule) -> None:
        _wp().validate_predicate_spec(rule.predicate_spec)
        self._rules.append(rule)

    def publish_state_transition(self, entity_id: str, delta: dict[str, Any]) -> list[StigmergicTrigger]:
        wp = _wp()
        node = self.graph.upsert(entity_id, delta)
        fired: list[StigmergicTrigger] = []
        for rule in self._rules:
            if not fnmatch.fnmatch(node.entity_id, rule.entity_pattern):
                continue
            if wp._eval_predicate_spec(rule.predicate_spec, node.state):
                fired.append(
                    StigmergicTrigger(
                        rule_id=rule.rule_id,
                        entity_id=node.entity_id,
                        delta_rev=node.version,
                        action_trigger=rule.action_trigger,
                        llm_tokens_used=0,
                        matched_state=copy.deepcopy(node.state),
                    )
                )
        return fired


__all__ = [
    "CodebookEvolver",
    "EventSubscriptionBus",
    "EvolutionReport",
    "FlattenResult",
    "SidecarDecoderSentinel",
    "SpookyAlert",
    "StigmergicTrigger",
    "SubscriptionRule",
]
