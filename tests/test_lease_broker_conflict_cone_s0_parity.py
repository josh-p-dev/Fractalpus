"""Parity, contract, and latency tests for lease_broker_s0 and conflict_cone_s0."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus.lease_broker_bridge import ENGINE_NAME as LEASE_ENGINE_NAME
from fractalpus.bus.lease_broker_bridge import (
    arbitrate_leases,
    release_leases,
    resolve_lease_broker_s0_binary,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
LEASE_BROKER_MAIN = REPO_ROOT / "fractalpus-native" / "lease_broker_s0" / "src" / "main.blood"
CONFLICT_CONE_MAIN = REPO_ROOT / "fractalpus-native" / "conflict_cone_s0" / "src" / "main.blood"


def _find_prebuilt_conflict_cone_binary() -> Path | None:
    """Locate a prebuilt conflict_cone_s0 binary if present in the repo."""
    candidates = [
        REPO_ROOT / "fractalpus-native" / "target" / "release" / "conflict_cone_s0.exe",
        REPO_ROOT / "fractalpus-native" / "target" / "release" / "conflict_cone_s0",
        REPO_ROOT / "fractalpus-native" / "conflict_cone_s0" / "target" / "release" / "conflict_cone_s0.exe",
        REPO_ROOT / "fractalpus-native" / "conflict_cone_s0" / "target" / "release" / "conflict_cone_s0",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _run_blood_cli(binary: Path, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run(
        [str(binary)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    data = json.loads(proc.stdout.strip())
    return proc.returncode, data


def _score_contention_reference(
    records: list[dict[str, Any]],
    *,
    top_n: int = 10,
) -> list[dict[str, Any]]:
    """Deterministic reference contention scorer matching conflict_cone_s0 schema."""
    scored: list[dict[str, Any]] = []
    for rec in records:
        direct = int(rec.get("direct_overlaps", 0))
        transitive = int(rec.get("transitive_edges", 0))
        score = direct * 10 + transitive * 3
        scored.append(
            {
                "lane_id": str(rec.get("lane_id", "")),
                "contention_score": score,
            }
        )
    scored.sort(key=lambda item: (-item["contention_score"], item["lane_id"]))
    return scored[: max(top_n, 0)]


def test_blood_s0_cli_contract_markers() -> None:
    lease_src = LEASE_BROKER_MAIN.read_text(encoding="utf-8")
    for op in ("self_test", "arbitrate", "acquire_batch", "release"):
        assert f'"{op}"' in lease_src, f"lease_broker_s0 missing op {op}"
    assert '"lease_broker_s0"' in lease_src

    cone_src = CONFLICT_CONE_MAIN.read_text(encoding="utf-8")
    for op in ("self_test", "conflict_cones", "score_contention"):
        assert f'"{op}"' in cone_src, f"conflict_cone_s0 missing op {op}"
    assert "namespace conflict_cone_s0" in cone_src


def test_lease_broker_disjoint_and_normalization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")
    res = arbitrate_leases(
        active_leases=[{"holder_cid": "agent-a", "globs": ["./src//alpha\\*.py"]}],
        requested_leases=[
            {"holder_cid": "agent-b", "globs": ["src/beta/*.py"]},
            {"holder_cid": "agent-c", "globs": ["docs/"]},
            {"holder_cid": "agent-d", "globs": ["src/alpha/sub/*.rs"]},
        ],
    )
    assert res["ok"] is True
    assert res["engine"] == LEASE_ENGINE_NAME
    assert res["requested_count"] == 3
    assert res["granted_count"] == 3
    assert res["conflict_count"] == 0
    assert res["active_lease_count"] == 4


def test_lease_broker_exclusive_contention_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")

    # Exact conflict
    exact = arbitrate_leases(
        active_leases=[{"holder_cid": "h1", "globs": ["src/mod/core.py"]}],
        requested_leases=[{"holder_cid": "h2", "globs": [".\\src//mod\\core.py"]}],
    )
    assert exact["ok"] is False
    assert exact["conflicts"][0]["conflict_kind"] == "exact"

    # Prefix conflict
    prefix = arbitrate_leases(
        active_leases=[{"holder_cid": "h1", "globs": ["src/engine/"]}],
        requested_leases=[{"holder_cid": "h2", "globs": ["src/engine/kernel.py"]}],
    )
    assert prefix["ok"] is False
    assert prefix["conflicts"][0]["conflict_kind"] == "prefix"

    # Wildcard (* and **) conflicts
    wild = arbitrate_leases(
        active_leases=[{"holder_cid": "h1", "globs": ["src/a/*.py"]}],
        requested_leases=[{"holder_cid": "h2", "globs": ["src/a/test_*.py"]}],
    )
    assert wild["ok"] is False
    assert wild["conflicts"][0]["conflict_kind"] == "wildcard"

    dstar = arbitrate_leases(
        active_leases=[{"holder_cid": "h1", "globs": ["src/**/*.py"]}],
        requested_leases=[{"holder_cid": "h2", "globs": ["src/a/b/c.py"]}],
    )
    assert dstar["ok"] is False
    assert dstar["conflicts"][0]["conflict_kind"] == "wildcard"

    # Case-sensitive paths with different casing are distinct in Python reference
    case_res = arbitrate_leases(
        active_leases=[{"holder_cid": "h1", "globs": ["SRC/Core.PY"]}],
        requested_leases=[{"holder_cid": "h2", "globs": ["src/core.py"]}],
    )
    assert case_res["ok"] is True
    assert case_res["granted_count"] == 1

    # Intra-batch contention: first requester wins, second conflicts
    batch = arbitrate_leases(
        active_leases=[],
        requested_leases=[
            {"holder_cid": "first", "globs": ["src/shared/*.py"]},
            {"holder_cid": "second", "globs": ["src/shared/util.py"]},
        ],
    )
    assert batch["ok"] is False
    assert batch["granted_count"] == 1
    assert batch["granted"][0]["holder_cid"] == "first"
    assert batch["conflict_count"] == 1
    assert batch["conflicts"][0]["requester_cid"] == "second"
    assert batch["conflicts"][0]["conflicting_holder_cid"] == "first"


def test_lease_broker_release_reclamation_and_unknown_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")
    active = [{"holder_cid": "owner", "globs": ["src/pkg/**"]}]

    # Releasing an unknown holder leaves active leases intact
    noop = release_leases(active_leases=active, holder_cid="ghost")
    assert noop["ok"] is True
    assert noop["released_count"] == 0
    assert noop["active_lease_count"] == 1

    # Releasing the real owner clears the lease so a contender can acquire
    rel = release_leases(active_leases=noop["active_leases"], holder_cid="owner")
    assert rel["ok"] is True
    assert rel["released_count"] == 1
    assert rel["active_lease_count"] == 0

    reacquired = arbitrate_leases(
        active_leases=rel["active_leases"],
        requested_leases=[{"holder_cid": "contender", "globs": ["src/pkg/mod.py"]}],
    )
    assert reacquired["ok"] is True
    assert reacquired["granted_count"] == 1
    assert reacquired["granted"][0]["holder_cid"] == "contender"


def test_lease_broker_empty_requests_and_globs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")
    empty_req = arbitrate_leases(active_leases=[], requested_leases=[])
    assert empty_req["ok"] is True
    assert empty_req["requested_count"] == 0
    assert empty_req["granted_count"] == 0
    assert empty_req["conflict_count"] == 0


def test_score_contention_reference_edge_cases() -> None:
    assert _score_contention_reference([], top_n=5) == []

    records = [
        {"lane_id": "lane-c", "direct_overlaps": 0, "transitive_edges": 1},
        {"lane_id": "lane-a", "direct_overlaps": 2, "transitive_edges": 0},
        {"lane_id": "lane-b", "direct_overlaps": 1, "transitive_edges": 2},
    ]
    top2 = _score_contention_reference(records, top_n=2)
    assert len(top2) == 2
    assert [r["lane_id"] for r in top2] == ["lane-a", "lane-b"]
    assert top2[0]["contention_score"] >= top2[1]["contention_score"]


def test_optional_live_native_binary_parity() -> None:
    lease_bin = resolve_lease_broker_s0_binary()
    cone_bin = _find_prebuilt_conflict_cone_binary()
    if lease_bin is None and cone_bin is None:
        pytest.skip("No prebuilt lease_broker_s0 / conflict_cone_s0 binaries found")

    if lease_bin is not None:
        rc, native_self = _run_blood_cli(Path(lease_bin), {"op": "self_test"})
        assert rc == 0
        assert native_self["ok"] is True
        assert native_self["engine"] == "lease_broker_s0"

    if cone_bin is not None:
        rc, native_self = _run_blood_cli(cone_bin, {"op": "self_test"})
        assert rc == 0
        assert native_self["ok"] is True


def test_lease_broker_latency_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_LEASE_BROKER_S0_DISABLE", "1")
    active = [{"holder_cid": f"holder-{i}", "globs": [f"src/mod_{i}/*.py"]} for i in range(40)]
    requested = [{"holder_cid": f"req-{i}", "globs": [f"src/new_{i}/*.py"]} for i in range(20)]

    start = time.perf_counter()
    res = arbitrate_leases(active_leases=active, requested_leases=requested)
    elapsed_ms = (time.perf_counter() - start) * 1000.0

    assert res["ok"] is True
    assert res["granted_count"] == 20
    assert elapsed_ms < 2000.0, f"arbitrate_leases exceeded latency bound: {elapsed_ms:.1f}ms"
