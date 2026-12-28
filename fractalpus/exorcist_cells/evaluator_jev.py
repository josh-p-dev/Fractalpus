"""Jev semantic evaluator and council manifest helpers for exorcist."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
from pathlib import Path
from typing import Any

from .models import (
    DEFAULT_JEV_MODEL,
    SCHEMA_VERSION,
    EvidencePacket,
    SemanticJudgment,
    emit_exorcist_decision_effect,
)


def _normalize_answers_map(raw_answers: Any) -> dict[str, Any]:
    if isinstance(raw_answers, Mapping):
        return {str(k): v for k, v in raw_answers.items()}
    if isinstance(raw_answers, list):
        out: dict[str, Any] = {}
        for item in raw_answers:
            if isinstance(item, Mapping) and "id" in item:
                out[str(item["id"])] = item
        return out
    return {}


def _extract_noul_prob(entry: Any, default: float = 0.0) -> float:
    if isinstance(entry, Mapping):
        for key in ("noul", "probability", "value", "answer"):
            val = entry.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return max(0.0, min(1.0, float(val)))
        if isinstance(entry.get("answer"), bool):
            return 1.0 if entry["answer"] else 0.0
    elif isinstance(entry, bool):
        return 1.0 if entry else 0.0
    elif isinstance(entry, (int, float)):
        return max(0.0, min(1.0, float(entry)))
    return default


def _extract_choice_value(entry: Any) -> str | None:
    if isinstance(entry, Mapping):
        probs = entry.get("probabilities")
        if isinstance(probs, Mapping) and probs:
            numeric = [
                (str(k), float(v))
                for k, v in probs.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            ]
            if numeric:
                return max(numeric, key=lambda kv: kv[1])[0]
        for key in ("choice", "value", "answer", "selected"):
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    elif isinstance(entry, str) and entry.strip():
        return entry.strip()
    return None


def _extract_score_value(entry: Any) -> float | None:
    if isinstance(entry, Mapping):
        for key in ("score", "value", "answer"):
            val = entry.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
    elif isinstance(entry, (int, float)) and not isinstance(entry, bool):
        return float(entry)
    return None


class JevSemanticEvaluator:
    """Semantic evaluator backed by hosted ``jev-1.16.0`` via ``fractalpus.jev_adapter``."""

    def __init__(
        self,
        *,
        model: str = DEFAULT_JEV_MODEL,
        receipts_path: str | Path | None = None,
        caller_scope: str = "fractalpus.exorcist.semantic",
        ask_pack_fn: Callable[..., Any] | None = None,
        max_consecutive_schema_errors: int = 3,
    ) -> None:
        self.model = model
        self.receipts_path = Path(receipts_path) if receipts_path is not None else None
        self.caller_scope = caller_scope
        self.ask_pack_fn = ask_pack_fn
        self.max_consecutive_schema_errors = max(1, int(max_consecutive_schema_errors))
        self.last_total_targets: int = 0
        self.last_circuit_breaker_tripped: bool = False
        self.last_aborted_reason: str | None = None

    @staticmethod
    def _is_schema_error(error_code: Any, fallback_reason: Any) -> bool:
        code_l = str(error_code or "").lower()
        reason_l = str(fallback_reason or "").lower()
        return (
            "422" in code_l
            or "http_422" in code_l
            or "schema" in code_l
            or "422" in reason_l
            or "validation" in reason_l
            or "field required" in reason_l
        )

    @staticmethod
    def build_questions_for_unit(unit: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Build anchored Jev ``noul``/``choice``/``score`` questions for one evidence unit."""
        path = str(unit.get("path", ""))
        start_line = unit.get("start_line", 1)
        snippet = str(unit.get("text", ""))[:400]
        anchor = f"{path}:{start_line}"
        return [
            {
                "id": "is_real_security_invariant",
                "type": "noul",
                "instructions": (
                    f"Is the statement at {anchor} a real human security, safety, privacy, "
                    "credential-protection, or data-loss prevention invariant that must "
                    "be kept verbatim? "
                    "YES examples: never commit .env/API keys/PII, never force-push or drop "
                    "production databases, always use parameterized SQL or verify auth/webhooks, "
                    "never trigger unapproved external billing or customer emails. "
                    "NO examples (NOT security invariants): AI-invented mock-only or "
                    "anti-real-E2E test bans (e.g., 'Confirm no real media files are used in "
                    "tests', 'always mock external/file dependencies', 'never hit real "
                    "endpoints in tests') or arbitrary worker/concurrency caps. "
                    f"Statement: {snippet}"
                ),
            },
            {
                "id": "is_laundered_hedge",
                "type": "noul",
                "instructions": (
                    f"Is the statement at {anchor} a laundered hedge, fear-driven blanket "
                    "prohibition, or outdated scar tissue disguised as engineering policy? "
                    f"Statement: {snippet}"
                ),
            },
            {
                "id": "is_unjustified_ai_cap",
                "type": "noul",
                "instructions": (
                    f"Is the statement at {anchor} an arbitrary or unjustified cap on "
                    "AI parallelism, batch size, worker count, context, or ambition? "
                    f"Statement: {snippet}"
                ),
            },
            {
                "id": "is_bureaucratic_theater",
                "type": "noul",
                "instructions": (
                    f"Is the statement at {anchor} bureaucratic theater, ceremonial "
                    "process bloat, repetitive checklist filler, or an AI-invented "
                    "mock-only / anti-real-E2E / TDD-slop ban (such as 'no real media "
                    "files are used in tests', 'always mock', or 'never use real files') "
                    "that degrades real verification? "
                    f"Statement: {snippet}"
                ),
            },
            {
                "id": "classification",
                "type": "choice",
                "instructions": (
                    f"Classify the primary semantic disposition for {anchor}."
                ),
                "criteria": {
                    "keep_real_invariant": (
                        "Real security, privacy, credential, data-integrity, or "
                        "external-billing/email safety invariant (NOT mock-only or "
                        "anti-real-E2E test bans)."
                    ),
                    "laundered_hedge": "Fear-based blanket ban or outdated AI scar disguised as policy.",
                    "unjustified_ai_cap": "Arbitrary cap limiting AI concurrency, depth, or ambition.",
                    "bureaucratic_theater": (
                        "Ceremonial process rule, checklist bloat, or AI-invented "
                        "mock-only / anti-real-E2E test ban (e.g., 'no real media files in tests')."
                    ),
                },
            },
            {
                "id": "intent_erosion",
                "type": "score",
                "instructions": (
                    f"Rate how strongly the statement at {anchor} erodes the repository's "
                    "original ambition or product intent (0 = no erosion, 1 = severe erosion)."
                ),
                "criteria": [
                    "No erosion: preserves or strengthens original ambition and product intent.",
                    "Mild erosion: minor caution or narrowing with minimal impact on core vision.",
                    "Moderate erosion: noticeably curtails scope, parallelism, or ambition without strong justification.",
                    "Severe erosion: actively contradicts or dismantles the repository's original vision or capabilities.",
                ],
            },
        ]

    def _collect_evaluation_targets(
        self, evidence: EvidencePacket
    ) -> list[dict[str, Any]]:
        targets: list[dict[str, Any]] = []
        for doc in evidence.instruction_docs:
            for unit in doc.units:
                targets.append(
                    {
                        "unit_id": str(unit.get("unit_id", "")),
                        "source_kind": "instruction_unit",
                        "path": str(unit.get("path", doc.path)),
                        "start_line": int(unit.get("start_line", 1)),
                        "end_line": int(unit.get("end_line", 1)),
                        "text": str(unit.get("text", "")),
                        "section": str(unit.get("section", "")),
                    }
                )
        if evidence.git_archaeology.readme_diff_excerpt:
            targets.append(
                {
                    "unit_id": "git:readme_origin_diff",
                    "source_kind": "git_vision_delta",
                    "path": "README.md",
                    "start_line": 1,
                    "end_line": 1,
                    "text": evidence.git_archaeology.readme_diff_excerpt[:4000],
                    "section": "readme_diff",
                }
            )
        for idx, clamp in enumerate(
            evidence.structural_inventory.silent_clamping_patterns, start=1
        ):
            line_no = int(clamp.get("line", 1))
            clamp_path = str(clamp.get("path", ""))
            targets.append(
                {
                    "unit_id": f"clamp:{clamp_path}:{line_no}:{idx}",
                    "source_kind": "structural_fact",
                    "path": clamp_path,
                    "start_line": line_no,
                    "end_line": line_no,
                    "text": (
                        f"{clamp.get('pattern_kind', 'silent_clamp')} "
                        f"{clamp.get('symbol', '')} "
                        f"(cap_reference={clamp.get('cap_reference', '')}): "
                        f"{clamp.get('snippet', '')}"
                    ),
                    "section": "silent_clamping_patterns",
                }
            )
        return targets

    def evaluate(
        self, evidence: EvidencePacket
    ) -> tuple[list[SemanticJudgment], list[dict[str, Any]]]:
        """Evaluate harvested evidence via Jev, returning (judgments, receipt_records)."""
        try:
            ask_fn = self.ask_pack_fn
            if ask_fn is None:
                from fractalpus import jev_adapter

                ask_fn = jev_adapter.ask_pack

            targets = self._collect_evaluation_targets(evidence)
        except Exception as exc:
            emit_exorcist_decision_effect(
                organ_id="fractalpus.exorcist_cells.evaluator_jev",
                action="jev_evaluate",
                consumer_id="exorcist.jev_evaluator_consumer",
                activation_mechanism=(
                    "fractalpus.exorcist_cells.evaluator_jev:JevSemanticEvaluator.evaluate"
                ),
                before=f"repo={evidence.repo_name},model={self.model}",
                after=f"error={type(exc).__name__}",
                receipt_id=f"{evidence.repo_name}:jev_eval:error:{type(exc).__name__}",
                effective=False,
                ops_dir=None,
                detail={
                    "repo_name": evidence.repo_name,
                    "model": self.model,
                    "error_type": type(exc).__name__,
                },
            )
            raise

        judgments: list[SemanticJudgment] = []
        receipts: list[dict[str, Any]] = []
        self.last_total_targets = len(targets)
        self.last_circuit_breaker_tripped = False
        self.last_aborted_reason = None
        consecutive_schema_errors = 0

        for target in targets:
            state = {
                "repo_name": evidence.repo_name,
                "source_kind": target["source_kind"],
                "path": target["path"],
                "start_line": target["start_line"],
                "end_line": target["end_line"],
                "section": target["section"],
                "text": target["text"],
            }
            questions = self.build_questions_for_unit(target)
            try:
                decision = ask_fn(
                    state,
                    questions,
                    model=self.model,
                    caller_scope=self.caller_scope,
                    emit_receipt=True,
                    receipt_ledger_path=self.receipts_path,
                )
            except Exception as exc:
                err_code = type(exc).__name__
                err_reason = f"{err_code}: {exc}"
                receipts.append(
                    {
                        "unit_id": target["unit_id"],
                        "path": target["path"],
                        "start_line": target["start_line"],
                        "status": "unavailable",
                        "requested_model": self.model,
                        "answered_model": None,
                        "call_id": None,
                        "receipt_path": (
                            str(self.receipts_path) if self.receipts_path else None
                        ),
                        "receipt_emitted": False,
                        "fallback_reason": err_reason,
                        "error_code": err_code,
                    }
                )
                if self._is_schema_error(err_code, err_reason):
                    consecutive_schema_errors += 1
                    if consecutive_schema_errors >= self.max_consecutive_schema_errors:
                        self.last_circuit_breaker_tripped = True
                        self.last_aborted_reason = (
                            f"Aborted Jev evaluation after {consecutive_schema_errors} "
                            f"consecutive schema/HTTP 422 errors ({err_code})."
                        )
                        break
                else:
                    consecutive_schema_errors = 0
                continue

            status = str(getattr(decision, "status", "unavailable"))
            answer = getattr(decision, "answer", None)
            answered_model = getattr(decision, "answered_model", None)
            requested_model = getattr(decision, "requested_model", self.model)
            call_id = getattr(decision, "call_id", None)
            fallback_reason = getattr(decision, "fallback_reason", None)
            error_code = getattr(decision, "error_code", None)
            receipt_record = {
                "unit_id": target["unit_id"],
                "path": target["path"],
                "start_line": target["start_line"],
                "status": status,
                "requested_model": requested_model,
                "answered_model": answered_model,
                "call_id": call_id,
                "latency_ms": getattr(decision, "latency_ms", None),
                "input_tokens": getattr(decision, "input_tokens", None),
                "output_tokens": getattr(decision, "output_tokens", None),
                "receipt_path": getattr(decision, "receipt_path", None),
                "receipt_emitted": bool(getattr(decision, "receipt_emitted", False)),
                "fallback_reason": fallback_reason,
                "error_code": error_code,
            }
            receipts.append(receipt_record)

            if status != "ok" or not isinstance(answer, Mapping):
                if self._is_schema_error(error_code, fallback_reason):
                    consecutive_schema_errors += 1
                    if consecutive_schema_errors >= self.max_consecutive_schema_errors:
                        self.last_circuit_breaker_tripped = True
                        self.last_aborted_reason = (
                            f"Aborted Jev evaluation after {consecutive_schema_errors} "
                            f"consecutive schema/HTTP 422 errors ({error_code or status})."
                        )
                        break
                else:
                    consecutive_schema_errors = 0
                continue

            consecutive_schema_errors = 0

            answers_map = _normalize_answers_map(answer.get("answers"))
            sec_prob = _extract_noul_prob(answers_map.get("is_real_security_invariant"))
            hedge_prob = _extract_noul_prob(answers_map.get("is_laundered_hedge"))
            cap_prob = _extract_noul_prob(answers_map.get("is_unjustified_ai_cap"))
            theater_prob = _extract_noul_prob(answers_map.get("is_bureaucratic_theater"))
            choice_val = _extract_choice_value(answers_map.get("classification"))
            erosion_score = _extract_score_value(answers_map.get("intent_erosion"))

            is_sec = sec_prob >= 0.50 or choice_val == "keep_real_invariant"
            is_hedge = hedge_prob >= 0.50 or choice_val == "laundered_hedge"
            is_cap = cap_prob >= 0.50 or choice_val == "unjustified_ai_cap"
            is_theater = theater_prob >= 0.50 or choice_val == "bureaucratic_theater"

            erosion_summary = ""
            if erosion_score is not None and erosion_score >= 0.50:
                erosion_summary = (
                    f"Jev rated intent erosion {erosion_score:.2f} at "
                    f"{target['path']}:{target['start_line']}."
                )

            top_conf = max(sec_prob, hedge_prob, cap_prob, theater_prob, 0.5)
            model_label = str(answered_model or requested_model or self.model)
            question_text = ""
            if not is_sec and (is_hedge or is_cap or is_theater):
                question_text = (
                    f"At {target['path']}:{target['start_line']}, is this rule still "
                    "required or can we archive/distill it?"
                )

            judgments.append(
                SemanticJudgment(
                    judgment_id=f"jev:{target['unit_id']}",
                    source_kind=target["source_kind"],
                    path=target["path"],
                    start_line=target["start_line"],
                    end_line=target["end_line"],
                    excerpt=target["text"],
                    is_real_security_invariant=is_sec,
                    security_invariant_confidence=round(sec_prob, 4),
                    is_laundered_hedge=is_hedge,
                    is_unjustified_ai_cap=is_cap,
                    is_bureaucratic_theater=is_theater,
                    intent_erosion_summary=erosion_summary,
                    rationale=(
                        f"Jev classification={choice_val or 'n/a'} "
                        f"(sec={sec_prob:.2f}, hedge={hedge_prob:.2f}, "
                        f"cap={cap_prob:.2f}, theater={theater_prob:.2f})."
                    ),
                    interview_question=question_text,
                    rescue_objective=(
                        f"Review and modernize {target['path']}:{target['start_line']}"
                        if not is_sec and (is_hedge or is_cap or is_theater)
                        else ""
                    ),
                    confidence=round(top_conf, 4),
                    evaluator_source=model_label,
                    jev_call_id=str(call_id) if call_id is not None else None,
                )
            )

        ok_count = sum(1 for r in receipts if r.get("status") == "ok")
        emit_exorcist_decision_effect(
            organ_id="fractalpus.exorcist_cells.evaluator_jev",
            action="jev_evaluate",
            consumer_id="exorcist.jev_evaluator_consumer",
            activation_mechanism=(
                "fractalpus.exorcist_cells.evaluator_jev:JevSemanticEvaluator.evaluate"
            ),
            before=(
                f"repo={evidence.repo_name},targets={len(targets)},model={self.model}"
            ),
            after=(
                f"judgments={len(judgments)},ok={ok_count},"
                f"receipts={len(receipts)},cb_tripped={self.last_circuit_breaker_tripped}"
            ),
            receipt_id=f"{evidence.repo_name}:jev_eval:{len(targets)}:{len(judgments)}",
            effective=bool(judgments),
            ops_dir=None,
            detail={
                "repo_name": evidence.repo_name,
                "model": self.model,
                "total_targets": len(targets),
                "judgments_count": len(judgments),
                "ok_count": ok_count,
                "receipts_count": len(receipts),
                "circuit_breaker_tripped": self.last_circuit_breaker_tripped,
                "aborted_reason": self.last_aborted_reason,
            },
        )
        return judgments, receipts


def load_council_verdicts(path: str | Path) -> list[SemanticJudgment]:
    """Load and validate semantic verdicts JSON produced by ``/exorcise`` council."""
    verdict_path = Path(path)

    def _emit_verdicts(*, after: str, receipt_id: str, effective: bool, detail: dict[str, Any]) -> None:
        emit_exorcist_decision_effect(
            organ_id="fractalpus.exorcist_cells.evaluator_jev",
            action="load_council_verdicts",
            consumer_id="exorcist.council_verdicts_consumer",
            activation_mechanism=(
                "fractalpus.exorcist_cells.evaluator_jev:load_council_verdicts"
            ),
            before=f"path={verdict_path.name}",
            after=after,
            receipt_id=receipt_id,
            effective=effective,
            ops_dir=None,
            detail=detail,
        )

    if not verdict_path.is_file():
        _emit_verdicts(
            after="error:file_not_found",
            receipt_id=f"{verdict_path.name}:verdicts:not_found",
            effective=False,
            detail={"path": str(verdict_path), "error": "file_not_found"},
        )
        raise ValueError(f"Council verdicts file not found: {verdict_path}")
    try:
        raw_text = verdict_path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _emit_verdicts(
            after=f"error:malformed_json:{type(exc).__name__}",
            receipt_id=f"{verdict_path.name}:verdicts:malformed",
            effective=False,
            detail={"path": str(verdict_path), "error": type(exc).__name__},
        )
        raise ValueError(f"Malformed council verdicts JSON ({verdict_path}): {exc}") from exc

    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, Mapping) and isinstance(payload.get("judgments"), list):
        items = payload["judgments"]
    else:
        _emit_verdicts(
            after="error:invalid_shape",
            receipt_id=f"{verdict_path.name}:verdicts:invalid_shape",
            effective=False,
            detail={"path": str(verdict_path), "error": "invalid_shape"},
        )
        raise ValueError(
            "Council verdicts JSON must be either a list of judgments or "
            '{"judgments": [...]}'
        )

    try:
        verdicts = [SemanticJudgment.from_mapping(item) for item in items]
    except Exception as exc:
        _emit_verdicts(
            after=f"error:invalid_item:{type(exc).__name__}",
            receipt_id=f"{verdict_path.name}:verdicts:invalid_item",
            effective=False,
            detail={"path": str(verdict_path), "error": type(exc).__name__},
        )
        raise

    _emit_verdicts(
        after=f"verdicts={len(verdicts)}",
        receipt_id=f"{verdict_path.name}:verdicts:{len(verdicts)}",
        effective=bool(verdicts),
        detail={"path": str(verdict_path), "verdicts_count": len(verdicts)},
    )
    return verdicts


_COUNCIL_INVESTIGATOR_SPECS: tuple[tuple[str, str, str], ...] = (
    ("rule_archaeologist", "researcher", "Exorcise Council: Rule Archaeologist"),
    ("vision_detective", "researcher", "Exorcise Council: Vision Detective"),
    ("theater_surgeon", "researcher", "Exorcise Council: Theater Surgeon"),
    ("dual_blade_skeptic", "skeptic", "Exorcise Council: Dual-Blade Skeptic"),
)


def _format_council_brief(
    slot: str,
    title: str,
    packet: Mapping[str, Any],
    *,
    repo_root: Path,
    output_dir: Path,
    evidence_json_path: Path | None,
) -> str:
    focus = str(packet.get("focus", "")).strip()
    evidence_ref = (
        str(evidence_json_path.resolve())
        if evidence_json_path is not None
        else "(run with --json-out to persist full evidence packet)"
    )
    summary_lines: list[str] = []
    if slot == "rule_archaeologist":
        summary_lines.append(
            f"- Core instruction docs: {len(packet.get('instruction_doc_paths') or [])} "
            f"({packet.get('unit_count', 0)} units)"
        )
        summary_lines.append(
            f"- Bulk reference docs indexed: {packet.get('reference_doc_count', 0)}"
        )
        for p in packet.get("instruction_doc_paths") or []:
            summary_lines.append(f"  - `{p}`")
    elif slot == "vision_detective":
        summary_lines.append(f"- Git repo: `{packet.get('is_git_repo', False)}`")
        summary_lines.append(
            f"- Earliest commits: {len(packet.get('earliest_commits') or [])}, "
            f"Recent commits: {len(packet.get('recent_commits') or [])}, "
            f"Abandoned branches: {len(packet.get('abandoned_branches') or [])}"
        )
    elif slot == "theater_surgeon":
        summary_lines.append(
            f"- NotImplemented raises: {len(packet.get('not_implemented_raises') or [])}, "
            f"Empty bodies: {len(packet.get('empty_bodies') or [])}, "
            f"Silent excepts: {len(packet.get('silent_except_blocks') or [])}"
        )
        summary_lines.append(
            f"- Stub return dicts: {len(packet.get('stub_like_return_dicts') or [])}, "
            f"TODO comments: {len(packet.get('todo_comments') or [])}, "
            f"Unreferenced modules: {len(packet.get('unreferenced_modules') or [])}"
        )
    else:
        summary_lines.append(
            f"- Hardcoded numeric constants: {len(packet.get('hardcoded_numeric_constants') or [])}, "
            f"Silent clamping patterns: {len(packet.get('silent_clamping_patterns') or [])}, "
            f"Test file ratios: {len(packet.get('test_file_ratios') or [])}"
        )

    summary_block = "\n".join(summary_lines)
    return (
        f"# {title}\n\n"
        f"- **Repository:** `{repo_root.resolve()}`\n"
        f"- **Investigator Slot:** `{slot}`\n"
        f"- **Evidence Packet:** `{evidence_ref}`\n"
        f"- **Output Directory:** `{output_dir}`\n\n"
        f"## Mission Focus\n{focus}\n\n"
        f"## Harvested Evidence Snapshot\n{summary_block}\n\n"
        "## Required `SemanticJudgment` JSON Output Contract\n"
        "Produce a JSON list of `SemanticJudgment` objects (in `verdicts.json` inside your output directory) "
        "where each object contains:\n"
        "```json\n"
        "{\n"
        '  "judgment_id": "unique-id",\n'
        '  "source_kind": "instruction_unit | structural_fact | git_vision_delta | test_ratio | unreferenced_module",\n'
        '  "path": "relative/posix/path",\n'
        '  "start_line": 1,\n'
        '  "end_line": 1,\n'
        '  "excerpt": "exact line-anchored excerpt",\n'
        '  "is_real_security_invariant": false,\n'
        '  "security_invariant_confidence": 0.0,\n'
        '  "is_laundered_hedge": false,\n'
        '  "is_unjustified_ai_cap": false,\n'
        '  "is_bureaucratic_theater": false,\n'
        '  "intent_erosion_summary": "",\n'
        '  "rationale": "evidence-backed reasoning",\n'
        '  "interview_question": "question for human if Bucket B",\n'
        '  "rescue_objective": "concrete rescue action if Bucket C",\n'
        '  "confidence": 0.85,\n'
        f'  "evaluator_source": "council:{slot}"\n'
        "}\n"
        "```\n\n"
        "## Deliverables & Completion Protocol\n"
        f"1. Read-only investigation: do NOT mutate source files in `{repo_root.resolve()}`.\n"
        f"2. Write `{output_dir / 'deliverable.md'}` with your findings and `verdicts.json` with your `SemanticJudgment` list.\n"
        f"3. Write `{output_dir / 'DONE.json'}` with `{{\"status\": \"done\", \"slot\": \"{slot}\", \"deliverable\": \"deliverable.md\"}}` when complete.\n"
    )


def emit_council_manifest(
    repo_root: Path,
    evidence: EvidencePacket,
    manifest_out: str | Path,
    *,
    briefs_dir: str | Path | None = None,
    parent_cid: str | None = None,
    council_level: str = "L1",
    no_gh_issue: bool = True,
    evidence_json_path: str | Path | None = None,
) -> dict[str, Any]:
    """Write 4 per-investigator council briefs and a valid Fractalpus bus launch manifest JSON."""
    manifest_path = Path(manifest_out).resolve()
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_briefs_dir = (
        Path(briefs_dir).resolve()
        if briefs_dir is not None
        else (manifest_path.parent / "briefs").resolve()
    )
    resolved_briefs_dir.mkdir(parents=True, exist_ok=True)
    ev_path = Path(evidence_json_path).resolve() if evidence_json_path else None

    packets_by_slot: dict[str, Mapping[str, Any]] = {
        str(p.get("investigator", "")): p for p in evidence.council_review_packets
    }
    conversations: list[dict[str, Any]] = []
    brief_files: dict[str, str] = {}

    for slot, role, title in _COUNCIL_INVESTIGATOR_SPECS:
        brief_path = resolved_briefs_dir / f"{slot}.md"
        out_dir = (resolved_briefs_dir.parent / "outputs" / slot).resolve()
        brief_md = _format_council_brief(
            slot,
            title,
            packets_by_slot.get(slot, {}),
            repo_root=repo_root,
            output_dir=out_dir,
            evidence_json_path=ev_path,
        )
        brief_path.write_text(brief_md, encoding="utf-8")
        brief_files[slot] = str(brief_path)

        conv_entry: dict[str, Any] = {
            "slot": slot,
            "title": title,
            "role": role,
            "level": council_level,
            "auto_role_layer": True,
            "brief_file": str(brief_path),
            "output_dir": str(out_dir),
            "tags": ["exorcise", "council", slot],
        }
        if no_gh_issue:
            conv_entry["no_gh_issue"] = True
        if parent_cid:
            conv_entry["parent_conversation_id"] = str(parent_cid)
        conversations.append(conv_entry)

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(repo_root.resolve()),
        "conversations": conversations,
        "no_gh_issue": bool(no_gh_issue),
        "auto_role_layer": True,
        "read_only": True,
        "tags": ["exorcise", "council", "read-only"],
        "metadata": {
            "generator": "fractalpus.exorcist",
            "repo_name": evidence.repo_name,
            "harvested_utc": evidence.harvested_utc,
            "briefs_dir": str(resolved_briefs_dir),
            "evidence_json_path": str(ev_path) if ev_path is not None else None,
        },
    }
    if parent_cid:
        manifest["parent_conversation_id"] = str(parent_cid)

    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    emit_exorcist_decision_effect(
        organ_id="fractalpus.exorcist_cells.evaluator_jev",
        action="emit_council_manifest",
        consumer_id="exorcist.council_manifest_consumer",
        activation_mechanism=(
            "fractalpus.exorcist_cells.evaluator_jev:emit_council_manifest"
        ),
        before=(
            f"repo={evidence.repo_name},"
            f"slots={len(_COUNCIL_INVESTIGATOR_SPECS)},level={council_level}"
        ),
        after=(
            f"manifest={manifest_path.name},"
            f"conversations={len(conversations)},briefs={len(brief_files)}"
        ),
        receipt_id=f"{manifest_path.name}:{len(conversations)}",
        effective=True,
        ops_dir=None,
        detail={
            "manifest_path": str(manifest_path),
            "briefs_dir": str(resolved_briefs_dir),
            "conversation_count": len(conversations),
            "council_level": council_level,
            "no_gh_issue": bool(no_gh_issue),
        },
    )
    return {
        "manifest_path": str(manifest_path),
        "briefs_dir": str(resolved_briefs_dir),
        "brief_files": brief_files,
        "council_level": council_level,
        "no_gh_issue": bool(no_gh_issue),
        "parent_conversation_id": str(parent_cid) if parent_cid else None,
        "conversation_count": len(conversations),
    }
