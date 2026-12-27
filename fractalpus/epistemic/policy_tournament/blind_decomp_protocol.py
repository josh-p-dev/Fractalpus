"""Blind 3-Mind Decomposition Protocol.

Provides cryptographic sealing of an initial L0 lane decomposition draft,
post-hoc tamper and zero-leakage verification against an access audit log,
and disagreement diff computation across independent mind submissions.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import hmac
import json
import math
import os
import pathlib
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Sequence

__all__ = [
    "AccessAuditEvent",
    "BlindDecompProtocol",
    "BlindDecompReport",
    "DisagreementDiff",
    "LaneProposal",
    "MindSubmission",
    "SealLeakError",
    "SealedDraft",
]


class SealLeakError(ValueError):
    """Raised when seal integrity fails or pre-completion leakage is detected."""


@dataclass(frozen=True)
class LaneProposal:
    """Single lane specification within a decomposition draft or submission."""

    lane_id: str
    objective: str
    owned_globs: tuple[str, ...] = ()
    rationale: str = ""


@dataclass(frozen=True)
class SealedDraft:
    """Cryptographically sealed L0 decomposition draft."""

    draft_id: str
    author: str
    sealed_at_s: float
    canonical_payload: str
    seal_sha256: str
    lanes: tuple[LaneProposal, ...]
    sealed_path: str | None = None


@dataclass(frozen=True)
class AccessAuditEvent:
    """Audit record describing an actor touching a target artifact."""

    actor: str
    target: str
    timestamp_s: float
    action: str = "read"


@dataclass(frozen=True)
class MindSubmission:
    """Independent decomposition proposal produced by one mind."""

    mind_id: str
    started_at_s: float
    completed_at_s: float
    lanes: tuple[LaneProposal, ...]
    notes: str = ""


@dataclass(frozen=True)
class DisagreementDiff:
    """Structured comparison between a sealed L0 draft and mind submissions."""

    kept_lanes: tuple[str, ...]
    redirected_lanes: tuple[str, ...]
    abandoned_lanes: tuple[str, ...]
    added_lanes: tuple[str, ...]
    glob_conflicts: tuple[tuple[str, str, str, str], ...]
    mind_agreement_matrix: dict[str, dict[str, float]]
    redirection_or_abandon_ratio: float
    met_30pct_threshold: bool


@dataclass(frozen=True)
class BlindDecompReport:
    """Full outcome of verifying and diffing a blind decomposition council."""

    draft_id: str
    valid: bool
    integrity_ok: bool
    leak_detected: bool
    leak_reasons: tuple[str, ...]
    diff: DisagreementDiff | None
    seal_sha256: str
    participating_minds: tuple[str, ...]


_TARGET_SPLIT_RE = re.compile(r"[/:\s]+")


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
    crash_count: int = 0,
    provenance: str = "live_execution",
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


def _finite_timestamp(value: float) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _lane_error(lanes: Sequence[LaneProposal]) -> str | None:
    if not lanes:
        return "empty_lanes"
    seen: set[str] = set()
    for lane in lanes:
        if not isinstance(lane.lane_id, str) or not lane.lane_id.strip():
            return "invalid_lane_id"
        if lane.lane_id in seen:
            return f"duplicate_lane_id:{lane.lane_id}"
        seen.add(lane.lane_id)
    return None


def _draft_error(sealed_at_s: float, lanes: Sequence[LaneProposal]) -> str | None:
    if not _finite_timestamp(sealed_at_s):
        return "invalid_sealed_at_s"
    return _lane_error(lanes)


def _normalize_glob(pattern: str) -> str:
    """Normalize a glob pattern for consistent comparison and hashing."""
    normalized = pattern.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _normalize_globs(globs: Sequence[str]) -> tuple[str, ...]:
    """Return a sorted tuple of normalized glob patterns."""
    return tuple(sorted(_normalize_glob(g) for g in globs))


def _build_canonical_payload(
    draft_id: str,
    author: str,
    sealed_at_s: float,
    lanes: Sequence[LaneProposal],
) -> str:
    """Serialize draft fields into deterministic compact JSON."""
    payload = {
        "author": author,
        "draft_id": draft_id,
        "lanes": [
            {
                "lane_id": lane.lane_id,
                "objective": lane.objective,
                "owned_globs": list(_normalize_globs(lane.owned_globs)),
                "rationale": lane.rationale,
            }
            for lane in lanes
        ],
        "sealed_at_s": float(sealed_at_s),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _sha256_hex(text: str) -> str:
    """Return lowercase SHA-256 hex digest of UTF-8 encoded text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_path_str(value: str) -> str:
    """Normalize slashes, surrounding whitespace, and case for target matching."""
    normalized = value.strip().replace("\\", "/")
    while len(normalized) > 1 and normalized.endswith("/"):
        normalized = normalized[:-1]
    return normalized.lower()


def _target_matches_seal(target: str, seal: SealedDraft) -> bool:
    """Return True if an audit event target refers to the sealed draft."""
    norm_target = _normalize_path_str(target)
    if not norm_target:
        return False

    if seal.seal_sha256 and seal.seal_sha256.lower() in norm_target:
        return True

    if seal.draft_id:
        norm_draft = _normalize_path_str(seal.draft_id)
        if norm_target == norm_draft:
            return True
        segments = _TARGET_SPLIT_RE.split(norm_target)
        for seg in segments:
            if seg == norm_draft:
                return True
            if seg.endswith(".json") and seg[:-5] == norm_draft:
                return True

    if seal.sealed_path:
        norm_path = _normalize_path_str(seal.sealed_path)
        if norm_target == norm_path:
            return True
        basename = norm_path.rsplit("/", 1)[-1]
        if basename and (norm_target == basename or norm_target.endswith("/" + basename)):
            return True

    return False


def _atomic_write_json(dest: pathlib.Path, envelope: dict[str, str]) -> None:
    """Atomically write a JSON envelope into dest via a same-directory temp file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(dest.parent),
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(envelope, handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


class BlindDecompProtocol:
    """Seal L0 drafts, verify zero pre-completion leakage, and diff council outputs."""

    def seal_l0_draft(
        self,
        draft_id: str,
        lanes: Sequence[LaneProposal],
        *,
        author: str = "l0",
        sealed_at_s: float | None = None,
        persist_path: str | pathlib.Path | None = None,
    ) -> SealedDraft:
        """Seal an L0 decomposition draft with a deterministic SHA-256 digest."""
        ts = time.time() if sealed_at_s is None else sealed_at_s
        lanes_tuple = tuple(lanes)
        if error := _draft_error(ts, lanes_tuple):
            raise ValueError(error)
        ts = float(ts)
        canonical_payload = _build_canonical_payload(draft_id, author, ts, lanes_tuple)
        seal_sha256 = _sha256_hex(canonical_payload)

        sealed_path: str | None = None
        if persist_path is not None:
            dest = pathlib.Path(persist_path)
            _atomic_write_json(
                dest,
                {
                    "canonical_payload": canonical_payload,
                    "seal_sha256": seal_sha256,
                },
            )
            sealed_path = str(dest)

        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.policy_tournament.blind_decomp_protocol",
            action="seal_l0_draft",
            consumer_id="BlindDecompProtocol.evaluate_council",
            activation_mechanism="direct_call",
            before=f"draft:{draft_id}:unsealed",
            after=f"draft:{draft_id}:sealed:{len(lanes_tuple)}lanes",
            receipt_id=seal_sha256[:16],
            effective=True,
            detail={
                "draft_id": draft_id,
                "lane_count": len(lanes_tuple),
                "persisted": sealed_path is not None,
            },
        )
        return SealedDraft(
            draft_id=draft_id,
            author=author,
            sealed_at_s=ts,
            canonical_payload=canonical_payload,
            seal_sha256=seal_sha256,
            lanes=lanes_tuple,
            sealed_path=sealed_path,
        )

    def verify_seal_integrity(self, seal: SealedDraft) -> tuple[bool, str]:
        """Verify canonical payload consistency, SHA-256 digest, and persisted file."""
        if error := _draft_error(seal.sealed_at_s, seal.lanes):
            return (False, error)
        recomputed_payload = _build_canonical_payload(
            seal.draft_id,
            seal.author,
            seal.sealed_at_s,
            seal.lanes,
        )
        if recomputed_payload != seal.canonical_payload:
            return (False, "canonical_payload_mismatch")

        recomputed_sha = _sha256_hex(seal.canonical_payload)
        if not hmac.compare_digest(recomputed_sha, seal.seal_sha256):
            return (False, "seal_sha256_mismatch")

        if seal.sealed_path is not None:
            path = pathlib.Path(seal.sealed_path)
            if not path.is_file():
                return (False, "sealed_file_missing")
            try:
                raw = path.read_text(encoding="utf-8")
                data = json.loads(raw)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return (False, "sealed_file_corrupt")
            if not isinstance(data, dict):
                return (False, "sealed_file_invalid_format")
            file_payload = data.get("canonical_payload")
            file_sha = data.get("seal_sha256")
            if not isinstance(file_payload, str) or file_payload != seal.canonical_payload:
                return (False, "sealed_file_payload_mismatch")
            if not isinstance(file_sha, str) or not hmac.compare_digest(
                file_sha, seal.seal_sha256
            ):
                return (False, "sealed_file_sha256_mismatch")

        return (True, "ok")

    def verify_zero_leakage(
        self,
        seal: SealedDraft,
        submissions: Sequence[MindSubmission],
        access_log: Sequence[AccessAuditEvent],
        *,
        expected_minds: Sequence[str] | None = None,
    ) -> tuple[bool, tuple[str, ...]]:
        """Require three independent submissions and no pre-completion access."""
        reasons: list[str] = []

        if error := _draft_error(seal.sealed_at_s, seal.lanes):
            return (False, (error,))
        if not submissions:
            reasons.append("no_mind_submissions")

        if any(not isinstance(sub.mind_id, str) or not sub.mind_id.strip() for sub in submissions):
            return (False, ("invalid_mind_id",))
        counts = Counter(sub.mind_id for sub in submissions)
        if len(counts) != 3:
            reasons.append("expected_three_distinct_minds")
        if seal.author in counts:
            reasons.append(f"author_participation:{seal.author}")
        for mind_id, count in sorted(counts.items()):
            if count > 1:
                reasons.append(f"duplicate_mind:{mind_id}")

        if expected_minds is not None:
            if isinstance(expected_minds, str) or any(
                not isinstance(mind, str) or not mind.strip() for mind in expected_minds
            ):
                return (False, ("invalid_expected_minds",))
            expected_ids = set(expected_minds)
            if len(expected_minds) != 3 or len(expected_ids) != 3:
                reasons.append("invalid_expected_minds")
            for missing in sorted(expected_ids - counts.keys()):
                reasons.append(f"missing_mind:{missing}")
            for extra in sorted(counts.keys() - expected_ids):
                reasons.append(f"unexpected_mind:{extra}")

        for sub in submissions:
            if error := _lane_error(sub.lanes):
                reasons.append(f"{error}:{sub.mind_id}")
            if (
                not _finite_timestamp(sub.started_at_s)
                or not _finite_timestamp(sub.completed_at_s)
                or sub.completed_at_s < sub.started_at_s
            ):
                reasons.append(f"invalid_window:{sub.mind_id}")
            elif sub.started_at_s < seal.sealed_at_s:
                reasons.append(f"started_before_seal:{sub.mind_id}")

        if reasons:
            return (False, tuple(reasons))

        completion_by_mind = {sub.mind_id: sub.completed_at_s for sub in submissions}
        latest_completion = max(completion_by_mind.values())

        for event in access_log:
            if not _finite_timestamp(event.timestamp_s):
                reasons.append(f"invalid_access_timestamp:{event.actor}")
                continue
            if event.actor == seal.author:
                continue
            if not _target_matches_seal(event.target, seal):
                continue
            cutoff = completion_by_mind.get(event.actor, latest_completion)
            if event.timestamp_s < cutoff:
                reasons.append(
                    f"pre_completion_leak:{event.actor}:{event.action}:{event.target}@{event.timestamp_s}"
                )

        return (len(reasons) == 0, tuple(reasons))

    def compute_disagreement_diff(
        self,
        seal: SealedDraft,
        submissions: Sequence[MindSubmission],
    ) -> DisagreementDiff:
        """Compare independent mind submissions against the sealed L0 draft."""
        valid, reasons = self.verify_zero_leakage(seal, submissions, ())
        if not valid:
            _emit_epistemic_decision_effect(
                organ_id="fractalpus.epistemic.policy_tournament.blind_decomp_protocol",
                action="compute_disagreement_diff",
                consumer_id="council_decomposition_review",
                activation_mechanism="direct_call",
                before=f"draft:{seal.draft_id}:submissions:{len(submissions)}",
                after=f"rejected:{','.join(reasons)[:120]}",
                receipt_id=seal.seal_sha256[:16],
                effective=False,
                detail={
                    "draft_id": seal.draft_id,
                    "submission_count": len(submissions),
                    "leak_reasons": list(reasons),
                },
            )
            raise SealLeakError("; ".join(reasons))
        diff = self._validated_diff(seal, submissions)
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.policy_tournament.blind_decomp_protocol",
            action="compute_disagreement_diff",
            consumer_id="council_decomposition_review",
            activation_mechanism="direct_call",
            before=f"draft:{seal.draft_id}:lanes:{len(seal.lanes)}",
            after=f"diff:kept={len(diff.kept_lanes)},redir={len(diff.redirected_lanes)},aband={len(diff.abandoned_lanes)},ratio={diff.redirection_or_abandon_ratio:.3f}",
            receipt_id=seal.seal_sha256[:16],
            effective=bool(submissions),
            detail={
                "draft_id": seal.draft_id,
                "submission_count": len(submissions),
                "met_30pct_threshold": diff.met_30pct_threshold,
                "glob_conflicts": len(diff.glob_conflicts),
            },
        )
        return diff

    @staticmethod
    def _validated_diff(
        seal: SealedDraft,
        submissions: Sequence[MindSubmission],
    ) -> DisagreementDiff:
        from .event_replay import globs_overlap

        n = len(submissions)
        l0_lane_ids = {lane.lane_id for lane in seal.lanes}

        mind_lane_maps: list[dict[str, LaneProposal]] = [
            {lane.lane_id: lane for lane in sub.lanes}
            for sub in submissions
        ]

        kept: list[str] = []
        redirected: list[str] = []
        abandoned: list[str] = []

        for l0_lane in seal.lanes:
            l0_objective = l0_lane.objective.strip()
            l0_globs = _normalize_globs(l0_lane.owned_globs)

            exact_kept_count = 0
            redirected_count = 0
            omitted_count = 0

            for lane_map in mind_lane_maps:
                candidate = lane_map.get(l0_lane.lane_id)
                if candidate is None:
                    omitted_count += 1
                elif (
                    candidate.objective.strip() == l0_objective
                    and _normalize_globs(candidate.owned_globs) == l0_globs
                ):
                    exact_kept_count += 1
                else:
                    redirected_count += 1

            if omitted_count > n / 2:
                abandoned.append(l0_lane.lane_id)
            elif redirected_count > exact_kept_count:
                redirected.append(l0_lane.lane_id)
            elif exact_kept_count > n / 2:
                kept.append(l0_lane.lane_id)
            else:
                redirected.append(l0_lane.lane_id)

        added_set: set[str] = set()
        for sub in submissions:
            for lane in sub.lanes:
                if lane.lane_id not in l0_lane_ids:
                    added_set.add(lane.lane_id)
        added_lanes = tuple(sorted(added_set))

        flat_lanes: list[tuple[str, str, tuple[str, ...]]] = []
        for sub in submissions:
            for lane in sub.lanes:
                norm_globs = _normalize_globs(lane.owned_globs)
                if norm_globs:
                    flat_lanes.append((sub.mind_id, lane.lane_id, norm_globs))

        conflict_set: set[tuple[str, str, str, str]] = set()
        for i in range(len(flat_lanes)):
            mind_a, lane_a_id, globs_a = flat_lanes[i]
            for j in range(i + 1, len(flat_lanes)):
                mind_b, lane_b_id, globs_b = flat_lanes[j]
                if lane_a_id == lane_b_id:
                    continue
                if any(
                    globs_overlap(ga, gb)
                    for ga in globs_a
                    for gb in globs_b
                ):
                    if (mind_a, lane_a_id) <= (mind_b, lane_b_id):
                        conflict_set.add((mind_a, lane_a_id, mind_b, lane_b_id))
                    else:
                        conflict_set.add((mind_b, lane_b_id, mind_a, lane_a_id))

        mind_sets: dict[str, set[str]] = {
            sub.mind_id: {lane.lane_id for lane in sub.lanes}
            for sub in submissions
        }
        mind_ids = [sub.mind_id for sub in submissions]
        agreement_matrix: dict[str, dict[str, float]] = {}
        for m1 in mind_ids:
            row: dict[str, float] = {}
            set1 = mind_sets[m1]
            for m2 in mind_ids:
                if m1 == m2:
                    row[m2] = 1.0
                else:
                    set2 = mind_sets[m2]
                    union = set1 | set2
                    if not union:
                        row[m2] = 0.0
                    else:
                        row[m2] = len(set1 & set2) / len(union)
            agreement_matrix[m1] = row

        ratio = (len(redirected) + len(abandoned)) / len(seal.lanes)

        return DisagreementDiff(
            kept_lanes=tuple(kept),
            redirected_lanes=tuple(redirected),
            abandoned_lanes=tuple(abandoned),
            added_lanes=added_lanes,
            glob_conflicts=tuple(sorted(conflict_set)),
            mind_agreement_matrix=agreement_matrix,
            redirection_or_abandon_ratio=ratio,
            met_30pct_threshold=ratio >= 0.30,
        )

    def evaluate_council(
        self,
        seal: SealedDraft,
        submissions: Sequence[MindSubmission],
        access_log: Sequence[AccessAuditEvent] = (),
        *,
        expected_minds: Sequence[str] | None = None,
        strict: bool = True,
    ) -> BlindDecompReport:
        """Verify seal integrity and zero leakage, then compute the council diff."""
        integrity_ok, integrity_reason = self.verify_seal_integrity(seal)
        zero_leak, leak_reasons = self.verify_zero_leakage(
            seal,
            submissions,
            access_log,
            expected_minds=expected_minds,
        )
        participating_minds = tuple(sub.mind_id for sub in submissions)

        if not integrity_ok or not zero_leak:
            combined: list[str] = []
            if not integrity_ok:
                combined.append(f"seal_integrity_failed:{integrity_reason}")
            combined.extend(leak_reasons)
            all_reasons = tuple(combined)
            _emit_epistemic_decision_effect(
                organ_id="fractalpus.epistemic.policy_tournament.blind_decomp_protocol",
                action="evaluate_council",
                consumer_id="council_decomposition_review",
                activation_mechanism="direct_call",
                before=f"draft:{seal.draft_id}:submissions:{len(submissions)}",
                after=f"rejected:integrity_ok={integrity_ok},leak_detected={not zero_leak}",
                receipt_id=seal.seal_sha256[:16],
                effective=False,
                detail={
                    "draft_id": seal.draft_id,
                    "integrity_ok": integrity_ok,
                    "leak_detected": not zero_leak,
                    "leak_reasons": list(all_reasons),
                    "strict": strict,
                },
            )
            if strict:
                raise SealLeakError("; ".join(all_reasons))
            return BlindDecompReport(
                draft_id=seal.draft_id,
                valid=False,
                integrity_ok=integrity_ok,
                leak_detected=not zero_leak,
                leak_reasons=all_reasons,
                diff=None,
                seal_sha256=seal.seal_sha256,
                participating_minds=participating_minds,
            )

        diff = self._validated_diff(seal, submissions)
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.policy_tournament.blind_decomp_protocol",
            action="evaluate_council",
            consumer_id="council_decomposition_review",
            activation_mechanism="direct_call",
            before=f"draft:{seal.draft_id}:lanes:{len(seal.lanes)}",
            after=f"valid:minds={len(participating_minds)},ratio={diff.redirection_or_abandon_ratio:.3f}",
            receipt_id=seal.seal_sha256[:16],
            effective=bool(submissions),
            detail={
                "draft_id": seal.draft_id,
                "integrity_ok": True,
                "leak_detected": False,
                "submission_count": len(participating_minds),
                "met_30pct_threshold": diff.met_30pct_threshold,
            },
        )
        return BlindDecompReport(
            draft_id=seal.draft_id,
            valid=True,
            integrity_ok=True,
            leak_detected=False,
            leak_reasons=(),
            diff=diff,
            seal_sha256=seal.seal_sha256,
            participating_minds=participating_minds,
        )
