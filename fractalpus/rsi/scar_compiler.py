"""Compile Astra failures into scoped rules. No finding is executed as code."""

from __future__ import annotations

import os
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi.scar_cells.guard_emission import (
    _CLEAN as _CLEAN,
    COMPILED_GUARDS_RELPATH as COMPILED_GUARDS_RELPATH,
    COMPILED_RULES_RELPATH as COMPILED_RULES_RELPATH,
    COMPILED_TABLETS_RELPATH as COMPILED_TABLETS_RELPATH,
    DEFAULT_EXPIRES_AFTER_WAVES as DEFAULT_EXPIRES_AFTER_WAVES,
    DEFAULT_TABLET_EXPIRY_DAYS as DEFAULT_TABLET_EXPIRY_DAYS,
    GRAVEYARD_RELPATH as GRAVEYARD_RELPATH,
    PRUNING_RECEIPTS_RELPATH as PRUNING_RECEIPTS_RELPATH,
    SCHEMA_VERSION as SCHEMA_VERSION,
    CompiledScarRule as CompiledScarRule,
    _append_scars as _append_scars,
    _graveyard_event as _graveyard_event,
    _merge_compiled_guards as _merge_compiled_guards,
    _merge_compiled_tablets as _merge_compiled_tablets,
    _merge_rules as _merge_rules,
    _read_guards as _read_guards,
    _read_rules as _read_rules,
    _read_tablets as _read_tablets,
    _should_prune_item as _should_prune_item,
    compile_preflight_checks as compile_preflight_checks,
    compile_preflight_s0_rule_table as compile_preflight_s0_rule_table,
    compile_rule_to_arrival_tablet as compile_rule_to_arrival_tablet,
    compile_rule_to_guard_descriptor as compile_rule_to_guard_descriptor,
    evaluate_compiled_preflight_checks as evaluate_compiled_preflight_checks,
    evaluate_preflight_s0_command as evaluate_preflight_s0_command,
    prune_compiled_scars_and_guards as prune_compiled_scars_and_guards,
    self_test_scar_rule as self_test_scar_rule,
    synthesize_candidate_rule as synthesize_candidate_rule,
)
from fractalpus.rsi.scar_cells.rule_extraction import (
    _CODE as _CODE,
    _ITEM as _ITEM,
    _REMEDIATION_CLAUSE_RE as _REMEDIATION_CLAUSE_RE,
    _SECTION as _SECTION,
    _STRUCT_EXIT_CODE_RE as _STRUCT_EXIT_CODE_RE,
    _STRUCT_GIT_SHA_RE as _STRUCT_GIT_SHA_RE,
    _STRUCT_PR_RE as _STRUCT_PR_RE,
    _STRUCT_SEMVER_RE as _STRUCT_SEMVER_RE,
    _STRUCT_SHA256_RE as _STRUCT_SHA256_RE,
    _STRUCT_STACK_FRAME_RE as _STRUCT_STACK_FRAME_RE,
    _STRUCT_TIMESTAMP_RE as _STRUCT_TIMESTAMP_RE,
    _SUBITEM as _SUBITEM,
    _VERDICT as _VERDICT,
    _WAVE_INDEX_RE as _WAVE_INDEX_RE,
    _WIN32_NO_WINDOW as _WIN32_NO_WINDOW,
    SCAR_CATEGORIES as SCAR_CATEGORIES,
    SCAR_PIPELINE_RECEIPT_SCHEMA as SCAR_PIPELINE_RECEIPT_SCHEMA,
    SCAR_PIPELINE_SMARTSCRIPT_RELPATH as SCAR_PIPELINE_SMARTSCRIPT_RELPATH,
    _default_s1_jev_gate as _default_s1_jev_gate,
    _default_s2_openrouter_synthesize as _default_s2_openrouter_synthesize,
    _derive_wave_index as _derive_wave_index,
    _digest as _digest,
    _example as _example,
    _gather_s2_neighborhood_context as _gather_s2_neighborhood_context,
    _has_jev_api_key as _has_jev_api_key,
    _has_openrouter_api_key as _has_openrouter_api_key,
    _is_env_offline as _is_env_offline,
    _parse_utc_timestamp as _parse_utc_timestamp,
    _parse_wave_index_value as _parse_wave_index_value,
    _require_nonneg_int as _require_nonneg_int,
    _require_unit_float as _require_unit_float,
    _resolve_current_wave_index as _resolve_current_wave_index,
    _resolve_jev_model_slug as _resolve_jev_model_slug,
    _resolve_openrouter_floor_model as _resolve_openrouter_floor_model,
    _run_readonly_s2_tool as _run_readonly_s2_tool,
    _safe_resolve_under_root as _safe_resolve_under_root,
    _split_remediation_clauses as _split_remediation_clauses,
    _strip_remediation_clauses as _strip_remediation_clauses,
    _verdict as _verdict,
    extract_structural_facts_s0 as extract_structural_facts_s0,
    is_autophagy_literal_drift_noise as is_autophagy_literal_drift_noise,
    parse_astra_findings as parse_astra_findings,
    resolve_wave_id as resolve_wave_id,
    run_scar_pipeline_3gear as run_scar_pipeline_3gear,
    summarize_scar_s0_receipts as summarize_scar_s0_receipts,
)
from fractalpus.rsi.scar_dedup_bridge import dedup_scars
from fractalpus.rsi.scar_pattern_cell import (
    _BANNED as _BANNED,
    _CALL as _CALL,
    _EXTENSIONS as _EXTENSIONS,
    _FENCE as _FENCE,
    _FORBIDDEN_TOKEN as _FORBIDDEN_TOKEN,
    _INLINE as _INLINE,
    _LANGUAGES as _LANGUAGES,
    _LINE_COL as _LINE_COL,
    _PATH as _PATH,
    _PREDICATE as _PREDICATE,
    _SCOPE_LABEL as _SCOPE_LABEL,
    _SUBPROCESS as _SUBPROCESS,
    _WIN_ABS_RE as _WIN_ABS_RE,
    _WORKTREE as _WORKTREE,
    _collapse_posix_parts as _collapse_posix_parts,
    _eager_imports as _eager_imports,
    _glob_match as _glob_match,
    _globs as _globs,
    _globs_with_status as _globs_with_status,
    _has_self_package_import_inversion as _has_self_package_import_inversion,
    _infer_pattern as _infer_pattern,
    _invalid_pattern as _invalid_pattern,
    _language as _language,
    _matches as _matches,
    _name as _name,
    _normalize_single_glob as _normalize_single_glob,
    _paths as _paths,
    _PythonSource as _PythonSource,
    _resolve_finding_scope as _resolve_finding_scope,
)
from fractalpus.rsi.scar_preflight_synthesizer import (
    PreflightCheckSpec as PreflightCheckSpec,
    ScarPreflightSynthesisReport as ScarPreflightSynthesisReport,
    evaluate_preflight_checks as evaluate_preflight_checks,
    synthesize_preflight_checks as synthesize_preflight_checks,
)

_ORGAN_ID = "fractalpus.rsi.scar_compiler"
_CONSUMER_ID = "hooks.pre_commit_and_session_start_consumer"
_SURFACE = "post_tool_use"


def _emit_rsi_decision_effect(
    *,
    event: str,
    surface: str = _SURFACE,
    consumer_id: str = _CONSUMER_ID,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    dry_run: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    eff_prov = "dry_run" if dry_run else "live_execution"
    eff = False if dry_run else bool(effective)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "surface": surface,
        "event": event,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if eff else "INVOKED",
        "provenance": eff_prov,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(eff),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"rsi:{surface}:{event}",
            invoked=True,
            effective=bool(eff),
            provenance=eff_prov,
            decision_contract=contract,
            decision_effect=effect,
            detail=detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def compile_scars_from_findings(
    findings: Sequence[Mapping[str, Any]],
    *,
    repo_root: str | Path,
    source_pr: str = "#0",
    wave_id: str = "",
    clean_corpus: Sequence[tuple[str, str]] | None = None,
    expires_after_waves: int = DEFAULT_EXPIRES_AFTER_WAVES,
    created_wave_index: int = 0,
    rules_path: Path | None = None,
    graveyard_path: Path | None = None,
    tablets_path: Path | None = None,
    emit_tablets: bool = True,
    tablet_expiry_days: int = DEFAULT_TABLET_EXPIRY_DAYS,
    emit_ledger: bool = True,
    offline: bool = True,
    use_3gear: bool = True,
    jev_fn: Any = None,
    s2_fn: Any = None,
) -> dict[str, Any]:
    """Compile structured failures. An omitted verdict denotes a caller-supplied failure."""
    expires_after_waves = _require_nonneg_int(
        expires_after_waves, "expires_after_waves", min_value=1
    )
    tablet_expiry_days = _require_nonneg_int(
        tablet_expiry_days, "tablet_expiry_days", min_value=1
    )
    root = Path(repo_root)
    wave = resolve_wave_id(root, wave_id)
    target = Path(rules_path) if rules_path else root / COMPILED_RULES_RELPATH
    graveyard = Path(graveyard_path) if graveyard_path else root / GRAVEYARD_RELPATH
    tablet_target = Path(tablets_path) if tablets_path else root / COMPILED_TABLETS_RELPATH
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    pipeline_receipt: dict[str, Any] | None = None
    active_findings: Sequence[Mapping[str, Any]] = findings
    if use_3gear:
        raw_dicts = [
            f.to_dict() if isinstance(f, CompiledScarRule) else dict(f)
            for f in findings
            if isinstance(f, (CompiledScarRule, Mapping))
        ]
        active_findings, pipeline_receipt = run_scar_pipeline_3gear(
            raw_dicts,
            repo_root=root,
            offline=offline,
            jev_fn=jev_fn,
            s2_fn=s2_fn,
        )
    promoted, entries, rejected, compiled_tablets = [], [], [], []
    for finding in active_findings:
        if isinstance(finding, CompiledScarRule):
            finding = finding.to_dict()
        if not isinstance(finding, Mapping):
            continue
        if str(finding.get("verdict", "FAIL")).upper() != "FAIL" or str(
            finding.get("severity")
        ).upper() not in ("P0", "P1"):
            continue
        _, scope_resolved = _resolve_finding_scope(finding, repo_root=root)
        candidate = synthesize_candidate_rule(
            finding,
            wave_id=wave,
            source_pr=source_pr,
            expires_after_waves=expires_after_waves,
            created_wave_index=created_wave_index,
            repo_root=root,
        )
        rejection = "unresolved scope" if not scope_resolved else "no deterministic rule"
        if candidate:
            test = self_test_scar_rule(candidate, clean_corpus=clean_corpus)
            if test["passed"]:
                row = {
                    **candidate.to_dict(),
                    "created_at_utc": candidate.created_at_utc or now,
                }
                promoted.append(row)
                if emit_tablets:
                    try:
                        compiled_tablets.append(
                            compile_rule_to_arrival_tablet(
                                candidate, expiry_days=tablet_expiry_days, now_utc=now_dt
                            )
                        )
                    except (ImportError, ValueError) as exc:
                        tablet_err = f"tablet_compile_failed: {exc}"
                        rejected.append(
                            {
                                "rule_id": candidate.rule_id,
                                "passed": False,
                                "rejection_reason": tablet_err,
                            }
                        )
                continue
            rejection = test["rejection_reason"]
            rejected.append({"rule_id": candidate.rule_id, **test})
        entries.append(
            _graveyard_event(
                finding,
                rejection,
                wave,
                str(finding.get("source_pr") or source_pr),
                int(finding.get("expires_after_waves", expires_after_waves)),
                now,
                repo_root=root,
            )
        )
    tablet_errors: list[str] = []
    if promoted:
        promoted = sorted(_merge_rules(target, promoted, now), key=lambda r: str(r.get("rule_id") or ""))
    if entries:
        _append_scars(graveyard, entries)
    if compiled_tablets:
        try:
            compiled_tablets = sorted(
                _merge_compiled_tablets(tablet_target, compiled_tablets, now),
                key=lambda t: str(t.get("tablet_id") or ""),
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            tablet_errors.append(f"tablet_persist_failed: {exc}")
            compiled_tablets = []
    counts = {
        "wave_id": wave,
        "source_pr": source_pr,
        "promoted_count": len(promoted),
        "compiled_tablets_count": len(compiled_tablets),
        "graveyard_count": len(entries),
        "rejected_count": len(rejected),
    }
    if emit_ledger:
        try:
            from fractalpus.smartscripts.recorder import emit_capability_ledger_event
        except ImportError:
            pass
        else:
            emit_capability_ledger_event(
                root / ".ops/capability_ledger.jsonl",
                capability_id="rsi.scar_compiler",
                kind="organ",
                state="effective" if (promoted or compiled_tablets) else "terminal_run",
                detail=counts,
            )
        _emit_rsi_decision_effect(
            event="rsi.scar_compiler.scars_compiled",
            activation_mechanism="fractalpus/rsi/scar_compiler.py:compile_scars_from_findings",
            before=f"findings={len(findings)}",
            after=f"promoted={len(promoted)}:tablets={len(compiled_tablets)}:graveyard={len(entries)}",
            receipt_id=f"scar_compile:{wave}:{source_pr}:{len(promoted)}:{len(compiled_tablets)}:{len(entries)}",
            effective=bool(promoted or compiled_tablets),
            ops_dir=root / ".ops",
            detail=counts,
        )
    return {
        **counts,
        "promoted_rules": promoted,
        "compiled_tablets": compiled_tablets,
        "compiled_tablet_ids": [t["tablet_id"] for t in compiled_tablets],
        "tablet_errors": tablet_errors,
        "graveyard_entries": entries,
        "rejected_rules": rejected,
        "rules_path": str(target),
        "tablets_path": str(tablet_target),
        "graveyard_path": str(graveyard),
        "pipeline_receipt": pipeline_receipt,
    }


def compile_scars_from_astra_report(
    report_text_or_path: str | Path,
    *,
    repo_root: str | Path,
    source_pr: str = "#0",
    wave_id: str = "",
    clean_corpus: Sequence[tuple[str, str]] | None = None,
    expires_after_waves: int = DEFAULT_EXPIRES_AFTER_WAVES,
    created_wave_index: int = 0,
    rules_path: Path | None = None,
    graveyard_path: Path | None = None,
    tablets_path: Path | None = None,
    emit_tablets: bool = True,
    tablet_expiry_days: int = DEFAULT_TABLET_EXPIRY_DAYS,
    emit_ledger: bool = True,
    offline: bool = True,
    use_3gear: bool = True,
    jev_fn: Any = None,
    s2_fn: Any = None,
) -> dict[str, Any]:
    text = report_text_or_path
    if isinstance(text, Path):
        text = text.read_text(encoding="utf-8-sig")
    elif (
        "\n" not in text
        and len(text) < 1024
        and "\0" not in text
        and Path(text).is_file()
    ):
        text = Path(text).read_text(encoding="utf-8-sig")
    findings = parse_astra_findings(text, source_pr=source_pr)
    result = compile_scars_from_findings(
        findings,
        repo_root=repo_root,
        source_pr=source_pr,
        wave_id=wave_id,
        clean_corpus=clean_corpus,
        expires_after_waves=expires_after_waves,
        created_wave_index=created_wave_index,
        rules_path=rules_path,
        graveyard_path=graveyard_path,
        tablets_path=tablets_path,
        emit_tablets=emit_tablets,
        tablet_expiry_days=tablet_expiry_days,
        emit_ledger=emit_ledger,
        offline=offline,
        use_3gear=use_3gear,
        jev_fn=jev_fn,
        s2_fn=s2_fn,
    )
    return {**result, "verdict": _verdict(text), "findings_count": len(findings)}


def evaluate_compiled_scar_rules(
    diff_files: Sequence[str | Path],
    base_ref: str = "origin/main",
    repo_root: str | Path = ".",
    *,
    rules_path: Path | None = None,
    current_wave_index: int | None = None,
    diff_texts: Mapping[str, str] | None = None,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Check current changed-file contents, preserving multiline AST context and line numbers.

    The caller supplies the file set relative to base_ref. No git process is required.
    """
    start = time.perf_counter()
    root = Path(repo_root)
    rules = []
    for row in _read_rules(
        Path(rules_path) if rules_path else root / COMPILED_RULES_RELPATH
    ):
        try:
            rule = CompiledScarRule.from_dict(row)
        except ValueError:
            continue
        if (
            current_wave_index is not None
            and current_wave_index - rule.created_wave_index >= rule.expires_after_waves
        ):
            continue
        rules.append(rule)
    violations = []
    checked = 0
    seen = set()
    for raw in diff_files if rules else ():
        path = Path(raw)
        if path.is_absolute():
            try:
                path = path.relative_to(root.absolute())
            except ValueError:
                continue
        rel = path.as_posix().replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        if rel == ".ops" or rel.startswith(".ops/"):
            continue
        if rel in seen or ".." in rel.split("/") or rel.startswith("/") or ":" in rel:
            continue
        seen.add(rel)
        language = _language(rel)
        applicable = [
            r
            for r in rules
            if r.language in ("generic", language)
            and (
                not r.affected_globs
                or any(_glob_match(rel, g) for g in r.affected_globs)
            )
        ]
        if not applicable:
            continue
        text = diff_texts.get(rel) if diff_texts is not None else None
        if text is None:
            try:
                text = (root / rel).read_text(encoding="utf-8-sig", errors="replace")
            except (FileNotFoundError, IsADirectoryError):
                continue
        checked += 1
        source = (
            _PythonSource(text)
            if any(r.kind == "ast_predicate" for r in applicable)
            else None
        )
        for rule in applicable:
            for line in sorted(set(_matches(rule, text, source))):
                violations.append(
                    {
                        "rule_id": rule.rule_id,
                        "severity": rule.severity,
                        "path": rel,
                        "line": line,
                        "reason": rule.reason,
                        "pattern_or_ast_predicate": rule.pattern_or_ast_predicate,
                        "source_pr": rule.source_pr,
                    }
                )
    if emit_ledger:
        _emit_rsi_decision_effect(
            event="rsi.scar_compiler.rules_evaluated",
            activation_mechanism="fractalpus/rsi/scar_compiler.py:evaluate_compiled_scar_rules",
            before=f"rules={len(rules)}:diff_files={len(diff_files)}",
            after=f"checked={checked}:violations={len(violations)}:passed={not violations}",
            receipt_id=f"scar_eval:{checked}:{len(violations)}:{len(rules)}",
            effective=bool(checked > 0 or violations),
            ops_dir=root / ".ops",
            detail={
                "rules_evaluated": len(rules),
                "files_checked": checked,
                "violations_caught": len(violations),
                "passed": not violations,
            },
        )
    return {
        "passed": not violations,
        "violations": violations,
        "rules_evaluated": len(rules),
        "files_checked": checked,
        "elapsed_ms": (time.perf_counter() - start) * 1000,
    }


def distill_cross_shift_scars(
    repo_root: str | Path,
    *,
    shift_id: str = "",
    wave_id: str = "",
    current_wave_index: int | None = None,
    extra_signals: Sequence[Mapping[str, Any]] | None = None,
    min_occurrences: int = 1,
    guard_kind: str = "smartscript",
    expires_after_waves: int = DEFAULT_EXPIRES_AFTER_WAVES,
    ttl_days: int = DEFAULT_TABLET_EXPIRY_DAYS,
    superseded_rules: Mapping[str, str] | None = None,
    clean_corpus: Sequence[tuple[str, str]] | None = None,
    offline: bool = True,
    use_3gear: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """End-to-end cross-shift friction harvesting, scar compilation, guard synthesis, and pruning."""
    from fractalpus.rsi.harvest import harvest_cross_shift_friction

    root = Path(repo_root)
    wave = resolve_wave_id(root, wave_id)
    eff_wave_idx = (
        current_wave_index
        if current_wave_index is not None
        else _derive_wave_index(wave, 0, root)
    )
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    source_pr = f"shift:{shift_id or 'unknown'}"

    harvest_receipt = harvest_cross_shift_friction(
        root / ".ops",
        shift_id=shift_id,
        wave_id=wave,
        wave_index=eff_wave_idx,
        extra_signals=extra_signals,
        expires_after_waves=expires_after_waves,
        ttl_days=ttl_days,
        dry_run=dry_run,
    )

    raw_scars = (
        harvest_receipt.get("active_scars")
        if isinstance(harvest_receipt.get("active_scars"), list)
        else harvest_receipt.get("scars") or []
    )
    dedup_input: list[dict[str, str]] = [
        {
            "file": str(
                (scar.get("affected_paths") or scar.get("affected_globs") or [""])[0]
                if isinstance(
                    scar.get("affected_paths") or scar.get("affected_globs"), list
                )
                and (scar.get("affected_paths") or scar.get("affected_globs"))
                else ""
            ),
            "symbol": str(scar.get("symbol") or scar.get("rule_id") or ""),
            "error_signature": str(
                scar.get("title") or scar.get("symptom") or scar.get("reason") or ""
            ),
            "mast_category": str(scar.get("mast_category") or scar.get("severity") or ""),
        }
        for scar in raw_scars
        if isinstance(scar, Mapping)
    ]
    dedup_receipt = dedup_scars(dedup_input) if dedup_input else None

    min_occ = max(1, int(min_occurrences))
    findings: list[dict[str, Any]] = []
    for scar in raw_scars:
        if not isinstance(scar, Mapping):
            continue
        try:
            occ_raw = scar.get("occurrence_count", 1)
            occ = 1 if occ_raw is None else _require_nonneg_int(occ_raw, "occurrence_count", min_value=0)
            exp_raw = scar.get("expires_after_waves", expires_after_waves)
            exp_waves = (
                expires_after_waves
                if exp_raw is None
                else _require_nonneg_int(exp_raw, "expires_after_waves", min_value=0)
            )
            cwi_raw = scar.get("created_wave_index", eff_wave_idx)
            cwi = (
                eff_wave_idx
                if cwi_raw is None
                else _require_nonneg_int(cwi_raw, "created_wave_index", min_value=0)
            )
        except ValueError:
            continue
        if occ < min_occ:
            continue
        finding: dict[str, Any] = {
            "verdict": "FAIL",
            "severity": str(scar.get("severity") or "P1").upper(),
            "title": str(
                scar.get("title") or scar.get("symptom") or "Cross-shift friction scar"
            ),
            "reason": str(scar.get("reason") or scar.get("title") or ""),
            "counterexample": str(scar.get("counterexample") or ""),
            "affected_paths": list(
                scar.get("affected_paths") or scar.get("affected_globs") or []
            ),
            "expires_after_waves": exp_waves,
            "created_wave_index": cwi,
            "source_pr": source_pr,
        }
        for opt_key in (
            "pattern_or_ast_predicate",
            "ast_predicate",
            "regex",
            "pattern",
            "kind",
            "language",
        ):
            if scar.get(opt_key):
                finding[opt_key] = scar[opt_key]
        findings.append(finding)

    if dry_run:
        promoted_rules: list[dict[str, Any]] = []
        rejected_rules: list[dict[str, Any]] = []
        for finding in findings:
            candidate = synthesize_candidate_rule(
                finding,
                wave_id=wave,
                source_pr=source_pr,
                expires_after_waves=expires_after_waves,
                created_wave_index=eff_wave_idx,
                repo_root=root,
            )
            if candidate is None:
                continue
            test = self_test_scar_rule(candidate, clean_corpus=clean_corpus)
            if test["passed"]:
                promoted_rules.append(
                    {
                        **candidate.to_dict(),
                        "created_at_utc": candidate.created_at_utc or now_iso,
                    }
                )
            else:
                rejected_rules.append({"rule_id": candidate.rule_id, **test})
        compile_receipt: dict[str, Any] = {
            "wave_id": wave,
            "source_pr": source_pr,
            "promoted_count": len(promoted_rules),
            "compiled_tablets_count": 0,
            "graveyard_count": 0,
            "rejected_count": len(rejected_rules),
            "promoted_rules": promoted_rules,
            "compiled_tablets": [],
            "compiled_tablet_ids": [],
            "tablet_errors": [],
            "graveyard_entries": [],
            "rejected_rules": rejected_rules,
            "dry_run": True,
        }
    else:
        compile_receipt = compile_scars_from_findings(
            findings,
            repo_root=root,
            source_pr=source_pr,
            wave_id=wave,
            clean_corpus=clean_corpus,
            expires_after_waves=expires_after_waves,
            created_wave_index=eff_wave_idx,
            tablet_expiry_days=ttl_days,
            offline=offline,
            use_3gear=use_3gear,
        )

    compiled_guards: list[dict[str, Any]] = []
    for row in compile_receipt.get("promoted_rules", []):
        guard = compile_rule_to_guard_descriptor(
            row,
            guard_kind=guard_kind,
            expiry_days=ttl_days,
            now_utc=now_dt,
            clean_corpus=clean_corpus,
        )
        compiled_guards.append(guard)

    active_verified_guards = [g for g in compiled_guards if g.get("active")]
    if not dry_run and active_verified_guards:
        _merge_compiled_guards(
            root / COMPILED_GUARDS_RELPATH, active_verified_guards, now_iso
        )

    pruning_receipt = prune_compiled_scars_and_guards(
        root,
        current_wave_index=eff_wave_idx,
        now_utc=now_dt,
        superseded_rules=superseded_rules,
        dry_run=dry_run,
    )

    if dry_run:
        active_rules_count = int(pruning_receipt["after_counts"]["rules"]) + len(
            compile_receipt.get("promoted_rules", [])
        )
        active_guards_count = int(pruning_receipt["after_counts"]["guards"]) + len(
            active_verified_guards
        )
    else:
        active_rules_count = int(pruning_receipt["after_counts"]["rules"])
        active_guards_count = int(pruning_receipt["after_counts"]["guards"])

    return {
        "schema_version": SCHEMA_VERSION,
        "wave_id": wave,
        "shift_id": shift_id,
        "distilled_at_utc": now_iso,
        "dry_run": bool(dry_run),
        "harvest_receipt": harvest_receipt,
        "compile_receipt": compile_receipt,
        "compiled_guards": compiled_guards,
        "pruning_receipt": pruning_receipt,
        "dedup_receipt": dedup_receipt,
        "active_rules_count": active_rules_count,
        "active_guards_count": active_guards_count,
    }


def compile_arena_consensus_guards(
    findings: Sequence[Mapping[str, Any]],
    *,
    repo_root: str | Path,
    source_pr: str = "#arena",
    wave_id: str = "",
    guard_kind: str = "smartscript",
    expiry_days: int = DEFAULT_TABLET_EXPIRY_DAYS,
    expires_after_waves: int = DEFAULT_EXPIRES_AFTER_WAVES,
    created_wave_index: int = 0,
    clean_corpus: Sequence[tuple[str, str]] | None = None,
    guards_path: Path | None = None,
    rules_path: Path | None = None,
    graveyard_path: Path | None = None,
    tablets_path: Path | None = None,
    offline: bool = True,
    use_3gear: bool = False,
    emit_ledger: bool = True,
    dry_run: bool = False,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Compile consensus ``[P0]``/``[P1]`` arena findings into scar guards.

    Filters strictly to ``P0``/``P1`` findings, reuses ``compile_scars_from_findings``,
    ``compile_rule_to_guard_descriptor``, and ``_merge_compiled_guards`` to persist
    verified guards into ``.ops/rsi/compiled_scar_guards.json`` (unless ``dry_run=True``).
    """
    if guard_kind not in ("blood", "smartscript"):
        raise ValueError(f"Unsupported guard_kind: {guard_kind!r}")
    root = Path(repo_root)
    wave = resolve_wave_id(root, wave_id)
    eff_wave_idx = _derive_wave_index(wave, created_wave_index, root)
    ref_dt = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if ref_dt.tzinfo is None:
        ref_dt = ref_dt.replace(tzinfo=timezone.utc)
    else:
        ref_dt = ref_dt.astimezone(timezone.utc)
    now_iso = ref_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    target_guards = Path(guards_path) if guards_path else root / COMPILED_GUARDS_RELPATH

    severe_findings: list[dict[str, Any]] = []
    skipped_severity = 0
    for raw in findings:
        if not isinstance(raw, Mapping):
            skipped_severity += 1
            continue
        severity = str(raw.get("severity") or "").strip().upper()
        if severity not in ("P0", "P1"):
            skipped_severity += 1
            continue
        item = dict(raw)
        item["severity"] = severity
        item.setdefault("verdict", "FAIL")
        item.setdefault("source_pr", source_pr)
        severe_findings.append(item)

    if dry_run:
        promoted_rules: list[dict[str, Any]] = []
        rejected_rules: list[dict[str, Any]] = []
        for finding in severe_findings:
            candidate = synthesize_candidate_rule(
                finding,
                wave_id=wave,
                source_pr=source_pr,
                expires_after_waves=expires_after_waves,
                created_wave_index=eff_wave_idx,
                repo_root=root,
            )
            if candidate is None:
                rejected_rules.append(
                    {
                        "title": str(finding.get("title") or ""),
                        "severity": str(finding.get("severity") or ""),
                        "passed": False,
                        "rejection_reason": "not a compilable candidate",
                    }
                )
                continue
            test = self_test_scar_rule(candidate, clean_corpus=clean_corpus)
            if test["passed"]:
                promoted_rules.append(
                    {
                        **candidate.to_dict(),
                        "created_at_utc": candidate.created_at_utc or now_iso,
                    }
                )
            else:
                rejected_rules.append({"rule_id": candidate.rule_id, **test})
        compile_receipt: dict[str, Any] = {
            "wave_id": wave,
            "source_pr": source_pr,
            "promoted_count": len(promoted_rules),
            "compiled_tablets_count": 0,
            "graveyard_count": 0,
            "rejected_count": len(rejected_rules),
            "promoted_rules": promoted_rules,
            "rejected_rules": rejected_rules,
            "dry_run": True,
        }
    else:
        compile_receipt = compile_scars_from_findings(
            severe_findings,
            repo_root=root,
            source_pr=source_pr,
            wave_id=wave,
            clean_corpus=clean_corpus,
            expires_after_waves=expires_after_waves,
            created_wave_index=eff_wave_idx,
            rules_path=rules_path,
            graveyard_path=graveyard_path,
            tablets_path=tablets_path,
            tablet_expiry_days=expiry_days,
            emit_ledger=emit_ledger,
            offline=offline,
            use_3gear=use_3gear,
        )

    compiled_guards: list[dict[str, Any]] = []
    for row in compile_receipt.get("promoted_rules", []):
        compiled_guards.append(
            compile_rule_to_guard_descriptor(
                row,
                guard_kind=guard_kind,
                expiry_days=expiry_days,
                now_utc=ref_dt,
                clean_corpus=clean_corpus,
            )
        )

    active_verified = [g for g in compiled_guards if g.get("active")]
    persisted_guards: list[dict[str, Any]] = []
    if not dry_run and active_verified:
        persisted_guards = _merge_compiled_guards(target_guards, active_verified, now_iso)

    return {
        "schema_version": SCHEMA_VERSION,
        "wave_id": wave,
        "source_pr": source_pr,
        "guard_kind": guard_kind,
        "dry_run": bool(dry_run),
        "guards_path": str(target_guards),
        "input_count": len(findings),
        "severe_input_count": len(severe_findings),
        "skipped_non_severe_count": skipped_severity,
        "compiled_count": len(compiled_guards),
        "active_count": len(active_verified),
        "persisted_count": len(persisted_guards),
        "compiled_guards": compiled_guards,
        "persisted_guards": persisted_guards,
        "compile_receipt": compile_receipt,
        "compiled_at_utc": now_iso,
    }
