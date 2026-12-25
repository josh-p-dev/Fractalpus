"""Internal helper utilities for specialization modules (L1)."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from .constants import MAX_RATIONALE_CHARS, _TOKEN_RE


def _repo_root() -> Path:
    """Walk up from this module to find the repo root containing config or .git."""
    here = Path(__file__).resolve()
    for anc in (here.parent, *here.parents):
        if (anc / "fractalpus.config.json").is_file() or (anc / ".git").exists():
            return anc
    return here.parents[2]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    if not math.isfinite(value):
        return low
    if value < low:
        return low
    if value > high:
        return high
    return float(value)


def _clamp_rationale(text: str) -> str:
    raw = str(text or "")
    if len(raw) <= MAX_RATIONALE_CHARS:
        return raw
    if MAX_RATIONALE_CHARS <= 3:
        return raw[:MAX_RATIONALE_CHARS]
    return raw[: MAX_RATIONALE_CHARS - 3] + "..."


def _as_str_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(str(item) for item in value if str(item))
    return (str(value),)


def _as_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _tokenize(text: str) -> set[str]:
    return {tok for tok in _TOKEN_RE.findall(text.lower()) if len(tok) >= 2}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _scale_dylan_to_unit(dylan_importance: float) -> float:
    """Smoothly map unbounded/bounded DyLAN importance into [0.0, 1.0] (0.0 -> 0.5)."""
    if not math.isfinite(dylan_importance):
        return 0.5
    return 0.5 + 0.5 * math.tanh(dylan_importance)


def _validate_prob_bool_pairs(pairs: Sequence[tuple[float, bool]]) -> list[tuple[float, bool]]:
    validated: list[tuple[float, bool]] = []
    for idx, item in enumerate(pairs):
        if len(item) != 2:
            raise ValueError(f"Expected (probability, outcome_bool) tuple at index {idx}")
        prob, outcome = item
        if not isinstance(outcome, bool):
            raise TypeError(
                f"Outcome at index {idx} must be a bool, got {type(outcome).__name__} ({outcome!r})"
            )
        if isinstance(prob, bool) or not isinstance(prob, (int, float)):
            raise TypeError(
                f"Probability at index {idx} must be a finite float/int, got {type(prob).__name__}"
            )
        p = float(prob)
        if not math.isfinite(p) or p < 0.0 or p > 1.0:
            raise ValueError(f"Probability at index {idx} must be finite in [0.0, 1.0], got {p!r}")
        validated.append((p, outcome))
    return validated


def normalize_task_family(value: Any, *, default: str = "general") -> str:
    """Normalize a task family label, rejecting empty strings and numeric issue IDs."""
    fallback = str(default or "general").strip() or "general"
    raw = str(value or "").strip()
    cleaned = raw.lstrip("#").strip()
    if not cleaned or cleaned.isdigit():
        return fallback
    return cleaned


def _local_fit_score(
    *,
    task_text: str,
    task_family: str,
    task_tags: Sequence[str],
    candidate: Mapping[str, Any],
) -> float:
    """Deterministic lexical and task-family fit score in [0.0, 1.0]."""
    task_family_norm = task_family.strip().lower()
    combined_task_text = " ".join([task_text, task_family, " ".join(task_tags)]).lower()
    task_tokens = _tokenize(combined_task_text)
    task_tag_set = {t.strip().lower() for t in task_tags if str(t).strip()}

    cand_families = [
        str(f).strip().lower() for f in (candidate.get("task_families") or ()) if str(f).strip()
    ]
    family_match = 0.0
    if cand_families and task_family_norm:
        if task_family_norm in cand_families:
            family_match = 1.0
        elif any(
            (task_family_norm in cf or cf in task_family_norm) for cf in cand_families
        ):
            family_match = 0.5

    raw_tags: list[str] = []
    for key in ("tags", "keywords"):
        val = candidate.get(key)
        if isinstance(val, str):
            raw_tags.append(val)
        elif isinstance(val, (list, tuple, set, frozenset)):
            raw_tags.extend(str(item) for item in val)
    cand_role = str(candidate.get("role", "")).strip().lower()
    if cand_role:
        raw_tags.append(cand_role)

    tag_items = [t.strip().lower() for t in raw_tags if t.strip()]
    tag_hits = 0.0
    for tag in tag_items:
        if tag in task_tag_set:
            tag_hits += 1.0
        elif len(tag) >= 2 and tag in combined_task_text:
            tag_hits += 1.0
        else:
            tag_toks = _tokenize(tag)
            if tag_toks and tag_toks.issubset(task_tokens):
                tag_hits += 1.0

    # Also reward overlay_id token overlap lightly if no explicit tags matched.
    overlay_toks = _tokenize(" ".join(_as_str_tuple(candidate.get("overlay_ids"))))
    if not tag_items and overlay_toks:
        tag_items = list(overlay_toks)
        tag_hits = float(len(overlay_toks & task_tokens))

    if tag_items:
        denom = max(min(len(tag_items), 3), 1)
        tag_score = min(1.0, tag_hits / denom)
    else:
        tag_score = 0.0

    if cand_families:
        fit = 0.45 * family_match + 0.55 * tag_score
    else:
        fit = tag_score
    return _clamp(fit, 0.0, 1.0)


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


def _bump_minor_version(version: str) -> str:
    raw = str(version or "1.0").strip()
    parts = raw.split(".")
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        return f"{int(parts[0])}.{int(parts[1]) + 1}"
    return "1.1"


def _normalize_glob_for_overlap(glob_str: str) -> str:
    return str(glob_str or "").strip().replace("\\", "/").lstrip("./").lower()


def _globs_overlap(glob_a: str, glob_b: str) -> bool:
    a = _normalize_glob_for_overlap(glob_a)
    b = _normalize_glob_for_overlap(glob_b)
    if not a or not b:
        return False
    if a == b:
        return True
    # Treat directory prefixes cleanly
    a_dir = a.rstrip("/")
    b_dir = b.rstrip("/")
    if a_dir.endswith("/**"):
        prefix = a_dir[:-3].rstrip("/")
        if b_dir == prefix or b_dir.startswith(prefix + "/"):
            return True
    if b_dir.endswith("/**"):
        prefix = b_dir[:-3].rstrip("/")
        if a_dir == prefix or a_dir.startswith(prefix + "/"):
            return True
    if a.endswith("/") and b.startswith(a):
        return True
    if b.endswith("/") and a.startswith(b):
        return True
    return False


def _verify_disjoint_globs(
    glob_sets: Sequence[tuple[str, Sequence[str]]],
) -> tuple[bool, str]:
    """Verify strictly disjoint owned_globs across named write-capable entries."""
    seen: list[tuple[str, str]] = []
    for owner, globs in glob_sets:
        for g in globs:
            norm = _normalize_glob_for_overlap(g)
            if not norm:
                continue
            for prev_owner, prev_g in seen:
                if prev_owner == owner:
                    continue
                if _globs_overlap(norm, prev_g):
                    return (
                        False,
                        f"Overlapping owned_globs between {prev_owner!r} ({prev_g!r}) and {owner!r} ({norm!r})",
                    )
            seen.append((owner, norm))
    return (True, "")


def _report_get(report: Any, key: str, default: Any = None) -> Any:
    if report is None:
        return default
    if isinstance(report, Mapping):
        return report.get(key, default)
    return getattr(report, key, default)
