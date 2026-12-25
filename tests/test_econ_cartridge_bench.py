"""Behavioral and integrity tests for Cross-Repo Cartridge Transfer Benchmark (#2110)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.cartridge_transfer.runner import (  # noqa: E402
    CartridgeBundle,
    TamperedCartridgeError,
    build_default_task_suite,
    evolve_repo_a_cartridge,
    import_cartridge_into_repo_b,
    make_empty_cartridge,
    run_benchmark,
    verify_cartridge_integrity,
)


def test_deterministic_under_fixed_seed() -> None:
    """Running with the same seed and --no-jev must produce byte-identical reports."""
    report_a = run_benchmark(num_tasks=5, num_trials=2, seed=123, no_jev=True)
    report_b = run_benchmark(num_tasks=5, num_trials=2, seed=123, no_jev=True)
    assert report_a == report_b


def test_transfer_produces_positive_pass_at_1_and_cost_deltas() -> None:
    """Evolved Repo A cartridge imported into Repo B must beat cold-start on trap-bearing tasks."""
    report = run_benchmark(num_tasks=6, num_trials=2, seed=42, no_jev=True)
    summary = report["summary"]
    assert summary["pass_at_1_delta"] > 0.0
    assert summary["transfer_pass_at_1"] > summary["cold_pass_at_1"]
    assert summary["wall_clock_speedup"] > 1.0
    assert summary["cost_reduction_pct"] > 0.0
    assert summary["paired_win_rate"] > 0.5
    assert report["cartridge"]["integrity_verified"] is True
    assert report["cartridge"]["antibody_count"] == 6


def test_tampered_cartridge_digest_fails_closed(tmp_path: Path) -> None:
    """Tampering with any field in a cartridge JSON must fail closed on import and verification."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    suite = build_default_task_suite(num_tasks=3, seed=7)
    bundle, cartridge_path = evolve_repo_a_cartridge(repo_a, suite, seed=7)
    assert verify_cartridge_integrity(bundle) is True

    # Mutate payload on disk without recomputing sha256_digest
    tampered = json.loads(cartridge_path.read_text(encoding="utf-8"))
    tampered["domain_heuristics"].append("injected_untrusted_heuristic")
    cartridge_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")

    tampered_bundle = CartridgeBundle.from_dict(tampered)
    assert verify_cartridge_integrity(tampered_bundle) is False

    with pytest.raises(TamperedCartridgeError):
        import_cartridge_into_repo_b(cartridge_path, repo_b)


def test_null_empty_cartridge_equals_cold_start_baseline() -> None:
    """An empty/null cartridge must produce zero fake uplift against cold-start baseline."""
    empty = make_empty_cartridge()
    report = run_benchmark(
        num_tasks=5,
        num_trials=2,
        seed=99,
        no_jev=True,
        cartridge_override=empty,
    )
    summary = report["summary"]
    assert summary["pass_at_1_delta"] == 0.0
    assert summary["wall_clock_speedup"] == 1.0
    assert summary["cost_reduction_pct"] == 0.0
    assert summary["paired_win_rate"] == 0.0
    assert summary["cold_total_cost_usd"] == summary["transfer_total_cost_usd"]


def test_honesty_provenance_always_present() -> None:
    """Honesty Ladder provenance metadata must always be present and accurate."""
    report = run_benchmark(num_tasks=4, num_trials=1, seed=11, no_jev=True)
    prov = report["provenance"]
    assert prov["mode"] in {"simulated_harness", "live_jev_assisted"}
    assert prov["mode"] == "simulated_harness"
    assert isinstance(prov["honesty_notice"], str) and len(prov["honesty_notice"]) > 10
    assert prov["hosted_jev_endpoint"].startswith("https://")
    assert prov["hosted_jev_model"] == "jev-1.16.0"


def test_cli_entrypoint_emits_valid_json(tmp_path: Path) -> None:
    """CLI `python -m benchmarks.cartridge_transfer.runner` must exit 0 and emit valid JSON."""
    out_file = tmp_path / "bench_report.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks.cartridge_transfer.runner",
            "--tasks",
            "4",
            "--trials",
            "2",
            "--seed",
            "17",
            "--no-jev",
            "--output-json",
            str(out_file),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    stdout_payload = json.loads(proc.stdout)
    file_payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert stdout_payload == file_payload
    assert stdout_payload["summary"]["pass_at_1_delta"] > 0.0
    assert stdout_payload["provenance"]["mode"] == "simulated_harness"
