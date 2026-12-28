"""Residual artificial-cap & silent-truncation eradication gate (D2-E5-S09 / #3336).

Scans Python (`.py`) and Blood (`.blood`) sources for:
1. Hidden artificial numeric ceilings (hard caps, lower-case `max_workers=4`, etc.).
2. Silent context/transcript slice truncations (`text[:3500]`, `transcript[:8000]`,
   Blood `text[0..3500]` / `.truncate(3500)`).
3. Arbitrary worker/tab/concurrency clamps (`min(requested, 4)`, `clamp_workers(...)`,
   upper-bound `if workers > 8: workers = 8`).

Distinguishes real hardware/protocol/RFC bounds annotated with `Reason + Expiry`
or explicit exemption tags (`rfc-limit:`, `hardware-bound:`, `os-limit:`,
`protocol-bound:`, `backpressure-governed:`, `anti-spoon-exempt:`, `health-probe:`,
`cap-exempt:`, `ram-governed:`) from invented caps (`INVENTED_CAP`), and emits
exact `file:line` diagnostics suitable for CI blocking.
"""
from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass, field
import math
from pathlib import Path
import re
from typing import Any
import warnings

from fractalpus.auditor_cells._constants import _ANTI_SPOON_EXEMPT_RE, _SKIP_DIRS
from fractalpus.auditor_cells.config_and_io import _display_path, _read_text_safe
from fractalpus.auditor_cells.hard_cap_ast import extract_hard_cap_ast_evidence

CAP_ERADICATION_DETECTOR = "INVENTED_CAP"

_CAP_EXEMPT_ANNOTATION_RE = re.compile(
    r"(?:#|//)\s*(?:"
    r"anti-spoon-exempt|health-probe|rfc-limit|backpressure-governed|backpressure"
    r"|protocol-bound|hardware-bound|os-limit|ram-governed|cap-exempt"
    r")\s*:",
    re.IGNORECASE,
)

_REASON_EXPIRY_REASON_RE = re.compile(r"\breason\s*:", re.IGNORECASE)
_REASON_EXPIRY_EXPIRY_RE = re.compile(r"\bexpiry\s*:", re.IGNORECASE)

_HARDWARE_TELEMETRY_RE = re.compile(
    r"\b(?:"
    r"cpu_count|os\.cpu_count|psutil|available_ram|free_ram|ram_bytes|"
    r"memory_pressure|free_memory|retry_after|http_429|disk_free|sys\.maxsize"
    r")\b",
    re.IGNORECASE,
)

_CAP_CEILING_NAMES: frozenset[str] = frozenset({
    "max_workers",
    "max_tabs",
    "max_browser_tabs",
    "max_concurrency",
    "max_concurrent",
    "max_parallel",
    "max_agents",
    "max_subagents",
    "max_lanes",
    "max_slots",
    "default_max_tabs",
    "default_max_workers",
    "default_max_concurrency",
    "worker_limit",
    "tab_limit",
    "concurrency_limit",
    "parallel_limit",
    "hard_cap",
})

_TRUNCATION_VAR_RE = re.compile(
    r"(?:^|_)(?:"
    r"transcript|history|messages|conversation|chat_history|context|prompt|"
    r"content|body|output|stdout|stderr|summary|diff|response|brief|doc|"
    r"document|notes|description|text|raw_text|full_text|log_text|logs|log|"
    r"msg|message|snippet|payload|result"
    r")(?:$|_)",
    re.IGNORECASE,
)

_SLICE_ALWAYS_TRUNC_THRESHOLD = 1000
_SLICE_CONTEXT_VAR_THRESHOLD = 256

_CLAMP_PARAM_TOKENS: frozenset[str] = frozenset({
    "worker", "workers", "tab", "tabs", "agent", "agents", "subagent", "subagents",
    "lane", "lanes", "slot", "slots", "concurrency", "concurrent", "parallel",
    "parallelism", "requested", "req", "limit", "max_n",
})

_NAME_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+")

# Blood lexical patterns
_BLOOD_CAP_DECL_RE = re.compile(
    r"\b(?:const|let|mut)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(?::\s*[A-Za-z0-9_<>]+)?\s*=\s*(?P<val>\d+)(?:u\d+|i\d+)?\b"
)
_BLOOD_MIN_CLAMP_RE = re.compile(
    r"\bmin\s*\(\s*(?P<a>[^,\n)]+)\s*,\s*(?P<b>[^,\n)]+)\s*\)"
)
_BLOOD_CLAMP_FN_RE = re.compile(
    r"\b(?:clamp|cap)_(?:[a-z0-9_]*_)?(?:concurrency|tabs|workers|parallel[a-z0-9_]*|agents|steps?|turns?|budget|spend)\s*\("
)
_BLOOD_SLICE_RANGE_RE = re.compile(
    r"\b(?P<var>[A-Za-z_][A-Za-z0-9_]*)\s*\[\s*(?:0(?:u\d+|i\d+)?)?\s*\.\.=?\s*(?P<val>\d+)(?:u\d+|i\d+)?\s*\]"
)
_BLOOD_TRUNC_METHOD_RE = re.compile(
    r"\b(?P<var>[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*(?P<method>truncate|take|limit)\s*\(\s*(?P<val>\d+)(?:u\d+|i\d+)?\s*\)"
)
_BLOOD_SLICE_METHOD_RE = re.compile(
    r"\b(?P<var>[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*slice\s*\(\s*0(?:u\d+|i\d+)?\s*,\s*(?P<val>\d+)(?:u\d+|i\d+)?\s*\)"
)
_BLOOD_INT_LITERAL_RE = re.compile(r"^\s*(\d+)(?:u\d+|i\d+)?\s*$")


@dataclass(frozen=True)
class CapEradicationFinding:
    """Single INVENTED_CAP finding with exact file:line diagnostic location."""

    code: str
    kind: str
    language: str
    path: str
    line: int
    symbol: str
    value: int | float | None
    snippet: str
    message: str
    remediation: str

    @property
    def location(self) -> str:
        return f"{self.path}:{self.line}"

    def format_diagnostic(self) -> str:
        val_txt = f"={self.value}" if self.value is not None else ""
        return (
            f"{self.location}: {self.code}[{self.kind}] ({self.language}) "
            f"{self.symbol}{val_txt} — {self.message}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "kind": self.kind,
            "language": self.language,
            "path": self.path,
            "line": self.line,
            "location": self.location,
            "symbol": self.symbol,
            "value": self.value,
            "snippet": self.snippet,
            "message": self.message,
            "remediation": self.remediation,
            "diagnostic": self.format_diagnostic(),
        }


@dataclass(frozen=True)
class CapEradicationReport:
    """Aggregated result of running the cap eradication gate."""

    passed: bool
    scanned_files: int
    python_files: int
    blood_files: int
    findings: list[CapEradicationFinding] = field(default_factory=list)
    parse_errors: list[dict[str, Any]] = field(default_factory=list)

    @property
    def diagnostics(self) -> list[str]:
        return [f.format_diagnostic() for f in self.findings]

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate": "cap_eradication_gate",
            "detector": CAP_ERADICATION_DETECTOR,
            "passed": self.passed,
            "scanned_files": self.scanned_files,
            "python_files": self.python_files,
            "blood_files": self.blood_files,
            "finding_count": len(self.findings),
            "parse_error_count": len(self.parse_errors),
            "diagnostics": self.diagnostics,
            "findings": [f.to_dict() for f in self.findings],
            "parse_errors": list(self.parse_errors),
        }


def format_cap_diagnostics(report: CapEradicationReport) -> str:
    """Render concise CI-ready text summary with exact `file:line` diagnostics."""
    status = "PASS" if report.passed else "FAIL"
    lines = [
        f"[cap_eradication_gate] {status} | scanned={report.scanned_files} "
        f"(py={report.python_files}, blood={report.blood_files}) "
        f"| findings={len(report.findings)} | parse_errors={len(report.parse_errors)}"
    ]
    for err in report.parse_errors:
        lines.append(f"  PARSE_ERROR {err.get('path')}:{err.get('line', 1)} — {err.get('error')}")
    for finding in report.findings:
        lines.append(f"  {finding.format_diagnostic()}")
    return "\n".join(lines)


def _line_is_exempt(lines: list[str], line_no: int) -> bool:
    """Return True if line or immediately preceding comment lines carry a valid bound annotation."""
    if not (1 <= line_no <= len(lines)):
        return False
    cur = lines[line_no - 1]
    if _ANTI_SPOON_EXEMPT_RE.search(cur) or _CAP_EXEMPT_ANNOTATION_RE.search(cur):
        return True
    if _REASON_EXPIRY_REASON_RE.search(cur) and _REASON_EXPIRY_EXPIRY_RE.search(cur):
        return True

    comment_block: list[str] = [cur]
    idx = line_no - 2
    inspected = 0
    while idx >= 0 and inspected < 3:
        prev = lines[idx].strip()
        if prev.startswith("#") or prev.startswith("//"):
            if _ANTI_SPOON_EXEMPT_RE.search(prev) or _CAP_EXEMPT_ANNOTATION_RE.search(prev):
                return True
            comment_block.append(prev)
            idx -= 1
            inspected += 1
        elif not prev:
            break
        else:
            break
    joined = " ".join(comment_block)
    if _REASON_EXPIRY_REASON_RE.search(joined) and _REASON_EXPIRY_EXPIRY_RE.search(joined):
        return True
    return False


def _positive_int(node: ast.AST) -> int | None:
    if not isinstance(node, ast.Constant):
        return None
    val = node.value
    if isinstance(val, bool) or not isinstance(val, int):
        return None
    if val <= 0:
        return None
    return val


def _positive_number(node: ast.AST) -> int | float | None:
    if not isinstance(node, ast.Constant):
        return None
    val = node.value
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return val


def _expr_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _is_cap_ceiling_name(name: str) -> bool:
    norm = name.strip().lstrip("_").lower()
    if norm in _CAP_CEILING_NAMES:
        return True
    return norm.startswith("hard_cap_") or norm.endswith("_hard_cap")


def _is_clamp_param_name(name: str) -> bool:
    tokens = {tok.lower() for tok in _NAME_SPLIT_RE.split(name) if tok}
    return bool(tokens & _CLAMP_PARAM_TOKENS)


def _line_snippet(lines: list[str], line_no: int) -> str:
    if 1 <= line_no <= len(lines):
        return lines[line_no - 1].strip()
    return ""


def _scan_python_source(
    source: str,
    *,
    path: str,
) -> tuple[list[CapEradicationFinding], dict[str, Any] | None]:
    """Scan a single Python source string for residual artificial caps and truncations."""
    if not source.strip():
        return [], None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source, filename=path)
    except (SyntaxError, ValueError) as exc:
        return [], {
            "path": path,
            "line": int(getattr(exc, "lineno", 1) or 1),
            "error": str(exc),
        }

    lines = source.splitlines()
    findings: list[CapEradicationFinding] = []
    seen: set[tuple[int, str, str]] = set()

    def _add(
        kind: str,
        line_no: int,
        symbol: str,
        value: int | float | None,
        message: str,
        remediation: str,
    ) -> None:
        if _line_is_exempt(lines, line_no):
            return
        snippet = _line_snippet(lines, line_no)
        if _HARDWARE_TELEMETRY_RE.search(snippet) and kind in {
            "worker_tab_clamp",
            "silent_downward_clamp",
        }:
            return
        key = (line_no, kind, symbol)
        if key in seen:
            return
        seen.add(key)
        findings.append(
            CapEradicationFinding(
                code=CAP_ERADICATION_DETECTOR,
                kind=kind,
                language="python",
                path=path,
                line=line_no,
                symbol=symbol,
                value=value,
                snippet=snippet,
                message=message,
                remediation=remediation,
            )
        )

    # 1. Reuse existing hard_cap_ast evidence (covers UPPER_CASE caps, min(..., N), LLM/history caps).
    for ev in extract_hard_cap_ast_evidence(source, path=path):
        ev_line = int(ev.get("line", 1))
        ev_kind = str(ev.get("kind", "hard_cap_constant"))
        ev_sym = str(ev.get("symbol", ""))
        ev_val = ev.get("value")
        _add(
            ev_kind,
            ev_line,
            ev_sym,
            ev_val,
            f"Invented cap ({ev_kind}: {ev_sym}) without hardware/protocol Reason + Expiry annotation.",
            "Remove the arbitrary ceiling or govern with live RAM/CPU/429 backpressure; "
            "if a true protocol/RFC/hardware bound, annotate with `Reason: ... Expiry: ...` or `# rfc-limit:`.",
        )

    # 2. Residual Python AST checks not covered by hard_cap_ast.
    for node in ast.walk(tree):
        # 2a. Silent upper-bound slice truncation: text[:3500], transcript[:8000], data[0:4000]
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):
            upper = _positive_int(node.slice.upper) if node.slice.upper is not None else None
            lower = node.slice.lower
            lower_is_zero_or_none = lower is None or (
                isinstance(lower, ast.Constant) and not isinstance(lower.value, bool) and lower.value == 0
            )
            if upper is not None and lower_is_zero_or_none:
                base_name = _expr_name(node.value) or "<expr>"
                is_context_var = bool(_TRUNCATION_VAR_RE.search(base_name))
                if upper >= _SLICE_ALWAYS_TRUNC_THRESHOLD or (
                    is_context_var and upper >= _SLICE_CONTEXT_VAR_THRESHOLD
                ):
                    sym = f"{base_name}[:{upper}]"
                    _add(
                        "silent_truncation_slice",
                        int(getattr(node, "lineno", 1)),
                        sym,
                        upper,
                        f"Silent context/transcript truncation slice `{sym}` drops tail content without lossless compaction.",
                        "Pass full content or use structured compaction/chunking; "
                        "annotate true protocol/display bounds with `Reason: ... Expiry: ...`.",
                    )

        # 2b. Lower-case / snake_case artificial ceiling assignments (e.g., max_workers = 4)
        elif isinstance(node, ast.Assign):
            val = _positive_number(node.value)
            if val is not None:
                for target in node.targets:
                    if isinstance(target, ast.Name) and _is_cap_ceiling_name(target.id):
                        _add(
                            "residual_numeric_ceiling",
                            int(getattr(node, "lineno", 1)),
                            target.id,
                            val,
                            f"Artificial numeric ceiling `{target.id} = {val}` restricts concurrency/resources statically.",
                            "Remove the static ceiling or derive dynamically from live telemetry; "
                            "annotate genuine RFC/hardware bounds with `Reason: ... Expiry: ...`.",
                        )
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            val = _positive_number(node.value)
            if val is not None and isinstance(node.target, ast.Name) and _is_cap_ceiling_name(node.target.id):
                _add(
                    "residual_numeric_ceiling",
                    int(getattr(node, "lineno", 1)),
                    node.target.id,
                    val,
                    f"Artificial numeric ceiling `{node.target.id} = {val}` restricts concurrency/resources statically.",
                    "Remove the static ceiling or derive dynamically from live telemetry; "
                    "annotate genuine RFC/hardware bounds with `Reason: ... Expiry: ...`.",
                )

        # 2c. Dict literals with cap keys (e.g., {"max_workers": 4})
        elif isinstance(node, ast.Dict):
            for key_node, val_node in zip(node.keys, node.values):
                if isinstance(key_node, ast.Constant) and isinstance(key_node.value, str):
                    val = _positive_number(val_node)
                    if val is not None and _is_cap_ceiling_name(key_node.value):
                        _add(
                            "residual_numeric_ceiling",
                            int(getattr(key_node, "lineno", 1)),
                            key_node.value,
                            val,
                            f"Artificial numeric ceiling key `{key_node.value}: {val}` in mapping literal.",
                            "Use None/unlimited or telemetry-derived values; "
                            "annotate genuine RFC/hardware bounds with `Reason: ... Expiry: ...`.",
                        )

        # 2d. Function default parameter caps (e.g., def run(max_workers: int = 4))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args_list = list(node.args.args)
            defaults = list(node.args.defaults)
            if defaults:
                offset = len(args_list) - len(defaults)
                for arg, default_node in zip(args_list[offset:], defaults):
                    val = _positive_number(default_node)
                    if val is not None and _is_cap_param_name(arg.arg):
                        _add(
                            "residual_numeric_ceiling",
                            int(getattr(default_node, "lineno", node.lineno)),
                            f"{node.name}({arg.arg}={val})",
                            val,
                            f"Default parameter ceiling `{arg.arg}={val}` imposes an artificial default cap.",
                            "Default to `None` (unlimited) and govern via RAM/CPU/429 backpressure; "
                            "annotate genuine protocol bounds with `Reason: ... Expiry: ...`.",
                        )
            for kwarg, kwdefault in zip(node.args.kwonlyargs, node.args.kw_defaults):
                if kwdefault is None:
                    continue
                val = _positive_number(kwdefault)
                if val is not None and _is_cap_param_name(kwarg.arg):
                    _add(
                        "residual_numeric_ceiling",
                        int(getattr(kwdefault, "lineno", node.lineno)),
                        f"{node.name}({kwarg.arg}={val})",
                        val,
                        f"Keyword-only default ceiling `{kwarg.arg}={val}` imposes an artificial default cap.",
                        "Default to `None` (unlimited) and govern via RAM/CPU/429 backpressure; "
                        "annotate genuine protocol bounds with `Reason: ... Expiry: ...`.",
                    )

        # 2e. Conditional worker/tab clamp: `if workers > 4: workers = 4`
        elif isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            if len(node.test.ops) == 1 and len(node.test.comparators) == 1:
                op = node.test.ops[0]
                lhs_name = _expr_name(node.test.left)
                rhs_val = _positive_int(node.test.comparators[0])
                if (
                    isinstance(op, (ast.Gt, ast.GtE))
                    and lhs_name is not None
                    and rhs_val is not None
                    and _is_clamp_param_name(lhs_name)
                ):
                    for stmt in node.body:
                        if isinstance(stmt, ast.Assign) and _positive_int(stmt.value) == rhs_val:
                            for t in stmt.targets:
                                if _expr_name(t) == lhs_name:
                                    _add(
                                        "worker_tab_clamp",
                                        int(getattr(node, "lineno", 1)),
                                        f"if {lhs_name} > {rhs_val}: {lhs_name} = {rhs_val}",
                                        rhs_val,
                                        f"Conditional downward clamp caps `{lhs_name}` at `{rhs_val}`.",
                                        "Remove the arbitrary clamp and use live backpressure telemetry; "
                                        "annotate true protocol/hardware limits with `Reason: ... Expiry: ...`.",
                                    )

        # 2f. Ternary downward clamp: `workers = 4 if workers > 4 else workers`
        elif isinstance(node, ast.IfExp) and isinstance(node.test, ast.Compare):
            if len(node.test.ops) == 1 and len(node.test.comparators) == 1:
                op = node.test.ops[0]
                lhs_name = _expr_name(node.test.left)
                rhs_val = _positive_int(node.test.comparators[0])
                body_val = _positive_int(node.body)
                if (
                    isinstance(op, (ast.Gt, ast.GtE))
                    and lhs_name is not None
                    and rhs_val is not None
                    and body_val == rhs_val
                    and _is_clamp_param_name(lhs_name)
                ):
                    _add(
                        "worker_tab_clamp",
                        int(getattr(node, "lineno", 1)),
                        f"{rhs_val} if {lhs_name} > {rhs_val} else {lhs_name}",
                        rhs_val,
                        f"Conditional expression clamps `{lhs_name}` at `{rhs_val}`.",
                        "Remove the arbitrary clamp and use live backpressure telemetry; "
                        "annotate true protocol/hardware limits with `Reason: ... Expiry: ...`.",
                    )

        # 2g. Direct min() clamp against a positive integer literal: min(requested, 4), min(4, workers)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "min"
            and len(node.args) >= 2
        ):
            lit_args = [(i, _positive_int(a)) for i, a in enumerate(node.args)]
            lit_args = [(i, v) for i, v in lit_args if v is not None]
            if lit_args:
                for lit_idx, lit_val in lit_args:
                    matched_arg_name: str | None = None
                    for other_idx, other_arg in enumerate(node.args):
                        if other_idx == lit_idx:
                            continue
                        name = _expr_name(other_arg)
                        if name is not None and _is_clamp_param_name(name):
                            matched_arg_name = name
                            break
                    if matched_arg_name is not None:
                        _add(
                            "worker_tab_clamp",
                            int(getattr(node, "lineno", 1)),
                            f"min({matched_arg_name}, {lit_val})",
                            lit_val,
                            f"Downward clamp `min({matched_arg_name}, {lit_val})` imposes an artificial ceiling.",
                            "Remove the static literal clamp and govern via live RAM/CPU/429 backpressure; "
                            "if a true protocol/hardware bound, annotate with `Reason: ... Expiry: ...`.",
                        )
                        break

    findings.sort(key=lambda item: (item.line, item.kind, item.symbol))
    return findings, None


def _is_cap_param_name(name: str) -> bool:
    if _is_cap_ceiling_name(name):
        return True
    tokens = {tok.lower() for tok in _NAME_SPLIT_RE.split(name) if tok}
    return bool(
        tokens
        & {
            "worker",
            "workers",
            "tab",
            "tabs",
            "agent",
            "agents",
            "subagent",
            "subagents",
            "lane",
            "lanes",
            "slot",
            "slots",
            "concurrency",
            "concurrent",
            "parallel",
            "parallelism",
        }
    )


def _strip_blood_inline_comment(line: str) -> str:
    idx = line.find("//")
    if idx != -1:
        return line[:idx]
    return line


def _scan_blood_source(source: str, *, path: str) -> list[CapEradicationFinding]:
    """Scan a Blood (`.blood`) source string for artificial caps and silent truncations."""
    if not source.strip():
        return []
    lines = source.splitlines()
    findings: list[CapEradicationFinding] = []
    seen: set[tuple[int, str, str]] = set()

    def _add(
        kind: str,
        line_no: int,
        symbol: str,
        value: int | float | None,
        message: str,
        remediation: str,
    ) -> None:
        if _line_is_exempt(lines, line_no):
            return
        snippet = _line_snippet(lines, line_no)
        if _HARDWARE_TELEMETRY_RE.search(snippet) and kind == "worker_tab_clamp":
            return
        key = (line_no, kind, symbol)
        if key in seen:
            return
        seen.add(key)
        findings.append(
            CapEradicationFinding(
                code=CAP_ERADICATION_DETECTOR,
                kind=kind,
                language="blood",
                path=path,
                line=line_no,
                symbol=symbol,
                value=value,
                snippet=snippet,
                message=message,
                remediation=remediation,
            )
        )

    for line_no, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        code = _strip_blood_inline_comment(raw_line)

        # 1. Blood constant / binding caps: `const MAX_WORKERS: i64 = 4`
        for match in _BLOOD_CAP_DECL_RE.finditer(code):
            name = match.group("name")
            val = int(match.group("val"))
            if val > 0 and _is_cap_ceiling_name(name):
                _add(
                    "residual_numeric_ceiling",
                    line_no,
                    name,
                    val,
                    f"Blood artificial numeric ceiling `{name} = {val}` without Reason + Expiry bound annotation.",
                    "Remove the static ceiling or derive from live hardware/backpressure telemetry; "
                    "annotate true protocol/RFC bounds with `// Reason: ... Expiry: ...`.",
                )

        # 2. Blood min clamp: `min(requested, 4)`
        for match in _BLOOD_MIN_CLAMP_RE.finditer(code):
            a = match.group("a").strip()
            b = match.group("b").strip()
            a_lit = _BLOOD_INT_LITERAL_RE.match(a)
            b_lit = _BLOOD_INT_LITERAL_RE.match(b)
            if b_lit and not a_lit and _is_clamp_param_name(a):
                val = int(b_lit.group(1))
                if val > 0:
                    _add(
                        "worker_tab_clamp",
                        line_no,
                        f"min({a}, {val})",
                        val,
                        f"Blood downward clamp `min({a}, {val})` imposes an artificial ceiling.",
                        "Replace with telemetry-governed backpressure or annotate with `// Reason: ... Expiry: ...`.",
                    )
            elif a_lit and not b_lit and _is_clamp_param_name(b):
                val = int(a_lit.group(1))
                if val > 0:
                    _add(
                        "worker_tab_clamp",
                        line_no,
                        f"min({val}, {b})",
                        val,
                        f"Blood downward clamp `min({val}, {b})` imposes an artificial ceiling.",
                        "Replace with telemetry-governed backpressure or annotate with `// Reason: ... Expiry: ...`.",
                    )

        # 3. Blood clamp function calls
        if _BLOOD_CLAMP_FN_RE.search(code):
            _add(
                "worker_tab_clamp",
                line_no,
                stripped[:80],
                None,
                "Blood clamp/cap helper call enforces a potentially artificial ceiling.",
                "Prefer live RAM/CPU/429 backpressure or annotate with `// Reason: ... Expiry: ...`.",
            )

        # 4. Blood slice range truncation: `text[0..3500]`, `transcript[..8000]`
        for match in _BLOOD_SLICE_RANGE_RE.finditer(code):
            var = match.group("var")
            val = int(match.group("val"))
            if val >= _SLICE_ALWAYS_TRUNC_THRESHOLD or (
                _TRUNCATION_VAR_RE.search(var) and val >= _SLICE_CONTEXT_VAR_THRESHOLD
            ):
                _add(
                    "silent_truncation_slice",
                    line_no,
                    f"{var}[..{val}]",
                    val,
                    f"Blood silent truncation slice `{var}[..{val}]` drops tail context.",
                    "Pass full content or use lossless structured compaction; "
                    "annotate true protocol bounds with `// Reason: ... Expiry: ...`.",
                )

        # 5. Blood .truncate(3500) / .take(8000) / .limit(3500)
        for match in _BLOOD_TRUNC_METHOD_RE.finditer(code):
            var = match.group("var")
            method = match.group("method")
            val = int(match.group("val"))
            if val >= _SLICE_ALWAYS_TRUNC_THRESHOLD or (
                _TRUNCATION_VAR_RE.search(var) and val >= _SLICE_CONTEXT_VAR_THRESHOLD
            ):
                _add(
                    "silent_truncation_slice",
                    line_no,
                    f"{var}.{method}({val})",
                    val,
                    f"Blood silent truncation call `{var}.{method}({val})` drops tail content.",
                    "Avoid silent truncation; annotate true protocol bounds with `// Reason: ... Expiry: ...`.",
                )

        # 6. Blood .slice(0, 3500)
        for match in _BLOOD_SLICE_METHOD_RE.finditer(code):
            var = match.group("var")
            val = int(match.group("val"))
            if val >= _SLICE_ALWAYS_TRUNC_THRESHOLD or (
                _TRUNCATION_VAR_RE.search(var) and val >= _SLICE_CONTEXT_VAR_THRESHOLD
            ):
                _add(
                    "silent_truncation_slice",
                    line_no,
                    f"{var}.slice(0, {val})",
                    val,
                    f"Blood silent slice truncation `{var}.slice(0, {val})` drops tail content.",
                    "Avoid silent truncation; annotate true protocol bounds with `// Reason: ... Expiry: ...`.",
                )

    findings.sort(key=lambda item: (item.line, item.kind, item.symbol))
    return findings


def scan_cap_source(
    source: str,
    *,
    path: str = "<memory>",
    language: str | None = None,
) -> list[CapEradicationFinding]:
    """Scan a single Python or Blood source string for INVENTED_CAP findings."""
    lang = (language or "").lower().strip()
    if not lang:
        suffix = Path(path).suffix.lower()
        lang = "blood" if suffix == ".blood" else "python"
    if lang == "blood":
        return _scan_blood_source(source, path=path)
    findings, _ = _scan_python_source(source, path=path)
    return findings


def _collect_source_files(
    root: Path,
    target_paths: Sequence[Path | str] | None,
) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()

    def _maybe_add(p: Path) -> None:
        resolved = p.resolve()
        if resolved in seen or not resolved.is_file():
            return
        if resolved.suffix.lower() not in {".py", ".blood"}:
            return
        seen.add(resolved)
        files.append(resolved)

    if target_paths is not None:
        for raw in target_paths:
            p = Path(raw)
            if not p.is_absolute():
                p = root / p
            if p.is_file():
                _maybe_add(p)
            elif p.is_dir():
                for child in sorted(p.rglob("*")):
                    if any(part in _SKIP_DIRS for part in child.parts):
                        continue
                    _maybe_add(child)
        return sorted(files)

    skip = _SKIP_DIRS | frozenset({"tests"})
    for child in sorted(root.rglob("*")):
        if any(part in skip for part in child.relative_to(root).parts):
            continue
        _maybe_add(child)
    return sorted(files)


def scan_cap_eradication(
    repo_root: Path | str = ".",
    *,
    target_paths: Sequence[Path | str] | None = None,
) -> CapEradicationReport:
    """Run the residual artificial-cap & silent-truncation gate across Python and Blood files."""
    root = Path(repo_root).resolve()
    files = _collect_source_files(root, target_paths)
    findings: list[CapEradicationFinding] = []
    parse_errors: list[dict[str, Any]] = []
    py_count = 0
    blood_count = 0

    for file_path in files:
        text = _read_text_safe(file_path)
        if text is None:
            continue
        rel = _display_path(file_path, root)
        if file_path.suffix.lower() == ".blood":
            blood_count += 1
            findings.extend(_scan_blood_source(text, path=rel))
        else:
            py_count += 1
            file_findings, err = _scan_python_source(text, path=rel)
            findings.extend(file_findings)
            if err is not None:
                parse_errors.append(err)

    findings.sort(key=lambda item: (item.path, item.line, item.kind, item.symbol))
    passed = (not findings) and (not parse_errors)
    return CapEradicationReport(
        passed=passed,
        scanned_files=len(files),
        python_files=py_count,
        blood_files=blood_count,
        findings=findings,
        parse_errors=parse_errors,
    )


__all__ = [
    "CAP_ERADICATION_DETECTOR",
    "CapEradicationFinding",
    "CapEradicationReport",
    "format_cap_diagnostics",
    "scan_cap_eradication",
    "scan_cap_source",
]
