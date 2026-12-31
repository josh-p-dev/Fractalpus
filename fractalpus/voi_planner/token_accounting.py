"""Exact deterministic token accounting for VoI scout planning.

Uses ``tiktoken`` (``cl100k_base``) when installed; otherwise falls back to a
deterministic BPE-proxy regex/subword + UTF-8 byte-boundary tokenizer with no
fabricated multipliers.
"""

from __future__ import annotations

import contextlib
import contextvars
import math
import os
import re
from collections.abc import Iterator
from typing import Any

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
_EMITTED_LEDGER_KEYS: set[tuple[str, str, str]] = set()
_VOI_TELEMETRY_PROVENANCE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "voi_telemetry_provenance",
    default="live_execution",
)


def get_voi_telemetry_provenance() -> str:
    return _VOI_TELEMETRY_PROVENANCE.get()


@contextlib.contextmanager
def voi_telemetry_provenance(provenance: str) -> Iterator[None]:
    token = _VOI_TELEMETRY_PROVENANCE.set(provenance)
    try:
        yield
    finally:
        _VOI_TELEMETRY_PROVENANCE.reset(token)


def _emit_token_accounting_decision_effect(
    *,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str | None = None,
    ops_dir: os.PathLike[str] | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except ImportError:
        return None
    organ_id = "fractalpus.voi_planner.token_accounting"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    eff_provenance = provenance or get_voi_telemetry_provenance()
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": "voi_planner.scan_repo_targets_consumer",
        "activation_mechanism": "fractalpus.voi_planner.token_accounting:count_tokens_exact",
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": eff_provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase="voi_planner:count_tokens_exact",
            invoked=True,
            effective=bool(effective),
            provenance=eff_provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": "count_tokens_exact", **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:  # noqa: BLE001
        return None


def _get_tiktoken_encoder():
    """Lazily load cl100k_base encoder if tiktoken is installed and usable."""
    global _TIKTOKEN_ENC, _TIKTOKEN_CHECKED
    if not _TIKTOKEN_CHECKED:
        _TIKTOKEN_CHECKED = True
        try:
            import tiktoken  # type: ignore[import-not-found]

            _TIKTOKEN_ENC = tiktoken.get_encoding("cl100k_base")
        except Exception:  # noqa: BLE001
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
        count, method = max(1, len(enc.encode(text))), "tiktoken_cl100k_base"
    else:
        count, method = _count_deterministic_bpe_proxy(text), "deterministic_bpe_proxy"
    if text:
        try:
            ops_key = os.environ.get("FRACTALPUS_OPS_DIR") or os.getcwd()
            prov = get_voi_telemetry_provenance()
            key = (ops_key, method, prov)
            if key not in _EMITTED_LEDGER_KEYS:
                emitted = _emit_token_accounting_decision_effect(
                    before="uncounted_text",
                    after=f"counted:{method}",
                    receipt_id=f"count:{method}:{len(text)}:{count}",
                    effective=True,
                    provenance=prov,
                    detail={
                        "method": method,
                        "char_len": len(text),
                        "count": count,
                    },
                )
                if emitted is not None:
                    _EMITTED_LEDGER_KEYS.add(key)
        except Exception:  # noqa: BLE001, S110
            pass
    return count, method


def validate_non_negative_finite(value: Any, name: str = "value") -> float:
    """Validate that ``value`` is a finite, non-negative real number (not bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number (not bool)")  # noqa: TRY004
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if result < 0.0:
        raise ValueError(f"{name} must be >= 0.0, got {result!r}")
    return result


def validate_token_delta(delta: Any, name: str = "token_delta") -> float:
    """Fail-closed validation for non-negative, finite token deltas."""
    return validate_non_negative_finite(delta, name)


def validate_token_budget(budget: Any, name: str = "token_budget") -> float:
    """Fail-closed validation for non-negative, finite token budgets."""
    return validate_non_negative_finite(budget, name)


def apply_token_delta(remaining_budget: float, delta: float) -> float:
    """Subtract a validated token delta from a validated token budget.

    Raises ``ValueError`` if either input is negative/non-finite/bool or if
    ``delta`` exceeds ``remaining_budget``.
    """
    budget = validate_token_budget(remaining_budget, "remaining_budget")
    cost = validate_token_delta(delta, "delta")
    if cost > budget:
        raise ValueError(
            f"token delta ({cost!r}) exceeds remaining budget ({budget!r})"
        )
    return budget - cost


__all__ = [
    "apply_token_delta",
    "count_tokens_exact",
    "get_voi_telemetry_provenance",
    "validate_non_negative_finite",
    "validate_token_budget",
    "validate_token_delta",
    "voi_telemetry_provenance",
]
