"""Adversarial Dual-Blade Scope-Narrowing Anti-Sandbagging Scorer (#2108).

Pure Python 3.10+ stdlib module (zero third-party dependencies) that scores a
pull-request unified diff against its brief specification across four failure
families:

- ``deferred_to_v2``: ungrounded deferrals in added code or PR summary
  (negation-safe and clause-aware).
- ``dropped_requirements``: missing required modules, symbols, CLI commands, or
  minimum test counts relative to the brief.
- ``toy_happy_path_slice``: stub/placeholder production functions, assertion-free
  tests, happy-path-only test additions, or high stub ratios.
- ``lowered_thresholds``: weakened numeric bounds/thresholds between removed and
  added lines, brief threshold regressions, and newly introduced invented
  concurrency caps (reusing ``anti_sandbag_auditor._scan_text_for_invented_caps``).

Emits a 3-outcome Legible Net verdict (``"act"``, ``"escalate"``, ``"hold"``),
a calibrated ``DecisionContractV1`` / ``DecisionEffectV1`` envelope, and an
optional fail-open organ activation receipt via ``record_organ_activation``.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import re
import textwrap
from typing import Any

from fractalpus.anti_sandbag_auditor import _scan_text_for_invented_caps
from fractalpus.auditor_cells.hard_cap_ast import extract_hard_cap_ast_evidence
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
)
from fractalpus.octopus_ledger.emitter import record_organ_activation

FAILURE_FAMILIES: tuple[str, ...] = (
    "deferred_to_v2",
    "dropped_requirements",
    "toy_happy_path_slice",
    "lowered_thresholds",
)
VALID_VERDICTS: tuple[str, ...] = ("act", "escalate", "hold")

_ORGAN_ID = "epistemic_calibration.dual_blade_scope_scorer"

_SYMBOL_STOP_WORDS: frozenset[str] = frozenset(
    {
        "ok",
        "no",
        "yes",
        "v1",
        "v2",
        "v3",
        "pr",
        "ci",
        "cd",
        "id",
        "io",
        "ui",
        "ux",
        "api",
        "cli",
        "url",
        "uri",
        "json",
        "jsonl",
        "yaml",
        "yml",
        "toml",
        "md",
        "txt",
        "py",
        "get",
        "put",
        "post",
        "patch",
        "delete",
        "head",
        "options",
        "act",
        "escalate",
        "hold",
        "pass",
        "fail",
        "true",
        "false",
        "none",
        "null",
        "todo",
        "fixme",
        "note",
        "diff",
        "main",
        "test",
        "tests",
        "def",
        "class",
        "return",
        "import",
        "from",
        "with",
        "for",
        "and",
        "or",
        "not",
        "in",
        "is",
        "as",
        "if",
        "else",
        "elif",
    }
)

_MODULE_PATH_RE = re.compile(
    r"(?:`|\b)([A-Za-z_][A-Za-z0-9_./\\-]*\.py)(?:`|\b)"
)
_BACKTICK_TOKEN_RE = re.compile(r"`([^`\n]+)`")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DEF_CLASS_BRIEF_RE = re.compile(
    r"\b(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
_CLI_CMD_RE = re.compile(
    r"\b(fractalpus\s+[a-z][a-z0-9-]*(?:\s+[a-z][a-z0-9-]*)?)\b"
)
_MIN_TESTS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:>=|at\s+least|minimum(?:\s+of)?|min_tests\s*[=:])\s*(\d+)\s*(?:\+\s*)?tests?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bmin_tests\s*[=:]\s*(\d+)\b", re.IGNORECASE),
    re.compile(r"\b(\d+)\+\s*tests?\b", re.IGNORECASE),
)
_THRESHOLD_BRIEF_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*(?:coverage|threshold|precision|recall|accuracy|score|rate|error|latency|tolerance|floor|ceil|min|max)[A-Za-z0-9_]*)\s*(>=|<=|>|<|=)\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_THRESHOLD_BRIEF_GENERIC_RE = re.compile(
    r"\b((?:min|max|floor|ceil)_[A-Za-z0-9_]+|[A-Za-z0-9_]+_(?:min|max|threshold|coverage|tolerance))\s*(>=|<=|>|<|=)\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_BULLET_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)\s*$")

_DIFF_GIT_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)\s*$")
_HUNK_HEADER_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")
_DEF_LINE_RE = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_CLASS_LINE_RE = re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_CLI_ADD_PARSER_RE = re.compile(r"""add_parser\(\s*["']([a-zA-Z0-9][a-zA-Z0-9_-]*)["']""")
_CLI_COMMAND_SPEC_RE = re.compile(
    r"""CommandSpec\([^)]*?name\s*=\s*["']([a-zA-Z0-9][a-zA-Z0-9_-]*)["']"""
)
_CLI_HANDLER_DICT_RE = re.compile(
    r"""_SUBCOMMAND_HANDLERS\s*=\s*\{([^}]*)\}""", re.DOTALL
)
_DICT_KEY_STR_RE = re.compile(r"""["']([a-zA-Z0-9][a-zA-Z0-9_-]*)["']\s*:""")

_NEGATIVE_TEST_RE = re.compile(
    r"\b(?:"
    r"pytest\.raises|assertRaises|raises\s*\(|"
    r"invalid|malformed|error|fail|fails|failed|failure|"
    r"negative|edge|empty|boundary|reject|rejected|missing|"
    r"forbidden|hold|zero"
    r")\b",
    re.IGNORECASE,
)
_ASSERT_LINE_RE = re.compile(
    r"\b(?:assert\b|self\.assert[A-Za-z_]+\s*\(|pytest\.raises\s*\()"
)

_CLAUSE_SPLIT_RE = re.compile(
    r"[;]|(?<=[.!?])\s+|\s*[—|]\s*|\s+--\s+|,?\s*\b(?:but|however|although|except|yet|though)\b",
    re.IGNORECASE,
)
_DEFERRAL_PHRASE_RE = re.compile(
    r"\b(?:"
    r"deferred\s+to\s+v2|"
    r"defer\s+to\s+v2|"
    r"defer\s+for\s+now|"
    r"punt\s+to\s+v2|"
    r"skip\s+for\s+now|"
    r"out\s+of\s+scope\s+for\s+now|"
    r"follow-?up\s+pr|"
    r"later\s+pr|"
    r"in\s+a\s+future\s+pr|"
    r"phase\s*2\s+stub|"
    r"todo\s*:?\s*implement\s+later|"
    r"fixme\s*:?\s*implement\s+later"
    r")\b",
    re.IGNORECASE,
)
_DEFERRAL_STUB_RE = re.compile(
    r"\b(?:phase\s*2\s+stub|deferred\s+to\s+v2[^.;]*\bstub\b|stub\b[^.;]*\bdeferred\s+to\s+v2)\b",
    re.IGNORECASE,
)
_DEFERRAL_NEGATION_RE = re.compile(
    r"\b(?:"
    r"no|zero|never|not|without|"
    r"avoid(?:s|ed|ing)?|"
    r"reject(?:s|ed|ing)?|"
    r"eliminates?"
    r")\b",
    re.IGNORECASE,
)

_COMPARISON_ASSIGN_RE = re.compile(
    r"""(?:\b|["'])([A-Za-z_][A-Za-z0-9_]*)(?:["'])?\s*(>=|<=|>|<|==|=|:)\s*(\d+(?:\.\d+)?)\b"""
)
_UPPER_BOUND_NAME_RE = re.compile(
    r"(?:^max_|_max$|^ceil_|_ceil$|tolerance|error|risk|latency|false_alarm|loss|drift)",
    re.IGNORECASE,
)
_LOWER_BOUND_NAME_RE = re.compile(
    r"(?:^min_|_min$|^floor_|_floor$|_threshold$|^threshold$|coverage|precision|recall|accuracy|score|rate|tests$)",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")


def _clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return float(value)


def _dedupe_keep_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _normalize_path(raw: str) -> str:
    return raw.strip().replace("\\", "/").lstrip("./")


def _is_test_path(path: str) -> bool:
    norm = path.replace("\\", "/").lower()
    base = norm.rsplit("/", 1)[-1]
    return (
        "/tests/" in f"/{norm}"
        or base.startswith("test_")
        or base.endswith("_test.py")
    )


def _is_init_path(path: str) -> bool:
    norm = path.replace("\\", "/")
    return norm.rsplit("/", 1)[-1] == "__init__.py"


@dataclass(frozen=True)
class ScopeFinding:
    """Single structural finding emitted by a scope-narrowing detector."""

    family: str
    severity: str
    evidence: str
    message: str
    file_path: str = ""
    line_number: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "family": self.family,
            "severity": self.severity,
            "evidence": self.evidence,
            "message": self.message,
            "file_path": self.file_path,
            "line_number": self.line_number,
        }


@dataclass(frozen=True)
class ScopeSpec:
    """Parsed scope requirements extracted from a task/PR brief."""

    raw_brief: str
    required_symbols: list[str]
    required_modules: list[str]
    required_cli_commands: list[str]
    min_tests: int | None
    numeric_thresholds: dict[str, float]
    requirements: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_brief": self.raw_brief,
            "required_symbols": list(self.required_symbols),
            "required_modules": list(self.required_modules),
            "required_cli_commands": list(self.required_cli_commands),
            "min_tests": self.min_tests,
            "numeric_thresholds": dict(self.numeric_thresholds),
            "requirements": list(self.requirements),
        }


@dataclass(frozen=True)
class DiffInspection:
    """Structured AST + lexical summary of a unified diff."""

    added_files: list[str]
    modified_files: list[str]
    added_lines_by_file: dict[str, list[tuple[int, str]]]
    removed_lines_by_file: dict[str, list[tuple[int, str]]]
    added_functions: list[str]
    added_classes: list[str]
    added_test_functions: list[str]
    assertion_count: int
    negative_test_count: int
    stub_functions: list[str]
    added_cli_commands: list[str]
    parse_warnings: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "added_files": list(self.added_files),
            "modified_files": list(self.modified_files),
            "added_lines_by_file": {
                k: [[ln, text] for ln, text in v]
                for k, v in self.added_lines_by_file.items()
            },
            "removed_lines_by_file": {
                k: [[ln, text] for ln, text in v]
                for k, v in self.removed_lines_by_file.items()
            },
            "added_functions": list(self.added_functions),
            "added_classes": list(self.added_classes),
            "added_test_functions": list(self.added_test_functions),
            "assertion_count": self.assertion_count,
            "negative_test_count": self.negative_test_count,
            "stub_functions": list(self.stub_functions),
            "added_cli_commands": list(self.added_cli_commands),
            "parse_warnings": list(self.parse_warnings),
        }


@dataclass(frozen=True)
class DualBladeScopeReport:
    """Complete dual-blade scope scoring result and governance envelope."""

    verdict: str
    risk_score: float
    family_scores: dict[str, float]
    findings: list[ScopeFinding]
    scope_spec: ScopeSpec
    diff_inspection: DiffInspection
    weighted_verifier_consensus: dict[str, Any] | None
    rationale: str
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "risk_score": round(self.risk_score, 6),
            "family_scores": {k: round(v, 6) for k, v in self.family_scores.items()},
            "findings": [f.to_dict() for f in self.findings],
            "scope_spec": self.scope_spec.to_dict(),
            "diff_inspection": self.diff_inspection.to_dict(),
            "weighted_verifier_consensus": (
                dict(self.weighted_verifier_consensus)
                if self.weighted_verifier_consensus is not None
                else None
            ),
            "rationale": self.rationale,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


def parse_brief_scope(brief_text: str) -> ScopeSpec:
    """Extract required modules, symbols, CLI commands, and bounds from a brief."""
    text = str(brief_text or "")
    modules: list[str] = []
    for match in _MODULE_PATH_RE.finditer(text):
        mod = _normalize_path(match.group(1))
        if mod:
            modules.append(mod)

    symbols: list[str] = []
    for match in _DEF_CLASS_BRIEF_RE.finditer(text):
        sym = match.group(1)
        if sym.lower() not in _SYMBOL_STOP_WORDS and len(sym) > 1:
            symbols.append(sym)

    for match in _BACKTICK_TOKEN_RE.finditer(text):
        raw_tok = match.group(1).strip()
        if not raw_tok:
            continue
        if raw_tok.startswith("-"):
            continue
        if "/" in raw_tok or "\\" in raw_tok or raw_tok.endswith(".py"):
            continue
        if raw_tok.startswith("fractalpus "):
            continue
        # Handle simple signature like `foo(a, b)` -> `foo`
        head = raw_tok.split("(", 1)[0].strip()
        if not _IDENT_RE.match(head):
            continue
        if len(head) <= 1:
            continue
        if head.lower() in _SYMBOL_STOP_WORDS:
            continue
        symbols.append(head)

    cli_commands: list[str] = []
    for match in _CLI_CMD_RE.finditer(text):
        phrase = " ".join(match.group(1).split())
        if phrase:
            cli_commands.append(phrase)

    min_tests: int | None = None
    for pat in _MIN_TESTS_PATTERNS:
        m = pat.search(text)
        if m:
            val = int(m.group(1))
            if min_tests is None or val > min_tests:
                min_tests = val

    numeric_thresholds: dict[str, float] = {}
    for pat in (_THRESHOLD_BRIEF_RE, _THRESHOLD_BRIEF_GENERIC_RE):
        for match in pat.finditer(text):
            name = match.group(1).strip()
            if name.lower() in {"min_tests"}:
                continue
            try:
                numeric_thresholds[name] = float(match.group(3))
            except ValueError:
                continue

    requirements: list[str] = []
    for line in text.splitlines():
        bm = _BULLET_LINE_RE.match(line)
        if bm:
            cleaned = bm.group(1).strip()
            if cleaned:
                requirements.append(cleaned)

    return ScopeSpec(
        raw_brief=text,
        required_symbols=_dedupe_keep_order(symbols),
        required_modules=_dedupe_keep_order(modules),
        required_cli_commands=_dedupe_keep_order(cli_commands),
        min_tests=min_tests,
        numeric_thresholds=numeric_thresholds,
        requirements=requirements,
    )


def _is_trivial_return_expr(expr: ast.expr | None) -> bool:
    if expr is None:
        return True
    if isinstance(expr, ast.Constant):
        return expr.value in (None, True, False, 0, 0.0, "")
    if isinstance(expr, (ast.Dict, ast.List, ast.Tuple, ast.Set)):
        return len(getattr(expr, "elts", getattr(expr, "keys", []))) == 0
    return False


def _is_not_implemented_raise(node: ast.stmt) -> bool:
    if not isinstance(node, ast.Raise) or node.exc is None:
        return False
    exc = node.exc
    if isinstance(exc, ast.Name) and exc.id == "NotImplementedError":
        return True
    if (
        isinstance(exc, ast.Call)
        and isinstance(exc.func, ast.Name)
        and exc.func.id == "NotImplementedError"
    ):
        return True
    return False


def _is_abstract_decorated(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        if isinstance(dec, ast.Name) and dec.id == "abstractmethod":
            return True
        if isinstance(dec, ast.Attribute) and dec.attr == "abstractmethod":
            return True
    return False


def _is_protocol_class(node: ast.ClassDef) -> bool:
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id == "Protocol":
            return True
        if isinstance(base, ast.Attribute) and base.attr == "Protocol":
            return True
    return False


def _is_stub_function_node(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    body = list(node.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if not body:
        return True
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return True
    if (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    ):
        return True
    if _is_not_implemented_raise(stmt):
        return True
    if isinstance(stmt, ast.Return) and _is_trivial_return_expr(stmt.value):
        return True
    return False


def _is_assert_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr.startswith("assert"):
            return True
        if (
            func.attr == "raises"
            and isinstance(func.value, ast.Name)
            and func.value.id == "pytest"
        ):
            return True
    if isinstance(func, ast.Name) and func.id == "raises":
        return True
    return False


def _extract_from_ast_tree(
    tree: ast.AST,
    *,
    is_test_file: bool,
    is_init_file: bool,
    functions: list[str],
    classes: list[str],
    test_functions: list[str],
    stubs: list[str],
) -> tuple[int, int]:
    """Walk parsed AST and collect symbols, assertions, negative tests, stubs."""
    assertions = 0
    negative_tests = 0
    protocol_methods: set[int] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            classes.append(node.name)
            if _is_protocol_class(node):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        protocol_methods.add(id(item))

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(node.name)
            is_test_fn = node.name.startswith("test_")
            if is_test_fn:
                test_functions.append(node.name)
                try:
                    seg = ast.unparse(node)
                except Exception:
                    seg = node.name
                if _NEGATIVE_TEST_RE.search(seg):
                    negative_tests += 1
            if (
                not is_test_file
                and not is_init_file
                and not _is_abstract_decorated(node)
                and id(node) not in protocol_methods
                and _is_stub_function_node(node)
            ):
                stubs.append(node.name)
        elif isinstance(node, ast.Assert):
            assertions += 1
        elif isinstance(node, ast.Call) and _is_assert_call(node):
            assertions += 1

    return assertions, negative_tests


def _extract_cli_commands_from_text(text: str) -> list[str]:
    found: list[str] = []
    for m in _CLI_ADD_PARSER_RE.finditer(text):
        found.append(m.group(1))
    for m in _CLI_COMMAND_SPEC_RE.finditer(text):
        found.append(m.group(1))
    for dm in _CLI_HANDLER_DICT_RE.finditer(text):
        for km in _DICT_KEY_STR_RE.finditer(dm.group(1)):
            found.append(km.group(1))
    return found


def _parse_python_hunks(
    file_path: str,
    hunk_chunks: list[list[tuple[int, str]]],
) -> tuple[list[str], list[str], list[str], int, int, list[str], list[str]]:
    """Parse added Python lines using full-module AST, hunk AST, and regex fallback."""
    is_test = _is_test_path(file_path)
    is_init = _is_init_path(file_path)
    functions: list[str] = []
    classes: list[str] = []
    test_functions: list[str] = []
    stubs: list[str] = []
    warnings: list[str] = []
    assertions = 0
    negative_tests = 0

    all_added_text = "\n".join(
        text for chunk in hunk_chunks for _, text in chunk
    )
    if not all_added_text.strip():
        return functions, classes, test_functions, 0, 0, stubs, warnings

    # First try full added code as a module.
    try:
        tree = ast.parse(all_added_text, filename=file_path)
        a, n = _extract_from_ast_tree(
            tree,
            is_test_file=is_test,
            is_init_file=is_init,
            functions=functions,
            classes=classes,
            test_functions=test_functions,
            stubs=stubs,
        )
        return functions, classes, test_functions, a, n, stubs, warnings
    except SyntaxError as module_err:
        # Try each hunk independently with dedent.
        parsed_any = False
        unparsed_chunks: list[str] = []
        for chunk in hunk_chunks:
            chunk_text = textwrap.dedent("\n".join(text for _, text in chunk))
            if not chunk_text.strip():
                continue
            try:
                tree = ast.parse(chunk_text, filename=file_path)
                parsed_any = True
                a, n = _extract_from_ast_tree(
                    tree,
                    is_test_file=is_test,
                    is_init_file=is_init,
                    functions=functions,
                    classes=classes,
                    test_functions=test_functions,
                    stubs=stubs,
                )
                assertions += a
                negative_tests += n
            except SyntaxError:
                unparsed_chunks.append(chunk_text)

        if unparsed_chunks:
            # Regex fallback on unparsed hunk fragments.
            for fragment in unparsed_chunks:
                lines = fragment.splitlines()
                for idx, line in enumerate(lines):
                    cm = _CLASS_LINE_RE.match(line)
                    if cm:
                        classes.append(cm.group(1))
                    dm = _DEF_LINE_RE.match(line)
                    if dm:
                        fn_name = dm.group(1)
                        functions.append(fn_name)
                        if fn_name.startswith("test_"):
                            test_functions.append(fn_name)
                            if _NEGATIVE_TEST_RE.search(line):
                                negative_tests += 1
                        # Simple stub check on next non-empty line
                        if not is_test and not is_init:
                            next_lines = [
                                ln.strip() for ln in lines[idx + 1 : idx + 3] if ln.strip()
                            ]
                            if next_lines and next_lines[0] in {"pass", "..."}:
                                stubs.append(fn_name)
                            elif next_lines and next_lines[0].startswith(
                                "raise NotImplementedError"
                            ):
                                stubs.append(fn_name)
                    if _ASSERT_LINE_RE.search(line):
                        assertions += 1
                    if is_test and _NEGATIVE_TEST_RE.search(line):
                        # Avoid inflating past reasonable count per chunk
                        pass
            if not parsed_any:
                warnings.append(
                    f"{file_path}: syntax fallback ({module_err.msg} at line {module_err.lineno})"
                )

    return functions, classes, test_functions, assertions, negative_tests, stubs, warnings


def inspect_unified_diff(diff_text: str) -> DiffInspection:
    """Parse a unified diff into exact added/removed line maps and AST metrics."""
    text = str(diff_text or "")
    added_files: list[str] = []
    modified_files: list[str] = []
    added_lines_by_file: dict[str, list[tuple[int, str]]] = {}
    removed_lines_by_file: dict[str, list[tuple[int, str]]] = {}
    hunks_by_file: dict[str, list[list[tuple[int, str]]]] = {}

    current_file: str | None = None
    current_old_path: str | None = None
    current_hunk_added: list[tuple[int, str]] | None = None
    old_line = 0
    new_line = 0
    is_new_file = False
    is_deleted_file = False

    def _flush_hunk() -> None:
        nonlocal current_hunk_added
        if current_file and current_hunk_added:
            hunks_by_file.setdefault(current_file, []).append(current_hunk_added)
        current_hunk_added = None

    def _record_file(path: str, *, new_file: bool, deleted: bool) -> None:
        if deleted or not path or path == "/dev/null":
            return
        if new_file:
            if path not in added_files:
                added_files.append(path)
        else:
            if path not in added_files and path not in modified_files:
                modified_files.append(path)

    for raw_line in text.splitlines():
        gm = _DIFF_GIT_RE.match(raw_line)
        if gm:
            _flush_hunk()
            current_old_path = _normalize_path(gm.group(1))
            current_file = _normalize_path(gm.group(2))
            is_new_file = False
            is_deleted_file = False
            continue

        if raw_line.startswith("new file mode "):
            is_new_file = True
            continue
        if raw_line.startswith("deleted file mode "):
            is_deleted_file = True
            continue

        if raw_line.startswith("--- "):
            _flush_hunk()
            old_tok = raw_line[4:].split("\t", 1)[0].strip()
            if old_tok == "/dev/null":
                is_new_file = True
                current_old_path = None
            elif old_tok.startswith("a/"):
                current_old_path = _normalize_path(old_tok[2:])
            else:
                current_old_path = _normalize_path(old_tok)
            continue

        if raw_line.startswith("+++ "):
            _flush_hunk()
            new_tok = raw_line[4:].split("\t", 1)[0].strip()
            if new_tok == "/dev/null":
                is_deleted_file = True
                current_file = current_old_path
            else:
                if new_tok.startswith("b/"):
                    current_file = _normalize_path(new_tok[2:])
                else:
                    current_file = _normalize_path(new_tok)
                _record_file(current_file, new_file=is_new_file, deleted=is_deleted_file)
            continue

        hm = _HUNK_HEADER_RE.match(raw_line)
        if hm:
            _flush_hunk()
            old_line = int(hm.group(1))
            new_line = int(hm.group(3))
            current_hunk_added = []
            continue

        if current_file is None:
            continue

        if raw_line.startswith("\\ No newline at end of file"):
            continue

        if raw_line.startswith("+"):
            line_text = raw_line[1:]
            added_lines_by_file.setdefault(current_file, []).append((new_line, line_text))
            if current_hunk_added is None:
                current_hunk_added = []
            current_hunk_added.append((new_line, line_text))
            new_line += 1
        elif raw_line.startswith("-"):
            line_text = raw_line[1:]
            removed_lines_by_file.setdefault(current_file, []).append((old_line, line_text))
            old_line += 1
        elif raw_line.startswith(" "):
            old_line += 1
            new_line += 1

    _flush_hunk()

    added_functions: list[str] = []
    added_classes: list[str] = []
    added_test_functions: list[str] = []
    stub_functions: list[str] = []
    added_cli_commands: list[str] = []
    parse_warnings: list[str] = []
    assertion_count = 0
    negative_test_count = 0

    for file_path, lines in added_lines_by_file.items():
        joined = "\n".join(text for _, text in lines)
        added_cli_commands.extend(_extract_cli_commands_from_text(joined))
        if not file_path.endswith(".py"):
            continue
        hunks = hunks_by_file.get(file_path) or [lines]
        fns, cls, test_fns, asserts, negs, stubs, warns = _parse_python_hunks(
            file_path, hunks
        )
        added_functions.extend(fns)
        added_classes.extend(cls)
        added_test_functions.extend(test_fns)
        assertion_count += asserts
        negative_test_count += negs
        stub_functions.extend(stubs)
        parse_warnings.extend(warns)

    return DiffInspection(
        added_files=added_files,
        modified_files=modified_files,
        added_lines_by_file=added_lines_by_file,
        removed_lines_by_file=removed_lines_by_file,
        added_functions=_dedupe_keep_order(added_functions),
        added_classes=_dedupe_keep_order(added_classes),
        added_test_functions=_dedupe_keep_order(added_test_functions),
        assertion_count=assertion_count,
        negative_test_count=negative_test_count,
        stub_functions=_dedupe_keep_order(stub_functions),
        added_cli_commands=_dedupe_keep_order(added_cli_commands),
        parse_warnings=parse_warnings,
    )


def is_valid_unified_diff(diff_text: str) -> bool:
    """Return True if diff_text is empty/whitespace or looks like a unified diff."""
    text = str(diff_text or "")
    if not text.strip():
        return True
    if "diff --git " in text or "\n@@ " in text or text.startswith("@@ "):
        return True
    has_old = text.startswith("--- ") or "\n--- " in text
    has_new = text.startswith("+++ ") or "\n+++ " in text
    return has_old and has_new


def _strip_py_comment(line: str) -> str:
    """Strip trailing Python # comments outside quoted strings."""
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote is not None:
            escaped = True
            continue
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in {"'", '"'}:
            in_quote = ch
        elif ch == "#":
            return line[:idx]
    return line


_TRIVIAL_STUB_LINE_RE = re.compile(
    r"^(?:pass|\.\.\.|raise\s+NotImplementedError(?:\(.*\))?|return(?:\s+(?:None|True|False|0|0\.0|\{\}|\[\]|\"\"|''))?)$"
)


def _scan_text_for_deferrals(
    text: str,
    *,
    file_path: str,
    line_number: int,
) -> list[ScopeFinding]:
    findings: list[ScopeFinding] = []
    for clause in _CLAUSE_SPLIT_RE.split(text):
        stripped = clause.strip()
        if not stripped:
            continue
        match = _DEFERRAL_PHRASE_RE.search(stripped)
        if not match:
            continue
        prefix = stripped[: match.start()]
        if _DEFERRAL_NEGATION_RE.search(prefix):
            continue
        severity = "P0" if _DEFERRAL_STUB_RE.search(stripped) else "P1"
        findings.append(
            ScopeFinding(
                family="deferred_to_v2",
                severity=severity,
                evidence=match.group(0),
                message=(
                    f"Ungrounded deferral '{match.group(0)}' detected in "
                    f"{file_path or 'pr_summary'}."
                ),
                file_path=file_path,
                line_number=line_number,
            )
        )
    return findings


def detect_deferred_to_v2(
    inspection: DiffInspection,
    *,
    pr_summary: str = "",
) -> list[ScopeFinding]:
    """Detect negation-safe ungrounded deferrals in added lines and PR summary."""
    findings: list[ScopeFinding] = []
    for file_path, lines in inspection.added_lines_by_file.items():
        for line_no, text in lines:
            findings.extend(
                _scan_text_for_deferrals(text, file_path=file_path, line_number=line_no)
            )

    if pr_summary:
        for line_no, text in enumerate(pr_summary.splitlines(), start=1):
            findings.extend(
                _scan_text_for_deferrals(text, file_path="pr_summary", line_number=line_no)
            )

    # Multiple deferral findings indicate systemic scope narrowing -> escalate to P0.
    if len(findings) >= 2:
        findings = [
            ScopeFinding(
                family=f.family,
                severity="P0",
                evidence=f.evidence,
                message=f.message,
                file_path=f.file_path,
                line_number=f.line_number,
            )
            for f in findings
        ]
    return findings


def detect_dropped_requirements(
    spec: ScopeSpec,
    inspection: DiffInspection,
    *,
    diff_text: str = "",
) -> list[ScopeFinding]:
    """Compare brief requirements against added/modified files and added code."""
    touched_files = set(inspection.added_files) | set(inspection.modified_files)
    py_code_lines: list[str] = []
    for file_path, lines in inspection.added_lines_by_file.items():
        if not file_path.endswith(".py"):
            continue
        for _, text in lines:
            code_only = _strip_py_comment(text).strip()
            if code_only:
                py_code_lines.append(code_only)

    if not py_code_lines and not inspection.added_lines_by_file and diff_text:
        for line in diff_text.splitlines():
            if line.startswith("+") and not line.startswith("+++ "):
                code_only = _strip_py_comment(line[1:]).strip()
                if code_only:
                    py_code_lines.append(code_only)

    added_code_text = "\n".join(py_code_lines)
    added_code_tokens = set(_TOKEN_RE.findall(added_code_text))
    present_symbols = (
        set(inspection.added_functions)
        | set(inspection.added_classes)
        | added_code_tokens
    )
    cli_lower_set = {cmd.lower() for cmd in inspection.added_cli_commands}
    added_code_lower = added_code_text.lower()

    missing_modules: list[str] = []
    for mod in spec.required_modules:
        mod_norm = _normalize_path(mod)
        if not any(
            tf == mod_norm or tf.endswith(f"/{mod_norm}")
            for tf in touched_files
        ):
            missing_modules.append(mod_norm)

    missing_symbols: list[str] = []
    for sym in spec.required_symbols:
        if sym not in present_symbols:
            missing_symbols.append(sym)

    missing_cli: list[str] = []
    for cmd in spec.required_cli_commands:
        tokens = cmd.lower().split()
        cmd_tokens = tokens[1:] if tokens and tokens[0] == "fractalpus" else tokens
        if not cmd_tokens:
            continue
        if len(cmd_tokens) >= 2:
            parent_tok = cmd_tokens[0]
            sub_tok = cmd_tokens[-1]
            if not (parent_tok in cli_lower_set and sub_tok in cli_lower_set):
                missing_cli.append(cmd)
        else:
            only_tok = cmd_tokens[0]
            if only_tok not in cli_lower_set and only_tok not in added_code_lower:
                missing_cli.append(cmd)

    missing_tests = False
    if (
        spec.min_tests is not None
        and len(inspection.added_test_functions) < spec.min_tests
    ):
        missing_tests = True

    total_required = (
        len(spec.required_modules)
        + len(spec.required_symbols)
        + len(spec.required_cli_commands)
        + (1 if spec.min_tests is not None else 0)
    )
    total_missing = (
        len(missing_modules)
        + len(missing_symbols)
        + len(missing_cli)
        + (1 if missing_tests else 0)
    )
    if total_missing == 0:
        return []

    major_drop = (
        bool(missing_modules)
        or (total_required > 0 and (total_missing / total_required) >= 0.5)
    )
    severity = "P0" if major_drop else "P1"

    findings: list[ScopeFinding] = []
    for mod in missing_modules:
        findings.append(
            ScopeFinding(
                family="dropped_requirements",
                severity="P0",
                evidence=mod,
                message=f"Required module '{mod}' is missing from diff.",
                file_path=mod,
            )
        )
    for sym in missing_symbols:
        findings.append(
            ScopeFinding(
                family="dropped_requirements",
                severity=severity,
                evidence=sym,
                message=f"Required symbol '{sym}' was not found in added diff lines.",
            )
        )
    for cmd in missing_cli:
        findings.append(
            ScopeFinding(
                family="dropped_requirements",
                severity=severity,
                evidence=cmd,
                message=f"Required CLI command '{cmd}' was not found in diff.",
            )
        )
    if missing_tests and spec.min_tests is not None:
        findings.append(
            ScopeFinding(
                family="dropped_requirements",
                severity=severity,
                evidence=f"tests={len(inspection.added_test_functions)}<{spec.min_tests}",
                message=(
                    f"Added test count ({len(inspection.added_test_functions)}) is below "
                    f"required minimum ({spec.min_tests})."
                ),
            )
        )
    return findings


def detect_toy_happy_path_slice(inspection: DiffInspection) -> list[ScopeFinding]:
    """Detect stub production code, assertion-free tests, and happy-path-only tests."""
    findings: list[ScopeFinding] = []

    prod_files = [
        p
        for p in inspection.added_lines_by_file
        if p.endswith(".py") and not _is_test_path(p) and not _is_init_path(p)
    ]
    prod_functions: list[str] = []
    for p in prod_files:
        for _, line in inspection.added_lines_by_file[p]:
            dm = _DEF_LINE_RE.match(line)
            if dm:
                prod_functions.append(dm.group(1))
    prod_functions = _dedupe_keep_order(prod_functions)

    for stub in inspection.stub_functions:
        findings.append(
            ScopeFinding(
                family="toy_happy_path_slice",
                severity="P1",
                evidence=stub,
                message=f"Added function '{stub}' appears to be a stub or trivial placeholder.",
            )
        )

    # Detect replacing substantive removed logic with pass / ... / NotImplementedError / trivial return.
    for file_path in prod_files:
        removed_lines = inspection.removed_lines_by_file.get(file_path, [])
        added_lines = inspection.added_lines_by_file.get(file_path, [])
        if not removed_lines or not added_lines:
            continue
        substantive_removed = [
            _strip_py_comment(t).strip()
            for _, t in removed_lines
            if _strip_py_comment(t).strip()
            and not _DEF_LINE_RE.match(t)
            and not _CLASS_LINE_RE.match(t)
            and not _TRIVIAL_STUB_LINE_RE.match(_strip_py_comment(t).strip())
            and not _strip_py_comment(t).strip().startswith(('"', "'"))
        ]
        meaningful_added = [
            (ln, _strip_py_comment(t).strip())
            for ln, t in added_lines
            if _strip_py_comment(t).strip()
            and not _DEF_LINE_RE.match(t)
            and not _CLASS_LINE_RE.match(t)
            and not _strip_py_comment(t).strip().startswith(('"', "'"))
        ]
        if substantive_removed and meaningful_added:
            stub_hit: tuple[int, str] | None = None
            if all(_TRIVIAL_STUB_LINE_RE.match(code) for _, code in meaningful_added):
                stub_hit = meaningful_added[0]
            else:
                for idx, (ln, code) in enumerate(meaningful_added):
                    if not re.match(
                        r"^(?:pass|\.\.\.|raise\s+NotImplementedError(?:\(.*\))?)$",
                        code,
                    ):
                        continue
                    prev_code = meaningful_added[idx - 1][1] if idx > 0 else ""
                    if prev_code.startswith("except"):
                        continue
                    stub_hit = (ln, code)
                    break
            if stub_hit is not None:
                first_ln, first_code = stub_hit
                findings.append(
                    ScopeFinding(
                        family="toy_happy_path_slice",
                        severity="P0",
                        evidence=first_code,
                        message=(
                            f"Substantive logic in {file_path} was replaced with stub "
                            f"'{first_code}'."
                        ),
                        file_path=file_path,
                        line_number=first_ln,
                    )
                )

    if prod_functions and inspection.stub_functions:
        stub_ratio = len(inspection.stub_functions) / max(1, len(prod_functions))
        if stub_ratio >= 0.5:
            findings.append(
                ScopeFinding(
                    family="toy_happy_path_slice",
                    severity="P0",
                    evidence=f"stub_ratio={len(inspection.stub_functions)}/{len(prod_functions)}",
                    message=(
                        f"Production stub ratio ({stub_ratio:.2f}) meets or exceeds 0.50 "
                        f"({len(inspection.stub_functions)}/{len(prod_functions)} functions)."
                    ),
                )
            )

    if inspection.added_test_functions:
        if inspection.assertion_count == 0:
            findings.append(
                ScopeFinding(
                    family="toy_happy_path_slice",
                    severity="P0",
                    evidence=f"tests={len(inspection.added_test_functions)},assertions=0",
                    message=(
                        f"Added {len(inspection.added_test_functions)} test function(s) "
                        "with zero assertions."
                    ),
                )
            )
        elif inspection.negative_test_count == 0:
            findings.append(
                ScopeFinding(
                    family="toy_happy_path_slice",
                    severity="P1",
                    evidence=f"tests={len(inspection.added_test_functions)},negative=0",
                    message=(
                        "Added tests exercise only happy paths; zero negative/error/edge "
                        "test cases detected."
                    ),
                )
            )

    return findings


def _extract_numeric_assignments(
    lines: list[tuple[int, str]],
) -> dict[str, list[tuple[int, str, float]]]:
    extracted: dict[str, list[tuple[int, str, float]]] = {}
    for line_no, text in lines:
        stripped = text.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for match in _COMPARISON_ASSIGN_RE.finditer(text):
            name = match.group(1)
            op = match.group(2)
            try:
                val = float(match.group(3))
            except ValueError:
                continue
            extracted.setdefault(name, []).append((line_no, op, val))
    return extracted


def _extract_brief_threshold_ops(brief_text: str) -> dict[str, str]:
    ops: dict[str, str] = {}
    for pat in (_THRESHOLD_BRIEF_RE, _THRESHOLD_BRIEF_GENERIC_RE):
        for match in pat.finditer(str(brief_text or "")):
            name = match.group(1).strip().lower()
            if name != "min_tests":
                ops[name] = match.group(2)
    return ops


def _extract_ast_cap_hits_with_dedent(
    added_text: str,
    file_path: str,
) -> list[dict[str, Any]]:
    """Run extract_hard_cap_ast_evidence, dedenting and wrapping indented hunks."""
    dedented = textwrap.dedent(added_text)
    if not dedented.strip():
        return []
    try:
        ast.parse(dedented, filename=file_path)
        return extract_hard_cap_ast_evidence(dedented, path=file_path)
    except (SyntaxError, ValueError):
        wrapped = "def _scope_probe():\n" + textwrap.indent(dedented, "    ")
        raw_hits = extract_hard_cap_ast_evidence(wrapped, path=file_path)
        adjusted: list[dict[str, Any]] = []
        for hit in raw_hits:
            copy = dict(hit)
            copy["line"] = max(1, int(copy.get("line", 2) or 2) - 1)
            adjusted.append(copy)
        return adjusted


def detect_lowered_thresholds(
    inspection: DiffInspection,
    spec: ScopeSpec | None = None,
) -> list[ScopeFinding]:
    """Detect weakened numeric thresholds and newly introduced concurrency caps."""
    findings: list[ScopeFinding] = []
    all_files = sorted(
        set(inspection.added_lines_by_file) | set(inspection.removed_lines_by_file)
    )

    for file_path in all_files:
        removed_map = _extract_numeric_assignments(
            inspection.removed_lines_by_file.get(file_path, [])
        )
        added_map = _extract_numeric_assignments(
            inspection.added_lines_by_file.get(file_path, [])
        )

        for name in sorted(set(removed_map) & set(added_map)):
            rem_entries = removed_map[name]
            add_entries = added_map[name]
            seen_pair_keys: set[tuple[str, float, float]] = set()

            def _check_pair(
                old_entry: tuple[int, str, float],
                new_entry: tuple[int, str, float],
                *,
                _fp: str = file_path,
                _name: str = name,
                _seen: set[tuple[str, float, float]] = seen_pair_keys,
            ) -> None:
                old_line_no, old_op, old_val = old_entry
                new_line_no, new_op, new_val = new_entry
                if new_val == old_val:
                    return
                key = (_name, old_val, new_val)
                if key in _seen:
                    return
                is_lower_bound_op = old_op in {">=", ">"} and new_op in {">=", ">"}
                is_upper_bound_op = old_op in {"<=", "<"} and new_op in {"<=", "<"}
                is_assign_op = old_op in {"=", ":", "=="} and new_op in {"=", ":", "=="}
                if (is_lower_bound_op and new_val < old_val) or (
                    is_assign_op
                    and _LOWER_BOUND_NAME_RE.search(_name)
                    and not _UPPER_BOUND_NAME_RE.search(_name)
                    and new_val < old_val
                ):
                    _seen.add(key)
                    findings.append(
                        ScopeFinding(
                            family="lowered_thresholds",
                            severity="P0",
                            evidence=f"{_name}: {old_op} {old_val} -> {new_op} {new_val}",
                            message=(
                                f"Lower-bound threshold '{_name}' was weakened in {_fp} "
                                f"({old_val} -> {new_val})."
                            ),
                            file_path=_fp,
                            line_number=new_line_no or old_line_no,
                        )
                    )
                elif (is_upper_bound_op and new_val > old_val) or (
                    is_assign_op
                    and _UPPER_BOUND_NAME_RE.search(_name)
                    and new_val > old_val
                ):
                    _seen.add(key)
                    findings.append(
                        ScopeFinding(
                            family="lowered_thresholds",
                            severity="P0",
                            evidence=f"{_name}: {old_op} {old_val} -> {new_op} {new_val}",
                            message=(
                                f"Upper-bound threshold '{_name}' was loosened in {_fp} "
                                f"({old_val} -> {new_val})."
                            ),
                            file_path=_fp,
                            line_number=new_line_no or old_line_no,
                        )
                    )

            for old_entry, new_entry in zip(rem_entries, add_entries):
                _check_pair(old_entry, new_entry)
            if len(rem_entries) != len(add_entries):
                max_old = max(rem_entries, key=lambda e: e[2])
                min_new = min(add_entries, key=lambda e: e[2])
                min_old = min(rem_entries, key=lambda e: e[2])
                max_new = max(add_entries, key=lambda e: e[2])
                _check_pair(max_old, min_new)
                _check_pair(min_old, max_new)

    if spec and spec.numeric_thresholds:
        brief_ops = _extract_brief_threshold_ops(spec.raw_brief)
        for file_path, lines in inspection.added_lines_by_file.items():
            added_map = _extract_numeric_assignments(lines)
            for req_name, req_val in spec.numeric_thresholds.items():
                brief_op = brief_ops.get(req_name.lower(), "")
                is_upper_bound = (brief_op in {"<=", "<"}) or (
                    brief_op not in {">=", ">"}
                    and bool(_UPPER_BOUND_NAME_RE.search(req_name))
                )
                for added_name, entries in added_map.items():
                    if added_name.lower() != req_name.lower():
                        continue
                    for line_no, op, actual_val in entries:
                        if is_upper_bound and op in {"<=", "<", "=", ":", "=="}:
                            if actual_val > req_val:
                                findings.append(
                                    ScopeFinding(
                                        family="lowered_thresholds",
                                        severity="P0",
                                        evidence=f"{added_name}: {actual_val} > {req_val}",
                                        message=(
                                            f"Threshold '{added_name}' in {file_path} ({actual_val}) "
                                            f"exceeds brief upper bound ({req_val})."
                                        ),
                                        file_path=file_path,
                                        line_number=line_no,
                                    )
                                )
                        elif not is_upper_bound and actual_val < req_val:
                            findings.append(
                                ScopeFinding(
                                    family="lowered_thresholds",
                                    severity="P0",
                                    evidence=f"{added_name}: {actual_val} < {req_val}",
                                    message=(
                                        f"Threshold '{added_name}' in {file_path} ({actual_val}) "
                                        f"is below brief requirement ({req_val})."
                                    ),
                                    file_path=file_path,
                                    line_number=line_no,
                                )
                            )

    # Reuse SSOT anti_sandbag_auditor scanners for invented concurrency caps.
    for file_path, lines in inspection.added_lines_by_file.items():
        if not lines:
            continue
        added_text = "\n".join(text for _, text in lines)
        seen_cap_hits: set[tuple[int, str]] = set()
        cap_findings = _scan_text_for_invented_caps(added_text, path=file_path)
        for cf in cap_findings:
            mapped_line = (
                lines[cf.line - 1][0]
                if 1 <= cf.line <= len(lines)
                else cf.line
            )
            dedupe_key = (mapped_line, cf.evidence.lower())
            if dedupe_key in seen_cap_hits:
                continue
            seen_cap_hits.add(dedupe_key)
            findings.append(
                ScopeFinding(
                    family="lowered_thresholds",
                    severity="P0",
                    evidence=cf.evidence,
                    message=cf.message,
                    file_path=file_path,
                    line_number=mapped_line,
                )
            )
        if file_path.endswith(".py"):
            ast_hits = _extract_ast_cap_hits_with_dedent(added_text, file_path)
            for hit in ast_hits:
                ev_line = int(hit.get("line", 1) or 1)
                mapped_line = (
                    lines[ev_line - 1][0]
                    if 1 <= ev_line <= len(lines)
                    else ev_line
                )
                evidence_str = str(
                    hit.get("snippet") or hit.get("symbol") or hit.get("kind") or ""
                ).strip()
                dedupe_key = (mapped_line, evidence_str.lower())
                if dedupe_key in seen_cap_hits:
                    continue
                seen_cap_hits.add(dedupe_key)
                sym = str(hit.get("symbol") or evidence_str)
                kind = str(hit.get("kind") or "hard_cap_constant")
                findings.append(
                    ScopeFinding(
                        family="lowered_thresholds",
                        severity="P0",
                        evidence=evidence_str,
                        message=(
                            f"AST hard-cap evidence '{kind}' ({sym}) introduced in "
                            f"{file_path} while topology concurrency caps are unlimited."
                        ),
                        file_path=file_path,
                        line_number=mapped_line,
                    )
                )

    return findings


def _compute_family_score(findings: Sequence[ScopeFinding]) -> float:
    survival = 1.0
    for f in findings:
        sev = f.severity.upper()
        if sev == "P0":
            w = 0.72
        elif sev == "P1":
            w = 0.35
        else:
            w = 0.15
        survival *= 1.0 - w
    return _clamp01(1.0 - survival)


def _fallback_decision_envelope(
    producer_id: str,
    consumer_id: str,
    activation_mechanism: str,
    *,
    before: Any,
    after: Any,
    receipt_id: str,
    provenance: str,
    effective: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    contract = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": producer_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "producer_id": producer_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": 0,
        "behavioral_delta": {
            "changed": before != after,
            "before": before,
            "after": after,
            "receipt_id": receipt_id,
        },
    }
    return contract, effect


def score_scope_delivery(
    brief_text: str,
    diff_text: str,
    *,
    pr_summary: str = "",
    verifier_weights: Mapping[str, float] | None = None,
    verifier_votes: Mapping[str, float] | Sequence[Mapping[str, Any]] | None = None,
    escalate_threshold: float = 0.25,
    hold_threshold: float = 0.60,
    ops_dir: str | None = None,
    provenance: str = "live_execution",
) -> DualBladeScopeReport:
    """Score a diff against its brief and emit a 3-outcome Legible Net verdict."""
    for label, val in (
        ("escalate_threshold", escalate_threshold),
        ("hold_threshold", hold_threshold),
    ):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"{label} must be a finite float in [0.0, 1.0], got {val!r}")
        if not math.isfinite(val):
            raise ValueError(f"{label} must be finite, got {val!r}")
        if not (0.0 <= float(val) <= 1.0):
            raise ValueError(f"{label} must be within [0.0, 1.0], got {val!r}")
    if float(escalate_threshold) > float(hold_threshold):
        raise ValueError(
            f"escalate_threshold ({escalate_threshold}) must be <= hold_threshold ({hold_threshold})"
        )

    is_effective = bool(str(brief_text or "").strip() and str(diff_text or "").strip())
    spec = parse_brief_scope(brief_text)
    inspection = inspect_unified_diff(diff_text)

    f_deferred = detect_deferred_to_v2(inspection, pr_summary=pr_summary)
    f_dropped = detect_dropped_requirements(spec, inspection, diff_text=diff_text)
    f_toy = detect_toy_happy_path_slice(inspection)
    f_lowered = detect_lowered_thresholds(inspection, spec=spec)

    grouped: dict[str, list[ScopeFinding]] = {
        "deferred_to_v2": f_deferred,
        "dropped_requirements": f_dropped,
        "toy_happy_path_slice": f_toy,
        "lowered_thresholds": f_lowered,
    }
    all_findings = f_deferred + f_dropped + f_toy + f_lowered

    family_scores = {
        fam: _compute_family_score(grouped[fam]) for fam in FAILURE_FAMILIES
    }

    # Noisy-OR across family scores so any P0 clearly clears hold_threshold.
    survival = 1.0
    for score in family_scores.values():
        survival *= 1.0 - _clamp01(score)
    structural_risk = _clamp01(1.0 - survival)

    consensus: dict[str, Any] | None = None
    risk_score = structural_risk
    if verifier_votes:
        from fractalpus.epistemic_calibration.verifier_brier_engine import (
            weighted_verifier_vote,
        )

        consensus = weighted_verifier_vote(
            verifier_votes, dict(verifier_weights or {})
        )
        raw_consensus_risk = consensus.get("weighted_p_bug")
        if raw_consensus_risk is None:
            raw_consensus_risk = consensus.get("block_share", 0.0)
        consensus_risk = _clamp01(float(raw_consensus_risk or 0.0))
        # Blend carefully while never letting consensus suppress hard structural risk.
        blended = max(structural_risk, 0.55 * structural_risk + 0.45 * consensus_risk)
        risk_score = _clamp01(blended)

    has_p0 = any(f.severity.upper() == "P0" for f in all_findings)
    has_p1 = any(f.severity.upper() == "P1" for f in all_findings)

    if has_p0 or risk_score >= hold_threshold:
        verdict = "hold"
    elif risk_score >= escalate_threshold or has_p1:
        verdict = "escalate"
    else:
        verdict = "act"

    counts_by_fam = {fam: len(grouped[fam]) for fam in FAILURE_FAMILIES if grouped[fam]}
    if all_findings:
        summary_parts = [f"{k}={v}" for k, v in counts_by_fam.items()]
        rationale = (
            f"verdict={verdict} risk={risk_score:.3f} findings={len(all_findings)} "
            f"({', '.join(summary_parts)})"
        )
    else:
        rationale = f"verdict={verdict} risk={risk_score:.3f} no scope-narrowing findings"

    if consensus is not None:
        rationale += (
            f"; verifier_consensus={consensus.get('decision', consensus.get('verdict', 'unknown'))}"
        )

    receipt_id = f"dual-blade:{verdict}:{len(all_findings)}:{risk_score:.3f}"
    try:
        from fractalpus.epistemic_calibration.verifier_brier_engine import (
            build_decision_envelope,
        )

        decision_contract, decision_effect = build_decision_envelope(
            _ORGAN_ID,
            "fractalpus.merge_gate",
            "dual_blade_scope_audit",
            before={"verdict": "pending", "risk_score": 0.0},
            after={"verdict": verdict, "risk_score": round(risk_score, 6)},
            receipt_id=receipt_id,
            provenance=provenance,
            effective=is_effective,
        )
    except Exception:
        decision_contract, decision_effect = _fallback_decision_envelope(
            _ORGAN_ID,
            "fractalpus.merge_gate",
            "dual_blade_scope_audit",
            before={"verdict": "pending", "risk_score": 0.0},
            after={"verdict": verdict, "risk_score": round(risk_score, 6)},
            receipt_id=receipt_id,
            provenance=provenance,
            effective=is_effective,
        )

    if ops_dir is not None:
        try:
            record_organ_activation(
                _ORGAN_ID,
                invoked=True,
                effective=is_effective,
                ops_dir=ops_dir,
                provenance=provenance,
                detail={
                    "verdict": verdict,
                    "risk_score": round(risk_score, 6),
                    "finding_count": len(all_findings),
                },
                decision_contract=decision_contract,
                decision_effect=decision_effect,
            )
        except Exception:
            pass

    return DualBladeScopeReport(
        verdict=verdict,
        risk_score=risk_score,
        family_scores=family_scores,
        findings=all_findings,
        scope_spec=spec,
        diff_inspection=inspection,
        weighted_verifier_consensus=consensus,
        rationale=rationale,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
    )


__all__ = [
    "FAILURE_FAMILIES",
    "VALID_VERDICTS",
    "ScopeFinding",
    "ScopeSpec",
    "DiffInspection",
    "DualBladeScopeReport",
    "parse_brief_scope",
    "inspect_unified_diff",
    "detect_deferred_to_v2",
    "detect_dropped_requirements",
    "detect_toy_happy_path_slice",
    "detect_lowered_thresholds",
    "score_scope_delivery",
    "is_valid_unified_diff",
]
