"""Behavioral tests for the cryptographically signed Release-Over-Release Pareto Leaderboard."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.arena_v2.signed_leaderboard import (
    GENESIS_HASH,
    ReleaseMetrics,
    SignedParetoLeaderboard,
    ingest_arena_receipt,
)
from fractalpus.commands import discover_commands
from fractalpus.commands.leaderboard_cmd import cmd_leaderboard, register_parser


def _make_metrics(
    quality: float = 0.90,
    latency: float = 120.0,
    cost: float = 0.05,
    parallelism: float = 4.0,
) -> ReleaseMetrics:
    return ReleaseMetrics(
        quality_score=quality,
        median_latency_ms=latency,
        cost_per_task_usd=cost,
        effective_parallelism=parallelism,
    )


def _seed_three_releases(ledger_path: Path, signing_key: str | None = None) -> SignedParetoLeaderboard:
    lb = SignedParetoLeaderboard(ledger_path)
    lb.append_entry(
        release_tag="v1.0.0",
        commit_sha="aaa111111111",
        metrics=_make_metrics(0.80, 200.0, 0.10, 2.0),
        evidence_sha256="e" * 64,
        signing_key=signing_key,
    )
    lb.append_entry(
        release_tag="v1.1.0",
        commit_sha="bbb222222222",
        metrics=_make_metrics(0.88, 150.0, 0.08, 4.0),
        evidence_sha256="f" * 64,
        signing_key=signing_key,
    )
    lb.append_entry(
        release_tag="v1.2.0",
        commit_sha="ccc333333333",
        metrics=_make_metrics(0.95, 110.0, 0.05, 8.0),
        evidence_sha256="a" * 64,
        signing_key=signing_key,
    )
    return lb


def test_hash_chain_verifies_and_detects_single_byte_metric_tamper(tmp_path: Path) -> None:
    ledger_path = tmp_path / "leaderboard.jsonl"
    lb = _seed_three_releases(ledger_path)

    ok_report = lb.verify_chain()
    assert ok_report.valid is True
    assert ok_report.entry_count == 3
    assert ok_report.offending_index is None
    assert ok_report.head_hash != GENESIS_HASH

    # Tamper with 1 metric value on entry index 1 (v1.1.0 quality_score 0.88 -> 0.89)
    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    tampered_row = json.loads(lines[1])
    tampered_row["metrics"]["quality_score"] = 0.89
    lines[1] = json.dumps(tampered_row, sort_keys=True, separators=(",", ":"))
    ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    bad_report = lb.verify_chain()
    assert bad_report.valid is False
    assert bad_report.offending_index == 1
    assert "Hash mismatch" in bad_report.reason

    # Refuses to append to a tampered ledger
    with pytest.raises(ValueError, match="tampered"):
        lb.append_entry(
            release_tag="v1.3.0",
            commit_sha="ddd444444444",
            metrics=_make_metrics(0.96, 100.0, 0.04, 10.0),
            evidence_sha256="b" * 64,
        )


def test_hash_chain_detects_deletion_and_reordering(tmp_path: Path) -> None:
    ledger_path = tmp_path / "leaderboard.jsonl"
    lb = _seed_three_releases(ledger_path)
    original_lines = ledger_path.read_text(encoding="utf-8").splitlines()

    # Delete middle line (index 1)
    ledger_path.write_text("\n".join([original_lines[0], original_lines[2]]) + "\n", encoding="utf-8")
    del_report = lb.verify_chain()
    assert del_report.valid is False
    assert del_report.offending_index == 1

    # Reorder lines 1 and 2
    ledger_path.write_text(
        "\n".join([original_lines[0], original_lines[2], original_lines[1]]) + "\n",
        encoding="utf-8",
    )
    reorder_report = lb.verify_chain()
    assert reorder_report.valid is False
    assert reorder_report.offending_index == 1


def test_hmac_signing_and_wrong_key_rejection(tmp_path: Path) -> None:
    ledger_path = tmp_path / "hmac_leaderboard.jsonl"
    lb = _seed_three_releases(ledger_path, signing_key="secret-release-key")

    assert lb.verify_chain(signing_key="secret-release-key", require_hmac=True).valid is True

    wrong_key_report = lb.verify_chain(signing_key="wrong-key", require_hmac=True)
    assert wrong_key_report.valid is False
    assert wrong_key_report.offending_index == 0
    assert "HMAC" in wrong_key_report.reason


def test_semver_monotonicity_and_backfill_flag(tmp_path: Path) -> None:
    lb = _seed_three_releases(tmp_path / "semver.jsonl")
    with pytest.raises(ValueError, match="Non-monotonic"):
        lb.append_entry(
            release_tag="v1.1.0",
            commit_sha="eee555555555",
            metrics=_make_metrics(),
            evidence_sha256="c" * 64,
        )

    entry = lb.append_entry(
        release_tag="v1.1.5",
        commit_sha="eee555555555",
        metrics=_make_metrics(),
        evidence_sha256="c" * 64,
        allow_backfill=True,
    )
    assert entry.entry_index == 3
    assert lb.verify_chain().valid is True


def test_pareto_frontier_dominance_and_tradeoffs(tmp_path: Path) -> None:
    lb = SignedParetoLeaderboard(tmp_path / "pareto.jsonl")
    # v1.0.0: strictly dominated by v1.1.0
    lb.append_entry(
        release_tag="v1.0.0",
        commit_sha="11111111",
        metrics=_make_metrics(quality=0.80, latency=200.0, cost=0.10, parallelism=2.0),
        evidence_sha256="1" * 64,
    )
    # v1.1.0: strictly dominates v1.0.0
    lb.append_entry(
        release_tag="v1.1.0",
        commit_sha="22222222",
        metrics=_make_metrics(quality=0.90, latency=150.0, cost=0.08, parallelism=4.0),
        evidence_sha256="2" * 64,
    )
    # v1.2.0: incomparable tradeoff vs v1.1.0 (higher quality & parallelism, slightly higher latency)
    lb.append_entry(
        release_tag="v1.2.0",
        commit_sha="33333333",
        metrics=_make_metrics(quality=0.97, latency=170.0, cost=0.07, parallelism=8.0),
        evidence_sha256="3" * 64,
    )

    frontier_tags = [e.release_tag for e in lb.compute_pareto_frontier()]
    assert frontier_tags == ["v1.1.0", "v1.2.0"]

    # v1.3.0 strictly dominates both v1.1.0 and v1.2.0 -> advances frontier to singleton
    lb.append_entry(
        release_tag="v1.3.0",
        commit_sha="44444444",
        metrics=_make_metrics(quality=0.99, latency=100.0, cost=0.03, parallelism=16.0),
        evidence_sha256="4" * 64,
    )
    assert [e.release_tag for e in lb.compute_pareto_frontier()] == ["v1.3.0"]


def test_monotonic_progress_honestly_flags_regressions(tmp_path: Path) -> None:
    lb = _seed_three_releases(tmp_path / "mono.jsonl")
    clean_mono = lb.check_monotonic_progress()
    assert clean_mono.monotonic_overall is True
    assert clean_mono.pareto_dominant_jumps == 2
    assert clean_mono.regression_count == 0

    # Append a release with a latency & cost regression
    lb.append_entry(
        release_tag="v1.3.0",
        commit_sha="ddd444444444",
        metrics=_make_metrics(quality=0.96, latency=180.0, cost=0.09, parallelism=8.0),
        evidence_sha256="d" * 64,
    )
    reg_mono = lb.check_monotonic_progress()
    assert reg_mono.monotonic_overall is False
    assert reg_mono.regression_count == 1
    last_delta = reg_mono.deltas[-1]
    assert last_delta.has_regression is True
    assert set(last_delta.regressed_metrics) == {"median_latency_ms", "cost_per_task_usd"}

    md = lb.render_markdown()
    assert "VERIFIED" in md
    assert "REGRESSION: median_latency_ms, cost_per_task_usd" in md


def test_ingest_arena_receipt_from_json_file(tmp_path: Path) -> None:
    receipt_data = {
        "schema_version": "1.0",
        "ref": "v2.0.0",
        "resolved_sha": "deadbeef1234",
        "version": "2.0.0",
        "repo_root_mode": "git_archive",
        "evaluated_utc": "2026-12-25T12:00:00.000Z",
        "domains": [
            {
                "domain": 1,
                "tasks_total": 2,
                "tasks_passed": 2,
                "pass_rate": 1.0,
                "total_wall_clock_ms": 250.0,
                "tasks": [
                    {"task_id": "t1", "wall_clock_ms": 100.0, "passed": True},
                    {"task_id": "t2", "wall_clock_ms": 150.0, "passed": True},
                ],
            }
        ],
        "aggregate_pass_rate": 0.94,
        "total_wall_clock_ms": 250.0,
        "critical_checks_ok": True,
        "receipt_sha256": "9" * 64,
    }
    receipt_path = tmp_path / "arena_receipt.json"
    receipt_path.write_text(json.dumps(receipt_data), encoding="utf-8")

    lb = SignedParetoLeaderboard(tmp_path / "from_receipt.jsonl")
    entry = ingest_arena_receipt(
        receipt_path,
        ledger=lb,
        cost_per_task_usd=0.04,
        effective_parallelism=6.0,
    )
    assert entry.release_tag == "v2.0.0"
    assert entry.commit_sha == "deadbeef1234"
    assert entry.metrics.quality_score == pytest.approx(0.94)
    assert entry.metrics.median_latency_ms == pytest.approx(125.0)
    assert entry.metrics.cost_per_task_usd == pytest.approx(0.04)
    assert entry.metrics.effective_parallelism == pytest.approx(6.0)
    assert entry.evidence_sha256 == "9" * 64
    assert lb.verify_chain().valid is True


def test_cli_discovery_and_end_to_end_record_verify_show_tamper(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    discovered = discover_commands(reload=True)
    assert "leaderboard" in discovered
    assert callable(discovered["leaderboard"].handler)
    assert discovered["leaderboard"].handler.__name__ == "cmd_leaderboard"

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)

    ledger_path = tmp_path / "cli_ledger.jsonl"

    # 1. record
    args_rec = parser.parse_args(
        [
            "leaderboard",
            "record",
            "--ledger",
            str(ledger_path),
            "--tag",
            "v1.0.0",
            "--commit",
            "abc12345",
            "--quality",
            "0.92",
            "--latency-ms",
            "115.0",
            "--cost-usd",
            "0.03",
            "--parallelism",
            "5.0",
            "--json",
        ]
    )
    assert cmd_leaderboard(args_rec) == 0
    rec_out = json.loads(capsys.readouterr().out)
    assert rec_out["release_tag"] == "v1.0.0"

    # 2. verify (clean)
    args_ver = parser.parse_args(["leaderboard", "verify", "--ledger", str(ledger_path), "--json"])
    assert cmd_leaderboard(args_ver) == 0
    ver_out = json.loads(capsys.readouterr().out)
    assert ver_out["valid"] is True

    # 3. show --json
    args_show = parser.parse_args(["leaderboard", "show", "--ledger", str(ledger_path), "--json"])
    assert cmd_leaderboard(args_show) == 0
    show_out = json.loads(capsys.readouterr().out)
    assert len(show_out["pareto_frontier"]) == 1

    # 4. tamper -> verify MUST return non-zero!
    raw_text = ledger_path.read_text(encoding="utf-8").replace("0.92", "0.99")
    ledger_path.write_text(raw_text, encoding="utf-8")
    assert cmd_leaderboard(args_ver) == 1
    bad_out = json.loads(capsys.readouterr().out)
    assert bad_out["valid"] is False
    assert bad_out["offending_index"] == 0
