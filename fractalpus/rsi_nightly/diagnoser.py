"""Diagnose stage: root-cause clustering, 3-Pillar classification, ROI scoring, and dedup."""

from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi_nightly.models import (
    PROPOSAL_SCHEMA_VERSION,
    SEVERITY_WEIGHTS,
    FrictionSignal,
    RsiNightlyProposalV1,
    slugify_key,
    utc_now_iso,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_VOLATILE_TOKENS_RE = re.compile(
    r"(?:(?<![a-z0-9])[0-9a-f]{7,40}(?![a-z0-9])|"
    r"\d{4}-\d{2}-\d{2}t[0-9:.+z-]+|"
    r"#l\d+|"
    r"(?<![a-z0-9])(?:line|run|pr)[-_ ]?#?\d+(?![a-z0-9]))",
    re.IGNORECASE,
)
_INTELLIGENCE_KEYWORDS: tuple[str, ...] = (
    "mast-align",
    "gear_mismatch",
    "prompt",
    "rubric",
    "semantic",
    "judgment",
    "persona",
    "role",
    "jev",
    "ambigu",
    "proxy",
    "misalign",
)
_PROGRAM_GATE_KEYWORDS: tuple[str, ...] = (
    "mast-spec",
    "topology",
    "schema",
    "guard",
    "safety",
    "secret",
    "forbidden",
    "hook",
    "wiring",
    "watch_stall",
    "step_budget_spike",
    "compaction_churn",
    "lock",
    "serialization",
    "contract",
    "invariant",
)
_PILLAR_LEVERAGE: dict[str, float] = {
    "program_gate": 1.35,
    "regression_test": 1.15,
    "intelligence_pack": 1.10,
}


def normalize_family_key(signal: FrictionSignal) -> str:
    """Collapse instance-specific tokens into a stable root-cause issue family key."""
    family_hint = signal.family_hint if isinstance(signal.family_hint, str) else ""
    mast_tag = signal.mast_tag if isinstance(signal.mast_tag, str) else ""
    summary = signal.summary if isinstance(signal.summary, str) else ""
    base = family_hint.strip() if family_hint.strip() else mast_tag.strip()
    if not base:
        base = summary[:60]
    cleaned = _VOLATILE_TOKENS_RE.sub("", base).strip()
    cleaned = re.sub(r"\s+", "_", cleaned.lower())
    cleaned = re.sub(r"[^a-z0-9:_-]+", "_", cleaned).strip("_:")
    if not cleaned:
        cleaned = "unknown_friction"
    prefix = re.sub(r"[^a-z0-9_]+", "_", mast_tag.strip().lower().replace("-", "_")).strip("_")
    if prefix and ":" not in cleaned and not cleaned.startswith(prefix):
        return f"{prefix}:{cleaned}"
    return cleaned


def classify_pillar(family_key: str, signals: list[FrictionSignal]) -> str:
    """Classify preventive fix under the 3-Pillar Law (Programs vs Intelligence)."""
    haystack_parts = [family_key if isinstance(family_key, str) else ""]
    for sig in signals:
        if isinstance(sig.mast_tag, str):
            haystack_parts.append(sig.mast_tag)
        if isinstance(sig.family_hint, str):
            haystack_parts.append(sig.family_hint)
        if isinstance(sig.summary, str):
            haystack_parts.append(sig.summary)
    haystack = " ".join(haystack_parts).lower()

    if any(tok in haystack for tok in _PROGRAM_GATE_KEYWORDS):
        return "program_gate"
    if any(tok in haystack for tok in _INTELLIGENCE_KEYWORDS):
        return "intelligence_pack"
    return "regression_test"


def compute_dedup_fingerprint(family_key: str, pillar_class: str) -> str:
    """Compute a stable dedup fingerprint for open-PR/issue and cooldown checks."""
    raw = f"rsi-nightly|{pillar_class}|{family_key}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def compute_roi_score(
    signals: list[FrictionSignal],
    pillar_class: str,
    *,
    prior_recurrence: int = 0,
) -> float:
    """Compute deterministic ROI priority score favoring recurring, severe, multi-source families."""
    if not signals:
        return 0.0
    if (
        isinstance(prior_recurrence, bool)
        or not isinstance(prior_recurrence, (int, float))
        or not math.isfinite(float(prior_recurrence))
        or prior_recurrence < 0
    ):
        safe_recurrence = 0
    else:
        safe_recurrence = int(prior_recurrence)
    count = len(signals)
    sources = len({s.source for s in signals if isinstance(s.source, str) and s.source.strip()})
    sev_sum = sum(
        SEVERITY_WEIGHTS.get(s.severity, 2) if isinstance(s.severity, str) else 2
        for s in signals
    )
    sev_avg = sev_sum / count
    leverage = _PILLAR_LEVERAGE.get(pillar_class, 1.0)
    recurrence_mult = 1.0 + 0.25 * math.log1p(safe_recurrence)
    score = (
        sev_avg
        * (1.0 + math.log1p(count))
        * (1.0 + 0.15 * max(0, sources - 1))
    ) * leverage * recurrence_mult
    if not math.isfinite(score):
        return 0.0
    return round(score, 4)


def fetch_open_gh_items(
    repo_root: Path,
    *,
    gh_runner: Callable[..., Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch open GitHub PRs and issues for deduplication, failing open offline."""
    items: list[dict[str, Any]] = []
    errors: list[str] = []

    queries = (
        ("pr", ["gh", "pr", "list", "--state", "open", "--limit", "50", "--json", "number,title,headRefName,url"]),
        ("issue", ["gh", "issue", "list", "--state", "open", "--limit", "50", "--json", "number,title,url"]),
    )
    for kind, cmd in queries:
        try:
            if gh_runner is None:
                proc = subprocess.run(
                    cmd,
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
            else:
                proc = gh_runner(
                    cmd,
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    check=False,
                )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"{kind}:{exc}")
            continue
        if getattr(proc, "returncode", 1) != 0:
            errors.append(f"{kind}:rc={getattr(proc, 'returncode', 1)}")
            continue
        try:
            parsed = json.loads(getattr(proc, "stdout", "[]") or "[]")
        except json.JSONDecodeError as exc:
            errors.append(f"{kind}:json:{exc}")
            continue
        if isinstance(parsed, list):
            for entry in parsed:
                if isinstance(entry, dict):
                    items.append({"kind": kind, **entry})

    return items, {
        "stage": "fetch_open_gh_items",
        "count": len(items),
        "errors": errors,
    }


def _matches_open_item(
    family_key: str,
    dedup_fingerprint: str,
    open_items: list[dict[str, Any]],
) -> dict[str, Any] | None:
    fp_low = dedup_fingerprint.lower()
    fam_tokens = {
        tok
        for tok in re.split(r"[^a-z0-9]+", family_key.lower())
        if len(tok) >= 4 and tok not in {"mast", "verify", "spec", "align", "failure", "receipt", "events"}
    }
    fam_slug = slugify_key(family_key, max_len=36)
    for item in open_items:
        if not isinstance(item, dict):
            continue
        blob = " ".join(
            str(item.get(k) or "")
            for k in ("title", "body", "headRefName", "head_ref_name", "url")
        ).lower()
        if fp_low and fp_low in blob:
            return item
        if fam_slug and len(fam_slug) >= 8 and fam_slug in blob.replace("-", "_"):
            return item
        if len(fam_tokens) >= 2 and all(tok in blob for tok in fam_tokens):
            return item
        if fam_tokens and ("rsi" in blob or "nightly" in blob) and any(tok in blob for tok in fam_tokens):
            return item
    return None


def _target_paths_for_proposal(family_key: str, pillar_class: str) -> list[str]:
    slug = slugify_key(family_key, max_len=36)
    if pillar_class == "program_gate":
        return [
            f"tests/rsi_gates/gate_{slug}.py",
            f"tests/test_rsi_gate_{slug}.py",
        ]
    if pillar_class == "intelligence_pack":
        return [
            f"tests/rsi_packs/pack_{slug}.json",
            f"tests/test_rsi_pack_{slug}.py",
        ]
    return [f"tests/test_rsi_regression_{slug}.py"]


def diagnose_and_propose(
    signals: list[FrictionSignal],
    *,
    repo_root: Path,
    max_proposals: int | None = None,
    open_items: list[dict[str, Any]] | None = None,
    gh_runner: Callable[..., Any] | None = None,
    fetch_gh_open: bool = False,
    expiry_days: int = 30,
    prior_ledger_entries: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> tuple[list[RsiNightlyProposalV1], int, list[dict[str, Any]]]:
    """Cluster signals into root-cause families, classify pillars, score ROI, and deduplicate."""
    receipts: list[dict[str, Any]] = []
    cur = now if now is not None else datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    cur_utc = cur.astimezone(timezone.utc)
    if (
        isinstance(expiry_days, bool)
        or not isinstance(expiry_days, (int, float))
        or not math.isfinite(float(expiry_days))
    ):
        safe_expiry_days = 30
    else:
        safe_expiry_days = max(1, int(expiry_days))
    expiry_iso = utc_now_iso(cur_utc + timedelta(days=safe_expiry_days))

    if open_items is None and fetch_gh_open:
        resolved_open, gh_rec = fetch_open_gh_items(Path(repo_root), gh_runner=gh_runner)
        receipts.append(gh_rec)
    else:
        resolved_open = [item for item in (open_items or []) if isinstance(item, dict)]

    prior_counts: dict[str, int] = defaultdict(int)
    for entry in prior_ledger_entries or []:
        if not isinstance(entry, dict):
            continue
        fp = str(entry.get("dedup_fingerprint") or "").strip()
        if fp:
            prior_counts[fp] += 1

    clusters: dict[str, list[FrictionSignal]] = defaultdict(list)
    skipped_malformed = 0
    for sig in signals:
        if not isinstance(sig, FrictionSignal):
            skipped_malformed += 1
            continue
        clusters[normalize_family_key(sig)].append(sig)

    proposals: list[RsiNightlyProposalV1] = []
    dedup_count = 0

    for family_key, fam_signals in sorted(clusters.items()):
        pillar = classify_pillar(family_key, fam_signals)
        fp = compute_dedup_fingerprint(family_key, pillar)
        prior_rec = prior_counts.get(fp, 0)
        roi = compute_roi_score(fam_signals, pillar, prior_recurrence=prior_rec)
        mast_tags = sorted({s.mast_tag for s in fam_signals})
        sources = sorted({s.source for s in fam_signals})
        receipt_refs = sorted({s.receipt_path for s in fam_signals if s.receipt_path})
        sample_summary = fam_signals[0].summary
        target_paths = _target_paths_for_proposal(family_key, pillar)
        prop_id = f"rsi-prop-{fp[:10]}"

        reason = (
            f"Root-cause family '{family_key}' observed {len(fam_signals)}x "
            f"across source(s) {sources} with MAST tag(s) {mast_tags}; "
            f"classified as '{pillar}' under 3-Pillar Law (prior_recurrence={prior_rec})."
        )
        matched_open = _matches_open_item(family_key, fp, resolved_open)
        status = "deduplicated" if matched_open is not None else "proposed"
        if matched_open is not None:
            dedup_count += 1

        patch_spec: dict[str, Any] = {
            "kind": pillar,
            "family_key": family_key,
            "dedup_fingerprint": fp,
            "mast_tags": mast_tags,
            "sample_summary": sample_summary,
            "target_paths": target_paths,
            "recurrence_wave": prior_rec + 1,
            "matched_open_item": (
                {
                    "kind": matched_open.get("kind", "item"),
                    "number": matched_open.get("number"),
                    "title": matched_open.get("title", ""),
                    "url": matched_open.get("url", ""),
                }
                if matched_open is not None
                else None
            ),
        }
        before_after_check: dict[str, Any] = {
            "before": f"Recurring unguarded friction in family '{family_key}' ({len(fam_signals)} signal(s)).",
            "after": (
                f"Preventive {pillar} deployed at {target_paths[0]} rejects violating pattern "
                "and passes conforming check."
            ),
            "verification_commands": [
                f"pytest {target_paths[-1]} -q",
                f"ruff check {' '.join(target_paths)}",
            ],
        }

        proposals.append(
            RsiNightlyProposalV1(
                schema_version=PROPOSAL_SCHEMA_VERSION,
                proposal_id=prop_id,
                family_key=family_key,
                title=f"[Nightly RSI] Prevent {family_key} ({pillar})",
                pillar_class=pillar,
                reason=reason,
                expiry_iso=expiry_iso,
                roi_score=roi,
                signal_count=len(fam_signals),
                receipt_refs=receipt_refs,
                before_after_check=before_after_check,
                target_paths=target_paths,
                synthesized_patch_spec=patch_spec,
                dedup_fingerprint=fp,
                status=status,
            )
        )

    proposals.sort(key=lambda p: (-p.roi_score, p.family_key))
    if max_proposals is not None and max_proposals >= 0:
        proposals = proposals[:max_proposals]

    receipts.append(
        {
            "stage": "diagnose_and_propose",
            "clustered_families": len(clusters),
            "emitted_proposals": len(proposals),
            "deduplicated_count": dedup_count,
            "skipped_malformed": skipped_malformed,
        }
    )
    return proposals, len(clusters), receipts
