"""Bi-temporal prior-art pyramid for the Fractalpus research swarm.

Tracks evolving prior-art claims in an append-only JSONL ledger with explicit
``valid_from`` / ``invalid_at`` / ``superseded_by`` bi-temporal intervals,
content-hash deduplication, and optional hosted ``jev-1.16.0`` semantic drift
adjudication via :mod:`fractalpus.smartscripts.jev_s1_adapter`.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.jev_s1_adapter import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    BudgetLedger,
    ask_s1_pack,
)

__all__ = [
    "DEFAULT_INJECTION_BUDGET_CHARS",
    "DEFAULT_PYRAMID_PATH",
    "BiTemporalHypergraph",
    "BiTemporalRecord",
    "PPRRecallResult",
    "compute_content_sha256",
    "is_record_active",
    "load_pyramid_records",
    "make_claim_id",
    "normalize_bitemporal_record",
    "refresh_pyramid",
    "render_budgeted_injection",
    "write_pyramid_records_atomic",
]

DEFAULT_PYRAMID_PATH = ".ops/research/prior_art_pyramid.jsonl"
DEFAULT_INJECTION_BUDGET_CHARS = 799

_WHITESPACE_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[a-z0-9]{4,}")
_ENTITY_TOKEN_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_./:-]{2,}")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "when", "what",
        "where", "which", "who", "how", "does", "use", "uses", "used", "using", "are",
        "was", "were", "will", "would", "could", "should", "have", "has", "had", "not",
        "but", "can", "all", "any", "its", "our", "their", "then", "than", "also",
        "been", "being", "about", "after", "before", "between", "over", "under", "only",
        "such", "more", "most", "other", "some", "each", "both", "very", "just",
    }
)
_MATERIAL_DRIFT_SCORE_THRESHOLD = 0.50


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def compute_content_sha256(text: str) -> str:
    """Return the SHA-256 hex digest of whitespace-normalized *text*."""
    normalized = _WHITESPACE_RE.sub(" ", str(text or "")).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def make_claim_id(source_url: str, content_sha256: str, valid_from: str) -> str:
    """Return a deterministic ``claim-<16-char-sha256-prefix>`` identifier."""
    payload = f"{source_url}|{content_sha256}|{valid_from}".encode()
    return f"claim-{hashlib.sha256(payload).hexdigest()[:16]}"


def load_pyramid_records(path: str | Path) -> list[dict[str, Any]]:
    """Load JSONL pyramid records from *path*, returning ``[]`` if missing."""
    target = Path(path)
    if not target.exists():
        return []
    records: list[dict[str, Any]] = []
    with target.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            item = json.loads(stripped)
            if not isinstance(item, dict):
                raise ValueError(  # noqa: TRY004
                    f"Expected JSON object in pyramid JSONL, got {type(item).__name__}"
                )
            records.append(item)
    return records


def write_pyramid_records_atomic(
    path: str | Path,
    records: Sequence[Mapping[str, Any]],
) -> None:
    """Atomically write *records* as JSONL using a temp file and ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            for record in records:
                fh.write(json.dumps(dict(record), ensure_ascii=False, sort_keys=True))
                fh.write("\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_optional_lines(path: str | Path | None) -> list[str]:
    if path is None:
        return []
    target = Path(path)
    if not target.exists() or not target.is_file():
        return []
    try:
        return [
            line.strip()
            for line in target.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip()
        ]
    except OSError:
        return []


def _find_antibody_links(
    *,
    source_url: str,
    summary: str,
    graveyard_lines: Sequence[str],
    blackboard_lines: Sequence[str],
) -> list[str]:
    """Read-only lookup for matching URL or claim keywords in antibody logs."""
    if not graveyard_lines and not blackboard_lines:
        return []
    url_lower = source_url.strip().lower()
    keywords = {tok for tok in _TOKEN_RE.findall(summary.lower()) if len(tok) >= 5}
    matches: list[str] = []
    for label, lines in (("graveyard", graveyard_lines), ("blackboard", blackboard_lines)):
        for line in lines:
            lower = line.lower()
            if (url_lower and url_lower in lower) or (
                keywords and any(kw in lower for kw in keywords)
            ):
                snippet = line if len(line) <= 120 else line[:117] + "..."
                matches.append(f"{label}:{snippet}")
                if len(matches) >= 5:
                    return matches
    return matches


def _extract_drift_verdict(answer: Any) -> tuple[bool, float | None]:
    """Parse ``is_material_drift`` and ``drift_score`` from a Jev S1 answer."""
    is_material: bool | None = None
    drift_score: float | None = None

    items: list[Mapping[str, Any]] = []
    if isinstance(answer, Mapping):
        for key in ("material_drift", "is_material_drift"):
            if key in answer and isinstance(answer[key], bool):
                is_material = answer[key]
        if "drift_score" in answer and isinstance(answer["drift_score"], (int, float)) and not isinstance(answer["drift_score"], bool):
            val = float(answer["drift_score"])
            if not math.isfinite(val):
                raise ValueError(f"Non-finite drift_score: {answer['drift_score']!r}")
            drift_score = val
        for list_key in ("answers", "results", "items"):
            val = answer.get(list_key)
            if isinstance(val, list):
                items.extend(x for x in val if isinstance(x, Mapping))
        if not items and (is_material is None and drift_score is None):
            items.append(answer)
    elif isinstance(answer, list):
        items.extend(x for x in answer if isinstance(x, Mapping))

    for item in items:
        q_id = str(item.get("id") or item.get("name") or item.get("question_id") or "").lower()
        val = item.get("value", item.get("answer", item.get("score")))
        if "score" in q_id or isinstance(item.get("score"), (int, float)):
            raw_score = item.get("score", val)
            if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
                score_val = float(raw_score)
                if not math.isfinite(score_val):
                    raise ValueError(f"Non-finite drift_score: {raw_score!r}")
                drift_score = score_val
        if "material" in q_id or "drift" in q_id or isinstance(val, bool):
            if isinstance(val, bool):
                is_material = val
            elif isinstance(val, str):
                low = val.strip().lower()
                if low in {"yes", "true", "1"}:
                    is_material = True
                elif low in {"no", "false", "0"}:
                    is_material = False

    if is_material is not None:
        return is_material, drift_score
    if drift_score is not None:
        return drift_score >= _MATERIAL_DRIFT_SCORE_THRESHOLD, drift_score
    return True, drift_score


def _adjudicate_semantic_drift(
    *,
    source_url: str,
    old_summary: str,
    new_summary: str,
    topic: str,
    budget_ledger: BudgetLedger | None,
) -> tuple[bool, float | None, str | None, float, str]:
    """Call hosted ``jev-1.16.0`` to distinguish material drift from churn."""
    questions = [
        {
            "id": "material_drift",
            "type": "noul",
            "instructions": (
                "Compare the previous and updated prior-art claims for this URL. "
                "Is this change a material semantic claim drift rather than cosmetic "
                "or formatting churn?"
            ),
        },
        {
            "id": "drift_score",
            "type": "score",
            "instructions": (
                "Rate the magnitude of semantic claim drift between the previous "
                "and updated prior-art claims on a 0.0 to 1.0 scale."
            ),
            "criteria": [
                "0.0: pure whitespace, punctuation, boilerplate, or navigation chrome churn",
                "0.5: minor wording or emphasis change without altering core technical claims",
                "1.0: substantive revision, contradiction, new benchmark, or reversed conclusion",
            ],
        },
    ]
    state = {
        "topic": topic,
        "source_url": source_url,
        "previous_summary": old_summary,
        "updated_summary": new_summary,
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
    }
    decision = ask_s1_pack(
        state,
        questions,
        model=HOSTED_JEV_MODEL_ID,
        caller_scope="fractalpus.research.bitemporal_pyramid",
        budget_ledger=budget_ledger,
        budget_scope="research_pyramid_drift",
    )
    if decision.status == "error" or decision.status == "skipped":
        return True, None, decision.call_id, float(decision.estimated_cost_usd or 0.0), "deterministic_hash_only"

    is_material, drift_score = _extract_drift_verdict(decision.answer)
    return (
        is_material,
        drift_score,
        decision.call_id,
        float(decision.estimated_cost_usd or 0.0),
        "hosted_api_receipt",
    )


def _extract_source_text(source: Mapping[str, Any]) -> str:
    for key in ("content", "text", "body", "summary"):
        val = source.get(key)
        if val is not None and str(val).strip():
            return str(val)
    return ""


def _build_record(
    *,
    source: Mapping[str, Any],
    source_url: str,
    content_sha256: str,
    summary: str,
    valid_from: str,
    jev_call_id: str | None,
    cost_provenance: str,
    semantic_drift_score: float | None = None,
    antibody_links: Sequence[str] = (),
    parent_record_ids: Sequence[str] = (),
    t_tx_ingested: str | None = None,
    supersedes: str | None = None,
) -> dict[str, Any]:
    ingested_iso = t_tx_ingested or valid_from
    parents: list[str] = []
    for pid in parent_record_ids:
        if pid and str(pid) not in parents:
            parents.append(str(pid))
    raw_src_parents = source.get("parent_record_ids")
    if isinstance(raw_src_parents, (list, tuple)):
        for pid in raw_src_parents:
            if pid and str(pid) not in parents:
                parents.append(str(pid))
    if supersedes and str(supersedes) not in parents:
        parents.append(str(supersedes))

    record: dict[str, Any] = {
        "claim_id": make_claim_id(source_url, content_sha256, valid_from),
        "source_url": source_url,
        "content_sha256": content_sha256,
        "summary": summary,
        "valid_from": valid_from,
        "invalid_at": None,
        "t_valid": valid_from,
        "t_invalid": None,
        "t_tx_ingested": ingested_iso,
        "superseded_by": None,
        "supersedes": supersedes,
        "parent_record_ids": parents,
        "jev_call_id": jev_call_id,
        "cost_provenance": cost_provenance,
    }
    for opt_key in ("title", "extractor_kind", "nav_chrome_ratio", "entities", "tags"):
        if opt_key in source and source[opt_key] is not None:
            record[opt_key] = source[opt_key]
    if semantic_drift_score is not None:
        record["semantic_drift_score"] = semantic_drift_score
    if antibody_links:
        record["antibody_links"] = list(antibody_links)
    return record


def refresh_pyramid(
    sources: Sequence[Mapping[str, Any]],
    *,
    pyramid_path: str | Path = DEFAULT_PYRAMID_PATH,
    topic: str = "",
    no_jev: bool = False,
    budget_usd: float = 0.25,
    graveyard_path: str | Path | None = None,
    blackboard_path: str | Path | None = None,
    ledger_db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Refresh the bi-temporal prior-art pyramid from *sources*.

    Returns a summary dictionary with counts, hosted Jev call receipts,
    estimated cost, and antibody links.
    """
    from fractalpus.research import _research_decision

    if (
        isinstance(budget_usd, bool)
        or not isinstance(budget_usd, (int, float))
        or not math.isfinite(float(budget_usd))
        or float(budget_usd) < 0
    ):
        raise ValueError(f"budget_usd must be a finite number >= 0, got {budget_usd!r}")

    with _research_decision(
        __name__, "bus_pre_dispatch", "bitemporal_pyramid.refresh_prior_art_claims",
        write_pyramid_records_atomic,
    ) as delta:
        summary = _refresh_prior_art_claims(
            sources, pyramid_path=pyramid_path, topic=topic, no_jev=no_jev,
            budget_usd=budget_usd, graveyard_path=graveyard_path,
            blackboard_path=blackboard_path, ledger_db_path=ledger_db_path,
        )
        total = summary["total_records"]
        delta.update(
            before=total - summary["added"] - summary["superseded"],
            after=total,
            added=summary["added"],
            superseded=summary["superseded"],
        )
        return summary


def _refresh_prior_art_claims(
    sources: Sequence[Mapping[str, Any]],
    *,
    pyramid_path: str | Path,
    topic: str,
    no_jev: bool,
    budget_usd: float,
    graveyard_path: str | Path | None,
    blackboard_path: str | Path | None,
    ledger_db_path: str | Path | None,
) -> dict[str, Any]:
    target = Path(pyramid_path)
    records = load_pyramid_records(target)
    superseded_ids: set[str] = {
        str(rec["supersedes"]).strip()
        for rec in records
        if rec.get("supersedes")
    }
    active_by_url: dict[str, dict[str, Any]] = {}
    for rec in records:
        rec_id = str(rec.get("claim_id") or "")
        if (
            rec.get("invalid_at") is None
            and rec.get("t_invalid") is None
            and rec.get("superseded_by") is None
            and rec_id not in superseded_ids
        ):
            url = str(rec.get("source_url") or "")
            if url:
                active_by_url[url] = rec

    graveyard_lines = _read_optional_lines(graveyard_path)
    blackboard_lines = _read_optional_lines(blackboard_path)

    jev_enabled = bool(os.environ.get("JEV_API_KEY", "").strip()) and not no_jev
    budget_ledger: BudgetLedger | None = None
    if jev_enabled and ledger_db_path is not None:
        budget_ledger = BudgetLedger(db_path=ledger_db_path, default_cap_usd=budget_usd)

    added = 0
    unchanged = 0
    superseded = 0
    cosmetic_only = 0
    jev_call_ids: list[str] = []
    estimated_cost_usd = 0.0
    all_antibody_links: list[str] = []

    for source in sources:
        source_url = str(source.get("source_url") or source.get("url") or "").strip()
        if not source_url:
            continue
        raw_text = _extract_source_text(source)
        summary = str(source.get("summary") or raw_text).strip()
        content_sha256 = compute_content_sha256(raw_text or summary)
        links = _find_antibody_links(
            source_url=source_url,
            summary=summary,
            graveyard_lines=graveyard_lines,
            blackboard_lines=blackboard_lines,
        )
        if links:
            all_antibody_links.extend(links)

        existing = active_by_url.get(source_url)
        if existing is None:
            now_iso = _utc_now_iso()
            valid_from = (
                _to_iso_utc(source.get("t_valid"))
                or _to_iso_utc(source.get("valid_from"))
                or now_iso
            )
            t_tx_ingested = _to_iso_utc(source.get("t_tx_ingested")) or now_iso
            new_rec = _build_record(
                source=source,
                source_url=source_url,
                content_sha256=content_sha256,
                summary=summary,
                valid_from=valid_from,
                jev_call_id=None,
                cost_provenance="deterministic_hash_only",
                antibody_links=links,
                t_tx_ingested=t_tx_ingested,
            )
            records.append(new_rec)
            active_by_url[source_url] = new_rec
            added += 1
            continue

        if str(existing.get("content_sha256") or "") == content_sha256:
            unchanged += 1
            continue

        drift_score: float | None = None
        jev_call_id: str | None = None
        cost_provenance = "deterministic_hash_only"
        is_material = True

        if jev_enabled:
            is_material, drift_score, jev_call_id, call_cost, cost_provenance = (
                _adjudicate_semantic_drift(
                    source_url=source_url,
                    old_summary=str(existing.get("summary") or ""),
                    new_summary=summary,
                    topic=topic,
                    budget_ledger=budget_ledger,
                )
            )
            if jev_call_id:
                jev_call_ids.append(jev_call_id)
            estimated_cost_usd += call_cost

        if not is_material:
            cosmetic_only += 1
            continue

        now_iso = _utc_now_iso()
        valid_from = (
            _to_iso_utc(source.get("t_valid"))
            or _to_iso_utc(source.get("valid_from"))
            or now_iso
        )
        t_tx_ingested = _to_iso_utc(source.get("t_tx_ingested")) or now_iso
        prev_id = str(existing.get("claim_id") or "")
        new_rec = _build_record(
            source=source,
            source_url=source_url,
            content_sha256=content_sha256,
            summary=summary,
            valid_from=valid_from,
            jev_call_id=jev_call_id,
            cost_provenance=cost_provenance,
            semantic_drift_score=drift_score,
            antibody_links=links,
            parent_record_ids=(prev_id,) if prev_id else (),
            t_tx_ingested=t_tx_ingested,
            supersedes=prev_id or None,
        )
        if prev_id:
            superseded_ids.add(prev_id)

        records.append(new_rec)
        active_by_url[source_url] = new_rec
        superseded += 1

    write_pyramid_records_atomic(target, records)
    active_records = sum(
        1
        for rec in records
        if rec.get("invalid_at") is None
        and rec.get("t_invalid") is None
        and rec.get("superseded_by") is None
        and str(rec.get("claim_id") or "") not in superseded_ids
    )
    return {
        "pyramid_path": str(target),
        "added": added,
        "unchanged": unchanged,
        "superseded": superseded,
        "cosmetic_only": cosmetic_only,
        "jev_call_ids": jev_call_ids,
        "estimated_cost_usd": round(estimated_cost_usd, 8),
        "antibody_links": all_antibody_links,
        "total_records": len(records),
        "active_records": active_records,
    }


# ---------------------------------------------------------------------------
# Unified Bi-Temporal Provenance Hypergraph & HippoRAG-2 PPR Recall
# ---------------------------------------------------------------------------


def _parse_timestamp(value: str | float | None) -> float | None:
    """Parse an ISO-8601 UTC string or numeric Unix epoch into a float epoch."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        return ts if math.isfinite(ts) else None
    text = str(value).strip()
    if not text:
        return None
    try:
        ts = float(text)
        return ts if math.isfinite(ts) else None
    except ValueError:
        pass
    iso_norm = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    dt = datetime.fromisoformat(iso_norm)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _to_iso_utc(value: str | float | None) -> str | None:
    """Normalize an ISO-8601 string or numeric Unix epoch to canonical UTC ISO-8601 ending in 'Z'."""
    ts = _parse_timestamp(value)
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _extract_entities(text: str, extra: Iterable[str] = ()) -> tuple[str, ...]:
    """Extract normalized entity/concept tokens from text and explicit metadata."""
    seen: set[str] = set()
    ordered: list[str] = []

    def _add(raw: str) -> None:
        cleaned = raw.strip().lower().strip(".,;:()[]{}\"'`")
        if len(cleaned) < 2 or cleaned in _STOPWORDS:
            return
        if cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
        # Also split path/identifier sub-parts for richer matching
        if any(sep in cleaned for sep in ("/", "_", "-", ".", ":")):
            for part in re.split(r"[/_\-.:]+", cleaned):
                if len(part) >= 3 and part not in _STOPWORDS and part not in seen:
                    seen.add(part)
                    ordered.append(part)

    for item in extra:
        if item:
            _add(str(item))
    for match in _ENTITY_TOKEN_RE.findall(text or ""):
        _add(match)
    return tuple(ordered)


@dataclass(frozen=True)
class BiTemporalRecord:
    """Unified bi-temporal provenance record across pyramid, CausalScar, and HarvestedScar."""

    record_id: str
    kind: str
    summary: str
    t_valid: str
    t_invalid: str | None = None
    t_tx_ingested: str = ""
    superseded_by: str | None = None
    supersedes: str | None = None
    parent_record_ids: tuple[str, ...] = ()
    entities: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.t_tx_ingested:
            object.__setattr__(self, "t_tx_ingested", self.t_valid)
        if self.t_invalid is not None:
            valid_ts = _parse_timestamp(self.t_valid)
            invalid_ts = _parse_timestamp(self.t_invalid)
            if valid_ts is not None and invalid_ts is not None and invalid_ts < valid_ts:
                raise ValueError(
                    "Inverted bi-temporal interval: t_invalid must be >= t_valid"
                )
        object.__setattr__(self, "parent_record_ids", tuple(self.parent_record_ids))
        object.__setattr__(self, "entities", tuple(self.entities))
        object.__setattr__(self, "tags", tuple(self.tags))

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "kind": self.kind,
            "summary": self.summary,
            "t_valid": self.t_valid,
            "t_invalid": self.t_invalid,
            "t_tx_ingested": self.t_tx_ingested,
            "superseded_by": self.superseded_by,
            "supersedes": self.supersedes,
            "parent_record_ids": list(self.parent_record_ids),
            "entities": list(self.entities),
            "tags": list(self.tags),
        }


def normalize_bitemporal_record(raw: Any) -> BiTemporalRecord:
    """Normalize a pyramid dict, ``CausalScar``, ``HarvestedScar``, or generic dict."""
    if isinstance(raw, BiTemporalRecord):
        return raw

    if hasattr(raw, "to_dict") and callable(raw.to_dict):
        data: Mapping[str, Any] = raw.to_dict()
        cls_name = type(raw).__name__
    elif isinstance(raw, Mapping):
        data = raw
        cls_name = ""
    else:
        raise TypeError(f"Unsupported record type: {type(raw).__name__}")

    record_id = str(
        data.get("record_id")
        or data.get("claim_id")
        or data.get("scar_id")
        or data.get("id")
        or ""
    ).strip()
    if not record_id:
        record_id = f"rec-{compute_content_sha256(json.dumps(dict(data), sort_keys=True, default=str))[:16]}"

    if data.get("kind"):
        kind = str(data["kind"])
    elif cls_name == "CausalScar" or "signature" in data and "e_value" in data:
        kind = "causal_scar"
    elif cls_name == "HarvestedScar" or "antibody_advice" in data or "falsifying_receipt_sha256" in data:
        kind = "harvested_scar"
    elif "claim_id" in data or "source_url" in data:
        kind = "pyramid_claim"
    else:
        kind = "record"

    t_valid = (
        _to_iso_utc(data.get("t_valid"))
        or _to_iso_utc(data.get("valid_from"))
        or _to_iso_utc(data.get("valid_at"))
        or _to_iso_utc(data.get("created_utc"))
        or _utc_now_iso()
    )
    t_invalid = _to_iso_utc(data.get("t_invalid"))
    if t_invalid is None:
        t_invalid = _to_iso_utc(data.get("invalid_at"))
    t_tx_ingested = (
        _to_iso_utc(data.get("t_tx_ingested"))
        or _to_iso_utc(data.get("created_utc"))
        or t_valid
    )
    superseded_by_raw = data.get("superseded_by")
    superseded_by = str(superseded_by_raw).strip() if superseded_by_raw else None
    supersedes_raw = data.get("supersedes")
    supersedes = str(supersedes_raw).strip() if supersedes_raw else None

    parents: list[str] = []
    for key in ("parent_record_ids", "caused_by"):
        val = data.get(key)
        if isinstance(val, (list, tuple)):
            for item in val:
                s = str(item).strip()
                if s and s not in parents:
                    parents.append(s)
    parent_scar_id = data.get("parent_scar_id")
    if parent_scar_id and str(parent_scar_id).strip() not in parents:
        parents.append(str(parent_scar_id).strip())

    summary_parts: list[str] = []
    for key in ("title", "summary", "symptom", "antibody_advice", "do_instead"):
        val = data.get(key)
        if val and str(val).strip():
            s = str(val).strip()
            if s not in summary_parts:
                summary_parts.append(s)
    summary = " | ".join(summary_parts) if summary_parts else record_id

    tags_list: list[str] = []
    for key in ("tags", "scope_tags", "globs", "owned_globs"):
        val = data.get(key)
        if isinstance(val, (list, tuple)):
            for item in val:
                s = str(item).strip()
                if s and s not in tags_list:
                    tags_list.append(s)

    explicit_entities: list[str] = []
    raw_entities = data.get("entities")
    if isinstance(raw_entities, (list, tuple)):
        explicit_entities.extend(str(e) for e in raw_entities if e)
    for key in ("source_url", "signature", "file_line", "command", "episode_id"):
        val = data.get(key)
        if val and str(val).strip():
            explicit_entities.append(str(val).strip())
    explicit_entities.extend(tags_list)

    entities = _extract_entities(summary, extra=explicit_entities)

    return BiTemporalRecord(
        record_id=record_id,
        kind=kind,
        summary=summary,
        t_valid=t_valid,
        t_invalid=t_invalid,
        t_tx_ingested=t_tx_ingested,
        superseded_by=superseded_by,
        supersedes=supersedes,
        parent_record_ids=tuple(parents),
        entities=entities,
        tags=tuple(tags_list),
        payload=dict(data),
    )


def is_record_active(
    record: BiTemporalRecord | Mapping[str, Any],
    *,
    as_of: str | float | None = None,
    tx_as_of: str | float | None = None,
) -> bool:
    """Return True iff *record* is active at valid-time *as_of* (or currently active)."""
    rec = record if isinstance(record, BiTemporalRecord) else normalize_bitemporal_record(record)
    if tx_as_of is not None:
        tx_target = _parse_timestamp(tx_as_of)
        tx_ing = _parse_timestamp(rec.t_tx_ingested)
        if tx_target is not None and tx_ing is not None and tx_ing > tx_target:
            return False

    if as_of is None:
        return rec.t_invalid is None and rec.superseded_by is None

    target_ts = _parse_timestamp(as_of)
    if target_ts is None:
        raise ValueError(f"Invalid as_of timestamp: {as_of!r}")
    valid_ts = _parse_timestamp(rec.t_valid)
    invalid_ts = _parse_timestamp(rec.t_invalid)
    if valid_ts is not None and target_ts < valid_ts:
        return False
    return not (invalid_ts is not None and target_ts >= invalid_ts)


@dataclass(frozen=True)
class PPRRecallResult:
    """Single ranked recall hit from Personalized PageRank over the hypergraph."""

    record: BiTemporalRecord
    score: float
    hop_distance: int
    matched_entities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            isinstance(self.score, bool)
            or not isinstance(self.score, (int, float))
            or not math.isfinite(float(self.score))
        ):
            raise ValueError(f"score must be a finite number, got {self.score!r}")
        if (
            isinstance(self.hop_distance, bool)
            or not isinstance(self.hop_distance, int)
            or self.hop_distance < 0
        ):
            raise ValueError(
                f"hop_distance must be a non-negative int, got {self.hop_distance!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record.record_id,
            "kind": self.record.kind,
            "score": round(float(self.score), 6),
            "hop_distance": int(self.hop_distance),
            "matched_entities": list(self.matched_entities),
            "summary": self.record.summary,
            "t_valid": self.record.t_valid,
            "t_invalid": self.record.t_invalid,
            "t_tx_ingested": self.record.t_tx_ingested,
            "superseded_by": self.record.superseded_by,
            "parent_record_ids": list(self.record.parent_record_ids),
        }


def render_budgeted_injection(
    results: Sequence[PPRRecallResult],
    *,
    budget_chars: int = DEFAULT_INJECTION_BUDGET_CHARS,
) -> str:
    """Render ranked PPR recall hits into a strict ``<= budget_chars`` injection block."""
    if isinstance(budget_chars, bool) or not isinstance(budget_chars, int):
        raise ValueError("budget_chars must be an integer")  # noqa: TRY004
    if budget_chars <= 0 or budget_chars > DEFAULT_INJECTION_BUDGET_CHARS:
        raise ValueError(
            f"budget_chars must satisfy 1 <= budget_chars <= {DEFAULT_INJECTION_BUDGET_CHARS}, got {budget_chars}"
        )
    if not results:
        return ""

    lines: list[str] = []
    used = 0
    for hit in results:
        sep_len = 1 if lines else 0
        remaining = budget_chars - used - sep_len
        if remaining <= 0:
            break
        prefix = f"[{hit.record.kind}:{hit.record.record_id}] "
        summary_clean = " ".join(hit.record.summary.split())
        line = f"{prefix}{summary_clean}"
        if len(line) > remaining:
            if remaining <= len(prefix) + 3:
                continue
            avail = remaining - len(prefix) - 3
            line = f"{prefix}{summary_clean[:avail]}..."
        lines.append(line)
        used += sep_len + len(line)

    return "\n".join(lines)


class BiTemporalHypergraph:
    """Pure-Python bi-temporal provenance hypergraph with HippoRAG-2 PPR recall."""

    def __init__(self) -> None:
        self._records: dict[str, BiTemporalRecord] = {}

    @property
    def records(self) -> dict[str, BiTemporalRecord]:
        return dict(self._records)

    def add_record(self, raw: Any) -> BiTemporalRecord:
        rec = normalize_bitemporal_record(raw)
        self._records[rec.record_id] = rec
        return rec

    def add_records(self, items: Iterable[Any]) -> int:
        count = 0
        for item in items:
            self.add_record(item)
            count += 1
        return count

    def load_jsonl(self, path: str | Path) -> int:
        target = Path(path)
        if not target.exists() or not target.is_file():
            return 0
        count = 0
        with target.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    item = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, Mapping):
                    self.add_record(item)
                    count += 1
        return count

    def load_causal_graveyard_json(self, path: str | Path) -> int:
        target = Path(path)
        if not target.exists() or not target.is_file():
            return 0
        try:
            data = json.loads(target.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            return 0
        if not isinstance(data, Mapping):
            return 0
        scars = data.get("scars")
        if not isinstance(scars, list):
            return 0
        return self.add_records(s for s in scars if isinstance(s, Mapping))

    def supersede_record(self, old_record_id: str, new_raw: Any) -> BiTemporalRecord:
        """Append a superseding record without mutating the historical record."""
        if old_record_id not in self._records:
            raise KeyError(f"Record not found: {old_record_id}")
        base_rec = normalize_bitemporal_record(new_raw)
        if base_rec.record_id == old_record_id:
            raise ValueError(f"Superseding record cannot have the same record_id: {old_record_id}")

        parents = list(base_rec.parent_record_ids)
        if old_record_id not in parents:
            parents.append(old_record_id)
        payload = dict(base_rec.payload)
        payload["supersedes"] = old_record_id
        payload["parent_record_ids"] = list(parents)

        new_rec = BiTemporalRecord(
            record_id=base_rec.record_id,
            kind=base_rec.kind,
            summary=base_rec.summary,
            t_valid=base_rec.t_valid,
            t_invalid=base_rec.t_invalid,
            t_tx_ingested=base_rec.t_tx_ingested,
            superseded_by=base_rec.superseded_by,
            supersedes=old_record_id,
            parent_record_ids=tuple(parents),
            entities=base_rec.entities,
            tags=base_rec.tags,
            payload=payload,
        )
        self._records[new_rec.record_id] = new_rec
        return new_rec

    def query_as_of(
        self,
        *,
        as_of_event_time: str | float | None = None,
        as_of_ingestion_time: str | float | None = None,
    ) -> list[BiTemporalRecord]:
        """Return records active at ``(as_of_event_time, as_of_ingestion_time)``."""
        tx_target: float | None = None
        if as_of_ingestion_time is not None:
            tx_target = _parse_timestamp(as_of_ingestion_time)
            if tx_target is None:
                raise ValueError(f"Invalid as_of_ingestion_time timestamp: {as_of_ingestion_time!r}")

        event_target: float | None = None
        if as_of_event_time is not None:
            event_target = _parse_timestamp(as_of_event_time)
            if event_target is None:
                raise ValueError(f"Invalid as_of_event_time timestamp: {as_of_event_time!r}")

        visible: list[BiTemporalRecord] = []
        for rec in self._records.values():
            if tx_target is not None:
                tx_ing = _parse_timestamp(rec.t_tx_ingested)
                if tx_ing is not None and tx_ing > tx_target:
                    continue
            visible.append(rec)

        superseded_ids: set[str] = set()
        for rec in visible:
            if not rec.supersedes:
                continue
            if event_target is None:
                superseded_ids.add(rec.supersedes)
            else:
                rec_valid_ts = _parse_timestamp(rec.t_valid)
                if rec_valid_ts is None or event_target >= rec_valid_ts:
                    superseded_ids.add(rec.supersedes)

        result: list[BiTemporalRecord] = []
        for rec in visible:
            if rec.record_id in superseded_ids:
                continue
            if event_target is None:
                if rec.t_invalid is None and rec.superseded_by is None:
                    result.append(rec)
            else:
                valid_ts = _parse_timestamp(rec.t_valid)
                invalid_ts = _parse_timestamp(rec.t_invalid)
                if valid_ts is not None and event_target < valid_ts:
                    continue
                if invalid_ts is not None and event_target >= invalid_ts:
                    continue
                result.append(rec)
        return result

    def active_records(
        self,
        *,
        as_of: str | float | None = None,
        tx_as_of: str | float | None = None,
    ) -> list[BiTemporalRecord]:
        return self.query_as_of(as_of_event_time=as_of, as_of_ingestion_time=tx_as_of)

    def get_lineage(self, record_id: str) -> dict[str, list[BiTemporalRecord]]:
        """Return ``{"ancestors": [...], "descendants": [...]}`` with cycle protection."""
        if record_id not in self._records:
            return {"ancestors": [], "descendants": []}

        ancestors: list[BiTemporalRecord] = []
        visited_anc: set[str] = {record_id}
        anc_queue: deque[str] = deque([record_id])
        while anc_queue:
            cur_id = anc_queue.popleft()
            cur = self._records.get(cur_id)
            if cur is None:
                continue
            parent_ids: list[str] = []
            if cur.supersedes:
                parent_ids.append(cur.supersedes)
            parent_ids.extend(cur.parent_record_ids)
            for pid in parent_ids:
                if pid in visited_anc or pid not in self._records:
                    continue
                visited_anc.add(pid)
                ancestors.append(self._records[pid])
                anc_queue.append(pid)

        children_by_id: dict[str, list[str]] = {}
        for rec in self._records.values():
            if rec.supersedes:
                children_by_id.setdefault(rec.supersedes, []).append(rec.record_id)

        descendants: list[BiTemporalRecord] = []
        visited_desc: set[str] = {record_id}
        desc_queue: deque[str] = deque([record_id])
        while desc_queue:
            cur_id = desc_queue.popleft()
            cur = self._records.get(cur_id)
            child_ids = list(children_by_id.get(cur_id, ()))
            if cur is not None and cur.superseded_by:
                child_ids.append(cur.superseded_by)
            for cid in child_ids:
                if cid in visited_desc or cid not in self._records:
                    continue
                visited_desc.add(cid)
                descendants.append(self._records[cid])
                desc_queue.append(cid)

        return {"ancestors": ancestors, "descendants": descendants}

    def ppr_recall(
        self,
        query: str,
        *,
        as_of: str | float | None = None,
        tx_as_of: str | float | None = None,
        hops: int = 2,
        top_k: int = 10,
        damping: float = 0.85,
        max_iter: int = 100,
        tol: float = 1e-6,
    ) -> list[PPRRecallResult]:
        """Run Personalized PageRank on active edges, raising RuntimeError on nonconvergence."""
        if isinstance(hops, bool) or not isinstance(hops, int) or hops < 1:
            raise ValueError(f"hops must be an int >= 1, got {hops!r}")
        if (
            isinstance(damping, bool)
            or not isinstance(damping, (int, float))
            or not math.isfinite(float(damping))
            or not (0.0 < float(damping) < 1.0)
        ):
            raise ValueError(f"damping must be a finite number in (0, 1), got {damping!r}")
        if isinstance(max_iter, bool) or not isinstance(max_iter, int) or max_iter < 1:
            raise ValueError(f"max_iter must be an int >= 1, got {max_iter!r}")
        if (
            isinstance(tol, bool)
            or not isinstance(tol, (int, float))
            or not math.isfinite(float(tol))
            or float(tol) <= 0.0
        ):
            raise ValueError(f"tol must be a finite number > 0, got {tol!r}")
        if top_k <= 0:
            return []

        active = self.active_records(as_of=as_of, tx_as_of=tx_as_of)
        if not active:
            return []

        query_entities = _extract_entities(query)
        if not query_entities:
            return []
        query_set = set(query_entities)

        active_by_id = {rec.record_id: rec for rec in active}
        num_docs = len(active)

        # Document frequency per entity over active records for IDF edge weighting.
        entity_df: dict[str, int] = {}
        for rec in active:
            for ent in rec.entities:
                entity_df[ent] = entity_df.get(ent, 0) + 1

        def _idf(ent: str) -> float:
            df = entity_df.get(ent, 0)
            return math.log((num_docs + 1.0) / (df + 1.0)) + 1.0

        # Build weighted bipartite + provenance adjacency graph over active nodes.
        # Record nodes: "r:<record_id>", Entity nodes: "e:<entity>"
        adj: dict[str, dict[str, float]] = {}

        def _add_edge(u: str, v: str, w: float) -> None:
            if w <= 0.0:
                return
            u_map = adj.setdefault(u, {})
            u_map[v] = u_map.get(v, 0.0) + w
            v_map = adj.setdefault(v, {})
            v_map[u] = v_map.get(u, 0.0) + w

        for rec in active:
            r_node = f"r:{rec.record_id}"
            adj.setdefault(r_node, {})
            for ent in rec.entities:
                e_node = f"e:{ent}"
                weight = _idf(ent)
                _add_edge(r_node, e_node, weight)
            for pid in rec.parent_record_ids:
                if pid in active_by_id and pid != rec.record_id:
                    _add_edge(r_node, f"r:{pid}", 1.5)

        # Seed personalization vector on matching entity nodes.
        seed_entities = [ent for ent in query_set if f"e:{ent}" in adj]
        if not seed_entities:
            return []

        personalization: dict[str, float] = {}
        for ent in seed_entities:
            personalization[f"e:{ent}"] = _idf(ent)
        p_sum = sum(personalization.values())
        if p_sum <= 0.0:
            return []
        for k in list(personalization.keys()):
            personalization[k] /= p_sum

        # Compute record hop distance from seed entities via BFS on record-to-record hops.
        # 1 hop: record directly connected to a seed entity.
        # 2 hops: record connected via a shared entity or parent link to a 1-hop record.
        rec_hop_dist: dict[str, int] = {}
        queue: deque[tuple[str, int]] = deque()
        for ent in seed_entities:
            e_node = f"e:{ent}"
            for nbr in adj.get(e_node, ()):
                if nbr.startswith("r:") and nbr not in rec_hop_dist:
                    rec_hop_dist[nbr] = 1
                    queue.append((nbr, 1))

        while queue:
            cur_r, dist = queue.popleft()
            if dist >= hops:
                continue
            next_dist = dist + 1
            for nbr in adj.get(cur_r, ()):
                if nbr.startswith("r:"):
                    if nbr not in rec_hop_dist:
                        rec_hop_dist[nbr] = next_dist
                        queue.append((nbr, next_dist))
                elif nbr.startswith("e:"):
                    for r2 in adj.get(nbr, ()):
                        if r2.startswith("r:") and r2 not in rec_hop_dist:
                            rec_hop_dist[r2] = next_dist
                            queue.append((r2, next_dist))

        # Power iteration for Personalized PageRank on the active graph.
        nodes = list(adj.keys())
        out_weight: dict[str, float] = {u: sum(nbrs.values()) for u, nbrs in adj.items()}
        ranks: dict[str, float] = {u: personalization.get(u, 0.0) for u in nodes}

        for _ in range(max_iter):
            new_ranks: dict[str, float] = {u: (1.0 - damping) * personalization.get(u, 0.0) for u in nodes}
            dangling_mass = 0.0
            for u, r_val in ranks.items():
                if r_val == 0.0:
                    continue
                total_w = out_weight.get(u, 0.0)
                if total_w <= 0.0:
                    dangling_mass += r_val
                    continue
                scale = damping * r_val / total_w
                for v, w in adj[u].items():
                    new_ranks[v] = new_ranks.get(v, 0.0) + scale * w

            if dangling_mass > 0.0:
                for p_node, p_val in personalization.items():
                    new_ranks[p_node] = new_ranks.get(p_node, 0.0) + damping * dangling_mass * p_val

            diff = sum(abs(new_ranks[u] - ranks.get(u, 0.0)) for u in nodes)
            ranks = new_ranks
            if diff < tol:
                break
        else:
            raise RuntimeError(f"PPR did not reach L1 tolerance {tol} in {max_iter} iterations")

        results: list[PPRRecallResult] = []
        for r_node, dist in rec_hop_dist.items():
            if dist > hops:
                continue
            rec_id = r_node[2:]
            rec = active_by_id[rec_id]
            score = ranks.get(r_node, 0.0)
            if score <= 0.0:
                continue
            matched = tuple(sorted(query_set & set(rec.entities)))
            results.append(
                PPRRecallResult(
                    record=rec,
                    score=score,
                    hop_distance=dist,
                    matched_entities=matched,
                )
            )

        results.sort(key=lambda item: (-item.score, item.hop_distance, item.record.record_id))
        return results[:top_k]
