"""Bi-temporal prior-art pyramid for the Fractalpus research swarm.

Tracks evolving prior-art claims in an append-only JSONL ledger with explicit
``valid_from`` / ``invalid_at`` / ``superseded_by`` bi-temporal intervals,
content-hash deduplication, and optional hosted ``jev-1.16.0`` semantic drift
adjudication via :mod:`fractalpus.smartscripts.jev_s1_adapter`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from fractalpus.smartscripts.jev_s1_adapter import (
    BudgetLedger,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    ask_s1_pack,
)

__all__ = [
    "DEFAULT_PYRAMID_PATH",
    "compute_content_sha256",
    "load_pyramid_records",
    "make_claim_id",
    "refresh_pyramid",
    "write_pyramid_records_atomic",
]

DEFAULT_PYRAMID_PATH = ".ops/research/prior_art_pyramid.jsonl"

_WHITESPACE_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[a-z0-9]{4,}")
_MATERIAL_DRIFT_SCORE_THRESHOLD = 0.50


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def compute_content_sha256(text: str) -> str:
    """Return the SHA-256 hex digest of whitespace-normalized *text*."""
    normalized = _WHITESPACE_RE.sub(" ", str(text or "")).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def make_claim_id(source_url: str, content_sha256: str, valid_from: str) -> str:
    """Return a deterministic ``claim-<16-char-sha256-prefix>`` identifier."""
    payload = f"{source_url}|{content_sha256}|{valid_from}".encode("utf-8")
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
            if isinstance(item, dict):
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
        if "drift_score" in answer and isinstance(answer["drift_score"], (int, float)):
            drift_score = float(answer["drift_score"])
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
                drift_score = float(raw_score)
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
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "claim_id": make_claim_id(source_url, content_sha256, valid_from),
        "source_url": source_url,
        "content_sha256": content_sha256,
        "summary": summary,
        "valid_from": valid_from,
        "invalid_at": None,
        "superseded_by": None,
        "jev_call_id": jev_call_id,
        "cost_provenance": cost_provenance,
    }
    for opt_key in ("title", "extractor_kind", "nav_chrome_ratio"):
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
    target = Path(pyramid_path)
    records = load_pyramid_records(target)
    active_by_url: dict[str, dict[str, Any]] = {}
    for rec in records:
        if rec.get("invalid_at") is None and rec.get("superseded_by") is None:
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
            new_rec = _build_record(
                source=source,
                source_url=source_url,
                content_sha256=content_sha256,
                summary=summary,
                valid_from=now_iso,
                jev_call_id=None,
                cost_provenance="deterministic_hash_only",
                antibody_links=links,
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
        new_rec = _build_record(
            source=source,
            source_url=source_url,
            content_sha256=content_sha256,
            summary=summary,
            valid_from=now_iso,
            jev_call_id=jev_call_id,
            cost_provenance=cost_provenance,
            semantic_drift_score=drift_score,
            antibody_links=links,
        )
        existing["invalid_at"] = now_iso
        existing["superseded_by"] = new_rec["claim_id"]
        if jev_call_id is not None:
            existing["jev_call_id"] = jev_call_id
        existing["cost_provenance"] = cost_provenance

        records.append(new_rec)
        active_by_url[source_url] = new_rec
        superseded += 1

    write_pyramid_records_atomic(target, records)
    active_records = sum(
        1 for rec in records if rec.get("invalid_at") is None and rec.get("superseded_by") is None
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
