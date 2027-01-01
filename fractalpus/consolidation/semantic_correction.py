"""Semantic Correction Propagation (#2701 — Conceptual Belief Updating).

Propagates the underlying invariant family of a scar, review catch, or
falsification across related modules, epistemic tablets, and cartridges,
superseding outdated contradictory hints with explicit ``Reason + Expiry``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Any

_TOKEN_RE = re.compile(r"[a-z][a-z0-9_]{2,}")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "when",
        "then", "must", "should", "have", "been", "were", "only", "also",
        "file", "line", "error", "warning", "failed", "failure",
    }
)

_INVARIANT_FAMILY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("clock_entropy_restraint", ("timestamp", "clock", "utc", "heartbeat", "nonce", "polling")),
    ("consequential_intelligence", ("cosmetic", "perturbation", "judge", "flattening", "noul", "cutoff")),
    ("zero_invented_caps", ("hard_cap", "max_tabs", "max_workers", "clamp", "arbitrary_cap")),
    ("disjoint_ownership", ("overlap", "conflict", "worktree", "disjoint", "glob", "race")),
    ("intervention_credit", ("false_positive", "intervention", "prevented", "credit", "warning")),
    ("public_hygiene", ("secret", "token", "credential", "local_path", "username", "hygiene")),
    ("anti_calcification", ("calcify", "regex", "hardcode", "brittle", "taste_sauce", "checkpoint")),
)


@dataclass(frozen=True)
class InvariantCorrection:
    """Conceptual invariant update extracted from a scar, review catch, or falsification."""

    correction_id: str
    invariant_family: str
    concept_tokens: tuple[str, ...]
    new_belief: str
    contradicts: tuple[str, ...]
    reason: str
    expiry_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "correction_id": self.correction_id,
            "invariant_family": self.invariant_family,
            "concept_tokens": list(self.concept_tokens),
            "new_belief": self.new_belief,
            "contradicts": list(self.contradicts),
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
        }


def _default_expiry_iso(now_iso: str | None = None, ttl_days: int = 30) -> str:
    if now_iso:
        try:
            base = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
        except ValueError:
            base = datetime.now(timezone.utc)
    else:
        base = datetime.now(timezone.utc)
    return (base + timedelta(days=ttl_days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_tokens(text: str) -> tuple[str, ...]:
    raw = _TOKEN_RE.findall(str(text or "").lower())
    seen: list[str] = []
    for tok in raw:
        if tok not in _STOPWORDS and tok not in seen:
            seen.append(tok)
    return tuple(seen)


def extract_invariant_family(
    event: Mapping[str, Any],
    *,
    now_iso: str | None = None,
    ttl_days: int = 30,
) -> InvariantCorrection:
    """Extract the underlying conceptual invariant family from a scar/review/falsification."""
    corr_id = str(event.get("id") or event.get("scar_id") or event.get("correction_id") or "corr-0")
    summary = str(
        event.get("new_belief")
        or event.get("summary")
        or event.get("lesson")
        or event.get("reason")
        or ""
    ).strip()
    contradicts_raw = event.get("contradicts") or event.get("supersedes") or ()
    if isinstance(contradicts_raw, str):
        contradicts = (contradicts_raw,)
    else:
        contradicts = tuple(str(c).strip() for c in contradicts_raw if str(c).strip())

    explicit_family = str(event.get("invariant_family") or "").strip().lower()
    combined = f"{summary} {' '.join(contradicts)} {event.get('tags', '')}".lower()
    tokens = _extract_tokens(combined)

    family = explicit_family
    if not family:
        best_family = "general_behavioral_invariant"
        best_hits = 0
        for fam_name, keywords in _INVARIANT_FAMILY_KEYWORDS:
            hits = sum(1 for kw in keywords if kw in combined)
            if hits > best_hits:
                best_hits = hits
                best_family = fam_name
        family = best_family

    reason = str(event.get("reason") or f"semantic_correction:{family}:{corr_id}").strip()
    expiry_utc = str(event.get("expiry_utc") or _default_expiry_iso(now_iso, ttl_days=ttl_days))

    return InvariantCorrection(
        correction_id=corr_id,
        invariant_family=family,
        concept_tokens=tokens[:16],
        new_belief=summary or f"Enforce {family} invariant",
        contradicts=contradicts,
        reason=reason,
        expiry_utc=expiry_utc,
    )


def propagate_semantic_corrections(
    corrections: Sequence[InvariantCorrection | Mapping[str, Any]],
    targets: Sequence[Mapping[str, Any]],
    *,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Propagate invariant families across related modules/tablets/cartridges.

    Supersedes outdated contradictory hints with explicit ``reason`` + ``expiry_utc``.
    """
    normalized_corrs = [
        c if isinstance(c, InvariantCorrection) else extract_invariant_family(c, now_iso=now_iso)
        for c in corrections
    ]
    propagated_updates: list[dict[str, Any]] = []
    superseded_hints: list[dict[str, Any]] = []
    affected_families: set[str] = set()

    for corr in normalized_corrs:
        corr_token_set = set(corr.concept_tokens)
        for target in targets:
            target_id = str(target.get("id") or target.get("path") or target.get("module") or "target")
            target_family = str(target.get("invariant_family") or "").strip().lower()
            target_text = " ".join(
                str(target.get(k) or "")
                for k in ("title", "belief", "hint", "summary", "module", "path")
            )
            target_tokens = set(_extract_tokens(target_text))

            family_match = bool(target_family and target_family == corr.invariant_family)
            token_overlap = sorted(corr_token_set & target_tokens)
            conceptual_match = family_match or len(token_overlap) >= 2

            contradiction_hit = any(
                c_phrase.lower() in target_text.lower() for c_phrase in corr.contradicts
            )

            if not (conceptual_match or contradiction_hit):
                continue

            affected_families.add(corr.invariant_family)
            if contradiction_hit:
                superseded_hints.append(
                    {
                        "target_id": target_id,
                        "correction_id": corr.correction_id,
                        "invariant_family": corr.invariant_family,
                        "status": "superseded",
                        "reason": corr.reason,
                        "expiry_utc": corr.expiry_utc,
                        "replacement_belief": corr.new_belief,
                    }
                )
            else:
                propagated_updates.append(
                    {
                        "target_id": target_id,
                        "correction_id": corr.correction_id,
                        "invariant_family": corr.invariant_family,
                        "matched_tokens": token_overlap,
                        "new_belief": corr.new_belief,
                        "reason": corr.reason,
                        "expiry_utc": corr.expiry_utc,
                    }
                )

    return {
        "corrections_processed": len(normalized_corrs),
        "targets_scanned": len(targets),
        "affected_families": sorted(affected_families),
        "propagated_count": len(propagated_updates),
        "superseded_count": len(superseded_hints),
        "propagated_updates": propagated_updates,
        "superseded_hints": superseded_hints,
    }


def run_semantic_correction_pass(
    ops_dir: Path | str,
    *,
    graveyard_report: Mapping[str, Any] | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Run semantic correction propagation over ops scars and epistemic tablets."""
    ops_path = Path(ops_dir)
    events: list[Mapping[str, Any]] = []
    if isinstance(graveyard_report, Mapping):
        for key in ("promoted_scars", "scars", "candidates"):
            items = graveyard_report.get(key)
            if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
                events.extend(it for it in items if isinstance(it, Mapping))

    targets: list[Mapping[str, Any]] = []
    targets_source = "none"
    jsonl_path = ops_path / "epistemic_tablets.jsonl"
    if jsonl_path.is_file():
        targets_source = "epistemic_tablets.jsonl"
        try:
            with jsonl_path.open(encoding="utf-8-sig", errors="replace") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        row = json.loads(stripped)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    if isinstance(row, Mapping):
                        targets.append(row)
        except OSError:
            pass
    else:
        for rel in ("epistemic_tablets.json", "consolidation/tablets.json"):
            p = ops_path / rel
            if p.is_file():
                targets_source = rel
                try:
                    parsed = json.loads(p.read_text(encoding="utf-8-sig", errors="replace"))
                    if isinstance(parsed, list):
                        targets.extend(it for it in parsed if isinstance(it, Mapping))
                    elif isinstance(parsed, dict) and isinstance(parsed.get("tablets"), list):
                        targets.extend(it for it in parsed["tablets"] if isinstance(it, Mapping))
                except (OSError, json.JSONDecodeError, ValueError):
                    pass
                break

    result = propagate_semantic_corrections(events, targets)
    result["dry_run"] = bool(dry_run)
    result["targets_source"] = targets_source
    return result


__all__ = [
    "InvariantCorrection",
    "extract_invariant_family",
    "propagate_semantic_corrections",
    "run_semantic_correction_pass",
]
