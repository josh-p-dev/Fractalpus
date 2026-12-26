from __future__ import annotations

import ast
from collections.abc import Sequence
import datetime
import hashlib
import re
from typing import Any

from fractalpus.auditor_cells._constants import DETECTOR_TDD_SLOP_GUARD, _PCP_CONTRACT_REQUIREMENTS
from fractalpus.auditor_cells.tdd_theater import (
    _dotted_call_name,
    _is_private_non_dunder,
    _safe_unparse,
)

_SLOP_RULE_LIVE_CONFIG = "LIVE_CONFIG_SNAPSHOT_SLOP"
_SLOP_RULE_MOCK_BEHAVIOR = "MOCK_TO_BEHAVIOR_SLOP"
_SLOP_RULE_COUNT_PROSE = "HARDCODED_COUNT_PROSE_SLOP"
_SLOP_RULE_CEMENT_TEST = "CEMENT_TEST_SLOP"
_SLOP_WAVE_FILENAME_RE = re.compile(r"^test_(?:w|wave)\d+_.+\.py$")
_SLOP_WORKFLOW_PATH_RE = re.compile(r"\.github/workflows/.*\.ya?ml")
_SLOP_REGISTRY_NAME_RE = re.compile(
    r"\b(?:skills|roles|levels|detectors|ALL_DETECTORS|commands|plugins|tools|agents|workflows|handlers|registry)\b",
    re.IGNORECASE,
)

_SLOP_MODEL_SLUG_RE = re.compile(
    r"^(?:gemini-(?:helium|4-neon|neon|carbon)-(?:low|medium|high|xhigh)|gpt-\d+\.\d+-astra)$"
)
_SLOP_WAIVER_RE = re.compile(
    r"^\s*#\s*tdd-slop-guard:\s*allow-next-line(?:\[([A-Za-z0-9_]+)\])?(.*)$"
)
_SLOP_REASON_RE = re.compile(r"\breason=([^\s]+(?:\s+(?!expires=)[^\s]+)*)")
_SLOP_EXPIRES_RE = re.compile(r"\bexpires=(\d{4}-\d{2}-\d{2})\b")
_SLOP_SHIFT_BUDGET_KEYS: frozenset[str] = frozenset({
    "shift_budgets",
    "yellow_turns",
    "red_turns",
    "yellow_steps",
    "red_steps",
})
_SLOP_SAFETY_RAIL_TOKENS: frozenset[str] = frozenset({
    "banned_models",
    "universal_substrings",
    "child_only_substrings",
    "is_topology_unlimited",
    "fanout_cap",
})
_SLOP_EXTERNAL_IO_TARGETS: tuple[str, ...] = (
    "subprocess.run",
    "subprocess.Popen",
    "urllib.request",
    "http.client",
    "socket",
    "time.sleep",
    "os.environ",
    "shutil.which",
    "sys.platform",
)
_SLOP_MOCK_ASSERT_ATTRS: frozenset[str] = frozenset({
    "assert_called",
    "assert_called_once",
    "assert_called_with",
    "assert_called_once_with",
    "assert_any_call",
    "assert_has_calls",
    "assert_not_called",
})
_SLOP_MOCK_STATE_ATTRS: frozenset[str] = frozenset({
    "call_count",
    "call_args",
    "call_args_list",
    "called",
})
_SLOP_DOC_PATH_RE = re.compile(
    r"(?:^|/)(?:README\.md|CHANGELOG\.md|llms\.txt|docs/[^/]+\.md|skills/[^/]+/SKILL\.md|pcp/.+\.md)$"
)
_SLOP_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_SLOP_PCP_REGEXES: tuple[re.Pattern[str], ...] = tuple(
    pat for _, checks in _PCP_CONTRACT_REQUIREMENTS for _, pat in checks
)


def _slop_fingerprint(rule: str, kind: str, path: str, symbol: str) -> str:
    return hashlib.sha256(f"{rule}|{kind}|{path}|{symbol}".encode("utf-8")).hexdigest()[:16]


def _build_slop_finding(
    *,
    rule: str,
    kind: str,
    severity: str,
    path: str,
    line: int,
    col: int,
    symbol: str,
    evidence: str,
    message: str,
    remediation: str,
) -> dict[str, Any]:
    return {
        "detector": DETECTOR_TDD_SLOP_GUARD,
        "rule": rule,
        "kind": kind,
        "severity": severity,
        "path": path,
        "line": int(line),
        "col": int(col),
        "symbol": symbol,
        "fingerprint": _slop_fingerprint(rule, kind, path, symbol),
        "evidence": evidence,
        "message": message,
        "remediation": remediation,
    }


def _parse_slop_waivers(
    lines: Sequence[str],
    *,
    path: str,
    today: datetime.date,
) -> tuple[dict[int, set[str]], list[dict[str, Any]]]:
    """Parse inline ``# tdd-slop-guard: allow-next-line[RULE] reason=... expires=YYYY-MM-DD`` waivers."""
    valid_waivers: dict[int, set[str]] = {}
    invalid_findings: list[dict[str, Any]] = []
    for line_no, line in enumerate(lines, start=1):
        match = _SLOP_WAIVER_RE.match(line)
        if not match:
            continue
        rule = (match.group(1) or "").strip()
        tail = match.group(2) or ""
        reason_match = _SLOP_REASON_RE.search(tail)
        reason = reason_match.group(1).strip() if reason_match else ""
        expires_match = _SLOP_EXPIRES_RE.search(tail)
        expires_str = expires_match.group(1) if expires_match else ""
        expires_date: datetime.date | None = None
        if expires_str:
            try:
                expires_date = datetime.date.fromisoformat(expires_str)
            except ValueError:
                expires_date = None

        error_reason = ""
        if not rule:
            error_reason = "missing [RULE]"
        elif not reason:
            error_reason = "missing or empty reason="
        elif expires_date is None:
            error_reason = "missing or malformed expires=YYYY-MM-DD"
        elif expires_date < today:
            error_reason = f"expired on {expires_date.isoformat()}"

        if error_reason:
            eff_rule = rule or "WAIVER"
            invalid_findings.append(
                _build_slop_finding(
                    rule=eff_rule,
                    kind="expired_or_invalid_waiver",
                    severity="P1",
                    path=path,
                    line=line_no,
                    col=0,
                    symbol=f"waiver:{eff_rule}",
                    evidence=line.strip(),
                    message=f"Invalid or expired tdd-slop-guard waiver ({error_reason}).",
                    remediation=(
                        "Fix the waiver with a valid [RULE], non-empty reason=..., and "
                        "future ISO expires=YYYY-MM-DD date, or remove the waiver and fix the test."
                    ),
                )
            )
        else:
            valid_waivers.setdefault(line_no + 1, set()).add(rule)
    return valid_waivers, invalid_findings


def _is_safety_rail_node(node: ast.AST) -> bool:
    text = _safe_unparse(node, "")
    if any(tok in text for tok in _SLOP_SAFETY_RAIL_TOKENS):
        return True
    if "max_parallel_" in text:
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "isinstance":
        return True
    return False


def _node_references_any(node: ast.AST, keys: frozenset[str]) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value in keys:
            return True
        if isinstance(sub, ast.Name) and sub.id in keys:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr in keys:
            return True
    return False


def _is_int_sequence_literal(node: ast.AST) -> bool:
    if not isinstance(node, (ast.List, ast.Tuple)) or len(node.elts) < 3:
        return False
    return all(
        isinstance(elt, ast.Constant)
        and isinstance(elt.value, int)
        and not isinstance(elt.value, bool)
        for elt in node.elts
    )


def _is_int_constant(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
    )


def _is_external_io_target(target: str) -> bool:
    return any(target == prefix or target.startswith(prefix + ".") for prefix in _SLOP_EXTERNAL_IO_TARGETS)


def _collect_local_literal_containers(func_node: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(func_node):
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    names.add(tgt.id)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.value, (ast.List, ast.Tuple, ast.Set, ast.Dict))
            and isinstance(node.target, ast.Name)
        ):
            names.add(node.target.id)
    return names


def _collect_local_mock_vars(func_node: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(func_node):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            dotted = _dotted_call_name(node.value.func)
            if dotted in ("Mock", "MagicMock", "mock.Mock", "mock.MagicMock") or dotted.endswith((".Mock", ".MagicMock")):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        names.add(tgt.id)
        elif isinstance(node, ast.With):
            for item in node.items:
                if isinstance(item.context_expr, ast.Call):
                    dotted = _dotted_call_name(item.context_expr.func)
                    if dotted in ("patch", "mock.patch", "patch.object", "mock.patch.object") or dotted.endswith((".patch", ".patch.object")):
                        if isinstance(item.optional_vars, ast.Name):
                            names.add(item.optional_vars.id)
    return names


def _is_synthetic_config_fixture(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    arg_names = {arg.arg for arg in func_node.args.args + func_node.args.kwonlyargs}
    if arg_names & {"tmp_path", "tmp_dir", "monkeypatch"}:
        return True
    for node in ast.walk(func_node):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "write_text"
            and node.args
        ):
            arg0 = node.args[0]
            if isinstance(arg0, ast.Call) and _dotted_call_name(arg0.func) == "json.dumps":
                return True
    return False


def _scope_references_live_config(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and "fractalpus.config.json" in sub.value:
            return True
    return False


def _func_reads_doc_file(func_node: ast.AST) -> bool:
    for node in ast.walk(func_node):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "read_text":
            owner_text = _safe_unparse(node.func.value, "")
            for pat_match in re.finditer(r"[\"']([^\"']+)[\"']", owner_text):
                if _SLOP_DOC_PATH_RE.search(pat_match.group(1).replace("\\", "/")):
                    return True
    return False


def _is_brittle_prose_string(value: str) -> bool:
    stripped = value.strip()
    if len(stripped) < 40 or len(stripped.split()) < 6:
        return False
    if stripped.startswith("# ") or stripped.startswith("## "):
        return False
    if any(tok in stripped for tok in ("--", "=", "::", "def ")):
        return False
    if any(pat.search(stripped) for pat in _SLOP_PCP_REGEXES):
        return False
    return True


def _extract_patch_target(node: ast.Call, dotted: str) -> tuple[str | None, bool]:
    """Return ``(target_string, is_private_non_dunder)`` for a patch/setattr call."""
    is_patch = dotted in ("patch", "mock.patch") or dotted.endswith(".mock.patch")
    is_patch_obj = dotted in ("patch.object", "mock.patch.object", "monkeypatch.setattr") or dotted.endswith(".mock.patch.object")
    if is_patch and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
        target_str = node.args[0].value
        return target_str, any(_is_private_non_dunder(seg) for seg in target_str.split("."))
    if is_patch_obj:
        if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
            attr_name = node.args[1].value
            arg0 = node.args[0]
            symbol = f"{_safe_unparse(arg0)}.{attr_name}" if isinstance(arg0, (ast.Name, ast.Attribute)) else attr_name
            return symbol, _is_private_non_dunder(attr_name)
        if dotted == "monkeypatch.setattr" and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            target_str = node.args[0].value
            return target_str, any(_is_private_non_dunder(seg) for seg in target_str.split("."))
    return None, False
