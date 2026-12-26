"""TypeScript/JavaScript cone verification for Phase-4 semantic gate."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Sequence

from ._shared import (
    _TS_ARROW_DECL_RE,
    _TS_CLASS_DECL_RE,
    _TS_EXPORT_NAMED_RE,
    _TS_FUNC_DECL_RE,
    _TS_IMPORT_FROM_RE,
    _TS_TYPE_DECL_RE,
    _TS_VAR_DECL_RE,
    SemanticViolation,
    _TsFuncSig,
)
from .cone_discovery import _resolve_ts_specifier
from .syntax_scanners import (
    _check_conflict_markers,
    _find_matching_delim,
    _scan_balanced_delimiters,
    _split_top_level_commas,
    _strip_comments_and_strings,
)


def _parse_ts_func_sig(name: str, params_raw: str, rel_path: str, line: int) -> _TsFuncSig:
    params = _split_top_level_commas(params_raw)
    min_args = 0
    has_rest = False
    destructured: dict[int, frozenset[str]] = {}
    for idx, p in enumerate(params):
        p_strip = p.strip()
        if p_strip.startswith("..."):
            has_rest = True
            continue
        if p_strip.startswith("{"):
            # Extract destructured keys before matching '}'
            end_brace = p_strip.find("}")
            if end_brace > 0:
                inner = p_strip[1:end_brace]
                keys: set[str] = set()
                has_obj_rest = False
                for item in _split_top_level_commas(inner):
                    item_s = item.strip()
                    if item_s.startswith("..."):
                        has_obj_rest = True
                        continue
                    key_tok = re.split(r"[:=\s]", item_s, maxsplit=1)[0].strip()
                    if key_tok and re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", key_tok):
                        keys.add(key_tok)
                if keys and not has_obj_rest:
                    destructured[idx] = frozenset(keys)
        # Optional if has '?' before ':' or has '=' default
        head = p_strip.split(":", 1)[0]
        is_optional = ("=" in p_strip) or head.rstrip().endswith("?")
        if not is_optional:
            min_args += 1
    max_args = None if has_rest else len(params)
    return _TsFuncSig(
        name=name,
        file_path=rel_path,
        line=line,
        min_args=min_args,
        max_args=max_args,
        destructured_obj_keys=destructured,
    )


def _extract_ts_file_info(rel_path: str, source: str) -> tuple[set[str], dict[str, _TsFuncSig], list[SemanticViolation]]:
    exports: set[str] = set()
    sigs: dict[str, _TsFuncSig] = {}
    violations: list[SemanticViolation] = []
    seen_decls: dict[str, int] = {}

    for lineno, line in enumerate(source.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("//") or stripped.startswith("*"):
            continue
        # Only inspect top-level (no leading indentation)
        if line[0].isspace():
            continue

        m_fn = _TS_FUNC_DECL_RE.match(line)
        if m_fn:
            fname = m_fn.group(1)
            params_raw = m_fn.group(2)
            # Ignore ambient overload signatures ending with ';'
            if not stripped.endswith(";"):
                if fname in seen_decls:
                    violations.append(
                        SemanticViolation(
                            stage="symbol_binding",
                            severity="ERROR",
                            file_path=rel_path,
                            symbol=fname,
                            message=f"Duplicate top-level TS/JS function '{fname}' (first at line {seen_decls[fname]})",
                            line=lineno,
                        )
                    )
                seen_decls[fname] = lineno
                sigs[fname] = _parse_ts_func_sig(fname, params_raw, rel_path, lineno)
            if line.startswith("export"):
                exports.add(fname)
            continue

        m_cls = _TS_CLASS_DECL_RE.match(line)
        if m_cls:
            cname = m_cls.group(1)
            if cname in seen_decls:
                violations.append(
                    SemanticViolation(
                        stage="symbol_binding",
                        severity="ERROR",
                        file_path=rel_path,
                        symbol=cname,
                        message=f"Duplicate top-level TS/JS class '{cname}' (first at line {seen_decls[cname]})",
                        line=lineno,
                    )
                )
            seen_decls[cname] = lineno
            if line.startswith("export"):
                exports.add(cname)
            continue

        m_var = _TS_VAR_DECL_RE.match(line)
        if m_var:
            vname = m_var.group(1)
            if vname in seen_decls:
                violations.append(
                    SemanticViolation(
                        stage="symbol_binding",
                        severity="ERROR",
                        file_path=rel_path,
                        symbol=vname,
                        message=f"Duplicate top-level TS/JS binding '{vname}' (first at line {seen_decls[vname]})",
                        line=lineno,
                    )
                )
            seen_decls[vname] = lineno
            m_arrow = _TS_ARROW_DECL_RE.match(line)
            if m_arrow:
                sigs[vname] = _parse_ts_func_sig(vname, m_arrow.group(2), rel_path, lineno)
            if line.startswith("export"):
                exports.add(vname)
            continue

        m_type = _TS_TYPE_DECL_RE.match(line)
        if m_type:
            tname = m_type.group(1)
            if tname in seen_decls:
                violations.append(
                    SemanticViolation(
                        stage="symbol_binding",
                        severity="ERROR",
                        file_path=rel_path,
                        symbol=tname,
                        message=f"Duplicate top-level TS/JS type/interface/enum '{tname}' (first at line {seen_decls[tname]})",
                        line=lineno,
                    )
                )
            seen_decls[tname] = lineno
            if line.startswith("export"):
                exports.add(tname)
            continue

        m_named = _TS_EXPORT_NAMED_RE.match(line)
        if m_named:
            for item in m_named.group(1).split(","):
                item_s = item.strip()
                if not item_s:
                    continue
                if " as " in item_s:
                    exports.add(item_s.split(" as ", 1)[1].strip())
                else:
                    exports.add(item_s)

    return exports, sigs, violations


def _extract_obj_literal_keys(arg_text: str) -> set[str] | None:
    s = arg_text.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return None
    inner = s[1:-1].strip()
    if not inner:
        return set()
    keys: set[str] = set()
    for part in _split_top_level_commas(inner):
        p = part.strip()
        if p.startswith("..."):
            return None  # spread present, cannot statically reject keys
        key = re.split(r"[:\s]", p, maxsplit=1)[0].strip().strip("'\"")
        if key and re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", key):
            keys.add(key)
    return keys


def _verify_ts_cone(
    repo_root: Path,
    ts_cone_files: Sequence[str],
    all_file_set: set[str],
) -> tuple[list[SemanticViolation], list[SemanticViolation]]:
    stage1: list[SemanticViolation] = []
    stage2: list[SemanticViolation] = []

    exports_by_file: dict[str, set[str]] = {}
    sigs_by_file: dict[str, dict[str, _TsFuncSig]] = {}
    sources: dict[str, str] = {}

    files_to_scan: set[str] = set(ts_cone_files)
    queue: list[str] = list(ts_cone_files)
    seen: set[str] = set()

    while queue:
        rel = queue.pop(0)
        if rel in seen:
            continue
        seen.add(rel)
        full = repo_root / rel
        if not full.is_file():
            continue
        src = full.read_text(encoding="utf-8", errors="replace")
        sources[rel] = src
        if rel in files_to_scan:
            cm_viols = _check_conflict_markers(rel, src)
            if cm_viols:
                stage1.extend(cm_viols)
                continue
            delim_viols = _scan_balanced_delimiters(rel, src, lang="typescript")
            if delim_viols:
                stage1.extend(delim_viols)
                continue
        exports, sigs, decl_viols = _extract_ts_file_info(rel, src)
        exports_by_file[rel] = exports
        sigs_by_file[rel] = sigs
        if rel in files_to_scan:
            stage1.extend(decl_viols)
            for m in _TS_IMPORT_FROM_RE.finditer(src):
                tgt = _resolve_ts_specifier(rel, m.group(2), all_file_set)
                if tgt and tgt not in seen:
                    queue.append(tgt)

    for rel in ts_cone_files:
        src = sources.get(rel)
        if src is None:
            continue
        stripped_src = _strip_comments_and_strings(src, lang="typescript")
        bindings: dict[str, _TsFuncSig] = dict(sigs_by_file.get(rel, {}))
        ns_bindings: dict[str, str] = {}  # namespace alias -> target file

        for m in _TS_IMPORT_FROM_RE.finditer(src):
            clause = m.group(1).strip()
            spec = m.group(2).strip()
            tgt = _resolve_ts_specifier(rel, spec, all_file_set)
            if not tgt or tgt not in exports_by_file:
                continue
            lineno = src[: m.start()].count("\n") + 1
            ns_m = re.match(r"^\*\s+as\s+([A-Za-z_$][A-Za-z0-9_$]*)$", clause)
            if ns_m:
                ns_bindings[ns_m.group(1)] = tgt
                continue
            brace_m = re.search(r"\{([^}]+)\}", clause)
            if brace_m:
                for item in brace_m.group(1).split(","):
                    item_s = item.strip()
                    if not item_s:
                        continue
                    item_s = re.sub(r"^type\s+", "", item_s)
                    if " as " in item_s:
                        orig, alias = [p.strip() for p in item_s.split(" as ", 1)]
                    else:
                        orig = alias = item_s
                    if orig not in exports_by_file[tgt]:
                        stage2.append(
                            SemanticViolation(
                                stage="cross_file_imports",
                                severity="ERROR",
                                file_path=rel,
                                symbol=orig,
                                message=f"Broken TS/JS import: '{orig}' is not exported by '{tgt}'",
                                line=lineno,
                            )
                        )
                    elif orig in sigs_by_file.get(tgt, {}):
                        bindings[alias] = sigs_by_file[tgt][orig]

        def _check_ts_call_args(sig: _TsFuncSig, m_end: int, lineno: int) -> None:
            arg_start = m_end
            close_pos = _find_matching_delim(stripped_src, arg_start - 1, "(", ")")
            if close_pos == -1:
                return
            args_str = src[arg_start:close_pos]
            args = _split_top_level_commas(args_str)
            has_spread = any(a.strip().startswith("...") for a in args)
            if not has_spread:
                if len(args) < sig.min_args:
                    stage1.append(
                        SemanticViolation(
                            stage="signature_contract",
                            severity="ERROR",
                            file_path=rel,
                            symbol=sig.name,
                            message=(
                                f"TS/JS call to '{sig.name}' passes {len(args)} arg(s), "
                                f"expected at least {sig.min_args}"
                            ),
                            line=lineno,
                        )
                    )
                elif sig.max_args is not None and len(args) > sig.max_args:
                    stage1.append(
                        SemanticViolation(
                            stage="signature_contract",
                            severity="ERROR",
                            file_path=rel,
                            symbol=sig.name,
                            message=(
                                f"TS/JS call to '{sig.name}' passes {len(args)} arg(s), "
                                f"expected at most {sig.max_args}"
                            ),
                            line=lineno,
                        )
                    )
            for idx, allowed_keys in sig.destructured_obj_keys.items():
                if idx < len(args):
                    passed_keys = _extract_obj_literal_keys(args[idx])
                    if passed_keys is not None:
                        unknown = sorted(passed_keys - allowed_keys)
                        if unknown:
                            stage1.append(
                                SemanticViolation(
                                    stage="signature_contract",
                                    severity="ERROR",
                                    file_path=rel,
                                    symbol=sig.name,
                                    message=(
                                        f"TS/JS call to '{sig.name}' passes unknown option key(s) "
                                        f"{unknown}; expected subset of {sorted(allowed_keys)}"
                                    ),
                                    line=lineno,
                                )
                            )

        # Check namespace-qualified calls: api.foo(...)
        for ns_alias, tgt in ns_bindings.items():
            ns_call_re = re.compile(rf"\b{re.escape(ns_alias)}\s*\.\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*\(")
            for m in ns_call_re.finditer(stripped_src):
                member = m.group(1)
                lineno = stripped_src[: m.start()].count("\n") + 1
                if member not in exports_by_file.get(tgt, set()):
                    stage1.append(
                        SemanticViolation(
                            stage="deleted_callee",
                            severity="ERROR",
                            file_path=rel,
                            symbol=member,
                            message=(
                                f"TS/JS call to deleted/missing member '{ns_alias}.{member}' "
                                f"(not exported by '{tgt}')"
                            ),
                            line=lineno,
                        )
                    )
                elif member in sigs_by_file.get(tgt, {}):
                    _check_ts_call_args(sigs_by_file[tgt][member], m.end(), lineno)

        # Check direct call sites for bound functions (ignoring comments/strings)
        for local_name, sig in bindings.items():
            call_re = re.compile(rf"(?<!function\s)(?<!\.)\b{re.escape(local_name)}\s*\(")
            for m in call_re.finditer(stripped_src):
                lineno = stripped_src[: m.start()].count("\n") + 1
                # Skip declaration line itself
                if rel == sig.file_path and lineno == sig.line:
                    continue
                _check_ts_call_args(sig, m.end(), lineno)

    return stage1, stage2


__all__ = [
    "_extract_obj_literal_keys",
    "_extract_ts_file_info",
    "_parse_ts_func_sig",
    "_verify_ts_cone",
]
