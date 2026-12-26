"""Behavioral tests for the modularized ``scripts/merge_train.py`` facade and cells.

Covers:
1. Facade and cell size budgets plus dynamic cell discovery.
2. Module alias unification (``scripts.merge_train is merge_train``), symbol parity,
   and real behavioral checks on AST extraction, AST drift validation, and risk scoring.
3. Monkeypatch forwarding across cells through the facade binding.
4. Isolated simulated-wheel subprocess execution without ``site-packages/scripts``.
5. Real CLI subprocess ``--help`` check with ``PYTHONPATH=""``.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FACADE_PATH = REPO_ROOT / "scripts" / "merge_train.py"
CELLS_DIR = REPO_ROOT / "fractalpus" / "merge_train_cells"


def _ensure_merge_train_imported():
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    if str(REPO_ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import scripts.merge_train as scripts_mt
    import merge_train as bare_mt

    return scripts_mt, bare_mt


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


# ---------------------------------------------------------------------------
# 1. Facade & Cell Size Budgets + Dynamic Discovery
# ---------------------------------------------------------------------------


def test_facade_and_cell_size_budgets() -> None:
    facade_lines = FACADE_PATH.read_text(encoding="utf-8").splitlines()
    assert len(facade_lines) < 250, f"scripts/merge_train.py has {len(facade_lines)} LOC (limit < 250)"

    cell_files = sorted(p for p in CELLS_DIR.glob("*.py") if p.is_file())
    assert cell_files, "Expected cell modules under fractalpus/merge_train_cells/"
    for cell_path in cell_files:
        line_count = len(cell_path.read_text(encoding="utf-8").splitlines())
        assert line_count < 550, f"{cell_path.name} has {line_count} LOC (limit < 550)"


def test_dynamic_cell_discovery_matches_disk() -> None:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from fractalpus import merge_train_cells

    public_cells = merge_train_cells.discover_cell_names()
    all_cells = merge_train_cells.discover_cell_names(include_private=True)

    disk_all = sorted(p.stem for p in CELLS_DIR.glob("*.py") if p.is_file() and p.name != "__init__.py")
    disk_public = [stem for stem in disk_all if not stem.startswith("_")]

    assert public_cells, "discover_cell_names() must return non-empty list"
    assert "__init__" not in all_cells
    assert public_cells == disk_public
    assert all_cells == disk_all
    assert all(not name.startswith("_") for name in public_cells)


# ---------------------------------------------------------------------------
# 2. Module Alias Unification & Symbol Parity + Behavioral Checks
# ---------------------------------------------------------------------------


def test_bare_facades_bind_parent_packages_in_fresh_interpreter() -> None:
    probe = """
import sys
sys.path.insert(0, "scripts")
import gh_board, merge_train
import scripts.gh_board, scripts.merge_train
import fractalpus.anti_sandbag_auditor
assert scripts.gh_board is gh_board
assert scripts.merge_train is merge_train
assert fractalpus.board_cells is sys.modules["fractalpus.board_cells"]
assert fractalpus.merge_train_cells is sys.modules["fractalpus.merge_train_cells"]
assert fractalpus.auditor_cells is sys.modules["fractalpus.auditor_cells"]
"""
    subprocess.run([sys.executable, "-B", "-S", "-c", probe], cwd=REPO_ROOT, check=True)


def test_risk_policy_before_and_after_facade_import() -> None:
    probe = """
from fractalpus.merge_train_cells.risk_and_tests import assess_risk
paths = ["fractalpus/merge_train_cells/subset_eval_gates.py", "scripts/merge_train.py"]
assert assess_risk(paths) == (2, paths)
from scripts import merge_train
for path in paths:
    assert merge_train.assess_risk([path]) == (1, [path])
"""
    subprocess.run([sys.executable, "-B", "-S", "-c", probe], cwd=REPO_ROOT, check=True)


def test_module_alias_unification_and_symbol_parity_subprocess() -> None:
    expected_symbols = [
        "extract_module_surface",
        "validate_ast_drift",
        "assess_risk",
        "resolve_jev_live_config",
        "evaluate_crosscheck_gate",
        "run_merge_train",
        "filter_queue_entries",
        "build_parser",
        "main",
        "EvalResult",
        "ModuleSurface",
        "_evaluate_subset",
        "_bisect_culprits",
        "_run_git",
        "HIGH_RISK_EXACT_FILES",
    ]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT), str(REPO_ROOT / "scripts")])

    probe = "\n".join(
        [
            "import json",
            "import scripts.merge_train as smt",
            "import merge_train as mt",
            "assert smt is mt, f'alias mismatch: {smt!r} is not {mt!r}'",
            f"symbols = {expected_symbols!r}",
            "missing_s = [s for s in symbols if not hasattr(smt, s)]",
            "missing_m = [s for s in symbols if not hasattr(mt, s)]",
            "mismatch = [s for s in symbols if hasattr(smt, s) and hasattr(mt, s) and getattr(smt, s) is not getattr(mt, s)]",
            "assert not missing_s, f'missing on scripts.merge_train: {missing_s}'",
            "assert not missing_m, f'missing on merge_train: {missing_m}'",
            "assert not mismatch, f'identity mismatch: {mismatch}'",
            "print(json.dumps({'same': smt is mt, 'checked': len(symbols)}))",
        ]
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["same"] is True
    assert data["checked"] == len(expected_symbols)


def test_ast_surface_drift_and_risk_real_behavior(tmp_path: Path) -> None:
    scripts_mt, bare_mt = _ensure_merge_train_imported()
    assert scripts_mt is bare_mt

    sample_src = "\n".join(
        [
            "import argparse",
            "def public_fn(alpha, beta=1, *, gamma='x'):",
            "    return alpha, beta, gamma",
            "def _private_fn():",
            "    return None",
            "class Worker:",
            "    def __init__(self, name):",
            "        self.name = name",
            "    def run(self, count=0):",
            "        return count",
            "    def _helper(self):",
            "        return None",
            "def build():",
            "    p = argparse.ArgumentParser()",
            "    sub = p.add_subparsers()",
            "    sp = sub.add_parser('sync')",
            "    sp.add_argument('--force', action='store_true')",
            "    return p",
        ]
    )
    surface = bare_mt.extract_module_surface(sample_src)
    assert isinstance(surface, bare_mt.ModuleSurface)
    assert set(surface.functions) == {"public_fn", "build"}
    assert "_private_fn" not in surface.functions
    assert set(surface.classes) == {"Worker"}
    assert set(surface.classes["Worker"].methods) == {"__init__", "run"}
    assert "sync" in surface.cli.subcommands
    assert "--force" in surface.cli.flags

    # Real git repository check for validate_ast_drift detecting breaking signature drift.
    repo = tmp_path / "mini_repo"
    repo.mkdir()
    _git(["init"], cwd=repo)
    _git(["config", "user.name", "test-user"], cwd=repo)
    _git(["config", "user.email", "test@example.com"], cwd=repo)
    (repo / "lib.py").write_text("def greet(name, greeting='hi'):\n    return f'{greeting} {name}'\n", encoding="utf-8")
    (repo / "caller.py").write_text("from lib import greet\nVALUE = greet('world')\n", encoding="utf-8")
    _git(["add", "lib.py", "caller.py"], cwd=repo)
    _git(["commit", "-m", "base"], cwd=repo)
    base_sha = _git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    # Introduce a breaking rename/removal of a parameter.
    (repo / "lib.py").write_text("def greet(who):\n    return who\n", encoding="utf-8")
    _git(["add", "lib.py"], cwd=repo)
    _git(["commit", "-m", "break greet signature"], cwd=repo)

    findings = bare_mt.validate_ast_drift(repo, base_sha)
    assert findings, "Expected AST drift finding for breaking signature change"
    assert any(f["symbol"] == "greet" and f["kind"] == "signature_changed" for f in findings)

    # Real assess_risk check against repo paths.
    score, flagged = bare_mt.assess_risk(["scripts/org_bus.py", "docs/readme.md"])
    assert score == 1
    assert flagged == ["scripts/org_bus.py"]


# ---------------------------------------------------------------------------
# 3. Real Config Risk Scoring & Facade Forwarding Across Cells
# ---------------------------------------------------------------------------


@contextmanager
def _override_facade_attr(target: Any, name: str, replacement: Any):
    """Temporarily replace an attribute on the facade to verify cell forwarding."""
    original = getattr(target, name)
    setattr(target, name, replacement)
    try:
        yield
    finally:
        setattr(target, name, original)


def test_configured_high_risk_globs_loaded_by_assess_risk(tmp_path: Path) -> None:
    _, mt = _ensure_merge_train_imported()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"merge_train": {"high_risk_globs": ["custom/**/*.py"]}}),
        encoding="utf-8",
    )

    score, flagged = mt.assess_risk(
        ["custom/mod/core.py", "scripts/org_bus.py", "docs/guide.md"],
        repo_root=tmp_path,
    )
    assert score == 1
    assert flagged == ["custom/mod/core.py"]


def test_facade_run_git_and_evaluate_subset_forwarded_in_run_merge_train(
    tmp_path: Path,
) -> None:
    _, mt = _ensure_merge_train_imported()
    git_calls: list[list[str]] = []
    eval_calls: list[list[str]] = []

    def fake_run_git(
        args: list[str] | tuple[str, ...],
        *,
        cwd: Path,
        check: bool = False,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(args)
        git_calls.append(cmd)
        if cmd[:2] == ["rev-parse", "--show-toplevel"]:
            return subprocess.CompletedProcess(["git", *cmd], 0, stdout=f"{tmp_path}\n", stderr="")
        if cmd[:2] == ["rev-parse", "--verify"]:
            return subprocess.CompletedProcess(["git", *cmd], 0, stdout="deadbeef\n", stderr="")
        return subprocess.CompletedProcess(["git", *cmd], 0, stdout="", stderr="")

    def fake_evaluate_subset(**kwargs: Any):
        branches = list(kwargs["branches"])
        eval_calls.append(branches)
        if "feat/bad" in branches:
            return mt.EvalResult(
                passed=False,
                failure_stage="tests",
                error_summary="boom on feat/bad",
            )
        return mt.EvalResult(passed=True)

    with (
        _override_facade_attr(mt, "_run_git", fake_run_git),
        _override_facade_attr(mt, "_evaluate_subset", fake_evaluate_subset),
    ):
        receipt = mt.run_merge_train(
            branches=["feat/good", "feat/bad"],
            base="main",
            test_cmd="",
            repo_root=tmp_path,
            worktree_root=tmp_path / "wt",
            crosscheck=False,
        )

    assert any(call[:2] == ["rev-parse", "--show-toplevel"] for call in git_calls)
    assert eval_calls[0] == ["feat/good", "feat/bad"]
    assert receipt["culprit_branches"] == ["feat/bad"]
    assert receipt["clean_branches"] == ["feat/good"]
    assert receipt["bisect_steps"] >= 1


def test_facade_load_train_autopilot_forwarded_in_cli(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, mt = _ensure_merge_train_imported()
    seen: list[tuple[int, str | None, str | None]] = []

    class FakeAutopilot:
        @staticmethod
        def diagnose_failed_pr(pr: int, repo: str | None = None, output_dir: str | None = None) -> dict[str, Any]:
            seen.append((pr, repo, output_dir))
            return {"pr": pr, "status": "ok"}

    with _override_facade_attr(mt, "_load_train_autopilot", lambda: FakeAutopilot):
        rc = mt.main(["diagnose-pr", "--pr", "42", "--repo", "org/repo"])
    captured = capsys.readouterr()

    assert rc == 0
    assert seen == [(42, "org/repo", None)]
    assert json.loads(captured.out)["pr"] == 42


# ---------------------------------------------------------------------------
# 4. Real Simulated-Wheel Isolated Subprocess Test
# ---------------------------------------------------------------------------


def _build_simulated_wheel_site_packages(tmp_path: Path) -> Path:
    """Create a simulated wheel ``site-packages/`` layout without ``site-packages/scripts``."""
    site_packages = tmp_path / "site-packages"
    pkg_dir = site_packages / "fractalpus"
    plugin_root = pkg_dir / "_plugin_root"
    bundled_scripts = plugin_root / "scripts"
    cells_dst = pkg_dir / "merge_train_cells"
    bundled_scripts.mkdir(parents=True)
    cells_dst.mkdir(parents=True)

    # Marker required by fractalpus._paths._has_full_plugin_markers.
    (plugin_root / "fractalpus.config.json").write_text('{"schema_version": "1.0"}\n', encoding="utf-8")

    # Package root + _paths.
    shutil.copy2(REPO_ROOT / "fractalpus" / "_paths.py", pkg_dir / "_paths.py")
    (pkg_dir / "__init__.py").write_text(
        "from ._paths import get_plugin_root, get_scripts_dir\n",
        encoding="utf-8",
    )

    # Copy all merge_train_cells modules verbatim.
    for py_file in sorted(CELLS_DIR.glob("*.py")):
        shutil.copy2(py_file, cells_dst / py_file.name)

    # Copy facade + sibling loader + summary_emitter under _plugin_root/scripts/.
    shutil.copy2(REPO_ROOT / "scripts" / "merge_train.py", bundled_scripts / "merge_train.py")
    shutil.copy2(REPO_ROOT / "scripts" / "_sibling_loader.py", bundled_scripts / "_sibling_loader.py")
    summary_emitter_src = REPO_ROOT / "scripts" / "summary_emitter.py"
    if summary_emitter_src.is_file():
        shutil.copy2(summary_emitter_src, bundled_scripts / "summary_emitter.py")
    else:
        (bundled_scripts / "summary_emitter.py").write_text(
            "def emit_summary(receipt, **kwargs):\n    return str(receipt)\n",
            encoding="utf-8",
        )

    assert not (site_packages / "scripts").exists()
    return site_packages


def test_simulated_wheel_isolated_cli_and_behavioral_imports(tmp_path: Path) -> None:
    site_packages = _build_simulated_wheel_site_packages(tmp_path)
    empty_cwd = tmp_path / "empty_cwd"
    empty_cwd.mkdir()
    wheel_script = site_packages / "fractalpus" / "_plugin_root" / "scripts" / "merge_train.py"

    env = os.environ.copy()
    env.pop("FRACTALPUS_ROOT", None)
    env.pop("PLUGIN_ROOT", None)
    env["PYTHONPATH"] = str(site_packages)

    # 4a. Execute CLI --help directly from _plugin_root/scripts/merge_train.py.
    help_proc = subprocess.run(
        [sys.executable, "-B", "-S", str(wheel_script), "--help"],
        cwd=str(empty_cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0, f"stdout:\n{help_proc.stdout}\nstderr:\n{help_proc.stderr}"
    for subcmd in ("run", "status", "friction-radar"):
        assert subcmd in help_proc.stdout

    # 4b. Import via spec_from_file_location and run real behavioral calls.
    probe = "\n".join(
        [
            "import importlib.util, json, sys",
            f"sp = {str(site_packages)!r}",
            "sys.path.insert(0, sp)",
            f"script_path = {str(wheel_script)!r}",
            "spec = importlib.util.spec_from_file_location('merge_train', script_path)",
            "mod = importlib.util.module_from_spec(spec)",
            "sys.modules['merge_train'] = mod",
            "spec.loader.exec_module(mod)",
            "surface = mod.extract_module_surface('def ping(x, y=1):\\n    return x + y\\n')",
            "score, flagged = mod.assess_risk(['scripts/org_bus.py', 'README.md'])",
            "print(json.dumps({",
            "    'functions': sorted(surface.functions.keys()),",
            "    'score': score,",
            "    'flagged': flagged,",
            "}))",
        ]
    )
    probe_proc = subprocess.run(
        [sys.executable, "-B", "-S", "-c", probe],
        cwd=str(empty_cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe_proc.returncode == 0, f"stdout:\n{probe_proc.stdout}\nstderr:\n{probe_proc.stderr}"
    data = json.loads(probe_proc.stdout.strip().splitlines()[-1])
    assert data["functions"] == ["ping"]
    assert data["score"] == 1
    assert data["flagged"] == ["scripts/org_bus.py"]


# ---------------------------------------------------------------------------
# 5. Real CLI Subprocess Verification
# ---------------------------------------------------------------------------


def test_cli_help_subprocess_empty_pythonpath() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""

    proc = subprocess.run(
        [sys.executable, "-B", "scripts/merge_train.py", "--help"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    for subcmd in ("run", "status", "friction-radar"):
        assert subcmd in proc.stdout, f"Missing expected subcommand {subcmd!r} in --help output"
