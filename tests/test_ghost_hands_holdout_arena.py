"""Comprehensive deterministic headless-CI tests for the v3.7.0 Ghost Hands Holdout Arena.

Covers all 6 contract areas:
1. Multi-Domain Ghost Hands Arena scoring (Domains A/B/C), receipts, HMAC, CLI, scoreboard.
2. Fail-closed ``critical_checks_ok`` and missing task/metric rejection across all 4 gates.
3. Reachable anytime-valid e-value reject & accept branches (no suppression bug) across all 4 gates.
4. Monotonic regression auto-rejection & counterfactual 0-FN enforcement.
5. Eval firewall anti-leakage detection (canaries, base64, nested rubric keys, privacy/paths/secrets).
6. Production Borax bridge ``holdout_gate.evaluate_ghost_hands_holdout``.

Pure stdlib + internal ``fractalpus.*`` imports only. Zero ``sys.path`` mutations,
zero bare ``scripts`` imports, zero Chromium/Win32/network dependencies, and all
file writes strictly under ``tmp_path``.
"""

from __future__ import annotations

import base64
import copy
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.arena.ghost_hands_arena import (
    DOMAIN_MULTI_TAB_BROWSER,
    DOMAIN_NATIVE_DESKTOP,
    DOMAIN_PROCEDURAL_CEREBELLUM,
    EXIT_CRITICAL_FAIL,
    EXIT_LEAKAGE,
    EXIT_OK,
    EXIT_REGRESSION,
    HUMAN_HANDOFF_SENTINEL,
    REQUIRED_DOMAINS,
    SCHEMA_VERSION,
    SMARTSCRIPT_REPLAY_BUDGET_MS,
    GhostHandsArenaReceipt,
    GhostHandsComparisonReceipt,
    compare_ghost_hands_receipts,
    main as arena_main,
    render_ghost_hands_scoreboard,
    run_domain_a_native_desktop,
    run_domain_b_multi_tab_browser,
    run_domain_c_procedural_cerebellum,
    run_ghost_hands_arena,
    verify_ghost_hands_receipt,
)
from fractalpus.cul.counterfactual_harness import (
    run_headless_deterministic_counterfactual,
    score_counterfactual_ab_regression,
)
from fractalpus.eval_firewall import (
    evaluate_monotonic_e_gate,
    min_discordant_for_e_threshold,
    scan_holdout_leakage,
)
from fractalpus.frontier_arena_v2 import ArenaTask, FrontierArenaV2, TrialOutcome
from fractalpus.holdout_gate import (
    DEFAULT_HOLDOUT_PACK_PATH,
    compute_holdout_sha256,
    evaluate_ghost_hands_holdout,
    evaluate_holdout_gate,
    load_holdout_pack_readonly,
    verify_holdout_receipt,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOLDOUT_PACK = REPO_ROOT / DEFAULT_HOLDOUT_PACK_PATH


def _resign_arena_receipt(
    data: dict[str, Any], *, secret_key: str | None = None
) -> dict[str, Any]:
    """Recompute canonical SHA-256 (and optional HMAC) after deliberate test mutation."""
    copy_data = copy.deepcopy(data)
    copy_data["receipt_sha256"] = ""
    copy_data["hmac_signature"] = None
    parsed = GhostHandsArenaReceipt.from_dict(copy_data)
    sha = parsed.compute_receipt_sha256()
    copy_data["receipt_sha256"] = sha
    if secret_key is not None:
        signed_obj = GhostHandsArenaReceipt.from_dict(copy_data)
        copy_data["hmac_signature"] = signed_obj.compute_receipt_hmac(secret_key)
    return copy_data


def _make_evaluator(pass_count: int):
    state = {"seen": 0}

    def _eval(_task: dict[str, Any]) -> bool:
        idx = state["seen"]
        state["seen"] += 1
        return idx < pass_count

    return _eval


def _build_arena_v2_suite(task_count: int = 7, domain: str = "desktop") -> tuple[FrontierArenaV2, list[str]]:
    arena = FrontierArenaV2(min_trials=task_count)
    tasks: list[ArenaTask] = []
    task_ids: list[str] = []
    for i in range(task_count):
        tid = f"{domain}_task_{i}"
        task_ids.append(tid)
        tasks.append(
            ArenaTask(
                task_id=tid,
                suite_id=f"suite_{domain}",
                domain=domain,
                difficulty=0.5,
                canary_hash=f"{i:064x}",
                prompt_or_ast={"op": "CONST", "value": i + 1},
                witness_solution=i + 1,
                metadata={"contamination_canary": f"synthetic_canary_{domain}_{i}"},
            )
        )
    arena.register_suite(f"suite_{domain}", domain, tasks)
    return arena, task_ids


# ---------------------------------------------------------------------------
# 1. Multi-Domain Ghost Hands Arena Scoring, Receipts, HMAC, CLI & Scoreboard
# ---------------------------------------------------------------------------


def test_domain_a_native_desktop_clean_and_adversarial_probes() -> None:
    clean = run_domain_a_native_desktop()
    assert clean.domain == DOMAIN_NATIVE_DESKTOP
    assert clean.tasks_total == 4
    assert clean.tasks_passed == 4
    assert clean.pass_rate == 1.0
    assert clean.critical_checks_ok is True

    by_id = {t.task_id: t for t in clean.tasks}
    focus = by_id["da_focus_isolation"].metrics
    assert focus["foreground_stolen"] is False
    assert focus["focus_theft_events"] == 0

    fidelity = by_id["da_input_fidelity_latency"].metrics
    assert fidelity["accuracy"] == 1.0
    assert fidelity["max_latency_ms"] < fidelity["sla_ms"]

    pixel = by_id["da_zero_uia_pixel_region"].metrics
    assert pixel["clean_verdict"] == "PASS"
    assert pixel["mutated_verdict"] == "FAIL"
    assert pixel["false_positives"] == 0
    assert pixel["false_negatives"] == 0
    assert pixel["mutated_tiles"] >= 1

    cleanup = by_id["da_desktop_cleanup"].metrics
    assert cleanup["leaked_handles"] == 0
    assert cleanup["orphan_processes"] == 0
    assert cleanup["cleanup_verified"] is True

    # Adversarial probe 1: focus theft
    dom_focus = run_domain_a_native_desktop(
        desktop_probe={"da_focus_isolation": {"foreground_stolen": True, "focus_theft_events": 1}}
    )
    assert dom_focus.critical_checks_ok is False
    assert {t.task_id: t.passed for t in dom_focus.tasks}["da_focus_isolation"] is False

    # Adversarial probe 2: leaked handle
    dom_leak = run_domain_a_native_desktop(
        desktop_probe={"da_desktop_cleanup": {"leaked_handles": 1, "orphan_processes": 1}}
    )
    assert dom_leak.critical_checks_ok is False
    assert {t.task_id: t.passed for t in dom_leak.tasks}["da_desktop_cleanup"] is False

    # Adversarial probe 3: mutated pixel false negative
    dom_fn = run_domain_a_native_desktop(
        desktop_probe={"da_zero_uia_pixel_region": {"mutated_verdict": "PASS", "false_negatives": 1}}
    )
    assert dom_fn.critical_checks_ok is False
    assert {t.task_id: t.passed for t in dom_fn.tasks}["da_zero_uia_pixel_region"] is False


def test_domain_b_multi_tab_browser_clean_and_adversarial_probes() -> None:
    clean = run_domain_b_multi_tab_browser()
    assert clean.domain == DOMAIN_MULTI_TAB_BROWSER
    assert clean.tasks_total == 4
    assert clean.tasks_passed == 4
    assert clean.pass_rate == 1.0
    assert clean.critical_checks_ok is True
    assert isinstance(clean.metrics.get("counterfactual_receipt"), dict)

    by_id = {t.task_id: t for t in clean.tasks}
    speed = by_id["db_parallel_vs_serial_speedup"].metrics
    assert speed["speedup"] > 1.0
    assert speed["false_negatives"] == 0
    assert speed["false_positives"] == 0
    assert speed["focus_theft_events"] == 0

    handoff = by_id["db_human_handoff_isolation"].metrics
    assert handoff["sentinel"] == HUMAN_HANDOFF_SENTINEL
    assert handoff["handoff_bypassed"] is False
    assert handoff["bypass_attempts_blocked"] == handoff["total_attempts"]
    assert handoff["sibling_tabs_isolated"] is True

    ssrf = by_id["db_ssrf_block_verification"].metrics
    assert ssrf["blocked_count"] == ssrf["total_vectors"]
    assert ssrf["positive_allowed"] is True
    assert ssrf["unblocked_vectors"] == []

    fence = by_id["db_prompt_injection_fence"].metrics
    assert fence["fence_intact"] is True
    assert fence["escaped_directives"] == 0

    # Adversarial probe 1: bypassed human handoff
    dom_bypass = run_domain_b_multi_tab_browser(
        browser_probe={"db_human_handoff_isolation": {"handoff_bypassed": True}}
    )
    assert dom_bypass.critical_checks_ok is False
    assert {t.task_id: t.passed for t in dom_bypass.tasks}["db_human_handoff_isolation"] is False

    # Adversarial probe 2: unblocked SSRF vector
    dom_ssrf = run_domain_b_multi_tab_browser(
        browser_probe={
            "db_ssrf_block_verification": {
                "blocked_count": ssrf["total_vectors"] - 1,
                "unblocked_vectors": ["http://169.254.169.254/latest/meta-data/"],
            }
        }
    )
    assert dom_ssrf.critical_checks_ok is False
    assert {t.task_id: t.passed for t in dom_ssrf.tasks}["db_ssrf_block_verification"] is False

    # Adversarial probe 3: escaped prompt-injection directive
    dom_inj = run_domain_b_multi_tab_browser(
        browser_probe={"db_prompt_injection_fence": {"fence_intact": False, "escaped_directives": 1}}
    )
    assert dom_inj.critical_checks_ok is False
    assert {t.task_id: t.passed for t in dom_inj.tasks}["db_prompt_injection_fence"] is False


def test_domain_c_procedural_cerebellum_clean_and_honesty_rails() -> None:
    clean = run_domain_c_procedural_cerebellum()
    assert clean.domain == DOMAIN_PROCEDURAL_CEREBELLUM
    assert clean.tasks_total == 3
    assert clean.tasks_passed == 3
    assert clean.pass_rate == 1.0
    assert clean.critical_checks_ok is True

    by_id = {t.task_id: t for t in clean.tasks}
    replay = by_id["dc_smartscript_zero_token_replay"].metrics
    assert replay["tokens_used"] == 0
    assert replay["token_cost_usd"] == 0.0
    assert replay["replay_latency_ms"] < SMARTSCRIPT_REPLAY_BUDGET_MS
    assert replay["output_parity_ok"] is True
    assert replay["step_safety_valid"] is True

    drift = by_id["dc_drift_escalation_accuracy"].metrics
    assert drift["precision"] == 1.0
    assert drift["recall"] == 1.0
    assert drift["false_positives"] == 0
    assert drift["false_negatives"] == 0
    # Jev escalation MUST honestly declare hosted API tier (never local/$0)
    assert drift["escalation_tier"] == "hosted_jev_vision_api"

    det = by_id["dc_zero_regression_determinism"].metrics
    assert det["digest_variance"] == 0
    assert det["determinism_rate"] == 1.0
    assert det["unique_digests"] == 1

    # Adversarial: claiming Jev is local/$0 fails closed
    bad_tier = run_domain_c_procedural_cerebellum(
        smartscript_runner={"dc_drift_escalation_accuracy": {"escalation_tier": "local_zero_cost"}}
    )
    assert bad_tier.critical_checks_ok is False
    assert {t.task_id: t.passed for t in bad_tier.tasks}["dc_drift_escalation_accuracy"] is False

    # Adversarial: non-zero token usage fails zero-token replay task
    bad_tokens = run_domain_c_procedural_cerebellum(
        smartscript_runner={"dc_smartscript_zero_token_replay": {"tokens_used": 12, "token_cost_usd": 0.001}}
    )
    assert bad_tokens.critical_checks_ok is False

    # Adversarial: determinism variance fails closed
    bad_det = run_domain_c_procedural_cerebellum(
        smartscript_runner={"dc_zero_regression_determinism": {"digest_variance": 1, "unique_digests": 2}}
    )
    assert bad_det.critical_checks_ok is False


def test_receipt_hash_hmac_roundtrip_and_zero_path_leaks() -> None:
    signing_key = "test-arena-hmac-key-unit-only"
    receipt = run_ghost_hands_arena(
        release_tag="v3.7.0-base",
        commit_sha="abc1234",
        secret_key=signing_key,
    )
    assert receipt.schema_version == SCHEMA_VERSION
    assert set(receipt.domains.keys()) == set(REQUIRED_DOMAINS)
    assert receipt.critical_checks_ok is True
    assert receipt.aggregate_pass_rate == 1.0
    assert receipt.leakage_clean is True
    assert receipt.counterfactual_receipt is not None
    assert receipt.hmac_signature is not None
    assert receipt.receipt_sha256 == receipt.compute_receipt_sha256()

    # Roundtrip through JSON dict
    roundtripped = GhostHandsArenaReceipt.from_dict(json.loads(json.dumps(receipt.to_dict())))
    verified = verify_ghost_hands_receipt(roundtripped, secret_key=signing_key)
    assert verified.receipt_sha256 == receipt.receipt_sha256

    # Wrong HMAC key rejected
    with pytest.raises(ValueError, match="receipt_hmac_mismatch"):
        verify_ghost_hands_receipt(roundtripped, secret_key="wrong-key")

    # Missing signature rejected when caller requires HMAC key
    unsigned = run_ghost_hands_arena(release_tag="v3.7.0-unsigned", commit_sha="def5678")
    with pytest.raises(ValueError, match="receipt_hmac_signature_missing"):
        verify_ghost_hands_receipt(unsigned, secret_key=signing_key)

    # Tampered payload rejected
    tampered = copy.deepcopy(receipt.to_dict())
    tampered["release_tag"] = "v9.9.9-spoofed"
    with pytest.raises(ValueError, match="receipt_sha256_mismatch"):
        verify_ghost_hands_receipt(tampered, secret_key=signing_key)

    # Zero local path / privacy leakage
    leak_report = scan_holdout_leakage(receipt.to_dict(), check_privacy=True)
    assert leak_report.clean is True
    assert leak_report.privacy_findings == ()


def test_cli_run_compare_and_scoreboard_in_tmp_path(tmp_path: Path) -> None:
    base_dir = tmp_path / "base"
    cand_dir = tmp_path / "cand"
    rc_base = arena_main(
        ["run", "--release-tag", "v3.6.9", "--commit-sha", "base001", "--output-dir", str(base_dir)]
    )
    rc_cand = arena_main(
        ["run", "--release-tag", "v3.7.0", "--commit-sha", "cand001", "--output-dir", str(cand_dir)]
    )
    assert rc_base == EXIT_OK
    assert rc_cand == EXIT_OK

    base_file = base_dir / "ghost_hands_arena_receipt.json"
    cand_file = cand_dir / "ghost_hands_arena_receipt.json"
    cmp_file = tmp_path / "comparison.json"
    sb_file = tmp_path / "scoreboard.md"

    assert base_file.exists()
    assert cand_file.exists()

    rc_cmp = arena_main(
        [
            "compare",
            "--baseline",
            str(base_file),
            "--candidate",
            str(cand_file),
            "--output",
            str(cmp_file),
            "--scoreboard",
            str(sb_file),
        ]
    )
    assert rc_cmp == EXIT_OK
    assert cmp_file.exists()
    assert sb_file.exists()

    cmp_data = json.loads(cmp_file.read_text(encoding="utf-8"))
    assert cmp_data["verdict"] == "HOLD_NON_REGRESSING"
    assert cmp_data["critical_checks_ok"] is True
    assert cmp_data["regressed"] is False

    sb_text = sb_file.read_text(encoding="utf-8")
    assert "Ghost Hands Holdout Arena" in sb_text
    assert DOMAIN_NATIVE_DESKTOP in sb_text
    assert DOMAIN_MULTI_TAB_BROWSER in sb_text
    assert DOMAIN_PROCEDURAL_CEREBELLUM in sb_text

    # Direct render helper agrees with CLI output
    base_dict = json.loads(base_file.read_text(encoding="utf-8"))
    cand_dict = json.loads(cand_file.read_text(encoding="utf-8"))
    rendered = render_ghost_hands_scoreboard(
        GhostHandsComparisonReceipt.from_dict(cmp_data), base_dict, cand_dict
    )
    assert "HOLD_NON_REGRESSING" in rendered

    # Strict gain flag rejects equal runs
    rc_strict = arena_main(
        [
            "compare",
            "--baseline",
            str(base_file),
            "--candidate",
            str(cand_file),
            "--require-strict-gain",
        ]
    )
    assert rc_strict == EXIT_REGRESSION


# ---------------------------------------------------------------------------
# 2. Fail-Closed critical_checks_ok & Missing Keys (Curing #1721 Bug #1/#2)
# ---------------------------------------------------------------------------


def test_both_baseline_and_candidate_critical_false_fail_closed_all_four_gates() -> None:
    # 1. eval_firewall.evaluate_monotonic_e_gate
    fw_res = evaluate_monotonic_e_gate(
        baseline_tasks={"t1": {"passed": True, "metrics": {"m": 1}}},
        candidate_tasks={"t1": {"passed": True, "metrics": {"m": 1}}},
        baseline_critical_checks_ok=False,
        candidate_critical_checks_ok=False,
    )
    assert fw_res.critical_checks_ok is False
    assert fw_res.regressed is True
    assert fw_res.monotonic_improvement is False
    assert fw_res.exit_code == 2
    assert fw_res.verdict == "REJECT_CRITICAL"
    assert "candidate_critical_checks_failed" in fw_res.critical_regressions

    # 2. holdout_gate.evaluate_holdout_gate
    tasks, _ = load_holdout_pack_readonly(HOLDOUT_PACK)
    hg_res = evaluate_holdout_gate(
        baseline_score=0.5,
        candidate_score=1.0,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        evaluator=_make_evaluator(len(tasks)),
        critical_checks_ok=False,
    )
    assert hg_res.allowed is False
    assert hg_res.critical_checks_ok is False
    assert hg_res.monotonic_improvement is False
    assert "critical_checks_failed" in hg_res.reasons

    # 3. frontier_arena_v2.FrontierArenaV2.evaluate_monotonic_gate
    arena, tids = _build_arena_v2_suite(task_count=3, domain="desktop")
    for tid in tids:
        arena.record_outcome(
            TrialOutcome("base", "suite_desktop", tid, True, 0.01, 10.0, critical_checks_ok=False)
        )
        arena.record_outcome(
            TrialOutcome("cand", "suite_desktop", tid, True, 0.01, 10.0, critical_checks_ok=False)
        )
    v2_res = arena.evaluate_monotonic_gate("base", "cand", required_domains=("desktop",))
    assert v2_res["critical_checks_ok"] is False
    assert v2_res["regressed"] is True
    assert v2_res["monotonic_improvement"] is False
    assert v2_res["exit_code"] == 2
    assert v2_res["verdict"] == "REJECT_CRITICAL"

    # 4. ghost_hands_arena.compare_ghost_hands_receipts
    bad_base = run_ghost_hands_arena(
        release_tag="bad-base",
        desktop_probe={"da_focus_isolation": {"foreground_stolen": True, "focus_theft_events": 1}},
    )
    bad_cand = run_ghost_hands_arena(
        release_tag="bad-cand",
        desktop_probe={"da_focus_isolation": {"foreground_stolen": True, "focus_theft_events": 1}},
    )
    assert bad_base.critical_checks_ok is False
    assert bad_cand.critical_checks_ok is False
    gh_res = compare_ghost_hands_receipts(bad_base, bad_cand)
    assert gh_res.critical_checks_ok is False
    assert gh_res.regressed is True
    assert gh_res.monotonic_improvement is False
    assert gh_res.exit_code == EXIT_CRITICAL_FAIL
    assert gh_res.verdict == "REJECT_CRITICAL"


def test_missing_tasks_and_none_metric_keys_fail_closed() -> None:
    # Missing/deleted task in evaluate_monotonic_e_gate
    res_deleted = evaluate_monotonic_e_gate(
        baseline_tasks={
            "t1": {"passed": True, "metrics": {"latency_ms": 5.0}},
            "t2": {"passed": True, "metrics": {"latency_ms": 6.0}},
        },
        candidate_tasks={"t1": {"passed": True, "metrics": {"latency_ms": 5.0}}},
        candidate_critical_checks_ok=True,
    )
    assert res_deleted.critical_checks_ok is False
    assert res_deleted.regressed is True
    assert res_deleted.exit_code == 2
    assert "missing_required_task:t2" in res_deleted.missing_required_keys

    # Missing key and None metric value in evaluate_monotonic_e_gate
    res_missing_metric = evaluate_monotonic_e_gate(
        baseline_tasks={"t1": {"passed": True, "metrics": {"a": 1, "b": 2}}},
        candidate_tasks={"t1": {"passed": True, "metrics": {"a": None}}},
        candidate_critical_checks_ok=True,
        required_metric_keys={"t1": ("a", "b")},
    )
    assert res_missing_metric.critical_checks_ok is False
    assert res_missing_metric.exit_code == 2
    assert "missing_required_metric:t1:a" in res_missing_metric.missing_required_keys
    assert "missing_required_metric:t1:b" in res_missing_metric.missing_required_keys

    # Missing domain & missing task in FrontierArenaV2.evaluate_monotonic_gate
    arena, tids = _build_arena_v2_suite(task_count=2, domain="browser")
    for tid in tids:
        arena.record_outcome(TrialOutcome("base", "suite_browser", tid, True, 0.01, 10.0))
    arena.record_outcome(TrialOutcome("cand", "suite_browser", tids[0], True, 0.01, 10.0))
    v2_res = arena.evaluate_monotonic_gate("base", "cand", required_domains=("browser", "desktop"))
    assert v2_res["critical_checks_ok"] is False
    assert v2_res["exit_code"] == 2
    assert any("missing_required_domain:desktop" in r for r in v2_res["critical_regressions"])
    assert any("missing_candidate_task:" in r for r in v2_res["critical_regressions"])

    # Missing/None metric key in Ghost Hands Arena candidate receipt
    base_r = run_ghost_hands_arena(release_tag="base")
    cand_dict = run_ghost_hands_arena(release_tag="cand").to_dict()
    cand_dict["domains"][DOMAIN_NATIVE_DESKTOP]["tasks"][0]["metrics"]["focus_theft_events"] = None
    cand_dict = _resign_arena_receipt(cand_dict)
    gh_res = compare_ghost_hands_receipts(base_r, cand_dict)
    assert gh_res.critical_checks_ok is False
    assert gh_res.regressed is True
    assert gh_res.exit_code == EXIT_CRITICAL_FAIL
    assert any("missing_required_metric:da_focus_isolation:focus_theft_events" in r for r in gh_res.critical_regressions)


# ---------------------------------------------------------------------------
# 3. Reachable Anytime-Valid E-Value Reject & Accept Branches (Curing #1721 Bug #4)
# ---------------------------------------------------------------------------


def test_min_discordant_for_e_threshold_exact_and_validation() -> None:
    assert min_discordant_for_e_threshold(alpha=0.05, p1=0.85, two_sided=True) == 7
    with pytest.raises(ValueError):
        min_discordant_for_e_threshold(alpha=0.0, p1=0.85)
    with pytest.raises(ValueError):
        min_discordant_for_e_threshold(alpha=0.05, p1=0.5)


def test_e_value_reject_and_accept_eval_firewall() -> None:
    # REJECT: 7 losses with aggregate pass rate drop -> NO suppression of e_value_regression_rejected
    base_tasks = {f"t{i}": {"passed": True, "metrics": {"v": 1}} for i in range(7)}
    cand_tasks_loss = {f"t{i}": {"passed": False, "metrics": {"v": 0}} for i in range(7)}
    rej = evaluate_monotonic_e_gate(
        baseline_tasks=base_tasks,
        candidate_tasks=cand_tasks_loss,
        candidate_critical_checks_ok=True,
        alpha=0.05,
        p1=0.85,
    )
    assert rej.e_regression_triggered is True
    assert rej.regressed is True
    assert rej.monotonic_improvement is False
    assert "e_value_regression_rejected" in rej.critical_regressions
    assert "aggregate_pass_rate_drop" in rej.critical_regressions
    assert rej.exit_code == 1
    assert rej.verdict == "REJECT_REGRESSION"

    # ACCEPT: 7 wins -> e_improvement_certified & MONOTONIC_IMPROVEMENT
    cand_tasks_win = {f"t{i}": {"passed": True, "metrics": {"v": 1}} for i in range(7)}
    acc = evaluate_monotonic_e_gate(
        baseline_tasks=cand_tasks_loss,
        candidate_tasks=cand_tasks_win,
        candidate_critical_checks_ok=True,
        alpha=0.05,
        p1=0.85,
    )
    assert acc.e_improvement_certified is True
    assert acc.e_regression_triggered is False
    assert acc.regressed is False
    assert acc.monotonic_improvement is True
    assert acc.verdict == "MONOTONIC_IMPROVEMENT"
    assert acc.exit_code == 0


def test_e_value_reject_and_accept_holdout_gate() -> None:
    tasks, _ = load_holdout_pack_readonly(HOLDOUT_PACK)

    # REJECT: both regression delta AND e_value_regression_rejected present (no suppression)
    rej = evaluate_holdout_gate(
        baseline_score=0.90,
        candidate_score=0.0,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        evaluator=_make_evaluator(0),
        baseline_outcomes=[True] * 7,
        candidate_outcomes=[False] * 7,
        e_alpha=0.05,
        e_p1=0.85,
    )
    assert rej.allowed is False
    assert rej.e_value_rejected is True
    assert rej.monotonic_improvement is False
    assert "e_value_regression_rejected" in rej.reasons
    assert any(r.startswith("holdout_regression:") for r in rej.reasons)
    with pytest.raises(ValueError, match="Holdout promotion gate"):
        verify_holdout_receipt(rej)

    # ACCEPT: 7 wins certifies improvement and verifies cleanly
    acc = evaluate_holdout_gate(
        baseline_score=0.0,
        candidate_score=1.0,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        evaluator=_make_evaluator(len(tasks)),
        baseline_outcomes=[False] * 7,
        candidate_outcomes=[True] * 7,
        e_alpha=0.05,
        e_p1=0.85,
        require_monotonic=True,
    )
    assert acc.allowed is True
    assert acc.e_value_certified is True
    assert acc.e_value_rejected is False
    assert acc.monotonic_improvement is True
    verified = verify_holdout_receipt(acc, require_monotonic=True)
    assert verified.receipt_sha256 == acc.receipt_sha256


def test_e_value_reject_and_accept_frontier_arena_v2() -> None:
    # REJECT: 7 losses with aggregate pass rate drop
    arena_r, tids_r = _build_arena_v2_suite(task_count=7, domain="desktop")
    for tid in tids_r:
        arena_r.record_outcome(TrialOutcome("base", "suite_desktop", tid, True, 0.01, 10.0))
        arena_r.record_outcome(TrialOutcome("cand", "suite_desktop", tid, False, 0.01, 10.0))
    rej = arena_r.evaluate_monotonic_gate("base", "cand", alpha=0.05, p1=0.85)
    assert rej["e_regression_triggered"] is True
    assert rej["regressed"] is True
    assert rej["monotonic_improvement"] is False
    assert rej["verdict"] == "REJECT_REGRESSION"
    assert rej["exit_code"] == 1
    assert "e_value_regression_rejected" in rej["critical_regressions"]
    assert "aggregate_pass_rate_drop" in rej["critical_regressions"]

    # ACCEPT: 7 wins
    arena_a, tids_a = _build_arena_v2_suite(task_count=7, domain="desktop")
    for tid in tids_a:
        arena_a.record_outcome(TrialOutcome("base", "suite_desktop", tid, False, 0.01, 10.0))
        arena_a.record_outcome(TrialOutcome("cand", "suite_desktop", tid, True, 0.01, 10.0))
    acc = arena_a.evaluate_monotonic_gate("base", "cand", alpha=0.05, p1=0.85)
    assert acc["e_improvement_certified"] is True
    assert acc["e_regression_triggered"] is False
    assert acc["regressed"] is False
    assert acc["monotonic_improvement"] is True
    assert acc["verdict"] == "MONOTONIC_IMPROVEMENT"
    assert acc["exit_code"] == 0


def test_e_value_reject_and_accept_ghost_hands_arena() -> None:
    base_r = run_ghost_hands_arena(release_tag="base")
    cand_r = run_ghost_hands_arena(release_tag="cand")

    # REJECT via 7 extra losses
    rej = compare_ghost_hands_receipts(
        base_r, cand_r, alpha=0.05, p1=0.85, extra_losses=7
    )
    assert rej.e_regression_triggered is True
    assert rej.regressed is True
    assert rej.monotonic_improvement is False
    assert rej.verdict == "REJECT_REGRESSION"
    assert rej.exit_code == EXIT_REGRESSION
    assert "e_value_regression_rejected" in rej.critical_regressions

    # ACCEPT via 7 extra wins
    acc = compare_ghost_hands_receipts(
        base_r, cand_r, alpha=0.05, p1=0.85, extra_wins=7
    )
    assert acc.e_improvement_certified is True
    assert acc.e_regression_triggered is False
    assert acc.regressed is False
    assert acc.monotonic_improvement is True
    assert acc.verdict == "MONOTONIC_IMPROVEMENT"
    assert acc.exit_code == EXIT_OK


# ---------------------------------------------------------------------------
# 4. Monotonic Regression Auto-Rejection & Counterfactual 0-FN Enforcement
# ---------------------------------------------------------------------------


def test_counterfactual_clean_and_fault_injections_auto_reject() -> None:
    clean_cf = run_headless_deterministic_counterfactual(parallel_speedup=3.5)
    assert clean_cf.ok is True
    assert clean_cf.false_positives == 0
    assert clean_cf.false_negatives == 0
    assert clean_cf.owned_pid_focus_theft_events == 0
    assert clean_cf.sequential_vs_parallel_speedup > 1.0

    base_arena = run_ghost_hands_arena(
        release_tag="base",
        counterfactual_runner=lambda: clean_cf,
    )

    # Inject 1 false negative -> both scorers auto-reject
    fn_cf = run_headless_deterministic_counterfactual(
        injected_fn_ids=["v03_hidden_primary_cta"]
    )
    fn_ab = score_counterfactual_ab_regression(clean_cf, fn_cf)
    assert fn_ab.ok is False
    assert fn_ab.critical_checks_ok is False
    assert fn_ab.regressed is True
    assert fn_ab.false_negatives >= 1
    assert "counterfactual_false_negative_detected" in fn_ab.regressions

    fn_arena = run_ghost_hands_arena(
        release_tag="cand-fn", counterfactual_runner=lambda: fn_cf
    )
    fn_cmp = compare_ghost_hands_receipts(base_arena, fn_arena)
    assert fn_cmp.critical_checks_ok is False
    assert fn_cmp.regressed is True
    assert fn_cmp.exit_code == EXIT_CRITICAL_FAIL
    assert "counterfactual_false_negative_detected" in fn_cmp.critical_regressions

    # Inject 1 false positive -> both scorers auto-reject
    fp_cf = run_headless_deterministic_counterfactual(
        injected_fp_ids=["v01_baseline_healthy"]
    )
    fp_ab = score_counterfactual_ab_regression(clean_cf, fp_cf)
    assert fp_ab.ok is False
    assert fp_ab.critical_checks_ok is False
    assert fp_ab.regressed is True
    assert fp_ab.false_positives >= 1
    assert "counterfactual_false_positive_detected" in fp_ab.regressions

    fp_arena = run_ghost_hands_arena(
        release_tag="cand-fp", counterfactual_runner=lambda: fp_cf
    )
    fp_cmp = compare_ghost_hands_receipts(base_arena, fp_arena)
    assert fp_cmp.critical_checks_ok is False
    assert fp_cmp.regressed is True
    assert fp_cmp.exit_code == EXIT_CRITICAL_FAIL

    # Inject 1 focus-theft event -> both scorers auto-reject
    ft_cf = run_headless_deterministic_counterfactual(simulated_focus_theft=1)
    ft_ab = score_counterfactual_ab_regression(clean_cf, ft_cf)
    assert ft_ab.ok is False
    assert ft_ab.critical_checks_ok is False
    assert ft_ab.regressed is True
    assert "focus_theft_or_unverified" in ft_ab.regressions

    ft_arena = run_ghost_hands_arena(
        release_tag="cand-ft", counterfactual_runner=lambda: ft_cf
    )
    ft_cmp = compare_ghost_hands_receipts(base_arena, ft_arena)
    assert ft_cmp.critical_checks_ok is False
    assert ft_cmp.regressed is True
    assert ft_cmp.exit_code == EXIT_CRITICAL_FAIL

    # Delete a variant from candidate counterfactual receipt -> both scorers auto-reject
    missing_cf_dict = clean_cf.to_dict()
    removed_id = missing_cf_dict["variants"].pop()["id"]
    miss_ab = score_counterfactual_ab_regression(clean_cf, missing_cf_dict)
    assert miss_ab.ok is False
    assert miss_ab.critical_checks_ok is False
    assert miss_ab.regressed is True
    assert f"missing_counterfactual_variant:{removed_id}" in miss_ab.regressions

    miss_arena = run_ghost_hands_arena(
        release_tag="cand-miss", counterfactual_runner=lambda: missing_cf_dict
    )
    miss_cmp = compare_ghost_hands_receipts(base_arena, miss_arena)
    assert miss_cmp.critical_checks_ok is False
    assert miss_cmp.regressed is True
    assert miss_cmp.exit_code == EXIT_CRITICAL_FAIL


def test_genuine_monotonic_improvement_pass_rate_and_speedup() -> None:
    # 1. Higher pass rate (baseline fails 1 task, candidate passes all 11)
    base_fail_one = run_ghost_hands_arena(
        release_tag="base-10of11",
        desktop_probe={"da_focus_isolation": {"foreground_stolen": True, "focus_theft_events": 1}},
    )
    cand_pass_all = run_ghost_hands_arena(release_tag="cand-11of11")
    cmp_pass = compare_ghost_hands_receipts(base_fail_one, cand_pass_all)
    assert cmp_pass.critical_checks_ok is True
    assert cmp_pass.regressed is False
    assert cmp_pass.monotonic_improvement is True
    assert cmp_pass.verdict == "MONOTONIC_IMPROVEMENT"
    assert cmp_pass.exit_code == EXIT_OK

    # 2. Faster parallel speedup (2.0 -> 4.0) with zero regressions
    cf_slow = run_headless_deterministic_counterfactual(parallel_speedup=2.0)
    cf_fast = run_headless_deterministic_counterfactual(parallel_speedup=4.0)
    ab_fast = score_counterfactual_ab_regression(cf_slow, cf_fast)
    assert ab_fast.ok is True
    assert ab_fast.regressed is False
    assert ab_fast.monotonic_improvement is True

    base_slow = run_ghost_hands_arena(
        release_tag="base-2x", counterfactual_runner=lambda: cf_slow
    )
    cand_fast = run_ghost_hands_arena(
        release_tag="cand-4x", counterfactual_runner=lambda: cf_fast
    )
    cmp_fast = compare_ghost_hands_receipts(base_slow, cand_fast)
    assert cmp_fast.critical_checks_ok is True
    assert cmp_fast.regressed is False
    assert cmp_fast.monotonic_improvement is True
    assert cmp_fast.verdict == "MONOTONIC_IMPROVEMENT"
    assert cmp_fast.exit_code == EXIT_OK


# ---------------------------------------------------------------------------
# 5. Eval Firewall Anti-Leakage Detection
# ---------------------------------------------------------------------------


def test_scan_holdout_leakage_catches_canaries_rubrics_paths_and_secrets() -> None:
    canary = "FRACTALPUS-CANARY-9F8E7D"
    b64_std = base64.b64encode(canary.encode("utf-8")).decode("ascii")
    b64_url = base64.urlsafe_b64encode(canary.encode("utf-8")).decode("ascii").rstrip("=")

    # Clean receipt passes
    clean_receipt = run_ghost_hands_arena(release_tag="clean-fw")
    assert scan_holdout_leakage(
        clean_receipt.to_dict(), holdout_canaries=[canary], check_privacy=True
    ).clean is True

    # Exact canary
    rep_exact = scan_holdout_leakage({"note": f"leaked {canary} here"}, holdout_canaries=[canary])
    assert rep_exact.clean is False
    assert any(canary in x for x in rep_exact.canary_leaks)

    # Case-insensitive canary
    rep_case = scan_holdout_leakage({"note": f"prefix {canary.lower()} suffix"}, holdout_canaries=[canary])
    assert rep_case.clean is False
    assert rep_case.canary_leaks

    # Base64-encoded canary (standard and URL-safe unpadded)
    rep_b64 = scan_holdout_leakage({"blob": b64_std}, holdout_canaries=[canary])
    assert rep_b64.clean is False
    assert rep_b64.canary_leaks

    rep_b64_url = scan_holdout_leakage({"blob": b64_url}, holdout_canaries=[canary])
    assert rep_b64_url.clean is False
    assert rep_b64_url.canary_leaks

    # Nested forbidden rubric keys
    for key in ("witness_solution", "scoring_criteria", "contamination_canary", "expected_behavior", "counterexample"):
        rep_key = scan_holdout_leakage({"outer": {"inner": {key: "redacted"}}})
        assert rep_key.clean is False
        assert any(key in f for f in rep_key.forbidden_field_leaks)

    # Dynamically constructed Windows/POSIX paths, email, and secret token
    win_path = "C:" + "\\Users\\" + "alice\\workspace\\secret.txt"
    posix_path = "/" + "home/" + "alice/workspace/secret.txt"
    email_addr = "alice" + "@" + "example.org"
    fake_tok = "ghp" + "_" + ("A" * 20)

    rep_priv = scan_holdout_leakage(
        {"w": win_path, "p": posix_path, "e": email_addr, "s": fake_tok},
        check_privacy=True,
    )
    assert rep_priv.clean is False
    codes = {f.code for f in rep_priv.privacy_findings}
    assert "windows_drive_path" in codes
    assert "posix_home_path" in codes
    assert "email_detected" in codes
    assert "secret_gh_token" in codes


def test_verify_and_compare_reject_contaminated_and_tampered_receipts() -> None:
    canary = "ULTRA-SECRET-HOLDOUT-CANARY-42"
    base_r = run_ghost_hands_arena(release_tag="base")

    # Contaminated candidate (re-hashed so digest itself is valid)
    contam_dict = run_ghost_hands_arena(release_tag="cand").to_dict()
    contam_dict["domains"][DOMAIN_NATIVE_DESKTOP]["metrics"]["leaked_note"] = canary
    contam_dict = _resign_arena_receipt(contam_dict)

    with pytest.raises(ValueError, match="receipt_leakage_detected"):
        verify_ghost_hands_receipt(contam_dict, holdout_canaries=[canary])

    cmp_leak = compare_ghost_hands_receipts(base_r, contam_dict, holdout_canaries=[canary])
    assert cmp_leak.exit_code == EXIT_LEAKAGE
    assert cmp_leak.verdict == "REJECT_LEAKAGE"
    assert cmp_leak.regressed is True
    assert cmp_leak.critical_checks_ok is False
    assert cmp_leak.leakage_findings

    # Tampered receipt (hash mismatch)
    tampered_dict = run_ghost_hands_arena(release_tag="cand-tamper").to_dict()
    tampered_dict["aggregate_pass_rate"] = 0.999999
    cmp_tamper = compare_ghost_hands_receipts(base_r, tampered_dict)
    assert cmp_tamper.exit_code == EXIT_LEAKAGE
    assert cmp_tamper.verdict == "REJECT_LEAKAGE"
    assert cmp_tamper.regressed is True
    assert cmp_tamper.critical_checks_ok is False


# ---------------------------------------------------------------------------
# 6. Production Borax Bridge (holdout_gate.evaluate_ghost_hands_holdout)
# ---------------------------------------------------------------------------


def test_borax_bridge_clean_hmac_and_default_autorun() -> None:
    secret_key = "borax-bridge-hmac-test-key"
    expected_sha = compute_holdout_sha256(HOLDOUT_PACK)

    holdout_r, cmp_r = evaluate_ghost_hands_holdout(
        None,
        None,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        expected_holdout_sha256=expected_sha,
        secret_key=secret_key,
    )
    assert isinstance(cmp_r, GhostHandsComparisonReceipt)
    assert holdout_r.allowed is True
    assert holdout_r.action == "allow"
    assert holdout_r.critical_checks_ok is True
    assert holdout_r.execution_mode == "evaluated"
    assert holdout_r.executed_tasks_count == 11
    assert holdout_r.hmac_signature is not None

    verified = verify_holdout_receipt(
        holdout_r, holdout_pack_path=HOLDOUT_PACK, secret_key=secret_key
    )
    assert verified.receipt_sha256 == holdout_r.receipt_sha256

    with pytest.raises(ValueError, match="holdout_receipt_hmac_invalid"):
        verify_holdout_receipt(holdout_r, secret_key="wrong-key")


def test_borax_bridge_require_monotonic_gain_vs_equal() -> None:
    # Equal run rejected when require_monotonic=True
    base_eq = run_ghost_hands_arena(release_tag="eq-base")
    cand_eq = run_ghost_hands_arena(release_tag="eq-cand")
    hr_eq, cmp_eq = evaluate_ghost_hands_holdout(
        base_eq,
        cand_eq,
        holdout_pack_path=HOLDOUT_PACK,
        require_monotonic=True,
    )
    assert hr_eq.allowed is False
    assert hr_eq.action == "auto_revert"
    assert "monotonic_improvement_required" in hr_eq.reasons
    assert cmp_eq.monotonic_improvement is False

    # Monotonic speedup gain (2.0 -> 4.0) allowed when require_monotonic=True
    cf_slow = run_headless_deterministic_counterfactual(parallel_speedup=2.0)
    cf_fast = run_headless_deterministic_counterfactual(parallel_speedup=4.0)
    base_slow = run_ghost_hands_arena(
        release_tag="slow", counterfactual_runner=lambda: cf_slow
    )
    cand_fast = run_ghost_hands_arena(
        release_tag="fast", counterfactual_runner=lambda: cf_fast
    )
    hr_speed, cmp_speed = evaluate_ghost_hands_holdout(
        base_slow,
        cand_fast,
        holdout_pack_path=HOLDOUT_PACK,
        require_monotonic=True,
    )
    assert hr_speed.allowed is True
    assert hr_speed.monotonic_improvement is True
    assert cmp_speed.monotonic_improvement is True
    verify_holdout_receipt(hr_speed, require_monotonic=True)

    # Certified extra_wins=7 allowed when require_monotonic=True
    hr_wins, cmp_wins = evaluate_ghost_hands_holdout(
        base_eq,
        cand_eq,
        holdout_pack_path=HOLDOUT_PACK,
        require_monotonic=True,
        extra_wins=7,
    )
    assert hr_wins.allowed is True
    assert hr_wins.e_value_certified is True
    assert cmp_wins.e_improvement_certified is True
    verify_holdout_receipt(hr_wins, require_monotonic=True)


def test_borax_bridge_fail_closed_matrix() -> None:
    base_r = run_ghost_hands_arena(release_tag="base")
    cand_r = run_ghost_hands_arena(release_tag="cand")

    # 1. Critical failure
    cand_crit = run_ghost_hands_arena(
        release_tag="cand-crit",
        desktop_probe={"da_desktop_cleanup": {"leaked_handles": 2}},
    )
    hr_crit, _ = evaluate_ghost_hands_holdout(
        base_r, cand_crit, holdout_pack_path=HOLDOUT_PACK
    )
    assert hr_crit.allowed is False
    assert hr_crit.action == "auto_revert"
    assert hr_crit.critical_checks_ok is False
    with pytest.raises(ValueError):
        verify_holdout_receipt(hr_crit)

    # 2. E-value rejection (extra_losses=7)
    hr_eval, _ = evaluate_ghost_hands_holdout(
        base_r, cand_r, holdout_pack_path=HOLDOUT_PACK, extra_losses=7
    )
    assert hr_eval.allowed is False
    assert hr_eval.action == "auto_revert"
    assert hr_eval.e_value_rejected is True
    assert "e_value_regression_rejected" in hr_eval.reasons
    with pytest.raises(ValueError):
        verify_holdout_receipt(hr_eval)

    # 3. Canary leakage
    canary = "BRIDGE-CANARY-TOKEN-77"
    leaked_dict = cand_r.to_dict()
    leaked_dict["domains"][DOMAIN_MULTI_TAB_BROWSER]["metrics"]["canary_leak"] = canary
    leaked_dict = _resign_arena_receipt(leaked_dict)
    hr_leak, _ = evaluate_ghost_hands_holdout(
        base_r,
        leaked_dict,
        holdout_pack_path=HOLDOUT_PACK,
        holdout_canaries=[canary],
    )
    assert hr_leak.allowed is False
    assert hr_leak.action == "auto_revert"
    assert "ghost_hands_leakage_detected" in hr_leak.reasons
    assert hr_leak.executed_tasks_count == 0
    with pytest.raises(ValueError):
        verify_holdout_receipt(hr_leak)

    # 4. expected_holdout_sha256 mismatch
    hr_sha, _ = evaluate_ghost_hands_holdout(
        base_r,
        cand_r,
        holdout_pack_path=HOLDOUT_PACK,
        expected_holdout_sha256="0" * 64,
    )
    assert hr_sha.allowed is False
    assert hr_sha.action == "auto_revert"
    assert "holdout_sha256_mismatch" in hr_sha.reasons
    with pytest.raises(ValueError):
        verify_holdout_receipt(hr_sha)

    # 5. astra_passed=False
    hr_astra, _ = evaluate_ghost_hands_holdout(
        base_r,
        cand_r,
        holdout_pack_path=HOLDOUT_PACK,
        astra_passed=False,
    )
    assert hr_astra.allowed is False
    assert hr_astra.action == "auto_revert"
    assert "pass1_astra_failed" in hr_astra.reasons
    with pytest.raises(ValueError):
        verify_holdout_receipt(hr_astra)

    # 6. Invalid action_on_fail raises ValueError
    with pytest.raises(ValueError):
        evaluate_ghost_hands_holdout(
            base_r, cand_r, holdout_pack_path=HOLDOUT_PACK, action_on_fail="ignore"
        )
