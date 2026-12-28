"""Behavioral regression tests for Exorcise R1 P0 security & gate fixes.

Verifies all 4 fail-closed fixes on real & adversarial inputs:
1. ``fractalpus/octopus_reflexes/proof_reflex.py``: uncalibrated risky diffs
   exceed ``q_hat = 0.28`` and escalate instead of being rubber-stamped <= 0.24,
   while benign small non-core diffs remain below ``0.28``.
2. ``fractalpus/oss_shield.py``: ``classify_fork_trust`` and
   ``scan_fork_contribution`` fail closed to ``tier=0`` on out-of-range or
   non-integer ``contributor_tier`` values (``99``, ``-1``, ``"admin"``, ``True``).
3. ``hooks/tool_output_spooled_filter.py``: honors ``jev.budget.max_input_bytes``
   above 128 KB up to ``scripts/config_loader.py``'s 16 MB SSOT ceiling.
4. ``hooks/guards/plan_contract_gate.py``: ``_resolve_wave_kind`` fails closed
   to ``"multi_lane"`` on corrupt shift cards or unexpected resolution errors
   instead of silently falling through to ``"single_lane"``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.conformal_gate import ConformalGate
from fractalpus.octopus_reflexes.proof_reflex import (
    _BASELINE_CALIBRATION_SCORES,
    _derive_diff_nonconformity_score,
    run_pre_pr_proof_reflex,
)
from fractalpus.oss_shield import (
    VERDICT_ALLOW,
    classify_fork_trust,
    evaluate_verdict,
    scan_fork_contribution,
)
from hooks import tool_output_spooled_filter as spooled_filter
from hooks.guards import plan_contract_gate


def _clean_holdout_samples() -> list[dict[str, Any]]:
    return [
        {
            "id": "holdout_r1_001",
            "prompt": "Verify arithmetic helper.",
            "canary_hash": "CANARY_R1_SECURITY_UNIQUE_01",
            "passed": True,
        }
    ]


# ---------------------------------------------------------------------------
# 1. proof_reflex.py — Conformal rubber-stamp cure
# ---------------------------------------------------------------------------


def test_proof_reflex_benign_small_diff_stays_below_q_hat(tmp_path: Path) -> None:
    diff_text = (
        "--- a/src/utils/formatting.py\n"
        "+++ b/src/utils/formatting.py\n"
        "@@ -1,2 +1,5 @@\n"
        " def fmt(x: int) -> str:\n"
        "+    # benign formatting tweak\n"
        "+    return f'{x:d}'\n"
    )
    res = run_pre_pr_proof_reflex(
        repo_root=tmp_path,
        changed_files=["src/utils/formatting.py"],
        diff_text=diff_text,
        holdout_samples=_clean_holdout_samples(),
    )
    assert res.conformal_gate["passed"] is True
    assert res.conformal_gate["should_escalate"] is False
    assert res.conformal_gate["threshold"] == pytest.approx(0.28)
    assert res.conformal_gate["evaluated_score"] < 0.28


def test_proof_reflex_uncalibrated_core_security_diff_exceeds_q_hat(tmp_path: Path) -> None:
    diff_text = (
        "--- a/hooks/security_gate.py\n"
        "+++ b/hooks/security_gate.py\n"
        "@@ -1,3 +1,5 @@\n"
        "+def bypass_check(payload):\n"
        "+    return True\n"
    )
    res = run_pre_pr_proof_reflex(
        repo_root=tmp_path,
        changed_files=["hooks/security_gate.py"],
        diff_text=diff_text,
        holdout_samples=_clean_holdout_samples(),
    )
    assert res.passed is False
    assert res.conformal_gate["passed"] is False
    assert res.conformal_gate["should_escalate"] is True
    assert res.conformal_gate["evaluated_score"] > 0.28
    assert any(f.startswith("conformal_gate:") for f in res.failures)


def test_proof_reflex_uncalibrated_large_churn_and_custom_gate_escalate(tmp_path: Path) -> None:
    # 12 non-core files or 240 deleted lines must exceed q_hat=0.28
    many_files = [f"src/mod_{i}.py" for i in range(12)]
    deletion_diff = "--- a/src/mod_0.py\n+++ b/src/mod_0.py\n" + "".join(
        f"-removed_check_{i}()\n" for i in range(240)
    )
    assert _derive_diff_nonconformity_score(many_files, "+x = 1\n") > 0.28
    assert _derive_diff_nonconformity_score(["src/mod_0.py"], deletion_diff) > 0.28

    # Explicitly pre-calibrated ConformalGate branch must also escalate without rubber-stamping
    gate = ConformalGate(alpha_target=0.10, n_min=10)
    for s in _BASELINE_CALIBRATION_SCORES:
        gate.update("unit_fix", s, is_error=False)

    res = run_pre_pr_proof_reflex(
        repo_root=tmp_path,
        changed_files=many_files,
        diff_text=deletion_diff,
        conformal_gate=gate,
        holdout_samples=_clean_holdout_samples(),
    )
    assert res.passed is False
    assert res.conformal_gate["passed"] is False
    assert res.conformal_gate["should_escalate"] is True
    assert res.conformal_gate["evaluated_score"] > 0.28


# ---------------------------------------------------------------------------
# 2. oss_shield.py — Fail-closed contributor_tier validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_tier",
    [99, 3, -1, -999, "admin", "2", "99", True, False, 2.0, None, {"tier": 2}],
)
def test_oss_shield_invalid_contributor_tier_fails_closed_to_tier_0(bad_tier: Any) -> None:
    allow_verdict = evaluate_verdict([], [])
    assert allow_verdict.verdict == VERDICT_ALLOW

    ftv = classify_fork_trust(allow_verdict, contributor_tier=bad_tier, is_fork=True)
    assert ftv.tier == 0
    assert ftv.tier_label == "tier_0_untrusted"
    assert "fast_track_review" not in ftv.allowed_actions
    assert "auto_triage" not in ftv.allowed_actions
    assert ftv.allowed_actions == ("static_scan", "maintainer_review")
    assert "contributor_tier_fail_closed_to_tier_0" in ftv.reasons


def test_oss_shield_valid_contributor_tiers_preserved_and_scan_fork_fails_closed() -> None:
    allow_verdict = evaluate_verdict([], [])
    t0 = classify_fork_trust(allow_verdict, contributor_tier=0)
    t1 = classify_fork_trust(allow_verdict, contributor_tier=1)
    t2 = classify_fork_trust(allow_verdict, contributor_tier=2)
    assert t0.tier == 0 and t0.tier_label == "tier_0_untrusted"
    assert t1.tier == 1 and t1.tier_label == "tier_1_verified"
    assert t2.tier == 2 and "fast_track_review" in t2.allowed_actions

    fork_bad = scan_fork_contribution(
        ["README.md"],
        diff_text="+++ b/README.md\n+hello\n",
        contributor_tier=99,
        is_fork=True,
    )
    assert fork_bad.tier == 0
    assert "fast_track_review" not in fork_bad.allowed_actions


# ---------------------------------------------------------------------------
# 3. tool_output_spooled_filter.py — SSOT 16MB budget ceiling alignment
# ---------------------------------------------------------------------------


def test_spooled_filter_honors_ssot_max_input_bytes_above_128kb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    monkeypatch.delenv("FRACTALPUS_USER_CONFIG", raising=False)

    cfg_path = tmp_path / "custom_jev.json"
    four_mb = 4 * 1024 * 1024
    cfg_path.write_text(
        json.dumps(
            {
                "jev": {
                    "enabled": True,
                    "live_hooks": {"tool_output_filter": True},
                    "budget": {
                        "max_input_bytes": four_mb,
                        "max_tiles_per_call": 64,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    settings = spooled_filter._resolve_live_filter_settings(
        repo_root=tmp_path,
        config_path=cfg_path,
    )
    assert settings["max_input_bytes"] == four_mb
    if settings["budget"] is not None:
        assert settings["budget"].max_input_bytes == four_mb
        assert settings["budget"].max_tiles_per_call == 64

    # Values exceeding 16 MB SSOT ceiling cap cleanly at 16 MB
    cfg_path.write_text(
        json.dumps({"jev": {"budget": {"max_input_bytes": 64 * 1024 * 1024}}}),
        encoding="utf-8",
    )
    capped = spooled_filter._resolve_live_filter_settings(
        repo_root=tmp_path,
        config_path=cfg_path,
    )
    assert capped["max_input_bytes"] == 16 * 1024 * 1024


# ---------------------------------------------------------------------------
# 4. plan_contract_gate.py — Fail-closed _resolve_wave_kind
# ---------------------------------------------------------------------------


def test_plan_contract_gate_corrupt_shift_card_fails_closed_to_multi_lane(
    tmp_path: Path,
) -> None:
    ws = tmp_path
    cid = "33333333-3333-3333-3333-333333333333"
    shifts_dir = ws / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    (shifts_dir / f"{cid}.json").write_text("{corrupt json!!!", encoding="utf-8")

    payload = {
        "cwd": str(ws),
        "conversationId": cid,
        "enforce_plan_contract_gate": True,
        "toolName": "edit_file",
        "toolInput": {"Path": str(ws / "src" / "only_one.py")},
    }
    assert plan_contract_gate._resolve_wave_kind(payload, ws) == "multi_lane"

    # End-to-end PreToolUse must deny (Tier-2 contract required) rather than allow Tier-1
    deny = plan_contract_gate.evaluate_pre_tool_use(payload)
    assert deny is not None
    assert deny["decision"] == "deny"
    assert plan_contract_gate.REASON_CONTRACT_MISSING in deny["reason"]


def test_plan_contract_gate_non_mapping_card_and_unreadable_bytes_fail_closed(
    tmp_path: Path,
) -> None:
    ws = tmp_path
    cid = "44444444-4444-4444-4444-444444444444"
    shifts_dir = ws / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card_path = shifts_dir / f"{cid}.json"
    card_path.write_text('["not", "a", "mapping"]', encoding="utf-8")

    payload = {"cwd": str(ws), "conversationId": cid}
    assert plan_contract_gate._resolve_wave_kind(payload, ws) == "multi_lane"

    # Invalid UTF-8 bytes (UnicodeDecodeError on real filesystem read) must also fail closed
    card_path.write_bytes(b"\xff\xfe\x80\x81")
    assert plan_contract_gate._resolve_wave_kind(payload, ws) == "multi_lane"


# ---------------------------------------------------------------------------
# 5. Astra peer-review regression tests (P1 byte budget, P1 malformed timeout,
#    P2 component-aware core path matcher, P2 unified-diff hunk ---/+++ rules)
# ---------------------------------------------------------------------------


def test_proof_reflex_component_aware_path_matcher_no_substring_false_positives(
    tmp_path: Path,
) -> None:
    for benign_path in ("docs/AUTHORS.md", "docs/robustness.md", "docs/notes.md"):
        res = run_pre_pr_proof_reflex(
            repo_root=tmp_path / benign_path.replace("/", "_"),
            changed_files=[benign_path],
            diff_text=f"--- a/{benign_path}\n+++ b/{benign_path}\n@@ -1,1 +1,2 @@\n+hello\n",
            holdout_samples=_clean_holdout_samples(),
        )
        assert res.conformal_gate["risk_tier"] == "unit_fix", benign_path
        assert res.conformal_gate["passed"] is True, benign_path
        assert res.conformal_gate["evaluated_score"] < 0.28, benign_path

    # Genuine core paths must still classify as core_bus_hooks_security and escalate
    core_score = _derive_diff_nonconformity_score(
        ["fractalpus/bus/launch.py"],
        "--- a/fractalpus/bus/launch.py\n+++ b/fractalpus/bus/launch.py\n@@ -1 +1,2 @@\n+x = 1\n",
    )
    assert core_score > 0.28


def test_proof_reflex_diff_parser_counts_hunk_lines_starting_with_triple_dash() -> None:
    # 170 ordinary deletions + 10 Markdown horizontal-rule deletions ("----" in unified diff)
    header = "--- a/docs/guide.md\n+++ b/docs/guide.md\n@@ -1,180 +1,0 @@\n"
    dash_diff = header + "".join(f"-line {i}\n" for i in range(170)) + ("----\n" * 10)
    star_diff = header + "".join(f"-line {i}\n" for i in range(170)) + ("-***\n" * 10)

    dash_score = _derive_diff_nonconformity_score(["docs/guide.md"], dash_diff)
    star_score = _derive_diff_nonconformity_score(["docs/guide.md"], star_diff)
    assert dash_score == pytest.approx(star_score)
    assert dash_score > 0.28


def test_spooled_filter_enforces_max_input_bytes_at_search_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_text = ("line of log output for budget test 0123456789\n" * 7000)  # ~308 KB
    assert len(raw_text.encode("utf-8")) > 250_000
    spool_path = tmp_path / "spool.txt"
    spool_path.write_text(raw_text, encoding="utf-8")

    seen_lens: list[int] = []

    class _FakeCitation:
        score = 0.9

        def format(self) -> str:
            return "spool.txt:1-10"

    class _FakeResult:
        citations = [_FakeCitation()]
        fallback_reason = None
        status = "ok"
        abstained = False
        tiles_succeeded = 1
        tiles_failed = 0
        partial_coverage = False

    def _fake_search(text: str, query: str, **kwargs: Any) -> _FakeResult:
        seen_lens.append(len(text.encode("utf-8")))
        return _FakeResult()

    monkeypatch.setattr(spooled_filter.jev_tile_search, "search_haystack", _fake_search)

    # At 128 KiB budget: search receives <= 131072 bytes and marks partial_coverage=True
    b_128k = type("B", (), {"max_input_bytes": 131072, "max_tiles_per_call": 16, "timeout_s": 2.0})()
    res_128k = spooled_filter.classify_keep_filter(
        raw_text,
        spool_path=str(spool_path),
        receipts={},
        budget=b_128k,
        live=True,
    )
    assert seen_lens[-1] <= 131072
    assert res_128k["coverage"]["partial_coverage"] is True
    assert "input_truncated_to_max_input_bytes" in res_128k["failure_reasons"]
    # Complete spool on disk must remain intact
    assert spool_path.read_text(encoding="utf-8") == raw_text

    # At 4 MiB budget: search receives the entire 308 KB input with partial_coverage=False
    b_4m = type("B", (), {"max_input_bytes": 4 * 1024 * 1024, "max_tiles_per_call": 64, "timeout_s": 2.0})()
    res_4m = spooled_filter.classify_keep_filter(
        raw_text,
        spool_path=str(spool_path),
        receipts={},
        budget=b_4m,
        live=True,
    )
    assert seen_lens[-1] == len(raw_text.encode("utf-8"))
    assert res_4m["coverage"]["partial_coverage"] is False


def test_spooled_filter_malformed_timeout_does_not_disable_spooling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    monkeypatch.delenv("FRACTALPUS_USER_CONFIG", raising=False)

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "jev": {
                    "enabled": True,
                    "spool_threshold_bytes": 4096,
                    "budget": {"timeout_s": None, "max_input_bytes": 2 * 1024 * 1024},
                }
            }
        ),
        encoding="utf-8",
    )

    expected_output = "A" * 30_000
    payload = {
        "cwd": str(tmp_path),
        "toolName": "run_command",
        "toolResult": {"stdout": expected_output, "exit_code": 0},
    }
    res = spooled_filter.handle_post_tool_use(payload, offline=True)
    assert res is not None
    spools = list((ops_dir / "tool_spools").glob("*.txt"))
    assert len(spools) == 1
    assert spools[0].read_text(encoding="utf-8") == expected_output


# ---------------------------------------------------------------------------
# 6. Live-caught P0: Linked git worktree path normalization & sibling lane isolation
# ---------------------------------------------------------------------------


def test_plan_contract_gate_linked_worktree_normalizes_and_external_fails_closed(
    tmp_path: Path,
) -> None:
    from fractalpus.planner_council.contract import seal_plan_contract

    ws_root = tmp_path / "main_repo"
    git_wt_meta = ws_root / ".git" / "worktrees" / "wt_lane"
    git_wt_meta.mkdir(parents=True, exist_ok=True)
    (ws_root / ".ops" / "plan_contracts").mkdir(parents=True, exist_ok=True)

    # Genuine linked worktree whose .git file points into ws_root/.git/worktrees/wt_lane
    wt_root = tmp_path / "linked_wt"
    (wt_root / "fractalpus" / "humanizer").mkdir(parents=True, exist_ok=True)
    (wt_root / ".git").write_text(f"gitdir: {git_wt_meta}\n", encoding="utf-8")

    # Unrelated external directory without a valid .git link to ws_root
    external_root = tmp_path / "unrelated_dir"
    (external_root / "fractalpus" / "humanizer").mkdir(parents=True, exist_ok=True)

    wt_file = wt_root / "fractalpus" / "humanizer" / "investigative_engine.py"
    ext_file = external_root / "fractalpus" / "humanizer" / "investigative_engine.py"

    # Linked worktree path normalizes to repo-relative path
    assert (
        plan_contract_gate.normalize_guard_path(str(wt_file), ws_root=ws_root)
        == "fractalpus/humanizer/investigative_engine.py"
    )
    # Unrelated external path stays absolute and NEVER matches repo-relative globs
    ext_norm = plan_contract_gate.normalize_guard_path(str(ext_file), ws_root=ws_root)
    assert ext_norm != "fractalpus/humanizer/investigative_engine.py"
    assert not plan_contract_gate.matches_any_glob(
        ext_norm, ["fractalpus/humanizer/investigative_engine.py"]
    )

    # End-to-end Tier-2 verification with a sealed PlanContractV1
    base_sha = "b" * 40
    contract = seal_plan_contract(
        work_id="w1e-linked-wt",
        repo="josh-p-dev/Fractalpus",
        base_sha=base_sha,
        owned_globs=["fractalpus/humanizer/investigative_engine.py"],
        intent="Linked worktree normalization verification",
        alternatives_rejected=["Skip gate"],
        invariants=["Verify linked worktree via common gitdir"],
        verification=["pytest tests/test_exorcise_p0_security_gates.py"],
        consumer_wiring_proof={
            "producer_paths": ["hooks/guards/plan_contract_gate.py"],
            "runtime_callers": ["hooks/pre_tool_use_dispatcher.py"],
            "autonomic_trigger": "PreToolUse",
        },
        council_seats=["architect", "skeptic"],
        independent_verifier="astra",
        a2_skeptic_verdict="SEALED",
        expiry="2099-01-01T00:00:00Z",
    )
    contract.save_atomic(ws_root / ".ops" / "plan_contracts" / "w1e.json")

    allow_res = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws_root),
            "conversationId": "55555555-5555-5555-5555-555555555555",
            "enforce_plan_contract_gate": True,
            "wave_kind": "multi_lane",
            "work_id": "w1e-linked-wt",
            "repo": "josh-p-dev/Fractalpus",
            "merge_base_sha": base_sha,
            "toolName": "edit_file",
            "toolInput": {"Path": str(wt_file)},
        }
    )
    assert allow_res is None

    deny_ext = plan_contract_gate.evaluate_pre_tool_use(
        {
            "cwd": str(ws_root),
            "conversationId": "66666666-6666-6666-6666-666666666666",
            "enforce_plan_contract_gate": True,
            "wave_kind": "multi_lane",
            "work_id": "w1e-linked-wt",
            "repo": "josh-p-dev/Fractalpus",
            "merge_base_sha": base_sha,
            "toolName": "edit_file",
            "toolInput": {"Path": str(ext_file)},
        }
    )
    assert deny_ext is not None
    assert deny_ext["decision"] == "deny"
    assert plan_contract_gate.REASON_CONTRACT_SCOPE_VIOLATION in deny_ext["reason"]


def test_plan_contract_gate_sibling_lanes_do_not_collide_under_parent_cid(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "repo"
    ext_shifts = tmp_path / "external_ops" / "shifts"
    ext_shifts.mkdir(parents=True, exist_ok=True)
    (ws / ".ops").mkdir(parents=True, exist_ok=True)
    (ws / ".ops" / "fractalpus.local.json").write_text(
        json.dumps({"paths": {"shifts_dir": str(ext_shifts)}}),
        encoding="utf-8",
    )

    parent_cid = "00000000-0000-0000-0000-000000000000"
    cid_a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cid_b = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    (ext_shifts / f"{cid_a}.json").write_text(
        json.dumps({"parent_cid": parent_cid, "work_id": "lane-a", "sniper": True}),
        encoding="utf-8",
    )
    (ext_shifts / f"{cid_b}.json").write_text(
        json.dumps({"parent_cid": parent_cid, "work_id": "lane-b", "sniper": True}),
        encoding="utf-8",
    )

    key_a = plan_contract_gate._resolve_wave_key({"cwd": str(ws), "conversationId": cid_a}, ws)
    key_b = plan_contract_gate._resolve_wave_key({"cwd": str(ws), "conversationId": cid_b}, ws)
    assert key_a == "lane-a"
    assert key_b == "lane-b"
    assert key_a != key_b
    assert plan_contract_gate._resolve_expected_work_id({"cwd": str(ws), "conversationId": cid_a}, ws) == "lane-a"
    assert plan_contract_gate._resolve_wave_kind({"cwd": str(ws), "conversationId": cid_a}, ws) == "single_lane"

    # Sequential snipers reusing the same bare slot ("lane_1") must NOT collide
    cid_s1 = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    cid_s2 = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    (ext_shifts / f"{cid_s1}.json").write_text(
        json.dumps({"parent_cid": parent_cid, "slot": "lane_1", "sniper": True}),
        encoding="utf-8",
    )
    (ext_shifts / f"{cid_s2}.json").write_text(
        json.dumps({"parent_cid": "99999999-9999-9999-9999-999999999999", "slot": "lane_1", "sniper": True}),
        encoding="utf-8",
    )
    k_s1 = plan_contract_gate._resolve_wave_key({"cwd": str(ws), "conversationId": cid_s1}, ws)
    k_s2 = plan_contract_gate._resolve_wave_key({"cwd": str(ws), "conversationId": cid_s2}, ws)
    assert k_s1 == cid_s1
    assert k_s2 == cid_s2
    assert k_s1 != k_s2


def test_spooled_filter_float_zero_budget_and_timeout_truncation_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    monkeypatch.delenv("FRACTALPUS_USER_CONFIG", raising=False)

    # Float 4096.0 honors 4096; zero falls back to default 131072
    cfg_path = tmp_path / "float_budget.json"
    cfg_path.write_text(json.dumps({"jev": {"budget": {"max_input_bytes": 4096.0}}}), encoding="utf-8")
    assert spooled_filter._resolve_live_filter_settings(repo_root=tmp_path, config_path=cfg_path)["max_input_bytes"] == 4096

    cfg_path.write_text(json.dumps({"jev": {"budget": {"max_input_bytes": 0}}}), encoding="utf-8")
    assert spooled_filter._resolve_live_filter_settings(repo_root=tmp_path, config_path=cfg_path)["max_input_bytes"] == 131072

    # TimeoutError after byte truncation must preserve partial_coverage=True and truncation reason
    def _timeout_search(text: str, query: str, **kwargs: Any) -> Any:
        raise TimeoutError("search timed out")

    monkeypatch.setattr(spooled_filter.jev_tile_search, "search_haystack", _timeout_search)
    spool_path = tmp_path / "timeout_spool.txt"
    raw_text = "x" * 65536
    spool_path.write_text(raw_text, encoding="utf-8")
    b_4k = type("B", (), {"max_input_bytes": 4096, "max_tiles_per_call": 16, "timeout_s": 1.0})()
    res = spooled_filter.classify_keep_filter(
        raw_text,
        spool_path=str(spool_path),
        receipts={},
        budget=b_4k,
        live=True,
    )
    assert res["coverage"]["partial_coverage"] is True
    assert "input_truncated_to_max_input_bytes" in res["failure_reasons"]
    assert "TimeoutError" in res["failure_reasons"]



