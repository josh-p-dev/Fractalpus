"""Behavioral, differential, and performance tests for scripts/check_organ_wiring.py (#3640)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "scripts" / "check_organ_wiring.py"


def _load_gate_module():
    spec = importlib.util.spec_from_file_location("check_organ_wiring_perf_mod", GATE_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(repo: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr or proc.stdout}"


def _run_gate(repo: Path, *extra: str) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, "-B", str(GATE_SCRIPT), "--repo-root", str(repo), "--json", "--no-ledger", *extra],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.stdout.strip(), f"empty stdout; stderr={proc.stderr}"
    return proc.returncode, json.loads(proc.stdout)


def _init_synthetic_repo(repo: Path, *, noise_modules: int = 0) -> None:
    _write(
        repo / "hooks.json",
        json.dumps(
            {
                "session": {
                    "enabled": True,
                    "SessionStart": [
                        {"type": "command", "command": "python ./hooks/session_start.py"}
                    ],
                }
            }
        ),
    )
    _write(repo / "fractalpus" / "__init__.py", "")
    _write(
        repo / "hooks" / "session_start.py",
        "from fractalpus.wired_target import run_target\n"
        "def main(seed: int = 1) -> int:\n"
        "    return run_target(seed)\n",
    )
    _write(
        repo / "fractalpus" / "wired_target.py",
        "def run_target(x: int) -> int:\n"
        "    return x + 42\n",
    )
    for i in range(noise_modules):
        # Noise modules form a dense import chain that must NOT be AST-parsed
        # when checking wired_target via shortest-path diff_gate verification.
        prev = f"from fractalpus.noise_{i - 1} import val as prev_val\n" if i > 0 else "prev_val = 0\n"
        _write(
            repo / "fractalpus" / f"noise_{i}.py",
            f"{prev}"
            "def val() -> int:\n"
            f"    return {i} + (prev_val() if callable(prev_val) else prev_val)\n",
        )
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")


def test_wired_organ_passes_and_unwired_organ_fails_nonzero(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_synthetic_repo(repo)

    # Clean diff passes with exit 0.
    rc_clean, rep_clean = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_clean == 0
    assert rep_clean["passed"] is True

    # Adding an unwired organ must fail closed with exit 1.
    _write(repo / "fractalpus" / "dead_organ.py", "def noop() -> int:\n    return 0\n")
    rc_dead, rep_dead = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_dead == 1
    assert rep_dead["passed"] is False
    assert any(
        f["rule"] == "unwired_organ" and f["file"] == "fractalpus/dead_organ.py"
        for f in rep_dead["findings"]
    )

    # Adding a TYPE_CHECKING-only import must NOT satisfy reachability.
    _write(
        repo / "hooks" / "session_start.py",
        "from typing import TYPE_CHECKING\n"
        "from fractalpus.wired_target import run_target\n"
        "if TYPE_CHECKING:\n"
        "    from fractalpus.dead_organ import noop\n"
        "def main(seed: int = 1) -> int:\n"
        "    return run_target(seed)\n",
    )
    rc_tc, rep_tc = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_tc == 1
    assert any(
        f["rule"] == "unwired_organ" and f["file"] == "fractalpus/dead_organ.py"
        for f in rep_tc["findings"]
    )


def test_ignored_dirs_are_pruned_and_never_false_match_wiring(tmp_path: Path) -> None:
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _init_synthetic_repo(repo)

    # Populate ignored directories with fake importers of orphan_organ and fake broken Blood crates.
    for ignored in (".ops", ".worktrees", "node_modules", "target", "dist", "build", "__pycache__"):
        _write(
            repo / ignored / "fake_consumer.py",
            "from fractalpus.orphan_organ import boom\n"
            "def main() -> int:\n"
            "    return boom()\n",
        )
        _write(
            repo / ignored / "pkg" / "package.blood",
            'name: "ignored_crate"\ncaps: []\n',
        )
        _write(
            repo / ignored / "test_fake.py",
            "def test_fake():\n    assert True\n",
        )

    # Pruned file discovery must not return anything from ignored directories.
    pruned_py = cow._iter_files_pruned(repo, suffix=".py")
    assert pruned_py
    for p in pruned_py:
        rel_parts = set(p.relative_to(repo).parts)
        assert not (rel_parts & cow._EXCLUDED_SCAN_DIRS), f"leaked ignored file: {p}"

    # Fake importers inside ignored dirs must NOT satisfy wiring for orphan_organ.
    _write(repo / "fractalpus" / "orphan_organ.py", "def boom() -> int:\n    return 9\n")
    rc, rep = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc == 1
    assert any(
        f["rule"] == "unwired_organ" and f["file"] == "fractalpus/orphan_organ.py"
        for f in rep["findings"]
    )


def test_shortest_path_diff_gate_skips_unrelated_modules_and_stays_fast(tmp_path: Path) -> None:
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _init_synthetic_repo(repo, noise_modules=80)

    t0 = time.perf_counter()
    graph = cow._build_python_graph(
        repo,
        target_organs_hint={"fractalpus.wired_target"},
        compute_rule24=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    # Shortest-path diff_gate verification should AST-parse only wired_target + its direct entrypoint
    # (far fewer than the 80 unrelated noise modules) and finish well under 3s.
    assert graph["reachable_from"].get("fractalpus.wired_target") == ["hooks.session_start"]
    assert len(graph["trees"]) <= 5, f"expected <=5 parsed files, got {len(graph['trees'])}"
    assert elapsed_ms < 3000.0, f"expected <3000ms, got {elapsed_ms:.1f}ms"


def test_rule2_and_rule4_tree_reuse_matches_fresh_parse() -> None:
    cow = _load_gate_module()

    dead_sys_src = (
        "import sys\n"
        "def f():\n"
        "    m = sys.modules.get('fractalpus.fake_mod')\n"
        "    return m\n"
    )
    dead_tree = ast.parse(dead_sys_src, filename="hooks/sample.py")
    assert cow.scan_sys_modules_dead_wiring(dead_sys_src, "hooks/sample.py") == cow.scan_sys_modules_dead_wiring(
        dead_sys_src, "hooks/sample.py", tree=dead_tree
    )
    assert len(cow.scan_sys_modules_dead_wiring(dead_sys_src, "hooks/sample.py", tree=dead_tree)) == 1

    clean_src = "def add(a: int, b: int) -> int:\n    return a + b\n"
    assert cow.scan_sys_modules_dead_wiring(clean_src, "fractalpus/add.py") == []

    bad_ledger_src = (
        "def emit():\n"
        "    return {'capability_ledger.jsonl': True, 'provenance': 'bogus'}\n"
    )
    bad_tree = ast.parse(bad_ledger_src, filename="fractalpus/emit.py")
    assert cow.scan_ledger_provenance(bad_ledger_src, "fractalpus/emit.py") == cow.scan_ledger_provenance(
        bad_ledger_src, "fractalpus/emit.py", tree=bad_tree
    )
    assert len(cow.scan_ledger_provenance(bad_ledger_src, "fractalpus/emit.py", tree=bad_tree)) == 1
