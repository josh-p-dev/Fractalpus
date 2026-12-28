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
        "toolName": "edit_file",
        "toolInput": {"Path": str(ws / "src" / "only_one.py")},
    }
    assert plan_contract_gate._resolve_wave_kind(payload, ws) == "multi_lane"

    # End-to-end PreToolUse must deny (Tier-2 contract required) rather than allow Tier-1
    deny = plan_contract_gate.evaluate_pre_tool_use(payload)
    assert deny is not None
    assert deny["decision"] == "deny"
    assert plan_contract_gate.REASON_CONTRACT_MISSING in deny["reason"]


def test_plan_contract_gate_non_mapping_card_and_envelope_error_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path
    cid = "44444444-4444-4444-4444-444444444444"
    shifts_dir = ws / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    (shifts_dir / f"{cid}.json").write_text('["not", "a", "mapping"]', encoding="utf-8")

    payload = {"cwd": str(ws), "conversationId": cid}
    assert plan_contract_gate._resolve_wave_kind(payload, ws) == "multi_lane"

    # Unexpected exception from _load_hook_envelope must also fail closed
    def _boom():
        raise RuntimeError("envelope exploded")

    monkeypatch.setattr(plan_contract_gate, "_load_hook_envelope", _boom)
    assert plan_contract_gate._resolve_wave_kind({"cwd": str(ws)}, ws) == "multi_lane"
