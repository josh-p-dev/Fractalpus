"""Markdown report rendering, receipt persistence, and CLI entrypoint."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import json
from pathlib import Path
import sys
from typing import Any

from .classifier import evaluate_evidence_with_intelligence
from .compost import _atomic_write_bytes, apply_lossless_compost
from .evaluator_jev import emit_council_manifest, load_council_verdicts
from .harvester_structural import harvest_repo_evidence
from .models import (
    CompostResult,
    DEFAULT_ARCHIVE_REL_DIR,
    DEFAULT_JEV_MODEL,
    DEFAULT_RECEIPT_REL_PATH,
    EVALUATION_MODE_HARVEST_ONLY,
    EVALUATION_MODE_JEV_LIVE,
    ExorcismAssessment,
    SCHEMA_VERSION,
    SemanticJudgment,
    _facade_attr,
    _utc_now_iso,
    emit_exorcist_decision_effect,
)


def _run_modularize_plan(
    repo_root: Path,
    *,
    targets: Sequence[str] | None = None,
    dry_run: bool = True,
    top_n: int = 3,
) -> dict[str, Any]:
    """Run the polyglot Amdahl Contention Radar and Strangler-Fig planner."""
    try:
        from fractalpus.architect.strangler_planner import modularize_repo
    except ImportError as exc:
        raise RuntimeError(
            f"fractalpus.architect.strangler_planner is unavailable: {exc}"
        ) from exc
    return modularize_repo(
        repo_root,
        targets=list(targets) if targets else None,
        dry_run=dry_run,
        top_n=top_n,
    )


def render_exorcism_report_markdown(
    assessment: ExorcismAssessment,
    *,
    compost_result: CompostResult | None = None,
    modularize_plan: dict[str, Any] | None = None,
) -> str:
    """Render a human-readable Markdown exorcism report."""
    ev = assessment.evidence
    stats = ev.stats
    score_label = (
        f"{assessment.exorcism_score}/100"
        if assessment.exorcism_score is not None
        else (
            "N/A (partial Jev failure — incomplete coverage)"
            if assessment.summary.get("jev_partial_failure")
            else "N/A (awaiting Intelligence evaluation)"
        )
    )

    lines: list[str] = [
        f"# Exorcism Report — `{assessment.repo_name}`",
        "",
        f"- **Schema Version:** `{assessment.schema_version}`",
        f"- **Evaluation Mode:** `{assessment.evaluation_mode}`",
        f"- **Exorcism Health Score:** {score_label}",
        f"- **Harvested UTC:** `{ev.harvested_utc}`",
        f"- **Repository Root:** `{assessment.repo_root}`",
        "",
        "## Harvested Neutral Evidence Summary",
        "",
        "| Metric | Count |",
        "| :--- | ---: |",
        f"| Scanned files | {stats.get('scanned_file_count', 0)} |",
        f"| File scan truncated | {stats.get('file_scan_truncated', False)} (max_files={stats.get('max_files')}) |",
        f"| Instruction / README / architecture docs | {stats.get('instruction_doc_count', 0)} |",
        f"| Instruction candidate units | {stats.get('instruction_unit_count', 0)} |",
        f"| Truncated oversized docs | {stats.get('truncated_doc_count', 0)} |",
        f"| Unparseable Python files | {stats.get('unparseable_py_file_count', 0)} |",
        f"| Earliest commits | {stats.get('earliest_commit_count', 0)} |",
        f"| Recent commits | {stats.get('recent_commit_count', 0)} |",
        f"| TODO/FIXME/HACK/XXX comments | {stats.get('todo_comment_count', 0)} |",
        f"| `NotImplementedError` raises | {stats.get('not_implemented_count', 0)} |",
        f"| Empty function bodies | {stats.get('empty_body_count', 0)} |",
        f"| Silent `except` blocks | {stats.get('silent_except_count', 0)} |",
        f"| Hardcoded numeric constants | {stats.get('hardcoded_numeric_count', 0)} |",
        f"| Silent clamping patterns | {stats.get('silent_clamping_count', 0)} |",
        f"| Dict-literal return functions | {stats.get('stub_like_return_dict_count', 0)} |",
        f"| Test files analyzed | {stats.get('test_file_count', 0)} |",
        f"| Unreferenced non-test Python modules | {stats.get('unreferenced_module_count', 0)} |",
        "",
    ]

    if assessment.evaluation_mode == EVALUATION_MODE_HARVEST_ONLY:
        lines.extend(
            [
                "## Awaiting Semantic Intelligence",
                "",
                "No semantic verdicts or health score were fabricated in harvest-only mode. "
                "Re-run with `--live-jev` (hosted `jev-1.16.0`) or `--council-verdicts <path>` "
                "from the `/exorcise` AI Exorcism Council.",
                "",
            ]
        )
    else:
        lines.extend(
            [
                "## Bucket A — Protected Real Invariants (`KEEP_REAL_INVARIANT`)",
                "",
            ]
        )
        if assessment.bucket_a_protected_invariants:
            for item in assessment.bucket_a_protected_invariants:
                lines.append(
                    f"- **`{item['path']}:{item['start_line']}-{item['end_line']}`** "
                    f"(confidence `{item.get('security_invariant_confidence', 0.0):.2f}`): "
                    f"{item.get('excerpt', '').strip()}"
                )
        else:
            lines.append("- None identified.")
        lines.append("")

        lines.extend(
            [
                "## Bucket B — Suspect Demons to Challenge (`CHALLENGE_SUSPECT_DEMON`)",
                "",
            ]
        )
        if assessment.bucket_b_challenge_questions:
            for item in assessment.bucket_b_challenge_questions:
                axes = ", ".join(item.get("demon_axes", ()))
                lines.append(
                    f"- **`{item['path']}:{item['start_line']}-{item['end_line']}`** "
                    f"[{axes}] — {item.get('question', '')}"
                )
        else:
            lines.append("- None identified (clean!).")
        lines.append("")

        lines.extend(
            [
                "## Bucket C — Disjoint Rescue Plan (`DISJOINT_RESCUE_PLAN`)",
                "",
            ]
        )
        if assessment.bucket_c_rescue_plan:
            for lane in assessment.bucket_c_rescue_plan:
                globs = ", ".join(f"`{g}`" for g in lane.get("owned_globs", ()))
                lines.append(
                    f"- **`{lane['lane_id']}`** ({globs}, parallelism=`{lane.get('parallelism', 'unlimited')}`): "
                    f"{lane.get('objective', '')}"
                )
        else:
            lines.append("- No rescue lanes required.")
        lines.append("")

        erosion = assessment.intent_erosion_report
        erosion_items = erosion.get("erosion_summaries", ())
        lines.extend(["## Intent Erosion Report", ""])
        if erosion_items:
            for entry in erosion_items:
                lines.append(
                    f"- **`{entry['path']}:{entry['start_line']}`**: {entry['summary']}"
                )
        else:
            lines.append("- No intent erosion findings recorded.")
        lines.append("")

    if compost_result is not None:
        lines.extend(
            [
                "## Lossless Compost Result",
                "",
                f"- **Applied:** `{compost_result.applied}`",
                f"- **Dry Run:** `{compost_result.dry_run}`",
                f"- **Protected Invariants Verified:** `{compost_result.protected_invariants_verified}`",
                f"- **Archive Dir:** `{compost_result.archive_dir or 'none'}`",
                f"- **Manifest Path:** `{compost_result.manifest_path or 'none'}`",
                f"- **Archived Files:** {len(compost_result.archived_files)}",
                f"- **Distilled Files:** {len(compost_result.distilled_files)}",
                "",
            ]
        )

    if modularize_plan is not None:
        lines.extend(
            [
                "## Modularization Plan (Strangler-Fig Cellular Splits)",
                "",
                f"- **Swarm Parallelism Score:** `{modularize_plan.get('swarm_parallelism_score')}`",
                f"- **Dry Run:** `{modularize_plan.get('dry_run')}`",
            ]
        )
        blocked_reason = modularize_plan.get("blocked_reason")
        if blocked_reason:
            lines.append(f"- **Blocked Reason:** {blocked_reason}")
        lines.append("")

        lines.extend(["### Top Monolith Locks", ""])
        top_locks = modularize_plan.get("top_locks") or ()
        if top_locks:
            for lock in top_locks:
                if isinstance(lock, Mapping):
                    lock_path = lock.get("path") or lock.get("file") or "<unknown>"
                    details: list[str] = []
                    if lock.get("score") is not None:
                        details.append(f"score={lock['score']}")
                    if lock.get("lines") is not None:
                        details.append(f"lines={lock['lines']}")
                    if lock.get("contention_score") is not None:
                        details.append(f"contention_score={lock['contention_score']}")
                    suffix = f" ({', '.join(details)})" if details else ""
                    lines.append(f"- **`{lock_path}`**{suffix}")
                else:
                    lines.append(f"- {lock}")
        else:
            lines.append("- None identified.")
        lines.append("")

        lines.extend(["### Proposed Strangler-Fig Plans", ""])
        plans = modularize_plan.get("plans") or ()
        if plans:
            format_plan_markdown = None
            try:
                from fractalpus.architect.strangler_planner import (
                    format_plan_markdown as _format_plan_markdown,
                )

                format_plan_markdown = _format_plan_markdown
            except ImportError:
                format_plan_markdown = None

            for plan in plans:
                rendered_plan: str | None = None
                if format_plan_markdown is not None and isinstance(plan, Mapping):
                    try:
                        rendered_plan = format_plan_markdown(plan)
                    except Exception:
                        rendered_plan = None
                if rendered_plan:
                    lines.append(rendered_plan)
                    lines.append("")
                elif isinstance(plan, Mapping):
                    target = plan.get("target") or plan.get("path") or plan.get("file") or "<unknown>"
                    summary = plan.get("summary") or plan.get("status") or ""
                    suffix = f": {summary}" if summary else ""
                    lines.append(f"- **`{target}`**{suffix}")
                else:
                    lines.append(f"- {plan}")
            if lines and lines[-1] != "":
                lines.append("")
        else:
            lines.append("- No plans generated.")
            lines.append("")

    rendered = "\n".join(lines)
    emit_exorcist_decision_effect(
        organ_id="fractalpus.exorcist_cells.renderer",
        action="render_exorcism_report_markdown",
        consumer_id="exorcist.report_markdown_consumer",
        activation_mechanism="fractalpus.exorcist_cells.renderer:render_exorcism_report_markdown",
        before=f"assessment:{assessment.repo_name}:{assessment.evaluation_mode}",
        after=f"markdown:{len(rendered)}_chars:{len(lines)}_lines",
        receipt_id=f"render:{assessment.repo_name}:{ev.harvested_utc}",
        effective=bool(rendered),
        ops_dir=Path(assessment.repo_root) / ".ops" if assessment.repo_root else None,
        detail={
            "repo_name": assessment.repo_name,
            "evaluation_mode": assessment.evaluation_mode,
            "markdown_chars": len(rendered),
            "line_count": len(lines),
            "has_compost_result": compost_result is not None,
            "has_modularize_plan": modularize_plan is not None,
        },
    )
    return rendered


class _NonExitingArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise ValueError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _NonExitingArgumentParser(
        prog="python -m fractalpus.exorcist",
        description="AI-Native Brownfield Repo Exorcism Engine",
    )
    parser.add_argument("--repo", default=".", help="Target repository root path.")
    parser.add_argument(
        "--harvest",
        action="store_true",
        help="Explicit harvest-only mode (default when no intelligence flag is set).",
    )
    parser.add_argument(
        "--live-jev",
        action="store_true",
        help="Evaluate harvested evidence via hosted jev-1.16.0.",
    )
    parser.add_argument(
        "--jev-model",
        default=DEFAULT_JEV_MODEL,
        help=f"Jev model id (default: {DEFAULT_JEV_MODEL}).",
    )
    parser.add_argument(
        "--receipts-path",
        default=None,
        help="Optional Jev receipt ledger JSONL path.",
    )
    parser.add_argument(
        "--council-verdicts",
        default=None,
        help="Path to semantic verdicts JSON produced by /exorcise AI council.",
    )
    parser.add_argument(
        "--report-out",
        default=None,
        help="Write Markdown exorcism report to PATH.",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Write full JSON assessment report to PATH.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full JSON assessment report to stdout.",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=None,
        help="Optional cap on scanned files (default: unbounded).",
    )
    parser.add_argument(
        "--max-doc-chars",
        type=int,
        default=200_000,
        help="Max characters read per doc/non-Python file (default: 200000).",
    )
    parser.add_argument(
        "--apply-compost",
        action="store_true",
        help="Losslessly archive and distill confirmed Bucket B targets.",
    )
    parser.add_argument(
        "--confirmed-id",
        action="append",
        default=None,
        help="Explicitly confirmed Bucket B judgment_id to compost (repeatable).",
    )
    parser.add_argument(
        "--confirmed-ids-file",
        default=None,
        help="File containing confirmed Bucket B judgment_ids (JSON list/dict or newline-separated).",
    )
    parser.add_argument(
        "--yes-all-bucket-b",
        action="store_true",
        help="Explicitly confirm composting ALL Bucket B compost_candidate items.",
    )
    parser.add_argument(
        "--include-readme",
        "--compost-non-rule-docs",
        dest="include_non_rule_docs",
        action="store_true",
        help=(
            "Opt in to composting non-rule project docs (e.g. README.md, docs/*.md). "
            "By default only agent rule/instruction/policy docs are composted."
        ),
    )
    parser.add_argument(
        "--archive-dir",
        default=None,
        help=f"Override archive root (default: <repo>/{DEFAULT_ARCHIVE_REL_DIR}).",
    )
    parser.add_argument(
        "--modularize",
        action="store_true",
        help="Run the polyglot Amdahl Contention Radar and Strangler-Fig cellular split planner for monolith god-files.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview modularization without writing files.",
    )
    parser.add_argument(
        "--modularize-top-n",
        type=int,
        default=3,
        help="Number of top monolith lock files to generate Strangler-Fig plans for (default: 3).",
    )
    parser.add_argument(
        "--modularize-target",
        action="append",
        default=None,
        help="Optional explicit target file(s) to plan for modularization (repeatable).",
    )
    parser.add_argument(
        "--council-manifest-out",
        default=None,
        help="Emit a Fractalpus bus launch manifest JSON and 4 per-investigator council briefs.",
    )
    parser.add_argument(
        "--council-briefs-dir",
        default=None,
        help="Directory for per-investigator council brief .md files (default: sibling briefs/ next to manifest).",
    )
    parser.add_argument(
        "--parent-cid",
        default=None,
        help="Optional parent conversation ID to embed in the emitted council bus manifest.",
    )
    parser.add_argument(
        "--council-level",
        choices=["L1", "L2"],
        default="L1",
        help="Org level for emitted council investigator conversations (default: L1).",
    )
    parser.add_argument(
        "--council-no-gh-issue",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Allow read-only council scouts without requiring a GitHub issue (default: True).",
    )
    return parser


def _load_confirmed_ids_file(path_str: str) -> list[str]:
    p = Path(path_str)
    if not p.is_file():
        raise ValueError(f"Confirmed IDs file not found: {p}")
    raw = p.read_text(encoding="utf-8")
    stripped = raw.strip()
    if not stripped:
        return []
    if stripped.startswith("[") or stripped.startswith("{"):
        parsed = json.loads(stripped)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
        if isinstance(parsed, Mapping) and isinstance(parsed.get("confirmed_ids"), list):
            return [str(x).strip() for x in parsed["confirmed_ids"] if str(x).strip()]
        raise ValueError(
            'Confirmed IDs JSON must be a list of strings or {"confirmed_ids": [...]}'
        )
    return [
        line.strip()
        for line in raw.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _count_ops_path_hits(assessment: ExorcismAssessment) -> int:
    """Count any harvested or classified paths that live inside ``.ops/``."""
    hits = 0
    seen: set[str] = set()

    def _check(raw_path: Any) -> None:
        nonlocal hits
        p = str(raw_path or "").replace("\\", "/").lstrip("./")
        if not p:
            return
        if p == ".ops" or p.startswith(".ops/"):
            if p not in seen:
                seen.add(p)
                hits += 1

    for doc in assessment.evidence.instruction_docs:
        _check(doc.path)
    inv = assessment.evidence.structural_inventory
    for group in (
        inv.not_implemented_raises,
        inv.empty_bodies,
        inv.silent_except_blocks,
        inv.hardcoded_numeric_constants,
        inv.stub_like_return_dicts,
        inv.test_file_ratios,
        inv.silent_clamping_patterns,
    ):
        for item in group:
            _check(item.get("path"))
    for mod in inv.unreferenced_modules:
        _check(mod.get("path") if isinstance(mod, Mapping) else mod)
    for item in assessment.bucket_a_protected_invariants:
        _check(item.get("path"))
    for item in assessment.bucket_b_challenge_questions:
        _check(item.get("path"))
    return hits


def _build_exorcism_receipt(
    assessment: ExorcismAssessment,
    *,
    jev_model: str = DEFAULT_JEV_MODEL,
    compost_result: CompostResult | None = None,
    council_manifest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a sanitized, secret-free JSON receipt for ``.ops/exorcism_receipt.json``."""
    pricing_basis = "TypeSafe Std 2027"
    est_cost_fn: Callable[[int, int], float] | None = None
    try:
        from fractalpus.budget.ledger import (
            HOSTED_JEV_PRICING_BASIS,
            estimate_hosted_jev_cost_usd,
        )

        pricing_basis = str(HOSTED_JEV_PRICING_BASIS)
        est_cost_fn = estimate_hosted_jev_cost_usd
    except ImportError:
        est_cost_fn = None

    jev_call_ids: list[str] = []
    total_input_tokens = 0
    total_output_tokens = 0
    est_cost_usd = 0.0
    answered_models: list[str] = []

    for rec in assessment.jev_receipts:
        cid = rec.get("call_id")
        if cid:
            jev_call_ids.append(str(cid))
        am = rec.get("answered_model")
        if am and str(am) not in answered_models:
            answered_models.append(str(am))
        in_tok = rec.get("input_tokens")
        out_tok = rec.get("output_tokens")
        if isinstance(in_tok, int) and in_tok > 0:
            total_input_tokens += in_tok
        if isinstance(out_tok, int) and out_tok > 0:
            total_output_tokens += out_tok
        if est_cost_fn is not None and (
            (isinstance(in_tok, int) and in_tok > 0)
            or (isinstance(out_tok, int) and out_tok > 0)
        ):
            est_cost_usd += float(
                est_cost_fn(
                    in_tok if isinstance(in_tok, int) and in_tok > 0 else 0,
                    out_tok if isinstance(out_tok, int) and out_tok > 0 else 0,
                )
            )

    summary = assessment.summary
    jev_ok = int(summary.get("jev_ok_count", 0) or 0)
    jev_failed = int(summary.get("jev_failed_count", 0) or 0)
    is_jev_mode = assessment.evaluation_mode == EVALUATION_MODE_JEV_LIVE
    fallback_mode: str | None = None
    if is_jev_mode and jev_ok == 0:
        fallback_mode = "fallback_deterministic"

    archive_sha256s: dict[str, str] = {}
    if compost_result is not None:
        for entry in compost_result.archived_files:
            orig = str(entry.get("original_path", "")).replace("\\", "/")
            sha = str(entry.get("sha256", ""))
            if orig and sha:
                archive_sha256s[orig] = sha

    model_id: str | None
    if is_jev_mode:
        model_id = answered_models[0] if answered_models else jev_model
    else:
        model_id = None

    count_ops_fn = _facade_attr("_count_ops_path_hits", _count_ops_path_hits)
    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": _utc_now_iso(),
        "repo_name": assessment.repo_name,
        "evaluation_mode": assessment.evaluation_mode,
        "model_id": model_id,
        "pricing_basis": pricing_basis,
        "est_cost_usd": round(est_cost_usd, 8),
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "jev_call_ids": jev_call_ids,
        "jev_receipts_count": len(assessment.jev_receipts),
        "jev_ok_count": jev_ok,
        "jev_failed_count": jev_failed,
        "fallback_mode": fallback_mode,
        "ops_path_hits": count_ops_fn(assessment),
        "archive_sha256s": archive_sha256s,
        "bucket_counts": {
            "bucket_a": int(summary.get("bucket_a_count", 0) or 0),
            "bucket_b": int(summary.get("bucket_b_count", 0) or 0),
            "bucket_c_lanes": int(summary.get("bucket_c_lanes", 0) or 0),
        },
        "dry_run": compost_result is None or compost_result.dry_run,
        **(
            {"council_manifest": dict(council_manifest)}
            if council_manifest is not None
            else {}
        ),
    }


def _persist_exorcism_receipt(repo_root: Path, receipt: dict[str, Any]) -> Path:
    receipt_path = repo_root / DEFAULT_RECEIPT_REL_PATH
    receipt_id = (
        f"receipt:{receipt.get('repo_name', repo_root.name)}:"
        f"{receipt.get('timestamp_utc', 'unknown')}"
    )
    ops_dir = repo_root / ".ops"
    try:
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(receipt, indent=2, sort_keys=False) + "\n").encode(
            "utf-8"
        )
        _atomic_write_bytes(receipt_path, payload)
    except Exception as exc:
        emit_exorcist_decision_effect(
            organ_id="fractalpus.exorcist_cells.renderer",
            action="persist_exorcism_receipt",
            consumer_id="exorcist.receipt_consumer",
            activation_mechanism="fractalpus.exorcist_cells.renderer:_persist_exorcism_receipt",
            before=f"receipt_pending:{receipt_path.as_posix()}",
            after=f"receipt_write_failed:{type(exc).__name__}",
            receipt_id=receipt_id,
            effective=False,
            crash_count=1,
            ops_dir=ops_dir,
            detail={
                "receipt_path": receipt_path.as_posix(),
                "error_type": type(exc).__name__,
            },
        )
        raise
    emit_exorcist_decision_effect(
        organ_id="fractalpus.exorcist_cells.renderer",
        action="persist_exorcism_receipt",
        consumer_id="exorcist.receipt_consumer",
        activation_mechanism="fractalpus.exorcist_cells.renderer:_persist_exorcism_receipt",
        before=f"receipt_pending:{receipt_path.as_posix()}",
        after=f"receipt_written:{len(payload)}_bytes",
        receipt_id=receipt_id,
        effective=True,
        ops_dir=ops_dir,
        detail={
            "receipt_path": receipt_path.as_posix(),
            "bytes_written": len(payload),
            "evaluation_mode": receipt.get("evaluation_mode"),
        },
    )
    return receipt_path


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -B -m fractalpus.exorcist``."""
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except ValueError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.live_jev and args.council_verdicts:
        sys.stderr.write(
            "error: --live-jev and --council-verdicts are mutually exclusive\n"
        )
        return 2
    if args.harvest and (args.live_jev or args.council_verdicts):
        sys.stderr.write(
            "error: --harvest cannot be combined with --live-jev or --council-verdicts\n"
        )
        return 2

    repo_root = Path(args.repo).resolve()
    if not repo_root.is_dir():
        sys.stderr.write(f"error: repository directory not found: {repo_root}\n")
        return 2

    has_intelligence = bool(args.live_jev or args.council_verdicts)
    if args.apply_compost and not has_intelligence:
        sys.stderr.write(
            "error: --apply-compost requires --live-jev or --council-verdicts\n"
        )
        return 2

    confirmed_judgment_ids: list[str] | None = None
    if args.apply_compost:
        if (
            not args.yes_all_bucket_b
            and not args.confirmed_id
            and not args.confirmed_ids_file
        ):
            sys.stderr.write(
                "error: --apply-compost requires --confirmed-id, "
                "--confirmed-ids-file, or --yes-all-bucket-b\n"
            )
            return 2
        if not args.yes_all_bucket_b:
            ids: list[str] = []
            if args.confirmed_id:
                ids.extend(str(x).strip() for x in args.confirmed_id if str(x).strip())
            if args.confirmed_ids_file:
                load_confirmed_ids_fn = _facade_attr(
                    "_load_confirmed_ids_file", _load_confirmed_ids_file
                )
                try:
                    ids.extend(load_confirmed_ids_fn(args.confirmed_ids_file))
                except (ValueError, OSError, json.JSONDecodeError) as exc:
                    sys.stderr.write(f"error: {exc}\n")
                    return 2
            confirmed_judgment_ids = list(dict.fromkeys(ids))

    verdicts: list[SemanticJudgment] | None = None
    if args.council_verdicts:
        load_verdicts_fn = _facade_attr(
            "load_council_verdicts", load_council_verdicts
        )
        try:
            verdicts = load_verdicts_fn(args.council_verdicts)
        except ValueError as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 2

    harvest_fn = _facade_attr("harvest_repo_evidence", harvest_repo_evidence)
    evaluate_fn = _facade_attr(
        "evaluate_evidence_with_intelligence", evaluate_evidence_with_intelligence
    )
    apply_compost_fn = _facade_attr("apply_lossless_compost", apply_lossless_compost)
    modularize_fn = _facade_attr("_run_modularize_plan", _run_modularize_plan)
    emit_manifest_fn = _facade_attr("emit_council_manifest", emit_council_manifest)
    render_report_fn = _facade_attr(
        "render_exorcism_report_markdown", render_exorcism_report_markdown
    )
    build_receipt_fn = _facade_attr("_build_exorcism_receipt", _build_exorcism_receipt)
    persist_receipt_fn = _facade_attr(
        "_persist_exorcism_receipt", _persist_exorcism_receipt
    )

    try:
        evidence = harvest_fn(
            repo_root,
            max_doc_chars=args.max_doc_chars,
            max_files=args.max_files,
        )
        assessment = evaluate_fn(
            evidence,
            live_jev=bool(args.live_jev),
            council_verdicts=verdicts,
            jev_model=args.jev_model,
            receipts_path=args.receipts_path,
            include_non_rule_docs=bool(args.include_non_rule_docs),
        )
        compost_result: CompostResult | None = None
        if args.apply_compost:
            compost_result = apply_compost_fn(
                repo_root,
                assessment,
                dry_run=False,
                archive_root=args.archive_dir,
                confirmed_judgment_ids=confirmed_judgment_ids,
                include_non_rule_docs=bool(args.include_non_rule_docs),
            )
        modularize_plan: dict[str, Any] | None = None
        if args.modularize:
            modularize_plan = modularize_fn(
                repo_root,
                targets=args.modularize_target,
                dry_run=True,
                top_n=args.modularize_top_n,
            )
        council_manifest_meta: dict[str, Any] | None = None
        if args.council_manifest_out:
            council_manifest_meta = emit_manifest_fn(
                repo_root,
                evidence,
                args.council_manifest_out,
                briefs_dir=args.council_briefs_dir,
                parent_cid=args.parent_cid,
                council_level=args.council_level,
                no_gh_issue=bool(args.council_no_gh_issue),
                evidence_json_path=args.json_out,
            )
    except (ValueError, RuntimeError, FileNotFoundError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    report_md = render_report_fn(
        assessment,
        compost_result=compost_result,
        modularize_plan=modularize_plan,
    )
    receipt = build_receipt_fn(
        assessment,
        jev_model=args.jev_model,
        compost_result=compost_result,
        council_manifest=council_manifest_meta,
    )
    persist_receipt_fn(repo_root, receipt)

    payload = assessment.to_dict()
    payload["exorcism_receipt"] = receipt
    if compost_result is not None:
        payload["compost_result"] = compost_result.to_dict()
    if modularize_plan is not None:
        payload["modularize_plan"] = modularize_plan
    if council_manifest_meta is not None:
        payload["council_manifest"] = council_manifest_meta

    if args.report_out:
        out_path = Path(args.report_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report_md + "\n", encoding="utf-8")

    if args.json_out:
        json_path = Path(args.json_out)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(payload, indent=2, sort_keys=False) + "\n",
            encoding="utf-8",
        )

    if args.json:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=False) + "\n")
    else:
        sys.stdout.write(report_md + "\n")
    return 0
