"""Scar generation, glob disjointness enforcement, and triage cell for RSI proposals.

Pure Python 3.10+ standard library, zero external dependencies.
Extracted verbatim from scripts/rsi_propose.py.
"""
from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path
from typing import Any

from ._common import (
    MAST_CODES,
    MAX_SCAR_LINE_CHARS,
    _CATEGORY_META,
    _SCAR_SAFE_TARGET_CHARS,
    _facade_attr,
    _is_int,
    _short_text,
    _slugify,
    _stable_hash8,
    _utc_now_iso,
    graveyard_graph,
    load_sibling_module,
)


def _scar_json_line(scar: dict[str, Any]) -> str:
    return json.dumps(scar, ensure_ascii=False, separators=(",", ":"))


def _bounded_scar(scar: dict[str, Any], limit: int = _SCAR_SAFE_TARGET_CHARS) -> dict[str, Any]:
    """Ensure serialized JSONL scar line is strictly below MAX_SCAR_LINE_CHARS (800)."""
    out = dict(scar)
    out["owned_globs"] = list(out.get("owned_globs") or [])
    while len(_scar_json_line(out)) >= limit or len(json.dumps(out, ensure_ascii=False)) >= MAX_SCAR_LINE_CHARS:
        if len(out.get("antibody_advice") or "") > 40:
            out["antibody_advice"] = _short_text(out["antibody_advice"], max(30, len(out["antibody_advice"]) - 25))
        elif len(out["remediation"]) > 40:
            out["remediation"] = _short_text(out["remediation"], max(30, len(out["remediation"]) - 25))
        elif len(out["falsifying_receipt"]) > 40:
            out["falsifying_receipt"] = _short_text(out["falsifying_receipt"], max(30, len(out["falsifying_receipt"]) - 25))
        elif len(out.get("symptom_pattern") or "") > 30:
            out["symptom_pattern"] = _short_text(out["symptom_pattern"], max(20, len(out["symptom_pattern"]) - 20))
        elif len(out["title"]) > 30:
            out["title"] = _short_text(out["title"], max(20, len(out["title"]) - 20))
        elif len(out["owned_globs"]) > 1:
            out["owned_globs"].pop()
        else:
            out["title"] = _short_text(out["title"], 20)
            if "symptom_pattern" in out:
                out["symptom_pattern"] = _short_text(str(out["symptom_pattern"]), 20)
            out["falsifying_receipt"] = _short_text(out["falsifying_receipt"], 20)
            out["remediation"] = _short_text(out["remediation"], 20)
            if "antibody_advice" in out:
                out["antibody_advice"] = _short_text(str(out["antibody_advice"]), 20)
            break
    if len(_scar_json_line(out)) >= MAX_SCAR_LINE_CHARS:
        raise ValueError(f"Unable to bound scar line below {MAX_SCAR_LINE_CHARS} chars: {out.get('id')}")
    return out


def build_scars(
    findings: list[dict[str, Any]],
    *,
    generated_utc: str | None = None,
) -> list[dict[str, Any]]:
    """Convert classified findings into bounded (<800 char) bi-temporal graveyard scar entries."""
    now_iso = generated_utc or _utc_now_iso()
    scars: list[dict[str, Any]] = []
    for f in findings:
        sig = str(f.get("signature") or "finding")
        cat = str(f.get("category") or "STALL_OR_REPEATED_ERROR")
        mc = str(f.get("mast_code") or "FM-1.1")
        if mc not in MAST_CODES:
            mc = "FM-1.1"
        meta = _CATEGORY_META.get(cat, _CATEGORY_META["STALL_OR_REPEATED_ERROR"])
        receipts = list(f.get("receipts") or [])
        first_receipt = receipts[0] if receipts else f"mined:{sig}"
        scar_id = f"scar-{_slugify(sig, 24)}-{_stable_hash8(sig + '|' + mc)}"
        title_txt = _short_text(str(f.get("title") or sig), 100)
        remediation_txt = _short_text(str(meta["remediation"]), 160)
        scar = {
            "id": scar_id,
            "scar_id": scar_id,
            "title": title_txt,
            "symptom_pattern": title_txt,
            "mast_code": mc,
            "receipt_verified": bool(receipts),
            "falsifying_receipt": _short_text(first_receipt, 160),
            "valid_from": now_iso,
            "valid_to": None,
            "superseded_by": None,
            "antibody_state": "active",
            "owned_globs": list(meta["epic_globs"])[:2],
            "remediation": remediation_txt,
            "antibody_advice": remediation_txt,
            "frequency": int(f.get("frequency") or 1),
        }
        scars.append(_bounded_scar(scar))
    return scars


def normalize_glob(pattern: str) -> str:
    """Normalize a repo-relative glob pattern to POSIX separators without leading './'."""
    s = str(pattern or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = re.sub(r"/+", "/", s)
    return s.strip()


def _segment_matches(pat_seg: str, lit_seg: str) -> bool:
    return fnmatch.fnmatchcase(lit_seg, pat_seg)


def _has_magic(seg: str) -> bool:
    return any(ch in seg for ch in ("*", "?", "["))


def _segments_overlap(a_seg: str, b_seg: str) -> bool:
    if a_seg == b_seg:
        return True
    if not _has_magic(a_seg) and not _has_magic(b_seg):
        return False
    if _has_magic(a_seg) and not _has_magic(b_seg):
        return _segment_matches(a_seg, b_seg)
    if _has_magic(b_seg) and not _has_magic(a_seg):
        return _segment_matches(b_seg, a_seg)
    # Both contain wildcards: conservative prefix/suffix intersection check.
    if "*" in a_seg or "*" in b_seg:
        a_pre = re.split(r"[*?\[\]]", a_seg, maxsplit=1)[0]
        b_pre = re.split(r"[*?\[\]]", b_seg, maxsplit=1)[0]
        a_suf = re.split(r"[*?\[\]]", a_seg[::-1], maxsplit=1)[0][::-1]
        b_suf = re.split(r"[*?\[\]]", b_seg[::-1], maxsplit=1)[0][::-1]
        pre_ok = a_pre.startswith(b_pre) or b_pre.startswith(a_pre)
        suf_ok = a_suf.endswith(b_suf) or b_suf.endswith(a_suf)
        return pre_ok and suf_ok
    return True


def _glob_to_segs(pattern: str) -> list[str]:
    norm = normalize_glob(pattern)
    if not norm:
        return []
    if norm.endswith("/"):
        return [s for s in norm.rstrip("/").split("/") if s] + ["**"]
    return [s for s in norm.split("/") if s]


def globs_overlap(a: str, b: str) -> bool:
    """Return True if two normalized glob patterns can match any common file path."""
    sa = _glob_to_segs(a)
    sb = _glob_to_segs(b)
    if not sa or not sb:
        return False

    memo: dict[tuple[int, int], bool] = {}

    def _dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == len(sa) and j == len(sb):
            res = True
        elif i < len(sa) and sa[i] == "**":
            res = _dp(i + 1, j) or (j < len(sb) and _dp(i, j + 1))
        elif j < len(sb) and sb[j] == "**":
            res = _dp(i, j + 1) or (i < len(sa) and _dp(i + 1, j))
        elif i == len(sa) or j == len(sb):
            res = False
        else:
            res = _segments_overlap(sa[i], sb[j]) and _dp(i + 1, j + 1)
        memo[key] = res
        return res

    return _dp(0, 0)


def find_glob_overlaps(items: list[tuple[str, list[str]]]) -> list[dict[str, Any]]:
    """Find all pairwise glob overlaps across named items [(key, [glob, ...]), ...]."""
    overlaps: list[dict[str, Any]] = []
    for idx in range(len(items)):
        key_a, globs_a = items[idx]
        for jdx in range(idx + 1, len(items)):
            key_b, globs_b = items[jdx]
            for ga in globs_a:
                for gb in globs_b:
                    if globs_overlap(ga, gb):
                        overlaps.append({
                            "item_a": key_a,
                            "glob_a": normalize_glob(ga),
                            "item_b": key_b,
                            "glob_b": normalize_glob(gb),
                        })
    return overlaps


def _claim_unique_glob(
    candidate: str,
    claimed: list[str],
    fallback_prefix: str,
    slug: str,
) -> str:
    norm = normalize_glob(candidate)
    if norm and not any(globs_overlap(norm, c) for c in claimed):
        claimed.append(norm)
        return norm
    base_slug = _slugify(slug, 28)
    for idx in range(1, 500):
        suffix = f"_{idx}" if idx > 1 else ""
        alt = normalize_glob(f"{fallback_prefix}/{base_slug}{suffix}.md")
        if not any(globs_overlap(alt, c) for c in claimed):
            claimed.append(alt)
            return alt
    raise RuntimeError(f"Unable to allocate disjoint glob for {slug!r}")


def enforce_disjoint_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Deterministically enforce 0% glob overlap across all epics and all sub-issues."""
    epics = list(plan.get("epics") or [])
    epic_claimed: list[str] = []
    sub_claimed: list[str] = []

    for ep in epics:
        ep_key = str(ep.get("key") or "epic")
        raw_ep_globs = [normalize_glob(g) for g in (ep.get("owned_globs") or []) if normalize_glob(g)]
        unique_ep_globs: list[str] = []
        for g in raw_ep_globs:
            if not any(globs_overlap(g, c) for c in epic_claimed):
                epic_claimed.append(g)
                unique_ep_globs.append(g)
        if not unique_ep_globs:
            unique_ep_globs.append(
                _claim_unique_glob("", epic_claimed, "docs/rsi_epics", ep_key)
            )
        ep["owned_globs"] = unique_ep_globs

        for sub in ep.get("sub_issues") or []:
            sub_key = str(sub.get("key") or "sub")
            raw_sub_globs = [normalize_glob(g) for g in (sub.get("owned_globs") or []) if normalize_glob(g)]
            unique_sub_globs: list[str] = []
            for g in raw_sub_globs:
                if not any(globs_overlap(g, c) for c in sub_claimed):
                    sub_claimed.append(g)
                    unique_sub_globs.append(g)
            if not unique_sub_globs:
                unique_sub_globs.append(
                    _claim_unique_glob("", sub_claimed, "docs/rsi_tasks", sub_key)
                )
            sub["owned_globs"] = unique_sub_globs

    epic_overlaps = find_glob_overlaps([(str(ep.get("key")), list(ep.get("owned_globs") or [])) for ep in epics])
    sub_items = [
        (str(sub.get("key")), list(sub.get("owned_globs") or []))
        for ep in epics
        for sub in (ep.get("sub_issues") or [])
    ]
    sub_overlaps = find_glob_overlaps(sub_items)
    if epic_overlaps or sub_overlaps:
        raise ValueError(
            f"Disjointness invariant violated: epic_overlaps={len(epic_overlaps)} sub_overlaps={len(sub_overlaps)}"
        )

    plan["disjointness_verified"] = True
    return plan


_PRIORITY_WEIGHT: dict[str, float] = {"P0": 3.0, "P1": 2.0, "P2": 1.0}


def triage_scars(
    scars: list[dict[str, Any]],
    *,
    ledger_path: str | Path | None = None,
    live: bool = False,
    transport: Any = None,
    outcomes: dict[str, bool | int | float] | None = None,
) -> list[dict[str, Any]]:
    """Deterministically deduplicate, ROI-rank, and optionally Jev-triage RSI scars.

    Defaults to dry-run (zero network). When ``outcomes`` maps a scar signature
    or ``id`` to a ground-truth outcome, logs Brier calibration entries to
    ``.ops/routing_ledger.jsonl`` (or ``ledger_path``) via ``jev_gates``.
    """
    _ = _facade_attr("graveyard_graph", graveyard_graph)
    deduped: dict[str, dict[str, Any]] = {}
    for raw in scars:
        if not isinstance(raw, dict):
            continue
        sig = str(raw.get("signature") or raw.get("id") or raw.get("title") or "").strip()
        if not sig:
            continue
        norm_key = _slugify(sig, max_len=64)
        freq = int(raw.get("frequency") or 1) if _is_int(raw.get("frequency")) else 1
        sev = str(raw.get("severity") or raw.get("priority") or "P1").upper()
        if norm_key not in deduped:
            entry = dict(raw)
            entry["dedup_key"] = norm_key
            entry["frequency"] = max(1, freq)
            entry["severity"] = sev if sev in _PRIORITY_WEIGHT else "P1"
            deduped[norm_key] = entry
        else:
            existing = deduped[norm_key]
            existing["frequency"] = int(existing["frequency"]) + max(1, freq)
            if _PRIORITY_WEIGHT.get(sev, 0.0) > _PRIORITY_WEIGHT.get(existing["severity"], 0.0):
                existing["severity"] = sev

    ranked: list[dict[str, Any]] = []
    for entry in deduped.values():
        freq = int(entry["frequency"])
        sev_w = _PRIORITY_WEIGHT.get(entry["severity"], 1.0)
        roi_score = round(freq * sev_w, 4)
        entry["roi_score"] = roi_score
        pred_prob = min(0.95, round(0.4 + 0.1 * roi_score, 4))
        entry["predicted_actionable_prob"] = pred_prob
        entry["jev_invoked"] = False
        entry["jev_status"] = "unavailable"
        entry["fallback_reason"] = "dry_run" if not live and transport is None else None
        ranked.append(entry)

    ranked.sort(key=lambda s: (-float(s["roi_score"]), -int(s["frequency"]), s["dedup_key"]))

    if (live or transport is not None) and ranked:
        try:
            jev_adapter = load_sibling_module("jev_adapter")

            res = jev_adapter.shadow_judge(
                {"task": "rsi_scar_triage", "scar_count": len(ranked), "top_scars": [s["dedup_key"] for s in ranked[:10]]},
                kind="recommend",
                live=live,
                transport=transport,
            )
            for entry in ranked:
                entry["jev_invoked"] = bool(res.get("jev_invoked", False))
                entry["jev_status"] = str(res.get("jev_status", "unavailable"))
                entry["fallback_reason"] = res.get("fallback_reason")
        except Exception as exc:
            for entry in ranked:
                entry["jev_invoked"] = False
                entry["jev_status"] = "unavailable"
                entry["fallback_reason"] = f"jev_adapter error: {exc}"

    if outcomes:
        try:
            jev_gates = load_sibling_module("jev_gates")

            for entry in ranked:
                key = entry["dedup_key"]
                raw_id = str(entry.get("id") or "")
                raw_sig = str(entry.get("signature") or "")
                if key in outcomes:
                    y = outcomes[key]
                elif raw_id in outcomes:
                    y = outcomes[raw_id]
                elif raw_sig in outcomes:
                    y = outcomes[raw_sig]
                else:
                    continue
                jev_gates.log_brier_calibration(
                    ledger_path,
                    gate="rsi_scar_triage",
                    question_id=key,
                    predicted_prob=float(entry["predicted_actionable_prob"]),
                    outcome=y,
                )
        except Exception:
            pass

    return ranked


__all__ = [
    "_PRIORITY_WEIGHT", "_bounded_scar", "_claim_unique_glob", "_glob_to_segs",
    "_has_magic", "_scar_json_line", "_segment_matches", "_segments_overlap",
    "build_scars", "enforce_disjoint_plan", "find_glob_overlaps",
    "globs_overlap", "normalize_glob", "triage_scars",
]
