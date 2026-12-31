"""Polyglot and Python AST/export drift validation for merge_train."""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from typing import Any

from ._common import (
    _EXCLUDED_WALK_DIRS,
    _MAX_REF_LIST,
    _facade_attr,
    _norm_rel,
)
from .ast_surface import (
    _build_repo_reference_index,
    _compare_signatures,
    _module_name_candidates,
    _other_refs,
    extract_module_surface,
)
from .git_exec import (
    _get_changed_files_status,
    _read_git_blob,
)

_POLYGLOT_EXT_TO_FAMILY: dict[str, str] = {
    ".ts": "js_ts",
    ".tsx": "js_ts",
    ".js": "js_ts",
    ".jsx": "js_ts",
    ".mjs": "js_ts",
    ".cjs": "js_ts",
    ".rs": "rust",
    ".go": "go",
}
_JS_COMMENT_OR_STRING_RE = re.compile(
    r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`)'
    r"|//[^\n]*"
    r"|/\*[\s\S]*?\*/"
)
_GO_COMMENT_OR_STRING_RE = re.compile(
    r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`[^`]*`)'
    r"|//[^\n]*"
    r"|/\*[\s\S]*?\*/"
)
_JS_ID = r"[$A-Za-z_][$A-Za-z0-9_]*"
_JS_EXPORT_FUNC_RE = re.compile(
    rf"(?<![$A-Za-z0-9_])export\s+(?:default\s+)?(?:async\s+)?function\s+({_JS_ID})"
)
_JS_EXPORT_CLASS_RE = re.compile(
    rf"(?<![$A-Za-z0-9_])export\s+(?:default\s+)?(?:abstract\s+)?class\s+({_JS_ID})"
)
_JS_EXPORT_DECL_RE = re.compile(
    rf"(?<![$A-Za-z0-9_])export\s+(?:default\s+)?(?:const|let|var|interface|type|enum)\s+({_JS_ID})"
)
_JS_EXPORT_BRACE_RE = re.compile(
    r"(?<![$A-Za-z0-9_])export(?:\s+type)?\s*\{([^}]*)\}", re.DOTALL
)
_JS_EXPORT_DEFAULT_RE = re.compile(
    r"(?<![$A-Za-z0-9_])export\s+default(?![$A-Za-z0-9_])"
)
_JS_DEFAULT_IMPORT_RE = re.compile(
    r"(?<![$A-Za-z0-9_])(?:"
    + r"import\s+(?:type\s+)?" + _JS_ID + r"\s*(?:,\s*(?:\{[^}]*\}|\*\s+as\s+" + _JS_ID + r"))?"
    + r"|(?:import|export)(?:\s+type)?\s*\{[^}]*(?<![$A-Za-z0-9_])default(?:\s+as\s+" + _JS_ID + r")?(?![$A-Za-z0-9_])[^}]*\}"
    + r")\s*from\s*['\"]([^'\"]+)['\"]",
    re.DOTALL,
)
_JS_IDENT_RE = re.compile(rf"^{_JS_ID}$")
_RUST_PUB_EXPORT_RE = re.compile(
    r"\bpub\s+(?:async\s+|unsafe\s+|const\s+)*(?:fn|struct|enum|trait|type)\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_GO_EXPORT_FUNC_RE = re.compile(
    r"^func\s+(?:\([^)]*\)\s*)?([A-Z][A-Za-z0-9_]*)\s*(?:\[|\()", re.MULTILINE
)
_GO_EXPORT_TYPE_RE = re.compile(r"^type\s+([A-Z][A-Za-z0-9_]*)\b", re.MULTILINE)


def _polyglot_family(rel_path: str) -> str | None:
    _, ext = os.path.splitext(rel_path)
    return _POLYGLOT_EXT_TO_FAMILY.get(ext.lower())


def _strip_c_style_comments(src: str, family: str) -> str:
    """Strip // and /* */ comments while preserving string literals and newlines."""
    pattern = _GO_COMMENT_OR_STRING_RE if family == "go" else _JS_COMMENT_OR_STRING_RE

    def _repl(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            return match.group(1)
        return re.sub(r"[^\n]", " ", match.group(0))

    return pattern.sub(_repl, src)


def _strip_comments_and_strings(src: str, family: str) -> str:
    """Strip // and /* */ comments and mask string literals while preserving newlines."""
    pattern = _GO_COMMENT_OR_STRING_RE if family == "go" else _JS_COMMENT_OR_STRING_RE

    def _repl(match: re.Match[str]) -> str:
        return re.sub(r"[^\n]", " ", match.group(0))

    return pattern.sub(_repl, src)


def _js_target_stems(rel_path: str) -> set[str]:
    norm_rel = _facade_attr("_norm_rel", _norm_rel)
    norm = norm_rel(rel_path)
    no_ext = os.path.splitext(norm)[0]
    parts = [p for p in no_ext.split("/") if p]
    if not parts:
        return set()
    stems = {parts[-1]}
    if parts[-1] == "index" and len(parts) >= 2:
        stems.add(parts[-2])
    return stems


def _js_has_default_import(ref_src: str, target_rel: str, ref_rel: str) -> bool:
    norm_rel = _facade_attr("_norm_rel", _norm_rel)
    stems = _js_target_stems(target_rel)
    target_norm = norm_rel(target_rel)
    target_dir = os.path.dirname(target_norm)
    ref_dir = os.path.dirname(norm_rel(ref_rel))
    target_is_index = os.path.basename(target_norm).rsplit(".", 1)[0] == "index"
    for match in _JS_DEFAULT_IMPORT_RE.finditer(ref_src):
        spec = match.group(1).strip().replace("\\", "/")
        if target_is_index and spec in (".", "./") and ref_dir == target_dir:
            return True
        spec_no_ext = re.sub(r"\.(?:[cm]?[jt]sx?)$", "", spec.rstrip("/"))
        spec_stem = spec_no_ext.rsplit("/", 1)[-1]
        if spec_stem in stems:
            return True
    return False


def _extract_polyglot_exports(src: str, family: str) -> set[str]:
    """Extract exported symbol names from JS/TS, Rust, or Go source using stdlib regex."""
    exports: set[str] = set()
    if family == "js_ts":
        cleaned = _strip_comments_and_strings(src, family)
        for rx in (_JS_EXPORT_FUNC_RE, _JS_EXPORT_CLASS_RE, _JS_EXPORT_DECL_RE):
            exports.update(rx.findall(cleaned))
        if _JS_EXPORT_DEFAULT_RE.search(cleaned):
            exports.add("default")
        for block in _JS_EXPORT_BRACE_RE.findall(cleaned):
            for raw_item in block.split(","):
                item = re.sub(r"^type\s+", "", raw_item.strip()).strip()
                if not item:
                    continue
                parts = re.split(r"\s+as\s+", item, maxsplit=1)
                name = parts[-1].strip()
                if _JS_IDENT_RE.match(name):
                    exports.add(name)
    elif family == "rust":
        cleaned = _strip_c_style_comments(src, family)
        exports.update(_RUST_PUB_EXPORT_RE.findall(cleaned))
    elif family == "go":
        cleaned = _strip_c_style_comments(src, family)
        exports.update(_GO_EXPORT_FUNC_RE.findall(cleaned))
        exports.update(_GO_EXPORT_TYPE_RE.findall(cleaned))
    return exports


def _collect_family_sources(
    repo_dir: Path,
    family: str,
    *,
    errors: list[dict[str, Any]] | None = None,
) -> dict[str, str]:
    """Read and comment-strip all non-excluded files belonging to a language family."""
    excluded_dirs = _facade_attr("_EXCLUDED_WALK_DIRS", _EXCLUDED_WALK_DIRS)
    norm_rel = _facade_attr("_norm_rel", _norm_rel)
    sources: dict[str, str] = {}
    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = sorted(d for d in dirs if d not in excluded_dirs)
        for fname in sorted(files):
            if _polyglot_family(fname) != family:
                continue
            fpath = Path(root) / fname
            rel = norm_rel(str(fpath.relative_to(repo_dir)))
            try:
                raw = fpath.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                if errors is not None:
                    errors.append({
                        "file": rel,
                        "symbol": "<module>",
                        "kind": "decode_error" if isinstance(exc, UnicodeDecodeError) else "read_error",
                        "detail": f"{type(exc).__name__}: {exc}",
                        "references": [],
                    })
                continue
            sources[rel] = _strip_c_style_comments(raw, family)
    return sources


def validate_ast_drift(wt_path: Path, base_sha: str) -> list[dict[str, Any]]:
    """Compare Python and polyglot files modified/deleted between base_sha and HEAD for breaking drift."""
    get_changed_files_status = _facade_attr("_get_changed_files_status", _get_changed_files_status)
    read_git_blob = _facade_attr("_read_git_blob", _read_git_blob)
    extract_surface = _facade_attr("extract_module_surface", extract_module_surface)
    compare_sigs = _facade_attr("_compare_signatures", _compare_signatures)
    mod_name_candidates = _facade_attr("_module_name_candidates", _module_name_candidates)
    build_ref_index = _facade_attr("_build_repo_reference_index", _build_repo_reference_index)
    other_refs_fn = _facade_attr("_other_refs", _other_refs)
    max_ref_list = _facade_attr("_MAX_REF_LIST", _MAX_REF_LIST)

    changed = sorted(get_changed_files_status(wt_path, base_sha), key=lambda item: (item[1], item[0]))
    py_changed = [(st, rel) for st, rel in changed if rel.endswith(".py") and st in ("M", "D", "A")]
    poly_changed = [
        (st, rel, fam)
        for st, rel in changed
        if st in ("M", "D") and (fam := _polyglot_family(rel)) is not None
    ]
    if not py_changed and not poly_changed:
        return []

    findings: list[dict[str, Any]] = []
    symbol_refs: dict[str, set[str]] = {}
    module_refs: dict[str, set[str]] = {}
    if py_changed:
        symbol_refs, module_refs = build_ref_index(wt_path)

    for status, rel in py_changed:
        if status == "A":
            new_path = wt_path / rel
            if new_path.is_file():
                try:
                    new_src = new_path.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError) as exc:
                    findings.append({
                        "file": rel,
                        "symbol": "<module>",
                        "kind": "decode_error" if isinstance(exc, UnicodeDecodeError) else "read_error",
                        "detail": f"{type(exc).__name__}: {exc}",
                        "references": [],
                    })
                    continue
                try:
                    ast.parse(new_src, filename=rel)
                except SyntaxError as exc:
                    findings.append({
                        "file": rel,
                        "symbol": "<module>",
                        "kind": "syntax_error",
                        "detail": f"SyntaxError at line {exc.lineno}: {exc.msg}",
                        "references": [],
                    })
            continue

        base_src = read_git_blob(wt_path, base_sha, rel)
        if base_src is None:
            continue
        try:
            base_surface = extract_surface(base_src)
        except SyntaxError as exc:
            findings.append({
                "file": rel,
                "symbol": "<module>",
                "kind": "base_syntax_error",
                "detail": f"SyntaxError at line {exc.lineno}: {exc.msg}",
                "references": [],
            })
            continue

        if status == "D":
            mod_refs: set[str] = set()
            for cand in mod_name_candidates(rel):
                mod_refs.update(r for r in module_refs.get(cand, set()) if r != rel)
            if mod_refs:
                findings.append({
                    "file": rel,
                    "symbol": rel,
                    "kind": "removed_module",
                    "detail": f"module '{rel}' was deleted while still imported by {', '.join(sorted(mod_refs)[:max_ref_list])}",
                    "references": sorted(mod_refs)[:max_ref_list],
                })
            for fn_name in sorted(base_surface.functions):
                refs = other_refs_fn(symbol_refs, fn_name, rel)
                if refs:
                    findings.append({
                        "file": rel,
                        "symbol": fn_name,
                        "kind": "removed_symbol",
                        "detail": f"public function '{fn_name}' removed with deleted module; still referenced in {', '.join(refs)}",
                        "references": refs,
                    })
            for cls_name in sorted(base_surface.classes):
                refs = other_refs_fn(symbol_refs, cls_name, rel)
                if refs:
                    findings.append({
                        "file": rel,
                        "symbol": cls_name,
                        "kind": "removed_symbol",
                        "detail": f"public class '{cls_name}' removed with deleted module; still referenced in {', '.join(refs)}",
                        "references": refs,
                    })
            continue

        # Status == "M"
        new_path = wt_path / rel
        if not new_path.is_file():
            continue
        try:
            new_src = new_path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError) as exc:
            findings.append({
                "file": rel,
                "symbol": "<module>",
                "kind": "decode_error" if isinstance(exc, UnicodeDecodeError) else "read_error",
                "detail": f"{type(exc).__name__}: {exc}",
                "references": [],
            })
            continue
        try:
            new_surface = extract_surface(new_src)
        except SyntaxError as exc:
            findings.append({
                "file": rel,
                "symbol": "<module>",
                "kind": "syntax_error",
                "detail": f"SyntaxError at line {exc.lineno}: {exc.msg}",
                "references": [],
            })
            continue

        # 1. Public top-level functions: removals & signature drift.
        for fn_name, old_sig in sorted(base_surface.functions.items()):
            if fn_name not in new_surface.functions:
                refs = other_refs_fn(symbol_refs, fn_name, rel)
                if refs:
                    findings.append({
                        "file": rel,
                        "symbol": fn_name,
                        "kind": "removed_symbol",
                        "detail": f"public function '{fn_name}' was removed/renamed; still referenced in {', '.join(refs)}",
                        "references": refs,
                    })
            else:
                new_sig = new_surface.functions[fn_name]
                reasons = compare_sigs(old_sig, new_sig)
                if reasons:
                    refs = other_refs_fn(symbol_refs, fn_name, rel)
                    findings.append({
                        "file": rel,
                        "symbol": fn_name,
                        "kind": "signature_changed",
                        "detail": f"{'; '.join(reasons)} (base: {old_sig.format_compact()}, head: {new_sig.format_compact()})",
                        "references": refs,
                    })

        # 2. Public classes & methods: removals & signature drift.
        for cls_name, old_cls in sorted(base_surface.classes.items()):
            if cls_name not in new_surface.classes:
                refs = other_refs_fn(symbol_refs, cls_name, rel)
                if refs:
                    findings.append({
                        "file": rel,
                        "symbol": cls_name,
                        "kind": "removed_symbol",
                        "detail": f"public class '{cls_name}' was removed/renamed; still referenced in {', '.join(refs)}",
                        "references": refs,
                    })
                continue
            new_cls = new_surface.classes[cls_name]
            for m_name, old_sig in sorted(old_cls.methods.items()):
                qual = f"{cls_name}.{m_name}"
                if m_name not in new_cls.methods:
                    refs = other_refs_fn(symbol_refs, m_name, rel)
                    if refs:
                        findings.append({
                            "file": rel,
                            "symbol": qual,
                            "kind": "removed_method",
                            "detail": f"public method '{qual}' was removed/renamed; still referenced in {', '.join(refs)}",
                            "references": refs,
                        })
                else:
                    new_sig = new_cls.methods[m_name]
                    reasons = compare_sigs(old_sig, new_sig)
                    if reasons:
                        lookup = cls_name if m_name == "__init__" else m_name
                        refs = other_refs_fn(symbol_refs, lookup, rel)
                        findings.append({
                            "file": rel,
                            "symbol": qual,
                            "kind": "signature_changed",
                            "detail": f"{'; '.join(reasons)} (base: {old_sig.format_compact()}, head: {new_sig.format_compact()})",
                            "references": refs,
                        })

        # 3. Argparse CLI subcommands & flags.
        for subcmd in sorted(base_surface.cli.subcommands - new_surface.cli.subcommands):
            findings.append({
                "file": rel,
                "symbol": subcmd,
                "kind": "removed_cli_subcommand",
                "detail": f"argparse subcommand '{subcmd}' was removed or renamed",
                "references": [],
            })
        for flag in sorted(base_surface.cli.flags - new_surface.cli.flags):
            findings.append({
                "file": rel,
                "symbol": flag,
                "kind": "removed_cli_flag",
                "detail": f"argparse flag '{flag}' was removed or renamed",
                "references": [],
            })

    family_sources: dict[str, dict[str, str]] = {}
    for status, rel, family in poly_changed:
        base_src = read_git_blob(wt_path, base_sha, rel)
        if base_src is None:
            continue
        base_exports = _extract_polyglot_exports(base_src, family)
        if status == "D":
            new_exports: set[str] = set()
        else:
            new_path = wt_path / rel
            if not new_path.is_file():
                continue
            try:
                new_src = new_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                findings.append({
                    "file": rel,
                    "symbol": "<module>",
                    "kind": "decode_error" if isinstance(exc, UnicodeDecodeError) else "read_error",
                    "detail": f"{type(exc).__name__}: {exc}",
                    "references": [],
                })
                continue
            new_exports = _extract_polyglot_exports(new_src, family)
        removed = sorted(base_exports - new_exports)
        if not removed:
            continue
        if family not in family_sources:
            family_sources[family] = _collect_family_sources(wt_path, family, errors=findings)
        sources = family_sources[family]
        for sym in removed:
            if family == "js_ts" and sym == "default":
                other_files = [
                    ref_rel
                    for ref_rel, ref_src in sources.items()
                    if ref_rel != rel and _js_has_default_import(ref_src, rel, ref_rel)
                ]
            elif family == "js_ts":
                sym_re = re.compile(rf"(?<![$A-Za-z0-9_]){re.escape(sym)}(?![$A-Za-z0-9_])")
                other_files = [
                    ref_rel
                    for ref_rel, ref_src in sources.items()
                    if ref_rel != rel and sym_re.search(ref_src)
                ]
            else:
                sym_re = re.compile(rf"\b{re.escape(sym)}\b")
                other_files = [
                    ref_rel
                    for ref_rel, ref_src in sources.items()
                    if ref_rel != rel and sym_re.search(ref_src)
                ]
            if other_files:
                refs = sorted(other_files)[:max_ref_list]
                findings.append({
                    "file": rel,
                    "symbol": sym,
                    "kind": "removed_symbol",
                    "detail": f"exported symbol '{sym}' removed; still referenced in {', '.join(refs)}",
                    "references": refs,
                })

    findings.sort(
        key=lambda f: (
            f.get("file", ""),
            f.get("kind", ""),
            f.get("symbol", ""),
            f.get("detail", ""),
        )
    )
    return findings
