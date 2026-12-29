"""AST-Based TDD_THEATER Detector & Automated PBT Harness Synthesizer.

Detects hollow, tautological, brittle, or mock-only tests ("TDD theater") using
pure-stdlib Python AST analysis and rewrites flagged tests into executable
property-based testing (PBT) harnesses backed by ``generate_value`` and
``pgs_shrink``.
"""

from __future__ import annotations

import ast
import builtins
from dataclasses import dataclass
from typing import Any

from fractalpus.neuro_pbt.synthesizer import (
    InvariantSpec,
    parse_module_functions,
    synthesize_invariants,
)

_BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins))

_MOCK_FACTORY_NAMES: frozenset[str] = frozenset(
    {"Mock", "MagicMock", "AsyncMock", "NonCallableMock", "NonCallableMagicMock"}
)

_PATCH_NAMES: frozenset[str] = frozenset({"patch"})

_MOCK_ASSERT_METHODS: frozenset[str] = frozenset(
    {
        "assert_called",
        "assert_called_once",
        "assert_called_with",
        "assert_called_once_with",
        "assert_any_call",
        "assert_has_calls",
        "assert_not_called",
    }
)

_MONKEYPATCH_ENV_METHODS: frozenset[str] = frozenset(
    {"setenv", "delenv", "chdir", "syspath_prepend"}
)

_UNITTEST_ASSERT_METHODS: frozenset[str] = frozenset(
    {
        "assertEqual",
        "assertNotEqual",
        "assertTrue",
        "assertFalse",
        "assertIs",
        "assertIsNot",
        "assertIsNone",
        "assertIsNotNone",
        "assertIn",
        "assertNotIn",
        "assertIsInstance",
        "assertNotIsInstance",
        "assertGreater",
        "assertGreaterEqual",
        "assertLess",
        "assertLessEqual",
        "assertAlmostEqual",
        "assertNotAlmostEqual",
        "assertCountEqual",
        "assertDictEqual",
        "assertListEqual",
        "assertSetEqual",
        "assertTupleEqual",
        "assertSequenceEqual",
    }
)

_SAFE_PURE_BUILTINS: frozenset[str] = frozenset(
    {
        "abs",
        "all",
        "any",
        "bool",
        "dict",
        "float",
        "frozenset",
        "int",
        "len",
        "list",
        "max",
        "min",
        "round",
        "set",
        "sorted",
        "str",
        "sum",
        "tuple",
    }
)

_STATIC_PIN_NAME_TOKENS: frozenset[str] = frozenset(
    {
        "registry",
        "registries",
        "export",
        "exports",
        "skill",
        "skills",
        "handler",
        "handlers",
        "route",
        "routes",
        "tool",
        "tools",
        "agent",
        "agents",
        "command",
        "commands",
        "plugin",
        "plugins",
        "manifest",
    }
)

_INVARIANT_PRIORITY: dict[str, int] = {
    "round_trip": 100,
    "idempotence": 90,
    "monotonicity": 85,
    "commutativity": 80,
    "permutation_invariance": 75,
    "length_preservation": 70,
    "metamorphic": 65,
    "non_negativity": 50,
    "boundedness": 45,
    "type_contract": 30,
    "totality": 20,
}

_INVERSE_KEYWORDS: tuple[str, ...] = (
    "encode",
    "decode",
    "serialize",
    "deserialize",
    "compress",
    "decompress",
    "to_dict",
    "from_dict",
    "to_json",
    "from_json",
    "pack",
    "unpack",
    "parse",
    "format",
    "dumps",
    "loads",
    "encrypt",
    "decrypt",
    "marshal",
    "unmarshal",
    "freeze",
    "thaw",
    "round_trip",
    "roundtrip",
)

_IDEMPOTENT_KEYWORDS: tuple[str, ...] = (
    "normalize",
    "canonicalize",
    "dedup",
    "deduplicate",
    "unique",
    "clean",
    "sanitize",
    "trim",
    "strip",
    "clamp",
    "idempoten",
)

_MONOTONIC_KEYWORDS: tuple[str, ...] = (
    "sort",
    "monotonic",
    "non_decreasing",
    "ordered",
)

_PERMUTATION_KEYWORDS: tuple[str, ...] = (
    "sum",
    "mean",
    "median",
    "count",
    "total",
    "permut",
)

_COMMUTATIVE_KEYWORDS: tuple[str, ...] = (
    "add",
    "mul",
    "multiply",
    "merge",
    "union",
    "intersect",
    "gcd",
    "lcm",
    "commut",
)

_LENGTH_KEYWORDS: tuple[str, ...] = (
    "reverse",
    "shuffle",
    "invert",
    "negate",
    "length",
)

_IGNORED_HINT_NAMES: frozenset[str] = frozenset(
    {
        "self",
        "cls",
        "pytest",
        "unittest",
        "mock",
        "monkeypatch",
        "tmp_path",
        "capsys",
        "caplog",
        "patch",
        "Mock",
        "MagicMock",
        "AsyncMock",
        "NonCallableMock",
        "NonCallableMagicMock",
        "Path",
        "sys",
        "os",
        "re",
        "json",
        "math",
        "random",
        "copy",
        "importlib",
    }
)

_VALID_INVARIANTS: frozenset[str] = frozenset(
    {
        "round_trip",
        "idempotence",
        "monotonicity",
        "permutation_invariance",
        "commutativity",
        "length_preservation",
        "metamorphic",
        "totality",
        "non_negativity",
    }
)


@dataclass(frozen=True)
class TheaterFinding:
    """A single TDD_THEATER finding detected inside a test function."""

    test_name: str
    kind: str
    lineno: int
    end_lineno: int
    reason: str
    target_hints: tuple[str, ...] = ()
    inferred_invariant: str = "totality"
    filename: str = "<test>"
    class_name: str | None = None

    @property
    def qualified_name(self) -> str:
        if self.class_name:
            return f"{self.class_name}.{self.test_name}"
        return self.test_name

    def to_dict(self) -> dict[str, Any]:
        return {
            "test_name": self.test_name,
            "class_name": self.class_name,
            "kind": self.kind,
            "lineno": self.lineno,
            "end_lineno": self.end_lineno,
            "reason": self.reason,
            "target_hints": list(self.target_hints),
            "inferred_invariant": self.inferred_invariant,
            "filename": self.filename,
        }


@dataclass(frozen=True)
class TheaterAuditReport:
    """Aggregate audit report for a Python test source file."""

    filename: str
    total_tests: int
    findings: tuple[TheaterFinding, ...]
    theater_test_names: tuple[str, ...]
    clean_test_names: tuple[str, ...]

    @property
    def has_theater(self) -> bool:
        return bool(self.findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "total_tests": self.total_tests,
            "has_theater": self.has_theater,
            "findings": [f.to_dict() for f in self.findings],
            "theater_test_names": list(self.theater_test_names),
            "clean_test_names": list(self.clean_test_names),
        }


@dataclass(frozen=True)
class PBTRewriteResult:
    """Result of rewriting TDD_THEATER tests into executable PBT harnesses."""

    rewritten_source: str
    audit: TheaterAuditReport
    rewritten_tests: tuple[str, ...]
    invariant_kinds: dict[str, str]
    syntax_valid: bool
    rewritten_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "rewritten_source": self.rewritten_source,
            "audit": self.audit.to_dict(),
            "rewritten_tests": list(self.rewritten_tests),
            "invariant_kinds": dict(self.invariant_kinds),
            "syntax_valid": self.syntax_valid,
            "rewritten_count": self.rewritten_count,
        }


@dataclass(frozen=True)
class _TestNodeInfo:
    node: ast.FunctionDef | ast.AsyncFunctionDef
    test_name: str
    class_name: str | None
    start_lineno: int
    end_lineno: int
    indent: int


def _iter_test_nodes(tree: ast.Module) -> list[_TestNodeInfo]:
    items: list[_TestNodeInfo] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith(
            "test_"
        ):
            start_line = min(
                [stmt.lineno, *(dec.lineno for dec in stmt.decorator_list)]
            )
            items.append(
                _TestNodeInfo(
                    node=stmt,
                    test_name=stmt.name,
                    class_name=None,
                    start_lineno=start_line,
                    end_lineno=stmt.end_lineno or stmt.lineno,
                    indent=stmt.col_offset,
                )
            )
        elif isinstance(stmt, ast.ClassDef) and stmt.name.startswith("Test"):
            for member in stmt.body:
                if isinstance(
                    member, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and member.name.startswith("test_"):
                    start_line = min(
                        [member.lineno, *(dec.lineno for dec in member.decorator_list)]
                    )
                    items.append(
                        _TestNodeInfo(
                            node=member,
                            test_name=member.name,
                            class_name=stmt.name,
                            start_lineno=start_line,
                            end_lineno=member.end_lineno or member.lineno,
                            indent=member.col_offset,
                        )
                    )
    return items


def _call_target_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _dotted_name(node: ast.expr) -> str | None:
    parts: list[str] = []
    cur: ast.expr = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _is_pytest_raises(call: ast.Call) -> bool:
    dotted = _dotted_name(call.func)
    if dotted in {"pytest.raises", "raises"}:
        return True
    if isinstance(call.func, ast.Attribute) and call.func.attr in {
        "assertRaises",
        "assertRaisesRegex",
    }:
        return True
    return False


def _is_mock_factory_call(call: ast.Call) -> bool:
    name = _call_target_name(call.func)
    return name in _MOCK_FACTORY_NAMES


def _is_patch_call(call: ast.Call) -> bool:
    dotted = _dotted_name(call.func)
    if not dotted:
        return False
    parts = dotted.split(".")
    if parts[-1] == "patch":
        return True
    if len(parts) >= 2 and parts[-2] == "patch" and parts[-1] in {
        "object",
        "dict",
        "multiple",
    }:
        return True
    return False


def _is_monkeypatch_setattr(call: ast.Call) -> bool:
    if isinstance(call.func, ast.Attribute) and call.func.attr in {
        "setattr",
        "delattr",
        "setitem",
        "delitem",
    }:
        if isinstance(call.func.value, ast.Name) and call.func.value.id == "monkeypatch":
            return True
    return False


def _is_monkeypatch_env_call(call: ast.Call) -> bool:
    if isinstance(call.func, ast.Attribute) and call.func.attr in _MONKEYPATCH_ENV_METHODS:
        if isinstance(call.func.value, ast.Name) and call.func.value.id == "monkeypatch":
            return True
    return False


def _is_unittest_assert_call(call: ast.Call) -> bool:
    return (
        isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "self"
        and call.func.attr in _UNITTEST_ASSERT_METHODS
    )


def _is_mock_assert_call(call: ast.Call) -> bool:
    return (
        isinstance(call.func, ast.Attribute)
        and call.func.attr in _MOCK_ASSERT_METHODS
    )


def _safe_eval_const(node: ast.expr) -> tuple[bool, Any]:
    """Safely evaluate a strictly pure constant expression."""
    if isinstance(node, ast.Constant):
        return True, node.value
    if isinstance(node, ast.List):
        vals = []
        for elt in node.elts:
            ok, v = _safe_eval_const(elt)
            if not ok:
                return False, None
            vals.append(v)
        return True, vals
    if isinstance(node, ast.Tuple):
        vals = []
        for elt in node.elts:
            ok, v = _safe_eval_const(elt)
            if not ok:
                return False, None
            vals.append(v)
        return True, tuple(vals)
    if isinstance(node, ast.Set):
        vals = []
        for elt in node.elts:
            ok, v = _safe_eval_const(elt)
            if not ok:
                return False, None
            vals.append(v)
        try:
            return True, set(vals)
        except TypeError:
            return False, None
    if isinstance(node, ast.Dict):
        out: dict[Any, Any] = {}
        for k, v in zip(node.keys, node.values):
            if k is None:
                return False, None
            okk, kv = _safe_eval_const(k)
            okv, vv = _safe_eval_const(v)
            if not (okk and okv):
                return False, None
            try:
                out[kv] = vv
            except TypeError:
                return False, None
        return True, out
    if isinstance(node, ast.UnaryOp):
        ok, operand = _safe_eval_const(node.operand)
        if not ok:
            return False, None
        try:
            if isinstance(node.op, ast.Not):
                return True, not operand
            if isinstance(node.op, ast.UAdd):
                return True, +operand
            if isinstance(node.op, ast.USub):
                return True, -operand
            if isinstance(node.op, ast.Invert):
                return True, ~operand
        except Exception:
            return False, None
        return False, None
    if isinstance(node, ast.BinOp):
        okl, left = _safe_eval_const(node.left)
        okr, right = _safe_eval_const(node.right)
        if not (okl and okr):
            return False, None
        try:
            if isinstance(node.op, ast.Add):
                return True, left + right
            if isinstance(node.op, ast.Sub):
                return True, left - right
            if isinstance(node.op, ast.Mult):
                return True, left * right
            if isinstance(node.op, ast.Div):
                return True, left / right
            if isinstance(node.op, ast.FloorDiv):
                return True, left // right
            if isinstance(node.op, ast.Mod):
                return True, left % right
            if isinstance(node.op, ast.Pow) and isinstance(right, int) and abs(right) <= 32:
                return True, left**right
            if isinstance(node.op, ast.BitOr):
                return True, left | right
            if isinstance(node.op, ast.BitAnd):
                return True, left & right
            if isinstance(node.op, ast.BitXor):
                return True, left ^ right
        except Exception:
            return False, None
        return False, None
    if isinstance(node, ast.BoolOp):
        vals = []
        for v in node.values:
            ok, val = _safe_eval_const(v)
            if not ok:
                return False, None
            vals.append(val)
        if isinstance(node.op, ast.And):
            res: Any = True
            for val in vals:
                res = val
                if not val:
                    return True, res
            return True, res
        if isinstance(node.op, ast.Or):
            res = False
            for val in vals:
                res = val
                if val:
                    return True, res
            return True, res
        return False, None
    if isinstance(node, ast.Compare):
        okl, left = _safe_eval_const(node.left)
        if not okl:
            return False, None
        for op, comp in zip(node.ops, node.comparators):
            okr, right = _safe_eval_const(comp)
            if not okr:
                return False, None
            try:
                if isinstance(op, ast.Eq):
                    ok_cmp = left == right
                elif isinstance(op, ast.NotEq):
                    ok_cmp = left != right
                elif isinstance(op, ast.Lt):
                    ok_cmp = left < right
                elif isinstance(op, ast.LtE):
                    ok_cmp = left <= right
                elif isinstance(op, ast.Gt):
                    ok_cmp = left > right
                elif isinstance(op, ast.GtE):
                    ok_cmp = left >= right
                elif isinstance(op, ast.Is):
                    ok_cmp = left is right
                elif isinstance(op, ast.IsNot):
                    ok_cmp = left is not right
                elif isinstance(op, ast.In):
                    ok_cmp = left in right
                elif isinstance(op, ast.NotIn):
                    ok_cmp = left not in right
                else:
                    return False, None
            except Exception:
                return False, None
            if not ok_cmp:
                return True, False
            left = right
        return True, True
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _SAFE_PURE_BUILTINS
        and not node.keywords
    ):
        args = []
        for arg in node.args:
            ok, v = _safe_eval_const(arg)
            if not ok:
                return False, None
            args.append(v)
        try:
            fn = getattr(builtins, node.func.id)
            return True, fn(*args)
        except Exception:
            return False, None
    return False, None


def _is_pure_expr_without_calls(node: ast.expr) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, (ast.Call, ast.Await, ast.Yield, ast.YieldFrom, ast.NamedExpr)):
            return False
    return True


def _is_tautology_expr(test: ast.expr) -> str | None:
    """Return a concise reason string if ``test`` is provably tautological."""
    ok, val = _safe_eval_const(test)
    if ok and bool(val):
        return f"constant tautology assertion: assert {ast.unparse(test)}"

    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = test.operand
        if (
            isinstance(inner, ast.Compare)
            and len(inner.ops) == 1
            and isinstance(inner.ops[0], (ast.NotEq, ast.IsNot))
            and _is_pure_expr_without_calls(inner.left)
            and ast.dump(inner.left) == ast.dump(inner.comparators[0])
        ):
            return f"reflexive negated comparison: assert {ast.unparse(test)}"

    if isinstance(test, ast.Compare) and len(test.ops) >= 1:
        all_reflexive = True
        left = test.left
        for op, right in zip(test.ops, test.comparators):
            if (
                isinstance(op, (ast.Eq, ast.Is, ast.LtE, ast.GtE))
                and _is_pure_expr_without_calls(left)
                and _is_pure_expr_without_calls(right)
                and ast.dump(left) == ast.dump(right)
            ):
                left = right
                continue
            all_reflexive = False
            break
        if all_reflexive:
            return f"reflexive tautology comparison: assert {ast.unparse(test)}"

    return None


def _is_literal_collection(node: ast.expr) -> bool:
    if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        return all(_safe_eval_const(e)[0] for e in node.elts)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {
        "set",
        "frozenset",
        "list",
        "tuple",
    }:
        return all(_safe_eval_const(a)[0] for a in node.args)
    return False


def _is_keys_call(node: ast.expr) -> bool:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return node.func.attr == "keys" and not node.args
    return False


def _is_static_pin_target(node: ast.expr) -> bool:
    name: str | None = None
    if isinstance(node, ast.Name):
        name = node.id
    elif isinstance(node, ast.Attribute):
        name = node.attr
    if not name:
        return False
    if name in {"__all__", "__version__"}:
        return True
    if name.isupper() and len(name) >= 3:
        return True
    tokens = set(name.lower().split("_"))
    return bool(tokens & _STATIC_PIN_NAME_TOKENS)


def _is_cement_pin_expr(test: ast.expr) -> str | None:
    """Return a concise reason string if ``test`` is a brittle cement-pin assertion."""
    text = ast.unparse(test)

    # 1. Static __all__ checks (equality, membership, len, set(__all__))
    for sub in ast.walk(test):
        if isinstance(sub, ast.Name) and sub.id == "__all__":
            return f"static __all__ pin: assert {text}"
        if isinstance(sub, ast.Attribute) and sub.attr == "__all__":
            return f"static __all__ pin: assert {text}"

    # 2. Hardcoded __version__ / VERSION pins
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        left, right = test.left, test.comparators[0]
        op = test.ops[0]
        for side in (left, right):
            if isinstance(side, ast.Name) and side.id in {"__version__", "VERSION"}:
                other = right if side is left else left
                if isinstance(other, ast.Constant) and isinstance(other.value, str):
                    return f"hardcoded version pin: assert {text}"
            if isinstance(side, ast.Attribute) and side.attr in {"__version__", "version", "version_info"}:
                other = right if side is left else left
                if isinstance(op, (ast.Eq, ast.In, ast.GtE, ast.LtE)) and (
                    isinstance(other, ast.Constant) or _is_literal_collection(other)
                ):
                    return f"hardcoded version pin: assert {text}"

        # 3. Literal key-set / key-list pins
        for side, other in ((left, right), (right, left)):
            if _is_keys_call(side) and _is_literal_collection(other):
                return f"literal key-set pin: assert {text}"
            if (
                isinstance(side, ast.Call)
                and isinstance(side.func, ast.Name)
                and side.func.id in {"set", "list", "sorted", "tuple", "frozenset"}
                and len(side.args) == 1
                and _is_keys_call(side.args[0])
                and _is_literal_collection(other)
            ):
                return f"literal key-set pin: assert {text}"

        # 4. len(STATIC_REGISTRY / EXPORTS / SKILLS / ALL_CAPS) == <int>
        if isinstance(op, ast.Eq):
            for side, other in ((left, right), (right, left)):
                if (
                    isinstance(side, ast.Call)
                    and isinstance(side.func, ast.Name)
                    and side.func.id == "len"
                    and len(side.args) == 1
                    and isinstance(other, ast.Constant)
                    and isinstance(other.value, int)
                    and not isinstance(other.value, bool)
                ):
                    arg = side.args[0]
                    if _is_static_pin_target(arg):
                        return f"static registry/export length pin: assert {text}"
                    if (
                        isinstance(arg, ast.Call)
                        and isinstance(arg.func, ast.Attribute)
                        and arg.func.attr == "splitlines"
                    ):
                        return f"hardcoded line-count pin: assert {text}"
                if (
                    isinstance(side, ast.Name)
                    and "line_count" in side.id.lower()
                    and isinstance(other, ast.Constant)
                    and isinstance(other.value, int)
                ):
                    return f"hardcoded line-count pin: assert {text}"

    # 5. Python version substring pin like `assert "3.10" in ...`
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.In)
        and isinstance(test.left, ast.Constant)
        and isinstance(test.left.value, str)
    ):
        val = test.left.value.strip()
        if val in {"3.8", "3.9", "3.10", "3.11", "3.12", "3.13", "3.14"}:
            return f"hardcoded python-version pin: assert {text}"

    return None


def _collect_patch_targets(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    targets: list[str] = []
    nodes: list[ast.AST] = list(fn_node.decorator_list)
    for stmt in fn_node.body:
        nodes.extend(ast.walk(stmt))
    for sub in nodes:
        if isinstance(sub, ast.Call) and _is_patch_call(sub):
            dotted = _dotted_name(sub.func) or ""
            if dotted.endswith("patch.object") and len(sub.args) >= 2:
                attr_arg = sub.args[1]
                if isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str):
                    targets.append(attr_arg.value)
            elif sub.args and isinstance(sub.args[0], ast.Constant) and isinstance(
                sub.args[0].value, str
            ):
                target_str = sub.args[0].value
                targets.append(target_str.rsplit(".", 1)[-1])
    return targets


def _extract_target_hints(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    test_name: str,
    mock_vars: set[str],
) -> tuple[str, ...]:
    hints: list[str] = []
    seen: set[str] = set()

    def _add(name: str | None) -> None:
        if not name:
            return
        if name in seen or name in _IGNORED_HINT_NAMES or name in _BUILTIN_NAMES:
            return
        if name in mock_vars or name.startswith("mock_") or name.endswith("_mock"):
            return
        if name.startswith("assert"):
            return
        seen.add(name)
        hints.append(name)

    for pt in _collect_patch_targets(fn_node):
        _add(pt)

    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Call):
            if _is_mock_factory_call(sub) or _is_patch_call(sub):
                continue
            if _is_monkeypatch_env_call(sub) or _is_monkeypatch_setattr(sub):
                continue
            if _is_pytest_raises(sub) or _is_mock_assert_call(sub) or _is_unittest_assert_call(sub):
                continue
            name = _call_target_name(sub.func)
            if name and name not in _SAFE_PURE_BUILTINS:
                _add(name)

    stripped = test_name[len("test_") :] if test_name.startswith("test_") else test_name
    if stripped:
        _add(stripped)

    return tuple(hints)


def _infer_invariant(target_hints: tuple[str, ...], test_name: str) -> str:
    tokens_text = " ".join([*target_hints, test_name]).lower()
    if any(k in tokens_text for k in _INVERSE_KEYWORDS):
        return "round_trip"
    if any(k in tokens_text for k in _IDEMPOTENT_KEYWORDS):
        return "idempotence"
    if any(k in tokens_text for k in _MONOTONIC_KEYWORDS):
        return "monotonicity"
    if any(k in tokens_text for k in _COMMUTATIVE_KEYWORDS):
        return "commutativity"
    if any(k in tokens_text for k in _PERMUTATION_KEYWORDS):
        return "permutation_invariance"
    if any(k in tokens_text for k in _LENGTH_KEYWORDS):
        return "length_preservation"
    if "metamorphic" in tokens_text:
        return "metamorphic"
    return "totality"


def _analyze_mock_usage(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[bool, set[str], set[str]]:
    """Return ``(uses_mocking, mock_vars, patched_names)`` for ``fn_node``."""
    uses_mocking = False
    mock_vars: set[str] = set()
    patched_names: set[str] = set()

    # Check decorators for @patch(...)
    non_dict_patch_count = 0
    for dec in fn_node.decorator_list:
        if isinstance(dec, ast.Call) and _is_patch_call(dec):
            dotted = _dotted_name(dec.func) or ""
            uses_mocking = True
            if not dotted.endswith("patch.dict"):
                non_dict_patch_count += 1
            for pt in _collect_patch_targets(fn_node):
                patched_names.add(pt)

    # Trailing positional args injected by @patch decorators
    pos_args = [a.arg for a in fn_node.args.args if a.arg not in {"self", "cls"}]
    if non_dict_patch_count > 0 and pos_args:
        for param_name in pos_args[-non_dict_patch_count:]:
            mock_vars.add(param_name)

    # Walk body for mock construction, patch(), monkeypatch.setattr
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Call):
            if _is_mock_factory_call(sub) or _is_patch_call(sub) or _is_monkeypatch_setattr(sub):
                uses_mocking = True
        elif isinstance(sub, ast.With) or isinstance(sub, ast.AsyncWith):
            for item in sub.items:
                if (
                    isinstance(item.context_expr, ast.Call)
                    and (_is_patch_call(item.context_expr) or _is_mock_factory_call(item.context_expr))
                ):
                    uses_mocking = True
                    if isinstance(item.optional_vars, ast.Name):
                        mock_vars.add(item.optional_vars.id)
        elif isinstance(sub, ast.Assign):
            if isinstance(sub.value, ast.Call) and _is_mock_factory_call(sub.value):
                uses_mocking = True
                for tgt in sub.targets:
                    if isinstance(tgt, ast.Name):
                        mock_vars.add(tgt.id)
            elif isinstance(sub.value, ast.Call) and _is_mock_factory_call(sub.value):
                pass
        elif isinstance(sub, ast.AnnAssign) and sub.value is not None:
            if isinstance(sub.value, ast.Call) and _is_mock_factory_call(sub.value):
                uses_mocking = True
                if isinstance(sub.target, ast.Name):
                    mock_vars.add(sub.target.id)

    # Propagate variables directly assigned from a mock variable / attribute / call
    changed = True
    while changed:
        changed = False
        for sub in ast.walk(fn_node):
            if isinstance(sub, ast.Assign):
                if _is_mock_derived_expr(sub.value, mock_vars, patched_names):
                    for tgt in sub.targets:
                        if isinstance(tgt, ast.Name) and tgt.id not in mock_vars:
                            mock_vars.add(tgt.id)
                            changed = True

    return uses_mocking, mock_vars, patched_names


def _is_mock_derived_expr(
    node: ast.expr,
    mock_vars: set[str],
    patched_names: set[str],
) -> bool:
    """Return True if ``node`` depends only on mock objects, patched targets, or constants."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.Name):
        return node.id in mock_vars or node.id in patched_names
    if isinstance(node, ast.Attribute):
        if node.attr in {"return_value", "side_effect", "call_args", "call_count", "called"}:
            return _is_mock_derived_expr(node.value, mock_vars, patched_names)
        return _is_mock_derived_expr(node.value, mock_vars, patched_names)
    if isinstance(node, ast.Call):
        if _is_mock_factory_call(node):
            return True
        if isinstance(node.func, ast.Name) and (
            node.func.id in mock_vars or node.func.id in patched_names
        ):
            return True
        if isinstance(node.func, ast.Attribute) and _is_mock_derived_expr(
            node.func.value, mock_vars, patched_names
        ):
            return True
        return False
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_mock_derived_expr(e, mock_vars, patched_names) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            (k is None or _is_mock_derived_expr(k, mock_vars, patched_names))
            and _is_mock_derived_expr(v, mock_vars, patched_names)
            for k, v in zip(node.keys, node.values)
        )
    if isinstance(node, ast.Compare):
        return _is_mock_derived_expr(node.left, mock_vars, patched_names) and all(
            _is_mock_derived_expr(c, mock_vars, patched_names) for c in node.comparators
        )
    if isinstance(node, ast.UnaryOp):
        return _is_mock_derived_expr(node.operand, mock_vars, patched_names)
    if isinstance(node, ast.BinOp):
        return _is_mock_derived_expr(node.left, mock_vars, patched_names) and _is_mock_derived_expr(
            node.right, mock_vars, patched_names
        )
    if isinstance(node, ast.Subscript):
        return _is_mock_derived_expr(node.value, mock_vars, patched_names) and _is_mock_derived_expr(
            node.slice, mock_vars, patched_names
        )
    return False


def _audit_single_test(info: _TestNodeInfo, filename: str) -> TheaterFinding | None:
    fn_node = info.node
    asserts = [sub for sub in ast.walk(fn_node) if isinstance(sub, ast.Assert)]
    raises_checks = [
        sub for sub in ast.walk(fn_node) if isinstance(sub, ast.Call) and _is_pytest_raises(sub)
    ]
    unittest_asserts = [
        sub
        for sub in ast.walk(fn_node)
        if isinstance(sub, ast.Call) and _is_unittest_assert_call(sub)
    ]
    mock_asserts = [
        sub
        for sub in ast.walk(fn_node)
        if isinstance(sub, ast.Call) and _is_mock_assert_call(sub)
    ]

    uses_mocking, mock_vars, patched_names = _analyze_mock_usage(fn_node)
    hints = _extract_target_hints(fn_node, info.test_name, mock_vars)
    invariant = _infer_invariant(hints, info.test_name)

    # 1. Empty test: no assertions, no pytest.raises, no unittest/mock asserts
    if not asserts and not raises_checks and not unittest_asserts and not mock_asserts:
        return TheaterFinding(
            test_name=info.test_name,
            kind="empty_test",
            lineno=info.start_lineno,
            end_lineno=info.end_lineno,
            reason="test contains no assertions or pytest.raises checks",
            target_hints=hints,
            inferred_invariant=invariant,
            filename=filename,
            class_name=info.class_name,
        )

    has_real_raises = bool(raises_checks)
    has_real_unittest_assert = any(
        not all(
            _is_mock_derived_expr(arg, mock_vars, patched_names)
            for arg in call.args
        )
        for call in unittest_asserts
    )
    has_substantive_assert = any(
        _is_tautology_expr(a_node.test) is None
        and (
            not uses_mocking
            or not _is_mock_derived_expr(a_node.test, mock_vars, patched_names)
        )
        for a_node in asserts
    )

    # 2. Tautology assertion check (only if no substantive behavioral assertions exist)
    if not (has_substantive_assert or has_real_raises or has_real_unittest_assert):
        for a_node in asserts:
            taut_reason = _is_tautology_expr(a_node.test)
            if taut_reason is not None:
                return TheaterFinding(
                    test_name=info.test_name,
                    kind="tautology_assert",
                    lineno=info.start_lineno,
                    end_lineno=info.end_lineno,
                    reason=taut_reason,
                    target_hints=hints,
                    inferred_invariant=invariant,
                    filename=filename,
                    class_name=info.class_name,
                )

    # 3. Cement pin check
    for a_node in asserts:
        pin_reason = _is_cement_pin_expr(a_node.test)
        if pin_reason is not None:
            return TheaterFinding(
                test_name=info.test_name,
                kind="cement_pin",
                lineno=info.start_lineno,
                end_lineno=info.end_lineno,
                reason=pin_reason,
                target_hints=hints,
                inferred_invariant=invariant,
                filename=filename,
                class_name=info.class_name,
            )

    # 4. Mock tautology check
    if uses_mocking:
        has_real_assert = any(
            not _is_mock_derived_expr(a_node.test, mock_vars, patched_names)
            for a_node in asserts
        )
        if not (has_real_assert or has_real_raises or has_real_unittest_assert):
            reason = (
                "mock-only assertions (assert_called*/return_value) without verifying real behavior"
                if mock_asserts
                else "asserts only mocked return values or mock attributes without exercising real target"
            )
            return TheaterFinding(
                test_name=info.test_name,
                kind="mock_tautology",
                lineno=info.start_lineno,
                end_lineno=info.end_lineno,
                reason=reason,
                target_hints=hints,
                inferred_invariant=invariant,
                filename=filename,
                class_name=info.class_name,
            )

    return None


def detect_tdd_theater(source: str, *, filename: str = "<test>") -> TheaterAuditReport:
    """Audit Python test source for TDD_THEATER patterns using pure AST analysis."""
    tree = ast.parse(source, filename=filename)
    test_nodes = _iter_test_nodes(tree)

    findings: list[TheaterFinding] = []
    theater_names: list[str] = []
    clean_names: list[str] = []

    for info in test_nodes:
        finding = _audit_single_test(info, filename)
        if finding is not None:
            findings.append(finding)
            theater_names.append(info.test_name)
        else:
            clean_names.append(info.test_name)

    return TheaterAuditReport(
        filename=filename,
        total_tests=len(test_nodes),
        findings=tuple(findings),
        theater_test_names=tuple(theater_names),
        clean_test_names=tuple(clean_names),
    )


def _select_spec_for_finding(
    finding: TheaterFinding,
    target_module_source: str | None,
) -> tuple[InvariantSpec | None, str]:
    """Select the best matching InvariantSpec and invariant kind for ``finding``."""
    if target_module_source is None:
        return None, finding.inferred_invariant

    _, profiles = parse_module_functions(target_module_source)
    if not profiles:
        return None, finding.inferred_invariant

    synth = synthesize_invariants(target_module_source, use_jev=False)
    specs = list(synth.specs)
    if not specs:
        return None, finding.inferred_invariant

    hints_lower = {h.lower() for h in finding.target_hints}

    def _matches_hint(spec: InvariantSpec) -> bool:
        return any(fn.lower() in hints_lower for fn in spec.target_functions)

    def _sort_key(spec: InvariantSpec) -> tuple[int, int, int, float]:
        hint_hit = 1 if _matches_hint(spec) else 0
        inv_hit = 1 if spec.kind == finding.inferred_invariant else 0
        prio = _INVARIANT_PRIORITY.get(spec.kind, 10)
        return (hint_hit, inv_hit, prio, spec.confidence)

    best = max(specs, key=_sort_key)
    chosen_kind = best.kind if best.kind in _VALID_INVARIANTS else "totality"
    if chosen_kind == "round_trip" and len(best.target_functions) < 2:
        chosen_kind = "totality"
    return best, chosen_kind


def _default_param_types_for_kind(kind: str, hints: tuple[str, ...]) -> dict[str, str]:
    hints_text = " ".join(hints).lower()
    if kind in {"monotonicity", "permutation_invariance", "length_preservation"}:
        return {"items": "list[int]"}
    if kind == "commutativity":
        return {"a": "int", "b": "int"}
    if kind == "round_trip":
        return {"x": "str"}
    if kind == "idempotence":
        if any(tok in hints_text for tok in ("str", "text", "strip", "trim", "clean", "sanitize", "normalize")):
            return {"x": "str"}
        return {"x": "int"}
    return {"x": "int"}


def _infer_target_functions_without_source(
    finding: TheaterFinding,
    kind: str,
) -> tuple[str, ...]:
    candidates = [
        h
        for h in finding.target_hints
        if h.isidentifier() and not h.startswith("test_") and h != finding.test_name
    ]
    if not candidates:
        stripped = finding.test_name[len("test_") :] if finding.test_name.startswith("test_") else finding.test_name
        if stripped and stripped.isidentifier():
            candidates = [stripped]
        else:
            candidates = ["target_fn"]
    if kind == "round_trip" and len(candidates) >= 2:
        return (candidates[0], candidates[1])
    return (candidates[0],)


def _render_invariant_check_lines(
    kind: str,
    target_fns: tuple[str, ...],
    param_names: list[str],
    expected_raises: tuple[str, ...],
) -> list[str]:
    """Emit Python statements for ``_violates(_cand)`` inside the generated test."""
    lines: list[str] = [
        "def _violates(_cand):",
        f"    _expected_raises = {expected_raises!r}",
        "    if not isinstance(_cand, dict):",
        "        return False",
    ]
    if param_names:
        lines.extend(
            [
                f"    _required_params = {tuple(param_names)!r}",
                "    if not all(_k in _cand for _k in _required_params):",
                "        return False",
                "    for _k, _et in _expected_param_types.items():",
                "        if _et is float and isinstance(_cand[_k], (int, float)) and not isinstance(_cand[_k], bool):",
                "            continue",
                "        if type(_cand[_k]) is not _et:",
                "            return False",
            ]
        )
    lines.append("    try:")
    arg_exprs = ", ".join(f"_cand[{p!r}]" for p in param_names)
    first_p = param_names[0] if param_names else None

    if kind == "round_trip" and len(target_fns) >= 2 and first_p is not None:
        lines.extend(
            [
                f"        _orig = copy.deepcopy(_cand[{first_p!r}])",
                "        _call_arg = copy.deepcopy(_orig)",
                "        _encoded = _fn_0(_call_arg)",
                "        _decoded = _fn_1(_encoded)",
                "        return _decoded != _orig or _call_arg != _orig",
            ]
        )
    elif kind == "idempotence" and first_p is not None:
        lines.extend(
            [
                f"        _orig = copy.deepcopy(_cand[{first_p!r}])",
                "        _call_arg = copy.deepcopy(_orig)",
                "        _first = _fn_0(_call_arg)",
                "        _first_snap = copy.deepcopy(_first)",
                "        _second_arg = copy.deepcopy(_first_snap)",
                "        _second = _fn_0(_second_arg)",
                "        return _second != _first_snap or _call_arg != _orig or _second_arg != _first_snap",
            ]
        )
    elif kind == "monotonicity" and first_p is not None:
        lines.extend(
            [
                f"        _orig = copy.deepcopy(_cand[{first_p!r}])",
                "        _call_arg = copy.deepcopy(_orig)",
                "        _out = _fn_0(_call_arg)",
                "        return any(_out[i] > _out[i + 1] for i in range(len(_out) - 1)) or _call_arg != _orig",
            ]
        )
    elif kind == "permutation_invariance" and first_p is not None:
        lines.extend(
            [
                f"        _a_orig = list(copy.deepcopy(_cand[{first_p!r}]))",
                "        _a = copy.deepcopy(_a_orig)",
                "        _b_orig = list(reversed(_a_orig))",
                "        _b = copy.deepcopy(_b_orig)",
                "        _r1 = _fn_0(_a)",
                "        _r2 = _fn_0(_b)",
                "        return _r1 != _r2 or _a != _a_orig or _b != _b_orig",
            ]
        )
    elif kind == "commutativity" and len(param_names) >= 2:
        p1, p2 = param_names[0], param_names[1]
        lines.extend(
            [
                f"        _orig_1 = copy.deepcopy(_cand[{p1!r}])",
                f"        _orig_2 = copy.deepcopy(_cand[{p2!r}])",
                "        _a1 = copy.deepcopy(_orig_1)",
                "        _a2 = copy.deepcopy(_orig_2)",
                "        _b1 = copy.deepcopy(_orig_2)",
                "        _b2 = copy.deepcopy(_orig_1)",
                "        _r1 = _fn_0(_a1, _a2)",
                "        _r2 = _fn_0(_b1, _b2)",
                "        return _r1 != _r2 or _a1 != _orig_1 or _a2 != _orig_2 or _b1 != _orig_2 or _b2 != _orig_1",
            ]
        )
    elif kind == "length_preservation" and first_p is not None:
        lines.extend(
            [
                f"        _orig = copy.deepcopy(_cand[{first_p!r}])",
                "        _call_arg = copy.deepcopy(_orig)",
                "        _out = _fn_0(_call_arg)",
                "        return len(_out) != len(_orig) or _call_arg != _orig",
            ]
        )
    elif kind == "non_negativity":
        lines.extend(
            [
                f"        _out = _fn_0({arg_exprs})",
                "        return _out < 0",
            ]
        )
    else:
        lines.extend(
            [
                f"        _fn_0({arg_exprs})",
                "        return False",
            ]
        )

    lines.extend(
        [
            "    except Exception as _exc:",
            "        if type(_exc).__name__ in _expected_raises:",
            "            return False",
            "        return True",
        ]
    )
    return lines


def _effective_invariant_kind(
    kind: str,
    target_fns: tuple[str, ...],
    param_names: list[str],
) -> str:
    """Degrade invariants honestly when resolved targets or params cannot satisfy them."""
    if kind not in _VALID_INVARIANTS:
        return "totality"
    if kind == "round_trip" and (len(target_fns) < 2 or not param_names):
        return "totality"
    if kind == "commutativity" and len(param_names) < 2:
        return "totality"
    if (
        kind in {"idempotence", "monotonicity", "permutation_invariance", "length_preservation"}
        and not param_names
    ):
        return "totality"
    return kind


def _synthesize_pbt_function(
    info: _TestNodeInfo,
    finding: TheaterFinding,
    spec: InvariantSpec | None,
    chosen_kind: str,
    *,
    target_module_name: str | None,
    trials: int,
    seed: int,
) -> tuple[str, str]:
    """Render a single executable pytest PBT test function replacing ``finding``."""
    indent = " " * info.indent
    sig_params = "self" if info.class_name else ""

    if spec is not None:
        target_fns = tuple(spec.target_functions)
        param_types = dict(spec.param_types)
        expected_raises = tuple(spec.metadata.get("expected_raises", ()))
    else:
        target_fns = _infer_target_functions_without_source(finding, chosen_kind)
        param_types = _default_param_types_for_kind(chosen_kind, finding.target_hints)
        expected_raises = ()

    param_names = list(param_types.keys())
    fn_label = " / ".join(target_fns)
    effective_kind = _effective_invariant_kind(chosen_kind, target_fns, param_names)

    body: list[str] = [
        f"def {info.test_name}({sig_params}):",
        f'    """Auto-rewritten from {finding.kind} TDD_THEATER into {effective_kind} PBT."""',
        "    import copy",
        "    import random",
        "    from fractalpus.neuro_pbt.counterexample_shrinker import pgs_shrink",
        "    from fractalpus.neuro_pbt.runner import generate_value",
    ]

    if target_module_name:
        body.append("    import importlib")
        body.append(f"    _mod = importlib.import_module({target_module_name!r})")
        for idx, fn_name in enumerate(target_fns):
            body.append(f"    _fn_{idx} = getattr(_mod, {fn_name!r})")
    else:
        for idx, fn_name in enumerate(target_fns):
            body.append(f"    _fn_{idx} = globals()[{fn_name!r}]")

    body.append("    _expected_param_types = {}")
    body.append("")
    for line in _render_invariant_check_lines(
        effective_kind, target_fns, param_names, expected_raises
    ):
        body.append(f"    {line}")

    body.extend(
        [
            "",
            f"    _param_types = {param_types!r}",
            f"    _rng = random.Random({int(seed)})",
            "    _checked = 0",
            f"    for _trial in range({int(trials)}):",
            "        _size = min(32, 2 + _trial // 2)",
            "        _inputs = {",
            "            _p: generate_value(_t, _rng, size=_size)",
            "            for _p, _t in _param_types.items()",
            "        }",
            "        if _violates(_inputs):",
            "            _expected_param_types.update({_p: type(_v) for _p, _v in _inputs.items()})",
            "            _shrink_res = pgs_shrink(_inputs, _violates)",
            "            raise AssertionError(",
            f'                f"PBT invariant {effective_kind!r} failed for {fn_label!r}: "',
            '                f"minimal_counterexample={_shrink_res.minimal_counterexample!r} "',
            '                f"(shrink_steps={_shrink_res.shrink_steps})"',
            "            )",
            "        _checked += 1",
            f"    assert _checked == {int(trials)}",
        ]
    )

    return "\n".join(f"{indent}{line}" if line else "" for line in body), effective_kind


def _record_rewrite_telemetry(
    audit: TheaterAuditReport,
    rewritten_tests: tuple[str, ...],
    invariant_kinds: dict[str, str],
    syntax_valid: bool,
) -> None:
    rewritten_count = len(rewritten_tests)
    effective = rewritten_count > 0 and syntax_valid
    try:
        from fractalpus.octopus_ledger import record_organ_activation

        record_organ_activation(
            "neuro_pbt.theater_to_pbt_rewriter",
            phase="pre_tool_use",
            invoked=True,
            effective=effective,
            provenance="live_execution",
            detail={
                "surface": "pre_tool_use",
                "event": "theater_to_pbt_rewrite",
                "findings_count": len(audit.findings),
                "rewritten_count": rewritten_count,
            },
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": "neuro_pbt.theater_to_pbt_rewriter",
                "identified_consumer": "fractalpus.neuro_pbt.runner",
                "activation_mechanism": "theater_to_pbt_rewrite",
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                "crashed": False,
                "behavioral_delta": (
                    {
                        "before": len(audit.theater_test_names),
                        "after": max(0, len(audit.theater_test_names) - rewritten_count),
                        "rewritten_tests": list(rewritten_tests),
                        "invariant_kinds": dict(invariant_kinds),
                    }
                    if effective
                    else {}
                ),
            },
        )
    except Exception:
        pass


def rewrite_theater_test(
    source: str,
    finding: TheaterFinding,
    *,
    target_module_source: str | None = None,
    target_module_name: str | None = None,
    trials: int = 40,
    seed: int = 42,
    record_telemetry: bool = True,
    verify_with_ach: bool = False,
) -> PBTRewriteResult:
    """Rewrite a single flagged ``TheaterFinding`` into an executable PBT test."""
    audit = detect_tdd_theater(source, filename=finding.filename)
    tree = ast.parse(source, filename=finding.filename)
    test_nodes = _iter_test_nodes(tree)

    target_info: _TestNodeInfo | None = None
    # 1. Exact (class_name, test_name, start_lineno, end_lineno) match
    for info in test_nodes:
        if (
            info.class_name == finding.class_name
            and info.test_name == finding.test_name
            and info.start_lineno == finding.lineno
            and info.end_lineno == finding.end_lineno
        ):
            target_info = info
            break
    # 2. If finding.class_name is None, allow unique exact span match across classes
    if target_info is None and finding.class_name is None:
        span_matches = [
            info
            for info in test_nodes
            if info.test_name == finding.test_name
            and info.start_lineno == finding.lineno
            and info.end_lineno == finding.end_lineno
        ]
        if len(span_matches) == 1:
            target_info = span_matches[0]
    # 3. For shifted/stale line numbers, never match across different classes;
    #    require a unique same-class match that is still theater of the same kind.
    if target_info is None:
        name_matches = [
            info
            for info in test_nodes
            if info.class_name == finding.class_name and info.test_name == finding.test_name
        ]
        if len(name_matches) == 1:
            candidate = name_matches[0]
            reaudit_finding = _audit_single_test(candidate, finding.filename)
            if reaudit_finding is not None and reaudit_finding.kind == finding.kind:
                target_info = candidate

    if target_info is None:
        syntax_valid = True
        try:
            ast.parse(source)
        except SyntaxError:
            syntax_valid = False
        if record_telemetry:
            _record_rewrite_telemetry(audit, (), {}, syntax_valid)
        return PBTRewriteResult(
            rewritten_source=source,
            audit=audit,
            rewritten_tests=(),
            invariant_kinds={},
            syntax_valid=syntax_valid,
            rewritten_count=0,
        )

    spec, chosen_kind = _select_spec_for_finding(finding, target_module_source)
    replacement, effective_kind = _synthesize_pbt_function(
        target_info,
        finding,
        spec,
        chosen_kind,
        target_module_name=target_module_name,
        trials=trials,
        seed=seed,
    )

    lines = source.splitlines(keepends=False)
    new_lines = (
        lines[: target_info.start_lineno - 1]
        + replacement.splitlines()
        + lines[target_info.end_lineno :]
    )
    rewritten_source = "\n".join(new_lines)
    if source.endswith("\n"):
        rewritten_source += "\n"

    syntax_valid = True
    try:
        ast.parse(rewritten_source)
    except SyntaxError:
        syntax_valid = False

    result_key = (
        f"{target_info.class_name}.{target_info.test_name}"
        if target_info.class_name
        else target_info.test_name
    )
    rewritten_tests = (result_key,)
    invariant_kinds = {result_key: effective_kind}
    if record_telemetry:
        _record_rewrite_telemetry(audit, rewritten_tests, invariant_kinds, syntax_valid)

    if verify_with_ach and target_module_source is not None:
        from fractalpus.neuro_pbt.ach_mutation_synthesizer import synthesize_ach_mutation_pbt

        ach_result = synthesize_ach_mutation_pbt(
            target_module_source,
            module_name=target_module_name or "target_module",
            trials=trials,
            seed=seed,
        )
        if record_telemetry:
            from fractalpus.octopus_ledger import record_organ_activation

            effective = bool(ach_result.passed_all_gates and syntax_valid)
            record_organ_activation(
                "neuro_pbt.theater_to_pbt_rewriter.ach_verify",
                phase="pre_tool_use",
                invoked=True,
                effective=effective,
                provenance="live_execution",
                detail={
                    "surface": "pre_tool_use",
                    "event": "rewrite_theater_test_ach_verify",
                    "rewritten_tests": list(rewritten_tests),
                    "mutation_kill_score": ach_result.witness.mutation_kill_score,
                    "holdout_kill_score": ach_result.witness.holdout_kill_score,
                    "passed_all_gates": ach_result.passed_all_gates,
                },
                decision_contract={
                    "schema_version": "DecisionContractV1",
                    "producer_id": "neuro_pbt.theater_to_pbt_rewriter.ach_verify",
                    "identified_consumer": "fractalpus.neuro_pbt.theater_to_pbt_rewriter.rewrite_theater_test",
                    "activation_mechanism": "ach_mutation_gate",
                    "default_on": True,
                },
                decision_effect={
                    "schema_version": "DecisionEffectV1",
                    "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                    "crashed": False,
                    "behavioral_delta": {
                        "before": 0.0,
                        "after": ach_result.witness.mutation_kill_score,
                        "holdout_kill_score": ach_result.witness.holdout_kill_score,
                        "passed_all_gates": ach_result.passed_all_gates,
                    },
                },
            )

    return PBTRewriteResult(
        rewritten_source=rewritten_source,
        audit=audit,
        rewritten_tests=rewritten_tests,
        invariant_kinds=invariant_kinds,
        syntax_valid=syntax_valid,
        rewritten_count=1,
    )


def rewrite_test_source(
    source: str,
    *,
    filename: str = "<test>",
    target_module_source: str | None = None,
    target_module_name: str | None = None,
    trials: int = 40,
    seed: int = 42,
    record_telemetry: bool = True,
) -> PBTRewriteResult:
    """Audit test source and rewrite all flagged TDD_THEATER tests into PBT harnesses."""
    audit = detect_tdd_theater(source, filename=filename)
    if not audit.findings:
        syntax_valid = True
        try:
            ast.parse(source)
        except SyntaxError:
            syntax_valid = False
        if record_telemetry:
            _record_rewrite_telemetry(audit, (), {}, syntax_valid)
        return PBTRewriteResult(
            rewritten_source=source,
            audit=audit,
            rewritten_tests=(),
            invariant_kinds={},
            syntax_valid=syntax_valid,
            rewritten_count=0,
        )

    current_source = source
    rewritten_tests: list[str] = []
    invariant_kinds: dict[str, str] = {}

    # Rewrite in reverse line order so earlier line numbers stay exact.
    for finding in sorted(audit.findings, key=lambda f: f.lineno, reverse=True):
        single_res = rewrite_theater_test(
            current_source,
            finding,
            target_module_source=target_module_source,
            target_module_name=target_module_name,
            trials=trials,
            seed=seed,
            record_telemetry=False,
        )
        if single_res.rewritten_count > 0:
            current_source = single_res.rewritten_source
            rewritten_tests.extend(single_res.rewritten_tests)
            invariant_kinds.update(single_res.invariant_kinds)

    rewritten_tests.reverse()
    syntax_valid = True
    try:
        ast.parse(current_source)
    except SyntaxError:
        syntax_valid = False

    rewritten_tuple = tuple(rewritten_tests)
    if record_telemetry:
        _record_rewrite_telemetry(audit, rewritten_tuple, invariant_kinds, syntax_valid)

    return PBTRewriteResult(
        rewritten_source=current_source,
        audit=audit,
        rewritten_tests=rewritten_tuple,
        invariant_kinds=invariant_kinds,
        syntax_valid=syntax_valid,
        rewritten_count=len(rewritten_tuple),
    )


def rewrite_and_verify_with_ach(
    source: str,
    *,
    filename: str = "<test>",
    target_module_source: str | None = None,
    target_module_name: str | None = None,
    contract_description: str = "",
    trials: int = 25,
    seed: int = 42,
    holdout_fraction: float = 0.3,
    min_kill_score: float = 0.80,
    record_telemetry: bool = True,
) -> dict[str, Any]:
    """Rewrite TDD_THEATER tests and verify semantic mutant killing via ACH."""
    rewrite_result = rewrite_test_source(
        source,
        filename=filename,
        target_module_source=target_module_source,
        target_module_name=target_module_name,
        trials=trials,
        seed=seed,
        record_telemetry=record_telemetry,
    )

    ach_result: Any = None
    ach_witness: dict[str, Any] | None = None
    mutation_kill_score = 0.0
    holdout_kill_score = 0.0
    verified_non_theater = False

    if target_module_source is not None:
        from fractalpus.neuro_pbt.ach_mutation_synthesizer import synthesize_ach_mutation_pbt

        ach_result = synthesize_ach_mutation_pbt(
            target_module_source,
            module_name=target_module_name or "target_module",
            contract_description=contract_description,
            seed=seed,
            trials=trials,
            holdout_fraction=holdout_fraction,
            min_kill_score=min_kill_score,
        )
        ach_witness = ach_result.witness.to_dict()
        mutation_kill_score = float(ach_result.witness.mutation_kill_score)
        holdout_kill_score = float(ach_result.witness.holdout_kill_score)
        verified_non_theater = bool(ach_result.passed_all_gates and rewrite_result.syntax_valid)

    if record_telemetry:
        from fractalpus.octopus_ledger import record_organ_activation

        record_organ_activation(
            "neuro_pbt.theater_to_pbt_rewriter.ach_verify",
            phase="pre_tool_use",
            invoked=True,
            effective=verified_non_theater,
            provenance="live_execution",
            detail={
                "surface": "pre_tool_use",
                "event": "rewrite_and_verify_with_ach",
                "filename": filename,
                "rewritten_count": rewrite_result.rewritten_count,
                "verified_non_theater": verified_non_theater,
                "mutation_kill_score": mutation_kill_score,
                "holdout_kill_score": holdout_kill_score,
            },
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": "neuro_pbt.theater_to_pbt_rewriter.ach_verify",
                "identified_consumer": "fractalpus.neuro_pbt.theater_to_pbt_rewriter.rewrite_and_verify_with_ach",
                "activation_mechanism": "ach_mutation_gate",
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "claimed_state": "EFFECTIVE" if verified_non_theater else "INVOKED",
                "crashed": False,
                "behavioral_delta": {
                    "before": 0.0,
                    "after": mutation_kill_score,
                    "holdout_kill_score": holdout_kill_score,
                    "verified_non_theater": verified_non_theater,
                },
            },
        )

    return {
        "rewrite_result": rewrite_result,
        "ach_result": ach_result,
        "ach_witness": ach_witness,
        "verified_non_theater": verified_non_theater,
        "mutation_kill_score": mutation_kill_score,
        "holdout_kill_score": holdout_kill_score,
    }


__all__ = [
    "PBTRewriteResult",
    "TheaterAuditReport",
    "TheaterFinding",
    "detect_tdd_theater",
    "rewrite_and_verify_with_ach",
    "rewrite_test_source",
    "rewrite_theater_test",
]
