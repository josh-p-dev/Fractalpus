"""Tests for fractalpus.benchmarks.native_hook_latency_report (#8346)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fractalpus.benchmarks.native_hook_latency_report import (
    MARKER_END,
    MARKER_START,
    compute_percentiles,
    main,
    render_foom_receipt_markdown,
    run_native_hook_latency_report,
    sha256_file,
    update_foom_receipt_file,
)


def test_compute_percentiles_values() -> None:
    stats = compute_percentiles([10.0, 2.0, 4.0, 8.0, 6.0])
    assert stats["min_ms"] == 2.0
    assert stats["p50_ms"] == 6.0
    assert stats["max_ms"] == 10.0
    assert stats["p95_ms"] >= stats["p50_ms"]
    assert stats["p99_ms"] <= stats["max_ms"]


def test_report_contains_required_fields_and_honesty_tiers() -> None:
    for tier in ("live_verified", "unit_verified"):
        report = run_native_hook_latency_report(
            [
                {
                    "name": "py_probe",
                    "command": [sys.executable, "-c", "pass"],
                    "kind": "baseline",
                }
            ],
            target_ms=5.0,
            honesty_tier=tier,
            cold_iterations=1,
            warm_iterations=2,
        )
        assert report["schema_version"] == "1.0"
        assert report["honesty_tier"] == tier
        assert report["host"]["commit_sha"]
        assert len(report["results"]) == 1
        row = report["results"][0]
        assert row["binary_sha256"] is not None
        assert row["binary_sha256"] == sha256_file(sys.executable)
        for key in ("min_ms", "p50_ms", "p95_ms", "p99_ms", "max_ms"):
            assert key in row["cold"]
            assert key in row["warm"]

        md = render_foom_receipt_markdown(report, cli_command="pytest -q")
        assert MARKER_START in md
        assert MARKER_END in md
        assert tier in md
        assert "py_probe" in md
        assert report["host"]["commit_sha"] in md


def test_adversarial_regression_not_masked() -> None:
    report = run_native_hook_latency_report(
        [
            {
                "name": "slow_native_probe",
                "command": [sys.executable, "-c", "import time; time.sleep(0.05)"],
                "kind": "native",
            }
        ],
        target_ms=5.0,
        honesty_tier="live_verified",
        cold_iterations=1,
        warm_iterations=2,
    )
    assert report["status"] == "REGRESSION"
    assert report["results"][0]["warm"]["p99_ms"] > 5.0


def test_update_foom_receipt_file_is_idempotent(tmp_path: Path) -> None:
    md_path = tmp_path / "FOOM_RECEIPT.md"
    md_path.write_text("# Header\n\n## Reproduce\n\nrun it\n", encoding="utf-8")

    report = run_native_hook_latency_report(
        [
            {
                "name": "baseline_probe",
                "command": [sys.executable, "-c", "pass"],
                "kind": "baseline",
            }
        ],
        target_ms=5.0,
        honesty_tier="unit_verified",
        cold_iterations=1,
        warm_iterations=2,
    )
    section = render_foom_receipt_markdown(report, cli_command="cmd --unit")
    update_foom_receipt_file(md_path, section)
    first = md_path.read_text(encoding="utf-8")
    update_foom_receipt_file(md_path, section)
    second = md_path.read_text(encoding="utf-8")

    assert first == second
    assert first.count(MARKER_START) == 1
    assert first.count(MARKER_END) == 1
    assert "## Reproduce" in first


def test_cli_main_writes_json_and_markdown(tmp_path: Path) -> None:
    out_json = tmp_path / "latency.json"
    out_md = tmp_path / "FOOM_RECEIPT.md"
    out_md.write_text("# Receipt\n\n## Reproduce\n\nsteps\n", encoding="utf-8")

    rc = main(
        [
            "--output-json",
            str(out_json),
            "--update-markdown",
            str(out_md),
            "--honesty-tier",
            "unit_verified",
            "--cold-iterations",
            "1",
            "--warm-iterations",
            "2",
            "--no-fail-on-regression",
        ]
    )
    assert rc == 0
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["honesty_tier"] == "unit_verified"
    assert payload["status"] in ("PASS", "REGRESSION")
    md_text = out_md.read_text(encoding="utf-8")
    assert MARKER_START in md_text
    assert "## Native Hook Latency Report (#8346)" in md_text


def test_cli_command_cell_wires_bench_hook_latency(tmp_path: Path) -> None:
    from fractalpus.commands import get_command_spec

    spec = get_command_spec("bench-hook-latency")
    assert spec is not None
    assert spec.name == "bench-hook-latency"
    assert spec.dispatch is not None

    out_json = tmp_path / "cell_latency.json"
    out_md = tmp_path / "CELL_RECEIPT.md"
    out_md.write_text("# Cell Receipt\n\n## Reproduce\n\nsteps\n", encoding="utf-8")

    rc = spec.dispatch(
        [
            "--output-json",
            str(out_json),
            "--update-markdown",
            str(out_md),
            "--honesty-tier",
            "unit_verified",
            "--cold-iterations",
            "1",
            "--warm-iterations",
            "1",
            "--no-fail-on-regression",
        ]
    )
    assert rc == 0
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["generated_by"] == "fractalpus.benchmarks.native_hook_latency_report"
    assert payload["honesty_tier"] == "unit_verified"
    assert MARKER_START in out_md.read_text(encoding="utf-8")
