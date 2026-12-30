"""Behavioral tests for Blood S0 conflict_cone_s0 wiring and Python fallbacks."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.architect.ast_conflict_cones import (
    _invoke_conflict_cone_s0,
    analyze_conflict_cones,
    resolve_conflict_cone_s0_binary,
)
from fractalpus.architect.contention_radar import scan_contention


def _make_sample_repo(tmp_path: Path) -> Path:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")

    # Independent leaf module
    (pkg / "alpha.py").write_text(
        "def alpha_fn(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    # Disjoint module
    (pkg / "beta.py").write_text(
        "def beta_fn(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )
    # 1-hop consumer of alpha
    (pkg / "mid.py").write_text(
        "from pkg.alpha import alpha_fn\n\ndef mid_fn(x: int) -> int:\n    return alpha_fn(x) + 1\n",
        encoding="utf-8",
    )
    # 2-hop consumer of alpha via mid
    (pkg / "top.py").write_text(
        "from pkg.mid import mid_fn\n\ndef top_fn(x: int) -> int:\n    return mid_fn(x) + 1\n",
        encoding="utf-8",
    )
    # Dispatch hub with many elif branches
    hub_lines = ["def dispatch_cmd(cmd: str) -> int:"]
    hub_lines.append('    if cmd == "c0":')
    hub_lines.append("        return 0")
    for idx in range(1, 10):
        hub_lines.append(f'    elif cmd == "c{idx}":')
        hub_lines.append(f"        return {idx}")
    hub_lines.append("    return -1\n")
    (pkg / "hub.py").write_text("\n".join(hub_lines), encoding="utf-8")
    return tmp_path


def test_analyze_conflict_cones_disjoint_lanes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_sample_repo(tmp_path)
    monkeypatch.setenv("FRACTALPUS_CONFLICT_CONE_S0_DISABLE", "1")
    report = analyze_conflict_cones(
        repo,
        [
            {"lane": "lane_alpha", "globs": ["pkg/alpha.py"]},
            {"lane": "lane_beta", "globs": ["pkg/beta.py"]},
        ],
        emit_ledger=False,
    )
    assert report["safe_for_parallel_dispatch"] is True
    assert report["direct_glob_overlaps"] == []
    assert report["cross_lane_symbol_edges"] == []
    assert report["max_risk_score"] == 0.0
    assert report["overall_risk_band"] == "low"
    assert len(report["cones"]) == 2
    for cone in report["cones"]:
        assert cone["risk_score"] == 0.0
        assert cone["risk_band"] == "low"


def test_analyze_conflict_cones_direct_overlap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_sample_repo(tmp_path)
    monkeypatch.setenv("FRACTALPUS_CONFLICT_CONE_S0_DISABLE", "1")
    report = analyze_conflict_cones(
        repo,
        [
            {"lane": "lane_a", "globs": ["pkg/alpha.py"]},
            {"lane": "lane_b", "globs": ["pkg/alpha.py", "pkg/beta.py"]},
        ],
        emit_ledger=False,
    )
    assert report["safe_for_parallel_dispatch"] is False
    assert report["direct_glob_overlaps"] == [{"file": "pkg/alpha.py", "lanes": ["lane_a", "lane_b"]}]
    assert report["max_risk_score"] >= 50.0
    assert report["overall_risk_band"] in ("moderate", "high", "critical")


def test_analyze_conflict_cones_one_hop_and_multi_hop_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_sample_repo(tmp_path)
    monkeypatch.setenv("FRACTALPUS_CONFLICT_CONE_S0_DISABLE", "1")
    report = analyze_conflict_cones(
        repo,
        [
            {"lane": "lane_alpha", "globs": ["pkg/alpha.py"]},
            {"lane": "lane_mid", "globs": ["pkg/mid.py"]},
            {"lane": "lane_top", "globs": ["pkg/top.py"]},
        ],
        max_depth=3,
        emit_ledger=False,
    )
    assert report["safe_for_parallel_dispatch"] is False
    edges = report["cross_lane_symbol_edges"]
    depths = {(e["from_lane"], e["to_lane"]): e["depth"] for e in edges}
    assert depths[("lane_alpha", "lane_mid")] == 1
    assert depths[("lane_alpha", "lane_top")] == 2
    assert report["max_risk_score"] > 0.0
    assert report["overall_risk_band"] in ("low", "medium", "high", "critical")


def test_scan_contention_hub_bonus_and_ordering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_sample_repo(tmp_path)
    monkeypatch.setenv("FRACTALPUS_CONFLICT_CONE_S0_DISABLE", "1")
    report = scan_contention(repo, top_n=5, emit_ledger=False)
    assert report["files_scanned"] >= 5
    assert 0 <= report["swarm_parallelism_score"] <= 100
    assert report["parallelism_band"] in ("high", "moderate", "contended")
    top_locks = report["top_locks"]
    assert len(top_locks) <= 5
    scores = [lock["contention_score"] for lock in top_locks]
    assert scores == sorted(scores, reverse=True)
    hub_locks = [lock for lock in top_locks if lock["path"] == "pkg/hub.py"]
    assert hub_locks and hub_locks[0]["is_dispatch_hub"] is True
    assert hub_locks[0]["contention_score"] > 0.0


def test_fallback_when_binary_path_invalid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_sample_repo(tmp_path)
    missing_bin = tmp_path / "does_not_exist_conflict_cone_s0"
    monkeypatch.delenv("FRACTALPUS_CONFLICT_CONE_S0_DISABLE", raising=False)
    monkeypatch.setenv("FRACTALPUS_CONFLICT_CONE_S0_BIN", str(missing_bin))
    assert _invoke_conflict_cone_s0({"op": "ping"}, repo_root=repo) is None
    report = analyze_conflict_cones(
        repo,
        [
            {"lane": "lane_alpha", "globs": ["pkg/alpha.py"]},
            {"lane": "lane_beta", "globs": ["pkg/beta.py"]},
        ],
        emit_ledger=False,
    )
    assert report["safe_for_parallel_dispatch"] is True


def test_native_vs_fallback_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = resolve_conflict_cone_s0_binary()
    if binary is None:
        pytest.skip("conflict_cone_s0 binary not compiled in this environment")

    repo = _make_sample_repo(tmp_path)
    lanes = [
        {"lane": "lane_alpha", "globs": ["pkg/alpha.py"]},
        {"lane": "lane_mid", "globs": ["pkg/mid.py"]},
        {"lane": "lane_top", "globs": ["pkg/top.py"]},
    ]

    monkeypatch.setenv("FRACTALPUS_CONFLICT_CONE_S0_DISABLE", "1")
    py_cones = analyze_conflict_cones(repo, lanes, max_depth=3, emit_ledger=False)
    py_scan = scan_contention(repo, top_n=5, emit_ledger=False)

    monkeypatch.delenv("FRACTALPUS_CONFLICT_CONE_S0_DISABLE", raising=False)
    native_cones = analyze_conflict_cones(repo, lanes, max_depth=3, emit_ledger=False)
    native_scan = scan_contention(repo, top_n=5, emit_ledger=False)

    assert native_cones["safe_for_parallel_dispatch"] == py_cones["safe_for_parallel_dispatch"]
    assert native_cones["overall_risk_band"] == py_cones["overall_risk_band"]
    assert native_cones["max_risk_score"] == py_cones["max_risk_score"]
    assert native_cones["direct_glob_overlaps"] == py_cones["direct_glob_overlaps"]
    assert len(native_cones["cross_lane_symbol_edges"]) == len(py_cones["cross_lane_symbol_edges"])

    assert native_scan["swarm_parallelism_score"] == py_scan["swarm_parallelism_score"]
    assert native_scan["parallelism_band"] == py_scan["parallelism_band"]
    assert [r["path"] for r in native_scan["top_locks"]] == [r["path"] for r in py_scan["top_locks"]]
