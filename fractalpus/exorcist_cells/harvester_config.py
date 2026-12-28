"""AST and config (JSON/TOML) numeric/structural helper utilities for exorcist."""

from __future__ import annotations

import ast
from collections.abc import Sequence
import json
from typing import Any

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:
    tomllib = None

from .models import (
    _MOCK_IDENTIFIERS,
    _MONKEYPATCH_MOCK_ATTRS,
    _STUB_STATUS_KEY_NAMES,
    _TOML_KV_NUM_RE,
    _TOML_SECTION_RE,
    emit_exorcist_decision_effect,
)


def _line_snippet(lines: Sequence[str], line_no: int) -> str:
    if 1 <= line_no <= len(lines):
        return lines[line_no - 1].strip()
    return ""


def _context_comment_for_line(lines: Sequence[str], line_no: int) -> str:
    """Gather inline comment on ``line_no`` or up to 2 contiguous preceding comments."""
    if not (1 <= line_no <= len(lines)):
        return ""
    cur = lines[line_no - 1]
    inline = ""
    if "#" in cur:
        inline = cur.split("#", 1)[1].strip()
    elif "//" in cur:
        inline = cur.split("//", 1)[1].strip()

    preceding: list[str] = []
    idx = line_no - 2
    while idx >= 0 and len(preceding) < 2:
        s = lines[idx].strip()
        if s.startswith("#") or s.startswith("//"):
            preceding.append(s.lstrip("#/").strip())
            idx -= 1
        else:
            break
    preceding.reverse()
    parts = [p for p in (*preceding, inline) if p]
    return " | ".join(parts)


def _is_abstract_class(cls_node: ast.ClassDef) -> bool:
    for base in cls_node.bases:
        if isinstance(base, ast.Name) and base.id in {"Protocol", "ABC", "ABCMeta"}:
            return True
        if isinstance(base, ast.Attribute) and base.attr in {
            "Protocol",
            "ABC",
            "ABCMeta",
        }:
            return True
    for kw in cls_node.keywords:
        if kw.arg == "metaclass":
            val = kw.value
            if isinstance(val, ast.Name) and val.id == "ABCMeta":
                return True
            if isinstance(val, ast.Attribute) and val.attr == "ABCMeta":
                return True
    return False


def _has_abstract_decorator(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    for dec in fn_node.decorator_list:
        name = ""
        if isinstance(dec, ast.Name):
            name = dec.id
        elif isinstance(dec, ast.Attribute):
            name = dec.attr
        if name in {"abstractmethod", "overload"}:
            return True
    return False


def _classify_empty_body(
    body: Sequence[ast.stmt],
) -> str | None:
    if len(body) != 1:
        return None
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return "pass"
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
        if stmt.value.value is Ellipsis:
            return "ellipsis"
        if isinstance(stmt.value.value, str):
            return "docstring_only"
    return None


def _is_silent_except_body(body: Sequence[ast.stmt]) -> bool:
    if not body:
        return False
    for stmt in body:
        if isinstance(stmt, (ast.Pass, ast.Continue)):
            continue
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and stmt.value.value is Ellipsis
        ):
            continue
        return False
    return True


def _is_numeric_constant(node: ast.AST | None) -> int | float | None:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and not isinstance(node.value, bool):
        if isinstance(node.value, (int, float)):
            return node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.USub, ast.UAdd))
        and isinstance(node.operand, ast.Constant)
        and not isinstance(node.operand.value, bool)
        and isinstance(node.operand.value, (int, float))
    ):
        return -node.operand.value if isinstance(node.op, ast.USub) else node.operand.value
    return None


def _extract_dict_literal_flags(node: ast.Dict) -> tuple[list[str], list[str]] | None:
    keys: list[str] = []
    literal_flags: list[str] = []
    for k, v in zip(node.keys, node.values):
        if not isinstance(k, ast.Constant) or not isinstance(k.value, str):
            continue
        keys.append(k.value)
        if isinstance(v, ast.Constant):
            if isinstance(v.value, bool):
                literal_flags.append(f"{k.value}={v.value}")
            elif isinstance(v.value, str) and (
                k.value.lower() in _STUB_STATUS_KEY_NAMES
                or len(v.value) <= 40
            ):
                literal_flags.append(f"{k.value}={v.value}")
    if not keys or not literal_flags:
        return None
    return keys, literal_flags


def _module_name_from_rel_py(rel_posix: str) -> str:
    without_ext = rel_posix[:-3] if rel_posix.endswith(".py") else rel_posix
    parts = without_ext.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _collect_local_imports(
    tree: ast.Module, current_module: str
) -> list[str]:
    imported: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        if name and name not in seen:
            seen.add(name)
            imported.append(name)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                pkg_parts = current_module.split(".")[:-1]
                up = node.level - 1
                if up > 0:
                    pkg_parts = pkg_parts[:-up] if up <= len(pkg_parts) else []
                base = ".".join(pkg_parts)
                if node.module:
                    full = f"{base}.{node.module}" if base else node.module
                    _add(full)
                    for alias in node.names:
                        if alias.name != "*":
                            _add(f"{full}.{alias.name}")
                else:
                    for alias in node.names:
                        if alias.name != "*":
                            full = f"{base}.{alias.name}" if base else alias.name
                            _add(full)
            elif node.module:
                _add(node.module)
                for alias in node.names:
                    if alias.name != "*":
                        _add(f"{node.module}.{alias.name}")
    return sorted(imported)


def _is_mock_reference_node(node: ast.AST) -> bool:
    if isinstance(node, ast.Name) and node.id in _MOCK_IDENTIFIERS:
        return True
    if isinstance(node, ast.Attribute):
        if node.attr in _MOCK_IDENTIFIERS:
            return True
        if (
            isinstance(node.value, ast.Name)
            and node.value.id == "monkeypatch"
            and node.attr in _MONKEYPATCH_MOCK_ATTRS
        ):
            return True
    if isinstance(node, ast.Import):
        return any("mock" in a.name.lower() for a in node.names)
    if isinstance(node, ast.ImportFrom):
        if node.module and "mock" in node.module.lower():
            return True
        return any(
            a.name in _MOCK_IDENTIFIERS or "mock" in a.name.lower()
            for a in node.names
        )
    return False


def _is_assert_call_node(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id.startswith("assert_")
    if isinstance(func, ast.Attribute):
        if func.attr.startswith("assert"):
            return True
        if (
            func.attr == "raises"
            and isinstance(func.value, ast.Name)
            and func.value.id == "pytest"
        ):
            return True
    return False


def _find_json_key_line(lines: Sequence[str], leaf_key: str, used: set[int]) -> int:
    needle = f'"{leaf_key}"'
    for idx, line in enumerate(lines, start=1):
        if idx in used:
            continue
        if needle in line and ":" in line:
            used.add(idx)
            return idx
    for idx, line in enumerate(lines, start=1):
        if needle in line:
            return idx
    return 1


def _harvest_json_numeric_constants(
    rel: str, text: str, out: list[dict[str, Any]]
) -> None:
    before_len = len(out)
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        emit_exorcist_decision_effect(
            organ_id="fractalpus.exorcist_cells.harvester_config",
            action="harvest_json_numeric_constants",
            consumer_id="exorcist.structural_inventory_consumer",
            activation_mechanism=(
                "fractalpus.exorcist_cells.harvester_config:_harvest_json_numeric_constants"
            ),
            before=f"json:{rel}:constants={before_len}",
            after=f"json:{rel}:decode_error",
            receipt_id=f"json_const:{rel}:error",
            effective=False,
            detail={"path": rel, "extracted_count": 0, "parse_ok": False},
        )
        return
    lines = text.splitlines()
    used_lines: set[int] = set()

    def _walk(obj: Any, prefix: str) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                key_path = f"{prefix}.{k}" if prefix else str(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    line_no = _find_json_key_line(lines, str(k), used_lines)
                    out.append(
                        {
                            "path": rel,
                            "line": line_no,
                            "symbol": key_path,
                            "value": v,
                            "context_comment": "",
                            "source_kind": "json_config",
                            "snippet": _line_snippet(lines, line_no),
                        }
                    )
                elif isinstance(v, (dict, list)):
                    _walk(v, key_path)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                if isinstance(item, (dict, list)):
                    _walk(item, f"{prefix}[{idx}]")

    _walk(data, "")
    extracted = len(out) - before_len
    emit_exorcist_decision_effect(
        organ_id="fractalpus.exorcist_cells.harvester_config",
        action="harvest_json_numeric_constants",
        consumer_id="exorcist.structural_inventory_consumer",
        activation_mechanism=(
            "fractalpus.exorcist_cells.harvester_config:_harvest_json_numeric_constants"
        ),
        before=f"json:{rel}:constants={before_len}",
        after=f"json:{rel}:constants={len(out)}",
        receipt_id=f"json_const:{rel}:extracted={extracted}",
        effective=bool(extracted),
        detail={"path": rel, "extracted_count": extracted, "parse_ok": True},
    )


def _harvest_toml_numeric_constants_fallback(
    rel: str, text: str, out: list[dict[str, Any]]
) -> None:
    lines = text.splitlines()
    section = ""
    for line_no, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        sec_m = _TOML_SECTION_RE.match(line)
        if sec_m:
            section = sec_m.group(1).strip()
            continue
        kv_m = _TOML_KV_NUM_RE.match(line)
        if kv_m:
            key = kv_m.group(2)
            raw_num = kv_m.group(3).replace("_", "")
            val: int | float = float(raw_num) if "." in raw_num else int(raw_num)
            symbol = f"{section}.{key}" if section else key
            out.append(
                {
                    "path": rel,
                    "line": line_no,
                    "symbol": symbol,
                    "value": val,
                    "context_comment": _context_comment_for_line(lines, line_no),
                    "source_kind": "toml_config",
                    "snippet": stripped,
                }
            )


def _harvest_toml_numeric_constants(
    rel: str, text: str, out: list[dict[str, Any]]
) -> None:
    before_len = len(out)
    parser = "tomllib"
    data: dict[str, Any] | None = None
    if tomllib is None:
        parser = "fallback"
        _harvest_toml_numeric_constants_fallback(rel, text, out)
    else:
        try:
            data = tomllib.loads(text)
        except (ValueError, Exception):
            parser = "fallback"
            _harvest_toml_numeric_constants_fallback(rel, text, out)

    if data is not None:
        lines = text.splitlines()
        line_map: dict[str, int] = {}
        section = ""
        for line_no, line in enumerate(lines, start=1):
            sec_m = _TOML_SECTION_RE.match(line)
            if sec_m:
                section = sec_m.group(1).strip()
                continue
            kv_m = _TOML_KV_NUM_RE.match(line)
            if kv_m:
                key = kv_m.group(2)
                full = f"{section}.{key}" if section else key
                line_map.setdefault(full, line_no)

        def _walk(obj: Any, prefix: str) -> None:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    key_path = f"{prefix}.{k}" if prefix else str(k)
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        line_no = line_map.get(key_path, 1)
                        out.append(
                            {
                                "path": rel,
                                "line": line_no,
                                "symbol": key_path,
                                "value": v,
                                "context_comment": _context_comment_for_line(
                                    lines, line_no
                                ),
                                "source_kind": "toml_config",
                                "snippet": _line_snippet(lines, line_no),
                            }
                        )
                    elif isinstance(v, dict):
                        _walk(v, key_path)

        _walk(data, "")

    extracted = len(out) - before_len
    emit_exorcist_decision_effect(
        organ_id="fractalpus.exorcist_cells.harvester_config",
        action="harvest_toml_numeric_constants",
        consumer_id="exorcist.structural_inventory_consumer",
        activation_mechanism=(
            "fractalpus.exorcist_cells.harvester_config:_harvest_toml_numeric_constants"
        ),
        before=f"toml:{rel}:constants={before_len}",
        after=f"toml:{rel}:constants={len(out)}",
        receipt_id=f"toml_const:{rel}:extracted={extracted}",
        effective=bool(extracted),
        detail={"path": rel, "extracted_count": extracted, "parser": parser},
    )
