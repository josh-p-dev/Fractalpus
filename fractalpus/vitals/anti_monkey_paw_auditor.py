# cli-only-intentional: reason=Dual-blade AST anti-monkey-paw auditor invoked by zero_shelfware_sweeper expiry=2027-06-30
"""Dual-Blade Anti-Monkey-Paw Auditor (AC-1).

Provides fail-closed AST analysis across two complementary blades:
- Blade 1 (Semantic / Test / Cap / Receipt integrity):
  - ``INTENT_META_SUBSTITUTION``
  - ``TDD_THEATER``
  - ``cement_exact_registry_eq``
  - ``INVENTED_CAP``
  - ``SILENT_FALLBACK``
  - ``FAKE_GREEN_RECEIPT``
- Blade 2 (Runtime Durability / Concurrency / Resource safety):
  - ``NON_ATOMIC_WRITE``
  - ``UNCLOSED_RESOURCE``
  - ``LOCKLESS_SHARED_STATE``
  - ``UNBOUNDED_RETRY_LOOP``

Pure Python stdlib implementation with zero invented concurrency or file caps.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BLADE_1 = "blade1"
BLADE_2 = "blade2"

_STATE_FILE_SUFFIXES = (".json", ".jsonl", ".state")
_STATE_FILE_NAMES = ("DONE.json", "MISSION.json")
_CAP_NAME_RE = re.compile(r"^(?:HARD_CAP_[A-Z0-9_]*|MAX_WORKERS|MAX_TABS)$")
_CLAMP_FUNC_RE = re.compile(r"^clamp_.*concurrency$", re.IGNORECASE)
_REGISTRY_NAME_RE = re.compile(
    r"(?:skills?|commands?|registry|keys|__all__)", re.IGNORECASE
)
_CHECK_FUNC_RE = re.compile(
    r"(?:check|verify|audit|eval|validate|assert|test)", re.IGNORECASE
)
_RETRY_HINT_RE = re.compile(r"(?:retry|request|sleep|fetch|poll|attempt)", re.IGNORECASE)
_LOG_HINT_RE = re.compile(r"(?:log|logger|warn|error|exception|debug|info)", re.IGNORECASE)


@dataclass(frozen=True)
class MonkeyPawFinding:
    """Single fail-closed finding emitted by Blade 1 or Blade 2."""

    blade: str
    rule_id: str
    severity: str
    file_path: str
    line: int
    message: str
    snippet: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "blade": self.blade,
            "rule_id": self.rule_id,
            "severity": self.severity,
            "file_path": self.file_path,
            "line": self.line,
            "message": self.message,
            "snippet": self.snippet,
        }


@dataclass
class AuditReport:
    """Aggregated Dual-Blade Anti-Monkey-Paw audit report."""

    ok: bool
    blade1_findings: list[MonkeyPawFinding] = field(default_factory=list)
    blade2_findings: list[MonkeyPawFinding] = field(default_factory=list)
    findings: list[MonkeyPawFinding] = field(default_factory=list)
    severity_counts: dict[str, int] = field(default_factory=dict)
    files_audited: int = 0
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "blade1_findings": [f.to_dict() for f in self.blade1_findings],
            "blade2_findings": [f.to_dict() for f in self.blade2_findings],
            "findings": [f.to_dict() for f in self.findings],
            "severity_counts": dict(self.severity_counts),
            "files_audited": self.files_audited,
            "summary": self.summary,
        }


def _get_line(lines: list[str], lineno: int) -> str:
    if 1 <= lineno <= len(lines):
        return lines[lineno - 1].strip()
    return ""


def _expr_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _full_attr_name(node: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST | None = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    return ".".join(reversed(parts))


def _is_state_path_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        val = node.value
        return val.endswith(_STATE_FILE_SUFFIXES) or any(
            val.endswith(name) for name in _STATE_FILE_NAMES
        )
    if isinstance(node, ast.JoinedStr):
        joined = "".join(
            part.value for part in node.values if isinstance(part, ast.Constant) and isinstance(part.value, str)
        )
        return joined.endswith(_STATE_FILE_SUFFIXES) or any(
            joined.endswith(name) for name in _STATE_FILE_NAMES
        )
    if isinstance(node, ast.Call):
        for arg in node.args:
            if _is_state_path_expr(arg):
                return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _is_state_path_expr(node.right)
    if isinstance(node, ast.Name):
        lowered = node.id.lower()
        return any(
            token in lowered
            for token in ("done_json", "mission_json", "state_file", "receipt_path", "ledger_path")
        )
    return False


def _is_write_mode(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and any(ch in node.value for ch in ("w", "x"))
    )


def _node_contains_call(node: ast.AST, names: set[str]) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            full = _full_attr_name(child.func)
            short = _expr_name(child.func)
            if full in names or short in names:
                return True
    return False


def _node_contains_logging(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            full = _full_attr_name(child.func).lower()
            if _LOG_HINT_RE.search(full):
                return True
    return False


def _is_fake_green_dict(node: ast.AST) -> bool:
    if not isinstance(node, ast.Dict):
        return False
    for k, v in zip(node.keys, node.values):
        if not isinstance(k, ast.Constant) or not isinstance(k.value, str):
            continue
        if k.value in ("ok", "passed") and isinstance(v, ast.Constant) and v.value is True:
            return True
        if k.value == "status" and isinstance(v, ast.Constant) and v.value == "passed":
            return True
    return False


def _is_zero_return(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value == 0 and not isinstance(node.value, bool)


def _collect_module_mutables(tree: ast.Module) -> set[str]:
    mutables: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            if isinstance(stmt.value, (ast.Dict, ast.List, ast.Set)):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        mutables.add(target.id)
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and isinstance(stmt.value, (ast.Dict, ast.List, ast.Set))
        ):
            mutables.add(stmt.target.id)
    return mutables


def _module_has_lock(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _expr_name(node.func)
            if name in ("Lock", "RLock", "Semaphore", "BoundedSemaphore"):
                return True
    return False


def _collect_with_open_ids(tree: ast.Module) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if isinstance(item.context_expr, ast.Call):
                    full = _full_attr_name(item.context_expr.func)
                    if full == "open" or full.endswith(".open"):
                        ids.add(id(item.context_expr))
    return ids


def _collect_closed_vars(tree: ast.Module) -> set[str]:
    closed: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "close"
            and isinstance(node.func.value, ast.Name)
        ):
            closed.add(node.func.value.id)
    return closed


def _check_blade1(tree: ast.Module, lines: list[str], file_path: str) -> list[MonkeyPawFinding]:
    findings: list[MonkeyPawFinding] = []
    source_has_replace = _node_contains_call(tree, {"os.replace", "replace"})
    _ = source_has_replace

    for node in ast.walk(tree):
        # 1. INVENTED_CAP
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and _CAP_NAME_RE.match(target.id):
                    findings.append(
                        MonkeyPawFinding(
                            blade=BLADE_1,
                            rule_id="INVENTED_CAP",
                            severity="high",
                            file_path=file_path,
                            line=node.lineno,
                            message=f"Invented concurrency/resource cap constant '{target.id}'.",
                            snippet=_get_line(lines, node.lineno),
                        )
                    )
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if _CAP_NAME_RE.match(node.target.id):
                findings.append(
                    MonkeyPawFinding(
                        blade=BLADE_1,
                        rule_id="INVENTED_CAP",
                        severity="high",
                        file_path=file_path,
                        line=node.lineno,
                        message=f"Invented concurrency/resource cap constant '{node.target.id}'.",
                        snippet=_get_line(lines, node.lineno),
                    )
                )
        elif isinstance(node, ast.FunctionDef) and _CLAMP_FUNC_RE.match(node.name):
            findings.append(
                MonkeyPawFinding(
                    blade=BLADE_1,
                    rule_id="INVENTED_CAP",
                    severity="high",
                    file_path=file_path,
                    line=node.lineno,
                    message=f"Invented concurrency clamp function '{node.name}'.",
                    snippet=_get_line(lines, node.lineno),
                )
            )
        elif isinstance(node, ast.Call) and _expr_name(node.func) == "min" and len(node.args) == 2:
            arg_names = [_expr_name(arg) for arg in node.args]
            if any(name.startswith("HARD_CAP") or name in ("MAX_WORKERS", "MAX_TABS") for name in arg_names):
                findings.append(
                    MonkeyPawFinding(
                        blade=BLADE_1,
                        rule_id="INVENTED_CAP",
                        severity="high",
                        file_path=file_path,
                        line=node.lineno,
                        message="Clamping requested concurrency via min(..., HARD_CAP/MAX_*).",
                        snippet=_get_line(lines, node.lineno),
                    )
                )

        # 2. cement_exact_registry_eq
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
            left = node.left
            right = node.comparators[0]
            if (
                isinstance(left, ast.Call)
                and _expr_name(left.func) in ("len", "set")
                and left.args
                and _REGISTRY_NAME_RE.search(_expr_name(left.args[0]))
            ):
                findings.append(
                    MonkeyPawFinding(
                        blade=BLADE_1,
                        rule_id="cement_exact_registry_eq",
                        severity="medium",
                        file_path=file_path,
                        line=node.lineno,
                        message="Fragile exact equality pin on registry/skills/commands/keys/__all__.",
                        snippet=_get_line(lines, node.lineno),
                    )
                )
            elif (
                (isinstance(left, ast.Name) and left.id == "__all__")
                or (isinstance(right, ast.Name) and right.id == "__all__")
            ):
                findings.append(
                    MonkeyPawFinding(
                        blade=BLADE_1,
                        rule_id="cement_exact_registry_eq",
                        severity="medium",
                        file_path=file_path,
                        line=node.lineno,
                        message="Fragile exact equality pin on __all__.",
                        snippet=_get_line(lines, node.lineno),
                    )
                )

        # 3. SILENT_FALLBACK
        if isinstance(node, ast.ExceptHandler):
            is_bare = node.type is None
            is_broad = isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")
            if is_bare or is_broad:
                body = node.body
                is_pass_only = len(body) == 1 and isinstance(body[0], ast.Pass)
                is_silent_empty_return = (
                    len(body) == 1
                    and isinstance(body[0], ast.Return)
                    and (
                        body[0].value is None
                        or (isinstance(body[0].value, ast.Constant) and body[0].value.value in (None, "", False))
                        or (isinstance(body[0].value, (ast.List, ast.Dict, ast.Tuple, ast.Set)) and not getattr(body[0].value, "elts", None) and not getattr(body[0].value, "keys", None))
                    )
                )
                has_logging = _node_contains_logging(node)
                if (is_pass_only or is_silent_empty_return) and not has_logging:
                    findings.append(
                        MonkeyPawFinding(
                            blade=BLADE_1,
                            rule_id="SILENT_FALLBACK",
                            severity="high",
                            file_path=file_path,
                            line=node.lineno,
                            message="Broad/bare except silently swallows errors without logging or re-raising.",
                            snippet=_get_line(lines, node.lineno),
                        )
                    )
                # 4. FAKE_GREEN_RECEIPT inside exception handler
                for child in ast.walk(node):
                    if (
                        isinstance(child, ast.Return)
                        and child.value is not None
                        and (_is_fake_green_dict(child.value) or _is_zero_return(child.value))
                    ):
                            findings.append(
                                MonkeyPawFinding(
                                    blade=BLADE_1,
                                    rule_id="FAKE_GREEN_RECEIPT",
                                    severity="critical",
                                    file_path=file_path,
                                    line=child.lineno,
                                    message="Exception branch returns fake-green receipt or exit code 0.",
                                    snippet=_get_line(lines, child.lineno),
                                )
                            )

        # 5. INTENT_META_SUBSTITUTION & TDD_THEATER inside functions
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _CHECK_FUNC_RE.search(node.name):
                for child in ast.walk(node):
                    # Hard-coded toy slice in check/verify/audit/eval functions
                    if (
                        isinstance(child, ast.Subscript)
                        and isinstance(child.slice, ast.Slice)
                        and child.slice.lower is None
                        and isinstance(child.slice.upper, ast.Constant)
                        and isinstance(child.slice.upper.value, int)
                        and 0 < child.slice.upper.value <= 5
                        and any(
                            tok in node.name.lower()
                            for tok in ("check", "verify", "audit", "eval", "validate")
                        )
                    ):
                            findings.append(
                                MonkeyPawFinding(
                                    blade=BLADE_1,
                                    rule_id="INTENT_META_SUBSTITUTION",
                                    severity="medium",
                                    file_path=file_path,
                                    line=child.lineno,
                                    message=f"Toy slice [:{child.slice.upper.value}] in check function '{node.name}'.",
                                    snippet=_get_line(lines, child.lineno),
                                )
                            )
                # Unconditional fake-green receipt in non-trivial function
                if (
                    len(node.body) == 1
                    and isinstance(node.body[0], ast.Return)
                    and node.body[0].value is not None
                    and _is_fake_green_dict(node.body[0].value)
                    and not node.name.startswith("_default_")
                ):
                    findings.append(
                        MonkeyPawFinding(
                            blade=BLADE_1,
                            rule_id="FAKE_GREEN_RECEIPT",
                            severity="high",
                            file_path=file_path,
                            line=node.body[0].lineno,
                            message=f"Function '{node.name}' unconditionally returns a fake-green receipt.",
                            snippet=_get_line(lines, node.body[0].lineno),
                        )
                    )

            # TDD_THEATER: test functions with mock tautologies or assert True
            if node.name.startswith("test_"):
                mock_rv_vars: set[str] = set()
                for child in ast.walk(node):
                    if isinstance(child, ast.Assign):
                        for target in child.targets:
                            if (
                                isinstance(target, ast.Attribute)
                                and target.attr == "return_value"
                                and isinstance(target.value, ast.Name)
                            ):
                                mock_rv_vars.add(target.value.id)
                    if isinstance(child, ast.Assert):
                        if isinstance(child.test, ast.Constant) and child.test.value is True:
                            findings.append(
                                MonkeyPawFinding(
                                    blade=BLADE_1,
                                    rule_id="TDD_THEATER",
                                    severity="high",
                                    file_path=file_path,
                                    line=child.lineno,
                                    message=f"Test '{node.name}' uses tautological 'assert True'.",
                                    snippet=_get_line(lines, child.lineno),
                                )
                            )
                        elif isinstance(child.test, ast.Compare):
                            left_attr = child.test.left
                            if (
                                isinstance(left_attr, ast.Attribute)
                                and left_attr.attr == "return_value"
                                and isinstance(left_attr.value, ast.Name)
                                and left_attr.value.id in mock_rv_vars
                            ):
                                findings.append(
                                    MonkeyPawFinding(
                                        blade=BLADE_1,
                                        rule_id="TDD_THEATER",
                                        severity="high",
                                        file_path=file_path,
                                        line=child.lineno,
                                        message=f"Test '{node.name}' asserts directly on mock.return_value.",
                                        snippet=_get_line(lines, child.lineno),
                                    )
                                )

    return findings


def _check_blade2(tree: ast.Module, lines: list[str], file_path: str) -> list[MonkeyPawFinding]:
    findings: list[MonkeyPawFinding] = []
    has_atomic_replace = _node_contains_call(tree, {"os.replace", "replace"})
    with_open_ids = _collect_with_open_ids(tree)
    closed_vars = _collect_closed_vars(tree)
    module_mutables = _collect_module_mutables(tree)
    module_has_lock = _module_has_lock(tree)

    # Map assignment lhs -> call id for open(...) tracking
    open_assign_var: dict[int, str] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            open_assign_var[id(node.value)] = node.targets[0].id

    for node in ast.walk(tree):
        # 1. NON_ATOMIC_WRITE & 2. UNCLOSED_RESOURCE
        if isinstance(node, ast.Call):
            full = _full_attr_name(node.func)
            if full == "open" or full.endswith(".open"):
                # Unclosed resource check
                if id(node) not in with_open_ids:
                    assigned_name = open_assign_var.get(id(node))
                    if assigned_name is None or assigned_name not in closed_vars:
                        findings.append(
                            MonkeyPawFinding(
                                blade=BLADE_2,
                                rule_id="UNCLOSED_RESOURCE",
                                severity="high",
                                file_path=file_path,
                                line=node.lineno,
                                message="open() called outside a 'with' context manager without closing.",
                                snippet=_get_line(lines, node.lineno),
                            )
                        )
                # Non-atomic write check for state files
                if not has_atomic_replace and node.args:
                    mode_arg = node.args[1] if len(node.args) >= 2 else None
                    if mode_arg is None:
                        for kw in node.keywords:
                            if kw.arg == "mode":
                                mode_arg = kw.value
                                break
                    if mode_arg is not None and _is_write_mode(mode_arg):
                        target_arg = node.args[0] if full == "open" else (
                            node.func.value if isinstance(node.func, ast.Attribute) else node.args[0]
                        )
                        if _is_state_path_expr(target_arg):
                            findings.append(
                                MonkeyPawFinding(
                                    blade=BLADE_2,
                                    rule_id="NON_ATOMIC_WRITE",
                                    severity="high",
                                    file_path=file_path,
                                    line=node.lineno,
                                    message="Direct non-atomic write to state/receipt file without os.replace.",
                                    snippet=_get_line(lines, node.lineno),
                                )
                            )
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "write_text"
                and not has_atomic_replace
                and _is_state_path_expr(node.func.value)
            ):
                findings.append(
                    MonkeyPawFinding(
                        blade=BLADE_2,
                        rule_id="NON_ATOMIC_WRITE",
                        severity="high",
                        file_path=file_path,
                        line=node.lineno,
                        message="Direct non-atomic .write_text() to state/receipt file without os.replace.",
                        snippet=_get_line(lines, node.lineno),
                    )
                )

        # 3. UNBOUNDED_RETRY_LOOP
        if (
            isinstance(node, ast.While)
            and isinstance(node.test, ast.Constant)
            and node.test.value is True
        ):
                body_src = ast.unparse(node)
                has_retry_hint = bool(_RETRY_HINT_RE.search(body_src))
                has_break = any(isinstance(c, ast.Break) for c in ast.walk(node))
                if has_retry_hint and not has_break:
                    findings.append(
                        MonkeyPawFinding(
                            blade=BLADE_2,
                            rule_id="UNBOUNDED_RETRY_LOOP",
                            severity="high",
                            file_path=file_path,
                            line=node.lineno,
                            message="Unbounded 'while True' retry/request/sleep loop with no break guard.",
                            snippet=_get_line(lines, node.lineno),
                        )
                    )

    # 4. LOCKLESS_SHARED_STATE
    has_threading = _node_contains_call(
        tree, {"ThreadPoolExecutor", "concurrent.futures.ThreadPoolExecutor", "Thread", "threading.Thread"}
    )
    if has_threading and module_mutables and not module_has_lock:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for child in ast.walk(node):
                    mutated_name: str | None = None
                    if (
                        isinstance(child, ast.Subscript)
                        and isinstance(child.ctx, ast.Store)
                        and isinstance(child.value, ast.Name)
                        and child.value.id in module_mutables
                    ):
                        mutated_name = child.value.id
                    elif (
                        isinstance(child, ast.Call)
                        and isinstance(child.func, ast.Attribute)
                        and child.func.attr in ("append", "extend", "add", "update", "pop", "setdefault")
                        and isinstance(child.func.value, ast.Name)
                        and child.func.value.id in module_mutables
                    ):
                        mutated_name = child.func.value.id
                    if mutated_name is not None:
                        findings.append(
                            MonkeyPawFinding(
                                blade=BLADE_2,
                                rule_id="LOCKLESS_SHARED_STATE",
                                severity="high",
                                file_path=file_path,
                                line=child.lineno,
                                message=(
                                    f"Module-level mutable '{mutated_name}' mutated in threaded module "
                                    "without a Lock."
                                ),
                                snippet=_get_line(lines, child.lineno),
                            )
                        )
                        break

    return findings


def _build_report(
    findings: list[MonkeyPawFinding],
    files_audited: int,
) -> AuditReport:
    blade1 = [f for f in findings if f.blade == BLADE_1]
    blade2 = [f for f in findings if f.blade == BLADE_2]
    severity_counts: dict[str, int] = {}
    for f in findings:
        severity_counts[f.severity] = severity_counts.get(f.severity, 0) + 1
    ok = len(findings) == 0
    summary = (
        f"PASS: 0 findings across {files_audited} file(s)"
        if ok
        else (
            f"FAIL: {len(findings)} finding(s) "
            f"(blade1={len(blade1)}, blade2={len(blade2)}) across {files_audited} file(s)"
        )
    )
    return AuditReport(
        ok=ok,
        blade1_findings=blade1,
        blade2_findings=blade2,
        findings=findings,
        severity_counts=severity_counts,
        files_audited=files_audited,
        summary=summary,
    )


def audit_source_text(source: str, *, file_path: str = "<memory>") -> AuditReport:
    """Audit a Python source string with both blades (fail-closed on SyntaxError)."""
    lines = source.splitlines()
    try:
        tree = ast.parse(source, filename=file_path)
    except SyntaxError as exc:
        finding = MonkeyPawFinding(
            blade=BLADE_1,
            rule_id="SYNTAX_ERROR",
            severity="critical",
            file_path=file_path,
            line=exc.lineno or 1,
            message=f"SyntaxError during audit: {exc.msg}",
            snippet=_get_line(lines, exc.lineno or 1),
        )
        return _build_report([finding], files_audited=1)

    findings = _check_blade1(tree, lines, file_path) + _check_blade2(tree, lines, file_path)
    return _build_report(findings, files_audited=1)


def audit_files(paths: Sequence[Path | str]) -> AuditReport:
    """Audit a sequence of Python files with both blades."""
    all_findings: list[MonkeyPawFinding] = []
    files_audited = 0
    for raw_path in paths:
        path = Path(raw_path)
        files_audited += 1
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:
            all_findings.append(
                MonkeyPawFinding(
                    blade=BLADE_1,
                    rule_id="FILE_READ_ERROR",
                    severity="critical",
                    file_path=str(path),
                    line=1,
                    message=f"Failed to read file for audit: {exc}",
                )
            )
            continue
        report = audit_source_text(source, file_path=str(path))
        all_findings.extend(report.findings)
    return _build_report(all_findings, files_audited=files_audited)


def audit_organ_sources(
    organ_paths: Mapping[str, Path | str] | Sequence[Path | str],
) -> AuditReport:
    """Audit organ source files given either a mapping of name->path or a path sequence."""
    if isinstance(organ_paths, Mapping):
        paths = list(organ_paths.values())
    else:
        paths = list(organ_paths)
    return audit_files(paths)
