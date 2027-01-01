"""Stigmergic Capability Radar & 3-minute Consequence-Chain Ledger.

Provides append-only JSONL capability broadcasts, exact 5-line broadcast cards,
inverted-index sub-5ms lane matching with zero-spam isolation for unrelated lanes,
and fail-closed consequence-chain accounting including explicit ``eligible_miss``
tracking.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Optional

from fractalpus.epistemic.degraded_organ_healer import (
    DegradedOrganReconcileReport,
    reconcile_degraded_organs,
)
from fractalpus.epistemic.reopen_triggers import (
    ReopenTrigger,
    ReopenTriggerRegistry,
    expand_abstraction_tags,
    format_command,
    glob_patterns_overlap,
    glob_prefix_key,
    normalize_glob_path,
    normalize_tag,
    parse_utc,
    shared_abstraction_families,
    utc_now_iso,
)


def _single_line(text: str) -> str:
    return re.sub(r"[\r\n]+", " ", str(text)).strip()


def _emit_epistemic_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    provenance: str = "live_execution",
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"epistemic:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


@dataclass(frozen=True)
class CapabilityBroadcastCard:
    """Published capability announcement rendered as an exact 5-line card."""

    capability_id: str
    measured_latency_ms: float
    entry_command: str | tuple[str, ...]
    affected_domains: tuple[str, ...]
    supersedes: tuple[str, ...]
    published_utc: str = field(default_factory=utc_now_iso)
    pr_number: int | None = None
    commit_sha: str = ""
    affected_globs: tuple[str, ...] = ()
    abstraction_tags: tuple[str, ...] = ()
    preserved_invariants: tuple[str, ...] = ()
    extra_metrics: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.capability_id, str) or not self.capability_id.strip():
            raise ValueError("CapabilityBroadcastCard.capability_id must be a non-empty string")
        latency = float(self.measured_latency_ms)
        if not math.isfinite(latency) or latency < 0.0:
            raise ValueError(
                f"CapabilityBroadcastCard.measured_latency_ms must be finite and >= 0, got {self.measured_latency_ms!r}"
            )
        object.__setattr__(self, "measured_latency_ms", latency)
        object.__setattr__(
            self,
            "affected_domains",
            tuple(str(d).strip() for d in self.affected_domains if str(d).strip()),
        )
        object.__setattr__(
            self,
            "supersedes",
            tuple(str(s).strip() for s in self.supersedes if str(s).strip()),
        )
        object.__setattr__(
            self,
            "affected_globs",
            tuple(normalize_glob_path(g) for g in self.affected_globs if str(g).strip()),
        )
        object.__setattr__(
            self,
            "abstraction_tags",
            tuple(str(t).strip() for t in self.abstraction_tags if str(t).strip()),
        )
        object.__setattr__(
            self,
            "preserved_invariants",
            tuple(str(i).strip() for i in self.preserved_invariants if str(i).strip()),
        )
        if isinstance(self.entry_command, list):
            object.__setattr__(
                self, "entry_command", tuple(str(part) for part in self.entry_command)
            )
        object.__setattr__(self, "extra_metrics", dict(self.extra_metrics))
        parse_utc(self.published_utc)

    def format_5_line_card(self) -> str:
        """Render this capability broadcast as an exact 5-line text card."""
        ref_parts: list[str] = []
        if self.pr_number is not None:
            ref_parts.append(f"#{self.pr_number}")
        if self.commit_sha:
            ref_parts.append(self.commit_sha[:10])
        ref = " ".join(ref_parts) if ref_parts else "unreleased"
        domains = ",".join(self.affected_domains) or "none"
        supersedes = ",".join(self.supersedes) or "none"
        globs = ",".join(self.affected_globs) or "none"
        tags = ",".join(self.abstraction_tags) or "none"
        cmd = format_command(self.entry_command)
        lines = [
            _single_line(f"CAPABILITY: {self.capability_id} | ref={ref} | published={self.published_utc}"),
            _single_line(f"LATENCY: {self.measured_latency_ms:.3f}ms | domains={domains}"),
            _single_line(f"SUPERSEDES: {supersedes}"),
            _single_line(f"COMMAND: {cmd}"),
            _single_line(f"SCOPE: globs={globs} | tags={tags}"),
        ]
        return "\n".join(lines)

    def to_metrics(self) -> dict[str, Any]:
        metrics = dict(self.extra_metrics)
        metrics.setdefault("latency_ms", self.measured_latency_ms)
        if self.supersedes and "supersedes" not in metrics:
            metrics["supersedes"] = list(self.supersedes)
        return metrics

    def to_dict(self) -> dict[str, Any]:
        cmd_val: str | list[str] = (
            list(self.entry_command)
            if isinstance(self.entry_command, tuple)
            else str(self.entry_command)
        )
        return {
            "capability_id": self.capability_id,
            "measured_latency_ms": self.measured_latency_ms,
            "entry_command": cmd_val,
            "affected_domains": list(self.affected_domains),
            "supersedes": list(self.supersedes),
            "published_utc": self.published_utc,
            "pr_number": self.pr_number,
            "commit_sha": self.commit_sha,
            "affected_globs": list(self.affected_globs),
            "abstraction_tags": list(self.abstraction_tags),
            "preserved_invariants": list(self.preserved_invariants),
            "extra_metrics": dict(self.extra_metrics),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CapabilityBroadcastCard:
        raw_cmd = data.get("entry_command", "")
        cmd: str | tuple[str, ...] = (
            tuple(str(p) for p in raw_cmd) if isinstance(raw_cmd, (list, tuple)) else str(raw_cmd)
        )
        return cls(
            capability_id=str(data["capability_id"]),
            measured_latency_ms=float(data["measured_latency_ms"]),
            entry_command=cmd,
            affected_domains=tuple(data.get("affected_domains", ())),
            supersedes=tuple(data.get("supersedes", ())),
            published_utc=str(data.get("published_utc", utc_now_iso())),
            pr_number=data.get("pr_number"),
            commit_sha=str(data.get("commit_sha", "")),
            affected_globs=tuple(data.get("affected_globs", ())),
            abstraction_tags=tuple(data.get("abstraction_tags", ())),
            preserved_invariants=tuple(data.get("preserved_invariants", ())),
            extra_metrics=dict(data.get("extra_metrics", {})),
        )


@dataclass(frozen=True)
class ActiveLaneContext:
    """Snapshot of a live lane's open files, domains, abstractions, and decisions."""

    lane_id: str
    open_files: tuple[str, ...] = ()
    open_domains: tuple[str, ...] = ()
    abstraction_tags: tuple[str, ...] = ()
    open_decision_ids: tuple[str, ...] = ()
    active_implementations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "open_files",
            tuple(normalize_glob_path(f) for f in self.open_files if str(f).strip()),
        )
        object.__setattr__(
            self,
            "open_domains",
            tuple(str(d).strip() for d in self.open_domains if str(d).strip()),
        )
        object.__setattr__(
            self,
            "abstraction_tags",
            tuple(str(t).strip() for t in self.abstraction_tags if str(t).strip()),
        )
        object.__setattr__(
            self,
            "open_decision_ids",
            tuple(str(i).strip() for i in self.open_decision_ids if str(i).strip()),
        )
        object.__setattr__(
            self,
            "active_implementations",
            tuple(str(i).strip() for i in self.active_implementations if str(i).strip()),
        )


@dataclass(frozen=True)
class RadarPing:
    """Single-line actionable ping emitted to a matching lane."""

    ping_id: str
    lane_id: str
    capability_id: str
    one_line_ping: str
    runnable_command: str
    matched_reasons: tuple[str, ...]
    matched_trigger_ids: tuple[str, ...]
    emitted_utc: str
    expiry_utc: str

    def __post_init__(self) -> None:
        if "\n" in self.one_line_ping or "\r" in self.one_line_ping:
            raise ValueError("RadarPing.one_line_ping must be strictly single-line")


@dataclass(frozen=True)
class ConsequenceChainRecord:
    """Lifecycle timestamps and fail-closed effectiveness verdict for a radar exposure."""

    chain_id: str
    capability_id: str
    lane_id: str
    published_utc: str
    installed_utc: str | None
    eligible_exposure_utc: str | None
    decision_changed_utc: str | None
    independent_outcome_utc: str | None
    publish_to_install_s: float | None = field(init=False)
    publish_to_exposure_s: float | None = field(init=False)
    publish_to_decision_s: float | None = field(init=False)
    within_3min_sla: bool = field(init=False)
    decision_changed: bool
    independent_outcome_verified: bool
    dry_run: bool
    net_benefit: float
    effective: bool = field(init=False)
    eligible_miss: bool = field(init=False)
    miss_reason: str | None = field(init=False)
    null_work_rejected_reason: str | None = field(init=False)
    sla_seconds: float = 180.0

    def __post_init__(self) -> None:
        sla = float(self.sla_seconds)
        if not math.isfinite(sla) or sla <= 0.0:
            raise ValueError(
                f"ConsequenceChainRecord.sla_seconds must be finite and > 0, got {self.sla_seconds!r}"
            )
        object.__setattr__(self, "sla_seconds", sla)
        # Recompute on replay too, so old contradictory verdicts cannot earn credit.
        published = _chain_timestamp(self.published_utc)
        installed = _chain_timestamp(self.installed_utc)
        exposed = _chain_timestamp(self.eligible_exposure_utc)
        decided = _chain_timestamp(self.decision_changed_utc)
        outcome = _chain_timestamp(self.independent_outcome_utc)
        object.__setattr__(self, "publish_to_install_s", _delta_seconds(published, installed))
        object.__setattr__(self, "publish_to_exposure_s", _delta_seconds(published, exposed))
        object.__setattr__(self, "publish_to_decision_s", _delta_seconds(published, decided))

        ordered = (
            published is not None
            and installed is not None
            and exposed is not None
            and decided is not None
            and published <= installed <= exposed <= decided
        )
        within_sla = (
            ordered
            and self.publish_to_decision_s is not None
            and self.publish_to_decision_s <= self.sla_seconds
        )
        object.__setattr__(self, "within_3min_sla", within_sla)

        miss: str | None = None
        if self.dry_run:
            miss = "dry_run_only"
        elif self.eligible_exposure_utc is None:
            miss = "not_exposed"
        elif (
            self.publish_to_exposure_s is not None
            and self.publish_to_exposure_s > self.sla_seconds
        ):
            miss = "exposed_after_sla"
        elif not self.decision_changed:
            miss = "unacted_ping"
        elif not ordered:
            miss = "invalid_decision_timeline"
        elif not within_sla:
            miss = "decided_after_sla"
        elif not self.independent_outcome_verified:
            miss = "outcome_unverified"
        elif outcome is None or decided is None or outcome < decided:
            miss = "invalid_outcome_timestamp"
        elif not math.isfinite(self.net_benefit) or self.net_benefit <= 0.0:
            miss = "non_positive_net_benefit"

        object.__setattr__(self, "effective", miss is None)
        object.__setattr__(self, "eligible_miss", miss is not None)
        object.__setattr__(self, "miss_reason", miss)
        object.__setattr__(self, "null_work_rejected_reason", miss)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chain_id": self.chain_id,
            "capability_id": self.capability_id,
            "lane_id": self.lane_id,
            "published_utc": self.published_utc,
            "installed_utc": self.installed_utc,
            "eligible_exposure_utc": self.eligible_exposure_utc,
            "decision_changed_utc": self.decision_changed_utc,
            "independent_outcome_utc": self.independent_outcome_utc,
            "publish_to_install_s": self.publish_to_install_s,
            "publish_to_exposure_s": self.publish_to_exposure_s,
            "publish_to_decision_s": self.publish_to_decision_s,
            "within_3min_sla": self.within_3min_sla,
            "decision_changed": self.decision_changed,
            "independent_outcome_verified": self.independent_outcome_verified,
            "dry_run": self.dry_run,
            "net_benefit": self.net_benefit,
            "effective": self.effective,
            "eligible_miss": self.eligible_miss,
            "miss_reason": self.miss_reason,
            "null_work_rejected_reason": self.null_work_rejected_reason,
            "sla_seconds": self.sla_seconds,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConsequenceChainRecord:
        return cls(
            chain_id=str(data["chain_id"]),
            capability_id=str(data["capability_id"]),
            lane_id=str(data["lane_id"]),
            published_utc=str(data["published_utc"]),
            installed_utc=data.get("installed_utc"),
            eligible_exposure_utc=data.get("eligible_exposure_utc"),
            decision_changed_utc=data.get("decision_changed_utc"),
            independent_outcome_utc=data.get("independent_outcome_utc"),
            decision_changed=bool(data.get("decision_changed", False)),
            independent_outcome_verified=bool(data.get("independent_outcome_verified", False)),
            dry_run=bool(data.get("dry_run", False)),
            net_benefit=float(data.get("net_benefit", 0.0)),
            sla_seconds=float(data.get("sla_seconds", 180.0)),
        )


def _chain_timestamp(value: str | None) -> datetime | None:
    # fromisoformat also accepts dates alone and silently invents midnight.
    if not isinstance(value, str) or not re.search(r"[Tt ]\d{2}", value.strip()):
        return None
    try:
        return parse_utc(value)
    except (ValueError, OverflowError):
        return None


def _delta_seconds(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return (end - start).total_seconds()


class ConsequenceLedger:
    """Append-only JSONL ledger tracking publish-to-outcome consequence chains."""

    def __init__(self, ledger_path: Path, sla_seconds: float = 180.0) -> None:
        self.ledger_path = Path(ledger_path)
        sla = float(sla_seconds)
        if not math.isfinite(sla) or sla <= 0.0:
            raise ValueError(f"ConsequenceLedger.sla_seconds must be finite and > 0, got {sla_seconds!r}")
        self.sla_seconds = sla
        self._records: list[ConsequenceChainRecord] = []
        self.reload()

    def reload(self) -> None:
        self._records = []
        if not self.ledger_path.exists():
            return
        with self.ledger_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                parsed = json.loads(stripped)
                if not isinstance(parsed, dict):
                    raise ValueError(f"Expected JSON object in consequence ledger line, got {type(parsed).__name__}")
                self._records.append(ConsequenceChainRecord.from_dict(parsed))

    def record_chain(
        self,
        *,
        capability_id: str,
        lane_id: str,
        published_utc: str,
        installed_utc: str | None = None,
        eligible_exposure_utc: str | None = None,
        decision_changed_utc: str | None = None,
        independent_outcome_utc: str | None = None,
        decision_changed: bool = False,
        independent_outcome_verified: bool = False,
        dry_run: bool = False,
        net_benefit: float = 0.0,
        chain_id: str | None = None,
    ) -> ConsequenceChainRecord:
        """Compute SLA & fail-closed effectiveness for one chain and append to JSONL."""
        cid = chain_id or (
            "chain-"
            + hashlib.sha256(
                f"{capability_id}|{lane_id}|{published_utc}|{len(self._records)}".encode("utf-8")
            ).hexdigest()[:12]
        )

        record = ConsequenceChainRecord(
            chain_id=cid,
            capability_id=capability_id,
            lane_id=lane_id,
            published_utc=published_utc,
            installed_utc=installed_utc,
            eligible_exposure_utc=eligible_exposure_utc,
            decision_changed_utc=decision_changed_utc,
            independent_outcome_utc=independent_outcome_utc,
            decision_changed=decision_changed,
            independent_outcome_verified=independent_outcome_verified,
            dry_run=dry_run,
            net_benefit=float(net_benefit),
            sla_seconds=self.sla_seconds,
        )
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record.to_dict(), sort_keys=True) + "\n")
        self._records.append(record)
        return record

    def list_all(self) -> list[ConsequenceChainRecord]:
        return list(self._records)

    def list_misses(self) -> list[ConsequenceChainRecord]:
        return [rec for rec in self._records if rec.eligible_miss]

    def list_effective(self) -> list[ConsequenceChainRecord]:
        return [rec for rec in self._records if rec.effective]

    def summary(self) -> dict[str, Any]:
        miss_counts: dict[str, int] = {}
        for rec in self._records:
            if rec.miss_reason:
                miss_counts[rec.miss_reason] = miss_counts.get(rec.miss_reason, 0) + 1
        return {
            "total": len(self._records),
            "effective_count": sum(1 for r in self._records if r.effective),
            "eligible_miss_count": sum(1 for r in self._records if r.eligible_miss),
            "within_3min_sla_count": sum(1 for r in self._records if r.within_3min_sla),
            "miss_reasons": miss_counts,
        }


def _card_in_trigger_scope(card: CapabilityBroadcastCard, trigger: ReopenTrigger) -> bool:
    if trigger.affected_globs and card.affected_globs:
        if _any_glob_overlap(trigger.affected_globs, card.affected_globs):
            return True
    if trigger.abstraction_tags and card.abstraction_tags:
        if shared_abstraction_families(trigger.abstraction_tags, card.abstraction_tags):
            return True
    if trigger.chosen_option and card.supersedes:
        chosen = normalize_tag(trigger.chosen_option)
        if any(normalize_tag(sup) == chosen for sup in card.supersedes):
            return True
    return not (trigger.affected_globs or trigger.abstraction_tags or trigger.chosen_option)


def _card_satisfies_trigger(card: CapabilityBroadcastCard, trigger: ReopenTrigger) -> bool:
    if not _card_in_trigger_scope(card, trigger):
        return False
    metrics = card.to_metrics()
    if not trigger.reopen_conditions:
        return False
    checks = [
        cond.evaluate(metrics, card.preserved_invariants)[0] for cond in trigger.reopen_conditions
    ]
    return all(checks) if trigger.match_mode == "all" else any(checks)


class CapabilityRadar:
    """Inverted-index capability radar supporting sub-5ms lane matching."""

    def __init__(
        self,
        radar_path: Path,
        consequence_ledger_path: Optional[Path] = None,
        *,
        sla_seconds: float = 180.0,
    ) -> None:
        self.radar_path = Path(radar_path)
        default_ledger = self.radar_path.with_name(f"{self.radar_path.stem}_consequences.jsonl")
        self.consequence_ledger = ConsequenceLedger(
            Path(consequence_ledger_path) if consequence_ledger_path is not None else default_ledger,
            sla_seconds=sla_seconds,
        )
        self._cards: dict[str, CapabilityBroadcastCard] = {}
        self._by_domain: dict[str, set[str]] = {}
        self._by_supersedes: dict[str, set[str]] = {}
        self._by_abstraction: dict[str, set[str]] = {}
        self._by_glob_prefix: dict[str, set[str]] = {}
        self._last_mtime_ns: int = -1
        self._last_size: int = -1
        self._last_offset: int = 0
        self._sync(force=True)

    def _clear_indices(self) -> None:
        self._cards.clear()
        self._by_domain.clear()
        self._by_supersedes.clear()
        self._by_abstraction.clear()
        self._by_glob_prefix.clear()

    def _index_card(self, card: CapabilityBroadcastCard) -> None:
        cid = card.capability_id
        self._cards[cid] = card
        for dom in card.affected_domains:
            key = normalize_tag(dom)
            if key:
                self._by_domain.setdefault(key, set()).add(cid)
        for sup in card.supersedes:
            key = normalize_tag(sup)
            if key:
                self._by_supersedes.setdefault(key, set()).add(cid)
        for tag in expand_abstraction_tags(card.abstraction_tags):
            self._by_abstraction.setdefault(tag, set()).add(cid)
        for glob_pat in card.affected_globs:
            prefix = glob_prefix_key(glob_pat)
            self._by_glob_prefix.setdefault(prefix, set()).add(cid)

    def _sync(self, *, force: bool = False) -> None:
        if not self.radar_path.exists():
            if self._cards:
                self._clear_indices()
            self._last_mtime_ns = -1
            self._last_size = -1
            self._last_offset = 0
            return
        st = self.radar_path.stat()
        if not force and st.st_mtime_ns == self._last_mtime_ns and st.st_size == self._last_size:
            return
        if force or st.st_size < self._last_size:
            self._clear_indices()
            start_offset = 0
        else:
            start_offset = self._last_offset

        with self.radar_path.open("rb") as fh:
            fh.seek(start_offset)
            chunk = fh.read()
            new_offset = fh.tell()

        if chunk:
            for raw_line in chunk.decode("utf-8").splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                parsed = json.loads(stripped)
                if not isinstance(parsed, dict):
                    raise ValueError(f"Expected JSON object in radar log line, got {type(parsed).__name__}")
                self._index_card(CapabilityBroadcastCard.from_dict(parsed))

        self._last_mtime_ns = st.st_mtime_ns
        self._last_size = st.st_size
        self._last_offset = new_offset

    def publish(self, card: CapabilityBroadcastCard) -> CapabilityBroadcastCard:
        """Append a broadcast card to the JSONL radar log and update indices immediately."""
        self.radar_path.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(card.to_dict(), sort_keys=True) + "\n").encode("utf-8")
        with self.radar_path.open("ab") as fh:
            fh.write(payload)
        self._index_card(card)
        st = self.radar_path.stat()
        self._last_mtime_ns = st.st_mtime_ns
        self._last_size = st.st_size
        self._last_offset = st.st_size
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.capability_radar",
            action="publish",
            consumer_id="capability_radar.match_lane",
            activation_mechanism="direct_call",
            effective=False,
            before="unpublished",
            after=f"published:{card.capability_id}",
            receipt_id=card.capability_id,
            ops_dir=self.radar_path.parent,
            detail={"broadcast_capability_id": card.capability_id, "domains": list(card.affected_domains)},
        )
        return card

    def list_cards(self) -> list[CapabilityBroadcastCard]:
        self._sync()
        return list(self._cards.values())

    def get(self, capability_id: str) -> CapabilityBroadcastCard | None:
        self._sync()
        return self._cards.get(capability_id)

    def match_lane(
        self,
        lane: ActiveLaneContext,
        *,
        reopen_registry: ReopenTriggerRegistry | None = None,
        now_utc: str | datetime | None = None,
        ping_ttl_seconds: float = 3600.0,
    ) -> tuple[list[RadarPing], float]:
        """Match an active lane against indexed cards & open reopen triggers in sub-5ms.

        Returns ``(pings, elapsed_ms)``. Unrelated lanes receive ``[]``.
        """
        ttl = float(ping_ttl_seconds)
        if not math.isfinite(ttl) or ttl <= 0.0:
            raise ValueError(f"ping_ttl_seconds must be finite and > 0, got {ping_ttl_seconds!r}")
        t0 = time.perf_counter()
        self._sync()

        ref_dt = parse_utc(now_utc if now_utc is not None else utc_now_iso())
        emitted_iso = ref_dt.isoformat().replace("+00:00", "Z")
        expiry_iso = (ref_dt + timedelta(seconds=ttl)).isoformat().replace(
            "+00:00", "Z"
        )

        lane_domains = {normalize_tag(d) for d in lane.open_domains if normalize_tag(d)}
        lane_impls = {normalize_tag(i) for i in lane.active_implementations if normalize_tag(i)}
        lane_expanded_tags = expand_abstraction_tags(lane.abstraction_tags)
        lane_decisions = set(lane.open_decision_ids)

        # Gather candidate capability IDs via inverted indices only (no full-scan waste).
        candidates: set[str] = set()
        for dom in lane_domains:
            candidates.update(self._by_domain.get(dom, ()))
        for impl in lane_impls:
            candidates.update(self._by_supersedes.get(impl, ()))
        for tag in lane_expanded_tags:
            candidates.update(self._by_abstraction.get(tag, ()))
        if lane.open_files:
            file_prefixes = {glob_prefix_key(fp) for fp in lane.open_files}
            file_prefixes.add("*")
            for pref in file_prefixes:
                candidates.update(self._by_glob_prefix.get(pref, ()))

        # Index relevant open reopen triggers (if provided).
        relevant_triggers: list[ReopenTrigger] = []
        if reopen_registry is not None:
            for trig in reopen_registry.list_open(ref_dt):
                if (
                    trig.decision_id in lane_decisions
                    or (lane.open_files and trig.affected_globs and _any_glob_overlap(trig.affected_globs, lane.open_files))
                    or bool(shared_abstraction_families(trig.abstraction_tags, lane.abstraction_tags))
                ):
                    relevant_triggers.append(trig)
                    for tag in trig.expanded_abstractions():
                        candidates.update(self._by_abstraction.get(tag, ()))
                    for glob_pat in trig.affected_globs:
                        candidates.update(self._by_glob_prefix.get(glob_prefix_key(glob_pat), ()))
                    if trig.chosen_option:
                        candidates.update(
                            self._by_supersedes.get(normalize_tag(trig.chosen_option), ())
                        )

        pings: list[RadarPing] = []
        for cid in sorted(candidates):
            card = self._cards[cid]
            reasons: list[str] = []
            trigger_ids: list[str] = []

            for dom in card.affected_domains:
                if normalize_tag(dom) in lane_domains:
                    reasons.append(f"domain:{dom}")
            for sup in card.supersedes:
                if normalize_tag(sup) in lane_impls:
                    reasons.append(f"supersedes:{sup}")
            shared_abs = shared_abstraction_families(card.abstraction_tags, lane.abstraction_tags)
            for fam in shared_abs:
                reasons.append(f"abstraction:{fam}")
            if lane.open_files and card.affected_globs:
                for fp in lane.open_files:
                    if any(glob_patterns_overlap(pat, fp) for pat in card.affected_globs):
                        reasons.append(f"glob:{fp}")
                        break
            for trig in relevant_triggers:
                if _card_satisfies_trigger(card, trig):
                    trigger_ids.append(trig.decision_id)
                    reasons.append(f"trigger:{trig.decision_id}")

            if not reasons:
                continue

            cmd = format_command(card.entry_command)
            summary_reasons = ",".join(dict.fromkeys(reasons))
            one_line = _single_line(
                f"[{card.capability_id} {card.measured_latency_ms:.3f}ms] {summary_reasons} -> run: {cmd}"
            )
            ping_digest = hashlib.sha256(
                f"{lane.lane_id}|{card.capability_id}|{emitted_iso}".encode("utf-8")
            ).hexdigest()[:10]
            pings.append(
                RadarPing(
                    ping_id=f"ping-{ping_digest}",
                    lane_id=lane.lane_id,
                    capability_id=card.capability_id,
                    one_line_ping=one_line,
                    runnable_command=cmd,
                    matched_reasons=tuple(dict.fromkeys(reasons)),
                    matched_trigger_ids=tuple(dict.fromkeys(trigger_ids)),
                    emitted_utc=emitted_iso,
                    expiry_utc=expiry_iso,
                )
            )

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.capability_radar",
            action="match_lane",
            consumer_id=f"lane:{lane.lane_id}",
            activation_mechanism="direct_call",
            effective=False,
            before=f"lane:{lane.lane_id}",
            after=f"pings={len(pings)}",
            receipt_id=f"match:{lane.lane_id}:{len(pings)}",
            ops_dir=self.radar_path.parent,
            detail={
                "lane_id": lane.lane_id,
                "ping_count": len(pings),
                "elapsed_ms": round(elapsed_ms, 4),
            },
        )
        return pings, elapsed_ms

    def build_capability_context_packet(
        self,
        lane: ActiveLaneContext,
        *,
        decision_boundary: str = "",
        reopen_registry: ReopenTriggerRegistry | None = None,
        health_map: dict[str, str] | None = None,
        now_utc: str | datetime | None = None,
        max_chars: int | None = 800,
    ) -> dict[str, Any]:
        """Build a ``CapabilityContextPacket.v1`` of healthy lane pings.

        Honors caller-requested ``max_chars`` (default 800; ``None`` = unbounded).
        """
        cap_chars: int | None = max(1, int(max_chars)) if max_chars is not None else None
        unhealthy = {
            "degraded",
            "disabled",
            "quarantined",
            "retired",
            "unavailable",
            "error",
            "cooling",
            "rollback_disabled",
        }
        pings, elapsed_ms = self.match_lane(
            lane, reopen_registry=reopen_registry, now_utc=now_utc
        )
        excluded_unhealthy = 0
        kept: list[RadarPing] = []
        for ping in pings:
            status = str((health_map or {}).get(ping.capability_id, "healthy")).strip().lower()
            if status in unhealthy:
                excluded_unhealthy += 1
                continue
            kept.append(ping)
        if not kept:
            _emit_epistemic_decision_effect(
                organ_id="fractalpus.epistemic.capability_radar",
                action="build_capability_context_packet",
                consumer_id=f"lane:{lane.lane_id}",
                activation_mechanism="direct_call",
                effective=False,
                before=f"pings={len(pings)}:excluded={excluded_unhealthy}",
                after="items=0:chars=0",
                receipt_id=f"ctx:{lane.lane_id}:0",
                ops_dir=self.radar_path.parent,
                detail={
                    "lane_id": lane.lane_id,
                    "items": 0,
                    "chars": 0,
                    "excluded_unhealthy": excluded_unhealthy,
                    "max_chars": cap_chars,
                },
            )
            return {
                "schema": "CapabilityContextPacket.v1",
                "decision_boundary": decision_boundary,
                "lane_id": lane.lane_id,
                "items": [],
                "excluded_unhealthy": excluded_unhealthy,
                "text": "",
                "chars": 0,
                "elapsed_ms": elapsed_ms,
            }
        header = f"[CapCtx:{decision_boundary}]" if decision_boundary else "[CapCtx]"
        lines = [header]
        items: list[dict[str, Any]] = []
        for ping in kept:
            line = f"- {ping.one_line_ping}"
            if cap_chars is not None and len("\n".join((*lines, line))) > cap_chars:
                break
            lines.append(line)
            items.append(
                {
                    "id": ping.capability_id,
                    "kind": "radar",
                    "hint": ping.runnable_command,
                    "reasons": list(ping.matched_reasons),
                }
            )
        text = "\n".join(lines)[:cap_chars] if cap_chars is not None else "\n".join(lines)
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.capability_radar",
            action="build_capability_context_packet",
            consumer_id=f"lane:{lane.lane_id}",
            activation_mechanism="direct_call",
            effective=False,
            before=f"pings={len(pings)}:excluded={excluded_unhealthy}",
            after=f"items={len(items)}:chars={len(text)}",
            receipt_id=f"ctx:{lane.lane_id}:{len(items)}",
            ops_dir=self.radar_path.parent,
            detail={
                "lane_id": lane.lane_id,
                "items": len(items),
                "chars": len(text),
                "excluded_unhealthy": excluded_unhealthy,
                "max_chars": cap_chars,
            },
        )
        return {
            "schema": "CapabilityContextPacket.v1",
            "decision_boundary": decision_boundary,
            "lane_id": lane.lane_id,
            "items": items,
            "excluded_unhealthy": excluded_unhealthy,
            "text": text,
            "chars": len(text),
            "elapsed_ms": elapsed_ms,
        }

    def record_consequence(self, **kwargs: Any) -> ConsequenceChainRecord:
        chain = self.consequence_ledger.record_chain(**kwargs)
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.capability_radar",
            action="record_consequence",
            consumer_id=f"lane:{chain.lane_id}",
            activation_mechanism="direct_call",
            effective=bool(chain.effective),
            provenance="dry_run" if chain.dry_run else "live_execution",
            before=f"cap:{chain.capability_id}:dry_run={chain.dry_run}",
            after=f"effective={chain.effective}:miss={chain.miss_reason}",
            receipt_id=chain.chain_id,
            ops_dir=self.consequence_ledger.ledger_path.parent,
            detail={
                "chain_id": chain.chain_id,
                "target_capability_id": chain.capability_id,
                "lane_id": chain.lane_id,
                "effective": chain.effective,
                "dry_run": chain.dry_run,
                "miss_reason": chain.miss_reason,
                "within_3min_sla": chain.within_3min_sla,
            },
        )
        return chain

    def reconcile_degraded_organs_state(
        self,
        state_path: Path | str | None = None,
        *,
        dry_run: bool = False,
    ) -> DegradedOrganReconcileReport:
        """Reconcile degraded-organ state file alongside this radar store."""
        target = (
            Path(state_path)
            if state_path is not None
            else self.radar_path.parent / "degraded_organs.json"
        )
        return reconcile_degraded_organs(target, dry_run=dry_run)


def _any_glob_overlap(patterns: Iterable[str], files: Iterable[str]) -> bool:
    for pat in patterns:
        for fp in files:
            if glob_patterns_overlap(pat, fp):
                return True
    return False


def run_null_work_falsification_probe(store_dir: Path) -> dict[str, Any]:
    """Verify idle broadcasts, unacted pings, dry-runs, and unrelated lanes never earn effective=True."""
    store_dir = Path(store_dir)
    store_dir.mkdir(parents=True, exist_ok=True)
    radar = CapabilityRadar(
        store_dir / "radar_null_probe.jsonl",
        store_dir / "consequences_null_probe.jsonl",
    )

    pub = "2026-12-25T12:00:00Z"
    inst = "2026-12-25T12:00:30Z"
    exp_ok = "2026-12-25T12:01:00Z"
    exp_late = "2026-12-25T12:05:00Z"
    dec_ok = "2026-12-25T12:01:30Z"
    out_ok = "2026-12-25T12:02:00Z"

    radar.publish(
        CapabilityBroadcastCard(
            capability_id="probe-cap-1",
            measured_latency_ms=0.1,
            entry_command="probe-bin --check",
            affected_domains=("quality_gates",),
            supersedes=("slow_py_gate",),
            published_utc=pub,
            affected_globs=("fractalpus/gates/*.py",),
            abstraction_tags=("quality_gates",),
        )
    )

    unrelated = ActiveLaneContext(
        lane_id="docs-unrelated",
        open_files=("docs/changelog.md",),
        open_domains=("documentation",),
        abstraction_tags=("prose",),
    )
    unrelated_pings, _ = radar.match_lane(unrelated, now_utc=exp_ok)

    cases: list[dict[str, Any]] = [
        {
            "case": "unrelated_lane_zero_spam",
            "effective": False,
            "ping_count": len(unrelated_pings),
            "expected_reason": "zero_pings",
            "reason": "zero_pings" if len(unrelated_pings) == 0 else "unexpected_spam",
            "ok": len(unrelated_pings) == 0,
        }
    ]

    probe_specs = [
        (
            "idle_broadcast",
            {
                "installed_utc": inst,
                "eligible_exposure_utc": None,
                "decision_changed": False,
                "independent_outcome_verified": False,
                "dry_run": False,
                "net_benefit": 10.0,
            },
            "not_exposed",
        ),
        (
            "exposed_after_sla",
            {
                "installed_utc": inst,
                "eligible_exposure_utc": exp_late,
                "decision_changed_utc": exp_late,
                "decision_changed": True,
                "independent_outcome_verified": True,
                "dry_run": False,
                "net_benefit": 10.0,
            },
            "exposed_after_sla",
        ),
        (
            "unacted_ping",
            {
                "installed_utc": inst,
                "eligible_exposure_utc": exp_ok,
                "decision_changed": False,
                "independent_outcome_verified": True,
                "dry_run": False,
                "net_benefit": 10.0,
            },
            "unacted_ping",
        ),
        (
            "dry_run_only",
            {
                "installed_utc": inst,
                "eligible_exposure_utc": exp_ok,
                "decision_changed_utc": dec_ok,
                "independent_outcome_utc": out_ok,
                "decision_changed": True,
                "independent_outcome_verified": True,
                "dry_run": True,
                "net_benefit": 10.0,
            },
            "dry_run_only",
        ),
        (
            "outcome_unverified",
            {
                "installed_utc": inst,
                "eligible_exposure_utc": exp_ok,
                "decision_changed_utc": dec_ok,
                "decision_changed": True,
                "independent_outcome_verified": False,
                "dry_run": False,
                "net_benefit": 10.0,
            },
            "outcome_unverified",
        ),
        (
            "non_positive_net_benefit",
            {
                "installed_utc": inst,
                "eligible_exposure_utc": exp_ok,
                "decision_changed_utc": dec_ok,
                "independent_outcome_utc": out_ok,
                "decision_changed": True,
                "independent_outcome_verified": True,
                "dry_run": False,
                "net_benefit": 0.0,
            },
            "non_positive_net_benefit",
        ),
    ]

    effective_count = 0
    for name, kwargs, expected_reason in probe_specs:
        rec = radar.record_consequence(
            capability_id="probe-cap-1",
            lane_id=f"lane-{name}",
            published_utc=pub,
            **kwargs,
        )
        if rec.effective:
            effective_count += 1
        cases.append(
            {
                "case": name,
                "effective": rec.effective,
                "eligible_miss": rec.eligible_miss,
                "reason": rec.miss_reason,
                "expected_reason": expected_reason,
                "ok": (not rec.effective) and rec.eligible_miss and rec.miss_reason == expected_reason,
            }
        )

    passed = effective_count == 0 and all(item["ok"] for item in cases)
    return {
        "module": "capability_radar",
        "passed": passed,
        "effective_count": effective_count,
        "cases": cases,
    }
