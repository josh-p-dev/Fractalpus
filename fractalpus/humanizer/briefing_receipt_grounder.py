"""Evidence-receipt grounding verifier for Founder Executive Briefings.

Pure Python 3.10+ stdlib module that extracts shipped claims (PR numbers,
release tags, commit SHAs) from briefing text and verifies each claim against
an explicit receipt ledger.

Enforces Honesty Ladder semantics: ungrounded claims are never silently
stripped; they are surfaced explicitly in ``BriefingGroundingReport``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "BriefingGroundingReport",
    "verify_briefing_receipt_grounding",
]

_PR_RE = re.compile(r"(?:\bPR\s*#?|\bpull\s*#|\#)(\d{1,7})\b", re.IGNORECASE)
_TAG_RE = re.compile(r"\b(v\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?)\b")
_SHA_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{7,40})(?![0-9a-fA-F])")
_SECTION_HEADER_RE = re.compile(r"^\s*#{1,6}\s+(.+?)\s*$")
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

_NON_SHIPPED_SECTIONS = frozenset(
    {
        "next priorities",
        "receipts",
        "upcoming",
        "planned",
        "priorities",
    }
)

_PR_KEYS = ("pr", "pr_number", "pull_number", "number", "ref")
_TAG_KEYS = ("tag", "version", "release_tag")
_SHA_KEYS = ("sha", "commit_sha", "head_sha", "merge_commit_sha", "commit")
_TEXT_KEYS = ("url", "text", "summary", "title", "notes", "receipt", "evidence")


@dataclass
class BriefingGroundingReport:
    """Result of checking briefing claims against a receipt ledger."""

    grounded_claims: list[str] = field(default_factory=list)
    ungrounded_claims: list[str] = field(default_factory=list)
    grounding_ratio: float = 1.0
    ok: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "grounded_claims": list(self.grounded_claims),
            "ungrounded_claims": list(self.ungrounded_claims),
            "grounding_ratio": self.grounding_ratio,
            "ok": self.ok,
        }


def _looks_like_sha(token: str) -> bool:
    lower = token.lower()
    if not any(ch.isdigit() for ch in lower):
        return False
    # Avoid treating plain 7+ digit issue/PR numbers as SHAs.
    return not lower.isdigit()


def _extract_identifiers(text: str) -> tuple[set[str], set[str], set[str]]:
    prs = {m.group(1) for m in _PR_RE.finditer(text)}
    tags = {m.group(1).lower() for m in _TAG_RE.finditer(text)}
    shas = {m.group(1).lower() for m in _SHA_RE.finditer(text) if _looks_like_sha(m.group(1))}
    return prs, tags, shas


def _ingest_value(value: Any, prs: set[str], tags: set[str], shas: set[str]) -> None:
    if value is None:
        return
    if isinstance(value, bool):
        return
    if isinstance(value, int):
        if value > 0:
            prs.add(str(value))
        return
    if isinstance(value, str):
        v_prs, v_tags, v_shas = _extract_identifiers(value)
        prs.update(v_prs)
        tags.update(v_tags)
        shas.update(v_shas)
        stripped = value.strip()
        if stripped.isdigit():
            prs.add(stripped)
        return
    if isinstance(value, Mapping):
        for key in _PR_KEYS:
            if key in value:
                _ingest_value(value[key], prs, tags, shas)
        for key in _TAG_KEYS:
            raw = value.get(key)
            if isinstance(raw, str) and raw.strip():
                tags.add(raw.strip().lower())
                _ingest_value(raw, prs, tags, shas)
        for key in _SHA_KEYS:
            raw = value.get(key)
            if isinstance(raw, str) and raw.strip():
                candidate = raw.strip().lower()
                if len(candidate) >= 7 and all(ch in "0123456789abcdef" for ch in candidate):
                    shas.add(candidate)
        for key in _TEXT_KEYS:
            if key in value:
                _ingest_value(value[key], prs, tags, shas)
        return
    if isinstance(value, Iterable):
        for item in value:
            _ingest_value(item, prs, tags, shas)
        return

    for attr in (*_PR_KEYS, *_TAG_KEYS, *_SHA_KEYS, *_TEXT_KEYS):
        if hasattr(value, attr):
            _ingest_value(getattr(value, attr), prs, tags, shas)


def _flatten_receipt_ledger(receipts: Iterable[Any] | None) -> tuple[set[str], set[str], set[str]]:
    prs: set[str] = set()
    tags: set[str] = set()
    shas: set[str] = set()
    if receipts is None:
        return prs, tags, shas
    for entry in receipts:
        _ingest_value(entry, prs, tags, shas)
    return prs, tags, shas


def _sha_matches(candidate: str, known_shas: set[str]) -> bool:
    if candidate in known_shas:
        return True
    return any(known.startswith(candidate) or candidate.startswith(known) for known in known_shas)


def _extract_shipped_claims(briefing_text: str) -> list[str]:
    if not briefing_text or not briefing_text.strip():
        return []

    claims: list[str] = []
    skip_section = False

    for raw_line in briefing_text.splitlines():
        header_match = _SECTION_HEADER_RE.match(raw_line)
        if header_match:
            section_name = header_match.group(1).strip().lower()
            skip_section = section_name in _NON_SHIPPED_SECTIONS
            continue
        if skip_section:
            continue

        stripped = raw_line.strip()
        if not stripped:
            continue

        is_bullet = bool(_BULLET_PREFIX_RE.match(raw_line))
        clean_line = _BULLET_PREFIX_RE.sub("", stripped).strip()
        segments = [clean_line] if is_bullet else _SENTENCE_SPLIT_RE.split(clean_line)

        for seg in segments:
            candidate = seg.strip()
            if not candidate:
                continue
            prs, tags, shas = _extract_identifiers(candidate)
            if prs or tags or shas:
                claims.append(candidate)

    return claims


def verify_briefing_receipt_grounding(
    briefing_text: str,
    receipts: Iterable[Any] | None = (),
) -> BriefingGroundingReport:
    """Verify that shipped claims in ``briefing_text`` are backed by ``receipts``.

    Parameters
    ----------
    briefing_text:
        Plain-text or Markdown executive briefing body.
    receipts:
        Iterable of receipt dicts, strings, or objects containing PR numbers,
        release tags, commit SHAs, or receipt URLs/text.

    Returns
    -------
    BriefingGroundingReport
        Report containing grounded and ungrounded claims, ratio in [0.0, 1.0],
        and boolean ``ok`` flag. Ungrounded claims are preserved verbatim.
    """
    claims = _extract_shipped_claims(briefing_text)
    if not claims:
        return BriefingGroundingReport(
            grounded_claims=[],
            ungrounded_claims=[],
            grounding_ratio=1.0,
            ok=True,
        )

    known_prs, known_tags, known_shas = _flatten_receipt_ledger(receipts)
    grounded: list[str] = []
    ungrounded: list[str] = []

    for claim in claims:
        claim_prs, claim_tags, claim_shas = _extract_identifiers(claim)
        prs_ok = all(pr in known_prs for pr in claim_prs)
        tags_ok = all(tag in known_tags for tag in claim_tags)
        shas_ok = all(_sha_matches(sha, known_shas) for sha in claim_shas)
        if prs_ok and tags_ok and shas_ok:
            grounded.append(claim)
        else:
            ungrounded.append(claim)

    ratio = len(grounded) / len(claims)
    return BriefingGroundingReport(
        grounded_claims=grounded,
        ungrounded_claims=ungrounded,
        grounding_ratio=ratio,
        ok=len(ungrounded) == 0,
    )
