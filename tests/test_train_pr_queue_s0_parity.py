"""Behavioral parity, fail-closed, and latency tests for train_queue_s0 and pr_queue_rank_s0."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.merge_train_cells.native_queue_rank_bridge import (
    find_pr_queue_rank_binary,
    globs_overlap,
    rank_pr_queue,
)

_TRAIN_BINARY_NAME = "train_queue_s0.exe" if sys.platform == "win32" else "train_queue_s0"
_RUNTIME_META_KEYS = frozenset({"backend"})


def _strip_meta(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k not in _RUNTIME_META_KEYS}


def _find_train_queue_binary() -> Path | None:
    env_override = os.environ.get("TRAIN_QUEUE_S0_BIN", "").strip()
    if env_override:
        candidate = Path(env_override)
        if candidate.is_file():
            return candidate
    on_path = shutil.which(_TRAIN_BINARY_NAME)
    if on_path:
        return Path(on_path)
    repo_root = Path(__file__).resolve().parents[1]
    for path in (
        repo_root / "fractalpus-native" / "train_queue_s0" / "build" / _TRAIN_BINARY_NAME,
        repo_root / "fractalpus-native" / "target" / "release" / _TRAIN_BINARY_NAME,
    ):
        if path.is_file():
            return path
    return None


def _run_cli(binary: Path, args: list[str], stdin_payload: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary), *args],
        input=stdin_payload,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _sample_rank_prs() -> list[dict[str, Any]]:
    return [
        {"pr_number": 10, "priority": 5, "age_seconds": 100, "ci_green": False, "risk_score": 1, "files": ["a.py"]},
        {"pr_number": 20, "priority": 1, "age_seconds": 100, "ci_green": True, "risk_score": 5, "files": ["b.py"]},
        {"pr_number": 30, "priority": 5, "age_seconds": 100, "ci_green": True, "risk_score": 2, "files": ["src/core.py"]},
        {"pr_number": 40, "priority": 5, "age_seconds": 200, "ci_green": True, "risk_score": 1, "files": ["src/*.py"]},
        {"pr_number": 5, "priority": 5, "age_seconds": 200, "ci_green": True, "risk_score": 1, "files": ["src\\core.py"]},
    ]


def test_pr_queue_rank_python_fallback_ordering_and_disjoint_waves() -> None:
    res = rank_pr_queue(_sample_rank_prs(), prefer_native=False)
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert res["ranked_order"] == [5, 40, 30, 20, 10]
    assert res["selected"] == [5, 20, 10]
    assert len(res["waves"]) == 3
    assert [d["pr_number"] for d in res["deferred"]] == [40, 30]
    assert res["deferred"][0]["overlap"] == ["src/*.py"]
    assert res["deferred"][1]["overlap"] == ["src/core.py"]


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("src/a.py", "src/a.py", True),
        ("src/a.py", "src/b.py", False),
        ("src/*.py", "src/foo.py", True),
        ("src\\foo.py", "src/foo.py", True),
        ("src/?.py", "src/x.py", True),
        ("src/?.py", "src/xy.py", False),
        ("src/**", "src/deep/nested/file.blood", True),
        ("src\\**", "src/deep/nested/file.blood", True),
        ("src/*.py", "tests/*.py", False),
    ],
)
def test_pr_queue_rank_glob_overlap(a: str, b: str, expected: bool) -> None:
    assert globs_overlap(a, b) is expected


def test_pr_queue_rank_python_fallback_latency_batch() -> None:
    prs = [
        {
            "pr_number": i,
            "priority": i % 5,
            "age_seconds": i * 10,
            "ci_green": (i % 3 != 0),
            "risk_score": i % 4,
            "files": [f"pkg_{i % 6}/file_{i}.blood"],
        }
        for i in range(1, 21)
    ]
    start = time.perf_counter()
    res = rank_pr_queue(prs, prefer_native=False)
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    assert res["ok"] is True
    assert len(res["ranked_order"]) == 20
    assert elapsed_ms < 250.0


def test_pr_queue_rank_native_parity_and_fail_closed() -> None:
    binary = find_pr_queue_rank_binary()
    if binary is None:
        pytest.skip("pr_queue_rank_s0 native binary not built in this environment")

    ver = _run_cli(binary, ["--version"])
    assert ver.returncode == 0
    assert "pr_queue_rank_s0" in ver.stdout

    unknown = _run_cli(binary, ["no-such-cmd"])
    assert unknown.returncode == 1

    bad = _run_cli(binary, ["rank"], stdin_payload="{not-json")
    assert bad.returncode == 1
    bad_data = json.loads(bad.stdout)
    assert bad_data["ok"] is False
    assert bad_data["error_code"] == "INVALID_JSON"

    prs = _sample_rank_prs()
    native_res = rank_pr_queue(prs, prefer_native=True)
    py_res = rank_pr_queue(prs, prefer_native=False)
    assert native_res["backend"] == "blood_s0"
    assert _strip_meta(native_res) == _strip_meta(py_res)


def test_train_queue_s0_native_cli_fail_closed_and_parity() -> None:
    binary = _find_train_queue_binary()
    if binary is None:
        pytest.skip("train_queue_s0 native binary not built in this environment")

    ver = _run_cli(binary, ["--version"])
    assert ver.returncode == 0
    assert "train_queue_s0" in ver.stdout

    unknown = _run_cli(binary, ["no-such-cmd"])
    assert unknown.returncode == 1

    for subcmd in ("order", "arbitrate"):
        bad = _run_cli(binary, [subcmd], stdin_payload="{bad-json")
        assert bad.returncode == 1
        data = json.loads(bad.stdout)
        assert data["ok"] is False
        assert data["error_code"] == "INVALID_JSON"

    order_payload = json.dumps(
        {
            "prs": [
                {"pr_number": 99, "created_at": "2026-02-01T00:00:00Z", "priority": 5, "files": ["src\\a.blood"]},
                {"pr_number": 12, "created_at": "2026-02-01T00:00:00Z", "priority": 5, "files": ["src/*.blood"]},
                {"pr_number": 7, "created_at": "2026-02-01T00:00:00Z", "priority": 5, "files": ["docs/guide.md"]},
            ]
        }
    )
    order_proc = _run_cli(binary, ["order"], stdin_payload=order_payload)
    assert order_proc.returncode == 0
    order_data = json.loads(order_proc.stdout)
    assert order_data["ok"] is True
    assert order_data["backend"] == "blood_s0"
    assert order_data["selected"] == [7, 12]
    assert order_data["waves"] == [[7, 12], [99]]

    arb_payload = json.dumps(
        {
            "now": 10.0,
            "active_leases": [],
            "requests": [
                {"pr_number": 50, "shard_id": "s-50", "owned_globs": ["pkg/a.blood"], "priority": 3, "handoff_from_token": ""},
                {"pr_number": 25, "shard_id": "s-25", "owned_globs": ["pkg/**"], "priority": 3, "handoff_from_token": ""},
            ],
        }
    )
    arb_proc = _run_cli(binary, ["arbitrate"], stdin_payload=arb_payload)
    assert arb_proc.returncode == 0
    arb_data = json.loads(arb_proc.stdout)
    assert arb_data["ok"] is True
    assert arb_data["decisions"][0]["pr_number"] == 25
    assert arb_data["decisions"][0]["granted"] is True
    assert arb_data["decisions"][1]["pr_number"] == 50
    assert arb_data["decisions"][1]["granted"] is False
    assert arb_data["decisions"][1]["reason"] == "glob_conflict"
