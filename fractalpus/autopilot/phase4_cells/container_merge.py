"""Recursive container and grouped import 3-way merge helpers for Phase 4."""

from __future__ import annotations

import ast
import re

from fractalpus.autopilot.phase4_cells._shared import (
    _SemanticSegment,
    _detect_lang,
)
from fractalpus.autopilot.phase4_cells.cone_discovery import (
    _extract_go_imports_from_source,
)
from fractalpus.autopilot.phase4_cells.container_split import (
    _split_brace_container,
    _split_py_class,
)
from fractalpus.autopilot.phase4_cells.segmentation import (
    _norm_body,
)
from fractalpus.autopilot.phase4_cells.syntax_scanners import (
    _scan_balanced_delimiters,
)


def _merge_member_segments_3way(
    b_segs: list[_SemanticSegment],
    o_segs: list[_SemanticSegment],
    t_segs: list[_SemanticSegment],
    *,
    label: str,
) -> tuple[bool, list[_SemanticSegment] | None, str | None]:
    def _to_map(segs: list[_SemanticSegment]) -> tuple[dict[str, _SemanticSegment], list[str]] | None:
        m: dict[str, _SemanticSegment] = {}
        order: list[str] = []
        for s in segs:
            if s.key in m:
                return None
            m[s.key] = s
            order.append(s.key)
        return m, order

    bm_t = _to_map(b_segs)
    om_t = _to_map(o_segs)
    tm_t = _to_map(t_segs)
    if bm_t is None or om_t is None or tm_t is None:
        return False, None, f"Duplicate member keys inside '{label}'"
    b_map, b_ord = bm_t
    o_map, o_ord = om_t
    t_map, t_ord = tm_t
    ordered_keys = list(dict.fromkeys((*b_ord, *o_ord, *t_ord)))
    merged: list[_SemanticSegment] = []
    for k in ordered_keys:
        bs, os_, ts = b_map.get(k), o_map.get(k), t_map.get(k)
        bv = _norm_body(bs.text) if bs else None
        ov = _norm_body(os_.text) if os_ else None
        tv = _norm_body(ts.text) if ts else None
        if ov == tv:
            chosen = os_
        elif ov == bv:
            chosen = ts
        elif tv == bv:
            chosen = os_
        else:
            return False, None, f"Overlapping conflicting edits to member '{k}' inside '{label}'"
        if chosen is not None:
            merged.append(chosen)
    return True, merged, None


def _try_recursive_container_merge(
    rel_path: str,
    key: str,
    bv: str | None,
    ov: str | None,
    tv: str | None,
) -> tuple[bool, str | None, str | None]:
    """Attempt recursive member-level 3-way merge inside a container declaration."""
    if bv is None or ov is None or tv is None:
        return False, None, f"Delete/modify conflict on container '{key}' in '{rel_path}'"
    lang = _detect_lang(rel_path)

    if lang == "python" and key.startswith("cls:"):
        b_sp = _split_py_class(bv)
        o_sp = _split_py_class(ov)
        t_sp = _split_py_class(tv)
        if b_sp is None or o_sp is None or t_sp is None:
            return False, None, f"Unable to parse class '{key}' in '{rel_path}'"
        b_hdr, b_segs, _ = b_sp
        o_hdr, o_segs, o_indent = o_sp
        t_hdr, t_segs, _ = t_sp
        if o_hdr == t_hdr:
            merged_hdr = o_hdr
        elif o_hdr == b_hdr:
            merged_hdr = t_hdr
        elif t_hdr == b_hdr:
            merged_hdr = o_hdr
        else:
            return False, None, f"Conflicting header edits on class '{key}' in '{rel_path}'"
        ok, merged_segs, err = _merge_member_segments_3way(
            b_segs, o_segs, t_segs, label=f"{rel_path}:{key}"
        )
        if not ok or merged_segs is None:
            return False, None, err
        if not merged_segs:
            result = f"{merged_hdr}\n{o_indent}pass"
        else:
            parts: list[str] = []
            for idx, seg in enumerate(merged_segs):
                if idx > 0:
                    prev = merged_segs[idx - 1]
                    if seg.kind == "decl" and seg.key.startswith("fn:") or (
                        prev.kind == "decl" and prev.key.startswith("fn:")
                    ) or prev.key == "__docstring__":
                        parts.append("")
                parts.append(seg.text)
            result = merged_hdr + "\n" + "\n".join(parts)
        try:
            ast.parse(result)
        except SyntaxError as exc:
            return False, None, f"Merged class '{key}' failed Python parse: {exc.msg}"
        return True, result, None

    if lang in ("typescript", "rust", "go"):
        b_sp = _split_brace_container(bv, lang=lang)
        o_sp = _split_brace_container(ov, lang=lang)
        t_sp = _split_brace_container(tv, lang=lang)
        if b_sp is None or o_sp is None or t_sp is None:
            return False, None, f"Overlapping conflicting edits to symbol '{key}' in '{rel_path}'"
        b_hdr, open_d, close_d, b_segs, _, mode, b_tc = b_sp
        o_hdr, o_open, o_close, o_segs, o_indent, o_mode, o_tc = o_sp
        t_hdr, t_open, t_close, t_segs, _, t_mode, t_tc = t_sp
        if (open_d, close_d, mode) != (o_open, o_close, o_mode) or (open_d, close_d, mode) != (t_open, t_close, t_mode):
            return False, None, f"Incompatible container kinds for '{key}' in '{rel_path}'"
        if o_hdr == t_hdr:
            merged_hdr = o_hdr
        elif o_hdr == b_hdr:
            merged_hdr = t_hdr
        elif t_hdr == b_hdr:
            merged_hdr = o_hdr
        else:
            return False, None, f"Conflicting header edits on container '{key}' in '{rel_path}'"
        ok, merged_segs, err = _merge_member_segments_3way(
            b_segs, o_segs, t_segs, label=f"{rel_path}:{key}"
        )
        if not ok or merged_segs is None:
            return False, None, err
        if not merged_segs:
            result = f"{merged_hdr} {open_d}{close_d}"
        elif mode == "comma":
            use_tc = o_tc or t_tc or b_tc
            rendered: list[str] = []
            for idx, seg in enumerate(merged_segs):
                lines_seg = seg.text.splitlines()
                indented = "\n".join(
                    (o_indent + ln.lstrip("\t ") if not ln.startswith(o_indent) else ln)
                    if ln.strip()
                    else ln
                    for ln in lines_seg
                )
                suffix = "," if (idx < len(merged_segs) - 1 or use_tc) else ""
                rendered.append(indented + suffix)
            result = f"{merged_hdr} {open_d}\n" + "\n".join(rendered) + f"\n{close_d}"
        else:
            rendered = []
            for idx, seg in enumerate(merged_segs):
                if idx > 0 and ("\n" in seg.text or "\n" in merged_segs[idx - 1].text):
                    rendered.append("")
                rendered.append(seg.text)
            result = f"{merged_hdr} {open_d}\n" + "\n".join(rendered) + f"\n{close_d}"
        if _scan_balanced_delimiters(rel_path, result, lang=lang):
            return False, None, f"Merged container '{key}' failed balanced delimiter check in '{rel_path}'"
        return True, result, None

    return False, None, f"Overlapping conflicting edits to symbol '{key}' in '{rel_path}'"


# ---------------------------------------------------------------------------
# Grouped Import 3-Way Set Merge (Python, TS/JS, Rust, Go)
# ---------------------------------------------------------------------------


def _set_merge_ordered(b_items: list[str], o_items: list[str], t_items: list[str]) -> list[str]:
    b_set, o_set, t_set = set(b_items), set(o_items), set(t_items)
    rem = (b_set - o_set) | (b_set - t_set)
    out: list[str] = []
    seen: set[str] = set()
    for item in (*o_items, *t_items):
        if item not in seen and item not in rem:
            seen.add(item)
            out.append(item)
    return out


def _merge_imports_3way(
    lang: str | None,
    b_imp: list[_SemanticSegment],
    o_imp: list[_SemanticSegment],
    t_imp: list[_SemanticSegment],
) -> list[str]:
    """Perform grouped 3-way set merge of imports for Python, TS/JS, Rust, or Go."""
    if lang == "python":
        def _parse_py_imps(segs: list[_SemanticSegment]) -> tuple[dict[tuple[int, str], list[str]], list[str]]:
            groups: dict[tuple[int, str], list[str]] = {}
            plain: list[str] = []
            for s in segs:
                try:
                    tree = ast.parse(s.text)
                except SyntaxError:
                    plain.append(s.text.strip())
                    continue
                if len(tree.body) == 1 and isinstance(tree.body[0], ast.ImportFrom):
                    node = tree.body[0]
                    if any(a.name == "*" for a in node.names):
                        plain.append(s.text.strip())
                        continue
                    gkey = (node.level or 0, node.module or "")
                    items = groups.setdefault(gkey, [])
                    for a in node.names:
                        spec = f"{a.name} as {a.asname}" if a.asname else a.name
                        if spec not in items:
                            items.append(spec)
                else:
                    plain.append(s.text.strip())
            return groups, plain

        bg, bp = _parse_py_imps(b_imp)
        og, op = _parse_py_imps(o_imp)
        tg, tp = _parse_py_imps(t_imp)
        merged_plain = _set_merge_ordered(bp, op, tp)
        all_gkeys: list[tuple[int, str]] = []
        for k in (*og.keys(), *tg.keys(), *bg.keys()):
            if k not in all_gkeys:
                all_gkeys.append(k)
        future_lines: list[str] = []
        from_lines: list[str] = []
        for gkey in all_gkeys:
            level, mod = gkey
            items = _set_merge_ordered(bg.get(gkey, []), og.get(gkey, []), tg.get(gkey, []))
            if not items:
                continue
            prefix = "." * level + mod
            line = f"from {prefix} import {', '.join(items)}"
            if mod == "__future__" and level == 0:
                future_lines.append(line)
            else:
                from_lines.append(line)
        return future_lines + merged_plain + from_lines

    if lang == "typescript":
        ts_named_re = re.compile(
            r"""^\s*import\s+(type\s+)?\{\s*([\s\S]*?)\s*\}\s+from\s+(['"])([^'"]+)\3\s*;?\s*$"""
        )

        def _parse_ts_imps(segs: list[_SemanticSegment]) -> tuple[dict[tuple[bool, str], tuple[str, list[str]]], list[str]]:
            groups: dict[tuple[bool, str], tuple[str, list[str]]] = {}
            plain: list[str] = []
            for s in segs:
                m = ts_named_re.match(s.text.strip())
                if not m:
                    plain.append(s.text)
                    continue
                is_type = bool(m.group(1))
                quote = m.group(3)
                spec = m.group(4)
                raw_items = [re.sub(r"\s+", " ", p.strip()) for p in m.group(2).split(",") if p.strip()]
                gkey = (is_type, spec)
                if gkey not in groups:
                    groups[gkey] = (quote, [])
                cur_list = groups[gkey][1]
                for it in raw_items:
                    if it not in cur_list:
                        cur_list.append(it)
            return groups, plain

        bg, bp = _parse_ts_imps(b_imp)
        og, op = _parse_ts_imps(o_imp)
        tg, tp = _parse_ts_imps(t_imp)
        merged_plain = _set_merge_ordered(bp, op, tp)
        all_gkeys: list[tuple[bool, str]] = []
        for k in (*og.keys(), *tg.keys(), *bg.keys()):
            if k not in all_gkeys:
                all_gkeys.append(k)
        named_lines: list[str] = []
        for gkey in all_gkeys:
            is_type, spec = gkey
            items = _set_merge_ordered(
                bg.get(gkey, ("'", []))[1],
                og.get(gkey, ("'", []))[1],
                tg.get(gkey, ("'", []))[1],
            )
            if not items:
                continue
            quote = (og.get(gkey) or tg.get(gkey) or bg.get(gkey) or ("'", []))[0]
            kw = "import type" if is_type else "import"
            named_lines.append(f"{kw} {{ {', '.join(items)} }} from {quote}{spec}{quote};")
        return merged_plain + named_lines

    if lang == "rust":
        rs_use_parse_re = re.compile(
            r"^\s*((?:pub(?:\([^)]*\))?\s+)?)use\s+([\s\S]+?);\s*$"
        )

        def _parse_rs_imps(segs: list[_SemanticSegment]) -> tuple[dict[tuple[str, str], list[str]], list[str]]:
            groups: dict[tuple[str, str], list[str]] = {}
            plain: list[str] = []
            for s in segs:
                m = rs_use_parse_re.match(s.text.strip())
                if not m:
                    plain.append(s.text)
                    continue
                vis = m.group(1)
                expr = re.sub(r"\s+", " ", m.group(2).strip())
                if "{" in expr:
                    if not expr.endswith("}") or expr.count("{") > 1:
                        plain.append(s.text)
                        continue
                    prefix_part, brace_part = expr.split("{", 1)
                    prefix = prefix_part.rstrip(": ").strip()
                    inner = brace_part[:-1]
                    if not prefix:
                        plain.append(s.text)
                        continue
                    items = [re.sub(r"\s+", " ", p.strip()) for p in inner.split(",") if p.strip()]
                    gkey = (vis, prefix)
                    cur = groups.setdefault(gkey, [])
                    for it in items:
                        if it not in cur:
                            cur.append(it)
                elif "::" in expr:
                    prefix, item = expr.rsplit("::", 1)
                    prefix = prefix.strip()
                    item = item.strip()
                    if not prefix or not item:
                        plain.append(s.text)
                        continue
                    gkey = (vis, prefix)
                    cur = groups.setdefault(gkey, [])
                    if item not in cur:
                        cur.append(item)
                else:
                    plain.append(s.text)
            return groups, plain

        bg, bp = _parse_rs_imps(b_imp)
        og, op = _parse_rs_imps(o_imp)
        tg, tp = _parse_rs_imps(t_imp)
        merged_plain = _set_merge_ordered(bp, op, tp)
        all_gkeys: list[tuple[str, str]] = []
        for k in (*og.keys(), *tg.keys(), *bg.keys()):
            if k not in all_gkeys:
                all_gkeys.append(k)
        grouped_lines: list[str] = []
        for gkey in all_gkeys:
            vis, prefix = gkey
            items = _set_merge_ordered(bg.get(gkey, []), og.get(gkey, []), tg.get(gkey, []))
            if not items:
                continue
            if len(items) == 1:
                grouped_lines.append(f"{vis}use {prefix}::{items[0]};")
            else:
                grouped_lines.append(f"{vis}use {prefix}::{{{', '.join(items)}}};")
        return grouped_lines + merged_plain

    if lang == "go":
        def _parse_go_imps(segs: list[_SemanticSegment]) -> tuple[list[str], bool]:
            specs: list[str] = []
            used_block = False
            for s in segs:
                if "import (" in s.text or "import(" in s.text:
                    used_block = True
                for alias, path in _extract_go_imports_from_source(s.text):
                    spec = f'{alias} "{path}"' if alias else f'"{path}"'
                    if spec not in specs:
                        specs.append(spec)
            return specs, used_block

        bs, b_blk = _parse_go_imps(b_imp)
        os_, o_blk = _parse_go_imps(o_imp)
        ts, t_blk = _parse_go_imps(t_imp)
        merged_specs = _set_merge_ordered(bs, os_, ts)
        if not merged_specs:
            return []
        if len(merged_specs) == 1 and not (b_blk or o_blk or t_blk):
            return [f"import {merged_specs[0]}"]
        body = "\n".join(f"\t{sp}" for sp in merged_specs)
        return [f"import (\n{body}\n)"]

    # Default fallback: whole-statement 3-way set merge
    return _set_merge_ordered(
        [s.text for s in b_imp],
        [s.text for s in o_imp],
        [s.text for s in t_imp],
    )


def _find_import_binding_conflict(lang: str | None, merged_imports: list[str]) -> str | None:
    """Return the first local binding bound to two distinct import targets, or None."""
    bindings: dict[Any, str] = {}

    def _bind(key: Any, local: str, target: str) -> str | None:
        prev = bindings.get(key)
        if prev is not None and prev != target:
            return local
        bindings[key] = target
        return None

    for stmt in merged_imports:
        if lang == "python":
            try:
                tree = ast.parse(stmt)
            except SyntaxError:
                continue
            for node in tree.body:
                if isinstance(node, ast.Import):
                    for a in node.names:
                        top = a.name.split(".")[0]
                        hit = _bind(a.asname or top, a.asname or top, f"module:{a.name}" if a.asname else f"pkg:{top}")
                        if hit:
                            return hit
                elif isinstance(node, ast.ImportFrom):
                    pfx = "." * (node.level or 0) + (node.module or "")
                    for a in node.names:
                        if a.name != "*":
                            local = a.asname or a.name
                            hit = _bind(local, local, f"from:{pfx}.{a.name}")
                            if hit:
                                return hit
        elif lang == "typescript":
            m = re.match(r"""^\s*import\s+(type\s+)?([\s\S]+?)\s+from\s+(['"])([^'"]+)\3\s*;?\s*$""", stmt.strip())
            if not m:
                continue
            is_type, clause, spec = bool(m.group(1)), m.group(2).strip(), m.group(4)
            def_part, brace_part = clause, ""
            if "{" in clause and clause.endswith("}"):
                before, brace_part = clause.split("{", 1)
                def_part, brace_part = before.rstrip(" ,").strip(), brace_part[:-1]
            if def_part:
                ns_m = re.match(r"^\*\s+as\s+([A-Za-z_$][\w$]*)$", def_part)
                name, tgt = (ns_m.group(1), f"{spec}:*") if ns_m else (def_part, f"{spec}:default")
                if ns_m or re.match(r"^[A-Za-z_$][\w$]*$", def_part):
                    hit = _bind((is_type, name), name, tgt)
                    if hit:
                        return hit
            for raw in brace_part.split(","):
                it = re.sub(r"\s+", " ", raw.strip())
                if not it:
                    continue
                it_type = is_type or it.startswith("type ")
                it = it[5:].strip() if it.startswith("type ") else it
                parts = re.split(r"\s+as\s+", it, maxsplit=1)
                orig, local = parts[0].strip(), parts[-1].strip()
                hit = _bind((it_type, local), local, f"{spec}:named:{orig}")
                if hit:
                    return hit
        elif lang == "go":
            for alias, path in _extract_go_imports_from_source(stmt):
                if alias not in ("_", "."):
                    local = alias or re.sub(r"/v\d+$", "", path).rsplit("/", 1)[-1]
                    hit = _bind(local, local, path)
                    if hit:
                        return hit
        elif lang == "rust":
            m = re.match(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([\s\S]+?);\s*$", stmt.strip())
            if not m:
                continue
            expr = re.sub(r"\s+", " ", m.group(1).strip())
            if "{" in expr and expr.endswith("}") and expr.count("{") == 1:
                pfx_p, inner_p = expr.split("{", 1)
                pfx = pfx_p.rstrip(": ").strip()
                for raw in inner_p[:-1].split(","):
                    it = raw.strip()
                    if not it or it in ("*", "self"):
                        continue
                    parts = re.split(r"\s+as\s+", it, maxsplit=1)
                    src, local = parts[0].strip(), parts[-1].strip()
                    if src != "*" and not (len(parts) == 1 and src == "self"):
                        hit = _bind(local, local, pfx if src == "self" else f"{pfx}::{src}")
                        if hit:
                            return hit
            elif expr != "self" and not expr.endswith("::*"):
                parts = re.split(r"\s+as\s+", expr, maxsplit=1)
                src = parts[0].strip()
                local = parts[1].strip() if len(parts) == 2 else src.rsplit("::", 1)[-1]
                hit = _bind(local, local, src)
                if hit:
                    return hit
    return None


__all__ = [
    "_find_import_binding_conflict",
    "_merge_imports_3way",
    "_merge_member_segments_3way",
    "_set_merge_ordered",
    "_try_recursive_container_merge",
]
