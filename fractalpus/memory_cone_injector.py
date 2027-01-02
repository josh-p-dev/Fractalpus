"""Per-cone bi-temporal PPR memory, pheromone, and scar injector (<10ms).

Thin backward-compatible Strangler-Fig facade backed by drop-in cells under
``fractalpus.memory_cone_cells``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _BULLET_RE,
    _FILE_LINE_SUFFIX_RE,
    _GLOB_META_RE,
    _INLINE_CODE_RE,
    _MD_HEADING_RE,
    _OWNED_GLOBS_LINE_RE,
    _SAFE_CID_RE,
    _TOKEN_SPLIT_RE,
    _WINDOWS_DRIVE_RE,
    CANONICAL_UNVERIFIED_TRUST_TIER,
    UNVERIFIED_TRUST_TIERS,
    ScarTrustTier,
    _ancestor_scopes,
    _extract_declared_scopes,
    _extract_globs_from_markdown,
    _extract_max_chars_from_config,
    _extract_noul_probability,
    _glob_static_prefix,
    _normalize_single_glob,
    _parse_positive_int,
    _paths_overlap,
    _percentile,
    _safe_cid,
    _scar_display_summary,
    _split_inline_globs,
    _trim_word_boundary,
    is_unverified_trust_tier,
    normalize_scar_trust_tier,
)
from fractalpus.memory_cone_cells.cache_and_queries import (
    _BOARD_SUBDIR,
    _CACHE_LOCK,
    _DB_FILENAME,
    _DEFAULT_JSON_PHEROMONE_DECAY,
    _OPS_CACHE,
    _REVOCATION_CACHE,
    _REVOCATION_REL_PATHS,
    _SQLITE_CACHE,
    PheromoneEntry,
    _CachedOpsState,
    _compute_ops_signature,
    _load_ops_state_cached,
    _load_sqlite_rows_cached,
    _PprCandidate,
    _query_json_pheromones,
    _query_sqlite_pheromones,
    _resolve_board_db_path,
    _resolve_git_common_dir_pure,
    _sqlite_db_sig,
    _stat_sig,
)
from fractalpus.memory_cone_cells.cone_matching import (
    _GENERIC_TOKENS,
    _INACTIVE_STATUS_VALUES,
    _SCAR_KINDS,
    _build_cone_profile,
    _ConeProfile,
    _extract_globs_from_shift_card,
    _is_scar_record,
    _is_structurally_eligible,
    _is_valid_at_time,
    _json_pheromone_matches_cone,
    _pheromone_scope_matches_cone,
    _record_matches_cone,
    extract_owned_globs,
)
from fractalpus.memory_cone_cells.ledger_and_rerank import (
    _KNOWN_LEDGER_PARENTS,
    _LEDGER_STATES,
    _VALID_PROVENANCES,
    MODEL_SLUG_JEV_1_16_0,
    ConeInjectionResult,
    _emit_ledger_receipt,
    build_cone_ledger_records,
    rerank_scars_with_jev,
)
from fractalpus.memory_cone_cells.revocation_ops import (
    _extract_capsule_and_key_ids,
    _extract_signer_key_id,
    _is_record_revoked,
    _load_disk_revocations,
    _merge_revocation_state,
)
from fractalpus.memory_cone_cells.s0_assembly import (
    _CONE_INJECTION_MAX_CHARS_ENV,
    _MEMORY_CONE_S0_BIN_ENV,
    _MEMORY_CONE_S0_REL_CANDIDATES,
    _NATIVE_MAX_BUDGET_CHARS,
    _NATIVE_OPT_OUT_TRUTHY,
    _PLUGIN_ROOT,
    _WIN32_NO_WINDOW,
    CAPABILITY_ID,
    CONE_HEADER,
    MAX_CONE_INJECTION_CHARS,
    TARGET_LATENCY_MS,
    TIER0_CONE_MAX_CHARS,
    _assemble_cone_block_python,
    _memory_cone_s0_filenames,
    _render_cone_block,
    _try_native_cone_assembly,
    _try_native_memory_ppr,
    assemble_cone_block_s0,
    resolve_cone_injection_max_chars,
    resolve_memory_cone_s0_binary,
)
from fractalpus.research.bitemporal_pyramid import (
    BiTemporalHypergraph,
    BiTemporalRecord,
    _parse_timestamp,
    normalize_bitemporal_record,
)
from fractalpus.stigmergic_board.pheromone import Pheromone
from fractalpus.stigmergic_board.privacy import sanitize_public_text

__all__ = [
    "CANONICAL_UNVERIFIED_TRUST_TIER",
    "CAPABILITY_ID",
    "CONE_HEADER",
    "MAX_CONE_INJECTION_CHARS",
    "TARGET_LATENCY_MS",
    "TIER0_CONE_MAX_CHARS",
    "UNVERIFIED_TRUST_TIERS",
    "ConeInjectionResult",
    "ScarTrustTier",
    "assemble_cone_block_s0",
    "build_cone_ledger_records",
    "extract_owned_globs",
    "inject_cone_memory",
    "inject_tier0_cone",
    "is_unverified_trust_tier",
    "main",
    "normalize_scar_trust_tier",
    "rerank_scars_with_jev",
    "resolve_cone_injection_max_chars",
    "resolve_memory_cone_s0_binary",
]

# Explicit re-export anchor list for static checks / IDE tooling.
_REEXPORTED_SYMBOLS = (
    _BOARD_SUBDIR,
    _BULLET_RE,
    _CACHE_LOCK,
    _CONE_INJECTION_MAX_CHARS_ENV,
    _DB_FILENAME,
    _DEFAULT_JSON_PHEROMONE_DECAY,
    _FILE_LINE_SUFFIX_RE,
    _GENERIC_TOKENS,
    _GLOB_META_RE,
    _INACTIVE_STATUS_VALUES,
    _INLINE_CODE_RE,
    _KNOWN_LEDGER_PARENTS,
    _LEDGER_STATES,
    _MD_HEADING_RE,
    _MEMORY_CONE_S0_BIN_ENV,
    _MEMORY_CONE_S0_REL_CANDIDATES,
    _NATIVE_MAX_BUDGET_CHARS,
    _NATIVE_OPT_OUT_TRUTHY,
    _OPS_CACHE,
    _OWNED_GLOBS_LINE_RE,
    _PLUGIN_ROOT,
    _REVOCATION_CACHE,
    _REVOCATION_REL_PATHS,
    _SAFE_CID_RE,
    _SCAR_KINDS,
    _SQLITE_CACHE,
    _TOKEN_SPLIT_RE,
    _VALID_PROVENANCES,
    _WIN32_NO_WINDOW,
    _WINDOWS_DRIVE_RE,
    BiTemporalHypergraph,
    BiTemporalRecord,
    MODEL_SLUG_JEV_1_16_0,
    Pheromone,
    PheromoneEntry,
    _CachedOpsState,
    _ConeProfile,
    _PprCandidate,
    _ancestor_scopes,
    _assemble_cone_block_python,
    _build_cone_profile,
    _compute_ops_signature,
    _emit_ledger_receipt,
    _extract_capsule_and_key_ids,
    _extract_declared_scopes,
    _extract_globs_from_markdown,
    _extract_globs_from_shift_card,
    _extract_max_chars_from_config,
    _extract_noul_probability,
    _extract_signer_key_id,
    _glob_static_prefix,
    _is_record_revoked,
    _is_scar_record,
    _is_structurally_eligible,
    _is_valid_at_time,
    _json_pheromone_matches_cone,
    _load_disk_revocations,
    _load_ops_state_cached,
    _load_sqlite_rows_cached,
    _memory_cone_s0_filenames,
    _merge_revocation_state,
    _normalize_single_glob,
    _parse_positive_int,
    _paths_overlap,
    _percentile,
    _pheromone_scope_matches_cone,
    _query_json_pheromones,
    _query_sqlite_pheromones,
    _record_matches_cone,
    _render_cone_block,
    _resolve_board_db_path,
    _resolve_git_common_dir_pure,
    _safe_cid,
    _scar_display_summary,
    _split_inline_globs,
    _sqlite_db_sig,
    _stat_sig,
    _trim_word_boundary,
    _try_native_cone_assembly,
    _try_native_memory_ppr,
    normalize_bitemporal_record,
    subprocess,
)


def inject_cone_memory(
    repo_root: str | Path,
    *,
    owned_globs: Sequence[str] | str | None = None,
    conversation_id: str | None = None,
    shift_card_path: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    pcp_context: str = "",
    task_context: str = "",
    max_chars: int | None = None,
    as_of: str | float | None = None,
    hops: int = 2,
    top_k: int = 5,
    ops_dir: str | Path | None = None,
    board_dir: str | Path | None = None,
    record_ledger: bool = True,
    ledger_path: str | Path | None = None,
    provenance: str = "live_execution",
    trust_policy: Any = None,
    capsule_ledger: Any = None,
    revoked_capsule_ids: Sequence[str] | frozenset[str] | None = None,
    revoked_key_ids: Sequence[str] | frozenset[str] | None = None,
    use_native: bool = True,
    native_timeout_s: float = 0.25,
    native_dispatcher: Any = None,
    enable_jev_rerank: bool = False,
    include_cross_cone_scars: bool = False,
    jev_fn: Any = None,
    jev_timeout_s: float = 2.0,
    tier: str = "full",
    contract_hash: str | None = None,
    seen_digests: Any = None,
    last_digest_sha256: str | None = None,
) -> ConeInjectionResult:
    """Query cone-scoped bi-temporal PPR claims, active scars, and pheromones."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    resolved_ops = (Path(ops_dir) if ops_dir is not None else root / ".ops").resolve()
    effective_max_chars = (
        resolve_cone_injection_max_chars(root, ops_dir=resolved_ops)
        if max_chars is None
        else max(0, int(max_chars))
    )
    target_ledger = (
        Path(ledger_path) if ledger_path is not None else resolved_ops / "capability_ledger.jsonl"
    )

    norm_globs = extract_owned_globs(
        root,
        owned_globs=owned_globs,
        conversation_id=conversation_id,
        shift_card_path=shift_card_path,
        shifts_dir=shifts_dir,
        pcp_context=pcp_context,
    )

    if not norm_globs and not str(task_context or "").strip():
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ledger_ok = False
        if record_ledger:
            ledger_ok = _emit_ledger_receipt(
                target_ledger,
                glob_count=0,
                ppr_count=0,
                pheromone_count=0,
                scar_count=0,
                block_chars=0,
                elapsed_ms=elapsed_ms,
                effective=False,
                provenance=provenance,
            )
        return ConeInjectionResult(
            block="",
            owned_globs=(),
            ppr_hits=(),
            pheromone_hits=(),
            scar_hits=(),
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            cache_hit=False,
            ledger_recorded=ledger_ok,
            effective=False,
            max_chars_effective=effective_max_chars,
        )

    as_of_given = as_of is not None
    if as_of_given:
        parsed_as_of = _parse_timestamp(as_of)
        if parsed_as_of is None:
            raise ValueError(f"Invalid as_of timestamp: {as_of!r}")
        eval_ts = parsed_as_of
    else:
        eval_ts = time.time()

    profile = _build_cone_profile(norm_globs, str(task_context or ""))
    cached_state, cache_hit = _load_ops_state_cached(resolved_ops)
    rev_cids, rev_kids, signer_map, rev_corrupt, rev_key = _merge_revocation_state(
        resolved_ops,
        trust_policy=trust_policy,
        capsule_ledger=capsule_ledger,
        revoked_capsule_ids=revoked_capsule_ids,
        revoked_key_ids=revoked_key_ids,
    )

    # 1. Bi-temporal PPR recall: verified fractalpus-native memory -> Python fallback
    ppr_hits: list[dict[str, Any]] = []
    scar_hits: list[dict[str, Any]] = []
    revoked_dropped = 0
    engine = "python_fallback"
    native_used = False
    fallback_reason: str | None = None
    binary_sha256: str | None = None

    if top_k > 0 and profile.query_text.strip() and (cached_state.records_by_id or cached_state.revoked_record_ids):
        recall_k = max(top_k * 3, 15)
        norm_hops = max(1, int(hops))
        env_opted_out = os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower() in _NATIVE_OPT_OUT_TRUTHY
        eff_use_native = bool(use_native) and not env_opted_out
        verdict_sig = _stat_sig(root / ".ops" / "native_cutover_verdict.json")
        breaker_sig = _stat_sig(root / ".ops" / "native_circuit_breaker.json")
        ppr_key = (
            profile.query_text,
            str(as_of) if as_of_given else None,
            norm_hops,
            recall_k,
            eff_use_native,
            rev_key,
            verdict_sig,
            breaker_sig,
        )
        cached_entry = None
        if native_dispatcher is None:
            with _CACHE_LOCK:
                cached_entry = cached_state.ppr_cache.get(ppr_key)
        if cached_entry is not None and cached_entry[2]:
            try:
                from fractalpus.native_cutover.circuit_breaker import (
                    NativeCircuitBreaker,
                )

                if not NativeCircuitBreaker(root / ".ops" / "native_circuit_breaker.json").allow_native("memory"):
                    cached_entry = None
            except Exception:  # noqa: BLE001 - fail-closed cache invalidation
                cached_entry = None
        if cached_entry is not None:
            raw_candidates, engine, native_used, fallback_reason, binary_sha256 = cached_entry
        else:
            raw_candidates = None
            if use_native:
                native_cands, native_used, engine, fallback_reason, binary_sha256 = _try_native_memory_ppr(
                    root,
                    resolved_ops,
                    profile,
                    as_of=as_of,
                    as_of_given=as_of_given,
                    eval_ts=eval_ts,
                    hops=norm_hops,
                    recall_k=recall_k,
                    max_chars=effective_max_chars,
                    timeout_s=native_timeout_s,
                    record_ledger=record_ledger,
                    ledger_path=target_ledger,
                    native_dispatcher=native_dispatcher,
                )
                if native_used and native_cands is not None:
                    raw_candidates = native_cands
            if raw_candidates is None:
                py_results = cached_state.hypergraph.ppr_recall(
                    profile.query_text,
                    as_of=as_of,
                    hops=norm_hops,
                    top_k=recall_k,
                )
                raw_candidates = [
                    _PprCandidate(
                        record_id=it.record.record_id,
                        score=float(it.score),
                        hop_distance=int(it.hop_distance),
                    )
                    for it in py_results
                ]
            if native_dispatcher is None:
                with _CACHE_LOCK:
                    cached_state.ppr_cache[ppr_key] = (
                        raw_candidates,
                        engine,
                        native_used,
                        fallback_reason,
                        binary_sha256,
                    )

        for cand in raw_candidates:
            if cand.record_id in cached_state.revoked_record_ids:
                revoked_dropped += 1
                continue
            rec = cached_state.records_by_id.get(cand.record_id)
            if rec is None:
                continue
            if _is_record_revoked(
                rec,
                rev_cids,
                rev_kids,
                signer_map=signer_map,
                revoked_record_ids=cached_state.revoked_record_ids,
                capsule_ledger=capsule_ledger,
                revocation_store_corrupt=rev_corrupt,
            ):
                revoked_dropped += 1
                continue
            if not _is_valid_at_time(rec, eval_ts, as_of_given=as_of_given):
                continue
            if not _record_matches_cone(rec, profile):
                continue
            if _is_scar_record(rec, cached_state.scar_ids):
                if len(scar_hits) < top_k:
                    scar_hits.append(
                        {
                            "record_id": rec.record_id,
                            "kind": rec.kind,
                            "summary": sanitize_public_text(_scar_display_summary(rec)),
                            "score": round(float(cand.score), 6),
                            "hop_distance": int(cand.hop_distance),
                            "t_valid": rec.t_valid,
                            "t_invalid": rec.t_invalid,
                        }
                    )
            else:
                if len(ppr_hits) < top_k:
                    ppr_hits.append(
                        {
                            "record_id": rec.record_id,
                            "kind": rec.kind,
                            "summary": sanitize_public_text(rec.summary),
                            "score": round(float(cand.score), 6),
                            "hop_distance": int(cand.hop_distance),
                            "t_valid": rec.t_valid,
                            "t_invalid": rec.t_invalid,
                        }
                    )
            if len(ppr_hits) >= top_k and len(scar_hits) >= top_k:
                break

    # 1b. Optional S1 jev-1.16.0 scar relevance ranking (fail-open, opt-in)
    jev_rerank_used = False
    jev_fallback_reason: str | None = None
    if (enable_jev_rerank or jev_fn is not None) and top_k > 0:
        in_cone_scar_ids = {str(h.get("record_id", "")) for h in scar_hits}
        candidates_for_rerank: list[dict[str, Any]] = [
            {**h, "source_cone": "in_cone"} for h in scar_hits
        ]
        if include_cross_cone_scars and cached_state.records_by_id:
            for rid, rec in sorted(cached_state.records_by_id.items()):
                if rid in in_cone_scar_ids:
                    continue
                if not _is_scar_record(rec, cached_state.scar_ids):
                    continue
                if rid in cached_state.revoked_record_ids:
                    revoked_dropped += 1
                    continue
                if _is_record_revoked(
                    rec,
                    rev_cids,
                    rev_kids,
                    signer_map=signer_map,
                    revoked_record_ids=cached_state.revoked_record_ids,
                    capsule_ledger=capsule_ledger,
                    revocation_store_corrupt=rev_corrupt,
                ):
                    revoked_dropped += 1
                    continue
                if not _is_valid_at_time(rec, eval_ts, as_of_given=as_of_given):
                    continue
                candidates_for_rerank.append(
                    {
                        "record_id": rec.record_id,
                        "kind": rec.kind,
                        "summary": sanitize_public_text(_scar_display_summary(rec)),
                        "score": 0.0,
                        "hop_distance": -1,
                        "t_valid": rec.t_valid,
                        "t_invalid": rec.t_invalid,
                        "source_cone": "cross_cone",
                    }
                )
        if candidates_for_rerank:
            ranked_scars, jev_rerank_used, jev_fallback_reason = rerank_scars_with_jev(
                profile.query_text,
                candidates_for_rerank,
                owned_globs=norm_globs,
                jev_fn=jev_fn,
                timeout_s=jev_timeout_s,
            )
            if jev_rerank_used or not include_cross_cone_scars:
                scar_hits = ranked_scars[:top_k]
            else:
                scar_hits = [
                    h for h in ranked_scars if h.get("source_cone") == "in_cone"
                ][:top_k]

    # 2. Pheromones from SQLite WAL board (read-only) + JSON blackboard (cached)
    all_pheromones: list[dict[str, Any]] = []
    db_path = _resolve_board_db_path(root, resolved_ops, board_dir)
    if db_path is not None:
        all_pheromones.extend(
            _query_sqlite_pheromones(db_path, profile, eval_ts, as_of_given=as_of_given)
        )
    if cached_state.json_pheromones:
        all_pheromones.extend(
            _query_json_pheromones(
                cached_state.json_pheromones, profile, eval_ts, as_of_given=as_of_given
            )
        )

    repel_hits = sorted(
        (h for h in all_pheromones if h["kind"] == "repel"),
        key=lambda h: (-float(h["effective_strength"]), str(h["scope"])),
    )
    other_ph_hits = sorted(
        (h for h in all_pheromones if h["kind"] != "repel"),
        key=lambda h: (-float(h["effective_strength"]), str(h["scope"])),
    )
    ordered_pheromones = (repel_hits + other_ph_hits)[: max(0, int(top_k))]
    kept_repels = [h for h in ordered_pheromones if h["kind"] == "repel"]
    kept_others = [h for h in ordered_pheromones if h["kind"] != "repel"]

    # 3. Render compact high-SNR block (native Blood S0 bridge first when eligible, fail-closed Python fallback)
    block = ""
    env_opted_out = (
        os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower()
        in _NATIVE_OPT_OUT_TRUTHY
    )
    if (
        use_native
        and not env_opted_out
        and not ppr_hits
        and (scar_hits or ordered_pheromones)
    ):
        (
            native_block,
            bridge_native_used,
            bridge_engine,
            bridge_fallback_reason,
            bridge_sha,
        ) = _try_native_cone_assembly(
            repo_root=root,
            scar_hits=scar_hits,
            pheromone_hits=ordered_pheromones,
            eval_ts=eval_ts,
            max_chars=effective_max_chars,
            top_k=top_k,
            timeout_s=native_timeout_s,
        )
        if bridge_native_used and native_block:
            block = native_block
            native_used = True
            engine = bridge_engine or "native_blood_s0"
            fallback_reason = None
            binary_sha256 = bridge_sha or binary_sha256
        elif bridge_fallback_reason and fallback_reason is None:
            fallback_reason = bridge_fallback_reason

    if not block:
        block = _render_cone_block(
            repel_hits=kept_repels,
            scar_hits=scar_hits,
            ppr_hits=ppr_hits,
            other_ph_hits=kept_others,
            max_chars=effective_max_chars,
        )

    digest_sha256 = hashlib.sha256(block.encode("utf-8")).hexdigest() if block else ""
    deduped_suppressed = False
    if str(tier).strip().lower() == "tier0":
        from fractalpus.memory.cone_compactor import compact_tier0_cone

        tier0_budget = (
            min(effective_max_chars, TIER0_CONE_MAX_CHARS)
            if max_chars is not None
            else TIER0_CONE_MAX_CHARS
        )
        t0_res = compact_tier0_cone(
            entries=scar_hits,
            block=block,
            owned_globs=norm_globs,
            contract_hash=contract_hash,
            max_chars=tier0_budget,
            seen_digests=seen_digests,
            last_digest_sha256=last_digest_sha256,
        )
        block = t0_res.block
        digest_sha256 = t0_res.digest_sha256
        deduped_suppressed = t0_res.deduped_suppressed

    effective = bool(block)
    query_ms = (time.perf_counter() - t0) * 1000.0

    # 4. Capability ledger receipt
    ledger_ok = False
    if record_ledger:
        target_ledger = (
            Path(ledger_path) if ledger_path is not None else resolved_ops / "capability_ledger.jsonl"
        )
        ledger_ok = _emit_ledger_receipt(
            target_ledger,
            glob_count=len(norm_globs),
            ppr_count=len(ppr_hits),
            pheromone_count=len(ordered_pheromones),
            scar_count=len(scar_hits),
            block_chars=len(block),
            elapsed_ms=query_ms,
            effective=effective,
            provenance=provenance,
        )

    total_ms = (time.perf_counter() - t0) * 1000.0
    return ConeInjectionResult(
        block=block,
        owned_globs=norm_globs,
        ppr_hits=tuple(ppr_hits),
        pheromone_hits=tuple(ordered_pheromones),
        scar_hits=tuple(scar_hits),
        elapsed_ms=total_ms,
        cache_hit=cache_hit,
        ledger_recorded=ledger_ok,
        effective=effective,
        engine=engine,
        native_used=native_used,
        fallback_reason=fallback_reason,
        binary_sha256=binary_sha256,
        revoked_dropped=revoked_dropped,
        max_chars_effective=effective_max_chars,
        jev_rerank_used=jev_rerank_used,
        jev_fallback_reason=jev_fallback_reason,
        digest_sha256=digest_sha256,
        deduped_suppressed=deduped_suppressed,
    )


def inject_tier0_cone(
    repo_root: str | Path,
    *,
    owned_globs: Sequence[str] | str | None = None,
    contract_hash: str | None = None,
    max_chars: int = TIER0_CONE_MAX_CHARS,
    seen_digests: Any = None,
    last_digest_sha256: str | None = None,
    **kwargs: Any,
) -> ConeInjectionResult:
    """Convenience wrapper returning a ``<=600``-char glob-matched Tier-0 cone digest."""
    return inject_cone_memory(
        repo_root,
        owned_globs=owned_globs,
        max_chars=max_chars,
        tier="tier0",
        contract_hash=contract_hash,
        seen_digests=seen_digests,
        last_digest_sha256=last_digest_sha256,
        **kwargs,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus.memory_cone_injector")
    parser.add_argument("--repo", default=".", help="Repository root directory")
    parser.add_argument("--glob", dest="globs", action="append", default=[], help="Owned glob (repeatable)")
    parser.add_argument("--cid", default=None, help="Conversation / shift ID")
    parser.add_argument(
        "--max-chars",
        type=int,
        default=None,
        help="Override cone injection char budget (defaults to config/env)",
    )
    parser.add_argument("--as-of", default=None, help="ISO-8601 timestamp or Unix epoch")
    parser.add_argument(
        "--jev-rerank",
        action="store_true",
        help="Enable optional S1 jev-1.16.0 scar relevance reranking",
    )
    parser.add_argument(
        "--cross-cone-scars",
        action="store_true",
        help="Allow cross-cone scar candidates during Jev reranking",
    )
    parser.add_argument("--benchmark", type=int, default=0, help="Run N iterations and report latency stats")
    parser.add_argument("--no-ledger", action="store_true", help="Disable capability ledger recording")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(list(argv) if argv is not None else None)

    record_ledger = not args.no_ledger
    if args.benchmark and args.benchmark > 0:
        samples: list[float] = []
        last_res: ConeInjectionResult | None = None
        for _ in range(args.benchmark):
            res = inject_cone_memory(
                args.repo,
                owned_globs=args.globs or None,
                conversation_id=args.cid,
                max_chars=args.max_chars,
                as_of=args.as_of,
                record_ledger=record_ledger,
                enable_jev_rerank=args.jev_rerank,
                include_cross_cone_scars=args.cross_cone_scars,
            )
            samples.append(res.elapsed_ms)
            last_res = res
        ordered = sorted(samples)
        median_ms = _percentile(ordered, 50.0)
        p95_ms = _percentile(ordered, 95.0)
        report = {
            "iterations": args.benchmark,
            "min_ms": round(ordered[0], 3),
            "median_ms": round(median_ms, 3),
            "p95_ms": round(p95_ms, 3),
            "max_ms": round(ordered[-1], 3),
            "target_latency_ms": TARGET_LATENCY_MS,
            "passed": p95_ms < TARGET_LATENCY_MS,
            "effective": bool(last_res.effective) if last_res is not None else False,
            "cache_hit_last": bool(last_res.cache_hit) if last_res is not None else False,
        }
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(
                f"iterations={report['iterations']} min={report['min_ms']}ms "
                f"median={report['median_ms']}ms p95={report['p95_ms']}ms "
                f"max={report['max_ms']}ms target={TARGET_LATENCY_MS}ms "
                f"passed={report['passed']}"
            )
        return 0 if report["passed"] else 1

    res = inject_cone_memory(
        args.repo,
        owned_globs=args.globs or None,
        conversation_id=args.cid,
        max_chars=args.max_chars,
        as_of=args.as_of,
        record_ledger=record_ledger,
        enable_jev_rerank=args.jev_rerank,
        include_cross_cone_scars=args.cross_cone_scars,
    )
    if args.json:
        print(json.dumps(res.to_dict(), indent=2, sort_keys=True))
    elif res.block:
        print(res.block)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
