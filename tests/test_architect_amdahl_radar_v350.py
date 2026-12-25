"""Behavioral tests for Polyglot Amdahl Contention Radar & Strangler-Fig Planner (v3.5.0).

Covers Epic #1920 / Issue #1939 with real temporary repositories (no mocks of core logic):
  a. Polyglot temp repo (Python, TypeScript, Rust, Go) with git history, non-git fallback, empty dir
  b. Strangler-Fig planner & safe executor CLI (plan, modularize --dry-run, dirty worktree fail-closed)
  c. Self-host dogfood scan on this worktree (< 5.0s)
  d. Onboarding integration (preview_onboarding & quick_onboard_repo dry_run)
  e. /exorcise --modularize integration & SKILL.md documentation check
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.architect import scan_contention
from fractalpus.architect.strangler_planner import plan_strangler_split
from fractalpus.polyglot_onboard import preview_onboarding

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_quick_onboard_repo():
    script_path = REPO_ROOT / "scripts" / "quick_onboard.py"
    spec = importlib.util.spec_from_file_location("_test_quick_onboard", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.quick_onboard_repo


quick_onboard_repo = _load_quick_onboard_repo()


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def _run_cli(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=30,
    )


def _run_fractalpus_cli(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "fractalpus_cli.py"), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=30,
    )


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and ".git" not in p.parts
    }


def _make_python_god_file(n_defs: int = 24) -> str:
    lines = ['"""Monolithic Python dispatch hub."""', ""]
    for i in range(n_defs):
        lines.extend(
            [
                f"def handle_action_{i}(payload: dict) -> dict:",
                f'    if payload.get("kind") == "action_{i}":',
                f'        return {{"ok": True, "handler": {i}}}',
                '    return {"ok": False}',
                "",
            ]
        )
    lines.extend(
        [
            "def dispatch(command: str, payload: dict) -> dict:",
            '    if command == "cmd_0":',
            "        return handle_action_0(payload)",
        ]
    )
    for i in range(1, min(n_defs, 12)):
        lines.extend(
            [
                f'    elif command == "cmd_{i}":',
                f"        return handle_action_{i}(payload)",
            ]
        )
    lines.extend(['    return {"ok": False}', ""])
    return "\n".join(lines)


def _make_ts_god_file(n_defs: int = 24) -> str:
    lines = ["// Monolithic TypeScript router hub", ""]
    for i in range(n_defs):
        lines.extend(
            [
                f"export function handleRoute{i}(req: any): any {{",
                f'  return {{ ok: true, route: "{i}", req }};',
                "}",
                "",
            ]
        )
    lines.append("export function dispatchRouter(name: string, req: any): any {")
    lines.append("  switch (name) {")
    for i in range(min(n_defs, 12)):
        lines.append(f'    case "r{i}": return handleRoute{i}(req);')
    lines.extend(["    default: return { ok: false };", "  }", "}", ""])
    return "\n".join(lines)


def _make_rust_god_file(n_defs: int = 24) -> str:
    lines = ["// Monolithic Rust dispatch hub", ""]
    for i in range(n_defs):
        lines.extend(
            [
                f"pub fn handle_cmd_{i}(input: &str) -> bool {{",
                f'    input == "cmd_{i}"',
                "}",
                "",
            ]
        )
    lines.append("pub fn dispatch(cmd: &str) -> bool {")
    lines.append("    match cmd {")
    for i in range(min(n_defs, 12)):
        lines.append(f'        "cmd_{i}" => handle_cmd_{i}(cmd),')
    lines.extend(["        _ => false,", "    }", "}", ""])
    return "\n".join(lines)


def _make_go_god_file(n_defs: int = 24) -> str:
    lines = ["package main", "", "// Monolithic Go dispatch hub", ""]
    for i in range(n_defs):
        lines.extend(
            [
                f"func HandleOp{i}(name string) bool {{",
                f'    return name == "op_{i}"',
                "}",
                "",
            ]
        )
    lines.append("func Dispatch(name string) bool {")
    lines.append("    switch name {")
    for i in range(min(n_defs, 12)):
        lines.extend([f'    case "op_{i}":', f"        return HandleOp{i}(name)"])
    lines.extend(["    default:", "        return false", "    }", "}", ""])
    return "\n".join(lines)


def _build_polyglot_repo(root: Path, *, with_git: bool = True) -> Path:
    """Create a real polyglot repo with planted god-files in Py/TS/Rust/Go and small helpers."""
    (root / "app").mkdir(parents=True, exist_ok=True)
    (root / "web").mkdir(parents=True, exist_ok=True)
    (root / "crates" / "core" / "src").mkdir(parents=True, exist_ok=True)
    (root / "cmd" / "server").mkdir(parents=True, exist_ok=True)

    # Planted god-files in all 4 languages
    py_god = root / "app" / "router_hub.py"
    ts_god = root / "web" / "routes_hub.ts"
    rs_god = root / "crates" / "core" / "src" / "handlers.rs"
    go_god = root / "cmd" / "server" / "dispatch.go"

    py_god.write_text(_make_python_god_file(), encoding="utf-8")
    ts_god.write_text(_make_ts_god_file(), encoding="utf-8")
    rs_god.write_text(_make_rust_god_file(), encoding="utf-8")
    go_god.write_text(_make_go_god_file(), encoding="utf-8")

    # Small modular helper files that import the god-files to create fan-in
    (root / "app" / "helper_a.py").write_text(
        "from app.router_hub import dispatch\n\ndef run_a(x):\n    return dispatch('cmd_0', x)\n",
        encoding="utf-8",
    )
    (root / "app" / "helper_b.py").write_text(
        "from app.router_hub import dispatch\n\ndef run_b(x):\n    return dispatch('cmd_1', x)\n",
        encoding="utf-8",
    )
    (root / "web" / "client_a.ts").write_text(
        "import { dispatchRouter } from './routes_hub';\nexport const callA = (r: any) => dispatchRouter('r0', r);\n",
        encoding="utf-8",
    )
    (root / "crates" / "core" / "src" / "util.rs").write_text(
        "use crate::handlers::dispatch;\npub fn ping() -> bool { dispatch(\"cmd_0\") }\n",
        encoding="utf-8",
    )
    (root / "cmd" / "server" / "leaf.go").write_text(
        "package main\n\nfunc leaf() bool { return true }\n",
        encoding="utf-8",
    )

    if with_git:
        _run_git(root, "init")
        _run_git(root, "config", "user.email", "test@example.com")
        _run_git(root, "config", "user.name", "Test User")
        _run_git(root, "add", ".")
        _run_git(root, "commit", "-m", "initial polyglot scaffold")

        # Multi-file co-modification commits touching the god-files together
        for i in range(3):
            with py_god.open("a", encoding="utf-8") as f:
                f.write(f"# touch {i}\n")
            with ts_god.open("a", encoding="utf-8") as f:
                f.write(f"// touch {i}\n")
            with rs_god.open("a", encoding="utf-8") as f:
                f.write(f"// touch {i}\n")
            with go_god.open("a", encoding="utf-8") as f:
                f.write(f"// touch {i}\n")
            _run_git(root, "add", ".")
            _run_git(root, "commit", "-m", f"co-mod round {i}")

    return root


# ---------------------------------------------------------------------------
# (a) Polyglot Temp Repo, Non-Git Fallback, Empty Temp Dir
# ---------------------------------------------------------------------------


def test_polyglot_radar_detects_all_four_languages(tmp_path: Path) -> None:
    repo = _build_polyglot_repo(tmp_path / "polyglot", with_git=True)
    report = scan_contention(repo, top_n=10)

    assert 0 <= report["swarm_parallelism_score"] <= 100
    assert report["parallelism_band"] in {"high", "moderate", "contended"}
    assert report["git_available"] is True
    assert report["files_scanned"] >= 9

    top_locks = report["top_locks"]
    assert len(top_locks) >= 4
    top_langs = {lock["language"] for lock in top_locks[:4]}
    assert {"python", "typescript", "rust", "go"} == top_langs

    god_paths = {
        "app/router_hub.py",
        "web/routes_hub.ts",
        "crates/core/src/handlers.rs",
        "cmd/server/dispatch.go",
    }
    lock_scores = {lock["path"]: lock["contention_score"] for lock in top_locks}
    for g in god_paths:
        assert g in lock_scores, f"Missing planted god-file {g} in top_locks"
        for h in ("app/helper_a.py", "web/client_a.ts", "crates/core/src/util.rs", "cmd/server/leaf.go"):
            if h in lock_scores:
                assert lock_scores[g] > lock_scores[h]

    # Recommendation with suggested_cells must be present on top lock
    rec = top_locks[0].get("recommendation")
    assert isinstance(rec, dict)
    assert isinstance(rec.get("suggested_cells"), list)
    assert len(rec["suggested_cells"]) > 0


def test_radar_graceful_fallback_without_git(tmp_path: Path) -> None:
    repo = _build_polyglot_repo(tmp_path / "no_git", with_git=False)
    proc = _run_cli(REPO_ROOT, "fractalpus.architect", "scan", "--repo", str(repo), "--json")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["git_available"] is False
    assert report["files_scanned"] >= 4
    top_langs = {lock["language"] for lock in report["top_locks"][:4]}
    assert {"python", "typescript", "rust", "go"} == top_langs


def test_radar_empty_temp_dir(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    proc = _run_cli(REPO_ROOT, "fractalpus.architect", "scan", "--repo", str(empty), "--json")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["files_scanned"] == 0
    assert report["swarm_parallelism_score"] == 100
    assert report["top_locks"] == []


# ---------------------------------------------------------------------------
# (b) Strangler-Fig Planner & Safe Executor
# ---------------------------------------------------------------------------


def test_strangler_plan_produces_disjoint_cells(tmp_path: Path) -> None:
    repo = _build_polyglot_repo(tmp_path / "plan_repo", with_git=True)
    proc = _run_cli(
        REPO_ROOT,
        "fractalpus.architect",
        "plan",
        "app/router_hub.py",
        "--repo",
        str(repo),
        "--json",
    )
    assert proc.returncode == 0, proc.stderr
    plan = json.loads(proc.stdout)
    assert plan["safety_checks"]["disjoint_cell_globs"] is True
    assert isinstance(plan.get("cells"), list) and len(plan["cells"]) >= 1
    assert plan.get("registration_contract")
    assert plan.get("facade_exports") is not None
    assert plan.get("rollback_strategy")


def test_modularize_dry_run_makes_zero_disk_writes(tmp_path: Path) -> None:
    repo = _build_polyglot_repo(tmp_path / "dry_run_repo", with_git=True)
    before = _snapshot_tree(repo)
    proc = _run_cli(
        REPO_ROOT,
        "fractalpus.architect",
        "modularize",
        "--repo",
        str(repo),
        "--dry-run",
        "--json",
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["dry_run"] is True
    assert payload["ok"] is True
    assert _snapshot_tree(repo) == before


def test_modularize_apply_blocked_on_dirty_worktree(tmp_path: Path) -> None:
    repo = _build_polyglot_repo(tmp_path / "dirty_repo", with_git=True)
    (repo / "UNCOMMITTED.txt").write_text("dirty\n", encoding="utf-8")
    proc = _run_cli(
        REPO_ROOT,
        "fractalpus.architect",
        "modularize",
        "--repo",
        str(repo),
        "--apply",
        "--json",
    )
    assert proc.returncode == 2
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["blocked_reason"] == "dirty_worktree"


# ---------------------------------------------------------------------------
# (c) Self-Host Dogfood on this Worktree
# ---------------------------------------------------------------------------


def test_self_host_dogfood_scan_fast_and_real() -> None:
    started = time.perf_counter()
    proc = _run_cli(REPO_ROOT, "fractalpus.architect", "scan", "--repo", ".", "--json")
    elapsed = time.perf_counter() - started
    assert proc.returncode == 0, proc.stderr
    assert elapsed < 10.0, f"Self-host scan subprocess took {elapsed:.2f}s"
    report = json.loads(proc.stdout)
    assert report["elapsed_ms"] < 5000.0, f"Self-host scan elapsed_ms={report['elapsed_ms']}ms (limit 5000ms)"
    assert 0 <= report["swarm_parallelism_score"] <= 100
    assert report["files_scanned"] > 0
    assert len(report["top_locks"]) > 0


# ---------------------------------------------------------------------------
# (d) Onboarding Integration
# ---------------------------------------------------------------------------


def test_preview_onboarding_includes_contention_radar(tmp_path: Path) -> None:
    repo = _build_polyglot_repo(tmp_path / "onboard_poly", with_git=True)
    result = preview_onboarding(repo)
    assert "contention_radar" in result
    radar = result["contention_radar"]
    assert "swarm_parallelism_score" in radar
    assert "top_locks" in radar


def test_preview_onboarding_empty_cold_repo_no_false_warns(tmp_path: Path) -> None:
    empty = tmp_path / "cold_empty"
    empty.mkdir()
    result = preview_onboarding(empty)
    assert "contention_radar" in result
    radar = result["contention_radar"]
    assert radar["swarm_parallelism_score"] == 100
    assert radar["top_locks"] == []
    warns = [str(w) for w in result.get("warnings", [])]
    assert not any("WARN" in w.upper() for w in warns)


def test_quick_onboard_dry_run_includes_radar_and_no_writes(tmp_path: Path) -> None:
    repo = _build_polyglot_repo(tmp_path / "quick_dry", with_git=True)
    before = _snapshot_tree(repo)
    result = quick_onboard_repo(repo, dry_run=True)
    assert "contention_radar" in result
    assert _snapshot_tree(repo) == before


# ---------------------------------------------------------------------------
# (e) /exorcise --modularize Integration & SKILL.md check
# ---------------------------------------------------------------------------


def test_exorcist_modularize_dry_run_json(tmp_path: Path) -> None:
    repo = _build_polyglot_repo(tmp_path / "exorcise_repo", with_git=True)
    proc = _run_cli(
        REPO_ROOT,
        "fractalpus.exorcist",
        "--repo",
        str(repo),
        "--modularize",
        "--dry-run",
        "--json",
    )
    assert proc.returncode == 0, proc.stderr
    payload: dict[str, Any] = json.loads(proc.stdout)
    assert "modularize_plan" in payload
    mod = payload["modularize_plan"]
    assert "swarm_parallelism_score" in mod
    assert "top_locks" in mod
    assert "plans" in mod
    assert mod["dry_run"] is True


def test_exorcise_skill_documents_modularize_and_dry_run() -> None:
    skill_md = (REPO_ROOT / "skills" / "exorcise" / "SKILL.md").read_text(encoding="utf-8")
    assert "--modularize" in skill_md
    assert "--dry-run" in skill_md


# ---------------------------------------------------------------------------
# (f) fractalpus architect CLI Cell Dispatch, Fan-In & Domain Clustering
# ---------------------------------------------------------------------------


def test_architect_cli_help() -> None:
    proc = _run_fractalpus_cli(REPO_ROOT, "architect", "--help")
    assert proc.returncode == 0, proc.stderr
    assert "usage: fractalpus architect" in proc.stdout


def test_architect_cli_scan_and_default_plan_dispatch(tmp_path: Path) -> None:
    repo = _build_polyglot_repo(tmp_path / "cli_dispatch", with_git=True)

    scan_proc = _run_fractalpus_cli(REPO_ROOT, "architect", "scan", "--repo", str(repo), "--json")
    assert scan_proc.returncode == 0, scan_proc.stderr
    scan_report = json.loads(scan_proc.stdout)
    top_locks = scan_report["top_locks"]
    assert len(top_locks) >= 1
    rec_cmd = top_locks[0]["recommendation"]["command"]
    assert rec_cmd.startswith("fractalpus architect plan ")

    plan_proc = _run_fractalpus_cli(REPO_ROOT, "architect", "plan", "--repo", str(repo), "--json")
    assert plan_proc.returncode == 0, plan_proc.stderr
    plan = json.loads(plan_proc.stdout)
    assert plan["target_file"] == top_locks[0]["path"]
    assert plan["safety_checks"]["disjoint_cell_globs"] is True


def test_architect_cli_plan_empty_dir_fails_cleanly(tmp_path: Path) -> None:
    empty = tmp_path / "empty_plan_dir"
    empty.mkdir()
    proc = _run_fractalpus_cli(REPO_ROOT, "architect", "plan", "--repo", str(empty), "--json")
    assert proc.returncode == 2
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False


def test_python_import_fan_in_counts_distinct_importers(tmp_path: Path) -> None:
    repo = tmp_path / "fanin_repo"
    app = repo / "app"
    app.mkdir(parents=True)

    (app / "router_hub.py").write_text(
        "def dispatch(name: str) -> str:\n    return name\n",
        encoding="utf-8",
    )
    (app / "imp_plain.py").write_text(
        "from app import router_hub\n\ndef f():\n    return router_hub.dispatch('a')\n",
        encoding="utf-8",
    )
    (app / "imp_alias.py").write_text(
        "from app import router_hub as rh\n\ndef g():\n    return rh.dispatch('b')\n",
        encoding="utf-8",
    )
    (app / "imp_importlib.py").write_text(
        "import importlib\n\ndef load_hub():\n    return importlib.import_module('app.router_hub')\n",
        encoding="utf-8",
    )
    (app / "imp_multiline.py").write_text(
        "from app import (\n    router_hub,\n)\n\ndef h():\n    return router_hub.dispatch('c')\n",
        encoding="utf-8",
    )

    report = scan_contention(repo, top_n=10)
    locks_by_path = {lock["path"]: lock for lock in report["top_locks"]}
    assert "app/router_hub.py" in locks_by_path
    assert locks_by_path["app/router_hub.py"]["import_fan_in"] >= 3


def test_domain_prefix_clustering_groups_families_disjointly(tmp_path: Path) -> None:
    repo = tmp_path / "cluster_repo"
    app = repo / "app"
    app.mkdir(parents=True)

    cul_funcs = ["cmd_cul_a", "cmd_cul_b", "cmd_cul_c"]
    hands_funcs = ["cmd_hands_a", "cmd_hands_b", "cmd_hands_c"]
    ungrouped = ["get_alpha", "set_beta", "run_gamma", "parse_delta", "build_epsilon", "format_zeta"]
    all_names = cul_funcs + hands_funcs + ungrouped

    lines = ['"""CLI module with cohesive domain command families."""', ""]
    for name in all_names:
        lines.extend([f"def {name}(x):", "    return x", ""])
    (app / "mega_cli.py").write_text("\n".join(lines), encoding="utf-8")

    plan = plan_strangler_split("app/mega_cli.py", repo_path=repo)
    assert plan["safety_checks"]["disjoint_cell_globs"] is True

    cells = plan["cells"]
    cul_cells = [c for c in cells if "cul" in c["cell_name"]]
    hands_cells = [c for c in cells if "hands" in c["cell_name"]]
    assert len(cul_cells) >= 1
    assert len(hands_cells) >= 1
    assert set(cul_funcs).issubset(set(cul_cells[0]["symbols"]))
    assert set(hands_funcs).issubset(set(hands_cells[0]["symbols"]))

    seen: list[str] = [sym for cell in cells for sym in cell["symbols"]]
    assert len(seen) == len(set(seen)), f"Duplicate symbols across cells: {seen}"
    assert set(seen) == set(all_names)


def test_single_class_monolith_splits_into_disjoint_method_cells(tmp_path: Path) -> None:
    repo = tmp_path / "single_class_repo"
    app = repo / "app"
    app.mkdir(parents=True)

    lines = ['"""Single large class monolith."""', "", "class MegaService:"]
    method_names = [
        "__init__",
        "load_state",
        "save_state",
        "validate_input",
        "execute_step",
        "emit_report",
        "cleanup_temp",
        "rollback_all",
    ]
    for name in method_names:
        lines.extend([f"    def {name}(self, value):", "        x = value"])
        # Pad to exceed 200 LOC total across the single class
        for k in range(25):
            lines.append(f"        # padding line {k} for {name}")
        lines.extend(["        return x", ""])
    (app / "mega_service.py").write_text("\n".join(lines), encoding="utf-8")

    plan = plan_strangler_split("app/mega_service.py", repo_path=repo)
    assert plan["lines"] >= 200
    assert plan["safety_checks"]["disjoint_cell_globs"] is True

    cells = plan["cells"]
    assert len(cells) >= 2, f"Expected >= 2 cells for single-class monolith, got {len(cells)}"

    # Verify disjoint line ranges across cells
    ranges = sorted((c["start_line"], c["end_line"]) for c in cells)
    for (s1, e1), (s2, e2) in zip(ranges, ranges[1:]):
        assert e1 < s2, f"Overlapping cell line ranges: {(s1, e1)} and {(s2, e2)}"

    seen = [sym for cell in cells for sym in cell["symbols"]]
    assert len(seen) == len(set(seen))
    assert set(seen) == {f"MegaService.{m}" for m in method_names}


def test_scan_and_plan_share_method_group_split_for_single_class_monolith(tmp_path: Path) -> None:
    """Issue #2071: architect scan --json and plan --json emit identical disjoint method-group cells."""
    repo = tmp_path / "monolith_router_repo"
    app = repo / "app"
    app.mkdir(parents=True)

    lines = ['"""630-LOC single-class monolith router."""', "", "class MonolithRouter:"]
    method_names = [f"_handle_op_{i}" for i in range(9)]
    for name in method_names:
        lines.extend([f"    def {name}(self, payload):", "        result = dict(payload)"])
        for k in range(66):
            lines.append(f"        # handler logic line {k} for {name}")
        lines.extend(["        return result", ""])
    (app / "monolith_router.py").write_text("\n".join(lines), encoding="utf-8")

    scan_proc = _run_fractalpus_cli(REPO_ROOT, "architect", "scan", "--repo", str(repo), "--json")
    assert scan_proc.returncode == 0, scan_proc.stderr
    scan_report = json.loads(scan_proc.stdout)
    lock = next(l for l in scan_report["top_locks"] if l["path"] == "app/monolith_router.py")
    scan_cells = lock["recommendation"]["suggested_cells"]

    plan_proc = _run_fractalpus_cli(
        REPO_ROOT, "architect", "plan", "app/monolith_router.py", "--repo", str(repo), "--json"
    )
    assert plan_proc.returncode == 0, plan_proc.stderr
    plan_report = json.loads(plan_proc.stdout)
    plan_cells = plan_report["cells"]

    assert len(plan_cells) == 3
    assert len(scan_cells) == len(plan_cells)
    assert [c["cell_name"] for c in scan_cells] == [c["cell_name"] for c in plan_cells]
    assert [c["symbols"] for c in scan_cells] == [c["symbols"] for c in plan_cells]
    assert [c["est_lines"] for c in scan_cells] == [c["est_lines"] for c in plan_cells]

