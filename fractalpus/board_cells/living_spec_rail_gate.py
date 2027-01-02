"""Automated 7-Section Living-Issue Spec Quality & Immutable-Rail Pre-Mint Gate.

Pure Python 3.10+ stdlib gate that validates Living-Issue specs before minting
or dispatching build lanes:
1. Verifies all 7 required Living-Issue markdown sections are present.
2. Verifies an observable ``Before -> After`` behavioral delta exists inside
   the ``## Behavioral Acceptance Criteria & Adversarial Falsification Tests``
   section.
3. Extracts claimed owned globs from ``## Owned Globs`` (merged with any
   explicit ``owned_globs`` argument) and checks every entry against
   ``fractalpus.rsi.immutable_rails_cells.constants`` (``IMMUTABLE_EXACT_FILES``,
   ``IMMUTABLE_PREFIXES``, ``IMMUTABLE_GLOBS``).
4. Flags banned filenames (default: ``("__init__.py",)``).

Fails closed on any missing section, missing behavioral delta, immutable-rail
match, or banned filename.
"""

from __future__ import annotations

import datetime
import fnmatch
import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.rsi.immutable_rails_cells.constants import (
    IMMUTABLE_EXACT_FILES,
    IMMUTABLE_GLOBS,
    IMMUTABLE_PREFIXES,
)

REQUIRED_LIVING_SECTIONS: tuple[str, ...] = (
    "## Summary",
    "## User Story & Why It Matters",
    "## Problem Context & Grounded Evidence",
    "## Architectural Design, Invariants & Rejected Alternatives",
    "## Owned Globs",
    "## Behavioral Acceptance Criteria & Adversarial Falsification Tests",
    "## Living Decision & Progress Log",
)

DEFAULT_BANNED_FILENAMES: tuple[str, ...] = ("__init__.py",)

_HEADING_RE = re.compile(r"^(##\s+[^\r\n]+?)\s*$", re.MULTILINE)
_BEHAVIORAL_DELTA_RE = re.compile(
    r"(?i)\bbefore\b.{0,200}?(?:->|=>|→|\bafter\b)"
)
_BACKTICK_TOKEN_RE = re.compile(r"`([^`\r\n]+)`")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_PATH_LIKE_RE = re.compile(r"^[A-Za-z0-9_.*?\-\[\]/\\]+$")
def _normalize_glob(raw: str) -> str:
    cleaned = raw.strip().strip("`'\"").replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


_IMMUTABLE_EXACT_SET: frozenset[str] = frozenset(
    _normalize_glob(p) for p in IMMUTABLE_EXACT_FILES
)
_IMMUTABLE_PREFIX_NORM: tuple[str, ...] = tuple(
    _normalize_glob(p) for p in IMMUTABLE_PREFIXES
)
_IMMUTABLE_GLOB_NORM: tuple[str, ...] = tuple(
    _normalize_glob(g) for g in IMMUTABLE_GLOBS
)


@dataclass(frozen=True)
class PreMintGateReceipt:
    """Immutable receipt emitted by :func:`evaluate_living_spec_rail_gate`."""

    approved: bool
    missing_sections: tuple[str, ...]
    rail_violations: tuple[str, ...]
    banned_filenames: tuple[str, ...]
    violation_codes: tuple[str, ...]
    has_behavioral_delta: bool
    checked_globs: tuple[str, ...]
    evaluated_at: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-friendly dictionary."""
        return {
            "approved": self.approved,
            "missing_sections": list(self.missing_sections),
            "rail_violations": list(self.rail_violations),
            "banned_filenames": list(self.banned_filenames),
            "violation_codes": list(self.violation_codes),
            "has_behavioral_delta": self.has_behavioral_delta,
            "checked_globs": list(self.checked_globs),
            "evaluated_at": self.evaluated_at,
        }


def _split_sections(body: str) -> dict[str, str]:
    """Return mapping of normalized ``## Heading`` -> section body text."""
    matches = list(_HEADING_RE.finditer(body))
    sections: dict[str, str] = {}
    for idx, match in enumerate(matches):
        heading = match.group(1).strip()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        sections[heading] = body[start:end].strip()
    return sections


def _extract_owned_globs(section_text: str) -> list[str]:
    """Extract candidate file paths / globs from the ``## Owned Globs`` section."""
    found: list[str] = []
    seen: set[str] = set()
    for line in section_text.splitlines():
        item_match = _LIST_ITEM_RE.match(line)
        if not item_match:
            continue
        item = item_match.group(1).strip()
        backticks = _BACKTICK_TOKEN_RE.findall(item)
        candidates = backticks if backticks else [item.split()[0]]
        for cand in candidates:
            norm = _normalize_glob(cand)
            if not norm or not _PATH_LIKE_RE.match(norm):
                continue
            if ("/" in norm or "." in norm or "*" in norm) and norm not in seen:
                seen.add(norm)
                found.append(norm)
    return found


def _matches_immutable_glob(path_norm: str, pattern: str) -> bool:
    """Match normalized path against an immutable-rail glob pattern."""
    if fnmatch.fnmatchcase(path_norm, pattern):
        return True
    if pattern.startswith("**/") and fnmatch.fnmatchcase(path_norm, pattern[3:]):
        return True
    basename = posixpath.basename(path_norm)
    return bool(
        pattern.startswith("**/")
        and "/" not in pattern[3:]
        and fnmatch.fnmatchcase(basename, pattern[3:])
    )


def _find_rail_reason(glob_norm: str) -> str | None:
    """Return a concise violation reason if ``glob_norm`` hits an immutable rail."""
    if glob_norm in _IMMUTABLE_EXACT_SET:
        return f"exact:{glob_norm}"
    for prefix in _IMMUTABLE_PREFIX_NORM:
        if glob_norm.startswith(prefix):
            return f"prefix:{prefix}"
    for pattern in _IMMUTABLE_GLOB_NORM:
        if _matches_immutable_glob(glob_norm, pattern):
            return f"glob:{pattern}"
    return None


def _is_banned_filename(glob_norm: str, banned_set: frozenset[str]) -> bool:
    basename = posixpath.basename(glob_norm.rstrip("/"))
    return basename in banned_set


def evaluate_living_spec_rail_gate(
    body: str,
    *,
    owned_globs: Sequence[str] | None = None,
    banned_filenames: Sequence[str] = DEFAULT_BANNED_FILENAMES,
) -> PreMintGateReceipt:
    """Evaluate a Living-Issue spec against 7-section and immutable-rail gates."""
    text = body or ""
    sections = _split_sections(text)
    present_headings = {h.lower(): h for h in sections}

    missing_sections: list[str] = []
    violation_codes: list[str] = []
    for req in REQUIRED_LIVING_SECTIONS:
        if req.lower() not in present_headings:
            missing_sections.append(req)

    if missing_sections:
        violation_codes.append("MISSING_REQUIRED_SECTION")

    ac_key = present_headings.get(
        "## Behavioral Acceptance Criteria & Adversarial Falsification Tests".lower()
    )
    ac_text = sections.get(ac_key, "") if ac_key else ""
    has_behavioral_delta = bool(_BEHAVIORAL_DELTA_RE.search(ac_text))
    if not has_behavioral_delta:
        violation_codes.append("MISSING_BEHAVIORAL_DELTA")

    owned_key = present_headings.get("## Owned Globs".lower())
    owned_text = sections.get(owned_key, "") if owned_key else ""
    extracted = _extract_owned_globs(owned_text)

    merged_globs: list[str] = []
    seen_globs: set[str] = set()
    for raw in (*extracted, *(owned_globs or ())):
        norm = _normalize_glob(str(raw))
        if norm and norm not in seen_globs:
            seen_globs.add(norm)
            merged_globs.append(norm)

    banned_set = frozenset(str(name).strip() for name in banned_filenames if str(name).strip())
    rail_violations: list[str] = []
    banned_hits: list[str] = []

    for g in merged_globs:
        reason = _find_rail_reason(g)
        if reason is not None:
            rail_violations.append(f"{g} ({reason})")
        if _is_banned_filename(g, banned_set):
            banned_hits.append(g)

    if rail_violations:
        violation_codes.append("IMMUTABLE_RAIL_VIOLATION")
    if banned_hits:
        violation_codes.append("BANNED_FILENAME")

    approved = (
        not missing_sections
        and has_behavioral_delta
        and not rail_violations
        and not banned_hits
    )
    evaluated_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return PreMintGateReceipt(
        approved=approved,
        missing_sections=tuple(missing_sections),
        rail_violations=tuple(rail_violations),
        banned_filenames=tuple(banned_hits),
        violation_codes=tuple(violation_codes),
        has_behavioral_delta=has_behavioral_delta,
        checked_globs=tuple(merged_globs),
        evaluated_at=evaluated_at,
    )


def format_pre_mint_gate_errors(
    ctx: str,
    receipt: PreMintGateReceipt,
    *,
    require_full_spec: bool = False,
) -> list[str]:
    """Format actionable validation errors from a :class:`PreMintGateReceipt`."""
    errors: list[str] = []
    if require_full_spec and receipt.missing_sections:
        errors.append(
            f"{ctx}: missing required Living-Issue section(s): "
            + ", ".join(receipt.missing_sections)
        )
    if receipt.rail_violations:
        errors.append(
            f"{ctx}: immutable-rail violation(s): "
            + ", ".join(receipt.rail_violations)
        )
    if receipt.banned_filenames:
        errors.append(
            f"{ctx}: banned filename(s): "
            + ", ".join(receipt.banned_filenames)
        )
    if require_full_spec and not receipt.has_behavioral_delta:
        errors.append(
            f"{ctx}: missing observable Before -> After behavioral delta in "
            "'## Behavioral Acceptance Criteria & Adversarial Falsification Tests'"
        )
    return errors


__all__ = [
    "DEFAULT_BANNED_FILENAMES",
    "REQUIRED_LIVING_SECTIONS",
    "PreMintGateReceipt",
    "evaluate_living_spec_rail_gate",
    "format_pre_mint_gate_errors",
]
