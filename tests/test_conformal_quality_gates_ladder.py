"""Behavioral tests for conformal risk-adaptive quality gates, native dispatch, and T12 obligations."""

from __future__ import annotations

import json
import math
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from fractalpus.bon_mav.verifier import verify_diff
from fractalpus.conformal_gate import ConformalGate, compute_conformal_interval_checked, dispatch_native_quality_gate
from fractalpus.native_cutover.manifest import SHA256SUMS_FILENAME
from fractalpus.octopus_reflexes import proof_reflex
from fractalpus.octopus_reflexes.proof_reflex import run_pre_pr_proof_reflex, validate_verification_obligation
from hooks.guards import GuardContext
from hooks.guards.octopus_quality_reflex_guard import check_octopus_quality_reflex, evaluate_pre_tool_use


def _calibrated_gate(tier: str = "unit_fix") -> ConformalGate:
    gate = ConformalGate(alpha_target=0.10, n_min=10)
    for score in (0.05, 0.08, 0.10, 0.12, 0.15, 0.18, 0.20, 0.22, 0.25, 0.30):
        gate.update(tier, score, is_error=False)
    return gate


def _valid_obligation(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "claim": "Fixes empty-list crash in parser",
        "base_sha": "abcdef1",
        "head_sha": "1234567abcdef",
        "failure_fingerprint": "IndexError:parser.py:42",
        "reproduction_command": "pytest tests/test_parser.py -k test_empty",
        "oracle": "assert parse([]) == [] (exit 1 on base, 0 on head)",
        "executed": True,
        "reproduced_on_base": True,
        "verified_on_head": True,
        "modeled_only": False,
        "exit_code_base": 1,
        "exit_code_head": 0,
        "golden_vectors": [{"input": [], "expected": []}],
    }
    base.update(overrides)
    return base


def _clean_diff(path: str = "src/calc.py") -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,2 @@\n def add(a, b):\n+    return a + b\n"


def _secret_diff(path: str = "src/cfg.py") -> str:
    tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,0 +1,1 @@\n+TOKEN = '{tok}'\n"


def test_ladder_cold_start_and_risk_tiers() -> None:
    cold = ConformalGate(alpha_target=0.10, n_min=10)
    assert cold.select_verification_tier("unit_fix", 0.01).tier == "tier_2_bon_mav_quorum"
    assert cold.select_verification_tier("core_bus_hooks_security", 0.01).tier == "tier_3_astra_1pass"

    gate = _calibrated_gate("unit_fix")
    low = gate.select_verification_tier("unit_fix", 0.05, brier_ece=0.02, scar_proximity=0.0)
    assert (low.tier, low.run_bon_mav, low.run_astra_1pass) == ("tier_1_blood_proof", False, False)
    med = gate.select_verification_tier("unit_fix", 0.28, brier_ece=0.11, scar_proximity=0.1)
    assert (med.tier, med.run_bon_mav, med.run_astra_1pass) == ("tier_2_bon_mav_quorum", True, False)
    high = gate.select_verification_tier("unit_fix", 0.10, brier_ece=0.02, scar_proximity=0.6)
    assert (high.tier, high.run_bon_mav, high.run_astra_1pass) == ("tier_3_astra_1pass", True, True)
    assert gate.select_verification_tier("unit_fix", math.nan).tier == "tier_3_astra_1pass"
    assert gate.select_verification_tier("unit_fix", 0.05, jev_status="error").tier == "tier_3_astra_1pass"
    assert gate.select_verification_tier("unit_fix", 0.05, brier_ece=-0.1).tier == "tier_3_astra_1pass"
    assert cold.select_verification_tier("unit_fix", 0.05, scar_proximity=0.6).tier == "tier_3_astra_1pass"
    assert gate.select_verification_tier("unit_fix", False).tier == "tier_3_astra_1pass"

    core = _calibrated_gate("core_bus_hooks_security")
    assert core.select_verification_tier("core_bus_hooks_security", 0.05).tier == "tier_2_bon_mav_quorum"
    assert core.select_verification_tier("core_bus_hooks_security", 0.90).tier == "tier_3_astra_1pass"


def test_aci_update_shifts_ladder_decision() -> None:
    gate = _calibrated_gate("unit_fix")
    assert gate.select_verification_tier("unit_fix", 0.26).tier == "tier_1_blood_proof"
    for _ in range(10):
        gate.update("unit_fix", 0.20, is_error=False)
    escalated = gate.select_verification_tier("unit_fix", 0.26)
    assert escalated.should_escalate is True and escalated.tier_level >= 2


def test_native_quality_gates_fallback_and_tamper_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unsupported quality-gates subcommand"):
        dispatch_native_quality_gate("bogus", {}, fallback_fn=lambda: {"ok": True})

    fb = compute_conformal_interval_checked(
        [0.1, 0.2, 0.3, 0.4, 0.5], 0.2, 1.0, 1.1, holdout_ids=["hold_a"], train_ids=["train_b"],
    )
    assert fb["backend"] == "python_fallback" and fb["used_native"] is False
    assert fb["result"]["ok"] is True and fb["result"]["conformal"]["covered"] is True
    assert fb["result"]["contamination"]["clean"] is True

    leaked = compute_conformal_interval_checked(
        [0.1, 0.2, 0.3], 0.2, 0.0, 0.05,
        holdout_ids=["secret_eval_7"], train_ids=["row_secret%5Feval%5F7"],
        repo_root=tmp_path, install_root=tmp_path / "no_bin", search_path=False,
    )
    assert leaked["result"]["contamination"]["clean"] is False
    assert leaked["result"]["contamination"]["leaked_count"] == 1
    nan_obs = compute_conformal_interval_checked(
        [0.1, 0.2, 0.3], 0.2, 0.0, math.nan, repo_root=tmp_path, install_root=tmp_path / "no_bin", search_path=False,
    )
    assert nan_obs["result"]["ok"] is False

    native_dir = tmp_path / ".ops" / "native_bin"
    native_dir.mkdir(parents=True)
    fake_bin = native_dir / ("fractalpus-native.exe" if sys.platform == "win32" else "fractalpus-native")
    fake_bin.write_bytes(b"not-a-valid-binary")
    (native_dir / SHA256SUMS_FILENAME).write_text(f"{'0' * 64}  {fake_bin.name}\n", encoding="utf-8")
    tampered = compute_conformal_interval_checked(
        [0.1, 0.2, 0.3, 0.4, 0.5], 0.2, 1.0, 1.1,
        repo_root=tmp_path, install_root=tmp_path / "no_bin", search_path=False,
    )
    assert tampered["used_native"] is False and tampered["backend"] == "python_fallback"
    assert "tampered" in tampered["reason"]


def test_native_quality_gates_live_binary_parity(tmp_path: Path) -> None:
    native_exe = shutil.which("fractalpus-native")
    if not native_exe:
        pytest.skip("fractalpus-native not installed on PATH")
    src = Path(native_exe)
    sums_src = next((src.parent / n for n in (SHA256SUMS_FILENAME, "SHA256SUMS.txt") if (src.parent / n).is_file()), None)
    if sums_src is None:
        pytest.skip("no independent trusted SHA256SUMS manifest alongside fractalpus-native")
    native_dir = tmp_path / ".ops" / "native_bin"
    native_dir.mkdir(parents=True)
    dst = native_dir / ("fractalpus-native.exe" if sys.platform == "win32" else "fractalpus-native")
    shutil.copy2(src, dst)
    shutil.copy2(sums_src, native_dir / SHA256SUMS_FILENAME)

    live = compute_conformal_interval_checked(
        [0.1, 0.2, 0.3, 0.4, 0.5], 0.2, 1.0, 1.1,
        holdout_ids=["hold_a"], train_ids=["train_b"],
        repo_root=tmp_path, install_root=tmp_path / "no_bin", search_path=False,
    )
    assert live["used_native"] is True and live["backend"] == "native_blood"
    assert live["result"]["ok"] is True and live["result"]["conformal"]["quantile"] == 0.5
    assert live["result"]["contamination"]["clean"] is True


def test_bon_mav_conformal_ladder_and_hard_veto(tmp_path: Path) -> None:
    gate = _calibrated_gate("unit_fix")
    t1 = verify_diff(
        _clean_diff(), use_jev=False, conformal_gate=gate,
        risk_tier="unit_fix", nonconformity_score=0.05, repo_root=tmp_path,
    )
    assert t1.approved is True and t1.verification_tier == "tier_1_blood_proof"
    assert [v.aspect for v in t1.verdicts] == ["privacy_security_rails"] and "oss-shield" in t1.native_gate_results
    t2 = verify_diff(_clean_diff(), use_jev=False, conformal_gate=gate, risk_tier="unit_fix", nonconformity_score=0.40)
    assert t2.verification_tier in {"tier_2_bon_mav_quorum", "tier_3_astra_1pass"} and len(t2.verdicts) > len(t1.verdicts)
    vetoed = verify_diff(_secret_diff(), use_jev=False, conformal_gate=gate, risk_tier="unit_fix", nonconformity_score=0.01)
    assert vetoed.approved is False and vetoed.outcome == "VETOED" and "privacy_security_rails" in vetoed.vetoed_by
    assert "ghp_" not in json.dumps(vetoed.to_dict())
    narrow_veto = verify_diff(_secret_diff(), aspects=["anti_cement_hygiene"], use_jev=False, repo_root=tmp_path)
    assert narrow_veto.approved is False and narrow_veto.outcome == "VETOED"
    multi = "diff --git a/.env b/.env\n--- a/.env\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-OLD=1\n" + _secret_diff("src/ok.py")
    assert verify_diff(multi, use_jev=False, repo_root=tmp_path).approved is False


@pytest.mark.parametrize(
    "bad_ob",
    [{}, _valid_obligation(executed=False), _valid_obligation(modeled_only=True), _valid_obligation(modeled_only="true"),
     _valid_obligation(exit_code_base=0), _valid_obligation(exit_code_base="1"), _valid_obligation(exit_code_head=2),
     _valid_obligation(exit_code_head="0"), _valid_obligation(reproduction_command="echo ok"),
     _valid_obligation(oracle="pass"), _valid_obligation(base_sha="not-a-sha"),
     _valid_obligation(base_sha="abcdef1", head_sha="abcdef1")],
)
def test_verification_obligation_rejects_hollow_evidence(bad_ob: dict[str, object]) -> None:
    ok, reasons, parsed = validate_verification_obligation(bad_ob)
    assert ok is False and reasons and parsed is None


def test_proof_reflex_enforces_obligations_ladder_and_exports(tmp_path: Path) -> None:
    for name in ("EvaluatorManifest", "scan_capsule_payload_zero_leakage", "scan_holdout_leakage", "verify_evaluator_manifest"):
        assert hasattr(proof_reflex, name)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    missing = run_pre_pr_proof_reflex(repo_root=tmp_path, changed_files=["src/calc.py"], require_obligations=True, use_native_quality_gates=False)
    assert missing.passed is False and any("missing_obligations" in f for f in missing.failures)
    hollow = run_pre_pr_proof_reflex(repo_root=tmp_path, changed_files=["src/calc.py"], verification_obligations=[{}], use_native_quality_gates=False)
    assert hollow.passed is False and any("obligation_empty_or_not_mapping" in f for f in hollow.failures)

    ok_res = run_pre_pr_proof_reflex(
        repo_root=tmp_path, changed_files=["src/calc.py"], diff_text=_clean_diff(),
        conformal_gate=_calibrated_gate("unit_fix"), verification_obligations=[_valid_obligation()],
        require_obligations=True, use_native_quality_gates=False,
    )
    assert ok_res.passed is True and ok_res.verification_obligations["passed"] is True
    assert ok_res.proof_capsule["payload"]["proof_certificate"]["golden_vectors"] == [{"input": [], "expected": []}]

    tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    leaked_gv = run_pre_pr_proof_reflex(
        repo_root=tmp_path, changed_files=["src/calc.py"], diff_text=_clean_diff(),
        conformal_gate=_calibrated_gate("unit_fix"),
        verification_obligations=[_valid_obligation(golden_vectors=[{"secret": tok}])],
        require_obligations=True, use_native_quality_gates=False,
    )
    assert leaked_gv.passed is False and tok not in json.dumps(leaked_gv.proof_capsule["payload"])

    escalated = run_pre_pr_proof_reflex(
        repo_root=tmp_path, changed_files=["src/cfg.py"], diff_text=_secret_diff(),
        conformal_gate=_calibrated_gate("unit_fix"), scar_proximity=0.6, use_native_quality_gates=False,
    )
    assert escalated.passed is False and escalated.verification_tier == "tier_3_astra_1pass"
    assert escalated.bon_mav is not None and escalated.bon_mav["outcome"] == "VETOED"
    assert "ghp_" not in json.dumps(escalated.to_dict())

    tier3_pending = run_pre_pr_proof_reflex(
        repo_root=tmp_path, changed_files=["src/calc.py"], diff_text=_clean_diff(),
        conformal_gate=_calibrated_gate("unit_fix"), scar_proximity=0.6, use_native_quality_gates=False,
    )
    assert tier3_pending.passed is False and any("tier_3_astra_1pass_required" in f for f in tier3_pending.failures)


def test_quality_guard_blocks_hollow_obligations_pure_stdlib(tmp_path: Path) -> None:
    assert evaluate_pre_tool_use({"verification_obligation": _valid_obligation(), "tool_name": "promote"})["decision"] == "allow"
    blocked = evaluate_pre_tool_use({"verification_obligations": [{}], "tool_name": "promote"})
    assert blocked["decision"] == "block" and "[T12-OBLIGATION]" in blocked["reason"]

    ctx = GuardContext(
        payload={}, ws_root=tmp_path, topo={}, tool_name="custom_gate",
        args={"require_obligations": True}, harness="antigravity",
        level="L2", velocity_tier="normal", forbid_edit_levels=set(),
        law_val="strict", l2_mode="normal", sniper_max_files=5,
    )
    assert "T12-OBLIGATION" in json.dumps(check_octopus_quality_reflex(ctx))

    plugin_root = Path(__file__).resolve().parents[1]
    script = (
        f"import sys; sys.path.insert(0, {str(plugin_root)!r}); "
        "sys.modules['fractalpus'] = None; "
        "from hooks.guards.octopus_quality_reflex_guard import evaluate_pre_tool_use; "
        "r = evaluate_pre_tool_use({'verification_obligations': [{'modeled_only': True}]}); "
        "assert r['reflex'].get('enrichment_skipped_stdlib_mode') is True; "
        "assert r['decision'] == 'block' and 'T12-OBLIGATION' in r['reason']; print('STANDALONE_OK')"
    )
    proc = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", script], cwd=str(tmp_path), capture_output=True, text=True, check=False)
    assert proc.returncode == 0 and "STANDALONE_OK" in proc.stdout, proc.stderr
