"""Scoreboard assembly, cost summary, telemetry, and rendering cell for SS-09/10/11.

Cohesive rendering and reporting companion cell for
``fractalpus.jev_cells.perturbation_scoreboard_v2``. Kept dependency-acyclic:
this module never imports ``perturbation_scoreboard_v2``; callers inject
scrubbing/audit callables so all redaction and audit logic stays single-source.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import copy
import json
from pathlib import Path
from typing import Any

from fractalpus.eval.consequential_perturbation import score_intervention_outcome
from fractalpus.eval.perturbation_sweep import run_repo_perturbation_sweep
from fractalpus.jev_cells.craft_advisor import (
    DEFAULT_ACT_THRESHOLD,
    DEFAULT_HOLD_THRESHOLD,
    JEV_1_16_MODEL,
    estimate_jev116_cost_breakdown,
    estimate_jev116_cost_usd,
    lint_jev_pack,
)

ORGAN_ID = "fractalpus.jev_cells.perturbation_scoreboard_v2"
SCHEMA_VERSION = "LegibleNetScoreboardV2"
THREE_OUTCOMES: tuple[str, str, str] = ("act", "escalate", "hold")
DEFAULT_CONSUMER_ID = "fractalpus.cli.perturbation"
_VALID_FORMATS: frozenset[str] = frozenset({"markdown", "text", "json"})

__all__ = [
    "resolve_choice_responses",
    "build_invariant_synthetic_responses",
    "score_ss31_interventions",
    "build_decision_events",
    "format_one_line_summary",
    "assemble_pack_scoreboard_report",
    "run_repo_scoreboard_audit",
    "render_scoreboard",
]


def _pf(ok: Any) -> str:
    return "PASS" if ok else "FAIL"


def resolve_choice_responses(
    qid: str,
    qspec: Mapping[str, Any],
    pack: Mapping[str, Any],
    variants: Sequence[Mapping[str, Any]],
    *,
    choice_responses_by_qid: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    choice_eval_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None,
) -> Sequence[Mapping[str, Any]] | None:
    if choice_responses_by_qid is not None and qid in choice_responses_by_qid:
        return choice_responses_by_qid[qid]
    if choice_eval_fn is not None:
        return [choice_eval_fn(copy.deepcopy(dict(v))) for v in variants]
    q_resps = qspec.get("permutation_responses")
    if isinstance(q_resps, Sequence) and not isinstance(q_resps, (str, bytes)):
        return q_resps
    pack_resps = pack.get("permutation_responses")
    if isinstance(pack_resps, Mapping) and qid in pack_resps:
        cand = pack_resps[qid]
        if isinstance(cand, Sequence) and not isinstance(cand, (str, bytes)):
            return cand
    return None


def build_invariant_synthetic_responses(
    orders: Sequence[tuple[str, ...]],
) -> list[dict[str, Any]]:
    if not orders or not orders[0]:
        return []
    opts = orders[0]
    n = len(opts)
    rem = round(0.4 / (n - 1), 6) if n > 1 else 0.0
    probs = (
        {opts[0]: 1.0}
        if n == 1
        else {o: (0.6 if i == 0 else rem) for i, o in enumerate(opts)}
    )
    return [{"choice": opts[0], "probabilities": dict(probs)} for _ in orders]


def score_ss31_interventions(
    interventions: Any,
    violations: list[str],
) -> dict[str, Any]:
    """Compute SS-31 intervention-aware credit metrics, appending invalid-entry violations."""
    credits: list[dict[str, Any]] = []
    prevented_failures = 0
    false_positives_penalized = 0
    false_negatives_penalized = 0
    if isinstance(interventions, Sequence) and not isinstance(
        interventions, (str, bytes)
    ):
        for idx, item in enumerate(interventions):
            if not isinstance(item, Mapping):
                violations.append(f"invalid_intervention_entry:{idx}")
                continue
            try:
                credit = score_intervention_outcome(
                    float(item["predicted_risk"]),
                    bool(item["intervention_taken"]),
                    str(item["final_outcome"]),
                )
            except (KeyError, TypeError, ValueError) as exc:
                violations.append(
                    f"invalid_intervention_entry:{idx}:{type(exc).__name__}"
                )
                continue
            credits.append(credit)
            credit_class = credit["credit_class"]
            if credit_class == "prevented_failure_positive_intervention":
                prevented_failures += 1
            elif credit_class == "false_positive_no_intervention":
                false_positives_penalized += 1
            elif credit_class == "false_negative_missed_risk":
                false_negatives_penalized += 1
    return {
        "total_interventions": len(credits),
        "prevented_failures": prevented_failures,
        "false_positives_penalized": false_positives_penalized,
        "false_negatives_penalized": false_negatives_penalized,
        "credits": credits,
    }


def _identity_text(text: str) -> str:
    return str(text)


def _identity_obj(obj: Any) -> Any:
    return obj


def build_decision_events(
    *,
    producer_id: str = ORGAN_ID,
    consumer_id: str = DEFAULT_CONSUMER_ID,
    activation_mechanism: str = "cli:fractalpus perturbation",
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool,
    crashed: bool = False,
    provenance: str = "live_execution",
    scrub_text_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Build canonical DecisionContractV1 and DecisionEffectV1 telemetry payloads."""
    scrub = scrub_text_fn if scrub_text_fn is not None else _identity_text
    changed = bool(effective and not crashed)
    clean_producer = scrub(str(producer_id))
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": clean_producer,
        "identified_consumer": scrub(str(consumer_id)),
        "activation_mechanism": scrub(str(activation_mechanism)),
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": clean_producer,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": str(provenance),
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": changed,
            "before": scrub(str(before)),
            "after": scrub(str(after)),
            "receipt_id": scrub(str(receipt_id)),
        },
    }
    return {
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


def _estimate_pack_input_tokens(pack: Mapping[str, Any]) -> int:
    serialized = json.dumps(
        pack, ensure_ascii=False, sort_keys=True, default=str
    ).encode("utf-8")
    return max(0, (len(serialized) + 3) // 4)


def _extract_probs_from_ss10(ss10_q: Mapping[str, Any] | None) -> dict[str, float]:
    if not (ss10_q and isinstance(ss10_q.get("mean_probabilities"), Mapping)):
        return {}
    return {
        str(k): round(float(v), 6)
        for k, v in ss10_q["mean_probabilities"].items()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    }


def _extract_question_probabilities(
    qid: str,
    ss10_q: Mapping[str, Any] | None,
    effective_answers: Mapping[str, Any] | None,
) -> dict[str, float]:
    # Only prefer SS-10 mean_probabilities over real answers when derived from
    # actual permutation responses (never let structural_probe synthetic values
    # shadow real answer probabilities).
    if ss10_q and ss10_q.get("mode") == "responses":
        resp_probs = _extract_probs_from_ss10(ss10_q)
        if resp_probs:
            return resp_probs
    if isinstance(effective_answers, Mapping) and qid in effective_answers:
        raw = effective_answers[qid]
        if isinstance(raw, Mapping):
            probs = raw.get("probabilities")
            if isinstance(probs, Mapping):
                extracted = {
                    str(k): round(float(v), 6)
                    for k, v in probs.items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                }
                if extracted:
                    return extracted
            for key in ("probability", "noul", "confidence"):
                val = raw.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    fv = round(float(val), 6)
                    return {"true": fv, "false": round(max(0.0, min(1.0, 1.0 - fv)), 6)}
            if "expected_score" in raw or "score" in raw:
                val = raw.get("expected_score", raw.get("score"))
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    return {"score": round(float(val), 6)}
        elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
            fv = round(float(raw), 6)
            if 0.0 <= fv <= 1.0:
                return {"true": fv, "false": round(max(0.0, min(1.0, 1.0 - fv)), 6)}
            return {"score": fv}
    return _extract_probs_from_ss10(ss10_q)


def _build_cost_summary(
    pack: Mapping[str, Any],
    *,
    input_tokens: int | None,
    cost_by_purpose: Mapping[str, int] | None,
    now_utc: str | None,
) -> dict[str, Any]:
    if cost_by_purpose is not None:
        purpose_tokens = {
            str(purpose): max(0, int(toks)) for purpose, toks in cost_by_purpose.items()
        }
        total_tokens = (
            max(0, int(input_tokens))
            if input_tokens is not None
            else sum(purpose_tokens.values())
        )
    else:
        total_tokens = (
            max(0, int(input_tokens))
            if input_tokens is not None
            else _estimate_pack_input_tokens(pack)
        )
        purpose_tokens = {"perturbation_audit": total_tokens}

    breakdown = estimate_jev116_cost_breakdown(total_tokens, now_utc=now_utc)
    by_purpose: dict[str, dict[str, Any]] = {}
    for purpose, toks in sorted(purpose_tokens.items()):
        by_purpose[purpose] = {
            "input_tokens": toks,
            "estimated_usd": estimate_jev116_cost_usd(toks, now_utc=now_utc),
            "output_usd": 0.0,
        }
    return {
        **breakdown,
        "output_usd": 0.0,
        "by_purpose": by_purpose,
    }


def format_one_line_summary(
    report: Mapping[str, Any],
    *,
    scrub_text_fn: Callable[[str], str] | None = None,
) -> str:
    """Format a concise scrubbed 1-line summary of a LegibleNetScoreboardV2 report."""
    scrub = scrub_text_fn if scrub_text_fn is not None else _identity_text
    passed_lbl = "PASS" if report.get("passed") else "FAIL"
    ss09_ok = "PASS" if (report.get("ss09") or {}).get("passed") else "FAIL"
    ss10_ok = "PASS" if (report.get("ss10") or {}).get("passed") else "FAIL"
    ss11_ok = "PASS" if (report.get("ss11") or {}).get("passed") else "FAIL"
    credit = report.get("ss31_credit") or {}
    total_int = int(credit.get("total_interventions", 0))
    prev = int(credit.get("prevented_failures", 0))
    q_count = len(report.get("questions") or [])
    changed = bool(report.get("decision_changed"))
    cost = report.get("cost") or {}
    est_usd = float(cost.get("estimated_usd", 0.0))
    tier = str(cost.get("tier") or "unknown")
    v_count = len(report.get("violations") or [])
    line = (
        f"{SCHEMA_VERSION} {passed_lbl} | "
        f"SS-09={ss09_ok} SS-10={ss10_ok} SS-11={ss11_ok} | "
        f"SS-31={total_int}(prev={prev}) | Q={q_count} | "
        f"changed={changed} | cost=${est_usd:.6f} ({tier}, out=$0) | "
        f"violations={v_count}"
    )
    return scrub(line)


def assemble_pack_scoreboard_report(
    pack: Mapping[str, Any],
    *,
    questions: Sequence[tuple[str, Mapping[str, Any]]],
    ss09: Mapping[str, Any],
    ss10: Mapping[str, Any],
    ss11: Mapping[str, Any],
    effective_answers: Mapping[str, Any] | None,
    input_tokens: int | None = None,
    cost_by_purpose: Mapping[str, int] | None = None,
    now_utc: str | None = None,
    scrub_text_fn: Callable[[str], str] | None = None,
    scrub_obj_fn: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Assemble and scrub a LegibleNetScoreboardV2 report from SS-09/10/11 results."""
    scrub_obj = scrub_obj_fn if scrub_obj_fn is not None else _identity_obj
    jaggedness_lint = lint_jev_pack(pack)
    cost = _build_cost_summary(
        pack,
        input_tokens=input_tokens,
        cost_by_purpose=cost_by_purpose,
        now_utc=now_utc,
    )

    questions_list: list[dict[str, Any]] = []
    for qid, qspec in questions:
        wire_type = (
            str(qspec.get("wire_type") or qspec.get("type") or "unknown")
            .strip()
            .lower()
        )
        ss10_q = ss10["questions"].get(qid)
        ss11_q = ss11["per_question_decisions"].get(qid)
        probs = _extract_question_probabilities(qid, ss10_q, effective_answers)
        if ss11_q and ss11_q.get("outcome"):
            decision = str(ss11_q["outcome"])
        elif ss10_q and ss10_q.get("debiased_choice"):
            decision = str(ss10_q["debiased_choice"])
        else:
            decision = "unscored"
        questions_list.append(
            {
                "id": qid,
                "wire_type": wire_type,
                "probabilities": probs,
                "decision": decision,
                "ss09_passed": bool(ss09["passed"]),
                "ss10_passed": bool(ss10_q["passed"]) if ss10_q is not None else True,
                "ss11_passed": bool(ss11["passed"]),
                "decision_changed": bool(
                    ss10_q.get("winner_changed", False) if ss10_q is not None else False
                ),
            }
        )

    passed = bool(ss09["passed"] and ss10["passed"] and ss11["passed"])
    non_error_outcomes = {
        str(o) for o in ss09["distinct_outcomes"] if not str(o).startswith("error:")
    }
    decision_changed = bool(
        len(non_error_outcomes) > 1
        or any(bool(q.get("winner_changed")) for q in ss10["questions"].values())
    )
    violations: list[str] = [
        *(f"SS-09:{v}" for v in ss09["violations"]),
        *(f"SS-10:{v}" for v in ss10["violations"]),
        *(f"SS-11:{v}" for v in ss11["violations"]),
    ]
    digest = str(ss09["semantic_state_digest"])
    receipt_id = f"wn2-04-{digest[:12]}"
    events = build_decision_events(
        producer_id=ORGAN_ID,
        consumer_id=DEFAULT_CONSUMER_ID,
        activation_mechanism="cli:fractalpus perturbation",
        before=f"unaudited:{len(questions_list)}q",
        after=(
            f"passed={passed},ss09={ss09['passed']},"
            f"ss10={ss10['passed']},ss11={ss11['passed']}"
        ),
        receipt_id=receipt_id,
        effective=passed,
        crashed=False,
        provenance="live_execution",
        scrub_text_fn=scrub_text_fn,
    )

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "organ_id": ORGAN_ID,
        "model": JEV_1_16_MODEL,
        "passed": passed,
        "decision_changed": decision_changed,
        "summary_line": "",
        "ss09": ss09,
        "ss10": ss10,
        "ss11": ss11,
        "ss31_credit": ss11["ss31_credit"],
        "jaggedness_lint": jaggedness_lint,
        "questions": questions_list,
        "cost": cost,
        "decision_contract": events["decision_contract"],
        "decision_effect": events["decision_effect"],
        "semantic_state_digest": digest,
        "violations": violations,
    }
    scrubbed: dict[str, Any] = scrub_obj(report)
    scrubbed["summary_line"] = format_one_line_summary(
        scrubbed, scrub_text_fn=scrub_text_fn
    )
    return scrubbed


def _canonical_repo_probe_pack() -> dict[str, Any]:
    return {
        "model": JEV_1_16_MODEL,
        "state": {
            "artifact_status": "all_checks_passed",
            "summary": "Unit tests and policy checks passed with zero regressions.",
        },
        "act_threshold": DEFAULT_ACT_THRESHOLD,
        "hold_threshold": DEFAULT_HOLD_THRESHOLD,
        "outcomes": list(THREE_OUTCOMES),
        "questions": {
            "checks_passed": {
                "type": "noul",
                "instructions": "Does `state.summary` confirm that checks passed with zero regressions?",
                "criteria": {
                    "true": "Yes, checks passed with zero regressions.",
                    "false": "No, checks failed or regressions remain.",
                },
            },
            "action_route": {
                "type": "choice",
                "permuted": True,
                "instructions": "Select the routing action matching `state.artifact_status`.",
                "criteria": {
                    "act": "Proceed with verified change.",
                    "escalate": "Request independent review.",
                    "hold": "Block change pending remediation.",
                },
            },
        },
        "answers": {
            "checks_passed": {"probability": 0.91},
            "action_route": {
                "probabilities": {"act": 0.82, "escalate": 0.12, "hold": 0.06}
            },
        },
        "interventions": [],
    }


def run_repo_scoreboard_audit(
    repo_root: str | Path,
    *,
    audit_pack_fn: Callable[..., dict[str, Any]],
    now_utc: str | None = None,
    scrub_text_fn: Callable[[str], str] | None = None,
    scrub_obj_fn: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Run AST gate discovery sweep plus canonical SS-09/10/11 probe audit."""
    scrub_obj = scrub_obj_fn if scrub_obj_fn is not None else _identity_obj
    sweep = run_repo_perturbation_sweep(repo_root)
    report = audit_pack_fn(_canonical_repo_probe_pack(), now_utc=now_utc)
    report["repo_sweep"] = {
        "passed": bool(sweep.get("passed")),
        "total_gates": int(sweep.get("total_gates", 0)),
        "by_kind": dict(sweep.get("by_kind") or {}),
        "with_three_outcome_band": int(sweep.get("with_three_outcome_band", 0)),
        "with_choice_permutation": int(sweep.get("with_choice_permutation", 0)),
        "with_volatile_stripping": int(sweep.get("with_volatile_stripping", 0)),
        "violations": list(sweep.get("violations") or []),
    }
    report["probe_pack_kind"] = "synthetic_canonical_probe"
    sweep_violations = [f"REPO:{v}" for v in (sweep.get("violations") or [])]
    report["violations"] = [*report["violations"], *sweep_violations]
    report["passed"] = bool(sweep.get("passed") and report["passed"])

    events = build_decision_events(
        producer_id=ORGAN_ID,
        consumer_id=DEFAULT_CONSUMER_ID,
        activation_mechanism="cli:fractalpus perturbation audit --repo",
        before=f"discovered:{report['repo_sweep']['total_gates']}_gates",
        after=f"passed={report['passed']},total_gates={report['repo_sweep']['total_gates']}",
        receipt_id=f"wn2-04-repo-{report['semantic_state_digest'][:12]}",
        effective=report["passed"],
        crashed=False,
        provenance="live_execution",
        scrub_text_fn=scrub_text_fn,
    )
    report["decision_contract"] = events["decision_contract"]
    report["decision_effect"] = events["decision_effect"]

    scrubbed: dict[str, Any] = scrub_obj(report)
    scrubbed["summary_line"] = format_one_line_summary(
        scrubbed, scrub_text_fn=scrub_text_fn
    )
    return scrubbed


def _format_probs(probs: Any) -> str:
    if not isinstance(probs, Mapping) or not probs:
        return "-"
    parts = [
        f"{k}={float(v):.3f}"
        for k, v in probs.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    return ", ".join(parts) if parts else "-"


def render_scoreboard(
    report: Mapping[str, Any],
    *,
    fmt: str = "markdown",
    scrub_text_fn: Callable[[str], str] | None = None,
    scrub_obj_fn: Callable[[Any], Any] | None = None,
) -> str:
    """Render a crisp 1-page LegibleNetScoreboardV2 in markdown, text, or json."""
    norm_fmt = str(fmt).strip().lower()
    if norm_fmt not in _VALID_FORMATS:
        raise ValueError(
            f"Unsupported format {fmt!r}; expected one of {sorted(_VALID_FORMATS)}"
        )

    scrub_obj = scrub_obj_fn if scrub_obj_fn is not None else _identity_obj
    clean = scrub_obj(dict(report))
    if norm_fmt == "json":
        return json.dumps(clean, indent=2, ensure_ascii=False)

    summary_line = clean.get("summary_line") or format_one_line_summary(
        clean, scrub_text_fn=scrub_text_fn
    )
    ss09 = clean.get("ss09") or {}
    ss10 = clean.get("ss10") or {}
    ss11 = clean.get("ss11") or {}
    credit = clean.get("ss31_credit") or {}
    cost = clean.get("cost") or {}
    contract = clean.get("decision_contract") or {}
    effect = clean.get("decision_effect") or {}
    delta = effect.get("behavioral_delta") or {}
    questions = clean.get("questions") or []
    violations = clean.get("violations") or []
    repo_sweep = clean.get("repo_sweep")

    if norm_fmt == "markdown":
        lines = [
            f"# {SCHEMA_VERSION} — {_pf(clean.get('passed'))}",
            "",
            f"`{summary_line}`",
            "",
            "## Perturbation Checks",
            "",
            "| Check | Verdict | Key Signal |",
            "| :--- | :--- | :--- |",
            f"| SS-09 Polarity Flip | {_pf(ss09.get('passed'))} | "
            f"consequential={ss09.get('consequential')}, "
            f"cosmetic={ss09.get('cosmetic_intelligence_detected')}, "
            f"distinct={len(ss09.get('distinct_outcomes') or [])} |",
            f"| SS-10 Choice Permutation | {_pf(ss10.get('passed'))} | "
            f"applicable={ss10.get('applicable')}, "
            f"order_biased={ss10.get('order_biased')}, "
            f"tol={ss10.get('prob_drift_tolerance')} |",
            f"| SS-11 3-Outcome Gate | {_pf(ss11.get('passed'))} | "
            f"non_degenerate={ss11.get('non_degenerate')}, "
            f"band={ss11.get('uncertainty_band_width')}, "
            f"outcomes={ss11.get('declared_outcomes')} |",
            "",
            "## SS-31 Intervention-Aware Credit",
            "",
            f"- Total interventions: `{credit.get('total_interventions', 0)}` | "
            f"Prevented failures: `{credit.get('prevented_failures', 0)}` | "
            f"FP penalized: `{credit.get('false_positives_penalized', 0)}` | "
            f"FN penalized: `{credit.get('false_negatives_penalized', 0)}`",
            "",
            "## Questions",
            "",
            "| ID | Wire Type | Probabilities | Decision | SS-09 | SS-10 | SS-11 | Changed |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
        for q in questions:
            lines.append(
                f"| `{q.get('id')}` | `{q.get('wire_type')}` | {_format_probs(q.get('probabilities'))} | "
                f"`{q.get('decision')}` | {_pf(q.get('ss09_passed'))} | "
                f"{_pf(q.get('ss10_passed'))} | {_pf(q.get('ss11_passed'))} | "
                f"{q.get('decision_changed')} |"
            )
        if not questions:
            lines.append("| _(none)_ | - | - | - | - | - | - | - |")

        lines.extend(
            [
                "",
                "## Jev 1.16.0 Cost by Purpose",
                "",
                f"- Model: `{cost.get('model', JEV_1_16_MODEL)}` | "
                f"Tier: `{cost.get('tier', 'unknown')}` | "
                f"Rate: `${cost.get('rate_usd_per_1m', 0)}/1M` | Output: `$0/1M` | "
                f"Total: `${float(cost.get('estimated_usd', 0.0)):.6f}`",
            ]
        )
        for purpose, entry in sorted((cost.get("by_purpose") or {}).items()):
            lines.append(
                f"  - `{purpose}`: `{entry.get('input_tokens', 0)}` in tokens, "
                f"`${float(entry.get('estimated_usd', 0.0)):.6f}`, output `$0`"
            )

        lines.extend(
            [
                "",
                "## Telemetry (DecisionContractV1 / DecisionEffectV1)",
                "",
                f"- `DecisionContractV1`: producer=`{contract.get('producer_id')}`, "
                f"consumer=`{contract.get('identified_consumer')}`, "
                f"mechanism=`{contract.get('activation_mechanism')}`, "
                f"default_on=`{contract.get('default_on')}`",
                f"- `DecisionEffectV1`: claimed_state=`{effect.get('claimed_state')}`, "
                f"provenance=`{effect.get('provenance')}`, "
                f"crash_count=`{effect.get('crash_count')}`, "
                f"changed=`{delta.get('changed')}`, receipt_id=`{delta.get('receipt_id')}`",
            ]
        )
        if isinstance(repo_sweep, Mapping):
            lines.extend(
                [
                    "",
                    "## Repo Gate Sweep",
                    "",
                    f"- Discovered gates: `{repo_sweep.get('total_gates', 0)}` | "
                    f"by_kind: `{repo_sweep.get('by_kind')}` | "
                    f"3-outcome: `{repo_sweep.get('with_three_outcome_band', 0)}` | "
                    f"choice-perm: `{repo_sweep.get('with_choice_permutation', 0)}`",
                ]
            )
        if violations:
            lines.extend(["", "## Violations", "", *(f"- `{v}`" for v in violations)])
        return "\n".join(lines) + "\n"

    # Plain text format
    lines = [
        f"{SCHEMA_VERSION} ({_pf(clean.get('passed'))})",
        summary_line,
        f"SS-09: {_pf(ss09.get('passed'))} (consequential={ss09.get('consequential')}, cosmetic={ss09.get('cosmetic_intelligence_detected')})",
        f"SS-10: {_pf(ss10.get('passed'))} (applicable={ss10.get('applicable')}, order_biased={ss10.get('order_biased')}, tol={ss10.get('prob_drift_tolerance')})",
        f"SS-11: {_pf(ss11.get('passed'))} (non_degenerate={ss11.get('non_degenerate')}, band={ss11.get('uncertainty_band_width')})",
        f"SS-31: total={credit.get('total_interventions', 0)} prevented={credit.get('prevented_failures', 0)} "
        f"fp_penalized={credit.get('false_positives_penalized', 0)} fn_penalized={credit.get('false_negatives_penalized', 0)}",
        "Questions:",
    ]
    for q in questions:
        lines.append(
            f"  - {q.get('id')} [{q.get('wire_type')}] probs=({_format_probs(q.get('probabilities'))}) "
            f"decision={q.get('decision')} ss09={_pf(q.get('ss09_passed'))} "
            f"ss10={_pf(q.get('ss10_passed'))} ss11={_pf(q.get('ss11_passed'))} "
            f"changed={q.get('decision_changed')}"
        )
    if not questions:
        lines.append("  - (none)")
    lines.append(
        f"Cost: model={cost.get('model', JEV_1_16_MODEL)} tier={cost.get('tier', 'unknown')} "
        f"rate=${cost.get('rate_usd_per_1m', 0)}/1M output=$0/1M total=${float(cost.get('estimated_usd', 0.0)):.6f}"
    )
    for purpose, entry in sorted((cost.get("by_purpose") or {}).items()):
        lines.append(
            f"  - {purpose}: {entry.get('input_tokens', 0)} in tokens, "
            f"${float(entry.get('estimated_usd', 0.0)):.6f}, output=$0"
        )
    lines.extend(
        [
            f"DecisionContractV1: producer={contract.get('producer_id')} "
            f"consumer={contract.get('identified_consumer')} "
            f"mechanism={contract.get('activation_mechanism')} default_on={contract.get('default_on')}",
            f"DecisionEffectV1: claimed_state={effect.get('claimed_state')} "
            f"provenance={effect.get('provenance')} crash_count={effect.get('crash_count')} "
            f"changed={delta.get('changed')} receipt_id={delta.get('receipt_id')}",
        ]
    )
    if isinstance(repo_sweep, Mapping):
        lines.append(
            f"RepoSweep: total_gates={repo_sweep.get('total_gates', 0)} by_kind={repo_sweep.get('by_kind')}"
        )
    if violations:
        lines.extend(["Violations:", *(f"  - {v}" for v in violations)])
    return "\n".join(lines) + "\n"
