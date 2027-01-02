"""AST-backed fail-closed gate for silent-zero broad exception handlers.

Scans Python modules for broad ``except Exception``, ``except BaseException``,
or bare ``except:`` handlers that swallow failures into ``pass``, ``...``, or
literal ``0`` / ``None`` / ``[]`` / ``{}`` / ``()`` / ``""`` / ``False`` returns
— even when ``logger.*`` / ``logging.*`` is called (Zero Logging-Only Theater).

Allowed broad-handler patterns (default mode):
- Re-raising or raising an exception (``raise`` / ``raise ... from exc``).
- Returning or recording an explicit structured degraded receipt:
  - a dict literal with ``"status": "degraded"`` or ``"status": "error"``,
    or a ``"degraded_reason"`` / ``"degraded"`` key, or a ``"DEGRADED:<reason>"``
    value (including inside a returned tuple), OR
  - a string / f-string containing ``"DEGRADED:"``.

In ``--strict`` mode, broad ``except`` handlers MUST raise (fail-closed); even
structured degraded returns are flagged.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

DEFAULT_SCAN_DIRS: tuple[str, ...] = (
    "fractalpus/docs_sync",
    "fractalpus/organ_probes",
    "fractalpus/vitals",
    "fractalpus/bus",
)

_BROAD_EXCEPTION_NAMES: frozenset[str] = frozenset({"Exception", "BaseException"})
_DEGRADED_STATUS_VALUES: frozenset[str] = frozenset({"degraded", "error"})
_DEGRADED_KEYS: frozenset[str] = frozenset({"degraded_reason", "degraded"})
_LOGGING_RECEIVER_NAMES: frozenset[str] = frozenset({"logger", "logging", "log", "_logger", "_log"})
_LOGGING_METHODS: frozenset[str] = frozenset(
    {"debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log"}
)


@dataclass(frozen=True, slots=True)
class SilentZeroViolation:
    """Single AST finding reported by ``zero_silent_zero_gate``."""

    file: str
    line: int
    col: int
    handler: str
    violation_code: str
    reason: str
    has_logging: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize finding to a JSON-compatible dict."""
        return asdict(self)


def _is_broad_exception_expr(exc_type: ast.expr | None) -> tuple[bool, str]:
    """Return ``(is_broad, label)`` for an ``ast.ExceptHandler.type`` node."""
    if exc_type is None:
        return True, "except:"
    if isinstance(exc_type, ast.Name) and exc_type.id in _BROAD_EXCEPTION_NAMES:
        return True, f"except {exc_type.id}"
    if isinstance(exc_type, ast.Attribute) and exc_type.attr in _BROAD_EXCEPTION_NAMES:
        return True, f"except {ast.unparse(exc_type)}"
    if isinstance(exc_type, ast.Tuple):
        for elt in exc_type.elts:
            is_broad, _ = _is_broad_exception_expr(elt)
            if is_broad:
                return True, f"except {ast.unparse(exc_type)}"
    return False, ""


def _is_silent_literal(node: ast.expr | None) -> bool:
    """Return True when ``node`` is ``None``, ``0``, ``0.0``, ``False``, ``""``, ``[]``, ``{}``, ``()``, or ``set()``."""
    if node is None:
        return True
    if isinstance(node, ast.Constant):
        val = node.value
        if val is None or val is False or val == "":
            return True
        return bool(isinstance(val, (int, float)) and not isinstance(val, bool) and val == 0)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return len(node.elts) == 0
    if isinstance(node, ast.Dict):
        return len(node.keys) == 0
    return bool(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"list", "dict", "set", "tuple"}
        and not node.args
        and not node.keywords
    )


def _expr_contains_degraded_marker(node: ast.expr | None) -> bool:
    """Return True when ``node`` carries ``DEGRADED:`` marker text."""
    if node is None:
        return False
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return "DEGRADED:" in node.value
    if isinstance(node, ast.JoinedStr):
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str) and "DEGRADED:" in part.value:
                return True
    return False


def _dict_is_structured_degraded(node: ast.Dict) -> bool:
    """Return True when a dict literal explicitly marks degraded/error state."""
    for key_node, val_node in zip(node.keys, node.values):
        if not (isinstance(key_node, ast.Constant) and isinstance(key_node.value, str)):
            continue
        key = key_node.value
        if key in _DEGRADED_KEYS:
            return True
        if (
            key == "status"
            and isinstance(val_node, ast.Constant)
            and isinstance(val_node.value, str)
            and val_node.value.strip().lower() in _DEGRADED_STATUS_VALUES
        ):
            return True
        if _expr_contains_degraded_marker(val_node):
            return True
    return False


def _is_structured_degraded_return(node: ast.expr | None) -> bool:
    """Return True when a returned expression is an explicit structured degraded receipt."""
    if node is None:
        return False
    if isinstance(node, ast.Dict):
        return _dict_is_structured_degraded(node)
    if isinstance(node, ast.Tuple):
        return any(
            (isinstance(elt, ast.Dict) and _dict_is_structured_degraded(elt))
            or _expr_contains_degraded_marker(elt)
            for elt in node.elts
        )
    return _expr_contains_degraded_marker(node)


def _is_logging_call(stmt: ast.stmt) -> bool:
    """Return True when ``stmt`` is a standalone logger/logging/print call."""
    if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
        return False
    func = stmt.value.func
    if isinstance(func, ast.Name) and func.id == "print":
        return True
    if isinstance(func, ast.Attribute):
        if (
            isinstance(func.value, ast.Name)
            and func.value.id in _LOGGING_RECEIVER_NAMES
            and func.attr in _LOGGING_METHODS
        ):
            return True
        if (
            func.attr in _LOGGING_METHODS
            and isinstance(func.value, ast.Attribute)
            and func.value.attr in _LOGGING_RECEIVER_NAMES
        ):
            return True
    return False


def _stmt_records_degraded_marker(stmt: ast.stmt) -> bool:
    """Return True when ``stmt`` assigns or appends a ``DEGRADED:`` receipt."""
    if isinstance(stmt, ast.Assign):
        if _expr_contains_degraded_marker(stmt.value):
            return True
        if isinstance(stmt.value, ast.Dict) and _dict_is_structured_degraded(stmt.value):
            return True
    if isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        if _expr_contains_degraded_marker(stmt.value):
            return True
        if isinstance(stmt.value, ast.Dict) and _dict_is_structured_degraded(stmt.value):
            return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        call = stmt.value
        if isinstance(call.func, ast.Attribute) and call.func.attr in {"append", "extend", "add"}:
            return any(
                _expr_contains_degraded_marker(arg)
                or (isinstance(arg, ast.Dict) and _dict_is_structured_degraded(arg))
                for arg in call.args
            )
    return False


def _is_noop_stmt(stmt: ast.stmt) -> bool:
    """Return True for ``pass`` or standalone ``...`` ellipsis statements."""
    if isinstance(stmt, ast.Pass):
        return True
    return bool(
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    )


def _analyze_handler(
    handler: ast.ExceptHandler,
    *,
    file_label: str,
    strict: bool,
) -> SilentZeroViolation | None:
    """Analyze one ``ast.ExceptHandler`` and return a violation if it fails the gate."""
    is_broad, label = _is_broad_exception_expr(handler.type)
    if not is_broad:
        return None

    body = handler.body
    has_direct_raise = any(isinstance(stmt, ast.Raise) for stmt in body)
    has_logging = any(_is_logging_call(stmt) for stmt in body)

    if has_direct_raise:
        return None

    if strict:
        return SilentZeroViolation(
            file=file_label,
            line=handler.lineno,
            col=handler.col_offset,
            handler=label,
            violation_code="STRICT_BROAD_EXCEPT",
            reason=f"Strict mode forbids non-raising broad handler '{label}'.",
            has_logging=has_logging,
        )

    for stmt in body:
        if isinstance(stmt, ast.Return) and _is_silent_literal(stmt.value):
            code = "LOGGING_ONLY_THEATER" if has_logging else "SILENT_RETURN_ZERO_OR_EMPTY"
            detail = (
                f"Broad handler '{label}' returns silent literal despite logging "
                "(Zero Logging-Only Theater)."
                if has_logging
                else f"Broad handler '{label}' swallows failure by returning a silent literal."
            )
            return SilentZeroViolation(
                file=file_label,
                line=handler.lineno,
                col=handler.col_offset,
                handler=label,
                violation_code=code,
                reason=detail,
                has_logging=has_logging,
            )

    has_degraded_return = any(
        isinstance(stmt, ast.Return) and _is_structured_degraded_return(stmt.value)
        for stmt in body
    )
    if has_degraded_return:
        return None

    has_degraded_record = any(_stmt_records_degraded_marker(stmt) for stmt in body)
    if has_degraded_record:
        return None

    has_noop = any(_is_noop_stmt(stmt) for stmt in body)
    non_log_stmts = [s for s in body if not _is_logging_call(s) and not _is_noop_stmt(s)]

    if has_noop and not non_log_stmts:
        code = "LOGGING_ONLY_THEATER" if has_logging else "SILENT_PASS"
        detail = (
            f"Broad handler '{label}' swallows failure with logging + pass/ellipsis only."
            if has_logging
            else f"Broad handler '{label}' swallows failure with pass/ellipsis."
        )
        return SilentZeroViolation(
            file=file_label,
            line=handler.lineno,
            col=handler.col_offset,
            handler=label,
            violation_code=code,
            reason=detail,
            has_logging=has_logging,
        )

    if not non_log_stmts and has_logging:
        return SilentZeroViolation(
            file=file_label,
            line=handler.lineno,
            col=handler.col_offset,
            handler=label,
            violation_code="LOGGING_ONLY_THEATER",
            reason=f"Broad handler '{label}' logs only without raising or recording DEGRADED receipt.",
            has_logging=True,
        )

    return None


def scan_source(
    source: str,
    *,
    file_label: str = "<memory>",
    strict: bool = False,
) -> list[SilentZeroViolation]:
    """Scan Python source text for silent-zero broad exception handlers."""
    tree = ast.parse(source, filename=file_label)
    violations: list[SilentZeroViolation] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            finding = _analyze_handler(node, file_label=file_label, strict=strict)
            if finding is not None:
                violations.append(finding)
    violations.sort(key=lambda v: (v.line, v.col))
    return violations


def scan_file(
    path: Path,
    *,
    repo_root: Path | None = None,
    strict: bool = False,
) -> list[SilentZeroViolation]:
    """Scan a single Python file on disk for silent-zero broad exception handlers."""
    resolved = path.resolve()
    if repo_root is not None:
        try:
            label = resolved.relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            label = str(path).replace("\\", "/")
    else:
        label = str(path).replace("\\", "/")
    source = resolved.read_text(encoding="utf-8-sig")
    return scan_source(source, file_label=label, strict=strict)


def _expand_targets(
    *,
    repo_root: Path,
    files: Sequence[str] | None,
) -> list[Path]:
    """Resolve target Python files from explicit ``--files`` or ``DEFAULT_SCAN_DIRS``."""
    targets: list[Path] = []
    seen: set[Path] = set()
    raw_items = list(files) if files else list(DEFAULT_SCAN_DIRS)
    for item in raw_items:
        p = Path(item)
        if not p.is_absolute():
            p = repo_root / p
        if p.is_file() and p.suffix == ".py":
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                targets.append(rp)
        elif p.is_dir():
            for child in sorted(p.rglob("*.py")):
                if "__pycache__" in child.parts:
                    continue
                rc = child.resolve()
                if rc not in seen:
                    seen.add(rc)
                    targets.append(rc)
    return targets


def run_gate(
    *,
    repo_root: Path | str | None = None,
    files: Sequence[str] | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Execute the Zero-Silent-Zero AST gate and return a structured JSON report."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    targets = _expand_targets(repo_root=root, files=files)
    violations: list[dict[str, Any]] = []
    parse_errors: list[dict[str, str]] = []

    for target in targets:
        try:
            found = scan_file(target, repo_root=root, strict=strict)
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            try:
                rel = target.relative_to(root).as_posix()
            except ValueError:
                rel = str(target).replace("\\", "/")
            parse_errors.append({"file": rel, "error": f"{type(exc).__name__}: {exc}"})
            continue
        violations.extend(v.to_dict() for v in found)

    ok = not violations and not parse_errors
    return {
        "schema_version": "1.0",
        "gate": "zero_silent_zero_gate",
        "ok": ok,
        "status": "pass" if ok else "fail",
        "strict": bool(strict),
        "scanned_files": len(targets),
        "violation_count": len(violations),
        "parse_error_count": len(parse_errors),
        "violations": violations,
        "parse_errors": parse_errors,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point emitting JSON findings and non-zero exit code on violations."""
    parser = argparse.ArgumentParser(
        prog="zero_silent_zero_gate",
        description="AST-backed fail-closed gate for silent-zero broad except handlers.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory (defaults to current working directory).",
    )
    parser.add_argument(
        "--files",
        nargs="+",
        default=None,
        help="Explicit Python files or directories to scan instead of default scope.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail closed on any non-raising broad except handler (even DEGRADED receipts).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    report = run_gate(
        repo_root=args.repo_root,
        files=args.files,
        strict=args.strict,
    )
    print(json.dumps(report, indent=2), flush=True)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
