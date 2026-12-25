"""Agent-native semantic needle-in-a-haystack search powered by Jev System-1.

Provides boundary-aware semantic text tiling safely inside jev-1.16.0's
32k per-question / 64k per-request default context (never enabling the
262k long-context danger zone by default), an atomic thread-safe SearchBudget,
Stage-1 broad parallel noul screening with companion abstention, Stage-2
targeted zoom returning exact ``path:Lstart-Lend`` citations, and deterministic
fail-closed fallback. Pure Python 3.10+ standard library.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
import inspect
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable

try:
    from scripts._sibling_loader import (
        load_sibling_module as _load_sibling_module,
        try_load_sibling_module as _try_load_sibling_module,
    )
except ImportError:
    try:
        from _sibling_loader import (  # type: ignore[no-redef]
            load_sibling_module as _load_sibling_module,
            try_load_sibling_module as _try_load_sibling_module,
        )
    except ImportError:
        import importlib.util as _importlib_util

        _sl_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        _sl_spec = _importlib_util.spec_from_file_location("scripts._sibling_loader", _sl_path)
        if _sl_spec is None or _sl_spec.loader is None:
            raise ImportError(f"Unable to load _sibling_loader from {_sl_path}")
        _sl_mod = _importlib_util.module_from_spec(_sl_spec)
        sys.modules.setdefault("scripts._sibling_loader", _sl_mod)
        _sl_spec.loader.exec_module(_sl_mod)
        _load_sibling_module = _sl_mod.load_sibling_module
        _try_load_sibling_module = _sl_mod.try_load_sibling_module

try:
    from scripts import jev_adapter
except (ImportError, OSError):
    try:
        import jev_adapter  # type: ignore[no-redef]
    except (ImportError, OSError):
        try:
            jev_adapter = _load_sibling_module("jev_adapter")  # type: ignore[assignment]
        except (ImportError, OSError):
            jev_adapter = None  # type: ignore[assignment]

try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary  # type: ignore[no-redef]
    except ImportError:
        _se_mod = _try_load_sibling_module("summary_emitter")
        if _se_mod is not None:
            emit_summary = _se_mod.emit_summary
        else:
            def emit_summary(payload: Any, stream: Any = None) -> None:  # type: ignore[misc]
                (stream or sys.stdout).write(json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n")

DEFAULT_MODEL = (
    getattr(jev_adapter, "DEFAULT_MODEL", "jev-1.16.0")
    if jev_adapter is not None
    else "jev-1.16.0"
)
DEFAULT_LEDGER_PATH = Path(".ops") / "routing_ledger.jsonl"
TYPESAFE_STD_2027_INPUT_USD_PER_1M: float | None = None
try:
    from fractalpus.budget.ledger import (
        TYPESAFE_STD_2027_INPUT_USD_PER_1M as _LEDGER_INPUT_USD_PER_1M,
    )
    TYPESAFE_STD_2027_INPUT_USD_PER_1M = _LEDGER_INPUT_USD_PER_1M
except ImportError:
    _ledger_mod = sys.modules.get("fractalpus.budget.ledger")
    if _ledger_mod is not None and hasattr(_ledger_mod, "TYPESAFE_STD_2027_INPUT_USD_PER_1M"):
        TYPESAFE_STD_2027_INPUT_USD_PER_1M = getattr(_ledger_mod, "TYPESAFE_STD_2027_INPUT_USD_PER_1M")
    else:
        _ledger_path = Path(__file__).resolve().parent.parent / "fractalpus" / "budget" / "ledger.py"
        if _ledger_path.is_file():
            import importlib.util as _importlib_util

            _ledger_spec = _importlib_util.spec_from_file_location("fractalpus.budget.ledger", _ledger_path)
            if _ledger_spec is not None and _ledger_spec.loader is not None:
                _prev_ledger_mod = sys.modules.get("fractalpus.budget.ledger")
                _ledger_mod = _importlib_util.module_from_spec(_ledger_spec)
                sys.modules["fractalpus.budget.ledger"] = _ledger_mod
                try:
                    _ledger_spec.loader.exec_module(_ledger_mod)
                    TYPESAFE_STD_2027_INPUT_USD_PER_1M = getattr(
                        _ledger_mod, "TYPESAFE_STD_2027_INPUT_USD_PER_1M", None
                    )
                except Exception:
                    if _prev_ledger_mod is None:
                        sys.modules.pop("fractalpus.budget.ledger", None)
                    else:
                        sys.modules["fractalpus.budget.ledger"] = _prev_ledger_mod
                    TYPESAFE_STD_2027_INPUT_USD_PER_1M = None
    if TYPESAFE_STD_2027_INPUT_USD_PER_1M is None and jev_adapter is not None:
        TYPESAFE_STD_2027_INPUT_USD_PER_1M = getattr(
            jev_adapter, "TYPESAFE_STD_2027_INPUT_USD_PER_1M", None
        )

DEFAULT_INPUT_USD_PER_MTOK: float | None = TYPESAFE_STD_2027_INPUT_USD_PER_1M
DEFAULT_MAX_SECONDS = 2.5
DEFAULT_CALLER_SCOPE = "jev_tile_search"
MAX_QUESTION_CONTEXT_CHARS = 24000
MAX_REQUEST_CONTEXT_CHARS = 48000
DEFAULT_TILE_MAX_CHARS = 12000
DEFAULT_TILE_OVERLAP_CHARS = 400

_DIFF_HEADER_RE = re.compile(r"^(?:diff --git |=== |--- )")
_TRACEBACK_RE = re.compile(r"^Traceback \(most recent call last\):")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]{2,}")


@dataclass(frozen=True)
class Tile:
    """A boundary-aware slice of text with exact 1-based line coordinates."""

    tile_id: str
    path: str
    start_line: int
    end_line: int
    text: str
    boundary_kind: str


class SearchBudget:
    """Atomic, thread-safe request/token/time budget checked before every Jev call."""

    def __init__(
        self,
        max_requests: int = 16,
        max_tokens: int = 64000,
        max_seconds: float = DEFAULT_MAX_SECONDS,
        max_workers: int | None = None,
    ) -> None:
        self.max_requests = max(0, int(max_requests))
        self.max_tokens = max(0, int(max_tokens))
        self.max_seconds = max(0.0, float(max_seconds))
        self.max_workers = max(1, int(max_workers)) if max_workers is not None else None
        self._start = time.monotonic()
        self._lock = threading.Lock()
        self.requests_used = 0
        self.tokens_used = 0

    def remaining_requests(self) -> int:
        with self._lock:
            return max(0, self.max_requests - self.requests_used)

    def elapsed_seconds(self) -> float:
        return time.monotonic() - self._start

    def remaining_seconds(self) -> float | None:
        if self.max_seconds <= 0:
            return None
        return max(0.0, self.max_seconds - self.elapsed_seconds())

    def exhausted_reason(self) -> str | None:
        with self._lock:
            if self.requests_used >= self.max_requests:
                return "max_requests_exhausted"
            if self.tokens_used >= self.max_tokens:
                return "max_tokens_exhausted"
            if self.max_seconds > 0 and self.elapsed_seconds() >= self.max_seconds:
                return "max_seconds_exhausted"
            return None

    def try_consume(self, requests: int = 1, tokens: int = 0) -> bool:
        """Atomically reserve budget before an API call. Returns False if exhausted."""
        with self._lock:
            if self.max_seconds > 0 and (time.monotonic() - self._start) >= self.max_seconds:
                return False
            if self.requests_used + requests > self.max_requests:
                return False
            if self.tokens_used + tokens > self.max_tokens:
                return False
            self.requests_used += requests
            self.tokens_used += tokens
            return True

    def record_tokens(self, tokens: int | None) -> None:
        """Record actual token usage returned by the API."""
        if tokens is None or tokens <= 0:
            return
        with self._lock:
            self.tokens_used += int(tokens)


@dataclass(frozen=True)
class Citation:
    """Exact source citation pointing to a matched line range."""

    path: str
    start_line: int
    end_line: int
    score: float
    snippet: str
    tile_id: str
    stage: int

    def format(self) -> str:
        return f"{self.path}:L{self.start_line}-L{self.end_line}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "citation": self.format(),
            "path": self.path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "score": round(float(self.score), 4),
            "snippet": self.snippet,
            "tile_id": self.tile_id,
            "stage": self.stage,
        }


@dataclass(frozen=True)
class TileSearchResult:
    """Structured result envelope for semantic haystack search."""

    status: str
    query: str
    citations: list[Citation]
    tiles_scanned: int
    tiles_zoomed: int
    budget_exhausted: bool
    fallback_reason: str | None
    requests_used: int
    tokens_used: int
    abstained: bool
    tiles_failed: int = 0
    tiles_succeeded: int = 0
    failed_reasons: list[str] = field(default_factory=list)
    partial_coverage: bool = False

    @property
    def failure_reasons(self) -> list[str]:
        """Canonical alias for ``failed_reasons`` shared with consumers."""
        return list(self.failed_reasons)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "query": self.query,
            "citations": [c.to_dict() for c in self.citations],
            "tiles_scanned": self.tiles_scanned,
            "tiles_zoomed": self.tiles_zoomed,
            "budget_exhausted": self.budget_exhausted,
            "fallback_reason": self.fallback_reason,
            "requests_used": self.requests_used,
            "tokens_used": self.tokens_used,
            "abstained": self.abstained,
            "tiles_failed": self.tiles_failed,
            "tiles_succeeded": self.tiles_succeeded,
            "failed_reasons": list(self.failed_reasons),
            "failure_reasons": list(self.failed_reasons),
            "partial_coverage": self.partial_coverage,
        }


def _detect_boundary(line: str) -> str | None:
    """Classify structural boundaries for semantic tiling."""
    if _DIFF_HEADER_RE.match(line):
        return "diff_header"
    if _TRACEBACK_RE.match(line):
        return "traceback"
    if line.startswith("{") and len(line.strip()) > 1:
        return "json_record"
    if not line.strip():
        return "blank_line"
    return None


def tile_text(
    text: str,
    path: str = "<input>",
    *,
    max_chars: int = DEFAULT_TILE_MAX_CHARS,
    overlap_chars: int = DEFAULT_TILE_OVERLAP_CHARS,
) -> list[Tile]:
    """Split text into boundary-aware tiles with overlap and exact 1-based line numbers.

    Always caps tile size at ``MAX_QUESTION_CONTEXT_CHARS`` so default requests
    stay safely inside jev-1.16.0's 32k per-question context limit.
    """
    if not text or not text.strip():
        return []

    effective_max = max(256, min(int(max_chars), MAX_QUESTION_CONTEXT_CHARS))
    effective_overlap = max(0, min(int(overlap_chars), effective_max // 4))

    lines = text.splitlines(keepends=True)
    if not lines:
        return []

    tiles: list[Tile] = []
    start_idx = 0
    total_lines = len(lines)
    tile_num = 0

    while start_idx < total_lines:
        cur_chars = 0
        end_idx = start_idx
        last_boundary_idx: int | None = None
        last_boundary_kind = "char_limit"

        while end_idx < total_lines:
            line = lines[end_idx]
            line_len = len(line)
            if cur_chars > 0 and cur_chars + line_len > effective_max:
                break
            b_kind = _detect_boundary(line)
            if b_kind is not None and end_idx > start_idx:
                # Prefer cutting right before strong structural boundaries when reasonably full.
                if b_kind in ("diff_header", "traceback", "json_record") and cur_chars >= effective_max // 3:
                    last_boundary_idx = end_idx
                    last_boundary_kind = b_kind
                    break
                if cur_chars >= effective_max // 2:
                    last_boundary_idx = end_idx
                    last_boundary_kind = b_kind
            cur_chars += line_len
            end_idx += 1

        if end_idx < total_lines and last_boundary_idx is not None and last_boundary_idx > start_idx:
            cut_idx = last_boundary_idx
            boundary_kind = last_boundary_kind
        else:
            cut_idx = max(start_idx + 1, end_idx)
            boundary_kind = "eof" if cut_idx >= total_lines else "char_limit"

        chunk = "".join(lines[start_idx:cut_idx])
        tile_num += 1
        tiles.append(
            Tile(
                tile_id=f"t{tile_num:04d}",
                path=path,
                start_line=start_idx + 1,
                end_line=cut_idx,
                text=chunk,
                boundary_kind=boundary_kind,
            )
        )

        if cut_idx >= total_lines:
            break

        # Compute overlap start index walking backwards from cut_idx.
        overlap_acc = 0
        next_start = cut_idx
        while next_start > start_idx + 1 and overlap_acc < effective_overlap:
            prev_len = len(lines[next_start - 1])
            if overlap_acc + prev_len > effective_overlap and next_start < cut_idx:
                break
            overlap_acc += prev_len
            next_start -= 1
        start_idx = next_start if next_start > start_idx else cut_idx

    return tiles


def _tokenize_query(query: str) -> list[str]:
    tokens = [t.lower() for t in _TOKEN_RE.findall(query)]
    return list(dict.fromkeys(tokens))


def extract_deterministic_matches(
    text: str,
    query: str,
    path: str = "<input>",
    top_k: int = 5,
) -> list[Citation]:
    """Deterministically score lines by query token overlap and return citations."""
    if not text or not text.strip():
        return []
    tokens = _tokenize_query(query)
    if not tokens:
        return []

    lines = text.splitlines()
    scored: list[tuple[float, int]] = []
    for idx, line in enumerate(lines):
        lower = line.lower()
        hits = sum(1 for tok in tokens if tok in lower)
        if hits > 0:
            scored.append((hits / len(tokens), idx))

    if not scored:
        return []

    scored.sort(key=lambda item: (-item[0], item[1]))
    citations: list[Citation] = []
    seen_ranges: list[tuple[int, int]] = []

    for score, idx in scored:
        s_line = max(1, idx + 1 - 1)
        e_line = min(len(lines), idx + 1 + 1)
        if any(not (e_line < a or s_line > b) for a, b in seen_ranges):
            continue
        seen_ranges.append((s_line, e_line))
        snippet = lines[idx].strip()[:200]
        citations.append(
            Citation(
                path=path,
                start_line=s_line,
                end_line=e_line,
                score=score,
                snippet=snippet,
                tile_id="det",
                stage=0,
            )
        )
        if len(citations) >= max(1, top_k):
            break

    return citations


def _has_valid_noul_answer(answer: Any, qid: str) -> bool:
    """Return True iff ``answer`` has a non-empty ``answers`` map and a finite
    numeric (non-bool) ``noul`` score in ``[0.0, 1.0]`` for ``qid``.
    """
    if not isinstance(answer, Mapping):
        return False
    answers = answer.get("answers")
    if not isinstance(answers, Mapping) or not answers:
        return False
    node = answers.get(qid)
    if isinstance(node, Mapping):
        val = node.get("noul")
    else:
        val = node
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    fval = float(val)
    return math.isfinite(fval) and 0.0 <= fval <= 1.0


def _extract_noul_value(answer: Mapping[str, Any] | None, qid: str, default: float = 0.0) -> float:
    if not isinstance(answer, Mapping):
        return default
    answers = answer.get("answers")
    if not isinstance(answers, Mapping):
        return default
    node = answers.get(qid)
    if isinstance(node, Mapping):
        val = node.get("noul")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    if isinstance(node, (int, float)) and not isinstance(node, bool):
        return float(node)
    return default


def _build_stage1_questions(
    query: str,
    criteria: Mapping[str, str] | None,
) -> list[dict[str, Any]]:
    questions: list[dict[str, Any]] = [
        {
            "id": "has_relevant_match",
            "type": "noul",
            "instructions": (
                f"Does this text tile contain concrete evidence relevant to: {query}?"
            ),
        },
        {
            "id": "is_noise_only",
            "type": "noul",
            "instructions": (
                "Is this text tile purely irrelevant noise or boilerplate with no useful signal?"
            ),
        },
    ]
    if criteria:
        for key, desc in criteria.items():
            questions.append(
                {
                    "id": str(key),
                    "type": "noul",
                    "instructions": str(desc),
                }
            )
    return questions


def _call_ask_pack(
    state: Mapping[str, Any],
    questions: Sequence[Mapping[str, Any]],
    *,
    model: str,
    opener: Callable[..., Any] | None,
    caller_scope: str = DEFAULT_CALLER_SCOPE,
    parent_event_id: str | None = None,
    receipt_ledger_path: Path | str | None = None,
    timeout_s: float | None = None,
) -> Any:
    """Invoke ``jev_adapter.ask_pack`` forwarding only kwargs its signature accepts."""
    ask_fn = jev_adapter.ask_pack
    candidate_kwargs: dict[str, Any] = {
        "model": model,
        "long_context": False,
        "opener": opener,
        "caller_scope": caller_scope,
    }
    if timeout_s is not None:
        candidate_kwargs["timeout_s"] = max(0.0, float(timeout_s))
    if parent_event_id is not None:
        candidate_kwargs["parent_event_id"] = parent_event_id
    if receipt_ledger_path is not None:
        candidate_kwargs["receipt_ledger_path"] = receipt_ledger_path

    try:
        sig = inspect.signature(ask_fn)
        has_var_kw = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if has_var_kw:
            kwargs = candidate_kwargs
        else:
            kwargs = {k: v for k, v in candidate_kwargs.items() if k in sig.parameters}
    except (ValueError, TypeError):
        kwargs = {
            "model": model,
            "long_context": False,
            "opener": opener,
        }

    return ask_fn(state, questions, **kwargs)


class _RetryAfterPacer:
    """Shared thread-safe backoff coordinator for 429 / Retry-After responses."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._backoff_until = 0.0

    def wait_if_needed(self, *, deadline_mono: float | None = None) -> bool:
        """Sleep until any active Retry-After deadline, bounded by ``deadline_mono``.

        Returns False if ``deadline_mono`` would be reached before the call can proceed.
        """
        with self._lock:
            until = self._backoff_until
        now = time.monotonic()
        if deadline_mono is not None and now >= deadline_mono:
            return False
        if until <= now:
            return True
        if deadline_mono is not None and until >= deadline_mono:
            return False
        sleep_s = until - now
        if sleep_s > 0:
            time.sleep(sleep_s)
        return deadline_mono is None or time.monotonic() < deadline_mono

    def note_retry_after(
        self,
        retry_after_s: float | None,
        *,
        default_backoff_s: float = 0.25,
        deadline_mono: float | None = None,
    ) -> None:
        """Advance the shared backoff deadline after a 429 / Retry-After response."""
        delay = (
            float(retry_after_s)
            if (retry_after_s is not None and math.isfinite(retry_after_s) and retry_after_s > 0)
            else float(default_backoff_s)
        )
        target = time.monotonic() + delay
        if deadline_mono is not None:
            target = min(target, deadline_mono)
        with self._lock:
            if target > self._backoff_until:
                self._backoff_until = target


def _extract_retry_after_seconds(decision: Any) -> tuple[bool, float | None]:
    """Inspect a Jev decision object for 429 rate-limit signals and Retry-After seconds."""
    retry_after_s: float | None = None
    for attr in ("retry_after_s", "retry_after"):
        raw = getattr(decision, attr, None)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if math.isfinite(val) and val > 0:
                retry_after_s = val
                break

    for status_attr in ("http_status", "status_code"):
        code = getattr(decision, status_attr, None)
        if code == 429:
            return True, retry_after_s

    for text_attr in ("fallback_reason", "error_code", "http_error_summary"):
        raw_text = getattr(decision, text_attr, None)
        if isinstance(raw_text, str):
            lowered = raw_text.lower()
            if "429" in lowered or "rate_limit" in lowered or "retry_after" in lowered:
                return True, retry_after_s

    return (retry_after_s is not None), retry_after_s


def _resolve_max_workers(
    tile_count: int,
    budget: SearchBudget,
    max_workers: int | None = None,
) -> int:
    """Derive Stage-1 worker concurrency from caller override, budget, and pending tiles."""
    pending = max(1, int(tile_count))
    explicit = max_workers if max_workers is not None else budget.max_workers
    if explicit is not None:
        return max(1, min(pending, int(explicit)))
    rem_requests = budget.remaining_requests()
    if rem_requests > 0:
        return max(1, min(pending, rem_requests))
    return pending


def _screen_tile(
    tile: Tile,
    query: str,
    criteria: Mapping[str, str] | None,
    budget: SearchBudget,
    *,
    model: str,
    opener: Callable[..., Any] | None,
    caller_scope: str = DEFAULT_CALLER_SCOPE,
    parent_event_id: str | None = None,
    receipt_ledger_path: Path | str | None = None,
    timeout_s: float | None = None,
    deadline_mono: float | None = None,
    pacer: _RetryAfterPacer | None = None,
    stage: int = 1,
) -> tuple[Tile, float, bool, str | None]:
    """Screen a single tile with Jev noul questions while respecting SearchBudget."""
    if pacer is not None and not pacer.wait_if_needed(deadline_mono=deadline_mono):
        return tile, 0.0, True, "max_seconds_exhausted"
    if deadline_mono is not None and time.monotonic() >= deadline_mono:
        return tile, 0.0, True, "max_seconds_exhausted"
    if not budget.try_consume(requests=1, tokens=0):
        return tile, 0.0, True, budget.exhausted_reason() or "budget_exhausted"

    effective_timeout: float | None = None
    if timeout_s is not None:
        effective_timeout = max(0.0, float(timeout_s))
    rem_budget = budget.remaining_seconds()
    if rem_budget is not None:
        effective_timeout = rem_budget if effective_timeout is None else min(effective_timeout, rem_budget)
    if deadline_mono is not None:
        rem_deadline = max(0.0, deadline_mono - time.monotonic())
        effective_timeout = rem_deadline if effective_timeout is None else min(effective_timeout, rem_deadline)

    state = {
        "path": tile.path,
        "tile_id": tile.tile_id,
        "line_range": f"L{tile.start_line}-L{tile.end_line}",
        "text": tile.text[:MAX_QUESTION_CONTEXT_CHARS],
    }
    questions = _build_stage1_questions(query, criteria)
    decision = _call_ask_pack(
        state,
        questions,
        model=model,
        opener=opener,
        caller_scope=caller_scope,
        parent_event_id=parent_event_id,
        receipt_ledger_path=receipt_ledger_path,
        timeout_s=effective_timeout,
    )
    budget.record_tokens(getattr(decision, "input_tokens", None))
    status = getattr(decision, "status", None)
    answer = getattr(decision, "answer", None)
    if status != "ok" or answer is None:
        if pacer is not None:
            is_rate_limited, retry_after_s = _extract_retry_after_seconds(decision)
            if is_rate_limited:
                pacer.note_retry_after(retry_after_s, deadline_mono=deadline_mono)
        return tile, 0.0, False, getattr(decision, "fallback_reason", None) or status
    if not _has_valid_noul_answer(answer, "has_relevant_match"):
        return tile, 0.0, False, "invalid_response"

    rel_score = _extract_noul_value(answer, "has_relevant_match", 0.0)
    noise_score = _extract_noul_value(answer, "is_noise_only", 0.0)
    combined = max(0.0, min(1.0, rel_score * (1.0 - 0.5 * noise_score)))
    return tile, combined, False, None


def search_haystack(
    text: str,
    query: str,
    *,
    path: str = "<input>",
    budget: SearchBudget | None = None,
    criteria: Mapping[str, str] | None = None,
    model: str = DEFAULT_MODEL,
    opener: Callable[..., Any] | None = None,
    transport: Callable[..., Any] | None = None,
    caller_scope: str = DEFAULT_CALLER_SCOPE,
    parent_event_id: str | None = None,
    receipt_ledger_path: Path | str | None = None,
    deadline_s: float | None = None,
    timeout_s: float | None = None,
    live: bool | None = None,
    threshold: float = 0.5,
    abstention_threshold: float = 0.3,
    top_k: int = 5,
    max_chars: int = DEFAULT_TILE_MAX_CHARS,
    overlap_chars: int = DEFAULT_TILE_OVERLAP_CHARS,
    max_workers: int | None = None,
) -> TileSearchResult:
    """Run two-stage semantic needle-in-a-haystack search over ``text``.

    Stage 1 screens boundary-aware tiles in parallel with ``noul`` questions.
    Stage 2 zooms into top hits with smaller sub-tiles to return exact
    ``path:Lstart-Lend`` citations. Irrelevant haystacks fail closed with
    ``status="no_match"`` and ``abstained=True``.
    """
    t0 = time.monotonic()
    if budget is not None:
        active_budget = budget
    else:
        if deadline_s is not None:
            default_secs = max(0.0, float(deadline_s))
        elif timeout_s is not None:
            default_secs = max(0.0, float(timeout_s))
        else:
            default_secs = DEFAULT_MAX_SECONDS
        active_budget = SearchBudget(max_seconds=default_secs)

    deadline_mono: float | None = None
    if deadline_s is not None:
        deadline_mono = t0 + max(0.0, float(deadline_s))
    if active_budget.max_seconds > 0:
        budget_deadline = active_budget._start + active_budget.max_seconds
        deadline_mono = budget_deadline if deadline_mono is None else min(deadline_mono, budget_deadline)

    effective_opener = opener if opener is not None else transport

    if not text or not text.strip():
        return TileSearchResult(
            status="no_match",
            query=query,
            citations=[],
            tiles_scanned=0,
            tiles_zoomed=0,
            budget_exhausted=False,
            fallback_reason="empty_haystack",
            requests_used=active_budget.requests_used,
            tokens_used=active_budget.tokens_used,
            abstained=True,
        )

    tiles = tile_text(text, path=path, max_chars=max_chars, overlap_chars=overlap_chars)
    should_call = (
        jev_adapter is not None
        and (
            bool(live)
            if live is not None
            else (effective_opener is not None or jev_adapter.is_configured())
        )
    )

    if not should_call:
        det = extract_deterministic_matches(text, query, path=path, top_k=top_k)
        status = "fallback_offline" if det else "no_match"
        return TileSearchResult(
            status=status,
            query=query,
            citations=det,
            tiles_scanned=len(tiles),
            tiles_zoomed=0,
            budget_exhausted=False,
            fallback_reason="offline_deterministic",
            requests_used=active_budget.requests_used,
            tokens_used=active_budget.tokens_used,
            abstained=not bool(det),
        )

    stage1_hits: list[tuple[Tile, float]] = []
    budget_exhausted = False
    fallback_reason: str | None = None
    tiles_failed = 0
    tiles_succeeded = 0
    failed_reasons: list[str] = []

    pacer = _RetryAfterPacer()
    resolved_max_workers = _resolve_max_workers(len(tiles), active_budget, max_workers=max_workers)
    with ThreadPoolExecutor(max_workers=resolved_max_workers) as pool:
        futures = []
        for tile in tiles:
            if deadline_mono is not None and time.monotonic() >= deadline_mono:
                budget_exhausted = True
                reason = "max_seconds_exhausted"
                if fallback_reason is None:
                    fallback_reason = reason
                tiles_failed += 1
                if reason not in failed_reasons:
                    failed_reasons.append(reason)
                continue
            pre_reason = active_budget.exhausted_reason()
            if pre_reason is not None:
                budget_exhausted = True
                if fallback_reason is None:
                    fallback_reason = pre_reason
                tiles_failed += 1
                if pre_reason not in failed_reasons:
                    failed_reasons.append(pre_reason)
                continue
            futures.append(
                pool.submit(
                    _screen_tile,
                    tile,
                    query,
                    criteria,
                    active_budget,
                    model=model,
                    opener=effective_opener,
                    caller_scope=caller_scope,
                    parent_event_id=parent_event_id,
                    receipt_ledger_path=receipt_ledger_path,
                    timeout_s=timeout_s,
                    deadline_mono=deadline_mono,
                    pacer=pacer,
                    stage=1,
                )
            )
        for fut in as_completed(futures):
            tile, score, exhausted, err = fut.result()
            if exhausted:
                budget_exhausted = True
                reason = err or "budget_exhausted"
                if fallback_reason is None:
                    fallback_reason = reason
                tiles_failed += 1
                if reason not in failed_reasons:
                    failed_reasons.append(reason)
            elif err is not None:
                if fallback_reason is None:
                    fallback_reason = err
                tiles_failed += 1
                if err not in failed_reasons:
                    failed_reasons.append(err)
            else:
                tiles_succeeded += 1
                stage1_hits.append((tile, score))

    partial_coverage = tiles_failed > 0 and tiles_succeeded > 0

    if budget_exhausted and not stage1_hits:
        det = extract_deterministic_matches(text, query, path=path, top_k=top_k)
        return TileSearchResult(
            status="fallback" if det else "no_match",
            query=query,
            citations=det,
            tiles_scanned=len(tiles),
            tiles_zoomed=0,
            budget_exhausted=True,
            fallback_reason=fallback_reason or "budget_exhausted",
            requests_used=active_budget.requests_used,
            tokens_used=active_budget.tokens_used,
            abstained=not bool(det),
            tiles_failed=tiles_failed,
            tiles_succeeded=tiles_succeeded,
            failed_reasons=list(failed_reasons),
            partial_coverage=partial_coverage,
        )

    if not stage1_hits:
        det = extract_deterministic_matches(text, query, path=path, top_k=top_k)
        return TileSearchResult(
            status="fallback" if det else "no_match",
            query=query,
            citations=det,
            tiles_scanned=len(tiles),
            tiles_zoomed=0,
            budget_exhausted=budget_exhausted,
            fallback_reason=fallback_reason or "jev_unavailable",
            requests_used=active_budget.requests_used,
            tokens_used=active_budget.tokens_used,
            abstained=not bool(det),
            tiles_failed=tiles_failed,
            tiles_succeeded=tiles_succeeded,
            failed_reasons=list(failed_reasons),
            partial_coverage=partial_coverage,
        )

    stage1_hits.sort(key=lambda item: (-item[1], item[0].start_line))
    best_score = stage1_hits[0][1]

    # Companion noul abstention: fail closed when nothing clears abstention_threshold.
    # Never report clean abstention when one or more tiles failed.
    if best_score < abstention_threshold:
        if tiles_failed > 0:
            det = extract_deterministic_matches(text, query, path=path, top_k=top_k)
            return TileSearchResult(
                status="fallback" if det else "no_match",
                query=query,
                citations=det,
                tiles_scanned=len(tiles),
                tiles_zoomed=0,
                budget_exhausted=budget_exhausted,
                fallback_reason=fallback_reason or "jev_unavailable",
                requests_used=active_budget.requests_used,
                tokens_used=active_budget.tokens_used,
                abstained=not bool(det),
                tiles_failed=tiles_failed,
                tiles_succeeded=tiles_succeeded,
                failed_reasons=list(failed_reasons),
                partial_coverage=partial_coverage,
            )
        return TileSearchResult(
            status="no_match",
            query=query,
            citations=[],
            tiles_scanned=len(tiles),
            tiles_zoomed=0,
            budget_exhausted=budget_exhausted,
            fallback_reason="abstained_low_relevance",
            requests_used=active_budget.requests_used,
            tokens_used=active_budget.tokens_used,
            abstained=True,
            tiles_failed=tiles_failed,
            tiles_succeeded=tiles_succeeded,
            failed_reasons=list(failed_reasons),
            partial_coverage=partial_coverage,
        )

    # Stage 2: zoom into top Stage-1 hits above threshold.
    candidates = [item for item in stage1_hits if item[1] >= threshold][: max(1, top_k)]
    if not candidates:
        candidates = stage1_hits[:1]

    citations: list[Citation] = []
    tiles_zoomed = 0
    for hit_tile, s1_score in candidates:
        if deadline_mono is not None and time.monotonic() >= deadline_mono:
            budget_exhausted = True
            reason = "max_seconds_exhausted"
            if fallback_reason is None:
                fallback_reason = reason
            if reason not in failed_reasons:
                failed_reasons.append(reason)
            break
        pre_reason = active_budget.exhausted_reason()
        if pre_reason is not None:
            budget_exhausted = True
            if fallback_reason is None:
                fallback_reason = pre_reason
            if pre_reason not in failed_reasons:
                failed_reasons.append(pre_reason)
            break
        sub_max = max(256, min(1800, max_chars // 4))
        sub_tiles = tile_text(hit_tile.text, path=hit_tile.path, max_chars=sub_max, overlap_chars=120)
        if len(sub_tiles) <= 1:
            first_line = hit_tile.text.strip().splitlines()[0][:200] if hit_tile.text.strip() else ""
            citations.append(
                Citation(
                    path=hit_tile.path,
                    start_line=hit_tile.start_line,
                    end_line=hit_tile.end_line,
                    score=s1_score,
                    snippet=first_line,
                    tile_id=hit_tile.tile_id,
                    stage=2,
                )
            )
            continue

        for sub in sub_tiles:
            abs_start = hit_tile.start_line + sub.start_line - 1
            abs_end = hit_tile.start_line + sub.end_line - 1
            sub_tile = Tile(
                tile_id=f"{hit_tile.tile_id}.{sub.tile_id}",
                path=hit_tile.path,
                start_line=abs_start,
                end_line=abs_end,
                text=sub.text,
                boundary_kind=sub.boundary_kind,
            )
            _t, s2_score, exhausted, err = _screen_tile(
                sub_tile,
                query,
                None,
                active_budget,
                model=model,
                opener=effective_opener,
                caller_scope=caller_scope,
                parent_event_id=parent_event_id,
                receipt_ledger_path=receipt_ledger_path,
                timeout_s=timeout_s,
                deadline_mono=deadline_mono,
                pacer=pacer,
                stage=2,
            )
            tiles_zoomed += 1
            if exhausted:
                budget_exhausted = True
                reason = err or "budget_exhausted"
                if fallback_reason is None:
                    fallback_reason = reason
                tiles_failed += 1
                if reason not in failed_reasons:
                    failed_reasons.append(reason)
                break
            if err is not None:
                if fallback_reason is None:
                    fallback_reason = err
                tiles_failed += 1
                if err not in failed_reasons:
                    failed_reasons.append(err)
                continue
            tiles_succeeded += 1
            if s2_score >= abstention_threshold:
                snippet = sub.text.strip().splitlines()[0][:200] if sub.text.strip() else ""
                citations.append(
                    Citation(
                        path=sub_tile.path,
                        start_line=sub_tile.start_line,
                        end_line=sub_tile.end_line,
                        score=s2_score,
                        snippet=snippet,
                        tile_id=sub_tile.tile_id,
                        stage=2,
                    )
                )

    if not citations:
        top_tile, top_score = candidates[0]
        snippet = top_tile.text.strip().splitlines()[0][:200] if top_tile.text.strip() else ""
        citations.append(
            Citation(
                path=top_tile.path,
                start_line=top_tile.start_line,
                end_line=top_tile.end_line,
                score=top_score,
                snippet=snippet,
                tile_id=top_tile.tile_id,
                stage=1,
            )
        )

    partial_coverage = tiles_failed > 0 and tiles_succeeded > 0
    citations.sort(key=lambda c: (-c.score, c.start_line))
    return TileSearchResult(
        status="ok",
        query=query,
        citations=citations[: max(1, top_k)],
        tiles_scanned=len(tiles),
        tiles_zoomed=tiles_zoomed,
        budget_exhausted=budget_exhausted,
        fallback_reason=fallback_reason,
        requests_used=active_budget.requests_used,
        tokens_used=active_budget.tokens_used,
        abstained=False,
        tiles_failed=tiles_failed,
        tiles_succeeded=tiles_succeeded,
        failed_reasons=list(failed_reasons),
        partial_coverage=partial_coverage,
    )


def search_file(
    file_path: str | Path,
    query: str,
    **kwargs: Any,
) -> TileSearchResult:
    """Read a UTF-8 file and run ``search_haystack`` with its path for citations."""
    target = Path(file_path)
    text = target.read_text(encoding="utf-8", errors="replace")
    return search_haystack(text, query, path=str(target), **kwargs)


def estimate_usd_cost(
    input_tokens: int | None,
    *,
    usd_per_mtok: float | None = DEFAULT_INPUT_USD_PER_MTOK,
) -> float:
    """Deterministically estimate USD input cost for a tile-search run."""
    if input_tokens is None or isinstance(input_tokens, bool) or input_tokens <= 0:
        return 0.0
    if usd_per_mtok is None:
        return 0.0
    return round((int(input_tokens) / 1_000_000.0) * float(usd_per_mtok), 8)


def _append_ledger_record(ledger_path: str | Path | None, record: Mapping[str, Any]) -> bool:
    """Append a compact JSONL telemetry record; safe no-op on ``OSError``."""
    if ledger_path is None:
        return False
    target = Path(ledger_path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(dict(record), allow_nan=False, sort_keys=True) + "\n")
        return True
    except OSError:
        return False


_REPO_SKIP_DIRS = {".git", ".ops", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache"}
_REPO_ALLOWED_EXTS = {
    ".py", ".md", ".txt", ".json", ".jsonl", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".sh", ".ps1", ".js", ".ts", ".tsx", ".jsx", ".css",
    ".html", ".sql", ".csv",
}
_SENSITIVE_NAME_TOKENS = (
    "secret", "credential", "credentials", "id_rsa", "id_ed25519",
    ".pem", ".key", ".p12", ".pfx", "token",
)


def _is_sensitive_repo_path(rel_posix: str) -> bool:
    """Return True for sensitive or runtime-local paths excluded from repo search."""
    parts = [p.lower() for p in rel_posix.split("/") if p]
    if any(p in _REPO_SKIP_DIRS for p in parts):
        return True
    name = parts[-1] if parts else ""
    if name == ".env" or name.startswith(".env."):
        return True
    if any(tok in name for tok in _SENSITIVE_NAME_TOKENS):
        return True
    return False


def _collect_repo_files(
    repo_dir: Path,
    max_files: int = 200,
    max_bytes_per_file: int = 64000,
) -> list[tuple[str, str]]:
    """Collect bounded ``(rel_posix_path, text)`` pairs from approved repo files."""
    candidates: list[Path] = []
    tracked_ok = False
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=repo_dir,
            capture_output=True,
            check=False,
            timeout=5.0,
        )
        if proc.returncode == 0 and proc.stdout:
            tracked_ok = True
            for raw_rel in sorted(proc.stdout.split(b"\x00")):
                if not raw_rel:
                    continue
                rel_str = raw_rel.decode("utf-8", errors="ignore")
                if _is_sensitive_repo_path(rel_str):
                    continue
                candidates.append(repo_dir / rel_str)
    except (OSError, subprocess.SubprocessError):
        tracked_ok = False

    if not tracked_ok:
        for fpath in sorted(repo_dir.rglob("*")):
            if not fpath.is_file():
                continue
            try:
                rel = fpath.relative_to(repo_dir).as_posix()
            except ValueError:
                continue
            if _is_sensitive_repo_path(rel):
                continue
            if fpath.suffix.lower() not in _REPO_ALLOWED_EXTS:
                continue
            candidates.append(fpath)

    items: list[tuple[str, str]] = []
    for fpath in candidates:
        if len(items) >= max_files:
            break
        if not fpath.is_file():
            continue
        try:
            rel = fpath.relative_to(repo_dir).as_posix()
            if _is_sensitive_repo_path(rel):
                continue
            with fpath.open("rb") as fh:
                raw = fh.read(max_bytes_per_file)
            if b"\x00" in raw:
                continue
            items.append((rel, raw.decode("utf-8", errors="replace")))
        except OSError:
            continue
    return items


def _collect_repo_text(repo_dir: Path, max_files: int = 200, max_bytes_per_file: int = 64000) -> str:
    """Collect a bounded concatenation of text files from a repository directory."""
    items = _collect_repo_files(repo_dir, max_files=max_files, max_bytes_per_file=max_bytes_per_file)
    return "".join(f"=== {rel} ===\n{text}\n" for rel, text in items)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jev_tile_search",
        description="Semantic needle-in-a-haystack search over repos, logs, diffs, and tool spools.",
    )
    parser.add_argument("path", nargs="?", default=None, help="Path to text file, diff, log, or .ops/tool_spools/*.txt")
    parser.add_argument("--repo", default=None, help="Repository directory to scan for needles")
    parser.add_argument("--diff", default=None, help="Path to unified diff file")
    parser.add_argument("--spool", default=None, help="Path to tool spool file")
    parser.add_argument("--query", "-q", required=True, help="Query terms or question to locate")
    parser.add_argument("--max-requests", "--budget-requests", dest="max_requests", type=int, default=16, help="Max Jev API requests")
    parser.add_argument("--max-tokens", "--budget-tokens", dest="max_tokens", type=int, default=64000, help="Max input tokens")
    parser.add_argument("--max-seconds", "--budget-seconds", dest="max_seconds", type=float, default=DEFAULT_MAX_SECONDS, help="Max wall-clock seconds")
    parser.add_argument("--top-k", type=int, default=5, help="Max citations to return")
    parser.add_argument("--ledger", default=None, help="Path to routing_ledger.jsonl (default: <repo>/.ops/routing_ledger.jsonl)")
    parser.add_argument("--offline", action="store_true", help="Force deterministic offline mode")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")
    return parser


def _summarize_result(
    result: TileSearchResult,
    *,
    usd_cost: float,
    latency_ms: int,
) -> dict[str, Any]:
    return {
        "abstained": result.abstained,
        "citations": len(result.citations),
        "estimated_usd_cost": usd_cost,
        "latency_ms": latency_ms,
        "requests_used": result.requests_used,
        "status": result.status,
        "tiles_scanned": result.tiles_scanned,
        "tiles_zoomed": result.tiles_zoomed,
        "tokens_used": result.tokens_used,
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    t0 = time.monotonic()
    budget = SearchBudget(
        max_requests=args.max_requests,
        max_tokens=args.max_tokens,
        max_seconds=args.max_seconds,
    )
    live_flag: bool | None = False if args.offline else None

    if args.repo:
        repo_path = Path(args.repo)
        repo_files = _collect_repo_files(repo_path)
        all_citations: list[Citation] = []
        total_requests = 0
        total_tokens = 0
        total_tiles_scanned = 0
        total_tiles_zoomed = 0
        total_tiles_failed = 0
        total_tiles_succeeded = 0
        all_failed_reasons: list[str] = []
        any_budget_exhausted = False
        any_fallback_offline = False
        any_fallback = False
        any_live_ok = False
        fallback_reason: str | None = None
        for rel, ftext in repo_files:
            rem_req = max(0, budget.max_requests - total_requests)
            rem_tok = max(0, budget.max_tokens - total_tokens)
            rem_sec = max(0.0, budget.max_seconds - (time.monotonic() - t0)) if budget.max_seconds > 0 else 0.0
            if rem_req <= 0 or rem_tok <= 0 or (budget.max_seconds > 0 and rem_sec <= 0.0):
                any_budget_exhausted = True
                if not fallback_reason:
                    if rem_req <= 0:
                        fallback_reason = "max_requests_exhausted"
                    elif rem_tok <= 0:
                        fallback_reason = "max_tokens_exhausted"
                    else:
                        fallback_reason = "max_seconds_exhausted"
                break
            sub_budget = SearchBudget(
                max_requests=rem_req,
                max_tokens=rem_tok,
                max_seconds=rem_sec,
            )
            sub_res = search_haystack(
                ftext,
                args.query,
                path=rel,
                budget=sub_budget,
                live=live_flag,
                top_k=args.top_k,
            )
            all_citations.extend(sub_res.citations)
            total_requests += sub_res.requests_used
            total_tokens += sub_res.tokens_used
            total_tiles_scanned += sub_res.tiles_scanned
            total_tiles_zoomed += sub_res.tiles_zoomed
            total_tiles_failed += sub_res.tiles_failed
            total_tiles_succeeded += sub_res.tiles_succeeded
            for r in sub_res.failed_reasons:
                if r not in all_failed_reasons:
                    all_failed_reasons.append(r)
            if sub_res.status == "fallback_offline":
                any_fallback_offline = True
            elif sub_res.status == "fallback":
                any_fallback = True
            elif sub_res.status == "ok":
                any_live_ok = True
            if sub_res.fallback_reason and not fallback_reason:
                fallback_reason = sub_res.fallback_reason
            if sub_res.budget_exhausted:
                any_budget_exhausted = True
                break
        all_citations.sort(key=lambda c: (-c.score, c.path, c.start_line))
        top_citations = list(all_citations[: max(1, args.top_k)])
        has_offline_citation = any(c.stage == 0 or c.tile_id == "det" for c in top_citations)
        if not top_citations:
            status = "no_match"
        elif any_fallback_offline or has_offline_citation:
            status = "fallback_offline"
        elif any_fallback and not any_live_ok:
            status = "fallback"
        else:
            status = "ok"
        result = TileSearchResult(
            status=status,
            query=args.query,
            citations=top_citations,
            tiles_scanned=total_tiles_scanned,
            tiles_zoomed=total_tiles_zoomed,
            budget_exhausted=any_budget_exhausted,
            fallback_reason=fallback_reason,
            requests_used=total_requests,
            tokens_used=total_tokens,
            abstained=not bool(top_citations),
            tiles_failed=total_tiles_failed,
            tiles_succeeded=total_tiles_succeeded,
            failed_reasons=all_failed_reasons,
            partial_coverage=(total_tiles_failed > 0 and total_tiles_succeeded > 0),
        )
        default_ledger = repo_path / DEFAULT_LEDGER_PATH
    else:
        target = args.diff or args.spool or args.path
        if not target:
            print("error: provide a positional path or one of --repo, --diff, --spool", file=sys.stderr)
            return 2
        result = search_file(
            target,
            args.query,
            budget=budget,
            live=live_flag,
            top_k=args.top_k,
        )
        default_ledger = DEFAULT_LEDGER_PATH

    latency_ms = int(round((time.monotonic() - t0) * 1000.0))
    usd_cost = estimate_usd_cost(result.tokens_used)
    ledger_target = Path(args.ledger) if args.ledger else default_ledger
    _append_ledger_record(ledger_target, {
        "record_type": "jev_tile_search",
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "query": result.query,
        "status": result.status,
        "fallback_reason": result.fallback_reason,
        "tiles_scanned": result.tiles_scanned,
        "tiles_zoomed": result.tiles_zoomed,
        "requests_used": result.requests_used,
        "input_tokens": result.tokens_used,
        "latency_ms": latency_ms,
        "estimated_usd_cost": usd_cost,
        "abstained": result.abstained,
        "citation_count": len(result.citations),
    })

    if args.summary:
        summary = _summarize_result(result, usd_cost=usd_cost, latency_ms=latency_ms)
        if args.json:
            emit_summary(summary)
        else:
            print(
                f"status={summary['status']} abstained={summary['abstained']} "
                f"tiles={summary['tiles_scanned']} zoomed={summary['tiles_zoomed']} "
                f"citations={summary['citations']} requests={summary['requests_used']} "
                f"tokens={summary['tokens_used']} latency_ms={summary['latency_ms']} "
                f"cost=${summary['estimated_usd_cost']:.8f}"
            )
    elif args.json:
        payload = result.to_dict()
        payload["latency_ms"] = latency_ms
        payload["input_tokens"] = result.tokens_used
        payload["estimated_usd_cost"] = usd_cost
        print(json.dumps(payload, indent=2))
    else:
        print(f"status={result.status} abstained={result.abstained} tiles={result.tiles_scanned} cost=${usd_cost:.8f}")
        for cit in result.citations:
            print(f"  {cit.format()} ({cit.score:.2f}) {cit.snippet}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
