"""Behavioral tests for the 24-cluster confirmatory holdout runner."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.benchmarks.confirmatory_holdout_24 import (
    DEFAULT_E_THRESHOLD,
    REQUIRED_CLUSTERS,
    ClusterSpec,
    main,
    run_confirmatory_holdout,
    verify_receipt_sha256,
    write_holdout_receipts,
)


def _make_clusters(deltas: list[float], *, prefix: str = "cluster") -> list[ClusterSpec]:
    return [
        ClusterSpec(
            cluster_id=f"{prefix}-{i:02d}",
            baseline_score=0.5,
            treatment_score=0.5 + delta,
        )
        for i, delta in enumerate(deltas)
    ]


def test_confirmed_holdout_and_atomic_sha256_receipt(tmp_path: Path) -> None:
    # Strong consistent improvement across 24 distinct clusters:
    # each delta = +0.5 -> e_i = 1 + 0.5 * 0.5 = 1.25 -> 1.25^24 ~= 211.76 >= 20.0
    specs = _make_clusters([0.5] * REQUIRED_CLUSTERS)
    receipt = run_confirmatory_holdout(specs, seed=7, commit_sha="abc123def456")

    assert receipt.verdict == "CONFIRMED"
    assert receipt.cluster_count == REQUIRED_CLUSTERS
    assert receipt.cumulative_e_value >= DEFAULT_E_THRESHOLD
    assert math.isclose(receipt.cumulative_e_value, 1.25**24, rel_tol=1e-9)

    json_path, md_path = write_holdout_receipts(receipt, tmp_path / "receipts")
    assert json_path.is_file()
    assert md_path.is_file()

    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["verdict"] == "CONFIRMED"
    assert payload["commit_sha"] == "abc123def456"
    assert verify_receipt_sha256(payload) is True

    # Tampering with a single field must break SHA-256 verification.
    tampered = dict(payload)
    tampered["cumulative_e_value"] = payload["cumulative_e_value"] + 1.0
    assert verify_receipt_sha256(tampered) is False

    md_text = md_path.read_text(encoding="utf-8")
    assert "CONFIRMED" in md_text
    assert payload["sha256"] in md_text


def test_null_and_noisy_stream_is_falsified() -> None:
    # Alternating equal positive/negative effects yield e_i = (1+0.2)*(1-0.2) = 0.96 per pair.
    deltas = [0.4 if i % 2 == 0 else -0.4 for i in range(REQUIRED_CLUSTERS)]
    specs = _make_clusters(deltas)
    receipt = run_confirmatory_holdout(specs, seed=13, commit_sha="deadbeef")

    assert receipt.verdict == "FALSIFIED"
    assert receipt.cumulative_e_value < DEFAULT_E_THRESHOLD
    assert receipt.cumulative_e_value < 1.0


def test_duplicate_cluster_ids_rejected_fail_closed() -> None:
    specs = _make_clusters([0.8] * (REQUIRED_CLUSTERS - 1))
    specs.append(
        ClusterSpec(cluster_id="cluster-00", baseline_score=0.5, treatment_score=1.3)
    )
    with pytest.raises(ValueError, match="Duplicate cluster_id"):
        run_confirmatory_holdout(specs, seed=1)


def test_underpowered_cluster_count_rejected_fail_closed() -> None:
    specs = _make_clusters([1.0] * 12)
    with pytest.raises(ValueError, match="at least 24 distinct clusters"):
        run_confirmatory_holdout(specs, seed=1)


def test_threshold_cannot_be_lowered_below_20() -> None:
    specs = _make_clusters([0.5] * REQUIRED_CLUSTERS)
    with pytest.raises(ValueError, match=">= 20.0"):
        run_confirmatory_holdout(specs, e_threshold=5.0)


def test_cli_execution_emits_receipts(tmp_path: Path) -> None:
    input_path = tmp_path / "clusters.json"
    out_dir = tmp_path / "out"
    payload = [
        {"cluster_id": f"cli-{i:02d}", "baseline_score": 0.2, "treatment_score": 0.8}
        for i in range(REQUIRED_CLUSTERS)
    ]
    input_path.write_text(json.dumps(payload), encoding="utf-8")

    exit_code = main(
        [
            "--input",
            str(input_path),
            "--output-dir",
            str(out_dir),
            "--seed",
            "42",
            "--commit-sha",
            "0123456789abcdef",
        ]
    )
    assert exit_code == 0
    receipt_data = json.loads((out_dir / "holdout_receipt.json").read_text(encoding="utf-8"))
    assert receipt_data["verdict"] == "CONFIRMED"
    assert verify_receipt_sha256(receipt_data) is True


def test_command_cell_bench_holdout_24_invokes_runner(tmp_path: Path) -> None:
    import argparse

    from fractalpus import commands

    commands.discover_commands()
    spec = commands.get_command_spec("bench-holdout-24")
    assert spec is not None and spec.handler is not None

    input_path = tmp_path / "clusters_cmd.json"
    out_dir = tmp_path / "out_cmd"
    payload = [
        {"cluster_id": f"cmd-{i:02d}", "baseline_score": 0.2, "treatment_score": 0.8}
        for i in range(REQUIRED_CLUSTERS)
    ]
    input_path.write_text(json.dumps(payload), encoding="utf-8")

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)
    args = parser.parse_args(
        [
            "bench-holdout-24",
            "--input",
            str(input_path),
            "--output-dir",
            str(out_dir),
            "--seed",
            "42",
            "--commit-sha",
            "fedcba9876543210",
        ]
    )
    assert args.func is spec.handler
    exit_code = spec.handler(args)
    assert exit_code == 0
    receipt_data = json.loads((out_dir / "holdout_receipt.json").read_text(encoding="utf-8"))
    assert receipt_data["verdict"] == "CONFIRMED"
    assert receipt_data["commit_sha"] == "fedcba9876543210"
    assert verify_receipt_sha256(receipt_data) is True
