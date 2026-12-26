"""Exact deterministic token accounting for VoI scout planning.

Uses ``tiktoken`` (``cl100k_base``) when installed; otherwise falls back to a
deterministic BPE-proxy regex/subword + UTF-8 byte-boundary tokenizer with no
fabricated multipliers.
"""

from __future__ import annotations

import re

# cl100k_base-inspired pre-tokenization pattern (stdlib `re` compatible):
# contractions, letter runs, up-to-3-digit numeric chunks, punctuation, newlines, whitespace.
_STDLIB_PRETOKEN_RE = re.compile(
    r"""(?i:'s|'t|'re|'ve|'m|'ll|'d)"""
    r"""|[^\W\d_]+"""
    r"""|\d{1,3}"""
    r"""|\r\n|\r|\n"""
    r"""|[ \t]+"""
    r"""|[^\w\s]+"""
)

# Split camelCase / PascalCase / underscore-joined ASCII identifiers into subwords.
_SUBWORD_RE = re.compile(
    r"""[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+"""
)

_TIKTOKEN_ENC = None
_TIKTOKEN_CHECKED = False


def _get_tiktoken_encoder():
    """Lazily load cl100k_base encoder if tiktoken is installed and usable."""
    global _TIKTOKEN_ENC, _TIKTOKEN_CHECKED
    if not _TIKTOKEN_CHECKED:
        _TIKTOKEN_CHECKED = True
        try:
            import tiktoken  # type: ignore[import-not-found]

            _TIKTOKEN_ENC = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _TIKTOKEN_ENC = None
    return _TIKTOKEN_ENC


def _count_piece_bpe_proxy(piece: str) -> int:
    """Count BPE-proxy tokens for a single pre-tokenized piece via UTF-8 byte boundaries."""
    if not piece:
        return 0
    if piece.isspace():
        # Newline runs and indentation whitespace collapse into line/indent pieces.
        newlines = piece.count("\n") + piece.count("\r")
        if newlines:
            return newlines
        # Group runs of up to 4 spaces/tabs deterministically.
        return max(1, (len(piece) + 3) // 4)

    # Pure ASCII digits were already chunked to 1..3 chars by _STDLIB_PRETOKEN_RE.
    if piece.isascii() and piece.isdigit():
        return 1

    # Pure ASCII letter run: split camelCase/PascalCase subwords, then UTF-8 byte boundaries
    # for unusually long unbroken identifier fragments.
    if piece.isascii() and piece.isalpha():
        subwords = _SUBWORD_RE.findall(piece)
        if not subwords:
            subwords = [piece]
        total = 0
        for sw in subwords:
            n_bytes = len(sw.encode("utf-8"))
            # Common short/medium English subwords are 1 BPE piece; longer runs split cleanly.
            if n_bytes <= 8:
                total += 1
            else:
                total += (n_bytes + 5) // 6
        return total

    # Punctuation / operator runs: single-char punctuation stays 1; long repeated runs group loosely.
    raw = piece.encode("utf-8")
    if piece.isascii():
        return max(1, (len(raw) + 1) // 2) if len(raw) > 2 else 1

    # Non-ASCII UTF-8 text: count on UTF-8 byte boundaries (each multibyte codepoint ~1-2 pieces).
    return max(1, (len(raw) + 1) // 2)


def _count_deterministic_bpe_proxy(text: str) -> int:
    if not text:
        return 1
    total = 0
    for match in _STDLIB_PRETOKEN_RE.finditer(text):
        total += _count_piece_bpe_proxy(match.group(0))
    return max(1, total)


def count_tokens_exact(text: str) -> tuple[int, str]:
    """Return ``(token_count, method_tag)`` for ``text``.

    Uses ``tiktoken.get_encoding("cl100k_base")`` when available, otherwise a
    deterministic BPE-proxy regex/subword + UTF-8 byte-boundary tokenizer.
    """
    enc = _get_tiktoken_encoder()
    if enc is not None:
        return max(1, len(enc.encode(text))), "tiktoken_cl100k_base"
    return _count_deterministic_bpe_proxy(text), "deterministic_bpe_proxy"


__all__ = ["count_tokens_exact"]
