"""Behavioral, differential, and performance tests for scripts/check_organ_wiring.py (#3640)."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "scripts" / "check_organ_wiring.py"


def _load_gate_module():
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import check_organ_wiring as mod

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


def test_registered_organ_probe_remains_reachable_from_live_root(tmp_path: Path) -> None:
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _write(repo / "fractalpus" / "__init__.py", "")
    _write(repo / "fractalpus" / "organ_probes" / "__init__.py", "from . import x\n")
    _write(
        repo / "fractalpus" / "organ_probes" / "x.py",
        "def register_organ_probe(name):\n"
        "    return lambda fn: fn\n"
        "@register_organ_probe('x')\n"
        "def probe():\n"
        "    return 1\n",
    )
    _write(
        repo / "scripts" / "init_org.py",
        "from fractalpus.organ_probes import x\n"
        "def main():\n"
        "    return x.probe()\n",
    )
    g = cow._build_python_graph(repo, target_organs_hint={"fractalpus.organ_probes.x"}, compute_rule24=False)
    assert g["reachable_from"].get("fractalpus.organ_probes.x"), "registered probe must retain live root"


def test_inline_import_after_colon_or_semicolon_is_indexed(tmp_path: Path) -> None:
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _write(repo / "fractalpus" / "__init__.py", "")
    _write(repo / "fractalpus" / "inline_target.py", "def go() -> int:\n    return 7\n")
    _write(
        repo / "scripts" / "init_org.py",
        "def run(): from fractalpus.inline_target import go; return go()\n",
    )
    g = cow._build_python_graph(repo, target_organs_hint={"fractalpus.inline_target"}, compute_rule24=False)
    assert g["reachable_from"].get("fractalpus.inline_target") == ["scripts.init_org"]


def test_mixed_reachable_and_unreachable_consumers_check_reachable_only(tmp_path: Path) -> None:
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _write(repo / "fractalpus" / "__init__.py", "")
    _write(repo / "fractalpus" / "target.py", "def compute(x: int) -> int:\n    return x + 1\n")
    _write(repo / "fractalpus" / "unused_live.py", "from fractalpus.target import compute\n")
    _write(
        repo / "fractalpus" / "inactive_consumer.py",
        "from fractalpus.target import compute\n"
        "def run(v: int) -> int:\n"
        "    return compute(v)\n",
    )
    _write(
        repo / "fractalpus" / "reachable_helper.py",
        "from fractalpus.target import compute\n"
        "def run(v: int) -> int:\n"
        "    return compute(v)\n",
    )
    _write(
        repo / "scripts" / "init_org.py",
        "from fractalpus.unused_live import *\n"
        "from fractalpus.reachable_helper import run\n"
        "def main(v: int) -> int:\n"
        "    return run(v)\n",
    )
    g = cow._build_python_graph(repo, target_organs_hint={"fractalpus.target"}, compute_rule24=False)
    assert g["reachable_from"].get("fractalpus.target") == ["scripts.init_org"]
    assert cow._has_real_downstream_consumption("fractalpus.target", g) is True

    # Negative control: when ONLY the unreachable consumer uses the target, consumption must be False.
    _write(
        repo / "scripts" / "init_org.py",
        "from fractalpus.unused_live import *\n"
        "def main(v: int) -> int:\n"
        "    return v\n",
    )
    g_neg = cow._build_python_graph(repo, target_organs_hint={"fractalpus.target"}, compute_rule24=False)
    assert cow._has_real_downstream_consumption("fractalpus.target", g_neg) is False


def test_rule3_accepts_test_invoking_second_live_entrypoint(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_synthetic_repo(repo)
    _write(repo / "scripts" / "init_org.py", "def run() -> int:\n    return 0\n")
    _write(repo / "scripts" / "upgrade.py", "def run() -> int:\n    return 0\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add scripts")

    _write(repo / "fractalpus" / "dual_organ.py", "def val() -> int:\n    return 11\n")
    _write(
        repo / "scripts" / "init_org.py",
        "from fractalpus.dual_organ import val\n"
        "def run() -> int:\n"
        "    return val()\n",
    )
    _write(
        repo / "scripts" / "upgrade.py",
        "from fractalpus.dual_organ import val\n"
        "def run() -> int:\n"
        "    return val() + 1\n",
    )
    _write(
        repo / "tests" / "test_dual_live.py",
        "from scripts import upgrade\n"
        "def test_second_entrypoint():\n"
        "    assert upgrade.run() == 12\n",
    )
    rc, rep = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc == 0, rep["findings"]


def test_nested_production_build_dir_is_still_enforced(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_synthetic_repo(repo)
    _write(repo / "fractalpus" / "build" / "__init__.py", "")
    _write(repo / "fractalpus" / "build" / "orphan.py", "def orphan() -> int:\n    return 1\n")
    rc, rep = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc == 1
    assert any(
        f["rule"] == "unwired_organ" and f["file"] == "fractalpus/build/orphan.py"
        for f in rep["findings"]
    )


def test_windows_worker_limit_and_serial_full_audit_equivalence(tmp_path: Path, monkeypatch) -> None:
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _init_synthetic_repo(repo, noise_modules=70)

    captured_max_workers: list[int] = []
    map_calls: list[int] = []
    real_executor = cow.ProcessPoolExecutor

    class _SpyExecutor:
        def __init__(self, *, max_workers, initializer=None, initargs=()):
            captured_max_workers.append(max_workers)
            self._inner = real_executor(
                max_workers=min(max_workers, 2),
                initializer=initializer,
                initargs=initargs,
            )

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def map(self, fn, iterable):
            res = list(self._inner.map(fn, iterable))
            map_calls.append(len(res))
            return res

    monkeypatch.setattr(cow.os, "cpu_count", lambda: 64)
    monkeypatch.setattr(cow.sys, "platform", "win32")
    monkeypatch.setattr(cow, "ProcessPoolExecutor", _SpyExecutor)

    par_report = cow.audit_organ_wiring(repo, full_audit=True, emit_ledger=False)
    assert captured_max_workers and captured_max_workers[0] <= 61
    assert map_calls and map_calls[0] > 0, "parallel executor map() must have executed without silent fallback"

    # Compare against forced serial fallback (also verifying ValueError / PicklingError are caught).
    def _fail_pool(**_kwargs):
        raise ValueError("force serial")

    monkeypatch.setattr(cow, "ProcessPoolExecutor", _fail_pool)
    ser_report = cow.audit_organ_wiring(repo, full_audit=True, emit_ledger=False)
    assert par_report["counts"] == ser_report["counts"]
    assert par_report["findings"] == ser_report["findings"]


def test_native_build_dir_crate_is_still_enforced(tmp_path: Path) -> None:
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _write(repo / "fractalpus-native" / "workspace.blood", 'members: ["cli"]\n')
    _write(repo / "fractalpus-native" / "cli" / "package.blood", 'name: "cli"\ndeps: []\n')
    _write(repo / "fractalpus-native" / "build" / "package.blood", 'name: "build_crate"\ndeps: []\n')

    ws = cow.discover_blood_workspace(repo)
    assert "build" in ws["crates"], "fractalpus-native/build/package.blood must not be pruned"


def test_ambiguous_python_import_forms_are_still_indexed(tmp_path: Path) -> None:
    cow = _load_gate_module()
    cases = {
        "backslash": "from fractalpus.target \\\nimport go\ndef run():\n    return go()\n",
        "paren_comment": "from fractalpus.target import ( # close )\n    go,\n)\ndef run():\n    return go()\n",
        "dotted_space": "from fractalpus . target import go\ndef run():\n    return go()\n",
    }
    for name, body in cases.items():
        repo = tmp_path / name
        _write(repo / "fractalpus" / "__init__.py", "")
        _write(repo / "fractalpus" / "target.py", "def go() -> int:\n    return 5\n")
        _write(repo / "scripts" / "init_org.py", body)
        g = cow._build_python_graph(repo, target_organs_hint={"fractalpus.target"}, compute_rule24=False)
        assert g["reachable_from"].get("fractalpus.target") == ["scripts.init_org"], f"missed {name}"


def test_dynamic_loader_full_audit_falls_back_on_pickling_error(tmp_path: Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("cow_dynamic_pickling_test", GATE_SCRIPT)
    assert spec is not None and spec.loader is not None
    dyn_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dyn_mod)

    repo = tmp_path / "repo"
    _init_synthetic_repo(repo, noise_modules=70)
    report = dyn_mod.audit_organ_wiring(repo, full_audit=True, emit_ledger=False)
    assert report["counts"]["organs_checked"] >= 70


def test_multiline_commented_dynamic_import_is_indexed(tmp_path: Path) -> None:
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _write(repo / "fractalpus" / "__init__.py", "")
    _write(repo / "fractalpus" / "target.py", "def go() -> int:\n    return 9\n")
    _write(
        repo / "scripts" / "init_org.py",
        "import importlib\n"
        "def run() -> int:\n"
        "    return importlib.import_module(\n"
        "        # lazy load\n"
        '        "fractalpus.target"\n'
        "    ).go()\n",
    )
    g = cow._build_python_graph(repo, target_organs_hint={"fractalpus.target"}, compute_rule24=False)
    assert g["reachable_from"].get("fractalpus.target") == ["scripts.init_org"]
    assert cow._has_real_downstream_consumption("fractalpus.target", g) is True


def test_module_package_id_collision_does_not_bypass_rule2(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_synthetic_repo(repo)
    _write(repo / "scripts" / "foo.py", "VALUE = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add scripts/foo.py")

    # scripts/foo/__init__.py collides on module_id "scripts.foo".
    _write(
        repo / "scripts" / "foo" / "__init__.py",
        "import sys\n"
        "def bad():\n"
        "    return sys.modules.get('fractalpus.dead')\n",
    )
    rc, rep = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc == 1
    assert any(
        f["rule"] == "sys_modules_dead_wiring" and f["file"] == "scripts/foo/__init__.py"
        for f in rep["findings"]
    )


def test_non_ascii_identifier_normalization_not_bypassed_by_prefilter() -> None:
    cow = _load_gate_module()
    # U+017F (LATIN SMALL LETTER LONG S) normalizes to 's' in Python AST/identifiers.
    src = "import sys\ndef bad():\n    return sys.module\u017f.get('fractalpus.target')\n"
    findings = cow.scan_sys_modules_dead_wiring(src, "hooks/unicode_test.py")
    assert len(findings) == 1
    assert findings[0]["rule"] == "sys_modules_dead_wiring"


def test_intermediate_registered_probe_dependency_stays_reachable(tmp_path: Path) -> None:
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _write(repo / "fractalpus" / "__init__.py", "")
    _write(repo / "fractalpus" / "target.py", "def go() -> int:\n    return 3\n")
    _write(repo / "fractalpus" / "organ_probes" / "__init__.py", "")
    _write(
        repo / "fractalpus" / "organ_probes" / "group" / "probe.py",
        "from fractalpus.target import go\n"
        "def register_organ_probe(name):\n"
        "    return lambda fn: fn\n"
        "@register_organ_probe('group')\n"
        "def run_probe() -> int:\n"
        "    return go()\n",
    )
    _write(
        repo / "scripts" / "init_org.py",
        "import fractalpus.organ_probes\n"
        "def main():\n"
        "    return fractalpus.organ_probes\n",
    )
    g = cow._build_python_graph(repo, target_organs_hint={"fractalpus.target"}, compute_rule24=False)
    assert g["reachable_from"].get("fractalpus.target") == ["scripts.init_org"]


def test_adjacent_string_literal_dynamic_import_and_from_continuation(tmp_path: Path) -> None:
    cow = _load_gate_module()
    cases = {
        "adjacent_str": (
            "import importlib\n"
            'def run():\n    return importlib.import_module("fractalpus." "target").go()\n'
        ),
        "from_backslash": (
            "from \\\n"
            "fractalpus.target import go\n"
            "def run():\n    return go()\n"
        ),
    }
    for name, body in cases.items():
        repo = tmp_path / name
        _write(repo / "fractalpus" / "__init__.py", "")
        _write(repo / "fractalpus" / "target.py", "def go() -> int:\n    return 5\n")
        _write(repo / "scripts" / "init_org.py", body)
        g = cow._build_python_graph(repo, target_organs_hint={"fractalpus.target"}, compute_rule24=False)
        assert g["reachable_from"].get("fractalpus.target") == ["scripts.init_org"], f"missed {name}"


def test_windows_case_insensitive_py_extension_discovery(tmp_path: Path, monkeypatch) -> None:
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _write(repo / "scripts" / "probe.PY", "import sys\ndef bad():\n    return sys.modules.get('fractalpus.dead')\n")
    monkeypatch.setattr(cow.sys, "platform", "win32")
    found = cow._iter_files_pruned(repo / "scripts", suffix=".py")
    assert any(p.name == "probe.PY" for p in found)


def test_reexport_facade_symbol_level_consumption_positive_and_negative(tmp_path: Path) -> None:
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _write(repo / "fractalpus" / "__init__.py", "")
    _write(repo / "fractalpus" / "pkg" / "__init__.py", "")
    _write(repo / "fractalpus" / "pkg" / "live_cell.py", "def live_fn() -> int:\n    return 1\n")
    _write(repo / "fractalpus" / "pkg" / "dead_cell.py", "def dead_fn() -> int:\n    return 2\n")
    _write(
        repo / "fractalpus" / "pkg" / "facade.py",
        "from fractalpus.pkg.live_cell import live_fn as live_fn\n"
        "from fractalpus.pkg.dead_cell import dead_fn as dead_fn\n"
        '__all__ = ["live_fn", "dead_fn"]\n',
    )
    _write(
        repo / "scripts" / "init_org.py",
        "from fractalpus.pkg.facade import live_fn\n"
        "def main() -> int:\n"
        "    return live_fn()\n",
    )

    # Full audit mode
    rep = cow.audit_organ_wiring(repo, full_audit=True, emit_ledger=False)
    by_organ = {o["organ_id"]: o for o in rep["organs"]}
    assert by_organ["fractalpus.pkg.live_cell"]["consumed"] is True
    assert by_organ["fractalpus.pkg.dead_cell"]["consumed"] is False
    assert any(
        f["rule"] == "static_import_theater" and f["organ_id"] == "fractalpus.pkg.dead_cell"
        for f in rep["findings"]
    )
    assert not any(
        f["organ_id"] == "fractalpus.pkg.live_cell" for f in rep["findings"]
    )

    # Diff-gate mode parity
    g_live = cow._build_python_graph(
        repo, target_organs_hint={"fractalpus.pkg.live_cell"}, compute_rule24=False
    )
    assert cow._has_real_downstream_consumption("fractalpus.pkg.live_cell", g_live) is True
    g_dead = cow._build_python_graph(
        repo, target_organs_hint={"fractalpus.pkg.dead_cell"}, compute_rule24=False
    )
    assert cow._has_real_downstream_consumption("fractalpus.pkg.dead_cell", g_dead) is False


def test_reexport_facade_multihop_and_module_attr_access(tmp_path: Path) -> None:
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _write(repo / "fractalpus" / "__init__.py", "")
    _write(repo / "fractalpus" / "cells" / "__init__.py", "")
    _write(repo / "fractalpus" / "cells" / "alpha.py", "def compute() -> int:\n    return 10\n")
    _write(repo / "fractalpus" / "cells" / "beta.py", "def unused() -> int:\n    return 20\n")
    _write(
        repo / "fractalpus" / "mid_facade.py",
        "from fractalpus.cells.alpha import compute\n"
        "from fractalpus.cells.beta import unused\n"
        '__all__ = ["compute", "unused"]\n',
    )
    _write(
        repo / "fractalpus" / "top_facade.py",
        "from fractalpus.mid_facade import compute, unused\n"
        '__all__ = ["compute", "unused"]\n',
    )
    _write(
        repo / "scripts" / "init_org.py",
        "from fractalpus import top_facade\n"
        "def main() -> int:\n"
        "    return top_facade.compute()\n",
    )

    rep = cow.audit_organ_wiring(repo, full_audit=True, emit_ledger=False)
    by_organ = {o["organ_id"]: o for o in rep["organs"]}
    assert by_organ["fractalpus.cells.alpha"]["consumed"] is True
    assert by_organ["fractalpus.cells.beta"]["consumed"] is False


def test_enclosing_scope_try_variable_consumption_controls(tmp_path: Path) -> None:
    cow = _load_gate_module()

    def _run_case(name: str, body: str) -> bool:
        repo = tmp_path / name
        _write(repo / "fractalpus" / "__init__.py", "")
        _write(repo / "fractalpus" / "worker.py", "def fn() -> int:\n    return 7\n")
        _write(repo / "scripts" / "init_org.py", body)
        rep = cow.audit_organ_wiring(repo, full_audit=True, emit_ledger=False)
        by_organ = {o["organ_id"]: o for o in rep["organs"]}
        return by_organ["fractalpus.worker"]["consumed"]

    # Negative: assigned inside silent try, never read anywhere.
    assert (
        _run_case(
            "silent_unread",
            "from fractalpus.worker import fn\n"
            "def main():\n"
            "    try:\n"
            "        x = fn()\n"
            "    except Exception:\n"
            "        pass\n",
        )
        is False
    )

    # Negative: assigned inside silent swallowed try, read after try.
    assert (
        _run_case(
            "silent_swallowed_return",
            "from fractalpus.worker import fn\n"
            "def main():\n"
            "    try:\n"
            "        x = fn()\n"
            "    except Exception:\n"
            "        pass\n"
            "    return x\n",
        )
        is False
    )

    # Positive: assigned inside non-silent try (re-raises), read after try.
    assert (
        _run_case(
            "nonsilent_try_return",
            "from fractalpus.worker import fn\n"
            "def main():\n"
            "    try:\n"
            "        x = fn()\n"
            "    except Exception:\n"
            "        raise\n"
            "    return x\n",
        )
        is True
    )


def test_pkgutil_importlib_dynamic_package_discovery_positive_and_negative(tmp_path: Path) -> None:
    cow = _load_gate_module()

    # Positive: both pkgutil.iter_modules and importlib.import_module present.
    pos = tmp_path / "pos"
    _write(pos / "fractalpus" / "__init__.py", "")
    _write(
        pos / "fractalpus" / "plugins" / "__init__.py",
        "import importlib\n"
        "import pkgutil\n"
        "def load_all():\n"
        "    mods = []\n"
        "    for info in pkgutil.iter_modules([__file__]):\n"
        "        mods.append(importlib.import_module(f'{__name__}.{info.name}'))\n"
        "    return mods\n",
    )
    _write(pos / "fractalpus" / "plugins" / "alpha_cell.py", "VAL = 1\n")
    _write(
        pos / "scripts" / "init_org.py",
        "from fractalpus.plugins import load_all\n"
        "def main():\n"
        "    return load_all()\n",
    )
    rep_pos = cow.audit_organ_wiring(pos, full_audit=True, emit_ledger=False)
    by_organ_pos = {o["organ_id"]: o for o in rep_pos["organs"]}
    assert by_organ_pos["fractalpus.plugins.alpha_cell"]["wired"] is True

    # Diff-gate mode parity for positive case.
    g_pos = cow._build_python_graph(
        pos, target_organs_hint={"fractalpus.plugins.alpha_cell"}, compute_rule24=False
    )
    assert g_pos["reachable_from"].get("fractalpus.plugins.alpha_cell")

    # Negative: pkgutil.iter_modules WITHOUT importlib.import_module must NOT link orphan sibling.
    neg = tmp_path / "neg"
    _write(neg / "fractalpus" / "__init__.py", "")
    _write(
        neg / "fractalpus" / "plugins" / "__init__.py",
        "import pkgutil\n"
        "def list_names():\n"
        "    return [info.name for info in pkgutil.iter_modules([__file__])]\n",
    )
    _write(neg / "fractalpus" / "plugins" / "orphan_cell.py", "VAL = 2\n")
    _write(
        neg / "scripts" / "init_org.py",
        "from fractalpus.plugins import list_names\n"
        "def main():\n"
        "    return list_names()\n",
    )
    rep_neg = cow.audit_organ_wiring(neg, full_audit=True, emit_ledger=False)
    by_organ_neg = {o["organ_id"]: o for o in rep_neg["organs"]}
    assert by_organ_neg["fractalpus.plugins.orphan_cell"]["wired"] is False
    assert any(
        f["rule"] == "unwired_organ" and f["organ_id"] == "fractalpus.plugins.orphan_cell"
        for f in rep_neg["findings"]
    )


def test_aliased_reexport_consumption_positive_and_negative(tmp_path: Path) -> None:
    """``from facade import orig as alias; alias()`` attributes consumption to ``orig``, not ``alias``."""
    cow = _load_gate_module()
    repo = tmp_path / "repo"
    _write(repo / "fractalpus" / "__init__.py", "")
    _write(repo / "fractalpus" / "live_cell.py", "def live_fn(x: int) -> int:\n    return x + 1\n")
    _write(repo / "fractalpus" / "dead_cell.py", "def dead_fn() -> int:\n    return 0\n")
    _write(
        repo / "fractalpus" / "facade.py",
        "from fractalpus.live_cell import live_fn\n"
        "from fractalpus.dead_cell import dead_fn\n"
        "__all__ = ['live_fn', 'dead_fn']\n",
    )
    # Aliasing live_fn as dead_fn MUST credit live_cell and MUST NOT falsely credit dead_cell.
    _write(
        repo / "scripts" / "init_org.py",
        "from fractalpus.facade import live_fn as dead_fn, dead_fn as unused_alias\n"
        "def run() -> int:\n"
        "    return dead_fn(7)\n",
    )

    rep = cow.audit_organ_wiring(repo, full_audit=True, emit_ledger=False)
    by_organ = {o["organ_id"]: o for o in rep["organs"]}
    assert by_organ["fractalpus.live_cell"]["consumed"] is True
    assert by_organ["fractalpus.dead_cell"]["consumed"] is False
    assert any(
        f["rule"] == "static_import_theater" and f["organ_id"] == "fractalpus.dead_cell"
        for f in rep["findings"]
    )

    # Diff-gate mode parity.
    g_live = cow._build_python_graph(
        repo, target_organs_hint={"fractalpus.live_cell"}, compute_rule24=False
    )
    assert g_live["reachable_from"].get("fractalpus.live_cell") == ["scripts.init_org"]
    assert cow._has_real_downstream_consumption("fractalpus.live_cell", g_live) is True
    g_dead = cow._build_python_graph(
        repo, target_organs_hint={"fractalpus.dead_cell"}, compute_rule24=False
    )
    assert g_dead["reachable_from"].get("fractalpus.dead_cell") == ["scripts.init_org"]
    assert cow._has_real_downstream_consumption("fractalpus.dead_cell", g_dead) is False
