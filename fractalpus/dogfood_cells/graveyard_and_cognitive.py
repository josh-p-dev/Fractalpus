"""Stage 1 (Cognitive Profiler + Trace-JIT) & Stage 2 (Blackboard & Causal Graveyard).

Extracted from ``fractalpus.self_host_dogfood`` (SING-33C).
Zero imports from ``fractalpus.self_host_dogfood``.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.blackboard_g1 import (
    BlackboardEntry,
    CausalGraveyard,
    CausalScar,
    StigmergicBlackboard,
)
from fractalpus.cognitive_profiler import (
    BindingClassification,
    CognitiveProfiler,
    CognitiveTraceLedger,
    CognitiveTraceRecord,
    canonical_digest,
    utc_now_iso,
)
from fractalpus.smartscripts._primitives import (
    GuardedTrace,
    ReadSetMemoGraph,
    TraceStep,
    non_null_guard,
    range_guard,
    schema_guard,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    BLACKBOARD_FILENAME,
    COGNITIVE_TRACE_FILENAME,
    DEFAULT_SEED_SCARS,
    GRAVEYARD_FILENAME,
    GRAVEYARD_INDEX_FILENAME,
    SEEDED_TRACE_FILENAME,
    format_brief_scar_advisories,
    query_graveyard_for_brief,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    atomic_write_json as _atomic_write_json,
)
from fractalpus.vitals.dogfood_receipt_evaluator import (
    SCHEMA_VERSION,
    EngineStageReceipt,
    EvidenceClass,
)


def seed_causal_graveyard(ops_dir: str | Path) -> dict[str, Any]:
    """Seed the Stigmergic Blackboard, Causal Graveyard, and fast lookup index.

    Idempotent: re-running on an existing ``ops_dir`` updates/preserves scars
    without creating duplicate entries.
    """
    base_dir = Path(ops_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    bb_path = base_dir / BLACKBOARD_FILENAME
    gy_path = base_dir / GRAVEYARD_FILENAME
    idx_path = base_dir / GRAVEYARD_INDEX_FILENAME

    now_epoch = time.time()
    blackboard = StigmergicBlackboard.load(bb_path) if bb_path.exists() else StigmergicBlackboard(path=bb_path)
    graveyard = CausalGraveyard.load(gy_path) if gy_path.exists() else CausalGraveyard(path=gy_path)

    existing_scars = {s.scar_id for s in graveyard.query_active(include_quarantined=True)}
    seeded_count = 0
    for scar_def in DEFAULT_SEED_SCARS:
        scar_id = str(scar_def["id"])
        tags = tuple(str(t) for t in scar_def["tags"])
        if scar_id not in existing_scars:
            scar = CausalScar(
                scar_id=scar_id,
                signature=f"scar:{scar_id}",
                summary=f"{scar_def['title']}: {scar_def['summary']} Mitigation: {scar_def['mitigation']}",
                valid_at=now_epoch - 60.0,
                episode_id="self_host_dogfood_seed",
                scope_tags=tags,
                e_value=1.0,
                status="active",
            )
            graveyard.record_scar(scar)
            seeded_count += 1

        entry = BlackboardEntry(
            artifact_id=f"scar:{scar_id}",
            kind="verdict",
            author_id="self_host_dogfood",
            summary=f"[{scar_def['severity']}] {scar_def['title']}",
            salience=0.9 if scar_def["severity"] == "high" else 0.75,
            created_at=now_epoch,
            ttl_seconds=86400.0 * 30.0,
            scope_tags=tags,
            payload={
                "scar_id": scar_id,
                "mitigation": scar_def["mitigation"],
                "globs": list(scar_def["globs"]),
            },
        )
        blackboard.publish(entry)

    active_scars = graveyard.query_active(at_time=now_epoch)
    active_non_seed_scars = [
        s
        for s in active_scars
        if s.episode_id != "self_host_dogfood_seed" and s.status == "active"
    ]
    active_non_seed_scar_ids = sorted(s.scar_id for s in active_non_seed_scars)

    seed_ids = {str(s["id"]) for s in DEFAULT_SEED_SCARS}
    index_scars: list[dict[str, Any]] = [
        {**dict(s), "episode_id": "self_host_dogfood_seed", "is_seed": True, "status": "active"}
        for s in DEFAULT_SEED_SCARS
    ]
    for scar in active_non_seed_scars:
        if scar.scar_id in seed_ids:
            continue
        index_scars.append(
            {
                "id": scar.scar_id,
                "title": scar.signature or scar.scar_id,
                "summary": scar.summary,
                "mitigation": "",
                "globs": [],
                "tags": list(scar.scope_tags),
                "severity": "high",
                "evidence_kind": "live_graveyard_scar",
                "episode_id": scar.episode_id,
                "is_seed": False,
                "status": scar.status,
            }
        )

    index_payload = {
        "schema_version": SCHEMA_VERSION,
        "updated_utc": utc_now_iso(),
        "scars": index_scars,
    }
    _atomic_write_json(idx_path, index_payload)

    real_non_seed_scar_count = len(active_non_seed_scars)
    ranked_entries = blackboard.query_ranked(now=now_epoch, k=5)
    injection_preview = blackboard.render_injection(now=now_epoch, k=5)

    return {
        "blackboard_path": str(bb_path),
        "graveyard_path": str(gy_path),
        "index_path": str(idx_path),
        "total_seed_scars": len(DEFAULT_SEED_SCARS),
        "newly_seeded_scars": seeded_count,
        "active_scar_count": len(active_scars),
        "real_non_seed_scar_count": real_non_seed_scar_count,
        "active_non_seed_scar_ids": active_non_seed_scar_ids,
        "ranked_entry_count": len(ranked_entries),
        "injection_preview_chars": len(injection_preview),
        "injection_preview": injection_preview,
    }


def _parse_trace_line_to_record(raw: Mapping[str, Any]) -> CognitiveTraceRecord | None:
    """Parse either a native ``CognitiveTraceRecord`` dict or a hook telemetry envelope."""
    if "trace_signature_hash" in raw and "binding_classification" in raw:
        try:
            return CognitiveTraceRecord.from_dict(raw)
        except (KeyError, TypeError, ValueError):
            return None

    # Compact hook telemetry envelope from hooks/dogfood_telemetry_hook.py
    if "event_type" in raw and "tool_name" in raw:
        event_type_raw = raw.get("event_type")
        tool_name_raw = raw.get("tool_name")
        if not (isinstance(event_type_raw, str) and event_type_raw.strip()):
            return None
        if not (isinstance(tool_name_raw, str) and tool_name_raw.strip()):
            return None
        event_type = event_type_raw.strip()
        tool_name = tool_name_raw.strip()

        signature_raw = raw.get("signature")
        if signature_raw is not None:
            if not (isinstance(signature_raw, str) and signature_raw.strip()):
                return None
            signature = signature_raw.strip()
        else:
            signature = f"{tool_name}:call"

        status_raw = raw.get("status")
        if status_raw is not None:
            if not (isinstance(status_raw, str) and status_raw.strip()):
                return None
            status = status_raw.strip().lower()
        else:
            status = "unknown"

        duration_raw = raw.get("duration_ms")
        if duration_raw is not None:
            if not (
                isinstance(duration_raw, (int, float))
                and not isinstance(duration_raw, bool)
                and duration_raw >= 0
            ):
                return None
            duration_ms = float(duration_raw)
        else:
            duration_ms = 0.0

        ts_raw = raw.get("ts_utc")
        if ts_raw is not None:
            if not (isinstance(ts_raw, str) and ts_raw.strip()):
                return None
            timestamp_utc = ts_raw.strip()
        else:
            timestamp_utc = utc_now_iso()

        sig_hash = canonical_digest({"signature": signature, "tool_name": tool_name})
        inp_hash = canonical_digest({"event_type": event_type, "ts": str(ts_raw or "")})
        guard_result = "pass" if status == "ok" else ("bailout" if status == "error" else "not_applicable")
        return CognitiveTraceRecord(
            trace_signature_hash=sig_hash,
            tier="T3",
            perception_input_hash=inp_hash,
            perception_diff_bytes=0,
            read_set_keys=(tool_name,),
            binding_classification=BindingClassification(
                constants=[tool_name],
                inputs=[signature],
                transforms=[],
                residual_llm_slots=0,
            ),
            guard_result=guard_result,
            bailout_reason="hook_error" if status == "error" else None,
            tokens_in=0,
            tokens_out=0,
            wall_clock_ms=duration_ms,
            outcome_verified=(status == "ok"),
            timestamp_utc=timestamp_utc,
        )
    return None


def _run_stage_cognitive_profiler_and_jit(repo_root: Path, ops_dir: Path, live_mode: bool) -> EngineStageReceipt:
    t0 = time.perf_counter()
    hook_ledger_path = ops_dir / COGNITIVE_TRACE_FILENAME
    seeded_ledger_path = ops_dir / SEEDED_TRACE_FILENAME
    artifacts: list[str] = []

    records: list[CognitiveTraceRecord] = []
    source_kind = "hook_ledger"
    hook_envelopes_parsed = 0
    native_records_parsed = 0
    skipped_lines = 0

    if hook_ledger_path.is_file() and hook_ledger_path.stat().st_size > 0:
        artifacts.append(str(hook_ledger_path))
        with hook_ledger_path.open("r", encoding="utf-8-sig") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    skipped_lines += 1
                    continue
                if not isinstance(obj, Mapping):
                    skipped_lines += 1
                    continue
                is_hook = "event_type" in obj and "tool_name" in obj and "trace_signature_hash" not in obj
                rec = _parse_trace_line_to_record(obj)
                if rec is None:
                    skipped_lines += 1
                    continue
                records.append(rec)
                if is_hook:
                    hook_envelopes_parsed += 1
                else:
                    native_records_parsed += 1

    if not records:
        source_kind = "deterministic_seed"
        seeded_ledger = CognitiveTraceLedger(path=seeded_ledger_path)
        artifacts.append(str(seeded_ledger_path))
        existing = seeded_ledger.read_records()
        if not existing:
            hot_sig = canonical_digest({"op": "check_public_hygiene", "repo": "fractalpus"})
            for idx in range(6):
                rec = CognitiveTraceRecord(
                    trace_signature_hash=hot_sig,
                    tier="T3",
                    perception_input_hash=canonical_digest({"run": idx}),
                    perception_diff_bytes=128,
                    read_set_keys=("repo_manifest", "hygiene_rules"),
                    binding_classification=BindingClassification(
                        constants=["scripts/check_public_hygiene.py"],
                        inputs=["repo_root"],
                        transforms=["strip_ansi"],
                        residual_llm_slots=0,
                    ),
                    guard_result="pass",
                    tokens_in=600,
                    tokens_out=200,
                    wall_clock_ms=14.0 + idx,
                    outcome_verified=True,
                )
                seeded_ledger.append(rec)
            existing = seeded_ledger.read_records()
        records = existing
        native_records_parsed = len(records)

    profiler = CognitiveProfiler()
    summaries = profiler.summarize(records)
    promo_candidates = profiler.promotion_candidates(records)
    demotion_alerts = profiler.demotion_alerts(records)

    # Exercise ReadSetMemoGraph early-cutoff and cache hit behavior
    memo = ReadSetMemoGraph()
    memo.set_input("repo_name", repo_root.name)
    memo.set_input("hygiene_enabled", True)
    memo.define_node(
        "repo_digest",
        ["repo_name", "hygiene_enabled"],
        lambda vals: canonical_digest({"repo": vals["repo_name"], "hygiene": vals["hygiene_enabled"]}),
    )
    memo.define_node(
        "check_plan",
        ["repo_digest"],
        lambda vals: {"digest": vals["repo_digest"], "checks": ["hygiene", "graveyard", "skills"]},
    )
    _first = memo.get("check_plan")
    _second = memo.get("check_plan")
    memo.set_input("repo_name", repo_root.name)  # unchanged -> early cutoff / cache hit
    _third = memo.get("check_plan")

    # Exercise GuardedTrace + IRTGuard using evidence-derived inputs (pass run + bailout fallback run)
    observed_record_count = len(records)
    observed_signature_count = len(summaries)
    repo_name_input = repo_root.name.strip() if repo_root.name else ""
    trace = GuardedTrace(
        name="dogfood_ops_preflight",
        steps=[
            TraceStep(
                name="validate_context",
                guards=[
                    non_null_guard("repo_name"),
                    schema_guard("file_count", int),
                    range_guard("file_count", min_value=1, max_value=100000),
                    schema_guard("signature_count", int),
                    range_guard("signature_count", min_value=1, max_value=100000),
                ],
                action=lambda st: {**st, "validated": True, "route": "system1_jit"},
            ),
            TraceStep(
                name="emit_decision",
                guards=[non_null_guard("validated")],
                action=lambda st: {**st, "status": "ok"},
            ),
        ],
    )
    pass_res = trace.execute(
        {
            "repo_name": repo_name_input or None,
            "file_count": observed_record_count,
            "signature_count": observed_signature_count,
        }
    )
    bailout_res = trace.execute(
        {
            "repo_name": None,
            "file_count": observed_record_count,
            "signature_count": observed_signature_count,
        },
        fallback_t4=lambda bailout: {"status": "fallback_handled", "guard": bailout.guard_name},
        fallback_tokens=1000,
    )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    jit_ok = pass_res.succeeded and pass_res.guard_result == "pass" and bailout_res.guard_result == "bailout"
    assumed_tokens_per_t4_call = 1000
    modeled_tokens_saved = (len(promo_candidates) * assumed_tokens_per_t4_call) + (
        assumed_tokens_per_t4_call if pass_res.guard_result == "pass" else 0
    )

    has_real_telemetry = (
        source_kind == "hook_ledger" and observed_record_count > 0 and observed_signature_count > 0
    )
    if has_real_telemetry:
        stage_evidence_class: EvidenceClass = "live_local_os_or_fs" if jit_ok else "degraded"
        stage_live_verified = bool(live_mode and jit_ok)
        mode_note = "" if live_mode else " (live_mode=False; live_verified suppressed)"
        provenance_summary = (
            f"Loaded {len(records)} real trace record(s) from {hook_ledger_path} "
            f"(native_records_parsed={native_records_parsed}, "
            f"hook_envelopes_parsed={hook_envelopes_parsed}){mode_note}."
        )
    else:
        stage_evidence_class = "synthetic_smoke"
        stage_live_verified = False
        provenance_summary = (
            f"No real {COGNITIVE_TRACE_FILENAME} records found; "
            f"used {len(records)} deterministic seed trace(s) from {seeded_ledger_path}."
        )

    return EngineStageReceipt(
        engine_id="cognitive_profiler_trace_jit",
        stage_name="Cognitive Profiler + Trace-JIT",
        status="ok" if jit_ok else "degraded",
        unit_verified=bool(jit_ok),
        live_verified=stage_live_verified,
        latency_ms=elapsed_ms,
        metrics={
            "source_kind": source_kind,
            "records_ingested": len(records),
            "hook_envelopes_parsed": hook_envelopes_parsed,
            "native_records_parsed": native_records_parsed,
            "skipped_lines": skipped_lines,
            "unique_signatures": len(summaries),
            "promotion_candidates": len(promo_candidates),
            "demotion_alerts": len(demotion_alerts),
            "memo_cache_hits": memo.total_cache_hits,
            "memo_early_cutoffs": memo.total_early_cutoffs,
            "memo_recomputes": memo.total_recomputes,
            "jit_pass_succeeded": pass_res.succeeded,
            "jit_bailout_guard": bailout_res.bailout.guard_name if bailout_res.bailout else None,
        },
        artifacts=artifacts,
        measured_benefit={
            "observed_records": len(records),
            "observed_memo_cache_hits": memo.total_cache_hits,
            "observed_jit_zero_token_passes": 1 if pass_res.succeeded and pass_res.tokens_used == 0 else 0,
            "observed_promotion_candidates": len(promo_candidates),
        },
        modeled_benefit={
            "is_modeled": True,
            "assumptions": f"Assumes {assumed_tokens_per_t4_call} tokens per bypassed T4 LLM call.",
            "estimated_tokens_saved": modeled_tokens_saved,
        },
        evidence_class=stage_evidence_class,
        synthetic_smoke_ok=bool(jit_ok),
        provenance_summary=provenance_summary,
    )


def _run_stage_blackboard_graveyard(ops_dir: Path, live_mode: bool) -> EngineStageReceipt:
    t0 = time.perf_counter()
    seed_result = seed_causal_graveyard(ops_dir)
    advisories = query_graveyard_for_brief(
        globs=["docs/**", "tests/**"],
        tags=["pytest", "docs"],
        ops_dir=ops_dir,
        limit=5,
    )
    formatted = format_brief_scar_advisories(advisories)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    ok = (
        seed_result["active_scar_count"] >= len(DEFAULT_SEED_SCARS)
        and seed_result["injection_preview_chars"] < 800
        and len(advisories) >= 1
        and len(formatted) > 0
    )
    real_non_seed_scar_count = int(seed_result["real_non_seed_scar_count"])
    active_non_seed_ids = set(seed_result.get("active_non_seed_scar_ids", ()))
    non_seed_advisory_hits = [
        str(a["id"]) for a in advisories if str(a.get("id", "")) in active_non_seed_ids
    ]
    if non_seed_advisory_hits:
        stage_evidence_class: EvidenceClass = "live_local_os_or_fs" if ok else "degraded"
        stage_live_verified = bool(live_mode and ok)
        mode_note = "" if live_mode else " (live_mode=False; live_verified suppressed)"
        provenance_summary = (
            f"Matched {len(non_seed_advisory_hits)} eligible active non-seed scar(s) "
            f"in brief advisory recall ({', '.join(non_seed_advisory_hits)}) from "
            f"{seed_result['graveyard_path']}{mode_note}."
        )
    else:
        stage_evidence_class = "synthetic_smoke"
        stage_live_verified = False
        if real_non_seed_scar_count > 0:
            provenance_summary = (
                f"Found {real_non_seed_scar_count} active non-seed scar(s) in "
                f"{seed_result['graveyard_path']}, but none matched brief advisory recall."
            )
        else:
            provenance_summary = (
                "Only DEFAULT_SEED_SCARS (episode_id='self_host_dogfood_seed') are active; "
                "no eligible non-seed graveyard scar participated in advisory recall."
            )

    return EngineStageReceipt(
        engine_id="blackboard_causal_graveyard",
        stage_name="Stigmergic Blackboard & Causal Graveyard",
        status="ok" if ok else "degraded",
        unit_verified=bool(ok),
        live_verified=stage_live_verified,
        latency_ms=elapsed_ms,
        metrics={
            "total_seed_scars": seed_result["total_seed_scars"],
            "newly_seeded_scars": seed_result["newly_seeded_scars"],
            "active_scar_count": seed_result["active_scar_count"],
            "real_non_seed_scar_count": real_non_seed_scar_count,
            "non_seed_advisory_hits": non_seed_advisory_hits,
            "ranked_entry_count": seed_result["ranked_entry_count"],
            "injection_preview_chars": seed_result["injection_preview_chars"],
            "sample_query_hits": len(advisories),
            "sample_query_scar_ids": [a["id"] for a in advisories],
            "formatted_advisory_chars": len(formatted),
        },
        artifacts=[
            seed_result["blackboard_path"],
            seed_result["graveyard_path"],
            seed_result["index_path"],
        ],
        measured_benefit={
            "active_scars_indexed": seed_result["active_scar_count"],
            "brief_advisories_matched": len(advisories),
        },
        modeled_benefit={
            "is_modeled": True,
            "assumptions": "Qualitative prevention of repeat scar incidents via pre-launch brief recall.",
            "estimated_repeat_incidents_avoided": 0,
        },
        evidence_class=stage_evidence_class,
        synthetic_smoke_ok=bool(ok),
        provenance_summary=provenance_summary,
    )
