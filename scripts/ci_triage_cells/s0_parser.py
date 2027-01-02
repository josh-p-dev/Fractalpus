"""Gear 0 (S0) deterministic CI log parser, anchor extractor, and fingerprinter."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

_LOG = logging.getLogger(__name__)

from .constants import (
    _BANNER_RE,
    _COLON_LINE_RE,
    _E_LINE_RE,
    _ERROR_LINE_RE,
    _FAILED_RE,
    _FOUR_PLUS_DIGITS_RE,
    _HEX_ADDR_RE,
    _LINE_NUM_WORD_RE,
    _LONG_HEX_RE,
    _PATH_LINE_ANCHOR_RE,
    _SECTION_HEADER_RE,
    _SYMBOL_TOKEN_RE,
    _TRACEBACK_ANCHOR_RE,
    MAX_HINTS_PER_FAILURE,
)


def _normalize_path(raw_path: str) -> str:
    return raw_path.replace("\\", "/")


def _flatten_json_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        if value:
            out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            _flatten_json_strings(v, out)
    elif isinstance(value, list):
        for item in value:
            _flatten_json_strings(item, out)


def _prepare_searchable_text(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return text
        if isinstance(parsed, (dict, list)):
            parts: list[str] = []
            _flatten_json_strings(parsed, parts)
            if parts:
                return text + "\n" + "\n".join(parts)
    return text


def extract_anchors(text: str, limit: int = 20) -> list[str]:
    """Extract unique ``file:line`` anchors from tracebacks and path:line tokens."""
    if limit <= 0:
        return []

    anchors: list[str] = []
    seen: set[str] = set()

    def _add(raw_path: str, line_no: str) -> None:
        normalized = f"{_normalize_path(raw_path)}:{line_no}"
        if normalized not in seen:
            seen.add(normalized)
            anchors.append(normalized)

    for match in _TRACEBACK_ANCHOR_RE.finditer(text):
        _add(match.group(1), match.group(2))
        if len(anchors) >= limit:
            return anchors

    for match in _PATH_LINE_ANCHOR_RE.finditer(text):
        _add(match.group(1), match.group(2))
        if len(anchors) >= limit:
            return anchors

    return anchors


def _extract_pytest_sections(text: str) -> dict[str, list[str]]:
    """Extract concise hint lines keyed by pytest failure section header."""
    sections: dict[str, list[str]] = {}
    current_name: str | None = None
    current_hints: list[str] = []

    def _flush() -> None:
        if current_name is not None and current_hints:
            existing = sections.setdefault(current_name, [])
            for hint in current_hints:
                if hint not in existing and len(existing) < MAX_HINTS_PER_FAILURE:
                    existing.append(hint)

    for raw_line in text.splitlines():
        header_match = _SECTION_HEADER_RE.match(raw_line)
        if header_match:
            _flush()
            current_name = header_match.group(1).strip()
            current_hints = []
            continue

        if _BANNER_RE.match(raw_line):
            _flush()
            current_name = None
            current_hints = []
            continue

        if current_name is None or len(current_hints) >= MAX_HINTS_PER_FAILURE:
            continue

        e_match = _E_LINE_RE.match(raw_line)
        if e_match:
            hint = e_match.group(1).strip()
            if hint and hint not in current_hints:
                current_hints.append(hint)
            continue

        err_match = _ERROR_LINE_RE.match(raw_line)
        if err_match:
            hint = err_match.group(1).strip()
            if hint and hint not in current_hints:
                current_hints.append(hint)

    _flush()
    return sections


def _match_pytest_hints(nodeid: str, sections: dict[str, list[str]]) -> list[str]:
    """Match pytest failure section hints to a nodeid."""
    if not sections:
        return []

    parts = nodeid.split("::")
    test_parts = parts[1:] if len(parts) > 1 else parts
    candidates: list[str] = []
    if test_parts:
        joined = ".".join(test_parts)
        candidates.append(joined)
        last = test_parts[-1]
        if last not in candidates:
            candidates.append(last)
        base = last.split("[", 1)[0]
        if base not in candidates:
            candidates.append(base)
        joined_base = joined.split("[", 1)[0]
        if joined_base not in candidates:
            candidates.append(joined_base)

    for candidate in candidates:
        if candidate in sections:
            return list(sections[candidate][:MAX_HINTS_PER_FAILURE])

    for candidate in candidates:
        for header, hints in sections.items():
            if header.endswith(f".{candidate}") or header.startswith(f"{candidate}["):
                return list(hints[:MAX_HINTS_PER_FAILURE])

    return []


def parse_pytest_failures(text: str) -> dict[str, Any]:
    """Parse pytest/CI logs into structured failure nodeids, summaries, hints, and repro commands."""
    seen: dict[str, str] = {}
    order: list[str] = []

    for raw_line in text.splitlines():
        match = _FAILED_RE.match(raw_line)
        if not match:
            continue
        nodeid = match.group(1).strip()
        summary = (match.group(2) or "").strip()
        if nodeid not in seen:
            seen[nodeid] = summary
            order.append(nodeid)
        elif not seen[nodeid] and summary:
            seen[nodeid] = summary

    sections = _extract_pytest_sections(text)
    failures: list[dict[str, Any]] = []
    for nodeid in order:
        failures.append(
            {
                "nodeid": nodeid,
                "summary": seen[nodeid],
                "hints": _match_pytest_hints(nodeid, sections),
                "repro_command": f"pytest {nodeid} -q",
            }
        )

    return {
        "failure_count": len(order),
        "nodeids": order,
        "failures": failures,
    }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_symptom_text(text: str, max_len: int = 240) -> str:
    """Normalize variable tokens (hex, line numbers, 4+-digit ints) to <N>."""
    normalized = str(text or "").replace("\\", "/")
    normalized = _HEX_ADDR_RE.sub("<N>", normalized)
    normalized = _LONG_HEX_RE.sub("<N>", normalized)
    normalized = _LINE_NUM_WORD_RE.sub("line <N>", normalized)
    normalized = _COLON_LINE_RE.sub(":<N>", normalized)
    normalized = _FOUR_PLUS_DIGITS_RE.sub("<N>", normalized)
    normalized = " ".join(normalized.split())
    return normalized[:max_len]


def _load_graveyard_graph_module() -> Any | None:
    """Best-effort import of sibling scripts.graveyard_graph without hard coupling."""
    try:
        from scripts import graveyard_graph  # type: ignore[import-not-found]

        return graveyard_graph
    except ImportError as exc:
        _LOG.debug("scripts.graveyard_graph unavailable: %s", exc)
    try:
        import graveyard_graph  # type: ignore[import-not-found]

        return graveyard_graph
    except ImportError as exc:
        _LOG.debug("graveyard_graph unavailable: %s", exc)
        return None


def compute_fingerprint(
    symptom: str,
    file_globs: list[str] | tuple[str, ...] = (),
    tools: list[str] | tuple[str, ...] = (),
    symbols: list[str] | tuple[str, ...] = (),
    *,
    source: str = "ci_failure",
    graveyard_graph_loader: Callable[[], Any | None] | None = None,
) -> str:
    """Compute a deterministic sha256:<hex64> scar fingerprint."""
    norm_symptom = _normalize_symptom_text(symptom, max_len=240)
    norm_globs = sorted({str(g).replace("\\", "/").strip() for g in file_globs if str(g).strip()})
    norm_tools = sorted({str(t).strip() for t in tools if str(t).strip()})
    norm_symbols = sorted({str(s).strip() for s in symbols if str(s).strip()})

    loader = graveyard_graph_loader if graveyard_graph_loader is not None else _load_graveyard_graph_module
    gg = loader()
    if gg is not None:
        fn = getattr(gg, "compute_scar_fingerprint", None)
        if callable(fn):
            try:
                sig = inspect.signature(fn)
                params = set(sig.parameters)
                if {"source", "symptom_pattern", "file_globs", "tools", "symbols"} <= params:
                    candidate = fn(
                        source=source,
                        symptom_pattern=norm_symptom,
                        file_globs=norm_globs,
                        tools=norm_tools,
                        symbols=norm_symbols,
                    )
                elif {"source", "symptom", "file_globs", "tools", "symbols"} <= params:
                    candidate = fn(
                        source=source,
                        symptom=norm_symptom,
                        file_globs=norm_globs,
                        tools=norm_tools,
                        symbols=norm_symbols,
                    )
                else:
                    candidate = fn(source, norm_symptom, norm_globs, norm_tools, norm_symbols)
                if (
                    isinstance(candidate, str)
                    and candidate.startswith("sha256:")
                    and len(candidate) == 71
                ):
                    return candidate
            except (TypeError, ValueError, RuntimeError, AttributeError) as exc:
                _LOG.debug("graveyard_graph.compute_scar_fingerprint fallback: %s", exc)

    payload = json.dumps(
        {
            "source": source,
            "symptom": norm_symptom,
            "file_globs": norm_globs,
            "tools": norm_tools,
            "symbols": norm_symbols,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def compute_falsifying_receipt(evidence_text: str) -> str:
    """Compute a deterministic sha256:<hex64> receipt hash of normalized failure evidence."""
    normalized = " ".join(str(evidence_text or "").replace("\r\n", "\n").split())
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _extract_file_globs(anchors: list[str], nodeids: list[str]) -> list[str]:
    globs: set[str] = set()
    for anchor in anchors:
        file_part = anchor.rsplit(":", 1)[0].replace("\\", "/").strip()
        if file_part:
            globs.add(file_part)
    for nodeid in nodeids:
        file_part = nodeid.split("::", 1)[0].replace("\\", "/").strip()
        if file_part:
            globs.add(file_part)
    return sorted(globs)


def _extract_symbols(failure_class: str, nodeids: list[str], evidence_snippet: str) -> list[str]:
    symbols: set[str] = set()
    if failure_class and failure_class != "unknown":
        symbols.add(failure_class)
    for nodeid in nodeids:
        parts = nodeid.split("::")
        for part in parts[1:]:
            base = part.split("[", 1)[0].strip()
            if base:
                symbols.add(base)
    for m in _ERROR_LINE_RE.finditer(evidence_snippet):
        err_head = m.group(1).split(":", 1)[0].strip()
        if err_head:
            symbols.add(err_head)
    for tok in _SYMBOL_TOKEN_RE.findall(evidence_snippet):
        if tok.endswith(("Error", "Exception")):
            symbols.add(tok)
    return sorted(symbols)[:20]


def _extract_error_lines(text: str, limit: int = 20) -> list[str]:
    """Extract exact deterministic error/E-lines from CI logs."""
    lines: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        m = _E_LINE_RE.match(raw_line) or _ERROR_LINE_RE.match(raw_line)
        if not m:
            continue
        cleaned = m.group(1).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            lines.append(cleaned)
            if len(lines) >= limit:
                break
    return lines


def _extract_s0_facts(
    raw_text: str,
    *,
    check_name: str = "",
    graveyard_graph_loader: Callable[[], Any | None] | None = None,
) -> dict[str, Any]:
    """Gear 0: extract exact deterministic CI failure facts with zero semantic regexes."""
    searchable = _prepare_searchable_text(raw_text)
    anchors = extract_anchors(searchable)
    pytest_info = parse_pytest_failures(searchable)
    nodeids = list(pytest_info["nodeids"])
    error_lines = _extract_error_lines(searchable)
    file_globs = _extract_file_globs(anchors, nodeids)
    evidence_snippet = (
        error_lines[0][:240]
        if error_lines
        else (
            pytest_info["failures"][0]["summary"][:240]
            if pytest_info["failures"] and pytest_info["failures"][0].get("summary")
            else (" ".join(searchable.strip().split())[:240] if searchable.strip() else "")
        )
    )
    symptom_source = evidence_snippet or (nodeids[0] if nodeids else (check_name or "unknown"))
    fingerprint = compute_fingerprint(
        symptom_source,
        file_globs=file_globs,
        tools=["ci_check"],
        symbols=nodeids[:5],
        source="ci_failure_s0",
        graveyard_graph_loader=graveyard_graph_loader,
    )
    return {
        "check_name": str(check_name or "").strip(),
        "anchors": anchors,
        "nodeids": nodeids,
        "failures": pytest_info["failures"],
        "failure_count": pytest_info["failure_count"],
        "error_lines": error_lines,
        "file_globs": file_globs,
        "evidence_snippet": evidence_snippet,
        "fingerprint": fingerprint,
        "raw_excerpt": searchable[:8000],
    }


def _build_trigger_matcher(
    failure_class: str,
    verification_command: str,
    file_globs: list[str],
    symbols: list[str],
) -> dict[str, Any]:
    if failure_class == "lint_hygiene":
        command_regex = r"\b(?:ruff|flake8|mypy|eslint|black|isort)\b"
    elif verification_command.startswith("pytest"):
        command_regex = r"\bpytest\b"
    else:
        command_regex = r"\b(?:pytest|ruff|python)\b"
    return {
        "tools": ["run_command"],
        "command_regex": command_regex,
        "file_globs": sorted(set(file_globs)),
        "symbols": sorted(set(symbols)),
    }
