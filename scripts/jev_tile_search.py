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
import json
import math
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Callable

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

try:
    from scripts import jev_adapter
except ImportError:
    import jev_adapter  # type: ignore[no-redef]

DEFAULT_MODEL = jev_adapter.DEFAULT_MODEL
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
        max_seconds: float = 30.0,
    ) -> None:
        self.max_requests = max(0, int(max_requests))
        self.max_tokens = max(0, int(max_tokens))
        self.max_seconds = max(0.0, float(max_seconds))
        self._start = time.monotonic()
        self._lock = threading.Lock()
        self.requests_used = 0
        self.tokens_used = 0

    def elapsed_seconds(self) -> float:
        return time.monotonic() - self._start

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


def _screen_tile(
    tile: Tile,
    query: str,
    criteria: Mapping[str, str] | None,
    budget: SearchBudget,
    *,
    model: str,
    opener: Callable[..., Any] | None,
    stage: int = 1,
) -> tuple[Tile, float, bool, str | None]:
    """Screen a single tile with Jev noul questions while respecting SearchBudget."""
    if not budget.try_consume(requests=1, tokens=0):
        return tile, 0.0, True, budget.exhausted_reason() or "budget_exhausted"

    state = {
        "path": tile.path,
        "tile_id": tile.tile_id,
        "line_range": f"L{tile.start_line}-L{tile.end_line}",
        "text": tile.text[:MAX_QUESTION_CONTEXT_CHARS],
    }
    questions = _build_stage1_questions(query, criteria)
    decision = jev_adapter.ask_pack(
        state,
        questions,
        model=model,
        long_context=False,
        opener=opener,
    )
    budget.record_tokens(decision.input_tokens)
    if decision.status != "ok" or decision.answer is None:
        return tile, 0.0, False, decision.fallback_reason or decision.status
    if not _has_valid_noul_answer(decision.answer, "has_relevant_match"):
        return tile, 0.0, False, "invalid_response"

    rel_score = _extract_noul_value(decision.answer, "has_relevant_match", 0.0)
    noise_score = _extract_noul_value(decision.answer, "is_noise_only", 0.0)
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
    live: bool | None = None,
    threshold: float = 0.5,
    abstention_threshold: float = 0.3,
    top_k: int = 5,
    max_chars: int = DEFAULT_TILE_MAX_CHARS,
    overlap_chars: int = DEFAULT_TILE_OVERLAP_CHARS,
) -> TileSearchResult:
    """Run two-stage semantic needle-in-a-haystack search over ``text``.

    Stage 1 screens boundary-aware tiles in parallel with ``noul`` questions.
    Stage 2 zooms into top hits with smaller sub-tiles to return exact
    ``path:Lstart-Lend`` citations. Irrelevant haystacks fail closed with
    ``status="no_match"`` and ``abstained=True``.
    """
    active_budget = budget if budget is not None else SearchBudget()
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
    should_call = bool(live) if live is not None else (opener is not None or jev_adapter.is_configured())

    if not should_call:
        det = extract_deterministic_matches(text, query, path=path, top_k=top_k)
        status = "ok" if det else "no_match"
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

    max_workers = min(4, max(1, len(tiles)))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [
            pool.submit(
                _screen_tile,
                tile,
                query,
                criteria,
                active_budget,
                model=model,
                opener=opener,
                stage=1,
            )
            for tile in tiles
        ]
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
                opener=opener,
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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jev_tile_search",
        description="Semantic needle-in-a-haystack search over logs, diffs, and tool spools.",
    )
    parser.add_argument("path", help="Path to text file, diff, log, or .ops/tool_spools/*.txt")
    parser.add_argument("--query", "-q", required=True, help="Query terms or question to locate")
    parser.add_argument("--max-requests", type=int, default=16, help="Max Jev API requests")
    parser.add_argument("--max-tokens", type=int, default=64000, help="Max input tokens")
    parser.add_argument("--max-seconds", type=float, default=30.0, help="Max wall-clock seconds")
    parser.add_argument("--top-k", type=int, default=5, help="Max citations to return")
    parser.add_argument("--offline", action="store_true", help="Force deterministic offline mode")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    budget = SearchBudget(
        max_requests=args.max_requests,
        max_tokens=args.max_tokens,
        max_seconds=args.max_seconds,
    )
    result = search_file(
        args.path,
        args.query,
        budget=budget,
        live=False if args.offline else None,
        top_k=args.top_k,
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(f"status={result.status} abstained={result.abstained} tiles={result.tiles_scanned}")
        for cit in result.citations:
            print(f"  {cit.format()} ({cit.score:.2f}) {cit.snippet}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
