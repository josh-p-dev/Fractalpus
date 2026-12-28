"""Lean Persistent Specialist Delta Store (WHY/HOW), bounded projection & Anti-LARP gate.

Pure Python 3.10+ stdlib module with atomic WAL/locked append-only JSONL persistence
at ``.ops/specialization/specialist_deltas.jsonl``.

Design laws:
  - No parallel ``residents/`` monolith, no token economy, no credits, no ARPG/social fluff.
  - Roles are additive Hats layered on top of persistent specialist identity/memory.
  - Anti-LARP gate: NO delta or overlay enters ``ACTIVE``/promoted status without
    concrete ``evidence_refs[]`` (``pr_number`` / ``candidate_sha`` / ``DONE.json`` receipt)
    AND independent positive uplift (``measured_delta > 0``).
  - Regression demotion: if post-promotion verified outcomes regress below the base-role
    baseline, automatically demote to ``DEMOTED`` and append a receipt.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

from fractalpus.specialization._storage import (
    _iter_resilient_jsonl,
    _locked_append_jsonl,
    _strict_locked_read_jsonl,
)

DEFAULT_SPECIALIST_DELTAS_REL_PATH: Path = Path(".ops") / "specialization" / "specialist_deltas.jsonl"
DEFAULT_PROJECT_MEMORY_MAX_CHARS: int = 2400
VALID_SPECIALIST_DELTA_STATUSES: frozenset[str] = frozenset(
    {"PROPOSED", "SHADOW_EVAL", "ACTIVE", "DEMOTED", "RETIRED"}
)

_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_STOP_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "your",
        "have",
        "has",
        "are",
        "was",
        "were",
        "not",
        "but",
        "use",
        "all",
        "any",
        "can",
        "will",
        "only",
        "when",
        "more",
        "less",
        "than",
        "also",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_expired(expiry: str, now_dt: datetime) -> bool:
    if not expiry:
        return False
    exp_dt = _parse_iso_utc(expiry)
    if exp_dt is None:
        return False
    return exp_dt <= now_dt


def _tokenize(text: str) -> set[str]:
    return {
        tok
        for tok in _TOKEN_RE.findall(str(text or "").lower())
        if tok not in _STOP_WORDS
    }


def _clean_str_tuple(values: Any) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        stripped = values.strip()
        return (stripped,) if stripped else ()
    if isinstance(values, Sequence):
        out: list[str] = []
        seen: set[str] = set()
        for item in values:
            s = " ".join(str(item or "").split()).strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return tuple(out)
    return ()


def _clean_evidence_refs(values: Any) -> tuple[dict[str, Any], ...]:
    if values is None or not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        return ()
    out: list[dict[str, Any]] = []
    for item in values:
        if isinstance(item, Mapping):
            out.append({str(k): v for k, v in item.items()})
    return tuple(out)


def _canonical_json_sha256(payload: Mapping[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(blob).hexdigest()


def _normalize_glob_token(glob: str) -> str:
    return str(glob or "").strip().replace("\\", "/").lower()


def _glob_matches_pattern(glob: str, pattern: str) -> bool:
    g = _normalize_glob_token(glob)
    p = _normalize_glob_token(pattern)
    if not g or not p:
        return False
    if g == p:
        return True
    p_clean = p.rstrip("*").rstrip("/")
    g_clean = g.rstrip("*").rstrip("/")
    if p_clean and (p_clean in g or g_clean.startswith(p_clean)):
        return True
    if p.startswith("*.") and g.endswith(p[1:]):
        return True
    return False


def _coerce_optional_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool) or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return val


@dataclass(frozen=True)
class SpecialistDeltaV1:
    """Persistent append-only specialist delta record (WHY/HOW + evidence + uplift)."""

    specialist_id: str
    base_role: str
    hat_ids: tuple[str, ...] = ()
    applicability: dict[str, Any] | None = None
    why: tuple[str, ...] = ()
    how: tuple[str, ...] = ()
    evidence_refs: tuple[dict[str, Any], ...] = ()
    measured_delta: float | None = None
    expiry: str = ""
    revision: int = 1
    status: str = "PROPOSED"
    created_utc: str = ""
    updated_utc: str = ""
    demotion_reason: str = ""
    baseline_pass_rate: float | None = None
    post_promotion_pass_rate: float | None = None

    def __post_init__(self) -> None:
        sid = str(self.specialist_id or "").strip()
        if not sid:
            raise ValueError("SpecialistDeltaV1.specialist_id must be non-empty")
        role = str(self.base_role or "").strip().lower()
        if not role:
            raise ValueError("SpecialistDeltaV1.base_role must be non-empty")
        norm_status = str(self.status or "PROPOSED").strip().upper()
        if norm_status not in VALID_SPECIALIST_DELTA_STATUSES:
            raise ValueError(
                f"SpecialistDeltaV1.status must be one of {sorted(VALID_SPECIALIST_DELTA_STATUSES)}, "
                f"got {self.status!r}"
            )
        rev = int(self.revision)
        if rev < 1:
            raise ValueError(f"SpecialistDeltaV1.revision must be >= 1, got {rev}")
        md = _coerce_optional_float(self.measured_delta)
        base_rate = _coerce_optional_float(self.baseline_pass_rate)
        post_rate = _coerce_optional_float(self.post_promotion_pass_rate)
        now = _utc_now_iso()

        object.__setattr__(self, "specialist_id", sid)
        object.__setattr__(self, "base_role", role)
        object.__setattr__(self, "hat_ids", _clean_str_tuple(self.hat_ids))
        object.__setattr__(
            self,
            "applicability",
            dict(self.applicability) if isinstance(self.applicability, Mapping) else {},
        )
        object.__setattr__(self, "why", _clean_str_tuple(self.why))
        object.__setattr__(self, "how", _clean_str_tuple(self.how))
        object.__setattr__(self, "evidence_refs", _clean_evidence_refs(self.evidence_refs))
        object.__setattr__(self, "measured_delta", md)
        object.__setattr__(self, "expiry", str(self.expiry or "").strip())
        object.__setattr__(self, "revision", rev)
        object.__setattr__(self, "status", norm_status)
        object.__setattr__(self, "created_utc", str(self.created_utc or now))
        object.__setattr__(self, "updated_utc", str(self.updated_utc or now))
        object.__setattr__(self, "demotion_reason", str(self.demotion_reason or "").strip())
        object.__setattr__(self, "baseline_pass_rate", base_rate)
        object.__setattr__(self, "post_promotion_pass_rate", post_rate)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "SpecialistDeltaV1",
            "specialist_id": self.specialist_id,
            "base_role": self.base_role,
            "hat_ids": list(self.hat_ids),
            "applicability": dict(self.applicability or {}),
            "why": list(self.why),
            "how": list(self.how),
            "evidence_refs": [dict(ref) for ref in self.evidence_refs],
            "measured_delta": self.measured_delta,
            "expiry": self.expiry,
            "revision": self.revision,
            "status": self.status,
            "created_utc": self.created_utc,
            "updated_utc": self.updated_utc,
            "demotion_reason": self.demotion_reason,
            "baseline_pass_rate": self.baseline_pass_rate,
            "post_promotion_pass_rate": self.post_promotion_pass_rate,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SpecialistDeltaV1:
        return cls(
            specialist_id=str(data.get("specialist_id") or ""),
            base_role=str(data.get("base_role") or ""),
            hat_ids=_clean_str_tuple(data.get("hat_ids")),
            applicability=dict(data["applicability"])
            if isinstance(data.get("applicability"), Mapping)
            else {},
            why=_clean_str_tuple(data.get("why")),
            how=_clean_str_tuple(data.get("how")),
            evidence_refs=_clean_evidence_refs(data.get("evidence_refs")),
            measured_delta=_coerce_optional_float(data.get("measured_delta")),
            expiry=str(data.get("expiry") or ""),
            revision=int(data.get("revision") or 1),
            status=str(data.get("status") or "PROPOSED"),
            created_utc=str(data.get("created_utc") or ""),
            updated_utc=str(data.get("updated_utc") or ""),
            demotion_reason=str(data.get("demotion_reason") or ""),
            baseline_pass_rate=_coerce_optional_float(data.get("baseline_pass_rate")),
            post_promotion_pass_rate=_coerce_optional_float(data.get("post_promotion_pass_rate")),
        )

    def canonical_sha256(self) -> str:
        return _canonical_json_sha256(self.to_dict())


# ---------------------------------------------------------------------------
# Anti-LARP Independent-Uplift Promotion & Regression Demotion Gates
# ---------------------------------------------------------------------------


def is_valid_evidence_ref(ref: Mapping[str, Any]) -> bool:
    """Return True iff ``ref`` carries at least one concrete verifiable receipt anchor."""
    if not isinstance(ref, Mapping):
        return False
    pr_num = ref.get("pr_number")
    if isinstance(pr_num, int) and not isinstance(pr_num, bool) and pr_num > 0:
        return True
    if isinstance(pr_num, str) and pr_num.strip().lstrip("#").isdigit():
        if int(pr_num.strip().lstrip("#")) > 0:
            return True

    sha = ref.get("candidate_sha") or ref.get("commit_sha")
    if isinstance(sha, str) and _HEX_SHA_RE.match(sha.strip()):
        return True

    for key in ("done_json", "receipt_path", "verified_receipt"):
        val = ref.get(key)
        if isinstance(val, str) and val.strip():
            # Reject obvious placeholder strings
            low = val.strip().lower()
            if low not in {"none", "null", "n/a", "todo", "tbd", "pending", "self"}:
                return True
    return False


def has_valid_evidence_refs(evidence_refs: Sequence[Mapping[str, Any]] | None) -> bool:
    """Return True iff at least one entry in ``evidence_refs`` is a valid receipt anchor."""
    if not evidence_refs:
        return False
    return any(is_valid_evidence_ref(ref) for ref in evidence_refs if isinstance(ref, Mapping))


def evaluate_promotion_eligibility(
    evidence_refs: Sequence[Mapping[str, Any]] | None,
    measured_delta: float | None,
    *,
    min_uplift: float = 0.0,
) -> tuple[bool, str]:
    """Anti-LARP gate: block ACTIVE/promotion without receipt evidence + positive uplift.

    Firewall compliance alone proves zero expertise — promotion requires BOTH:
      1. Concrete ``evidence_refs[]`` (``pr_number`` / ``candidate_sha`` / ``DONE.json`` receipt).
      2. Independent measured uplift over the base role (``measured_delta > min_uplift``).
    """
    if not has_valid_evidence_refs(evidence_refs):
        return (False, "missing_evidence_refs")
    md = _coerce_optional_float(measured_delta)
    if md is None:
        return (False, "missing_measured_delta")
    if md <= float(min_uplift):
        return (False, f"non_positive_measured_delta:{md:.4f}<={float(min_uplift):.4f}")
    return (True, f"verified_uplift:{md:.4f}")


def evaluate_regression_demotion(
    baseline_pass_rate: float | None,
    post_promotion_pass_rate: float | None,
    *,
    n_post_outcomes: int = 0,
    min_post_outcomes: int = 2,
    margin: float = 0.0,
) -> tuple[bool, str]:
    """Return ``(True, reason)`` if verified post-promotion outcomes regressed below baseline."""
    base = _coerce_optional_float(baseline_pass_rate)
    post = _coerce_optional_float(post_promotion_pass_rate)
    if base is None or post is None:
        return (False, "insufficient_baseline_or_post_metrics")
    if int(n_post_outcomes) < int(min_post_outcomes):
        return (False, "insufficient_post_outcomes")
    if post < base - float(margin):
        return (
            True,
            f"post_promotion_regression:{post:.4f}<baseline:{base:.4f}",
        )
    return (False, "no_regression")


# ---------------------------------------------------------------------------
# Atomic WAL / Locked Append-Only JSONL Persistence
# ---------------------------------------------------------------------------


def resolve_specialist_deltas_path(
    *,
    ops_dir: Path | str | None = None,
    deltas_path: Path | str | None = None,
    store_dir: Path | str | None = None,
) -> Path:
    """Resolve the canonical ``specialist_deltas.jsonl`` path."""
    if deltas_path is not None:
        return Path(deltas_path)
    if store_dir is not None:
        return Path(store_dir) / "specialist_deltas.jsonl"
    if ops_dir is not None:
        return Path(ops_dir) / "specialization" / "specialist_deltas.jsonl"
    return DEFAULT_SPECIALIST_DELTAS_REL_PATH


def append_specialist_delta(
    delta: SpecialistDeltaV1,
    *,
    ops_dir: Path | str | None = None,
    deltas_path: Path | str | None = None,
    store_dir: Path | str | None = None,
    enforce_promotion_gate: bool = True,
) -> Path:
    """Atomically append a ``SpecialistDeltaV1`` record to the WAL/locked JSONL log.

    When ``enforce_promotion_gate=True`` (default), attempting to persist a record
    with ``status="ACTIVE"`` without valid ``evidence_refs[]`` and ``measured_delta > 0``
    raises ``ValueError``.
    """
    if enforce_promotion_gate and delta.status == "ACTIVE":
        ok, reason = evaluate_promotion_eligibility(delta.evidence_refs, delta.measured_delta)
        if not ok:
            raise ValueError(
                f"Anti-LARP gate blocked ACTIVE status for specialist {delta.specialist_id!r}: {reason}"
            )
    target = resolve_specialist_deltas_path(
        ops_dir=ops_dir,
        deltas_path=deltas_path,
        store_dir=store_dir,
    )
    _locked_append_jsonl(target, delta.to_dict())
    return target


def load_specialist_deltas(
    *,
    ops_dir: Path | str | None = None,
    deltas_path: Path | str | None = None,
    store_dir: Path | str | None = None,
    latest_only: bool = False,
    strict: bool = False,
) -> list[SpecialistDeltaV1]:
    """Load ``SpecialistDeltaV1`` records from JSONL.

    When ``latest_only=True``, fold records by ``specialist_id`` keeping the
    highest ``revision`` (ties broken by latest appended line).
    """
    target = resolve_specialist_deltas_path(
        ops_dir=ops_dir,
        deltas_path=deltas_path,
        store_dir=store_dir,
    )
    if strict:
        rows = _strict_locked_read_jsonl(target)
    else:
        rows, _malformed, _ok = _iter_resilient_jsonl(target)

    deltas: list[SpecialistDeltaV1] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        try:
            deltas.append(SpecialistDeltaV1.from_dict(row))
        except (ValueError, TypeError):
            if strict:
                raise
            continue

    if not latest_only:
        return deltas

    latest: dict[str, SpecialistDeltaV1] = {}
    for d in deltas:
        prev = latest.get(d.specialist_id)
        if prev is None or d.revision >= prev.revision:
            latest[d.specialist_id] = d
    return list(latest.values())


def record_lifecycle_receipt(
    *,
    specialist_id: str,
    base_role: str,
    status: str,
    reason: str,
    evidence_refs: Sequence[Mapping[str, Any]] = (),
    measured_delta: float | None = None,
    baseline_pass_rate: float | None = None,
    post_promotion_pass_rate: float | None = None,
    ops_dir: Path | str | None = None,
    deltas_path: Path | str | None = None,
    store_dir: Path | str | None = None,
) -> Path:
    """Append a promotion/demotion lifecycle receipt to ``specialist_deltas.jsonl``."""
    existing = load_specialist_deltas(
        ops_dir=ops_dir,
        deltas_path=deltas_path,
        store_dir=store_dir,
        latest_only=True,
    )
    prev = next((d for d in existing if d.specialist_id == specialist_id), None)
    next_rev = (prev.revision + 1) if prev is not None else 1
    now_iso = _utc_now_iso()
    merged_refs = tuple(
        {str(k): v for k, v in ref.items()}
        for ref in (evidence_refs or (prev.evidence_refs if prev is not None else ()))
        if isinstance(ref, Mapping)
    )
    delta = SpecialistDeltaV1(
        specialist_id=specialist_id,
        base_role=base_role or (prev.base_role if prev is not None else "builder"),
        hat_ids=prev.hat_ids if prev is not None else (),
        applicability=prev.applicability if prev is not None else {},
        why=prev.why if prev is not None else (),
        how=prev.how if prev is not None else (),
        evidence_refs=merged_refs,
        measured_delta=measured_delta if measured_delta is not None else (prev.measured_delta if prev is not None else None),
        expiry=prev.expiry if prev is not None else "",
        revision=next_rev,
        status=status,
        created_utc=prev.created_utc if prev is not None else now_iso,
        updated_utc=now_iso,
        demotion_reason=reason if status in ("DEMOTED", "RETIRED") else "",
        baseline_pass_rate=baseline_pass_rate,
        post_promotion_pass_rate=post_promotion_pass_rate,
    )
    return append_specialist_delta(
        delta,
        ops_dir=ops_dir,
        deltas_path=deltas_path,
        store_dir=store_dir,
        enforce_promotion_gate=(status == "ACTIVE"),
    )


# ---------------------------------------------------------------------------
# Bounded Task-Relevant WHY/HOW Memory Projection
# ---------------------------------------------------------------------------


def _score_delta_relevance(
    delta: SpecialistDeltaV1,
    *,
    specialist_id: str,
    base_role: str,
    task_tokens: set[str],
    task_lower: str,
    owned_globs: Sequence[str],
    hat_ids: set[str],
) -> float:
    app = delta.applicability or {}
    # Check non-applicability exclusions first (fail-closed)
    bounds = _clean_str_tuple(app.get("non_applicability_bounds"))
    for bound in bounds:
        b_low = bound.lower()
        if b_low and b_low in task_lower:
            return 0.0

    score = 0.0
    if specialist_id and delta.specialist_id == specialist_id:
        score += 3.0
    if base_role and delta.base_role == base_role.strip().lower():
        score += 1.0

    # Hat overlap bonus
    if hat_ids and delta.hat_ids:
        score += 0.5 * len(hat_ids & set(delta.hat_ids))

    # Glob applicability overlap
    app_globs = _clean_str_tuple(app.get("globs") or app.get("glob_patterns"))
    if app_globs and owned_globs:
        matched_globs = sum(
            1
            for og in owned_globs
            if any(_glob_matches_pattern(og, pat) for pat in app_globs)
        )
        if matched_globs > 0:
            score += 2.0 * matched_globs

    # Keyword / task-family / stack overlap
    app_terms: set[str] = set()
    for key in ("keywords", "task_families", "stack_signals"):
        for item in _clean_str_tuple(app.get(key)):
            app_terms.update(_tokenize(item))
    if app_terms and task_tokens:
        overlap = len(app_terms & task_tokens)
        if overlap > 0:
            score += 1.2 * overlap

    # Direct token overlap with WHY/HOW entries (lower weight than explicit applicability)
    mem_tokens = _tokenize(" ".join((*delta.why, *delta.how)))
    if mem_tokens and task_tokens:
        mem_overlap = len(mem_tokens & task_tokens)
        if mem_overlap > 0:
            score += 0.25 * min(mem_overlap, 8)

    # Require real task relevance when applicability constraints exist and don't match
    has_task_context = bool(task_tokens or owned_globs)
    if has_task_context:
        explicit_app = bool(app_globs or app_terms)
        app_matched = False
        if app_globs and owned_globs:
            app_matched = any(
                _glob_matches_pattern(og, pat) for og in owned_globs for pat in app_globs
            )
        if not app_matched and app_terms and task_tokens:
            app_matched = bool(app_terms & task_tokens)
        if explicit_app and not app_matched:
            return 0.0
        if not explicit_app and delta.specialist_id != specialist_id:
            if not (mem_tokens & task_tokens):
                return 0.0

    # Slight boost for verified positive measured_delta
    if delta.measured_delta is not None and delta.measured_delta > 0.0:
        score += min(delta.measured_delta, 1.0)

    return round(score, 4)


def project_specialist_memory(
    specialist_id: str,
    base_role: str,
    task_text: str,
    owned_globs: Sequence[str] = (),
    ops_dir: Path | str | None = None,
    max_chars: int = DEFAULT_PROJECT_MEMORY_MAX_CHARS,
    *,
    deltas_path: Path | str | None = None,
    hat_ids: Sequence[str] = (),
    now_utc: str | None = None,
) -> str:
    """Project ONLY task-applicable WHY/HOW entries within ``max_chars``.

    - Never dumps entire history or prose fluff.
    - Excludes ``DEMOTED``, ``RETIRED``, and expired deltas.
    - Honors ``max_chars`` strictly (default ``2400``).
    """
    budget = max(0, int(max_chars))
    if budget <= 0:
        return ""

    deltas = load_specialist_deltas(
        ops_dir=ops_dir,
        deltas_path=deltas_path,
        latest_only=True,
    )
    if not deltas:
        return ""

    now_dt = _parse_iso_utc(now_utc) if now_utc else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)

    task_lower = str(task_text or "").lower()
    task_tokens = _tokenize(task_text)
    hat_set = {str(h).strip() for h in hat_ids if str(h).strip()}
    sid = str(specialist_id or "").strip()
    role = str(base_role or "").strip().lower()

    ranked: list[tuple[float, SpecialistDeltaV1]] = []
    for delta in deltas:
        if delta.status in ("DEMOTED", "RETIRED"):
            continue
        if _is_expired(delta.expiry, now_dt):
            continue
        if not (delta.why or delta.how or delta.hat_ids):
            continue
        rel = _score_delta_relevance(
            delta,
            specialist_id=sid,
            base_role=role,
            task_tokens=task_tokens,
            task_lower=task_lower,
            owned_globs=owned_globs,
            hat_ids=hat_set,
        )
        if rel <= 0.0:
            continue
        ranked.append((rel, delta))

    if not ranked:
        return ""

    ranked.sort(key=lambda pair: (-pair[0], -pair[1].revision, pair[1].specialist_id))

    lines: list[str] = []
    used = 0

    def _append_line(line: str) -> bool:
        nonlocal used
        added = len(line) + (1 if lines else 0)
        if used + added <= budget:
            lines.append(line)
            used += added
            return True
        return False

    header = f"Specialist Memory [{sid or role}]:"
    if not _append_line(header):
        return header[:budget]

    for _score, delta in ranked:
        if delta.hat_ids:
            hat_line = f"- Hats ({delta.specialist_id}): {', '.join(delta.hat_ids)}"
            if not _append_line(hat_line):
                break
        for why_item in delta.why:
            if not _append_line(f"- WHY: {why_item}"):
                return "\n".join(lines)[:budget]
        for how_item in delta.how:
            if not _append_line(f"- HOW: {how_item}"):
                return "\n".join(lines)[:budget]

    return "\n".join(lines)[:budget]


__all__ = [
    "DEFAULT_PROJECT_MEMORY_MAX_CHARS",
    "DEFAULT_SPECIALIST_DELTAS_REL_PATH",
    "SpecialistDeltaV1",
    "VALID_SPECIALIST_DELTA_STATUSES",
    "append_specialist_delta",
    "evaluate_promotion_eligibility",
    "evaluate_regression_demotion",
    "has_valid_evidence_refs",
    "is_valid_evidence_ref",
    "load_specialist_deltas",
    "project_specialist_memory",
    "record_lifecycle_receipt",
    "resolve_specialist_deltas_path",
]
