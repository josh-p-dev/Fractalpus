"""Heterarchy Decision-Lease Engine (--topology heterarchy, Epic #1227).

Pure-stdlib, PYTHONPATH=""-safe implementation of:
- Non-transitive overlapping AuthorityGraph
- Deterministic Evidence ranking
- Append-only JSONL EventLog & DecisionEvent
- Context-managed DecisionLease with generation fencing and single-handoff expiry
- Chronological replay_decision()
- Demo and Crash-the-Coronation runners
- CLI entry point
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import sys
import time
from typing import Any, Optional

EVIDENCE_RANKS: dict[str, int] = {
    "hunch": 1,
    "one_sided_repro": 2,
    "both_sides_check": 3,
}


class StaleLeaseError(RuntimeError):
    """Raised when a former owner or stale generation attempts to settle a decision."""


class LeaseExpiredError(RuntimeError):
    """Raised when a lease has expired without resolution."""


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _digest_str(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class Evidence:
    """Typed evidence supporting a claim or authority transfer."""

    kind: str
    summary: str
    peer_id: str
    digest: str = ""

    def __post_init__(self) -> None:
        if self.kind not in EVIDENCE_RANKS:
            raise ValueError(
                f"Invalid evidence kind {self.kind!r}; expected one of {sorted(EVIDENCE_RANKS)}"
            )

    def rank_key(self) -> tuple[int, str]:
        """Deterministic comparison key (higher wins)."""
        score = EVIDENCE_RANKS[self.kind]
        tie = self.digest if self.digest else self.peer_id
        return (score, tie)


class AuthorityGraph:
    """Non-transitive overlapping authority graph keyed by domain."""

    def __init__(self) -> None:
        self._domains: dict[str, dict[str, Any]] = {}

    def set_lead(
        self,
        domain: str,
        leader: str,
        followers: list[str],
        reason: str = "",
    ) -> None:
        self._domains[domain] = {
            "leader": leader,
            "followers": list(followers),
            "reason": reason,
        }

    def leader_for(self, domain: str) -> Optional[str]:
        entry = self._domains.get(domain)
        return entry["leader"] if entry is not None else None

    def leads(self, a: str, b: str, domain: str) -> bool:
        entry = self._domains.get(domain)
        if entry is None:
            return False
        return entry["leader"] == a and b in entry["followers"]

    def overlaps(self) -> dict[str, list[str]]:
        """Map each peer to the domains in which it participates (leader or follower)."""
        peer_domains: dict[str, list[str]] = {}
        for domain, entry in self._domains.items():
            participants = [entry["leader"], *entry["followers"]]
            for peer in participants:
                domains = peer_domains.setdefault(peer, [])
                if domain not in domains:
                    domains.append(domain)
        return {peer: sorted(domains) for peer, domains in sorted(peer_domains.items())}

    def to_dict(self) -> dict[str, Any]:
        return {
            "domains": {k: dict(v, followers=list(v["followers"])) for k, v in self._domains.items()},
            "overlaps": self.overlaps(),
        }


def build_default_heterarchy_graph() -> AuthorityGraph:
    """Build a graph proving 3 overlapping relationships alive with zero global total rank."""
    graph = AuthorityGraph()
    graph.set_lead(
        "wire_format",
        "A",
        ["B"],
        reason="A owns framing and serialization invariants",
    )
    graph.set_lead(
        "crash_recovery",
        "B",
        ["A"],
        reason="B owns WAL replay and crash-recovery guarantees",
    )
    graph.set_lead(
        "backward_compatibility",
        "C",
        ["A", "B"],
        reason="C owns legacy client compatibility contract",
    )
    return graph


@dataclass(frozen=True)
class DecisionEvent:
    """Single immutable event in the append-only decision log."""

    timestamp: str
    event_type: str
    question_id: str
    actor: str
    generation: int
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "event_type": self.event_type,
            "question_id": self.question_id,
            "actor": self.actor,
            "generation": self.generation,
            "details": dict(self.details),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DecisionEvent:
        return cls(
            timestamp=str(data["timestamp"]),
            event_type=str(data["event_type"]),
            question_id=str(data["question_id"]),
            actor=str(data["actor"]),
            generation=int(data["generation"]),
            details=dict(data.get("details") or {}),
        )


class EventLog:
    """Append-only JSONL-serializable log of DecisionEvent records."""

    def __init__(self, events: Optional[list[DecisionEvent]] = None) -> None:
        self._events: list[DecisionEvent] = list(events) if events else []

    def __len__(self) -> int:
        return len(self._events)

    def __iter__(self):
        return iter(self._events)

    def append(
        self,
        event_type: str,
        question_id: str,
        actor: str,
        generation: int,
        details: Optional[dict[str, Any]] = None,
        timestamp: Optional[str] = None,
    ) -> DecisionEvent:
        event = DecisionEvent(
            timestamp=timestamp or _now_iso(),
            event_type=event_type,
            question_id=question_id,
            actor=actor,
            generation=generation,
            details=dict(details or {}),
        )
        self._events.append(event)
        return event

    def to_list(self) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self._events]

    def to_jsonl(self) -> str:
        return "\n".join(json.dumps(e.to_dict(), sort_keys=True) for e in self._events) + (
            "\n" if self._events else ""
        )

    @classmethod
    def from_jsonl(cls, text: str) -> EventLog:
        events: list[DecisionEvent] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            events.append(DecisionEvent.from_dict(json.loads(line)))
        return cls(events)


class DecisionLease:
    """Context-managed, generation-fenced decision lease for heterarchic councils."""

    def __init__(
        self,
        question_id: str,
        owner: str,
        affected_peers: list[str],
        reason: str = "",
        settling_check: str = "",
        evidence_score: int = 1,
        owner_digest_or_id: str = "",
        ttl_seconds: float = 30.0,
        disable_authority_transfer: bool = False,
        log: Optional[EventLog] = None,
    ) -> None:
        self.question_id = question_id
        self.owner = owner
        self.affected_peers = list(affected_peers)
        self.reason = reason
        self.settling_check = settling_check
        self.evidence_score = evidence_score
        self.owner_digest_or_id = owner_digest_or_id or owner
        self.generation = 1
        self.ttl_seconds = ttl_seconds
        self.expires_at = time.monotonic() + ttl_seconds
        self.council_active = False
        self.status = "open"
        self.disable_authority_transfer = disable_authority_transfer
        self.handoff_used = False
        self.log = log if log is not None else EventLog()
        self.decision: Optional[dict[str, Any]] = None
        self.previous_owners: list[str] = []

    def transfer_if_stronger(self, new_owner: str, evidence: Evidence) -> bool:
        """Transfer ownership if the challenger presents strictly stronger evidence."""
        if self.disable_authority_transfer:
            self.log.append(
                event_type="transfer_skipped_ablation",
                question_id=self.question_id,
                actor=new_owner,
                generation=self.generation,
                details={
                    "current_owner": self.owner,
                    "evidence_kind": evidence.kind,
                    "summary": evidence.summary,
                },
            )
            return False

        current_key = (self.evidence_score, self.owner_digest_or_id)
        challenger_key = evidence.rank_key()
        if challenger_key > current_key:
            old_owner = self.owner
            self.previous_owners.append(old_owner)
            self.generation += 1
            self.owner = new_owner
            self.evidence_score = challenger_key[0]
            self.owner_digest_or_id = challenger_key[1]
            self.reason = evidence.summary
            self.status = "transferred"
            self.log.append(
                event_type="lease_transferred",
                question_id=self.question_id,
                actor=new_owner,
                generation=self.generation,
                details={
                    "from_owner": old_owner,
                    "to_owner": new_owner,
                    "evidence_kind": evidence.kind,
                    "evidence_score": challenger_key[0],
                    "digest": evidence.digest,
                    "summary": evidence.summary,
                },
            )
            return True
        return False

    def submit_decision(
        self,
        actor: str,
        decision: dict[str, Any],
        generation: Optional[int] = None,
        check_passed: bool = True,
    ) -> dict[str, Any]:
        """Settle the lease if actor and generation match the active owner."""
        if actor != self.owner or (generation is not None and generation != self.generation):
            self.log.append(
                event_type="late_decision_rejected",
                question_id=self.question_id,
                actor=actor,
                generation=generation if generation is not None else -1,
                details={
                    "expected_owner": self.owner,
                    "expected_generation": self.generation,
                    "reason": "stale_owner_or_generation",
                },
            )
            raise StaleLeaseError(
                f"Rejected decision from {actor!r} (gen={generation}); "
                f"active owner is {self.owner!r} (gen={self.generation})"
            )

        self.decision = dict(decision)
        self.log.append(
            event_type="decision_submitted",
            question_id=self.question_id,
            actor=actor,
            generation=self.generation,
            details={
                "check_passed": check_passed,
                "decision": dict(decision),
            },
        )
        if check_passed:
            self.status = "resolved"
        return self.decision

    def expire_or_handoff(
        self,
        fallback_peer: Optional[str] = None,
        evidence: Optional[Evidence] = None,
    ) -> str:
        """Handle lease expiry with at most one handoff; otherwise block and dissolve."""
        if (
            self.status != "resolved"
            and not self.handoff_used
            and fallback_peer
            and not self.disable_authority_transfer
        ):
            old_owner = self.owner
            self.previous_owners.append(old_owner)
            self.handoff_used = True
            self.generation += 1
            self.owner = fallback_peer
            self.expires_at = time.monotonic() + self.ttl_seconds
            if evidence is not None:
                score, tie = evidence.rank_key()
                self.evidence_score = score
                self.owner_digest_or_id = tie
                self.reason = evidence.summary
            self.status = "transferred"
            self.log.append(
                event_type="lease_handoff_on_expiry",
                question_id=self.question_id,
                actor=fallback_peer,
                generation=self.generation,
                details={
                    "from_owner": old_owner,
                    "to_owner": fallback_peer,
                    "evidence_kind": evidence.kind if evidence is not None else None,
                },
            )
            return "handed_off"

        self.status = "blocked"
        self.council_active = False
        self.log.append(
            event_type="lease_blocked_on_expiry",
            question_id=self.question_id,
            actor=self.owner,
            generation=self.generation,
            details={"handoff_used": self.handoff_used},
        )
        return "blocked"

    def __enter__(self) -> DecisionLease:
        self.council_active = True
        self.log.append(
            event_type="council_formed",
            question_id=self.question_id,
            actor=self.owner,
            generation=self.generation,
            details={
                "affected_peers": list(self.affected_peers),
                "reason": self.reason,
                "settling_check": self.settling_check,
            },
        )
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        if self.status == "resolved":
            self.log.append(
                event_type="contract_published",
                question_id=self.question_id,
                actor=self.owner,
                generation=self.generation,
                details={"decision": dict(self.decision) if self.decision else {}},
            )
            self.log.append(
                event_type="dependents_woken",
                question_id=self.question_id,
                actor=self.owner,
                generation=self.generation,
                details={"affected_peers": list(self.affected_peers)},
            )
            self.log.append(
                event_type="council_dissolved",
                question_id=self.question_id,
                actor=self.owner,
                generation=self.generation,
                details={"outcome": "resolved"},
            )
            self.council_active = False
        elif time.monotonic() >= self.expires_at or self.status == "open":
            if self.status != "blocked":
                self.status = "blocked"
            self.log.append(
                event_type="council_dissolved",
                question_id=self.question_id,
                actor=self.owner,
                generation=self.generation,
                details={"outcome": self.status},
            )
            self.council_active = False
        return False


def replay_decision(log: EventLog) -> dict[str, Any]:
    """Produce a deterministic chronological narrative from an EventLog."""
    events = list(log)
    question_id = events[0].question_id if events else ""
    narrative: list[str] = []
    dissolved_at: Optional[str] = None

    for ev in events:
        d = ev.details
        if ev.event_type == "council_formed":
            peers = ", ".join(d.get("affected_peers") or [])
            narrative.append(
                f"[{ev.timestamp}] Council formed for {ev.question_id}: "
                f"{ev.actor} leads [{peers}] (gen {ev.generation}) - {d.get('reason', '')}"
            )
        elif ev.event_type == "lease_transferred":
            narrative.append(
                f"[{ev.timestamp}] Authority transferred {d.get('from_owner')} -> {d.get('to_owner')} "
                f"(gen {ev.generation}) on {d.get('evidence_kind')}: {d.get('summary', '')}"
            )
        elif ev.event_type == "transfer_skipped_ablation":
            narrative.append(
                f"[{ev.timestamp}] Transfer skipped (ablation) for {ev.actor} "
                f"vs {d.get('current_owner')} (gen {ev.generation})"
            )
        elif ev.event_type == "late_decision_rejected":
            narrative.append(
                f"[{ev.timestamp}] Late decision from {ev.actor} (gen {ev.generation}) rejected; "
                f"active owner is {d.get('expected_owner')} (gen {d.get('expected_generation')})"
            )
        elif ev.event_type == "lease_handoff_on_expiry":
            narrative.append(
                f"[{ev.timestamp}] Expiry handoff {d.get('from_owner')} -> {d.get('to_owner')} "
                f"(gen {ev.generation})"
            )
        elif ev.event_type == "lease_blocked_on_expiry":
            narrative.append(
                f"[{ev.timestamp}] Lease blocked on expiry under {ev.actor} (gen {ev.generation})"
            )
        elif ev.event_type == "decision_submitted":
            narrative.append(
                f"[{ev.timestamp}] Decision submitted by {ev.actor} (gen {ev.generation}) "
                f"(check_passed={d.get('check_passed')})"
            )
        elif ev.event_type == "contract_published":
            narrative.append(
                f"[{ev.timestamp}] Contract published by {ev.actor} (gen {ev.generation})"
            )
        elif ev.event_type == "dependents_woken":
            peers = ", ".join(d.get("affected_peers") or [])
            narrative.append(
                f"[{ev.timestamp}] Dependents woken: [{peers}]"
            )
        elif ev.event_type == "council_dissolved":
            dissolved_at = ev.timestamp
            narrative.append(
                f"[{ev.timestamp}] Council dissolved (outcome={d.get('outcome')}); "
                f"last manager ceased to be necessary"
            )
        else:
            narrative.append(
                f"[{ev.timestamp}] {ev.event_type} by {ev.actor} (gen {ev.generation})"
            )

    return {
        "events_count": len(events),
        "question_id": question_id,
        "narrative": narrative,
        "dissolved_at": dissolved_at,
    }


def run_demo(disable_authority_transfer: bool = False) -> dict[str, Any]:
    """Run a clean heterarchy decision-lease demonstration."""
    graph = build_default_heterarchy_graph()
    log = EventLog()
    with DecisionLease(
        question_id="q-wire-v2",
        owner="A",
        affected_peers=["B", "C"],
        reason="A leads wire_format",
        settling_check="dual_side_frame_roundtrip",
        evidence_score=EVIDENCE_RANKS["hunch"],
        owner_digest_or_id=_digest_str("initial-A-hunch"),
        disable_authority_transfer=disable_authority_transfer,
        log=log,
    ) as lease:
        ev_b = Evidence(
            kind="both_sides_check",
            summary="B reproduced crash recovery + wire framing mismatch on both sides",
            peer_id="B",
            digest=_digest_str("B-both-sides-repro"),
        )
        transferred = lease.transfer_if_stronger("B", ev_b)
        decision_payload = {
            "framing": "length-prefixed-v2",
            "wal_sync": "before-ack",
            "legacy_compat": "adapter-v1",
        }
        lease.submit_decision(
            actor=lease.owner,
            decision=decision_payload,
            generation=lease.generation,
            check_passed=True,
        )

    return {
        "question_id": lease.question_id,
        "final_owner": lease.owner,
        "final_generation": lease.generation,
        "transferred": transferred,
        "council_active": lease.council_active,
        "authority_transfer_disabled": disable_authority_transfer,
        "status": lease.status,
        "graph": graph.to_dict(),
        "replay": replay_decision(log),
        "events": log.to_list(),
    }


def run_crash_coronation(disable_authority_transfer: bool = False) -> dict[str, Any]:
    """Simulate interrupting the active owner, transferring, rejecting late writes, and dissolving."""
    graph = build_default_heterarchy_graph()
    log = EventLog()
    valid_decisions_count = 0
    rejected_late_decisions = 0
    unrelated_work_completed = False

    with DecisionLease(
        question_id="q-crash-coronation",
        owner="A",
        affected_peers=["B", "C"],
        reason="A initially leads wire_format",
        settling_check="crash_replay_and_compat_suite",
        evidence_score=EVIDENCE_RANKS["one_sided_repro"],
        owner_digest_or_id=_digest_str("A-one-sided"),
        disable_authority_transfer=disable_authority_transfer,
        log=log,
    ) as lease:
        stale_gen = lease.generation
        # A is interrupted; B presents stronger evidence and takes the lease.
        ev_b = Evidence(
            kind="both_sides_check",
            summary="B verified crash-recovery and backward-compat repro after A stall",
            peer_id="B",
            digest=_digest_str("B-stronger-check"),
        )
        lease.transfer_if_stronger("B", ev_b)

        # Deliver A's late decision from the stale generation.
        try:
            lease.submit_decision(
                actor="A",
                decision={"framing": "stale-A-proposal"},
                generation=stale_gen,
                check_passed=True,
            )
            valid_decisions_count += 1
        except StaleLeaseError:
            rejected_late_decisions += 1

        # Unrelated work continues cleanly while the lease is resolved by the active owner.
        unrelated_work_completed = True

        # Active owner settles the decision.
        lease.submit_decision(
            actor=lease.owner,
            decision={"framing": "safe-v2", "recovery": "wal-verified"},
            generation=lease.generation,
            check_passed=True,
        )
        valid_decisions_count += 1

    return {
        "valid_decisions_count": valid_decisions_count,
        "rejected_late_decisions": rejected_late_decisions,
        "unrelated_work_completed": unrelated_work_completed,
        "council_active": lease.council_active,
        "authority_transfer_disabled": disable_authority_transfer,
        "graph": graph.to_dict(),
        "replay": replay_decision(log),
        "events": log.to_list(),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Heterarchy Decision-Lease Engine")
    parser.add_argument("--demo", action="store_true", help="Run the heterarchy lease demo")
    parser.add_argument(
        "--crash-test",
        action="store_true",
        help="Run the Crash-the-Coronation simulation",
    )
    parser.add_argument(
        "--disable-authority-transfer",
        action="store_true",
        help="Disable authority transfers (ablation mode)",
    )
    parser.add_argument(
        "--replay",
        type=str,
        default=None,
        help="Path to a JSONL event log file to replay",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    result: Optional[dict[str, Any]] = None
    if args.replay:
        text = Path(args.replay).read_text(encoding="utf-8")
        log = EventLog.from_jsonl(text)
        result = replay_decision(log)
    elif args.crash_test:
        result = run_crash_coronation(
            disable_authority_transfer=args.disable_authority_transfer
        )
    elif args.demo:
        result = run_demo(disable_authority_transfer=args.disable_authority_transfer)
    else:
        result = run_demo(disable_authority_transfer=args.disable_authority_transfer)

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        replay = result.get("replay", result)
        for line in replay.get("narrative", []):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
