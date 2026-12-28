"""TDD slop guard AST evidence extractor cell."""
from __future__ import annotations

import ast
import datetime
from pathlib import Path
from typing import Any
import warnings

from fractalpus.auditor_cells.tdd_slop_helpers import (
    _SLOP_MOCK_ASSERT_ATTRS, _SLOP_MOCK_STATE_ATTRS, _SLOP_MODEL_SLUG_RE,
    _SLOP_REGISTRY_NAME_RE, _SLOP_RULE_CEMENT_TEST, _SLOP_RULE_COUNT_PROSE,
    _SLOP_RULE_LIVE_CONFIG, _SLOP_RULE_MOCK_BEHAVIOR, _SLOP_SHIFT_BUDGET_KEYS,
    _SLOP_WAVE_FILENAME_RE, _SLOP_WORKFLOW_PATH_RE, _build_slop_finding,
    _collect_local_literal_containers, _collect_local_mock_vars,
    _extract_patch_target, _func_reads_doc_file, _is_brittle_prose_string,
    _is_external_io_target, _is_int_constant, _is_int_sequence_literal,
    _is_safety_rail_node, _is_synthetic_config_fixture, _node_references_any,
    _parse_slop_waivers, _scope_references_live_config,
)
from fractalpus.auditor_cells.tdd_theater import (
    _dotted_call_name, _expr_references_inventory, _is_len_call,
    _is_positive_int_literal, _safe_unparse,
)


def extract_tdd_slop_guard_evidence(
    source: str,
    *,
    path: str = "<memory>",
    waiver_tokens: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Extract fail-closed AST ``TDD_SLOP_GUARD`` findings from Python test source."""
    _ = waiver_tokens
    if not isinstance(source, str) or not source.strip():
        return []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(source, filename=path)
    lines = source.splitlines()
    today = datetime.date.today()
    valid_waivers, invalid_waiver_findings = _parse_slop_waivers(lines, path=path, today=today)

    def _snippet(line_no: int) -> str:
        return lines[line_no - 1].strip() if 1 <= line_no <= len(lines) else ""

    raw_findings: list[dict[str, Any]] = []

    def _emit(
        rule: str,
        kind: str,
        node: ast.AST,
        symbol: str,
        message: str,
        remediation: str,
        severity: str = "P1",
    ) -> None:
        line_no = int(getattr(node, "lineno", 1))
        col_no = int(getattr(node, "col_offset", 0))
        if rule in valid_waivers.get(line_no, set()):
            return
        raw_findings.append(
            _build_slop_finding(
                rule=rule,
                kind=kind,
                severity=severity,
                path=path,
                line=line_no,
                col=col_no,
                symbol=symbol,
                evidence=_snippet(line_no) or symbol,
                message=message,
                remediation=remediation,
            )
        )

    def _check_live_config_node(node: ast.AST) -> None:
        if _is_safety_rail_node(node):
            return
        if isinstance(node, ast.Assert):
            test = node.test
            if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
                op = test.ops[0]
                left, right = test.left, test.comparators[0]
                if isinstance(op, (ast.Eq, ast.In)):
                    for side in (left, right):
                        if isinstance(side, ast.Constant) and isinstance(side.value, str) and _SLOP_MODEL_SLUG_RE.match(side.value):
                            _emit(
                                _SLOP_RULE_LIVE_CONFIG,
                                "hardcoded_model_slug",
                                node,
                                side.value,
                                f"Live config assertion pins concrete model slug '{side.value}'.",
                                "Assert schema/contract invariants or use a synthetic config fixture instead of pinning live model slugs.",
                            )
                            return
                if isinstance(op, ast.Eq):
                    if _is_int_sequence_literal(right) or _is_int_sequence_literal(left):
                        seq_node = right if _is_int_sequence_literal(right) else left
                        _emit(
                            _SLOP_RULE_LIVE_CONFIG,
                            "hardcoded_fanout_list",
                            node,
                            _safe_unparse(seq_node),
                            "Live config assertion pins concrete fanout integer list/tuple.",
                            "Assert structural properties (e.g. non-empty, monotonic, valid bounds) rather than live config fanout snapshots.",
                        )
                        return
                    if (_node_references_any(left, _SLOP_SHIFT_BUDGET_KEYS) and _is_int_constant(right)) or (
                        _node_references_any(right, _SLOP_SHIFT_BUDGET_KEYS) and _is_int_constant(left)
                    ):
                        _emit(
                            _SLOP_RULE_LIVE_CONFIG,
                            "hardcoded_shift_budget_number",
                            node,
                            _safe_unparse(test),
                            "Live config assertion pins concrete shift budget threshold number.",
                            "Assert ordering/type invariants (e.g. yellow < red, positive ints) rather than live shift budget numbers.",
                        )
                        return
                if isinstance(op, ast.In):
                    if isinstance(left, ast.Constant) and isinstance(left.value, str) and _node_references_any(right, frozenset({"role_overrides"})):
                        _emit(
                            _SLOP_RULE_LIVE_CONFIG,
                            "hardcoded_role_override_key",
                            node,
                            left.value,
                            f"Live config assertion pins concrete role_overrides key '{left.value}'.",
                            "Assert role_overrides schema/lookup behavior on a synthetic fixture instead of pinning live role keys.",
                        )
                        return
        elif isinstance(node, ast.Call):
            attr = node.func.attr if isinstance(node.func, ast.Attribute) else (node.func.id if isinstance(node.func, ast.Name) else "")
            if attr in ("assertEqual", "assertIn") and len(node.args) >= 2:
                a0, a1 = node.args[0], node.args[1]
                for side in (a0, a1):
                    if isinstance(side, ast.Constant) and isinstance(side.value, str) and _SLOP_MODEL_SLUG_RE.match(side.value):
                        _emit(
                            _SLOP_RULE_LIVE_CONFIG,
                            "hardcoded_model_slug",
                            node,
                            side.value,
                            f"Live config assertion pins concrete model slug '{side.value}'.",
                            "Assert schema/contract invariants or use a synthetic config fixture instead of pinning live model slugs.",
                        )
                        return
                if attr == "assertEqual":
                    if _is_int_sequence_literal(a0) or _is_int_sequence_literal(a1):
                        seq_node = a1 if _is_int_sequence_literal(a1) else a0
                        _emit(
                            _SLOP_RULE_LIVE_CONFIG,
                            "hardcoded_fanout_list",
                            node,
                            _safe_unparse(seq_node),
                            "Live config assertion pins concrete fanout integer list/tuple.",
                            "Assert structural properties rather than live config fanout snapshots.",
                        )
                        return
                    if (_node_references_any(a0, _SLOP_SHIFT_BUDGET_KEYS) and _is_int_constant(a1)) or (
                        _node_references_any(a1, _SLOP_SHIFT_BUDGET_KEYS) and _is_int_constant(a0)
                    ):
                        _emit(
                            _SLOP_RULE_LIVE_CONFIG,
                            "hardcoded_shift_budget_number",
                            node,
                            _safe_unparse(node),
                            "Live config assertion pins concrete shift budget threshold number.",
                            "Assert ordering/type invariants rather than live shift budget numbers.",
                        )
                        return
                if attr == "assertIn" and isinstance(a0, ast.Constant) and isinstance(a0.value, str) and _node_references_any(a1, frozenset({"role_overrides"})):
                    _emit(
                        _SLOP_RULE_LIVE_CONFIG,
                        "hardcoded_role_override_key",
                        node,
                        a0.value,
                        f"Live config assertion pins concrete role_overrides key '{a0.value}'.",
                        "Assert role_overrides schema/lookup behavior on a synthetic fixture instead of pinning live role keys.",
                    )

    module_has_live_config = any(
        isinstance(stmt, (ast.Assign, ast.AnnAssign)) and _scope_references_live_config(stmt)
        for stmt in tree.body
    )

    def _is_workflow_read_text_call(expr: ast.AST) -> bool:
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "read_text"
        ):
            return bool(_SLOP_WORKFLOW_PATH_RE.search(_safe_unparse(expr.func.value)))
        return False

    def _is_workflow_content_expr(expr: ast.AST, workflow_vars: set[str]) -> bool:
        if isinstance(expr, ast.Name) and expr.id in workflow_vars:
            return True
        return _is_workflow_read_text_call(expr)

    def _expr_references_dunder_all(expr: ast.AST) -> bool:
        return any(isinstance(sub, ast.Attribute) and sub.attr == "__all__" for sub in ast.walk(expr))

    def _expr_keys_call_receiver(expr: ast.AST) -> ast.AST | None:
        for sub in ast.walk(expr):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "keys"
                and not sub.args
            ):
                return sub.func.value
        return None

    def _check_cement_equality(node: ast.AST, left: ast.AST, right: ast.AST, local_literals: set[str]) -> None:
        left_all = _expr_references_dunder_all(left)
        right_all = _expr_references_dunder_all(right)
        if left_all != right_all:
            _emit(
                _SLOP_RULE_CEMENT_TEST,
                "exact_registry_equality",
                node,
                _safe_unparse(left if left_all else right),
                "Exact equality assertion against __all__ cements the module export list.",
                "Assert membership of specific public symbols or behavioral contracts instead of exact __all__ equality.",
            )
            return
        for side in (left, right):
            recv = _expr_keys_call_receiver(side)
            if recv is not None:
                is_local_lit = isinstance(recv, ast.Name) and recv.id in local_literals
                if not is_local_lit:
                    _emit(
                        _SLOP_RULE_CEMENT_TEST,
                        "exact_registry_equality",
                        node,
                        _safe_unparse(side),
                        f"Exact equality assertion on {_safe_unparse(recv)}.keys() cements registry keys.",
                        "Assert required keys are present or test lookup behavior on a synthetic fixture.",
                    )
                    return

    def _check_function(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        is_test_fn = func_node.name.startswith("test_")
        check_live_cfg = (module_has_live_config or _scope_references_live_config(func_node)) and not _is_synthetic_config_fixture(func_node)
        local_literals = _collect_local_literal_containers(func_node)
        mock_vars = _collect_local_mock_vars(func_node)
        reads_doc = is_test_fn and _func_reads_doc_file(func_node)
        workflow_vars: set[str] = set()
        if is_test_fn:
            for sub in ast.walk(func_node):
                if isinstance(sub, ast.Assign) and _is_workflow_read_text_call(sub.value):
                    for target in sub.targets:
                        if isinstance(target, ast.Name):
                            workflow_vars.add(target.id)
                elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name) and sub.value is not None and _is_workflow_read_text_call(sub.value):
                    workflow_vars.add(sub.target.id)

        mock_patches = 0
        mock_asserts = 0
        real_asserts = 0

        for node in ast.walk(func_node):
            if check_live_cfg and isinstance(node, (ast.Assert, ast.Call)):
                _check_live_config_node(node)

            # Rule 3a: hardcoded_count_assertion
            if isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare):
                cmp = node.test
                if len(cmp.ops) == 1 and isinstance(cmp.ops[0], ast.Eq) and len(cmp.comparators) == 1:
                    len_arg = _is_len_call(cmp.left)
                    int_val = _is_positive_int_literal(cmp.comparators[0])
                    if len_arg is None or int_val is None:
                        len_arg = _is_len_call(cmp.comparators[0])
                        int_val = _is_positive_int_literal(cmp.left)
                    if len_arg is not None and int_val is not None:
                        is_local_lit = isinstance(len_arg, ast.Name) and len_arg.id in local_literals
                        if not is_local_lit and (int_val >= 5 or (int_val >= 2 and _expr_references_inventory(len_arg))):
                            _emit(
                                _SLOP_RULE_COUNT_PROSE,
                                "hardcoded_count_assertion",
                                node,
                                f"len({_safe_unparse(len_arg)}) == {int_val}",
                                f"Hardcoded count assertion len({_safe_unparse(len_arg)}) == {int_val} is brittle.",
                                "Assert >=/<= invariants, membership, or exact behavior on a synthetic fixture.",
                            )
                        if (
                            not is_local_lit
                            and _SLOP_REGISTRY_NAME_RE.search(_safe_unparse(len_arg))
                            and _SLOP_RULE_COUNT_PROSE not in valid_waivers.get(int(getattr(node, "lineno", 1)), set())
                        ):
                            _emit(
                                _SLOP_RULE_CEMENT_TEST,
                                "exact_registry_equality",
                                node,
                                f"len({_safe_unparse(len_arg)}) == {int_val}",
                                f"Exact registry count assertion len({_safe_unparse(len_arg)}) == {int_val} cements registry size.",
                                "Assert >=/<= invariants or membership of required entries instead of exact registry size.",
                            )
                    else:
                        _check_cement_equality(node, cmp.left, cmp.comparators[0], local_literals)
                # Cement test check 1: workflow_yaml_string_grep
                if is_test_fn and len(cmp.ops) == 1 and isinstance(cmp.ops[0], (ast.In, ast.NotIn, ast.Eq)) and len(cmp.comparators) == 1:
                    left, right = cmp.left, cmp.comparators[0]
                    if (
                        isinstance(left, ast.Constant)
                        and isinstance(left.value, str)
                        and _is_workflow_content_expr(right, workflow_vars)
                    ) or (
                        isinstance(cmp.ops[0], ast.Eq)
                        and isinstance(right, ast.Constant)
                        and isinstance(right.value, str)
                        and _is_workflow_content_expr(left, workflow_vars)
                    ):
                        lit_val = left.value if isinstance(left, ast.Constant) and isinstance(left.value, str) else right.value
                        _emit(
                            _SLOP_RULE_CEMENT_TEST,
                            "workflow_yaml_string_grep",
                            node,
                            str(lit_val)[:60],
                            "Raw string assertion against .github/workflows YAML content is brittle.",
                            "Parse the workflow YAML with yaml.safe_load() and assert structured keys/values instead.",
                        )
                # Rule 3b: brittle_prose_substring_assert
                if reads_doc and len(cmp.ops) == 1 and isinstance(cmp.ops[0], (ast.In, ast.Eq)) and len(cmp.comparators) == 1:
                    if isinstance(cmp.left, ast.Constant) and isinstance(cmp.left.value, str) and _is_brittle_prose_string(cmp.left.value):
                        _emit(
                            _SLOP_RULE_COUNT_PROSE,
                            "brittle_prose_substring_assert",
                            node,
                            cmp.left.value[:60],
                            "Brittle exact prose substring assertion against documentation file.",
                            "Assert structural headers, CLI flags, JSON keys, or contract regex invariants instead of exact prose.",
                        )

            elif isinstance(node, ast.Call):
                dotted = _dotted_call_name(node.func)
                attr = node.func.attr if isinstance(node.func, ast.Attribute) else (node.func.id if isinstance(node.func, ast.Name) else "")

                if attr == "assertEqual" and len(node.args) >= 2:
                    len_arg = _is_len_call(node.args[0])
                    int_val = _is_positive_int_literal(node.args[1])
                    if len_arg is None or int_val is None:
                        len_arg = _is_len_call(node.args[1])
                        int_val = _is_positive_int_literal(node.args[0])
                    if len_arg is not None and int_val is not None:
                        is_local_lit = isinstance(len_arg, ast.Name) and len_arg.id in local_literals
                        if not is_local_lit and (int_val >= 5 or (int_val >= 2 and _expr_references_inventory(len_arg))):
                            _emit(
                                _SLOP_RULE_COUNT_PROSE,
                                "hardcoded_count_assertion",
                                node,
                                f"len({_safe_unparse(len_arg)}) == {int_val}",
                                f"Hardcoded count assertion len({_safe_unparse(len_arg)}) == {int_val} is brittle.",
                                "Assert >=/<= invariants, membership, or exact behavior on a synthetic fixture.",
                            )
                        if (
                            not is_local_lit
                            and _SLOP_REGISTRY_NAME_RE.search(_safe_unparse(len_arg))
                            and _SLOP_RULE_COUNT_PROSE not in valid_waivers.get(int(getattr(node, "lineno", 1)), set())
                        ):
                            _emit(
                                _SLOP_RULE_CEMENT_TEST,
                                "exact_registry_equality",
                                node,
                                f"len({_safe_unparse(len_arg)}) == {int_val}",
                                f"Exact registry count assertion len({_safe_unparse(len_arg)}) == {int_val} cements registry size.",
                                "Assert >=/<= invariants or membership of required entries instead of exact registry size.",
                            )
                    else:
                        _check_cement_equality(node, node.args[0], node.args[1], local_literals)
                if is_test_fn and attr in ("assertIn", "assertEqual") and len(node.args) >= 2:
                    a0, a1 = node.args[0], node.args[1]
                    if (
                        isinstance(a0, ast.Constant)
                        and isinstance(a0.value, str)
                        and _is_workflow_content_expr(a1, workflow_vars)
                    ) or (
                        attr == "assertEqual"
                        and isinstance(a1, ast.Constant)
                        and isinstance(a1.value, str)
                        and _is_workflow_content_expr(a0, workflow_vars)
                    ):
                        lit_val = a0.value if isinstance(a0, ast.Constant) and isinstance(a0.value, str) else a1.value
                        _emit(
                            _SLOP_RULE_CEMENT_TEST,
                            "workflow_yaml_string_grep",
                            node,
                            str(lit_val)[:60],
                            "Raw string assertion against .github/workflows YAML content is brittle.",
                            "Parse the workflow YAML with yaml.safe_load() and assert structured keys/values instead.",
                        )
                if reads_doc and attr in ("assertIn", "assertEqual") and node.args:
                    if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str) and _is_brittle_prose_string(node.args[0].value):
                        _emit(
                            _SLOP_RULE_COUNT_PROSE,
                            "brittle_prose_substring_assert",
                            node,
                            node.args[0].value[:60],
                            "Brittle exact prose substring assertion against documentation file.",
                            "Assert structural headers, CLI flags, JSON keys, or contract regex invariants instead of exact prose.",
                        )

                # Rule 2a: private_helper_mock_ceremony
                target_str, is_private = _extract_patch_target(node, dotted)
                if target_str is not None and is_private and not _is_external_io_target(target_str):
                    _emit(
                        _SLOP_RULE_MOCK_BEHAVIOR,
                        "private_helper_mock_ceremony",
                        node,
                        target_str,
                        f"Patching private helper '{target_str}' couples test to internal implementation.",
                        "Test public behavior or inject a real/external boundary fake instead of patching private helpers.",
                    )

                # Track mock metrics for Rule 2b
                if is_test_fn:
                    if (
                        dotted in ("patch", "mock.patch", "patch.object", "mock.patch.object", "monkeypatch.setattr", "MagicMock", "Mock")
                        or dotted.endswith((".patch", ".patch.object", ".MagicMock", ".Mock"))
                    ):
                        if target_str is None or not _is_external_io_target(target_str):
                            mock_patches += 1
                    if isinstance(node.func, ast.Attribute) and node.func.attr in _SLOP_MOCK_ASSERT_ATTRS:
                        mock_asserts += 1
                    elif isinstance(node.func, ast.Attribute) and node.func.attr.startswith("assert"):
                        refs_mock = any(
                            (isinstance(sub, ast.Name) and sub.id in mock_vars)
                            or (isinstance(sub, ast.Attribute) and sub.attr in _SLOP_MOCK_STATE_ATTRS)
                            for sub in ast.walk(node)
                        )
                        if not refs_mock:
                            real_asserts += 1

            if is_test_fn and isinstance(node, ast.Assert):
                refs_mock = any(
                    (isinstance(sub, ast.Name) and sub.id in mock_vars)
                    or (isinstance(sub, ast.Attribute) and sub.attr in _SLOP_MOCK_STATE_ATTRS)
                    for sub in ast.walk(node.test)
                )
                if not refs_mock:
                    real_asserts += 1

        # Rule 2b: mock_only_assertion_ceremony
        if is_test_fn and (
            (mock_asserts >= 1 and real_asserts == 0)
            or (mock_patches >= 3 and mock_asserts >= 2 and mock_asserts > real_asserts)
        ):
            _emit(
                _SLOP_RULE_MOCK_BEHAVIOR,
                "mock_only_assertion_ceremony",
                func_node,
                func_node.name,
                f"Test '{func_node.name}' relies on mock call assertions (mock_patches={mock_patches}, mock_asserts={mock_asserts}, real_asserts={real_asserts}).",
                "Assert observable return values, state changes, or real I/O outputs instead of only mock interactions.",
            )

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _check_function(node)

    # Cement test check 3: wave_snapshot_filename
    fname = Path(path).name
    if _SLOP_WAVE_FILENAME_RE.match(fname):
        raw_findings.append(
            _build_slop_finding(
                rule=_SLOP_RULE_CEMENT_TEST,
                kind="wave_snapshot_filename",
                severity="P1",
                path=path,
                line=1,
                col=0,
                symbol=fname,
                evidence=fname,
                message=f"Test filename '{fname}' embeds a wave snapshot prefix instead of a durable domain name.",
                remediation="Rename the test file after the module or behavioral contract it verifies.",
            )
        )

    all_findings = invalid_waiver_findings + raw_findings
    all_findings.sort(key=lambda item: (item["line"], item["col"], item["rule"], item["kind"], item["symbol"]))
    return all_findings
