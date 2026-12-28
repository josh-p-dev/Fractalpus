"""Observation loading, diagnosis, variant rewriting, Pareto archive, and gating.

Pure Python 3.10+ stdlib cell split from ``rubric_self_optimizer.py`` so every
module under ``fractalpus/jev_cells/`` stays strictly under 900 LOC.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from ._rubric_optimizer_models import (
    _COMPOUND_SPLIT_RE,
    _FILLER_REWRITES,
    _NEGATION_REWRITES,
    _VAGUE_REWRITES,
    PRODUCER_ID,
    JaggednessDiagnosis,
    ParetoEntry,
    RubricMetrics,
    RubricObservation,
    RubricPromotionVerdict,
    RubricSpec,
)
from ._rubric_optimizer_scoring import (
    _coerce_choice_probs,
    _collect_choice_classes,
    _normalize_scalar,
    brier_score_multiclass,
    compute_log_e_value_brier_diff,
    evaluate_rubric,
)
from .craft_advisor import _max_score_from_qspec, lint_jev_pack


def diagnose_rubric(
    spec: RubricSpec,
    metrics: RubricMetrics,
    *,
    ece_threshold: float = 0.15,
) -> JaggednessDiagnosis:
    """Diagnose anti-correlation, miscalibration, and static jaggedness."""
    reasons: list[str] = []
    anti_correlated = False

    if metrics.pearson_r is not None and metrics.pearson_r < 0.0:
        anti_correlated = True
        reasons.append(f"negative pearson_r={metrics.pearson_r:.4f}")
    if metrics.spearman_r is not None and metrics.spearman_r < 0.0:
        anti_correlated = True
        reasons.append(f"negative spearman_r={metrics.spearman_r:.4f}")
    if metrics.brier_score > metrics.base_rate_brier:
        anti_correlated = True
        reasons.append(
            f"brier_score ({metrics.brier_score:.4f}) exceeds base_rate_brier ({metrics.base_rate_brier:.4f})"
        )
    if spec.wire_type.strip().lower() == "noul" and metrics.brier_score > 0.25:
        anti_correlated = True
        reasons.append(f"binary noul brier_score ({metrics.brier_score:.4f}) exceeds 0.25 coin-flip")

    is_miscalibrated = metrics.ece > ece_threshold
    if is_miscalibrated:
        reasons.append(f"ece ({metrics.ece:.4f}) exceeds threshold ({ece_threshold:.4f})")

    lint_result = lint_jev_pack(spec.to_jev_pack())
    lint_findings = list(lint_result.get("findings") or [])
    is_jagged = not bool(lint_result.get("ok", True))
    if is_jagged:
        codes = sorted({str(f.get("code") or "lint_issue") for f in lint_findings if f.get("severity") in ("error", "warning")})
        reasons.append(f"lint flagged jaggedness: {', '.join(codes)}")

    return JaggednessDiagnosis(
        rubric_id=spec.rubric_id,
        rubric_version=spec.version,
        is_anti_correlated=anti_correlated,
        is_miscalibrated=is_miscalibrated,
        is_jagged=is_jagged,
        reasons=reasons,
        lint_findings=lint_findings,
    )


def _apply_rewrites(text: str, rules: Sequence[tuple[re.Pattern[str], str]]) -> str:
    out = text
    for pattern, repl in rules:
        out = pattern.sub(repl, out)
    return re.sub(r"\s{2,}", " ", out).strip()


def _split_compound_instruction(text: str) -> str:
    """Decompose compound instructions into explicit numbered checks without dropping clauses."""
    stripped = text.strip()
    if stripped.count("?") >= 2:
        clauses = [c.strip().rstrip("?") for c in stripped.split("?") if c.strip()]
        if len(clauses) >= 2:
            numbered = "; ".join(f"({i}) {c}?" for i, c in enumerate(clauses, start=1))
            return f"Verify ALL required conditions independently: {numbered}"
    parts = [p.strip().rstrip(",;:") for p in _COMPOUND_SPLIT_RE.split(stripped) if p.strip()]
    if len(parts) >= 2:
        numbered = "; ".join(f"({i}) {c}" for i, c in enumerate(parts, start=1))
        suffix = "?" if stripped.endswith("?") and not numbered.endswith("?") else ""
        return f"Verify ALL required conditions independently: {numbered}{suffix}"
    return stripped


def _normalize_criteria_text(
    criteria: dict[str, Any] | str | None,
    rules: Sequence[tuple[re.Pattern[str], str]],
) -> dict[str, Any] | str | None:
    if criteria is None:
        return None
    if isinstance(criteria, str):
        return _apply_rewrites(criteria, rules)
    updated: dict[str, Any] = {}
    for k, v in criteria.items():
        updated[k] = _apply_rewrites(v, rules) if isinstance(v, str) else copy.deepcopy(v)
    return updated


def propose_non_jagged_variants(
    spec: RubricSpec,
    *,
    llm_rewriter: Callable[[RubricSpec, JaggednessDiagnosis | None], Sequence[RubricSpec]] | None = None,
    diagnosis: JaggednessDiagnosis | None = None,
) -> list[RubricSpec]:
    """Propose deterministic non-jagged rubric variants plus optional LLM rewrites."""
    variants: list[RubricSpec] = []
    seen_signatures: set[tuple[str, str, bool]] = {
        (spec.instructions, json.dumps(spec.criteria, sort_keys=True), bool(spec.metadata.get("permuted")))
    }

    def _maybe_add(tag: str, instructions: str, criteria: dict[str, Any] | str | None, extra_meta: dict[str, Any] | None = None) -> None:
        meta = {**copy.deepcopy(spec.metadata), **(extra_meta or {}), "rewrite_transform": tag}
        sig = (instructions, json.dumps(criteria, sort_keys=True), bool(meta.get("permuted")))
        if sig in seen_signatures:
            return
        seen_signatures.add(sig)
        variants.append(
            RubricSpec(
                rubric_id=spec.rubric_id,
                version=f"{spec.version}-{tag}",
                wire_type=spec.wire_type,
                instructions=instructions,
                criteria=criteria,
                options=spec.options,
                model=spec.model,
                metadata=meta,
            )
        )

    # 1. Simplify double negatives without inverting polarity.
    neg_instr = _apply_rewrites(spec.instructions, _NEGATION_REWRITES)
    neg_crit = _normalize_criteria_text(spec.criteria, _NEGATION_REWRITES)
    _maybe_add("pos", neg_instr, neg_crit)

    # 2. Split compound clauses into explicit conjunctive checks.
    split_instr = _split_compound_instruction(spec.instructions)
    _maybe_add("atomic", split_instr, copy.deepcopy(spec.criteria))

    # 3. Replace vague subjective adjectives with observable criteria.
    obs_instr = _apply_rewrites(spec.instructions, _VAGUE_REWRITES)
    obs_crit = _normalize_criteria_text(spec.criteria, _VAGUE_REWRITES)
    _maybe_add("observable", obs_instr, obs_crit)

    # 4. Tighten token footprint.
    tight_instr = _apply_rewrites(spec.instructions, _FILLER_REWRITES)
    tight_crit = _normalize_criteria_text(spec.criteria, _FILLER_REWRITES)
    _maybe_add("concise", tight_instr, tight_crit)

    # 5. Combined clean pass across all transforms.
    combo_instr = _apply_rewrites(
        _split_compound_instruction(
            _apply_rewrites(
                _apply_rewrites(spec.instructions, _NEGATION_REWRITES),
                _VAGUE_REWRITES,
            )
        ),
        _FILLER_REWRITES,
    )
    combo_crit = _normalize_criteria_text(
        _normalize_criteria_text(
            _normalize_criteria_text(spec.criteria, _NEGATION_REWRITES),
            _VAGUE_REWRITES,
        ),
        _FILLER_REWRITES,
    )
    _maybe_add("clean", combo_instr, combo_crit)

    # 6. Enable cyclic permutation metadata on choice rubrics with 3+ options.
    choice_count = len(spec.options) or (len(spec.criteria) if isinstance(spec.criteria, Mapping) else 0)
    if spec.wire_type.strip().lower() == "choice" and choice_count >= 3 and not spec.metadata.get("permuted"):
        _maybe_add(
            "permuted",
            combo_instr,
            combo_crit,
            extra_meta={"permuted": True, "order_invariant": True},
        )

    # Optional offline-safe LLM rewriter hook.
    if llm_rewriter is not None:
        try:
            proposed = llm_rewriter(spec, diagnosis)
        except Exception:
            proposed = ()
        for item in proposed or ():
            if isinstance(item, RubricSpec):
                sig = (
                    item.instructions,
                    json.dumps(item.criteria, sort_keys=True),
                    bool(item.metadata.get("permuted")),
                )
                if sig not in seen_signatures:
                    seen_signatures.add(sig)
                    variants.append(item)

    return variants


def _dominates(a: ParetoEntry, b: ParetoEntry) -> bool:
    """Return True if ``a`` Pareto-dominates ``b``.

    Minimizes ``(brier_score, mean_input_tokens, p50_latency_ms)`` and maximizes ``f1``.
    """
    a_m, b_m = a.metrics, b.metrics
    no_worse = (
        a_m.brier_score <= b_m.brier_score
        and a_m.mean_input_tokens <= b_m.mean_input_tokens
        and a_m.p50_latency_ms <= b_m.p50_latency_ms
        and a_m.f1 >= b_m.f1
    )
    strictly_better = (
        a_m.brier_score < b_m.brier_score
        or a_m.mean_input_tokens < b_m.mean_input_tokens
        or a_m.p50_latency_ms < b_m.p50_latency_ms
        or a_m.f1 > b_m.f1
    )
    return no_worse and strictly_better


class ParetoArchive:
    """Archive maintaining the multi-objective Pareto frontier of evaluated rubrics."""

    def __init__(self, entries: Sequence[ParetoEntry] | None = None) -> None:
        self.entries: list[ParetoEntry] = list(entries) if entries else []

    def add(
        self,
        spec: RubricSpec,
        metrics: RubricMetrics,
        diagnosis: JaggednessDiagnosis,
    ) -> bool:
        """Insert an evaluated rubric and return whether it lies on the frontier."""
        new_entry = ParetoEntry(rubric_spec=spec, metrics=metrics, diagnosis=diagnosis)
        self.entries = [
            e
            for e in self.entries
            if not (e.rubric_spec.rubric_id == spec.rubric_id and e.rubric_spec.version == spec.version)
        ]
        self.entries.append(new_entry)
        return any(
            e.rubric_spec.rubric_id == spec.rubric_id and e.rubric_spec.version == spec.version
            for e in self.frontier()
        )

    def frontier(self) -> list[ParetoEntry]:
        """Return all non-dominated entries in deterministic order."""
        non_dominated = [
            candidate
            for i, candidate in enumerate(self.entries)
            if not any(j != i and _dominates(other, candidate) for j, other in enumerate(self.entries))
        ]
        return sorted(
            non_dominated,
            key=lambda e: (
                e.metrics.brier_score,
                -e.metrics.f1,
                e.metrics.mean_input_tokens,
                e.metrics.p50_latency_ms,
                e.rubric_spec.rubric_id,
                e.rubric_spec.version,
            ),
        )

    def save_json(self, path: str | Path) -> None:
        """Atomically persist the archive to JSON via tempfile + ``os.replace``."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": "ParetoArchiveV1",
            "entries": [entry.to_dict() for entry in self.entries],
        }
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(target.parent),
                prefix=f".{target.name}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                json.dump(payload, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    @classmethod
    def load_json(cls, path: str | Path) -> ParetoArchive:
        """Load a ``ParetoArchive`` from a JSON file created by ``save_json``."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        entries = [ParetoEntry.from_dict(item) for item in (raw.get("entries") or [])]
        return cls(entries=entries)


def _observation_brier(
    spec: RubricSpec,
    obs: RubricObservation,
    *,
    classes: Sequence[str] | None = None,
) -> float:
    wire = spec.wire_type.strip().lower()
    if wire == "choice":
        probs = _coerce_choice_probs(obs.prediction)
        effective_classes = (
            list(classes)
            if classes is not None
            else sorted(set(spec.options) | {str(obs.outcome)} | set(probs.keys()))
        )
        return brier_score_multiclass([probs], [str(obs.outcome)], classes=effective_classes)
    qspec = spec.to_jev_pack()["questions"][spec.rubric_id]
    max_score = _max_score_from_qspec(qspec) if wire == "score" else None
    pred_raw = obs.prediction
    if isinstance(pred_raw, Mapping):
        for key in ("probability", "noul", "score", "expected_score"):
            if key in pred_raw:
                pred_raw = pred_raw[key]
                break
    p = _normalize_scalar(pred_raw, max_score, "prediction", allow_bool=False)
    y = _normalize_scalar(obs.outcome, max_score, "outcome", allow_bool=(wire != "score"))
    return (p - y) ** 2


def _index_unique_heldout(
    observations: Sequence[RubricObservation],
    label: str,
) -> tuple[dict[str, RubricObservation], list[str]]:
    indexed: dict[str, RubricObservation] = {}
    duplicates: list[str] = []
    for obs in observations:
        if obs.split != "heldout":
            continue
        if obs.obs_id in indexed:
            duplicates.append(obs.obs_id)
        else:
            indexed[obs.obs_id] = obs
    if duplicates:
        return {}, [f"fail-closed: duplicate obs_id(s) in {label} heldout observations: {sorted(set(duplicates))}"]
    return indexed, []


def _outcomes_match(
    incumbent: RubricSpec,
    candidate: RubricSpec,
    inc_obs: RubricObservation,
    cand_obs: RubricObservation,
) -> bool:
    wire = incumbent.wire_type.strip().lower()
    if wire == "choice":
        return str(inc_obs.outcome) == str(cand_obs.outcome)
    inc_qspec = incumbent.to_jev_pack()["questions"][incumbent.rubric_id]
    cand_qspec = candidate.to_jev_pack()["questions"][candidate.rubric_id]
    inc_max = _max_score_from_qspec(inc_qspec) if wire == "score" else None
    cand_max = _max_score_from_qspec(cand_qspec) if wire == "score" else None
    if inc_max != cand_max:
        return False
    inc_y = _normalize_scalar(inc_obs.outcome, inc_max, "incumbent.outcome", allow_bool=(wire != "score"))
    cand_y = _normalize_scalar(cand_obs.outcome, cand_max, "candidate.outcome", allow_bool=(wire != "score"))
    return math.isclose(inc_y, cand_y, rel_tol=0.0, abs_tol=1e-9)


def evaluate_promotion_gate(
    incumbent: RubricSpec,
    candidate: RubricSpec,
    heldout_incumbent_obs: Sequence[RubricObservation],
    heldout_candidate_obs: Sequence[RubricObservation],
    *,
    e_value_threshold: float = 20.0,
    num_bins: int = 10,
    latency_target_ms: float = 150.0,
    consumer_id: str = "fractalpus.jev_cells.rubric_gate",
    downstream_applied: bool = False,
    provenance: str = "dry_run",
) -> RubricPromotionVerdict:
    """Apply fail-closed held-out sequential e-value promotion gate.

    Compares ``log_e_value >= math.log(e_value_threshold)`` directly in log-space
    to stay exact across thousands of consecutive wins. Rejects duplicate
    ``obs_id``s, unmatched held-out sets, mismatched ``wire_type``, and
    conflicting normalized outcomes on any paired observation.
    """
    if e_value_threshold <= 0.0 or not math.isfinite(e_value_threshold):
        raise ValueError("e_value_threshold must be positive and finite")

    inc_by_id, inc_errs = _index_unique_heldout(heldout_incumbent_obs, "incumbent")
    cand_by_id, cand_errs = _index_unique_heldout(heldout_candidate_obs, "candidate")

    inc_wire = incumbent.wire_type.strip().lower()
    cand_wire = candidate.wire_type.strip().lower()

    reasons: list[str] = []
    inc_brier: float | None = None
    cand_brier: float | None = None
    brier_delta = 0.0
    log_e_value = 0.0
    e_value = 1.0
    promoted = False
    paired_ids: list[str] = []

    if inc_errs or cand_errs:
        reasons.extend(inc_errs)
        reasons.extend(cand_errs)
    elif inc_wire != cand_wire:
        reasons.append(f"fail-closed: wire_type mismatch ({inc_wire!r} != {cand_wire!r})")
    elif not inc_by_id or not cand_by_id:
        reasons.append("fail-closed: no paired heldout observations available")
    elif set(inc_by_id) != set(cand_by_id):
        reasons.append("fail-closed: unmatched heldout obs_id(s) between incumbent and candidate")
    else:
        paired_ids = sorted(inc_by_id)
        inc_paired = [inc_by_id[oid] for oid in paired_ids]
        cand_paired = [cand_by_id[oid] for oid in paired_ids]

        outcome_mismatch = False
        wire_mismatch = False
        for oid, io, co in zip(paired_ids, inc_paired, cand_paired):
            if io.wire_type.strip().lower() != inc_wire or co.wire_type.strip().lower() != cand_wire:
                wire_mismatch = True
                reasons.append(f"fail-closed: observation wire_type mismatch for obs_id={oid!r}")
                break
            if not _outcomes_match(incumbent, candidate, io, co):
                outcome_mismatch = True
                reasons.append(f"fail-closed: conflicting outcomes for obs_id={oid!r}")
                break

        if not outcome_mismatch and not wire_mismatch:
            inc_metrics = evaluate_rubric(
                incumbent,
                inc_paired,
                num_bins=num_bins,
                latency_target_ms=latency_target_ms,
            )
            cand_metrics = evaluate_rubric(
                candidate,
                cand_paired,
                num_bins=num_bins,
                latency_target_ms=latency_target_ms,
            )
            is_multiclass = inc_wire == "choice"
            shared_classes = (
                sorted(
                    set(_collect_choice_classes(incumbent, inc_paired))
                    | set(_collect_choice_classes(candidate, cand_paired))
                )
                if is_multiclass
                else None
            )
            inc_briers = [_observation_brier(incumbent, obs, classes=shared_classes) for obs in inc_paired]
            cand_briers = [_observation_brier(candidate, obs, classes=shared_classes) for obs in cand_paired]
            inc_brier = sum(inc_briers) / len(inc_briers) if is_multiclass else inc_metrics.brier_score
            cand_brier = sum(cand_briers) / len(cand_briers) if is_multiclass else cand_metrics.brier_score
            brier_delta = inc_brier - cand_brier
            log_e_value = compute_log_e_value_brier_diff(
                inc_briers,
                cand_briers,
                is_multiclass=is_multiclass,
            )
            e_value = math.exp(min(log_e_value, 709.0))
            log_threshold = math.log(e_value_threshold)
            promoted = (
                len(paired_ids) > 0
                and brier_delta > 0.0
                and log_e_value >= log_threshold
            )
            if promoted:
                reasons.append(
                    f"promoted on {len(paired_ids)} paired heldout obs: "
                    f"brier_delta={brier_delta:.6f}, log_e={log_e_value:.4f} >= {log_threshold:.4f}"
                )
            else:
                if brier_delta <= 0.0:
                    reasons.append(f"heldout_brier_delta ({brier_delta:.6f}) must be > 0.0")
                if log_e_value < log_threshold:
                    reasons.append(
                        f"e_value ({e_value:.4f}) below threshold ({e_value_threshold:.4f})"
                    )

    receipt_seed = (
        f"{incumbent.rubric_id}@{incumbent.version}->{candidate.rubric_id}@{candidate.version}"
        f":{len(paired_ids)}:{brier_delta:.8f}:{log_e_value:.8f}:{promoted}"
    )
    receipt_id = f"rubric-gate:{hashlib.sha256(receipt_seed.encode('utf-8')).hexdigest()[:16]}"

    effective = bool(promoted and downstream_applied and provenance == "live_execution")
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": PRODUCER_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": f"{PRODUCER_ID}:evaluate_promotion_gate",
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": PRODUCER_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": 0,
        "behavioral_delta": {
            "changed": effective,
            "before": f"{incumbent.rubric_id}@{incumbent.version}",
            "after": (
                f"{candidate.rubric_id}@{candidate.version}"
                if effective
                else f"{incumbent.rubric_id}@{incumbent.version}"
            ),
            "receipt_id": receipt_id,
        },
    }

    return RubricPromotionVerdict(
        candidate_id=candidate.rubric_id,
        candidate_version=candidate.version,
        incumbent_id=incumbent.rubric_id,
        incumbent_version=incumbent.version,
        promoted=promoted,
        heldout_count=len(paired_ids),
        incumbent_heldout_brier=inc_brier,
        candidate_heldout_brier=cand_brier,
        heldout_brier_delta=brier_delta,
        e_value=e_value,
        e_value_threshold=e_value_threshold,
        reasons=reasons,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
    )


def optimize_rubric(
    incumbent: RubricSpec,
    observations: Sequence[RubricObservation],
    *,
    llm_rewriter: Callable[[RubricSpec, JaggednessDiagnosis | None], Sequence[RubricSpec]] | None = None,
    archive: ParetoArchive | None = None,
    e_value_threshold: float = 20.0,
    num_bins: int = 10,
    latency_target_ms: float = 150.0,
) -> dict[str, Any]:
    """Run train-only diagnosis/selection followed by a single held-out gate check.

    Prevents holdout leakage and multiple testing:
    - Evaluates, diagnoses, generates variants, and selects AT MOST ONE best
      candidate using ``split == "train"`` observations ONLY.
    - Runs ``evaluate_promotion_gate`` once on the untouched ``split == "heldout"``
      split for that single selected candidate.
    """
    active_archive = archive if archive is not None else ParetoArchive()
    train_obs = [obs for obs in observations if obs.split == "train"]
    heldout_obs = [obs for obs in observations if obs.split == "heldout"]

    inc_train = [
        obs
        for obs in train_obs
        if obs.rubric_id == incumbent.rubric_id and obs.rubric_version == incumbent.version
    ]
    if not inc_train:
        return {
            "incumbent": incumbent.to_dict(),
            "incumbent_metrics": None,
            "incumbent_diagnosis": None,
            "variants": [],
            "selected_candidate": None,
            "verdicts": [],
            "best_verdict": None,
            "promoted": False,
            "reasons": ["fail-closed: no incumbent train observations available"],
            "archive_frontier": [entry.to_dict() for entry in active_archive.frontier()],
        }

    inc_metrics = evaluate_rubric(
        incumbent,
        inc_train,
        num_bins=num_bins,
        latency_target_ms=latency_target_ms,
    )
    inc_diagnosis = diagnose_rubric(incumbent, inc_metrics)
    active_archive.add(incumbent, inc_metrics, inc_diagnosis)

    variants = propose_non_jagged_variants(
        incumbent,
        llm_rewriter=llm_rewriter,
        diagnosis=inc_diagnosis,
    )

    scored_candidates: list[tuple[RubricSpec, RubricMetrics]] = []
    for variant in variants:
        cand_train = [
            obs
            for obs in train_obs
            if obs.rubric_id == variant.rubric_id and obs.rubric_version == variant.version
        ]
        if cand_train:
            cand_metrics = evaluate_rubric(
                variant,
                cand_train,
                num_bins=num_bins,
                latency_target_ms=latency_target_ms,
            )
            cand_diag = diagnose_rubric(variant, cand_metrics)
            active_archive.add(variant, cand_metrics, cand_diag)
            scored_candidates.append((variant, cand_metrics))

    selected_candidate: RubricSpec | None = None
    verdicts: list[RubricPromotionVerdict] = []
    if scored_candidates:
        selected_candidate, _ = min(
            scored_candidates,
            key=lambda pair: (
                pair[1].brier_score,
                -pair[1].f1,
                pair[1].mean_input_tokens,
                pair[1].p50_latency_ms,
                pair[0].rubric_id,
                pair[0].version,
            ),
        )
        heldout_inc = [
            obs
            for obs in heldout_obs
            if obs.rubric_id == incumbent.rubric_id and obs.rubric_version == incumbent.version
        ]
        heldout_cand = [
            obs
            for obs in heldout_obs
            if obs.rubric_id == selected_candidate.rubric_id
            and obs.rubric_version == selected_candidate.version
        ]
        verdicts.append(
            evaluate_promotion_gate(
                incumbent,
                selected_candidate,
                heldout_inc,
                heldout_cand,
                e_value_threshold=e_value_threshold,
                num_bins=num_bins,
                latency_target_ms=latency_target_ms,
            )
        )

    best_verdict = verdicts[0] if verdicts and verdicts[0].promoted else None

    return {
        "incumbent": incumbent.to_dict(),
        "incumbent_metrics": inc_metrics.to_dict(),
        "incumbent_diagnosis": inc_diagnosis.to_dict(),
        "variants": [v.to_dict() for v in variants],
        "selected_candidate": selected_candidate.to_dict() if selected_candidate is not None else None,
        "verdicts": verdicts,
        "best_verdict": best_verdict,
        "promoted": best_verdict is not None,
        "archive_frontier": [entry.to_dict() for entry in active_archive.frontier()],
    }
