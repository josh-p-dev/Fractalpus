"""SSOT literal drift scanner for Layer 4 Sleep Autophagy."""

from __future__ import annotations

import ast
from collections import Counter, defaultdict
import os
from pathlib import Path, PurePosixPath
import re
from typing import Any
from urllib.parse import urlparse

from ._common import (
    _FILENAME_LIKE_RE,
    _MODEL_SLUG_RE,
    _MODULE_LIKE_RE,
    _NON_MODEL_SLUGS,
    _OVERSIZED_FILE_BYTES,
    _PLACEHOLDER_HOSTS,
    _PLACEHOLDER_SEMVERS,
    _PRICE_NAME_RE,
    _PRICING_ASSIGN_RE,
    _PRICING_STR_RE,
    _PRUNED_DIRS,
    _SEMVER_RE,
    _SOURCE_EXTENSIONS,
    _SSOT_OWNER_HINTS,
    _URL_RE,
    _f,
    _is_test_path,
    _normalize_relpath,
    _truncate,
)


def _clean_url(raw: str) -> str | None:
    url = raw.rstrip(".,;:)'>\"]}`")
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return None
    if not host:
        return None
    if host in _PLACEHOLDER_HOSTS or host.startswith("schemas."):
        return None
    if parsed.path in ("", "/") and not parsed.query:
        return None
    return url


def _clean_model_slug(raw: str) -> str:
    slug = raw.lower().rstrip(".-")
    if slug in _NON_MODEL_SLUGS:
        return ""
    return slug


def _clean_semver(raw: str) -> str | None:
    ver = raw.strip()
    core = ver.lstrip("vV").split("-", 1)[0].split("+", 1)[0]
    if core in _PLACEHOLDER_SEMVERS:
        return None
    return ver


_TRIVIAL_PRICING_STRS: frozenset[str] = frozenset(
    {"0", "0.0", "1", "1.0", "-1", "-1.0"}
)


def _is_trivial_pricing_rate(value: int | float | str) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return abs(float(value)) in (0.0, 1.0)
    normalized = value.strip()
    if normalized in _TRIVIAL_PRICING_STRS:
        return True
    try:
        return abs(float(normalized)) in (0.0, 1.0)
    except ValueError:
        return False


def _is_filename_or_module_literal(value: str) -> bool:
    if not value or any(ch.isspace() for ch in value):
        return False
    if len(value) > 120:
        return False
    if "://" in value:
        return False
    if _FILENAME_LIKE_RE.match(value):
        return True
    if _MODULE_LIKE_RE.match(value):
        return True
    return False


def _ssot_owner_rank(rel_path: str, file_occurrences: int) -> tuple[int, int, int, str]:
    posix = PurePosixPath(rel_path)
    tokens = {posix.stem.lower()}
    for part in posix.parts[:-1]:
        tokens.add(part.lower())
    has_hint = any(hint in token for token in tokens for hint in _SSOT_OWNER_HINTS)
    return (0 if has_hint else 1, len(posix.parts), -file_occurrences, rel_path)


def _suggested_symbol(kind: str, value: str) -> str:
    raw = f"{kind}_{value}".upper()
    slug = re.sub(r"[^A-Z0-9]+", "_", raw).strip("_")
    slug = re.sub(r"_+", "_", slug)
    if not slug or slug[0].isdigit():
        slug = f"SSOT_{slug}" if slug else "SSOT_VALUE"
    if len(slug) > 64:
        slug = slug[:64].rstrip("_")
    return slug


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _scan_text_for_literals(
    text: str,
    *,
    line_offset: int,
    col_offset: int,
    rel_path: str,
    source_lines: list[str],
    buckets: dict[tuple[str, str], list[dict[str, Any]]],
    include_pricing_assign: bool = False,
) -> None:
    if len(text) < 5:
        return

    has_url = "://" in text
    has_dollar = "$" in text
    has_hyphen = "-" in text
    has_dot = "." in text
    has_assign = include_pricing_assign and ("=" in text or ":" in text)
    if not (has_url or has_dollar or has_hyphen or has_dot or has_assign):
        return

    line_no = line_offset
    snippet: str | None = None

    def _get_snippet() -> str:
        nonlocal snippet
        if snippet is None:
            raw = (
                source_lines[line_no - 1].strip()
                if 1 <= line_no <= len(source_lines)
                else text.strip()
            )
            snippet = _f("_truncate", _truncate)(raw, 160)
        return snippet

    url_spans: list[tuple[int, int]] = []
    if has_url:
        for match in _URL_RE.finditer(text):
            cleaned = _clean_url(match.group(0))
            if cleaned:
                url_spans.append((match.start(), match.end()))
                buckets[("url", cleaned)].append(
                    {
                        "path": rel_path,
                        "line": line_no,
                        "col": col_offset + match.start(),
                        "snippet": _get_snippet(),
                    }
                )

    def _inside_url(pos: int) -> bool:
        return any(start <= pos < end for start, end in url_spans)

    if has_dollar:
        for match in _PRICING_STR_RE.finditer(text):
            val = re.sub(r"\s+", "", match.group(0))
            buckets[("pricing_rate", val)].append(
                {
                    "path": rel_path,
                    "line": line_no,
                    "col": col_offset + match.start(),
                    "snippet": _get_snippet(),
                }
            )

    if has_assign:
        for match in _PRICING_ASSIGN_RE.finditer(text):
            val = match.group(2)
            if _is_trivial_pricing_rate(val):
                continue
            buckets[("pricing_rate", val)].append(
                {
                    "path": rel_path,
                    "line": line_no,
                    "col": col_offset + match.start(2),
                    "snippet": _get_snippet(),
                }
            )

    if has_hyphen:
        for match in _MODEL_SLUG_RE.finditer(text):
            if _inside_url(match.start()):
                continue
            val = _clean_model_slug(match.group(0))
            if val:
                buckets[("model_slug", val)].append(
                    {
                        "path": rel_path,
                        "line": line_no,
                        "col": col_offset + match.start(),
                        "snippet": _get_snippet(),
                    }
                )

    if has_dot:
        for match in _SEMVER_RE.finditer(text):
            if _inside_url(match.start()):
                continue
            val = _clean_semver(match.group(1))
            if val:
                buckets[("semver", val)].append(
                    {
                        "path": rel_path,
                        "line": line_no,
                        "col": col_offset + match.start(1),
                        "snippet": _get_snippet(),
                    }
                )


def _extract_python_literals(
    rel_path: str,
    content: str,
    buckets: dict[tuple[str, str], list[dict[str, Any]]],
    warnings: list[str],
) -> None:
    try:
        tree = ast.parse(content, filename=rel_path)
    except SyntaxError as exc:
        warnings.append(f"syntax error in {rel_path}: {exc.msg}")
        return

    source_lines = content.splitlines()
    doc_ids = _docstring_node_ids(tree)

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in doc_ids:
                continue
            _scan_text_for_literals(
                node.value,
                line_offset=getattr(node, "lineno", 1),
                col_offset=getattr(node, "col_offset", 0),
                rel_path=rel_path,
                source_lines=source_lines,
                buckets=buckets,
                include_pricing_assign=False,
            )

        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            values: list[str] = []
            all_str = True
            for elt in node.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    values.append(elt.value)
                else:
                    all_str = False
                    break
            if all_str:
                distinct = sorted(set(values))
                if len(distinct) >= 3 and all(_is_filename_or_module_literal(v) for v in distinct):
                    key = ",".join(distinct)
                    lineno = getattr(node, "lineno", 1)
                    snippet = (
                        source_lines[lineno - 1].strip()
                        if 1 <= lineno <= len(source_lines)
                        else key
                    )
                    buckets[("filename_tuple", key)].append(
                        {
                            "path": rel_path,
                            "line": lineno,
                            "col": getattr(node, "col_offset", 0),
                            "snippet": _f("_truncate", _truncate)(snippet, 160),
                        }
                    )

        if isinstance(node, ast.Assign):
            if (
                isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, (int, float))
                and not isinstance(node.value.value, bool)
            ):
                if (
                    not _is_trivial_pricing_rate(node.value.value)
                    and any(
                        isinstance(t, ast.Name) and _PRICE_NAME_RE.search(t.id)
                        for t in node.targets
                    )
                ):
                    lineno = getattr(node.value, "lineno", 1)
                    snippet = (
                        source_lines[lineno - 1].strip()
                        if 1 <= lineno <= len(source_lines)
                        else str(node.value.value)
                    )
                    buckets[("pricing_rate", str(node.value.value))].append(
                        {
                            "path": rel_path,
                            "line": lineno,
                            "col": getattr(node.value, "col_offset", 0),
                            "snippet": _f("_truncate", _truncate)(snippet, 160),
                        }
                    )

        elif isinstance(node, ast.AnnAssign):
            if (
                node.value is not None
                and isinstance(node.target, ast.Name)
                and _PRICE_NAME_RE.search(node.target.id)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, (int, float))
                and not isinstance(node.value.value, bool)
                and not _is_trivial_pricing_rate(node.value.value)
            ):
                lineno = getattr(node.value, "lineno", 1)
                snippet = (
                    source_lines[lineno - 1].strip()
                    if 1 <= lineno <= len(source_lines)
                    else str(node.value.value)
                )
                buckets[("pricing_rate", str(node.value.value))].append(
                    {
                        "path": rel_path,
                        "line": lineno,
                        "col": getattr(node.value, "col_offset", 0),
                        "snippet": _f("_truncate", _truncate)(snippet, 160),
                    }
                )

        elif isinstance(node, ast.Dict):
            for k_node, v_node in zip(node.keys, node.values):
                if (
                    isinstance(k_node, ast.Constant)
                    and isinstance(k_node.value, str)
                    and _PRICE_NAME_RE.search(k_node.value)
                    and isinstance(v_node, ast.Constant)
                    and isinstance(v_node.value, (int, float))
                    and not isinstance(v_node.value, bool)
                    and not _is_trivial_pricing_rate(v_node.value)
                ):
                    lineno = getattr(v_node, "lineno", 1)
                    snippet = (
                        source_lines[lineno - 1].strip()
                        if 1 <= lineno <= len(source_lines)
                        else str(v_node.value)
                    )
                    buckets[("pricing_rate", str(v_node.value))].append(
                        {
                            "path": rel_path,
                            "line": lineno,
                            "col": getattr(v_node, "col_offset", 0),
                            "snippet": _f("_truncate", _truncate)(snippet, 160),
                        }
                    )


def _strip_comments_for_scan(content: str) -> list[str]:
    """Return lines with block and line comments blanked out."""
    lines: list[str] = []
    in_block = False
    for raw_line in content.splitlines():
        line = raw_line
        if in_block:
            end_idx = line.find("*/")
            if end_idx == -1:
                lines.append("")
                continue
            line = line[end_idx + 2 :]
            in_block = False
        while "/*" in line:
            start_idx = line.find("/*")
            end_idx = line.find("*/", start_idx + 2)
            if end_idx == -1:
                line = line[:start_idx]
                in_block = True
                break
            line = line[:start_idx] + line[end_idx + 2 :]
        stripped = line.lstrip()
        if stripped.startswith("#") or stripped.startswith("//"):
            lines.append("")
            continue
        lines.append(line)
    return lines


def _extract_non_python_literals(
    rel_path: str,
    content: str,
    buckets: dict[tuple[str, str], list[dict[str, Any]]],
) -> None:
    cleaned_lines = _strip_comments_for_scan(content)
    for idx, line in enumerate(cleaned_lines, start=1):
        if not line.strip():
            continue
        _scan_text_for_literals(
            line,
            line_offset=idx,
            col_offset=0,
            rel_path=rel_path,
            source_lines=cleaned_lines,
            buckets=buckets,
            include_pricing_assign=True,
        )


def scan_ssot_literal_drift(
    repo_root: Path | str,
    *,
    min_files: int = 2,
    max_files: int = 5000,
    include_tests: bool = False,
) -> dict[str, Any]:
    """Scan polyglot source files for duplicated literals drifting from an SSOT."""
    root = Path(repo_root)
    warnings: list[str] = []
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    files_scanned = 0

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _PRUNED_DIRS)
        for fname in sorted(filenames):
            if files_scanned >= max_files:
                warnings.append(f"stopped after scanning {max_files} files")
                break
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() not in _SOURCE_EXTENSIONS:
                continue
            try:
                rel_path = _f("_normalize_relpath", _normalize_relpath)(fpath.relative_to(root))
            except ValueError:
                continue
            if not include_tests and _f("_is_test_path", _is_test_path)(rel_path):
                continue
            try:
                size = fpath.stat().st_size
            except OSError as exc:
                warnings.append(f"could not stat {rel_path}: {exc}")
                continue
            if size > _OVERSIZED_FILE_BYTES:
                warnings.append(f"skipped oversized file {rel_path} ({size} bytes)")
                continue
            try:
                content = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                warnings.append(f"could not read {rel_path}: {exc}")
                continue

            files_scanned += 1
            if fpath.suffix.lower() == ".py":
                _f("_extract_python_literals", _extract_python_literals)(rel_path, content, buckets, warnings)
            else:
                _f("_extract_non_python_literals", _extract_non_python_literals)(rel_path, content, buckets)
        if files_scanned >= max_files:
            break

    literal_drifts: list[dict[str, Any]] = []
    for (kind, value), occs in buckets.items():
        counts = Counter(o["path"] for o in occs)
        if len(counts) < min_files:
            continue
        owner = min(counts.keys(), key=lambda p: _ssot_owner_rank(p, counts[p]))
        symbol = _suggested_symbol(kind, value)
        sorted_occs = sorted(occs, key=lambda o: (o["path"], o["line"], o["col"]))
        refactor_candidates = [
            {
                "path": o["path"],
                "line": o["line"],
                "col": o["col"],
                "snippet": o["snippet"],
                "replace_with_import": f"from {owner} import {symbol}",
                "reason": f"duplicate {kind} literal; canonical SSOT owner is {owner}",
            }
            for o in sorted_occs
            if o["path"] != owner
        ]
        literal_drifts.append(
            {
                "kind": kind,
                "value": value,
                "file_count": len(counts),
                "ssot_owner": owner,
                "suggested_symbol": symbol,
                "occurrences": sorted_occs,
                "refactor_candidates": refactor_candidates,
            }
        )

    literal_drifts.sort(key=lambda d: (-d["file_count"], d["kind"], d["value"]))

    return {
        "files_scanned": files_scanned,
        "drift_count": len(literal_drifts),
        "literal_drifts": literal_drifts,
        "warnings": warnings,
    }
