"""Tests for the read-only Sovereign Kernel ABI marshaling benchmark harness."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.benchmarks.sovereign_kernel_abi_bench import (
    compute_receipt_sha256,
    render_markdown_receipt,
    run_benchmark,
    write_receipt,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
NORTH_STAR_DOC = REPO_ROOT / "docs" / "architecture" / "SOVEREIGN-SMART-SOFTWARE-NORTH-STAR.md"


def test_run_benchmark_receipt_structure_and_digest() -> None:
    receipt = run_benchmark(iterations=200, samples=5, lib_path=None)

    assert receipt["schema_version"] == "1.0"
    assert receipt["abi_mode"] == "python_reference"
    assert receipt["lib_probe_status"] == "not_provided"
    assert receipt["cpu_count"] >= 0
    assert isinstance(receipt["sha256"], str)
    assert bytes.fromhex(receipt["sha256"])
    assert receipt["sha256"] == receipt["sha256"].lower()
    int(receipt["sha256"], 16)
    assert receipt["sha256"] == compute_receipt_sha256(receipt)

    benches = receipt["benchmarks"]
    for key in ("flat_struct", "ctypes_struct", "json_ipc"):
        row = benches[key]
        assert row["iterations"] == 200
        assert row["samples"] == 5
        assert row["ns_per_op"] > 0
        assert row["total_ns"] > 0
        assert row["p50_ns"] <= row["p95_ns"] <= row["p99_ns"]

    speedups = receipt["speedups"]
    assert speedups["json_ipc_vs_flat_struct"] > 0
    assert speedups["json_ipc_vs_ctypes_struct"] > 0


def test_adversarial_missing_library_stays_python_reference(tmp_path: Path) -> None:
    receipt_none = run_benchmark(iterations=50, samples=3, lib_path=None)
    assert receipt_none["abi_mode"] == "python_reference"
    assert receipt_none["lib_probe_status"] == "not_provided"

    missing_lib = tmp_path / "does_not_exist_kernel_abi.dll"
    receipt_missing = run_benchmark(iterations=50, samples=3, lib_path=missing_lib)
    assert receipt_missing["abi_mode"] == "python_reference"
    assert receipt_missing["lib_probe_status"] == "not_found"


def test_write_receipt_and_markdown_render(tmp_path: Path) -> None:
    receipt = run_benchmark(iterations=100, samples=3)
    json_path = tmp_path / "receipt.json"
    md_path = tmp_path / "receipt.md"

    write_receipt(receipt, json_path=json_path, markdown_path=md_path)

    loaded = json.loads(json_path.read_text(encoding="utf-8"))
    assert loaded["sha256"] == receipt["sha256"]
    assert loaded["abi_mode"] == "python_reference"

    md_text = md_path.read_text(encoding="utf-8")
    assert md_text == render_markdown_receipt(receipt)
    for token in ("flat_struct", "ctypes_struct", "json_ipc", "ns_per_op", "SHA-256"):
        assert token in md_text


def test_cli_execution_writes_receipts(tmp_path: Path) -> None:
    out_json = tmp_path / "cli_receipt.json"
    out_md = tmp_path / "cli_receipt.md"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.benchmarks.sovereign_kernel_abi_bench",
            "--iterations",
            "100",
            "--samples",
            "3",
            "--out-json",
            str(out_json),
            "--out-md",
            str(out_md),
            "--print-json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    stdout_payload = json.loads(proc.stdout)
    file_payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert stdout_payload["sha256"] == file_payload["sha256"]
    assert file_payload["abi_mode"] == "python_reference"
    assert out_md.is_file()


def test_north_star_doc_sync_invariants() -> None:
    content = NORTH_STAR_DOC.read_text(encoding="utf-8")
    for token in (
        "sovereign_kernel_abi_bench",
        "abi_mode",
        "python_reference",
        "flat_struct",
        "ctypes_struct",
        "json_ipc",
        "ns_per_op",
        "SHA-256",
    ):
        assert token in content, f"Missing expected doc token: {token}"


def test_cli_command_cell_invokes_benchmark(tmp_path: Path, capsys) -> None:
    import argparse

    import fractalpus.commands as fp_commands

    specs = fp_commands.discover_commands()
    spec = specs["bench-kernel-abi"]

    out_json = tmp_path / "cmd_receipt.json"
    out_md = tmp_path / "cmd_receipt.md"
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    assert spec.register_parser is not None
    assert spec.handler is not None
    spec.register_parser(subparsers)
    args = parser.parse_args(
        [
            "bench-kernel-abi",
            "--iterations",
            "50",
            "--samples",
            "3",
            "--out-json",
            str(out_json),
            "--out-md",
            str(out_md),
            "--print-json",
        ]
    )
    rc = spec.handler(args)
    assert rc == 0
    captured = capsys.readouterr()
    stdout_payload = json.loads(captured.out)
    file_payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert stdout_payload["sha256"] == file_payload["sha256"]
    assert file_payload["abi_mode"] == "python_reference"
    assert out_md.is_file()
