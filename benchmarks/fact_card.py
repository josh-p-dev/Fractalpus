"""Self-contained AST fact-card extractor and prose grounding checker.

Pure Python stdlib implementation with symlink-loop-safe path validation.
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter
from dataclasses import asdict, dataclass
import hashlib
import importlib.util as _importlib_util
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, List, Set, Union

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path` or adding non-stdlib imports."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    loader_path = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
    spec = _importlib_util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
    mod = _importlib_util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


_load_sibling_module = _load_sibling_loader().load_sibling_module
_se_mod = _load_sibling_module(
    "summary_emitter", base_dir=Path(__file__).resolve().parent.parent / "scripts"
)
_emitter_format_summary = _se_mod.format_summary

_MAX_SYMLINK_HOPS = 16

_ROLE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "threshold",
        ("threshold", "cutoff", "epsilon", "margin", "min_score", "confidence_min", "gate"),
    ),
    (
        "limit",
        ("limit", "max_", "min_", "cap", "budget", "timeout", "retries", "depth", "quota", "ttl"),
    ),
    (
        "config",
        ("config", "cfg", "setting", "option", "default", "env", "flag", "param", "schema"),
    ),
    (
        "model",
        ("model", "llm", "tier", "embed", "token", "prompt", "weight", "bm25", "rank", "score"),
    ),
)

_ACTIVE_VERB_RE = re.compile(
    r"\b("
    r"defines|define|"
    r"implements|implement|"
    r"owns|own|"
    r"provides|provide|"
    r"declares|declare|"
    r"contains|contain|"
    r"exposes|expose|"
    r"exports|export|"
    r"introduces|introduce"
    r")\b",
    re.IGNORECASE,
)

_CLAUSE_STOP_RE = re.compile(
    r"(?:\.(?=\s|$))|"
    r"[;!?\n]|"
    r"\b(?:while|but|whereas|however|although|though)\b|"
    r"\band\s+(?:imports?|calls?|uses?|reuses?|delegates?|invokes?|references?|wraps?|consumes?|depends?|reads?|loads?)\b|"
    r"\b(?:"
    r"wrappers?\s+around|"
    r"adapter\s+for|"
    r"facade\s+over|"
    r"around|"
    r"based\s+on|"
    r"built\s+on(?:\s+top\s+of)?|"
    r"delegating\s+to|"
    r"delegates?\s+to|"
    r"uses?|using|"
    r"calls?|calling|"
    r"wraps?|wrapping|"
    r"returns?|returning|"
    r"accepts?|"
    r"takes?|"
    r"consumes?|"
    r"depends?\s+on|"
    r"reuses?|"
    r"invokes?|"
    r"references?|"
    r"imports?|"
    r"subclass(?:es)?\s+of"
    r")\b",
    re.IGNORECASE,
)

_LIST_LINE_RE = re.compile(r"^(?:\s*(?:[-*+]|\d+[.)])\s+|\s+\S+)")

_LOOKBACK_BOUNDARY_RE = re.compile(
    r"[.;!?\n]|,?\s*\b(?:but|while|whereas|however|instead|rather|although|though)\b",
    re.IGNORECASE,
)

_NEGATION_RE = re.compile(
    r"\b(?:does\s+not|doesn't|do\s+not|don't|did\s+not|didn't|"
    r"will\s+not|won't|cannot|can't|never|neither|nor|not|without)\b",
    re.IGNORECASE,
)

_PASSIVE_CLAIM_RE = re.compile(
    r"(?<![A-Za-z0-9_.])`?([A-Za-z_][A-Za-z0-9_]*)`?\s+"
    r"(is|are)\s+"
    r"(?P<neg>(?:not|never|n't)\s+)?"
    r"(?:(?:also|currently|directly|locally|only)\s+)?"
    r"(?:defined|implemented|declared|owned|provided|exposed|exported)\s+"
    r"(?P<prep>in|by|here)\b",
    re.IGNORECASE,
)

_LIVES_CLAIM_RE = re.compile(
    r"(?<![A-Za-z0-9_.])`?([A-Za-z_][A-Za-z0-9_]*)`?\s+"
    r"(?P<neg>(?:does\s+not|doesn't|do\s+not|don't|never|cannot|can't)\s+)?"
    r"lives?\s+in\s+this\s+(?:file|module)\b",
    re.IGNORECASE,
)


@dataclass
class SymbolFact:
    name: str
    kind: str
    line: int
    end_line: int
    signature: str
    semantic_role: str
    ast_hash: str


@dataclass
class FactCard:
    rel_path: str
    ast_sha256: str
    docstring: str
    symbol_count: int
    sparse_mode: bool
    summary_mode: str
    defined_symbols: List[SymbolFact]
    imported_symbols: List[str]


@dataclass
class GroundingResult:
    grounded: bool
    violations: List[str]
    reason: str = ""


def _canonical_ast_hash(node: ast.AST) -> str:
    dumped = ast.dump(node, annotate_fields=True, include_attributes=False)
    return hashlib.sha256(dumped.encode("utf-8")).hexdigest()


def classify_semantic_role(name: str, kind: str = "") -> str:
    """Classify a symbol name into one of 5 semantic roles."""
    _ = kind
    lowered = name.lower()
    for role, keywords in _ROLE_RULES:
        if any(keyword in lowered for keyword in keywords):
            return role
    return "internal"


def _is_junction_or_reparse_point(path: str, st: os.stat_result) -> bool:
    """Return True if path is a Windows junction or reparse point."""
    try:
        if getattr(os.path, "isjunction", lambda _p: False)(path):
            return True
    except OSError:
        pass
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(getattr(st, "st_file_attributes", 0) & reparse_flag)


def _is_within_root(root_real: str, candidate: str) -> bool:
    root_norm = os.path.normcase(os.path.normpath(root_real))
    cand_norm = os.path.normcase(os.path.normpath(candidate))
    try:
        common = os.path.commonpath([root_norm, cand_norm])
    except ValueError:
        return False
    return common == root_norm


def _resolve_safe_repo_file(repo_root: Union[Path, str], rel_path: str) -> tuple[str, str]:
    """Validate and resolve rel_path strictly inside repo_root without symlink escapes or loops."""
    if not isinstance(rel_path, str) or not rel_path or not rel_path.strip():
        raise ValueError("rel_path must be a non-empty string")
    if "\x00" in rel_path:
        raise ValueError("rel_path contains NUL byte")

    raw_posix = rel_path.replace("\\", "/")
    if os.path.isabs(rel_path) or raw_posix.startswith("/") or re.match(r"^[A-Za-z]:", raw_posix):
        raise ValueError(f"rel_path must be relative: {rel_path!r}")

    raw_parts = [part for part in raw_posix.split("/") if part not in ("", ".")]
    if not raw_parts:
        raise ValueError(f"rel_path resolves to repository root: {rel_path!r}")
    if any(part == ".." for part in raw_parts):
        raise ValueError(f"rel_path must not contain '..': {rel_path!r}")

    norm_rel = "/".join(raw_parts)

    root_str = os.fspath(repo_root)
    if not isinstance(root_str, str) or not root_str or "\x00" in root_str:
        raise ValueError("repo_root must be a valid non-empty path")
    root_real = os.path.realpath(root_str)

    current = root_real
    remaining = list(raw_parts)
    visited: Set[str] = set()
    hops = 0

    while remaining:
        part = remaining.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"path escapes repository root: {rel_path!r}")

        next_path = os.path.normpath(os.path.join(current, part))
        if not _is_within_root(root_real, next_path):
            raise ValueError(f"path escapes repository root: {rel_path!r}")

        try:
            st = os.lstat(next_path)
        except OSError as exc:
            raise ValueError(f"cannot stat path {norm_rel!r}: {exc}") from exc

        if stat.S_ISLNK(st.st_mode):
            link_key = os.path.normcase(next_path)
            if link_key in visited:
                raise ValueError(f"symlink loop detected for {norm_rel!r}")
            visited.add(link_key)
            hops += 1
            if hops > _MAX_SYMLINK_HOPS:
                raise ValueError(f"symlink hop limit ({_MAX_SYMLINK_HOPS}) exceeded for {norm_rel!r}")

            try:
                target = os.readlink(next_path)
            except OSError as exc:
                raise ValueError(f"cannot read symlink {norm_rel!r}: {exc}") from exc

            if "\x00" in target:
                raise ValueError(f"symlink target contains NUL byte for {norm_rel!r}")

            if os.path.isabs(target):
                resolved_target = os.path.normpath(target)
            else:
                resolved_target = os.path.normpath(os.path.join(current, target))

            if not _is_within_root(root_real, resolved_target):
                raise ValueError(f"symlink escapes repository root for {norm_rel!r}")

            rel_target = os.path.relpath(resolved_target, root_real)
            target_parts = [p for p in rel_target.replace("\\", "/").split("/") if p not in ("", ".")]
            if any(p == ".." for p in target_parts):
                raise ValueError(f"symlink escapes repository root for {norm_rel!r}")

            current = root_real
            remaining = target_parts + remaining
            continue
        elif _is_junction_or_reparse_point(next_path, st):
            raise ValueError(f"unsupported Windows junction or reparse point for {norm_rel!r}")

        current = next_path

    if not _is_within_root(root_real, current) or os.path.normcase(current) == os.path.normcase(root_real):
        raise ValueError(f"path escapes or equals repository root: {rel_path!r}")

    try:
        final_st = os.lstat(current)
    except OSError as exc:
        raise ValueError(f"cannot stat resolved path {norm_rel!r}: {exc}") from exc

    if _is_junction_or_reparse_point(current, final_st):
        raise ValueError(f"unsupported Windows junction or reparse point for {norm_rel!r}")

    if not stat.S_ISREG(final_st.st_mode):
        raise ValueError(f"path is not a regular file: {norm_rel!r}")

    return norm_rel, current


def _safe_unparse(node: ast.AST) -> str:
    try:
        return re.sub(r"\s+", " ", ast.unparse(node)).strip()
    except Exception:
        return "..."


def _format_func_signature(node: Union[ast.FunctionDef, ast.AsyncFunctionDef], is_async: bool) -> str:
    prefix = "async def " if is_async else "def "
    args_str = _safe_unparse(node.args)
    ret_str = f" -> {_safe_unparse(node.returns)}" if node.returns is not None else ""
    return f"{prefix}{node.name}({args_str}){ret_str}"


def _format_class_signature(node: ast.ClassDef) -> str:
    bases = [_safe_unparse(base) for base in node.bases]
    bases_str = f"({', '.join(bases)})" if bases else ""
    return f"class {node.name}{bases_str}"


def _format_assign_signature(name: str, value: ast.AST) -> str:
    return f"{name} = {_safe_unparse(value)}"


def _format_ann_assign_signature(node: ast.AnnAssign) -> str:
    target = node.target.id if isinstance(node.target, ast.Name) else _safe_unparse(node.target)
    annotation = _safe_unparse(node.annotation)
    if node.value is not None:
        return f"{target}: {annotation} = {_safe_unparse(node.value)}"
    return f"{target}: {annotation}"


def _extract_assign_names(target: ast.AST) -> List[str]:
    names: List[str] = []
    if isinstance(target, ast.Name):
        names.append(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.extend(_extract_assign_names(elt))
    return names


def _build_symbol_fact(name: str, kind: str, node: ast.AST, signature: str) -> SymbolFact:
    line = getattr(node, "lineno", 0) or 0
    end_line = getattr(node, "end_lineno", line) or line
    return SymbolFact(
        name=name,
        kind=kind,
        line=line,
        end_line=end_line,
        signature=signature,
        semantic_role=classify_semantic_role(name, kind),
        ast_hash=_canonical_ast_hash(node),
    )


def _extract_defined_symbols(tree: ast.Module) -> List[SymbolFact]:
    symbols: List[SymbolFact] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            symbols.append(
                _build_symbol_fact(
                    node.name,
                    "function",
                    node,
                    _format_func_signature(node, is_async=False),
                )
            )
        elif isinstance(node, ast.AsyncFunctionDef):
            symbols.append(
                _build_symbol_fact(
                    node.name,
                    "async_function",
                    node,
                    _format_func_signature(node, is_async=True),
                )
            )
        elif isinstance(node, ast.ClassDef):
            symbols.append(
                _build_symbol_fact(
                    node.name,
                    "class",
                    node,
                    _format_class_signature(node),
                )
            )
            for item in node.body:
                if isinstance(item, ast.FunctionDef):
                    symbols.append(
                        _build_symbol_fact(
                            f"{node.name}.{item.name}",
                            "method",
                            item,
                            _format_func_signature(item, is_async=False),
                        )
                    )
                elif isinstance(item, ast.AsyncFunctionDef):
                    symbols.append(
                        _build_symbol_fact(
                            f"{node.name}.{item.name}",
                            "async_method",
                            item,
                            _format_func_signature(item, is_async=True),
                        )
                    )
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                for name in _extract_assign_names(target):
                    symbols.append(
                        _build_symbol_fact(
                            name,
                            "constant",
                            node,
                            _format_assign_signature(name, node.value),
                        )
                    )
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            symbols.append(
                _build_symbol_fact(
                    node.target.id,
                    "constant",
                    node,
                    _format_ann_assign_signature(node),
                )
            )
    return symbols


def _extract_imported_symbols(tree: ast.Module) -> List[str]:
    imported: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local_name = alias.asname or alias.name.split(".")[0]
                if local_name:
                    imported.add(local_name)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                local_name = alias.asname or alias.name
                if local_name:
                    imported.add(local_name)
    return sorted(imported)


def extract_fact_card(repo_root: Union[Path, str], rel_path: str) -> FactCard:
    """Extract an AST-grounded FactCard for a Python file inside repo_root."""
    norm_rel, resolved_path = _resolve_safe_repo_file(repo_root, rel_path)
    with open(resolved_path, "r", encoding="utf-8") as handle:
        source = handle.read()

    tree = ast.parse(source, filename=norm_rel)
    defined_symbols = _extract_defined_symbols(tree)
    imported_symbols = _extract_imported_symbols(tree)
    symbol_count = len(defined_symbols)
    sparse_mode = symbol_count < 3
    summary_mode = "docstring_only" if sparse_mode else "full"

    return FactCard(
        rel_path=norm_rel,
        ast_sha256=_canonical_ast_hash(tree),
        docstring=ast.get_docstring(tree) or "",
        symbol_count=symbol_count,
        sparse_mode=sparse_mode,
        summary_mode=summary_mode,
        defined_symbols=defined_symbols,
        imported_symbols=imported_symbols,
    )


def _is_negated_before(prose: str, verb_start: int) -> bool:
    window_start = max(0, verb_start - 80)
    prefix = prose[window_start:verb_start]
    boundaries = list(_LOOKBACK_BOUNDARY_RE.finditer(prefix))
    if boundaries:
        prefix = prefix[boundaries[-1].end():]
    return bool(_NEGATION_RE.search(prefix))


def _is_local_passive_target(after_prep: str, rel_path: str) -> bool:
    """Return True if a passive claim's `in`/`by` target refers to this module/file."""
    stripped = after_prep.lstrip(" \t")
    if re.match(r"this\s+(?:module|file)\b", stripped, re.IGNORECASE):
        return True
    rel_norm = rel_path.replace("\\", "/")
    basename = os.path.basename(rel_norm)
    candidates = [rel_norm]
    if basename and basename != rel_norm:
        candidates.append(basename)
    for cand in candidates:
        cand_pattern = rf"^[`'\"]?{re.escape(cand)}[`'\"]?(?=$|[\s.,;:!?)])"
        if re.match(cand_pattern, stripped, re.IGNORECASE):
            return True
    return False


def check_grounding(fact_card: FactCard, prose: str) -> GroundingResult:
    """Verify prose does not claim ownership/definition of foreign imported symbols."""
    defined_names = {sym.name for sym in fact_card.defined_symbols}
    foreign_imports = set(fact_card.imported_symbols) - defined_names
    if not foreign_imports or not prose:
        return GroundingResult(grounded=True, violations=[], reason="ok")

    offenders: Set[str] = set()

    for match in _ACTIVE_VERB_RE.finditer(prose):
        if _is_negated_before(prose, match.start()):
            continue

        tail = prose[match.end():]
        stop_match = _CLAUSE_STOP_RE.search(tail)
        span = tail[:stop_match.start()] if stop_match else tail

        if not stop_match or tail[stop_match.start()] == "\n":
            line_end = tail.find("\n")
            single_line = tail[:line_end] if line_end != -1 else tail
            if single_line.rstrip(" \t").endswith(":") and line_end != -1:
                rest_lines = tail[line_end + 1:].split("\n")
                list_lines: List[str] = []
                for line in rest_lines:
                    if not line.strip() or not _LIST_LINE_RE.match(line):
                        break
                    list_lines.append(line)
                if list_lines:
                    span = span + "\n" + "\n".join(list_lines)

        for sym in foreign_imports:
            pattern = re.compile(rf"(?<![A-Za-z0-9_.]){re.escape(sym)}(?![A-Za-z0-9_])")
            if pattern.search(span):
                offenders.add(sym)

    for match in _PASSIVE_CLAIM_RE.finditer(prose):
        if match.group("neg"):
            continue
        sym = match.group(1)
        if sym not in foreign_imports:
            continue
        prep = match.group("prep").lower()
        if prep == "here" or _is_local_passive_target(prose[match.end():], fact_card.rel_path):
            offenders.add(sym)

    for match in _LIVES_CLAIM_RE.finditer(prose):
        if match.group("neg"):
            continue
        sym = match.group(1)
        if sym in foreign_imports:
            offenders.add(sym)

    if offenders:
        violations = sorted(offenders)
        return GroundingResult(
            grounded=False,
            violations=violations,
            reason=f"prose claims ownership of foreign imported symbol(s): {', '.join(violations)}",
        )

    return GroundingResult(grounded=True, violations=[], reason="ok")


def format_summary(card: FactCard) -> str:
    """Return a compact one-line summary of a FactCard."""
    if card.defined_symbols:
        role_counts = Counter(sym.semantic_role for sym in card.defined_symbols)
        roles_str = ",".join(f"{role}:{role_counts[role]}" for role in sorted(role_counts))
    else:
        roles_str = "none"
    return (
        f"{card.rel_path} | symbols={card.symbol_count} "
        f"imports={len(card.imported_symbols)} mode={card.summary_mode} "
        f"sparse={card.sparse_mode} roles={roles_str} sha={card.ast_sha256[:12]}"
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for extracting a FactCard or compact summary."""
    parser = argparse.ArgumentParser(description="Extract AST fact card for a Python file.")
    parser.add_argument("rel_path", help="Path to Python file relative to --repo-root.")
    parser.add_argument("--repo-root", default=".", help="Repository root directory.")
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact one-line summary stats instead of full JSON.",
    )
    args = parser.parse_args(argv)

    try:
        card = extract_fact_card(args.repo_root, args.rel_path)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.summary:
        bounded = _emitter_format_summary(format_summary(card))
        print(json.loads(bounded) if bounded.startswith('"') else bounded)
    else:
        print(json.dumps(asdict(card), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
