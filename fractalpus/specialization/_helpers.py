"""Internal helper utilities for specialization modules (L1)."""

from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Collection, Mapping, Sequence
import uuid

from .constants import MAX_RATIONALE_CHARS, _TOKEN_RE

_TELEMETRY_LAST_EMIT: dict[str, float] = {}
_TELEMETRY_THROTTLE_S = 1.0


def _resolve_telemetry_repo_root(repo_root: Path | str | None = None) -> Path | None:
    """Resolve an existing repo root with a live ``.ops/`` directory without side effects."""
    if repo_root is not None:
        root = Path(repo_root).expanduser().resolve()
        return root if (root / ".ops").is_dir() else None
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        ops_path = Path(env_ops).expanduser().resolve()
        if ops_path.is_dir() and ops_path.name == ".ops":
            return ops_path.parent
    root = _repo_root()
    return root if (root / ".ops").is_dir() else None


def _emit_specialization_capability_receipt(
    capability_id: str,
    *,
    effective: bool,
    detail: Mapping[str, Any],
    repo_root: Path | str | None = None,
    throttle_key: str | None = None,
) -> None:
    """Emit canonical live_execution capability ledger events for specialization organs (fail-open)."""
    target_root = _resolve_telemetry_repo_root(repo_root)
    if target_root is None:
        return
    if throttle_key is not None and repo_root is None:
        now_m = time.monotonic()
        last = _TELEMETRY_LAST_EMIT.get(throttle_key, 0.0)
        if now_m - last < _TELEMETRY_THROTTLE_S:
            return
        _TELEMETRY_LAST_EMIT[throttle_key] = now_m
    try:
        from fractalpus.capability_discovery import record_capability_event

        exec_id = f"spec_{uuid.uuid4().hex[:16]}"
        payload = dict(detail)
        inv = record_capability_event(
            target_root,
            stage="invoked",
            capability_id=capability_id,
            execution_id=exec_id,
            provenance="live_execution",
            detail=payload,
        )
        if effective:
            parent_id = inv.get("event_id") if isinstance(inv, Mapping) else None
            record_capability_event(
                target_root,
                stage="effective",
                capability_id=capability_id,
                execution_id=exec_id,
                parent_event_id=parent_id,
                provenance="live_execution",
                detail=payload,
            )
    except Exception:
        return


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
    repo_root: Path | str | None = None,
) -> float:
    """Deterministic lexical and task-family fit score in [0.0, 1.0]."""
    t0 = time.perf_counter()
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
    score = _clamp(fit, 0.0, 1.0)
    _emit_specialization_capability_receipt(
        "organ:specialization_selector",
        effective=score > 0.0,
        detail={
            "organ": "specialization_selector",
            "action": "_local_fit_score",
            "task_family": task_family_norm or "general",
            "fit_score": round(score, 4),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        },
        repo_root=repo_root,
        throttle_key=f"local_fit:{task_family_norm or 'general'}",
    )
    return score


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


_DEFAULT_GENERIC_DIRS: frozenset[str] = frozenset({
    "src",
    "lib",
    "app",
    "apps",
    "pkg",
    "packages",
    "crates",
    "tests",
    "test",
    "docs",
    "doc",
    "scripts",
    "tools",
    "config",
    "configs",
    "internal",
    "cmd",
    "include",
    "bin",
    "assets",
    "static",
    "public",
    "examples",
})

_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _has_unsupported_brace_syntax(pattern: str) -> bool:
    """Return True if ``pattern`` uses glob brace-expansion or malformed braces.

    Allows literal balanced single-segment brace names such as Windows GUID
    filenames (``{2D1F857F-C197-4CAA-A777-1152E79ACFA4} - OProcSessId.dat``) or
    path template segments (``routes/{id}/index.ts``), while still rejecting
    multi-branch alternation (``{a,b}``), sequence ranges (``{1..5}``), nested
    braces (``{a,{b,c}}``), empty braces (``{}``), cross-segment braces
    (``{a/b}``), and unbalanced ``{`` or ``}``.
    """
    if "{" not in pattern and "}" not in pattern:
        return False
    open_idx = -1
    for idx, ch in enumerate(pattern):
        if ch == "{":
            if open_idx != -1:
                return True  # Nested brace syntax
            open_idx = idx
        elif ch == "}":
            if open_idx == -1:
                return True  # Unmatched closing brace
            inner = pattern[open_idx + 1 : idx]
            if not inner or "," in inner or ".." in inner or "/" in inner:
                return True
            open_idx = -1
    return open_idx != -1


def _normalize_owned_glob(glob_str: str) -> str:
    """Preserve path case and reject glob brace-expansion syntax the segment matcher cannot model."""
    s = str(glob_str or "").strip().replace("\\", "/")
    if _has_unsupported_brace_syntax(s):
        raise ValueError(f"Unsupported brace syntax in ownership glob {glob_str!r}")
    while s.startswith("./") or s.startswith("/"):
        if s.startswith("./"):
            s = s[2:]
        else:
            s = s[1:]
    while "//" in s:
        s = s.replace("//", "/")
    return s


def _normalize_glob_for_overlap(glob_str: str) -> str:
    return _normalize_owned_glob(glob_str).lower()


@lru_cache(maxsize=4096)
def _parse_segment_tokens(seg: str) -> tuple[tuple[str, Any], ...]:
    """Parse a single path-segment glob into NFA/DP tokens."""
    tokens: list[tuple[str, Any]] = []
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if ch == "*":
            if not tokens or tokens[-1][0] != "star":
                tokens.append(("star", None))
            i += 1
        elif ch == "?":
            tokens.append(("any", None))
            i += 1
        elif ch == "[":
            j = i + 1
            neg = False
            if j < n and seg[j] in ("!", "^"):
                neg = True
                j += 1
            if j < n and seg[j] == "]":
                j += 1
            while j < n and seg[j] != "]":
                j += 1
            if j >= n:
                tokens.append(("lit", "["))
                i += 1
            else:
                body = seg[i + 1 + (1 if neg else 0) : j]
                chars: set[str] = set()
                k = 0
                blen = len(body)
                while k < blen:
                    if k + 2 < blen and body[k + 1] == "-":
                        lo, hi = ord(body[k]), ord(body[k + 2])
                        if lo <= hi:
                            for code in range(lo, hi + 1):
                                c = chr(code)
                                if c != "/":
                                    chars.add(c)
                        k += 3
                    else:
                        if body[k] != "/":
                            chars.add(body[k])
                        k += 1
                tokens.append(("cls", (neg, frozenset(chars))))
                i = j + 1
        else:
            tokens.append(("lit", ch))
            i += 1
    return tuple(tokens)


def _char_token_nonempty(tok: tuple[str, Any]) -> bool:
    kind, val = tok
    if kind in ("any", "lit"):
        return True
    if kind == "cls":
        neg, chars = val
        return True if neg else bool(chars)
    return False


def _char_tokens_overlap(tok_a: tuple[str, Any], tok_b: tuple[str, Any]) -> bool:
    ka, va = tok_a
    kb, vb = tok_b
    if ka == "any":
        return _char_token_nonempty(tok_b)
    if kb == "any":
        return _char_token_nonempty(tok_a)
    if ka == "lit" and kb == "lit":
        return va == vb
    if ka == "lit" and kb == "cls":
        neg, chars = vb
        return (va not in chars) if neg else (va in chars)
    if ka == "cls" and kb == "lit":
        neg, chars = va
        return (vb not in chars) if neg else (vb in chars)
    if ka == "cls" and kb == "cls":
        neg_a, chars_a = va
        neg_b, chars_b = vb
        if neg_a and neg_b:
            return True
        if neg_a and not neg_b:
            return bool(chars_b - chars_a)
        if not neg_a and neg_b:
            return bool(chars_a - chars_b)
        return bool(chars_a & chars_b)
    return False


@lru_cache(maxsize=4096)
def _segments_overlap(seg_a: str, seg_b: str) -> bool:
    """Return True iff two single-segment glob patterns share at least one matching segment."""
    if seg_a == seg_b:
        return True
    ta = _parse_segment_tokens(seg_a)
    tb = _parse_segment_tokens(seg_b)
    m, n = len(ta), len(tb)

    @lru_cache(maxsize=None)
    def dp(i: int, j: int) -> bool:
        if i == m and j == n:
            return True
        if i < m and ta[i][0] == "star":
            if dp(i + 1, j):
                return True
            if j < n and (tb[j][0] == "star" or _char_token_nonempty(tb[j])):
                return dp(i, j + 1)
            return False
        if j < n and tb[j][0] == "star":
            if dp(i, j + 1):
                return True
            if i < m and _char_token_nonempty(ta[i]):
                return dp(i + 1, j)
            return False
        if i == m or j == n:
            return False
        if _char_tokens_overlap(ta[i], tb[j]):
            return dp(i + 1, j + 1)
        return False

    return dp(0, 0)


@lru_cache(maxsize=4096)
def _glob_to_segments(norm_glob: str) -> tuple[str, ...]:
    if not norm_glob:
        return ()
    trailing_dir = norm_glob.endswith("/")
    raw_parts = [p for p in norm_glob.rstrip("/").split("/") if p]
    if trailing_dir:
        raw_parts.append("**")
    collapsed: list[str] = []
    for part in raw_parts:
        if part == "**" and collapsed and collapsed[-1] == "**":
            continue
        collapsed.append(part)
    return tuple(collapsed)


@lru_cache(maxsize=4096)
def _segment_lists_overlap(
    segs_a: tuple[str, ...], segs_b: tuple[str, ...]
) -> bool:
    m, n = len(segs_a), len(segs_b)

    @lru_cache(maxsize=None)
    def dp(i: int, j: int) -> bool:
        if i == m and j == n:
            return True
        if i < m and segs_a[i] == "**":
            if dp(i + 1, j):
                return True
            if j < n:
                return dp(i, j + 1)
            return False
        if j < n and segs_b[j] == "**":
            if dp(i, j + 1):
                return True
            if i < m:
                return dp(i + 1, j)
            return False
        if i == m or j == n:
            return False
        if _segments_overlap(segs_a[i], segs_b[j]):
            return dp(i + 1, j + 1)
        return False

    return dp(0, 0)


def _globs_overlap(glob_a: str, glob_b: str) -> bool:
    """Return True iff two POSIX path globs can match a common path."""
    a = _normalize_glob_for_overlap(glob_a)
    b = _normalize_glob_for_overlap(glob_b)
    if not a or not b:
        return False
    if a == b:
        return True
    segs_a = _glob_to_segments(a)
    segs_b = _glob_to_segments(b)
    if not segs_a or not segs_b:
        return False
    return _segment_lists_overlap(segs_a, segs_b)


def _normalize_relative_posix_file(path_str: str) -> str:
    s = str(path_str or "").strip().replace("\\", "/")
    while s.startswith("./") or s.startswith("/"):
        if s.startswith("./"):
            s = s[2:]
        else:
            s = s[1:]
    while "//" in s:
        s = s.replace("//", "/")
    s = s.rstrip("/")
    if not s or s == ".":
        return ""
    return s


def _slugify_bucket_key(key: str) -> str:
    slug = _SLUG_NON_ALNUM_RE.sub("-", key.lower()).strip("-")
    return slug or "root"


def partition_files_into_disjoint_globs(
    files: Sequence[str],
    *,
    generic_dirs: Collection[str] | None = None,
    prefix_label: str = "builder",
    default_fallback: tuple[str, tuple[str, ...]] | None = None,
    repo_root: Path | str | None = None,
) -> list[tuple[str, tuple[str, ...]]]:
    """Partition relative file paths into strictly disjoint (slot_label, globs) buckets."""
    t0 = time.perf_counter()
    raw_norm: list[str] = []
    for f in files:
        rel = _normalize_relative_posix_file(f)
        if rel:
            raw_norm.append(rel)

    # Deduplicate deterministically (case-insensitively to match _globs_overlap)
    dedup_by_lower: dict[str, str] = {}
    for rel in sorted(set(raw_norm)):
        low = rel.lower()
        if low not in dedup_by_lower:
            dedup_by_lower[low] = rel
    norm_files = sorted(dedup_by_lower.values())

    if not norm_files:
        return [default_fallback] if default_fallback is not None else []

    generic_set: frozenset[str] = (
        _DEFAULT_GENERIC_DIRS
        if generic_dirs is None
        else frozenset(
            str(d).strip().strip("/").lower() for d in generic_dirs if str(d).strip()
        )
    )

    # First pass: identify generic top-level dirs that have deeper subdirectory buckets
    dirs_with_deeper_buckets: set[str] = set()
    for rel in norm_files:
        parts = rel.split("/")
        if len(parts) >= 3 and parts[0].lower() in generic_set:
            dirs_with_deeper_buckets.add(parts[0].lower())

    # Second pass: assign each file to exactly one bucket
    # bucket_id (lowercased) -> {"display_key": str, "files": list[str], "wildcard": str | None}
    buckets: dict[str, dict[str, Any]] = {}

    def _add_to_bucket(bucket_key: str, rel_file: str, wildcard: str | None) -> None:
        bid = bucket_key.lower()
        entry = buckets.get(bid)
        if entry is None:
            entry = {
                "display_key": bucket_key,
                "files": [],
                "wildcard": wildcard,
            }
            buckets[bid] = entry
        elif wildcard is None:
            # Explicit concrete-file mode takes precedence
            entry["wildcard"] = None
        entry["files"].append(rel_file)

    for rel in norm_files:
        parts = rel.split("/")
        if len(parts) == 1:
            _add_to_bucket(rel, rel, None)
        elif len(parts) == 2:
            top = parts[0]
            if top.lower() in dirs_with_deeper_buckets:
                _add_to_bucket(top, rel, None)
            else:
                _add_to_bucket(top, rel, f"{top}/**")
        else:
            top = parts[0]
            if top.lower() in generic_set:
                sub_key = f"{top}/{parts[1]}"
                _add_to_bucket(sub_key, rel, f"{sub_key}/**")
            else:
                _add_to_bucket(top, rel, f"{top}/**")

    # Build initial ordered bucket list
    ordered_bids = sorted(buckets.keys())
    bucket_globs: dict[str, tuple[str, ...]] = {}
    for bid in ordered_bids:
        entry = buckets[bid]
        wc = entry["wildcard"]
        if wc is not None:
            bucket_globs[bid] = (wc,)
        else:
            bucket_globs[bid] = tuple(sorted(entry["files"]))

    # Multi-level ancestor/descendant safety pass:
    # If any bucket's wildcard glob P/** overlaps another bucket's glob,
    # replace the ancestor bucket's wildcard with its explicit sorted concrete files.
    changed = True
    while changed:
        changed = False
        for i, bid_a in enumerate(ordered_bids):
            globs_a = bucket_globs[bid_a]
            if len(globs_a) != 1 or not globs_a[0].endswith("/**"):
                continue
            prefix_a = globs_a[0][:-3].lower()
            for j, bid_b in enumerate(ordered_bids):
                if i == j:
                    continue
                globs_b = bucket_globs[bid_b]
                overlaps = any(
                    _globs_overlap(globs_a[0], gb) for gb in globs_b
                )
                if not overlaps:
                    continue
                # Determine if bid_a is an ancestor of bid_b (or if bid_b is concrete)
                b_is_deeper_wildcard = (
                    len(globs_b) == 1
                    and globs_b[0].endswith("/**")
                    and globs_b[0][:-3].lower().startswith(prefix_a + "/")
                )
                a_is_deeper_wildcard = (
                    len(globs_b) == 1
                    and globs_b[0].endswith("/**")
                    and prefix_a.startswith(globs_b[0][:-3].lower() + "/")
                )
                if b_is_deeper_wildcard or not a_is_deeper_wildcard:
                    bucket_globs[bid_a] = tuple(sorted(buckets[bid_a]["files"]))
                    changed = True
                    break

    # Generate deterministic unique slot labels
    prefix = str(prefix_label or "builder").strip() or "builder"
    used_labels: set[str] = set()
    result: list[tuple[str, tuple[str, ...]]] = []
    for bid in ordered_bids:
        slug = _slugify_bucket_key(buckets[bid]["display_key"])
        base_label = f"{prefix}-{slug}"
        label = base_label
        suffix_idx = 2
        while label in used_labels:
            label = f"{base_label}-{suffix_idx}"
            suffix_idx += 1
        used_labels.add(label)
        result.append((label, bucket_globs[bid]))

    ok, err = _verify_disjoint_globs(result)
    if not ok:
        raise ValueError(
            f"partition_files_into_disjoint_globs failed disjointness verification: {err}"
        )
    literal_brace_files = sum(1 for rel in norm_files if "{" in rel or "}" in rel)
    _emit_specialization_capability_receipt(
        "organ:specialization",
        effective=bool(result),
        detail={
            "organ": "specialization",
            "action": "partition_files_into_disjoint_globs",
            "file_count": len(norm_files),
            "bucket_count": len(result),
            "literal_brace_files": literal_brace_files,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        },
        repo_root=repo_root,
    )
    return result


def validate_squad_blueprint_disjointness(
    blueprint: Any,
    *,
    repo_root: Path | str | None = None,
) -> tuple[bool, list[str]]:
    """Validate that all write-capable members in a squad blueprint have disjoint owned_globs."""
    t0 = time.perf_counter()
    if blueprint is None:
        return (True, [])
    raw_members = (
        blueprint.get("members")
        if isinstance(blueprint, Mapping)
        else getattr(blueprint, "members", None)
    )
    if not raw_members:
        return (True, [])

    errors: list[str] = []
    write_members: list[tuple[str, tuple[str, ...]]] = []
    for idx, member in enumerate(raw_members):
        if isinstance(member, Mapping):
            read_only = bool(member.get("read_only", False))
            globs = _as_str_tuple(member.get("owned_globs"))
            label = str(
                member.get("slot_suffix")
                or member.get("role")
                or member.get("base_role")
                or f"member_{idx}"
            )
        else:
            read_only = bool(getattr(member, "read_only", False))
            globs = _as_str_tuple(getattr(member, "owned_globs", ()))
            label = str(
                getattr(member, "slot_suffix", "")
                or getattr(member, "base_role", "")
                or f"member_{idx}"
            )
        if read_only or not globs:
            continue
        try:
            normalized = tuple(_normalize_owned_glob(g) for g in globs)
        except ValueError as exc:
            errors.append(f"Invalid owned_globs for member {label!r}: {exc}")
            continue
        write_members.append((label, normalized))

    for i in range(len(write_members)):
        label_a, globs_a = write_members[i]
        for j in range(i + 1, len(write_members)):
            label_b, globs_b = write_members[j]
            for ga in globs_a:
                for gb in globs_b:
                    if _globs_overlap(ga, gb):
                        errors.append(
                            f"Overlapping owned_globs between member {label_a!r} ({ga!r}) "
                            f"and member {label_b!r} ({gb!r})"
                        )
    ok = len(errors) == 0
    if write_members:
        _emit_specialization_capability_receipt(
            "organ:specialization",
            effective=ok,
            detail={
                "organ": "specialization",
                "action": "validate_squad_blueprint_disjointness",
                "write_member_count": len(write_members),
                "error_count": len(errors),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            },
            repo_root=repo_root,
        )
    return (ok, errors)


def validate_all_registered_squads(
    squads: Sequence[Any],
) -> dict[str, Any]:
    """Validate owned_globs disjointness across all registered squad blueprints."""
    valid_count = 0
    errors_by_squad: dict[str, list[str]] = {}
    for idx, sq in enumerate(squads):
        raw_id = (
            sq.get("squad_id")
            if isinstance(sq, Mapping)
            else getattr(sq, "squad_id", None)
        )
        squad_id = str(raw_id).strip() if raw_id else f"squad_{idx}"
        ok, errs = validate_squad_blueprint_disjointness(sq)
        if ok:
            valid_count += 1
        else:
            key = squad_id
            if key in errors_by_squad:
                key = f"{squad_id}#{idx}"
            errors_by_squad[key] = errs

    return {
        "ok": len(errors_by_squad) == 0,
        "total": len(squads),
        "valid_count": valid_count,
        "invalid_count": len(errors_by_squad),
        "warning_count": sum(len(v) for v in errors_by_squad.values()),
        "errors_by_squad": errors_by_squad,
    }


def _verify_disjoint_globs(
    glob_sets: Sequence[tuple[str, Sequence[str]]],
) -> tuple[bool, str]:
    """Verify strictly disjoint owned_globs across named write-capable entries."""
    seen: list[tuple[str, str]] = []
    for owner, globs in glob_sets:
        for g in globs:
            try:
                norm = _normalize_glob_for_overlap(g)
            except ValueError as exc:
                return False, f"Invalid owned_globs for {owner!r}: {exc}"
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
