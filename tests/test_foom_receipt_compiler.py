"""Real behavioral tests for fractalpus.vitals.foom_receipt_compiler."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.vitals import compile_foom_receipt

REPO_ROOT = Path(__file__).resolve().parent.parent


def _seed_passing_ops(ops: Path, *, pass_rate: float = 0.96, latency_ms: float = 4.5, e_value: float = 25.0) -> None:
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "capability_ledger.jsonl").write_text(
        json.dumps(
            {
                "capability_id": "vit",
                "state": "effective",
                "provenance": "live_execution",
                "timestamp_utc": "2026-12-27T01:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (ops / "wave_scorecard.jsonl").write_text(
        json.dumps(
            {
                "wave_id": "w-test",
                "perturbation_pass_rate": pass_rate,
                "hook_latency_ms_p50": latency_ms,
                "generational_e_value": e_value,
                "timestamp_utc": "2026-12-27T01:05:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (ops / "jev_receipts.jsonl").write_text(
        json.dumps(
            {
                "answered_model": "model-x",
                "cost_usd_est": 0.0005,
                "error_code": None,
                "timestamp_utc": "2026-12-27T01:10:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )


def test_verdict_flips_pending_to_falsified_to_confirmed(tmp_path: Path) -> None:
    # 1. Empty ops -> PENDING (never fabricates CONFIRMED)
    empty_ops = tmp_path / "empty" / ".ops"
    empty_ops.mkdir(parents=True)
    res_pending = compile_foom_receipt(empty_ops)
    assert res_pending["verdict"] == "PENDING"
    assert Path(res_pending["out_md"]).is_file()
    assert Path(res_pending["out_html"]).is_file()
    assert "UNMEASURED" in Path(res_pending["out_md"]).read_text(encoding="utf-8")

    # 2. Below-threshold wave receipt -> FALSIFIED
    fail_ops = tmp_path / "fail" / ".ops"
    _seed_passing_ops(fail_ops, pass_rate=0.60, latency_ms=12.0, e_value=3.2)
    res_fail = compile_foom_receipt(fail_ops)
    assert res_fail["verdict"] == "FALSIFIED"
    assert "FALSIFIED" in Path(res_fail["out_md"]).read_text(encoding="utf-8")

    # 3. All thresholds pass -> CONFIRMED
    pass_ops = tmp_path / "pass" / ".ops"
    _seed_passing_ops(pass_ops, pass_rate=0.96, latency_ms=4.5, e_value=25.0)
    res_pass = compile_foom_receipt(pass_ops)
    assert res_pass["verdict"] == "CONFIRMED"
    html_text = Path(res_pass["out_html"]).read_text(encoding="utf-8")
    assert "CONFIRMED" in html_text
    assert "<svg " in html_text
    assert "https://" not in html_text
    assert "http://" not in html_text


def test_rejects_unsealed_and_mismatched_head_receipts_fail_closed(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _seed_passing_ops(ops)

    unsealed = tmp_path / "unsealed.json"
    unsealed.write_text(json.dumps({"sealed": False, "head_sha": "abc123"}), encoding="utf-8")
    with pytest.raises(ValueError, match="unsealed"):
        compile_foom_receipt(ops, receipt_paths=[unsealed], expected_head_sha="abc123")

    mismatched = tmp_path / "mismatched.json"
    mismatched.write_text(json.dumps({"sealed": True, "head_sha": "wrongsha"}), encoding="utf-8")
    with pytest.raises(ValueError, match="HEAD mismatch"):
        compile_foom_receipt(ops, receipt_paths=[mismatched], expected_head_sha="abc123")

    valid = tmp_path / "valid.json"
    valid.write_text(json.dumps({"sealed": True, "head_sha": "abc123"}), encoding="utf-8")
    ok_res = compile_foom_receipt(ops, receipt_paths=[valid], expected_head_sha="abc123")
    assert ok_res["verdict"] == "CONFIRMED"
    assert ok_res["payload"]["sealed_receipt_count"] == 1


def test_html_escapes_head_sha_xss(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _seed_passing_ops(ops)
    res = compile_foom_receipt(ops, expected_head_sha='<script>alert("x")</script>')
    html_text = Path(res["out_html"]).read_text(encoding="utf-8")
    assert "<script>" not in html_text
    assert "&lt;script&gt;" in html_text


def test_org_vitals_cli_compile_foom_receipt(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _seed_passing_ops(ops)
    sealed = tmp_path / "holdout.json"
    sealed.write_text(json.dumps({"sealed": True, "head_sha": "sha123"}), encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "scripts" / "org_vitals.py"),
            "--repo-root",
            str(tmp_path),
            "--compile-foom-receipt",
            "--foom-receipt",
            str(sealed),
            "--expected-head-sha",
            "sha123",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["foom_receipt"]["verdict"] == "CONFIRMED"
    assert (ops / "FOOM_RECEIPT.md").is_file()
    assert (ops / "foom_scorecard.html").is_file()

    # Unsealed receipt fails closed with non-zero exit code
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"sealed": False, "head_sha": "sha123"}), encoding="utf-8")
    bad_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "scripts" / "org_vitals.py"),
            "--repo-root",
            str(tmp_path),
            "--compile-foom-receipt",
            "--foom-receipt",
            str(bad),
            "--expected-head-sha",
            "sha123",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode == 2
    assert "rejected" in bad_proc.stderr.lower()


def test_honors_falsified_holdout_receipt_and_canonical_seal(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _seed_passing_ops(ops)
    real_receipt = (
        REPO_ROOT
        / "benchmarks"
        / "rev56_foom_crucible"
        / "receipts"
        / "v500_holdout_live_receipt.json"
    )
    if real_receipt.is_file():
        res = compile_foom_receipt(ops, receipt_paths=[real_receipt])
        assert res["verdict"] == "FALSIFIED"
        assert res["payload"]["verified_receipt_count"] == 1
        assert res["payload"]["rejected_receipt_count"] == 0
    else:
        synth = tmp_path / "holdout_falsified.json"
        synth.write_text(
            json.dumps(
                {
                    "holdout_seal_sha256": "a" * 64,
                    "confirmatory_valid": True,
                    "verdict": "FALSIFIED",
                }
            ),
            encoding="utf-8",
        )
        res = compile_foom_receipt(ops, receipt_paths=[synth])
        assert res["verdict"] == "FALSIFIED"
        assert res["payload"]["verified_receipt_count"] == 1


def test_rejects_mismatched_head_across_receipts_without_explicit_sha(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _seed_passing_ops(ops)
    r1 = tmp_path / "r1.json"
    r2 = tmp_path / "r2.json"
    r1.write_text(json.dumps({"sealed": True, "head_sha": "aaa111"}), encoding="utf-8")
    r2.write_text(json.dumps({"sealed": True, "head_sha": "bbb222"}), encoding="utf-8")
    with pytest.raises(ValueError, match="HEAD mismatch across supplied receipts"):
        compile_foom_receipt(ops, receipt_paths=[r1, r2])


def test_non_strict_counts_verified_vs_rejected_separately(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _seed_passing_ops(ops)
    good = tmp_path / "good.json"
    bad = tmp_path / "bad.json"
    good.write_text(json.dumps({"sealed": True, "head_sha": "sha1"}), encoding="utf-8")
    bad.write_text(json.dumps({"sealed": False, "head_sha": "sha1"}), encoding="utf-8")
    res = compile_foom_receipt(
        ops,
        receipt_paths=[good, bad],
        expected_head_sha="sha1",
        strict_sealed=False,
    )
    assert res["verdict"] == "FALSIFIED"
    assert res["payload"]["verified_receipt_count"] == 1
    assert res["payload"]["rejected_receipt_count"] == 1
    md = Path(res["out_md"]).read_text(encoding="utf-8")
    assert "Receipts Rejected:** `1`" in md
