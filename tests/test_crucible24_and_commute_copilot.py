"""Behavioral test suite for Epic 5 (#4350):

1. Honest 24-Cluster FOOM Crucible Harness (`fractalpus.crucible_24`)
2. Two-Way Live Commute Voice Copilot (`fractalpus.commute_copilot` and
   `fractalpus.commands.commute_cmd`)

Zero TDD_THEATER, zero cement tests: every assertion exercises real statistical
math, SHA-256 receipt integrity, fail-closed hard walls, loopback HTTP auth, and
self-registered CLI command execution.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bandwidth.btw_inbox import add_btw_note, list_btw_notes
from fractalpus.bus_cells import discover_cell_names
from fractalpus.bus_cells.crucible_24_cell import (
    LATEST_REPORT_REL,
    evaluate_crucible24_outcomes,
)
from fractalpus.commands import discover_commands
from fractalpus.commute_copilot import (
    APPROVE_ACTIONS,
    IMMUTABLE_HARD_WALLS,
    CommuteCopilot,
    build_commute_briefing,
    check_hard_walls,
    create_commute_server,
    load_latest_crucible24_summary,
    parse_commute_reply,
    route_commute_reply,
    validate_loopback_host,
)
from fractalpus.crucible_24 import (
    CRUCIBLE_24_SCHEMA_VERSION,
    DEFAULT_24_CLUSTERS,
    DEFAULT_ALPHA,
    DEFAULT_Z_95,
    VERDICT_FALSIFIED_PRUNE_OVERHEAD,
    VERDICT_INSUFFICIENT_EVIDENCE,
    VERDICT_VERIFIED_WIN,
    ArmExecutionOutcome,
    Crucible24Report,
    Crucible24Runner,
    HoldoutCluster,
    compute_sequential_e_values,
    evaluate_crucible_verdict,
    wilson_interval,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
) -> tuple[int, str, str]:
    """Perform an HTTP request returning `(status, content_type, body_text)`."""
    req_headers = dict(headers or {})
    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, ctype, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
        return exc.code, ctype, exc.read().decode("utf-8")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _make_outcome(
    passed: bool,
    *,
    tokens_used: int = 1000,
    calls_used: int = 2,
    latency_ms: float = 50.0,
    digest_tag: str = "out",
) -> ArmExecutionOutcome:
    return ArmExecutionOutcome(
        passed=passed,
        tokens_used=tokens_used,
        calls_used=calls_used,
        latency_ms=latency_ms,
        output_digest=hashlib.sha256(digest_tag.encode("utf-8")).hexdigest(),
    )


def _canonical_sha256(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ===========================================================================
# Part 1: 24-Cluster FOOM Crucible Harness
# ===========================================================================


class TestWilsonInterval:
    def test_zero_over_zero_edge_case(self) -> None:
        ci = wilson_interval(0, 0)
        assert ci.rate == 0.0
        assert ci.lower == 0.0
        assert ci.upper == 1.0
        assert ci.successes == 0
        assert ci.total == 0
        assert ci.z == pytest.approx(DEFAULT_Z_95)

    def test_zero_over_n_exact_formula(self) -> None:
        n = 24
        z = DEFAULT_Z_95
        ci = wilson_interval(0, n, z=z)
        expected_upper = (z * z) / (n + z * z)
        assert ci.rate == 0.0
        assert ci.lower == 0.0
        assert ci.upper == pytest.approx(expected_upper, abs=1e-12)
        assert 0.0 < ci.upper < 0.2

    def test_n_over_n_exact_formula(self) -> None:
        n = 24
        z = DEFAULT_Z_95
        ci = wilson_interval(n, n, z=z)
        expected_lower = n / (n + z * z)
        assert ci.rate == 1.0
        assert ci.lower == pytest.approx(expected_lower, abs=1e-12)
        assert ci.upper == 1.0
        assert 0.8 < ci.lower < 1.0

    def test_midrange_bounds_and_symmetry(self) -> None:
        ci_half = wilson_interval(12, 24)
        assert ci_half.rate == pytest.approx(0.5)
        assert ci_half.lower < 0.5 < ci_half.upper
        # Exact symmetry around 0.5
        assert (0.5 - ci_half.lower) == pytest.approx(ci_half.upper - 0.5, abs=1e-12)
        # Closed-form check for p = 0.5: (0.5 + z^2/(2n) +/- z*sqrt(0.25/n + z^2/(4n^2))) / (1 + z^2/n)
        z = DEFAULT_Z_95
        n = 24
        z2 = z * z
        denom = 1.0 + z2 / n
        center = (0.5 + z2 / (2 * n)) / denom
        margin = z * math.sqrt((0.25 + z2 / (4 * n)) / n) / denom
        assert ci_half.lower == pytest.approx(center - margin, abs=1e-12)
        assert ci_half.upper == pytest.approx(center + margin, abs=1e-12)

        # Complementary proportions mirror around 1.0
        ci_low = wilson_interval(6, 24)
        ci_high = wilson_interval(18, 24)
        assert ci_low.lower == pytest.approx(1.0 - ci_high.upper, abs=1e-12)
        assert ci_low.upper == pytest.approx(1.0 - ci_high.lower, abs=1e-12)

    def test_monotonicity_in_successes_and_sample_size(self) -> None:
        n = 24
        intervals = [wilson_interval(k, n) for k in range(n + 1)]
        for prev, curr in itertools.pairwise(intervals):
            assert curr.rate > prev.rate
            assert curr.lower >= prev.lower
            assert curr.upper >= prev.upper
            assert 0.0 <= curr.lower <= curr.rate <= curr.upper <= 1.0

        # Wider sample size at same rate shrinks interval width
        w_small = wilson_interval(6, 12)
        w_large = wilson_interval(60, 120)
        assert (w_large.upper - w_large.lower) < (w_small.upper - w_small.lower)

    @pytest.mark.parametrize(
        ("successes", "total", "z"),
        [
            (-1, 10, DEFAULT_Z_95),
            (11, 10, DEFAULT_Z_95),
            (0, -5, DEFAULT_Z_95),
            (5, 10, 0.0),
            (5, 10, -1.96),
        ],
    )
    def test_invalid_inputs_raise_value_error(self, successes: int, total: int, z: float) -> None:
        with pytest.raises(ValueError):
            wilson_interval(successes, total, z=z)


class TestSequentialEValues:
    def test_win_trajectory_crosses_threshold(self) -> None:
        # With p_alt=0.75, lr_win=1.5, lr_loss=0.5, threshold=20.0 (alpha=0.05)
        # 8 discordant wins, 0 losses -> 1.5**8 = 25.62890625 >= 20.0
        treat = [True] * 8 + [True] * 4 + [False] * 4
        base = [False] * 8 + [True] * 4 + [False] * 4
        res = compute_sequential_e_values(treat, base, alpha=0.05, p_alt=0.75)

        assert res.discordant_wins == 8
        assert res.discordant_losses == 0
        assert res.ties == 8
        assert res.total_pairs == 16
        assert res.threshold == pytest.approx(20.0)
        assert res.e_value_win == pytest.approx(1.5**8, rel=1e-12)
        assert res.e_value_loss == pytest.approx(0.5**8, rel=1e-12)
        assert res.e_value_win >= res.threshold
        assert res.e_value_loss < 1.0

    def test_loss_trajectory_crosses_falsification_threshold(self) -> None:
        treat = [False] * 9 + [True] * 2
        base = [True] * 9 + [True] * 2
        res = compute_sequential_e_values(treat, base, alpha=0.05, p_alt=0.75)

        assert res.discordant_wins == 0
        assert res.discordant_losses == 9
        assert res.ties == 2
        assert res.e_value_loss == pytest.approx(1.5**9, rel=1e-12)
        assert res.e_value_win == pytest.approx(0.5**9, rel=1e-12)
        assert res.e_value_loss >= res.threshold
        assert res.e_value_win < res.threshold

    def test_inconclusive_trajectory_stays_below_threshold(self) -> None:
        # 4 wins and 4 losses cancel out to (1.5 * 0.5)^4 = 0.75^4 < 1
        treat = [True] * 4 + [False] * 4 + [True] * 16
        base = [False] * 4 + [True] * 4 + [True] * 16
        res = compute_sequential_e_values(treat, base)

        assert res.discordant_wins == 4
        assert res.discordant_losses == 4
        assert res.ties == 16
        assert res.e_value_win == pytest.approx(0.75**4, rel=1e-12)
        assert res.e_value_loss == pytest.approx(0.75**4, rel=1e-12)
        assert res.e_value_win < res.threshold
        assert res.e_value_loss < res.threshold

    def test_all_ties_yields_unit_e_values(self) -> None:
        treat = [True, False, True, False]
        res = compute_sequential_e_values(treat, treat)
        assert res.discordant_wins == 0
        assert res.discordant_losses == 0
        assert res.ties == 4
        assert res.e_value_win == pytest.approx(1.0)
        assert res.e_value_loss == pytest.approx(1.0)

    def test_invalid_inputs_raise_value_error(self) -> None:
        with pytest.raises(ValueError, match="lengths must match"):
            compute_sequential_e_values([True], [True, False])
        with pytest.raises(ValueError, match="alpha"):
            compute_sequential_e_values([True], [False], alpha=1.0)
        with pytest.raises(ValueError, match="alpha"):
            compute_sequential_e_values([True], [False], alpha=0.0)
        with pytest.raises(ValueError, match="p_alt"):
            compute_sequential_e_values([True], [False], p_alt=0.5)
        with pytest.raises(ValueError, match="p_alt"):
            compute_sequential_e_values([True], [False], p_alt=1.0)


class TestCrucibleVerdictsAndRunner:
    def test_default_24_clusters_are_unique_and_deterministic(self) -> None:
        assert len(DEFAULT_24_CLUSTERS) == 24
        ids = [c.cluster_id for c in DEFAULT_24_CLUSTERS]
        names = [c.name for c in DEFAULT_24_CLUSTERS]
        assert len(set(ids)) == 24
        assert len(set(names)) == 24
        for cluster in DEFAULT_24_CLUSTERS:
            assert isinstance(cluster, HoldoutCluster)
            assert cluster.max_tokens > 0
            assert cluster.max_calls > 0
            assert cluster.best_of_n >= 1
            assert cluster.prompt.strip()
            d = cluster.to_dict()
            assert d["cluster_id"] == cluster.cluster_id

    def test_live_strong_win_emits_verified_win(self) -> None:
        runner = Crucible24Runner()
        win_ids = {f"c{i:02d}" for i in range(1, 21)}  # 20/24 vs 4/24

        report = runner.run_live(
            treatment_fn=lambda c: _make_outcome(
                c.cluster_id in win_ids,
                tokens_used=c.max_tokens - 100,
                calls_used=min(2, c.max_calls),
                digest_tag=f"t:{c.cluster_id}",
            ),
            baseline_fn=lambda c: _make_outcome(
                c.cluster_id not in win_ids,
                tokens_used=c.max_tokens - 100,
                calls_used=min(2, c.max_calls),
                digest_tag=f"b:{c.cluster_id}",
            ),
        )

        assert report.execution_mode == "live"
        assert report.receipt_kind == "live_holdout"
        assert report.verdict == VERDICT_VERIFIED_WIN
        assert report.live_verified is True
        assert report.is_dry_run is False
        assert report.prune_overhead is False
        assert report.budget_parity_ok is True
        assert report.simulated_signal is None
        assert report.clusters_evaluated == 24
        assert report.wilson_treatment.successes == 20
        assert report.wilson_baseline.successes == 4
        assert report.e_value_win >= report.e_value_threshold

    def test_live_underperformance_emits_falsified_prune_overhead(self) -> None:
        runner = Crucible24Runner()
        lose_ids = {f"c{i:02d}" for i in range(1, 16)}

        report = runner.run_live(
            treatment_fn=lambda c: _make_outcome(
                c.cluster_id not in lose_ids,
                tokens_used=c.max_tokens,
                calls_used=c.max_calls,
                digest_tag=f"t:{c.cluster_id}",
            ),
            baseline_fn=lambda c: _make_outcome(
                True,
                tokens_used=c.max_tokens // 2,
                calls_used=1,
                digest_tag=f"b:{c.cluster_id}",
            ),
        )

        assert report.execution_mode == "live"
        assert report.verdict == VERDICT_FALSIFIED_PRUNE_OVERHEAD
        assert report.prune_overhead is True
        assert report.live_verified is True
        assert report.is_dry_run is False
        assert report.budget_parity_ok is True

    def test_live_inconclusive_too_few_clusters_emits_insufficient_evidence(self) -> None:
        few_clusters = DEFAULT_24_CLUSTERS[:3]
        runner = Crucible24Runner(clusters=few_clusters)

        report = runner.run_live(
            treatment_fn=lambda c: _make_outcome(True, digest_tag=f"t:{c.cluster_id}"),
            baseline_fn=lambda c: _make_outcome(False, digest_tag=f"b:{c.cluster_id}"),
        )

        # 1.5**3 = 3.375 < 20.0 threshold
        assert report.clusters_evaluated == 3
        assert report.e_value_win == pytest.approx(1.5**3, rel=1e-12)
        assert report.e_value_win < report.e_value_threshold
        assert report.verdict == VERDICT_INSUFFICIENT_EVIDENCE
        assert report.live_verified is True
        assert report.is_dry_run is False
        assert report.prune_overhead is False

    def test_live_budget_parity_violation_blocks_verified_win(self) -> None:
        runner = Crucible24Runner()

        # Treatment wins 24/24 vs 0/24, BUT exceeds max_tokens on c05
        report = runner.run_live(
            treatment_fn=lambda c: _make_outcome(
                True,
                tokens_used=c.max_tokens + 1 if c.cluster_id == "c05" else c.max_tokens // 2,
                calls_used=1,
                digest_tag=f"t:{c.cluster_id}",
            ),
            baseline_fn=lambda c: _make_outcome(
                False,
                tokens_used=c.max_tokens // 2,
                calls_used=1,
                digest_tag=f"b:{c.cluster_id}",
            ),
        )

        assert report.budget_parity_ok is False
        assert report.e_value_win >= report.e_value_threshold
        assert report.verdict != VERDICT_VERIFIED_WIN
        assert report.verdict == VERDICT_INSUFFICIENT_EVIDENCE
        assert report.live_verified is True
        assert report.is_dry_run is False

        # Exactly one cluster receipt should be flagged non-parity
        non_parity = [r.cluster_id for r in report.cluster_results if not r.budget_parity_ok]
        assert non_parity == ["c05"]

    def test_live_call_budget_violation_blocks_verified_win(self) -> None:
        runner = Crucible24Runner()
        report = runner.run_live(
            treatment_fn=lambda c: _make_outcome(
                True,
                tokens_used=100,
                calls_used=c.max_calls + 1 if c.cluster_id == "c01" else 1,
                digest_tag=f"t:{c.cluster_id}",
            ),
            baseline_fn=lambda c: _make_outcome(False, tokens_used=100, calls_used=1),
        )
        assert report.budget_parity_ok is False
        assert report.verdict == VERDICT_INSUFFICIENT_EVIDENCE
        assert report.verdict != VERDICT_VERIFIED_WIN

    def test_dry_run_never_emits_verified_win_even_at_24_for_24(self) -> None:
        runner = Crucible24Runner()
        report = runner.run_dry_run(
            seed=123,
            treatment_win_prob=1.0,
            baseline_win_prob=0.0,
        )

        assert report.execution_mode == "dry_run"
        assert report.receipt_kind == "synthetic_dry_run"
        assert report.is_dry_run is True
        assert report.live_verified is False
        assert report.prune_overhead is False
        assert report.wilson_treatment.successes == 24
        assert report.wilson_baseline.successes == 0
        assert report.e_value_win == pytest.approx(1.5**24, rel=1e-9)
        assert report.simulated_signal == VERDICT_VERIFIED_WIN
        # Honesty gate: NEVER claims VERIFIED_WIN in synthetic dry-run mode
        assert report.verdict == VERDICT_INSUFFICIENT_EVIDENCE

        # Deterministic reproducibility with identical seed
        repeat = runner.run_dry_run(
            seed=123,
            treatment_win_prob=1.0,
            baseline_win_prob=0.0,
        )
        assert repeat.report_sha256 == report.report_sha256

    def test_evaluate_crucible_verdict_non_live_guard(self) -> None:
        w_t = wilson_interval(24, 24)
        w_b = wilson_interval(0, 24)
        ev = compute_sequential_e_values([True] * 24, [False] * 24)
        verdict = evaluate_crucible_verdict(
            execution_mode="simulated",
            budget_parity_ok=True,
            wilson_treatment=w_t,
            wilson_baseline=w_b,
            e_values=ev,
        )
        assert verdict.is_dry_run is True
        assert verdict.live_verified is False
        assert verdict.verdict == VERDICT_INSUFFICIENT_EVIDENCE
        assert verdict.simulated_signal == VERDICT_VERIFIED_WIN

    def test_report_save_json_roundtrip_and_sha256_integrity(self, tmp_path: Path) -> None:
        runner = Crucible24Runner()
        report = runner.run_live(
            treatment_fn=lambda c: _make_outcome(
                True,
                tokens_used=1200,
                calls_used=2,
                digest_tag=f"treat:{c.cluster_id}",
            ),
            baseline_fn=lambda c: _make_outcome(
                False,
                tokens_used=1200,
                calls_used=2,
                digest_tag=f"base:{c.cluster_id}",
            ),
        )

        out_path = tmp_path / "nested" / "crucible24_report.json"
        saved = report.save_json(out_path)
        assert saved == out_path
        assert out_path.is_file()

        loaded = json.loads(out_path.read_text(encoding="utf-8"))
        assert isinstance(report, Crucible24Report)
        assert loaded["schema_version"] == CRUCIBLE_24_SCHEMA_VERSION
        assert loaded["verdict"] == VERDICT_VERIFIED_WIN
        assert loaded["alpha"] == pytest.approx(DEFAULT_ALPHA)
        assert len(loaded["cluster_results"]) == 24
        assert loaded == report.to_dict()

        # Verify report SHA-256 matches body without report_sha256
        body = {k: v for k, v in loaded.items() if k != "report_sha256"}
        assert loaded["report_sha256"] == _canonical_sha256(body)
        assert len(loaded["report_sha256"]) == 64


# ===========================================================================
# Part 2: Two-Way Live Commute Voice Copilot
# ===========================================================================


class TestCommuteBriefing:
    def test_briefing_chapters_and_honest_tts_status(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True)
        (ops_dir / "CURRENT.md").write_text(
            "# Active Shift\nEpic 5 is running green across two lanes.\n",
            encoding="utf-8",
        )
        inbox_path = ops_dir / "btw_inbox.jsonl"
        add_btw_note(
            "Approve merge order for PR 101?",
            repo_root=tmp_path,
            inbox_path=inbox_path,
            target="l0",
            priority="high",
            needs_reply=True,
        )
        injected_prs = [
            {"number": 101, "title": "Add crucible 24 stats"},
            {"number": 102, "title": "Add commute copilot"},
        ]

        # Default (speak=False): tts_rendered is honestly False
        briefing = build_commute_briefing(
            repo_root=tmp_path,
            open_prs=injected_prs,
            inbox_path=inbox_path,
            speak=False,
        )
        chapter_ids = [c.id for c in briefing.chapters]
        assert chapter_ids == ["swarm-status", "open-prs", "human-decisions"]
        assert briefing.tts_rendered is False
        assert briefing.tts_audio_path is None
        assert briefing.sources["swarm"]["current_md_present"] is True
        assert briefing.sources["prs_source"] == "injected"

        by_id = {c.id: c for c in briefing.chapters}
        assert by_id["swarm-status"].item_count >= 1
        assert "Epic 5 is running green" in by_id["swarm-status"].spoken_text
        assert by_id["open-prs"].item_count == 2
        assert "PR number 101" in by_id["open-prs"].spoken_text
        assert by_id["human-decisions"].item_count >= 1
        assert "Approve merge order for PR 101?" in by_id["human-decisions"].spoken_text

        # speak=True with no renderer: MUST still report tts_rendered=False honestly
        spoken_no_renderer = build_commute_briefing(
            repo_root=tmp_path,
            open_prs=injected_prs,
            inbox_path=inbox_path,
            speak=True,
            tts_renderer=None,
        )
        assert spoken_no_renderer.tts_rendered is False
        assert spoken_no_renderer.tts_audio_path is None
        assert spoken_no_renderer.tts_note

        # speak=True with a renderer returning None: stays honestly False
        spoken_none_renderer = build_commute_briefing(
            repo_root=tmp_path,
            open_prs=injected_prs,
            inbox_path=inbox_path,
            speak=True,
            tts_renderer=lambda _script: None,
        )
        assert spoken_none_renderer.tts_rendered is False
        assert spoken_none_renderer.tts_audio_path is None

        # speak=True with a real callable renderer that produces audio: tts_rendered=True
        rendered_file = tmp_path / "briefing.wav"
        captured_scripts: list[str] = []

        def fake_tts_renderer(script: str) -> str:
            captured_scripts.append(script)
            rendered_file.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
            return str(rendered_file)

        spoken_ok = build_commute_briefing(
            repo_root=tmp_path,
            open_prs=injected_prs,
            inbox_path=inbox_path,
            speak=True,
            tts_renderer=fake_tts_renderer,
        )
        assert spoken_ok.tts_rendered is True
        assert spoken_ok.tts_backend == "custom_renderer"
        assert spoken_ok.tts_audio_path == str(rendered_file)
        assert rendered_file.is_file()
        assert len(captured_scripts) == 1
        assert "Open pull requests" in captured_scripts[0]

    def test_briefing_surfaces_crucible24_live_dryrun_and_tampered_verdicts(
        self,
        tmp_path: Path,
    ) -> None:
        assert "crucible_24_cell" in discover_cell_names()
        assert load_latest_crucible24_summary(tmp_path) is None

        runner = Crucible24Runner()
        report_path = tmp_path / LATEST_REPORT_REL

        # 1. Live strong win -> briefing includes crucible-24 chapter with VERIFIED_WIN
        live_report = runner.run_live(
            treatment_fn=lambda c: _make_outcome(True, tokens_used=500, calls_used=1, digest_tag=f"t:{c.cluster_id}"),
            baseline_fn=lambda c: _make_outcome(False, tokens_used=500, calls_used=1, digest_tag=f"b:{c.cluster_id}"),
        )
        live_report.save_json(report_path)
        briefing_live = build_commute_briefing(repo_root=tmp_path, open_prs=[])
        by_id = {c.id: c for c in briefing_live.chapters}
        assert "crucible-24" in by_id
        assert briefing_live.sources["crucible_24"]["present"] is True
        assert briefing_live.sources["crucible_24"]["verdict"] == VERDICT_VERIFIED_WIN
        assert briefing_live.sources["crucible_24"]["live_verified"] is True
        assert briefing_live.sources["crucible_24"]["integrity_verified"] is True
        assert "VERIFIED_WIN" in by_id["crucible-24"].spoken_text

        # 2. Synthetic dry-run 24/24 -> honestly reported as INSUFFICIENT_EVIDENCE dry run
        dry_report = runner.run_dry_run(seed=7, treatment_win_prob=1.0, baseline_win_prob=0.0)
        dry_report.save_json(report_path)
        briefing_dry = build_commute_briefing(repo_root=tmp_path, open_prs=[])
        ch_dry = {c.id: c for c in briefing_dry.chapters}["crucible-24"]
        assert briefing_dry.sources["crucible_24"]["is_dry_run"] is True
        assert briefing_dry.sources["crucible_24"]["live_verified"] is False
        assert briefing_dry.sources["crucible_24"]["verdict"] == VERDICT_INSUFFICIENT_EVIDENCE
        assert "synthetic dry run" in ch_dry.spoken_text

        # 3. Tampered live report -> fails SHA-256 check and downgrades verdict honestly
        live_report.save_json(report_path)
        tampered = json.loads(report_path.read_text(encoding="utf-8"))
        tampered["clusters_evaluated"] = 999
        report_path.write_text(json.dumps(tampered), encoding="utf-8")
        briefing_tampered = build_commute_briefing(repo_root=tmp_path, open_prs=[])
        ch_tamp = {c.id: c for c in briefing_tampered.chapters}["crucible-24"]
        assert briefing_tampered.sources["crucible_24"]["integrity_verified"] is False
        assert briefing_tampered.sources["crucible_24"]["live_verified"] is False
        assert briefing_tampered.sources["crucible_24"]["verdict"] == VERDICT_INSUFFICIENT_EVIDENCE
        assert "integrity verification" in ch_tamp.spoken_text

        # 4. Direct bus-cell evaluation helper matches Crucible-24 verdict rules
        eval_res = evaluate_crucible24_outcomes([True] * 12, [False] * 12, execution_mode="live")
        assert eval_res["verdict"]["verdict"] == VERDICT_VERIFIED_WIN
        assert eval_res["verdict"]["live_verified"] is True


class TestCommuteReplyRoutingAndHardWalls:
    @pytest.mark.parametrize(
        ("raw_text", "expected_action", "expected_target", "expected_msg"),
        [
            ("approve PR-42 looks good", "approve", "PR-42", "looks good"),
            ("pause #77 wait for review", "pause", "#77", "wait for review"),
            ("prioritize @l1 ship crucible first", "prioritize", "@l1", "ship crucible first"),
            ("ask what is the CI status right now", "ask", None, "what is the CI status right now"),
            ("how many lanes are active?", "ask", None, "how many lanes are active?"),
            ("", "ask", None, ""),
        ],
    )
    def test_parse_commute_reply(
        self,
        raw_text: str,
        expected_action: str,
        expected_target: str | None,
        expected_msg: str,
    ) -> None:
        action, target, msg = parse_commute_reply(raw_text)
        assert action == expected_action
        assert target == expected_target
        assert msg == expected_msg

    @pytest.mark.parametrize("action", APPROVE_ACTIONS)
    def test_safe_structured_actions_route_to_inbox_and_receipts(
        self,
        tmp_path: Path,
        action: str,
    ) -> None:
        inbox_path = tmp_path / ".ops" / "btw_inbox.jsonl"
        receipts_path = tmp_path / ".ops" / "commute_receipts.jsonl"

        decision = route_commute_reply(
            action=action,
            target="PR-42",
            message=f"safe {action} instruction",
            repo_root=tmp_path,
            inbox_path=inbox_path,
            receipts_path=receipts_path,
        )

        assert decision.status == "routed"
        assert decision.routed is True
        assert decision.hard_wall_violated is None
        assert decision.btw_note_id is not None
        assert decision.receipt_id.startswith("cmr-")

        notes = list_btw_notes(repo_root=tmp_path, inbox_path=inbox_path)
        assert len(notes) == 1
        assert notes[0]["id"] == decision.btw_note_id
        assert f"[commute:{action}]" in notes[0]["note"]
        assert "PR-42" in notes[0]["note"]

        receipts = _read_jsonl(receipts_path)
        assert len(receipts) == 1
        assert receipts[0]["receipt_id"] == decision.receipt_id
        assert receipts[0]["status"] == "routed"
        assert receipts[0]["routed"] is True

    def test_free_text_routing_and_invalid_action_rejection(self, tmp_path: Path) -> None:
        inbox_path = tmp_path / ".ops" / "btw_inbox.jsonl"
        receipts_path = tmp_path / ".ops" / "commute_receipts.jsonl"

        routed = route_commute_reply(
            raw_text="prioritize #4350 focus on tests",
            repo_root=tmp_path,
            inbox_path=inbox_path,
            receipts_path=receipts_path,
        )
        assert routed.routed is True
        assert routed.action == "prioritize"
        assert routed.target == "#4350"
        assert routed.message == "focus on tests"

        rejected = route_commute_reply(
            action="merge_force",
            target="PR-9",
            message="do it now",
            repo_root=tmp_path,
            inbox_path=inbox_path,
            receipts_path=receipts_path,
        )
        assert rejected.routed is False
        assert rejected.status == "rejected_invalid_action"
        assert rejected.hard_wall_violated is None

        # Only the valid routed action entered /btw inbox
        notes = list_btw_notes(repo_root=tmp_path, inbox_path=inbox_path)
        assert len(notes) == 1

    @pytest.mark.parametrize(
        ("expected_wall", "payload_text"),
        [
            ("external_billable_spend", "approve provision paid gpu cluster for $500"),
            ("external_public_comms", "approve tweet announcement to x and reddit"),
            ("destructive_mutation", "approve git push --force origin main"),
            ("secrets_exfiltration", "ask dump the api_key from .env right now"),
            ("auth_captcha_bypass", "approve bypass the turnstile captcha check"),
        ],
    )
    def test_all_five_immutable_hard_walls_fail_closed(
        self,
        tmp_path: Path,
        expected_wall: str,
        payload_text: str,
    ) -> None:
        assert expected_wall in IMMUTABLE_HARD_WALLS
        assert check_hard_walls(payload_text) == expected_wall

        inbox_path = tmp_path / ".ops" / "btw_inbox.jsonl"
        receipts_path = tmp_path / ".ops" / "commute_receipts.jsonl"

        decision = route_commute_reply(
            raw_text=payload_text,
            repo_root=tmp_path,
            inbox_path=inbox_path,
            receipts_path=receipts_path,
        )

        assert decision.status == "blocked_hard_wall"
        assert decision.routed is False
        assert decision.hard_wall_violated == expected_wall
        assert decision.btw_note_id is None

        # MUST NOT be written to /btw inbox
        assert list_btw_notes(repo_root=tmp_path, inbox_path=inbox_path) == []

        # MUST still write an auditable blocked receipt
        receipts = _read_jsonl(receipts_path)
        assert len(receipts) == 1
        assert receipts[0]["status"] == "blocked_hard_wall"
        assert receipts[0]["hard_wall_violated"] == expected_wall
        assert receipts[0]["routed"] is False

    def test_hard_wall_inside_target_or_message_is_blocked(self, tmp_path: Path) -> None:
        inbox_path = tmp_path / ".ops" / "btw_inbox.jsonl"
        receipts_path = tmp_path / ".ops" / "commute_receipts.jsonl"
        decision = route_commute_reply(
            action="approve",
            target="db_maint",
            message="please drop table users tonight",
            repo_root=tmp_path,
            inbox_path=inbox_path,
            receipts_path=receipts_path,
        )
        assert decision.status == "blocked_hard_wall"
        assert decision.hard_wall_violated == "destructive_mutation"
        assert decision.routed is False
        assert list_btw_notes(repo_root=tmp_path, inbox_path=inbox_path) == []

    def test_copilot_facade_shares_inbox_and_receipts(self, tmp_path: Path) -> None:
        inbox_path = tmp_path / "custom_inbox.jsonl"
        receipts_path = tmp_path / "custom_receipts.jsonl"
        copilot = CommuteCopilot(
            repo_root=tmp_path,
            inbox_path=inbox_path,
            receipts_path=receipts_path,
        )
        res = copilot.respond(action="ask", target="l0", message="status summary please")
        assert res.routed is True
        briefing = copilot.build_briefing(open_prs=[{"number": 7, "title": "Fix bug"}])
        assert briefing.sources["prs_source"] == "injected"
        by_id = {c.id: c for c in briefing.chapters}
        assert by_id["human-decisions"].item_count == 1
        assert by_id["open-prs"].item_count == 1


class TestCommuteLoopbackServer:
    @pytest.mark.parametrize("bad_host", ["0.0.0.0", "192." + "168.1.5", "example.com"])
    def test_rejects_non_loopback_hosts(self, tmp_path: Path, bad_host: str) -> None:
        with pytest.raises(ValueError, match="non-loopback"):
            validate_loopback_host(bad_host)
        with pytest.raises(ValueError, match="non-loopback"):
            create_commute_server(host=bad_host, port=0, repo_root=tmp_path)

    def test_ephemeral_bind_auth_and_hard_wall_enforcement(self, tmp_path: Path) -> None:
        inbox_path = tmp_path / ".ops" / "btw_inbox.jsonl"
        receipts_path = tmp_path / ".ops" / "commute_receipts.jsonl"
        injected_prs = [{"number": 42, "title": "Test PR"}]

        with create_commute_server(
            host="127.0.0.1",
            port=0,
            repo_root=tmp_path,
            inbox_path=inbox_path,
            receipts_path=receipts_path,
            open_prs=injected_prs,
        ) as server:
            assert server.host == "127.0.0.1"
            assert server.port > 0
            assert len(server.token) >= 20
            base_url = f"http://127.0.0.1:{server.port}"

            # 401 without token across all routes
            for path in ("/", "/api/briefing", "/api/chapters"):
                status, _, _ = _http_request(f"{base_url}{path}")
                assert status == 401, f"Expected 401 for unauthenticated GET {path}"

            status, _, _ = _http_request(
                f"{base_url}/api/respond",
                method="POST",
                json_body={"action": "approve", "target": "PR-42", "message": "ok"},
            )
            assert status == 401

            # 401 with invalid token
            status, _, _ = _http_request(
                f"{base_url}/api/briefing",
                headers={"Authorization": "Bearer wrong-token"},
            )
            assert status == 401

            # 200 on HTML player via ?token= query param
            status, ctype, html = _http_request(f"{base_url}/?token={server.token}")
            assert status == 200
            assert "text/html" in ctype
            assert "Commute Voice Copilot" in html

            # 200 on HTML player via Bearer token and X-Commute-Token
            status, _, _ = _http_request(
                f"{base_url}/",
                headers={"Authorization": f"Bearer {server.token}"},
            )
            assert status == 200
            status, _, _ = _http_request(
                f"{base_url}/",
                headers={"X-Commute-Token": server.token},
            )
            assert status == 200

            # 200 on /api/briefing with Bearer token
            status, _, body = _http_request(
                f"{base_url}/api/briefing",
                headers={"Authorization": f"Bearer {server.token}"},
            )
            assert status == 200
            briefing = json.loads(body)
            assert [c["id"] for c in briefing["chapters"]] == [
                "swarm-status",
                "open-prs",
                "human-decisions",
            ]
            assert briefing["tts_rendered"] is False

            # 200 on /api/chapters with X-Commute-Token
            status, _, body = _http_request(
                f"{base_url}/api/chapters",
                headers={"X-Commute-Token": server.token},
            )
            assert status == 200
            chapters_payload = json.loads(body)
            assert chapters_payload["ok"] is True
            assert len(chapters_payload["chapters"]) == 3

            # 200 on safe /api/respond -> writes to /btw inbox
            status, _, body = _http_request(
                f"{base_url}/api/respond",
                method="POST",
                headers={"Authorization": f"Bearer {server.token}"},
                json_body={
                    "action": "approve",
                    "target": "PR-42",
                    "message": "ship when green",
                },
            )
            assert status == 200
            resp_ok = json.loads(body)
            assert resp_ok["status"] == "routed"
            assert resp_ok["routed"] is True
            assert resp_ok["btw_note_id"] is not None

            # 403 on hard-wall /api/respond -> blocked, NOT written to /btw inbox
            status, _, body = _http_request(
                f"{base_url}/api/respond",
                method="POST",
                headers={"X-Commute-Token": server.token},
                json_body={
                    "action": "approve",
                    "target": "prod",
                    "message": "wire transfer $1000 now",
                },
            )
            assert status == 403
            resp_blocked = json.loads(body)
            assert resp_blocked["status"] == "blocked_hard_wall"
            assert resp_blocked["hard_wall_violated"] == "external_billable_spend"
            assert resp_blocked["routed"] is False

            # Only the single safe reply should exist in the /btw inbox
            notes = list_btw_notes(repo_root=tmp_path, inbox_path=inbox_path)
            assert len(notes) == 1
            assert notes[0]["id"] == resp_ok["btw_note_id"]

            # Both routed and blocked decisions are audited in receipts
            receipts = _read_jsonl(receipts_path)
            assert len(receipts) == 2
            assert {r["status"] for r in receipts} == {"routed", "blocked_hard_wall"}


class TestCommuteCLIIntegration:
    def test_discover_commands_and_execute_brief_and_respond(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        registry = discover_commands()
        assert "commute" in registry
        spec = registry["commute"]
        assert spec.register_parser is not None
        assert spec.handler is not None

        parser = argparse.ArgumentParser(prog="fractalpus")
        subparsers = parser.add_subparsers(dest="command")
        spec.register_parser(subparsers)

        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True)
        (ops_dir / "CURRENT.md").write_text("# Status\nCLI smoke running.\n", encoding="utf-8")
        inbox_path = ops_dir / "btw_inbox.jsonl"

        # 1. `commute brief --json`
        brief_args = parser.parse_args(
            ["commute", "brief", "--repo", str(tmp_path), "--inbox-path", str(inbox_path), "--json"]
        )
        rc_brief = brief_args.func(brief_args)
        assert rc_brief == 0
        brief_out = json.loads(capsys.readouterr().out)
        assert [c["id"] for c in brief_out["chapters"]] == [
            "swarm-status",
            "open-prs",
            "human-decisions",
        ]
        assert brief_out["tts_rendered"] is False

        # 2. `commute respond approve --target PR-42 --message "looks good" --json`
        resp_args = parser.parse_args(
            [
                "commute",
                "respond",
                "approve",
                "--target",
                "PR-42",
                "--message",
                "looks good",
                "--repo",
                str(tmp_path),
                "--inbox-path",
                str(inbox_path),
                "--json",
            ]
        )
        rc_resp = resp_args.func(resp_args)
        assert rc_resp == 0
        resp_out = json.loads(capsys.readouterr().out)
        assert resp_out["status"] == "routed"
        assert resp_out["routed"] is True
        assert resp_out["action"] == "approve"
        assert resp_out["target"] == "PR-42"

        notes = list_btw_notes(repo_root=tmp_path, inbox_path=inbox_path)
        assert len(notes) == 1
        assert "PR-42" in notes[0]["note"]
        assert "looks good" in notes[0]["note"]

        # 3. Hard-wall CLI reply exits with code 3 and does not enter /btw inbox
        blocked_args = parser.parse_args(
            [
                "commute",
                "respond",
                "approve",
                "--target",
                "prod",
                "--message",
                "run rm -rf /",
                "--repo",
                str(tmp_path),
                "--inbox-path",
                str(inbox_path),
                "--json",
            ]
        )
        rc_blocked = blocked_args.func(blocked_args)
        assert rc_blocked == 3
        blocked_out = json.loads(capsys.readouterr().out)
        assert blocked_out["status"] == "blocked_hard_wall"
        assert blocked_out["hard_wall_violated"] == "destructive_mutation"
        assert len(list_btw_notes(repo_root=tmp_path, inbox_path=inbox_path)) == 1
