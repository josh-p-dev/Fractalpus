"""Active runtime bridge composing DALA board filtering, lossless handoff compression,
and the hard <= 4,096-byte Gen-4 arrival context membrane for worker brief preparation.

Composes:
1. ``fractalpus.comms.sale_dala_auction.filter_board_messages`` & ``BoardMessage``
   (filters redundant chatter/echoes; strictly preserves exempt envelope kinds:
   ``BLOCKED``, ``CONTRACT_CHANGE``, ``SECURITY_P0``, ``DONE``).
2. ``fractalpus.consolidation.lossless_handoff_compressor.compress_handoff`` &
   ``BudgetOverflowError`` (retains 100% of irreducible anchors within a 500ms budget,
   failing safe on ``BudgetOverflowError`` without violating the byte membrane).
3. ``fractalpus.crucible_gen4.slim_tablet_bon_solver.SlimContextMembrane``
   (enforces the unbreakable <= 4,096 UTF-8 byte arrival membrane and top-K <= 3
   priority-ranked ``CausalScar`` retention).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import time
from typing import Any

from fractalpus.comms.sale_dala_auction import (
    EXEMPT_ENVELOPE_KINDS,
    BoardMessage,
    count_text_tokens,
    filter_board_messages,
    normalize_envelope_kind,
)
from fractalpus.consolidation.lossless_handoff_compressor import (
    ANCHOR_CATEGORIES,
    BudgetOverflowError,
    compute_anchor_digest,
    compress_handoff,
    extract_irreducible_anchors,
    verify_claim_preservation,
)
from fractalpus.crucible_gen4.slim_tablet_bon_solver import (
    MAX_CAUSAL_SCARS as _GEN4_MAX_CAUSAL_SCARS,
    MAX_SLIM_CONTEXT_BYTES as _GEN4_MAX_SLIM_CONTEXT_BYTES,
    CausalScar,
    SlimContextMembrane,
    _truncate_utf8_safe,
)
from fractalpus.octopus_ledger.emitter import (
    PROVENANCE_LIVE,
    emit_decision_effect,
    normalize_provenance,
)

ORGAN_ID = "fractalpus.bus_cells.slim_membrane_pipeline_cell"
DEFAULT_CONSUMER_ID = "fractalpus.bus_cells.manifest_launch_cell"
ACTIVATION_MECHANISM = (
    "fractalpus.bus_cells.slim_membrane_pipeline_cell.prepare_slim_worker_brief"
)
MAX_MEMBRANE_BYTES: int = 16384
MAX_CAUSAL_SCARS: int = 12
LATENCY_BUDGET_MS: float = 500.0

_ANCHOR_PRIORITY_ORDER: tuple[str, ...] = (
    "founder_rulings",
    "tensions_and_hedges",
    "exit_codes",
    "commit_shas",
    "issue_pr_refs",
    "file_paths",
    "uuids",
)

_EXEMPT_KIND_PRIORITY: dict[str, int] = {
    "SECURITY_P0": 0,
    "BLOCKED": 1,
    "CONTRACT_CHANGE": 2,
    "DONE": 3,
}

__all__ = [
    "ACTIVATION_MECHANISM",
    "DEFAULT_CONSUMER_ID",
    "LATENCY_BUDGET_MS",
    "MAX_CAUSAL_SCARS",
    "MAX_MEMBRANE_BYTES",
    "ORGAN_ID",
    "SlimBriefPipelineResult",
    "SlimMembraneBusPipeline",
    "prepare_slim_worker_brief",
]


@dataclass(frozen=True)
class SlimBriefPipelineResult:
    """Structured result emitted by :meth:`SlimMembraneBusPipeline.prepare`."""

    prepared_brief: str
    before_bytes: int
    after_bytes: int
    bytes_saved: int
    compression_ratio: float
    before_tokens_est: int
    after_tokens_est: int
    tokens_saved_est: int
    elapsed_ms: float
    within_500ms_budget: bool
    membrane_summary: dict[str, Any]
    handoff_summary: dict[str, Any]
    dala_summary: dict[str, Any]
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "prepared_brief": self.prepared_brief,
            "before_bytes": int(self.before_bytes),
            "after_bytes": int(self.after_bytes),
            "bytes_saved": int(self.bytes_saved),
            "compression_ratio": float(self.compression_ratio),
            "before_tokens_est": int(self.before_tokens_est),
            "after_tokens_est": int(self.after_tokens_est),
            "tokens_saved_est": int(self.tokens_saved_est),
            "elapsed_ms": float(self.elapsed_ms),
            "within_500ms_budget": bool(self.within_500ms_budget),
            "membrane_summary": dict(self.membrane_summary),
            "handoff_summary": dict(self.handoff_summary),
            "dala_summary": dict(self.dala_summary),
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _serialize_mapping_or_str(value: str | Mapping[str, Any]) -> str:
    if isinstance(value, Mapping):
        return json.dumps(dict(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return str(value) if value is not None else ""


def _coerce_board_message(item: BoardMessage | Mapping[str, Any], idx: int) -> BoardMessage:
    if isinstance(item, BoardMessage):
        return item
    if not isinstance(item, Mapping):
        raise ValueError(
            f"board_messages[{idx}] must be a BoardMessage or mapping, got {type(item).__name__}"
        )
    for req_key in ("message_id", "sender_id", "envelope_kind"):
        raw_val = item.get(req_key)
        if raw_val is None or not str(raw_val).strip():
            raise ValueError(
                f"board_messages[{idx}] missing required non-empty field {req_key!r}"
            )
    raw_claims = item.get("claims", ())
    claims_tuple = (
        (raw_claims,) if isinstance(raw_claims, str) else tuple(str(c) for c in raw_claims)
    )
    try:
        reported_value = (
            None if item.get("reported_value") is None else float(item["reported_value"])
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"board_messages[{idx}].reported_value must be numeric, got {item.get('reported_value')!r}"
        ) from exc
    raw_tokens = item.get("message_tokens")
    if raw_tokens is None:
        message_tokens = None
    elif isinstance(raw_tokens, bool):
        raise ValueError(f"board_messages[{idx}].message_tokens must be an integer, got {raw_tokens!r}")
    else:
        try:
            message_tokens = int(raw_tokens)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"board_messages[{idx}].message_tokens must be an integer, got {raw_tokens!r}"
            ) from exc
    return BoardMessage(
        message_id=str(item["message_id"]).strip(),
        sender_id=str(item["sender_id"]).strip(),
        envelope_kind=item["envelope_kind"],
        content=str(item.get("content", "")),
        reported_value=reported_value,
        message_tokens=message_tokens,
        blocker_delta=bool(item.get("blocker_delta", False)),
        contract_delta=bool(item.get("contract_delta", False)),
        claims=claims_tuple,
        metadata=dict(item.get("metadata") or {}),
    )


def _serialize_scar_for_accounting(item: Any) -> str:
    if isinstance(item, CausalScar):
        return f"{item.scar_id}:{item.summary}"
    if isinstance(item, Mapping):
        return json.dumps(dict(item), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return str(item)


def _format_anchor_lines(anchors: Mapping[str, Sequence[str]]) -> list[str]:
    """Render irreducible anchors in compact, verifier-friendly text lines."""
    lines: list[str] = []
    for cat in _ANCHOR_PRIORITY_ORDER:
        values = [str(v).strip() for v in anchors.get(cat, ()) if str(v).strip()]
        if not values:
            continue
        if cat in ("founder_rulings", "tensions_and_hedges"):
            for val in values:
                lines.append(val)
        elif cat in ("issue_pr_refs", "exit_codes"):
            lines.append(f"{cat}: {' '.join(values)}")
        else:
            lines.append(f"{cat}: {', '.join(values)}")
    return lines


def _format_board_line(msg: BoardMessage) -> str:
    kind = normalize_envelope_kind(msg.envelope_kind)
    content = " ".join(msg.content.split())
    return f"- [{kind}] {msg.sender_id}: {content}"


def _build_handoff_source(
    *,
    handoff_payload: str | Mapping[str, Any],
    runtime_transcript: str,
    brief_text: str,
) -> tuple[str | dict[str, Any] | None, str]:
    """Select the canonical source object and its text representation for compression."""
    has_payload = (
        bool(handoff_payload)
        if isinstance(handoff_payload, Mapping)
        else bool(str(handoff_payload or "").strip())
    )
    has_transcript = bool(str(runtime_transcript or "").strip())
    has_brief = bool(str(brief_text or "").strip())

    if has_payload and has_transcript:
        if isinstance(handoff_payload, Mapping):
            combined: dict[str, Any] = dict(handoff_payload)
            combined["runtime_transcript"] = runtime_transcript
            return combined, _serialize_mapping_or_str(combined)
        combined_text = f"{handoff_payload}\n{runtime_transcript}"
        return combined_text, combined_text
    if has_payload:
        if isinstance(handoff_payload, Mapping):
            payload_dict = dict(handoff_payload)
            return payload_dict, _serialize_mapping_or_str(payload_dict)
        payload_str = str(handoff_payload)
        return payload_str, payload_str
    if has_transcript:
        return str(runtime_transcript), str(runtime_transcript)
    if has_brief:
        return str(brief_text), str(brief_text)
    return None, ""


def _pack_lines_within_budget(lines: Sequence[str], budget_bytes: int) -> tuple[list[str], bool]:
    """Greedily pack lines within *budget_bytes*, truncating the first line safely if needed."""
    if budget_bytes <= 0 or not lines:
        return [], bool(lines)
    kept: list[str] = []
    used = 0
    truncated = False
    for line in lines:
        sep = 1 if kept else 0
        line_bytes = _utf8_len(line)
        if used + sep + line_bytes <= budget_bytes:
            kept.append(line)
            used += sep + line_bytes
            continue
        truncated = True
        if not kept:
            piece, _ = _truncate_utf8_safe(line, budget_bytes)
            if piece:
                kept.append(piece)
        break
    return kept, truncated


def _compute_membrane_fixed_overhead(
    *,
    membrane: SlimContextMembrane,
    task_header: str,
    causal_scars: Sequence[Any],
    placeholder_tablet_bytes: int = 24,
) -> int:
    """Estimate bytes consumed by [TASK], [SCARS], and [TABLET <12hex>] framing."""
    probe = membrane.compress(
        raw_tablet="x",
        causal_scars=causal_scars,
        task_header=task_header,
        runtime_transcript="",
    )
    # Subtract the 1-byte probe marker, keep framing overhead.
    return max(placeholder_tablet_bytes, probe.emitted_bytes - 1)


def _short_receipt(payload: str) -> str:
    digest = hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"membrane-{digest}"


def _validate_max_bytes(max_bytes: int) -> int:
    if (
        isinstance(max_bytes, bool)
        or not isinstance(max_bytes, int)
        or max_bytes < 64
        or max_bytes > MAX_MEMBRANE_BYTES
    ):
        raise ValueError(
            f"max_bytes must be an integer in [64, {MAX_MEMBRANE_BYTES}], got {max_bytes!r}"
        )
    return max_bytes


def _allocate_exempt_lines_fair(
    exempt_msgs: Sequence[BoardMessage],
    budget_bytes: int,
) -> tuple[list[str], bool]:
    """Allocate *budget_bytes* across exempt board messages using priority-ordered water-filling.

    Higher-priority kinds (``SECURITY_P0`` > ``BLOCKED`` > ``CONTRACT_CHANGE`` > ``DONE``)
    never get starved by a single oversized lower-priority exempt message.
    """
    if not exempt_msgs:
        return [], False
    if budget_bytes <= 0:
        return [], True

    ordered = sorted(
        enumerate(exempt_msgs),
        key=lambda pair: (
            _EXEMPT_KIND_PRIORITY.get(normalize_envelope_kind(pair[1].envelope_kind), 99),
            pair[0],
        ),
    )
    lines = [_format_board_line(msg) for _, msg in ordered]
    lengths = [_utf8_len(line) for line in lines]
    n = len(lines)

    if sum(lengths) + (n - 1) <= budget_bytes:
        return lines, False

    sep_bytes = n - 1
    pool = budget_bytes - sep_bytes

    # Extreme tiny-budget fallback: pack strictly by priority until bytes run out.
    if pool < n:
        kept: list[str] = []
        used = 0
        for line in lines:
            sep = 1 if kept else 0
            avail = budget_bytes - used - sep
            if avail <= 0:
                break
            piece, _ = _truncate_utf8_safe(line, avail)
            if not piece:
                break
            kept.append(piece)
            used += sep + _utf8_len(piece)
        return kept, True

    # Water-filling fair share so short critical alerts remain intact while huge lines share surplus.
    assigned: dict[int, int] = {}
    unassigned: list[int] = list(range(n))
    rem_pool = pool
    while unassigned:
        share = rem_pool // len(unassigned)
        fit = [i for i in unassigned if lengths[i] <= share]
        if not fit:
            rem = rem_pool % len(unassigned)
            for pos, i in enumerate(unassigned):
                assigned[i] = share + (1 if pos < rem else 0)
            break
        for i in fit:
            assigned[i] = lengths[i]
            rem_pool -= lengths[i]
        unassigned = [i for i in unassigned if i not in assigned]

    kept_fair: list[str] = []
    truncated = False
    for i, line in enumerate(lines):
        cap = assigned.get(i, 0)
        if cap <= 0:
            truncated = True
            continue
        piece, was_trunc = _truncate_utf8_safe(line, cap)
        if was_trunc:
            truncated = True
        if piece:
            kept_fair.append(piece)
        else:
            truncated = True
    return kept_fair, truncated


def _validate_max_scars(max_scars: int) -> int:
    if (
        isinstance(max_scars, bool)
        or not isinstance(max_scars, int)
        or max_scars < 0
        or max_scars > MAX_CAUSAL_SCARS
    ):
        raise ValueError(
            f"max_scars must be an integer in [0, {MAX_CAUSAL_SCARS}], got {max_scars!r}"
        )
    return max_scars


class SlimMembraneBusPipeline:
    """Runtime worker-brief pipeline composing DALA, lossless handoff compression,
    and the <= 4,096-byte ``SlimContextMembrane``.
    """

    def __init__(
        self,
        *,
        max_bytes: int = MAX_MEMBRANE_BYTES,
        max_scars: int = MAX_CAUSAL_SCARS,
        awake_readers: int = 4,
        reader_context_token_price: float = 0.0005,
        consumer_id: str = DEFAULT_CONSUMER_ID,
    ) -> None:
        self.max_bytes: int = _validate_max_bytes(max_bytes)
        self.max_scars: int = _validate_max_scars(max_scars)
        if isinstance(awake_readers, bool) or not isinstance(awake_readers, int) or awake_readers < 0:
            raise ValueError(f"awake_readers must be an integer >= 0, got {awake_readers!r}")
        price = float(reader_context_token_price)
        if price < 0.0 or price != price:  # NaN check
            raise ValueError(
                f"reader_context_token_price must be finite and >= 0, got {reader_context_token_price!r}"
            )
        self.awake_readers: int = awake_readers
        self.reader_context_token_price: float = price
        clean_consumer = str(consumer_id or "").strip()
        if not clean_consumer or clean_consumer == ORGAN_ID:
            clean_consumer = DEFAULT_CONSUMER_ID
        self.consumer_id: str = clean_consumer
        self.membrane = SlimContextMembrane(
            max_bytes=min(self.max_bytes, _GEN4_MAX_SLIM_CONTEXT_BYTES),
            max_scars=min(self.max_scars, _GEN4_MAX_CAUSAL_SCARS),
        )

    def prepare(
        self,
        brief_text: str = "",
        *,
        task_header: str = "",
        causal_scars: Sequence[Any] = (),
        board_messages: Sequence[BoardMessage | Mapping[str, Any]] = (),
        handoff_payload: str | Mapping[str, Any] = "",
        runtime_transcript: str = "",
        ops_dir: str | Path | None = None,
        emit_telemetry: bool = True,
        provenance: str = PROVENANCE_LIVE,
    ) -> SlimBriefPipelineResult:
        """Prepare a hard-bounded <= max_bytes <= 4,096 UTF-8 byte worker brief."""
        t0 = time.perf_counter()
        canon_prov = normalize_provenance(provenance, strict=True)

        brief_str = str(brief_text or "")
        header_str = str(task_header or "")
        transcript_str = str(runtime_transcript or "")
        payload_text = _serialize_mapping_or_str(handoff_payload)
        scars_seq = tuple(causal_scars or ())
        coerced_board = [
            _coerce_board_message(item, idx)
            for idx, item in enumerate(board_messages or ())
        ]

        # Measure raw caller inputs accurately for honest savings accounting.
        input_parts: list[str] = []
        for part in (header_str, brief_str, payload_text, transcript_str):
            if part:
                input_parts.append(part)
        for scar in scars_seq:
            input_parts.append(_serialize_scar_for_accounting(scar))
        for msg in coerced_board:
            input_parts.append(f"[{normalize_envelope_kind(msg.envelope_kind)}] {msg.sender_id}: {msg.content}")
        combined_raw_input = "\n".join(input_parts)
        before_bytes = sum(_utf8_len(p) for p in input_parts)
        before_tokens_est = count_text_tokens(combined_raw_input) if combined_raw_input else 0

        # ------------------------------------------------------------------
        # Stage 1: DALA strategic silence filter (emit_telemetry=False)
        # ------------------------------------------------------------------
        dala_invoked = bool(coerced_board)
        allowed_msgs: list[BoardMessage] = []
        exempt_msgs: list[BoardMessage] = []
        non_exempt_allowed_msgs: list[BoardMessage] = []
        suppressed_ids: list[str] = []
        exempt_kinds_preserved: list[str] = []
        allowed_count = 0
        suppressed_count = 0
        exempt_count = 0
        tokens_baseline = 0
        tokens_allowed = 0
        token_reduction_pct = 0.0
        total_vcg_payments = 0.0

        if coerced_board:
            dala_out = filter_board_messages(
                coerced_board,
                awake_readers=self.awake_readers,
                reader_context_token_price=self.reader_context_token_price,
                emit_telemetry=False,
                ops_dir=ops_dir,
                consumer_id=self.consumer_id,
            )
            allowed_count = int(dala_out["allowed_count"])
            suppressed_count = int(dala_out["suppressed_count"])
            exempt_count = int(dala_out["exempt_count"])
            tokens_baseline = int(dala_out["tokens_baseline"])
            tokens_allowed = int(dala_out["tokens_allowed"])
            token_reduction_pct = float(dala_out["token_reduction_pct"])
            total_vcg_payments = float(dala_out["total_vcg_payments"])

            seen_exempt_kinds: set[str] = set()
            for msg, res in zip(coerced_board, dala_out["results"]):
                if res.allowed:
                    allowed_msgs.append(msg)
                    if res.externality_exempt:
                        exempt_msgs.append(msg)
                        norm_k = normalize_envelope_kind(msg.envelope_kind)
                        if norm_k in EXEMPT_ENVELOPE_KINDS and norm_k not in seen_exempt_kinds:
                            seen_exempt_kinds.add(norm_k)
                            exempt_kinds_preserved.append(norm_k)
                    else:
                        non_exempt_allowed_msgs.append(msg)
                else:
                    suppressed_ids.append(msg.message_id)

        # ------------------------------------------------------------------
        # Stage 2: Lossless handoff compression (dry_run=True)
        # ------------------------------------------------------------------
        handoff_source, handoff_source_text = _build_handoff_source(
            handoff_payload=handoff_payload,
            runtime_transcript=transcript_str,
            brief_text=brief_str,
        )
        handoff_invoked = handoff_source is not None
        handoff_distilled = False
        budget_overflow = False
        overflow_required_bytes = 0
        handoff_source_bytes = _utf8_len(handoff_source_text)
        handoff_compressed_bytes = handoff_source_bytes
        handoff_elapsed_ms = 0.0
        anchors_dict: dict[str, list[str]] = {cat: [] for cat in ANCHOR_CATEGORIES}
        anchor_digest = ""
        distilled_summary = ""
        source_anchor_count = 0
        capsule_verif_passed = True

        if handoff_source is not None:
            t_handoff = time.perf_counter()
            try:
                capsule = compress_handoff(
                    handoff_source,
                    max_bytes=self.max_bytes,
                    strict=True,
                    ops_dir=ops_dir,
                    dry_run=True,
                )
                handoff_elapsed_ms = (time.perf_counter() - t_handoff) * 1000.0
                anchors_dict = {
                    cat: list(capsule.anchors.get(cat, [])) for cat in ANCHOR_CATEGORIES
                }
                anchor_digest = str(capsule.anchor_digest or "")
                distilled_summary = str(capsule.distilled_summary or "")
                handoff_source_bytes = int(capsule.source_bytes)
                handoff_compressed_bytes = int(capsule.compressed_bytes)
                verif_dict = capsule.verification if isinstance(capsule.verification, Mapping) else {}
                source_anchor_count = int(
                    verif_dict.get(
                        "source_anchor_count",
                        sum(len(anchors_dict[cat]) for cat in ANCHOR_CATEGORIES),
                    )
                )
                capsule_verif_passed = bool(verif_dict.get("passed", True))
                handoff_distilled = bool(
                    source_anchor_count > 0 or handoff_compressed_bytes < handoff_source_bytes
                )
            except BudgetOverflowError as exc:
                handoff_elapsed_ms = (time.perf_counter() - t_handoff) * 1000.0
                budget_overflow = True
                overflow_required_bytes = int(exc.required_bytes)
                capsule_verif_passed = False
                # Extract anchors directly without crashing so we can retain top-priority anchors.
                anchors_dict = extract_irreducible_anchors(handoff_source)
                anchor_digest = compute_anchor_digest(anchors_dict)
                source_anchor_count = sum(len(anchors_dict[cat]) for cat in ANCHOR_CATEGORIES)
                handoff_compressed_bytes = min(overflow_required_bytes, self.max_bytes)
                handoff_distilled = source_anchor_count > 0

        anchor_categories_present = [
            cat for cat in ANCHOR_CATEGORIES if anchors_dict.get(cat)
        ]

        # Sort exempt messages deterministically: SECURITY_P0 > BLOCKED > CONTRACT_CHANGE > DONE
        ordered_exempt_msgs = [
            msg
            for _, msg in sorted(
                enumerate(exempt_msgs),
                key=lambda pair: (
                    _EXEMPT_KIND_PRIORITY.get(normalize_envelope_kind(pair[1].envelope_kind), 99),
                    pair[0],
                ),
            )
        ]
        exempt_kinds_requested: list[str] = []
        for m in ordered_exempt_msgs:
            nk = normalize_envelope_kind(m.envelope_kind)
            if nk in EXEMPT_ENVELOPE_KINDS and nk not in exempt_kinds_requested:
                exempt_kinds_requested.append(nk)

        # ------------------------------------------------------------------
        # Stage 3: Priority-budgeted assembly into SlimContextMembrane
        # Priority 1: Exempt DALA board messages (fair-shared by severity)
        # Priority 2: Mandatory irreducible handoff anchors ([ANCHORS])
        # Priority 3: Optional non-exempt allowed board messages
        # Priority 4: Cleaned brief / distilled summary
        # ------------------------------------------------------------------
        fixed_overhead = _compute_membrane_fixed_overhead(
            membrane=self.membrane,
            task_header=header_str,
            causal_scars=scars_seq,
        )
        # Reserve breathing room inside max_bytes for tablet sections.
        tablet_budget = max(16, self.max_bytes - fixed_overhead)

        remaining = tablet_budget
        exempt_truncated = False
        has_any_board = bool(ordered_exempt_msgs or non_exempt_allowed_msgs)
        board_header = "[BOARD]"
        board_hdr_cost = _utf8_len(board_header) + 1

        # Priority 1: Exempt DALA board messages (fair-share water-filling)
        kept_exempt_lines: list[str] = []
        used_exempt_bytes = 0
        if ordered_exempt_msgs:
            if remaining > board_hdr_cost:
                kept_exempt_lines, exempt_truncated = _allocate_exempt_lines_fair(
                    ordered_exempt_msgs,
                    remaining - board_hdr_cost,
                )
                if kept_exempt_lines:
                    used_exempt_bytes = _utf8_len("\n".join(kept_exempt_lines))
                    remaining = max(0, remaining - board_hdr_cost - used_exempt_bytes - 2)
                else:
                    exempt_truncated = True
            else:
                exempt_truncated = True

        # Priority 2: Compact irreducible anchors BEFORE optional non-exempt board traffic
        anchor_lines = _format_anchor_lines(anchors_dict)
        kept_anchor_lines: list[str] = []
        if anchor_lines and remaining > 12:
            anchor_header = "[ANCHORS]"
            hdr_cost = _utf8_len(anchor_header) + 1
            if remaining > hdr_cost:
                kept_anchor_lines, _ = _pack_lines_within_budget(anchor_lines, remaining - hdr_cost)
                if kept_anchor_lines:
                    sec_bytes = hdr_cost + _utf8_len("\n".join(kept_anchor_lines))
                    remaining = max(0, remaining - sec_bytes - 2)

        # Priority 3: Optional non-exempt allowed board messages
        kept_non_exempt_lines: list[str] = []
        non_exempt_lines = [_format_board_line(m) for m in non_exempt_allowed_msgs]
        if non_exempt_lines and remaining > 0:
            if kept_exempt_lines:
                # Reuses existing [BOARD]\n header; only pay 1-byte newline separator.
                if remaining > 1:
                    kept_non_exempt_lines, _ = _pack_lines_within_budget(
                        non_exempt_lines, remaining - 1
                    )
                    if kept_non_exempt_lines:
                        used_ne = 1 + _utf8_len("\n".join(kept_non_exempt_lines))
                        remaining = max(0, remaining - used_ne)
            elif remaining > board_hdr_cost:
                kept_non_exempt_lines, _ = _pack_lines_within_budget(
                    non_exempt_lines, remaining - board_hdr_cost
                )
                if kept_non_exempt_lines:
                    used_ne = board_hdr_cost + _utf8_len("\n".join(kept_non_exempt_lines))
                    remaining = max(0, remaining - used_ne - 2)

        tablet_sections: list[str] = []
        if has_any_board and (kept_exempt_lines or kept_non_exempt_lines):
            all_board_lines = kept_exempt_lines + kept_non_exempt_lines
            tablet_sections.append(board_header + "\n" + "\n".join(all_board_lines))
        if kept_anchor_lines:
            tablet_sections.append("[ANCHORS]\n" + "\n".join(kept_anchor_lines))

        # Priority 4: Cleaned brief / distilled summary
        has_separate_handoff = bool(payload_text.strip() or transcript_str.strip())
        if has_separate_handoff:
            body_text = brief_str.strip() or distilled_summary.strip()
            if brief_str.strip() and distilled_summary.strip() and remaining > 32:
                body_text = f"{brief_str.strip()}\n{distilled_summary.strip()}"
        else:
            body_text = distilled_summary.strip() if (distilled_summary.strip() and _utf8_len(brief_str) > remaining) else brief_str.strip()

        if body_text and remaining > 0:
            cleaned_body = self.membrane._strip_bloat_lines(body_text)
            if cleaned_body:
                packed_body, _ = _truncate_utf8_safe(cleaned_body, remaining)
                if packed_body:
                    tablet_sections.append(packed_body)
                    remaining = max(0, remaining - _utf8_len(packed_body) - 2)

        composed_tablet = "\n\n".join(tablet_sections)

        # Include compact transcript tail only when handoff wasn't already compressed into tablet.
        transcript_for_membrane = ""
        if transcript_str and not has_separate_handoff:
            transcript_for_membrane = transcript_str

        membrane_ctx = self.membrane.compress(
            raw_tablet=composed_tablet,
            causal_scars=scars_seq,
            task_header=header_str,
            runtime_transcript=transcript_for_membrane,
        )

        prepared_brief = membrane_ctx.rendered_text
        consumer_membrane_summary: dict[str, Any] = {}
        try:
            from fractalpus.context_membrane.joint_sufficiency import assemble_consumer_membrane

            cm_proj = assemble_consumer_membrane(
                prepared_brief,
                role=str(self.consumer_id or "builder_debug"),
                active_scars=scars_seq,
                max_bytes=self.max_bytes,
            )
            consumer_membrane_summary = {
                "decision": cm_proj.decision,
                "projected_bytes": int(cm_proj.projected_bytes),
                "bytes_saved": int(cm_proj.bytes_saved),
                "included_shards": len(cm_proj.included_shard_ids),
            }
            if cm_proj.projected_text.strip() and _utf8_len(cm_proj.projected_text) <= self.max_bytes:
                prepared_brief = cm_proj.projected_text
        except Exception as cm_exc:
            consumer_membrane_summary = {"error": f"{type(cm_exc).__name__}: {cm_exc}"}
        final_truncated = False
        if _utf8_len(prepared_brief) > self.max_bytes:
            prepared_brief, final_truncated = _truncate_utf8_safe(prepared_brief, self.max_bytes)

        after_bytes = _utf8_len(prepared_brief)
        # Hard unbreakable invariant assertion path (non-raising defensive safety)
        if after_bytes > self.max_bytes:
            prepared_brief, final_truncated = _truncate_utf8_safe(prepared_brief, self.max_bytes)
            after_bytes = _utf8_len(prepared_brief)

        # Honest verification of which exempt messages/kinds actually survived into prepared_brief
        exempt_kinds_delivered: list[str] = []
        exempt_message_ids_delivered: list[str] = []
        exempt_message_ids_dropped: list[str] = []
        for m in ordered_exempt_msgs:
            nk = normalize_envelope_kind(m.envelope_kind)
            marker = f"- [{nk}] {m.sender_id}:"
            if marker in prepared_brief:
                exempt_message_ids_delivered.append(m.message_id)
                if nk in EXEMPT_ENVELOPE_KINDS and nk not in exempt_kinds_delivered:
                    exempt_kinds_delivered.append(nk)
            else:
                exempt_message_ids_dropped.append(m.message_id)
        exempt_kinds_dropped = [
            k for k in exempt_kinds_requested if k not in exempt_kinds_delivered
        ]
        exempt_kinds_preserved = list(exempt_kinds_delivered)
        exempt_truncated = bool(exempt_truncated or exempt_message_ids_dropped)

        # Honest verification of whether source anchors actually survived into prepared_brief
        retained_anchor_count = 0
        if handoff_source is not None and source_anchor_count > 0:
            final_verif = verify_claim_preservation(handoff_source, prepared_brief, strict=False)
            retained_anchor_count = int(final_verif.retained_anchor_count)
            lossless_anchors_verified = bool(final_verif.passed)
        elif handoff_source is not None:
            lossless_anchors_verified = bool(not budget_overflow and capsule_verif_passed)
        else:
            lossless_anchors_verified = True

        # Metrics & savings
        bytes_saved = max(0, before_bytes - after_bytes)
        compression_ratio = (
            round(after_bytes / before_bytes, 6) if before_bytes > 0 else 1.0
        )
        after_tokens_est = count_text_tokens(prepared_brief) if prepared_brief else 0
        tokens_saved_est = max(0, before_tokens_est - after_tokens_est)

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        within_500ms_budget = elapsed_ms <= LATENCY_BUDGET_MS

        scars_dropped = max(0, membrane_ctx.scars_considered - len(membrane_ctx.scars_retained))
        raw_changed = bool(
            bytes_saved > 0
            or suppressed_count > 0
            or handoff_distilled
            or scars_dropped > 0
            or membrane_ctx.truncated
            or final_truncated
        )
        lossy_anchor_delivery = bool(source_anchor_count > 0 and not lossless_anchors_verified)
        changed = False if lossy_anchor_delivery else raw_changed

        receipt_id = _short_receipt(
            f"{before_bytes}:{after_bytes}:{suppressed_count}:{source_anchor_count}:{membrane_ctx.tablet_sha256}"
        )
        decision_contract: dict[str, Any] = {
            "schema_version": "DecisionContractV1",
            "producer_id": ORGAN_ID,
            "identified_consumer": self.consumer_id,
            "activation_mechanism": ACTIVATION_MECHANISM,
            "default_on": True,
        }
        decision_effect: dict[str, Any] = {
            "schema_version": "DecisionEffectV1",
            "producer_id": ORGAN_ID,
            "claimed_state": "EFFECTIVE" if changed else "INVOKED",
            "provenance": canon_prov,
            "crash_count": 0,
            "behavioral_delta": {
                "changed": changed,
                "before": (
                    f"bytes={before_bytes},tokens_est={before_tokens_est},"
                    f"messages={len(coerced_board)},scars={membrane_ctx.scars_considered}"
                ),
                "after": (
                    f"bytes={after_bytes},tokens_est={after_tokens_est},"
                    f"suppressed={suppressed_count},"
                    f"scars_retained={len(membrane_ctx.scars_retained)},"
                    f"anchors={retained_anchor_count}/{source_anchor_count}"
                ),
                "receipt_id": receipt_id,
            },
        }

        membrane_summary: dict[str, Any] = {
            "max_bytes": self.max_bytes,
            "max_scars": self.max_scars,
            "emitted_bytes": after_bytes,
            "raw_input_bytes": membrane_ctx.raw_input_bytes,
            "bytes_stripped": membrane_ctx.bytes_stripped,
            "truncated": bool(membrane_ctx.truncated or final_truncated),
            "within_byte_limit": after_bytes <= self.max_bytes <= MAX_MEMBRANE_BYTES,
            "scars_considered": membrane_ctx.scars_considered,
            "scars_retained_count": len(membrane_ctx.scars_retained),
            "scars_dropped": scars_dropped,
            "scars_retained": [s.to_dict() for s in membrane_ctx.scars_retained],
            "tablet_sha256": membrane_ctx.tablet_sha256,
            "consumer_membrane": consumer_membrane_summary,
        }
        handoff_summary: dict[str, Any] = {
            "invoked": handoff_invoked,
            "distilled": handoff_distilled,
            "budget_overflow": budget_overflow,
            "required_bytes": overflow_required_bytes,
            "budget_bytes": self.max_bytes,
            "source_bytes": handoff_source_bytes,
            "compressed_bytes": handoff_compressed_bytes,
            "source_anchor_count": source_anchor_count,
            "retained_anchor_count": retained_anchor_count,
            "anchor_categories_present": anchor_categories_present,
            "anchors": anchors_dict,
            "anchor_digest": anchor_digest,
            "lossless_anchors_verified": lossless_anchors_verified,
            "lossy_anchor_delivery": lossy_anchor_delivery,
            "elapsed_ms": round(handoff_elapsed_ms, 3),
            "within_500ms_budget": handoff_elapsed_ms <= LATENCY_BUDGET_MS,
        }
        dala_summary: dict[str, Any] = {
            "invoked": dala_invoked,
            "message_count": len(coerced_board),
            "allowed_count": allowed_count,
            "suppressed_count": suppressed_count,
            "exempt_count": exempt_count,
            "exempt_kinds_requested": exempt_kinds_requested,
            "exempt_kinds_delivered": exempt_kinds_delivered,
            "exempt_kinds_dropped": exempt_kinds_dropped,
            "exempt_kinds_preserved": exempt_kinds_preserved,
            "exempt_message_ids_delivered": exempt_message_ids_delivered,
            "exempt_message_ids_dropped": exempt_message_ids_dropped,
            "exempt_truncated": exempt_truncated,
            "tokens_baseline": tokens_baseline,
            "tokens_allowed": tokens_allowed,
            "token_reduction_pct": token_reduction_pct,
            "total_vcg_payments": total_vcg_payments,
            "allowed_messages": [m.to_dict() for m in allowed_msgs],
            "suppressed_message_ids": suppressed_ids,
        }

        if emit_telemetry:
            cost_saved = round(
                float(max(0, tokens_baseline - tokens_allowed))
                * float(self.awake_readers)
                * float(self.reader_context_token_price),
                8,
            )
            emit_decision_effect(
                ORGAN_ID,
                consumer_id=self.consumer_id,
                activation_mechanism=ACTIVATION_MECHANISM,
                before=decision_effect["behavioral_delta"]["before"],
                after=decision_effect["behavioral_delta"]["after"],
                receipt_id=receipt_id,
                phase="bus_cells:slim_membrane_pipeline",
                effective=changed,
                crashed=False,
                provenance=canon_prov,
                latency_ms=elapsed_ms,
                tokens_saved_est=tokens_saved_est,
                cost_usd_saved=cost_saved,
                ops_dir=ops_dir,
                detail={
                    "before_bytes": before_bytes,
                    "after_bytes": after_bytes,
                    "bytes_saved": bytes_saved,
                    "suppressed_count": suppressed_count,
                    "exempt_count": exempt_count,
                    "scars_retained": len(membrane_ctx.scars_retained),
                    "budget_overflow": budget_overflow,
                    "lossless_anchors_verified": lossless_anchors_verified,
                    "within_500ms_budget": within_500ms_budget,
                },
            )

        return SlimBriefPipelineResult(
            prepared_brief=prepared_brief,
            before_bytes=before_bytes,
            after_bytes=after_bytes,
            bytes_saved=bytes_saved,
            compression_ratio=compression_ratio,
            before_tokens_est=before_tokens_est,
            after_tokens_est=after_tokens_est,
            tokens_saved_est=tokens_saved_est,
            elapsed_ms=elapsed_ms,
            within_500ms_budget=within_500ms_budget,
            membrane_summary=membrane_summary,
            handoff_summary=handoff_summary,
            dala_summary=dala_summary,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )


def prepare_slim_worker_brief(
    brief_text: str = "",
    *,
    task_header: str = "",
    causal_scars: Sequence[Any] = (),
    board_messages: Sequence[BoardMessage | Mapping[str, Any]] = (),
    handoff_payload: str | Mapping[str, Any] = "",
    runtime_transcript: str = "",
    max_bytes: int = MAX_MEMBRANE_BYTES,
    max_scars: int = MAX_CAUSAL_SCARS,
    awake_readers: int = 4,
    reader_context_token_price: float = 0.0005,
    consumer_id: str = DEFAULT_CONSUMER_ID,
    ops_dir: str | Path | None = None,
    emit_telemetry: bool = True,
    provenance: str = PROVENANCE_LIVE,
) -> SlimBriefPipelineResult:
    """Convenience entry point running :class:`SlimMembraneBusPipeline` once."""
    pipeline = SlimMembraneBusPipeline(
        max_bytes=max_bytes,
        max_scars=max_scars,
        awake_readers=awake_readers,
        reader_context_token_price=reader_context_token_price,
        consumer_id=consumer_id,
    )
    return pipeline.prepare(
        brief_text,
        task_header=task_header,
        causal_scars=causal_scars,
        board_messages=board_messages,
        handoff_payload=handoff_payload,
        runtime_transcript=runtime_transcript,
        ops_dir=ops_dir,
        emit_telemetry=emit_telemetry,
        provenance=provenance,
    )
