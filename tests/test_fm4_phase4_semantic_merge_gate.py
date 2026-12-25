"""Real behavioral & E2E tests for Awakening FM-4 (#2155):
Fail-Closed Phase-4 Semantic Verification Gate, Semistructured AST Merge Driver,
and Exorcism ts_03 Zero-Cap Fetch Fix.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import threading
import time
from typing import Any

import pytest

from fractalpus import train_autopilot
from fractalpus.autopilot.phase4_semantic_gate import (
    AST_MERGE_DRIVERS,
    normalize_ast_merge_driver,
    run_phase4_semantic_gate,
    run_semistructured_ast_merge,
    verify_ast_merge,
)
from fractalpus.train_autopilot import (
    AutopilotEngine,
    CommandResult,
    build_speculative_stack,
    build_stream_parser,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@fractalpus.invalid")
    _git(repo, "config", "user.name", "Fractalpus Test")


# ---------------------------------------------------------------------------
# 1. Disjoint sibling-function merges (Python, TypeScript, Rust, Go)
# ---------------------------------------------------------------------------


def test_disjoint_python_sibling_functions_merge_and_pass_phase4(tmp_path: Path) -> None:
    base_py = (
        "import math\n\n\n"
        "def existing(x: int) -> int:\n"
        "    return int(math.fabs(x))\n"
    )
    ours_py = (
        "import math\n"
        "import os\n\n\n"
        "def existing(x: int) -> int:\n"
        "    return int(math.fabs(x))\n\n\n"
        "def func_a(name: str) -> str:\n"
        "    return os.path.basename(name)\n"
    )
    theirs_py = (
        "import math\n"
        "import json\n\n\n"
        "def existing(x: int) -> int:\n"
        "    return int(math.fabs(x))\n\n\n"
        "def func_b(val: int) -> str:\n"
        "    return json.dumps({'v': val})\n"
    )
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "mod.py").write_text(ours_py, encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_mod.py").write_text(
        "from pkg.mod import existing, func_a, func_b\n\n"
        "def test_both_siblings():\n"
        "    assert existing(-3) == 3\n"
        "    assert func_a('a/b.txt') == 'b.txt'\n"
        "    assert func_b(7) == '{\"v\": 7}'\n",
        encoding="utf-8",
    )

    res = run_semistructured_ast_merge(
        tmp_path,
        {"pkg/mod.py": (base_py, ours_py, theirs_py)},
        driver="auto",
        run_lint_type=False,
        run_cone_tests=True,
        include_always_on_invariants=False,
    )
    assert res.ok is True
    assert res.verdict == "MERGED_VERIFIED"
    assert res.phase4_result is not None
    assert res.phase4_result.passed is True
    assert "tests/test_mod.py" in res.phase4_result.selected_tests
    merged_text = (tmp_path / "pkg" / "mod.py").read_text(encoding="utf-8")
    assert "def func_a(" in merged_text
    assert "def func_b(" in merged_text


def test_disjoint_typescript_rust_go_sibling_merges(tmp_path: Path) -> None:
    # TypeScript
    base_ts = "export function baseFn(x: number): number {\n  return x + 1;\n}\n"
    ours_ts = base_ts + "\nexport function alpha(a: string): string {\n  return a.trim();\n}\n"
    theirs_ts = base_ts + "\nexport function beta(b: number): number {\n  return b * 2;\n}\n"
    (tmp_path / "lib.ts").write_text(ours_ts, encoding="utf-8")

    ts_res = run_semistructured_ast_merge(
        tmp_path,
        {"lib.ts": (base_ts, ours_ts, theirs_ts)},
        driver="auto",
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert ts_res.ok is True
    assert ts_res.verdict == "MERGED_VERIFIED"
    merged_ts = (tmp_path / "lib.ts").read_text(encoding="utf-8")
    assert "export function alpha(" in merged_ts
    assert "export function beta(" in merged_ts

    # Rust
    base_rs = "pub fn base_fn(x: i32) -> i32 {\n    x + 1\n}\n"
    ours_rs = base_rs + "\npub fn rs_alpha(a: i32) -> i32 {\n    a * 2\n}\n"
    theirs_rs = base_rs + "\npub fn rs_beta(b: i32) -> i32 {\n    b * 3\n}\n"
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "lib.rs").write_text(ours_rs, encoding="utf-8")

    rs_res = run_semistructured_ast_merge(
        tmp_path,
        {"src/lib.rs": (base_rs, ours_rs, theirs_rs)},
        driver="auto",
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert rs_res.ok is True
    merged_rs = (tmp_path / "src" / "lib.rs").read_text(encoding="utf-8")
    assert "pub fn rs_alpha(" in merged_rs
    assert "pub fn rs_beta(" in merged_rs

    # Go
    base_go = "package demo\n\nfunc BaseFn(x int) int {\n\treturn x + 1\n}\n"
    ours_go = base_go + "\nfunc GoAlpha(a int) int {\n\treturn a * 2\n}\n"
    theirs_go = base_go + "\nfunc GoBeta(b int) int {\n\treturn b * 3\n}\n"
    (tmp_path / "demo.go").write_text(ours_go, encoding="utf-8")

    go_res = run_semistructured_ast_merge(
        tmp_path,
        {"demo.go": (base_go, ours_go, theirs_go)},
        driver="auto",
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert go_res.ok is True
    merged_go = (tmp_path / "demo.go").read_text(encoding="utf-8")
    assert "func GoAlpha(" in merged_go
    assert "func GoBeta(" in merged_go


def test_overlapping_same_symbol_edit_fails_closed(tmp_path: Path) -> None:
    base = "def shared(x: int) -> int:\n    return x\n"
    ours = "def shared(x: int) -> int:\n    return x + 1\n"
    theirs = "def shared(x: int) -> int:\n    return x + 2\n"
    (tmp_path / "mod.py").write_text(ours, encoding="utf-8")

    res = run_semistructured_ast_merge(
        tmp_path,
        {"mod.py": (base, ours, theirs)},
        driver="auto",
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert res.ok is False
    assert res.verdict == "REJECT_MERGE_CONFLICT"
    assert "mod.py" in res.conflict_files
    assert res.repair_packet is not None


# ---------------------------------------------------------------------------
# 2. Synthetic semantic-conflict fixtures (100% caught & fail-closed)
# ---------------------------------------------------------------------------


def test_phase4_catches_python_renamed_kwarg_same_file_and_cross_file(tmp_path: Path) -> None:
    # Same-file renamed param + stale caller
    (tmp_path / "net.py").write_text(
        "def fetch_data(url: str, timeout_seconds: int = 10) -> str:\n"
        "    return f'{url}:{timeout_seconds}'\n\n"
        "def local_caller() -> str:\n"
        "    return fetch_data('https://example.invalid', timeout=5)\n",
        encoding="utf-8",
    )
    res_same = run_phase4_semantic_gate(
        tmp_path,
        ["net.py"],
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert res_same.passed is False
    assert res_same.verdict == "REJECT_ROUTE_TO_REPAIR"
    assert any(v.stage == "signature_contract" and v.symbol == "fetch_data" for v in res_same.violations)
    assert res_same.repair_packet is not None

    # Cross-file in Cone_1(delta): net.py is clean, consumer.py has stale kwarg
    (tmp_path / "net.py").write_text(
        "def fetch_data(url: str, timeout_seconds: int = 10) -> str:\n"
        "    return f'{url}:{timeout_seconds}'\n",
        encoding="utf-8",
    )
    (tmp_path / "consumer.py").write_text(
        "from net import fetch_data\n\n"
        "def run() -> str:\n"
        "    return fetch_data('https://example.invalid', timeout=5)\n",
        encoding="utf-8",
    )
    res_cross = verify_ast_merge(
        tmp_path,
        ["net.py"],
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert res_cross.passed is False
    assert res_cross.verdict == "REJECT_ROUTE_TO_REPAIR"
    assert "consumer.py" in res_cross.cone_files
    assert any(
        v.stage == "signature_contract" and v.file_path == "consumer.py"
        for v in res_cross.violations
    )


def test_phase4_catches_python_broken_cross_file_import(tmp_path: Path) -> None:
    (tmp_path / "core.py").write_text(
        "def compute_rank(items: list[int]) -> int:\n    return sum(items)\n",
        encoding="utf-8",
    )
    (tmp_path / "consumer.py").write_text(
        "from core import compute_score\n\n"
        "def run() -> int:\n    return compute_score([1, 2])\n",
        encoding="utf-8",
    )
    res = run_phase4_semantic_gate(
        tmp_path,
        ["core.py"],
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert res.passed is False
    assert res.verdict == "REJECT_ROUTE_TO_REPAIR"
    assert any(
        v.stage == "cross_file_imports" and v.symbol == "compute_score"
        for v in res.violations
    )


def test_phase4_catches_typescript_export_and_option_key_drift(tmp_path: Path) -> None:
    # 1. Broken named export import
    (tmp_path / "api.ts").write_text(
        "export function fetchItem({ itemId }: { itemId: string }): string {\n"
        "  return itemId;\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "caller_bad_import.ts").write_text(
        "import { fetchLegacy } from './api';\n"
        "export function go(): string { return fetchLegacy('x'); }\n",
        encoding="utf-8",
    )
    res_imp = run_phase4_semantic_gate(
        tmp_path,
        ["api.ts"],
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert res_imp.passed is False
    assert any(v.stage == "cross_file_imports" and v.symbol == "fetchLegacy" for v in res_imp.violations)

    # 2. Renamed destructured object option key
    (tmp_path / "caller_bad_import.ts").unlink()
    (tmp_path / "caller_bad_key.ts").write_text(
        "import { fetchItem } from './api';\n"
        "export function go(): string { return fetchItem({ oldKey: '123' }); }\n",
        encoding="utf-8",
    )
    res_key = run_phase4_semantic_gate(
        tmp_path,
        ["api.ts"],
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert res_key.passed is False
    assert any(v.stage == "signature_contract" and v.symbol == "fetchItem" for v in res_key.violations)


def test_phase4_catches_rust_and_go_semantic_conflicts(tmp_path: Path) -> None:
    # Rust arity mismatch
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "math.rs").write_text(
        "pub fn add(a: i32, b: i32, c: i32) -> i32 {\n"
        "    a + b + c\n"
        "}\n"
        "pub fn caller() -> i32 {\n"
        "    add(1, 2)\n"
        "}\n",
        encoding="utf-8",
    )
    rs_res = run_phase4_semantic_gate(
        tmp_path,
        ["src/math.rs"],
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert rs_res.passed is False
    assert any(v.stage == "signature_contract" and v.symbol == "add" for v in rs_res.violations)

    # Go duplicate function in same package
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.go").write_text(
        "package pkg\n\nfunc Compute(x int) int {\n\treturn x\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "pkg" / "b.go").write_text(
        "package pkg\n\nfunc Compute(x int) int {\n\treturn x + 1\n}\n",
        encoding="utf-8",
    )
    go_res = run_phase4_semantic_gate(
        tmp_path,
        ["pkg/a.go"],
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert go_res.passed is False
    assert any(v.stage == "symbol_binding" and v.symbol == "Compute" for v in go_res.violations)


def test_phase4_catches_silent_semantic_clobbering(tmp_path: Path) -> None:
    base = "def base_fn() -> int:\n    return 1\n"
    ours = base + "\ndef ours_fn() -> int:\n    return 2\n"
    theirs = base + "\ndef theirs_fn() -> int:\n    return 3\n"
    # Clobbered merged output silently drops ours_fn!
    (tmp_path / "mod.py").write_text(theirs, encoding="utf-8")

    res = run_phase4_semantic_gate(
        tmp_path,
        ["mod.py"],
        base_snapshots={"mod.py": base},
        ours_snapshots={"mod.py": ours},
        theirs_snapshots={"mod.py": theirs},
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert res.passed is False
    assert res.verdict == "REJECT_ROUTE_TO_REPAIR"
    assert any(v.stage == "semantic_clobber" and v.symbol == "fn:ours_fn" for v in res.violations)


def test_phase4_fails_closed_on_cone_test_failure(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text(
        "def double(x: int) -> int:\n    return x * 3  # subtle semantic bug\n",
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from calc import double\n\n"
        "def test_double():\n"
        "    assert double(4) == 8\n",
        encoding="utf-8",
    )
    res = run_phase4_semantic_gate(
        tmp_path,
        ["calc.py"],
        run_lint_type=False,
        run_cone_tests=True,
        include_always_on_invariants=False,
    )
    assert res.passed is False
    assert res.verdict == "REJECT_ROUTE_TO_REPAIR"
    assert any(v.stage == "cone_tests" for v in res.violations)
    assert "tests/test_calc.py" in res.selected_tests


def test_explicit_unavailable_driver_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda _name: None)
    (tmp_path / "m.py").write_text("def a(): return 1\n", encoding="utf-8")

    for drv in ("mergiraf", "weave"):
        res = run_semistructured_ast_merge(
            tmp_path,
            {"m.py": ("def a(): return 1\n", "def a(): return 1\n", "def a(): return 1\n")},
            driver=drv,
            run_lint_type=False,
            run_cone_tests=False,
        )
        assert res.ok is False
        assert res.verdict == "REJECT_DRIVER_UNAVAILABLE"


# ---------------------------------------------------------------------------
# 3. Real E2E build_speculative_stack(..., ast_merge_driver="auto")
# ---------------------------------------------------------------------------


def test_build_speculative_stack_e2e_disjoint_merge_and_semantic_rejection(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)

    (repo / "service.py").write_text(
        "def fetch_data(url: str, timeout: int = 10) -> str:\n"
        "    return f'{url}:{timeout}'\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")

    # Case A: Two branches add disjoint sibling functions to the SAME file (git textual conflict)
    _git(repo, "checkout", "-b", "feat/sib-a", "main")
    (repo / "service.py").write_text(
        "def fetch_data(url: str, timeout: int = 10) -> str:\n"
        "    return f'{url}:{timeout}'\n\n\n"
        "def sibling_a() -> str:\n"
        "    return 'A'\n",
        encoding="utf-8",
    )
    _git(repo, "commit", "-am", "add sibling_a")

    _git(repo, "checkout", "-b", "feat/sib-b", "main")
    (repo / "service.py").write_text(
        "def fetch_data(url: str, timeout: int = 10) -> str:\n"
        "    return f'{url}:{timeout}'\n\n\n"
        "def sibling_b() -> str:\n"
        "    return 'B'\n",
        encoding="utf-8",
    )
    _git(repo, "commit", "-am", "add sibling_b")
    _git(repo, "checkout", "main")

    ok_res = build_speculative_stack(
        "main",
        ["feat/sib-a", "feat/sib-b"],
        target_ref="refs/heads/speculative/siblings",
        repo_dir=repo,
        ast_merge_driver="auto",
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert ok_res["ok"] is True, ok_res
    assert ok_res["verdict"] == "MERGED_VERIFIED"
    merged_blob = _git(repo, "show", "refs/heads/speculative/siblings:service.py")
    assert "def sibling_a(" in merged_blob
    assert "def sibling_b(" in merged_blob

    # Case B: Branch 1 renames param timeout -> timeout_seconds; Branch 2 adds caller with timeout=5
    _git(repo, "checkout", "-b", "feat/rename-param", "main")
    (repo / "service.py").write_text(
        "def fetch_data(url: str, timeout_seconds: int = 10) -> str:\n"
        "    return f'{url}:{timeout_seconds}'\n",
        encoding="utf-8",
    )
    _git(repo, "commit", "-am", "rename timeout param")

    _git(repo, "checkout", "-b", "feat/stale-caller", "main")
    (repo / "client.py").write_text(
        "from service import fetch_data\n\n"
        "def invoke() -> str:\n"
        "    return fetch_data('https://example.invalid', timeout=5)\n",
        encoding="utf-8",
    )
    _git(repo, "add", "client.py")
    _git(repo, "commit", "-am", "add caller using old timeout kwarg")
    _git(repo, "checkout", "main")

    fail_res = build_speculative_stack(
        "main",
        ["feat/rename-param", "feat/stale-caller"],
        target_ref="refs/heads/speculative/should-not-exist",
        repo_dir=repo,
        ast_merge_driver="auto",
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert fail_res["ok"] is False
    assert fail_res["verdict"] == "REJECT_ROUTE_TO_REPAIR"
    assert fail_res["repair_packet"] is not None
    # Verify target_ref was NOT created (fail-closed!)
    ref_check = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "refs/heads/speculative/should-not-exist"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    assert ref_check.returncode != 0
    # Verify temp worktree was cleanly removed
    wt_list = _git(repo, "worktree", "list")
    assert "fractalpus_spec_" not in wt_list


# ---------------------------------------------------------------------------
# 4. CLI --ast-merge-driver wiring
# ---------------------------------------------------------------------------


def test_cli_ast_merge_driver_options() -> None:
    assert AST_MERGE_DRIVERS == ("auto", "mergiraf", "weave", "off")
    for drv in AST_MERGE_DRIVERS:
        assert normalize_ast_merge_driver(drv) == drv
        args = build_stream_parser().parse_args(["--ast-merge-driver", drv])
        assert args.ast_merge_driver == drv

    with pytest.raises(ValueError):
        normalize_ast_merge_driver("bogus-driver")

    with pytest.raises(SystemExit):
        build_stream_parser().parse_args(["--ast-merge-driver", "bogus-driver"])


# ---------------------------------------------------------------------------
# 5. Exorcism ts_03 Zero-Cap Verification + AutopilotEngine Phase-4 Wiring
# ---------------------------------------------------------------------------


def test_exorcism_ts03_no_static_parallel_fetch_worker_cap() -> None:
    assert not hasattr(train_autopilot, "DEFAULT_PARALLEL_FETCH_WORKERS")


def test_batched_graphql_fetches_many_prs_in_single_api_call() -> None:
    pr_nums = list(range(101, 116))  # 15 PRs (> 12)
    calls: list[list[str]] = []

    def fake_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
        calls.append(cmd)
        assert cmd[:3] == ["gh", "api", "graphql"]
        repo_nodes: dict[str, Any] = {}
        for n in pr_nums:
            repo_nodes[f"pr_{n}"] = {
                "number": n,
                "headRefOid": f"{n:040x}",
                "headRefName": f"feat/pr-{n}",
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "body": "",
                "state": "OPEN",
                "files": {"nodes": [{"path": f"mod_{n}.py"}]},
                "commits": {
                    "nodes": [
                        {
                            "commit": {
                                "statusCheckRollup": {
                                    "contexts": {
                                        "nodes": [
                                            {
                                                "__typename": "CheckRun",
                                                "name": "ci",
                                                "status": "COMPLETED",
                                                "conclusion": "SUCCESS",
                                            }
                                        ]
                                    }
                                }
                            }
                        }
                    ]
                },
            }
        return CommandResult(0, json.dumps({"data": {"repository": repo_nodes}}), "")

    engine = AutopilotEngine(
        repo="org/repo",
        pr_numbers=pr_nums,
        gh_runner=fake_gh,
    )
    fetched = engine.fetch_candidate_prs()
    assert len(calls) == 1
    assert [p["number"] for p in fetched] == pr_nums
    assert all(p["files"] == [{"path": f"mod_{p['number']}.py"}] for p in fetched)


def test_adaptive_fallback_handles_over_12_prs_without_8_worker_cap_and_backs_off() -> None:
    pr_nums = list(range(201, 215))  # 14 PRs (> 12)
    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    rate_limit_triggered = False
    sleep_calls: list[float] = []

    def fake_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
        nonlocal in_flight, max_in_flight, rate_limit_triggered
        assert cmd[:3] == ["gh", "pr", "view"]
        num = int(cmd[3])
        with lock:
            in_flight += 1
            if in_flight > max_in_flight:
                max_in_flight = in_flight
        time.sleep(0.05)
        try:
            # Trigger a single transient HTTP 429 on PR 205 to verify backoff
            with lock:
                if num == 205 and not rate_limit_triggered:
                    rate_limit_triggered = True
                    return CommandResult(1, "", "HTTP 429 Too Many Requests")
            payload = {
                "number": num,
                "headRefOid": f"{num:040x}",
                "headRefName": f"feat/p-{num}",
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
                "files": [{"path": f"f_{num}.py"}],
                "body": "",
                "state": "OPEN",
            }
            return CommandResult(0, json.dumps(payload), "")
        finally:
            with lock:
                in_flight -= 1

    # repo=None exercises the adaptive dynamic concurrency fallback directly
    engine = AutopilotEngine(
        repo=None,
        pr_numbers=pr_nums,
        gh_runner=fake_gh,
        sleep_fn=lambda d: sleep_calls.append(d),
        jitter_fn=lambda _b: 0.0,
    )
    fetched = engine.fetch_candidate_prs()
    assert [p["number"] for p in fetched] == pr_nums
    assert max_in_flight > 8, f"Expected >8 concurrent workers (no 8-worker cap), got {max_in_flight}"
    assert len(sleep_calls) == 1  # Backed off cleanly on transient 429


def test_autopilot_engine_blocks_merge_on_phase4_rejection(tmp_path: Path) -> None:
    # Create a broken Python file in tmp_path so real Phase-4 gate rejects it!
    (tmp_path / "broken.py").write_text(
        "def target(a: int, renamed_b: int = 1) -> int:\n"
        "    return a + renamed_b\n\n"
        "def call_it() -> int:\n"
        "    return target(1, old_b=2)\n",
        encoding="utf-8",
    )
    merge_calls: list[list[str]] = []

    def fake_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
        if cmd[:3] == ["gh", "pr", "list"]:
            return CommandResult(
                0,
                json.dumps(
                    [
                        {
                            "number": 501,
                            "headRefOid": "501deadbeef",
                            "headRefName": "feat/broken",
                            "isDraft": False,
                            "mergeable": "MERGEABLE",
                            "mergeStateStatus": "CLEAN",
                            "statusCheckRollup": [
                                {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}
                            ],
                            "files": [{"path": "broken.py"}],
                            "body": "",
                            "state": "OPEN",
                        }
                    ]
                ),
                "",
            )
        if cmd[:3] == ["gh", "pr", "merge"]:
            merge_calls.append(cmd)
            return CommandResult(0, "merged", "")
        return CommandResult(1, "", f"unexpected: {cmd}")

    engine = AutopilotEngine(
        dry_run=False,
        ast_merge_driver="auto",
        repo_dir=tmp_path,
        gh_runner=fake_gh,
    )
    events = engine.run(once=True)
    assert len(merge_calls) == 0  # Fail-closed: NEVER merged!
    event_names = [e["event"] for e in events]
    assert "PR_PHASE4_SEMANTIC_GATE_FAILED" in event_names
    assert "PR_ROUTED_TO_REPAIR" in event_names
    fail_ev = next(e for e in events if e["event"] == "PR_PHASE4_SEMANTIC_GATE_FAILED")
    assert fail_ev["repair_packet"] is not None
