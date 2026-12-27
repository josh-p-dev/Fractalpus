"""Behavioral wiring tests for fractalpus.exorcist_cells and fractalpus.supervisor.

Covers DecisionContractV1 / DecisionEffectV1 ledger emission parsed from disk via
fractalpus.octopus_ledger.emitter.read_ledger_events, paired invoked + effective
semantics (execution_id, provenance == "live_execution", claimed_state == "EFFECTIVE",
behavioral_delta.changed == True, operational_credit == 1.0, identified_consumer,
activation_mechanism, default_on == True), invoked-only paths (operational_credit == 0.0,
claimed_state == "INVOKED", behavioral_delta.changed == False), #unlimited scaling in
supervisor.watch (>300 inflight entries with no 256 cap), and fail-open resilience when
ledger_emitter.record_organ_activation raises.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.exorcist_cells import (  # noqa: E402
    classifier,
    compost,
    evaluator_jev,
    harvester_config,
    harvester_docs,
    harvester_git,
    harvester_structural,
    models as exorcist_models,
    renderer,
)
from fractalpus.octopus_ledger import emitter as ledger_emitter  # noqa: E402
from fractalpus.octopus_ledger.emitter import read_ledger_events  # noqa: E402
from fractalpus.pivot_controller import PivotController  # noqa: E402
from fractalpus.evolve_calibration import CalibrationStore, OutcomeLabel  # noqa: E402
from fractalpus.supervisor import (  # noqa: E402
    cards,
    common as supervisor_common,
    lifecycle,
    liveness,
    stall,
    telemetry,
    watch,
)
from fractalpus.supervisor.common import OrgRuntimeBounds  # noqa: E402


@pytest.fixture
def ops_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ops = tmp_path / "ops"
    ops.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops))
    return ops


def _events_for(ops_dir: Path, organ_id: str, action: str) -> list[dict[str, Any]]:
    return [
        ev
        for ev in read_ledger_events(ops_dir=ops_dir)
        if ev.get("organ_id") == organ_id
        and isinstance(ev.get("detail"), dict)
        and ev["detail"].get("action") == action
    ]


def _assert_contract(detail: dict[str, Any], *, organ_id: str, action: str) -> None:
    contract = detail.get("decision_contract")
    assert isinstance(contract, dict), f"missing decision_contract for {organ_id}:{action}: {detail}"
    assert contract.get("schema_version") == "DecisionContractV1"
    assert contract.get("producer_id") == organ_id
    assert isinstance(contract.get("identified_consumer"), str) and contract["identified_consumer"].strip()
    assert isinstance(contract.get("activation_mechanism"), str) and contract["activation_mechanism"].strip()
    assert contract.get("default_on") is True


def _assert_paired_effective(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    action: str,
    min_pairs: int = 1,
) -> None:
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    effective = [e for e in events if e.get("event_type") == "effective"]
    assert invoked, f"expected invoked event for {organ_id}:{action}, got {events}"
    assert effective, f"expected effective event for {organ_id}:{action}, got {events}"
    inv_by_exec = {str(e.get("execution_id") or ""): e for e in invoked if e.get("execution_id")}
    matched = 0
    for eff in effective:
        exec_id = str(eff.get("execution_id") or "")
        assert exec_id, f"missing execution_id on effective event for {organ_id}:{action}: {eff}"
        assert exec_id in inv_by_exec, (
            f"effective event {exec_id} has no matching invoked event for {organ_id}:{action}"
        )
        assert eff.get("provenance") == "live_execution"
        assert inv_by_exec[exec_id].get("provenance") == "live_execution"
        detail = eff.get("detail") or {}
        assert detail.get("decision_effect_state") == "EFFECTIVE"
        assert detail.get("operational_credit") == 1.0
        _assert_contract(detail, organ_id=organ_id, action=action)
        effect = detail.get("decision_effect")
        assert isinstance(effect, dict), f"missing decision_effect for {organ_id}:{action}: {detail}"
        assert effect.get("schema_version") == "DecisionEffectV1"
        assert effect.get("provenance") == "live_execution"
        assert effect.get("claimed_state") == "EFFECTIVE"
        delta = effect.get("behavioral_delta")
        assert isinstance(delta, dict) and delta.get("changed") is True
        matched += 1
    assert matched >= min_pairs


def _assert_invoked_only(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    action: str,
) -> None:
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    effective = [e for e in events if e.get("event_type") == "effective"]
    assert invoked, f"expected invoked event for {organ_id}:{action}, got {events}"
    assert not effective, f"expected NO effective event for {organ_id}:{action}, got {effective}"
    for inv in invoked:
        assert inv.get("provenance") == "live_execution"
        detail = inv.get("detail") or {}
        assert detail.get("decision_effect_state") == "INVOKED"
        assert detail.get("operational_credit") == 0.0
        _assert_contract(detail, organ_id=organ_id, action=action)
        effect = detail.get("decision_effect")
        assert isinstance(effect, dict), f"missing decision_effect for {organ_id}:{action}: {detail}"
        assert effect.get("claimed_state") == "INVOKED"
        delta = effect.get("behavioral_delta")
        assert isinstance(delta, dict) and delta.get("changed") is False


def _make_sample_repo(repo_root: Path, *, init_git: bool = False) -> Path:
    repo_root.mkdir(parents=True, exist_ok=True)
    (repo_root / "AGENTS.md").write_text(
        "# Rules\n\n"
        "- Never commit API keys or secrets.\n"
        "- Limit parallel workers to avoid churn.\n",
        encoding="utf-8",
    )
    (repo_root / "README.md").write_text(
        "# Demo Repo\n\nInitial ambitious vision.\n",
        encoding="utf-8",
    )
    (repo_root / "config.json").write_text(
        json.dumps({"max_retries": 4, "timeout_seconds": 30, "enabled": True}, indent=2),
        encoding="utf-8",
    )
    (repo_root / "settings.toml").write_text(
        "[limits]\nmax_workers = 8\nretry_delay = 1.5\n",
        encoding="utf-8",
    )
    (repo_root / "app.py").write_text(
        "# TODO: wire real handler\n"
        "MAX_ITEMS = 12\n\n"
        "def noop():\n"
        "    pass\n",
        encoding="utf-8",
    )
    if init_git:
        subprocess.run(["git", "init"], cwd=str(repo_root), check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=str(repo_root),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test User"],
            cwd=str(repo_root),
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "add", "."], cwd=str(repo_root), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "initial commit"],
            cwd=str(repo_root),
            check=True,
            capture_output=True,
        )
        (repo_root / "README.md").write_text(
            "# Demo Repo\n\nUpdated vision with expanded scope.\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "README.md"], cwd=str(repo_root), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "update readme"],
            cwd=str(repo_root),
            check=True,
            capture_output=True,
        )
    return repo_root


def _make_sample_judgments() -> list[exorcist_models.SemanticJudgment]:
    return [
        exorcist_models.SemanticJudgment(
            judgment_id="j-sec-1",
            source_kind="instruction_unit",
            path="AGENTS.md",
            start_line=3,
            end_line=3,
            excerpt="- Never commit API keys or secrets.",
            is_real_security_invariant=True,
            security_invariant_confidence=0.95,
            is_laundered_hedge=False,
            is_unjustified_ai_cap=False,
            is_bureaucratic_theater=False,
            intent_erosion_summary="",
            rationale="Protects credentials.",
            interview_question="",
            rescue_objective="",
            confidence=0.95,
            evaluator_source="council:rule_archaeologist",
        ),
        exorcist_models.SemanticJudgment(
            judgment_id="j-cap-1",
            source_kind="instruction_unit",
            path="AGENTS.md",
            start_line=4,
            end_line=4,
            excerpt="- Limit parallel workers to avoid churn.",
            is_real_security_invariant=False,
            security_invariant_confidence=0.05,
            is_laundered_hedge=True,
            is_unjustified_ai_cap=True,
            is_bureaucratic_theater=False,
            intent_erosion_summary="Throttles parallelism without evidence.",
            rationale="Arbitrary cap.",
            interview_question="Remove this cap?",
            rescue_objective="Remove arbitrary worker cap.",
            confidence=0.9,
            evaluator_source="council:dual_blade_skeptic",
        ),
    ]


# ---------------------------------------------------------------------------
# 1. fractalpus.exorcist_cells wiring
# ---------------------------------------------------------------------------


def test_exorcist_harvesters_wiring(ops_dir: Path, tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path / "repo_git", init_git=True)
    files = [(p, p.relative_to(repo).as_posix()) for p in sorted(repo.rglob("*")) if p.is_file() and ".git" not in p.parts]

    # harvester_config: JSON + TOML effective paths
    json_out: list[dict[str, Any]] = []
    harvester_config._harvest_json_numeric_constants(
        "config.json",
        (repo / "config.json").read_text(encoding="utf-8"),
        json_out,
    )
    assert json_out
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.exorcist_cells.harvester_config", "harvest_json_numeric_constants"),
        organ_id="fractalpus.exorcist_cells.harvester_config",
        action="harvest_json_numeric_constants",
    )

    toml_out: list[dict[str, Any]] = []
    harvester_config._harvest_toml_numeric_constants(
        "settings.toml",
        (repo / "settings.toml").read_text(encoding="utf-8"),
        toml_out,
    )
    assert toml_out
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.exorcist_cells.harvester_config", "harvest_toml_numeric_constants"),
        organ_id="fractalpus.exorcist_cells.harvester_config",
        action="harvest_toml_numeric_constants",
    )

    # harvester_config: invalid JSON emits invoked-only
    bad_ops = tmp_path / "ops_bad_json"
    bad_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(bad_ops))
        harvester_config._harvest_json_numeric_constants("broken.json", "{not valid json", [])
    _assert_invoked_only(
        _events_for(bad_ops, "fractalpus.exorcist_cells.harvester_config", "harvest_json_numeric_constants"),
        organ_id="fractalpus.exorcist_cells.harvester_config",
        action="harvest_json_numeric_constants",
    )

    # harvester_docs: effective path + empty invoked-only path
    docs = harvester_docs._harvest_instruction_docs(files, max_doc_chars=50_000)
    assert docs
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.exorcist_cells.harvester_docs", "harvest_instruction_docs"),
        organ_id="fractalpus.exorcist_cells.harvester_docs",
        action="harvest_instruction_docs",
    )

    empty_docs_ops = tmp_path / "ops_empty_docs"
    empty_docs_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(empty_docs_ops))
        no_docs = harvester_docs._harvest_instruction_docs([], max_doc_chars=10_000)
    assert not no_docs
    _assert_invoked_only(
        _events_for(empty_docs_ops, "fractalpus.exorcist_cells.harvester_docs", "harvest_instruction_docs"),
        organ_id="fractalpus.exorcist_cells.harvester_docs",
        action="harvest_instruction_docs",
    )

    # harvester_git: real temp git repo (effective) + non-git dir (invoked-only)
    git_arch = harvester_git._harvest_git_archaeology(repo, files, max_doc_chars=50_000)
    assert git_arch.is_git_repo is True
    assert git_arch.earliest_commits
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.exorcist_cells.harvester_git", "harvest_git_archaeology"),
        organ_id="fractalpus.exorcist_cells.harvester_git",
        action="harvest_git_archaeology",
    )

    non_git_repo = _make_sample_repo(tmp_path / "repo_non_git", init_git=False)
    non_git_ops = tmp_path / "ops_non_git"
    non_git_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(non_git_ops))
        ng_arch = harvester_git._harvest_git_archaeology(non_git_repo, [], max_doc_chars=10_000)
    assert ng_arch.is_git_repo is False
    _assert_invoked_only(
        _events_for(non_git_ops, "fractalpus.exorcist_cells.harvester_git", "harvest_git_archaeology"),
        organ_id="fractalpus.exorcist_cells.harvester_git",
        action="harvest_git_archaeology",
    )

    # harvester_structural: full repo harvest
    evidence = harvester_structural.harvest_repo_evidence(repo)
    assert evidence.repo_name == repo.name
    assert evidence.council_review_packets
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.exorcist_cells.harvester_structural", "harvest_repo_evidence"),
        organ_id="fractalpus.exorcist_cells.harvester_structural",
        action="harvest_repo_evidence",
    )


def test_exorcist_classifier_compost_jev_renderer_wiring(ops_dir: Path, tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path / "repo_eval", init_git=False)
    evidence = harvester_structural.harvest_repo_evidence(repo)
    judgments = _make_sample_judgments()

    # classifier: classify_three_buckets effective + empty invoked-only
    classified = classifier.classify_three_buckets(judgments, evidence)
    assert classified["bucket_a_protected_invariants"]
    assert classified["bucket_b_challenge_questions"]
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.exorcist_cells.classifier", "classify_three_buckets"),
        organ_id="fractalpus.exorcist_cells.classifier",
        action="classify_three_buckets",
    )

    empty_cls_ops = tmp_path / "ops_empty_cls"
    empty_cls_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(empty_cls_ops))
        classifier.classify_three_buckets([], evidence)
    _assert_invoked_only(
        _events_for(empty_cls_ops, "fractalpus.exorcist_cells.classifier", "classify_three_buckets"),
        organ_id="fractalpus.exorcist_cells.classifier",
        action="classify_three_buckets",
    )

    # classifier: evaluate_evidence_with_intelligence (council effective + harvest-only invoked-only)
    assessment = classifier.evaluate_evidence_with_intelligence(
        evidence,
        council_verdicts=judgments,
    )
    assert assessment.bucket_a_protected_invariants
    assert assessment.bucket_b_challenge_questions
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.exorcist_cells.classifier", "evaluate_evidence_with_intelligence"),
        organ_id="fractalpus.exorcist_cells.classifier",
        action="evaluate_evidence_with_intelligence",
    )

    ho_ops = tmp_path / "ops_harvest_only"
    ho_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(ho_ops))
        ho_assessment = classifier.evaluate_evidence_with_intelligence(evidence)
    assert ho_assessment.evaluation_mode == exorcist_models.EVALUATION_MODE_HARVEST_ONLY
    _assert_invoked_only(
        _events_for(ho_ops, "fractalpus.exorcist_cells.classifier", "evaluate_evidence_with_intelligence"),
        organ_id="fractalpus.exorcist_cells.classifier",
        action="evaluate_evidence_with_intelligence",
    )

    # compost: real lossless apply (effective) + dry_run (invoked-only)
    dry_ops = tmp_path / "ops_compost_dry"
    dry_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(dry_ops))
        dry_res = compost.apply_lossless_compost(
            repo,
            assessment,
            dry_run=True,
            confirmed_judgment_ids=["j-cap-1"],
        )
    assert dry_res.dry_run is True
    _assert_invoked_only(
        _events_for(dry_ops, "fractalpus.exorcist_cells.compost", "apply_lossless_compost"),
        organ_id="fractalpus.exorcist_cells.compost",
        action="apply_lossless_compost",
    )

    compost_res = compost.apply_lossless_compost(
        repo,
        assessment,
        dry_run=False,
        archive_root=tmp_path / "archive",
        confirmed_judgment_ids=["j-cap-1"],
    )
    assert compost_res.applied is True
    assert compost_res.distilled_files
    assert compost_res.archived_files
    assert "Never commit API keys or secrets." in (repo / "AGENTS.md").read_text(encoding="utf-8")
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.exorcist_cells.compost", "apply_lossless_compost"),
        organ_id="fractalpus.exorcist_cells.compost",
        action="apply_lossless_compost",
    )

    # evaluator_jev: emit_council_manifest + load_council_verdicts + JevSemanticEvaluator
    manifest_path = tmp_path / "council" / "manifest.json"
    manifest_meta = evaluator_jev.emit_council_manifest(repo, evidence, manifest_path)
    assert Path(manifest_meta["manifest_path"]).is_file()
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.exorcist_cells.evaluator_jev", "emit_council_manifest"),
        organ_id="fractalpus.exorcist_cells.evaluator_jev",
        action="emit_council_manifest",
    )

    verdicts_file = tmp_path / "verdicts.json"
    verdicts_file.write_text(
        json.dumps([j.to_dict() for j in judgments], indent=2),
        encoding="utf-8",
    )
    loaded = evaluator_jev.load_council_verdicts(verdicts_file)
    assert len(loaded) == len(judgments)
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.exorcist_cells.evaluator_jev", "load_council_verdicts"),
        organ_id="fractalpus.exorcist_cells.evaluator_jev",
        action="load_council_verdicts",
    )

    def _ask_pack_stub(state: dict[str, Any], questions: list[dict[str, Any]], **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            status="ok",
            requested_model=kwargs.get("model", "jev-1.16.0"),
            answered_model="jev-1.16.0",
            call_id="call-jev-wn107",
            latency_ms=12.5,
            input_tokens=40,
            output_tokens=20,
            receipt_path=str(tmp_path / "jev_receipts.jsonl"),
            receipt_emitted=True,
            fallback_reason=None,
            error_code=None,
            answer={
                "answers": {
                    "is_real_security_invariant": {"noul": 0.9},
                    "is_laundered_hedge": {"noul": 0.05},
                    "is_unjustified_ai_cap": {"noul": 0.02},
                    "is_bureaucratic_theater": {"noul": 0.01},
                    "classification": {"choice": "keep_real_invariant"},
                    "intent_erosion": {"score": 0.0},
                }
            },
        )

    jev_eval = evaluator_jev.JevSemanticEvaluator(ask_pack_fn=_ask_pack_stub)
    jev_judgments, jev_receipts = jev_eval.evaluate(evidence)
    assert jev_judgments
    assert jev_receipts
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.exorcist_cells.evaluator_jev", "jev_evaluate"),
        organ_id="fractalpus.exorcist_cells.evaluator_jev",
        action="jev_evaluate",
    )

    # renderer: render_exorcism_report_markdown + _persist_exorcism_receipt
    report_md = renderer.render_exorcism_report_markdown(assessment, compost_result=compost_res)
    assert "# Exorcism Report" in report_md
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.exorcist_cells.renderer", "render_exorcism_report_markdown"),
        organ_id="fractalpus.exorcist_cells.renderer",
        action="render_exorcism_report_markdown",
    )

    receipt_obj = renderer._build_exorcism_receipt(assessment, compost_result=compost_res)
    receipt_path = renderer._persist_exorcism_receipt(repo, receipt_obj)
    assert receipt_path.is_file()
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.exorcist_cells.renderer", "persist_exorcism_receipt"),
        organ_id="fractalpus.exorcist_cells.renderer",
        action="persist_exorcism_receipt",
    )


# ---------------------------------------------------------------------------
# 2. fractalpus.supervisor wiring
# ---------------------------------------------------------------------------


def test_supervisor_common_cards_lifecycle_liveness_wiring(ops_dir: Path, tmp_path: Path) -> None:
    # common: classify_terminal_status (effective + invoked-only)
    classified_ok = supervisor_common.classify_terminal_status("done", {"summary": "all green"})
    assert classified_ok["is_terminal"] is True
    assert classified_ok["terminal_status"] == "completed"
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.common", "classify_terminal_status"),
        organ_id="fractalpus.supervisor.common",
        action="classify_terminal_status",
    )

    unk_ops = tmp_path / "ops_unknown_status"
    unk_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(unk_ops))
        classified_unk = supervisor_common.classify_terminal_status("in_progress")
    assert classified_unk["is_terminal"] is False
    _assert_invoked_only(
        _events_for(unk_ops, "fractalpus.supervisor.common", "classify_terminal_status"),
        organ_id="fractalpus.supervisor.common",
        action="classify_terminal_status",
    )

    # common: notify_and_maybe_retire_on_done
    notified: list[tuple[str, str]] = []
    retired: list[str] = []
    done_receipt = supervisor_common.notify_and_maybe_retire_on_done(
        cid="child-done-1",
        slot="worker_a",
        done_data={"status": "completed", "summary": "finished"},
        done_path=tmp_path / "DONE.json",
        parent_conversation_id="parent-1",
        send_fn=lambda pcid, msg: notified.append((pcid, msg)),
        active_children_fn=lambda _cid: [],
        retire_fn=lambda cid, archive=True: retired.append(cid),
    )
    assert done_receipt["notified_parent"] is True
    assert done_receipt["retired"] is True
    assert notified and retired
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.common", "notify_and_maybe_retire_on_done"),
        organ_id="fractalpus.supervisor.common",
        action="notify_and_maybe_retire_on_done",
    )

    # cards: prune_shift_cards + rebind_children
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    (shifts_dir / "cid-archived.json").write_text(
        json.dumps({"conversation_id": "cid-archived", "archived": True, "status": "active"}),
        encoding="utf-8",
    )
    (shifts_dir / "cid-live.json").write_text(
        json.dumps({
            "conversation_id": "cid-live",
            "parent_conversation_id": "parent-old",
            "slot": "slot_live",
            "status": "running",
        }),
        encoding="utf-8",
    )
    prune_res = cards.prune_shift_cards(shifts_dir=str(shifts_dir))
    assert prune_res["pruned_count"] >= 1
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.cards", "prune_shift_cards"),
        organ_id="fractalpus.supervisor.cards",
        action="prune_shift_cards",
    )

    manifest_path = tmp_path / "rebind_manifest.json"
    manifest_path.write_text(
        json.dumps({
            "parent_conversation_id": "parent-old",
            "shifts_dir": str(shifts_dir),
            "conversations": [
                {
                    "slot": "slot_live",
                    "conversation_id": "cid-live",
                    "parent_conversation_id": "parent-old",
                    "status": "running",
                }
            ],
        }),
        encoding="utf-8",
    )
    rebind_res, rebind_rc = cards.rebind_children(
        manifest_path=manifest_path,
        new_parent_cid="parent-new",
        no_notify=True,
    )
    assert rebind_rc == 0
    assert rebind_res.get("rebound") or rebind_res.get("rebound_count", 0) >= 1
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.cards", "rebind_children"),
        organ_id="fractalpus.supervisor.cards",
        action="rebind_children",
    )

    # lifecycle: collect_live_shift_snapshot + retire_conversation_tree
    repo_root = tmp_path / "snap_repo"
    repo_root.mkdir(parents=True, exist_ok=True)

    def _fake_runner(cmd: list[str], **_kw: Any) -> tuple[int, str, str]:
        if "rev-parse" in cmd:
            return 0, "abc1234\n", ""
        if "status" in cmd:
            return 0, "## main\n", ""
        if "worktree" in cmd:
            return 0, f"worktree {repo_root}\nHEAD abc1234\nbranch refs/heads/main\n\n", ""
        if "pr" in cmd or "issue" in cmd:
            return 0, "[]", ""
        return 0, "", ""

    snap = lifecycle.collect_live_shift_snapshot(
        repo_root=repo_root,
        ops_dir=ops_dir,
        manifest_path=manifest_path,
        run_cmd=_fake_runner,
    )
    assert snap["git_head"] == "abc1234"
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.lifecycle", "collect_live_shift_snapshot"),
        organ_id="fractalpus.supervisor.lifecycle",
        action="collect_live_shift_snapshot",
    )

    cs_calls: list[str] = []

    def _fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        cs_calls.append(method)
        if method == "GetConversation":
            return {"conversation": {"annotations": {"title": "Live Task", "tags": []}}}
        return {"ok": True}

    retire_res = lifecycle.retire_conversation_tree(
        "cid-live",
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        manifest_path=str(manifest_path),
        call_cs_fn=_fake_cs,
    )
    assert retire_res.get("retired") == "cid-live"
    assert "UpdateConversation" in cs_calls
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.lifecycle", "retire_conversation_tree"),
        organ_id="fractalpus.supervisor.lifecycle",
        action="retire_conversation_tree",
    )

    # liveness: has_active_descendants + check_child_liveness
    (shifts_dir / "cid-child.json").write_text(
        json.dumps({
            "conversation_id": "cid-child",
            "parent_conversation_id": "cid-parent-live",
            "slot": "child_slot",
            "status": "running",
        }),
        encoding="utf-8",
    )
    desc = liveness.has_active_descendants("cid-parent-live", shifts_dir)
    assert "cid-child" in desc
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.liveness", "has_active_descendants"),
        organ_id="fractalpus.supervisor.liveness",
        action="has_active_descendants",
    )

    live_status = liveness.check_child_liveness("cid-parent-live", shifts_dir)
    assert live_status["busy"] is True
    assert live_status["children_busy"] is True
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.liveness", "check_child_liveness"),
        organ_id="fractalpus.supervisor.liveness",
        action="check_child_liveness",
    )


def test_supervisor_stall_telemetry_watch_wiring(ops_dir: Path, tmp_path: Path) -> None:
    # stall: evaluate_stall_idle
    idle_evt = stall.evaluate_stall_idle(
        "slot_a",
        "cid-a",
        conv_state="IDLE",
        last_progress_ts=10.0,
        now_ts=300.0,
        stall_seconds=180.0,
        liveness={"busy": False},
    )
    assert idle_evt is not None and idle_evt["event"] == supervisor_common.EVENT_STALL_IDLE
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.stall", "evaluate_stall_idle"),
        organ_id="fractalpus.supervisor.stall",
        action="evaluate_stall_idle",
    )

    # stall: evaluate_stall_subtree
    sub_evt = stall.evaluate_stall_subtree(
        "slot_b",
        "cid-b",
        conv_state="IDLE",
        last_subtree_progress_ts=10.0,
        now_ts=300.0,
        stall_seconds=180.0,
        liveness={"children_busy": True, "active_descendants": ["cid-kid"], "reason": "children_active"},
    )
    assert sub_evt is not None and sub_evt["event"] == supervisor_common.EVENT_STALL_SUBTREE
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.stall", "evaluate_stall_subtree"),
        organ_id="fractalpus.supervisor.stall",
        action="evaluate_stall_subtree",
    )

    # stall: evaluate_blast_quarantine
    bq_evt = stall.evaluate_blast_quarantine(
        "slot_c",
        "cid-c",
        owned_globs=["src/owned/**"],
        touched_files=["src/outside/secret.py"],
    )
    assert bq_evt is not None and bq_evt["event"] == supervisor_common.EVENT_BLAST_QUARANTINE
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.stall", "evaluate_blast_quarantine"),
        organ_id="fractalpus.supervisor.stall",
        action="evaluate_blast_quarantine",
    )

    # stall: attempt_one_for_one_restart
    budget = stall.RestartBudget(max_restarts=1)
    entry = {"slot": "slot_d", "conversation_id": "cid-old"}
    rst_evt = stall.attempt_one_for_one_restart(
        entry,
        reason="stall_idle",
        budget=budget,
        restart_fn=lambda _entry, _reason: "cid-new",
    )
    assert rst_evt["event"] == supervisor_common.EVENT_RESTART_TRIGGERED
    assert entry["conversation_id"] == "cid-new"
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.stall", "attempt_one_for_one_restart"),
        organ_id="fractalpus.supervisor.stall",
        action="attempt_one_for_one_restart",
    )

    # telemetry: load_pcp_telemetry (found effective + missing invoked-only)
    art_dir = tmp_path / "artifact"
    state_file = art_dir / "scratch" / ".pcp_state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps({"conversation_id": "cid-tel", "steps": 42, "compactions": 1}),
        encoding="utf-8",
    )
    tel = telemetry.load_pcp_telemetry("cid-tel", artifact_dir=str(art_dir))
    assert tel.get("steps") == 42
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.telemetry", "load_pcp_telemetry"),
        organ_id="fractalpus.supervisor.telemetry",
        action="load_pcp_telemetry",
    )

    miss_ops = tmp_path / "ops_tel_miss"
    miss_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(miss_ops))
        miss_tel = telemetry.load_pcp_telemetry("cid-missing-tel")
    assert miss_tel == {}
    _assert_invoked_only(
        _events_for(miss_ops, "fractalpus.supervisor.telemetry", "load_pcp_telemetry"),
        organ_id="fractalpus.supervisor.telemetry",
        action="load_pcp_telemetry",
    )

    # watch: validate_supervisor_contract
    val_res = watch.validate_supervisor_contract(
        [{"slot": "s1", "conversation_id": "c1", "pcp_level": "L2"}],
    )
    assert val_res["valid"] is True
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.watch", "validate_supervisor_contract"),
        organ_id="fractalpus.supervisor.watch",
        action="validate_supervisor_contract",
    )

    # watch: route_supervisor_pivot
    ctrl = PivotController()
    piv_evt = watch.build_typed_pivot_event(
        supervisor_common.EVENT_STALL_IDLE,
        source_id="slot_p",
        evidence={"idle_s": 250},
        reason="idle timeout",
    )
    decision = watch.route_supervisor_pivot(
        ctrl,
        piv_evt,
        restart_fn=lambda: (True, "plan-wn107", ("restart_slot_p",)),
    )
    assert decision is not None
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.watch", "route_supervisor_pivot"),
        organ_id="fractalpus.supervisor.watch",
        action="route_supervisor_pivot",
    )

    # watch: record_supervisor_outcome (effective + None store invoked-only)
    cal_store = CalibrationStore(tmp_path / "calibration.jsonl")
    cal_rec = watch.record_supervisor_outcome(
        cal_store,
        evaluator_id="eval_wn107",
        raw_output="DONE",
        confidence=1.0,
        outcome=OutcomeLabel.TP,
    )
    assert cal_rec is not None
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.watch", "record_supervisor_outcome"),
        organ_id="fractalpus.supervisor.watch",
        action="record_supervisor_outcome",
    )

    no_store_ops = tmp_path / "ops_no_store"
    no_store_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(no_store_ops))
        none_rec = watch.record_supervisor_outcome(
            None,
            evaluator_id="eval_none",
            raw_output="DONE",
            confidence=0.5,
            outcome=OutcomeLabel.TP,
        )
    assert none_rec is None
    _assert_invoked_only(
        _events_for(no_store_ops, "fractalpus.supervisor.watch", "record_supervisor_outcome"),
        organ_id="fractalpus.supervisor.watch",
        action="record_supervisor_outcome",
    )

    # watch: restore_persisted_watches (effective + missing file invoked-only)
    child_dir = tmp_path / "child_out"
    child_dir.mkdir(parents=True, exist_ok=True)
    done_file = child_dir / "DONE.json"
    done_file.write_text(
        json.dumps({"conversation_id": "cid-w1", "slot": "slot_w1", "status": "completed", "summary": "done"}),
        encoding="utf-8",
    )
    watch_manifest = tmp_path / "watch_manifest.json"
    watch_manifest.write_text(
        json.dumps({
            "conversations": [
                {"slot": "slot_w1", "conversation_id": "cid-w1", "done_sentinel": str(done_file)}
            ]
        }),
        encoding="utf-8",
    )
    watches_file = ops_dir / "bus_watches.json"
    watches_file.write_text(
        json.dumps({
            "watches": {
                "watch-1": {
                    "watch_id": "watch-1",
                    "status": "active",
                    "parent_cid": "parent-w",
                    "manifest_path": str(watch_manifest),
                    "mode": "all",
                }
            }
        }),
        encoding="utf-8",
    )
    w_sent: list[tuple[str, str]] = []
    restore_res = watch.restore_persisted_watches(
        watches_file,
        send_fn=lambda pcid, msg: w_sent.append((pcid, msg)),
        inbox_dir=ops_dir / "bus_inbox",
    )
    assert restore_res["restored"] >= 1
    assert restore_res["notified"] >= 1
    assert w_sent
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.supervisor.watch", "restore_persisted_watches"),
        organ_id="fractalpus.supervisor.watch",
        action="restore_persisted_watches",
    )

    miss_w_ops = tmp_path / "ops_watch_miss"
    miss_w_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(miss_w_ops))
        miss_w = watch.restore_persisted_watches(tmp_path / "does_not_exist_watches.json")
    assert miss_w["restored"] == 0
    _assert_invoked_only(
        _events_for(miss_w_ops, "fractalpus.supervisor.watch", "restore_persisted_watches"),
        organ_id="fractalpus.supervisor.watch",
        action="restore_persisted_watches",
    )


# ---------------------------------------------------------------------------
# 3. #unlimited scaling (>300 inflight entries, no 256 cap)
# ---------------------------------------------------------------------------


def test_supervisor_watch_unlimited_inflight_scaling(ops_dir: Path, tmp_path: Path) -> None:
    count = 320
    entries = [
        {
            "slot": f"slot_{idx}",
            "conversation_id": f"cid-scale-{idx}",
            "pcp_level": "L2",
            "done_sentinel": str(tmp_path / f"done_{idx}.json"),
        }
        for idx in range(count)
    ]
    for e in entries:
        Path(e["done_sentinel"]).write_text(
            json.dumps({
                "conversation_id": e["conversation_id"],
                "slot": e["slot"],
                "status": "completed",
            }),
            encoding="utf-8",
        )

    contract_res = watch.validate_supervisor_contract(entries, adaptive_inflight=True)
    assert contract_res["valid"] is True
    assert contract_res["entry_count"] == count
    assert contract_res["watched_entry_count"] == count
    assert contract_res["adaptive_inflight"] is True
    parsed_bounds = OrgRuntimeBounds.from_dict(contract_res["bounds"])
    assert isinstance(parsed_bounds, OrgRuntimeBounds)
    assert parsed_bounds.to_dict() == contract_res["bounds"]
    assert contract_res["bounds"]["max_inflight_tasks"] == OrgRuntimeBounds().max_inflight_tasks

    static_res = watch.validate_supervisor_contract(entries[:2], adaptive_inflight=False)
    assert static_res["valid"] is True
    assert static_res["watched_entry_count"] == 2
    assert static_res["adaptive_inflight"] is False
    assert OrgRuntimeBounds.from_dict(static_res["bounds"]).to_dict() == static_res["bounds"]

    manifest_path = tmp_path / "scale_manifest.json"
    manifest_path.write_text(
        json.dumps({"conversations": entries}),
        encoding="utf-8",
    )
    args = argparse.Namespace(
        manifest=str(manifest_path),
        registry_json="",
        all_active=False,
        slots="",
        include_retired=False,
        shifts_dir=str(tmp_path / "shifts_empty"),
        only_done=False,
        swarm_idle_grace=10.0,
        stall_seconds=60.0,
        loop_threshold=3,
        ring_buffer_size=12,
        max_restarts=0,
        events_out="",
        strict_contract=False,
        max_inflight_tasks=None,
        max_replan_passes=3,
        calibration_out="",
        wake_mode="all",
        interval=0.0,
        max_wait=1.0,
        heartbeat_sec=0.0,
        summary=True,
    )
    rc = watch.cmd_watch(
        args,
        get_conv_state_fn=lambda _cid: "IDLE",
        sleep_fn=lambda _s: None,
    )
    assert rc == 0


# ---------------------------------------------------------------------------
# 4. Fail-open resilience when ledger_emitter.record_organ_activation raises
# ---------------------------------------------------------------------------


def test_exorcist_and_supervisor_fail_open_on_ledger_error(
    ops_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated ledger failure")

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _boom)

    # Exorcist fail-open
    ex_res = exorcist_models.emit_exorcist_decision_effect(
        organ_id="fractalpus.exorcist_cells.models",
        action="fail_open_check",
        consumer_id="exorcist.test_consumer",
        activation_mechanism="test:fail_open_check",
        before="a",
        after="b",
        receipt_id="rx-fail-open",
        effective=True,
    )
    assert ex_res is None

    # Supervisor fail-open
    sup_res = supervisor_common.classify_terminal_status("completed", {"summary": "still works"})
    assert sup_res["is_terminal"] is True
    assert sup_res["terminal_status"] == "completed"


# ---------------------------------------------------------------------------
# 5. Regression tests for findings 1-6 (provenance, O(N) polling, nonblocking,
#    crash_count, OrgRuntimeBounds round-trip, cross-repo ops_dir)
# ---------------------------------------------------------------------------


def _assert_invoked_only_with(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    action: str,
    provenance: str = "live_execution",
    crash_count: int = 0,
) -> None:
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    effective = [e for e in events if e.get("event_type") == "effective"]
    assert invoked, f"expected invoked event for {organ_id}:{action}, got {events}"
    assert not effective, f"expected NO effective event for {organ_id}:{action}, got {effective}"
    for inv in invoked:
        assert inv.get("provenance") == provenance
        detail = inv.get("detail") or {}
        assert detail.get("decision_effect_state") == "INVOKED"
        assert detail.get("operational_credit") == 0.0
        _assert_contract(detail, organ_id=organ_id, action=action)
        effect = detail.get("decision_effect")
        assert isinstance(effect, dict)
        assert effect.get("provenance") == provenance
        assert effect.get("claimed_state") == "INVOKED"
        assert effect.get("crash_count") == crash_count
        delta = effect.get("behavioral_delta")
        assert isinstance(delta, dict) and delta.get("changed") is False


def test_finding1_dry_run_and_noop_semantics(ops_dir: Path, tmp_path: Path) -> None:
    # prune_shift_cards dry_run=True -> provenance="dry_run", effective=False
    shifts_dry = tmp_path / "shifts_dry"
    shifts_dry.mkdir(parents=True, exist_ok=True)
    (shifts_dry / "cid-arch.json").write_text(
        json.dumps({"conversation_id": "cid-arch", "archived": True, "status": "active"}),
        encoding="utf-8",
    )
    dry_prune = cards.prune_shift_cards(shifts_dir=str(shifts_dry), dry_run=True)
    assert dry_prune["dry_run"] is True
    _assert_invoked_only_with(
        _events_for(ops_dir, "fractalpus.supervisor.cards", "prune_shift_cards"),
        organ_id="fractalpus.supervisor.cards",
        action="prune_shift_cards",
        provenance="dry_run",
        crash_count=0,
    )

    # prune_shift_cards dry_run=False with 0 pruned -> live_execution, effective=False
    noop_ops = tmp_path / "ops_prune_noop"
    noop_ops.mkdir(parents=True, exist_ok=True)
    shifts_noop = tmp_path / "shifts_noop"
    shifts_noop.mkdir(parents=True, exist_ok=True)
    (shifts_noop / "cid-active.json").write_text(
        json.dumps({"conversation_id": "cid-active", "archived": False, "status": "running"}),
        encoding="utf-8",
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(noop_ops))
        noop_prune = cards.prune_shift_cards(shifts_dir=str(shifts_noop), dry_run=False)
    assert noop_prune["pruned_count"] == 0
    _assert_invoked_only_with(
        _events_for(noop_ops, "fractalpus.supervisor.cards", "prune_shift_cards"),
        organ_id="fractalpus.supervisor.cards",
        action="prune_shift_cards",
        provenance="live_execution",
        crash_count=0,
    )

    # rotate_conversation dry_run=True -> provenance="dry_run", effective=False
    handoff_dir = tmp_path / "handoff"
    handoff_dir.mkdir(parents=True, exist_ok=True)
    (handoff_dir / "SHIFT_HANDOFF.json").write_text(
        json.dumps({"from_cid": "cid-old", "new_cid": "cid-new"}),
        encoding="utf-8",
    )
    (handoff_dir / "SHIFT_HANDOFF.md").write_text("# Handoff\n\nReady.\n", encoding="utf-8")
    rot_res = lifecycle.rotate_conversation(
        "cid-old",
        handoff_dir,
        "yellow",
        new_cid="cid-new",
        shifts_dir=str(shifts_noop),
        dry_run=True,
    )
    assert rot_res["dry_run"] is True
    _assert_invoked_only_with(
        _events_for(ops_dir, "fractalpus.supervisor.lifecycle", "rotate_conversation"),
        organ_id="fractalpus.supervisor.lifecycle",
        action="rotate_conversation",
        provenance="dry_run",
        crash_count=0,
    )

    # restore_persisted_watches with empty registry -> live_execution, effective=False
    empty_w_ops = tmp_path / "ops_empty_watches"
    empty_w_ops.mkdir(parents=True, exist_ok=True)
    empty_watches_file = empty_w_ops / "bus_watches.json"
    empty_watches_file.write_text(json.dumps({"watches": {}}), encoding="utf-8")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(empty_w_ops))
        empty_res = watch.restore_persisted_watches(empty_watches_file)
    assert empty_res["restored"] == 0
    assert empty_res["notified"] == 0
    _assert_invoked_only_with(
        _events_for(empty_w_ops, "fractalpus.supervisor.watch", "restore_persisted_watches"),
        organ_id="fractalpus.supervisor.watch",
        action="restore_persisted_watches",
        provenance="live_execution",
        crash_count=0,
    )


def test_finding2_cmd_watch_pending_sentinel_checks_linear(ops_dir: Path, tmp_path: Path) -> None:
    def _run_pending(count: int, wake_mode: str) -> int:
        entries = [
            {
                "slot": f"p_{idx}",
                "conversation_id": f"cid-pend-{wake_mode}-{count}-{idx}",
                "pcp_level": "L2",
                "done_sentinel": str(tmp_path / f"missing_{wake_mode}_{count}_{idx}.json"),
            }
            for idx in range(count)
        ]
        manifest_path = tmp_path / f"pending_{wake_mode}_{count}.json"
        manifest_path.write_text(json.dumps({"conversations": entries}), encoding="utf-8")
        sentinel_checks = 0

        def _counting_check_done(
            done_path: Path,
            expected_cid: str = "",
            expected_slot: str = "",
        ) -> tuple[bool, str]:
            nonlocal sentinel_checks
            sentinel_checks += 1
            return (False, "missing")

        args = argparse.Namespace(
            manifest=str(manifest_path),
            registry_json="",
            all_active=False,
            slots="",
            include_retired=False,
            shifts_dir=str(tmp_path / "shifts_empty"),
            only_done=False,
            swarm_idle_grace=10.0,
            stall_seconds=60.0,
            loop_threshold=3,
            ring_buffer_size=12,
            max_restarts=0,
            events_out="",
            strict_contract=False,
            max_inflight_tasks=None,
            max_replan_passes=3,
            calibration_out="",
            wake_mode=wake_mode,
            interval=0.0,
            max_wait=0.0,
            heartbeat_sec=0.0,
            summary=True,
        )
        rc = watch.cmd_watch(
            args,
            get_conv_state_fn=lambda _cid: "RUNNING",
            check_done_fn=_counting_check_done,
            sleep_fn=lambda _s: None,
        )
        assert rc == 2
        return sentinel_checks

    # all mode: initial local scan + single post-RPC batch re-check = 2 * N (never O(N^2))
    checks_all_80 = _run_pending(80, "all")
    checks_all_160 = _run_pending(160, "all")
    assert checks_all_80 <= 2 * 80
    assert checks_all_160 <= 2 * 160
    assert checks_all_160 <= 2.5 * checks_all_80

    # any mode: initial local scan + per-child pre-RPC & post-RPC refresh = 3 * N (never O(N^2))
    checks_any_80 = _run_pending(80, "any")
    assert checks_any_80 <= 3 * 80


def test_finding3_nonblocking_healthy_poll_under_ledger_lock_contention(
    ops_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_record = ledger_emitter.record_organ_activation
    release_evt = threading.Event()
    blocked_calls: list[str] = []
    done_evts: list[threading.Event] = []
    state_lock = threading.Lock()

    def _contended_record(organ_id: str, *args: Any, **kwargs: Any) -> Any:
        phase = str(kwargs.get("phase") or "")
        if phase.startswith("supervisor:evaluate_stall_"):
            finished = threading.Event()
            with state_lock:
                blocked_calls.append(phase)
                done_evts.append(finished)
            try:
                release_evt.wait(timeout=5.0)
            finally:
                finished.set()
            return None
        return real_record(organ_id, *args, **kwargs)

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _contended_record)
    try:
        # Direct nonblocking healthy calls return immediately while ledger lock is contended.
        t_start = time.monotonic()
        assert (
            stall.evaluate_stall_idle(
                "slot_nb_a",
                "cid-nb-a",
                conv_state="RUNNING",
                last_progress_ts=10.0,
                now_ts=20.0,
                stall_seconds=180.0,
                nonblocking=True,
            )
            is None
        )
        assert (
            stall.evaluate_stall_subtree(
                "slot_nb_b",
                "cid-nb-b",
                conv_state="IDLE",
                last_subtree_progress_ts=10.0,
                now_ts=20.0,
                stall_seconds=180.0,
                liveness={"children_busy": False, "swarm_busy": False},
                nonblocking=True,
            )
            is None
        )
        assert (time.monotonic() - t_start) < 1.0

        # cmd_watch hot polling passes nonblocking=True and must not stall on contended stall telemetry.
        entries = [
            {
                "slot": f"nb_{idx}",
                "conversation_id": f"cid-nb-watch-{idx}",
                "pcp_level": "L2",
                "done_sentinel": str(tmp_path / f"nb_missing_{idx}.json"),
            }
            for idx in range(4)
        ]
        manifest_path = tmp_path / "nb_manifest.json"
        manifest_path.write_text(json.dumps({"conversations": entries}), encoding="utf-8")
        args = argparse.Namespace(
            manifest=str(manifest_path),
            registry_json="",
            all_active=False,
            slots="",
            include_retired=False,
            shifts_dir=str(tmp_path / "shifts_empty"),
            only_done=False,
            swarm_idle_grace=10.0,
            stall_seconds=60.0,
            loop_threshold=3,
            ring_buffer_size=12,
            max_restarts=0,
            events_out="",
            strict_contract=False,
            max_inflight_tasks=None,
            max_replan_passes=3,
            calibration_out="",
            wake_mode="all",
            interval=0.0,
            max_wait=0.0,
            heartbeat_sec=0.0,
            summary=True,
        )
        t_watch = time.monotonic()
        rc = watch.cmd_watch(
            args,
            get_conv_state_fn=lambda _cid: "RUNNING",
            sleep_fn=lambda _s: None,
        )
        assert rc == 2
        assert (time.monotonic() - t_watch) < 1.0
        assert blocked_calls
    finally:
        release_evt.set()
        for ev in done_evts:
            ev.wait(timeout=2.0)

    # Triggered stall events stay synchronous and immediately emit invoked + effective.
    sync_ops = tmp_path / "ops_sync_stall"
    sync_ops.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ledger_emitter, "record_organ_activation", real_record)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(sync_ops))
    idle_evt = stall.evaluate_stall_idle(
        "slot_trig_a",
        "cid-trig-a",
        conv_state="IDLE",
        last_progress_ts=10.0,
        now_ts=300.0,
        stall_seconds=180.0,
        liveness={"busy": False},
    )
    assert idle_evt is not None and idle_evt["event"] == supervisor_common.EVENT_STALL_IDLE
    _assert_paired_effective(
        _events_for(sync_ops, "fractalpus.supervisor.stall", "evaluate_stall_idle"),
        organ_id="fractalpus.supervisor.stall",
        action="evaluate_stall_idle",
    )

    sub_evt = stall.evaluate_stall_subtree(
        "slot_trig_b",
        "cid-trig-b",
        conv_state="IDLE",
        last_subtree_progress_ts=10.0,
        now_ts=300.0,
        stall_seconds=180.0,
        liveness={"children_busy": True, "active_descendants": ["cid-sub"], "reason": "active"},
    )
    assert sub_evt is not None and sub_evt["event"] == supervisor_common.EVENT_STALL_SUBTREE
    _assert_paired_effective(
        _events_for(sync_ops, "fractalpus.supervisor.stall", "evaluate_stall_subtree"),
        organ_id="fractalpus.supervisor.stall",
        action="evaluate_stall_subtree",
    )


def test_finding4_normal_invoked_only_zero_crash_count(ops_dir: Path, tmp_path: Path) -> None:
    # classify_terminal_status("running") is a normal invoked-only outcome with crash_count=0
    running_res = supervisor_common.classify_terminal_status("running")
    assert running_res["is_terminal"] is False
    _assert_invoked_only_with(
        _events_for(ops_dir, "fractalpus.supervisor.common", "classify_terminal_status"),
        organ_id="fractalpus.supervisor.common",
        action="classify_terminal_status",
        crash_count=0,
    )

    # Valid JSON config with 0 numeric constants is a normal invoked-only outcome with crash_count=0
    extracted: list[dict[str, Any]] = []
    harvester_config._harvest_json_numeric_constants(
        "metadata.json",
        json.dumps({"name": "demo", "enabled": True, "tags": ["a", "b"]}),
        extracted,
    )
    assert extracted == []
    _assert_invoked_only_with(
        _events_for(ops_dir, "fractalpus.exorcist_cells.harvester_config", "harvest_json_numeric_constants"),
        organ_id="fractalpus.exorcist_cells.harvester_config",
        action="harvest_json_numeric_constants",
        crash_count=0,
    )

    # classify_three_buckets with empty judgments is a normal invoked-only outcome with crash_count=0
    repo = _make_sample_repo(tmp_path / "repo_zero_crash", init_git=False)
    evidence = harvester_structural.harvest_repo_evidence(repo)
    classifier.classify_three_buckets([], evidence)
    _assert_invoked_only_with(
        _events_for(ops_dir, "fractalpus.exorcist_cells.classifier", "classify_three_buckets"),
        organ_id="fractalpus.exorcist_cells.classifier",
        action="classify_three_buckets",
        crash_count=0,
    )


def test_finding6_cross_repo_exorcist_ops_dir_consistency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    cwd_repo = tmp_path / "cwd_workspace"
    cwd_repo.mkdir(parents=True, exist_ok=True)
    target_repo = _make_sample_repo(tmp_path / "external_target_repo", init_git=False)
    monkeypatch.chdir(cwd_repo)

    evidence = harvester_structural.harvest_repo_evidence(target_repo)
    judgments = _make_sample_judgments()
    classifier.classify_three_buckets(judgments, evidence)
    assessment = classifier.evaluate_evidence_with_intelligence(evidence, council_verdicts=judgments)
    renderer.render_exorcism_report_markdown(assessment)
    receipt_obj = renderer._build_exorcism_receipt(assessment)
    receipt_path = renderer._persist_exorcism_receipt(target_repo, receipt_obj)
    assert receipt_path.is_file()

    cwd_ledger = cwd_repo / ".ops" / "capability_ledger.jsonl"
    target_ops = target_repo / ".ops"
    target_ledger = target_ops / "capability_ledger.jsonl"
    assert not cwd_ledger.exists()
    assert target_ledger.is_file()

    expected_pairs = [
        ("fractalpus.exorcist_cells.harvester_structural", "harvest_repo_evidence"),
        ("fractalpus.exorcist_cells.classifier", "classify_three_buckets"),
        ("fractalpus.exorcist_cells.classifier", "evaluate_evidence_with_intelligence"),
        ("fractalpus.exorcist_cells.renderer", "render_exorcism_report_markdown"),
        ("fractalpus.exorcist_cells.renderer", "persist_exorcism_receipt"),
    ]
    for organ_id, action in expected_pairs:
        evts = _events_for(target_ops, organ_id, action)
        _assert_paired_effective(evts, organ_id=organ_id, action=action)
        for ev in evts:
            effect = (ev.get("detail") or {}).get("decision_effect") or {}
            assert effect.get("crash_count") == 0

