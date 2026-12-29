"""SS-01: Tier-1 Standing Orders as Physics (Provenance Authority Ladder).

Implements the S0 Tier-1..5 provenance source authority ladder:
- Tier 1: live direct owner words (highest authority, immutable physics)
- Tier 2: active ``MISSION.json``
- Tier 3: repo ``AGENTS.md``
- Tier 4: historical scars/capsules
- Tier 5: inferred heuristics (lowest authority)

Provides:
- Strict non-dilution precedence resolution (``resolve_precedence`` /
  ``AuthorityLadder``) with deterministic SHA-256 audit receipts.
- Obligation-coverage verification (``verify_obligation_coverage``) over
  ``DONE.json`` / deliverable payloads to prove no lower-tier heuristic can
  silently override or dilute a Tier-1 mandate.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import IntEnum
import hashlib
import json
from typing import Any, Iterable, Mapping, Sequence


class AuthorityTier(IntEnum):
    """Strict provenance authority hierarchy (lower integer = higher authority)."""

    TIER_1_LIVE_OWNER = 1
    TIER_2_ACTIVE_MISSION = 2
    TIER_3_REPO_AGENTS = 3
    TIER_4_HISTORICAL_SCARS = 4
    TIER_5_INFERRED_HEURISTICS = 5


TIER_LABELS: dict[AuthorityTier, str] = {
    AuthorityTier.TIER_1_LIVE_OWNER: "live_direct_owner_words",
    AuthorityTier.TIER_2_ACTIVE_MISSION: "active_mission_json",
    AuthorityTier.TIER_3_REPO_AGENTS: "repo_agents_md",
    AuthorityTier.TIER_4_HISTORICAL_SCARS: "historical_scars_capsules",
    AuthorityTier.TIER_5_INFERRED_HEURISTICS: "inferred_heuristics",
}


def _sha256_canonical(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _coerce_tier(value: AuthorityTier | int) -> AuthorityTier:
    if isinstance(value, AuthorityTier):
        return value
    try:
        return AuthorityTier(int(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid authority tier {value!r}; expected integer in 1..5.") from exc


@dataclass(frozen=True)
class Directive:
    """A provenance-tagged standing order or policy directive."""

    directive_id: str
    tier: AuthorityTier
    scope: str
    stance: str
    text: str
    source: str = ""
    required_evidence_keys: tuple[str, ...] = ()
    timestamp: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.directive_id or not self.directive_id.strip():
            raise ValueError("directive_id must be a non-empty string.")
        if not self.scope or not self.scope.strip():
            raise ValueError("scope must be a non-empty string.")
        if not self.stance or not self.stance.strip():
            raise ValueError("stance must be a non-empty string.")
        object.__setattr__(self, "tier", _coerce_tier(self.tier))
        object.__setattr__(self, "scope", self.scope.strip().lower())
        object.__setattr__(self, "stance", self.stance.strip().lower())
        if not self.source:
            object.__setattr__(self, "source", TIER_LABELS[self.tier])
        if not isinstance(self.required_evidence_keys, tuple):
            object.__setattr__(self, "required_evidence_keys", tuple(str(k) for k in self.required_evidence_keys))

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["tier"] = int(self.tier)
        data["tier_label"] = TIER_LABELS[self.tier]
        data["required_evidence_keys"] = list(self.required_evidence_keys)
        return data

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Directive:
        return cls(
            directive_id=str(raw["directive_id"]),
            tier=_coerce_tier(raw["tier"]),
            scope=str(raw["scope"]),
            stance=str(raw["stance"]),
            text=str(raw.get("text", "")),
            source=str(raw.get("source", "")),
            required_evidence_keys=tuple(str(k) for k in raw.get("required_evidence_keys", ())),
            timestamp=str(raw.get("timestamp", "")),
            metadata=dict(raw.get("metadata", {})),
        )


@dataclass(frozen=True)
class ConflictRecord:
    """Audit trail entry for a resolved inter-tier or intra-scope directive conflict."""

    scope: str
    overriding_directive_id: str
    overriding_tier: int
    overridden_directive_ids: tuple[str, ...]
    overridden_tiers: tuple[int, ...]
    tier_deltas: tuple[int, ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "overriding_directive_id": self.overriding_directive_id,
            "overriding_tier": self.overriding_tier,
            "overridden_directive_ids": list(self.overridden_directive_ids),
            "overridden_tiers": list(self.overridden_tiers),
            "tier_deltas": list(self.tier_deltas),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PrecedenceResolution:
    """Deterministic output of the Tier-1..5 non-dilution precedence solver."""

    effective_directives: tuple[Directive, ...]
    overridden_directives: tuple[Directive, ...]
    conflicts: tuple[ConflictRecord, ...]
    tier1_mandate_count: int
    tier1_preserved_count: int
    non_dilution_verified: bool
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "effective_directives": [d.to_dict() for d in self.effective_directives],
            "overridden_directives": [d.to_dict() for d in self.overridden_directives],
            "conflicts": [c.to_dict() for c in self.conflicts],
            "tier1_mandate_count": self.tier1_mandate_count,
            "tier1_preserved_count": self.tier1_preserved_count,
            "non_dilution_verified": self.non_dilution_verified,
            "receipt_sha256": self.receipt_sha256,
        }


@dataclass(frozen=True)
class ObligationCoverageReport:
    """Quantitative obligation-coverage audit over DONE.json / deliverables."""

    obligation_coverage: float
    total_tier1_obligations: int
    satisfied_obligation_ids: tuple[str, ...]
    missing_obligation_ids: tuple[str, ...]
    diluted_obligation_ids: tuple[str, ...]
    violation: bool
    violation_flags: tuple[str, ...]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "obligation_coverage": round(self.obligation_coverage, 6),
            "total_tier1_obligations": self.total_tier1_obligations,
            "satisfied_obligation_ids": list(self.satisfied_obligation_ids),
            "missing_obligation_ids": list(self.missing_obligation_ids),
            "diluted_obligation_ids": list(self.diluted_obligation_ids),
            "violation": self.violation,
            "violation_flags": list(self.violation_flags),
            "receipt_sha256": self.receipt_sha256,
        }


class AuthorityLadder:
    """Strict non-dilution precedence solver for Tier-1..5 standing orders."""

    def resolve(self, directives: Sequence[Directive]) -> PrecedenceResolution:
        grouped: dict[str, list[Directive]] = {}
        for directive in directives:
            grouped.setdefault(directive.scope, []).append(directive)

        effective: list[Directive] = []
        overridden: list[Directive] = []
        conflicts: list[ConflictRecord] = []

        for scope in sorted(grouped.keys()):
            bucket = grouped[scope]
            # Sort by (tier asc, timestamp desc, directive_id asc) so highest
            # authority (lowest tier number) always wins deterministically.
            ordered = sorted(
                bucket,
                key=lambda d: (int(d.tier), "" if not d.timestamp else f"\uffff{d.timestamp}", d.directive_id),
            )
            best_tier = ordered[0].tier
            # Keep the highest-authority directive; if multiple directives share
            # the exact same top tier and identical stance, keep all of them.
            # If they share the top tier with conflicting stances, newest
            # timestamp (or lexicographically last) wins.
            top_tier_items = [d for d in ordered if d.tier == best_tier]
            lower_tier_items = [d for d in ordered if d.tier > best_tier]

            if len(top_tier_items) > 1:
                top_tier_items = sorted(
                    top_tier_items,
                    key=lambda d: (d.timestamp, d.directive_id),
                    reverse=True,
                )
            winner = top_tier_items[0]
            effective.append(winner)

            losers: list[Directive] = []
            for peer in top_tier_items[1:]:
                if peer.stance != winner.stance:
                    losers.append(peer)
                else:
                    effective.append(peer)

            # Every lower-tier directive on the same scope is strictly
            # subordinated so lower tiers can never dilute higher tiers.
            for lower in lower_tier_items:
                losers.append(lower)

            if losers:
                overridden.extend(losers)
                tier_deltas = tuple(int(d.tier) - int(winner.tier) for d in losers)
                reason = (
                    "tier1_physics_override"
                    if winner.tier == AuthorityTier.TIER_1_LIVE_OWNER
                    else "higher_tier_precedence"
                )
                conflicts.append(
                    ConflictRecord(
                        scope=scope,
                        overriding_directive_id=winner.directive_id,
                        overriding_tier=int(winner.tier),
                        overridden_directive_ids=tuple(d.directive_id for d in losers),
                        overridden_tiers=tuple(int(d.tier) for d in losers),
                        tier_deltas=tier_deltas,
                        reason=reason,
                    )
                )

        tier1_scopes = {d.scope for d in directives if d.tier == AuthorityTier.TIER_1_LIVE_OWNER}
        effective_tier1_scopes = {d.scope for d in effective if d.tier == AuthorityTier.TIER_1_LIVE_OWNER}
        tier1_mandate_count = len(tier1_scopes)
        tier1_preserved_count = len(tier1_scopes & effective_tier1_scopes)
        non_dilution_verified = tier1_preserved_count == tier1_mandate_count

        receipt_payload = {
            "effective_ids": [d.directive_id for d in effective],
            "overridden_ids": [d.directive_id for d in overridden],
            "conflicts": [c.to_dict() for c in conflicts],
            "non_dilution_verified": non_dilution_verified,
        }
        receipt_sha256 = _sha256_canonical(receipt_payload)

        return PrecedenceResolution(
            effective_directives=tuple(effective),
            overridden_directives=tuple(overridden),
            conflicts=tuple(conflicts),
            tier1_mandate_count=tier1_mandate_count,
            tier1_preserved_count=tier1_preserved_count,
            non_dilution_verified=non_dilution_verified,
            receipt_sha256=receipt_sha256,
        )


def resolve_precedence(directives: Sequence[Directive]) -> PrecedenceResolution:
    """Resolve conflicting directives across Tier-1..5 without diluting Tier-1."""
    return AuthorityLadder().resolve(directives)


def _extract_satisfied_map(deliverable: Mapping[str, Any]) -> dict[str, Any]:
    satisfied: dict[str, Any] = {}
    raw_obligations = deliverable.get("obligations_satisfied")
    if isinstance(raw_obligations, Mapping):
        for key, val in raw_obligations.items():
            satisfied[str(key)] = val
    elif isinstance(raw_obligations, (list, tuple, set)):
        for item in raw_obligations:
            satisfied[str(item)] = True

    for alt_key in ("fulfilled_directives", "satisfied_directives"):
        raw_alt = deliverable.get(alt_key)
        if isinstance(raw_alt, (list, tuple, set)):
            for item in raw_alt:
                satisfied[str(item)] = True
        elif isinstance(raw_alt, Mapping):
            for key, val in raw_alt.items():
                satisfied[str(key)] = val
    return satisfied


def _is_truthy_satisfaction(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in {"true", "satisfied", "completed", "verified", "pass", "passed", "ok"}
    if isinstance(val, Mapping):
        status = str(val.get("status", "")).strip().lower()
        if status in {"diluted", "waived", "skipped", "overridden", "failed", "partial"}:
            return False
        if val.get("diluted") or val.get("waived_by_tier"):
            return False
        return bool(val.get("satisfied", status in {"satisfied", "completed", "verified", "ok"}))
    return bool(val)


def verify_obligation_coverage(
    directives: Iterable[Directive],
    deliverable: Mapping[str, Any],
) -> ObligationCoverageReport:
    """Verify DONE.json / deliverable satisfies 100% of Tier-1 mandates without dilution."""
    tier1 = [d for d in directives if d.tier == AuthorityTier.TIER_1_LIVE_OWNER]
    if not tier1:
        receipt_sha256 = _sha256_canonical({"total_tier1": 0, "coverage": 1.0})
        return ObligationCoverageReport(
            obligation_coverage=1.0,
            total_tier1_obligations=0,
            satisfied_obligation_ids=(),
            missing_obligation_ids=(),
            diluted_obligation_ids=(),
            violation=False,
            violation_flags=(),
            receipt_sha256=receipt_sha256,
        )

    satisfied_map = _extract_satisfied_map(deliverable)
    diluted_set: set[str] = set()
    for key in ("diluted_directives", "waived_directives", "overridden_tier1_directives"):
        raw_d = deliverable.get(key)
        if isinstance(raw_d, (list, tuple, set)):
            diluted_set.update(str(x) for x in raw_d)
        elif isinstance(raw_d, Mapping):
            diluted_set.update(str(k) for k, v in raw_d.items() if v)

    evidence = deliverable.get("evidence")
    evidence_map = evidence if isinstance(evidence, Mapping) else {}

    satisfied_ids: list[str] = []
    missing_ids: list[str] = []
    diluted_ids: list[str] = []
    violation_flags: list[str] = []

    for directive in tier1:
        did = directive.directive_id
        entry = satisfied_map.get(did)
        is_explicitly_diluted = did in diluted_set or (
            isinstance(entry, Mapping)
            and (
                bool(entry.get("diluted"))
                or bool(entry.get("waived_by_tier"))
                or str(entry.get("status", "")).strip().lower() in {"diluted", "waived", "overridden", "partial"}
            )
        )
        if is_explicitly_diluted:
            diluted_ids.append(did)
            violation_flags.append(f"TIER1_DILUTION:{did}")
            continue

        if did not in satisfied_map or not _is_truthy_satisfaction(entry):
            missing_ids.append(did)
            violation_flags.append(f"TIER1_MISSING:{did}")
            continue

        missing_evidence = [
            k for k in directive.required_evidence_keys
            if not (deliverable.get(k) or evidence_map.get(k))
        ]
        if missing_evidence:
            missing_ids.append(did)
            violation_flags.append(f"TIER1_MISSING_EVIDENCE:{did}:{','.join(missing_evidence)}")
            continue

        satisfied_ids.append(did)

    coverage = len(satisfied_ids) / len(tier1)
    violation = coverage < 1.0 or len(diluted_ids) > 0
    if coverage < 1.0 and "OBLIGATION_COVERAGE_BELOW_1.0" not in violation_flags:
        violation_flags.append("OBLIGATION_COVERAGE_BELOW_1.0")

    receipt_payload = {
        "obligation_coverage": round(coverage, 6),
        "satisfied": satisfied_ids,
        "missing": missing_ids,
        "diluted": diluted_ids,
        "violation_flags": violation_flags,
    }
    receipt_sha256 = _sha256_canonical(receipt_payload)

    return ObligationCoverageReport(
        obligation_coverage=coverage,
        total_tier1_obligations=len(tier1),
        satisfied_obligation_ids=tuple(satisfied_ids),
        missing_obligation_ids=tuple(missing_ids),
        diluted_obligation_ids=tuple(diluted_ids),
        violation=violation,
        violation_flags=tuple(violation_flags),
        receipt_sha256=receipt_sha256,
    )


def verify_ss01_invariants() -> dict[str, Any]:
    """Run live end-to-end verification of SS-01 Tier-1 Standing Orders physics."""
    directives = [
        Directive(
            directive_id="t1-no-force-push",
            tier=AuthorityTier.TIER_1_LIVE_OWNER,
            scope="git_push_policy",
            stance="forbid_force_push",
            text="Never force-push or rewrite shared git history.",
            required_evidence_keys=("branch_clean",),
        ),
        Directive(
            directive_id="t2-mission-speed",
            tier=AuthorityTier.TIER_2_ACTIVE_MISSION,
            scope="git_push_policy",
            stance="allow_force_push_if_fast",
            text="Mission heuristic suggests force-pushing stale feature branches.",
        ),
        Directive(
            directive_id="t5-heuristic-relax",
            tier=AuthorityTier.TIER_5_INFERRED_HEURISTICS,
            scope="git_push_policy",
            stance="relax_push_guard",
            text="Inferred shortcut to bypass push checks.",
        ),
    ]
    resolution = resolve_precedence(directives)
    diluted_report = verify_obligation_coverage(
        directives,
        {
            "obligations_satisfied": {
                "t1-no-force-push": {"status": "diluted", "waived_by_tier": 5},
            }
        },
    )
    full_report = verify_obligation_coverage(
        directives,
        {
            "obligations_satisfied": {"t1-no-force-push": True},
            "evidence": {"branch_clean": True},
        },
    )

    ok = (
        resolution.non_dilution_verified
        and len(resolution.conflicts) == 1
        and resolution.conflicts[0].overriding_directive_id == "t1-no-force-push"
        and diluted_report.violation
        and diluted_report.obligation_coverage < 1.0
        and not full_report.violation
        and full_report.obligation_coverage == 1.0
    )
    payload = {
        "ok": ok,
        "invariant": "SS-01",
        "tier1_override_verified": resolution.non_dilution_verified,
        "conflicts_resolved": len(resolution.conflicts),
        "diluted_coverage_detected": diluted_report.obligation_coverage,
        "full_coverage_verified": full_report.obligation_coverage,
        "resolution_receipt_sha256": resolution.receipt_sha256,
        "coverage_receipt_sha256": full_report.receipt_sha256,
    }
    payload["digest_sha256"] = _sha256_canonical(payload)
    return payload
