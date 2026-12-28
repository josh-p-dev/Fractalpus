"""Deterministic AST structural evidence and scanning for TDD_THEATER anti-patterns."""
from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
import warnings

from fractalpus.auditor_cells._constants import (
    CHECK_KIND,
    DETECTOR_TDD_THEATER,
    SandbagFinding,
    _facade_attr,
)
from fractalpus.auditor_cells.config_and_io import (
    _collect_python_target_files,
    _display_path,
    _read_text_safe,
)
from fractalpus.auditor_cells.hard_cap_ast import _NAME_SPLIT_RE

_TDD_THEATER_INVENTORY_TOKENS: frozenset[str] = frozenset({
    "skills",
    "roles",
    "docs",
    "plugins",
    "tools",
    "files",
    "commands",
    "modules",
    "entries",
    "glob",
    "rglob",
    "iterdir",
    "listdir",
    "checks",
    "rules",
    "hooks",
    "detectors",
    "tests",
    "workflows",
    "gears",
    "templates",
    "schemas",
    "subcommands",
})


def _is_positive_int_literal(node: ast.AST) -> int | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool) and node.value > 0:
        return int(node.value)
    return None


def _is_len_call(node: ast.AST) -> ast.AST | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "len" and len(node.args) == 1:
        return node.args[0]
    return None


def _expr_references_inventory(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            tokens = {tok.lower() for tok in _NAME_SPLIT_RE.split(sub.id) if tok}
            if tokens & _TDD_THEATER_INVENTORY_TOKENS:
                return True
        elif isinstance(sub, ast.Attribute):
            tokens = {tok.lower() for tok in _NAME_SPLIT_RE.split(sub.attr) if tok}
            if tokens & _TDD_THEATER_INVENTORY_TOKENS:
                return True
    return False


def _is_private_non_dunder(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _dotted_call_name(func: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST = func
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _safe_unparse(node: ast.AST, fallback: str = "...") -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return fallback


def extract_tdd_theater_ast_evidence(
    source: str,
    *,
    path: str = "<memory>",
) -> list[dict[str, Any]]:
    """Extract deterministic AST structural evidence for TDD_THEATER anti-patterns."""
    if not isinstance(source, str) or not source.strip():
        return []
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source, filename=path)
    except (SyntaxError, ValueError):
        return []

    lines = source.splitlines()

    def _line_snippet(line_no: int) -> str:
        if 1 <= line_no <= len(lines):
            return lines[line_no - 1].strip()
        return ""

    evidence: list[dict[str, Any]] = []

    def _emit(kind: str, symbol: str, value: int | None, line_no: int, col_no: int, snippet: str | None = None) -> None:
        evidence.append({
            "detector": DETECTOR_TDD_THEATER,
            "kind": kind,
            "symbol": symbol,
            "value": value,
            "path": path,
            "line": int(line_no),
            "col": int(col_no),
            "snippet": snippet if snippet is not None else _line_snippet(int(line_no)),
            "check_kind": CHECK_KIND,
        })

    def _check_hardcoded_count(len_arg: ast.AST, int_val: int, node: ast.AST) -> None:
        if int_val >= 5 or (int_val >= 2 and _expr_references_inventory(len_arg)):
            symbol = f"len({_safe_unparse(len_arg)}) == {int_val}"
            _emit(
                "hardcoded_count_assertion",
                symbol,
                int_val,
                int(getattr(node, "lineno", 1)),
                int(getattr(node, "col_offset", 0)),
            )

    mock_call_count = 0

    for node in ast.walk(tree):
        # a. hardcoded_count_assertion via assert len(x) == N / assert N == len(x)
        if isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare):
            cmp = node.test
            if len(cmp.ops) == 1 and isinstance(cmp.ops[0], ast.Eq) and len(cmp.comparators) == 1:
                left = cmp.left
                right = cmp.comparators[0]
                len_arg = _is_len_call(left)
                int_val = _is_positive_int_literal(right)
                if len_arg is not None and int_val is not None:
                    _check_hardcoded_count(len_arg, int_val, node)
                else:
                    len_arg = _is_len_call(right)
                    int_val = _is_positive_int_literal(left)
                    if len_arg is not None and int_val is not None:
                        _check_hardcoded_count(len_arg, int_val, node)

        elif isinstance(node, ast.Call):
            dotted = _dotted_call_name(node.func)
            is_assert_equal = (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "assertEqual")
                or (isinstance(node.func, ast.Name) and node.func.id == "assertEqual")
            )
            if is_assert_equal and len(node.args) >= 2:
                a0, a1 = node.args[0], node.args[1]
                len_arg = _is_len_call(a0)
                int_val = _is_positive_int_literal(a1)
                if len_arg is not None and int_val is not None:
                    _check_hardcoded_count(len_arg, int_val, node)
                else:
                    len_arg = _is_len_call(a1)
                    int_val = _is_positive_int_literal(a0)
                    if len_arg is not None and int_val is not None:
                        _check_hardcoded_count(len_arg, int_val, node)

            # Track mock/patch calls for bloated_test_file
            if dotted in ("mock.patch", "patch", "patch.object", "mock.patch.object", "MagicMock", "monkeypatch.setattr") or dotted.endswith(".MagicMock") or dotted.endswith(".patch") or dotted.endswith(".patch.object"):
                mock_call_count += 1

            # b. private_helper_mock_ceremony
            is_patch = dotted in ("patch", "mock.patch") or dotted.endswith(".mock.patch")
            is_patch_obj = dotted in ("patch.object", "mock.patch.object", "monkeypatch.setattr") or dotted.endswith(".mock.patch.object")

            if is_patch and len(node.args) >= 1:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    target_str = arg0.value
                    segments = target_str.split(".")
                    if any(_is_private_non_dunder(seg) for seg in segments):
                        _emit(
                            "private_helper_mock_ceremony",
                            target_str,
                            None,
                            int(getattr(node, "lineno", 1)),
                            int(getattr(node, "col_offset", 0)),
                        )
            elif is_patch_obj:
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                    attr_name = node.args[1].value
                    if _is_private_non_dunder(attr_name):
                        arg0 = node.args[0]
                        if isinstance(arg0, (ast.Name, ast.Attribute)):
                            symbol = f"{_safe_unparse(arg0)}.{attr_name}"
                        else:
                            symbol = attr_name
                        _emit(
                            "private_helper_mock_ceremony",
                            symbol,
                            None,
                            int(getattr(node, "lineno", 1)),
                            int(getattr(node, "col_offset", 0)),
                        )
                elif dotted == "monkeypatch.setattr" and len(node.args) >= 1 and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    target_str = node.args[0].value
                    segments = target_str.split(".")
                    if any(_is_private_non_dunder(seg) for seg in segments):
                        _emit(
                            "private_helper_mock_ceremony",
                            target_str,
                            None,
                            int(getattr(node, "lineno", 1)),
                            int(getattr(node, "col_offset", 0)),
                        )

    # c. bloated_test_file
    if len(lines) > 600 and mock_call_count >= 4:
        _emit(
            "bloated_test_file",
            Path(path).name,
            len(lines),
            1,
            0,
            snippet=f"{len(lines)} lines, {mock_call_count} mock/patch calls",
        )

    evidence.sort(key=lambda item: (item["line"], item["col"], item["kind"], item["symbol"]))
    return evidence


def _tdd_theater_evidence_to_finding(ev: Mapping[str, Any]) -> SandbagFinding:
    kind = str(ev.get("kind", "tdd_theater"))
    symbol = str(ev.get("symbol", ""))
    value = ev.get("value")
    val_suffix = f"={value}" if value is not None else ""
    snippet = str(ev.get("snippet", "")).strip()
    return SandbagFinding(
        detector=DETECTOR_TDD_THEATER,
        severity="P1",
        path=str(ev.get("path", "<memory>")),
        line=int(ev.get("line", 1)),
        evidence=snippet or symbol,
        message=(
            f"TDD theater pattern ({kind}: {symbol}{val_suffix}) detected."
        ),
        remediation=(
            "Replace mock-tautologies, private-helper patch ceremony, and hardcoded "
            "count change-detectors with lean behavioral / real-E2E verification."
        ),
    )


def _collect_python_tdd_theater_evidence(
    root: Path,
    *,
    target_paths: Sequence[Path | str] | None = None,
) -> list[dict[str, Any]]:
    collect_targets = _facade_attr("_collect_python_target_files", _collect_python_target_files)
    extract_evidence = _facade_attr("extract_tdd_theater_ast_evidence", extract_tdd_theater_ast_evidence)
    collected: list[dict[str, Any]] = []
    for file_path in collect_targets(root, target_paths):
        text = _read_text_safe(file_path)
        if text is None:
            continue
        rel = _display_path(file_path, root)
        collected.extend(extract_evidence(text, path=rel))
    return collected


def scan_python_for_tdd_theater(
    repo_root: Path | str,
    *,
    target_paths: Sequence[Path | str] | None = None,
) -> list[SandbagFinding]:
    """Scan Python source files for TDD_THEATER anti-patterns via AST."""
    root = Path(repo_root)
    collect_evidence = _facade_attr("_collect_python_tdd_theater_evidence", _collect_python_tdd_theater_evidence)
    to_finding = _facade_attr("_tdd_theater_evidence_to_finding", _tdd_theater_evidence_to_finding)
    evidence = collect_evidence(root, target_paths=target_paths)
    return [to_finding(ev) for ev in evidence]


def _extract_tdd_theater_evidence_from_python_sources(sources: Any) -> list[dict[str, Any]]:
    if sources is None:
        return []
    extract_evidence = _facade_attr("extract_tdd_theater_ast_evidence", extract_tdd_theater_ast_evidence)
    extracted: list[dict[str, Any]] = []
    if isinstance(sources, Mapping):
        for src_path, src_text in sources.items():
            if isinstance(src_text, str):
                extracted.extend(extract_evidence(src_text, path=str(src_path)))
    elif isinstance(sources, str):
        extracted.extend(extract_evidence(sources, path="<python_source>"))
    elif isinstance(sources, Sequence):
        for item in sources:
            if not isinstance(item, (str, Path)):
                continue
            file_path = Path(item)
            if not file_path.is_file():
                continue
            text = _read_text_safe(file_path)
            if text is not None:
                extracted.extend(extract_evidence(text, path=str(item)))
    return extracted
