# cli-only-intentional: reason=CI and CLI pre-merge anti-mock-tautology quality gate expiry=2027-06-30
"""Anti-Cement & Anti-Mock-Tautology (TDD_THEATER) Behavioral PR Gate.

Pure Python 3.10+ stdlib AST scanner detecting:
- TDD_THEATER: tests that assert a mock's own configured return_value or trivial
  self-call mock assertions without exercising real unmocked logic.
- CEMENT_PIN: brittle exact count/set/list pins on dynamic inventories,
  ``__all__``, Python versions, CI workflow filenames, or static semver pins.
- INVENTED_CAP: hardcoded concurrency/worker/tab/seat caps and clamping helpers.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0"

_DYNAMIC_INVENTORY_NAMES = frozenset(
    {
        "skills",
        "commands",
        "roles",
        "levels",
        "hooks",
        "workflows",
        "__all__",
    }
)

_PYTHON_VERSION_PIN_RE = re.compile(r"^3\.\d+(?:\.\d+)?$")
_CI_WORKFLOW_PIN_RE = re.compile(
    r"^(?:\.github/workflows/)?[A-Za-z0-9_.-]+\.(?:ya?ml)$", re.IGNORECASE
)
_SEMVER_PIN_RE = re.compile(r"^v?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9_.-]+)?$")
_VERSION_SYMBOL_NAMES = frozenset({"__version__", "VERSION"})

_CAP_NAME_RE = re.compile(
    r"^(?:"
    r"HARD_CAP_[A-Z0-9_]+"
    r"|MAX_WORKERS"
    r"|MAX_SEATS"
    r"|MAX_TABS"
    r"|MAX_PARALLEL_[A-Z0-9_]+"
    r"|MAX_CONCURRENCY[A-Z0-9_]*"
    r"|DEFAULT_MAX_WORKERS"
    r"|WORKER_CAP"
    r"|TAB_CAP"
    r"|SEAT_CAP"
    r")$"
)

_CLAMP_FUNC_RE = re.compile(r"^clamp_[a-z0-9_]*(?:concurrency|workers)$")


_REMEDIATION_HINTS: dict[str, str] = {
    "TDD_THEATER_SELF_CALL_ASSERT": (
        "Invoke the real unmocked entrypoint or module function and assert on its "
        "observable output or state transition instead of calling a mock alias directly."
    ),
    "TDD_THEATER_MOCK_RETURN_ASSERT": (
        "Exercise real production logic with authentic inputs and assert behavioral "
        "invariants instead of asserting a mock's own configured return_value."
    ),
    "TDD_THEATER_MISSING_LIVE_ENTRYPOINT": (
        "Add at least one call to a real unmocked production entrypoint (CLI, function, "
        "or class method) and assert its real behavioral output."
    ),
    "CEMENT_PIN_EXACT_COUNT": (
        "Replace exact count equality (== N) on dynamic inventories with behavioral "
        "membership or lower-bound checks (e.g., 'expected in items' or 'len(items) >= 1')."
    ),
    "CEMENT_PIN_ALL_EXACT": (
        "Replace exact '==' on __all__ with subset/membership checks "
        "(e.g., {'symbol'}.issubset(set(mod.__all__)))."
    ),
    "CEMENT_PIN_KEYS_EXACT": (
        "Replace exact '==' on .keys() with subset/membership checks "
        "(e.g., {'required_key'}.issubset(result.keys()))."
    ),
    "CEMENT_PIN_PYTHON_VERSION": (
        "Avoid pinning a specific Python version string in tests; assert behavioral "
        "compatibility or runtime feature support instead."
    ),
    "CEMENT_PIN_CI_WORKFLOW": (
        "Avoid pinning CI workflow filenames in tests; verify the underlying script "
        "or CLI contract directly."
    ),
    "CEMENT_PIN_SEMVER": (
        "Avoid pinning an exact semver string; validate semver format or monotonicity "
        "instead of equality against a hardcoded version."
    ),
    "INVENTED_CAP_CONSTANT": (
        "Remove the hardcoded concurrency/worker/tab cap constant and govern "
        "parallelism dynamically via system resources or backpressure."
    ),
    "INVENTED_CAP_CLAMP_FUNC": (
        "Remove the artificial clamping helper and allow unbounded disjoint parallelism "
        "bounded only by coupling and real resource limits."
    ),
    "INVENTED_CAP_CLAMP": (
        "Remove min(..., CAP) clamping and let runtime backpressure govern concurrency."
    ),
    "PARSE_ERROR": (
        "Fix the Python syntax error so the AST quality gate can parse the file."
    ),
}


def remediation_hint_for_rule(rule_id: str, symbol: str = "") -> str:
    """Return an actionable remediation hint for a given gate rule_id."""
    hint = _REMEDIATION_HINTS.get(
        rule_id,
        "Replace brittle mocks or static pins with real behavioral assertions.",
    )
    if symbol and symbol not in hint:
        return f"{hint} (Target: {symbol})"
    return hint


@dataclass(frozen=True)
class Finding:
    rule_id: str
    category: str
    severity: str
    file: str
    line: int
    col: int
    symbol: str
    message: str
    snippet: str
    remediation_hint: str = ""

    def __post_init__(self) -> None:
        if not self.remediation_hint:
            object.__setattr__(
                self,
                "remediation_hint",
                remediation_hint_for_rule(self.rule_id, self.symbol),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "category": self.category,
            "severity": self.severity,
            "file": self.file,
            "line": self.line,
            "col": self.col,
            "symbol": self.symbol,
            "message": self.message,
            "snippet": self.snippet,
            "remediation_hint": self.remediation_hint,
        }


@dataclass(frozen=True)
class GateReport:
    ok: bool
    files_scanned: int
    scanned_files: list[str]
    findings: list[Finding]
    counts_by_category: dict[str, int]
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "files_scanned": self.files_scanned,
            "scanned_files": list(self.scanned_files),
            "findings": [f.to_dict() for f in self.findings],
            "counts_by_category": dict(self.counts_by_category),
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=False)

    def exit_code(self) -> int:
        return 0 if self.ok else 1


def _normalize_display_path(path: Path, repo_root: Path | None = None) -> str:
    if repo_root is not None:
        try:
            rel = path.resolve().relative_to(repo_root.resolve())
            return rel.as_posix()
        except ValueError:
            pass
    return path.as_posix()


def _is_test_path(file_path: str | Path) -> bool:
    posix = Path(file_path).as_posix()
    name = Path(posix).name
    parts = Path(posix).parts
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if name.endswith("_test.py"):
        return True
    return bool("tests" in parts and name.endswith(".py"))


def _matches_repo_python_target(rel_posix: str) -> bool:
    if not rel_posix.endswith(".py"):
        return False
    if rel_posix.startswith("fractalpus/"):
        return True
    if rel_posix.startswith("tests/"):
        name = Path(rel_posix).name
        if name.startswith("test_") or name.endswith("_test.py"):
            return True
    return False


def _get_snippet(lines: Sequence[str], lineno: int) -> str:
    if 1 <= lineno <= len(lines):
        return lines[lineno - 1].strip()
    return ""


def _resolve_repo_path(raw: str | Path, root: Path) -> Path:
    p = Path(raw)
    if p.is_absolute():
        return p.resolve()
    return (root / p).resolve()


def _git_changed_files(repo_root: Path, base_ref: str) -> list[str]:
    candidates = [
        ["git", "diff", "--name-only", "--diff-filter=ACMR", f"{base_ref}...HEAD"],
        ["git", "diff", "--name-only", "--diff-filter=ACMR", base_ref],
    ]
    for cmd in candidates:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return []


def discover_target_files(
    repo_root: str | Path = ".",
    files: Sequence[str | Path] | None = None,
    changed_files: Sequence[str | Path] | None = None,
    base_ref: str | None = None,
) -> list[Path]:
    root = Path(repo_root).resolve()
    discovered: dict[str, Path] = {}

    if files is not None:
        for item in files:
            resolved = _resolve_repo_path(item, root)
            if resolved.suffix == ".py":
                discovered[resolved.as_posix().lower()] = resolved
    elif changed_files is not None:
        for item in changed_files:
            resolved = _resolve_repo_path(item, root)
            if resolved.suffix != ".py":
                continue
            try:
                rel = resolved.relative_to(root).as_posix()
                if _matches_repo_python_target(rel):
                    discovered[resolved.as_posix().lower()] = resolved
            except ValueError:
                discovered[resolved.as_posix().lower()] = resolved
    elif base_ref is not None:
        for raw in _git_changed_files(root, base_ref):
            rel_posix = raw.replace("\\", "/")
            if _matches_repo_python_target(rel_posix):
                resolved = (root / rel_posix).resolve()
                if resolved.exists():
                    discovered[resolved.as_posix().lower()] = resolved
    else:
        fractalpus_dir = root / "fractalpus"
        if fractalpus_dir.is_dir():
            for p in fractalpus_dir.rglob("*.py"):
                resolved = p.resolve()
                discovered[resolved.as_posix().lower()] = resolved
        tests_dir = root / "tests"
        if tests_dir.is_dir():
            for p in tests_dir.rglob("*.py"):
                if p.name.startswith("test_") or p.name.endswith("_test.py"):
                    resolved = p.resolve()
                    discovered[resolved.as_posix().lower()] = resolved

    return sorted(discovered.values(), key=lambda p: p.as_posix().lower())


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        if parent is not None:
            return f"{parent}.{node.attr}"
    return None


def _literal_value(node: ast.AST) -> tuple[bool, Any]:
    try:
        return True, ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False, None


def _is_int_literal(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
    )


def _is_numeric_literal(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return not isinstance(node.value, bool)
    return bool(
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.USub, ast.UAdd))
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, (int, float))
        and not isinstance(node.operand.value, bool)
    )


def _is_patch_call(node: ast.Call) -> tuple[bool, str | None, ast.AST | None]:
    """Return (is_patch, target_dotted_name, return_value_node)."""
    func_name = _dotted_name(node.func)
    if not func_name:
        return False, None, None

    is_patch = func_name in {
        "patch",
        "unittest.mock.patch",
        "mock.patch",
        "patch.object",
        "unittest.mock.patch.object",
        "mock.patch.object",
    }
    if not is_patch:
        return False, None, None

    target: str | None = None
    if func_name.endswith(".object") and len(node.args) >= 2:
        obj_name = _dotted_name(node.args[0])
        attr_node = node.args[1]
        if obj_name and isinstance(attr_node, ast.Constant) and isinstance(attr_node.value, str):
            target = f"{obj_name}.{attr_node.value}"
    elif node.args:
        arg0 = node.args[0]
        if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
            target = arg0.value

    ret_node: ast.AST | None = None
    for kw in node.keywords:
        if kw.arg == "return_value":
            ret_node = kw.value
            break
    return True, target, ret_node


def _is_monkeypatch_setattr(node: ast.Call) -> tuple[bool, str | None, ast.AST | None]:
    func_name = _dotted_name(node.func)
    if func_name not in {"monkeypatch.setattr", "mp.setattr"}:
        return False, None, None
    if len(node.args) == 3:
        obj_name = _dotted_name(node.args[0])
        attr = node.args[1]
        if obj_name and isinstance(attr, ast.Constant) and isinstance(attr.value, str):
            return True, f"{obj_name}.{attr.value}", node.args[2]
    elif len(node.args) == 2 and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
        return True, node.args[0].value, node.args[1]
    return False, None, None


def _is_mock_ctor_call(node: ast.Call) -> ast.AST | None:
    func_name = _dotted_name(node.func)
    if func_name in {"Mock", "MagicMock", "unittest.mock.Mock", "unittest.mock.MagicMock", "mock.Mock", "mock.MagicMock"}:
        for kw in node.keywords:
            if kw.arg == "return_value":
                return kw.value
    return None


def _target_matches_call(target: str, call_name: str) -> bool:
    if call_name == target:
        return True
    return bool(target.endswith(f".{call_name}"))


def _lambda_return_value(node: ast.AST) -> ast.AST | None:
    if isinstance(node, ast.Lambda):
        return node.body
    return None


def _analyze_tdd_theater(
    tree: ast.AST,
    file_display: str,
    lines: Sequence[str],
) -> list[Finding]:
    findings: list[Finding] = []
    seen: set[tuple[str, int, str]] = set()

    def add(rule_id: str, node: ast.AST, symbol: str, message: str) -> None:
        lineno = getattr(node, "lineno", 1)
        col = getattr(node, "col_offset", 0)
        key = (rule_id, lineno, symbol)
        if key in seen:
            return
        seen.add(key)
        findings.append(
            Finding(
                rule_id=rule_id,
                category="TDD_THEATER",
                severity="error",
                file=file_display,
                line=lineno,
                col=col,
                symbol=symbol,
                message=message,
                snippet=_get_snippet(lines, lineno),
            )
        )

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test_"):
            continue

        patched_targets: dict[str, tuple[bool, Any]] = {}
        mock_aliases: dict[str, str] = {}
        mock_return_values: dict[str, tuple[bool, Any]] = {}
        called_mock_aliases: set[str] = set()
        tainted_vars: dict[str, tuple[str, tuple[bool, Any]]] = {}

        # Decorator @patch("...", return_value=...)
        # unittest.mock.patch injects mock parameters in bottom-up decorator order.
        patch_decorators: list[tuple[str, ast.AST | None]] = []
        for dec in reversed(node.decorator_list):
            if isinstance(dec, ast.Call):
                is_patch, target, ret_node = _is_patch_call(dec)
                if is_patch and target:
                    patch_decorators.append((target, ret_node))
                    if ret_node is not None:
                        ok, val = _literal_value(ret_node)
                        if ok:
                            patched_targets[target] = (True, val)
        for idx, (target, ret_node) in enumerate(patch_decorators):
            if idx < len(node.args.args):
                param_name = node.args.args[idx].arg
                mock_aliases[param_name] = target
                if ret_node is not None:
                    ok, val = _literal_value(ret_node)
                    if ok:
                        mock_return_values[param_name] = (True, val)

        # Walk body in order for assignments, with-items, calls, asserts
        for stmt in ast.walk(node):
            if isinstance(stmt, ast.With):
                for item in stmt.items:
                    if isinstance(item.context_expr, ast.Call):
                        is_patch, target, ret_node = _is_patch_call(item.context_expr)
                        if is_patch and target:
                            alias = item.optional_vars.id if isinstance(item.optional_vars, ast.Name) else None
                            if alias:
                                mock_aliases[alias] = target
                            if ret_node is not None:
                                ok, val = _literal_value(ret_node)
                                if ok:
                                    patched_targets[target] = (True, val)
                                    if alias:
                                        mock_return_values[alias] = (True, val)

            elif isinstance(stmt, ast.Assign):
                if len(stmt.targets) == 1:
                    tgt = stmt.targets[0]
                    # m.return_value = "ok"
                    if (
                        isinstance(tgt, ast.Attribute)
                        and tgt.attr == "return_value"
                        and isinstance(tgt.value, ast.Name)
                        and tgt.value.id in mock_aliases
                    ):
                        ok, val = _literal_value(stmt.value)
                        if ok:
                            mock_return_values[tgt.value.id] = (True, val)
                            patched_targets[mock_aliases[tgt.value.id]] = (True, val)
                    # m = Mock(return_value=...)
                    elif isinstance(tgt, ast.Name) and isinstance(stmt.value, ast.Call):
                        ret_node = _is_mock_ctor_call(stmt.value)
                        if ret_node is not None:
                            ok, val = _literal_value(ret_node)
                            if ok:
                                mock_aliases[tgt.id] = tgt.id
                                mock_return_values[tgt.id] = (True, val)
                        else:
                            call_name = _dotted_name(stmt.value.func)
                            if call_name:
                                for pt, lit in patched_targets.items():
                                    if _target_matches_call(pt, call_name):
                                        tainted_vars[tgt.id] = (pt, lit)
                                        break
                                if call_name in mock_return_values:
                                    tainted_vars[tgt.id] = (call_name, mock_return_values[call_name])

            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                call = stmt.value
                # monkeypatch.setattr(mod, "fn", lambda ...: "fake")
                is_mp, target, repl = _is_monkeypatch_setattr(call)
                if is_mp and target and repl is not None:
                    lam_body = _lambda_return_value(repl)
                    if lam_body is not None:
                        ok, val = _literal_value(lam_body)
                        if ok:
                            patched_targets[target] = (True, val)
                    else:
                        ok, val = _literal_value(repl)
                        if ok:
                            patched_targets[target] = (True, val)
                # Track direct self-calls: m()
                if isinstance(call.func, ast.Name) and call.func.id in mock_aliases:
                    called_mock_aliases.add(call.func.id)
                # Check m.assert_called_once() etc. after calling m() directly
                if (
                    isinstance(call.func, ast.Attribute)
                    and call.func.attr in {"assert_called", "assert_called_once", "assert_called_with", "assert_called_once_with"}
                    and isinstance(call.func.value, ast.Name)
                    and call.func.value.id in called_mock_aliases
                ):
                    add(
                        "TDD_THEATER_SELF_CALL_ASSERT",
                        call,
                        mock_aliases[call.func.value.id],
                        f"Test '{node.name}' calls mock alias '{call.func.value.id}' directly and asserts its call count without exercising real unmocked logic.",
                    )

        # Now inspect assert statements in this test
        for stmt in ast.walk(node):
            if not isinstance(stmt, ast.Assert):
                continue
            test = stmt.test
            if (
                not isinstance(test, ast.Compare)
                or len(test.ops) != 1
                or not isinstance(test.ops[0], ast.Eq)
                or len(test.comparators) != 1
            ):
                continue
            left, right = test.left, test.comparators[0]
            for expr_side, lit_side in ((left, right), (right, left)):
                ok_lit, lit_val = _literal_value(lit_side)
                if not ok_lit:
                    continue
                if isinstance(expr_side, ast.Call):
                    call_name = _dotted_name(expr_side.func)
                    if not call_name:
                        continue
                    for pt, (has_v, pv) in patched_targets.items():
                        if has_v and _target_matches_call(pt, call_name) and pv == lit_val:
                            add(
                                "TDD_THEATER_MOCK_RETURN_ASSERT",
                                stmt,
                                pt,
                                f"Test '{node.name}' asserts patched target '{pt}' returns its own mocked literal ({pv!r}).",
                            )
                            break
                    if call_name in mock_return_values:
                        has_v, pv = mock_return_values[call_name]
                        if has_v and pv == lit_val:
                            add(
                                "TDD_THEATER_MOCK_RETURN_ASSERT",
                                stmt,
                                call_name,
                                f"Test '{node.name}' asserts mock '{call_name}' returns its own configured return_value ({pv!r}).",
                            )
                elif isinstance(expr_side, ast.Name) and expr_side.id in tainted_vars:
                    pt, (has_v, pv) = tainted_vars[expr_side.id]
                    if has_v and pv == lit_val:
                        add(
                            "TDD_THEATER_MOCK_RETURN_ASSERT",
                            stmt,
                            pt,
                            f"Test '{node.name}' asserts variable '{expr_side.id}' (from mocked '{pt}') equals its own mocked literal ({pv!r}).",
                        )

        # Detect stub-only tests that configure mocks/patches but never call a live entrypoint
        if (patched_targets or mock_aliases) and not any(
            f.line >= getattr(node, "lineno", 0)
            and f.line <= getattr(node, "end_lineno", getattr(node, "lineno", 0))
            for f in findings
        ):
            has_live_call = False
            _mock_helpers = {
                "patch",
                "unittest.mock.patch",
                "mock.patch",
                "patch.object",
                "unittest.mock.patch.object",
                "mock.patch.object",
                "Mock",
                "MagicMock",
                "unittest.mock.Mock",
                "unittest.mock.MagicMock",
                "mock.Mock",
                "mock.MagicMock",
                "monkeypatch.setattr",
                "mp.setattr",
                "len",
                "set",
                "list",
                "dict",
                "tuple",
                "str",
                "int",
                "bool",
                "isinstance",
            }
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Call):
                    continue
                cname = _dotted_name(sub.func)
                if not cname or cname in _mock_helpers:
                    continue
                if cname in mock_aliases or cname.split(".")[0] in mock_aliases:
                    continue
                if any(_target_matches_call(pt, cname) for pt in patched_targets):
                    continue
                has_live_call = True
                break
            if not has_live_call:
                add(
                    "TDD_THEATER_MISSING_LIVE_ENTRYPOINT",
                    node,
                    node.name,
                    f"Test '{node.name}' configures mocks/patches without invoking any real unmocked entrypoint.",
                )

    return findings


def _is_dynamic_inventory_len(node: ast.AST) -> str | None:
    if (
        not isinstance(node, ast.Call)
        or not isinstance(node.func, ast.Name)
        or node.func.id != "len"
        or len(node.args) != 1
    ):
        return None
    arg = node.args[0]
    if isinstance(arg, ast.Name) and arg.id in _DYNAMIC_INVENTORY_NAMES:
        return arg.id
    if isinstance(arg, ast.Attribute) and arg.attr in _DYNAMIC_INVENTORY_NAMES:
        return _dotted_name(arg) or arg.attr
    # len(d.keys()) or len(list(d.keys()))
    if (
        isinstance(arg, ast.Call)
        and isinstance(arg.func, ast.Name)
        and arg.func.id == "list"
        and len(arg.args) == 1
    ):
        arg = arg.args[0]
    if (
        isinstance(arg, ast.Call)
        and isinstance(arg.func, ast.Attribute)
        and arg.func.attr == "keys"
        and not arg.args
    ):
        return _dotted_name(arg) or "keys()"
    return None


def _is_all_expr(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and node.id == "__all__":
        return "__all__"
    if isinstance(node, ast.Attribute) and node.attr == "__all__":
        return _dotted_name(node) or "__all__"
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"set", "frozenset", "list", "tuple", "sorted"}
        and len(node.args) == 1
    ):
        inner = node.args[0]
        if isinstance(inner, ast.Name) and inner.id == "__all__":
            return "__all__"
        if isinstance(inner, ast.Attribute) and inner.attr == "__all__":
            return _dotted_name(inner) or "__all__"
    return None


def _is_keys_expr(node: ast.AST) -> str | None:
    target = node
    if (
        isinstance(target, ast.Call)
        and isinstance(target.func, ast.Name)
        and target.func.id in {"set", "frozenset", "list", "tuple", "sorted"}
        and len(target.args) == 1
    ):
        target = target.args[0]
    if (
        isinstance(target, ast.Call)
        and isinstance(target.func, ast.Attribute)
        and target.func.attr == "keys"
        and not target.args
    ):
        return _dotted_name(target.func) or "keys()"
    return None


def _analyze_cement_pin(
    tree: ast.AST,
    file_display: str,
    lines: Sequence[str],
) -> list[Finding]:
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assert):
            continue
        test = node.test
        if (
            not isinstance(test, ast.Compare)
            or len(test.ops) != 1
            or not isinstance(test.ops[0], ast.Eq)
            or len(test.comparators) != 1
        ):
            continue
        left, right = test.left, test.comparators[0]
        lineno = getattr(node, "lineno", 1)
        col = getattr(node, "col_offset", 0)
        snippet = _get_snippet(lines, lineno)

        # 1. len(<inventory>) == N
        for expr_side, int_side in ((left, right), (right, left)):
            if _is_int_literal(int_side):
                inv = _is_dynamic_inventory_len(expr_side)
                if inv:
                    findings.append(
                        Finding(
                            rule_id="CEMENT_PIN_EXACT_COUNT",
                            category="CEMENT_PIN",
                            severity="error",
                            file=file_display,
                            line=lineno,
                            col=col,
                            symbol=inv,
                            message=f"Exact count pin on dynamic inventory '{inv}' (== {int_side.value}).",
                            snippet=snippet,
                        )
                    )
                    break

        # 2. __all__ == [...] / set(__all__) == {...}
        for expr_side, lit_side in ((left, right), (right, left)):
            all_sym = _is_all_expr(expr_side)
            if all_sym and isinstance(lit_side, (ast.List, ast.Set, ast.Tuple)):
                findings.append(
                    Finding(
                        rule_id="CEMENT_PIN_ALL_EXACT",
                        category="CEMENT_PIN",
                        severity="error",
                        file=file_display,
                        line=lineno,
                        col=col,
                        symbol=all_sym,
                        message=f"Exact equality pin on '{all_sym}'.",
                        snippet=snippet,
                    )
                )
                break

        # 2b. d.keys() == {...} / set(d.keys()) == {...} / sorted(d.keys()) == [...]
        for expr_side, lit_side in ((left, right), (right, left)):
            keys_sym = _is_keys_expr(expr_side)
            if keys_sym and isinstance(lit_side, (ast.List, ast.Set, ast.Tuple)):
                findings.append(
                    Finding(
                        rule_id="CEMENT_PIN_KEYS_EXACT",
                        category="CEMENT_PIN",
                        severity="error",
                        file=file_display,
                        line=lineno,
                        col=col,
                        symbol=keys_sym,
                        message=f"Exact equality pin on registry keys '{keys_sym}'.",
                        snippet=snippet,
                    )
                )
                break

        # 3. Static Python version, CI workflow filename, or __version__/VERSION semver pins
        for expr_side, str_side in ((left, right), (right, left)):
            if not (isinstance(str_side, ast.Constant) and isinstance(str_side.value, str)):
                continue
            val = str_side.value
            if _PYTHON_VERSION_PIN_RE.match(val):
                findings.append(
                    Finding(
                        rule_id="CEMENT_PIN_PYTHON_VERSION",
                        category="CEMENT_PIN",
                        severity="error",
                        file=file_display,
                        line=lineno,
                        col=col,
                        symbol=val,
                        message=f"Static Python version pin '{val}' in test assertion.",
                        snippet=snippet,
                    )
                )
                break
            if _CI_WORKFLOW_PIN_RE.match(val) and (
                ".github/workflows/" in val or val in {"ci.yml", "release.yml"}
            ):
                findings.append(
                    Finding(
                        rule_id="CEMENT_PIN_CI_WORKFLOW",
                        category="CEMENT_PIN",
                        severity="error",
                        file=file_display,
                        line=lineno,
                        col=col,
                        symbol=val,
                        message=f"Static CI workflow path/filename pin '{val}' in test assertion.",
                        snippet=snippet,
                    )
                )
                break
            sym = _dotted_name(expr_side)
            if sym and sym.split(".")[-1] in _VERSION_SYMBOL_NAMES and _SEMVER_PIN_RE.match(val):
                findings.append(
                    Finding(
                        rule_id="CEMENT_PIN_SEMVER",
                        category="CEMENT_PIN",
                        severity="error",
                        file=file_display,
                        line=lineno,
                        col=col,
                        symbol=sym,
                        message=f"Static semver pin on '{sym}' (== '{val}').",
                        snippet=snippet,
                    )
                )
                break

    return findings


def _analyze_invented_cap(
    tree: ast.AST,
    file_display: str,
    lines: Sequence[str],
) -> list[Finding]:
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if _is_numeric_literal(node.value):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and _CAP_NAME_RE.match(tgt.id):
                        lineno = getattr(node, "lineno", 1)
                        findings.append(
                            Finding(
                                rule_id="INVENTED_CAP_CONSTANT",
                                category="INVENTED_CAP",
                                severity="error",
                                file=file_display,
                                line=lineno,
                                col=getattr(node, "col_offset", 0),
                                symbol=tgt.id,
                                message=f"Invented numeric cap constant '{tgt.id}'.",
                                snippet=_get_snippet(lines, lineno),
                            )
                        )
        elif isinstance(node, ast.AnnAssign):
            if (
                node.value is not None
                and _is_numeric_literal(node.value)
                and isinstance(node.target, ast.Name)
                and _CAP_NAME_RE.match(node.target.id)
            ):
                lineno = getattr(node, "lineno", 1)
                findings.append(
                    Finding(
                        rule_id="INVENTED_CAP_CONSTANT",
                        category="INVENTED_CAP",
                        severity="error",
                        file=file_display,
                        line=lineno,
                        col=getattr(node, "col_offset", 0),
                        symbol=node.target.id,
                        message=f"Invented numeric cap constant '{node.target.id}'.",
                        snippet=_get_snippet(lines, lineno),
                    )
                )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _CLAMP_FUNC_RE.match(node.name):
                lineno = getattr(node, "lineno", 1)
                findings.append(
                    Finding(
                        rule_id="INVENTED_CAP_CLAMP_FUNC",
                        category="INVENTED_CAP",
                        severity="error",
                        file=file_display,
                        line=lineno,
                        col=getattr(node, "col_offset", 0),
                        symbol=node.name,
                        message=f"Invented concurrency/worker clamping function '{node.name}'.",
                        snippet=_get_snippet(lines, lineno),
                    )
                )
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "min"
        ):
            for arg in node.args:
                if isinstance(arg, ast.Name) and _CAP_NAME_RE.match(arg.id):
                    lineno = getattr(node, "lineno", 1)
                    findings.append(
                        Finding(
                            rule_id="INVENTED_CAP_CLAMP",
                            category="INVENTED_CAP",
                            severity="error",
                            file=file_display,
                            line=lineno,
                            col=getattr(node, "col_offset", 0),
                            symbol=arg.id,
                            message=f"Clamping expression min(..., {arg.id}) enforces an invented cap.",
                            snippet=_get_snippet(lines, lineno),
                        )
                    )
                    break

    return findings


def scan_source(
    source: str,
    file_path: str | Path,
    *,
    is_test_file: bool | None = None,
) -> list[Finding]:
    file_display = Path(file_path).as_posix()
    lines = source.splitlines()
    try:
        tree = ast.parse(source, filename=file_display)
    except (SyntaxError, ValueError, TypeError, RecursionError) as exc:
        lineno = getattr(exc, "lineno", None) or 1
        col = getattr(exc, "offset", None) or 0
        msg = getattr(exc, "msg", None) or str(exc)
        return [
            Finding(
                rule_id="PARSE_ERROR",
                category="PARSE_ERROR",
                severity="error",
                file=file_display,
                line=lineno,
                col=col,
                symbol="syntax",
                message=f"{type(exc).__name__} while parsing Python source: {msg}",
                snippet=_get_snippet(lines, lineno),
            )
        ]

    test_flag = _is_test_path(file_display) if is_test_file is None else is_test_file
    findings: list[Finding] = []
    if test_flag:
        findings.extend(_analyze_tdd_theater(tree, file_display, lines))
        findings.extend(_analyze_cement_pin(tree, file_display, lines))
    findings.extend(_analyze_invented_cap(tree, file_display, lines))
    findings.sort(key=lambda f: (f.file, f.line, f.col, f.rule_id, f.symbol))
    return findings


def scan_file(file_path: str | Path, repo_root: str | Path | None = None) -> list[Finding]:
    path = Path(file_path)
    root = Path(repo_root).resolve() if repo_root is not None else None
    display = _normalize_display_path(path, root)
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [
            Finding(
                rule_id="PARSE_ERROR",
                category="PARSE_ERROR",
                severity="error",
                file=display,
                line=1,
                col=0,
                symbol="io",
                message=f"{type(exc).__name__} while reading Python source: {exc}",
                snippet="",
            )
        ]
    return scan_source(source, display)


def scan_files(
    files: Sequence[str | Path],
    repo_root: str | Path | None = None,
) -> GateReport:
    root = Path(repo_root).resolve() if repo_root is not None else None
    scanned: list[str] = []
    all_findings: list[Finding] = []

    for f in files:
        path = Path(f)
        if not path.is_absolute() and root is not None:
            path = (root / path).resolve()
        display = _normalize_display_path(path, root)
        scanned.append(display)
        if path.is_file():
            all_findings.extend(scan_file(path, root))

    all_findings.sort(key=lambda item: (item.file, item.line, item.col, item.rule_id, item.symbol))
    counts: dict[str, int] = {}
    for item in all_findings:
        counts[item.category] = counts.get(item.category, 0) + 1

    return GateReport(
        ok=len(all_findings) == 0,
        files_scanned=len(scanned),
        scanned_files=scanned,
        findings=all_findings,
        counts_by_category=counts,
        schema_version=SCHEMA_VERSION,
    )


def run_anti_mock_gate(
    repo_root: str | Path = ".",
    files: Sequence[str | Path] | None = None,
    changed_files: Sequence[str | Path] | None = None,
    base_ref: str | None = None,
) -> GateReport:
    root = Path(repo_root).resolve()
    targets = discover_target_files(
        repo_root=root,
        files=files,
        changed_files=changed_files,
        base_ref=base_ref,
    )
    return scan_files(targets, repo_root=root)


def format_text_report(report: GateReport) -> str:
    if report.ok:
        return (
            f"Anti-Mock & Anti-Cement Gate: PASS "
            f"({report.files_scanned} file(s) scanned, 0 findings)"
        )
    out = [
        (
            f"Anti-Mock & Anti-Cement Gate: FAIL "
            f"({report.files_scanned} file(s) scanned, {len(report.findings)} finding(s))"
        )
    ]
    for f in report.findings:
        out.append(
            f"  [{f.category}] {f.rule_id} {f.file}:{f.line}:{f.col} "
            f"({f.symbol}) - {f.message}"
        )
        if f.snippet:
            out.append(f"    {f.snippet}")
        if f.remediation_hint:
            out.append(f"    Hint: {f.remediation_hint}")
    return "\n".join(out)


def _main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in args
    targets = [a for a in args if a != "--json"]
    report = run_anti_mock_gate(files=targets if targets else None)
    if as_json:
        print(report.to_json())
    else:
        print(format_text_report(report))
    return report.exit_code()


if __name__ == "__main__":
    raise SystemExit(_main())
