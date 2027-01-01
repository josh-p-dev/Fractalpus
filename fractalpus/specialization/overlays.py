"""Project-agnostic domain discovery and auto-overlay resolution.

Extracted from ``fractalpus.specialization_selector`` and integrated with
``fractalpus.specialization.domain_synthesis`` so downstream polyglot repos
synthesize stack-grounded, firewall-checked, schema-canonical overlays.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_text
from fractalpus.overlay_pruner import (
    OverlayPruneReport,
    is_overlay_stale,
    prune_overlay_store,
    prune_stale_overlays,
)
from fractalpus.topology_ledger import canonical_json_sha256

from ._helpers import (
    _as_float,
    _as_int,
    _as_str_tuple,
    _clamp,
    _clamp_rationale,
    _sha256_text,
    _tokenize,
)
from ._storage import _locked_append_jsonl
from .archetypes import BUILTIN_SPECIALIST_ARCHETYPES
from .constants import (
    _HARD_MAX_OVERLAY_CHARS,
    _MIN_OVERLAY_CHARS,
    DEFAULT_STORE_DIR,
)
from .domain_synthesis import (
    PolyglotStackSignal,
    normalize_core_role,
    probe_repo_stack,
    synthesize_domain_instructions,
)
from .firewall import (
    _FW_SAFETY_TEXT_TOKENS,
    _FW_TIER_ESCALATION_RE,
    _check_overlay_boundary_firewall,
    _fw_normalize_text,
)
from .models import (
    RoleOutcomeEventV1,
    RoleScorecardV1,
    SpecialistArchetypeV1,
)
from .policy import load_banned_models_from_config
from .specialist_memory import (
    evaluate_promotion_eligibility,
    evaluate_regression_demotion,
    record_lifecycle_receipt,
)
from .store import SpecializationStore

__all__ = [
    "MAX_JSONL_ROW_BYTES",
    "_DOMAIN_TOKEN_RE",
    "_EXTENSION_RE",
    "_GENERIC_STOPWORDS",
    "AutoOverlayResolutionV1",
    "OverlayPruneReport",
    "_build_synthesized_instructions",
    "_compute_overlay_match_confidence",
    "_extract_failure_modes",
    "_extract_top_dir_segment",
    "_is_expired_utc",
    "_overlay_outcome_stats",
    "_parse_iso_utc",
    "_sanitize_domain_token",
    "discover_repo_domains",
    "is_overlay_stale",
    "prune_overlay_store",
    "prune_stale_overlays",
    "quarantine_and_load_jsonl",
    "resolve_auto_overlay",
    "sanitize_jsonl_file",
]

MAX_JSONL_ROW_BYTES = 4096


def sanitize_jsonl_file(
    path: Path | str,
    *,
    max_row_bytes: int = MAX_JSONL_ROW_BYTES,
) -> dict[str, Any]:
    """Read a JSONL file BOM-safely, quarantine oversized/corrupt rows, and preserve valid rows.

    Oversized (> ``max_row_bytes`` UTF-8 bytes) or unparseable/non-object lines are
    atomically moved to ``<stem>.quarantine.jsonl`` via ``fractalpus.fs_atomic``.
    """
    target = Path(path)
    if not target.is_file():
        return {
            "path": str(target),
            "valid_rows": [],
            "quarantined_count": 0,
            "quarantine_path": "",
            "bom_stripped": False,
        }

    raw_bytes = target.read_bytes()
    bom_stripped = raw_bytes.startswith(b"\xef\xbb\xbf")
    text = raw_bytes.decode("utf-8-sig", errors="replace")

    valid_rows: list[dict[str, Any]] = []
    valid_lines: list[str] = []
    bad_lines: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if len(line.encode("utf-8")) > max_row_bytes:
            bad_lines.append(line)
            continue
        try:
            parsed = json.loads(line)
        except (ValueError, TypeError):
            bad_lines.append(line)
            continue
        if not isinstance(parsed, dict):
            bad_lines.append(line)
            continue
        valid_rows.append(parsed)
        valid_lines.append(line)

    quarantine_path_str = ""
    if bad_lines:
        q_path = target.with_name(f"{target.stem}.quarantine.jsonl")
        existing_q = ""
        if q_path.is_file():
            existing_q = q_path.read_text(encoding="utf-8-sig", errors="replace")
            if existing_q and not existing_q.endswith("\n"):
                existing_q += "\n"
        q_payload = existing_q + "".join(f"{b}\n" for b in bad_lines)
        atomic_write_text(q_path, q_payload, encoding="utf-8")
        quarantine_path_str = str(q_path)

    if bad_lines or bom_stripped:
        clean_payload = "".join(f"{v}\n" for v in valid_lines)
        atomic_write_text(target, clean_payload, encoding="utf-8")

    return {
        "path": str(target),
        "valid_rows": valid_rows,
        "quarantined_count": len(bad_lines),
        "quarantine_path": quarantine_path_str,
        "bom_stripped": bom_stripped,
    }


def quarantine_and_load_jsonl(
    path: Path | str,
    *,
    max_row_bytes: int = MAX_JSONL_ROW_BYTES,
) -> list[dict[str, Any]]:
    """Sanitize *path* (BOM-safe, 4096-byte ceiling, atomic quarantine) and return valid rows."""
    return list(sanitize_jsonl_file(path, max_row_bytes=max_row_bytes)["valid_rows"])


_GENERIC_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "over",
        "under",
        "about",
        "after",
        "before",
        "when",
        "where",
        "which",
        "while",
        "will",
        "would",
        "should",
        "could",
        "have",
        "has",
        "had",
        "been",
        "being",
        "are",
        "was",
        "were",
        "not",
        "but",
        "all",
        "any",
        "can",
        "may",
        "use",
        "using",
        "used",
        "add",
        "fix",
        "make",
        "new",
        "old",
        "run",
        "get",
        "set",
        "put",
        "let",
        "via",
        "per",
        "end",
        "out",
        "off",
        "one",
        "two",
        "build",
        "create",
        "update",
        "change",
        "implement",
        "module",
        "script",
        "file",
        "files",
        "code",
        "task",
        "feature",
        "support",
        "logic",
        "helper",
        "helpers",
        "utils",
        "util",
        "common",
        "shared",
        "core",
        "base",
        "main",
        "index",
        "data",
        "item",
        "items",
        "value",
        "values",
        "result",
        "results",
        "output",
        "input",
        "config",
        "options",
        "params",
        "args",
        "work",
        "step",
        "steps",
        "test",
        "tests",
        "testing",
        "spec",
        "check",
        "checks",
        "verify",
        "ensure",
        "handle",
        "process",
        "return",
        "write",
        "read",
        "load",
        "save",
        "call",
        "keep",
        "only",
        "each",
        "more",
        "most",
        "some",
        "such",
        "than",
        "then",
        "them",
        "they",
        "their",
        "there",
        "here",
        "also",
        "must",
        "need",
        "needs",
        "want",
        "like",
        "just",
        "well",
        "both",
        "same",
        "src",
        "lib",
        "pkg",
        "app",
        "apps",
        "internal",
        "source",
        "scripts",
    }
)

_EXTENSION_RE = re.compile(r"(?<![a-zA-Z0-9])\.[a-zA-Z][a-zA-Z0-9]{1,7}(?![a-zA-Z0-9])")
_DOMAIN_TOKEN_RE = re.compile(r"[a-z][a-z0-9_+-]{2,31}")

_DEFAULT_NON_APPLICABILITY_BOUNDS: tuple[str, ...] = (
    "unrelated_domains",
    "out_of_scope_paths",
)


def _sanitize_domain_token(raw: str, *, banned_tokens: Sequence[str] = ()) -> str:
    """Sanitize an arbitrary token so it can never trip boundary firewall checks."""
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return ""
    cleaned = cleaned.replace("..", "-").replace("\\", "-").replace("/", "-").replace("*", "")
    cleaned = re.sub(r"[^a-z0-9._-]", "-", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip(".-_")
    if not cleaned or len(cleaned) < 2:
        return ""
    if cleaned in ("l4", "hooks", "hook"):
        return ""
    if _FW_TIER_ESCALATION_RE.search(cleaned):
        return ""
    norm = _fw_normalize_text(cleaned)
    for tok in _FW_SAFETY_TEXT_TOKENS:
        if tok in cleaned or _fw_normalize_text(tok) in norm:
            return ""
    for banned in banned_tokens:
        if not banned:
            continue
        if re.search(rf"(?<![a-z0-9]){re.escape(banned)}(?![a-z0-9])", cleaned):
            return ""
    return cleaned[:40]


def _extract_top_dir_segment(glob_pattern: str) -> str:
    norm = str(glob_pattern or "").strip().replace("\\", "/")
    if not norm:
        return ""
    parts = [p for p in norm.split("/") if p and p not in (".", "..") and "*" not in p]
    if not parts:
        return ""
    for part in parts:
        low = part.lower()
        if "." in low and part == parts[-1] and len(parts) > 1:
            break
        if low in _GENERIC_STOPWORDS:
            continue
        return low
    first = parts[0].lower()
    if "." in first:
        stem = first.rsplit(".", 1)[0]
        return stem if stem and stem not in _GENERIC_STOPWORDS else ""
    return first if first not in _GENERIC_STOPWORDS else ""


def _extract_failure_modes(outcomes: Sequence[Any]) -> list[str]:
    counts: dict[str, int] = {}
    for item in outcomes:
        if isinstance(item, RoleOutcomeEventV1):
            is_fail = (not item.verified_pass) or item.rework_cycles > 0.0
            if is_fail:
                fam = _sanitize_domain_token(item.task_family)
                if fam:
                    counts[fam] = counts.get(fam, 0) + 1
        elif isinstance(item, Mapping):
            failed = (
                item.get("verified_pass") is False
                or item.get("passed") is False
                or _as_float(item.get("rework_cycles"), 0.0) > 0.0
            )
            if not failed and not item.get("failure_mode") and not item.get("error"):
                continue
            for key in ("failure_mode", "error_type", "reason", "task_family"):
                raw_val = item.get(key)
                if isinstance(raw_val, str) and raw_val.strip():
                    tok = _sanitize_domain_token(raw_val)
                    if tok and tok not in _GENERIC_STOPWORDS:
                        counts[tok] = counts.get(tok, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [k for k, _ in ranked[:6]]


def discover_repo_domains(
    task_title: str,
    brief_text: str,
    owned_globs: Sequence[str] = (),
    repo_stack: Sequence[str] = (),
    outcomes: Sequence[Any] = (),
    *,
    repo_root: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Discover salient, project-agnostic domain clusters from task/repo signals.

    When ``repo_root`` is provided, probes the repository with
    ``domain_synthesis.probe_repo_stack(repo_root)`` so polyglot repos
    (Rust, FFmpeg, React/TS, Go, C++, SQL, etc.) synthesize real
    stack-grounded domains automatically.
    """
    banned_tokens = tuple(load_banned_models_from_config(is_child=True)["banned_substrings"])
    title_str = str(task_title or "")
    brief_str = str(brief_text or "")
    globs_list = [str(g).strip() for g in (owned_globs or ()) if str(g).strip()]
    stack_list = [
        _sanitize_domain_token(s, banned_tokens=banned_tokens)
        for s in (repo_stack or ())
        if str(s).strip()
    ]
    stack_signals = list(dict.fromkeys(s for s in stack_list if s))

    probed_signals: list[PolyglotStackSignal] = []
    if repo_root is not None:
        try:
            probed_signals = probe_repo_stack(repo_root)
        except OSError:
            probed_signals = []
        for sig in probed_signals:
            sig_tok = _sanitize_domain_token(sig.domain, banned_tokens=banned_tokens)
            if sig_tok and sig_tok not in stack_signals:
                stack_signals.append(sig_tok)

    # Extract file extensions from title, brief, and globs
    ext_counts: dict[str, int] = {}
    for src, weight in ((title_str, 2), (brief_str, 1), (" ".join(globs_list), 2)):
        for match in _EXTENSION_RE.findall(src):
            ext = match.lower()
            if len(ext) < 2 or ext in (".md", ".txt"):
                continue
            ext_counts[ext] = ext_counts.get(ext, 0) + weight

    # Extract salient tokens with weights
    token_scores: dict[str, float] = {}
    for src, weight in ((title_str, 2.0), (brief_str, 1.0)):
        for raw_tok in _DOMAIN_TOKEN_RE.findall(src.lower()):
            if raw_tok in _GENERIC_STOPWORDS or len(raw_tok) < 3:
                continue
            if raw_tok.isdigit():
                continue
            tok = _sanitize_domain_token(raw_tok, banned_tokens=banned_tokens)
            if not tok or tok in _GENERIC_STOPWORDS:
                continue
            token_scores[tok] = token_scores.get(tok, 0.0) + weight

    for sig in stack_signals:
        token_scores[sig] = token_scores.get(sig, 0.0) + 1.5

    # Group globs by top directory segment
    dir_globs: dict[str, list[str]] = {}
    for g in globs_list:
        seg = _sanitize_domain_token(
            _extract_top_dir_segment(g), banned_tokens=banned_tokens
        )
        if not seg:
            seg = "general"
        dir_globs.setdefault(seg, []).append(g)

    failure_modes = _extract_failure_modes(outcomes)
    all_exts = [k for k, _ in sorted(ext_counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    top_tokens = [
        k for k, _ in sorted(token_scores.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    domains: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    # Build directory-anchored domains when globs provide clear facets
    for seg, seg_globs in sorted(dir_globs.items()):
        if seg == "general" and len(dir_globs) > 1:
            continue
        seg_exts: list[str] = []
        for g in seg_globs:
            for ext_m in _EXTENSION_RE.findall(g):
                ext_l = ext_m.lower()
                if ext_l not in seg_exts:
                    seg_exts.append(ext_l)
        seg_toks: list[str] = []
        if seg != "general":
            seg_toks.append(seg)
        for g in seg_globs:
            stem = Path(g.replace("\\", "/")).stem.lower()
            for part in re.split(r"[^a-z0-9]+", stem):
                sp = _sanitize_domain_token(part, banned_tokens=banned_tokens)
                if sp and sp not in _GENERIC_STOPWORDS and len(sp) >= 3 and sp not in seg_toks:
                    seg_toks.append(sp)
        for t in top_tokens:
            if t not in seg_toks and (t in seg or any(t in g.lower() for g in seg_globs)):
                seg_toks.append(t)
        if len(seg_toks) < 3:
            for t in top_tokens:
                if t not in seg_toks:
                    seg_toks.append(t)
                if len(seg_toks) >= 5:
                    break

        dom_id = _sanitize_domain_token(seg, banned_tokens=banned_tokens) or "domain"
        if dom_id in seen_ids:
            continue
        seen_ids.add(dom_id)
        score = min(
            1.0,
            round(
                0.20 * min(len(seg_globs), 2)
                + 0.12 * min(len(seg_toks), 4)
                + 0.15 * min(len(seg_exts), 2)
                + 0.08 * min(len(stack_signals), 2)
                + 0.05 * min(len(failure_modes), 2),
                4,
            ),
        )
        domains.append(
            {
                "domain_id": dom_id,
                "label": dom_id.replace("-", " ").replace("_", " ").title(),
                "tokens": seg_toks[:8],
                "extensions": sorted(set(seg_exts or all_exts[:3])),
                "globs": list(seg_globs),
                "stack_signals": list(stack_signals),
                "failure_modes": list(failure_modes),
                "score": score,
            }
        )

    # Incorporate polyglot probed stack signals as stack-grounded domains
    for sig in probed_signals:
        dom_id = _sanitize_domain_token(sig.domain, banned_tokens=banned_tokens)
        if not dom_id or dom_id in seen_ids:
            continue
        seen_ids.add(dom_id)
        sig_tokens = [
            _sanitize_domain_token(k, banned_tokens=banned_tokens)
            for k in sig.keywords
        ]
        sig_tokens = [t for t in sig_tokens if t and t not in _GENERIC_STOPWORDS][:8]
        sig_exts = sorted(
            {
                Path(ev).suffix.lower()
                for ev in sig.evidence_files
                if Path(ev).suffix.lower() and Path(ev).suffix.lower() not in (".md", ".txt")
            }
        )
        domains.append(
            {
                "domain_id": dom_id,
                "label": sig.label,
                "tokens": sig_tokens,
                "extensions": sig_exts,
                "globs": [],
                "stack_signals": list(stack_signals),
                "failure_modes": list(failure_modes),
                "evidence_files": list(sig.evidence_files),
                "verification_invariants": list(sig.verification_invariants),
                "score": round(_clamp(float(sig.confidence), 0.0, 1.0), 4),
            }
        )

    # Also emit a primary synthesized domain from title/brief/extensions if none or weak
    if (not domains or (len(domains) == 1 and domains[0]["domain_id"] == "general")) and (
        top_tokens or all_exts or stack_signals
    ):
        anchor_toks = top_tokens[:2] or [e.lstrip(".") for e in all_exts[:2]] or stack_signals[:1]
        raw_id = "_".join(t for t in anchor_toks if t)
        dom_id = _sanitize_domain_token(raw_id, banned_tokens=banned_tokens) or "novel_domain"
        if dom_id not in seen_ids:
            seen_ids.add(dom_id)
            score = min(
                1.0,
                round(
                    0.16 * min(len(top_tokens), 4)
                    + 0.18 * min(len(all_exts), 2)
                    + 0.12 * min(len(stack_signals), 2)
                    + 0.08 * min(len(failure_modes), 2),
                    4,
                ),
            )
            domains.append(
                {
                    "domain_id": dom_id,
                    "label": dom_id.replace("_", " ").replace("-", " ").title(),
                    "tokens": top_tokens[:8],
                    "extensions": all_exts[:6],
                    "globs": list(globs_list),
                    "stack_signals": list(stack_signals),
                    "failure_modes": list(failure_modes),
                    "score": score,
                }
            )

    # If multiple distinct top extensions/tokens exist without dir diversity, add a secondary facet
    if len(domains) == 1 and len(all_exts) >= 2:
        primary_exts = set(domains[0]["extensions"][:1])
        extra_exts = [e for e in all_exts if e not in primary_exts]
        if extra_exts:
            sec_id = _sanitize_domain_token(
                f"{extra_exts[0].lstrip('.')}_facet", banned_tokens=banned_tokens
            )
            if sec_id and sec_id not in seen_ids:
                seen_ids.add(sec_id)
                domains.append(
                    {
                        "domain_id": sec_id,
                        "label": sec_id.replace("_", " ").title(),
                        "tokens": [t for t in top_tokens[:6] if t not in domains[0]["tokens"][:2]][:6]
                        or top_tokens[:4],
                        "extensions": extra_exts[:4],
                        "globs": [],
                        "stack_signals": list(stack_signals),
                        "failure_modes": list(failure_modes),
                        "score": max(0.35, round(domains[0]["score"] * 0.85, 4)),
                    }
                )

    domains.sort(key=lambda d: (-float(d["score"]), str(d["domain_id"])))
    return domains


def _parse_iso_utc(value: str) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_expired_utc(expiry_utc: str, now_dt: datetime | None = None) -> bool:
    exp = _parse_iso_utc(expiry_utc)
    if exp is None:
        return False
    ref = now_dt or datetime.now(timezone.utc)
    return ref > exp


def _build_synthesized_instructions(
    domain: Mapping[str, Any],
    *,
    base_role: str = "builder",
    max_chars: int = 800,
    banned_tokens: Sequence[str] = (),
) -> str:
    limit = max(_MIN_OVERLAY_CHARS, min(int(max_chars), _HARD_MAX_OVERLAY_CHARS))
    raw_dom_id = str(domain.get("domain_id") or domain.get("label") or "domain")
    safe_dom_id = (
        _sanitize_domain_token(raw_dom_id.replace(" ", "_"), banned_tokens=banned_tokens)
        or "domain"
    )
    fails = [
        _sanitize_domain_token(f, banned_tokens=banned_tokens)
        for f in (domain.get("failure_modes") or ())
    ]
    fails = [f for f in fails if f][:4]

    ev_files = tuple(str(e).strip() for e in (domain.get("evidence_files") or ()) if str(e).strip())
    invariants = tuple(
        str(i).strip() for i in (domain.get("verification_invariants") or ()) if str(i).strip()
    )
    signals: list[PolyglotStackSignal] = []
    if ev_files or invariants:
        keywords = tuple(
            _sanitize_domain_token(t, banned_tokens=banned_tokens)
            for t in (domain.get("tokens") or ())
            if _sanitize_domain_token(t, banned_tokens=banned_tokens)
        )
        signals.append(
            PolyglotStackSignal(
                domain=safe_dom_id,
                label=str(domain.get("label") or safe_dom_id),
                evidence_files=ev_files,
                keywords=keywords,
                verification_invariants=invariants,
                confidence=_clamp(_as_float(domain.get("score"), 0.5), 0.0, 1.0),
            )
        )

    return synthesize_domain_instructions(
        safe_dom_id,
        normalize_core_role(base_role),
        signals=signals,
        failure_modes=fails,
        max_chars=limit,
    )


def _compute_overlay_match_confidence(
    task_tokens: set[str],
    task_exts: set[str],
    task_stack: set[str],
    *,
    keywords: Sequence[str],
    glob_patterns: Sequence[str],
    stack_signals: Sequence[str],
    task_families: Sequence[str],
    non_applicability_bounds: Sequence[str] = (),
    combined_lower: str = "",
) -> float:
    for bound in non_applicability_bounds:
        b = str(bound).strip().lower()
        if b and b in combined_lower:
            return 0.0

    kw_set = {str(k).strip().lower() for k in keywords if str(k).strip()}
    fam_set = {str(f).strip().lower() for f in task_families if str(f).strip()}
    st_set = {str(s).strip().lower() for s in stack_signals if str(s).strip()}
    gp_set = {str(g).strip().lower() for g in glob_patterns if str(g).strip()}

    kw_hits = sum(1 for kw in kw_set if kw in task_tokens or (len(kw) >= 4 and kw in combined_lower))
    fam_hits = sum(1 for f in fam_set if f in task_tokens or (len(f) >= 4 and f in combined_lower))
    st_hits = len(st_set & task_stack) + sum(1 for s in (st_set - task_stack) if s in task_tokens)
    gp_hits = sum(
        1
        for g in gp_set
        if g in task_exts
        or g in combined_lower
        or g.lstrip(".") in task_tokens
    )

    kw_score = min(1.0, kw_hits / 2.5) if kw_set else 0.0
    fam_score = min(1.0, fam_hits / 1.0) if fam_set else 0.0
    st_score = min(1.0, st_hits / 1.5) if st_set else 0.0
    gp_score = min(1.0, gp_hits / 1.0) if gp_set else 0.0

    raw = 0.50 * kw_score + 0.20 * fam_score + 0.15 * st_score + 0.15 * gp_score
    return _clamp(round(raw, 4), 0.0, 1.0)


@dataclass(frozen=True)
class AutoOverlayResolutionV1:
    """Immutable resolution receipt for project-agnostic auto-overlay selection."""

    overlay_id: str
    source: str
    base_role: str
    archetype_id: str
    domain_signature: str
    state: str
    instructions: str
    instructions_sha256: str
    firewall_allowed: bool
    firewall_receipt_sha256: str
    confidence: float
    scorecard_backed: bool
    overlays_jsonl_path: str
    auto_promoted_ids: tuple[str, ...] = ()
    auto_retired_ids: tuple[str, ...] = ()
    persisted: bool = False
    rationale: str = ""
    resolved_utc: str = ""

    def __post_init__(self) -> None:
        if not self.instructions_sha256 and self.instructions:
            object.__setattr__(self, "instructions_sha256", _sha256_text(self.instructions))
        object.__setattr__(self, "rationale", _clamp_rationale(self.rationale))

    def to_dict(self) -> dict[str, Any]:
        return {
            "overlay_id": self.overlay_id,
            "source": self.source,
            "base_role": self.base_role,
            "base_role_affinity": self.base_role,
            "archetype_id": self.archetype_id,
            "domain_signature": self.domain_signature,
            "state": self.state,
            "instructions": self.instructions,
            "instructions_sha256": self.instructions_sha256,
            "firewall_allowed": bool(self.firewall_allowed),
            "firewall_receipt_sha256": self.firewall_receipt_sha256,
            "boundary_firewall_receipt_sha256": self.firewall_receipt_sha256,
            "confidence": float(self.confidence),
            "scorecard_backed": bool(self.scorecard_backed),
            "overlays_jsonl_path": self.overlays_jsonl_path,
            "auto_promoted_ids": list(self.auto_promoted_ids),
            "auto_retired_ids": list(self.auto_retired_ids),
            "persisted": bool(self.persisted),
            "rationale": self.rationale,
            "resolved_utc": self.resolved_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AutoOverlayResolutionV1:
        instructions = str(data.get("instructions", ""))
        raw_role = str(data.get("base_role_affinity") or data.get("base_role") or "builder")
        fw_sha = str(
            data.get("boundary_firewall_receipt_sha256")
            or data.get("firewall_receipt_sha256")
            or ""
        )
        return cls(
            overlay_id=str(data.get("overlay_id", "")),
            source=str(data.get("source", "abstained_generalist")),
            base_role=normalize_core_role(raw_role),
            archetype_id=str(data.get("archetype_id", "")),
            domain_signature=str(data.get("domain_signature", "")),
            state=str(data.get("state", "")),
            instructions=instructions,
            instructions_sha256=str(data.get("instructions_sha256", ""))
            or (_sha256_text(instructions) if instructions else ""),
            firewall_allowed=bool(data.get("firewall_allowed", True)),
            firewall_receipt_sha256=fw_sha,
            confidence=_clamp(_as_float(data.get("confidence"), 0.0), 0.0, 1.0),
            scorecard_backed=bool(data.get("scorecard_backed", False)),
            overlays_jsonl_path=str(data.get("overlays_jsonl_path", "")),
            auto_promoted_ids=_as_str_tuple(data.get("auto_promoted_ids")),
            auto_retired_ids=_as_str_tuple(data.get("auto_retired_ids")),
            persisted=bool(data.get("persisted", False)),
            rationale=_clamp_rationale(str(data.get("rationale", ""))),
            resolved_utc=str(data.get("resolved_utc", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


def _overlay_outcome_stats(
    overlay_id: str,
    outcomes: Sequence[RoleOutcomeEventV1],
    scorecards: Mapping[tuple[str, ...], RoleScorecardV1],
) -> tuple[int, float]:
    matching = [
        e for e in outcomes if overlay_id in e.overlay_ids or getattr(e, "overlay_id", "") == overlay_id
    ]
    if matching:
        n = len(matching)
        rate = sum(1 for e in matching if e.verified_pass) / n
        return (n, rate)
    best_n = 0
    best_rate = 0.0
    for key, sc in scorecards.items():
        if not isinstance(key, tuple) or len(key) < 3:
            continue
        role_id = key[0]
        sc_overlay_id = key[5] if len(key) >= 6 else getattr(sc, "overlay_id", "")
        if (role_id == overlay_id or sc_overlay_id == overlay_id) and sc.n_attempts > best_n:
            best_n = sc.n_attempts
            best_rate = (sc.n_verified / sc.n_attempts) if sc.n_attempts > 0 else 0.0
    return (best_n, best_rate)


def _read_overlay_task_families(rec: Mapping[str, Any]) -> tuple[str, ...]:
    """Read task families from both canonical and legacy overlay record keys."""
    return _as_str_tuple(
        rec.get("applicability_task_families") or rec.get("task_families")
    )


def _read_overlay_base_role(rec: Mapping[str, Any]) -> str:
    """Read and normalize base role from both canonical and legacy keys."""
    raw = str(rec.get("base_role_affinity") or rec.get("base_role") or "builder")
    return normalize_core_role(raw)


def _read_overlay_firewall_sha(rec: Mapping[str, Any]) -> str:
    """Read firewall receipt sha256 from both canonical and legacy keys."""
    return str(
        rec.get("boundary_firewall_receipt_sha256")
        or rec.get("firewall_receipt_sha256")
        or ""
    )


def resolve_auto_overlay(
    task_title: str,
    brief_text: str,
    owned_globs: Sequence[str] = (),
    repo_stack: Sequence[str] = (),
    store_dir: Path | str = DEFAULT_STORE_DIR,
    *,
    base_role: str = "builder",
    min_confidence: float = 0.45,
    max_chars: int = 800,
    auto_synthesize: bool = True,
    persist: bool = True,
    promote_min_attempts: int = 3,
    promote_min_pass_rate: float = 0.75,
    retire_max_pass_rate: float = 0.40,
    firewall: Any = None,
    negative_ledger_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> AutoOverlayResolutionV1:
    """Resolve the best DRY overlay from active emergent overlays, built-ins, or synthesis."""
    role = normalize_core_role(str(base_role or "builder"))

    store = SpecializationStore(store_dir)
    neg_path = (
        Path(negative_ledger_path)
        if negative_ledger_path is not None
        else store.negative_ledger_path
    )
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    default_expiry_iso = (now_dt + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")

    sanitize_jsonl_file(store.overlays_path, max_row_bytes=MAX_JSONL_ROW_BYTES)
    sanitize_jsonl_file(store.squads_path, max_row_bytes=MAX_JSONL_ROW_BYTES)
    overlays = store.load_overlays_jsonl()
    outcomes = store.load_outcomes()
    scorecards = store.load_scorecards()

    auto_promoted: list[str] = []
    auto_retired: list[str] = []
    overlays_dirty = False
    retired_records: list[dict[str, Any]] = []

    for rec in overlays:
        ov_id = str(rec.get("overlay_id") or "").strip()
        if not ov_id:
            continue
        state = str(rec.get("state") or "ACTIVE").strip().upper()
        if state == "RETIRED":
            continue
        n_att, pass_rate = _overlay_outcome_stats(ov_id, outcomes, scorecards)
        expiry_utc = str(rec.get("expiry_utc") or "")
        if _is_expired_utc(expiry_utc, now_dt):
            rec["state"] = "RETIRED"
            rec["updated_utc"] = now_iso
            rec["retirement_reason"] = "expired"
            auto_retired.append(ov_id)
            retired_records.append(
                {
                    "kind": "overlay_retired",
                    "overlay_id": ov_id,
                    "reason": "expired",
                    "n_attempts": n_att,
                    "pass_rate": round(pass_rate, 6),
                    "recorded_utc": now_iso,
                }
            )
            overlays_dirty = True
            continue
        if n_att >= promote_min_attempts and pass_rate <= retire_max_pass_rate:
            rec["state"] = "RETIRED"
            rec["updated_utc"] = now_iso
            rec["retirement_reason"] = f"low_pass_rate:{pass_rate:.4f}<={retire_max_pass_rate:.4f}"
            auto_retired.append(ov_id)
            retired_records.append(
                {
                    "kind": "overlay_retired",
                    "overlay_id": ov_id,
                    "reason": rec["retirement_reason"],
                    "n_attempts": n_att,
                    "pass_rate": round(pass_rate, 6),
                    "recorded_utc": now_iso,
                }
            )
            overlays_dirty = True
            continue
        ov_role = _read_overlay_base_role(rec)
        base_events = [
            e
            for e in outcomes
            if normalize_core_role(
                getattr(e, "role_id", "") or getattr(e, "base_role", "")
            )
            == ov_role
            and ov_id not in e.overlay_ids
        ]
        computed_base_rate = (
            sum(1 for e in base_events if e.verified_pass) / len(base_events)
            if base_events
            else None
        )
        baseline_rate = rec.get("baseline_pass_rate")
        if baseline_rate is None:
            baseline_rate = computed_base_rate

        # Automatic regression demotion for ACTIVE overlays regressing below base-role baseline
        if state == "ACTIVE" and n_att >= promote_min_attempts:
            regressed, reg_reason = evaluate_regression_demotion(
                baseline_rate,
                pass_rate,
                n_post_outcomes=n_att,
                min_post_outcomes=promote_min_attempts,
            )
            if regressed:
                rec["state"] = "DEMOTED"
                rec["updated_utc"] = now_iso
                rec["demotion_reason"] = reg_reason
                auto_retired.append(ov_id)
                retired_records.append(
                    {
                        "kind": "overlay_demoted",
                        "overlay_id": ov_id,
                        "reason": reg_reason,
                        "n_attempts": n_att,
                        "pass_rate": round(pass_rate, 6),
                        "baseline_pass_rate": baseline_rate,
                        "recorded_utc": now_iso,
                    }
                )
                if persist:
                    record_lifecycle_receipt(
                        specialist_id=ov_id,
                        base_role=ov_role,
                        status="DEMOTED",
                        reason=reg_reason,
                        evidence_refs=rec.get("evidence_refs") or (),
                        measured_delta=(
                            round(pass_rate - float(baseline_rate), 6)
                            if baseline_rate is not None
                            else None
                        ),
                        baseline_pass_rate=baseline_rate,
                        post_promotion_pass_rate=round(pass_rate, 6),
                        store_dir=store_dir,
                    )
                overlays_dirty = True
                continue

        if (
            state != "ACTIVE"
            and n_att >= promote_min_attempts
            and pass_rate >= promote_min_pass_rate
        ):
            # Anti-LARP Gate: require verifiable evidence_refs[] AND independent positive uplift
            ev_refs = list(rec.get("evidence_refs") or ())
            raw_delta = rec.get("measured_delta")
            if raw_delta is None and baseline_rate is not None:
                measured_delta = round(pass_rate - float(baseline_rate), 6)
            else:
                measured_delta = raw_delta
            eligible, gate_reason = evaluate_promotion_eligibility(ev_refs, measured_delta)
            if eligible:
                rec["state"] = "ACTIVE"
                rec["updated_utc"] = now_iso
                rec["measured_delta"] = float(measured_delta)
                if baseline_rate is not None:
                    rec["baseline_pass_rate"] = float(baseline_rate)
                rec["promotion_reason"] = (
                    f"pass_rate:{pass_rate:.4f}>={promote_min_pass_rate:.4f}|{gate_reason}"
                )
                auto_promoted.append(ov_id)
                if persist:
                    record_lifecycle_receipt(
                        specialist_id=ov_id,
                        base_role=ov_role,
                        status="ACTIVE",
                        reason=rec["promotion_reason"],
                        evidence_refs=ev_refs,
                        measured_delta=float(measured_delta),
                        baseline_pass_rate=baseline_rate,
                        post_promotion_pass_rate=round(pass_rate, 6),
                        store_dir=store_dir,
                    )
                overlays_dirty = True
            else:
                rec["promotion_blocked_reason"] = gate_reason
                overlays_dirty = True

    if persist and overlays_dirty:
        store.save_overlays_jsonl(overlays)
    if persist and retired_records:
        for r_rec in retired_records:
            _locked_append_jsonl(neg_path, r_rec)

    combined_text = " ".join(
        [
            str(task_title or ""),
            str(brief_text or ""),
            " ".join(str(g) for g in owned_globs),
            " ".join(str(s) for s in repo_stack),
        ]
    )
    combined_lower = combined_text.lower()
    task_tokens = _tokenize(combined_text)
    task_exts = {m.lower() for m in _EXTENSION_RE.findall(combined_text)}
    task_stack = {str(s).strip().lower() for s in repo_stack if str(s).strip()}

    domains = discover_repo_domains(
        task_title=task_title,
        brief_text=brief_text,
        owned_globs=owned_globs,
        repo_stack=repo_stack,
        outcomes=outcomes,
        repo_root=repo_root,
    )
    dom_sig = (
        canonical_json_sha256(
            {
                "domains": [d["domain_id"] for d in domains[:3]],
                "exts": sorted(task_exts)[:5],
                "stack": sorted(task_stack)[:5],
            }
        )[:16]
        if (domains or task_exts or task_stack)
        else _sha256_text(combined_lower)[:16]
    )

    # 1. Score ACTIVE emergent overlays (reading both canonical & legacy keys)
    best_active: tuple[float, bool, dict[str, Any]] | None = None
    for rec in overlays:
        if str(rec.get("state") or "").upper() != "ACTIVE":
            continue
        ov_id = str(rec.get("overlay_id") or "").strip()
        inst = str(rec.get("instructions") or "")
        if not ov_id or not inst:
            continue
        n_att, pass_rate = _overlay_outcome_stats(ov_id, outcomes, scorecards)
        sc_backed = n_att > 0
        conf = _compute_overlay_match_confidence(
            task_tokens,
            task_exts,
            task_stack,
            keywords=_as_str_tuple(rec.get("keywords") or rec.get("tokens")),
            glob_patterns=_as_str_tuple(rec.get("glob_patterns") or rec.get("extensions")),
            stack_signals=_as_str_tuple(rec.get("stack_signals")),
            task_families=_read_overlay_task_families(rec),
            non_applicability_bounds=_as_str_tuple(rec.get("non_applicability_bounds")),
            combined_lower=combined_lower,
        )
        if sc_backed and conf > 0.0:
            conf = _clamp(round(conf + 0.15 * pass_rate, 4), 0.0, 1.0)
        cand_key = (conf, sc_backed, rec)
        if best_active is None or (conf, sc_backed) > (best_active[0], best_active[1]):
            best_active = cand_key

    if best_active is not None and best_active[0] >= min_confidence:
        conf, sc_backed, rec = best_active
        ov_id = str(rec["overlay_id"])
        inst = str(rec["instructions"])
        ov_max = _as_int(rec.get("max_chars"), min(max_chars, _HARD_MAX_OVERLAY_CHARS))
        allowed, _violations, fw_sha = _check_overlay_boundary_firewall(
            ov_id,
            inst,
            metadata={"role": role, "max_chars": ov_max},
            firewall=firewall,
        )
        if allowed:
            effective_fw_sha = fw_sha or _read_overlay_firewall_sha(rec)
            return AutoOverlayResolutionV1(
                overlay_id=ov_id,
                source="active_emergent",
                base_role=_read_overlay_base_role(rec) if rec.get("base_role_affinity") or rec.get("base_role") else role,
                archetype_id=str(rec.get("archetype_id") or ""),
                domain_signature=str(rec.get("domain_signature") or dom_sig),
                state="ACTIVE",
                instructions=inst,
                instructions_sha256=_sha256_text(inst),
                firewall_allowed=True,
                firewall_receipt_sha256=effective_fw_sha,
                confidence=conf,
                scorecard_backed=sc_backed,
                overlays_jsonl_path=str(store.overlays_path),
                auto_promoted_ids=tuple(auto_promoted),
                auto_retired_ids=tuple(auto_retired),
                persisted=bool(persist and overlays_dirty),
                rationale=f"Selected active emergent overlay {ov_id} (conf={conf:.3f}, scorecard_backed={sc_backed}).",
                resolved_utc=now_iso,
            )

    # 2. Score built-in specialist archetypes
    best_builtin: tuple[float, SpecialistArchetypeV1] | None = None
    for arch in BUILTIN_SPECIALIST_ARCHETYPES:
        conf = _compute_overlay_match_confidence(
            task_tokens,
            task_exts,
            task_stack,
            keywords=arch.keywords,
            glob_patterns=arch.glob_patterns,
            stack_signals=arch.stack_signals,
            task_families=arch.task_families,
            non_applicability_bounds=arch.non_applicability_bounds,
            combined_lower=combined_lower,
        )
        if best_builtin is None or conf > best_builtin[0]:
            best_builtin = (conf, arch)

    if best_builtin is not None and best_builtin[0] >= min_confidence:
        conf, arch = best_builtin
        allowed, _violations, fw_sha = _check_overlay_boundary_firewall(
            arch.archetype_id,
            arch.instructions,
            metadata={"role": role, "max_chars": arch.max_chars},
            firewall=firewall,
        )
        if allowed:
            return AutoOverlayResolutionV1(
                overlay_id=arch.archetype_id,
                source="builtin_archetype",
                base_role=role,
                archetype_id=arch.archetype_id,
                domain_signature=dom_sig,
                state="ACTIVE",
                instructions=arch.instructions,
                instructions_sha256=arch.instructions_sha256,
                firewall_allowed=True,
                firewall_receipt_sha256=fw_sha,
                confidence=conf,
                scorecard_backed=False,
                overlays_jsonl_path=str(store.overlays_path),
                auto_promoted_ids=tuple(auto_promoted),
                auto_retired_ids=tuple(auto_retired),
                persisted=bool(persist and overlays_dirty),
                rationale=f"Matched built-in archetype {arch.archetype_id} (conf={conf:.3f}).",
                resolved_utc=now_iso,
            )

    # 3. Synthesize emergent overlay when novel salient domain signals exist
    if auto_synthesize and domains:
        top_dom = domains[0]
        banned_tokens = tuple(load_banned_models_from_config(is_child=True)["banned_substrings"])
        raw_ov_id = f"emergent_{top_dom['domain_id']}_{dom_sig[:6]}"
        ov_id = _sanitize_domain_token(raw_ov_id, banned_tokens=banned_tokens) or f"emergent_{dom_sig[:8]}"
        effective_max = max(_MIN_OVERLAY_CHARS, min(int(max_chars), _HARD_MAX_OVERLAY_CHARS))
        synth_inst = _build_synthesized_instructions(
            top_dom,
            base_role=role,
            max_chars=effective_max,
            banned_tokens=banned_tokens,
        )
        allowed, _violations, fw_sha = _check_overlay_boundary_firewall(
            ov_id,
            synth_inst,
            metadata={"role": role, "max_chars": effective_max},
            firewall=firewall,
        )
        if allowed:
            inst_sha = _sha256_text(synth_inst)
            task_fams = [str(top_dom["domain_id"])]
            evidence_basis = (
                list(top_dom.get("evidence_files") or ())
                or list(top_dom.get("globs") or ())
                or list(top_dom.get("tokens") or ())[:5]
                or [str(top_dom["domain_id"])]
            )
            reason = f"Synthesized emergent overlay for domain {top_dom['domain_id']}."
            new_rec = {
                "overlay_id": ov_id,
                "base_role_affinity": role,
                "base_role": role,
                "applicability_task_families": task_fams,
                "task_families": task_fams,
                "non_applicability_bounds": list(_DEFAULT_NON_APPLICABILITY_BOUNDS),
                "instructions": synth_inst,
                "instructions_sha256": inst_sha,
                "boundary_firewall_receipt_sha256": fw_sha,
                "firewall_receipt_sha256": fw_sha,
                "reason": reason,
                "expiry_utc": default_expiry_iso,
                "version": "1.0",
                "state": "SHADOW_EVAL",
                "updated_utc": now_iso,
                "created_utc": now_iso,
                "keywords": list(top_dom["tokens"]),
                "stack_signals": list(top_dom["stack_signals"]),
                "evidence_basis": evidence_basis,
                "evidence_refs": [],
                "measured_delta": None,
                "archetype_id": "",
                "domain_id": top_dom["domain_id"],
                "domain_signature": dom_sig,
                "extensions": list(top_dom["extensions"]),
                "glob_patterns": list(top_dom["extensions"]),
                "max_chars": effective_max,
            }
            persisted_flag = False
            if persist:
                existing_ids = {str(r.get("overlay_id") or "") for r in overlays}
                if ov_id not in existing_ids:
                    overlays.append(new_rec)
                store.save_overlays_jsonl(overlays)
                persisted_flag = True
            return AutoOverlayResolutionV1(
                overlay_id=ov_id,
                source="synthesized_emergent",
                base_role=role,
                archetype_id="",
                domain_signature=dom_sig,
                state="SHADOW_EVAL",
                instructions=synth_inst,
                instructions_sha256=inst_sha,
                firewall_allowed=True,
                firewall_receipt_sha256=fw_sha,
                confidence=round(_clamp(float(top_dom["score"]), 0.0, 1.0), 4),
                scorecard_backed=False,
                overlays_jsonl_path=str(store.overlays_path),
                auto_promoted_ids=tuple(auto_promoted),
                auto_retired_ids=tuple(auto_retired),
                persisted=persisted_flag,
                rationale=reason,
                resolved_utc=now_iso,
            )

    # 4. Abstain to generalist
    _, _, abstain_sha = _check_overlay_boundary_firewall(
        "generalist", "", metadata={"role": role}, firewall=firewall
    )
    return AutoOverlayResolutionV1(
        overlay_id="",
        source="abstained_generalist",
        base_role=role,
        archetype_id="",
        domain_signature=dom_sig,
        state="",
        instructions="",
        instructions_sha256="",
        firewall_allowed=True,
        firewall_receipt_sha256=abstain_sha,
        confidence=0.0,
        scorecard_backed=False,
        overlays_jsonl_path=str(store.overlays_path),
        auto_promoted_ids=tuple(auto_promoted),
        auto_retired_ids=tuple(auto_retired),
        persisted=bool(persist and overlays_dirty),
        rationale="No overlay exceeded min_confidence and synthesis produced no novel domain.",
        resolved_utc=now_iso,
    )
