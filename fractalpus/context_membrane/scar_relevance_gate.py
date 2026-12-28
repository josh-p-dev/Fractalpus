"""Deterministic S0 AST-cone + hosted Jev S1 scar relevance gate.

Filters Pre-Dispatch scar dumps and ``AdaptiveScar`` records against an
``AstConeResultV1`` in two honest stages:

1. **S0 (Deterministic AST-cone overlap):** Pure-Python path/glob and AST
   symbol overlap against ``cone.all_paths`` and ``cone.all_symbols``.
   Scars with zero path overlap and zero symbol overlap are guaranteed to
   score ``0.0`` and be dropped (``dropped_zero_s0_overlap``).
2. **S1 (Hosted Jev System-1 relevance scoring):** Scores only the S0
   survivors via ``fractalpus.jev_adapter.ask_pack`` using
   ``HOSTED_JEV_MODEL_ID`` (``type="noul"`` questions). If
   ``processing == "local_only"`` or ``enable_jev`` is ``False``, no
   network call is made (``skipped_local_only``). If hosted Jev is
   unavailable or fails, S0 matches are retained honestly with
   ``s1_status = "INTELLIGENCE_UNAVAILABLE"`` and zero fabricated scores
   or call IDs.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import inspect
import json
import math
import re
import time
from typing import TYPE_CHECKING, Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID

if TYPE_CHECKING:
    from fractalpus.context_membrane.ast_cone_index import AstConeResultV1

INTELLIGENCE_UNAVAILABLE: str = "INTELLIGENCE_UNAVAILABLE"

__all__ = [
    "INTELLIGENCE_UNAVAILABLE",
    "ScarCandidate",
    "ScarGateDecision",
    "ScarGateResultV1",
    "gate_scars_for_cone",
    "parse_scar_lines",
    "score_s0_cone_overlap",
]

# Pre-Dispatch scar line formats
_SCAR_PREFIX_RE = re.compile(
    r"^\s*(?:[-*]\s+)?\[scar:(?P<scar_id>[^\]]+)\]\s*(?P<body>.*)$",
    re.IGNORECASE,
)
_REPEL_PREFIX_RE = re.compile(
    r"^\s*(?:[-*]\s+)?\[repel:(?P<path>[^\]]+)\]\s*(?P<body>.*)$",
    re.IGNORECASE,
)
_PRIORITY_TAG_RE = re.compile(r"(?:\[(P[0-3])\]|\((P[0-3])\)|\b(P[0-3]):)", re.IGNORECASE)

# Repo path / glob extraction
_KNOWN_EXT = (
    r"(?:py|pyi|blood|ts|tsx|js|jsx|mjs|cjs|json|jsonl|toml|yaml|yml|md|sh|ps1|sql|rs|go|c|h|cpp)"
)
_PATH_TOKEN_RE = re.compile(
    rf"(?<![\w/\\.-])(?:\./)?(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.*?\[\]-]+(?:\.{_KNOWN_EXT})?"
    rf"|(?<![\w/\\.-])[A-Za-z0-9_.-]+\.{_KNOWN_EXT}(?![\w/\\.-])"
)
_GLOB_CHARS = frozenset("*?[")

# Code symbol extraction (deliberately conservative to prevent English prose noise)
_ALL_CAPS_SYM_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
_SNAKE_SYM_RE = re.compile(r"\b[a-z_][a-z0-9]*(?:_[a-z0-9]+)+\b")
_CAMEL_SYM_RE = re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+[A-Za-z0-9]*\b")
_BACKTICK_IDENT_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_]{2,})`")
_CALL_IDENT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]{2,})\s*\(")

_PROSE_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "when",
        "where",
        "what",
        "which",
        "must",
        "never",
        "always",
        "only",
        "not",
        "use",
        "used",
        "using",
        "run",
        "true",
        "false",
        "none",
        "null",
        "all",
        "any",
        "are",
        "but",
        "can",
        "may",
        "should",
        "will",
        "would",
        "into",
        "over",
        "under",
        "before",
        "after",
        "file",
        "files",
        "path",
        "paths",
        "line",
        "lines",
        "code",
        "test",
        "tests",
        "repo",
        "main",
        "task",
        "pass",
        "fail",
        "error",
        "status",
    }
)


def _normalize_posix_path(value: str) -> str:
    cleaned = str(value).strip().replace("\\", "/")
    cleaned = re.sub(r"/+", "/", cleaned)
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def _is_glob_pattern(value: str) -> bool:
    return any(ch in _GLOB_CHARS for ch in value)


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    norm = _normalize_posix_path(pattern)
    parts: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        ch = norm[i]
        if ch == "*":
            if i + 1 < n and norm[i + 1] == "*":
                if i + 2 < n and norm[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                    continue
                parts.append(".*")
                i += 2
                continue
            parts.append("[^/]*")
            i += 1
            continue
        if ch == "?":
            parts.append("[^/]")
            i += 1
            continue
        if ch == "[":
            end = norm.find("]", i + 1)
            if end != -1:
                body = norm[i + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                parts.append(f"[{body}]")
                i = end + 1
                continue
        parts.append(re.escape(ch))
        i += 1
    parts.append("$")
    return re.compile("".join(parts))


def _extract_paths(text: str) -> tuple[str, ...]:
    seen: list[str] = []
    seen_set: set[str] = set()
    for match in _PATH_TOKEN_RE.finditer(text):
        raw = match.group(0).strip("`'\"(),;:[]{}")
        if not raw or raw.startswith(("http://", "https://", "file://")):
            continue
        # Skip plain version strings or bare numbers like 1.16.0
        if re.fullmatch(r"\d+(?:\.\d+)+", raw):
            continue
        norm = _normalize_posix_path(raw)
        if not norm or norm in seen_set:
            continue
        # Require either a slash or a dot extension
        if "/" not in norm and "." not in norm:
            continue
        seen_set.add(norm)
        seen.append(norm)
    return tuple(seen)


def _extract_symbols(text: str) -> tuple[str, ...]:
    seen: list[str] = []
    seen_set: set[str] = set()

    def _add(sym: str) -> None:
        s = sym.strip()
        if len(s) < 3 or s.lower() in _PROSE_STOPWORDS or s.isdigit():
            return
        if s not in seen_set:
            seen_set.add(s)
            seen.append(s)

    # Strip scar/repel headers and URLs before symbol extraction
    cleaned = re.sub(r"https?://\S+", " ", text)
    cleaned = re.sub(r"\[(?:scar|repel):[^\]]+\]", " ", cleaned, flags=re.IGNORECASE)

    for m in _ALL_CAPS_SYM_RE.finditer(cleaned):
        _add(m.group(0))
    for m in _CAMEL_SYM_RE.finditer(cleaned):
        _add(m.group(0))
    for m in _SNAKE_SYM_RE.finditer(cleaned):
        _add(m.group(0))
    for m in _BACKTICK_IDENT_RE.finditer(cleaned):
        _add(m.group(1))
    for m in _CALL_IDENT_RE.finditer(cleaned):
        _add(m.group(1))

    return tuple(seen)


def _extract_priority(text: str, default: str = "P2") -> str:
    match = _PRIORITY_TAG_RE.search(text)
    if not match:
        return default
    for grp in match.groups():
        if grp:
            return grp.upper()
    return default


def _stable_scar_id(text: str, prefix: str = "scar") -> str:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}-{digest}"


@dataclass(frozen=True)
class ScarCandidate:
    """Normalized scar candidate entering the S0/S1 relevance gate."""

    scar_id: str
    text: str
    file_glob: str = ""
    target_paths: tuple[str, ...] = ()
    symbols: tuple[str, ...] = ()
    priority: str = "P2"
    source_ref: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scar_id": self.scar_id,
            "text": self.text,
            "file_glob": self.file_glob,
            "target_paths": list(self.target_paths),
            "symbols": list(self.symbols),
            "priority": self.priority,
            "source_ref": self.source_ref,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ScarGateDecision:
    """Per-scar gate decision with explicit S0 overlap and optional S1 Jev score."""

    scar: ScarCandidate
    included: bool
    reason: str
    s0_overlap_score: float
    matched_paths: tuple[str, ...]
    matched_symbols: tuple[str, ...]
    jev_score: float | None = None
    jev_call_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scar": self.scar.to_dict(),
            "included": self.included,
            "reason": self.reason,
            "s0_overlap_score": self.s0_overlap_score,
            "matched_paths": list(self.matched_paths),
            "matched_symbols": list(self.matched_symbols),
            "jev_score": self.jev_score,
            "jev_call_id": self.jev_call_id,
        }


@dataclass(frozen=True)
class ScarGateResultV1:
    """Envelope returned by :func:`gate_scars_for_cone`."""

    schema_version: str = "ScarGateResultV1"
    included: tuple[ScarGateDecision, ...] = ()
    dropped: tuple[ScarGateDecision, ...] = ()
    s1_status: str = "skipped_zero_candidates"
    jev_model: str = HOSTED_JEV_MODEL_ID
    jev_call_ids: tuple[str, ...] = ()
    jev_live_verified: bool = False
    jev_cost_usd: float = 0.0
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "included": [d.to_dict() for d in self.included],
            "dropped": [d.to_dict() for d in self.dropped],
            "s1_status": self.s1_status,
            "jev_model": self.jev_model,
            "jev_call_ids": list(self.jev_call_ids),
            "jev_live_verified": self.jev_live_verified,
            "jev_cost_usd": self.jev_cost_usd,
            "elapsed_ms": self.elapsed_ms,
        }


def _candidate_from_mapping(data: Mapping[str, Any], *, line_no: int = 0) -> ScarCandidate:
    text = str(
        data.get("text")
        or data.get("summary")
        or data.get("message")
        or data.get("body")
        or data.get("lesson")
        or ""
    ).strip()
    raw_id = str(data.get("scar_id") or data.get("id") or "").strip()
    scar_id = raw_id or _stable_scar_id(text or json.dumps(dict(data), sort_keys=True))
    file_glob = str(data.get("file_glob") or "").strip()
    raw_paths = data.get("target_paths") or data.get("paths") or ()
    if isinstance(raw_paths, str):
        parsed_paths = (_normalize_posix_path(raw_paths),) if raw_paths.strip() else ()
    elif isinstance(raw_paths, Sequence):
        parsed_paths = tuple(
            _normalize_posix_path(str(p)) for p in raw_paths if str(p).strip()
        )
    else:
        parsed_paths = ()
    extracted_paths = _extract_paths(text)
    merged_paths = tuple(dict.fromkeys([*parsed_paths, *extracted_paths]))

    raw_syms = data.get("symbols") or ()
    if isinstance(raw_syms, str):
        parsed_syms = (raw_syms.strip(),) if raw_syms.strip() else ()
    elif isinstance(raw_syms, Sequence):
        parsed_syms = tuple(str(s).strip() for s in raw_syms if str(s).strip())
    else:
        parsed_syms = ()
    extracted_syms = _extract_symbols(text)
    merged_syms = tuple(dict.fromkeys([*parsed_syms, *extracted_syms]))

    priority = str(data.get("priority") or _extract_priority(text)).upper()
    if priority not in {"P0", "P1", "P2", "P3"}:
        priority = "P2"
    source_ref = str(data.get("source_ref") or (f"jsonl:{line_no}" if line_no else ""))
    raw_meta = data.get("metadata")
    metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    return ScarCandidate(
        scar_id=scar_id,
        text=text,
        file_glob=_normalize_posix_path(file_glob) if file_glob else "",
        target_paths=merged_paths,
        symbols=merged_syms,
        priority=priority,
        source_ref=source_ref,
        metadata=metadata,
    )


def parse_scar_lines(raw_text: str) -> tuple[ScarCandidate, ...]:
    """Parse Pre-Dispatch scar dumps into normalized ``ScarCandidate`` tuples.

    Supports:
    - ``[scar:scar-...] ...``
    - ``[repel:path] ...``
    - JSONL objects with ``scar_id`` / ``text`` / ``summary`` / ``file_glob`` / etc.
    - Plain non-empty lines
    """
    if not raw_text or not isinstance(raw_text, str):
        return ()

    candidates: list[ScarCandidate] = []
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        if re.fullmatch(r"[-=*_]{3,}", line):
            continue

        # JSONL line
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, Mapping):
                candidates.append(_candidate_from_mapping(parsed, line_no=line_no))
                continue

        # [scar:scar-...] ...
        scar_match = _SCAR_PREFIX_RE.match(line)
        if scar_match:
            scar_id = scar_match.group("scar_id").strip()
            body = scar_match.group("body").strip()
            paths = _extract_paths(body)
            symbols = _extract_symbols(body)
            file_glob = next((p for p in paths if _is_glob_pattern(p)), "")
            candidates.append(
                ScarCandidate(
                    scar_id=scar_id or _stable_scar_id(body),
                    text=body,
                    file_glob=file_glob,
                    target_paths=paths,
                    symbols=symbols,
                    priority=_extract_priority(body),
                    source_ref=f"line:{line_no}",
                )
            )
            continue

        # [repel:path] ...
        repel_match = _REPEL_PREFIX_RE.match(line)
        if repel_match:
            repel_path = _normalize_posix_path(repel_match.group("path"))
            body = repel_match.group("body").strip()
            paths = tuple(dict.fromkeys([repel_path, *_extract_paths(body)])) if repel_path else _extract_paths(body)
            symbols = _extract_symbols(body)
            file_glob = repel_path if _is_glob_pattern(repel_path) else ""
            candidates.append(
                ScarCandidate(
                    scar_id=_stable_scar_id(f"{repel_path}|{body}", prefix="repel"),
                    text=body or f"repel:{repel_path}",
                    file_glob=file_glob,
                    target_paths=paths,
                    symbols=symbols,
                    priority=_extract_priority(body),
                    source_ref=f"line:{line_no}",
                )
            )
            continue

        # Plain line
        paths = _extract_paths(line)
        symbols = _extract_symbols(line)
        file_glob = next((p for p in paths if _is_glob_pattern(p)), "")
        candidates.append(
            ScarCandidate(
                scar_id=_stable_scar_id(line),
                text=line,
                file_glob=file_glob,
                target_paths=paths,
                symbols=symbols,
                priority=_extract_priority(line),
                source_ref=f"line:{line_no}",
            )
        )

    return tuple(candidates)


def _match_path_token(token: str, cone_paths: Sequence[str]) -> list[str]:
    norm = _normalize_posix_path(token)
    if not norm:
        return []
    if _is_glob_pattern(norm):
        regex = _glob_to_regex(norm)
        return [p for p in cone_paths if regex.match(p) is not None]
    if "/" in norm:
        return [p for p in cone_paths if p == norm or p.endswith(f"/{norm}")]
    # Bare filename (e.g. launch.py)
    return [p for p in cone_paths if p == norm or p.endswith(f"/{norm}")]


def score_s0_cone_overlap(
    scar: ScarCandidate,
    cone: AstConeResultV1,
    *,
    decision_text: str = "",
) -> tuple[float, tuple[str, ...], tuple[str, ...]]:
    """Deterministically score S0 overlap between a scar and an AST cone.

    Returns ``(score, matched_paths, matched_symbols)``.
    Guarantees ``score == 0.0`` and empty match tuples whenever the scar has
    zero path/glob overlap with ``cone.all_paths`` AND zero symbol overlap
    with ``cone.all_symbols``.
    """
    cone_paths_sorted = sorted({_normalize_posix_path(p) for p in cone.all_paths if p})
    cone_symbols = frozenset(cone.all_symbols)

    matched_paths_set: set[str] = set()
    path_tokens: list[str] = []
    if scar.file_glob:
        path_tokens.append(scar.file_glob)
    path_tokens.extend(scar.target_paths)
    if not path_tokens and scar.text:
        path_tokens.extend(_extract_paths(scar.text))

    for token in path_tokens:
        for hit in _match_path_token(token, cone_paths_sorted):
            matched_paths_set.add(hit)

    candidate_symbols: list[str] = list(scar.symbols)
    if not candidate_symbols and scar.text:
        candidate_symbols.extend(_extract_symbols(scar.text))
    matched_symbols_set: set[str] = {sym for sym in candidate_symbols if sym in cone_symbols}

    if not matched_paths_set and not matched_symbols_set:
        return (0.0, (), ())

    score = 0.0
    if matched_paths_set:
        score += min(0.65, 0.45 + 0.10 * (len(matched_paths_set) - 1))
    if matched_symbols_set:
        score += min(0.50, 0.35 + 0.075 * (len(matched_symbols_set) - 1))

    # Optional tiny tie-breaker from decision_text ONLY after real cone overlap.
    if decision_text:
        dec_lower = decision_text.lower()
        if any(sym.lower() in dec_lower for sym in matched_symbols_set):
            score += 0.05

    return (
        round(min(1.0, max(0.0, score)), 6),
        tuple(sorted(matched_paths_set)),
        tuple(sorted(matched_symbols_set)),
    )


def _coerce_scars(
    scars: Sequence[ScarCandidate | Mapping[str, Any] | str],
) -> list[ScarCandidate]:
    result: list[ScarCandidate] = []
    for item in scars:
        if isinstance(item, ScarCandidate):
            result.append(item)
        elif isinstance(item, str):
            result.extend(parse_scar_lines(item))
        elif isinstance(item, Mapping):
            result.append(_candidate_from_mapping(item))
        elif hasattr(item, "scar_id") and (hasattr(item, "summary") or hasattr(item, "text")):
            # Duck-typed support for AdaptiveScar without tight coupling.
            text = str(getattr(item, "text", None) or getattr(item, "summary", "")).strip()
            file_glob = str(getattr(item, "file_glob", "") or "").strip()
            raw_target_paths = getattr(item, "target_paths", ()) or ()
            raw_symbols = getattr(item, "symbols", ()) or ()
            paths = tuple(
                dict.fromkeys(
                    [
                        *(_normalize_posix_path(str(p)) for p in raw_target_paths if str(p).strip()),
                        *_extract_paths(text),
                    ]
                )
            )
            symbols = tuple(
                dict.fromkeys(
                    [
                        *(str(s).strip() for s in raw_symbols if str(s).strip()),
                        *_extract_symbols(text),
                    ]
                )
            )
            priority = str(getattr(item, "priority", "P2") or "P2").upper()
            domain = str(getattr(item, "domain", "") or "")
            metadata = {"domain": domain} if domain else {}
            result.append(
                ScarCandidate(
                    scar_id=str(getattr(item, "scar_id")),
                    text=text,
                    file_glob=_normalize_posix_path(file_glob) if file_glob else "",
                    target_paths=paths,
                    symbols=symbols,
                    priority=priority if priority in {"P0", "P1", "P2", "P3"} else "P2",
                    source_ref="adaptive_scar",
                    metadata=metadata,
                )
            )
    return result


def _coerce_score(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    if not math.isfinite(fval):
        return None
    return min(1.0, max(0.0, fval))


def _invoke_custom_scorer(
    scorer: Callable[..., Mapping[str, Any] | float],
    scar: ScarCandidate,
    cone: AstConeResultV1,
    decision: str,
) -> tuple[float | None, str | None, float]:
    sig = inspect.signature(scorer)
    params = list(sig.parameters.values())
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
    has_var_pos = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params)
    names = {p.name for p in params}

    if has_var_kw or ({"scar", "cone", "decision"}.issubset(names)):
        raw = scorer(scar=scar, cone=cone, decision=decision)
    elif {"scar", "cone"}.issubset(names):
        raw = scorer(scar=scar, cone=cone)
    elif has_var_pos or len(params) >= 3:
        raw = scorer(scar, cone, decision)
    elif len(params) == 2:
        raw = scorer(scar, cone)
    else:
        raw = scorer(scar)

    if isinstance(raw, Mapping):
        score = _coerce_score(
            raw.get("jev_score")
            if "jev_score" in raw
            else raw.get("score")
            if "score" in raw
            else raw.get("noul")
        )
        raw_cid = raw.get("jev_call_id") or raw.get("call_id")
        call_id = str(raw_cid).strip() if isinstance(raw_cid, str) and raw_cid.strip() else None
        raw_cost = raw.get("cost_usd_est") if "cost_usd_est" in raw else raw.get("cost_usd")
        cost = float(raw_cost) if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and math.isfinite(float(raw_cost)) else 0.0
        return (score, call_id, max(0.0, cost))

    return (_coerce_score(raw), None, 0.0)


def _extract_noul(answers: Any, qid: str) -> float | None:
    if not isinstance(answers, Mapping):
        return None
    nested = answers.get("answers")
    if isinstance(nested, Mapping) and qid in nested:
        node = nested.get(qid)
    else:
        node = answers.get(qid)
    if isinstance(node, Mapping) and "noul" in node:
        return _coerce_score(node["noul"])
    if isinstance(node, (int, float)) and not isinstance(node, bool):
        return _coerce_score(node)
    return None


def gate_scars_for_cone(
    scars: Sequence[ScarCandidate | Mapping[str, Any] | str],
    cone: AstConeResultV1,
    *,
    decision: str = "",
    enable_jev: bool = True,
    processing: str = "approved_destinations",
    min_jev_score: float = 0.5,
    jev_scorer: Callable[..., Mapping[str, Any] | float] | None = None,
    timeout_seconds: float = 8.0,
) -> ScarGateResultV1:
    """Filter scars for ``cone`` via S0 AST overlap + optional S1 hosted Jev."""
    t0 = time.perf_counter()
    threshold = _coerce_score(min_jev_score)
    if threshold is None:
        threshold = 0.5

    coerced = _coerce_scars(scars)
    s0_matched: list[tuple[ScarCandidate, float, tuple[str, ...], tuple[str, ...]]] = []
    dropped: list[ScarGateDecision] = []

    for scar in coerced:
        overlap_score, matched_paths, matched_symbols = score_s0_cone_overlap(
            scar, cone, decision_text=decision
        )
        if overlap_score <= 0.0:
            dropped.append(
                ScarGateDecision(
                    scar=scar,
                    included=False,
                    reason="dropped_zero_s0_overlap",
                    s0_overlap_score=0.0,
                    matched_paths=(),
                    matched_symbols=(),
                )
            )
        else:
            s0_matched.append((scar, overlap_score, matched_paths, matched_symbols))

    def _finish(
        included_list: list[ScarGateDecision],
        dropped_list: list[ScarGateDecision],
        *,
        s1_status: str,
        jev_call_ids: tuple[str, ...] = (),
        jev_live_verified: bool = False,
        jev_cost_usd: float = 0.0,
    ) -> ScarGateResultV1:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return ScarGateResultV1(
            schema_version="ScarGateResultV1",
            included=tuple(included_list),
            dropped=tuple(dropped_list),
            s1_status=s1_status,
            jev_model=HOSTED_JEV_MODEL_ID,
            jev_call_ids=jev_call_ids,
            jev_live_verified=jev_live_verified,
            jev_cost_usd=round(max(0.0, jev_cost_usd), 9),
            elapsed_ms=elapsed_ms,
        )

    if not s0_matched:
        return _finish([], dropped, s1_status="skipped_zero_candidates")

    # Local-only / disabled Jev: strictly zero network calls.
    if jev_scorer is None and (processing == "local_only" or not enable_jev):
        included = [
            ScarGateDecision(
                scar=scar,
                included=True,
                reason="s0_cone_match_local_only",
                s0_overlap_score=score,
                matched_paths=m_paths,
                matched_symbols=m_syms,
            )
            for scar, score, m_paths, m_syms in s0_matched
        ]
        return _finish(included, dropped, s1_status="skipped_local_only")

    # Custom scorer injection path.
    if jev_scorer is not None:
        included = []
        call_ids: list[str] = []
        total_cost = 0.0
        for scar, overlap_score, m_paths, m_syms in s0_matched:
            try:
                j_score, j_cid, j_cost = _invoke_custom_scorer(
                    jev_scorer, scar, cone, decision
                )
            except Exception:
                included.append(
                    ScarGateDecision(
                        scar=scar,
                        included=True,
                        reason="s0_cone_match_s1_unavailable",
                        s0_overlap_score=overlap_score,
                        matched_paths=m_paths,
                        matched_symbols=m_syms,
                        jev_score=None,
                        jev_call_id=None,
                    )
                )
                continue

            if j_cid and j_cid not in call_ids:
                call_ids.append(j_cid)
            total_cost += j_cost

            if j_score is None:
                included.append(
                    ScarGateDecision(
                        scar=scar,
                        included=True,
                        reason="s0_cone_match_s1_unavailable",
                        s0_overlap_score=overlap_score,
                        matched_paths=m_paths,
                        matched_symbols=m_syms,
                        jev_score=None,
                        jev_call_id=j_cid,
                    )
                )
            elif j_score >= threshold:
                included.append(
                    ScarGateDecision(
                        scar=scar,
                        included=True,
                        reason="s0_cone_and_jev_relevant",
                        s0_overlap_score=overlap_score,
                        matched_paths=m_paths,
                        matched_symbols=m_syms,
                        jev_score=j_score,
                        jev_call_id=j_cid,
                    )
                )
            else:
                dropped.append(
                    ScarGateDecision(
                        scar=scar,
                        included=False,
                        reason="dropped_jev_irrelevant",
                        s0_overlap_score=overlap_score,
                        matched_paths=m_paths,
                        matched_symbols=m_syms,
                        jev_score=j_score,
                        jev_call_id=j_cid,
                    )
                )
        return _finish(
            included,
            dropped,
            s1_status="custom_scorer",
            jev_call_ids=tuple(call_ids),
            jev_live_verified=False,
            jev_cost_usd=total_cost,
        )

    # Hosted Jev S1 path via fractalpus.jev_adapter.ask_pack
    try:
        from fractalpus.jev_adapter import ask_pack
    except Exception:
        included = [
            ScarGateDecision(
                scar=scar,
                included=True,
                reason="s0_cone_match_s1_unavailable",
                s0_overlap_score=score,
                matched_paths=m_paths,
                matched_symbols=m_syms,
            )
            for scar, score, m_paths, m_syms in s0_matched
        ]
        return _finish(included, dropped, s1_status=INTELLIGENCE_UNAVAILABLE)

    state: dict[str, Any] = {
        "task": "scar_relevance_gate",
        "decision": decision,
        "cone_seed_paths": list(getattr(cone, "seed_paths", ())),
        "cone_paths": sorted(getattr(cone, "all_paths", ()))[:64],
        "cone_symbols_sample": sorted(getattr(cone, "all_symbols", ()))[:128],
        "candidates": [
            {
                "qid": f"scar_rel_{idx}",
                "scar_id": scar.scar_id,
                "priority": scar.priority,
                "file_glob": scar.file_glob,
                "text": scar.text,
                "matched_paths": list(m_paths),
                "matched_symbols": list(m_syms),
                "s0_overlap_score": score,
            }
            for idx, (scar, score, m_paths, m_syms) in enumerate(s0_matched)
        ],
    }
    questions = [
        {
            "id": f"scar_rel_{idx}",
            "type": "noul",
            "instructions": (
                f"Is scar {scar.scar_id!r} ({scar.text}) directly relevant and "
                f"actionable for the current task/decision touching "
                f"{list(getattr(cone, 'seed_paths', ()))}?"
            ),
        }
        for idx, (scar, _, _, _) in enumerate(s0_matched)
    ]

    try:
        jev_decision = ask_pack(
            state,
            questions,
            model=HOSTED_JEV_MODEL_ID,
            timeout_s=float(timeout_seconds),
            caller_scope="fractalpus.context_membrane.scar_relevance_gate",
        )
    except Exception:
        included = [
            ScarGateDecision(
                scar=scar,
                included=True,
                reason="s0_cone_match_s1_unavailable",
                s0_overlap_score=score,
                matched_paths=m_paths,
                matched_symbols=m_syms,
            )
            for scar, score, m_paths, m_syms in s0_matched
        ]
        return _finish(included, dropped, s1_status=INTELLIGENCE_UNAVAILABLE)

    if getattr(jev_decision, "status", None) != "ok":
        included = [
            ScarGateDecision(
                scar=scar,
                included=True,
                reason="s0_cone_match_s1_unavailable",
                s0_overlap_score=score,
                matched_paths=m_paths,
                matched_symbols=m_syms,
            )
            for scar, score, m_paths, m_syms in s0_matched
        ]
        return _finish(included, dropped, s1_status=INTELLIGENCE_UNAVAILABLE)

    raw_call_id = getattr(jev_decision, "call_id", None)
    call_id = str(raw_call_id).strip() if isinstance(raw_call_id, str) and raw_call_id.strip() else None
    raw_cost = getattr(jev_decision, "cost_usd_est", None)
    cost_usd = (
        float(raw_cost)
        if isinstance(raw_cost, (int, float))
        and not isinstance(raw_cost, bool)
        and math.isfinite(float(raw_cost))
        else 0.0
    )
    answers = getattr(jev_decision, "answer", None)

    included = []
    any_scored = False
    for idx, (scar, overlap_score, m_paths, m_syms) in enumerate(s0_matched):
        qid = f"scar_rel_{idx}"
        j_score = _extract_noul(answers, qid)
        if j_score is None:
            included.append(
                ScarGateDecision(
                    scar=scar,
                    included=True,
                    reason="s0_cone_match_s1_unavailable",
                    s0_overlap_score=overlap_score,
                    matched_paths=m_paths,
                    matched_symbols=m_syms,
                    jev_score=None,
                    jev_call_id=call_id,
                )
            )
            continue

        any_scored = True
        if j_score >= threshold:
            included.append(
                ScarGateDecision(
                    scar=scar,
                    included=True,
                    reason="s0_cone_and_jev_relevant",
                    s0_overlap_score=overlap_score,
                    matched_paths=m_paths,
                    matched_symbols=m_syms,
                    jev_score=j_score,
                    jev_call_id=call_id,
                )
            )
        else:
            dropped.append(
                ScarGateDecision(
                    scar=scar,
                    included=False,
                    reason="dropped_jev_irrelevant",
                    s0_overlap_score=overlap_score,
                    matched_paths=m_paths,
                    matched_symbols=m_syms,
                    jev_score=j_score,
                    jev_call_id=call_id,
                )
            )

    if not any_scored:
        return _finish(included, dropped, s1_status=INTELLIGENCE_UNAVAILABLE)

    return _finish(
        included,
        dropped,
        s1_status="hosted_jev",
        jev_call_ids=(call_id,) if call_id else (),
        jev_live_verified=bool(call_id),
        jev_cost_usd=cost_usd,
    )
