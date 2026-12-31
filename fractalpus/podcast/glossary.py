"""Pronunciation glossary normalization for Fractalpus Podcast TTS synthesis."""

from __future__ import annotations

import copy
import json
import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_PRONUNCIATION_GLOSSARY",
    "apply_glossary_to_cuesheet",
    "apply_pronunciation_glossary",
    "load_pronunciation_glossary",
]

DEFAULT_PRONUNCIATION_GLOSSARY: dict[str, str] = {
    "Fractalpus": "Fractal-pus",
    "SmartScripts": "Smart Scripts",
    "Jev": "Jev",
    "HDESK": "H-desk",
    "Blood": "Blood",
    "UIA": "U-I-A",
    "ONNX": "on-ex",
    "CUDA": "koo-dah",
    "TTS": "T-T-S",
    "MLX": "M-L-X",
    "MPS": "M-P-S",
    "EBU R128": "E-B-U R one-twenty-eight",
    "API": "A-P-I",
    "CLI": "C-L-I",
}


def load_pronunciation_glossary(
    overrides: Mapping[str, str] | None = None,
    *,
    glossary_path: Path | str | None = None,
) -> dict[str, str]:
    """Merge default pronunciations, an optional JSON glossary file, and explicit overrides."""
    merged: dict[str, str] = dict(DEFAULT_PRONUNCIATION_GLOSSARY)

    if glossary_path is not None:
        path = Path(glossary_path)
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, Mapping):
                for key, value in raw.items():
                    if isinstance(key, str) and isinstance(value, str) and key.strip():
                        merged[key] = value

    if overrides is not None:
        for key, value in overrides.items():
            if isinstance(key, str) and isinstance(value, str) and key.strip():
                merged[key] = value

    return merged


_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_UNICODE_SPACES_RE = re.compile(r"[\u00a0\u2007\u2008\u2009\u200a\u202f]")
_WHITESPACE_RE = re.compile(r"\s+")
_SMART_QUOTES_TRANS = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
    }
)


def _normalize_unicode_text(text: str) -> str:
    """Normalize unicode (NFC), smart quotes, and special spaces (pure stdlib)."""
    normalized = unicodedata.normalize("NFC", text)
    normalized = _ZERO_WIDTH_RE.sub("", normalized)
    normalized = _UNICODE_SPACES_RE.sub(" ", normalized)
    return normalized.translate(_SMART_QUOTES_TRANS)


def _build_pattern_and_lookup(
    glossary: Mapping[str, str],
) -> tuple[re.Pattern[str] | None, dict[str, str]]:
    lookup: dict[str, str] = {}
    for term, spoken in glossary.items():
        if not isinstance(term, str) or not isinstance(spoken, str):
            continue
        cleaned = _WHITESPACE_RE.sub(" ", _normalize_unicode_text(term)).strip()
        if not cleaned:
            continue
        lookup[cleaned.lower()] = _normalize_unicode_text(spoken)

    if not lookup:
        return None, {}

    # Longest terms first so multi-word entries match before shorter sub-terms.
    ordered_terms = sorted(lookup.keys(), key=len, reverse=True)
    alternation = "|".join(
        r"\s+".join(re.escape(part) for part in term.split(" "))
        for term in ordered_terms
    )
    pattern = re.compile(rf"(?<!\w)(?:{alternation})(?!\w)", re.IGNORECASE)
    return pattern, lookup


def _apply_with_count(
    text: str,
    pattern: re.Pattern[str] | None,
    lookup: Mapping[str, str],
) -> tuple[str, int]:
    if not text:
        return text, 0
    normalized = _normalize_unicode_text(text)
    if pattern is None:
        return normalized, 0

    replacements = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal replacements
        matched = match.group(0)
        key = _WHITESPACE_RE.sub(" ", matched).lower()
        replacement = lookup.get(key, matched)
        if replacement != matched:
            replacements += 1
        return replacement

    # Single-pass regex substitution ensures replacement text is never re-scanned.
    return pattern.sub(_replace, normalized), replacements


def apply_pronunciation_glossary(
    text: str,
    glossary: Mapping[str, str] | None = None,
    *,
    overrides: Mapping[str, str] | None = None,
    glossary_path: Path | str | None = None,
) -> str:
    """Apply safe single-pass word-boundary pronunciation replacements to ``text``."""
    resolved = (
        dict(glossary)
        if glossary is not None and overrides is None and glossary_path is None
        else _resolve_glossary(glossary, overrides=overrides, glossary_path=glossary_path)
    )
    pattern, lookup = _build_pattern_and_lookup(resolved)
    updated, _ = _apply_with_count(text, pattern, lookup)
    return updated


def _resolve_glossary(
    glossary: Mapping[str, str] | None,
    *,
    overrides: Mapping[str, str] | None,
    glossary_path: Path | str | None,
) -> dict[str, str]:
    base = (
        dict(glossary)
        if glossary is not None
        else load_pronunciation_glossary(glossary_path=glossary_path)
    )
    if glossary is not None and glossary_path is not None:
        path = Path(glossary_path)
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, Mapping):
                for key, value in raw.items():
                    if isinstance(key, str) and isinstance(value, str) and key.strip():
                        base[key] = value
    if overrides is not None:
        for key, value in overrides.items():
            if isinstance(key, str) and isinstance(value, str) and key.strip():
                base[key] = value
    return base


def _apply_to_segment_list(
    segments: list[Any],
    pattern: re.Pattern[str] | None,
    lookup: Mapping[str, str],
) -> int:
    total = 0
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        raw_text = segment.get("text")
        if not isinstance(raw_text, str):
            continue
        segment.setdefault("original_text", raw_text)
        updated, count = _apply_with_count(raw_text, pattern, lookup)
        segment["text"] = updated
        total += count
    return total


def apply_glossary_to_cuesheet(
    cuesheet: Mapping[str, Any],
    glossary: Mapping[str, str] | None = None,
    *,
    overrides: Mapping[str, str] | None = None,
    glossary_path: Path | str | None = None,
) -> dict[str, Any]:
    """Return a deep copy of ``cuesheet`` with glossary pronunciations applied to segments."""
    copied: dict[str, Any] = copy.deepcopy(dict(cuesheet))
    resolved = _resolve_glossary(glossary, overrides=overrides, glossary_path=glossary_path)
    pattern, lookup = _build_pattern_and_lookup(resolved)

    total_replacements = 0
    chapters = copied.get("chapters")
    if isinstance(chapters, list):
        for chapter in chapters:
            if not isinstance(chapter, dict):
                continue
            segments = chapter.get("segments")
            if isinstance(segments, list):
                total_replacements += _apply_to_segment_list(segments, pattern, lookup)

    top_segments = copied.get("segments")
    if isinstance(top_segments, list):
        total_replacements += _apply_to_segment_list(top_segments, pattern, lookup)

    copied["glossary_applied"] = True
    copied["glossary_replacements_count"] = total_replacements
    return copied
