"""End-to-end tests for Rev-51 Lane 2: Reopen Triggers, Capability Radar & P3 Harness."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
import sys

import pytest

from fractalpus.epistemic import capability_radar as radar_mod
from fractalpus.epistemic import p3_trial_harness as p3_mod
from fractalpus.epistemic import reopen_triggers as reopen_mod
from fractalpus.epistemic.capability_radar import (
    ActiveLaneContext,
    CapabilityBroadcastCard,
    CapabilityRadar,
    ConsequenceLedger,
    RadarPing,
)
from fractalpus.epistemic.p3_trial_harness import (
    ARMS,
    P3TrialHarness,
    TrialOpportunity,
)
from fractalpus.epistemic.reopen_triggers import (
    CapabilityEvidence,
    CrossLanguageDefect,
    ReopenCondition,
    ReopenTrigger,
    ReopenTriggerRegistry,
    extract_reopen_trigger_from_decision,
    glob_patterns_overlap,
    run_probe_command,
    shared_abstraction_families,
)


def test_unified_epistemic_package_exports() -> None:
    import fractalpus.epistemic as epistemic_pkg

    assert epistemic_pkg.reopen_triggers is reopen_mod
    assert epistemic_pkg.capability_radar is radar_mod
    assert epistemic_pkg.p3_trial_harness is p3_mod
    assert epistemic_pkg.ReopenTriggerRegistry is ReopenTriggerRegistry
    assert epistemic_pkg.CapabilityRadar is CapabilityRadar
    assert epistemic_pkg.P3TrialHarness is P3TrialHarness


def test_null_work_falsification_probes_all_three_modules(tmp_path: Path) -> None:
    for mod in (reopen_mod, radar_mod, p3_mod):
        report = mod.run_null_work_falsification_probe(tmp_path / mod.__name__.split(".")[-1])
        assert report["passed"] is True, report
        assert report["effective_count"] == 0, report
        assert len(report["cases"]) >= 5
        assert all(case["ok"] for case in report["cases"]), report


def test_adversarial_null_work_rejected_across_all_surfaces(tmp_path: Path) -> None:
    # 1. ReopenTriggerRegistry rejects preserve_invariants mismatch and dry-run probe execution.
    reg = ReopenTriggerRegistry(tmp_path / "adv_triggers.jsonl")
    marker = tmp_path / "must_not_exist.txt"
    trig = ReopenTrigger(
        decision_id="adv-dec-1",
        abandoned_option="fast-native-gate",
        reopen_conditions=(
            ReopenCondition(
                dimension="latency",
                operator="<",
                threshold=10.0,
                unit="ms",
                metric_key="latency_ms",
                preserve_invariants=("semantic_coverage",),
            ),
        ),
        affected_globs=("fractalpus/quality/*.py",),
        runnable_probe_cmd=(
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')",
        ),
        expiry_utc="2027-01-31T00:00:00Z",
        abstraction_tags=("quality_gates",),
        language="python",
        origin_lane="octopus-3",
        created_utc="2026-12-25T00:00:00Z",
    )
    reg.register(trig)

    missing_inv_ev = CapabilityEvidence(
        evidence_id="ev-no-inv",
        metrics={"latency_ms": 0.1},
        affected_globs=("fractalpus/quality/runner.py",),
        abstraction_tags=("quality_gates",),
        preserved_invariants=(),
        language="python",
        published_utc="2026-12-25T01:00:00Z",
    )
    no_inv_res = reg.evaluate_evidence(
        missing_inv_ev,
        now_utc=missing_inv_ev.published_utc,
        execute_probe=True,
        decision_changed=True,
        independent_outcome_verified=True,
        net_benefit=50.0,
    )
    assert len(no_inv_res) == 1
    assert no_inv_res[0].matched is False
    assert no_inv_res[0].effective is False
    assert "missing_invariant:semantic_coverage" in no_inv_res[0].reason
    assert not marker.exists()

    good_ev = CapabilityEvidence(
        evidence_id="ev-with-inv",
        metrics={"latency_ms": 0.087},
        affected_globs=("fractalpus/quality/runner.py",),
        abstraction_tags=("quality_gates",),
        preserved_invariants=("semantic_coverage",),
        language="python",
        published_utc="2026-12-25T01:05:00Z",
    )
    dry_res = reg.evaluate_evidence(
        good_ev,
        now_utc=good_ev.published_utc,
        execute_probe=True,
        dry_run=True,
        decision_changed=True,
        independent_outcome_verified=True,
        net_benefit=50.0,
    )
    assert dry_res[0].matched is True
    assert dry_res[0].effective is False
    assert dry_res[0].null_work_rejected_reason == "dry_run_only"
    assert dry_res[0].probe_result is not None and dry_res[0].probe_result.executed is False
    assert not marker.exists()
    assert reg.get("adv-dec-1").status == "open"  # type: ignore[union-attr]

    # 2. RadarPing rejects multiline strings fail-closed.
    with pytest.raises(ValueError, match="single-line"):
        RadarPing(
            ping_id="p-bad",
            lane_id="lane-a",
            capability_id="cap-a",
            one_line_ping="line1\nline2",
            runnable_command="echo ok",
            matched_reasons=("domain:quality",),
            matched_trigger_ids=(),
            emitted_utc="2026-12-25T00:00:00Z",
            expiry_utc="2026-12-25T01:00:00Z",
        )


def test_extract_reopen_trigger_from_rationales() -> None:
    t_lat = extract_reopen_trigger_from_decision(
        "dec-tournament",
        "skipped 5-way tournament because 5 tests took 47m",
        affected_globs=("fractalpus/arena/*.py",),
        runnable_probe_cmd=("python", "-c", "print('ok')"),
        now_utc="2026-12-25T00:00:00Z",
    )
    assert t_lat is not None
    assert t_lat.abandoned_option == "5-way tournament"
    assert t_lat.reopen_conditions[0].dimension == "latency"
    assert t_lat.reopen_conditions[0].operator == "<"
    assert t_lat.reopen_conditions[0].threshold == pytest.approx(47 * 60_000.0)

    t_native = extract_reopen_trigger_from_decision(
        "dec-gate",
        "chose Python because native gate didn't exist",
        chosen_option="python_quality_reflex",
        abandoned_option="native_blood_gate",
        affected_globs=("fractalpus/quality/*.py",),
        now_utc="2026-12-25T00:00:00Z",
    )
    assert t_native is not None
    assert t_native.reopen_conditions[0].dimension == "evidence"
    assert t_native.reopen_conditions[0].operator == "supersedes"
    assert t_native.reopen_conditions[0].threshold == "python_quality_reflex"
    assert "quality_gates" in t_native.abstraction_tags


def test_replay_blind_spot_1_blood_3b_vs_octopus_3(tmp_path: Path) -> None:
    reg = ReopenTriggerRegistry(tmp_path / "triggers.jsonl")
    radar = CapabilityRadar(
        tmp_path / "radar.jsonl",
        tmp_path / "consequences.jsonl",
    )

    pub = "2026-12-25T20:00:00Z"
    reg.register(
        ReopenTrigger(
            decision_id="oct3-quality-reflex",
            abandoned_option="native-5-gate-binary",
            chosen_option="python-quality-reflexes",
            rationale="chose Python reflexes because native <10ms gate didn't exist",
            reopen_conditions=(
                ReopenCondition(
                    dimension="latency",
                    operator="<",
                    threshold=10.0,
                    unit="ms",
                    metric_key="latency_ms",
                    preserve_invariants=("semantic_coverage",),
                ),
            ),
            affected_globs=("fractalpus/quality/*.py",),
            runnable_probe_cmd=("blood-gate", "--check-5"),
            expiry_utc="2027-01-25T00:00:00Z",
            abstraction_tags=("quality_gates",),
            language="python",
            origin_lane="octopus-3",
            created_utc="2026-12-25T19:00:00Z",
        )
    )

    card = CapabilityBroadcastCard(
        capability_id="blood-3b-five-gate",
        measured_latency_ms=0.087,
        entry_command="blood-gate --check-5",
        affected_domains=("quality_gates",),
        supersedes=("python-quality-reflexes",),
        published_utc=pub,
        pr_number=2464,
        commit_sha="5a89dd2abcdef",
        affected_globs=("fractalpus/quality/*.py",),
        abstraction_tags=("quality_gates",),
        preserved_invariants=("semantic_coverage",),
    )
    rendered = card.format_5_line_card()
    rendered_lines = rendered.splitlines()
    assert tuple(line.split(" ", 1)[0] for line in rendered_lines) == (
        "CAPABILITY:",
        "LATENCY:",
        "SUPERSEDES:",
        "COMMAND:",
        "SCOPE:",
    )
    assert "0.087ms" in rendered
    radar.publish(card)

    oct3_lane = ActiveLaneContext(
        lane_id="octopus-3",
        open_files=("fractalpus/quality/reflexes.py",),
        open_domains=("quality_gates",),
        abstraction_tags=("quality_reflex",),
        open_decision_ids=("oct3-quality-reflex",),
        active_implementations=("python-quality-reflexes",),
    )
    pings, elapsed_ms = radar.match_lane(oct3_lane, reopen_registry=reg, now_utc="2026-12-25T20:00:25Z")
    assert elapsed_ms < 5.0
    assert len(pings) == 1
    assert pings[0].capability_id == "blood-3b-five-gate"
    assert "trigger:oct3-quality-reflex" in pings[0].matched_reasons
    assert "\n" not in pings[0].one_line_ping
    assert "\r" not in pings[0].one_line_ping

    chain = radar.record_consequence(
        capability_id="blood-3b-five-gate",
        lane_id="octopus-3",
        published_utc=pub,
        installed_utc="2026-12-25T20:00:15Z",
        eligible_exposure_utc="2026-12-25T20:00:25Z",
        decision_changed_utc="2026-12-25T20:01:40Z",
        independent_outcome_utc="2026-12-25T20:02:10Z",
        decision_changed=True,
        independent_outcome_verified=True,
        net_benefit=42.0,
    )
    assert chain.publish_to_install_s == pytest.approx(15.0)
    assert chain.publish_to_exposure_s == pytest.approx(25.0)
    assert chain.publish_to_decision_s == pytest.approx(100.0)
    assert chain.within_3min_sla is True
    assert chain.effective is True
    assert chain.eligible_miss is False

    docs_lane = ActiveLaneContext(
        lane_id="docs-only",
        open_files=("docs/architecture.md",),
        open_domains=("documentation",),
        abstraction_tags=("docs",),
    )
    docs_pings, docs_ms = radar.match_lane(docs_lane, reopen_registry=reg, now_utc="2026-12-25T20:00:25Z")
    assert docs_ms < 5.0
    assert docs_pings == []


def test_replay_blind_spot_2_blood_2d_mcp_vs_four_python_lanes(tmp_path: Path) -> None:
    radar = CapabilityRadar(tmp_path / "radar.jsonl", tmp_path / "consequences.jsonl")
    pub = "2026-12-25T21:00:00Z"
    radar.publish(
        CapabilityBroadcastCard(
            capability_id="blood-2d-native-mcp",
            measured_latency_ms=0.52,
            entry_command="blood-mcp --consent-fence",
            affected_domains=("mcp",),
            supersedes=("python_mcp_server",),
            published_utc=pub,
            affected_globs=("fractalpus/mcp_server/*.py",),
            abstraction_tags=("mcp_transport", "consent_fence"),
            extra_metrics={"speedup_factor": 19.3},
        )
    )

    for lane_id in ("octopus-1", "octopus-2", "octopus-3", "octopus-5"):
        lane = ActiveLaneContext(
            lane_id=lane_id,
            open_files=(f"fractalpus/mcp_server/{lane_id}.py",),
            open_domains=("mcp",),
            abstraction_tags=("mcp_transport",),
            active_implementations=("python_mcp_server",),
        )
        pings, elapsed_ms = radar.match_lane(lane, now_utc="2026-12-25T21:00:20Z")
        assert elapsed_ms < 5.0
        assert len(pings) == 1

    # 3 pivot inside 3-minute SLA, 1 ignores -> eligible_miss explicitly recorded.
    for lane_id, dec_s in (("octopus-1", 60), ("octopus-2", 95), ("octopus-3", 150)):
        rec = radar.record_consequence(
            capability_id="blood-2d-native-mcp",
            lane_id=lane_id,
            published_utc=pub,
            installed_utc="2026-12-25T21:00:10Z",
            eligible_exposure_utc="2026-12-25T21:00:20Z",
            decision_changed_utc=f"2026-12-25T21:{dec_s // 60:02d}:{dec_s % 60:02d}Z",
            independent_outcome_utc="2026-12-25T21:04:00Z",
            decision_changed=True,
            independent_outcome_verified=True,
            net_benefit=19.3,
        )
        assert rec.effective is True
        assert rec.within_3min_sla is True

    ignored = radar.record_consequence(
        capability_id="blood-2d-native-mcp",
        lane_id="octopus-5",
        published_utc=pub,
        installed_utc="2026-12-25T21:00:10Z",
        eligible_exposure_utc="2026-12-25T21:00:20Z",
        decision_changed=False,
        independent_outcome_verified=False,
        net_benefit=0.0,
    )
    assert ignored.effective is False
    assert ignored.eligible_miss is True
    assert ignored.miss_reason == "unacted_ping"

    summary = ConsequenceLedger(tmp_path / "consequences.jsonl").summary()
    assert summary["effective_count"] == 3
    assert summary["eligible_miss_count"] == 1
    assert summary["miss_reasons"] == {"unacted_ping": 1}


def test_replay_blind_spot_3_cross_language_lease_challenge_executes(tmp_path: Path) -> None:
    store = tmp_path / "xlang_triggers.jsonl"
    reg = ReopenTriggerRegistry(store)
    probe_cmd = ("lease-ownership", "59")
    reg.register(
        ReopenTrigger(
            decision_id="issue-2457-blood-lease",
            abandoned_option="os-pid-lease-check",
            chosen_option="timestamp-lease-expiry",
            reopen_conditions=(
                ReopenCondition(
                    dimension="reliability",
                    operator="==",
                    threshold=True,
                    metric_key="stale_lease_prevented",
                ),
            ),
            affected_globs=("blood/src/lease*.blood",),
            runnable_probe_cmd=probe_cmd,
            expiry_utc="2027-02-01T00:00:00Z",
            abstraction_tags=("os_lease",),
            language="blood",
            origin_lane="blood-lease-lane",
            created_utc="2026-12-25T10:00:00Z",
        )
    )

    defect = CrossLanguageDefect(
        defect_id="#2450",
        language="python",
        abstraction_tags=("stale_lease",),
        summary="stale PID lease allowed double ownership after process crash",
        repro_command=("lease-ownership", "61"),
        source_globs=("fractalpus/bus/lease.py",),
        discovered_utc="2026-12-25T22:00:00Z",
    )
    assert shared_abstraction_families(("stale_lease",), ("os_lease",)) == ("lease_ownership",)

    challenges = reg.generate_cross_language_challenges(defect, now_utc="2026-12-25T22:01:00Z")
    assert len(challenges) == 1
    chal = challenges[0]
    assert chal.source_language == "python"
    assert chal.target_language == "blood"
    assert chal.target_decision_id == "issue-2457-blood-lease"
    assert "lease_ownership" in chal.shared_abstractions

    probe = run_probe_command(chal.executable_challenge_cmd, dry_run=False, timeout_s=15.0)
    assert probe.executed is True
    assert probe.dry_run is False
    assert probe.exit_code == 0
    assert probe.stdout.strip() == "validated"
    stale = run_probe_command(defect.repro_command)
    assert stale.executed and stale.exit_code == 1
    assert stale.stdout.strip() == "lease_expired"
    assert probe.elapsed_ms >= 0.0

    # Reload across a fresh registry instance to verify JSONL persistence.
    reloaded = ReopenTriggerRegistry(store)
    assert len(reloaded.list_challenges()) == 1
    assert reloaded.list_challenges()[0].challenge_id == chal.challenge_id


def test_replay_blind_spot_4_blood_2b_vs_speciation_glob_overlap(tmp_path: Path) -> None:
    assert glob_patterns_overlap("docs/**", "docs/archive/**") is True
    assert glob_patterns_overlap("docs/**", "src/**") is False
    assert glob_patterns_overlap("fractalpus/**/*.py", "fractalpus/epistemic/reopen_triggers.py") is True
    assert glob_patterns_overlap("fractalpus/**/*.py", "fractalpus/**/*.rs") is False

    reg = ReopenTriggerRegistry(tmp_path / "triggers.jsonl")
    radar = CapabilityRadar(tmp_path / "radar.jsonl", tmp_path / "consequences.jsonl")
    reg.register(
        ReopenTrigger(
            decision_id="speciation-overlap-guard",
            abandoned_option="formal-disjointness-prover",
            chosen_option="pairwise-regex-check",
            reopen_conditions=(
                ReopenCondition(
                    dimension="coverage",
                    operator=">=",
                    threshold=1.0,
                    metric_key="glob_overlap_recall",
                ),
            ),
            affected_globs=("docs/**", "docs/archive/**"),
            runnable_probe_cmd="blood-verify disjoint 'docs/**' 'docs/archive/**'",
            expiry_utc="2027-01-31T00:00:00Z",
            abstraction_tags=("glob_disjointness",),
            language="python",
            origin_lane="speciation_engine",
            created_utc="2026-12-25T18:00:00Z",
        )
    )
    radar.publish(
        CapabilityBroadcastCard(
            capability_id="blood-2b-pkg-verify",
            measured_latency_ms=0.41,
            entry_command="blood-verify disjoint",
            affected_domains=("speciation",),
            supersedes=("pairwise-regex-check",),
            published_utc="2026-12-25T22:10:00Z",
            affected_globs=("docs/**",),
            abstraction_tags=("disjointness_prover",),
            extra_metrics={"glob_overlap_recall": 1.0, "speedup_factor": 566.0},
        )
    )

    lane = ActiveLaneContext(
        lane_id="speciation_engine",
        open_files=("docs/archive/old_spec.md",),
        open_domains=("speciation",),
        abstraction_tags=("path_overlap",),
        open_decision_ids=("speciation-overlap-guard",),
    )
    pings, elapsed_ms = radar.match_lane(lane, reopen_registry=reg, now_utc="2026-12-25T22:10:10Z")
    assert elapsed_ms < 5.0
    assert len(pings) == 1
    assert pings[0].capability_id == "blood-2b-pkg-verify"
    assert "trigger:speciation-overlap-guard" in pings[0].matched_reasons


def test_sub_5ms_benchmark_with_50_cards_and_persistence(tmp_path: Path) -> None:
    total_cards = 50
    radar_path = tmp_path / "bench_radar.jsonl"
    radar = CapabilityRadar(radar_path, tmp_path / "bench_consequences.jsonl")
    for i in range(total_cards):
        radar.publish(
            CapabilityBroadcastCard(
                capability_id=f"cap-{i:02d}",
                measured_latency_ms=0.1 + i * 0.05,
                entry_command=f"tool-{i:02d} --run",
                affected_domains=(f"domain_{i % 10}",),
                supersedes=(f"legacy_{i:02d}",),
                published_utc="2026-12-25T15:00:00Z",
                affected_globs=(f"pkg_{i % 10}/**/*.py",),
                abstraction_tags=(f"tag_{i % 8}",),
            )
        )

    # Fresh reload from disk verifies cross-shift JSONL persistence and warms index.
    reloaded = CapabilityRadar(radar_path, tmp_path / "bench_consequences.jsonl")
    assert len(reloaded.list_cards()) == total_cards
    assert reloaded.get("cap-00") is not None
    assert reloaded.get(f"cap-{total_cards - 1:02d}") is not None

    active = ActiveLaneContext(
        lane_id="active-lane",
        open_files=("pkg_3/sub/mod.py",),
        open_domains=("domain_3",),
        abstraction_tags=("tag_3",),
        active_implementations=("legacy_03",),
    )
    unrelated = ActiveLaneContext(
        lane_id="completely-unrelated",
        open_files=("notes/readme.txt",),
        open_domains=("unrelated_domain",),
        abstraction_tags=("unrelated_tag",),
    )

    active_pings, active_ms = reloaded.match_lane(active, now_utc="2026-12-25T15:01:00Z")
    unrelated_pings, unrelated_ms = reloaded.match_lane(unrelated, now_utc="2026-12-25T15:01:00Z")

    assert len(active_pings) >= 1
    assert any(p.capability_id == "cap-03" for p in active_pings)
    assert unrelated_pings == []
    assert active_ms < 5.0
    assert unrelated_ms < 5.0


def test_trigger_expiry_retire_and_jsonl_reload(tmp_path: Path) -> None:
    store = tmp_path / "lifecycle.jsonl"
    reg = ReopenTriggerRegistry(store)
    for idx, exp in enumerate(("2026-12-20T00:00:00Z", "2027-01-10T00:00:00Z", "2027-01-15T00:00:00Z")):
        reg.register(
            ReopenTrigger(
                decision_id=f"life-{idx}",
                abandoned_option=f"opt-{idx}",
                reopen_conditions=(ReopenCondition("cost", "<", 5.0, unit="usd", metric_key="cost_usd"),),
                affected_globs=("src/*.py",),
                runnable_probe_cmd="echo check",
                expiry_utc=exp,
                created_utc="2026-12-01T00:00:00Z",
            )
        )

    expired = reg.expire_stale(now_utc="2026-12-25T00:00:00Z")
    assert [t.decision_id for t in expired] == ["life-0"]
    reg.retire("life-2", "superseded_by_architecture", now_utc="2026-12-25T00:00:00Z")

    reloaded = ReopenTriggerRegistry(store)
    assert reloaded.get("life-0").status == "expired"  # type: ignore[union-attr]
    assert reloaded.get("life-1").status == "open"  # type: ignore[union-attr]
    assert reloaded.get("life-2").status == "retired"  # type: ignore[union-attr]
    assert [t.decision_id for t in reloaded.list_open(now_utc="2026-12-25T00:00:00Z")] == ["life-1"]

    # Expired trigger must never fire even if evaluated directly before expire_stale.
    store2 = tmp_path / "direct_expiry.jsonl"
    reg2 = ReopenTriggerRegistry(store2)
    reg2.register(
        ReopenTrigger(
            decision_id="exp-direct",
            abandoned_option="opt",
            reopen_conditions=(ReopenCondition("cost", "<", 10.0, metric_key="cost_usd"),),
            affected_globs=("src/*.py",),
            runnable_probe_cmd="echo check",
            expiry_utc="2001-01-01T00:00:00Z",
            created_utc="2000-01-01T00:00:00Z",
        )
    )
    evidence = CapabilityEvidence(
        evidence_id="ev-backdated",
        metrics={"cost_usd": 1.0},
        affected_globs=("src/app.py",),
        published_utc="2000-06-01T00:00:00Z",
    )
    credit = dict(decision_changed=True, independent_outcome_verified=True, net_benefit=20.0)
    res = reg2.evaluate_evidence(evidence, **credit)
    assert len(res) == 1
    assert res[0].matched is False
    assert res[0].effective is False
    assert res[0].status == "expired"
    replay = reg2.evaluate_evidence(evidence, now_utc=evidence.published_utc, **credit)
    assert replay[0].effective and replay[0].status == "reopened"


def _seed_40_opportunities(harness: P3TrialHarness) -> dict[str, list[str]]:
    classes = ("perf_gate", "mcp_transport", "lease_safety", "glob_disjoint")
    by_arm: dict[str, list[str]] = {arm: [] for arm in ARMS}
    for i in range(40):
        opp = TrialOpportunity(
            opportunity_id=f"opp-{i:02d}",
            opportunity_class=classes[i % len(classes)],
            summary=f"opportunity {i}",
        )
        asg = harness.assign(opp)
        # Verify idempotency on repeat assignment.
        repeat = harness.assign(opp)
        assert repeat.arm == asg.arm
        assert repeat.block_index == asg.block_index
        by_arm[asg.arm].append(opp.opportunity_id)
    return by_arm


def test_p3_stratified_balance_determinism_and_persistence(tmp_path: Path) -> None:
    p1 = tmp_path / "p3_a.jsonl"
    p2 = tmp_path / "p3_b.jsonl"
    h1 = P3TrialHarness(p1, seed=51)
    h2 = P3TrialHarness(p2, seed=51)
    by_arm_1 = _seed_40_opportunities(h1)
    by_arm_2 = _seed_40_opportunities(h2)

    assert by_arm_1 == by_arm_2
    assert {arm: len(ids) for arm, ids in by_arm_1.items()} == {arm: 10 for arm in ARMS}

    # Check per-class balance: 10 items per class across 4 arms => every arm gets 2 or 3 per class.
    per_class: dict[str, Counter[str]] = {}
    for asg in h1.list_assignments():
        per_class.setdefault(asg.opportunity_class, Counter())[asg.arm] += 1
    for counts in per_class.values():
        assert all(counts[arm] >= 2 for arm in ARMS)
        assert max(counts.values()) - min(counts.values()) <= 1

    # Fresh reload keeps exact assignments.
    expected_total = len(h1.list_assignments())
    reloaded = P3TrialHarness(p1, seed=51)
    assert len(reloaded.list_assignments()) == expected_total
    assert reloaded.evaluate_p3(min_n_per_arm=10).verdict == "UNDERPOWERED"


def test_p3_verdicts_confirmed_and_falsified_and_underpowered(tmp_path: Path) -> None:
    # 1. CONFIRMED: demo rate 0.8 >= 2 * standing rate 0.3, broadcast mean net -1.5 < silent 0.0.
    h_conf = P3TrialHarness(tmp_path / "conf.jsonl", seed=51)
    arms_conf = _seed_40_opportunities(h_conf)
    for idx, oid in enumerate(arms_conf["executable_demo"]):
        h_conf.record_outcome(
            oid,
            decision_changed=idx < 8,
            beneficial_outcome_verified=idx < 8,
            gross_benefit=10.0 if idx < 8 else 0.0,
            interruption_cost=1.0,
        )
    for idx, oid in enumerate(arms_conf["standing_perception_review"]):
        h_conf.record_outcome(
            oid,
            decision_changed=idx < 3,
            beneficial_outcome_verified=idx < 3,
            gross_benefit=8.0 if idx < 3 else 0.0,
            interruption_cost=1.0,
        )
    for oid in arms_conf["broadcast_announcement"]:
        h_conf.record_outcome(
            oid,
            decision_changed=False,
            beneficial_outcome_verified=False,
            gross_benefit=0.0,
            interruption_cost=1.5,
        )
    for oid in arms_conf["silent_control"]:
        h_conf.record_outcome(
            oid,
            decision_changed=False,
            beneficial_outcome_verified=False,
            gross_benefit=0.0,
            interruption_cost=0.0,
        )
    v_conf = h_conf.evaluate_p3(min_n_per_arm=10)
    assert v_conf.verdict == "CONFIRMED"
    assert v_conf.condition_1_passed is True
    assert v_conf.condition_2_passed is True
    assert v_conf.effective_total == 11

    # Verify reload preserves verdict identically.
    assert P3TrialHarness(tmp_path / "conf.jsonl", seed=51).evaluate_p3(min_n_per_arm=10).verdict == "CONFIRMED"

    # 2. FALSIFIED (Condition 1 fails even though Condition 2 holds).
    h_f1 = P3TrialHarness(tmp_path / "f1.jsonl", seed=51)
    arms_f1 = _seed_40_opportunities(h_f1)
    for idx, oid in enumerate(arms_f1["executable_demo"]):
        h_f1.record_outcome(oid, decision_changed=idx < 5, beneficial_outcome_verified=idx < 5, gross_benefit=10.0, interruption_cost=1.0)
    for idx, oid in enumerate(arms_f1["standing_perception_review"]):
        h_f1.record_outcome(oid, decision_changed=idx < 4, beneficial_outcome_verified=idx < 4, gross_benefit=10.0, interruption_cost=1.0)
    for oid in arms_f1["broadcast_announcement"]:
        h_f1.record_outcome(oid, decision_changed=False, beneficial_outcome_verified=False, gross_benefit=0.0, interruption_cost=2.0)
    for oid in arms_f1["silent_control"]:
        h_f1.record_outcome(oid, decision_changed=False, beneficial_outcome_verified=False, gross_benefit=0.0, interruption_cost=0.0)
    v_f1 = h_f1.evaluate_p3(min_n_per_arm=10)
    assert v_f1.verdict == "FALSIFIED"
    assert v_f1.condition_1_passed is False
    assert v_f1.condition_2_passed is True

    # 3. FALSIFIED (Condition 2 fails even though Condition 1 holds).
    h_f2 = P3TrialHarness(tmp_path / "f2.jsonl", seed=51)
    arms_f2 = _seed_40_opportunities(h_f2)
    for idx, oid in enumerate(arms_f2["executable_demo"]):
        h_f2.record_outcome(oid, decision_changed=idx < 8, beneficial_outcome_verified=idx < 8, gross_benefit=10.0, interruption_cost=1.0)
    for idx, oid in enumerate(arms_f2["standing_perception_review"]):
        h_f2.record_outcome(oid, decision_changed=idx < 2, beneficial_outcome_verified=idx < 2, gross_benefit=10.0, interruption_cost=1.0)
    for idx, oid in enumerate(arms_f2["broadcast_announcement"]):
        h_f2.record_outcome(oid, decision_changed=idx < 4, beneficial_outcome_verified=idx < 4, gross_benefit=10.0, interruption_cost=0.5)
    for oid in arms_f2["silent_control"]:
        h_f2.record_outcome(oid, decision_changed=False, beneficial_outcome_verified=False, gross_benefit=0.0, interruption_cost=0.0)
    v_f2 = h_f2.evaluate_p3(min_n_per_arm=10)
    assert v_f2.verdict == "FALSIFIED"
    assert v_f2.condition_1_passed is True
    assert v_f2.condition_2_passed is False


@pytest.mark.parametrize("benefit", [float("nan"), float("inf"), -float("inf"), 0, -1])
def test_invalid_benefit_never_earns_credit(benefit):
    effective, reason = reopen_mod.evaluate_effectiveness_gate(
        dry_run=False, exposed=True, decision_changed=True,
        independent_outcome_verified=True, net_benefit=benefit,
    )
    assert not effective and reason


@pytest.mark.parametrize("field,value", [
    ("decision_changed_utc", "00:03:02"),
    ("decision_changed_utc", None),
    ("independent_outcome_utc", None),
    ("installed_utc", None),
    ("installed_utc", "00:00:00"),
    ("eligible_exposure_utc", "00:00:04"),
    ("decision_changed_utc", "00:00:09"),
    ("independent_outcome_utc", "00:02:59"),
    ("independent_outcome_utc", "bad"),
])
def test_radar_requires_complete_ordered_chain(tmp_path, field, value):
    ledger = ConsequenceLedger(tmp_path / "chain.jsonl")
    chain = dict(
        capability_id="cap", lane_id="lane", published_utc="2026-01-01T00:00:01Z",
        installed_utc="2026-01-01T00:00:05Z", eligible_exposure_utc="2026-01-01T00:00:10Z",
        decision_changed_utc="2026-01-01T00:03:01Z", independent_outcome_utc="2026-01-01T00:04:00Z",
        decision_changed=True, independent_outcome_verified=True, net_benefit=1,
    )
    assert ledger.record_chain(**chain).effective
    chain[field] = f"2026-01-01T{value}Z" if value else None
    miss = ledger.record_chain(**chain)
    assert miss.eligible_miss and not miss.effective
    if value == "00:03:02":
        assert miss.miss_reason == "decided_after_sla"
    assert ConsequenceLedger(ledger.ledger_path).summary()["effective_count"] == 1


def test_untrusted_probes_never_dispatch(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected subprocess dispatch")

    monkeypatch.setattr(reopen_mod.subprocess, "run", forbidden)
    for cmd in [
        ("../tool",), ("sh", "-c", "true"), ("cmd", "/c", "dir"),
        ("powershell", "-Command", "pwd"), (sys.executable, "-c", "pass"),
        ("node", "-e", "1"), ("lease-ownership", "../1"), ("lease-ownership", "-c"),
        ("lease-ownership", "1", "-e"), ("lease-ownership", "1;dir"), (),
    ]:
        receipt = run_probe_command(cmd)
        assert not receipt.executed and receipt.error
    valid = ("lease-ownership", "1")
    for cwd in (Path(__file__).resolve().parents[2], "tests/.."):
        receipt = run_probe_command(valid, cwd=cwd)
        assert not receipt.executed and receipt.error
    assert not run_probe_command(valid, dry_run=True).executed


@pytest.mark.parametrize("age,code", [("61", 1), ("59", 0), ("-e", None)])
def test_requested_probe_gates_persisted_reopening(tmp_path, age, code):
    path = tmp_path / "probe.jsonl"
    reg = ReopenTriggerRegistry(path)
    reg.register(ReopenTrigger(
        decision_id="lease", abandoned_option="pid", affected_globs=(),
        reopen_conditions=(ReopenCondition("cost", "<", 10),),
        runnable_probe_cmd=("lease-ownership", age), expiry_utc="2028-01-01T00:00:00Z",
    ))
    result, = reg.evaluate_evidence(
        CapabilityEvidence("ev", {"cost": 1}), now_utc="2027-01-01T00:00:00Z",
        execute_probe=True, decision_changed=True, independent_outcome_verified=True, net_benefit=1,
    )
    assert result.probe_result.exit_code == code
    assert result.effective is (code == 0)
    expected = "reopened" if code == 0 else "open"
    assert result.status == ReopenTriggerRegistry(path).get("lease").status == expected


@pytest.mark.parametrize("gross,cost", [
    (10, -2), (float("nan"), 1), (float("inf"), 1), (10, float("nan")), (10, float("inf")),
])
def test_p3_invalid_economics_never_enter_ledger(tmp_path, gross, cost):
    harness = P3TrialHarness(tmp_path / "cost.jsonl")
    assignment = harness.assign(TrialOpportunity("one", "cost"))
    with pytest.raises(ValueError):
        harness.record_outcome(
            "one", decision_changed=cost != -2, beneficial_outcome_verified=True,
            gross_benefit=gross, interruption_cost=cost,
        )
    assert harness.evaluate_p3().arm_summaries[assignment.arm].eligible_miss == 1


@pytest.mark.parametrize("total,real,minimum,synthetic", [
    (0, 0, 0, False), (4, 4, 1, False), (40, 0, 10, False), (40, 1, 10, False),
    (40, 19, 0, False), (40, 0, 1, True),
])
def test_p3_real_observation_floor(tmp_path, total, real, minimum, synthetic):
    path = tmp_path / "power.jsonl"
    harness = P3TrialHarness(path, seed=51)
    assignments = [harness.assign(TrialOpportunity(str(i), str(i % 4))) for i in range(total)]
    counts = Counter(a.arm for a in assignments)
    assert all(counts[arm] == total // 4 for arm in ARMS)
    # In the 39+1 case, the only real outcome is a verified demo success.
    assignments.sort(key=lambda a: a.arm != "executable_demo")
    for i, assignment in enumerate(assignments):
        demo = assignment.arm == "executable_demo"
        harness.record_outcome(
            assignment.opportunity_id, decision_changed=demo, beneficial_outcome_verified=demo,
            gross_benefit=10, interruption_cost=2 if assignment.arm == "broadcast_announcement" else 0,
            dry_run=i >= real and not synthetic, synthetic=synthetic,
        )
    verdict = P3TrialHarness(path, seed=51).evaluate_p3(minimum)
    assert verdict.verdict == "UNDERPOWERED"
    assert sum(s.n_outcomes for s in verdict.arm_summaries.values()) == real
    assert sum(s.n_excluded for s in verdict.arm_summaries.values()) == total - real


def test_p3_missing_assignments_dilute_rates_without_adding_power(tmp_path):
    harness = P3TrialHarness(tmp_path / "missing.jsonl", seed=51)
    by_arm = _seed_40_opportunities(harness)
    for arm, ids in by_arm.items():
        for oid in ids[:5]:
            demo = arm == "executable_demo"
            harness.record_outcome(
                oid, decision_changed=demo, beneficial_outcome_verified=demo,
                gross_benefit=10, interruption_cost=2 if arm != "silent_control" else 0,
            )
    assert harness.evaluate_p3(6).verdict == "UNDERPOWERED"
    verdict = harness.evaluate_p3(0)
    assert verdict.verdict == "CONFIRMED"
    demo = verdict.arm_summaries["executable_demo"]
    assert demo.n_assigned == 10 and demo.n_outcomes == demo.eligible_miss == 5
    assert demo.beneficial_decision_change_rate == 0.5
    assert demo.mean_net_benefit == 4
    assert verdict.arm_summaries["broadcast_announcement"].mean_net_benefit == -1
