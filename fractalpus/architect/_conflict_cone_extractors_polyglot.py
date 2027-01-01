"""Polyglot GDScript/TSCN/Blood extractors (Strangler-Fig of ast_conflict_cones)."""

from __future__ import annotations

import os
import posixpath
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from fractalpus.architect._conflict_cone_extractors_core import (
    _EFFECTIVE_SKIP_DIRS,
    _IDENT_RE,
)
from fractalpus.architect._source_paths import _path_within_root

_QUALIFIED_RE = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\.([A-Za-z_$][A-Za-z0-9_$]*)\b")

# GDScript (.gd) & Godot scene (.tscn) linear regexes
_GD_CLASS_NAME_RE = re.compile(r"^\s*class_name\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_EXTENDS_PATH_RE = re.compile(r"""^\s*extends\s+["'](res://[^"']+)["']""")
_GD_EXTENDS_CLASS_RE = re.compile(r"^\s*extends\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_FUNC_RE = re.compile(r"^(static\s+)?func\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)")
_GD_SIGNAL_RE = re.compile(r"^signal\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_ENUM_RE = re.compile(r"^enum\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_CONST_RE = re.compile(r"^const\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_INNER_CLASS_RE = re.compile(r"^class\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_PRELOAD_RE = re.compile(r"""\b(preload|load)\(\s*["'](res://[^"']+)["']\s*\)""")
_GD_TYPE_REF_RE = re.compile(r"(?::|->|\bis|\bas)\s+([A-Z][A-Za-z0-9_]*)\b")
_GD_NEW_CALL_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*)\.new\s*\(")

_TSCN_EXT_RES_RE = re.compile(r"^\[ext_resource\s+([^\]]+)\]")
_TSCN_NODE_RE = re.compile(r"^\[node\s+([^\]]+)\]")
_TSCN_ATTR_PATH_RE = re.compile(r"""\bpath\s*=\s*["'](res://[^"']+)["']""")
_TSCN_ATTR_ID_RE = re.compile(r"""\bid\s*=\s*["']?([^"'\s\]]+)["']?""")
_TSCN_ATTR_NAME_RE = re.compile(r"""\bname\s*=\s*["']([^"']+)["']""")
_TSCN_SCRIPT_EXT_REF_RE = re.compile(
    r"""\bscript\s*=\s*ExtResource\(\s*["']?([^"'\s)]+)["']?\s*\)"""
)

# Blood (.blood, package.blood) linear regexes
_BLOOD_DECL_RE = re.compile(
    r"^\s*(?:(pub|priv)(?:\([^)]*\))?\s+)?(?:shareable\s+)?(?:async\s+)?"
    r"(service|effect|handler|layer|struct|enum|trait|type|mod|const|namespace|fn)\s+"
    r"([A-Za-z_][A-Za-z0-9_.]*)\b"
)
_BLOOD_USE_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;\r\n]+)")
_BLOOD_IMPORT_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?import\s+([^;\r\n]+)")
_BLOOD_MOD_DECL_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:;|$)"
)
_BLOOD_NEEDS_BLOCK_RE = re.compile(r"\bneeds\s*\{([^}]*)\}")
_BLOOD_NEEDS_SINGLE_RE = re.compile(r"\bneeds\s+([A-Za-z_][A-Za-z0-9_.:]*)")
_BLOOD_DOTTED_REF_RE = re.compile(
    r"\b([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+)\.([A-Za-z_][A-Za-z0-9_]*)\b"
)
_BLOOD_PKG_NAME_RE = re.compile(r"""^\s*name\s*:\s*["']([^"']+)["']""")
_BLOOD_PKG_ENTRY_RE = re.compile(r"""^\s*entry\s*:\s*["']([^"']+)["']""")
_BLOOD_PKG_FIELD_RE = re.compile(r"^\s*(modules|deps|dependencies)\s*:\s*(.*)$")
_BLOOD_QUOTED_RE = re.compile(r"""["']([^"']+)["']""")


# ---------------------------------------------------------------------------
# GDScript (.gd), Godot Scene (.tscn), and Blood (.blood) support
# ---------------------------------------------------------------------------


def _detect_godot_roots(root: Path) -> list[str]:
    """Return sorted POSIX relative dirs containing ``project.godot``."""
    roots: list[str] = []
    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _EFFECTIVE_SKIP_DIRS and _path_within_root(root, Path(dirpath) / d)
        )
        if "project.godot" in filenames:
            rel_dir = os.path.relpath(dirpath, root_str).replace("\\", "/")
            roots.append("" if rel_dir == "." else rel_dir)
    # Longest first so nested Godot projects match before outer roots.
    roots.sort(key=lambda r: (-len(r), r))
    return roots


def _resolve_res_path(
    importing_file: str,
    res_path: str,
    file_set: set[str],
    godot_roots: list[str],
) -> str | None:
    """Resolve a Godot ``res://...`` path against enclosing or known project roots."""
    if not res_path.startswith("res://"):
        return None
    sub = posixpath.normpath(res_path[len("res://") :].lstrip("/"))
    if not sub or sub == ".":
        return None

    ordered_roots: list[str] = []
    # Prefer the deepest godot root enclosing importing_file.
    for g_root in godot_roots:
        if g_root == "" or importing_file.startswith(g_root + "/"):
            ordered_roots.append(g_root)
    for g_root in godot_roots:
        if g_root not in ordered_roots:
            ordered_roots.append(g_root)
    if "" not in ordered_roots:
        ordered_roots.append("")

    for g_root in ordered_roots:
        cand = f"{g_root}/{sub}" if g_root else sub
        cand = posixpath.normpath(cand)
        if cand in file_set:
            return cand
    return None


def _build_gd_class_index(
    gd_texts: dict[str, str],
) -> dict[str, str]:
    """Map GDScript ``class_name`` declarations to repo-relative ``.gd`` paths."""
    index: dict[str, str] = {}
    for rel in sorted(gd_texts):
        if not rel.endswith(".gd"):
            continue
        for line in gd_texts[rel].splitlines():
            m = _GD_CLASS_NAME_RE.match(line)
            if m:
                index[m.group(1)] = rel
                break
    return index


def _strip_hash_comment(line: str) -> str:
    """Strip ``#`` comments outside single/double quotes (linear scan)."""
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote:
            if ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "#":
                return line[:idx]
    return line


def _strip_slash_comment(line: str) -> str:
    """Strip ``//`` line comments outside single/double quotes (linear scan)."""
    in_quote: str | None = None
    escaped = False
    n = len(line)
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote:
            if ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "/" and idx + 1 < n and line[idx + 1] == "/":
                return line[:idx]
    return line


def _extract_gdscript_file(
    rel: str,
    text: str,
    file_set: set[str],
    godot_roots: list[str],
    gd_class_index: dict[str, str],
) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = []
    exports: list[str] = []
    imports: list[dict[str, Any]] = []
    referenced: set[str] = set()
    self_class: str | None = None

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = _strip_hash_comment(raw_line)
        stripped = line.strip()
        if not stripped:
            continue

        m_cn = _GD_CLASS_NAME_RE.match(line)
        if m_cn:
            name = m_cn.group(1)
            self_class = name
            symbols.append({"name": name, "kind": "class_name", "line": lineno, "signature": ""})
            exports.append(name)
            continue

        m_ep = _GD_EXTENDS_PATH_RE.match(line)
        if m_ep:
            res_path = m_ep.group(1)
            target = _resolve_res_path(rel, res_path, file_set, godot_roots)
            if target and target != rel:
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": res_path,
                        "symbols": [],
                        "alias": "",
                        "import_type": "gd_extends",
                        "kind": "extends",
                    }
                )
            continue

        m_ec = _GD_EXTENDS_CLASS_RE.match(line)
        if m_ec:
            cls_name = m_ec.group(1)
            referenced.add(cls_name)
            target = gd_class_index.get(cls_name)
            if target and target != rel:
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": cls_name,
                        "symbols": [cls_name],
                        "alias": "",
                        "import_type": "gd_extends",
                        "kind": "extends",
                    }
                )
            continue

        m_fn = _GD_FUNC_RE.match(line)
        if m_fn:
            is_static = bool(m_fn.group(1))
            name = m_fn.group(2)
            sig = f"({m_fn.group(3).strip()})"
            kind = "static_func" if is_static else "function"
            symbols.append({"name": name, "kind": kind, "line": lineno, "signature": sig})
            if not name.startswith("_"):
                exports.append(name)
        elif (m_sig := _GD_SIGNAL_RE.match(line)) is not None:
            name = m_sig.group(1)
            symbols.append({"name": name, "kind": "signal", "line": lineno, "signature": ""})
            exports.append(name)
        elif (m_enum := _GD_ENUM_RE.match(line)) is not None:
            name = m_enum.group(1)
            symbols.append({"name": name, "kind": "enum", "line": lineno, "signature": ""})
            exports.append(name)
        elif (m_const := _GD_CONST_RE.match(line)) is not None:
            name = m_const.group(1)
            symbols.append({"name": name, "kind": "const", "line": lineno, "signature": ""})
            exports.append(name)
        elif (m_cls := _GD_INNER_CLASS_RE.match(line)) is not None:
            name = m_cls.group(1)
            symbols.append({"name": name, "kind": "class", "line": lineno, "signature": ""})
            exports.append(name)

        # preload("res://...") / load("res://...")
        for loader, res_path in _GD_PRELOAD_RE.findall(line):
            target = _resolve_res_path(rel, res_path, file_set, godot_roots)
            if target and target != rel:
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": res_path,
                        "symbols": [],
                        "alias": "",
                        "import_type": f"gd_{loader}",
                        "kind": loader,
                    }
                )

        # Type annotations & class refs (: ClassName, -> ClassName, is/as ClassName, ClassName.new())
        for cls_ref in _GD_TYPE_REF_RE.findall(line):
            if cls_ref == self_class:
                continue
            referenced.add(cls_ref)
            target = gd_class_index.get(cls_ref)
            if target and target != rel:
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": cls_ref,
                        "symbols": [cls_ref],
                        "alias": "",
                        "import_type": "gd_class_ref",
                        "kind": "class_ref",
                    }
                )
        for cls_ref in _GD_NEW_CALL_RE.findall(line):
            if cls_ref == self_class:
                continue
            referenced.add(cls_ref)
            target = gd_class_index.get(cls_ref)
            if target and target != rel:
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": cls_ref,
                        "symbols": [cls_ref],
                        "alias": "",
                        "import_type": "gd_class_ref",
                        "kind": "class_ref",
                    }
                )

    return {
        "language": "gdscript",
        "symbols": symbols,
        "exports": sorted(set(exports)),
        "imports": imports,
        "referenced_symbols": sorted(referenced),
    }


def _extract_tscn_file(
    rel: str,
    text: str,
    file_set: set[str],
    godot_roots: list[str],
) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = []
    exports: list[str] = []
    imports: list[dict[str, Any]] = []
    referenced: set[str] = set()

    ext_resources: dict[str, tuple[str, str]] = {}  # id -> (res_path, target_file)
    script_ids: set[str] = set()

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue

        m_ext = _TSCN_EXT_RES_RE.match(line)
        if m_ext:
            attrs = m_ext.group(1)
            m_path = _TSCN_ATTR_PATH_RE.search(attrs)
            m_id = _TSCN_ATTR_ID_RE.search(attrs)
            if m_path:
                res_path = m_path.group(1)
                res_id = m_id.group(1) if m_id else ""
                target = _resolve_res_path(rel, res_path, file_set, godot_roots)
                if target and target != rel:
                    ext_resources[res_id or res_path] = (res_path, target)
            continue

        m_node = _TSCN_NODE_RE.match(line)
        if m_node:
            m_name = _TSCN_ATTR_NAME_RE.search(m_node.group(1))
            if m_name:
                node_name = m_name.group(1)
                symbols.append({"name": node_name, "kind": "node", "line": lineno, "signature": ""})
                exports.append(node_name)
            continue

        m_scr = _TSCN_SCRIPT_EXT_REF_RE.search(line)
        if m_scr:
            script_ids.add(m_scr.group(1))
            referenced.add(m_scr.group(1))

    for res_id, (res_path, target) in ext_resources.items():
        syms = [res_id] if res_id in script_ids else []
        imports.append(
            {
                "target_file": target,
                "raw_module": res_path,
                "symbols": syms,
                "alias": res_id,
                "import_type": "tscn_ext_resource",
                "kind": "ext_resource",
            }
        )
        referenced.add(posixpath.basename(target))

    return {
        "language": "gdscript",
        "symbols": symbols,
        "exports": sorted(set(exports)),
        "imports": imports,
        "referenced_symbols": sorted(referenced),
    }


def _build_blood_symbol_index(
    blood_texts: dict[str, str],
) -> dict[str, list[str]]:
    """Map Blood service, effect, handler/layer, package, namespace, mod names to file paths."""
    index: dict[str, set[str]] = defaultdict(set)
    indexed_kinds = {"service", "effect", "handler", "layer", "namespace", "mod"}
    for rel in sorted(blood_texts):
        if not rel.endswith(".blood"):
            continue
        text = blood_texts[rel]
        is_pkg = rel == "package.blood" or rel.endswith("/package.blood")
        for raw_line in text.splitlines():
            line = _strip_slash_comment(raw_line)
            if not line.strip():
                continue
            if is_pkg:
                m_pn = _BLOOD_PKG_NAME_RE.match(line)
                if m_pn:
                    index[m_pn.group(1)].add(rel)
                continue
            m_decl = _BLOOD_DECL_RE.match(line)
            if m_decl:
                kind = m_decl.group(2)
                name = m_decl.group(3)
                if kind in indexed_kinds:
                    index[name].add(rel)
    return {k: sorted(v) for k, v in index.items()}


def _resolve_blood_module_path(
    importing_file: str,
    raw_path: str,
    file_set: set[str],
    blood_symbol_index: dict[str, list[str]],
) -> list[str]:
    """Resolve a Blood module/use/import/package path to repo-relative ``.blood`` file(s)."""
    cleaned = raw_path.strip()
    if not cleaned:
        return []

    base_dir = posixpath.dirname(importing_file)
    base_parts = base_dir.split("/") if base_dir else []

    # Relative path: ./foo, ../bar
    if cleaned.startswith(("./", "../")):
        joined = posixpath.normpath(posixpath.join(base_dir, cleaned))
        for cand in (joined, f"{joined}.blood", f"{joined}/mod.blood"):
            if cand in file_set and cand != importing_file:
                return [cand]
        return []

    # Normalize crate:: / pkg:: / :: / .
    norm = cleaned.replace("::", ".")
    if norm.startswith("crate."):
        norm = norm[len("crate.") :]
    elif norm.startswith("pkg."):
        norm = norm[len("pkg.") :]
    elif norm.startswith("self."):
        norm = norm[len("self.") :]

    segments = [s.strip() for s in norm.split(".") if s.strip() and s.strip() != "*"]
    if not segments:
        return []

    # Try full module path down to prefix (trailing segment may be a symbol name).
    for length in range(len(segments), 0, -1):
        sub = segments[:length]
        dotted = "/".join(sub)
        dotted_key = ".".join(sub)

        # Check direct index match on dotted namespace (e.g. bus_comms.envelope)
        if dotted_key in blood_symbol_index:
            hits = [p for p in blood_symbol_index[dotted_key] if p != importing_file]
            if hits:
                return hits

        # Build candidate directory prefixes: sibling, ancestor dirs, src/, repo root.
        candidate_prefixes: list[str] = [base_dir, "", "src"]
        for idx in range(len(base_parts), 0, -1):
            anc = "/".join(base_parts[:idx])
            candidate_prefixes.append(anc)
            candidate_prefixes.append(f"{anc}/src")

        seen_pref: set[str] = set()
        for pref in candidate_prefixes:
            if pref in seen_pref:
                continue
            seen_pref.add(pref)
            full = f"{pref}/{dotted}" if pref else dotted
            for cand in (f"{full}.blood", f"{full}/mod.blood"):
                norm_cand = posixpath.normpath(cand)
                if norm_cand in file_set and norm_cand != importing_file:
                    return [norm_cand]

    # Final fallback: leaf symbol/module lookup in blood_symbol_index
    leaf = segments[-1]
    if leaf in blood_symbol_index:
        return [p for p in blood_symbol_index[leaf] if p != importing_file]
    return []


def _extract_blood_file(
    rel: str,
    text: str,
    file_set: set[str],
    blood_symbol_index: dict[str, list[str]],
) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = []
    exports: list[str] = []
    imports: list[dict[str, Any]] = []
    referenced: set[str] = set()
    self_defined: set[str] = set()
    is_pkg = rel == "package.blood" or rel.endswith("/package.blood")

    in_pkg_list_field: str | None = None
    body_lines: list[str] = []

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = _strip_slash_comment(raw_line)
        stripped = line.strip()
        if not stripped:
            continue

        if is_pkg:
            if in_pkg_list_field is not None:
                imp_type = (
                    "blood_package_module"
                    if in_pkg_list_field == "modules"
                    else "blood_package_dep"
                )
                kind = "package_module" if in_pkg_list_field == "modules" else "package_dep"
                for val in _BLOOD_QUOTED_RE.findall(stripped):
                    for tgt in _resolve_blood_module_path(rel, val, file_set, blood_symbol_index):
                        imports.append(
                            {
                                "target_file": tgt,
                                "raw_module": val,
                                "symbols": [],
                                "alias": "",
                                "import_type": imp_type,
                                "kind": kind,
                            }
                        )
                        referenced.add(val)
                if "]" in stripped:
                    in_pkg_list_field = None
                continue

            m_pn = _BLOOD_PKG_NAME_RE.match(line)
            if m_pn:
                name = m_pn.group(1)
                symbols.append({"name": name, "kind": "package", "line": lineno, "signature": ""})
                exports.append(name)
                self_defined.add(name)
                continue

            m_pe = _BLOOD_PKG_ENTRY_RE.match(line)
            if m_pe:
                entry = m_pe.group(1)
                for tgt in _resolve_blood_module_path(rel, entry, file_set, blood_symbol_index):
                    imports.append(
                        {
                            "target_file": tgt,
                            "raw_module": entry,
                            "symbols": [],
                            "alias": "",
                            "import_type": "blood_package_entry",
                            "kind": "package_entry",
                        }
                    )
                    referenced.add(entry)
                continue

            m_pf = _BLOOD_PKG_FIELD_RE.match(line)
            if m_pf:
                field = m_pf.group(1)
                rest = m_pf.group(2)
                imp_type = "blood_package_module" if field == "modules" else "blood_package_dep"
                kind = "package_module" if field == "modules" else "package_dep"
                for val in _BLOOD_QUOTED_RE.findall(rest):
                    for tgt in _resolve_blood_module_path(rel, val, file_set, blood_symbol_index):
                        imports.append(
                            {
                                "target_file": tgt,
                                "raw_module": val,
                                "symbols": [],
                                "alias": "",
                                "import_type": imp_type,
                                "kind": kind,
                            }
                        )
                        referenced.add(val)
                if "[" in rest and "]" not in rest:
                    in_pkg_list_field = field
                continue

            continue

        # Declarations (fn, service, effect, handler, layer, struct, enum, trait, type, mod, const, namespace)
        m_decl = _BLOOD_DECL_RE.match(line)
        if m_decl:
            vis = m_decl.group(1)
            kind = m_decl.group(2)
            name = m_decl.group(3)
            symbols.append({"name": name, "kind": kind, "line": lineno, "signature": ""})
            self_defined.add(name)
            if vis != "priv":
                exports.append(name)

        # `use <path>`
        m_use = _BLOOD_USE_RE.match(line)
        if m_use:
            raw = m_use.group(1).strip()
            syms: list[str] = []
            mod_part = raw
            if "{" in raw and "}" in raw:
                mod_part = raw[: raw.index("{")].rstrip(":.").strip()
                inner = raw[raw.index("{") + 1 : raw.index("}")]
                for item in inner.split(","):
                    part = item.strip()
                    if not part or part == "self":
                        continue
                    sym = part.split(" as ", 1)[0].strip()
                    if sym:
                        syms.append(sym)
                        referenced.add(sym)
            else:
                clean = raw.split(" as ", 1)[0].strip()
                mod_part = clean
                sep = "::" if "::" in clean else "."
                segs = [s.strip() for s in clean.split(sep) if s.strip()]
                if segs and segs[-1] != "*":
                    syms.append(segs[-1])
                    referenced.add(segs[-1])
            for tgt in _resolve_blood_module_path(rel, mod_part, file_set, blood_symbol_index):
                imports.append(
                    {
                        "target_file": tgt,
                        "raw_module": raw,
                        "symbols": sorted(set(syms)),
                        "alias": "",
                        "import_type": "blood_use",
                        "kind": "use",
                    }
                )
            continue

        # `import <path>`
        m_imp = _BLOOD_IMPORT_RE.match(line)
        if m_imp:
            raw = m_imp.group(1).strip()
            clean = raw.split(" as ", 1)[0].strip().strip('"').strip("'")
            for tgt in _resolve_blood_module_path(rel, clean, file_set, blood_symbol_index):
                imports.append(
                    {
                        "target_file": tgt,
                        "raw_module": raw,
                        "symbols": [],
                        "alias": "",
                        "import_type": "blood_import",
                        "kind": "import",
                    }
                )
                referenced.add(clean.split(".")[-1].split("::")[-1])
            continue

        # `mod <name>` (standalone module declaration without `{`)
        m_mod = _BLOOD_MOD_DECL_RE.match(line)
        if m_mod and "{" not in line:
            mod_name = m_mod.group(1)
            for tgt in _resolve_blood_module_path(rel, mod_name, file_set, blood_symbol_index):
                imports.append(
                    {
                        "target_file": tgt,
                        "raw_module": mod_name,
                        "symbols": [],
                        "alias": mod_name,
                        "import_type": "blood_mod",
                        "kind": "mod",
                    }
                )
                referenced.add(mod_name)

        # `needs { Eff1, Eff2 }`
        for blk in _BLOOD_NEEDS_BLOCK_RE.findall(line):
            for item in blk.split(","):
                eff = item.strip()
                if not eff or eff.startswith("std."):
                    continue
                referenced.add(eff)
                leaf = eff.replace("::", ".").split(".")[-1]
                targets = blood_symbol_index.get(eff) or blood_symbol_index.get(leaf) or []
                for tgt in targets:
                    if tgt != rel:
                        imports.append(
                            {
                                "target_file": tgt,
                                "raw_module": eff,
                                "symbols": [leaf],
                                "alias": "",
                                "import_type": "blood_needs",
                                "kind": "needs",
                            }
                        )

        # `needs Effect` (non-block form)
        if "needs" in line and "{" not in line:
            for eff in _BLOOD_NEEDS_SINGLE_RE.findall(line):
                if eff.startswith("std."):
                    continue
                referenced.add(eff)
                leaf = eff.replace("::", ".").split(".")[-1]
                targets = blood_symbol_index.get(eff) or blood_symbol_index.get(leaf) or []
                for tgt in targets:
                    if tgt != rel:
                        imports.append(
                            {
                                "target_file": tgt,
                                "raw_module": eff,
                                "symbols": [leaf],
                                "alias": "",
                                "import_type": "blood_needs",
                                "kind": "needs",
                            }
                        )

        body_lines.append(line)

    if not is_pkg and body_lines:
        body = "\n".join(body_lines)
        # Dotted namespace references (e.g. bus_comms.envelope.JsonVal)
        for ns_prefix, sym in _BLOOD_DOTTED_REF_RE.findall(body):
            if ns_prefix.startswith("std.") or ns_prefix == "std":
                continue
            targets = blood_symbol_index.get(ns_prefix)
            if not targets:
                parts = ns_prefix.split(".")
                for length in range(len(parts) - 1, 0, -1):
                    sub = ".".join(parts[:length])
                    if sub in blood_symbol_index:
                        targets = blood_symbol_index[sub]
                        break
            if targets:
                referenced.add(sym)
                for tgt in targets:
                    if tgt != rel:
                        imports.append(
                            {
                                "target_file": tgt,
                                "raw_module": ns_prefix,
                                "symbols": [sym],
                                "alias": "",
                                "import_type": "blood_ns_ref",
                                "kind": "ns_ref",
                            }
                        )

        # PascalCase service/effect/layer/handler references in blood_symbol_index
        for ident in set(_IDENT_RE.findall(body)):
            if not ident or not ident[0].isupper() or ident in self_defined:
                continue
            targets = blood_symbol_index.get(ident)
            if targets:
                referenced.add(ident)
                for tgt in targets:
                    if tgt != rel:
                        imports.append(
                            {
                                "target_file": tgt,
                                "raw_module": ident,
                                "symbols": [ident],
                                "alias": "",
                                "import_type": "blood_symbol_ref",
                                "kind": "symbol_ref",
                            }
                        )

    return {
        "language": "blood",
        "symbols": symbols,
        "exports": sorted(set(exports)),
        "imports": imports,
        "referenced_symbols": sorted(referenced),
    }

