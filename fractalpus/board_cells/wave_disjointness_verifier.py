"""Wave owned-glob disjointness verifier for Fractalpus board cells."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.board_cells.glob_overlap import (
    extract_globs_from_issue_body,
    globs_may_overlap,
    normalize_owned_glob,
)

VALID_CONFLICT_KINDS: tuple[str, ...] = (
    "exact",
    "directory_prefix",
    "wildcard_overlap",
    "invalid_glob",
)

_NEW_MODULE_PREFIX_RE = re.compile(r"^new-module:\s*", re.IGNORECASE)
_EXPLICIT_GLOB_HEADING_RE = re.compile(
    r"^\s*(?:#{1,6}\s*|(?:\*\*|__)\s*)(?:strict[\s_-]+)?(?:owned[\s_-]*globs|disjoint[\s_-]*files)"
    r"(?:\s*(?:\*\*|__))?\s*:?\s*(.*)$",
    re.IGNORECASE,
)
_EXPLICIT_GLOB_TITLE_RE = re.compile(
    r"^\s*(?:strict[\s_-]+)?(?:owned[\s_-]*globs|disjoint[\s_-]*files)\s*:?\s*$",
    re.IGNORECASE,
)
_SETEXT_UNDERLINE_RE = re.compile(r"^\s*(?:=+|-+)\s*$")
_MARKDOWN_HEADING_RE = re.compile(r"^\s*#{1,6}\s+\S")
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
_BACKTICK_RE = re.compile(r"`([^`\r\n]+)`")
_INVALID_PATH_CHARS_RE = re.compile(r'[\s"\'()<>|;&$=`]')
_GLOB_CHARS = frozenset("*?[]")


@dataclass(frozen=True)
class WaveGlobClaim:
    """Normalized owned-glob claim extracted from a wave issue or mapping."""

    issue_id: str
    owned_globs: tuple[str, ...] = ()
    wave_id: str = ""
    epic_id: str = ""
    title: str = ""
    invalid_globs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize this claim to a JSON-compatible dictionary."""
        return {
            "issue_id": self.issue_id,
            "owned_globs": list(self.owned_globs),
            "wave_id": self.wave_id,
            "epic_id": self.epic_id,
            "title": self.title,
            "invalid_globs": list(self.invalid_globs),
        }


@dataclass(frozen=True)
class GlobConflict:
    """Detected overlap or invalid-glob conflict between wave claims."""

    issue_a: str
    issue_b: str
    glob_a: str
    glob_b: str
    kind: str
    wave_a: str = ""
    wave_b: str = ""
    epic_a: str = ""
    epic_b: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this conflict to a JSON-compatible dictionary."""
        return {
            "issue_a": self.issue_a,
            "issue_b": self.issue_b,
            "glob_a": self.glob_a,
            "glob_b": self.glob_b,
            "kind": self.kind,
            "wave_a": self.wave_a,
            "wave_b": self.wave_b,
            "epic_a": self.epic_a,
            "epic_b": self.epic_b,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DisjointnessAuditReport:
    """Result of auditing owned-glob disjointness across wave claims."""

    disjoint: bool
    conflicts: tuple[GlobConflict, ...]
    checked_claims: tuple[WaveGlobClaim, ...]
    timestamp_utc: str
    invalid_claims: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize this audit report to a JSON-compatible dictionary."""
        return {
            "disjoint": self.disjoint,
            "ok": self.disjoint,
            "conflict_count": len(self.conflicts),
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
            "checked_count": len(self.checked_claims),
            "checked_claims": [claim.to_dict() for claim in self.checked_claims],
            "invalid_claims": list(self.invalid_claims),
            "timestamp_utc": self.timestamp_utc,
        }


def normalize_claim_glob(raw: str) -> str:
    """Normalize a claimed glob/path string using repo-relative POSIX rules."""
    if not isinstance(raw, str):
        raise ValueError(f"owned_glob must be a string, got {type(raw).__name__}.")  # noqa: TRY004
    cleaned = raw.strip().strip("`\"'")
    cleaned = _NEW_MODULE_PREFIX_RE.sub("", cleaned)
    cleaned = cleaned.rstrip(",;:")
    cleaned = cleaned.strip().strip("`\"'")
    cleaned = cleaned.replace("\\", "/")
    return normalize_owned_glob(cleaned)


def _has_glob_chars(pattern: str) -> bool:
    return any(ch in _GLOB_CHARS for ch in pattern)


def _looks_like_claim_path(token: str) -> bool:
    raw = _NEW_MODULE_PREFIX_RE.sub("", token.strip().strip("`\"'")).rstrip(",;:").strip()
    if not raw or len(raw) > 260:
        return False
    if "://" in raw or raw.startswith(("-", "~", "/", "\\")):
        return False
    if _INVALID_PATH_CHARS_RE.search(raw):
        return False
    posix = raw.replace("\\", "/")
    if "/" in posix or _has_glob_chars(posix):
        return True
    dot = posix.rfind(".")
    if 0 < dot < len(posix) - 1:
        ext = posix[dot + 1 :]
        if ext.isalnum() and len(ext) <= 10:
            return True
    return False


def _split_inline_candidates(text: str) -> list[str]:
    stripped = text.strip()
    if not stripped:
        return []
    if stripped.startswith("[") and stripped.endswith("]"):
        stripped = stripped[1:-1]
    backticked = _BACKTICK_RE.findall(stripped)
    if backticked:
        return backticked
    return [part.strip() for part in stripped.split(",") if part.strip()]


def _dedupe_preserving_order(items: Sequence[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def parse_owned_globs_from_markdown(body: str) -> list[str]:
    """Parse normalized owned globs from a markdown issue body."""
    if not isinstance(body, str) or not body.strip():
        return []

    lines = body.splitlines()
    found_explicit_heading = False
    section_candidates: list[str] = []
    in_glob_section = False
    idx = 0

    while idx < len(lines):
        line = lines[idx]
        next_line = lines[idx + 1] if idx + 1 < len(lines) else ""
        is_setext_heading = bool(
            line.strip() and _SETEXT_UNDERLINE_RE.match(next_line)
        )

        if is_setext_heading:
            if _EXPLICIT_GLOB_TITLE_RE.match(line):
                found_explicit_heading = True
                in_glob_section = True
            else:
                in_glob_section = False
            idx += 2
            continue

        header_match = _EXPLICIT_GLOB_HEADING_RE.match(line)
        if header_match:
            found_explicit_heading = True
            in_glob_section = True
            remainder = header_match.group(1).strip()
            section_candidates.extend(_split_inline_candidates(remainder))
            idx += 1
            continue

        if _MARKDOWN_HEADING_RE.match(line):
            in_glob_section = False
            idx += 1
            continue

        if in_glob_section:
            stripped = line.strip()
            if not stripped:
                idx += 1
                continue
            bullet_match = _BULLET_PREFIX_RE.match(line)
            content = bullet_match.group(1).strip() if bullet_match else stripped
            backticked = _BACKTICK_RE.findall(content)
            if backticked:
                section_candidates.extend(backticked)
            elif "," in content:
                for part in content.split(","):
                    part_clean = _NEW_MODULE_PREFIX_RE.sub("", part.strip()).strip()
                    if not part_clean:
                        continue
                    token = part_clean.split()[0]
                    if _looks_like_claim_path(token):
                        section_candidates.append(token)
            else:
                content_clean = _NEW_MODULE_PREFIX_RE.sub("", content).strip()
                if content_clean:
                    token = content_clean.split()[0]
                    if _looks_like_claim_path(token):
                        section_candidates.append(token)
        idx += 1

    if found_explicit_heading:
        normalized: list[str] = []
        for cand in section_candidates:
            try:
                normalized.append(normalize_claim_glob(cand))
            except ValueError:
                continue
        return _dedupe_preserving_order(normalized)

    fallback: list[str] = []
    for cand in extract_globs_from_issue_body(body):
        try:
            fallback.append(normalize_claim_glob(cand))
        except ValueError:
            continue
    return _dedupe_preserving_order(fallback)


def _extract_issue_id(issue: Mapping[str, Any]) -> str:
    for key in ("issue_id", "number", "id"):
        val = issue.get(key)
        if val is not None and not isinstance(val, bool):
            text = str(val).strip()
            if text:
                return text
    return ""


def _iter_explicit_globs(issue: Mapping[str, Any]) -> list[Any]:
    items: list[Any] = []
    for key in ("owned_globs", "disjoint_files"):
        raw = issue.get(key)
        if raw is None:
            continue
        if isinstance(raw, str):
            if raw.strip():
                items.append(raw)
        elif isinstance(raw, (list, tuple)):
            items.extend(raw)
    return items


def claim_from_issue_dict(
    issue: Mapping[str, Any],
    *,
    wave_id: str = "",
    epic_id: str = "",
) -> WaveGlobClaim:
    """Build a WaveGlobClaim from an issue mapping."""
    if not isinstance(issue, Mapping):
        raise TypeError(f"issue must be a Mapping, got {type(issue).__name__}.")

    issue_id = _extract_issue_id(issue)
    resolved_wave = str(
        wave_id or issue.get("wave_id") or issue.get("wave") or ""
    ).strip()
    resolved_epic = str(
        epic_id or issue.get("epic_id") or issue.get("epic") or ""
    ).strip()
    title = str(issue.get("title") or "").strip()

    explicit_items = _iter_explicit_globs(issue)
    owned: list[str] = []
    invalid: list[str] = []

    if explicit_items:
        for item in explicit_items:
            if not isinstance(item, str):
                invalid.append(str(item))
                continue
            try:
                owned.append(normalize_claim_glob(item))
            except ValueError:
                invalid.append(item)
    else:
        body = issue.get("body")
        if isinstance(body, str) and body.strip():
            owned.extend(parse_owned_globs_from_markdown(body))

    return WaveGlobClaim(
        issue_id=issue_id,
        owned_globs=tuple(_dedupe_preserving_order(owned)),
        wave_id=resolved_wave,
        epic_id=resolved_epic,
        title=title,
        invalid_globs=tuple(dict.fromkeys(invalid)),
    )


def _is_dir_prefix_or_glob_cover(pat_a: str, pat_b: str) -> bool:
    """Return True if pat_a is a literal dir prefix or dir/* or dir/** covering pat_b."""
    if pat_b.startswith(pat_a + "/"):
        return True
    if pat_a.endswith("/**"):
        base = pat_a[:-3]
        if base and not _has_glob_chars(base) and (pat_b == base or pat_b.startswith(base + "/")):
            return True
    if pat_a.endswith("/*"):
        base = pat_a[:-2]
        if base and not _has_glob_chars(base) and pat_b.startswith(base + "/"):
            return True
    return False


def classify_glob_conflict(glob_a: str, glob_b: str) -> str | None:
    """Classify conflict kind between two globs, or return None if disjoint."""
    a = normalize_claim_glob(glob_a)
    b = normalize_claim_glob(glob_b)
    if not globs_may_overlap(a, b):
        return None
    al = a.lower()
    bl = b.lower()
    if al == bl:
        return "exact"
    if _is_dir_prefix_or_glob_cover(al, bl) or _is_dir_prefix_or_glob_cover(bl, al):
        return "directory_prefix"
    return "wildcard_overlap"


def verify_wave_disjointness(
    claims: Sequence[WaveGlobClaim | Mapping[str, Any]],
    *,
    fail_closed_on_invalid: bool = True,
) -> DisjointnessAuditReport:
    """Verify pairwise owned-glob disjointness across wave claims."""
    checked_claims: list[WaveGlobClaim] = []
    valid_globs_by_idx: list[list[str]] = []
    conflicts: list[GlobConflict] = []
    invalid_claim_ids: list[str] = []
    seen_invalid_ids: set[str] = set()

    def _record_invalid_claim(issue_id: str) -> None:
        if issue_id not in seen_invalid_ids:
            seen_invalid_ids.add(issue_id)
            invalid_claim_ids.append(issue_id)

    for entry in claims:
        if isinstance(entry, WaveGlobClaim):
            claim = entry
        elif isinstance(entry, Mapping):
            claim = claim_from_issue_dict(entry)
        else:
            raise TypeError(
                f"Each claim must be a WaveGlobClaim or Mapping, got {type(entry).__name__}."
            )
        checked_claims.append(claim)

        if fail_closed_on_invalid:
            for bad in claim.invalid_globs:
                _record_invalid_claim(claim.issue_id)
                conflicts.append(
                    GlobConflict(
                        issue_a=claim.issue_id,
                        issue_b="",
                        glob_a=bad,
                        glob_b="",
                        kind="invalid_glob",
                        wave_a=claim.wave_id,
                        wave_b="",
                        epic_a=claim.epic_id,
                        epic_b="",
                        reason=f"Invalid owned glob {bad!r} on issue {claim.issue_id or '<unknown>'}.",
                    )
                )

        normalized_for_claim: list[str] = []
        for raw_glob in claim.owned_globs:
            try:
                normalized_for_claim.append(normalize_claim_glob(raw_glob))
            except ValueError as exc:
                if fail_closed_on_invalid:
                    _record_invalid_claim(claim.issue_id)
                    conflicts.append(
                        GlobConflict(
                            issue_a=claim.issue_id,
                            issue_b="",
                            glob_a=str(raw_glob),
                            glob_b="",
                            kind="invalid_glob",
                            wave_a=claim.wave_id,
                            wave_b="",
                            epic_a=claim.epic_id,
                            epic_b="",
                            reason=str(exc),
                        )
                    )
        valid_globs_by_idx.append(_dedupe_preserving_order(normalized_for_claim))

    for i in range(len(checked_claims)):
        claim_a = checked_claims[i]
        globs_a = valid_globs_by_idx[i]
        for j in range(i + 1, len(checked_claims)):
            claim_b = checked_claims[j]
            if claim_a.issue_id and claim_a.issue_id == claim_b.issue_id:
                continue
            globs_b = valid_globs_by_idx[j]
            for ga in globs_a:
                for gb in globs_b:
                    kind = classify_glob_conflict(ga, gb)
                    if kind is not None:
                        conflicts.append(
                            GlobConflict(
                                issue_a=claim_a.issue_id,
                                issue_b=claim_b.issue_id,
                                glob_a=ga,
                                glob_b=gb,
                                kind=kind,
                                wave_a=claim_a.wave_id,
                                wave_b=claim_b.wave_id,
                                epic_a=claim_a.epic_id,
                                epic_b=claim_b.epic_id,
                                reason=(
                                    f"{kind} overlap between {claim_a.issue_id or '<unknown>'} "
                                    f"({ga!r}) and {claim_b.issue_id or '<unknown>'} ({gb!r})."
                                ),
                            )
                        )

    return DisjointnessAuditReport(
        disjoint=len(conflicts) == 0,
        conflicts=tuple(conflicts),
        checked_claims=tuple(checked_claims),
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
        invalid_claims=tuple(invalid_claim_ids),
    )


def audit_and_certify_mega_epic_rollup(
    mega_epic_id: str,
    epics: Sequence[Any],
    claims: Sequence[WaveGlobClaim | Mapping[str, Any]],
    *,
    title: str = "",
    fail_closed_on_invalid: bool = True,
) -> tuple[DisjointnessAuditReport, Any]:
    """Run wave disjointness audit and certify a mega-epic portfolio rollup."""
    from fractalpus.board_cells.portfolio_rollup_certifier import (
        certify_mega_epic_rollup,
    )

    report = verify_wave_disjointness(
        claims,
        fail_closed_on_invalid=fail_closed_on_invalid,
    )
    receipt = certify_mega_epic_rollup(
        mega_epic_id,
        epics,
        title=title,
        disjointness_report=report,
    )
    return report, receipt
