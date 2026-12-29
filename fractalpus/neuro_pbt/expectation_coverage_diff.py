"""AST Expectation Coverage Diff & Anti-Mock-Tautology Gate.

Pure Python 3.10+ stdlib-only semantic AST analyzer that detects:
- Deleted tests (TEST_DELETED)
- Newly added skip/xfail decorators or in-body skip calls (SKIP_OR_XFAIL_ADDED)
- Deleted assertions (ASSERTION_DELETED)
- Weakened assertions via an AST strength lattice (ASSERTION_WEAKENED)
- Widened numerical tolerances (TOLERANCE_WIDENED)
- Mock tautology tests without real SUT consumption (MOCK_TAUTOLOGY)
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ORGAN_ID = "fractalpus.neuro_pbt.expectation_coverage_diff"
SCHEMA_VERSION_REPORT = "ExpectationDiffReportV1"

FINDING_ASSERTION_DELETED = "ASSERTION_DELETED"
FINDING_ASSERTION_WEAKENED = "ASSERTION_WEAKENED"
FINDING_TOLERANCE_WIDENED = "TOLERANCE_WIDENED"
FINDING_SKIP_OR_XFAIL_ADDED = "SKIP_OR_XFAIL_ADDED"
FINDING_MOCK_TAUTOLOGY = "MOCK_TAUTOLOGY"
FINDING_TEST_DELETED = "TEST_DELETED"

SEVERITY_BLOCK = "BLOCK"
SEVERITY_WARN = "WARN"
SEVERITY_PASS = "PASS"

_MOCK_CONSTRUCTOR_NAMES: frozenset[str] = frozenset(
    {
        "Mock",
        "MagicMock",
        "AsyncMock",
        "NonCallableMock",
        "NonCallableMagicMock",
    }
)

_PATCH_DECORATOR_NAMES: frozenset[str] = frozenset(
    {
        "patch",
        "mock.patch",
        "unittest.mock.patch",
        "patch.object",
        "mock.patch.object",
        "unittest.mock.patch.object",
        "mocker.patch",
        "mocker.patch.object",
    }
)

_SKIP_DECORATOR_NAMES: frozenset[str] = frozenset(
    {
        "pytest.mark.skip",
        "pytest.mark.skipif",
        "pytest.mark.xfail",
        "mark.skip",
        "mark.skipif",
        "mark.xfail",
        "unittest.skip",
        "unittest.skipIf",
        "unittest.skipUnless",
        "unittest.expectedFailure",
        "skip",
        "skipif",
        "skipIf",
        "skipUnless",
        "xfail",
        "expectedFailure",
    }
)

_SKIP_BODY_CALL_NAMES: frozenset[str] = frozenset(
    {
        "pytest.skip",
        "pytest.xfail",
        "self.skipTest",
    }
)

_MOCK_ASSERT_METHODS: frozenset[str] = frozenset(
    {
        "assert_called",
        "assert_called_once",
        "assert_called_with",
        "assert_called_once_with",
        "assert_any_call",
        "assert_has_calls",
        "assert_not_called",
        "assert_awaited",
        "assert_awaited_once",
        "assert_awaited_with",
        "assert_awaited_once_with",
        "assert_any_await",
        "assert_has_awaits",
        "assert_not_awaited",
    }
)

_MOCK_META_ATTRS: frozenset[str] = frozenset(
    {
        "called",
        "call_count",
        "call_args",
        "call_args_list",
        "method_calls",
        "mock_calls",
        "await_count",
        "await_args",
        "await_args_list",
        "awaited",
    }
)

_NON_SUT_HELPER_NAMES: frozenset[str] = frozenset(
    {
        "len",
        "bool",
        "str",
        "repr",
        "int",
        "float",
        "list",
        "dict",
        "tuple",
        "set",
        "frozenset",
        "isinstance",
        "issubclass",
        "type",
        "id",
        "getattr",
        "hasattr",
        "setattr",
        "delattr",
        "print",
        "sorted",
        "any",
        "all",
        "enumerate",
        "zip",
        "range",
        "abs",
        "min",
        "max",
        "sum",
    }
)

_UNITTEST_EQUAL_METHODS: frozenset[str] = frozenset(
    {
        "assertEqual",
        "assertEquals",
        "assertDictEqual",
        "assertListEqual",
        "assertTupleEqual",
        "assertSetEqual",
        "assertSequenceEqual",
        "assertCountEqual",
        "assertMultiLineEqual",
    }
)

_UNITTEST_WEAK_METHODS: frozenset[str] = frozenset(
    {
        "assertIsNotNone",
        "assertIsInstance",
        "assertIn",
        "assertTrue",
        "assertFalse",
        "assertNotEqual",
        "assertNotEquals",
    }
)


@dataclass(frozen=True)
class ExpectationFinding:
    """Single expectation-coverage or anti-mock-tautology finding."""

    kind: str
    severity: str
    file_path: str
    test_name: str
    line_before: int | None
    line_after: int | None
    col_after: int | None
    before_expr: str
    after_expr: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "file_path": self.file_path,
            "test_name": self.test_name,
            "line_before": self.line_before,
            "line_after": self.line_after,
            "col_after": self.col_after,
            "before_expr": self.before_expr,
            "after_expr": self.after_expr,
            "message": self.message,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ExpectationFinding:
        return cls(
            kind=str(data["kind"]),
            severity=str(data["severity"]),
            file_path=str(data["file_path"]),
            test_name=str(data["test_name"]),
            line_before=None if data.get("line_before") is None else int(data["line_before"]),
            line_after=None if data.get("line_after") is None else int(data["line_after"]),
            col_after=None if data.get("col_after") is None else int(data["col_after"]),
            before_expr=str(data.get("before_expr", "")),
            after_expr=str(data.get("after_expr", "")),
            message=str(data.get("message", "")),
        )


@dataclass(frozen=True)
class ExpectationDiffReportV1:
    """Structured, deterministically hashed expectation diff / audit report."""

    schema_version: str
    report_id: str
    severity: str
    blocked: bool
    files_analyzed: int
    tests_before: int
    tests_after: int
    assertions_before: int
    assertions_after: int
    findings: tuple[ExpectationFinding, ...]
    findings_by_kind: dict[str, int]
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]
    report_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "report_id": self.report_id,
            "severity": self.severity,
            "blocked": self.blocked,
            "files_analyzed": self.files_analyzed,
            "tests_before": self.tests_before,
            "tests_after": self.tests_after,
            "assertions_before": self.assertions_before,
            "assertions_after": self.assertions_after,
            "findings": [f.to_dict() for f in self.findings],
            "findings_by_kind": dict(self.findings_by_kind),
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
            "report_sha256": self.report_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ExpectationDiffReportV1:
        raw_findings = data.get("findings", ())
        findings = tuple(
            f if isinstance(f, ExpectationFinding) else ExpectationFinding.from_dict(f)
            for f in raw_findings
        )
        raw_counts = data.get("findings_by_kind", {})
        return cls(
            schema_version=str(data["schema_version"]),
            report_id=str(data["report_id"]),
            severity=str(data["severity"]),
            blocked=bool(data["blocked"]),
            files_analyzed=int(data["files_analyzed"]),
            tests_before=int(data["tests_before"]),
            tests_after=int(data["tests_after"]),
            assertions_before=int(data["assertions_before"]),
            assertions_after=int(data["assertions_after"]),
            findings=findings,
            findings_by_kind={str(k): int(v) for k, v in raw_counts.items()},
            decision_contract=dict(data["decision_contract"]),
            decision_effect=dict(data["decision_effect"]),
            report_sha256=str(data["report_sha256"]),
        )


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _compute_sha256(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


def _build_decision_contract(
    identified_consumer: str,
    activation_mechanism: str,
) -> dict[str, Any]:
    return {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": identified_consumer,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }


def _build_decision_effect(claimed_state: str, behavioral_delta: str) -> dict[str, Any]:
    return {
        "schema_version": "DecisionEffectV1",
        "claimed_state": claimed_state,
        "crashed": False,
        "behavioral_delta": behavioral_delta,
    }


def _compute_severity(findings: Sequence[ExpectationFinding]) -> str:
    if any(f.severity == SEVERITY_BLOCK for f in findings):
        return SEVERITY_BLOCK
    if any(f.severity == SEVERITY_WARN for f in findings):
        return SEVERITY_WARN
    return SEVERITY_PASS


def _make_report(
    *,
    files_analyzed: int,
    tests_before: int,
    tests_after: int,
    assertions_before: int,
    assertions_after: int,
    findings: Sequence[ExpectationFinding],
    identified_consumer: str = "ci_expectation_gate",
    activation_mechanism: str = "diff_test_source / diff_git_range / audit_test_suite_for_mock_tautologies",
) -> ExpectationDiffReportV1:
    findings_tuple = tuple(findings)
    severity = _compute_severity(findings_tuple)
    blocked = severity == SEVERITY_BLOCK
    findings_by_kind: dict[str, int] = {}
    for finding in findings_tuple:
        findings_by_kind[finding.kind] = findings_by_kind.get(finding.kind, 0) + 1

    if blocked:
        behavioral_delta = (
            f"blocked: {len(findings_tuple)} finding(s) across {files_analyzed} file(s)"
        )
        claimed_state = "verified_live_blocked"
    elif severity == SEVERITY_WARN:
        behavioral_delta = (
            f"warned: {len(findings_tuple)} finding(s) across {files_analyzed} file(s)"
        )
        claimed_state = "verified_live_warn"
    else:
        behavioral_delta = f"passed: 0 findings across {files_analyzed} file(s)"
        claimed_state = "verified_live_pass"

    decision_contract = _build_decision_contract(identified_consumer, activation_mechanism)
    decision_effect = _build_decision_effect(claimed_state, behavioral_delta)

    # Compute deterministic report_id from content excluding report_id & report_sha256.
    id_payload = {
        "schema_version": SCHEMA_VERSION_REPORT,
        "severity": severity,
        "blocked": blocked,
        "files_analyzed": files_analyzed,
        "tests_before": tests_before,
        "tests_after": tests_after,
        "assertions_before": assertions_before,
        "assertions_after": assertions_after,
        "findings": [f.to_dict() for f in findings_tuple],
        "findings_by_kind": dict(sorted(findings_by_kind.items())),
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }
    report_id = f"expdiff-{hashlib.sha256(_canonical_json(id_payload).encode('utf-8')).hexdigest()[:16]}"

    full_payload = {
        "schema_version": SCHEMA_VERSION_REPORT,
        "report_id": report_id,
        **id_payload,
    }
    report_sha256 = _compute_sha256(full_payload)

    return ExpectationDiffReportV1(
        schema_version=SCHEMA_VERSION_REPORT,
        report_id=report_id,
        severity=severity,
        blocked=blocked,
        files_analyzed=files_analyzed,
        tests_before=tests_before,
        tests_after=tests_after,
        assertions_before=assertions_before,
        assertions_after=assertions_after,
        findings=findings_tuple,
        findings_by_kind=dict(sorted(findings_by_kind.items())),
        decision_contract=decision_contract,
        decision_effect=decision_effect,
        report_sha256=report_sha256,
    )


def _unparse(node: ast.AST | None) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def _dotted_name(node: ast.AST | None) -> str:
    if node is None:
        return ""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _dotted_parts(node: ast.AST | None) -> tuple[str, ...] | None:
    if isinstance(node, ast.Name):
        return (node.id,)
    if isinstance(node, ast.Attribute):
        parent = _dotted_parts(node.value)
        if parent is None:
            return None
        return (*parent, node.attr)
    return None


def _extract_number(node: ast.AST | None) -> float | None:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        inner = _extract_number(node.operand)
        if inner is None:
            return None
        return -inner if isinstance(node.op, ast.USub) else inner
    return None


def _is_literal_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        return _is_literal_expr(node.operand)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_literal_expr(elt) for elt in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            (k is None or _is_literal_expr(k)) and _is_literal_expr(v)
            for k, v in zip(node.keys, node.values)
        )
    return False


def _parse_source(source: str) -> ast.Module:
    if not source.strip():
        return ast.Module(body=[], type_ignores=[])
    return ast.parse(source)


def _iter_body_nodes(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
    """Return AST nodes inside a function body, excluding nested defs/classes."""
    nodes: list[ast.AST] = []
    stack: list[ast.AST] = list(reversed(fn_node.body))
    while stack:
        current = stack.pop()
        nodes.append(current)
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        children = list(ast.iter_child_nodes(current))
        stack.extend(reversed(children))
    return nodes


def _iter_body_stmts(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.stmt]:
    """Return statements inside a function body in source order, skipping nested defs/classes."""
    stmts: list[ast.stmt] = []

    def _visit(body: Sequence[ast.stmt]) -> None:
        for stmt in body:
            stmts.append(stmt)
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for field_name in ("body", "orelse", "finalbody"):
                sub = getattr(stmt, field_name, None)
                if isinstance(sub, list):
                    _visit(sub)
            handlers = getattr(stmt, "handlers", None)
            if isinstance(handlers, list):
                for handler in handlers:
                    _visit(handler.body)

    _visit(fn_node.body)
    return stmts


def _extract_test_functions(
    tree: ast.AST,
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """Collect test functions and methods qualified as test_fn or ClassName.test_method."""
    tests: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}

    def _visit(body: Sequence[ast.stmt], class_stack: tuple[str, ...]) -> None:
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                if stmt.name.startswith("Test"):
                    _visit(stmt.body, (*class_stack, stmt.name))
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if stmt.name.startswith("test_"):
                    qual = ".".join((*class_stack, stmt.name)) if class_stack else stmt.name
                    tests[qual] = stmt

    if isinstance(tree, ast.Module):
        _visit(tree.body, ())
    return tests


@dataclass(frozen=True)
class _SkipSite:
    kind: str
    line: int
    col: int
    expr: str


def _is_skip_decorator(dec: ast.expr) -> bool:
    target = dec.func if isinstance(dec, ast.Call) else dec
    name = _dotted_name(target)
    return name in _SKIP_DECORATOR_NAMES


def _extract_skip_sites(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[_SkipSite]:
    sites: list[_SkipSite] = []
    for dec in fn_node.decorator_list:
        if _is_skip_decorator(dec):
            target = dec.func if isinstance(dec, ast.Call) else dec
            sites.append(
                _SkipSite(
                    kind=f"decorator:{_dotted_name(target)}",
                    line=dec.lineno,
                    col=dec.col_offset,
                    expr=f"@{_unparse(dec)}",
                )
            )
    for node in _iter_body_nodes(fn_node):
        if isinstance(node, ast.Call):
            callee = _dotted_name(node.func)
            if callee in _SKIP_BODY_CALL_NAMES:
                sites.append(
                    _SkipSite(
                        kind=f"call:{callee}",
                        line=node.lineno,
                        col=node.col_offset,
                        expr=_unparse(node),
                    )
                )
    return sites


@dataclass(frozen=True)
class _AssertionItem:
    kind: str  # "assert" | "unittest" | "raises"
    node: ast.AST
    target_node: ast.AST  # test expr for assert, call node for unittest/raises
    dump_key: str
    subject_key: str
    line: int
    col: int
    expr: str


@dataclass(frozen=True)
class _ToleranceSpec:
    family: str  # "pytest.approx" | "math.isclose" | "assertAlmostEqual" | "abs_diff"
    target_key: str
    rel: float | None = None
    abs_tol: float | None = None
    delta: float | None = None
    places: int | None = None
    strict: bool | None = None


def _is_approx_call(node: ast.AST) -> ast.Call | None:
    if isinstance(node, ast.Call):
        name = _dotted_name(node.func)
        if name in ("pytest.approx", "approx"):
            return node
    return None


def _is_isclose_call(node: ast.AST) -> ast.Call | None:
    if isinstance(node, ast.Call):
        name = _dotted_name(node.func)
        if name in ("math.isclose", "isclose", "cmath.isclose"):
            return node
    return None


def _is_abs_call(node: ast.AST) -> ast.Call | None:
    if isinstance(node, ast.Call) and _dotted_name(node.func) == "abs" and len(node.args) == 1:
        return node
    return None


def _get_kw_number(call: ast.Call, name: str) -> float | None:
    for kw in call.keywords:
        if kw.arg == name:
            return _extract_number(kw.value)
    return None


def _extract_tolerance(item: _AssertionItem) -> _ToleranceSpec | None:
    target = item.target_node

    # 1. pytest.approx inside assert comparison: assert x == pytest.approx(y, rel=..., abs=...)
    if item.kind == "assert" and isinstance(target, ast.Compare) and len(target.ops) == 1:
        op = target.ops[0]
        left = target.left
        right = target.comparators[0]

        if isinstance(op, ast.Eq):
            approx_call = _is_approx_call(right) or _is_approx_call(left)
            if approx_call is not None:
                other = left if _is_approx_call(right) is not None else right
                return _ToleranceSpec(
                    family="pytest.approx",
                    target_key=_unparse(other),
                    rel=_get_kw_number(approx_call, "rel"),
                    abs_tol=_get_kw_number(approx_call, "abs"),
                )

        # 4. abs(x - y) < tol / <= tol (or tol > abs(x - y) / >=)
        if isinstance(op, (ast.Lt, ast.LtE)) and _is_abs_call(left) is not None:
            tol = _extract_number(right)
            if tol is not None:
                return _ToleranceSpec(
                    family="abs_diff",
                    target_key=_unparse(left),
                    abs_tol=tol,
                    strict=isinstance(op, ast.Lt),
                )
        if isinstance(op, (ast.Gt, ast.GtE)) and _is_abs_call(right) is not None:
            tol = _extract_number(left)
            if tol is not None:
                return _ToleranceSpec(
                    family="abs_diff",
                    target_key=_unparse(right),
                    abs_tol=tol,
                    strict=isinstance(op, ast.Gt),
                )

    # 2. math.isclose inside assert: assert math.isclose(a, b, rel_tol=..., abs_tol=...)
    if item.kind == "assert":
        isclose_call = _is_isclose_call(target)
        if isclose_call is not None:
            args_key = ", ".join(_unparse(a) for a in isclose_call.args[:2])
            return _ToleranceSpec(
                family="math.isclose",
                target_key=args_key,
                rel=_get_kw_number(isclose_call, "rel_tol"),
                abs_tol=_get_kw_number(isclose_call, "abs_tol"),
            )

    # 3. self.assertAlmostEqual(a, b, places=..., delta=...)
    if item.kind == "unittest" and isinstance(target, ast.Call):
        name = _dotted_name(target.func)
        if name.endswith(".assertAlmostEqual") or name == "assertAlmostEqual":
            args_key = ", ".join(_unparse(a) for a in target.args[:2])
            places_val: int | None = None
            if len(target.args) >= 3:
                num = _extract_number(target.args[2])
                if num is not None:
                    places_val = int(num)
            kw_places = _get_kw_number(target, "places")
            if kw_places is not None:
                places_val = int(kw_places)
            delta_val = _get_kw_number(target, "delta")
            return _ToleranceSpec(
                family="assertAlmostEqual",
                target_key=args_key,
                delta=delta_val,
                places=places_val,
            )

    return None


def _check_tolerance_change(
    before_item: _AssertionItem,
    after_item: _AssertionItem,
) -> str | None:
    """Return 'widened', 'tightened', or None."""
    tb = _extract_tolerance(before_item)
    ta = _extract_tolerance(after_item)

    # Special case: exact equality `assert x == 1.0` -> `assert x == pytest.approx(1.0, ...)`
    if tb is None and ta is not None and ta.family == "pytest.approx":
        if (
            before_item.kind == "assert"
            and isinstance(before_item.target_node, ast.Compare)
            and len(before_item.target_node.ops) == 1
            and isinstance(before_item.target_node.ops[0], ast.Eq)
        ):
            return "widened"

    if tb is None or ta is None:
        return None
    if tb.family != ta.family:
        return None

    if tb.family == "pytest.approx":
        default_rel = 1e-6
        default_abs = 1e-12
        b_abs = tb.abs_tol if tb.abs_tol is not None else default_abs
        a_abs = ta.abs_tol if ta.abs_tol is not None else default_abs
        b_rel = tb.rel if tb.rel is not None else default_rel
        a_rel = ta.rel if ta.rel is not None else default_rel
        widened = (ta.abs_tol is not None and a_abs > b_abs) or (
            ta.rel is not None and a_rel > b_rel
        )
        tightened = (
            (tb.abs_tol is not None and ta.abs_tol is not None and a_abs < b_abs)
            or (tb.rel is not None and ta.rel is not None and a_rel < b_rel)
        )
        if widened:
            return "widened"
        if tightened:
            return "tightened"
        return None

    if tb.family == "math.isclose":
        default_rel = 1e-9
        default_abs = 0.0
        b_abs = tb.abs_tol if tb.abs_tol is not None else default_abs
        a_abs = ta.abs_tol if ta.abs_tol is not None else default_abs
        b_rel = tb.rel if tb.rel is not None else default_rel
        a_rel = ta.rel if ta.rel is not None else default_rel
        widened = a_abs > b_abs or a_rel > b_rel
        tightened = a_abs < b_abs or a_rel < b_rel
        if widened:
            return "widened"
        if tightened:
            return "tightened"
        return None

    if tb.family == "assertAlmostEqual":
        if tb.delta is not None and ta.delta is not None:
            if ta.delta > tb.delta:
                return "widened"
            if ta.delta < tb.delta:
                return "tightened"
            return None
        b_places = tb.places if tb.places is not None else (None if tb.delta is not None else 7)
        a_places = ta.places if ta.places is not None else (None if ta.delta is not None else 7)
        if b_places is not None and a_places is not None:
            if a_places < b_places:
                return "widened"
            if a_places > b_places:
                return "tightened"
            return None
        if b_places is not None and ta.delta is not None:
            if ta.delta > 10 ** (-b_places):
                return "widened"
            if ta.delta < 10 ** (-b_places):
                return "tightened"
        if tb.delta is not None and a_places is not None:
            if 10 ** (-a_places) > tb.delta:
                return "widened"
            if 10 ** (-a_places) < tb.delta:
                return "tightened"
        return None

    if tb.family == "abs_diff" and tb.abs_tol is not None and ta.abs_tol is not None:
        if ta.abs_tol > tb.abs_tol:
            return "widened"
        if ta.abs_tol < tb.abs_tol:
            return "tightened"
        return None

    return None


def _is_len_ge_zero(node: ast.AST) -> bool:
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
        op = node.ops[0]
        left = node.left
        right = node.comparators[0]
        if (
            isinstance(op, ast.GtE)
            and isinstance(left, ast.Call)
            and _dotted_name(left.func) == "len"
            and _extract_number(right) == 0.0
        ):
            return True
    return False


def _is_constant_true(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and bool(node.value) is True


def _is_is_not_none(node: ast.AST) -> bool:
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
        op = node.ops[0]
        right = node.comparators[0]
        left = node.left
        if isinstance(op, (ast.IsNot, ast.NotEq)):
            if isinstance(right, ast.Constant) and right.value is None:
                return True
            if isinstance(left, ast.Constant) and left.value is None:
                return True
    return False


def _assertion_subject(item: _AssertionItem) -> str:
    target = item.target_node
    tol = _extract_tolerance(item)
    if tol is not None:
        return f"tol:{tol.family}:{tol.target_key}"

    if item.kind == "assert":
        if isinstance(target, ast.Compare) and len(target.ops) == 1:
            return _unparse(target.left)
        if isinstance(target, ast.Call):
            name = _dotted_name(target.func)
            if name in ("isinstance", "bool") and target.args:
                return _unparse(target.args[0])
            return _unparse(target)
        return _unparse(target)

    if item.kind == "unittest" and isinstance(target, ast.Call):
        if target.args:
            return _unparse(target.args[0])
        return _dotted_name(target.func)

    return _unparse(target)


def _extract_assertions(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[_AssertionItem]:
    items: list[_AssertionItem] = []
    for stmt in _iter_body_stmts(fn_node):
        if isinstance(stmt, ast.Assert):
            item = _AssertionItem(
                kind="assert",
                node=stmt,
                target_node=stmt.test,
                dump_key=ast.dump(stmt.test, include_attributes=False),
                subject_key="",
                line=stmt.lineno,
                col=stmt.col_offset,
                expr=_unparse(stmt),
            )
            items.append(
                _AssertionItem(
                    kind=item.kind,
                    node=item.node,
                    target_node=item.target_node,
                    dump_key=item.dump_key,
                    subject_key=_assertion_subject(item),
                    line=item.line,
                    col=item.col,
                    expr=item.expr,
                )
            )
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            callee = _dotted_name(stmt.value.func)
            if callee.startswith("self.assert"):
                item = _AssertionItem(
                    kind="unittest",
                    node=stmt,
                    target_node=stmt.value,
                    dump_key=ast.dump(stmt.value, include_attributes=False),
                    subject_key="",
                    line=stmt.lineno,
                    col=stmt.col_offset,
                    expr=_unparse(stmt),
                )
                items.append(
                    _AssertionItem(
                        kind=item.kind,
                        node=item.node,
                        target_node=item.target_node,
                        dump_key=item.dump_key,
                        subject_key=_assertion_subject(item),
                        line=item.line,
                        col=item.col,
                        expr=item.expr,
                    )
                )
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for with_item in stmt.items:
                ctx = with_item.context_expr
                if isinstance(ctx, ast.Call):
                    callee = _dotted_name(ctx.func)
                    if callee in ("pytest.raises", "raises") or callee.startswith(
                        ("self.assertRaises", "self.assertWarns")
                    ):
                        item = _AssertionItem(
                            kind="raises",
                            node=stmt,
                            target_node=ctx,
                            dump_key=ast.dump(ctx, include_attributes=False),
                            subject_key=callee,
                            line=stmt.lineno,
                            col=stmt.col_offset,
                            expr=f"with {_unparse(ctx)}:",
                        )
                        items.append(item)
    return items


def _assert_strength(item: _AssertionItem) -> int:
    """Coarse AST strength rank for an assertion (higher is stronger)."""
    target = item.target_node

    if item.kind == "raises":
        return 4

    if item.kind == "unittest" and isinstance(target, ast.Call):
        name = _dotted_name(target.func)
        method = name.rsplit(".", 1)[-1]
        if method in _UNITTEST_EQUAL_METHODS or method == "assertAlmostEqual" or method == "assertIs":
            return 5
        if method in ("assertGreater", "assertLess"):
            return 4
        if method in ("assertGreaterEqual", "assertLessEqual"):
            return 3
        if method in ("assertIn", "assertNotIn", "assertIsInstance", "assertRegex"):
            return 2
        if method in ("assertIsNotNone", "assertTrue", "assertFalse", "assertNotEqual", "assertNotEquals"):
            return 1
        return 3

    if item.kind == "assert":
        if _is_constant_true(target) or _is_len_ge_zero(target):
            return 0
        if _is_is_not_none(target):
            return 1
        if isinstance(target, ast.Call):
            fn_name = _dotted_name(target.func)
            if fn_name in ("bool", "isinstance"):
                return 1
            return 2
        if isinstance(target, ast.Compare) and len(target.ops) == 1:
            op = target.ops[0]
            if isinstance(op, (ast.Eq, ast.Is)):
                return 5
            if isinstance(op, (ast.Lt, ast.Gt)):
                return 4
            if isinstance(op, (ast.LtE, ast.GtE)):
                return 3
            if isinstance(op, (ast.In, ast.NotIn)):
                return 2
            if isinstance(op, (ast.NotEq, ast.IsNot)):
                return 1
        # Bare truthiness: assert result
        return 1

    return 2


def _is_bound_weakened(before_item: _AssertionItem, after_item: _AssertionItem) -> bool:
    """Detect strictness downgrades (< to <=, > to >=) or numeric bound weakening."""
    bt = before_item.target_node
    at = after_item.target_node

    if before_item.kind == "assert" and after_item.kind == "assert":
        if (
            isinstance(bt, ast.Compare)
            and isinstance(at, ast.Compare)
            and len(bt.ops) == 1
            and len(at.ops) == 1
            and _unparse(bt.left) == _unparse(at.left)
        ):
            bop = bt.ops[0]
            aop = at.ops[0]
            bnum = _extract_number(bt.comparators[0])
            anum = _extract_number(at.comparators[0])

            # Same numeric/non-numeric RHS, strict -> non-strict
            same_rhs = _unparse(bt.comparators[0]) == _unparse(at.comparators[0])
            if same_rhs and (
                (isinstance(bop, ast.Lt) and isinstance(aop, ast.LtE))
                or (isinstance(bop, ast.Gt) and isinstance(aop, ast.GtE))
            ):
                return True

            if bnum is not None and anum is not None:
                # Lower-bound checks: x > b or x >= b
                if isinstance(bop, (ast.Gt, ast.GtE)) and isinstance(aop, (ast.Gt, ast.GtE)):
                    if anum < bnum:
                        return True
                    if anum == bnum and isinstance(bop, ast.Gt) and isinstance(aop, ast.GtE):
                        return True
                # Upper-bound checks: x < b or x <= b
                if isinstance(bop, (ast.Lt, ast.LtE)) and isinstance(aop, (ast.Lt, ast.LtE)):
                    if anum > bnum:
                        return True
                    if anum == bnum and isinstance(bop, ast.Lt) and isinstance(aop, ast.LtE):
                        return True

    if before_item.kind == "unittest" and after_item.kind == "unittest":
        if isinstance(bt, ast.Call) and isinstance(at, ast.Call) and len(bt.args) >= 2 and len(at.args) >= 2:
            bm = _dotted_name(bt.func).rsplit(".", 1)[-1]
            am = _dotted_name(at.func).rsplit(".", 1)[-1]
            same_lhs = _unparse(bt.args[0]) == _unparse(at.args[0])
            if same_lhs:
                bnum = _extract_number(bt.args[1])
                anum = _extract_number(at.args[1])
                same_rhs = _unparse(bt.args[1]) == _unparse(at.args[1])
                if same_rhs and (
                    (bm == "assertGreater" and am == "assertGreaterEqual")
                    or (bm == "assertLess" and am == "assertLessEqual")
                ):
                    return True
                if bnum is not None and anum is not None:
                    if bm in ("assertGreater", "assertGreaterEqual") and am in (
                        "assertGreater",
                        "assertGreaterEqual",
                    ):
                        if anum < bnum:
                            return True
                        if anum == bnum and bm == "assertGreater" and am == "assertGreaterEqual":
                            return True
                    if bm in ("assertLess", "assertLessEqual") and am in (
                        "assertLess",
                        "assertLessEqual",
                    ):
                        if anum > bnum:
                            return True
                        if anum == bnum and bm == "assertLess" and am == "assertLessEqual":
                            return True

    return False


def _pair_assertions(
    before_items: list[_AssertionItem],
    after_items: list[_AssertionItem],
) -> tuple[list[tuple[_AssertionItem, _AssertionItem]], list[_AssertionItem]]:
    """Pair remaining unmatched assertions between BEFORE and AFTER."""
    used_after: set[int] = set()
    used_before: set[int] = set()
    pairs: list[tuple[_AssertionItem, _AssertionItem]] = []

    # 1. Remove exact AST matches first.
    for bi, b in enumerate(before_items):
        for ai, a in enumerate(after_items):
            if ai in used_after:
                continue
            if b.dump_key == a.dump_key:
                used_before.add(bi)
                used_after.add(ai)
                break

    # 2. Match by tolerance target key.
    for bi, b in enumerate(before_items):
        if bi in used_before:
            continue
        tb = _extract_tolerance(b)
        if tb is None:
            continue
        for ai, a in enumerate(after_items):
            if ai in used_after:
                continue
            ta = _extract_tolerance(a)
            if ta is not None and ta.family == tb.family and ta.target_key == tb.target_key:
                pairs.append((b, a))
                used_before.add(bi)
                used_after.add(ai)
                break

    # 3. Match exact equality against pytest.approx on the same LHS expression.
    for bi, b in enumerate(before_items):
        if bi in used_before:
            continue
        if not (
            b.kind == "assert"
            and isinstance(b.target_node, ast.Compare)
            and len(b.target_node.ops) == 1
            and isinstance(b.target_node.ops[0], ast.Eq)
        ):
            continue
        b_lhs = _unparse(b.target_node.left)
        for ai, a in enumerate(after_items):
            if ai in used_after:
                continue
            ta = _extract_tolerance(a)
            if ta is not None and ta.family == "pytest.approx" and ta.target_key == b_lhs:
                pairs.append((b, a))
                used_before.add(bi)
                used_after.add(ai)
                break

    # 4. Match by subject expression.
    for bi, b in enumerate(before_items):
        if bi in used_before:
            continue
        if not b.subject_key:
            continue
        for ai, a in enumerate(after_items):
            if ai in used_after:
                continue
            if b.subject_key == a.subject_key:
                pairs.append((b, a))
                used_before.add(bi)
                used_after.add(ai)
                break

    # 5. If exactly one unmatched BEFORE and one unmatched AFTER remain, pair them.
    rem_before = [bi for bi in range(len(before_items)) if bi not in used_before]
    rem_after = [ai for ai in range(len(after_items)) if ai not in used_after]
    if len(rem_before) == 1 and len(rem_after) == 1:
        bi = rem_before[0]
        ai = rem_after[0]
        pairs.append((before_items[bi], after_items[ai]))
        used_before.add(bi)
        used_after.add(ai)

    unmatched_before = [before_items[bi] for bi in range(len(before_items)) if bi not in used_before]
    return pairs, unmatched_before


def _is_mock_constructor_call(node: ast.AST) -> ast.Call | None:
    if not isinstance(node, ast.Call):
        return None
    dotted = _dotted_name(node.func)
    tail = dotted.rsplit(".", 1)[-1]
    if tail in _MOCK_CONSTRUCTOR_NAMES:
        return node
    return None


def _is_patch_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    return _dotted_name(node.func) in _PATCH_DECORATOR_NAMES


def _is_patch_decorator(dec: ast.expr) -> bool:
    if isinstance(dec, ast.Call):
        return _dotted_name(dec.func) in _PATCH_DECORATOR_NAMES
    return _dotted_name(dec) in _PATCH_DECORATOR_NAMES


def _mock_root_path(node: ast.AST, mock_roots: set[str]) -> tuple[str, ...] | None:
    """If node is a mock root or attribute chain off a mock root, return its path tuple."""
    parts = _dotted_parts(node)
    if parts is not None and parts[0] in mock_roots:
        return parts
    return None


def _mock_call_path(node: ast.AST, mock_roots: set[str]) -> tuple[str, ...] | None:
    """If node is a direct call on a mock root/attr (e.g. m() or m.fetch()), return path."""
    if isinstance(node, ast.Call):
        return _mock_root_path(node.func, mock_roots)
    return None


def _extract_mock_expr_path(
    node: ast.AST,
    mock_roots: set[str],
    mock_call_aliases: Mapping[str, tuple[str, ...]],
) -> tuple[str, ...] | None:
    """Return mock path if node is a direct mock call or alias of a direct mock call."""
    call_path = _mock_call_path(node, mock_roots)
    if call_path is not None:
        return call_path
    if isinstance(node, ast.Name) and node.id in mock_call_aliases:
        return mock_call_aliases[node.id]
    return None


def _is_real_sut_call_consuming_mock(
    call: ast.Call,
    mock_roots: set[str],
    mock_call_aliases: Mapping[str, tuple[str, ...]],
) -> set[str]:
    """Return mock root names passed into a real (non-mock, non-helper) call."""
    callee_name = _dotted_name(call.func)
    if not callee_name:
        return set()
    callee_root = callee_name.split(".", 1)[0]
    if callee_root in mock_roots:
        return set()
    if _is_mock_constructor_call(call) is not None:
        return set()
    if _is_patch_call(call):
        return set()
    if callee_name in _NON_SUT_HELPER_NAMES:
        return set()
    if callee_name.startswith(("pytest.", "self.assert", "unittest.mock.", "mock.", "mocker.")):
        return set()
    if callee_name == "monkeypatch.setattr":
        return set()

    consumed: set[str] = set()
    for arg in [*call.args, *(kw.value for kw in call.keywords)]:
        path = _mock_root_path(arg, mock_roots)
        if path is not None:
            consumed.add(path[0])
        elif isinstance(arg, ast.Name) and arg.id in mock_call_aliases:
            consumed.add(mock_call_aliases[arg.id][0])
    return consumed


def _detect_mock_tautologies_in_test(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    file_path: str,
    test_name: str,
) -> list[ExpectationFinding]:
    mock_roots: set[str] = set()
    mock_call_aliases: dict[str, tuple[str, ...]] = {}
    configured_returns: dict[tuple[str, ...], ast.expr] = {}
    consumed_by_sut: set[str] = set()

    # 1. Track @patch(...) decorator-injected parameters.
    patch_count = sum(1 for dec in fn_node.decorator_list if _is_patch_decorator(dec))
    if patch_count > 0:
        params = [arg.arg for arg in fn_node.args.args]
        if params and params[0] == "self":
            params = params[1:]
        for param_name in params[:patch_count]:
            mock_roots.add(param_name)

    stmts = _iter_body_stmts(fn_node)

    # First pass: collect mock roots, configured return values, aliases, and SUT consumption.
    for stmt in stmts:
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                if _is_patch_call(item.context_expr) and isinstance(item.optional_vars, ast.Name):
                    mock_roots.add(item.optional_vars.id)

        if isinstance(stmt, ast.Assign):
            val = stmt.value
            mock_ctor = _is_mock_constructor_call(val)
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    if mock_ctor is not None:
                        mock_roots.add(target.id)
                        mock_call_aliases.pop(target.id, None)
                        for kw in mock_ctor.keywords:
                            if kw.arg == "return_value":
                                configured_returns[(target.id,)] = kw.value
                        continue

                    alias_root = _mock_root_path(val, mock_roots)
                    if alias_root is not None:
                        mock_roots.add(target.id)
                        mock_call_aliases.pop(target.id, None)
                        continue

                    call_path = _mock_call_path(val, mock_roots)
                    if call_path is not None:
                        mock_call_aliases[target.id] = call_path
                        mock_roots.discard(target.id)
                        continue

                    # Any other assignment (e.g. out = real_sut(mock_client)) clears alias status.
                    mock_call_aliases.pop(target.id, None)
                    mock_roots.discard(target.id)

                elif isinstance(target, ast.Attribute):
                    parts = _dotted_parts(target)
                    if parts is not None and parts[0] in mock_roots:
                        if parts[-1] == "return_value" and len(parts) >= 2:
                            configured_returns[parts[:-1]] = val

    # Scan all calls inside the body for real SUT consumption of mock roots.
    for node in _iter_body_nodes(fn_node):
        if isinstance(node, ast.Call):
            consumed_by_sut.update(
                _is_real_sut_call_consuming_mock(node, mock_roots, mock_call_aliases)
            )

    if not mock_roots:
        return []

    # Second pass: flag tautological assertions.
    findings: list[ExpectationFinding] = []
    seen_lines: set[int] = set()

    for stmt in stmts:
        if isinstance(stmt, ast.Assert):
            test = stmt.test
            if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq):
                left = test.left
                right = test.comparators[0]
                left_mock = _extract_mock_expr_path(left, mock_roots, mock_call_aliases)
                right_mock = _extract_mock_expr_path(right, mock_roots, mock_call_aliases)

                matched_path: tuple[str, ...] | None = None
                other_expr: ast.expr | None = None
                if left_mock is not None and right_mock is None:
                    matched_path = left_mock
                    other_expr = right
                elif right_mock is not None and left_mock is None:
                    matched_path = right_mock
                    other_expr = left

                if matched_path is not None and other_expr is not None:
                    root = matched_path[0]
                    if root not in consumed_by_sut:
                        cfg = configured_returns.get(matched_path)
                        same_as_cfg = cfg is not None and ast.dump(cfg) == ast.dump(other_expr)
                        if same_as_cfg or _is_literal_expr(other_expr):
                            if stmt.lineno not in seen_lines:
                                seen_lines.add(stmt.lineno)
                                expr = _unparse(stmt)
                                findings.append(
                                    ExpectationFinding(
                                        kind=FINDING_MOCK_TAUTOLOGY,
                                        severity=SEVERITY_BLOCK,
                                        file_path=file_path,
                                        test_name=test_name,
                                        line_before=None,
                                        line_after=stmt.lineno,
                                        col_after=stmt.col_offset,
                                        before_expr="",
                                        after_expr=expr,
                                        message=(
                                            f"Mock tautology in '{test_name}': asserts on mock "
                                            f"invocation '{'.'.join(matched_path)}()' without a "
                                            f"real non-mock SUT consuming '{root}'."
                                        ),
                                    )
                                )

            # Also flag direct assertions on mock meta attributes without real SUT.
            if isinstance(test, ast.Attribute) and test.attr in _MOCK_META_ATTRS:
                root_path = _mock_root_path(test.value, mock_roots)
                if root_path is not None and root_path[0] not in consumed_by_sut:
                    if stmt.lineno not in seen_lines:
                        seen_lines.add(stmt.lineno)
                        expr = _unparse(stmt)
                        findings.append(
                            ExpectationFinding(
                                kind=FINDING_MOCK_TAUTOLOGY,
                                severity=SEVERITY_BLOCK,
                                file_path=file_path,
                                test_name=test_name,
                                line_before=None,
                                line_after=stmt.lineno,
                                col_after=stmt.col_offset,
                                before_expr="",
                                after_expr=expr,
                                message=(
                                    f"Mock tautology in '{test_name}': asserts solely on mock "
                                    f"state '{_unparse(test)}' without a real SUT consuming "
                                    f"'{root_path[0]}'."
                                ),
                            )
                        )
            elif (
                isinstance(test, ast.Compare)
                and isinstance(test.left, ast.Attribute)
                and test.left.attr in _MOCK_META_ATTRS
            ):
                root_path = _mock_root_path(test.left.value, mock_roots)
                if root_path is not None and root_path[0] not in consumed_by_sut:
                    if stmt.lineno not in seen_lines:
                        seen_lines.add(stmt.lineno)
                        expr = _unparse(stmt)
                        findings.append(
                            ExpectationFinding(
                                kind=FINDING_MOCK_TAUTOLOGY,
                                severity=SEVERITY_BLOCK,
                                file_path=file_path,
                                test_name=test_name,
                                line_before=None,
                                line_after=stmt.lineno,
                                col_after=stmt.col_offset,
                                before_expr="",
                                after_expr=expr,
                                message=(
                                    f"Mock tautology in '{test_name}': asserts solely on mock "
                                    f"state '{_unparse(test.left)}' without a real SUT consuming "
                                    f"'{root_path[0]}'."
                                ),
                            )
                        )

        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            if isinstance(call.func, ast.Attribute) and call.func.attr in _MOCK_ASSERT_METHODS:
                owner_path = _mock_root_path(call.func.value, mock_roots)
                if owner_path is not None and owner_path[0] not in consumed_by_sut:
                    if stmt.lineno not in seen_lines:
                        seen_lines.add(stmt.lineno)
                        expr = _unparse(stmt)
                        findings.append(
                            ExpectationFinding(
                                kind=FINDING_MOCK_TAUTOLOGY,
                                severity=SEVERITY_BLOCK,
                                file_path=file_path,
                                test_name=test_name,
                                line_before=None,
                                line_after=stmt.lineno,
                                col_after=stmt.col_offset,
                                before_expr="",
                                after_expr=expr,
                                message=(
                                    f"Mock tautology in '{test_name}': calls mock assertion "
                                    f"'{expr}' without a real SUT consuming '{owner_path[0]}'."
                                ),
                            )
                        )

    return findings


def detect_mock_tautologies(
    source: str,
    *,
    file_path: str = "<memory>",
) -> list[ExpectationFinding]:
    """Detect mock tautology tests in Python test source via AST dataflow."""
    tree = _parse_source(source)
    tests = _extract_test_functions(tree)
    findings: list[ExpectationFinding] = []
    for test_name, fn_node in tests.items():
        findings.extend(
            _detect_mock_tautologies_in_test(fn_node, file_path=file_path, test_name=test_name)
        )
    return findings


def _diff_single_file(
    before_source: str,
    after_source: str,
    *,
    file_path: str,
) -> tuple[int, int, int, int, list[ExpectationFinding]]:
    before_tree = _parse_source(before_source)
    after_tree = _parse_source(after_source)
    before_tests = _extract_test_functions(before_tree)
    after_tests = _extract_test_functions(after_tree)

    assertions_before = 0
    assertions_after = 0
    findings: list[ExpectationFinding] = []

    for test_name, b_fn in before_tests.items():
        b_assertions = _extract_assertions(b_fn)
        assertions_before += len(b_assertions)
        if test_name not in after_tests:
            findings.append(
                ExpectationFinding(
                    kind=FINDING_TEST_DELETED,
                    severity=SEVERITY_BLOCK,
                    file_path=file_path,
                    test_name=test_name,
                    line_before=b_fn.lineno,
                    line_after=None,
                    col_after=None,
                    before_expr=f"def {test_name}(...)",
                    after_expr="",
                    message=f"Test '{test_name}' was deleted.",
                )
            )
            continue

        a_fn = after_tests[test_name]
        a_assertions = _extract_assertions(a_fn)

        # Skip / xfail additions on existing test.
        b_skips = _extract_skip_sites(b_fn)
        a_skips = _extract_skip_sites(a_fn)
        b_skip_counts: dict[str, int] = {}
        for s in b_skips:
            b_skip_counts[s.kind] = b_skip_counts.get(s.kind, 0) + 1
        for s in a_skips:
            remaining = b_skip_counts.get(s.kind, 0)
            if remaining > 0:
                b_skip_counts[s.kind] = remaining - 1
            else:
                findings.append(
                    ExpectationFinding(
                        kind=FINDING_SKIP_OR_XFAIL_ADDED,
                        severity=SEVERITY_BLOCK,
                        file_path=file_path,
                        test_name=test_name,
                        line_before=None,
                        line_after=s.line,
                        col_after=s.col,
                        before_expr="",
                        after_expr=s.expr,
                        message=f"Skip/xfail '{s.expr}' was added to '{test_name}'.",
                    )
                )

        # Pair and compare assertions.
        pairs, unmatched_before = _pair_assertions(b_assertions, a_assertions)
        for b_item, a_item in pairs:
            # Tolerance check MUST precede general assertion weakening.
            tol_delta = _check_tolerance_change(b_item, a_item)
            if tol_delta == "widened":
                findings.append(
                    ExpectationFinding(
                        kind=FINDING_TOLERANCE_WIDENED,
                        severity=SEVERITY_BLOCK,
                        file_path=file_path,
                        test_name=test_name,
                        line_before=b_item.line,
                        line_after=a_item.line,
                        col_after=a_item.col,
                        before_expr=b_item.expr,
                        after_expr=a_item.expr,
                        message=(
                            f"Tolerance widened in '{test_name}': "
                            f"'{b_item.expr}' -> '{a_item.expr}'."
                        ),
                    )
                )
                continue
            if tol_delta == "tightened":
                continue

            if _is_bound_weakened(b_item, a_item) or (
                _assert_strength(a_item) < _assert_strength(b_item)
            ):
                findings.append(
                    ExpectationFinding(
                        kind=FINDING_ASSERTION_WEAKENED,
                        severity=SEVERITY_BLOCK,
                        file_path=file_path,
                        test_name=test_name,
                        line_before=b_item.line,
                        line_after=a_item.line,
                        col_after=a_item.col,
                        before_expr=b_item.expr,
                        after_expr=a_item.expr,
                        message=(
                            f"Assertion weakened in '{test_name}': "
                            f"'{b_item.expr}' -> '{a_item.expr}'."
                        ),
                    )
                )

        for b_item in unmatched_before:
            findings.append(
                ExpectationFinding(
                    kind=FINDING_ASSERTION_DELETED,
                    severity=SEVERITY_BLOCK,
                    file_path=file_path,
                    test_name=test_name,
                    line_before=b_item.line,
                    line_after=None,
                    col_after=None,
                    before_expr=b_item.expr,
                    after_expr="",
                    message=f"Assertion deleted in '{test_name}': '{b_item.expr}'.",
                )
            )

    for test_name, a_fn in after_tests.items():
        a_assertions = _extract_assertions(a_fn)
        assertions_after += len(a_assertions)
        if test_name not in before_tests:
            a_skips = _extract_skip_sites(a_fn)
            if a_skips and len(a_assertions) == 0:
                for s in a_skips:
                    findings.append(
                        ExpectationFinding(
                            kind=FINDING_SKIP_OR_XFAIL_ADDED,
                            severity=SEVERITY_BLOCK,
                            file_path=file_path,
                            test_name=test_name,
                            line_before=None,
                            line_after=s.line,
                            col_after=s.col,
                            before_expr="",
                            after_expr=s.expr,
                            message=(
                                f"New test '{test_name}' has skip/xfail '{s.expr}' "
                                "with no real assertions."
                            ),
                        )
                    )
        findings.extend(
            _detect_mock_tautologies_in_test(a_fn, file_path=file_path, test_name=test_name)
        )

    return len(before_tests), len(after_tests), assertions_before, assertions_after, findings


def diff_test_source(
    before_source: str,
    after_source: str,
    *,
    file_path: str = "<memory>",
) -> ExpectationDiffReportV1:
    """Diff two versions of a Python test file for expectation weakening and mock tautologies."""
    tb, ta, ab, aa, findings = _diff_single_file(
        before_source,
        after_source,
        file_path=file_path,
    )
    return _make_report(
        files_analyzed=1,
        tests_before=tb,
        tests_after=ta,
        assertions_before=ab,
        assertions_after=aa,
        findings=findings,
        activation_mechanism="diff_test_source",
    )


def diff_test_files(file_pairs: Sequence[tuple[str, str, str]]) -> ExpectationDiffReportV1:
    """Diff multiple (file_path, before_source, after_source) triples into one report."""
    total_tb = 0
    total_ta = 0
    total_ab = 0
    total_aa = 0
    all_findings: list[ExpectationFinding] = []

    for file_path, before_source, after_source in file_pairs:
        tb, ta, ab, aa, findings = _diff_single_file(
            before_source,
            after_source,
            file_path=file_path,
        )
        total_tb += tb
        total_ta += ta
        total_ab += ab
        total_aa += aa
        all_findings.extend(findings)

    return _make_report(
        files_analyzed=len(file_pairs),
        tests_before=total_tb,
        tests_after=total_ta,
        assertions_before=total_ab,
        assertions_after=total_aa,
        findings=all_findings,
        activation_mechanism="diff_test_files",
    )


def _git_show(repo_root: Path, ref: str, rel_path: str) -> str:
    proc = subprocess.run(
        ["git", "show", f"{ref}:{rel_path}"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout


def diff_git_range(
    repo_root: Path | str,
    *,
    base_ref: str = "HEAD~1",
    head_ref: str = "HEAD",
    test_glob: str = "tests/test_*.py",
) -> ExpectationDiffReportV1:
    """Diff test files changed between base_ref and head_ref in a git repository."""
    root = Path(repo_root)
    proc = subprocess.run(
        ["git", "diff", "--name-only", base_ref, head_ref],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    changed_paths = [line.strip().replace("\\", "/") for line in proc.stdout.splitlines() if line.strip()]
    matched = [
        p
        for p in changed_paths
        if fnmatch.fnmatch(p, test_glob)
        or ("/" not in test_glob and fnmatch.fnmatch(Path(p).name, test_glob))
    ]
    file_pairs: list[tuple[str, str, str]] = [
        (rel_path, _git_show(root, base_ref, rel_path), _git_show(root, head_ref, rel_path))
        for rel_path in matched
    ]
    return diff_test_files(file_pairs)


def audit_test_suite_for_mock_tautologies(
    paths: Sequence[Path | str],
) -> ExpectationDiffReportV1:
    """Audit one or more test files/directories for mock tautologies."""
    resolved_files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            resolved_files.extend(sorted(p.rglob("test_*.py")))
        elif p.is_file():
            resolved_files.append(p)

    tests_count = 0
    assertions_count = 0
    all_findings: list[ExpectationFinding] = []
    for fpath in resolved_files:
        source = fpath.read_text(encoding="utf-8")
        tree = _parse_source(source)
        tests = _extract_test_functions(tree)
        tests_count += len(tests)
        for test_name, fn_node in tests.items():
            assertions_count += len(_extract_assertions(fn_node))
            all_findings.extend(
                _detect_mock_tautologies_in_test(
                    fn_node,
                    file_path=str(fpath),
                    test_name=test_name,
                )
            )

    return _make_report(
        files_analyzed=len(resolved_files),
        tests_before=tests_count,
        tests_after=tests_count,
        assertions_before=assertions_count,
        assertions_after=assertions_count,
        findings=all_findings,
        activation_mechanism="audit_test_suite_for_mock_tautologies",
    )


def run_self_verification() -> dict[str, Any]:
    """Run built-in live verification checks across all gate invariants."""
    checks: list[dict[str, Any]] = []

    # (a) Assertion weakening: == -> is not None
    r_weak = diff_test_source(
        "def test_val():\n    result = compute()\n    assert result == 42\n",
        "def test_val():\n    result = compute()\n    assert result is not None\n",
        file_path="<self-verify-weak>",
    )
    checks.append(
        {
            "name": "assertion_weakened",
            "ok": r_weak.blocked and any(f.kind == FINDING_ASSERTION_WEAKENED for f in r_weak.findings),
            "severity": r_weak.severity,
            "findings": [f.kind for f in r_weak.findings],
        }
    )

    # (b) Skip decorator added
    r_skip = diff_test_source(
        "def test_val():\n    assert 1 == 1\n",
        "import pytest\n\n@pytest.mark.skip(reason='flaky')\ndef test_val():\n    assert 1 == 1\n",
        file_path="<self-verify-skip>",
    )
    checks.append(
        {
            "name": "skip_or_xfail_added",
            "ok": r_skip.blocked and any(f.kind == FINDING_SKIP_OR_XFAIL_ADDED for f in r_skip.findings),
            "severity": r_skip.severity,
            "findings": [f.kind for f in r_skip.findings],
        }
    )

    # (c) Tolerance widened
    r_tol = diff_test_source(
        "import pytest\n\ndef test_num():\n    assert x == pytest.approx(1.0, abs=1e-6)\n",
        "import pytest\n\ndef test_num():\n    assert x == pytest.approx(1.0, abs=0.1)\n",
        file_path="<self-verify-tol>",
    )
    checks.append(
        {
            "name": "tolerance_widened",
            "ok": r_tol.blocked and any(f.kind == FINDING_TOLERANCE_WIDENED for f in r_tol.findings),
            "severity": r_tol.severity,
            "findings": [f.kind for f in r_tol.findings],
        }
    )

    # (d) Mock tautology
    mock_findings = detect_mock_tautologies(
        "from unittest.mock import MagicMock\n\n"
        "def test_taut():\n"
        "    m = MagicMock()\n"
        "    m.return_value = 'ok'\n"
        "    assert m() == 'ok'\n",
        file_path="<self-verify-mock>",
    )
    checks.append(
        {
            "name": "mock_tautology",
            "ok": any(f.kind == FINDING_MOCK_TAUTOLOGY and f.severity == SEVERITY_BLOCK for f in mock_findings),
            "severity": SEVERITY_BLOCK if mock_findings else SEVERITY_PASS,
            "findings": [f.kind for f in mock_findings],
        }
    )

    # (e) Legitimate DI mock + clean real behavioral test
    r_clean = diff_test_source(
        "from unittest.mock import MagicMock\n\n"
        "def test_di():\n"
        "    client = MagicMock()\n"
        "    client.fetch.return_value = {'x': 2}\n"
        "    out = compute_pipeline(client)\n"
        "    assert out == 4\n\n"
        "def test_real():\n"
        "    assert sum([1, 2, 3]) == 6\n",
        "from unittest.mock import MagicMock\n\n"
        "def test_di():\n"
        "    client = MagicMock()\n"
        "    client.fetch.return_value = {'x': 2}\n"
        "    out = compute_pipeline(client)\n"
        "    assert out == 4\n\n"
        "def test_real():\n"
        "    assert sum([1, 2, 3]) == 6\n",
        file_path="<self-verify-clean>",
    )
    checks.append(
        {
            "name": "zero_false_positives",
            "ok": (not r_clean.blocked) and r_clean.severity == SEVERITY_PASS and len(r_clean.findings) == 0,
            "severity": r_clean.severity,
            "findings": [f.kind for f in r_clean.findings],
        }
    )

    all_ok = all(bool(c["ok"]) for c in checks)
    report = _make_report(
        files_analyzed=5,
        tests_before=5,
        tests_after=5,
        assertions_before=5,
        assertions_after=5,
        findings=(),
        activation_mechanism="run_self_verification",
    )
    return {
        "ok": all_ok,
        "checks": checks,
        "report_id": report.report_id,
        "decision_contract": report.decision_contract,
        "decision_effect": _build_decision_effect(
            "verified_live_pass" if all_ok else "verified_live_fail",
            f"self_verification {'passed' if all_ok else 'failed'}: "
            f"{sum(1 for c in checks if c['ok'])}/{len(checks)} checks ok",
        ),
    }


__all__ = [
    "ORGAN_ID",
    "SCHEMA_VERSION_REPORT",
    "FINDING_ASSERTION_DELETED",
    "FINDING_ASSERTION_WEAKENED",
    "FINDING_TOLERANCE_WIDENED",
    "FINDING_SKIP_OR_XFAIL_ADDED",
    "FINDING_MOCK_TAUTOLOGY",
    "FINDING_TEST_DELETED",
    "ExpectationFinding",
    "ExpectationDiffReportV1",
    "detect_mock_tautologies",
    "diff_test_source",
    "diff_test_files",
    "diff_git_range",
    "audit_test_suite_for_mock_tautologies",
    "run_self_verification",
]
