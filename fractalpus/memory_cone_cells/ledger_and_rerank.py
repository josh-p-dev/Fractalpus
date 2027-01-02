"""Cone injection result model, capability ledger receipts, and S1 Jev scar reranking."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.memory_cells.cone_and_tablet_helpers import _extract_noul_probability
from fractalpus.memory_cone_cells.s0_assembly import (
    CAPABILITY_ID,
    MAX_CONE_INJECTION_CHARS,
)
from fractalpus.stigmergic_board.privacy import sanitize_public_text

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except Exception:  # noqa: BLE001 - fallback when config_loader lacks slug or python -I
    MODEL_SLUG_JEV_1_16_0 = "jev-1.16.0"

try:
    from fractalpus.smartscripts.recorder import (
        CAPABILITY_LEDGER_STATES as _LEDGER_STATES,
    )
    from fractalpus.smartscripts.recorder import VALID_PROVENANCES as _VALID_PROVENANCES
except Exception:  # noqa: BLE001 - fallback when recorder is unavailable in isolated mode
    _LEDGER_STATES = frozenset(
        {
            "available",
            "enabled",
            "discovered",
            "selected",
            "invoked",
            "executed",
            "effective",
            "verified",
        }
    )
    _VALID_PROVENANCES = frozenset({"live_execution", "synthetic_test"})

_KNOWN_LEDGER_PARENTS: set[str] = set()


@dataclass(frozen=True)
class ConeInjectionResult:
    """Result of a per-cone memory, pheromone, and scar injection query."""

    block: str
    owned_globs: tuple[str, ...]
    ppr_hits: tuple[dict[str, Any], ...]
    pheromone_hits: tuple[dict[str, Any], ...]
    scar_hits: tuple[dict[str, Any], ...]
    elapsed_ms: float
    cache_hit: bool
    ledger_recorded: bool
    effective: bool
    engine: str = "python_fallback"
    native_used: bool = False
    fallback_reason: str | None = None
    binary_sha256: str | None = None
    revoked_dropped: int = 0
    max_chars_effective: int = MAX_CONE_INJECTION_CHARS
    jev_rerank_used: bool = False
    jev_fallback_reason: str | None = None
    digest_sha256: str = ""
    deduped_suppressed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "block": self.block,
            "owned_globs": list(self.owned_globs),
            "ppr_hits": [dict(h) for h in self.ppr_hits],
            "pheromone_hits": [dict(h) for h in self.pheromone_hits],
            "scar_hits": [dict(h) for h in self.scar_hits],
            "elapsed_ms": round(float(self.elapsed_ms), 3),
            "cache_hit": bool(self.cache_hit),
            "ledger_recorded": bool(self.ledger_recorded),
            "effective": bool(self.effective),
            "engine": self.engine,
            "native_used": bool(self.native_used),
            "fallback_reason": self.fallback_reason,
            "binary_sha256": self.binary_sha256,
            "revoked_dropped": int(self.revoked_dropped),
            "max_chars_effective": int(self.max_chars_effective),
            "jev_rerank_used": bool(self.jev_rerank_used),
            "jev_fallback_reason": self.jev_fallback_reason,
            "digest_sha256": self.digest_sha256,
            "deduped_suppressed": bool(self.deduped_suppressed),
        }


def build_cone_ledger_records(
    *,
    glob_count: int,
    ppr_count: int,
    pheromone_count: int,
    scar_count: int,
    block_chars: int,
    elapsed_ms: float,
    effective: bool,
    provenance: str = "live_execution",
    execution_id: str = "",
) -> list[dict[str, Any]]:
    """Build canonical capability ledger records (strict string provenance)."""
    if "invoked" not in _LEDGER_STATES or (effective and "effective" not in _LEDGER_STATES):
        raise ValueError("Required capability ledger states missing from recorder contract")
    if provenance not in _VALID_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; "
            f"expected one of {sorted(_VALID_PROVENANCES)}"
        )

    total_hits = ppr_count + pheromone_count + scar_count
    invoked_detail = {
        "glob_count": glob_count,
        "hit_count": total_hits,
        "elapsed_ms": round(elapsed_ms, 3),
    }
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    invoked_id = uuid.uuid4().hex
    records: list[dict[str, Any]] = [
        {
            "schema_version": "1.0",
            "timestamp_utc": now_iso,
            "event_id": invoked_id,
            "execution_id": str(execution_id),
            "parent_event_id": None,
            "capability_id": CAPABILITY_ID,
            "organ": CAPABILITY_ID,
            "organ_id": CAPABILITY_ID,
            "kind": "memory_organ",
            "stage": "invoked",
            "state": "invoked",
            "provenance": provenance,
            "detail": invoked_detail,
        }
    ]
    if effective:
        records.append(
            {
                "schema_version": "1.0",
                "timestamp_utc": now_iso,
                "event_id": uuid.uuid4().hex,
                "execution_id": str(execution_id),
                "parent_event_id": invoked_id,
                "capability_id": CAPABILITY_ID,
                "organ": CAPABILITY_ID,
                "organ_id": CAPABILITY_ID,
                "kind": "memory_organ",
                "stage": "effective",
                "state": "effective",
                "provenance": provenance,
                "detail": {
                    "chars": block_chars,
                    "ppr_hits": ppr_count,
                    "pheromone_hits": pheromone_count,
                    "scar_hits": scar_count,
                    "elapsed_ms": round(elapsed_ms, 3),
                },
            }
        )
    return records


def _emit_ledger_receipt(
    ledger_path: Path,
    *,
    glob_count: int,
    ppr_count: int,
    pheromone_count: int,
    scar_count: int,
    block_chars: int,
    elapsed_ms: float,
    effective: bool,
    provenance: str,
) -> bool:
    records = build_cone_ledger_records(
        glob_count=glob_count,
        ppr_count=ppr_count,
        pheromone_count=pheromone_count,
        scar_count=scar_count,
        block_chars=block_chars,
        elapsed_ms=elapsed_ms,
        effective=effective,
        provenance=provenance,
    )

    joined_bytes = (
        "\n".join(json.dumps(rec, sort_keys=True, ensure_ascii=False, default=str) for rec in records)
        + "\n"
    ).encode("utf-8")

    try:
        parent = ledger_path.parent
        parent_key = str(parent)
        if parent_key not in _KNOWN_LEDGER_PARENTS:
            if not parent.exists():
                parent.mkdir(parents=True, exist_ok=True)
            _KNOWN_LEDGER_PARENTS.add(parent_key)
        try:
            with open(ledger_path, "ab") as fh:
                fh.write(joined_bytes)
                fh.flush()
        except FileNotFoundError:
            parent.mkdir(parents=True, exist_ok=True)
            with open(ledger_path, "ab") as fh:
                fh.write(joined_bytes)
                fh.flush()
        return True
    except OSError:
        return False


def rerank_scars_with_jev(
    query_text: str,
    scar_candidates: Sequence[Mapping[str, Any]],
    *,
    owned_globs: Sequence[str] = (),
    model: str | None = None,
    jev_fn: Any = None,
    timeout_s: float = 2.0,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Optionally rerank scar candidates via S1 ``jev-1.16.0`` (strictly fail-open).

    Returns ``(ranked_scars, jev_used, fallback_reason)``.
    """
    baseline = sorted(
        (dict(item) for item in scar_candidates),
        key=lambda h: (-float(h.get("score", 0.0)), str(h.get("record_id", ""))),
    )
    if not baseline:
        return ([], False, None)

    effective_model = model or MODEL_SLUG_JEV_1_16_0
    safe_query = sanitize_public_text(str(query_text or ""))[:1024]
    safe_globs = [sanitize_public_text(str(g)) for g in owned_globs]

    candidate_entries: list[dict[str, str]] = []
    questions: list[dict[str, str]] = []
    qid_to_idx: dict[str, int] = {}
    rid_to_idx: dict[str, int] = {}
    for idx, cand in enumerate(baseline):
        rid = sanitize_public_text(str(cand.get("record_id") or f"scar_{idx}"))
        summary = sanitize_public_text(str(cand.get("summary") or ""))[:512]
        qid = f"scar_{idx}"
        qid_to_idx[qid] = idx
        rid_to_idx[rid] = idx
        candidate_entries.append({"id": rid, "summary": summary})
        questions.append(
            {
                "id": qid,
                "type": "noul",
                "instructions": (
                    f"Is scar '{rid}' materially relevant to task query '{safe_query}' "
                    f"and owned globs {safe_globs}? Summary: {summary}"
                ),
            }
        )

    state: dict[str, Any] = {
        "task": "memory_cone_scar_rerank",
        "owned_globs": safe_globs,
        "query": safe_query,
        "candidates": candidate_entries,
    }

    try:
        if jev_fn is None:
            if not (
                os.environ.get("JEV_API_KEY", "").strip()
                or os.environ.get("SYSTEMONE_API_KEY", "").strip()
            ):
                return (baseline, False, "missing_api_key")
            from fractalpus import jev_adapter

            ask_pack = jev_adapter.ask_pack
            try:
                raw = ask_pack(
                    state,
                    questions,
                    model=effective_model,
                    caller_scope="fractalpus.memory_cone_injector.scar_rerank",
                    timeout_s=timeout_s,
                )
            except TypeError:
                raw = ask_pack(
                    state,
                    questions,
                    model=effective_model,
                    caller_scope="fractalpus.memory_cone_injector.scar_rerank",
                )
        else:
            raw = jev_fn(state, questions)

        raw_status = getattr(raw, "status", None)
        if raw_status is None and isinstance(raw, Mapping) and "status" in raw:
            raw_status = raw.get("status")
        if raw_status is not None and raw_status != "ok":
            fb = getattr(raw, "fallback_reason", None)
            if fb is None and isinstance(raw, Mapping):
                fb = raw.get("fallback_reason")
            return (baseline, False, str(fb or "jev_unavailable"))

        if isinstance(raw, Mapping):
            answers = raw.get("answers", raw)
        else:
            answers = getattr(raw, "answers", None)

        if not isinstance(answers, Mapping):
            return (baseline, False, "invalid_jev_response")

        scores_by_idx: dict[int, float] = {}
        for qid, idx in qid_to_idx.items():
            if qid in answers:
                prob = _extract_noul_probability(answers[qid])
                if prob is not None:
                    scores_by_idx[idx] = prob
        if not scores_by_idx:
            for rid, idx in rid_to_idx.items():
                if rid in answers:
                    prob = _extract_noul_probability(answers[rid])
                    if prob is not None:
                        scores_by_idx[idx] = prob

        if not scores_by_idx:
            return (baseline, False, "invalid_jev_response")

        enriched: list[tuple[float, float, str, dict[str, Any]]] = []
        for idx, cand in enumerate(baseline):
            item = dict(cand)
            base_score = float(item.get("score", 0.0))
            rid = str(item.get("record_id", ""))
            if idx in scores_by_idx:
                jscore = round(scores_by_idx[idx], 4)
                item["jev_score"] = jscore
                sort_j = jscore
            else:
                sort_j = -1.0
            enriched.append((sort_j, base_score, rid, item))

        enriched.sort(key=lambda tup: (-tup[0], -tup[1], tup[2]))
        return ([tup[3] for tup in enriched], True, None)
    except Exception as exc:  # noqa: BLE001 - fail-open rerank fallback
        return (baseline, False, type(exc).__name__)
