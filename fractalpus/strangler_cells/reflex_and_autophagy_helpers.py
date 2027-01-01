"""Pure deterministic helpers extracted from non-rail monoliths.

This strangler cell hosts stateless parsing, normalization, filtering,
scoring, safety-validation, and workflow-matching helpers delegated to by:
- ``fractalpus.consolidation.reflex_harvester``
- ``fractalpus.autophagy.prompt_retirement_auditor``

All functions in this module are pure or operate solely on caller-supplied
inputs/caches with zero filesystem writes, subprocess calls, or rail edits.
"""

from __future__ import annotations

import ast
import math
import os
import posixpath
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Prompt retirement auditor pure helpers
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    """Return current UTC time as an ISO-8601 string with ``Z`` suffix."""
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def finite_float(value: Any) -> float | None:
    """Convert non-bool int/float to a finite float, or return ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def parse_semver(version: str, semver_re: re.Pattern[str]) -> tuple[int, int, int] | None:
    """Parse ``major.minor[.patch]`` into a 3-tuple of ints, or ``None``."""
    m = semver_re.match(version.strip())
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2))
    patch = int(m.group(3)) if m.group(3) is not None else 0
    return (major, minor, patch)


def normalize_rule_text(
    text: str,
    markdown_decor_re: re.Pattern[str],
    punct_ws_re: re.Pattern[str],
    multi_ws_re: re.Pattern[str],
) -> str:
    """Normalize markdown rule prose for duplicate detection."""
    cleaned = markdown_decor_re.sub("", text.strip().lower())
    cleaned = cleaned.replace("\u2014", " ").replace("\u2013", " ").replace("\u2019", "'")
    cleaned = punct_ws_re.sub(" ", cleaned)
    return multi_ws_re.sub(" ", cleaned).strip()


def canonical_rank(
    rel_path: str,
    canonical_dir_rank: Mapping[str, int],
) -> tuple[int, str]:
    """Rank relative path by canonical directory priority then lexicographically."""
    top = rel_path.split("/", 1)[0].lower()
    return (canonical_dir_rank.get(top, 3), rel_path.lower())


def iter_prose_lines(
    text: str,
    html_comment_re: re.Pattern[str],
) -> list[tuple[int, str]]:
    """Return ``(1-based line_no, raw_line)`` excluding YAML frontmatter and code fences."""
    lines = text.splitlines()
    out: list[tuple[int, str]] = []
    idx = 0
    if lines and lines[0].strip() == "---":
        end_fm = -1
        for j in range(1, len(lines)):
            if lines[j].strip() == "---":
                end_fm = j
                break
        if end_fm != -1:
            idx = end_fm + 1

    in_fence = False
    fence_char = ""
    while idx < len(lines):
        raw = lines[idx]
        stripped = raw.strip()
        if not in_fence and stripped.startswith(("```", "~~~")):
            in_fence = True
            fence_char = stripped[:3]
            idx += 1
            continue
        if in_fence:
            if stripped.startswith(fence_char):
                in_fence = False
                fence_char = ""
            idx += 1
            continue
        cleaned = html_comment_re.sub("", raw)
        if cleaned.strip():
            out.append((idx + 1, cleaned))
        idx += 1
    return out


def estimate_tokens(text: str) -> int:
    """Estimate token count using conservative chars/4 heuristic."""
    if not text or not text.strip():
        return 0
    return max(1, (len(text) + 3) // 4)


def normalize_artifact_identity(value: str, repo_root: Path | str | None) -> str:
    """Normalize a file path or artifact identifier to lowercase POSIX form."""
    raw = str(value or "").strip().replace("\\", "/")
    if not raw:
        return ""
    while "//" in raw:
        raw = raw.replace("//", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    norm_posix = posixpath.normpath(raw)
    if norm_posix == ".":
        return ""
    if repo_root is not None:
        try:
            root_resolved = Path(repo_root).resolve()
            cand = Path(raw)
            cand_resolved = (
                cand.resolve() if cand.is_absolute() else (root_resolved / cand).resolve()
            )
            try:
                norm_posix = cand_resolved.relative_to(root_resolved).as_posix()
            except ValueError:
                norm_posix = cand_resolved.as_posix()
        except (OSError, ValueError):
            pass
    return norm_posix.lower()


def sanitize_comparative_evidence(
    comparative_evidence: Mapping[str, Any] | None,
    *,
    non_live_flags: Sequence[str],
    normalize_provenance_fn: Callable[..., str],
    provenance_synthetic: str,
    provenance_live: str,
) -> dict[str, Any] | None:
    """Validate standalone comparative evidence, rejecting unevaluated or non-live payloads."""
    if not isinstance(comparative_evidence, Mapping):
        return None
    if (
        comparative_evidence.get("evaluated") is False
        or comparative_evidence.get("comparative_evaluated") is False
    ):
        return None

    def _has_non_live_flag(mapping: Mapping[str, Any]) -> bool:
        return any(mapping.get(flag) for flag in non_live_flags)

    def _has_non_live_provenance(mapping: Mapping[str, Any]) -> bool:
        for key in ("provenance", "source"):
            if key in mapping and mapping.get(key) is not None:
                val = mapping.get(key)
                if normalize_provenance_fn(val, default=provenance_synthetic) != provenance_live:
                    return True
        return False

    def _clean_container(mapping: Mapping[str, Any]) -> tuple[dict[str, Any] | None, bool]:
        if _has_non_live_flag(mapping) or _has_non_live_provenance(mapping):
            return (None, True)
        cleaned = dict(mapping)
        for comp_key in ("comparative_evaluation", "comparative_eval"):
            if comp_key not in cleaned:
                continue
            nested = cleaned[comp_key]
            if not isinstance(nested, Mapping):
                continue
            if _has_non_live_flag(nested) or _has_non_live_provenance(nested):
                return (None, True)
            if nested.get("evaluated") is False:
                cleaned.pop(comp_key, None)
        return (cleaned, False)

    top_clean, rejected = _clean_container(comparative_evidence)
    if rejected or top_clean is None:
        return None
    for nested_key in ("detail", "provenance"):
        nested_val = top_clean.get(nested_key)
        if isinstance(nested_val, Mapping):
            sub_clean, sub_rejected = _clean_container(nested_val)
            if sub_rejected or sub_clean is None:
                return None
            top_clean[nested_key] = sub_clean
    return top_clean


def strip_yaml_scalar(raw: str) -> str:
    """Strip surrounding quotes and trailing inline YAML comments from a scalar."""
    val = raw.strip()
    if not val:
        return ""
    if (val[0] in {"'", '"'}) and len(val) >= 2 and val[-1] == val[0]:
        return val[1:-1].strip()
    if " #" in val:
        val = val.split(" #", 1)[0].strip()
    return val.strip("\"' ")


def parse_expiry_datetime(
    raw: str,
    *,
    permanent_expiry_markers: frozenset[str] | set[str],
    iso_date_only_re: re.Pattern[str],
    iso_datetime_re: re.Pattern[str],
) -> datetime | None:
    """Parse an ISO-8601 date or timestamp into a UTC datetime, or return ``None``."""
    cleaned = raw.strip().strip("\"'`()[]<>,;.")
    if not cleaned:
        return None
    if cleaned.lower() in permanent_expiry_markers:
        return None
    m_date = iso_date_only_re.match(cleaned)
    if m_date:
        try:
            return datetime(
                int(m_date.group(1)),
                int(m_date.group(2)),
                int(m_date.group(3)),
                0,
                0,
                0,
                tzinfo=timezone.utc,
            )
        except ValueError:
            return None
    m_dt = iso_datetime_re.match(cleaned)
    if m_dt:
        iso_str = m_dt.group(1)
        if iso_str.endswith(("Z", "z")):
            iso_str = iso_str[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(iso_str)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def extract_inline_reason(
    line: str,
    inline_reason_plus_expiry_re: re.Pattern[str],
    inline_reason_re: re.Pattern[str],
) -> str:
    """Extract an inline reason annotation from a rule line."""
    m_re = inline_reason_plus_expiry_re.search(line)
    if m_re:
        return m_re.group(1).strip(" \t\"'`()[]")
    m_r = inline_reason_re.search(line)
    if m_r:
        return m_r.group(1).strip(" \t\"'`()[]")
    return ""


def compute_deduped_savings(
    findings: Sequence[Any],
) -> tuple[int, int, int]:
    """Compute ``(lines, chars, tokens)`` saved without double-counting overlapping lines."""
    line_chars: dict[tuple[str, int], float] = {}
    line_tokens: dict[tuple[str, int], float] = {}
    for f in findings:
        start = min(f.line_start, f.line_end)
        end = max(f.line_start, f.line_end)
        span = max(1, end - start + 1)
        per_chars = f.estimated_chars / span
        per_tokens = f.estimated_tokens_saved / span
        for ln in range(start, end + 1):
            key = (f.path, ln)
            if per_chars > line_chars.get(key, 0.0):
                line_chars[key] = per_chars
            if per_tokens > line_tokens.get(key, 0.0):
                line_tokens[key] = per_tokens
    return (
        len(line_chars),
        round(sum(line_chars.values())),
        round(sum(line_tokens.values())),
    )


# ---------------------------------------------------------------------------
# Reflex harvester pure helpers
# ---------------------------------------------------------------------------


def scar_utility_key(
    scar: Mapping[str, Any],
    now_dt: datetime,
    *,
    parse_iso_utc_fn: Callable[[Any], datetime | None],
    extract_scar_id_fn: Callable[[Mapping[str, Any]], str],
) -> tuple[int, float, str]:
    """Compute sortable utility key ``(protected, decayed_score, scar_id)``."""
    sev = str(scar.get("severity") or "P1").upper()
    sev_w = {"P0": 10.0, "P1": 5.0, "P2": 2.0}.get(sev, 5.0)
    prevented = max(0, int(scar.get("prevented_count") or 0))
    hits = max(0, int(scar.get("hit_count") or 0))
    protected = 1 if (sev == "P0" and prevented > 0) else 0
    created_dt = parse_iso_utc_fn(scar.get("created_utc") or scar.get("valid_from")) or now_dt
    age_days = max(0.0, (now_dt - created_dt).total_seconds() / 86400.0)
    score = (sev_w + 2.0 * prevented + hits) / (1.0 + age_days / 30.0)
    return (protected, score, extract_scar_id_fn(scar))


def check_step_safety_text(
    token: str,
    *,
    trivial_noop_commands: frozenset[str] | set[str],
    forbidden_step_patterns: Sequence[tuple[str, re.Pattern[str]]],
) -> str:
    """Return rejection reason if a step token violates safety rules, else empty string."""
    low = token.strip().lower()
    if not low:
        return "empty_step"
    base = os.path.basename(low.split(":", 1)[-1].split()[0])
    if base in trivial_noop_commands or low in trivial_noop_commands:
        return f"trivial_noop:{base}"
    for reason, pat in forbidden_step_patterns:
        if pat.search(token):
            return reason
    return ""


def validate_script_ast_safety(
    source: str,
    *,
    forbidden_ast_imports: frozenset[str] | set[str],
    forbidden_ast_calls: frozenset[str] | set[str],
) -> tuple[bool, str]:
    """Validate candidate script Python AST against forbidden imports/calls/shell=True."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return False, f"ast_syntax_error:{exc}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in forbidden_ast_imports:
                    return False, f"forbidden_import:{alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".", 1)[0]
            if mod in forbidden_ast_imports:
                return False, f"forbidden_import_from:{node.module}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in forbidden_ast_calls:
                return False, f"forbidden_call:{node.func.id}"
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"eval", "exec", "system"}:
                return False, f"forbidden_attr_call:{node.func.attr}"
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    return False, "forbidden_shell_true"
    return True, "ok"


def is_safe_cached_label(
    label: str,
    cache: dict[str, bool],
    check_safety_fn: Callable[[str], str],
) -> bool:
    """Memoized boolean wrapper around a step safety check function."""
    cached = cache.get(label)
    if cached is None:
        cached = not bool(check_safety_fn(label))
        cache[label] = cached
    return cached


def match_single_session_skeletons(
    toks: Sequence[str],
    skels: Sequence[str],
    skel_groups: Sequence[Sequence[str]],
    excludes: Sequence[str],
    skel_safe_cache: dict[str, bool],
    *,
    check_safety_fn: Callable[[str], str],
    max_motif_len: int,
) -> tuple[str, ...] | None:
    """Match a single session's tokens/skeletons against skeleton groups."""
    g0_hit: str | None = None
    g1_hit: str | None = None
    matched_seq: list[str] = []
    has_g1 = len(skel_groups) > 1
    for tok, skel in zip(toks, skels):
        if not skel or (excludes and any(ex in skel for ex in excludes)):
            continue
        in_g0 = any(kw in skel for kw in skel_groups[0])
        in_g1 = has_g1 and any(kw in skel for kw in skel_groups[1])
        if not in_g0 and not in_g1:
            continue
        if not is_safe_cached_label(tok, skel_safe_cache, check_safety_fn) or not is_safe_cached_label(
            skel, skel_safe_cache, check_safety_fn
        ):
            return None
        if in_g0 and g0_hit is None:
            g0_hit = skel
            matched_seq.append(skel)
            continue
        if in_g1 and (g1_hit is None or skel != g0_hit):
            if g1_hit is None:
                g1_hit = skel
            if skel not in matched_seq:
                matched_seq.append(skel)
            continue
        if len(matched_seq) < max_motif_len and skel not in matched_seq:
            matched_seq.append(skel)
    if g0_hit is not None and g1_hit is not None and len(set(matched_seq)) >= 2:
        return tuple(matched_seq[:max_motif_len])
    return None


def match_spec_by_skeletons(
    spec: Mapping[str, Any],
    sessions: Sequence[Sequence[str]],
    session_skels: Sequence[Sequence[str]],
    min_occurrences: int,
    skel_safe_cache: dict[str, bool],
    *,
    check_safety_fn: Callable[[str], str],
    max_motif_len: int,
) -> tuple[tuple[str, ...] | None, int]:
    """Count sessions matching a canonical workflow spec via skeletons."""
    skel_groups = spec.get("skeleton_groups", ())
    if not (skel_groups and sessions and session_skels):
        return None, 0
    excludes = spec.get("exclude_skeleton_substrings", ())
    sess_count = 0
    sample_motif: tuple[str, ...] | None = None
    for toks, skels in zip(sessions, session_skels):
        seq = match_single_session_skeletons(
            toks,
            skels,
            skel_groups,
            excludes,
            skel_safe_cache,
            check_safety_fn=check_safety_fn,
            max_motif_len=max_motif_len,
        )
        if seq is None:
            continue
        sess_count += 1
        if sample_motif is None:
            sample_motif = seq
    if sess_count >= min_occurrences and sample_motif is not None:
        return sample_motif, sess_count
    return None, 0


def match_spec_by_motifs(
    spec: Mapping[str, Any],
    motif_counts: Counter[tuple[str, ...]],
    min_occurrences: int,
    best_motif: tuple[str, ...] | None,
    best_count: int,
) -> tuple[tuple[str, ...] | None, int]:
    """Select the highest-count motif satisfying a workflow spec's groups and keywords."""
    groups = spec["match_groups"]
    keywords = spec.get("keywords", ())
    for motif, count in motif_counts.items():
        if count < min_occurrences or count <= best_count or len(set(motif)) < 2:
            continue
        motif_set = set(motif)
        if not all(bool(motif_set & g) for g in groups):
            continue
        if keywords and not any(kw in tok for kw in keywords for tok in motif):
            continue
        best_count = count
        best_motif = motif
    return best_motif, best_count


def match_canonical_workflows(
    canonical_workflows: Sequence[dict[str, Any]],
    builtin_fleet_skill_ids: frozenset[str] | set[str],
    motif_counts: Counter[tuple[str, ...]],
    min_occurrences: int,
    *,
    sessions: Sequence[Sequence[str]] = (),
    session_skels: Sequence[Sequence[str]] = (),
    check_safety_fn: Callable[[str], str],
    max_motif_len: int,
) -> list[tuple[dict[str, Any], tuple[str, ...], int]]:
    """Match discovered motifs and session skeletons against canonical workflow specs."""
    matched: list[tuple[dict[str, Any], tuple[str, ...], int]] = []
    skel_safe_cache: dict[str, bool] = {}

    for spec in canonical_workflows:
        if str(spec["skill_id"]) in builtin_fleet_skill_ids:
            continue
        best_motif, best_count = match_spec_by_skeletons(
            spec,
            sessions,
            session_skels,
            min_occurrences,
            skel_safe_cache,
            check_safety_fn=check_safety_fn,
            max_motif_len=max_motif_len,
        )
        best_motif, best_count = match_spec_by_motifs(
            spec, motif_counts, min_occurrences, best_motif, best_count
        )
        if best_motif is not None:
            matched.append((spec, best_motif, best_count))
    return matched
