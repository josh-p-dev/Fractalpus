#!/usr/bin/env python3
"""Read-only prompt-rule retirement audit.

Scans ``AGENTS.md`` and ``pcp/**/*.md`` for candidate rule/invariant lines and
matches them deterministically against executable or structured evidence in:

- ``tests/test_*.py`` (``evidence_type = "test"``)
- ``hooks.json`` (``evidence_type = "hook"``)
- ``skills/**/SKILL.md``, ``skills/**/*.json``, ``.agents/skills/**/SKILL.md``,
  and ``plugin.json`` (``evidence_type = "manifest"``)

This tool is strictly read-only and uses only the Python standard library. It
never modifies repository prompt files; it only writes to ``--output`` when
explicitly requested.
"""

from __future__ import annotations

import argparse
import ast
from bisect import bisect_right
from collections import Counter
import datetime as _dt
import io
import json
import re
import sys
import tokenize
from pathlib import Path
from typing import Any

# Ordering preferences for deterministic deduplication and sorting.
_CONFIDENCE_RANK = {"high": 2, "medium": 1}
_EVIDENCE_TYPE_RANK = {"test": 3, "hook": 2, "manifest": 1}

_MIN_RULE_LENGTH = 15

# Common prose words ignored when computing keyword overlap.
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "before",
        "but",
        "by",
        "can",
        "do",
        "does",
        "each",
        "for",
        "from",
        "has",
        "have",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "may",
        "more",
        "must",
        "never",
        "no",
        "not",
        "of",
        "on",
        "only",
        "or",
        "other",
        "our",
        "out",
        "over",
        "per",
        "run",
        "see",
        "should",
        "so",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "to",
        "under",
        "up",
        "use",
        "using",
        "via",
        "when",
        "where",
        "which",
        "while",
        "will",
        "with",
        "without",
        "you",
        "your",
    }
)

_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
_RULE_LINE_RE = re.compile(r"^\s*(?:[-*]|\d+[.)]|>+)\s+(.*\S)\s*$")
_BACKTICK_RE = re.compile(r"`([^`\n]{2,})`")
_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|json|md|toml|ya?ml|sh|ps1)(?![A-Za-z0-9_.-])"
)
_IDENT_RE = re.compile(r"\b(?:[a-z][a-z0-9]*(?:_[a-z0-9]+)+|[a-z]+(?:[A-Z][a-z0-9]+)+)\b")
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*")
_EXPIRY_RE = re.compile(r"\bExpiry:\s*(\d{4}-\d{2}-\d{2})", re.IGNORECASE)


def _posix_rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _safe_read_lines(path: Path) -> list[str] | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return text.splitlines()


def _estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4)


def _discover_prompt_files(repo_root: Path) -> list[Path]:
    found: dict[str, Path] = {}

    for rel_candidate in (repo_root / "AGENTS.md", repo_root / "rules" / "AGENTS.md"):
        if rel_candidate.is_file():
            found[_posix_rel(rel_candidate, repo_root)] = rel_candidate

    pcp_dir = repo_root / "pcp"
    if pcp_dir.is_dir():
        try:
            for candidate in pcp_dir.rglob("*.md"):
                if candidate.is_file():
                    found[_posix_rel(candidate, repo_root)] = candidate
        except OSError:
            pass

    return [found[key] for key in sorted(found)]


def _extract_rules(prompt_path: Path, repo_root: Path) -> list[dict[str, Any]]:
    lines = _safe_read_lines(prompt_path)
    if lines is None:
        return []

    rel_path = _posix_rel(prompt_path, repo_root)
    rules: list[dict[str, Any]] = []
    in_fence = False

    for line_no, raw_line in enumerate(lines, start=1):
        if _FENCE_RE.match(raw_line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        stripped = raw_line.strip()
        if not stripped or _HEADING_RE.match(stripped):
            continue
        match = _RULE_LINE_RE.match(raw_line)
        if not match:
            continue
        normalized = " ".join(stripped.split())
        if len(normalized) < _MIN_RULE_LENGTH:
            continue
        rules.append(
            {
                "prompt_file": rel_path,
                "line_number": line_no,
                "rule_text": normalized,
            }
        )

    return rules


def _extract_anchors_and_keywords(text: str) -> tuple[list[str], list[str]]:
    """Return sorted unique (high_signal_anchors, meaningful_keywords)."""
    anchors: set[str] = set()

    for m in _BACKTICK_RE.finditer(text):
        token = m.group(1).strip().lower()
        if len(token) >= 3 and not token.isspace():
            # Strip trailing punctuation/args for cleaner matching.
            token_clean = token.split()[0].strip(".,:;()[]{}'\"")
            if len(token_clean) >= 3:
                anchors.add(token_clean)

    for m in _PATH_RE.finditer(text):
        token = m.group(0).lower()
        if len(token) >= 4:
            anchors.add(token)

    for m in _IDENT_RE.finditer(text):
        token = m.group(0).lower()
        if len(token) >= 4:
            anchors.add(token)

    keywords: set[str] = set()
    for m in _WORD_RE.finditer(text.lower()):
        tok = m.group(0).strip("._-")
        if len(tok) >= 4 and tok not in _STOPWORDS and not tok.isdigit():
            keywords.add(tok)

    return sorted(anchors), sorted(keywords)


def _discover_evidence_files(repo_root: Path) -> list[tuple[Path, str]]:
    """Return sorted unique list of ``(path, evidence_type)`` tuples."""
    found: dict[str, tuple[Path, str]] = {}

    def _add(path: Path, ev_type: str) -> None:
        if path.is_file():
            key = _posix_rel(path, repo_root)
            if key not in found:
                found[key] = (path, ev_type)

    tests_dir = repo_root / "tests"
    if tests_dir.is_dir():
        try:
            for p in tests_dir.rglob("test_*.py"):
                _add(p, "test")
        except OSError:
            pass

    for glob_root, pattern in (
        (repo_root / "skills", "SKILL.md"),
        (repo_root / "skills", "*.json"),
        (repo_root / ".agents" / "skills", "SKILL.md"),
    ):
        if glob_root.is_dir():
            try:
                for p in glob_root.rglob(pattern):
                    _add(p, "manifest")
            except OSError:
                pass

    _add(repo_root / "plugin.json", "manifest")
    _add(repo_root / "hooks.json", "hook")

    return [found[key] for key in sorted(found)]


def _extract_executable_test_lines(path: Path) -> list[tuple[int, str]]:
    """Return ``(line_no, executable_text)`` excluding comments and docstrings."""
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    docstring_lines: set[int] = set()
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", ())
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                doc_node = body[0]
                start = getattr(doc_node, "lineno", 0)
                end = getattr(doc_node, "end_lineno", start)
                for ln in range(start, end + 1):
                    docstring_lines.add(ln)
        for attr in ("body", "orelse", "finalbody", "handlers"):
            children = getattr(node, attr, None)
            if isinstance(children, list):
                stack.extend(children)

    per_line: dict[int, list[str]] = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type in (
                tokenize.COMMENT,
                tokenize.NL,
                tokenize.NEWLINE,
                tokenize.INDENT,
                tokenize.DEDENT,
                tokenize.ENDMARKER,
                tokenize.ENCODING,
            ):
                continue
            line_no = tok.start[0]
            if tok.type == tokenize.STRING and line_no in docstring_lines:
                continue
            per_line.setdefault(line_no, []).append(tok.string)
    except (tokenize.TokenError, IndentationError):
        return []

    return [(ln, " ".join(parts)) for ln, parts in sorted(per_line.items())]


def _build_evidence_index(repo_root: Path) -> list[dict[str, Any]]:
    """Read evidence files into a deterministic list of line records."""
    entries: list[dict[str, Any]] = []
    for path, ev_type in _discover_evidence_files(repo_root):
        rel_path = _posix_rel(path, repo_root)
        if ev_type == "test":
            for line_no, exec_text in _extract_executable_test_lines(path):
                stripped = exec_text.strip()
                if not stripped:
                    continue
                entries.append(
                    {
                        "path": rel_path,
                        "line": line_no,
                        "type": ev_type,
                        "lower": stripped.lower(),
                    }
                )
            continue
        lines = _safe_read_lines(path)
        if lines is None:
            continue
        for line_no, raw_line in enumerate(lines, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            entries.append(
                {
                    "path": rel_path,
                    "line": line_no,
                    "type": ev_type,
                    "lower": stripped.lower(),
                }
            )
    return entries


def _select_non_overlapping_matches(
    line_lower: str,
    terms_sorted: list[str],
    occupied_spans: list[tuple[int, int]],
) -> list[str]:
    """Select terms whose first non-overlapping match does not overlap occupied_spans."""
    selected: list[str] = []
    # Expect longer terms first so e.g. `scripts/ci_router.py` claims its span before `ci_router`.
    for term in terms_sorted:
        start = 0
        while True:
            idx = line_lower.find(term, start)
            if idx == -1:
                break
            end = idx + len(term)
            if not any(idx < occ_end and end > occ_start for occ_start, occ_end in occupied_spans):
                occupied_spans.append((idx, end))
                selected.append(term)
                break
            start = idx + 1
    return sorted(selected)


def _build_term_lookup(
    evidence_entries: list[dict[str, Any]],
) -> Any:
    """Build a memoized exact-substring inverted lookup over evidence entries."""
    parts = [entry["lower"] for entry in evidence_entries]
    blob = "\n".join(parts)
    entry_starts: list[int] = []
    offset = 0
    for part in parts:
        entry_starts.append(offset)
        offset += len(part) + 1
    cache: dict[str, frozenset[int]] = {}

    def lookup(term: str) -> frozenset[int]:
        cached = cache.get(term)
        if cached is not None:
            return cached
        if not blob:
            cache[term] = frozenset()
            return cache[term]
        hits: set[int] = set()
        pos = blob.find(term)
        while pos != -1:
            hits.add(bisect_right(entry_starts, pos) - 1)
            next_nl = blob.find("\n", pos)
            if next_nl == -1:
                break
            pos = blob.find(term, next_nl + 1)
        frozen = frozenset(hits)
        cache[term] = frozen
        return frozen

    return lookup


def _match_rule_to_evidence(
    rule: dict[str, Any],
    evidence_entries: list[dict[str, Any]],
    term_lookup: Any | None = None,
) -> dict[str, Any] | None:
    anchors, keywords = _extract_anchors_and_keywords(rule["rule_text"])
    if not anchors and len(keywords) < 3:
        return None

    anchors_sorted = sorted(anchors, key=lambda t: (-len(t), t))
    keywords_sorted = sorted(keywords, key=lambda t: (-len(t), t))

    if term_lookup is not None:
        candidate_idxs: set[int] = set()
        for anchor in anchors_sorted:
            candidate_idxs.update(term_lookup(anchor))
        if len(keywords_sorted) >= 4:
            kw_counts: Counter[int] = Counter()
            for kw in keywords_sorted:
                kw_counts.update(term_lookup(kw))
            for idx, cnt in kw_counts.items():
                if cnt >= 4:
                    candidate_idxs.add(idx)
        candidates_iter = (evidence_entries[i] for i in sorted(candidate_idxs))
    else:
        candidates_iter = iter(evidence_entries)

    best_key: tuple[int, int, int, int, str, int] | None = None
    best_candidate: dict[str, Any] | None = None

    for entry in candidates_iter:
        line_lower = entry["lower"]
        occupied_spans: list[tuple[int, int]] = []
        matched_anchors = _select_non_overlapping_matches(
            line_lower, anchors_sorted, occupied_spans
        )
        matched_keywords = _select_non_overlapping_matches(
            line_lower, keywords_sorted, occupied_spans
        )

        confidence: str | None = None
        if len(matched_anchors) >= 2:
            confidence = "high"
        elif len(matched_anchors) == 1 and len(matched_keywords) >= 2:
            confidence = "high"
        elif len(matched_anchors) == 1:
            confidence = "medium"
        elif len(matched_keywords) >= 4:
            confidence = "medium"

        if confidence is None:
            continue

        # Prefer higher confidence, test > hook > manifest, more matched anchors/keywords,
        # then earlier deterministic path/line.
        score_key = (
            _CONFIDENCE_RANK[confidence],
            _EVIDENCE_TYPE_RANK[entry["type"]],
            len(matched_anchors),
            len(matched_keywords),
            # Negation not used for strings; break ties lexicographically below.
            0,
            0,
        )
        if best_key is not None:
            if score_key[:4] < best_key[:4]:
                continue
            if score_key[:4] == best_key[:4] and (entry["path"], entry["line"]) >= (
                best_candidate["evidence_path"],  # type: ignore[index]
                best_candidate["evidence_line"],  # type: ignore[index]
            ):
                continue

        reason_parts: list[str] = []
        if matched_anchors:
            reason_parts.append(f"anchors: {', '.join(matched_anchors[:4])}")
        if matched_keywords and len(matched_anchors) < 2:
            reason_parts.append(f"keywords: {', '.join(matched_keywords[:4])}")
        reason = f"Matched {entry['type']} evidence ({'; '.join(reason_parts)})"

        best_key = score_key
        best_candidate = {
            "prompt_file": rule["prompt_file"],
            "line_number": rule["line_number"],
            "rule_text": rule["rule_text"],
            "evidence_path": entry["path"],
            "evidence_line": entry["line"],
            "evidence_type": entry["type"],
            "confidence": confidence,
            "reason": reason,
            "estimated_tokens_saved": _estimate_tokens(rule["rule_text"]),
        }

    return best_candidate


def audit_repo(repo_root: Path) -> dict[str, Any]:
    """Audit prompt files in ``repo_root`` for rules backed by existing evidence."""
    root = Path(repo_root).resolve()
    prompt_files = _discover_prompt_files(root)

    file_rules: list[tuple[str, list[dict[str, Any]]]] = []
    all_anchors: set[str] = set()
    all_keywords: set[str] = set()
    rule_terms_cache: list[tuple[list[str], list[str]]] = []
    total_rules_scanned = 0

    for prompt_path in prompt_files:
        rel_path = _posix_rel(prompt_path, root)
        rules = _extract_rules(prompt_path, root)
        file_rules.append((rel_path, rules))
        for rule in rules:
            total_rules_scanned += 1
            anchors, keywords = _extract_anchors_and_keywords(rule["rule_text"])
            anchors_sorted = sorted(anchors, key=lambda t: (-len(t), t))
            keywords_sorted = sorted(keywords, key=lambda t: (-len(t), t))
            all_anchors.update(anchors_sorted)
            all_keywords.update(keywords_sorted)
            rule_terms_cache.append((anchors_sorted, keywords_sorted))

    # Build a fast raw-line evidence index first, deferring AST+tokenize for
    # test files to only those that contain at least one raw-line candidate hit.
    raw_entries: list[dict[str, Any]] = []
    test_file_paths: dict[str, Path] = {}
    for path, ev_type in _discover_evidence_files(root):
        rel_path = _posix_rel(path, root)
        if ev_type == "test":
            test_file_paths[rel_path] = path
        lines = _safe_read_lines(path)
        if lines is None:
            continue
        for line_no, raw_line in enumerate(lines, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            raw_entries.append(
                {
                    "path": rel_path,
                    "line": line_no,
                    "type": ev_type,
                    "lower": stripped.lower(),
                }
            )

    raw_lookup = _build_term_lookup(raw_entries)
    exec_lines_cache: dict[str, dict[int, str]] = {}

    def _get_exec_line_map(rel_path: str) -> dict[int, str]:
        cached = exec_lines_cache.get(rel_path)
        if cached is not None:
            return cached
        path = test_file_paths[rel_path]
        line_map = {
            ln: exec_text.strip().lower()
            for ln, exec_text in _extract_executable_test_lines(path)
            if exec_text.strip()
        }
        exec_lines_cache[rel_path] = line_map
        return line_map

    per_file_breakdown: dict[str, dict[str, int]] = {}
    candidates: list[dict[str, Any]] = []
    rule_idx = 0

    for rel_path, rules in file_rules:
        file_candidates = 0
        file_tokens_saved = 0

        for rule in rules:
            anchors_sorted, keywords_sorted = rule_terms_cache[rule_idx]
            rule_idx += 1
            if not anchors_sorted and len(keywords_sorted) < 3:
                continue

            anchor_counts: Counter[int] = Counter()
            for anchor in anchors_sorted:
                anchor_counts.update(raw_lookup(anchor))
            kw_counts: Counter[int] = Counter()
            if keywords_sorted:
                for kw in keywords_sorted:
                    kw_counts.update(raw_lookup(kw))

            candidate_idxs: set[int] = set(anchor_counts.keys())
            if len(keywords_sorted) >= 4:
                for idx, cnt in kw_counts.items():
                    if cnt >= 4:
                        candidate_idxs.add(idx)

            # Rank candidates by optimistic upper-bound score so the best real match
            # is found first and weaker lines skip AST/tokenize and span selection.
            scored_candidates: list[tuple[tuple[int, int, int, int], int]] = []
            for idx in candidate_idxs:
                entry = raw_entries[idx]
                max_a = anchor_counts.get(idx, 0)
                max_k = kw_counts.get(idx, 0)
                if max_a >= 2 or (max_a == 1 and max_k >= 2):
                    max_c = 2
                elif max_a == 1 or max_k >= 4:
                    max_c = 1
                else:
                    continue
                upper = (max_c, _EVIDENCE_TYPE_RANK[entry["type"]], max_a, max_k)
                scored_candidates.append((upper, idx))
            scored_candidates.sort(
                key=lambda item: (
                    -item[0][0],
                    -item[0][1],
                    -item[0][2],
                    -item[0][3],
                    raw_entries[item[1]]["path"],
                    raw_entries[item[1]]["line"],
                )
            )

            best_key: tuple[int, int, int, int] | None = None
            best_candidate: dict[str, Any] | None = None
            for upper, idx in scored_candidates:
                entry = raw_entries[idx]
                if best_key is not None:
                    if upper < best_key:
                        break
                    if upper == best_key and (entry["path"], entry["line"]) >= (
                        best_candidate["evidence_path"],  # type: ignore[index]
                        best_candidate["evidence_line"],  # type: ignore[index]
                    ):
                        continue

                if entry["type"] == "test":
                    exec_map = _get_exec_line_map(entry["path"])
                    exec_lower = exec_map.get(entry["line"])
                    if exec_lower is None:
                        continue
                    line_lower = exec_lower
                else:
                    line_lower = entry["lower"]

                occupied_spans: list[tuple[int, int]] = []
                matched_anchors = _select_non_overlapping_matches(
                    line_lower, anchors_sorted, occupied_spans
                )
                matched_keywords = _select_non_overlapping_matches(
                    line_lower, keywords_sorted, occupied_spans
                )

                confidence: str | None = None
                if len(matched_anchors) >= 2:
                    confidence = "high"
                elif len(matched_anchors) == 1 and len(matched_keywords) >= 2:
                    confidence = "high"
                elif len(matched_anchors) == 1:
                    confidence = "medium"
                elif len(matched_keywords) >= 4:
                    confidence = "medium"

                if confidence is None:
                    continue

                score_key = (
                    _CONFIDENCE_RANK[confidence],
                    _EVIDENCE_TYPE_RANK[entry["type"]],
                    len(matched_anchors),
                    len(matched_keywords),
                )
                if best_key is not None:
                    if score_key < best_key:
                        continue
                    if score_key == best_key and (entry["path"], entry["line"]) >= (
                        best_candidate["evidence_path"],  # type: ignore[index]
                        best_candidate["evidence_line"],  # type: ignore[index]
                    ):
                        continue

                reason_parts: list[str] = []
                if matched_anchors:
                    reason_parts.append(f"anchors: {', '.join(matched_anchors[:4])}")
                if matched_keywords and len(matched_anchors) < 2:
                    reason_parts.append(f"keywords: {', '.join(matched_keywords[:4])}")
                reason = f"Matched {entry['type']} evidence ({'; '.join(reason_parts)})"

                best_key = score_key
                best_candidate = {
                    "prompt_file": rule["prompt_file"],
                    "line_number": rule["line_number"],
                    "rule_text": rule["rule_text"],
                    "evidence_path": entry["path"],
                    "evidence_line": entry["line"],
                    "evidence_type": entry["type"],
                    "confidence": confidence,
                    "reason": reason,
                    "estimated_tokens_saved": _estimate_tokens(rule["rule_text"]),
                }

            if best_candidate is not None:
                candidates.append(best_candidate)
                file_candidates += 1
                file_tokens_saved += best_candidate["estimated_tokens_saved"]

        per_file_breakdown[rel_path] = {
            "rules_scanned": len(rules),
            "candidates_count": file_candidates,
            "estimated_tokens_saved": file_tokens_saved,
        }

    candidates.sort(
        key=lambda c: (
            -_CONFIDENCE_RANK[c["confidence"]],
            -c["estimated_tokens_saved"],
            c["prompt_file"],
            c["line_number"],
        )
    )

    estimated_total_tokens_saved = sum(c["estimated_tokens_saved"] for c in candidates)

    return {
        "summary": {
            "total_rules_scanned": total_rules_scanned,
            "retirement_candidates_count": len(candidates),
            "estimated_total_tokens_saved": estimated_total_tokens_saved,
            "per_file_breakdown": per_file_breakdown,
        },
        "candidates": candidates,
    }


def find_expired_rules(
    repo_root: Path,
    today_utc: _dt.date | None = None,
) -> list[dict[str, Any]]:
    """Scan prompt files in ``repo_root`` for expired ``Expiry: YYYY-MM-DD`` rules."""
    root = Path(repo_root).resolve()
    ref_date = today_utc or _dt.datetime.now(_dt.timezone.utc).date()
    expired: list[dict[str, Any]] = []

    for prompt_path in _discover_prompt_files(root):
        lines = _safe_read_lines(prompt_path)
        if lines is None:
            continue
        rel_path = _posix_rel(prompt_path, root)
        in_fence = False
        for line_no, raw_line in enumerate(lines, start=1):
            if _FENCE_RE.match(raw_line):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            match = _EXPIRY_RE.search(raw_line)
            if not match:
                continue
            expiry_str = match.group(1)
            try:
                expiry_date = _dt.date.fromisoformat(expiry_str)
            except ValueError:
                continue
            if expiry_date < ref_date:
                expired.append(
                    {
                        "prompt_file": rel_path,
                        "line_number": line_no,
                        "expiry_date": expiry_str,
                        "rule_text": " ".join(raw_line.strip().split()),
                    }
                )

    expired.sort(key=lambda r: (r["prompt_file"], r["line_number"], r["expiry_date"]))
    return expired


def emit_retire_patches(
    expired_rules: list[dict[str, Any]],
    patch_dir: Path,
) -> list[str]:
    """Write non-mutating unified-diff patch proposals for each expired rule."""
    patch_dir.mkdir(parents=True, exist_ok=True)
    emitted: list[str] = []

    for rule in expired_rules:
        safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", rule["prompt_file"]).strip("_")
        patch_path = patch_dir / f"retire_{safe_name}_L{rule['line_number']}.patch"
        diff_lines = [
            f"--- a/{rule['prompt_file']}",
            f"+++ b/{rule['prompt_file']}",
            f"@@ -{rule['line_number']},1 +{rule['line_number']},0 @@",
            f"-{rule['rule_text']}",
            f"# Proposed retirement: expired on {rule['expiry_date']} (read-only proposal)",
            "",
        ]
        patch_path.write_text("\n".join(diff_lines), encoding="utf-8")
        emitted.append(str(patch_path))

    return emitted


def render_markdown(report: dict[str, Any]) -> str:
    """Render an audit report dict as a deterministic Markdown summary."""
    summary = report["summary"]
    candidates = report["candidates"]

    lines = [
        "# Prompt-Rule Retirement Audit",
        "",
        "## Summary",
        f"- Total rules scanned: {summary['total_rules_scanned']}",
        f"- Retirement candidates: {summary['retirement_candidates_count']}",
        f"- Estimated tokens saved: {summary['estimated_total_tokens_saved']}",
        "",
        "## Per-File Breakdown",
        "| Prompt File | Rules Scanned | Candidates | Est. Tokens Saved |",
        "| --- | ---: | ---: | ---: |",
    ]

    for prompt_file, stats in summary["per_file_breakdown"].items():
        lines.append(
            f"| `{prompt_file}` | {stats['rules_scanned']} | "
            f"{stats['candidates_count']} | {stats['estimated_tokens_saved']} |"
        )

    lines.extend(["", "## Retirement Candidates"])
    if not candidates:
        lines.append("- None found.")
    else:
        for cand in candidates:
            lines.append(
                f"- **[{cand['confidence'].upper()}]** `{cand['prompt_file']}:{cand['line_number']}` "
                f"(~{cand['estimated_tokens_saved']} tok) -> "
                f"`{cand['evidence_path']}:{cand['evidence_line']}` (`{cand['evidence_type']}`)"
            )
            lines.append(f"  - Rule: {cand['rule_text']}")
            lines.append(f"  - Reason: {cand['reason']}")

    return "\n".join(lines) + "\n"


def _render_output(report: dict[str, Any], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(report, indent=2) + "\n"
    if fmt == "markdown":
        return render_markdown(report)
    return (
        render_markdown(report)
        + "\n```json\n"
        + json.dumps(report, indent=2)
        + "\n```\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only audit of AGENTS.md and pcp/**/*.md rules against tests, hooks, and manifests."
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory to audit (default: current directory).",
    )
    parser.add_argument(
        "--format",
        choices=("json", "markdown", "both"),
        default="both",
        help="Output format (default: both).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Alias for --format json.",
    )
    parser.add_argument(
        "--ops-dir",
        default="",
        help="Operations directory for emitted retirement patches (default: <repo-root>/.ops).",
    )
    parser.add_argument(
        "--emit-patches",
        action="store_true",
        help="Emit read-only retirement patch proposals for expired Expiry: rules.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional output file path. Writes to stdout when omitted.",
    )
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root)
    fmt = "json" if args.json else args.format
    if args.output:
        out_path = Path(args.output)
        resolved_out = out_path.resolve()
        prompt_paths = {p.resolve() for p in _discover_prompt_files(repo_root)}
        if resolved_out in prompt_paths:
            print(
                f"Refusing to overwrite audited prompt file: {out_path}",
                file=sys.stderr,
            )
            return 2

    report = audit_repo(repo_root)
    exit_code = 0

    if args.emit_patches:
        expired_rules = find_expired_rules(repo_root)
        base_ops = Path(args.ops_dir) if args.ops_dir else (repo_root / ".ops")
        patch_dir = base_ops / "rsi" / "retire_patches"
        ok = True
        patches_emitted: list[str] = []
        try:
            patches_emitted = emit_retire_patches(expired_rules, patch_dir)
        except OSError as exc:
            print(f"Failed to emit retirement patches: {exc}", file=sys.stderr)
            ok = False
            exit_code = 1
        report["ok"] = ok
        report["expired_count"] = len(expired_rules)
        report["expired_rules"] = expired_rules
        report["patches_emitted"] = patches_emitted

    rendered = _render_output(report, fmt)

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
