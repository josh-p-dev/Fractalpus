"""Pure anchor-extraction, digest, and text-matching helpers extracted from
``fractalpus.consolidation.lossless_handoff_compressor`` (GY-3 #9224).

Pure Python 3.10+ stdlib implementation with zero circular imports into
``fractalpus.consolidation``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

ANCHOR_CATEGORIES: tuple[str, ...] = (
    "founder_rulings",
    "uuids",
    "commit_shas",
    "issue_pr_refs",
    "file_paths",
    "exit_codes",
    "tensions_and_hedges",
)

# ---------------------------------------------------------------------------
# Pre-compiled patterns & structured key sets
# ---------------------------------------------------------------------------

_FOUNDER_KEYS = frozenset(
    {
        "stop_condition",
        "stop_conditions",
        "founder_ruling",
        "founder_rulings",
        "founder_directive",
        "founder_directives",
        "non_negotiable",
        "non_negotiables",
        "rulings",
        "invariants",
    }
)

_COMMIT_KEYS = frozenset(
    {
        "commit",
        "commit_sha",
        "head_sha",
        "base_sha",
        "merge_sha",
        "parent_commit",
        "rev",
        "revision",
        "sha",
    }
)

_ISSUE_PR_KEYS = frozenset(
    {
        "issue",
        "issue_number",
        "pr",
        "pr_number",
        "epic",
        "epic_number",
    }
)

_EXIT_CODE_KEYS = frozenset(
    {
        "exit_code",
        "returncode",
        "return_code",
        "rc",
    }
)

_TENSION_KEYS = frozenset(
    {
        "tensions",
        "unresolved_tensions",
        "disagreements",
        "blockers",
        "open_questions",
        "risks",
        "hedges",
        "falsified",
        "falsified_paths",
        "falsified_hypotheses",
        "rejected_paths",
        "dead_ends",
        "caveats",
        "uncertainties",
        "competing_views",
        "dissent",
    }
)

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)

_HEX_7_40_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_HAS_DIGIT_RE = re.compile(r"[0-9]")
_HAS_HEX_ALPHA_RE = re.compile(r"[a-fA-F]")

_COMMIT_LABEL_RE = re.compile(
    r"(?i)\b(?:commit_sha|merge_commit|parent_commit|commit|sha1|sha|head|base|revision|rev|tip|hash)"
    r"(?:\s*[:=]\s*|\s+)`?([0-9a-fA-F]{7,40})(?![0-9a-fA-F])"
)

_ISSUE_PR_RE = re.compile(
    r"(?<![A-Za-z0-9_&#])(?:(?:PR|Issue|Closes|Fixes|Part of|Resolves)\s+)?#([1-9]\d{0,6})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

_WINDOWS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:\\(?:[A-Za-z0-9._-]+\\)+[A-Za-z0-9._-]+"
)

_POSIX_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.-])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\.[A-Za-z0-9]+"
)

_REL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/\\.-])(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\."
    r"(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|rs|blood|md|json|jsonl|toml|ya?ml|"
    r"sh|ps1|bat|cmd|sql|txt|cfg|ini|html|css|xml|csv|lock|go|java|c|cpp|h|hpp)\b"
)

_EXIT_CODE_RE = re.compile(
    r"(?i)(?:\b(?:exit[_\s]+code|exit\s+status|return[_\s]+code|returncode)(?:\s*[:=]\s*|\s+)|\brc\s*=\s*)(-?\d+)\b"
)

_FOUNDER_MARKERS: tuple[str, ...] = (
    "[founder_ruling]",
    "[stop_condition]",
    "stop_condition:",
    "stop_condition=",
    "founder ruling:",
    "founder ruling=",
    "founder directive:",
    "founder directive=",
    "founder invariant:",
    "founder invariant=",
    "founder decision:",
    "founder decision=",
    "founder mandate:",
    "founder mandate=",
    "ruling:",
    "ruling=",
    "non-negotiable:",
    "non-negotiable=",
    "non negotiable:",
    "non negotiable=",
)

_TENSION_MARKERS: tuple[str, ...] = (
    "[tension]",
    "[blocker]",
    "[falsified]",
    "[hedge]",
    "[disagreement]",
    "[unverified]",
    "[open_question]",
    "tension:",
    "tension=",
    "unresolved:",
    "unresolved=",
    "unresolved tension",
    "disagreement:",
    "disagreement=",
    "blocker:",
    "blocker=",
    "blocked by:",
    "blocked by=",
    "falsified path:",
    "falsified path=",
    "falsified:",
    "falsified=",
    "rejected:",
    "rejected=",
    "caveat:",
    "caveat=",
    "hedge:",
    "hedge=",
    "uncertainty:",
    "uncertainty=",
    "competing view:",
    "competing view=",
    "dissent:",
    "dissent=",
    "open question:",
    "open question=",
    "unverified:",
    "unverified=",
    "disputed:",
    "disputed=",
    "not yet verified",
    "remains contested",
    "cannot confirm",
    "hypothesized but",
    "contradicts",
    "needs live verification",
    "might be",
    "trade-off",
)

_TRAILING_PATH_PUNCT = ".,;:!?)'\""

_WS_COLLAPSE_RE = re.compile(r"\s+")
_NOISE_LINE_RE = re.compile(r"^[\s\-_=*~`#|:;,.+]+$")
_BOILERPLATE_SUBSTRINGS = (
    "heartbeat",
    "polling status",
    "waiting for notification",
    "still running",
    "noop tick",
    "debug keepalive",
    "progress update: 0%",
)


# ---------------------------------------------------------------------------
# Line classification & normalization helpers
# ---------------------------------------------------------------------------


def _is_founder_ruling_line(line: str) -> bool:
    low = line.lower()
    return any(marker in low for marker in _FOUNDER_MARKERS)


def _is_tension_or_hedge_line(line: str) -> bool:
    low = line.lower()
    return any(marker in low for marker in _TENSION_MARKERS)


def _empty_anchors() -> dict[str, list[str]]:
    return {cat: [] for cat in ANCHOR_CATEGORIES}


def _collapse_ws(text: str) -> str:
    return _WS_COLLAPSE_RE.sub(" ", text).strip()


def _normalize_path_token(raw: str) -> str:
    cleaned = raw.rstrip(_TRAILING_PATH_PUNCT)
    return cleaned


def _is_valid_free_text_sha(token: str) -> bool:
    if not _HEX_7_40_RE.fullmatch(token):
        return False
    if not _HAS_DIGIT_RE.search(token):
        return False
    if len(token) < 12 and not _HAS_HEX_ALPHA_RE.search(token):
        return False
    return True


def _is_valid_structured_sha(token: str) -> bool:
    return bool(_HEX_7_40_RE.fullmatch(token) and _HAS_DIGIT_RE.search(token))


def _mask_uuid_spans(text: str) -> str:
    if "-" not in text:
        return text
    return _UUID_RE.sub(lambda m: " " * (m.end() - m.start()), text)


def _source_to_text_and_bytes(
    source: str | bytes | Path | Mapping[str, Any],
) -> tuple[str, int, Any]:
    """Return ``(text_repr, source_bytes, parsed_obj_or_None)``."""
    if isinstance(source, Path):
        raw_bytes = source.read_bytes()
        text = raw_bytes.decode("utf-8", errors="replace")
        return text, len(raw_bytes), None
    if isinstance(source, (bytes, bytearray)):
        raw_bytes = bytes(source)
        text = raw_bytes.decode("utf-8", errors="replace")
        return text, len(raw_bytes), None
    if isinstance(source, Mapping):
        text = json.dumps(dict(source), ensure_ascii=False, separators=(",", ":"))
        return text, len(text.encode("utf-8")), dict(source)
    if isinstance(source, str):
        return source, len(source.encode("utf-8")), None
    raise TypeError(f"Unsupported source type: {type(source).__name__}")


# ---------------------------------------------------------------------------
# Free-text & structured extraction
# ---------------------------------------------------------------------------


def _extract_from_free_text(
    text: str,
    *,
    founder_seen: set[str],
    founder_out: list[str],
    uuid_seen: set[str],
    uuid_out: list[str],
    sha_seen: set[str],
    sha_out: list[str],
    issue_set: set[int],
    path_set: set[str],
    exit_set: set[int],
    tension_seen: set[str],
    tension_out: list[str],
) -> None:
    if not text:
        return

    # 1. UUIDs (extract before masking for SHA scan)
    if "-" in text:
        for match in _UUID_RE.finditer(text):
            val = match.group(0)
            low = val.lower()
            if low not in uuid_seen:
                uuid_seen.add(low)
                uuid_out.append(val)

    # 2. Commit SHAs (mask UUID spans first)
    masked = _mask_uuid_spans(text)
    for match in _COMMIT_LABEL_RE.finditer(masked):
        candidate = match.group(1)
        if _is_valid_free_text_sha(candidate):
            low = candidate.lower()
            if low not in sha_seen:
                sha_seen.add(low)
                sha_out.append(candidate)

    # 3. Issue / PR refs
    if "#" in text:
        for match in _ISSUE_PR_RE.finditer(text):
            num = int(match.group(1))
            if num > 0:
                issue_set.add(num)

    # 4. File paths (Windows, POSIX absolute, relative repo paths)
    if "\\" in text:
        for match in _WINDOWS_PATH_RE.finditer(text):
            tok = _normalize_path_token(match.group(0))
            if tok:
                path_set.add(tok)
    if "/" in text:
        for match in _POSIX_PATH_RE.finditer(text):
            tok = _normalize_path_token(match.group(0))
            if tok:
                path_set.add(tok)
        for match in _REL_PATH_RE.finditer(text):
            tok = _normalize_path_token(match.group(0))
            if tok:
                path_set.add(tok)

    # 5. Exit codes
    for match in _EXIT_CODE_RE.finditer(text):
        exit_set.add(int(match.group(1)))

    # 6. Line-level founder rulings and tensions/hedges
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _is_founder_ruling_line(line):
            normalized = _collapse_ws(line)
            if normalized not in founder_seen:
                founder_seen.add(normalized)
                founder_out.append(normalized)
        if _is_tension_or_hedge_line(line):
            normalized = _collapse_ws(line)
            if normalized not in tension_seen:
                tension_seen.add(normalized)
                tension_out.append(normalized)


def _walk_structured(
    obj: Any,
    *,
    founder_seen: set[str],
    founder_out: list[str],
    uuid_seen: set[str],
    uuid_out: list[str],
    sha_seen: set[str],
    sha_out: list[str],
    issue_set: set[int],
    path_set: set[str],
    exit_set: set[int],
    tension_seen: set[str],
    tension_out: list[str],
) -> None:
    if isinstance(obj, Mapping):
        for raw_key, value in obj.items():
            key = str(raw_key).strip().lower()

            if key in _FOUNDER_KEYS:
                _collect_verbatim_entries(value, founder_seen, founder_out)
            if key in _TENSION_KEYS:
                _collect_verbatim_entries(value, tension_seen, tension_out)
            if key in _COMMIT_KEYS:
                _collect_structured_shas(value, sha_seen, sha_out)
            if key in _ISSUE_PR_KEYS:
                _collect_structured_issues(value, issue_set)
            if key in _EXIT_CODE_KEYS:
                _collect_structured_exit_codes(value, exit_set)

            _walk_structured(
                value,
                founder_seen=founder_seen,
                founder_out=founder_out,
                uuid_seen=uuid_seen,
                uuid_out=uuid_out,
                sha_seen=sha_seen,
                sha_out=sha_out,
                issue_set=issue_set,
                path_set=path_set,
                exit_set=exit_set,
                tension_seen=tension_seen,
                tension_out=tension_out,
            )
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _walk_structured(
                item,
                founder_seen=founder_seen,
                founder_out=founder_out,
                uuid_seen=uuid_seen,
                uuid_out=uuid_out,
                sha_seen=sha_seen,
                sha_out=sha_out,
                issue_set=issue_set,
                path_set=path_set,
                exit_set=exit_set,
                tension_seen=tension_seen,
                tension_out=tension_out,
            )
    elif isinstance(obj, str):
        _extract_from_free_text(
            obj,
            founder_seen=founder_seen,
            founder_out=founder_out,
            uuid_seen=uuid_seen,
            uuid_out=uuid_out,
            sha_seen=sha_seen,
            sha_out=sha_out,
            issue_set=issue_set,
            path_set=path_set,
            exit_set=exit_set,
            tension_seen=tension_seen,
            tension_out=tension_out,
        )


def _collect_verbatim_entries(value: Any, seen: set[str], out: list[str]) -> None:
    if isinstance(value, str):
        cleaned = _collapse_ws(value)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_verbatim_entries(item, seen, out)
    elif isinstance(value, Mapping):
        for _k, v in value.items():
            if isinstance(v, str):
                cleaned = _collapse_ws(v)
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    out.append(cleaned)
            else:
                _collect_verbatim_entries(v, seen, out)
    elif value is not None and not isinstance(value, bool):
        cleaned = _collapse_ws(str(value))
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)


def _collect_structured_shas(value: Any, seen: set[str], out: list[str]) -> None:
    if isinstance(value, str):
        cand = value.strip()
        if _is_valid_structured_sha(cand):
            low = cand.lower()
            if low not in seen:
                seen.add(low)
                out.append(cand)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_structured_shas(item, seen, out)


def _collect_structured_issues(value: Any, issue_set: set[int]) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        if value > 0:
            issue_set.add(value)
    elif isinstance(value, str):
        stripped = value.strip()
        stripped = stripped.removeprefix("#")
        if stripped.isdigit():
            num = int(stripped)
            if num > 0:
                issue_set.add(num)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_structured_issues(item, issue_set)


def _collect_structured_exit_codes(value: Any, exit_set: set[int]) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        exit_set.add(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"-?\d+", stripped):
            exit_set.add(int(stripped))
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_structured_exit_codes(item, exit_set)


# ---------------------------------------------------------------------------
# Public anchor extraction, normalization, and digest
# ---------------------------------------------------------------------------


def extract_irreducible_anchors(
    source: str | bytes | Path | Mapping[str, Any],
) -> dict[str, list[str]]:
    """Extract all 7 categories of irreducible anchors from ``source``.

    Supports plain text / markdown / JSON / JSONL strings & bytes, ``Path``,
    and ``Mapping`` (e.g. ``SHIFT_HANDOFF.json``).
    """
    text, _size, parsed_obj = _source_to_text_and_bytes(source)

    founder_seen: set[str] = set()
    founder_out: list[str] = []
    uuid_seen: set[str] = set()
    uuid_out: list[str] = []
    sha_seen: set[str] = set()
    sha_out: list[str] = []
    issue_set: set[int] = set()
    path_set: set[str] = set()
    exit_set: set[int] = set()
    tension_seen: set[str] = set()
    tension_out: list[str] = []

    kwargs = dict(
        founder_seen=founder_seen,
        founder_out=founder_out,
        uuid_seen=uuid_seen,
        uuid_out=uuid_out,
        sha_seen=sha_seen,
        sha_out=sha_out,
        issue_set=issue_set,
        path_set=path_set,
        exit_set=exit_set,
        tension_seen=tension_seen,
        tension_out=tension_out,
    )

    if parsed_obj is not None:
        _walk_structured(parsed_obj, **kwargs)
    else:
        stripped = text.strip()
        handled_json = False
        if stripped and stripped[0] in "{[":
            try:
                loaded = json.loads(stripped)
            except json.JSONDecodeError:
                loaded = None
            if isinstance(loaded, (Mapping, list)):
                _walk_structured(loaded, **kwargs)
                handled_json = True

        if not handled_json:
            lines = text.splitlines()
            if len(lines) > 1 and any(
                ln.lstrip().startswith("{") for ln in lines[:20]
            ):
                parsed_any = False
                for ln in lines:
                    s = ln.strip()
                    if not s:
                        continue
                    if s[0] in "{[":
                        try:
                            item = json.loads(s)
                            _walk_structured(item, **kwargs)
                            parsed_any = True
                            continue
                        except json.JSONDecodeError:
                            pass
                    _extract_from_free_text(ln, **kwargs)
                if not parsed_any:
                    pass
            else:
                _extract_from_free_text(text, **kwargs)

    return {
        "founder_rulings": founder_out,
        "uuids": sorted(uuid_out, key=lambda s: s.lower()),
        "commit_shas": sorted(sha_out, key=lambda s: s.lower()),
        "issue_pr_refs": [f"#{n}" for n in sorted(issue_set)],
        "file_paths": sorted(path_set),
        "exit_codes": [f"exit_code={n}" for n in sorted(exit_set)],
        "tensions_and_hedges": tension_out,
    }


def _normalize_anchors(anchors: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for cat in ANCHOR_CATEGORIES:
        raw = anchors.get(cat, [])
        out[cat] = [str(item) for item in raw]
    return out


def compute_anchor_digest(anchors: Mapping[str, Sequence[str]]) -> str:
    """Compute SHA-256 hex digest of canonicalized anchors JSON."""
    normalized = _normalize_anchors(anchors)
    canonical = json.dumps(
        normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


# ---------------------------------------------------------------------------
# Text-matching & summary scoring helpers
# ---------------------------------------------------------------------------


def _collect_all_strings(obj: Any, out: list[str]) -> None:
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            out.append(str(k))
            _collect_all_strings(v, out)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _collect_all_strings(item, out)
    elif obj is not None:
        out.append(str(obj))


def _anchor_present_in_text(category: str, anchor: str, haystack: str, haystack_low: str) -> bool:
    if category == "uuids":
        return anchor.lower() in haystack_low
    if category == "commit_shas":
        pat = re.compile(rf"(?<![0-9a-fA-F]){re.escape(anchor)}(?![0-9a-fA-F])", re.IGNORECASE)
        return bool(pat.search(haystack))
    if category == "issue_pr_refs":
        pat = re.compile(rf"(?<![A-Za-z0-9_&#]){re.escape(anchor)}(?![A-Za-z0-9_])")
        return bool(pat.search(haystack))
    if category == "exit_codes":
        code = anchor.split("=", 1)[1] if "=" in anchor else anchor
        pat = re.compile(
            rf"(?i)(?:\b(?:exit[_\s]+code|exit\s+status|return[_\s]+code|returncode)(?:\s*[:=]\s*|\s+)|\brc\s*=\s*)(?<![\d-]){re.escape(code)}(?!\d)\b"
        )
        return bool(pat.search(haystack))
    return anchor in haystack


def _score_summary_line(line: str) -> int:
    low = line.lower()
    if any(b in low for b in _BOILERPLATE_SUBSTRINGS):
        return -10
    score = 0
    if line.startswith("#") or line.startswith("##"):
        score += 4
    for kw in (
        "summary",
        "decision",
        "result",
        "passed",
        "failed",
        "merged",
        "verified",
        "metric",
        "latency",
        "sla",
        "budget",
        "warning",
        "error",
        "next",
        "action",
        "status",
    ):
        if kw in low:
            score += 2
    if any(ch.isdigit() for ch in line):
        score += 1
    if 24 <= len(line) <= 180:
        score += 2
    return score


def _collect_candidate_summary_lines(text: str, limit: int = 120) -> list[str]:
    seen: set[str] = set()
    scored: list[tuple[int, int, str]] = []
    for idx, raw in enumerate(text.splitlines()):
        line = _collapse_ws(raw)
        if len(line) < 12 or len(line) > 260:
            continue
        if _NOISE_LINE_RE.fullmatch(line):
            continue
        if line in seen:
            continue
        seen.add(line)
        s = _score_summary_line(line)
        if s >= 0:
            scored.append((s, idx, line))
    scored.sort(key=lambda t: (-t[0], t[1]))
    top = sorted(scored[:limit], key=lambda t: t[1])
    return [line for _s, _idx, line in top]


__all__ = [
    "ANCHOR_CATEGORIES",
    "_BOILERPLATE_SUBSTRINGS",
    "_COMMIT_KEYS",
    "_COMMIT_LABEL_RE",
    "_EXIT_CODE_KEYS",
    "_EXIT_CODE_RE",
    "_FOUNDER_KEYS",
    "_FOUNDER_MARKERS",
    "_HAS_DIGIT_RE",
    "_HAS_HEX_ALPHA_RE",
    "_HEX_7_40_RE",
    "_ISSUE_PR_KEYS",
    "_ISSUE_PR_RE",
    "_NOISE_LINE_RE",
    "_POSIX_PATH_RE",
    "_REL_PATH_RE",
    "_TENSION_KEYS",
    "_TENSION_MARKERS",
    "_TRAILING_PATH_PUNCT",
    "_UUID_RE",
    "_WINDOWS_PATH_RE",
    "_WS_COLLAPSE_RE",
    "_anchor_present_in_text",
    "_collapse_ws",
    "_collect_all_strings",
    "_collect_candidate_summary_lines",
    "_collect_structured_exit_codes",
    "_collect_structured_issues",
    "_collect_structured_shas",
    "_collect_verbatim_entries",
    "_empty_anchors",
    "_extract_from_free_text",
    "_is_founder_ruling_line",
    "_is_tension_or_hedge_line",
    "_is_valid_free_text_sha",
    "_is_valid_structured_sha",
    "_mask_uuid_spans",
    "_normalize_anchors",
    "_normalize_path_token",
    "_score_summary_line",
    "_source_to_text_and_bytes",
    "_walk_structured",
    "compute_anchor_digest",
    "extract_irreducible_anchors",
]
