"""SS-02: Heterogeneous Owner Cognition Mesh.

Parallel multi-realm S1 scoring and aggregation engine featuring:
- Uncapped parallel realm evaluation via ``ThreadPoolExecutor`` (no invented
  concurrency caps).
- Explicit ``partial_policy`` modes:
  - ``require_all``: fails closed if any realm fails or times out.
  - ``quorum``: succeeds iff ``responded_realms >= quorum_threshold``
    (default strict majority ``len(realms) // 2 + 1``), else fails closed.
  - ``best_effort_weighted``: renormalizes weights over responding realms while
    explicitly recording missing/degraded realms and lowered coverage confidence.
- Unsanitized realm disagreement preservation (pairwise deltas, score variance,
  dissenting realm IDs, and per-realm evidence hashes).
- Strict-schema ``SituationModel`` integrator.
- ``citation_check`` provenance verifier that rejects ungrounded or hallucinated
  claims lacking a valid live realm evidence hash.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import asdict, dataclass
from enum import Enum
import hashlib
import json
from statistics import pvariance
from typing import Any, Callable, Iterable, Mapping, Sequence


class PartialPolicy(str, Enum):
    """Explicit degradation policy when one or more realms fail or time out."""

    REQUIRE_ALL = "require_all"
    QUORUM = "quorum"
    BEST_EFFORT_WEIGHTED = "best_effort_weighted"


def _sha256_canonical(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _coerce_policy(value: PartialPolicy | str) -> PartialPolicy:
    if isinstance(value, PartialPolicy):
        return value
    try:
        return PartialPolicy(str(value).strip().lower())
    except ValueError as exc:
        valid = ", ".join(p.value for p in PartialPolicy)
        raise ValueError(f"Invalid partial_policy {value!r}; expected one of: {valid}") from exc


@dataclass(frozen=True)
class RealmArtifact:
    """Live output produced by a single cognitive realm."""

    realm_id: str
    stance: str
    score: float
    confidence: float = 1.0
    weight: float = 1.0
    summary: str = ""
    evidence_items: tuple[str, ...] = ()
    evidence_hash: str = ""
    ok: bool = True
    error: str | None = None

    def __post_init__(self) -> None:
        if not self.realm_id or not self.realm_id.strip():
            raise ValueError("realm_id must be a non-empty string.")
        if not (0.0 <= float(self.score) <= 1.0):
            raise ValueError(f"realm '{self.realm_id}' score must be in [0.0, 1.0].")
        if not (0.0 <= float(self.confidence) <= 1.0):
            raise ValueError(f"realm '{self.realm_id}' confidence must be in [0.0, 1.0].")
        if float(self.weight) <= 0.0:
            raise ValueError(f"realm '{self.realm_id}' weight must be > 0.0.")
        if not isinstance(self.evidence_items, tuple):
            object.__setattr__(self, "evidence_items", tuple(str(x) for x in self.evidence_items))
        if not self.evidence_hash:
            digest = _sha256_canonical(
                {
                    "realm_id": self.realm_id,
                    "stance": self.stance,
                    "score": round(float(self.score), 6),
                    "summary": self.summary,
                    "evidence_items": list(self.evidence_items),
                }
            )
            object.__setattr__(self, "evidence_hash", digest)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["evidence_items"] = list(self.evidence_items)
        return data

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RealmArtifact:
        return cls(
            realm_id=str(raw["realm_id"]),
            stance=str(raw.get("stance", "neutral")),
            score=float(raw.get("score", 0.5)),
            confidence=float(raw.get("confidence", 1.0)),
            weight=float(raw.get("weight", 1.0)),
            summary=str(raw.get("summary", "")),
            evidence_items=tuple(str(x) for x in raw.get("evidence_items", ())),
            evidence_hash=str(raw.get("evidence_hash", "")),
            ok=bool(raw.get("ok", True)),
            error=None if raw.get("error") is None else str(raw["error"]),
        )


@dataclass(frozen=True)
class RealmDisagreement:
    """Explicit unsanitized disagreement record between two realms."""

    realm_a: str
    realm_b: str
    stance_a: str
    stance_b: str
    score_delta: float
    evidence_hash_a: str
    evidence_hash_b: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "realm_a": self.realm_a,
            "realm_b": self.realm_b,
            "stance_a": self.stance_a,
            "stance_b": self.stance_b,
            "score_delta": round(self.score_delta, 6),
            "evidence_hash_a": self.evidence_hash_a,
            "evidence_hash_b": self.evidence_hash_b,
        }


@dataclass(frozen=True)
class SituationClaim:
    """A synthesized claim citing a specific live realm evidence hash."""

    claim_id: str
    text: str
    cited_realm_id: str
    cited_evidence_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "text": self.text,
            "cited_realm_id": self.cited_realm_id,
            "cited_evidence_hash": self.cited_evidence_hash,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SituationClaim:
        return cls(
            claim_id=str(raw["claim_id"]),
            text=str(raw["text"]),
            cited_realm_id=str(raw.get("cited_realm_id", "")),
            cited_evidence_hash=str(raw.get("cited_evidence_hash", "")),
        )


@dataclass(frozen=True)
class CitationCheckReport:
    """Provenance audit verifying every claim against live realm evidence hashes."""

    ok: bool
    total_claims: int
    grounded_claims: int
    ungrounded_claim_ids: tuple[str, ...]
    hallucination_rate: float
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "total_claims": self.total_claims,
            "grounded_claims": self.grounded_claims,
            "ungrounded_claim_ids": list(self.ungrounded_claim_ids),
            "hallucination_rate": round(self.hallucination_rate, 6),
            "receipt_sha256": self.receipt_sha256,
        }


@dataclass(frozen=True)
class SituationModel:
    """Strict-schema integrated output of the Heterogeneous Owner Cognition Mesh."""

    schema_version: str
    partial_policy: str
    status: str
    weighted_score: float | None
    coverage_confidence: float
    total_realms: int
    responded_realms: int
    missing_realms: tuple[str, ...]
    quorum_threshold: int
    realm_artifacts: tuple[RealmArtifact, ...]
    disagreements: tuple[RealmDisagreement, ...]
    score_variance: float
    max_pairwise_delta: float
    dissenting_realms: tuple[str, ...]
    claims: tuple[SituationClaim, ...]
    citation_report: CitationCheckReport
    receipt_sha256: str

    def validate_schema(self) -> bool:
        if self.schema_version != "SituationModelV1":
            return False
        if self.partial_policy not in {p.value for p in PartialPolicy}:
            return False
        if self.status not in {"ok", "degraded", "failed_closed"}:
            return False
        if not (0.0 <= self.coverage_confidence <= 1.0):
            return False
        if self.weighted_score is not None and not (0.0 <= self.weighted_score <= 1.0):
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "partial_policy": self.partial_policy,
            "status": self.status,
            "weighted_score": None if self.weighted_score is None else round(self.weighted_score, 6),
            "coverage_confidence": round(self.coverage_confidence, 6),
            "total_realms": self.total_realms,
            "responded_realms": self.responded_realms,
            "missing_realms": list(self.missing_realms),
            "quorum_threshold": self.quorum_threshold,
            "realm_artifacts": [a.to_dict() for a in self.realm_artifacts],
            "disagreements": [d.to_dict() for d in self.disagreements],
            "score_variance": round(self.score_variance, 6),
            "max_pairwise_delta": round(self.max_pairwise_delta, 6),
            "dissenting_realms": list(self.dissenting_realms),
            "claims": [c.to_dict() for c in self.claims],
            "citation_report": self.citation_report.to_dict(),
            "receipt_sha256": self.receipt_sha256,
        }


def citation_check(
    claims: Sequence[SituationClaim],
    live_artifacts: Iterable[RealmArtifact],
) -> CitationCheckReport:
    """Verify every claim cites a valid live realm artifact evidence hash."""
    valid_hashes: dict[str, str] = {
        a.realm_id: a.evidence_hash
        for a in live_artifacts
        if a.ok and a.evidence_hash
    }
    grounded = 0
    ungrounded_ids: list[str] = []
    for claim in claims:
        expected = valid_hashes.get(claim.cited_realm_id)
        if expected is not None and claim.cited_evidence_hash == expected:
            grounded += 1
        else:
            ungrounded_ids.append(claim.claim_id)

    total = len(claims)
    hallucination_rate = (len(ungrounded_ids) / total) if total > 0 else 0.0
    ok = len(ungrounded_ids) == 0
    receipt_sha256 = _sha256_canonical(
        {
            "ok": ok,
            "total_claims": total,
            "grounded_claims": grounded,
            "ungrounded_claim_ids": ungrounded_ids,
        }
    )
    return CitationCheckReport(
        ok=ok,
        total_claims=total,
        grounded_claims=grounded,
        ungrounded_claim_ids=tuple(ungrounded_ids),
        hallucination_rate=hallucination_rate,
        receipt_sha256=receipt_sha256,
    )


class OwnerCognitionMesh:
    """Parallel multi-realm S1 scoring and SituationModel integration engine."""

    def __init__(
        self,
        *,
        partial_policy: PartialPolicy | str = PartialPolicy.QUORUM,
        quorum_threshold: int | None = None,
        disagreement_score_threshold: float = 0.15,
    ) -> None:
        self.partial_policy = _coerce_policy(partial_policy)
        self.quorum_threshold = quorum_threshold
        self.disagreement_score_threshold = float(disagreement_score_threshold)

    def evaluate_parallel(
        self,
        realm_evaluators: Mapping[str, Callable[[], RealmArtifact]],
        *,
        claims: Sequence[SituationClaim] | None = None,
        timeout_s: float | None = None,
    ) -> SituationModel:
        """Evaluate all realm callables concurrently with zero invented concurrency caps."""
        if not realm_evaluators:
            raise ValueError("realm_evaluators must contain at least one realm.")

        worker_count = len(realm_evaluators)
        artifacts: list[RealmArtifact] = []
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = {
                realm_id: pool.submit(fn)
                for realm_id, fn in realm_evaluators.items()
            }
            for realm_id, fut in futures.items():
                try:
                    art = fut.result(timeout=timeout_s)
                    artifacts.append(art)
                except FuturesTimeoutError:
                    artifacts.append(
                        RealmArtifact(
                            realm_id=realm_id,
                            stance="unavailable",
                            score=0.0,
                            confidence=0.0,
                            ok=False,
                            error="timeout",
                        )
                    )
                except Exception as exc:
                    artifacts.append(
                        RealmArtifact(
                            realm_id=realm_id,
                            stance="unavailable",
                            score=0.0,
                            confidence=0.0,
                            ok=False,
                            error=f"{type(exc).__name__}: {exc}",
                        )
                    )
        return self.fuse(artifacts, claims=claims)

    def fuse(
        self,
        artifacts: Sequence[RealmArtifact],
        *,
        claims: Sequence[SituationClaim] | None = None,
    ) -> SituationModel:
        """Integrate realm artifacts into a strict-schema SituationModel."""
        if not artifacts:
            raise ValueError("artifacts must contain at least one RealmArtifact.")

        total_realms = len(artifacts)
        responding = [a for a in artifacts if a.ok]
        missing = tuple(sorted(a.realm_id for a in artifacts if not a.ok))
        responded_count = len(responding)
        threshold = (
            int(self.quorum_threshold)
            if self.quorum_threshold is not None
            else (total_realms // 2 + 1)
        )

        total_weight = sum(a.weight for a in artifacts)
        responded_weight = sum(a.weight for a in responding)
        coverage_confidence = (responded_weight / total_weight) if total_weight > 0.0 else 0.0

        status: str
        weighted_score: float | None
        if self.partial_policy == PartialPolicy.REQUIRE_ALL:
            if missing or responded_count < total_realms:
                status = "failed_closed"
                weighted_score = None
            else:
                status = "ok"
                weighted_score = sum(a.score * a.weight for a in responding) / responded_weight
        elif self.partial_policy == PartialPolicy.QUORUM:
            if responded_count < threshold:
                status = "failed_closed"
                weighted_score = None
            else:
                status = "degraded" if missing else "ok"
                weighted_score = sum(a.score * a.weight for a in responding) / responded_weight
        else:  # BEST_EFFORT_WEIGHTED
            if responded_count == 0 or responded_weight <= 0.0:
                status = "failed_closed"
                weighted_score = None
            else:
                status = "degraded" if missing else "ok"
                weighted_score = sum(a.score * a.weight for a in responding) / responded_weight

        disagreements: list[RealmDisagreement] = []
        max_delta = 0.0
        sorted_resp = sorted(responding, key=lambda a: a.realm_id)
        for i in range(len(sorted_resp)):
            for j in range(i + 1, len(sorted_resp)):
                a = sorted_resp[i]
                b = sorted_resp[j]
                delta = abs(a.score - b.score)
                if delta > max_delta:
                    max_delta = delta
                if a.stance != b.stance or delta >= self.disagreement_score_threshold:
                    disagreements.append(
                        RealmDisagreement(
                            realm_a=a.realm_id,
                            realm_b=b.realm_id,
                            stance_a=a.stance,
                            stance_b=b.stance,
                            score_delta=delta,
                            evidence_hash_a=a.evidence_hash,
                            evidence_hash_b=b.evidence_hash,
                        )
                    )

        score_variance = pvariance([a.score for a in sorted_resp]) if len(sorted_resp) >= 2 else 0.0

        dissenting: list[str] = []
        if sorted_resp:
            stance_weights: dict[str, float] = {}
            for a in sorted_resp:
                stance_weights[a.stance] = stance_weights.get(a.stance, 0.0) + a.weight
            plurality_stance = max(
                sorted(stance_weights.keys()),
                key=lambda s: stance_weights[s],
            )
            mean_score = (
                weighted_score
                if weighted_score is not None
                else sum(a.score for a in sorted_resp) / len(sorted_resp)
            )
            for a in sorted_resp:
                if a.stance != plurality_stance or abs(a.score - mean_score) >= 0.2:
                    dissenting.append(a.realm_id)

        if claims is None:
            synthesized_claims = tuple(
                SituationClaim(
                    claim_id=f"claim-{a.realm_id}",
                    text=a.summary or f"Realm {a.realm_id} stance={a.stance} score={a.score:.3f}",
                    cited_realm_id=a.realm_id,
                    cited_evidence_hash=a.evidence_hash,
                )
                for a in sorted_resp
            )
        else:
            synthesized_claims = tuple(claims)

        cit_report = citation_check(synthesized_claims, responding)

        receipt_payload = {
            "partial_policy": self.partial_policy.value,
            "status": status,
            "weighted_score": None if weighted_score is None else round(weighted_score, 6),
            "missing_realms": list(missing),
            "disagreement_count": len(disagreements),
            "citation_ok": cit_report.ok,
            "artifact_hashes": [a.evidence_hash for a in sorted_resp],
        }
        receipt_sha256 = _sha256_canonical(receipt_payload)

        model = SituationModel(
            schema_version="SituationModelV1",
            partial_policy=self.partial_policy.value,
            status=status,
            weighted_score=weighted_score,
            coverage_confidence=coverage_confidence,
            total_realms=total_realms,
            responded_realms=responded_count,
            missing_realms=missing,
            quorum_threshold=threshold,
            realm_artifacts=tuple(sorted(artifacts, key=lambda a: a.realm_id)),
            disagreements=tuple(disagreements),
            score_variance=score_variance,
            max_pairwise_delta=max_delta,
            dissenting_realms=tuple(dissenting),
            claims=synthesized_claims,
            citation_report=cit_report,
            receipt_sha256=receipt_sha256,
        )
        return model


def verify_ss02_invariants() -> dict[str, Any]:
    """Run live end-to-end verification of SS-02 Heterogeneous Owner Cognition Mesh."""
    art_security = RealmArtifact(
        realm_id="security",
        stance="block_release",
        score=0.15,
        weight=1.5,
        summary="Unverified external token boundary detected.",
        evidence_items=("audit:token-boundary",),
    )
    art_velocity = RealmArtifact(
        realm_id="velocity",
        stance="ship_now",
        score=0.90,
        weight=1.0,
        summary="All fast unit tests green.",
        evidence_items=("ci:unit-green",),
    )
    art_failed = RealmArtifact(
        realm_id="latency",
        stance="unavailable",
        score=0.0,
        confidence=0.0,
        weight=1.0,
        ok=False,
        error="timeout",
    )
    artifacts = [art_security, art_velocity, art_failed]

    req_all = OwnerCognitionMesh(partial_policy=PartialPolicy.REQUIRE_ALL).fuse(artifacts)
    quorum = OwnerCognitionMesh(partial_policy=PartialPolicy.QUORUM).fuse(artifacts)
    best_effort = OwnerCognitionMesh(partial_policy=PartialPolicy.BEST_EFFORT_WEIGHTED).fuse(artifacts)

    hallucinated_claims = [
        SituationClaim(
            claim_id="c-valid",
            text="Security flagged token boundary.",
            cited_realm_id="security",
            cited_evidence_hash=art_security.evidence_hash,
        ),
        SituationClaim(
            claim_id="c-hallucinated",
            text="Latency realm confirmed p99 < 5ms.",
            cited_realm_id="latency",
            cited_evidence_hash="0000deadbeef",
        ),
    ]
    cit = citation_check(hallucinated_claims, artifacts)

    ok = (
        req_all.validate_schema()
        and req_all.status == "failed_closed"
        and quorum.status == "degraded"
        and quorum.weighted_score is not None
        and best_effort.status == "degraded"
        and best_effort.coverage_confidence < 1.0
        and len(quorum.disagreements) >= 1
        and len(quorum.dissenting_realms) >= 1
        and not cit.ok
        and "c-hallucinated" in cit.ungrounded_claim_ids
    )
    payload = {
        "ok": ok,
        "invariant": "SS-02",
        "require_all_status": req_all.status,
        "quorum_status": quorum.status,
        "best_effort_coverage_confidence": round(best_effort.coverage_confidence, 6),
        "disagreements_preserved": len(quorum.disagreements),
        "hallucinated_claims_flagged": list(cit.ungrounded_claim_ids),
        "quorum_receipt_sha256": quorum.receipt_sha256,
        "citation_receipt_sha256": cit.receipt_sha256,
    }
    payload["digest_sha256"] = _sha256_canonical(payload)
    return payload
