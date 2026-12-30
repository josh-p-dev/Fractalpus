from __future__ import annotations

import ast
import codecs
import textwrap
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from .constants import (
    _B64_DECODERS,
    _MAX_AST_FOLD_DEPTH,
    _MAX_FOLDED_STR_LEN,
)

if TYPE_CHECKING:
    from .constants import _ScanState


def _parse_python_snippet(source: str) -> ast.Module | None:
    if not source or not source.strip():
        return None
    for candidate in (source, textwrap.dedent(source)):
        try:
            return ast.parse(candidate)
        except SyntaxError:
            pass
    dedented = textwrap.dedent(source)
    wrapped = "def _f():\n" + "\n".join(
        f"    {line}" if line.strip() else "" for line in dedented.splitlines()
    )
    try:
        return ast.parse(wrapped)
    except SyntaxError:
        return None


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        if prefix is not None:
            return f"{prefix}.{node.attr}"
    return None


def _bounded_str(value: str | None) -> str | None:
    if value is None or len(value) > _MAX_FOLDED_STR_LEN:
        return None
    return value


def _bounded_bytes(value: bytes | None) -> bytes | None:
    if value is None or len(value) > _MAX_FOLDED_STR_LEN:
        return None
    return value


def _eval_int_expr(node: ast.AST, depth: int) -> int | None:
    if depth > _MAX_AST_FOLD_DEPTH:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _eval_int_expr(node.operand, depth + 1)
        return -inner if inner is not None else None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd):
        return _eval_int_expr(node.operand, depth + 1)
    return None


def _eval_slice(node: ast.AST, depth: int) -> slice | int | None:
    if isinstance(node, ast.Slice):
        lo = _eval_int_expr(node.lower, depth + 1) if node.lower is not None else None
        hi = _eval_int_expr(node.upper, depth + 1) if node.upper is not None else None
        st = _eval_int_expr(node.step, depth + 1) if node.step is not None else None
        if (node.lower is not None and lo is None) or (node.upper is not None and hi is None):
            return None
        if node.step is not None and st in (None, 0):
            return None
        return slice(lo, hi, st)
    return _eval_int_expr(node, depth + 1)


def _eval_b64_decoder_name(fn: ast.AST, state: _ScanState) -> str | None:
    if isinstance(fn, ast.Name) and fn.id in state.b64_fn_aliases:
        return state.b64_fn_aliases[fn.id]
    if (
        isinstance(fn, ast.Attribute)
        and fn.attr in _B64_DECODERS
        and _dotted_name(fn.value) in state.base64_mod_aliases
    ):
        return fn.attr
    return None


def _is_codecs_decode_call(fn: ast.AST, state: _ScanState) -> bool:
    if isinstance(fn, ast.Name) and fn.id in state.codecs_decode_aliases:
        return True
    return (
        isinstance(fn, ast.Attribute)
        and fn.attr == "decode"
        and _dotted_name(fn.value) in state.codecs_mod_aliases
    )


def _is_fromhex_call(fn: ast.AST) -> bool:
    return (
        isinstance(fn, ast.Attribute)
        and fn.attr == "fromhex"
        and isinstance(fn.value, ast.Name)
        and fn.value.id in ("bytes", "bytearray")
    )


def _eval_bytes_call(node: ast.Call, state: _ScanState, depth: int) -> bytes | None:
    fn = node.func
    dec_name = _eval_b64_decoder_name(fn, state)
    if dec_name is not None and node.args:
        raw_s = _eval_str_expr(node.args[0], state, depth + 1)
        raw_b = raw_s.encode("ascii") if raw_s is not None else _eval_bytes_expr(node.args[0], state, depth + 1)
        if raw_b is None:
            return None
        try:
            return _bounded_bytes(_B64_DECODERS[dec_name](raw_b))
        except Exception:  # noqa: BLE001
            return None
    if _is_fromhex_call(fn) and len(node.args) == 1:
        hex_str = _eval_str_expr(node.args[0], state, depth + 1)
        if hex_str is None:
            return None
        try:
            return _bounded_bytes(bytes.fromhex(hex_str))
        except ValueError:
            return None
    if _is_codecs_decode_call(fn, state) and len(node.args) >= 2:
        enc = _eval_str_expr(node.args[1], state, depth + 1)
        raw_b = _eval_bytes_expr(node.args[0], state, depth + 1)
        if raw_b is None:
            raw_s = _eval_str_expr(node.args[0], state, depth + 1)
            raw_b = raw_s.encode("utf-8") if raw_s is not None else None
        if enc is not None and raw_b is not None:
            try:
                out = codecs.decode(raw_b, enc)
                return _bounded_bytes(out) if isinstance(out, bytes) else None
            except Exception:  # noqa: BLE001
                return None
    if isinstance(fn, ast.Attribute) and fn.attr == "encode" and len(node.args) <= 1:
        s_val = _eval_str_expr(fn.value, state, depth + 1)
        enc = _eval_str_expr(node.args[0], state, depth + 1) if node.args else "utf-8"
        if s_val is not None and enc is not None:
            try:
                return _bounded_bytes(s_val.encode(enc))
            except Exception:  # noqa: BLE001
                return None
    return None


def _eval_bytes_expr(node: ast.AST, state: _ScanState, depth: int = 0) -> bytes | None:
    if depth > _MAX_AST_FOLD_DEPTH:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, bytes):
        return _bounded_bytes(node.value)
    if isinstance(node, ast.Name):
        return _bounded_bytes(state.bytes_env.get(node.id))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_bytes_expr(node.left, state, depth + 1)
        right = _eval_bytes_expr(node.right, state, depth + 1)
        if left is not None and right is not None:
            return _bounded_bytes(left + right)
        return None
    if isinstance(node, ast.Subscript):
        base = _eval_bytes_expr(node.value, state, depth + 1)
        sl = _eval_slice(node.slice, depth + 1)
        if base is not None and isinstance(sl, slice):
            return _bounded_bytes(base[sl])
        return None
    if isinstance(node, ast.Call):
        return _eval_bytes_call(node, state, depth + 1)
    return None


def _eval_format_arg(node: ast.AST, state: _ScanState, depth: int) -> Any:
    s_val = _eval_str_expr(node, state, depth + 1)
    if s_val is not None:
        return s_val
    return _eval_int_expr(node, depth + 1)


def _eval_mod_format(tmpl: str, right: ast.AST, state: _ScanState, depth: int) -> str | None:
    if isinstance(right, ast.Tuple):
        vals = [_eval_format_arg(e, state, depth + 1) for e in right.elts]
        if any(v is None for v in vals):
            return None
        try:
            return _bounded_str(tmpl % tuple(vals))
        except Exception:  # noqa: BLE001
            return None
    if isinstance(right, ast.Dict):
        mapping: dict[str, Any] = {}
        for k, v in zip(right.keys, right.values):
            if k is None:
                return None
            ks = _eval_str_expr(k, state, depth + 1)
            vs = _eval_format_arg(v, state, depth + 1)
            if ks is None or vs is None:
                return None
            mapping[ks] = vs
        try:
            return _bounded_str(tmpl % mapping)
        except Exception:  # noqa: BLE001
            return None
    scalar = _eval_format_arg(right, state, depth + 1)
    if scalar is None:
        return None
    try:
        return _bounded_str(tmpl % scalar)
    except Exception:  # noqa: BLE001
        return None


def _eval_str_binop(node: ast.BinOp, state: _ScanState, depth: int) -> str | None:
    if isinstance(node.op, ast.Add):
        left = _eval_str_expr(node.left, state, depth + 1)
        right = _eval_str_expr(node.right, state, depth + 1)
        if left is not None and right is not None:
            return _bounded_str(left + right)
        return None
    if isinstance(node.op, ast.Mult):
        ls = _eval_str_expr(node.left, state, depth + 1)
        ri = _eval_int_expr(node.right, depth + 1)
        if ls is not None and ri is not None and 0 <= ri <= _MAX_FOLDED_STR_LEN:
            return _bounded_str(ls * ri) if len(ls) * ri <= _MAX_FOLDED_STR_LEN else None
        li = _eval_int_expr(node.left, depth + 1)
        rs = _eval_str_expr(node.right, state, depth + 1)
        if rs is not None and li is not None and 0 <= li <= _MAX_FOLDED_STR_LEN:
            return _bounded_str(rs * li) if len(rs) * li <= _MAX_FOLDED_STR_LEN else None
        return None
    if isinstance(node.op, ast.Mod):
        tmpl = _eval_str_expr(node.left, state, depth + 1)
        return _eval_mod_format(tmpl, node.right, state, depth + 1) if tmpl is not None else None
    return None


def _eval_str_method(node: ast.Call, state: _ScanState, depth: int) -> str | None:
    fn = node.func
    if not isinstance(fn, ast.Attribute):
        return None
    method = fn.attr
    if method == "decode" and len(node.args) <= 2:
        raw_b = _eval_bytes_expr(fn.value, state, depth + 1)
        if raw_b is None:
            return None
        enc = _eval_str_expr(node.args[0], state, depth + 1) if node.args else "utf-8"
        if enc is None:
            return None
        try:
            return _bounded_str(raw_b.decode(enc))
        except Exception:  # noqa: BLE001
            return None
    base = _eval_str_expr(fn.value, state, depth + 1)
    if base is None:
        return None
    if method == "join" and len(node.args) == 1 and not node.keywords:
        seq = node.args[0]
        if not isinstance(seq, (ast.List, ast.Tuple)):
            return None
        items = [_eval_str_expr(elt, state, depth + 1) for elt in seq.elts]
        if any(i is None for i in items):
            return None
        return _bounded_str(base.join(i for i in items if i is not None))
    if method == "format":
        args = [_eval_format_arg(a, state, depth + 1) for a in node.args]
        kwargs = {kw.arg: _eval_format_arg(kw.value, state, depth + 1) for kw in node.keywords if kw.arg}
        if any(a is None for a in args) or any(v is None for v in kwargs.values()):
            return None
        try:
            return _bounded_str(base.format(*args, **kwargs))
        except Exception:  # noqa: BLE001
            return None
    return _eval_simple_str_method(base, method, node.args, state, depth)


def _eval_simple_str_method(
    base: str,
    method: str,
    args: Sequence[ast.expr],
    state: _ScanState,
    depth: int,
) -> str | None:
    if method in ("upper", "lower") and not args:
        return _bounded_str(getattr(base, method)())
    if method in ("strip", "lstrip", "rstrip") and len(args) <= 1:
        arg = _eval_str_expr(args[0], state, depth + 1) if args else None
        if args and arg is None:
            return None
        return _bounded_str(getattr(base, method)(arg))
    if method == "replace" and len(args) in (2, 3):
        old = _eval_str_expr(args[0], state, depth + 1)
        new = _eval_str_expr(args[1], state, depth + 1)
        if old is None or new is None:
            return None
        if len(args) == 3:
            cnt = _eval_int_expr(args[2], depth + 1)
            return _bounded_str(base.replace(old, new, cnt)) if cnt is not None else None
        return _bounded_str(base.replace(old, new))
    return None


def _eval_str_call(node: ast.Call, state: _ScanState, depth: int) -> str | None:
    fn = node.func
    if isinstance(fn, ast.Name) and fn.id == "chr" and len(node.args) == 1:
        code = _eval_int_expr(node.args[0], depth + 1)
        if code is not None and 0 <= code <= 0x10FFFF:
            return chr(code)
        return None
    if _is_codecs_decode_call(fn, state) and len(node.args) >= 2:
        enc = _eval_str_expr(node.args[1], state, depth + 1)
        arg_s = _eval_str_expr(node.args[0], state, depth + 1)
        if enc is not None and arg_s is not None:
            try:
                out = codecs.decode(arg_s, enc)
                return _bounded_str(out) if isinstance(out, str) else None
            except Exception:  # noqa: BLE001, S110
                pass
        raw_b = _eval_bytes_expr(node, state, depth + 1)
        if raw_b is not None:
            try:
                return _bounded_str(raw_b.decode("utf-8"))
            except UnicodeDecodeError:
                return None
    return _eval_str_method(node, state, depth + 1)


def _eval_joined_str(node: ast.JoinedStr, state: _ScanState, depth: int) -> str | None:
    parts: list[str] = []
    for val in node.values:
        if isinstance(val, ast.Constant) and isinstance(val.value, str):
            parts.append(val.value)
        elif isinstance(val, ast.FormattedValue):
            resolved = _eval_format_arg(val.value, state, depth + 1)
            if resolved is None:
                return None
            parts.append(str(resolved))
        else:
            return None
    return _bounded_str("".join(parts))


def _eval_str_expr(node: ast.AST, state: _ScanState, depth: int = 0) -> str | None:
    if depth > _MAX_AST_FOLD_DEPTH:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _bounded_str(node.value)
    if isinstance(node, ast.Name):
        return _bounded_str(state.str_env.get(node.id))
    if isinstance(node, ast.BinOp):
        return _eval_str_binop(node, state, depth + 1)
    if isinstance(node, ast.JoinedStr):
        return _eval_joined_str(node, state, depth + 1)
    if isinstance(node, ast.Subscript):
        base = _eval_str_expr(node.value, state, depth + 1)
        sl = _eval_slice(node.slice, depth + 1)
        if base is not None and sl is not None:
            try:
                return _bounded_str(base[sl])
            except IndexError:
                return None
        return None
    if isinstance(node, ast.Call):
        return _eval_str_call(node, state, depth + 1)
    return None
