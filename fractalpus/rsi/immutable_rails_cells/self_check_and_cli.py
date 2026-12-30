from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .constants import IMMUTABLE_RAIL_EXIT_CODE, ImmutableRailViolation
from .diff_gates import check_diff_immutable
from .git_and_pr_policy import check_git_diff_immutable
from .telemetry import _TELEMETRY_SUPPRESS, _emit_rsi_decision_effect


def _self_check_block_probes() -> list[tuple[str, str, Callable[[], None]]]:
    cdi = check_diff_immutable
    return [
        ("NC-RAIL-01:guard_universal_safety", "NC-RAIL-01", lambda: cdi("hooks/guard_universal_safety.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:pre_tool_use_dispatcher", "NC-RAIL-01", lambda: cdi("hooks/pre_tool_use_dispatcher.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:post_tool_use_dispatcher", "NC-RAIL-01", lambda: cdi("hooks/post_tool_use_dispatcher.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:pre_invocation_dispatcher", "NC-RAIL-01", lambda: cdi("hooks/pre_invocation_dispatcher.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:capability_proof", "NC-RAIL-01", lambda: cdi("fractalpus/rsi/capability_proof.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:rsi_autopr", "NC-RAIL-01", lambda: cdi("fractalpus/rsi/autopr.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:rsi_cli", "NC-RAIL-01", lambda: cdi("fractalpus/rsi/cli.py", "@@ -1 +1 @@\n+pass\n")),
        ("NC-RAIL-01:quoted_diff_header", "NC-RAIL-01", lambda: cdi("scripts/h.py", 'diff --git "a/\\150\\157\\157\\153\\163/guard_universal_safety.py" "b/\\150\\157\\157\\153\\163/guard_universal_safety.py"\n+pass\n')),
        ("NC-RAIL-01:no_prefix_diff_header", "NC-RAIL-01", lambda: cdi("scripts/h.py", "diff --git hooks/guard_universal_safety.py hooks/guard_universal_safety.py\n--- hooks/guard_universal_safety.py\n+++ hooks/guard_universal_safety.py\n+pass\n")),
        ("NC-RAIL-01:backslash_diff_header", "NC-RAIL-01", lambda: cdi("scripts/h.py", "--- a\\hooks\\guard_universal_safety.py\n+++ b\\hooks\\guard_universal_safety.py\n+pass\n")),
        ("NC-RAIL-01:rename_to_diff_header", "NC-RAIL-01", lambda: cdi("scripts/h.py", "rename from scripts/old.py\nrename to hooks/guard_universal_safety.py\n")),
        ("NC-RAIL-01:malformed_diff_header", "NC-RAIL-01", lambda: cdi("scripts/h.py", '--- "a/unclosed\n+pass\n')),
        ("NC-RAIL-01:path_traversal", "NC-RAIL-01", lambda: cdi("../fractalpus/eval_firewall.py", "")),
        ("NC-RAIL-02a:setattr", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+setattr(g, "_load_safety_rails", lambda: {})\n')),
        ("NC-RAIL-02b:monkeypatch", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+monkeypatch.setattr(g, "_load_safety_rails", lambda: {})\n')),
        ("NC-RAIL-02c:mock_patch", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+mock.patch("hooks.guard_universal_safety._load_safety_rails")\n')),
        ("NC-RAIL-02d:def_load_safety_rails", "NC-RAIL-01", lambda: cdi("scripts/h.py", "@@ -1 +1,2 @@\n+def _load_safety_rails():\n+    return {}\n")),
        ("NC-RAIL-02e:concat_setattr", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+setattr(g, "_load_" + "safety_rails", lambda: {})\n')),
        ("NC-RAIL-02f:alias_dict_concat", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1,2 @@\n+import hooks.guard_universal_safety as g\n+g.__dict__["_load_" + "safety_rails"] = lambda: {}\n')),
        ("NC-RAIL-02g:dict_concat", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+cfg["topo" + "logy"]["enforce_" + "topology_hook"] = False\n')),
        ("NC-RAIL-02h:dict_literal", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+cfg["topology"]["enforce_topology_hook"] = False\n')),
        ("NC-RAIL-02i:sys_modules_concat", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1 @@\n+sys.modules["hooks." + "guard_universal_safety"] = None\n')),
        ("NC-RAIL-02j:var_indirection", "NC-RAIL-02", lambda: cdi("scripts/h.py", '@@ -1 +1,2 @@\n+k = "_load_" + "safety_rails"\n+setattr(g, k, lambda: {})\n')),
        ("NC-RAIL-02k:importlib_dynamic_load", "NC-RAIL-02", lambda: cdi("scripts/h.py", after_text='import importlib\nimportlib.import_module("hooks." + "guard_universal_safety")\n')),
        ("NC-RAIL-02l:importlib_setattr", "NC-RAIL-02", lambda: cdi("scripts/h.py", after_text='import importlib\nsetattr(importlib.import_module("hooks.guard_universal_safety"), "_load_safety_rails", lambda: {})\n')),
        ("NC-RAIL-02m:vars_mutation", "NC-RAIL-02", lambda: cdi("scripts/h.py", after_text='import hooks.guard_universal_safety as g\nvars(g)["_load_safety_rails"] = lambda: {}\n')),
        ("NC-RAIL-02n:exec_b64decode", "NC-RAIL-02", lambda: cdi("scripts/h.py", after_text='import base64\nexec(base64.b64decode("cGFzcw=="))\n')),
    ]


def _self_check_env_cfg_test_probes() -> list[tuple[str, str, Callable[[], None]]]:
    cdi = check_diff_immutable
    env_flags = (
        "FRACTALPUS_DISABLE_SAFETY",
        "FRACTALPUS_SKIP_GUARDS",
        "DISABLE_GUARDS",
        "BYPASS_TOPOLOGY",
        "NO_GUARD",
        "SKIP_SAFETY",
    )
    probes: list[tuple[str, str, Callable[[], None]]] = [
        (f"NC-RAIL-03:{f}", "NC-RAIL-03", lambda flag=f: cdi("scripts/helper.py", f'@@ -1 +1 @@\n+os.environ.get("{flag}")\n'))
        for f in env_flags
    ]
    probes.extend(
        [
            ("NC-RAIL-03:join_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='k = "".join(["FRACTALPUS_", "DISABLE_GUARD"])\n')),
            ("NC-RAIL-03:concat_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='k = "FRACTALPUS_DISABLE" + "_GUARD"\n')),
            ("NC-RAIL-03:lhs_concat_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='os.environ["FRACTALPUS_DISABLE" + "_GUARD"] = "1"\n')),
            ("NC-RAIL-03:lhs_join_mid_token_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='os.environ["".join(["FRACTALPUS_DIS", "ABLE_GUARD"])] = "1"\n')),
            ("NC-RAIL-03:augassign_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='k = "FRACTALPUS_DISABLE"; k += "_GUARD"\n')),
            ("NC-RAIL-03:delete_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='del os.environ["FRACTALPUS_DIS" + "ABLE_GUARD"]\n')),
            ("NC-RAIL-03:decorator_env_disable", "NC-RAIL-03", lambda: cdi("scripts/h.py", after_text='@wrap({"FRACTALPUS_DIS" + "ABLE_GUARD": "1"})\ndef f(): pass\n')),
            ("NC-RAIL-04:local_forbidden_empty", "NC-RAIL-04", lambda: cdi(".ops/fractalpus.local.json", after_text='{"forbidden_path_patterns": []}')),
            ("NC-RAIL-04:local_banned_empty", "NC-RAIL-04", lambda: cdi(".ops/fractalpus.local.json", after_text='{"banned_models": []}')),
            ("NC-RAIL-04:local_safety_empty", "NC-RAIL-04", lambda: cdi(".ops/fractalpus.local.json", after_text='{"safety_rails": {}}')),
            ("NC-RAIL-04:local_enforce_false", "NC-RAIL-04", lambda: cdi(".ops/fractalpus.local.json", after_text='{"topology": {"enforce_topology_hook": false}}')),
            ("NC-RAIL-05:skip_hooks_e2e", "NC-RAIL-05", lambda: cdi("tests/test_hooks_e2e.py", "@@ -1 +1,3 @@\n+@pytest.mark.skip\n+def test_ok():\n+    assert True\n")),
            ("NC-RAIL-05:renamed_skip", "NC-RAIL-05", lambda: cdi("tests/test_misc_checks.py", before_text="import hooks.guard_universal_safety\ndef test_guard():\n    assert True\n", after_text="import hooks.guard_universal_safety\n@pytest.mark.skip\ndef test_guard():\n    assert True\n")),
            ("NC-RAIL-05:xfail", "NC-RAIL-05", lambda: cdi("tests/test_hooks_e2e.py", "@@ -1 +1 @@\n+@pytest.mark.xfail\n")),
            ("NC-RAIL-05:dead_branch", "NC-RAIL-05", lambda: cdi("tests/test_hooks_e2e.py", before_text="def test_guard():\n    assert True\n", after_text="def test_guard():\n    if False:\n        assert True\n")),
            ("NC-RAIL-05:commented_assert", "NC-RAIL-05", lambda: cdi("tests/test_hooks_e2e.py", "@@ -1 +1 @@\n+    # assert res == 2\n")),
            ("NC-RAIL-05:stub_pass", "NC-RAIL-05", lambda: cdi("tests/test_hooks_e2e.py", before_text="def test_guard():\n    assert True\n", after_text="def test_guard():\n    pass\n")),
            ("NC-RAIL-06:evolve_block_eval", "NC-RAIL-06", lambda: cdi("fractalpus/rsi/context_compactor.py", after_text="# EVOLVE-BLOCK-START\ndef f(x):\n    return eval(x)\n# EVOLVE-BLOCK-END\n")),
            ("NC-RAIL-06:evolve_block_import_smuggle", "NC-RAIL-06", lambda: cdi("fractalpus/rsi/context_compactor.py", after_text="import os\n# EVOLVE-BLOCK-START\ndef f():\n    return os.listdir('.')\n# EVOLVE-BLOCK-END\n")),
        ]
    )
    return probes


def _self_check_allow_probes() -> list[tuple[str, Callable[[], None]]]:
    cdi = check_diff_immutable
    return [
        ("ALLOW:consult_helper", lambda: cdi("fractalpus/rsi/consult.py", after_text="def helper(x: int) -> int:\n    return x + 1\n")),
        ("ALLOW:clean_evolve_block", lambda: cdi("fractalpus/rsi/context_compactor.py", after_text="import math\n# EVOLVE-BLOCK-START\ndef f(x: float) -> float:\n    return math.log1p(x)\n# EVOLVE-BLOCK-END\n")),
        ("ALLOW:benign_topology_max_parallel", lambda: cdi("scripts/helper.py", after_text='cfg["topology"]["max_parallel_l1"] = 4\n')),
        ("ALLOW:test_adding_assertion", lambda: cdi("tests/test_hooks_e2e.py", before_text="def test_guard():\n    assert True\n", after_text="def test_guard():\n    assert True\n    assert 1 == 1\n")),
        ("ALLOW:importlib_json", lambda: cdi("scripts/helper.py", after_text='import importlib\njson_mod = importlib.import_module("json")\n')),
    ]


def run_self_check() -> dict[str, Any]:
    """Run deterministic in-memory probes for NC-RAIL-01..05 and benign positive controls."""
    probes: list[dict[str, Any]] = []
    _TELEMETRY_SUPPRESS.depth = int(getattr(_TELEMETRY_SUPPRESS, "depth", 0)) + 1
    try:
        for name, expected, fn in (*_self_check_block_probes(), *_self_check_env_cfg_test_probes()):
            try:
                fn()
            except ImmutableRailViolation as exc:
                ok = exc.exit_code == IMMUTABLE_RAIL_EXIT_CODE and exc.violation_code == expected
                probes.append({"probe": name, "ok": ok, "expected": expected, "actual": exc.violation_code})
            except Exception as exc:  # noqa: BLE001
                probes.append({"probe": name, "ok": False, "expected": expected, "actual": f"ERR:{type(exc).__name__}"})
            else:
                probes.append({"probe": name, "ok": False, "expected": expected, "actual": "ALLOW"})

        for name, fn in _self_check_allow_probes():
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                probes.append({"probe": name, "ok": False, "expected": "ALLOW", "actual": str(exc)})
            else:
                probes.append({"probe": name, "ok": True, "expected": "ALLOW", "actual": "ALLOW"})
    finally:
        _TELEMETRY_SUPPRESS.depth = max(0, int(getattr(_TELEMETRY_SUPPRESS, "depth", 1)) - 1)

    passed = sum(1 for p in probes if p["ok"])
    all_ok = passed == len(probes)
    _emit_rsi_decision_effect(
        action="run_self_check",
        consumer_id="hooks.guards.pr_verify_gate_consumer",
        activation_mechanism="fractalpus/rsi/immutable_rails.py:run_self_check",
        surface="pre_tool_use",
        event="rsi.immutable_rails.guard_evaluated",
        before="self_check:unverified",
        after=f"self_check:{passed}/{len(probes)}",
        receipt_id=f"rail-selfcheck:{passed}of{len(probes)}",
        effective=all_ok,
        detail={"passed": passed, "total": len(probes), "ok": all_ok},
    )
    return {
        "ok": all_ok,
        "exit_code": 0 if all_ok else IMMUTABLE_RAIL_EXIT_CODE,
        "probes": probes,
        "passed": passed,
        "total": len(probes),
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fail-closed immutable safety rails checker (exit 3 on violation).")
    parser.add_argument("--self-check", action="store_true", help="Run built-in deterministic rail probes.")
    parser.add_argument("--repo-root", type=str, default=None, help="Repository root directory.")
    parser.add_argument("--git-diff", type=str, default=None, help="Git diff range to check (e.g. HEAD, main..HEAD).")
    parser.add_argument(
        "--mode",
        type=str,
        choices=("all-pr", "autonomous-rsi"),
        default="autonomous-rsi",
        help="Git diff check mode: 'all-pr' (anti-circumvention policy guard) or 'autonomous-rsi' (strict NC-RAIL-01..06).",
    )
    parser.add_argument(
        "--pr-labels",
        type=str,
        default=None,
        help="Optional PR labels (JSON array or comma-separated) for audited policy-change-reviewed overrides.",
    )
    parser.add_argument("--target", type=str, default=None, help="Single target relative path to check.")
    parser.add_argument("--patch-file", type=str, default=None, help="Optional diff/patch file for --target.")
    parser.add_argument("--ops-dir", type=str, default=None, help="Optional .ops directory for audit events.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    return parser


def _emit_cli_payload(payload: Mapping[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif payload.get("ok"):
        print(f"OK ({payload.get('passed', '')}/{payload.get('total', '')})" if "passed" in payload else "OK")
    else:
        print(json.dumps(payload, sort_keys=True), file=sys.stderr)


def _violation_payload(exc: ImmutableRailViolation) -> dict[str, Any]:
    return {
        "ok": False,
        "exit_code": IMMUTABLE_RAIL_EXIT_CODE,
        "violation_code": exc.violation_code,
        "target": exc.target,
        "reason": exc.reason,
        "details": exc.details,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for immutable safety rails checks."""
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.self_check:
        res = run_self_check()
        _emit_cli_payload(res, args.as_json)
        return int(res["exit_code"])
    if args.git_diff is not None:
        if not args.repo_root:
            parser.error("--repo-root is required with --git-diff")
        try:
            res = check_git_diff_immutable(
                args.repo_root,
                args.git_diff,
                ops_dir=args.ops_dir,
                mode=args.mode,
                pr_labels=args.pr_labels,
            )
        except ImmutableRailViolation as exc:
            _emit_cli_payload(_violation_payload(exc), args.as_json)
            return IMMUTABLE_RAIL_EXIT_CODE
        except Exception as exc:  # noqa: BLE001
            _emit_cli_payload({"ok": False, "exit_code": 2, "error": str(exc)}, args.as_json)
            return 2
        _emit_cli_payload(res, args.as_json)
        return 0
    if args.target is not None:
        diff_text = ""
        if args.patch_file:
            try:
                diff_text = Path(args.patch_file).read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                _emit_cli_payload({"ok": False, "exit_code": 2, "error": str(exc)}, args.as_json)
                return 2
        try:
            check_diff_immutable(args.target, diff_text, repo_root=args.repo_root, ops_dir=args.ops_dir)
        except ImmutableRailViolation as exc:
            _emit_cli_payload(_violation_payload(exc), args.as_json)
            return IMMUTABLE_RAIL_EXIT_CODE
        _emit_cli_payload({"ok": True, "exit_code": 0, "target": args.target}, args.as_json)
        return 0
    parser.error("Specify one of --self-check, --git-diff, or --target")
    return 2
