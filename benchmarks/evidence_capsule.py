"""Deterministic evidence capsule extractor for research-plan artifacts.

Pure Python stdlib (no network calls, no external dependencies).
Compresses raw evidence snippets into compact, citation-preserving capsules
with extracted inline caveats/counter-examples for ``plan.md``.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
import sys
from typing import Sequence

_CAVEAT_MARKERS: tuple[str, ...] = (
    "however",
    "caveat",
    "except",
    "limitation",
    "warning",
    "note:",
    "but ",
    "although",
)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class EvidenceCapsule:
    """Compact, deterministic representation of a single evidence snippet."""

    claim: str
    source: str
    citation: str = ""
    summary: str = ""
    counter_examples: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-serializable dictionary copy of this capsule."""
        return asdict(self)


def _normalize_whitespace(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip()


def _split_sentences(text: str) -> list[str]:
    normalized = _normalize_whitespace(text)
    if not normalized:
        return []
    return [s.strip() for s in _SENTENCE_SPLIT_RE.split(normalized) if s.strip()]


def _is_caveat_sentence(sentence: str) -> bool:
    lowered = sentence.lower()
    return any(marker in lowered for marker in _CAVEAT_MARKERS)


def _truncate(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return "..."[:max_chars]
    budget = max_chars - 3
    clipped = text[:budget].rstrip()
    last_space = clipped.rfind(" ")
    if last_space > 0 and last_space >= budget // 2:
        clipped = clipped[:last_space].rstrip(" ,;:-")
    return f"{clipped}..."


def _dedupe_preserve_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in items:
        item = _normalize_whitespace(raw)
        if not item:
            continue
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def build_capsule(
    snippet: str,
    *,
    source: str,
    citation: str = "",
    max_chars: int = 280,
    counter_examples: list[str] | None = None,
    claim: str = "",
    tags: list[str] | None = None,
) -> dict[str, object]:
    """Deterministically build an evidence capsule dict from a raw snippet."""
    normalized_source = _normalize_whitespace(source)
    normalized_citation = _normalize_whitespace(citation)
    normalized_snippet = _normalize_whitespace(snippet)
    sentences = _split_sentences(normalized_snippet)

    inline_caveats = [s for s in sentences if _is_caveat_sentence(s)]
    merged_counter_examples = _dedupe_preserve_order(
        [*inline_caveats, *(counter_examples or [])]
    )

    normalized_claim = _normalize_whitespace(claim)
    if not normalized_claim:
        non_caveat = [s for s in sentences if not _is_caveat_sentence(s)]
        if non_caveat:
            normalized_claim = non_caveat[0]
        elif sentences:
            normalized_claim = sentences[0]
        else:
            normalized_claim = ""
    normalized_claim = _truncate(normalized_claim, max_chars)

    summary = _truncate(normalized_snippet, max_chars)
    normalized_tags = _dedupe_preserve_order(tags or [])

    capsule = EvidenceCapsule(
        claim=normalized_claim,
        source=normalized_source,
        citation=normalized_citation,
        summary=summary,
        counter_examples=merged_counter_examples,
        tags=normalized_tags,
    )
    return capsule.to_dict()


def format_capsule_markdown(capsule: dict[str, object]) -> str:
    """Render a single evidence capsule dict as a compact Markdown block."""
    claim = str(capsule.get("claim", "")).strip()
    source = str(capsule.get("source", "")).strip()
    citation = str(capsule.get("citation", "")).strip()
    summary = str(capsule.get("summary", "")).strip()
    counter_examples = [
        str(item).strip()
        for item in (capsule.get("counter_examples") or [])  # type: ignore[union-attr]
        if str(item).strip()
    ]
    tags = [
        str(item).strip()
        for item in (capsule.get("tags") or [])  # type: ignore[union-attr]
        if str(item).strip()
    ]

    source_label = f"{source} ({citation})" if citation else source
    lines: list[str] = []
    if claim:
        lines.append(f"**Claim:** {claim}")
    if summary and summary != claim:
        lines.append(f"**Summary:** {summary}")
    if source_label:
        lines.append(f"**Source:** {source_label}")
    if counter_examples:
        lines.append("**Counter-examples / Caveats:**")
        for item in counter_examples:
            lines.append(f"- {item}")
    if tags:
        tag_str = ", ".join(f"`{t}`" for t in tags)
        lines.append(f"**Tags:** {tag_str}")
    return "\n".join(lines)


def format_capsules_markdown(capsules: list[dict[str, object]]) -> str:
    """Render a list of evidence capsules as a numbered Markdown section."""
    if not capsules:
        return "## Evidence Capsules\n\n_No evidence capsules._"
    parts = ["## Evidence Capsules", ""]
    for idx, capsule in enumerate(capsules, start=1):
        block = format_capsule_markdown(capsule)
        if block:
            parts.append(f"### {idx}.")
            parts.append(block)
            parts.append("")
    return "\n".join(parts).rstrip()


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract a deterministic evidence capsule from text."
    )
    parser.add_argument(
        "--input",
        dest="input_path",
        default="-",
        help="Input file path, or '-' / omitted to read from stdin.",
    )
    parser.add_argument(
        "--source",
        required=True,
        help="Source identifier (e.g. file path, URL, or doc title).",
    )
    parser.add_argument(
        "--citation",
        default="",
        help="Optional citation locator (e.g. line range, section, or date).",
    )
    parser.add_argument(
        "--claim",
        default="",
        help="Optional explicit claim overriding automatic derivation.",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=280,
        help="Maximum character length for summary and derived claim (default: 280).",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=("json", "markdown"),
        default="markdown",
        help="Output format: json or markdown (default: markdown).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for evidence capsule extraction."""
    args = _parse_args(argv)
    if args.input_path == "-":
        snippet = sys.stdin.read()
    else:
        snippet = Path(args.input_path).read_text(encoding="utf-8")

    capsule = build_capsule(
        snippet,
        source=args.source,
        citation=args.citation,
        max_chars=args.max_chars,
        claim=args.claim,
    )

    if args.output_format == "json":
        print(json.dumps(capsule, indent=2, sort_keys=True))
    else:
        print(format_capsule_markdown(capsule))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
