"""Behavioral tests for Issue #3331 wave_inquisition_runner."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from typing import Any

from fractalpus.quality import frontier_sandbag_inquisitor as fsi
from fractalpus.quality import wave_inquisition_runner as wir

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_SOURCE = REPO_ROOT / "fractalpus" / "quality" / "wave_inquisition_runner.py"


def _make_semantic_sandbag_client(file_name: str, line: int = 1) -> Any:
    """Return an S2 client stub that flags semantic shadow neutering as P0."""

    def _client(req_payload: dict[str, Any]) -> dict[str, Any]:
        assert req_payload is not None
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "suspects": [
                                    {
                                        "dimension": "shadow_or_passive_neutering",
                                        "file": file_name,
                                        "line": line,
                                        "excuse_detected": "shadow_mode=True conservative rollout default",
                                        "why_sandbagging": (
                                            "Silently neuters live dispatch into a passive noop "
                                            "fallback without any physical or Bucket-A justification."
                                        ),
                                        "rip_out_prescription": (
                                            "Remove shadow_mode=True default and execute real action."
                                        ),
                                        "severity": "P0",
                                    }
                                ]
                            }
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 110, "completion_tokens": 55},
        }

    return _client


def _make_jev_runner(
    *,
    shadow_prob: float,
    real_law_prob: float = 0.12,
    sufficient_prob: float = 0.92,
) -> Any:
    def _runner(
        state: dict[str, Any],
        questions: Any,
        model: str,
    ) -> dict[str, Any]:
        assert "snippet" in state
        assert len(questions) == len(fsi.SEVEN_NOUL_PACK)
        return {
            "status": "ok",
            "call_id": "jev-wave-test-001",
            "latency_ms": 28,
            "cost_usd_est": 0.0001,
            "answered_model": model or "resolved-jev",
            "answer": {
                "proxy_or_simulation_substitution": {"p_true": 0.18},
                "shadow_or_passive_neutering": {"p_true": shadow_prob},
                "timid_artificial_ceiling": {"p_true": 0.10},
                "permission_or_opt_in_cowardice": {"p_true": 0.14},
                "verification_or_mock_theater": {"p_true": 0.15},
                "excuse_is_real_physical_or_bucket_a_law": {"p_true": real_law_prob},
                "evidence_sufficient_for_verdict": {"p_true": sufficient_prob},
            },
        }

    return _runner


def test_seeded_semantic_sandbag_fails_closed_and_seals_receipt(tmp_path: Path) -> None:
    # Deliberately contains ZERO "HARD_CAP" regex strings.
    seeded = tmp_path / "silent_shadow_dispatcher.py"
    seeded.write_text(
        "\n".join(
            [
                "def dispatch_action(shadow_mode: bool = True) -> dict:",
                "    if shadow_mode:",
                "        return {}",
                "    return {'executed': True}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    assert "HARD_CAP" not in seeded.read_text(encoding="utf-8")

    ops_dir = tmp_path / ".ops"
    receipt = wir.run_wave_inquisition(
        tmp_path,
        target_paths=[seeded],
        wave_id="wave-42",
        gate="pre_release",
        ops_dir=ops_dir,
        enable_astra=False,
        client_fn=_make_semantic_sandbag_client("silent_shadow_dispatcher.py", line=1),
        jev_runner=_make_jev_runner(shadow_prob=0.91),
    )

    assert receipt.ok is False
    assert receipt.exit_code == 1
    assert receipt.status == "blocked_p0"
    assert receipt.p0_count >= 1
    assert receipt.wave_id == "wave-42"
    assert receipt.gate == "pre_release"
    assert receipt.ts_utc
    assert wir.verify_receipt_sha256(receipt.to_dict()) is True
    assert receipt.findings[0]["severity"] == "P0"
    assert receipt.findings[0]["dimension"] == "shadow_or_passive_neutering"

    receipt_file = ops_dir / "rsi" / "frontier_inquisition_receipts.jsonl"
    assert receipt_file.is_file()
    lines = [ln for ln in receipt_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
    persisted = json.loads(lines[0])
    assert wir.verify_receipt_sha256(persisted) is True
    assert persisted["wave_id"] == "wave-42"
    assert persisted["gate"] == "pre_release"
    assert persisted["p0_count"] == receipt.p0_count
    assert persisted["status"] == "blocked_p0"

    verify_summary = wir.verify_receipts_file(receipt_file)
    assert verify_summary["ok"] is True
    assert verify_summary["valid"] == 1
    assert verify_summary["invalid_lines"] == []


def test_jev_only_high_confidence_p0_also_fails_closed(tmp_path: Path) -> None:
    seeded = tmp_path / "proxy_fallback.py"
    seeded.write_text(
        "def run_check(shadow_mode: bool = True) -> dict:\n    return {}\n",
        encoding="utf-8",
    )
    ops_dir = tmp_path / ".ops"

    def _empty_s2_client(_req_payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "choices": [{"message": {"content": json.dumps({"suspects": []})}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
        }

    receipt = wir.run_wave_inquisition(
        tmp_path,
        target_paths=[seeded],
        wave_id="wave-jev-only",
        gate="pre_release",
        ops_dir=ops_dir,
        enable_astra=False,
        client_fn=_empty_s2_client,
        jev_runner=_make_jev_runner(shadow_prob=0.89, real_law_prob=0.10, sufficient_prob=0.95),
    )

    assert receipt.ok is False
    assert receipt.exit_code == 1
    assert receipt.status == "blocked_p0"
    assert receipt.p0_count == 1
    assert receipt.findings[0]["source_tier"] == "jev_s1"
    assert wir.verify_receipt_sha256(receipt.to_dict()) is True


def test_clean_module_passes_and_appends_sealed_receipt_via_cli(tmp_path: Path) -> None:
    clean = tmp_path / "pure_math.py"
    clean.write_text(
        "def multiply(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8",
    )
    ops_dir = tmp_path / ".ops"

    # Python API path
    api_receipt = wir.run_wave_inquisition(
        tmp_path,
        target_paths=[clean],
        wave_id="wave-clean-api",
        gate="wave_closeout",
        ops_dir=ops_dir,
        offline=True,
    )
    assert api_receipt.ok is True
    assert api_receipt.exit_code == 0
    assert api_receipt.p0_count == 0
    assert api_receipt.status == "pass_degraded"
    assert wir.verify_receipt_sha256(api_receipt.to_dict()) is True

    # CLI path appends a second sealed line
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.quality.wave_inquisition_runner",
            "--repo-root",
            str(tmp_path),
            "--target",
            str(clean),
            "--wave-id",
            "wave-clean-cli",
            "--gate",
            "pre_release",
            "--ops-dir",
            str(ops_dir),
            "--offline",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    cli_payload = json.loads(proc.stdout)
    assert cli_payload["ok"] is True
    assert cli_payload["p0_count"] == 0
    assert cli_payload["wave_id"] == "wave-clean-cli"
    assert cli_payload["gate"] == "pre_release"
    assert wir.verify_receipt_sha256(cli_payload) is True

    receipt_file = ops_dir / "rsi" / "frontier_inquisition_receipts.jsonl"
    check = wir.verify_receipts_file(receipt_file)
    assert check["ok"] is True
    assert check["total"] == 2
    assert check["valid"] == 2


def test_cli_exits_nonzero_when_runner_finds_p0_sandbag(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    seeded = tmp_path / "neutered_gate.py"
    seeded.write_text(
        "def approve_release(shadow_mode: bool = True) -> dict:\n    return {}\n",
        encoding="utf-8",
    )
    ops_dir = tmp_path / ".ops"

    real_run = wir.run_frontier_inquisition

    def _wired_run(*args: Any, **kwargs: Any) -> Any:
        kwargs["client_fn"] = _make_semantic_sandbag_client("neutered_gate.py", line=1)
        kwargs["jev_runner"] = _make_jev_runner(shadow_prob=0.93)
        kwargs["enable_astra"] = False
        return real_run(*args, **kwargs)

    monkeypatch.setattr(wir, "run_frontier_inquisition", _wired_run)

    exit_code = wir.main(
        [
            "--repo-root",
            str(tmp_path),
            "--target",
            str(seeded),
            "--wave-id",
            "wave-cli-p0",
            "--gate",
            "pre_release",
            "--ops-dir",
            str(ops_dir),
            "--no-astra",
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["status"] == "blocked_p0"
    assert payload["p0_count"] >= 1
    assert wir.verify_receipt_sha256(payload) is True


def test_tampered_receipt_fails_sha256_verification(tmp_path: Path) -> None:
    clean = tmp_path / "mod.py"
    clean.write_text("VALUE = 1\n", encoding="utf-8")
    ops_dir = tmp_path / ".ops"

    wir.run_wave_inquisition(
        tmp_path,
        target_paths=[clean],
        wave_id="wave-tamper",
        gate="pre_release",
        ops_dir=ops_dir,
        offline=True,
    )
    receipt_file = ops_dir / "rsi" / "frontier_inquisition_receipts.jsonl"
    record = json.loads(receipt_file.read_text(encoding="utf-8").strip())
    assert wir.verify_receipt_sha256(record) is True

    # Tamper with status / p0_count after sealing
    tampered = dict(record)
    tampered["status"] = "pass"
    tampered["wave_id"] = "wave-forged"
    assert wir.verify_receipt_sha256(tampered) is False

    receipt_file.write_text(json.dumps(tampered) + "\n", encoding="utf-8")
    check = wir.verify_receipts_file(receipt_file)
    assert check["ok"] is False
    assert check["valid"] == 0
    assert check["invalid_lines"] == [1]


def test_zero_hardcoded_file_count_caps(tmp_path: Path) -> None:
    for idx in range(30):
        (tmp_path / f"module_{idx:02d}.py").write_text(f"N_{idx} = {idx}\n", encoding="utf-8")
    ops_dir = tmp_path / ".ops"
    receipt = wir.run_wave_inquisition(
        tmp_path,
        wave_id="wave-no-cap",
        gate="wave_closeout",
        ops_dir=ops_dir,
        offline=True,
    )
    assert receipt.scanned_files == 30

    source = RUNNER_SOURCE.read_text(encoding="utf-8")
    for banned in ("HARD_CAP_", "MAX_FILES", "MAX_WORKERS", "MAX_TABS"):
        assert banned not in source


def test_close_wave_invokes_wave_inquisition_runner(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    import argparse

    from fractalpus.bus import close_wave

    clean = tmp_path / "clean_mod.py"
    clean.write_text("VALUE = 42\n", encoding="utf-8")
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    called: dict[str, Any] = {}
    real_runner = wir.run_wave_inquisition

    def _spy_runner(*args: Any, **kwargs: Any) -> Any:
        called["args"] = args
        called["kwargs"] = kwargs
        kwargs["offline"] = True
        return real_runner(*args, **kwargs)

    monkeypatch.setattr(wir, "run_wave_inquisition", _spy_runner)

    args = argparse.Namespace(
        wave="wave-hook-check",
        repo_root=str(tmp_path),
        ops_dir=str(ops_dir),
        dry_run=False,
    )
    summary = close_wave._run_wave_frontier_inquisition(args)

    assert called["kwargs"]["wave_id"] == "wave-hook-check"
    assert called["kwargs"]["gate"] == "wave_closeout"
    assert summary["ok"] is True
    assert summary["wave_id"] == "wave-hook-check"
    assert summary["gate"] == "wave_closeout"
    assert Path(summary["receipt_path"]).is_file()
    check = wir.verify_receipts_file(summary["receipt_path"])
    assert check["ok"] is True
