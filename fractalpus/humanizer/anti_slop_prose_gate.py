"""Anti-slop prose auditor and deterministic repair gate (pure Python stdlib)."""

from __future__ import annotations

import math
import re
from typing import Any

__all__ = [
    "METAPHOR_FAMILIES",
    "ProseSlopAuditor",
    "audit_prose_slop",
    "repair_slop_deterministic",
]

METAPHOR_FAMILIES: dict[str, tuple[str, ...]] = {
    "kitchen": (
        "head chef",
        "line cook",
        "prep station",
        "ticket rail",
        "expediter",
        "kitchen",
        "chef",
    ),
    "pit_crew": (
        "race engineer",
        "wheel-gun",
        "wheel gun",
        "pit crew",
        "pit stop",
        "pit bay",
        "pit lane",
        "lollipop",
    ),
    "seagull": (
        "seagull",
        "flock",
    ),
    "symphony": (
        "symphony",
        "orchestra",
        "conductor",
        "baton",
    ),
    "assembly_line": (
        "assembly line",
        "factory floor",
        "conveyor belt",
    ),
}

_METAPHOR_RETIRED_REPLACEMENTS: dict[str, dict[str, str]] = {
    "kitchen": {
        "head chef": "coordinator",
        "line cook": "worker",
        "prep station": "workspace",
        "ticket rail": "status feed",
        "expediter": "merger",
        "kitchen": "team",
        "chef": "lead",
    },
    "pit_crew": {
        "race engineer": "coordinator",
        "wheel-gun": "specialist",
        "wheel gun": "specialist",
        "pit crew": "team",
        "pit stop": "handoff",
        "pit bay": "workspace",
        "pit lane": "queue",
        "lollipop": "release gate",
    },
    "seagull": {
        "seagull": "reviewer",
        "flock": "group",
    },
    "symphony": {
        "symphony": "system",
        "orchestra": "team",
        "conductor": "coordinator",
        "baton": "handoff",
    },
    "assembly_line": {
        "assembly line": "pipeline",
        "factory floor": "workspace",
        "conveyor belt": "queue",
    },
}

_WORD_RE = re.compile(r"[A-Za-z0-9_'-]+")
_CHAPTER_HEADING_RE = re.compile(r"^##\s+(.+)$")

_CONTRAST_RE = re.compile(
    r"(?:"
    r"\b(?:that's|that is|it's|it is)\s+not\b[^.!?\n]{1,80}[,;\u2014-]+\s*(?:that's|that is|it's|it is)\b"
    r"|\bnot\s+(?:(?:just|merely|simply)\s+)?(?:a|an|about)\b[^.!?\n]{1,120}\b(?:it's|it is|that's|that is)\b"
    r"|\b(?:isn't|is not)\s+just\s+(?:a|an|about)\b[^.!?\n]{1,120}"
    r"|\bless\s+about\b[^.!?\n]{1,80}\band\s+more\s+about\b[^.!?\n]{1,80}"
    r")",
    re.IGNORECASE,
)

_SYCOPHANT_FILLER_GROUP = (
    r"(?:Right|Exactly|Spot on|Bingo|Totally|100 percent|One hundred percent|"
    r"Absolutely|And I love that|I love that|That's a great question|"
    r"Great question|That's such a great point|Great point|"
    r"Couldn't agree more|You nailed it)"
)

_SPEAKER_PREFIX_PART = (
    r"(?:-\s*)?(?:\*\*)?(?:\[)?"
    r"(?:[A-Z][A-Za-z0-9'.-]*(?:\s+[A-Z][A-Za-z0-9'.-]*){0,3})"
    r"(?:\])?(?:\*\*)?:(?:\*\*)?\s*(?:\*\*)?"
)

_EMPTY_SPEAKER_TURN_RE = re.compile(rf"^{_SPEAKER_PREFIX_PART}$")

_SYCOPHANT_OPENER_RE = re.compile(
    rf"^{_SPEAKER_PREFIX_PART}"
    rf"{_SYCOPHANT_FILLER_GROUP}(?:[.!,\s\u2014-]|$)",
    re.IGNORECASE,
)

_SYCOPHANT_STRIP_RE = re.compile(
    rf"^({_SPEAKER_PREFIX_PART})"
    rf"{_SYCOPHANT_FILLER_GROUP}[.!,\s\u2014-]+",
    re.IGNORECASE,
)

_SYCOPHANT_ONLY_RE = re.compile(
    rf"^({_SPEAKER_PREFIX_PART})"
    rf"{_SYCOPHANT_FILLER_GROUP}[.!,\s\u2014-]*$",
    re.IGNORECASE,
)

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_FENCE_RE = re.compile(r"```")
_INLINE_BACKTICK_RE = re.compile(r"`[^`]*`|`")
_WIN_USER_PATH_RE = re.compile(
    r"[A-Za-z]:\\Users\\(?:[^\\\"'`\r\n]+\\)+[^\s\\\"'`\r\n]+|[A-Za-z]:\\Users\\[^\\\s\"'`]+"
)
_POSIX_USER_PATH_RE = re.compile(r"/(?:Users|home)/[^/\s\"'`]+(?:/[^\s\"'`]+)*")
_REPO_PATH_RE = re.compile(
    r"\b(?:fractalpus|tests|scripts|hooks|pcp)/[A-Za-z0-9_./-]+\.(?:py|rs|ts|js|md|json|toml|yml|yaml|blood)\b"
)
_HEX_SHA_RE = re.compile(
    r"\b(?:deadbeef|(?=[\da-f]{7,40}\b)(?:[0-9]+[a-f]|[a-f]+[0-9])[0-9a-f]*)\b",
    re.IGNORECASE,
)

_METAPHOR_PATTERNS: dict[str, re.Pattern[str]] = {
    family: re.compile(
        r"\b(?:" + "|".join(re.escape(term) for term in sorted(terms, key=len, reverse=True)) + r")\b",
        re.IGNORECASE,
    )
    for family, terms in METAPHOR_FAMILIES.items()
}

_LEAK_CHECKS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("url", _URL_RE),
    ("code_fence", _FENCE_RE),
    ("inline_backtick", _INLINE_BACKTICK_RE),
    ("user_path_windows", _WIN_USER_PATH_RE),
    ("user_path_posix", _POSIX_USER_PATH_RE),
    ("repo_path", _REPO_PATH_RE),
    ("hex_sha", _HEX_SHA_RE),
)

_REPAIR_CONTRAST_THAT_IS_RE = re.compile(
    r"\b(that's|that is|it's|it is)\s+not\b[^.!?\n]{1,80}[,;\u2014-]+\s*(?:that's|that is|it's|it is)\s+",
    re.IGNORECASE,
)
_REPAIR_CONTRAST_NOT_JUST_RE = re.compile(
    r"\bnot\s+(?:(?:just|merely|simply)\s+)?(?:a|an|about)\b[^.!?\n]{1,120}\b(?:it's|it is|that's|that is)\s+",
    re.IGNORECASE,
)
_REPAIR_CONTRAST_ISNT_JUST_RE = re.compile(
    r"\b(?:isn't|is not)\s+just\s+(?:a|an|about)\b",
    re.IGNORECASE,
)
_REPAIR_CONTRAST_LESS_MORE_RE = re.compile(
    r"\bless\s+about\b[^.!?\n]{1,80}\band\s+more\s+about\s+",
    re.IGNORECASE,
)


def _snippet(line: str, limit: int = 140) -> str:
    stripped = line.strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[: limit - 3] + "..."


def _detect_metaphor_families(text: str) -> set[str]:
    found: set[str] = set()
    if not text:
        return found
    for family, pattern in _METAPHOR_PATTERNS.items():
        if pattern.search(text):
            found.add(family)
    return found


def audit_prose_slop(
    text: str,
    *,
    max_contrast_per_3k: int = 1,
    max_sycophant_per_3k: int = 1,
    max_metaphor_reuse_chapters: int = 1,
    strict_zero: bool = False,
) -> dict[str, Any]:
    """Audit prose/podcast scripts for AI slop clichés, sycophancy, metaphor reuse, and leaks."""
    content = text or ""
    lines = content.splitlines()
    word_count = len(_WORD_RE.findall(content))

    findings: list[dict[str, Any]] = []
    contrast_count = 0
    sycophant_count = 0
    metaphor_repetition_count = 0
    leaked_artifact_count = 0

    current_chapter = "Chapter 1"
    current_chapter_idx = 0
    seen_headings = False
    metaphor_chapters: dict[str, set[int]] = {family: set() for family in METAPHOR_FAMILIES}

    for line_no, raw_line in enumerate(lines, start=1):
        heading_match = _CHAPTER_HEADING_RE.match(raw_line.strip())
        if heading_match:
            if seen_headings or line_no > 1:
                current_chapter_idx += 1
            seen_headings = True
            current_chapter = heading_match.group(1).strip()

        for match in _CONTRAST_RE.finditer(raw_line):
            contrast_count += 1
            findings.append(
                {
                    "kind": "contrast_not_x_its_y",
                    "line_number": line_no,
                    "chapter": current_chapter,
                    "snippet": _snippet(raw_line),
                    "detail": f"Contrastive cliché detected: {match.group(0)!r}",
                }
            )

        if _SYCOPHANT_OPENER_RE.match(raw_line.strip()):
            sycophant_count += 1
            findings.append(
                {
                    "kind": "sycophant_opener",
                    "line_number": line_no,
                    "chapter": current_chapter,
                    "snippet": _snippet(raw_line),
                    "detail": "Sycophant filler opener detected at turn start.",
                }
            )

        for family, pattern in _METAPHOR_PATTERNS.items():
            hit = pattern.search(raw_line)
            if not hit:
                continue
            chapters_for_family = metaphor_chapters[family]
            if (
                current_chapter_idx not in chapters_for_family
                and len(chapters_for_family) < max_metaphor_reuse_chapters
            ):
                chapters_for_family.add(current_chapter_idx)
            elif current_chapter_idx not in chapters_for_family:
                metaphor_repetition_count += 1
                findings.append(
                    {
                        "kind": "metaphor_repetition",
                        "line_number": line_no,
                        "chapter": current_chapter,
                        "snippet": _snippet(raw_line),
                        "detail": (
                            f"Metaphor family '{family}' reused beyond allowed "
                            f"{max_metaphor_reuse_chapters} chapter(s) via '{hit.group(0)}'."
                        ),
                    }
                )
            elif len(chapters_for_family) > max_metaphor_reuse_chapters:
                metaphor_repetition_count += 1
                findings.append(
                    {
                        "kind": "metaphor_repetition",
                        "line_number": line_no,
                        "chapter": current_chapter,
                        "snippet": _snippet(raw_line),
                        "detail": (
                            f"Metaphor family '{family}' reused beyond allowed "
                            f"{max_metaphor_reuse_chapters} chapter(s) via '{hit.group(0)}'."
                        ),
                    }
                )

        seen_leak_spans: set[tuple[str, str]] = set()
        line_for_backticks = _FENCE_RE.sub("", raw_line)
        for leak_name, pattern in _LEAK_CHECKS:
            target_line = line_for_backticks if leak_name == "inline_backtick" else raw_line
            for match in pattern.finditer(target_line):
                matched_text = match.group(0)
                if leak_name == "inline_backtick" and "`" not in matched_text:
                    continue
                dedupe_key = (leak_name, matched_text)
                if dedupe_key in seen_leak_spans:
                    continue
                seen_leak_spans.add(dedupe_key)
                leaked_artifact_count += 1
                findings.append(
                    {
                        "kind": "leaked_artifact",
                        "line_number": line_no,
                        "chapter": current_chapter,
                        "snippet": _snippet(raw_line),
                        "detail": f"Leaked {leak_name}: {matched_text!r}",
                    }
                )

    chapter_count = (current_chapter_idx + 1) if content.strip() else 0
    buckets = max(1, math.ceil(word_count / 3000))
    allowed_contrast = 0 if strict_zero else buckets * max_contrast_per_3k
    allowed_sycophant = 0 if strict_zero else buckets * max_sycophant_per_3k

    reasons: list[str] = []
    if contrast_count > allowed_contrast:
        reasons.append(f"contrast_not_x_its_y_count={contrast_count} exceeds max={allowed_contrast}")
    if sycophant_count > allowed_sycophant:
        reasons.append(f"sycophant_opener_count={sycophant_count} exceeds max={allowed_sycophant}")
    if metaphor_repetition_count > 0:
        reasons.append(f"metaphor_repetition_count={metaphor_repetition_count} exceeds max=0")
    if leaked_artifact_count > 0:
        reasons.append(f"leaked_artifact_count={leaked_artifact_count} exceeds max=0")

    total_slop_findings = (
        contrast_count + sycophant_count + metaphor_repetition_count + leaked_artifact_count
    )
    return {
        "ok": len(reasons) == 0,
        "word_count": word_count,
        "chapter_count": chapter_count,
        "contrast_not_x_its_y_count": contrast_count,
        "sycophant_opener_count": sycophant_count,
        "metaphor_repetition_count": metaphor_repetition_count,
        "leaked_artifact_count": leaked_artifact_count,
        "total_slop_findings": total_slop_findings,
        "findings": findings,
        "reasons": reasons,
    }


def _repo_path_to_stem(match: re.Match[str]) -> str:
    path_str = match.group(0)
    filename = path_str.rsplit("/", 1)[-1]
    stem = filename.rsplit(".", 1)[0]
    return stem.replace("_", " ")


def _capitalize_first_alpha(value: str) -> str:
    for idx, ch in enumerate(value):
        if ch.isalpha():
            return value[:idx] + ch.upper() + value[idx + 1 :]
    return value


def _repair_line_artifacts(line: str) -> str:
    out = _WIN_USER_PATH_RE.sub("", line)
    out = _POSIX_USER_PATH_RE.sub("", out)
    out = _URL_RE.sub("", out)
    out = _REPO_PATH_RE.sub(_repo_path_to_stem, out)
    out = _HEX_SHA_RE.sub("", out)
    out = out.replace("`", "")
    return out


def _repair_line_contrast(line: str) -> str:
    out = _REPAIR_CONTRAST_THAT_IS_RE.sub(lambda m: f"{m.group(1)} ", line)
    out = _REPAIR_CONTRAST_NOT_JUST_RE.sub("it is ", out)
    out = _REPAIR_CONTRAST_LESS_MORE_RE.sub("focused on ", out)
    out = _REPAIR_CONTRAST_ISNT_JUST_RE.sub("is a", out)
    # Collapse accidental double articles from `is a a` / `is a an` / `is a about`
    out = re.sub(r"\bis a\s+(an|a|about)\b", r"is \1", out, flags=re.IGNORECASE)
    return out


def _repair_line_sycophant(line: str) -> str:
    stripped = line.lstrip()
    leading_ws = line[: len(line) - len(stripped)]
    match = _SYCOPHANT_STRIP_RE.match(stripped)
    if match:
        prefix = match.group(1)
        remainder = _capitalize_first_alpha(stripped[match.end() :].lstrip())
        if not remainder:
            return ""
        return f"{leading_ws}{prefix}{remainder}"
    only_match = _SYCOPHANT_ONLY_RE.match(stripped)
    if only_match:
        return ""
    return line


def _strip_retired_metaphor_terms(line: str, retired_metaphors: set[str]) -> str:
    out = line
    for family in retired_metaphors:
        replacements = _METAPHOR_RETIRED_REPLACEMENTS.get(family, {})
        for term, replacement in sorted(replacements.items(), key=lambda kv: -len(kv[0])):
            out = re.sub(rf"\b{re.escape(term)}\b", replacement, out, flags=re.IGNORECASE)
    return out


def repair_slop_deterministic(
    text: str,
    *,
    retired_metaphors: set[str] | None = None,
) -> str:
    """Apply deterministic S0 cleanup for leaked artifacts, sycophancy, and contrastive clichés."""
    if not text:
        return ""
    repaired_lines: list[str] = []
    in_fence = False
    for raw_line in text.splitlines():
        if raw_line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        line = _repair_line_artifacts(raw_line)
        line = _repair_line_sycophant(line)
        line = _repair_line_contrast(line)
        if retired_metaphors:
            line = _strip_retired_metaphor_terms(line, retired_metaphors)
        line = re.sub(r"[ \t]{2,}", " ", line).rstrip()
        if raw_line.strip() and (not line.strip() or _EMPTY_SPEAKER_TURN_RE.match(line.strip())):
            continue
        repaired_lines.append(line)
    result = "\n".join(repaired_lines)
    if text.endswith("\n") and result:
        result += "\n"
    return result


class ProseSlopAuditor:
    """Stateful auditor wrapper around ``audit_prose_slop`` and deterministic repair."""

    def __init__(
        self,
        *,
        max_contrast_per_3k: int = 1,
        max_sycophant_per_3k: int = 1,
        max_metaphor_reuse_chapters: int = 1,
        strict_zero: bool = False,
    ) -> None:
        self.max_contrast_per_3k = max_contrast_per_3k
        self.max_sycophant_per_3k = max_sycophant_per_3k
        self.max_metaphor_reuse_chapters = max_metaphor_reuse_chapters
        self.strict_zero = strict_zero

    def audit(self, text: str, **overrides: Any) -> dict[str, Any]:
        params: dict[str, Any] = {
            "max_contrast_per_3k": self.max_contrast_per_3k,
            "max_sycophant_per_3k": self.max_sycophant_per_3k,
            "max_metaphor_reuse_chapters": self.max_metaphor_reuse_chapters,
            "strict_zero": self.strict_zero,
        }
        params.update(overrides)
        return audit_prose_slop(text, **params)

    def detect_metaphor_families(self, text: str) -> set[str]:
        return _detect_metaphor_families(text)

    def repair_deterministic(
        self,
        text: str,
        *,
        retired_metaphors: set[str] | None = None,
    ) -> str:
        return repair_slop_deterministic(text, retired_metaphors=retired_metaphors)
