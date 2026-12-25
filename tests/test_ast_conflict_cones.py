"""Behavioral tests for Polyglot Symbol-Level AST Conflict Cone Predictor (#2079)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.architect.ast_conflict_cones import (
    analyze_conflict_cones,
    build_symbol_graph,
    format_conflict_cones_summary,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_python_hidden_semantic_collision_with_disjoint_globs(tmp_path: Path) -> None:
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(
        tmp_path / "pkg" / "pricing.py",
        "TAX_RATE = 0.08\n\ndef calculate_tax(amount: float) -> float:\n    return amount * TAX_RATE\n",
    )
    _write(
        tmp_path / "pkg" / "checkout.py",
        "from pkg.pricing import calculate_tax\n\ndef total_with_tax(x: float) -> float:\n    return x + calculate_tax(x)\n",
    )

    report = analyze_conflict_cones(
        tmp_path,
        [
            {"lane": "lane-pricing", "owned_globs": ["pkg/pricing.py"]},
            {"lane": "lane-checkout", "owned_globs": ["pkg/checkout.py"]},
        ],
    )

    assert report["direct_glob_overlaps"] == []
    assert report["safe_for_parallel_dispatch"] is False
    edges = report["cross_lane_symbol_edges"]
    assert len(edges) == 1
    edge = edges[0]
    assert edge["from_lane"] == "lane-pricing"
    assert edge["to_lane"] == "lane-checkout"
    assert edge["target_file"] == "pkg/pricing.py"
    assert edge["source_file"] == "pkg/checkout.py"
    assert "calculate_tax" in edge["symbols"]
    assert edge["depth"] == 1

    pricing_cone = next(c for c in report["cones"] if c["lane"] == "lane-pricing")
    assert pricing_cone["risk_score"] > 0.0
    assert pricing_cone["recommended_split_or_facade"]
    assert "calculate_tax" in pricing_cone["recommended_split_or_facade"]


def test_transitive_depth_2_conflict_cone(tmp_path: Path) -> None:
    _write(tmp_path / "core.py", "def compute_seed() -> int:\n    return 42\n")
    _write(
        tmp_path / "middle.py",
        "from core import compute_seed\n\ndef wrap_seed() -> int:\n    return compute_seed() + 1\n",
    )
    _write(
        tmp_path / "caller.py",
        "from middle import wrap_seed\n\ndef run_caller() -> int:\n    return wrap_seed() * 2\n",
    )

    report = analyze_conflict_cones(
        tmp_path,
        [
            {"lane": "lane-core", "owned_globs": ["core.py"]},
            {"lane": "lane-caller", "owned_globs": ["caller.py"]},
        ],
        max_depth=3,
    )

    assert report["direct_glob_overlaps"] == []
    assert report["safe_for_parallel_dispatch"] is False
    edges = report["cross_lane_symbol_edges"]
    assert any(
        e["from_lane"] == "lane-core"
        and e["to_lane"] == "lane-caller"
        and e["depth"] == 2
        and e["target_file"] == "core.py"
        and e["source_file"] == "caller.py"
        for e in edges
    )


def test_polyglot_symbol_and_cross_lane_edges_plus_disjoint_zero_risk(
    tmp_path: Path,
) -> None:
    # Python
    _write(tmp_path / "py_mod" / "__init__.py", "")
    _write(tmp_path / "py_mod" / "a.py", "def py_helper():\n    return 1\n")
    _write(
        tmp_path / "py_mod" / "b.py",
        "from .a import py_helper\n\ndef use_py():\n    return py_helper()\n",
    )
    # TypeScript
    _write(
        tmp_path / "ts_mod" / "math.ts",
        "export function addNums(a: number, b: number): number { return a + b; }\n",
    )
    _write(
        tmp_path / "ts_mod" / "app.ts",
        "import { addNums } from './math';\nexport const res = addNums(1, 2);\n",
    )
    # Rust
    _write(
        tmp_path / "src" / "engine.rs",
        "pub fn start_engine() -> bool { true }\n",
    )
    _write(
        tmp_path / "src" / "main.rs",
        "use crate::engine::start_engine;\nfn main() { let _ = start_engine(); }\n",
    )
    # Go
    _write(
        tmp_path / "pkg" / "billing" / "invoice.go",
        "package billing\nfunc ComputeTotal(x int) int { return x }\n",
    )
    _write(
        tmp_path / "cmd" / "server" / "main.go",
        'package main\nimport "example.com/app/pkg/billing"\nfunc main() { _ = billing.ComputeTotal(5) }\n',
    )
    # Truly isolated file
    _write(tmp_path / "isolated" / "standalone.py", "def noop():\n    return None\n")

    graph = build_symbol_graph(tmp_path)
    assert {"go", "python", "rust", "typescript"}.issubset(graph["languages"])

    # Cross-lane edges across all 4 languages
    report = analyze_conflict_cones(
        tmp_path,
        [
            {
                "lane": "producers",
                "owned_globs": [
                    "py_mod/a.py",
                    "ts_mod/math.ts",
                    "src/engine.rs",
                    "pkg/billing/invoice.go",
                ],
            },
            {
                "lane": "consumers",
                "owned_globs": [
                    "py_mod/b.py",
                    "ts_mod/app.ts",
                    "src/main.rs",
                    "cmd/server/main.go",
                ],
            },
        ],
    )
    edge_targets = {e["target_file"]: e["symbols"] for e in report["cross_lane_symbol_edges"]}
    assert "py_helper" in edge_targets["py_mod/a.py"]
    assert "addNums" in edge_targets["ts_mod/math.ts"]
    assert "start_engine" in edge_targets["src/engine.rs"]
    assert "ComputeTotal" in edge_targets["pkg/billing/invoice.go"]

    # Truly disjoint lanes score 0.0
    disjoint = analyze_conflict_cones(
        tmp_path,
        [
            {"lane": "py-only", "owned_globs": ["py_mod/**"]},
            {"lane": "isolated-only", "owned_globs": ["isolated/**"]},
        ],
    )
    assert disjoint["safe_for_parallel_dispatch"] is True
    assert disjoint["max_risk_score"] == 0.0
    assert disjoint["overall_risk_band"] == "low"
    assert "SAFE" in format_conflict_cones_summary(disjoint)


def test_cli_subprocess_inline_manifest_and_fail_on_risk(tmp_path: Path) -> None:
    _write(tmp_path / "lib.py", "def greet() -> str:\n    return 'hi'\n")
    _write(tmp_path / "app.py", "from lib import greet\nmsg = greet()\n")

    inline_lanes = json.dumps(
        [
            {"lane": "l1", "owned_globs": ["lib.py"]},
            {"lane": "l2", "owned_globs": ["app.py"]},
        ]
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.architect.ast_conflict_cones",
            "--repo",
            str(tmp_path),
            "--lanes",
            inline_lanes,
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["safe_for_parallel_dispatch"] is False
    assert data["cross_lane_symbol_edges"][0]["symbols"] == ["greet"]

    # Manifest file with `conversations` format + --fail-on-risk
    manifest_path = tmp_path / "bus_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "conversations": [
                    {"slot": "slot-a", "owned_globs": ["lib.py"]},
                    {"slot": "slot-b", "owned_globs": ["app.py"]},
                ]
            }
        ),
        encoding="utf-8",
    )
    proc_fail = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.architect.ast_conflict_cones",
            "--repo",
            str(tmp_path),
            "--lanes",
            str(manifest_path),
            "--fail-on-risk",
            "10.0",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_fail.returncode == 2
    assert "CONFLICT" in proc_fail.stdout


def test_live_self_scan_fractalpus_repo_fast_and_real_edge() -> None:
    report = analyze_conflict_cones(
        REPO_ROOT,
        [
            {
                "lane": "radar",
                "owned_globs": ["fractalpus/architect/contention_radar.py"],
            },
            {
                "lane": "cones",
                "owned_globs": ["fractalpus/architect/ast_conflict_cones.py"],
            },
        ],
    )
    assert report["files_indexed"] > 50
    # Generous ceiling for 2-core CI runners / multi-agent host jitter headroom
    assert report["elapsed_ms"] < 5000.0
    assert report["direct_glob_overlaps"] == []
    assert any(
        e["target_file"] == "fractalpus/architect/contention_radar.py"
        and e["source_file"] == "fractalpus/architect/ast_conflict_cones.py"
        and "EXT_TO_LANG" in e["symbols"]
        for e in report["cross_lane_symbol_edges"]
    )
