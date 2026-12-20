"""Cross-OS tests for scripts/merge_train.py (Epic #118 / Issue #119)."""
from __future__ import annotations

import ast
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import merge_train  # noqa: E402

_SCRIPT = _SCRIPTS_DIR / "merge_train.py"


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@example.com")

    (repo / "lib").mkdir()
    (repo / "lib" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "lib" / "math_api.py").write_text(
        '"""Core math API."""\n'
        "def add(a: int, b: int = 0) -> int:\n"
        "    return a + b\n\n"
        "def multiply(a: int, b: int) -> int:\n"
        "    return a * b\n\n"
        "class Calculator:\n"
        "    def __init__(self, scale: int = 1) -> None:\n"
        "        self.scale = scale\n\n"
        "    def compute(self, x: int) -> int:\n"
        "        return x * self.scale\n",
        encoding="utf-8",
    )
    (repo / "lib" / "consumer.py").write_text(
        "from lib.math_api import add, multiply, Calculator\n\n"
        "def run_calc(x: int) -> int:\n"
        "    return Calculator(2).compute(add(x, multiply(x, 3)))\n",
        encoding="utf-8",
    )
    (repo / "lib" / "cli_tool.py").write_text(
        "import argparse\n\n"
        "def build_parser() -> argparse.ArgumentParser:\n"
        "    p = argparse.ArgumentParser()\n"
        "    sub = p.add_subparsers(dest='cmd')\n"
        "    r = sub.add_parser('run')\n"
        "    r.add_argument('--verbose', action='store_true')\n"
        "    sub.add_parser('status')\n"
        "    p.add_argument('--json', action='store_true')\n"
        "    return p\n",
        encoding="utf-8",
    )
    (repo / "shared.txt").write_text("line1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _make_branch(repo: Path, name: str, files: dict[str, str | None], base: str = "main") -> str:
    _git(repo, "checkout", "-B", name, base)
    for rel, content in files.items():
        path = repo / rel
        if content is None:
            if path.exists():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", f"commit on {name}")
    _git(repo, "checkout", base)
    return name


def _assert_zero_leaks(repo: Path) -> None:
    wt_proc = _git(repo, "worktree", "list", "--porcelain")
    wt_lines = [ln for ln in wt_proc.stdout.splitlines() if ln.startswith("worktree ")]
    assert len(wt_lines) == 1, f"Leaked worktrees detected: {wt_lines}"

    ref_proc = _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads/_train/")
    leaked_refs = [ln for ln in ref_proc.stdout.splitlines() if ln.strip()]
    assert leaked_refs == [], f"Leaked _train/* refs detected: {leaked_refs}"


def _run_cli(
    repo: Path,
    wt_root: Path,
    branches: list[str],
    *,
    base: str = "main",
    test_cmd: str = "",
    dry_run: bool = False,
    risk_gate: bool = False,
    astra_cmd: str = "",
    astra_policy: str = "off",
    receipt_out: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    cmd = [
        sys.executable,
        "-B",
        str(_SCRIPT),
        "run",
        "--branches",
        *branches,
        "--base",
        base,
        "--repo-root",
        str(repo),
        "--worktree-root",
        str(wt_root),
        "--json",
    ]
    if test_cmd:
        cmd.extend(["--test-cmd", test_cmd])
    if dry_run:
        cmd.append("--dry-run")
    if risk_gate:
        cmd.append("--risk-gate")
    if astra_cmd:
        cmd.extend(["--astra-cmd", astra_cmd])
    if astra_policy:
        cmd.extend(["--astra-policy", astra_policy])
    if receipt_out is not None:
        cmd.extend(["--receipt-out", str(receipt_out)])

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    payload = json.loads(proc.stdout)
    return proc, payload


def _py_cmd(code: str) -> str:
    argv = [sys.executable, "-B", "-c", code]
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def test_stdlib_only_imports() -> None:
    tree = ast.parse(_SCRIPT.read_text(encoding="utf-8"))
    stdlib = set(sys.stdlib_module_names)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                assert top in stdlib, f"Non-stdlib import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            top = node.module.split(".", 1)[0]
            assert top in stdlib, f"Non-stdlib import: {node.module}"


def test_clean_multi_branch_batch_passes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"
    receipt_path = tmp_path / "out" / "receipt.json"

    b1 = _make_branch(repo, "feat-1", {"lib/extra1.py": "VALUE = 1\n"})
    b2 = _make_branch(repo, "feat-2", {"lib/extra2.py": "VALUE = 2\n"})
    # Backwards-compatible signature evolution: add optional param at end.
    b3 = _make_branch(
        repo,
        "feat-3",
        {
            "lib/math_api.py": (
                '"""Core math API."""\n'
                "def add(a: int, b: int = 0, clamp: bool = False) -> int:\n"
                "    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n"
                "    return a * b\n\n"
                "class Calculator:\n"
                "    def __init__(self, scale: int = 1) -> None:\n"
                "        self.scale = scale\n\n"
                "    def compute(self, x: int) -> int:\n"
                "        return x * self.scale\n"
            ),
        },
    )

    test_cmd = _py_cmd(
        "import lib.extra1, lib.extra2, lib.consumer; "
        "assert lib.extra1.VALUE + lib.extra2.VALUE == 3; "
        "assert lib.consumer.run_calc(2) == 16"
    )
    proc, receipt = _run_cli(repo, wt_root, [b1, b2, b3], test_cmd=test_cmd, receipt_out=receipt_path)

    assert proc.returncode == 0, proc.stderr
    assert receipt["status"] == "pass"
    assert receipt["failure_stage"] is None
    assert receipt["clean_branches"] == [b1, b2, b3]
    assert receipt["culprit_branches"] == []
    assert receipt["ast_findings"] == []
    assert receipt["risk_score"] == 0
    assert receipt["high_risk_files"] == []
    assert receipt["test_returncode"] == 0
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0
    assert receipt["timestamp_utc"].endswith("Z")
    assert receipt_path.is_file()
    assert json.loads(receipt_path.read_text(encoding="utf-8")) == receipt
    _assert_zero_leaks(repo)


def test_four_branch_ast_symbol_removal_bisect(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"

    b1 = _make_branch(repo, "b1-clean", {"m1.py": "X = 1\n"})
    b2 = _make_branch(
        repo,
        "b2-ast-break",
        {
            "lib/math_api.py": (
                "def add(a: int, b: int = 0) -> int:\n"
                "    return a + b\n\n"
                "class Calculator:\n"
                "    def __init__(self, scale: int = 1) -> None:\n"
                "        self.scale = scale\n\n"
                "    def compute(self, x: int) -> int:\n"
                "        return x * self.scale\n"
            ),
        },
    )
    b3 = _make_branch(repo, "b3-clean", {"m3.py": "X = 3\n"})
    b4 = _make_branch(repo, "b4-clean", {"m4.py": "X = 4\n"})

    proc, receipt = _run_cli(repo, wt_root, [b1, b2, b3, b4], test_cmd=_py_cmd("pass"))

    assert proc.returncode == 1
    assert receipt["status"] == "fail"
    assert receipt["failure_stage"] == "ast_drift"
    assert receipt["culprit_branches"] == [b2]
    assert receipt["clean_branches"] == [b1, b3, b4]
    assert any(
        f["symbol"] == "multiply" and f["kind"] == "removed_symbol"
        for f in receipt["ast_findings"]
    )
    assert receipt["bisect_steps"] > 0
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0
    _assert_zero_leaks(repo)


def test_ast_signature_and_cli_drift_detection(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"

    # Branch changes parameter name/default on multiply and removes --verbose / status parser.
    b_sig = _make_branch(
        repo,
        "b-sig-drift",
        {
            "lib/math_api.py": (
                "def add(a: int, b: int = 0) -> int:\n"
                "    return a + b\n\n"
                "def multiply(lhs: int, rhs: int, extra: int) -> int:\n"
                "    return lhs * rhs + extra\n\n"
                "class Calculator:\n"
                "    def __init__(self, scale: int = 10) -> None:\n"
                "        self.scale = scale\n\n"
                "    def compute(self, x: int) -> int:\n"
                "        return x * self.scale\n"
            ),
            "lib/cli_tool.py": (
                "import argparse\n\n"
                "def build_parser() -> argparse.ArgumentParser:\n"
                "    p = argparse.ArgumentParser()\n"
                "    sub = p.add_subparsers(dest='cmd')\n"
                "    sub.add_parser('run')\n"
                "    p.add_argument('--json', action='store_true')\n"
                "    return p\n"
            ),
        },
    )

    proc, receipt = _run_cli(repo, wt_root, [b_sig])

    assert proc.returncode == 1
    assert receipt["failure_stage"] == "ast_drift"
    kinds_symbols = {(f["kind"], f["symbol"]) for f in receipt["ast_findings"]}
    assert ("signature_changed", "multiply") in kinds_symbols
    assert ("signature_changed", "Calculator.__init__") in kinds_symbols
    assert ("removed_cli_subcommand", "status") in kinds_symbols
    assert ("removed_cli_flag", "--verbose") in kinds_symbols
    _assert_zero_leaks(repo)


def test_cross_branch_ast_interaction_bisect(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"

    # Add an unreferenced helper on main first.
    _git(repo, "checkout", "main")
    (repo / "lib" / "helpers.py").write_text("def unused_helper(x: int) -> int:\n    return x\n", encoding="utf-8")
    _git(repo, "add", "lib/helpers.py")
    _git(repo, "commit", "-m", "add unused_helper")

    # b1 removes unused_helper (valid alone!), b4 starts importing unused_helper (valid alone!).
    b1 = _make_branch(repo, "b1-remover", {"lib/helpers.py": "# helper removed\n"})
    b2 = _make_branch(repo, "b2-clean", {"ok2.py": "OK = 2\n"})
    b3 = _make_branch(repo, "b3-clean", {"ok3.py": "OK = 3\n"})
    b4 = _make_branch(repo, "b4-caller", {"caller.py": "from lib.helpers import unused_helper\n"})

    proc, receipt = _run_cli(repo, wt_root, [b1, b2, b3, b4])

    assert proc.returncode == 1
    assert receipt["failure_stage"] == "ast_drift"
    assert receipt["culprit_branches"] == [b1, b4]
    assert receipt["clean_branches"] == [b2, b3]
    _assert_zero_leaks(repo)


def test_four_branch_test_failure_bisect(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"

    b1 = _make_branch(repo, "t1-clean", {"f1.py": "VAL = 1\n"})
    b2 = _make_branch(repo, "t2-clean", {"f2.py": "VAL = 2\n"})
    b3 = _make_branch(repo, "t3-bad-test", {"bad_flag.txt": "boom\n"})
    b4 = _make_branch(repo, "t4-clean", {"f4.py": "VAL = 4\n"})

    test_cmd = _py_cmd(
        "import pathlib, sys; "
        "sys.exit(1 if pathlib.Path('bad_flag.txt').exists() else 0)"
    )
    proc, receipt = _run_cli(repo, wt_root, [b1, b2, b3, b4], test_cmd=test_cmd)

    assert proc.returncode == 1
    assert receipt["status"] == "fail"
    assert receipt["failure_stage"] == "test"
    assert receipt["test_returncode"] == 1
    assert receipt["culprit_branches"] == [b3]
    assert receipt["clean_branches"] == [b1, b2, b4]
    assert receipt["bisect_steps"] > 0
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0
    _assert_zero_leaks(repo)


def test_dry_run_skips_test_cmd_and_exits_zero(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"
    sentinel = tmp_path / "should_not_exist.txt"

    b1 = _make_branch(repo, "d1", {"d1.py": "A = 1\n"})
    b2 = _make_branch(repo, "d2", {"hooks/my_hook.py": "def run(): pass\n"})

    test_cmd = _py_cmd(f"from pathlib import Path; Path({str(sentinel)!r}).write_text('ran')")
    proc, receipt = _run_cli(
        repo,
        wt_root,
        [b1, b2],
        test_cmd=test_cmd,
        dry_run=True,
        risk_gate=True,
        astra_cmd=_py_cmd("raise SystemExit(9)"),
    )

    assert proc.returncode == 0
    assert receipt["status"] == "dry_run"
    assert not sentinel.exists(), "--dry-run must not execute --test-cmd"
    assert receipt["risk_score"] == 1
    assert receipt["high_risk_files"] == ["hooks/my_hook.py"]
    assert receipt["risk_gate_result"]["triggered"] is False
    assert receipt["risk_gate_result"]["reason"] == "dry_run"
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0
    _assert_zero_leaks(repo)


def test_risk_gate_pass_and_fail_and_bisect(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"

    b_low = _make_branch(repo, "r-low", {"docs/note.md": "hello\n"})
    b_hook = _make_branch(repo, "r-hook", {"hooks/safety_guard.py": "ENABLED = True\n"})
    b_bus = _make_branch(repo, "r-bus", {"scripts/org_bus.py": "VERSION = 2\n"})
    b_other = _make_branch(repo, "r-other", {"utils.py": "def helper(): return 1\n"})

    # 1. Low-risk only: risk gate must not trigger.
    proc_low, rec_low = _run_cli(
        repo,
        wt_root,
        [b_low, b_other],
        risk_gate=True,
        astra_cmd=_py_cmd("raise SystemExit(42)"),
    )
    assert proc_low.returncode == 0
    assert rec_low["risk_score"] == 0
    assert rec_low["high_risk_files"] == []
    assert rec_low["risk_gate_result"]["triggered"] is False
    assert rec_low["risk_gate_result"]["reason"] == "below_threshold"

    # 2. High-risk with passing mock Astra command.
    pass_cmd = _py_cmd(
        "import os; "
        "assert 'hooks/safety_guard.py' in os.environ['MERGE_TRAIN_HIGH_RISK_FILES']; "
        "print('ASTRA_OK: clean')"
    )
    proc_pass, rec_pass = _run_cli(
        repo,
        wt_root,
        [b_low, b_hook],
        risk_gate=True,
        astra_cmd=pass_cmd,
    )
    assert proc_pass.returncode == 0
    assert rec_pass["status"] == "pass"
    assert rec_pass["risk_score"] == 1
    assert rec_pass["high_risk_files"] == ["hooks/safety_guard.py"]
    assert rec_pass["risk_gate_result"]["triggered"] is True
    assert rec_pass["risk_gate_result"]["returncode"] == 0
    assert "ASTRA_OK" in rec_pass["risk_gate_result"]["stdout_tail"]
    assert "hooks/safety_guard.py" in proc_pass.stderr

    # 3. High-risk with failing mock Astra command only on org_bus.py -> bisect isolates b_bus!
    fail_cmd = _py_cmd(
        "import os, sys; "
        "files = os.environ.get('MERGE_TRAIN_HIGH_RISK_FILES', ''); "
        "print('BLOCKED:' + files, file=sys.stderr); "
        "blocked = 'scripts/org_bus.py' in files; "
        "print('verdict: pass' if not blocked else 'verdict: fail'); "
        "sys.exit(1 if blocked else 0)"
    )
    proc_fail, rec_fail = _run_cli(
        repo,
        wt_root,
        [b_low, b_hook, b_bus, b_other],
        risk_gate=True,
        astra_cmd=fail_cmd,
    )
    assert proc_fail.returncode == 1
    assert rec_fail["status"] == "fail"
    assert rec_fail["failure_stage"] == "risk_gate"
    assert rec_fail["risk_score"] == 2
    assert rec_fail["high_risk_files"] == ["hooks/safety_guard.py", "scripts/org_bus.py"]
    assert rec_fail["culprit_branches"] == [b_bus]
    assert rec_fail["clean_branches"] == [b_low, b_hook, b_other]
    assert rec_fail["leaked_worktrees"] == 0
    assert rec_fail["leaked_refs"] == 0
    _assert_zero_leaks(repo)


def test_merge_conflict_isolation_via_bisect(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"

    b1 = _make_branch(repo, "c1-conflict", {"shared.txt": "alpha\n"})
    b2 = _make_branch(repo, "c2-clean", {"clean2.txt": "ok\n"})
    b3 = _make_branch(repo, "c3-conflict", {"shared.txt": "beta\n"})
    b4 = _make_branch(repo, "c4-clean", {"clean4.txt": "ok\n"})

    proc, receipt = _run_cli(repo, wt_root, [b1, b2, b3, b4])

    assert proc.returncode == 1
    assert receipt["status"] == "fail"
    assert receipt["failure_stage"] == "merge_conflict"
    assert receipt["conflict_files"] == ["shared.txt"]
    assert receipt["culprit_branches"] == [b1, b3]
    assert receipt["clean_branches"] == [b2, b4]
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0
    _assert_zero_leaks(repo)


def test_missing_branch_ref_fails_cleanly(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"
    b1 = _make_branch(repo, "exists-1", {"ok.txt": "1\n"})

    proc, receipt = _run_cli(repo, wt_root, [b1, "does-not-exist"])

    assert proc.returncode == 1
    assert receipt["status"] == "fail"
    assert receipt["failure_stage"] == "resolve_refs"
    assert receipt["culprit_branches"] == ["does-not-exist"]
    assert receipt["clean_branches"] == [b1]
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0
    _assert_zero_leaks(repo)


def test_count_leaks_detects_leaked_run_ref(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    run_id = "20261218T000000Z_1234_abc123"
    # Create one ref matching this run and one unrelated run ref.
    _git(repo, "update-ref", f"refs/heads/_train/{run_id}_batch", "HEAD")
    _git(repo, "update-ref", "refs/heads/_train/other_run_batch", "HEAD")
    try:
        leaked_wt, leaked_refs = merge_train._count_leaks(repo, f"_train_{run_id}", f"_train/{run_id}")
        assert leaked_wt == 0
        assert leaked_refs == 1
    finally:
        _git(repo, "update-ref", "-d", f"refs/heads/_train/{run_id}_batch")
        _git(repo, "update-ref", "-d", "refs/heads/_train/other_run_batch")
    _assert_zero_leaks(repo)


def test_norm_rel_preserves_dotdirs_and_no_false_risk() -> None:
    assert merge_train._norm_rel("./.github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert merge_train._norm_rel(".hooks/local.py") == ".hooks/local.py"
    assert merge_train._norm_rel("hooks/real_hook.py") == "hooks/real_hook.py"
    assert merge_train.assess_risk([".hooks/local.py"]) == (0, [])
    assert merge_train.assess_risk(["hooks/real_hook.py"]) == (1, ["hooks/real_hook.py"])


def test_kwonly_migration_and_add_parser_name_kwarg() -> None:
    base_sig = merge_train.extract_module_surface("def f(a, /, *, b=1):\n    pass\n").functions["f"]
    head_default = merge_train.extract_module_surface("def f(a, b=2):\n    pass\n").functions["f"]
    reasons_default = merge_train._compare_signatures(base_sig, head_default)
    assert any("default changed" in r and "b" in r for r in reasons_default), reasons_default

    head_posonly = merge_train.extract_module_surface("def f(a, b=1, /):\n    pass\n").functions["f"]
    reasons_posonly = merge_train._compare_signatures(base_sig, head_posonly)
    assert any("positional-only" in r and "b" in r for r in reasons_posonly), reasons_posonly

    cli_surf = merge_train.extract_module_surface(
        "import argparse\np = argparse.ArgumentParser()\ns = p.add_subparsers()\ns.add_parser(name='audit', aliases=['a'])\n"
    ).cli
    assert "audit" in cli_surf.subcommands
    assert "a" in cli_surf.subcommands


def test_cooccurring_solo_and_interaction_conflict_bisect(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"

    # b1 fails solo via test sentinel; b2 and b3 conflict with each other on shared.txt; b4 is clean.
    b1 = _make_branch(repo, "solo-fail", {"solo_bad.txt": "boom\n"})
    b2 = _make_branch(repo, "pair-a", {"shared.txt": "alpha\n"})
    b3 = _make_branch(repo, "pair-b", {"shared.txt": "beta\n"})
    b4 = _make_branch(repo, "truly-clean", {"ok4.py": "OK = 4\n"})

    test_cmd = _py_cmd(
        "import pathlib, sys; "
        "sys.exit(1 if pathlib.Path('solo_bad.txt').exists() else 0)"
    )
    proc, receipt = _run_cli(repo, wt_root, [b1, b2, b3, b4], test_cmd=test_cmd)

    assert proc.returncode == 1
    assert receipt["culprit_branches"] == [b1, b2, b3]
    assert receipt["clean_branches"] == [b4]
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0
    _assert_zero_leaks(repo)


def test_deleted_module_still_imported_reports_drift(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"

    b_del = _make_branch(repo, "del-math-api", {"lib/math_api.py": None})
    proc, receipt = _run_cli(repo, wt_root, [b_del])

    assert proc.returncode == 1
    assert receipt["failure_stage"] == "ast_drift"
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0
    kinds_symbols = {(f["kind"], f["symbol"]) for f in receipt["ast_findings"]}
    assert ("removed_module", "lib/math_api.py") in kinds_symbols
    assert ("removed_symbol", "add") in kinds_symbols
    assert ("removed_symbol", "multiply") in kinds_symbols
    assert ("removed_symbol", "Calculator") in kinds_symbols
    _assert_zero_leaks(repo)


def test_syntax_error_in_modified_and_added_py_files(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"

    b_bad = _make_branch(
        repo,
        "syntax-break",
        {
            "lib/math_api.py": "def broken(:\n",
            "lib/bad_new.py": "if True print('oops')\n",
        },
    )
    proc, receipt = _run_cli(repo, wt_root, [b_bad])

    assert proc.returncode == 1
    assert receipt["failure_stage"] == "ast_drift"
    syntax_files = {
        f["file"]
        for f in receipt["ast_findings"]
        if f["kind"] == "syntax_error" and f["symbol"] == "<module>"
    }
    assert "lib/math_api.py" in syntax_files
    assert "lib/bad_new.py" in syntax_files
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0
    _assert_zero_leaks(repo)


def test_async_flip_and_variadic_removal_signature_drift() -> None:
    sync_sig = merge_train.extract_module_surface("def f(a):\n    pass\n").functions["f"]
    async_sig = merge_train.extract_module_surface("async def f(a):\n    pass\n").functions["f"]
    reasons_to_async = merge_train._compare_signatures(sync_sig, async_sig)
    assert any("async mismatch" in r for r in reasons_to_async), reasons_to_async
    reasons_to_sync = merge_train._compare_signatures(async_sig, sync_sig)
    assert any("async mismatch" in r for r in reasons_to_sync), reasons_to_sync

    var_sig = merge_train.extract_module_surface("def f(a, *args, **kwargs):\n    pass\n").functions["f"]
    no_var_sig = merge_train.extract_module_surface("def f(a):\n    pass\n").functions["f"]
    reasons_var = merge_train._compare_signatures(var_sig, no_var_sig)
    assert any("removed *args" in r for r in reasons_var), reasons_var
    assert any("removed **kwargs" in r for r in reasons_var), reasons_var


def test_build_default_astra_cmd_shape_and_quoting(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    wt = tmp_path / "wt dir"
    repo.mkdir()
    wt.mkdir()
    astra_script = repo / "scripts" / "invoke_astra_portable.py"
    astra_script.parent.mkdir(parents=True)
    astra_script.write_text("# stub\n", encoding="utf-8")

    cmd = merge_train._build_default_astra_cmd(
        wt_path=wt,
        repo_root=repo,
        high_risk_files=["hooks/guard.py"],
        base="main",
    )
    for token in ("invoke_astra_portable.py", "--mode", "audit", "--cwd", "--prompt", "hooks/guard.py"):
        assert token in cmd, f"Missing {token!r} in {cmd!r}"

    argv = ["prog", "arg with spaces", "simple"]
    expected = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    assert merge_train._cmd_from_argv(argv) == expected


def test_mid_run_exception_cleans_up_worktree_and_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wt"
    b1 = _make_branch(repo, "valid-b1", {"lib/ok.py": "OK = 1\n"})

    def _boom(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        raise RuntimeError("boom")

    monkeypatch.setattr(merge_train, "validate_ast_drift", _boom)
    receipt = merge_train.run_merge_train(
        branches=[b1],
        base="main",
        repo_root=repo,
        worktree_root=wt_root,
    )

    assert receipt["status"] == "fail"
    assert receipt["failure_stage"] == "internal_error"
    assert "RuntimeError" in receipt["error_summary"]
    assert "boom" in receipt["error_summary"]
    assert receipt["leaked_worktrees"] == 0
    assert receipt["leaked_refs"] == 0
    _assert_zero_leaks(repo)
