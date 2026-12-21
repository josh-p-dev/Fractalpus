"""Validate file path, symbol definition, and line targets against a repository.

CLI:
  python -B scripts/symbol_guard.py [--repo-root .] --path <rel> [--symbol <name>] [--line <n>] [--json] [--summary]
"""

from __future__ import annotations

import argparse
import ast
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Iterable

STATUS_VALID = "VALID"
STATUS_HALLUCINATED_PATH = "HALLUCINATED_PATH"
STATUS_HALLUCINATED_SYMBOL = "HALLUCINATED_SYMBOL"
STATUS_IMPORTED_NOT_DEFINED = "IMPORTED_NOT_DEFINED"
STATUS_LINE_OUT_OF_RANGE = "LINE_OUT_OF_RANGE"

_MAX_SYMLINK_HOPS = 16
_MAX_SYMBOL_CACHE = 64
_SYMBOL_CACHE: OrderedDict[
    tuple[str, int, bytes],
    tuple[dict[str, tuple[int, int]], set[str]],
] = OrderedDict()


@dataclass
class TargetCheck:
    """Result of validating a repository file/symbol/line target."""

    status: str
    rel_path: str
    symbol: str | None = None
    line: int | None = None
    defined_line: int | None = None
    defined_end_line: int | None = None
    suggestions: list[str] = field(default_factory=list)
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == STATUS_VALID


def levenshtein(a: str, b: str, max_dist: int | None = None) -> int:
    """Compute the Levenshtein edit distance between two strings."""
    if a == b:
        return 0
    la = len(a)
    lb = len(b)
    if max_dist is not None and abs(la - lb) > max_dist:
        return max_dist + 1

    # Trim common prefix
    start = 0
    limit = la if la < lb else lb
    while start < limit and a[start] == b[start]:
        start += 1

    # Trim common suffix without overlapping prefix
    end_a = la
    end_b = lb
    while end_a > start and end_b > start and a[end_a - 1] == b[end_b - 1]:
        end_a -= 1
        end_b -= 1

    if start or end_a != la:
        a = a[start:end_a]
    if start or end_b != lb:
        b = b[start:end_b]

    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) < len(b):
        a, b = b, a
    if max_dist is not None and len(a) - len(b) > max_dist:
        return max_dist + 1

    len_b = len(b)
    prev = list(range(len_b + 1))
    curr = [0] * (len_b + 1)
    for i, ch_a in enumerate(a, start=1):
        curr[0] = i
        row_min = i
        prev_diag = prev[0]
        for j in range(1, len_b + 1):
            prev_up = prev[j]
            sub = prev_diag if ch_a == b[j - 1] else prev_diag + 1
            ins = curr[j - 1] + 1
            dele = prev_up + 1
            val = ins if ins < dele else dele
            if sub < val:
                val = sub
            curr[j] = val
            if val < row_min:
                row_min = val
            prev_diag = prev_up
        if max_dist is not None and row_min > max_dist:
            return max_dist + 1
        prev, curr = curr, prev

    dist = prev[-1]
    if max_dist is not None and dist > max_dist:
        return max_dist + 1
    return dist


def top_suggestions(
    query: str,
    candidates: Iterable[str],
    limit: int = 5,
) -> list[str]:
    """Return up to ``limit`` closest unique candidates sorted deterministically."""
    if limit <= 0:
        return []
    unique = set(candidates)
    q_lower = query.lower()
    q_len = len(q_lower)

    ordered = sorted(unique, key=lambda c: (abs(len(c) - q_len), c))
    top: list[tuple[int, int, str]] = []
    for cand in ordered:
        c_lower = cand.lower()
        full = len(top) == limit
        if full:
            bound = top[-1][0]
            if abs(q_len - len(c_lower)) > bound:
                continue
            d_lower = levenshtein(q_lower, c_lower, max_dist=bound)
            if d_lower > bound:
                continue
        else:
            d_lower = levenshtein(q_lower, c_lower)

        d_case = levenshtein(query, cand)
        entry = (d_lower, d_case, cand)
        if not full:
            top.append(entry)
            top.sort()
        elif entry < top[-1]:
            top[-1] = entry
            top.sort()

    return [cand for _, _, cand in top]


def _is_junction_or_reparse_point(path: str, st: os.stat_result) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        try:
            if isjunction(path):
                return True
        except OSError:
            pass
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(getattr(st, "st_file_attributes", 0) & reparse_flag)


def _is_windows_drive_or_unc(path_str: str) -> bool:
    if path_str.startswith("\\\\") or path_str.startswith("//"):
        return True
    if len(path_str) >= 2 and path_str[1] == ":" and path_str[0].isalpha():
        return True
    return False


def _is_within_root(
    root_abs: str,
    candidate_abs: str,
    *,
    allow_equal: bool = True,
) -> bool:
    root_cmp = os.path.normcase(os.path.abspath(root_abs))
    cand_cmp = os.path.normcase(os.path.abspath(candidate_abs))
    try:
        common = os.path.commonpath([root_cmp, cand_cmp])
    except ValueError:
        return False
    if common != root_cmp:
        return False
    if not allow_equal and cand_cmp == root_cmp:
        return False
    return True


def _resolve_contained_file(
    repo_root: Path | str,
    rel_path: str,
) -> tuple[str | None, str, str]:
    """Validate and resolve ``rel_path`` inside ``repo_root`` without following loops.

    Returns ``(resolved_path_or_none, normalized_rel_path, error_reason)``.
    """
    if not isinstance(rel_path, str):
        return None, "", "Path must be a string"

    posix_rel = rel_path.replace("\\", "/")

    if not rel_path or not rel_path.strip():
        return None, posix_rel, "Empty path"
    if "\x00" in rel_path:
        return None, posix_rel, "Path contains NUL byte"
    if posix_rel.startswith("/") or _is_windows_drive_or_unc(rel_path):
        return None, posix_rel, "Absolute or external path is not allowed"

    raw_segments = posix_rel.split("/")
    if any(seg == ".." for seg in raw_segments):
        return None, posix_rel, "Path traversal ('..') is not allowed"

    segments = [seg for seg in raw_segments if seg and seg != "."]
    if not segments:
        return None, posix_rel, "Path does not point to a file"

    norm_rel = "/".join(segments)
    root_abs = os.path.abspath(str(repo_root))

    pending = list(segments)
    current = root_abs
    visited_links: set[str] = set()
    hops = 0
    last_stat: os.stat_result | None = None

    while pending:
        seg = pending.pop(0)
        if not seg or seg == ".":
            continue
        if seg == "..":
            parent = os.path.dirname(current)
            if not _is_within_root(root_abs, parent, allow_equal=True):
                return None, norm_rel, "Path escapes repository root"
            current = parent
            last_stat = None
            continue

        candidate = os.path.join(current, seg)
        if not _is_within_root(root_abs, candidate, allow_equal=True):
            return None, norm_rel, "Path escapes repository root"

        try:
            st = os.lstat(candidate)
        except OSError as exc:
            return None, norm_rel, f"Cannot stat path: {exc}"

        if stat.S_ISLNK(st.st_mode):
            link_key = os.path.normcase(os.path.abspath(candidate))
            if link_key in visited_links:
                return None, norm_rel, "Symlink loop detected"
            hops += 1
            if hops > _MAX_SYMLINK_HOPS:
                return None, norm_rel, f"Symlink hop limit ({_MAX_SYMLINK_HOPS}) exceeded"
            visited_links.add(link_key)

            try:
                target = os.readlink(candidate)
            except OSError as exc:
                return None, norm_rel, f"Cannot read symlink: {exc}"

            if not target or "\x00" in target:
                return None, norm_rel, "Invalid symlink target"

            target_posix = target.replace("\\", "/")
            if os.path.isabs(target) or target_posix.startswith("/") or _is_windows_drive_or_unc(target):
                target_abs = os.path.abspath(target)
                if not _is_within_root(root_abs, target_abs, allow_equal=True):
                    return None, norm_rel, "Symlink target escapes repository root"
                rel_target = os.path.relpath(target_abs, root_abs)
                target_segs = [
                    s for s in rel_target.replace("\\", "/").split("/") if s and s != "."
                ]
                current = root_abs
                pending = target_segs + pending
            else:
                target_segs = [s for s in target_posix.split("/") if s and s != "."]
                pending = target_segs + pending

            last_stat = None
            continue
        elif _is_junction_or_reparse_point(candidate, st):
            return None, norm_rel, "Unsupported Windows junction or reparse point is not allowed"

        current = candidate
        last_stat = st

    if not _is_within_root(root_abs, current, allow_equal=False):
        return None, norm_rel, "Resolved path is not inside repository root"
    if last_stat is not None and _is_junction_or_reparse_point(current, last_stat):
        return None, norm_rel, "Unsupported Windows junction or reparse point is not allowed"
    if last_stat is None or not stat.S_ISREG(last_stat.st_mode):
        return None, norm_rel, "Target path is not a regular file"

    return current, norm_rel, ""


def _extract_target_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_extract_target_names(elt))
        return names
    return []


def _node_span(node: ast.AST) -> tuple[int, int]:
    start = int(getattr(node, "lineno", 1))
    end = getattr(node, "end_lineno", None)
    return start, int(end) if end is not None else start


def _collect_body_symbols(
    body: list[ast.stmt],
    prefix: str,
    definitions: dict[str, tuple[int, int]],
    imports: set[str],
    *,
    collect_imports: bool,
) -> None:
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            definitions.setdefault(f"{prefix}{node.name}", _node_span(node))
        elif isinstance(node, ast.ClassDef):
            qualified = f"{prefix}{node.name}"
            definitions.setdefault(qualified, _node_span(node))
            _collect_body_symbols(
                node.body,
                f"{qualified}.",
                definitions,
                imports,
                collect_imports=False,
            )
        elif isinstance(node, ast.Assign):
            span = _node_span(node)
            for target in node.targets:
                for name in _extract_target_names(target):
                    definitions.setdefault(f"{prefix}{name}", span)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name):
                definitions.setdefault(f"{prefix}{node.target.id}", _node_span(node))
        elif collect_imports and isinstance(node, ast.Import):
            for alias in node.names:
                local_name = alias.asname or alias.name.split(".")[0]
                imports.add(local_name)
        elif collect_imports and isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                local_name = alias.asname or alias.name
                imports.add(local_name)
        elif isinstance(node, ast.If):
            _collect_body_symbols(
                node.body,
                prefix,
                definitions,
                imports,
                collect_imports=collect_imports,
            )
            _collect_body_symbols(
                node.orelse,
                prefix,
                definitions,
                imports,
                collect_imports=collect_imports,
            )
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            _collect_body_symbols(
                node.body,
                prefix,
                definitions,
                imports,
                collect_imports=collect_imports,
            )
        elif isinstance(node, ast.Try) or (
            (try_star := getattr(ast, "TryStar", None)) is not None
            and isinstance(node, try_star)
        ):
            _collect_body_symbols(
                node.body,
                prefix,
                definitions,
                imports,
                collect_imports=collect_imports,
            )
            for handler in node.handlers:
                _collect_body_symbols(
                    handler.body,
                    prefix,
                    definitions,
                    imports,
                    collect_imports=collect_imports,
                )
            _collect_body_symbols(
                node.orelse,
                prefix,
                definitions,
                imports,
                collect_imports=collect_imports,
            )
            _collect_body_symbols(
                node.finalbody,
                prefix,
                definitions,
                imports,
                collect_imports=collect_imports,
            )


def validate_target(
    repo_root: Path | str,
    rel_path: str,
    symbol: str | None = None,
    line: int | None = None,
) -> TargetCheck:
    """Validate that ``rel_path``, optional ``symbol``, and optional ``line`` exist."""
    resolved_path, norm_rel, path_error = _resolve_contained_file(repo_root, rel_path)
    if resolved_path is None:
        return TargetCheck(
            status=STATUS_HALLUCINATED_PATH,
            rel_path=norm_rel,
            symbol=symbol,
            line=line,
            reason=path_error,
        )

    try:
        with open(resolved_path, "r", encoding="utf-8", errors="replace") as fh:
            source = fh.read()
    except OSError as exc:
        return TargetCheck(
            status=STATUS_HALLUCINATED_PATH,
            rel_path=norm_rel,
            symbol=symbol,
            line=line,
            reason=f"Cannot read file: {exc}",
        )

    num_lines = len(source.splitlines())

    if symbol is None:
        if line is not None and (line < 1 or line > num_lines):
            return TargetCheck(
                status=STATUS_LINE_OUT_OF_RANGE,
                rel_path=norm_rel,
                symbol=None,
                line=line,
                reason=f"Line {line} out of range (1..{num_lines})",
            )
        return TargetCheck(
            status=STATUS_VALID,
            rel_path=norm_rel,
            symbol=None,
            line=line,
        )

    cache_key = (
        norm_rel,
        len(source),
        hashlib.blake2b(source.encode("utf-8", errors="replace"), digest_size=16).digest(),
    )
    cached = _SYMBOL_CACHE.get(cache_key)
    if cached is not None:
        _SYMBOL_CACHE.move_to_end(cache_key)
        definitions, imports = cached
    else:
        try:
            tree = ast.parse(source, filename=norm_rel)
        except SyntaxError as exc:
            return TargetCheck(
                status=STATUS_HALLUCINATED_SYMBOL,
                rel_path=norm_rel,
                symbol=symbol,
                line=line,
                reason=f"SyntaxError: {exc.msg}",
            )

        definitions = {}
        imports = set()
        _collect_body_symbols(tree.body, "", definitions, imports, collect_imports=True)
        _SYMBOL_CACHE[cache_key] = (definitions, imports)
        if len(_SYMBOL_CACHE) > _MAX_SYMBOL_CACHE:
            _SYMBOL_CACHE.popitem(last=False)

    if symbol in definitions:
        def_line, def_end_line = definitions[symbol]
        if line is not None and (line < 1 or line > num_lines):
            return TargetCheck(
                status=STATUS_LINE_OUT_OF_RANGE,
                rel_path=norm_rel,
                symbol=symbol,
                line=line,
                defined_line=def_line,
                defined_end_line=def_end_line,
                reason=f"Line {line} out of range (1..{num_lines})",
            )
        return TargetCheck(
            status=STATUS_VALID,
            rel_path=norm_rel,
            symbol=symbol,
            line=line,
            defined_line=def_line,
            defined_end_line=def_end_line,
        )

    head = symbol.split(".", 1)[0] if "." in symbol else ""
    if symbol in imports or (head and head in imports and head not in definitions):
        return TargetCheck(
            status=STATUS_IMPORTED_NOT_DEFINED,
            rel_path=norm_rel,
            symbol=symbol,
            line=line,
            suggestions=top_suggestions(symbol, definitions.keys(), limit=5),
            reason=f"Symbol '{symbol}' is imported, not defined in {norm_rel}",
        )

    return TargetCheck(
        status=STATUS_HALLUCINATED_SYMBOL,
        rel_path=norm_rel,
        symbol=symbol,
        line=line,
        suggestions=top_suggestions(symbol, definitions.keys(), limit=5),
        reason=f"Symbol '{symbol}' is not defined in {norm_rel}",
    )


def _format_human_report(results: list[TargetCheck]) -> str:
    lines: list[str] = []
    for res in results:
        header = f"[{res.status}] {res.rel_path}"
        if res.symbol:
            header += f"::{res.symbol}"
        if res.line is not None:
            header += f":{res.line}"
        lines.append(header)
        if res.reason:
            lines.append(f"  Reason: {res.reason}")
        if res.suggestions:
            lines.append(f"  Suggestions: {', '.join(res.suggestions)}")
    return "\n".join(lines)


def _format_summary_report(results: list[TargetCheck]) -> str:
    total = len(results)
    valid_count = sum(1 for r in results if r.ok)
    invalid = [r for r in results if not r.ok]
    invalid_count = len(invalid)
    lines = [
        "Symbol Guard Summary",
        f"Checked: {total} (VALID={valid_count}, INVALID={invalid_count})",
    ]
    if invalid:
        by_status: dict[str, int] = {}
        by_path: dict[str, int] = {}
        for r in invalid:
            by_status[r.status] = by_status.get(r.status, 0) + 1
            by_path[r.rel_path] = by_path.get(r.rel_path, 0) + 1
        lines.append("Categories:")
        for status_name in sorted(by_status):
            lines.append(f"  {status_name}: {by_status[status_name]}")
        lines.append(f"Affected files ({len(by_path)}):")
        for path in sorted(by_path):
            lines.append(f"  {path}: {by_path[path]}")
    else:
        lines.append("Categories: none")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate file path, symbol definition, and line targets against a repository."
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory (default: '.').",
    )
    parser.add_argument(
        "--path",
        action="append",
        required=True,
        help="Relative file path(s) to validate inside repo root.",
    )
    parser.add_argument(
        "--symbol",
        default=None,
        help="Optional symbol name to validate in each target file.",
    )
    parser.add_argument(
        "--line",
        type=int,
        default=None,
        help="Optional 1-based line number to validate.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full check results as JSON.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit a compact summary with counts per status category, skipping valid files.",
    )
    args = parser.parse_args(argv)

    results = [
        validate_target(args.repo_root, p, symbol=args.symbol, line=args.line)
        for p in args.path
    ]
    if args.json:
        print(json.dumps([asdict(r) for r in results], indent=2))
    elif args.summary:
        print(_format_summary_report(results))
    else:
        print(_format_human_report(results))

    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
