"""Behavioral tests for R47.4 Auto-Shatter Wave Compiler.

Tests ``fractalpus.architect.compile_parallel_wave`` and
``python -m fractalpus.architect wave-compile`` end-to-end against real
multi-language fixtures, Stage-0 Strangler-Fig pre-split lanes, AST-disjoint
micro-lane shattering, board/bus schema validators, and real capability ledger
recording.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.architect import (
    compile_parallel_wave,
    format_wave_compile_summary,
    partition_epic_wave,
)
from fractalpus.bus import resolve_org_bus

WORKTREE_ROOT = Path(__file__).resolve().parents[1]


def _load_script_module(name: str, rel_path: str):
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, WORKTREE_ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_gh_board = _load_script_module("scripts.gh_board", "scripts/gh_board.py")
_org_bus = resolve_org_bus()
find_epic_glob_overlaps = _gh_board.find_epic_glob_overlaps
validate_wave_plan = _gh_board.validate_wave_plan
_validate_launch_manifest_schema = _org_bus._validate_launch_manifest_schema


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _build_monolith_python(line_target: int = 3050) -> str:
    """Generate a real ~3,050-LOC Python monolith with classes and functions."""
    lines: list[str] = [
        '"""Monolithic core engine slated for Stage-0 Strangler-Fig splitting."""',
        "",
        "from __future__ import annotations",
        "",
        "",
        "class MonolithEngine:",
        '    """Oversized dispatch hub with many independent responsibilities."""',
        "",
        "    def __init__(self, seed: int = 0) -> None:",
        "        self.seed = seed",
        "",
    ]
    idx = 0
    while len(lines) < line_target - 12:
        lines.extend(
            [
                f"    def compute_stage_{idx}(self, value: int) -> int:",
                f'        """Compute stage {idx} transform."""',
                f"        step_a = value + {idx}",
                f"        step_b = (step_a * 3) ^ {idx % 17}",
                "        return step_b + self.seed",
                "",
            ]
        )
        idx += 1

    lines.extend(
        [
            "def engine_step_0(value: int) -> int:",
            "    return MonolithEngine().compute_stage_0(value)",
            "",
        ]
    )
    return "\n".join(lines) + "\n"


def _create_polyglot_monolith_fixture(root: Path) -> Path:
    """Create a 60+-file polyglot repo with a 3,000-LOC god-file, barrels, and dependents."""
    repo = root / "polyglot_monolith_repo"
    repo.mkdir(parents=True, exist_ok=True)

    # 1. 3,000+-LOC god-file
    _write_text(repo / "src" / "core" / "monolith_engine.py", _build_monolith_python(3050))

    # 2. Dependent files importing the god-file
    _write_text(
        repo / "src" / "consumers" / "engine_driver.py",
        (
            "from src.core.monolith_engine import MonolithEngine\n\n"
            "def run_driver(x: int) -> int:\n"
            "    return MonolithEngine(seed=1).compute_stage_0(x)\n"
        ),
    )
    _write_text(
        repo / "src" / "consumers" / "engine_metrics.py",
        (
            "from src.core.monolith_engine import engine_step_0\n\n"
            "def collect_metric(x: int) -> int:\n"
            "    return engine_step_0(x)\n"
        ),
    )

    # 3. Python package with barrel __init__.py + 15 independent leaf modules
    py_exports: list[str] = []
    for i in range(1, 16):
        mod_name = f"mod_{i:02d}"
        _write_text(
            repo / "src" / "py_pkg" / f"{mod_name}.py",
            f"def compute_{mod_name}(n: int) -> int:\n    return n + {i}\n",
        )
        py_exports.append(f"from .{mod_name} import compute_{mod_name}")
    _write_text(repo / "src" / "py_pkg" / "__init__.py", "\n".join(py_exports) + "\n")

    # 4. TypeScript package with barrel index.ts + 15 independent leaf modules
    ts_exports: list[str] = []
    for i in range(1, 16):
        comp_name = f"comp_{i:02d}"
        _write_text(
            repo / "src" / "ts_pkg" / f"{comp_name}.ts",
            f"export function render_{comp_name}(x: number): number {{\n  return x + {i};\n}}\n",
        )
        ts_exports.append(f'export {{ render_{comp_name} }} from "./{comp_name}";')
    _write_text(repo / "src" / "ts_pkg" / "index.ts", "\n".join(ts_exports) + "\n")

    # 5. Rust independent leaf files (10)
    for i in range(1, 11):
        _write_text(
            repo / "src" / "rust_pkg" / f"worker_{i:02d}.rs",
            f"pub fn worker_{i:02d}(v: i32) -> i32 {{\n    v + {i}\n}}\n",
        )

    # 6. Go independent leaf files (10)
    for i in range(1, 11):
        _write_text(
            repo / "src" / "go_pkg" / f"svc_{i:02d}.go",
            f"package gopkg\n\nfunc Svc{i:02d}(v int) int {{\n\treturn v + {i}\n}}\n",
        )

    # 7. GDScript independent leaf files (8)
    for i in range(1, 9):
        _write_text(
            repo / "src" / "godot_pkg" / f"entity_{i:02d}.gd",
            f"extends Node\n\nfunc tick_{i:02d}(delta: float) -> float:\n\treturn delta * {i}.0\n",
        )

    # 8. Blood independent leaf files (8)
    for i in range(1, 9):
        _write_text(
            repo / "src" / "blood_pkg" / f"effect_{i:02d}.blood",
            f"fn effect_{i:02d}(x: i32) -> i32 {{\n    x + {i}\n}}\n",
        )

    return repo


def _collect_lane_files(lane: dict[str, Any]) -> set[str]:
    files = lane.get("files") or lane.get("owned_files") or []
    return {str(f).replace("\\", "/") for f in files}


def test_polyglot_60plus_monolith_auto_shatter_wave_compile(tmp_path: Path) -> None:
    """Full behavioral test of compile_parallel_wave on a 60+-file polyglot monolith."""
    fixture = _create_polyglot_monolith_fixture(tmp_path)
    output_dir = tmp_path / "wave_out"

    report = compile_parallel_wave(
        fixture,
        epic_description="Auto-shatter polyglot monolith into disjoint parallel micro-lanes",
        granularity="micro",
        output_dir=output_dir,
        emit_ledger=True,
    )

    assert report["ok"] is True
    assert report["file_count"] >= 60
    assert report["disjoint_verified"] is True
    assert report["overlap_count"] == 0

    # All 6 languages discovered
    languages = report["languages"]
    assert isinstance(languages, dict)
    assert len(languages) >= 6

    # Stage-0 Strangler lane emitted FIRST for the 3,000-LOC god-file
    stage0_lanes = report["stage0_strangler_lanes"]
    assert len(stage0_lanes) >= 1
    monolith_stage0 = [
        lane
        for lane in stage0_lanes
        if "src/core/monolith_engine.py" in _collect_lane_files(lane)
        or str(lane.get("target_file", "")).replace("\\", "/") == "src/core/monolith_engine.py"
    ]
    assert len(monolith_stage0) == 1
    s0 = monolith_stage0[0]
    assert s0["stage"] == 0
    assert s0["is_stage0_strangler_lane"] is True
    assert "fractalpus architect apply" in str(s0.get("architect_apply_command", ""))
    assert "monolith_engine.py" in str(s0.get("architect_apply_command", ""))
    s0_slot = s0["slot"]

    # Dependent micro-lanes list the Stage-0 slot in depends_on
    micro_lanes = report["micro_lanes"]
    assert report["micro_lane_count"] >= 30
    assert len(micro_lanes) >= 30

    dependent_targets = {
        "src/consumers/engine_driver.py",
        "src/consumers/engine_metrics.py",
    }
    found_dependents: set[str] = set()
    for lane in micro_lanes:
        lane_files = _collect_lane_files(lane)
        hit = lane_files & dependent_targets
        if hit:
            found_dependents.update(hit)
            assert s0_slot in (lane.get("depends_on") or []), (
                f"Dependent lane {lane.get('slot')} for {hit} missing Stage-0 dep {s0_slot}"
            )
    assert found_dependents == dependent_targets

    # Strict pairwise disjointness across ALL lanes (Stage-0 + micro-lanes)
    all_lanes = list(stage0_lanes) + list(micro_lanes)
    seen_files: dict[str, str] = {}
    for lane in all_lanes:
        slot = lane["slot"]
        for rel_file in _collect_lane_files(lane):
            assert rel_file not in seen_files, (
                f"File {rel_file} owned by both {seen_files[rel_file]} and {slot}"
            )
            seen_files[rel_file] = slot

    # Barrel files must NOT collapse independent leaf modules into a single blob
    py_leaf_slots = {
        lane["slot"]
        for lane in micro_lanes
        if any(f.startswith("src/py_pkg/mod_") for f in _collect_lane_files(lane))
    }
    ts_leaf_slots = {
        lane["slot"]
        for lane in micro_lanes
        if any(f.startswith("src/ts_pkg/comp_") for f in _collect_lane_files(lane))
    }
    assert len(py_leaf_slots) >= 10, f"py_pkg barrel collapsed leaves into {len(py_leaf_slots)} lanes"
    assert len(ts_leaf_slots) >= 10, f"ts_pkg barrel collapsed leaves into {len(ts_leaf_slots)} lanes"

    # Squad auto-binding: 0 warnings and all lanes bound
    squad_summary = report["squad_binding_summary"]
    assert squad_summary["warning_count"] == 0
    assert squad_summary["total_bound"] == report["lane_count"]

    # Board apply plan passes gh_board validators
    board_plan = report["board_apply_plan"]
    assert validate_wave_plan(board_plan) == []
    assert find_epic_glob_overlaps(board_plan) == []

    # Bus launch manifest passes org_bus schema validator and uses unlimited parallelism
    bus_manifest = report["bus_launch_manifest"]
    assert _validate_launch_manifest_schema(bus_manifest) is None
    assert bus_manifest["metadata"]["parallelism_mode"] == "unlimited"

    # Stage-0 lane emitted FIRST in bus launch manifest conversations
    conversations = bus_manifest.get("conversations") or []
    assert len(conversations) == len(all_lanes)
    assert conversations[0].get("slot") == s0_slot or s0_slot in str(conversations[0])
    assert conversations[0]["is_stage0_strangler_lane"] is True
    assert "architect_apply_command" in conversations[0]
    assert "brief_file" in conversations[0]
    assert "brief_markdown" in conversations[0]
    assert "speciated_squad" in conversations[0]
    assert "voi_priority" in conversations[0]

    summary = format_wave_compile_summary(report)
    assert "Wave Compile Summary (micro)" in summary
    assert "Disjoint: OK" in summary

    # Disk artifacts written cleanly when output_dir is given
    board_plan_path = output_dir / "board_apply_plan.json"
    bus_manifest_path = output_dir / "bus_launch_manifest.json"
    report_path = output_dir / "wave_compile_report.json"
    briefs_dir = output_dir / "briefs"

    assert board_plan_path.is_file()
    assert bus_manifest_path.is_file()
    assert report_path.is_file()
    assert briefs_dir.is_dir()

    disk_board = json.loads(board_plan_path.read_text(encoding="utf-8"))
    disk_bus = json.loads(bus_manifest_path.read_text(encoding="utf-8"))
    disk_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert validate_wave_plan(disk_board) == []
    assert _validate_launch_manifest_schema(disk_bus) is None
    assert disk_report["ok"] is True

    for lane in all_lanes:
        brief_file = briefs_dir / f"{lane['slot']}.md"
        assert brief_file.is_file(), f"Missing brief for slot {lane['slot']}"
        content = brief_file.read_text(encoding="utf-8").strip()
        assert len(content) > 20

    # Real capability ledger records BOTH invoked and effective events linked via execution_id & parent_event_id
    ledger_path = fixture / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    events = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    wc_events = [e for e in events if e.get("capability_id") == "architect.wave_compile"]
    invoked_events = [e for e in wc_events if e.get("state") == "invoked"]
    effective_events = [e for e in wc_events if e.get("state") == "effective"]
    assert len(invoked_events) >= 1
    assert len(effective_events) >= 1

    inv = invoked_events[-1]
    eff = effective_events[-1]
    assert inv.get("execution_id")
    assert eff.get("execution_id") == inv["execution_id"]
    assert eff.get("parent_event_id") == inv.get("event_id")


def test_cli_wave_compile_e2e(tmp_path: Path) -> None:
    """E2E CLI invocation of `python -m fractalpus.architect wave-compile`."""
    fixture = _create_polyglot_monolith_fixture(tmp_path)
    out = tmp_path / "cli_out"
    bp = tmp_path / "custom" / "board_plan.json"
    bm = tmp_path / "custom" / "bus_manifest.json"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.architect",
            "wave-compile",
            str(fixture),
            "--output-dir",
            str(out),
            "--board-plan-out",
            str(bp),
            "--bus-manifest-out",
            str(bm),
            "--json",
        ],
        cwd=str(WORKTREE_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, f"CLI failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["disjoint_verified"] is True
    assert payload["stage0_strangler_count"] >= 1
    assert payload["micro_lane_count"] >= 30

    assert bp.is_file()
    assert bm.is_file()
    assert (out / "board_apply_plan.json").is_file()
    assert (out / "bus_launch_manifest.json").is_file()
    assert (out / "wave_compile_report.json").is_file()

    assert validate_wave_plan(json.loads(bp.read_text(encoding="utf-8"))) == []
    assert find_epic_glob_overlaps(json.loads(bp.read_text(encoding="utf-8"))) == []
    assert _validate_launch_manifest_schema(json.loads(bm.read_text(encoding="utf-8"))) is None


def test_granularity_micro_vs_cluster(tmp_path: Path) -> None:
    """Micro granularity produces finer-grained lanes than cluster on multi-file directories."""
    repo = tmp_path / "multi_dir_repo"
    for pkg in ("alpha", "beta", "gamma"):
        for i in range(1, 7):
            _write_text(
                repo / "src" / pkg / f"leaf_{i:02d}.py",
                f"def fn_{pkg}_{i:02d}(x: int) -> int:\n    return x + {i}\n",
            )

    cluster_report = compile_parallel_wave(repo, granularity="cluster", emit_ledger=False)
    micro_report = compile_parallel_wave(repo, granularity="micro", emit_ledger=False)

    assert cluster_report["ok"] is True
    assert micro_report["ok"] is True
    assert cluster_report["disjoint_verified"] is True
    assert micro_report["disjoint_verified"] is True
    assert micro_report["micro_lane_count"] > cluster_report["micro_lane_count"]


def test_no_ledger_disables_capability_ledger_recording(tmp_path: Path) -> None:
    """emit_ledger=False and --no-ledger skip .ops/capability_ledger.jsonl."""
    repo = tmp_path / "no_ledger_repo"
    _write_text(repo / "src" / "a.py", "def a() -> int:\n    return 1\n")
    _write_text(repo / "src" / "b.py", "def b() -> int:\n    return 2\n")

    report = compile_parallel_wave(repo, emit_ledger=False)
    assert report["ok"] is True
    assert report["capability_ledger_receipt"]["recorded"] is False
    assert not (repo / ".ops" / "capability_ledger.jsonl").exists()

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.architect",
            "wave-compile",
            str(repo),
            "--no-ledger",
            "--json",
        ],
        cwd=str(WORKTREE_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"CLI --no-ledger failed:\n{proc.stderr}"
    cli_payload = json.loads(proc.stdout)
    assert cli_payload["capability_ledger_receipt"]["recorded"] is False
    assert not (repo / ".ops" / "capability_ledger.jsonl").exists()


def test_empty_repo_handling(tmp_path: Path) -> None:
    """Empty repo produces a valid empty wave plan and launch manifest."""
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir(parents=True, exist_ok=True)

    report = compile_parallel_wave(empty_repo, emit_ledger=False)
    assert report["ok"] is True
    assert report["file_count"] == 0
    assert report["lane_count"] == 0
    assert report["disjoint_verified"] is True
    assert report["overlap_count"] == 0
    assert report["capability_ledger_receipt"]["recorded"] is False
    assert validate_wave_plan(report["board_apply_plan"]) == []
    assert find_epic_glob_overlaps(report["board_apply_plan"]) == []
    bus_manifest = report["bus_launch_manifest"]
    assert bus_manifest["conversations"] == []
    assert bus_manifest["metadata"]["parallelism_mode"] == "unlimited"
    schema_err = _validate_launch_manifest_schema(bus_manifest)
    assert schema_err is not None and "non-empty list" in str(schema_err.get("error", ""))


def test_partition_epic_wave_micro_granularity(tmp_path: Path) -> None:
    """partition_epic_wave supports granularity='micro' without directory collapse."""
    repo = tmp_path / "partition_micro_repo"
    for pkg in ("one", "two"):
        for i in range(1, 6):
            _write_text(
                repo / "src" / pkg / f"item_{i:02d}.py",
                f"def item_{pkg}_{i:02d}(x: int) -> int:\n    return x + {i}\n",
            )

    cluster_res = partition_epic_wave(repo, granularity="cluster")
    micro_res = partition_epic_wave(repo, granularity="micro")

    assert cluster_res["granularity"] == "cluster"
    assert micro_res["granularity"] == "micro"
    assert cluster_res["disjoint_verified"] is True
    assert micro_res["disjoint_verified"] is True
    assert micro_res["lane_count"] > cluster_res["lane_count"]
