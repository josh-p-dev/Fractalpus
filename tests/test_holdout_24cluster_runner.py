"""Behavioral tests for the Gen 4 24-cluster 5-arm holdout crucible runner."""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.crucible_gen4 import (
    CANONICAL_FIVE_ARMS,
    E_VALUE_CONFIRMATION_BAR,
    HOLDOUT_24CLUSTER_SCHEMA_VERSION,
    HOLDOUT_V2_SEAL_SHA256,
    BlindWitnessSubmission,
    HoldoutContaminationError,
    HoldoutV2SealError,
    MatchedBudgetSpec,
    MatchedBudgetViolationError,
    build_crucible_v2_corpus,
    compute_split_v2,
    final_holdout_v2,
    run_24cluster_5arm_crucible,
    verify_24cluster_receipt_seal,
)
from fractalpus.crucible_gen4.holdout_24cluster_runner import (
    _compute_pairwise_e_values,
    _default_blind_witness_scorer,
)
from fractalpus.eval_firewall import SymmetricEProcess
from fractalpus.octopus_ledger.emitter import PROVENANCE_LIVE, PROVENANCE_SYNTHETIC

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_crucible_cli_module() -> Any:
    mod_name = "fractalpus_test_run_live_368_foom_crucible"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    script_path = _REPO_ROOT / "scripts" / "run_live_368_foom_crucible.py"
    spec = importlib.util.spec_from_file_location(mod_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_offline_24cluster_5arm_blinding_evalues_and_seal(tmp_path: Path) -> None:
    seen_submissions: list[BlindWitnessSubmission] = []

    def _null_and_strong_executor(cluster, arm_name, spec):
        # arm_b mirrors baseline (null arm -> e_value == 1.0 < 20.0).
        # arm_d solves every cluster (strong uplift -> e_value >= 20.0).
        if arm_name in ("arm_a_frozen_baseline", "arm_b_rsi_scars"):
            code = cluster.naive_solution
        elif arm_name == "arm_d_bon_mav_jev":
            code = cluster.canonical_solution
        elif arm_name == "arm_c_slim_tablet":
            code = cluster.canonical_solution if cluster.pillar == "unfamiliar_code_spec" else cluster.naive_solution
        else:
            code = cluster.naive_solution
        return {
            "model_id": spec.model_id,
            "output_text": code,
            "tokens_used": 1000,
            "wall_clock_s": 0.5,
        }

    def _inspecting_scorer(sub: BlindWitnessSubmission, cluster):
        seen_submissions.append(sub)
        # Strict blinding: witness_id and output must never reveal any arm name.
        assert isinstance(sub, BlindWitnessSubmission)
        assert sub.witness_id.startswith("w_")
        for arm in CANONICAL_FIVE_ARMS:
            assert arm not in sub.witness_id
            assert arm not in sub.cluster_id
            assert arm not in sub.output_text
        assert not hasattr(sub, "arm_name")
        assert not hasattr(sub, "model_id")
        return sub.output_text == cluster.canonical_solution

    budget = MatchedBudgetSpec(token_budget_per_cluster=4000, wall_clock_limit_s=30.0)
    receipt = run_24cluster_5arm_crucible(
        mode="offline",
        repo_root=tmp_path,
        budget_spec=budget,
        arm_executor=_null_and_strong_executor,
        blind_witness_scorer=_inspecting_scorer,
    )

    assert receipt.schema_version == HOLDOUT_24CLUSTER_SCHEMA_VERSION
    assert receipt.mode == "offline"
    assert receipt.provenance == PROVENANCE_SYNTHETIC
    assert receipt.confirmatory_valid is False
    assert receipt.holdout_seal_sha256 == HOLDOUT_V2_SEAL_SHA256
    assert receipt.cluster_count == 24
    assert receipt.arms == CANONICAL_FIVE_ARMS
    assert len(seen_submissions) == 24 * 5
    assert receipt.witness_blinding["blinded"] is True
    assert receipt.witness_blinding["submission_count"] == 24 * 5
    assert receipt.contamination_preflight["status"] == "CLEAN"

    # Matched budget accounting across all 5 arms.
    for arm in CANONICAL_FIVE_ARMS:
        summary = receipt.per_arm_summary[arm]
        assert summary["model_id"] == budget.model_id
        assert summary["total_tokens"] == 24 * 1000
        assert summary["total_wall_clock_s"] == pytest.approx(24 * 0.5)

    # Strong uplift arm confirms on holdout split only (12 clusters); null arm stays below bar.
    strong = receipt.pairwise_e_values["arm_d_bon_mav_jev_vs_arm_a_frozen_baseline"]
    assert strong["wins"] == 12
    assert strong["losses"] == 0
    assert strong["e_value"] >= E_VALUE_CONFIRMATION_BAR
    assert strong["e_plus"] == strong["e_value"]
    assert strong["promote_ready"] is True
    assert strong["confirmed"] is True
    assert strong["falsified"] is False
    assert receipt.train_summary["cluster_count"] == 12
    assert receipt.train_summary["per_arm"]["arm_d_bon_mav_jev"]["pass_count"] == 12

    null_arm = receipt.pairwise_e_values["arm_b_rsi_scars_vs_arm_a_frozen_baseline"]
    assert null_arm["wins"] == 0
    assert null_arm["losses"] == 0
    assert null_arm["e_value"] == pytest.approx(1.0)
    assert null_arm["e_value"] < E_VALUE_CONFIRMATION_BAR
    assert null_arm["confirmed"] is False

    assert verify_24cluster_receipt_seal(receipt) is True
    assert verify_24cluster_receipt_seal(receipt.to_dict()) is True


def test_receipt_tampering_invalidates_seal(tmp_path: Path) -> None:
    receipt = run_24cluster_5arm_crucible(mode="offline", repo_root=tmp_path)
    base = receipt.to_dict()
    assert verify_24cluster_receipt_seal(base) is True

    tampered_valid = copy.deepcopy(base)
    tampered_valid["confirmatory_valid"] = True
    assert verify_24cluster_receipt_seal(tampered_valid) is False

    tampered_summary = copy.deepcopy(base)
    tampered_summary["per_arm_summary"]["arm_a_frozen_baseline"]["pass_count"] = 24
    assert verify_24cluster_receipt_seal(tampered_summary) is False

    tampered_e = copy.deepcopy(base)
    tampered_e["pairwise_e_values"]["arm_b_rsi_scars_vs_arm_a_frozen_baseline"]["e_value"] = 999.0
    assert verify_24cluster_receipt_seal(tampered_e) is False

    tampered_count = copy.deepcopy(base)
    tampered_count["cluster_count"] = 12
    assert verify_24cluster_receipt_seal(tampered_count) is False


@pytest.mark.parametrize(
    "override",
    [
        {"model_id": "wrong/model-id"},
        {"tokens_used": 9999},
        {"wall_clock_s": 999.0},
    ],
)
def test_matched_budget_violations_fail_closed(tmp_path: Path, override: dict) -> None:
    budget = MatchedBudgetSpec(token_budget_per_cluster=2000, wall_clock_limit_s=10.0)
    clusters = build_crucible_v2_corpus()[:1]

    def _bad_executor(cluster, arm_name, spec):
        payload = {
            "model_id": spec.model_id,
            "output_text": cluster.naive_solution,
            "tokens_used": 500,
            "wall_clock_s": 1.0,
        }
        if arm_name == "arm_b_rsi_scars":
            payload.update(override)
        return payload

    with pytest.raises(MatchedBudgetViolationError):
        run_24cluster_5arm_crucible(
            mode="offline",
            repo_root=tmp_path,
            budget_spec=budget,
            clusters=clusters,
            arm_executor=_bad_executor,
        )


def test_contamination_preflight_blocks_before_any_scoring(tmp_path: Path) -> None:
    holdout_item = next(iter(final_holdout_v2(HOLDOUT_V2_SEAL_SHA256)))
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    graveyard = ops_dir / "graveyard.jsonl"
    graveyard.write_text(
        json.dumps({"cluster_id": holdout_item.cluster_id, "note": holdout_item.task_prompt}) + "\n",
        encoding="utf-8",
    )

    executor_calls = 0
    scorer_calls = 0

    def _counting_executor(cluster, arm_name, spec):
        nonlocal executor_calls
        executor_calls += 1
        return {
            "model_id": spec.model_id,
            "output_text": cluster.naive_solution,
            "tokens_used": 100,
            "wall_clock_s": 0.1,
        }

    def _counting_scorer(sub, cluster):
        nonlocal scorer_calls
        scorer_calls += 1
        return 1.0

    with pytest.raises(HoldoutContaminationError):
        run_24cluster_5arm_crucible(
            mode="offline",
            repo_root=tmp_path,
            arm_executor=_counting_executor,
            blind_witness_scorer=_counting_scorer,
        )

    assert executor_calls == 0
    assert scorer_calls == 0


def test_cli_offline_mode_emits_clean_sealed_receipt(tmp_path: Path) -> None:
    script = _REPO_ROOT / "scripts" / "run_live_368_foom_crucible.py"
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--mode",
            "offline",
            "--repo-root",
            str(tmp_path),
            "--json",
        ],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    data = json.loads(proc.stdout)
    assert data["mode"] == "offline"
    assert data["confirmatory_valid"] is False
    assert data["contamination_preflight"]["status"] == "CLEAN"
    assert data["cluster_count"] == 24
    assert verify_24cluster_receipt_seal(data) is True


def test_cli_live_mode_with_mocked_clients(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from benchmarks.rev56_foom_crucible.live_arm_executor import (
        BloodCheckResult,
        JevCheckResult,
        LLMResponse,
    )

    cli_mod = _load_crucible_cli_module()

    monkeypatch.setattr(cli_mod, "resolve_openrouter_key", lambda: "sk-test-mock-key")

    llm_calls = 0
    jev_calls = 0
    blood_calls = 0

    def _mock_llm(prompt: str, *, model: str | None = None, max_tokens: int = 2048, **_kw):
        nonlocal llm_calls
        llm_calls += 1
        code = "```python\ndef solve_cluster(*args):\n    return None\n```"
        return LLMResponse(
            text=code,
            prompt_tokens=10,
            completion_tokens=10,
            total_tokens=20,
            cost_usd=0.0,
            latency_ms=1.0,
            model=model or "mock/model",
            provider="mock",
        )

    def _mock_jev(*_args, **_kwargs):
        nonlocal jev_calls
        jev_calls += 1
        return JevCheckResult(
            ok=True,
            confidence=0.9,
            verdict="accept",
            latency_ms=1.0,
            model="jev-1.16.0",
        )

    def _mock_blood(*_args, **_kwargs):
        nonlocal blood_calls
        blood_calls += 1
        return BloodCheckResult(ok=True, checks_passed=2, latency_ms=1.0, details="ok")

    monkeypatch.setattr(cli_mod, "make_openrouter_caller", lambda **_kw: _mock_llm)
    monkeypatch.setattr(cli_mod, "make_jev_caller", lambda **_kw: _mock_jev)
    monkeypatch.setattr(cli_mod, "make_blood_caller", lambda **_kw: _mock_blood)

    rc = cli_mod.main(
        [
            "--mode",
            "live",
            "--live",
            "--holdout-seal",
            HOLDOUT_V2_SEAL_SHA256,
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["mode"] == "live"
    assert data["provenance"] == PROVENANCE_SYNTHETIC
    assert data["confirmatory_valid"] is False
    assert data["cluster_count"] == 24
    assert verify_24cluster_receipt_seal(data) is True
    assert llm_calls >= 24 * 5
    assert jev_calls >= 24
    assert blood_calls >= 24


def test_training_only_uplift_does_not_confirm_holdout(tmp_path: Path) -> None:
    corpus = build_crucible_v2_corpus()
    _train_ids, holdout_ids = compute_split_v2(corpus)
    holdout_set = set(holdout_ids)

    def _train_only_executor(cluster, arm_name, spec):
        if arm_name == "arm_d_bon_mav_jev" and cluster.cluster_id not in holdout_set:
            code = cluster.canonical_solution
        else:
            code = cluster.naive_solution
        return {
            "model_id": spec.model_id,
            "output_text": code,
            "tokens_used": 100,
            "wall_clock_s": 0.1,
        }

    receipt = run_24cluster_5arm_crucible(
        mode="offline",
        repo_root=tmp_path,
        arm_executor=_train_only_executor,
        blind_witness_scorer=lambda sub, cluster: sub.output_text == cluster.canonical_solution,
    )
    contrast = receipt.pairwise_e_values["arm_d_bon_mav_jev_vs_arm_a_frozen_baseline"]
    assert contrast["wins"] == 0
    assert contrast["losses"] == 0
    assert contrast["confirmed"] is False
    assert contrast["falsified"] is False
    assert contrast["e_value"] == pytest.approx(1.0)
    assert receipt.train_summary["per_arm"]["arm_d_bon_mav_jev"]["pass_count"] == 12


def test_duplicated_and_arbitrary_clusters_fail_closed_in_live_mode(tmp_path: Path) -> None:
    corpus = build_crucible_v2_corpus()
    dup_clusters = [corpus[0], corpus[0]] + list(corpus[2:])

    def _simple_executor(cluster, arm_name, spec):
        return {
            "model_id": spec.model_id,
            "output_text": cluster.naive_solution,
            "tokens_used": 50,
            "wall_clock_s": 0.1,
        }

    with pytest.raises(HoldoutV2SealError):
        run_24cluster_5arm_crucible(
            mode="live",
            repo_root=tmp_path,
            clusters=dup_clusters,
            arm_executor=_simple_executor,
        )

    with pytest.raises(HoldoutV2SealError):
        run_24cluster_5arm_crucible(
            mode="offline",
            repo_root=tmp_path,
            clusters=dup_clusters,
            arm_executor=_simple_executor,
        )

    with pytest.raises(HoldoutV2SealError):
        run_24cluster_5arm_crucible(
            mode="live",
            repo_root=tmp_path,
            clusters=list(corpus[:12]),
            arm_executor=_simple_executor,
        )


def test_symmetric_eprocess_balanced_and_alpha_001() -> None:
    from fractalpus.crucible_gen4.holdout_24cluster_runner import ArmRunOutcome

    balanced_outcomes = []
    for i in range(24):
        d_wins = i < 12
        cmap = {}
        for arm in CANONICAL_FIVE_ARMS:
            passed = (arm == "arm_d_bon_mav_jev" and d_wins) or (
                arm == "arm_a_frozen_baseline" and not d_wins
            )
            cmap[arm] = ArmRunOutcome(
                cluster_id=f"c{i:02d}",
                arm_name=arm,
                model_id="mock/model",
                output_text="",
                tokens_used=10,
                wall_clock_s=0.1,
                passed=passed,
                score=1.0 if passed else 0.0,
            )
        balanced_outcomes.append(cmap)

    balanced = _compute_pairwise_e_values(balanced_outcomes, alpha=0.10, p1=0.75)
    c_da = balanced["arm_d_bon_mav_jev_vs_arm_a_frozen_baseline"]
    assert c_da["wins"] == 12
    assert c_da["losses"] == 12
    assert c_da["confirmed"] is False
    assert c_da["falsified"] is False
    assert c_da["promote_ready"] is False
    assert c_da["demote_ready"] is False

    # alpha=0.01 requires per-direction threshold 1/(0.01/2) = 200.0
    ep = SymmetricEProcess(alpha=0.01, p1=0.75)
    ep.update(wins=13)
    assert ep.promotion_e_value < 200.0
    assert ep.promote_ready is False
    ep.update(wins=1)
    assert ep.promotion_e_value >= 200.0
    assert ep.promote_ready is True

    win12_outcomes = []
    for i in range(12):
        cmap = {}
        for arm in CANONICAL_FIVE_ARMS:
            passed = arm == "arm_d_bon_mav_jev"
            cmap[arm] = ArmRunOutcome(
                cluster_id=f"h{i:02d}",
                arm_name=arm,
                model_id="mock/model",
                output_text="",
                tokens_used=10,
                wall_clock_s=0.1,
                passed=passed,
                score=1.0 if passed else 0.0,
            )
        win12_outcomes.append(cmap)
    strict_res = _compute_pairwise_e_values(win12_outcomes, alpha=0.01, p1=0.75)
    s_da = strict_res["arm_d_bon_mav_jev_vs_arm_a_frozen_baseline"]
    assert s_da["threshold"] == pytest.approx(200.0)
    assert s_da["e_plus"] < 200.0
    assert s_da["confirmed"] is False
    assert s_da["promote_ready"] is False


def test_legacy_holdout_preflight_detects_rev56_leakage(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from benchmarks.rev56_foom_crucible.split_seal import (
        HOLDOUT_SEAL_SHA256,
        final_holdout,
    )

    cli_mod = _load_crucible_cli_module()

    rev56_holdout = final_holdout(HOLDOUT_SEAL_SHA256)
    first_cid = rev56_holdout.cluster_ids[0]
    first_spec = rev56_holdout.spec(first_cid)

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "graveyard.jsonl").write_text(
        json.dumps({"cluster_id": first_cid, "note": first_spec.get("task", "")}) + "\n",
        encoding="utf-8",
    )

    rc = cli_mod.main(
        [
            "--mode",
            "holdout",
            "--holdout-seal",
            HOLDOUT_SEAL_SHA256,
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == "CONTAMINATED"
    assert payload["error"] == "HoldoutContaminationError"
    assert payload["findings_count"] >= 1


def test_infinite_loop_candidate_times_out_in_sandbox() -> None:
    cluster = build_crucible_v2_corpus()[0]
    sub = BlindWitnessSubmission(
        witness_id="w_timeout_test",
        cluster_id=cluster.cluster_id,
        output_text=f"def {cluster.entry_point}(*args):\n    while True:\n        pass\n",
    )
    result = _default_blind_witness_scorer(sub, cluster, timeout_s=0.4)
    assert result == {"passed": False, "score": 0.0}


def test_witness_blinding_rejects_arm_id_and_rotates_pseudonyms(tmp_path: Path) -> None:
    corpus = build_crucible_v2_corpus()

    def _leaking_executor(cluster, arm_name, spec):
        return {
            "model_id": spec.model_id,
            "output_text": f"# generated by {arm_name}\n{cluster.naive_solution}",
            "tokens_used": 50,
            "wall_clock_s": 0.1,
        }

    with pytest.raises(ValueError, match="witness blinding violation"):
        run_24cluster_5arm_crucible(
            mode="offline",
            repo_root=tmp_path,
            clusters=corpus[:1],
            arm_executor=_leaking_executor,
        )


def test_live_mode_rejects_offline_executor_and_replay_burn_lock(tmp_path: Path) -> None:
    from fractalpus.crucible_gen4.holdout_24cluster_runner import (
        HoldoutBurnLockError,
        _default_offline_arm_executor,
    )

    with pytest.raises(RuntimeError, match="offline fixture fallback is forbidden"):
        run_24cluster_5arm_crucible(
            mode="live",
            repo_root=tmp_path,
            holdout_seal=HOLDOUT_V2_SEAL_SHA256,
            arm_executor=_default_offline_arm_executor,
        )

    with pytest.raises(HoldoutV2SealError, match="explicit non-empty holdout_seal"):
        run_24cluster_5arm_crucible(
            mode="live",
            repo_root=tmp_path,
            arm_executor=lambda c, a, s: {
                "model_id": s.model_id,
                "output_text": c.naive_solution,
                "tokens_used": 10,
                "wall_clock_s": 0.01,
                "provenance": PROVENANCE_LIVE,
            },
        )

    def _live_exec(cluster, arm_name, spec):
        assert not hasattr(cluster, "canonical_solution")
        assert not hasattr(cluster, "oracle_cases")
        return {
            "model_id": spec.model_id,
            "output_text": f"def {cluster.entry_point}(*args):\n    return None\n",
            "tokens_used": 10,
            "wall_clock_s": 0.01,
            "provenance": PROVENANCE_LIVE,
        }

    # Custom scorer in live mode must NOT earn confirmatory_valid=True.
    receipt_custom = run_24cluster_5arm_crucible(
        mode="live",
        repo_root=tmp_path,
        holdout_seal=HOLDOUT_V2_SEAL_SHA256,
        arm_executor=_live_exec,
        blind_witness_scorer=lambda sub, c: True,
    )
    assert receipt_custom.provenance == PROVENANCE_SYNTHETIC
    assert receipt_custom.confirmatory_valid is False

    # Second live run on the same repo_root/seal must be rejected by burn lock.
    with pytest.raises(HoldoutBurnLockError):
        run_24cluster_5arm_crucible(
            mode="live",
            repo_root=tmp_path,
            holdout_seal=HOLDOUT_V2_SEAL_SHA256,
            arm_executor=_live_exec,
        )


def test_witness_allows_stdlib_imports_and_all_24_canonical_solutions_pass() -> None:
    corpus = build_crucible_v2_corpus()
    assert corpus
    assert len(corpus) == len({c.cluster_id for c in corpus})
    for cluster in corpus:
        code = "from typing import List, Dict, Any\n" + cluster.canonical_solution
        sub = BlindWitnessSubmission(
            witness_id=f"w_{cluster.cluster_id}",
            cluster_id=cluster.cluster_id,
            output_text=code,
        )
        res = _default_blind_witness_scorer(sub, cluster)
        assert res["passed"] is True, f"{cluster.cluster_id} failed: {res}"
        assert res["score"] == pytest.approx(1.0)


def test_witness_infrastructure_failure_raises_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.crucible_gen4.holdout_24cluster_runner import WitnessInfrastructureError

    cluster = build_crucible_v2_corpus()[0]
    sub = BlindWitnessSubmission(
        witness_id="w_infra_fail",
        cluster_id=cluster.cluster_id,
        output_text=cluster.canonical_solution,
    )

    def _boom(*_args, **_kwargs):
        raise OSError("spawn failed")

    monkeypatch.setattr(subprocess, "run", _boom)
    with pytest.raises(WitnessInfrastructureError):
        _default_blind_witness_scorer(sub, cluster)


def test_cli_live_mode_requires_explicit_live_flag(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    cli_mod = _load_crucible_cli_module()
    rc = cli_mod.main(["--mode", "live", "--repo-root", str(tmp_path), "--json"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] == "LiveOptInRequired"
    assert payload["live"] is False


def test_arm_d_repairs_rejected_candidate_and_arm_e_ranks_valid_syntax() -> None:
    from benchmarks.rev56_foom_crucible.live_arm_executor import (
        BloodCheckResult,
        JevCheckResult,
        LLMResponse,
    )

    cli_mod = _load_crucible_cli_module()
    cluster = build_crucible_v2_corpus()[0]
    spec = MatchedBudgetSpec(model_id="expected/model")

    # Arm D: first response is a stub rejected by Blood/Jev; repair returns canonical.
    d_calls = 0

    def _llm_d(prompt: str, *, model: str | None = None, max_tokens: int = 2048, **_kw):
        nonlocal d_calls
        d_calls += 1
        if d_calls == 1:
            txt = f"```python\ndef {cluster.entry_point}(*args):\n    return None\n```"
        else:
            txt = f"```python\n{cluster.canonical_solution}\n```"
        return LLMResponse(
            text=txt,
            prompt_tokens=10,
            completion_tokens=10,
            total_tokens=20,
            cost_usd=0.0,
            latency_ms=1.0,
            model=spec.model_id,
            provider="openrouter",
        )

    exec_d = cli_mod._make_gen4_live_arm_executor(
        call_llm=_llm_d,
        call_jev=lambda _ch, _out, raw_text="", **_kw: JevCheckResult(
            ok="return None" not in raw_text,
            confidence=0.9,
            verdict="accept" if "return None" not in raw_text else "reject",
            latency_ms=1.0,
            model="jev-1.16.0",
        ),
        call_blood=lambda _ch, _out, raw_text="", **_kw: BloodCheckResult(
            ok="return None" not in raw_text,
            checks_passed=1 if "return None" not in raw_text else 0,
            latency_ms=1.0,
            details="ok",
        ),
        best_of_n=3,
    )
    res_d = exec_d(cluster, "arm_d_bon_mav_jev", spec)
    assert d_calls == 2
    assert "return None" not in res_d["output_text"]
    assert res_d["model_id"] == spec.model_id
    assert res_d["provenance"] == PROVENANCE_LIVE

    # Arm E: malformed syntax first, valid canonical second, honors best_of_n=3.
    e_calls = 0

    def _llm_e(prompt: str, *, model: str | None = None, max_tokens: int = 2048, **_kw):
        nonlocal e_calls
        e_calls += 1
        if e_calls == 1:
            txt = f"```python\ndef {cluster.entry_point}(:\n```"
        else:
            txt = f"```python\n{cluster.canonical_solution}\n```"
        return LLMResponse(
            text=txt,
            prompt_tokens=10,
            completion_tokens=10,
            total_tokens=20,
            cost_usd=0.0,
            latency_ms=1.0,
            model=spec.model_id,
            provider="openrouter",
        )

    exec_e = cli_mod._make_gen4_live_arm_executor(
        call_llm=_llm_e,
        call_jev=lambda *_a, **_kw: JevCheckResult(ok=True, confidence=0.9, verdict="accept", latency_ms=1.0, model="jev-1.16.0"),
        call_blood=lambda *_a, **_kw: BloodCheckResult(ok=True, checks_passed=1, latency_ms=1.0, details="ok"),
        best_of_n=3,
    )
    res_e = exec_e(cluster, "arm_e_matched_best_of_n", spec)
    assert e_calls == 3
    assert f"def {cluster.entry_point}(:" not in res_e["output_text"]

    # Returned model mismatch must be surfaced (not masked by spec.model_id).
    exec_mismatch = cli_mod._make_gen4_live_arm_executor(
        call_llm=lambda *_a, **_kw: LLMResponse(
            text=f"```python\n{cluster.canonical_solution}\n```",
            prompt_tokens=10,
            completion_tokens=10,
            total_tokens=20,
            cost_usd=0.0,
            latency_ms=1.0,
            model="unrelated/model",
            provider="openrouter",
        ),
        call_jev=lambda *_a, **_kw: JevCheckResult(ok=True, confidence=0.9, verdict="accept", latency_ms=1.0, model="jev-1.16.0"),
        call_blood=lambda *_a, **_kw: BloodCheckResult(ok=True, checks_passed=1, latency_ms=1.0, details="ok"),
    )
    res_mm = exec_mismatch(cluster, "arm_a_frozen_baseline", spec)
    assert res_mm["model_id"] == "unrelated/model"


def test_witness_blinding_rotates_pseudonyms_across_runs(tmp_path: Path) -> None:
    def _clean_executor(cluster, arm_name, spec):
        return {
            "model_id": spec.model_id,
            "output_text": cluster.naive_solution,
            "tokens_used": 50,
            "wall_clock_s": 0.1,
        }

    r1 = run_24cluster_5arm_crucible(
        mode="offline",
        repo_root=tmp_path,
        arm_executor=_clean_executor,
        blind_witness_scorer=lambda _sub, _c: False,
    )
    r2 = run_24cluster_5arm_crucible(
        mode="offline",
        repo_root=tmp_path,
        arm_executor=_clean_executor,
        blind_witness_scorer=lambda _sub, _c: False,
    )
    assert r1.witness_blinding["seed_sha256"] != r2.witness_blinding["seed_sha256"]
