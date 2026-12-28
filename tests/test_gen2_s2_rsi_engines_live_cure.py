"""Behavioral tests for Gen2 S2 RSI engine live cures (GEPA archive, Taste-Sauce Jev, Antibody compiler)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.arena import gepa_evolve_loop
from fractalpus.arena.gepa_evolve_loop import GepaEvolveConfig, run_gepa_evolve_loop
from fractalpus.arena.pareto_archive import ParetoArchive
from fractalpus.commands.verify_falsify_cmd import cmd_verify_falsify
from fractalpus.graveyard_cells.astra_antibody_compiler import (
    compile_graveyard_scars,
    evaluate_antibodies,
)
from fractalpus.rsi._io import sha256_bytes
from fractalpus.rsi.pareto_evolver import (
    FirewallCheckResult,
    JevReflectionResult,
    MutationProposalRecord,
)
from fractalpus.smartscripts.jev_s1_adapter import validate_wire_questions
from fractalpus.smartscripts.taste_sauce_crystallizer import (
    ALL_RUNGS,
    RUNG_0_BLOOD_DETERMINISTIC,
    RUNG_1_JEV_CALIBRATED_GATE,
    RUNG_2_EMBEDDED_DEEPSEEK_S2,
    _build_jev_partition_questions,
    _extract_io_vectors,
    _extract_jev_fields,
    verify_portal_equivalence,
)


def _make_stub_proposal(
    *,
    proposal_id: str,
    after_text: str,
    target_path: str = "pcp/roles/builder.md",
    artifact_kind: str = "prompt_cell",
    parent_id: str | None = None,
) -> MutationProposalRecord:
    patch_sha = sha256_bytes(after_text.encode("utf-8"))
    return MutationProposalRecord(
        proposal_id=proposal_id,
        artifact_kind=artifact_kind,
        target_path=target_path,
        parent_id=parent_id,
        before_text="",
        after_text=after_text,
        patch_sha256=patch_sha,
        char_budget_delta=len(after_text),
        rationale=f"Stub proposal for {proposal_id}",
        reflection=JevReflectionResult(
            evidence_class="offline_dry_run",
            call_id=None,
            model=None,
            status="skipped",
            input_tokens=0,
            output_tokens=0,
            est_cost_usd=0.0,
            latency_ms=0.0,
            rationale="offline",
            recommended_axis="holdout_pass_rate",
            recommended_action="keep",
            fallback_reason="no_jev",
        ),
        firewall=FirewallCheckResult(
            allowed=True,
            target_path=target_path,
            patch_sha256=patch_sha,
            rail_blocked=False,
            privacy_blocked=False,
            eval_harness_blocked=False,
            anti_theater_blocked=False,
            char_budget_exceeded=False,
            duplicate_rejected=False,
            violations=(),
        ),
        created_utc="2026-06-01T12:00:00Z",
    )


# ---------------------------------------------------------------------------
# Bug 1: GEPA Pareto Archive duplicate skip & colliding proposal_id handling
# ---------------------------------------------------------------------------


def test_gepa_rerun_skips_identical_proposal_as_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "gepa_dup"
    after_text = "guidance: keep diffs tight and fast\n"
    prop = _make_stub_proposal(proposal_id="prop-same", after_text=after_text)

    monkeypatch.setattr(
        gepa_evolve_loop,
        "propose_reflective_mutation",
        lambda *args, **kwargs: prop,
    )

    cfg = GepaEvolveConfig(
        work_dir=work_dir,
        repo_root=tmp_path,
        generations=1,
        no_jev=True,
        dry_run=True,
        target_path="pcp/roles/builder.md",
        candidate_after_texts=(after_text,),
    )

    first = run_gepa_evolve_loop(cfg)
    assert first.integrity_ok is True
    assert first.generations_completed == 1
    assert first.outcomes[0].evaluated is True

    second = run_gepa_evolve_loop(cfg)
    assert second.integrity_ok is True
    assert second.duplicate_skipped_count > 0
    assert second.outcomes[0].verdict == "ARCHIVE_DUPLICATE_SKIP"
    assert second.outcomes[0].evaluated is False


def test_gepa_colliding_proposal_id_distinct_patch_disambiguated_and_deduped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "gepa_collide"
    text_a = "guidance: alpha candidate patch\n"
    text_b = "guidance: beta candidate patch distinct\n"
    sha_b = sha256_bytes(text_b.encode("utf-8"))

    prop_a = _make_stub_proposal(proposal_id="prop-collide", after_text=text_a)
    prop_b = _make_stub_proposal(proposal_id="prop-collide", after_text=text_b)

    seq = [prop_a, prop_b]

    def _fake_propose(*args: Any, **kwargs: Any) -> MutationProposalRecord:
        idx = int((kwargs.get("metadata") or {}).get("generation", 0))
        return seq[idx]

    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", _fake_propose)

    cfg = GepaEvolveConfig(
        work_dir=work_dir,
        repo_root=tmp_path,
        generations=2,
        no_jev=True,
        dry_run=True,
        target_path="pcp/roles/builder.md",
        candidate_after_texts=(text_a, text_b),
    )
    report = run_gepa_evolve_loop(cfg)

    assert report.integrity_ok is True
    assert report.generations_completed == 2
    assert report.outcomes[0].candidate_id == "prop-collide"
    second_id = report.outcomes[1].candidate_id
    assert second_id.startswith("prop-collide-g")
    assert sha_b[:8] in second_id

    archive = ParetoArchive(work_dir)
    ok, errors = archive.verify_archive_integrity()
    assert ok is True, f"archive integrity errors: {errors}"
    nodes = archive.nodes()
    assert len(nodes) == 2
    assert {n.candidate_id for n in nodes} == {"prop-collide", second_id}
    assert {n.patch_sha256 for n in nodes} == {prop_a.patch_sha256, prop_b.patch_sha256}

    # Re-running the colliding distinct patch skips cleanly as ARCHIVE_DUPLICATE_SKIP.
    rerun = run_gepa_evolve_loop(cfg)
    assert rerun.integrity_ok is True
    assert rerun.duplicate_skipped_count == 2
    assert all(o.verdict == "ARCHIVE_DUPLICATE_SKIP" for o in rerun.outcomes)
    assert all(o.evaluated is False for o in rerun.outcomes)


def test_gepa_rerun_different_proposal_id_same_content_skips_as_archive_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "gepa_content_dedup"
    after_text = "guidance: identical patch content across distinct proposal ids\n"
    prop_1 = _make_stub_proposal(proposal_id="prop-run1", after_text=after_text)
    prop_2 = _make_stub_proposal(proposal_id="prop-run2", after_text=after_text)

    cfg = GepaEvolveConfig(
        work_dir=work_dir,
        repo_root=tmp_path,
        generations=1,
        no_jev=True,
        dry_run=True,
        target_path="pcp/roles/builder.md",
        candidate_after_texts=(after_text,),
    )

    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: prop_1)
    first = run_gepa_evolve_loop(cfg)
    assert first.integrity_ok is True
    assert first.outcomes[0].evaluated is True
    size_after_first = len(ParetoArchive(work_dir).nodes())

    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: prop_2)
    second = run_gepa_evolve_loop(cfg)
    assert second.integrity_ok is True
    assert second.duplicate_skipped_count == 1
    assert second.outcomes[0].verdict == "ARCHIVE_DUPLICATE_SKIP"
    assert second.outcomes[0].evaluated is False
    assert len(ParetoArchive(work_dir).nodes()) == size_after_first


def test_gepa_concurrent_writer_duplicate_candidate_id_handled_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "gepa_race"
    after_text = "guidance: concurrent insert patch\n"
    prop = _make_stub_proposal(proposal_id="prop-race", after_text=after_text)
    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: prop)

    real_add_node = ParetoArchive.add_node
    calls = {"count": 0}

    def _racing_add_node(self: ParetoArchive, *args: Any, **kwargs: Any) -> Any:
        calls["count"] += 1
        if calls["count"] == 1:
            rival_kwargs = dict(kwargs)
            rival_kwargs["patch_sha256"] = sha256_bytes(b"rival concurrent writer patch")
            rival_kwargs["rationale"] = "inserted by concurrent writer"
            real_add_node(self, *args, **rival_kwargs)
            raise ValueError("Duplicate candidate_id in archive: 'prop-race'")
        return real_add_node(self, *args, **kwargs)

    monkeypatch.setattr(ParetoArchive, "add_node", _racing_add_node)

    cfg = GepaEvolveConfig(
        work_dir=work_dir,
        repo_root=tmp_path,
        generations=1,
        no_jev=True,
        dry_run=True,
        target_path="pcp/roles/builder.md",
        candidate_after_texts=(after_text,),
    )
    report = run_gepa_evolve_loop(cfg)
    assert report.integrity_ok is True
    assert report.generations_completed == 1
    assert calls["count"] >= 2
    assert report.outcomes[0].evaluated is True
    assert report.outcomes[0].candidate_id.startswith("prop-race-g0-")
    ok, errors = ParetoArchive(work_dir).verify_archive_integrity()
    assert ok is True, f"archive integrity errors: {errors}"


# ---------------------------------------------------------------------------
# Bug 2: Taste-Sauce Crystallizer Jev 1.16.0 wire schema & v2 I/O vectors
# ---------------------------------------------------------------------------


def test_build_jev_partition_questions_emits_valid_wire_schema() -> None:
    questions = _build_jev_partition_questions("run pytest on tests/")
    validated = validate_wire_questions(questions)
    assert len(validated) == 3

    by_id = {q["id"]: q for q in validated}
    for q in validated:
        assert isinstance(q.get("instructions"), str) and q["instructions"].strip()

    rung_q = by_id["rung_choice"]
    assert rung_q["type"] == "choice"
    assert isinstance(rung_q["criteria"], dict)
    for rung in ALL_RUNGS:
        assert rung in rung_q["criteria"]

    det_q = by_id["determinism_score"]
    assert det_q["type"] == "score"
    assert isinstance(det_q["criteria"], list)
    assert len(det_q["criteria"]) >= 5
    prefixes = {entry.split(":", 1)[0].strip() for entry in det_q["criteria"]}
    assert {"0", "1", "2", "3", "4"}.issubset(prefixes)

    veto_q = by_id["safety_veto"]
    assert veto_q["type"] == "noul"


def test_extract_jev_fields_unwraps_nested_answers_and_keeps_flat_compat() -> None:
    # Nested live ask_pack shape with choice + ordinal score + float veto
    nested = {
        "answers": {
            "rung_choice": {"choice": RUNG_1_JEV_CALIBRATED_GATE},
            "determinism_score": {"score": 3, "probabilities": {"0": 0.0, "1": 0.0, "2": 0.2, "3": 0.6, "4": 0.2}},
            "safety_veto": {"noul": 0.82},
        }
    }
    rung, conf, veto, uncertain = _extract_jev_fields(nested)
    assert rung == RUNG_1_JEV_CALIBRATED_GATE
    assert conf == pytest.approx(0.75)
    assert veto is True
    assert uncertain is False

    # Nested probabilities-only fallback for rung_choice and determinism_score + cannot-tell veto
    prob_only = {
        "answers": {
            "rung_choice": {
                "probabilities": {
                    RUNG_0_BLOOD_DETERMINISTIC: 0.1,
                    RUNG_2_EMBEDDED_DEEPSEEK_S2: 0.85,
                }
            },
            "determinism_score": {
                "probabilities": {"0": 0.0, "1": 0.0, "2": 0.5, "3": 0.5, "4": 0.0}
            },
            "safety_veto": {"noul": "cannot-tell"},
        }
    }
    rung2, conf2, veto2, uncertain2 = _extract_jev_fields(prob_only)
    assert rung2 == RUNG_2_EMBEDDED_DEEPSEEK_S2
    assert conf2 == pytest.approx(2.5 / 4.0)
    assert veto2 is False
    assert uncertain2 is True

    # Flat scalar backward compatibility
    flat = {
        "rung_choice": RUNG_0_BLOOD_DETERMINISTIC,
        "determinism_score": 0.9,
        "safety_veto": False,
    }
    rung3, conf3, veto3, uncertain3 = _extract_jev_fields(flat)
    assert rung3 == RUNG_0_BLOOD_DETERMINISTIC
    assert conf3 == pytest.approx(0.9)
    assert veto3 is False
    assert uncertain3 is False


def test_extract_jev_fields_ordinal_score_without_probabilities_and_legacy_float() -> None:
    ordinal_only = {
        "answers": {
            "rung_choice": {"choice": RUNG_2_EMBEDDED_DEEPSEEK_S2},
            "determinism_score": {"score": 1},
            "safety_veto": {"noul": 0.1},
        }
    }
    rung, conf, veto, uncertain = _extract_jev_fields(ordinal_only)
    assert rung == RUNG_2_EMBEDDED_DEEPSEEK_S2
    assert conf == pytest.approx(0.25)
    assert veto is False
    assert uncertain is False

    legacy_flat = {
        "rung_choice": RUNG_0_BLOOD_DETERMINISTIC,
        "determinism_score": 0.93,
        "safety_veto": False,
    }
    rung_leg, conf_leg, veto_leg, uncertain_leg = _extract_jev_fields(legacy_flat)
    assert rung_leg == RUNG_0_BLOOD_DETERMINISTIC
    assert conf_leg == pytest.approx(0.93)
    assert veto_leg is False
    assert uncertain_leg is False


def test_extract_io_vectors_v2_and_fail_closed_equivalence() -> None:
    v2_row = {
        "command_skeleton": "pytest tests/unit",
        "argv_template": ["pytest", "tests/unit"],
        "tool_name": "run_command",
        "signature": "run_command:pytest tests/unit",
        "cwd_rel": ".",
        "status": "ok",
        "exit_code": 0,
        "stdout_sha256": "deadbeef",
        "metadata": {"trace_kind": "shell", "stdout_sha256": "deadbeef", "exit_code": 0},
    }
    vectors = _extract_io_vectors(v2_row, [v2_row])
    assert len(vectors) == 1
    vec = vectors[0]
    assert vec["source"] == "observed_trace_v2"
    assert vec["input"]["command_skeleton"] == "pytest tests/unit"
    assert vec["input"]["tool_name"] == "run_command"
    for forbidden_key in ("fingerprint", "stdout_sha256", "stderr_sha256", "exit_code", "status", "duration_ms", "outcome"):
        assert forbidden_key not in vec["input"]
        assert forbidden_key not in vec["input"].get("metadata", {})
    assert vec["output"]["status"] == "ok"
    assert vec["output"]["exit_code"] == 0
    assert vec["output"]["stdout_sha256"] == "deadbeef"
    assert "candidate_output" not in vec

    # PreToolUse and outcome-free records must be rejected.
    pre_row = {
        "event_type": "PreToolUse",
        "tool_name": "run_command",
        "command_skeleton": "pytest tests/unit",
        "status": "ok",
        "exit_code": 0,
    }
    outcome_free = {
        "tool_name": "run_command",
        "command_skeleton": "pytest tests/unit",
        "status": "pending",
        "exit_code": None,
    }
    assert _extract_io_vectors(pre_row, [pre_row]) == []
    assert _extract_io_vectors(outcome_free, [outcome_free]) == []

    ver = verify_portal_equivalence(recorded_io_vectors=vectors)
    assert ver.auto_promoted is False
    assert ver.promotion_status == "candidate_unverified"


# ---------------------------------------------------------------------------
# Bug 3: Graveyard Antibody Compiler v2.0 scars & verify-falsify CLI
# ---------------------------------------------------------------------------


def test_compile_graveyard_scars_ssot_drift_cement_test_and_lifecycle_filters(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    graveyard = tmp_path / ".ops" / "graveyard.jsonl"
    graveyard.parent.mkdir(parents=True, exist_ok=True)

    scars = [
        # Active ssot_drift URL scar excluding docs/ssot.json
        {
            "scar_id": "scar-ssot-url",
            "trigger_matcher": "ssot_drift:https://legacy.example/v1",
            "file_line": "docs/ssot.json:12",
            "tags": ["ssot_drift", "url"],
            "file_globs": ["*.py", "*.json"],
            "reason": "Legacy URL drifted from SSOT",
            "created_at": "2026-05-01T00:00:00Z",
        },
        # Active cement_test scar with deterministic AST predicate signal
        {
            "scar_id": "scar-cement-ast",
            "trigger_matcher": "cement_test:broad_handler",
            "title": "Avoid bare except: in parser helpers",
            "reason": "Swallows KeyboardInterrupt and masks real defects",
            "created_at": "2026-05-01T00:00:00Z",
        },
        # Active cement_test prose-only scar with NO AST predicate -> safely skipped
        {
            "scar_id": "scar-cement-prose",
            "trigger_matcher": "cement_test:vague_style",
            "title": "Keep test names descriptive and readable",
            "reason": "Pure style guidance without deterministic AST rule",
            "created_at": "2026-05-01T00:00:00Z",
        },
        # Inactive scar -> excluded
        {
            "scar_id": "scar-inactive",
            "active": False,
            "trigger_matcher": "ssot_drift:https://inactive.example/v1",
            "tags": ["ssot_drift", "url"],
            "created_at": "2026-05-01T00:00:00Z",
        },
        # Superseded scar -> excluded
        {
            "scar_id": "scar-superseded",
            "superseded_by": "scar-new",
            "trigger_matcher": "ssot_drift:https://superseded.example/v1",
            "tags": ["ssot_drift", "url"],
            "created_at": "2026-05-01T00:00:00Z",
        },
        # Expired via invalid_at in the past -> excluded
        {
            "scar_id": "scar-invalid-at",
            "invalid_at": "2026-05-15T00:00:00Z",
            "trigger_matcher": "ssot_drift:https://expired-ts.example/v1",
            "tags": ["ssot_drift", "url"],
            "created_at": "2026-05-01T00:00:00Z",
        },
        # Expired via status -> excluded
        {
            "scar_id": "scar-status-expired",
            "status": "expired",
            "trigger_matcher": "ssot_drift:https://expired-status.example/v1",
            "tags": ["ssot_drift", "url"],
            "created_at": "2026-05-01T00:00:00Z",
        },
    ]
    graveyard.write_text(
        "\n".join(json.dumps(s) for s in scars) + "\n",
        encoding="utf-8",
    )

    compiled = compile_graveyard_scars(graveyard, now=now)
    by_id = {r.rule_id: r for r in compiled.active_rules}

    assert set(by_id) == {"scar-ssot-url", "scar-cement-ast"}
    assert compiled.expired_rules_skipped >= 2

    ssot_rule = by_id["scar-ssot-url"]
    assert ssot_rule.kind == "regex"
    assert ssot_rule.exclude_files == ("docs/ssot.json",)

    ast_rule = by_id["scar-cement-ast"]
    assert ast_rule.kind == "ast"
    assert ast_rule.ast_predicate == "bare_except"

    # Evaluate against violating non-SSOT Python, excluded SSOT JSON, and clean Python
    ssot_json = tmp_path / "docs" / "ssot.json"
    ssot_json.parent.mkdir(parents=True, exist_ok=True)
    ssot_json.write_text('{"endpoint": "https://legacy.example/v1"}\n', encoding="utf-8")

    bad_py = tmp_path / "bad_client.py"
    bad_py.write_text('URL = "https://legacy.example/v1"\n', encoding="utf-8")

    clean_py = tmp_path / "clean_client.py"
    clean_py.write_text('URL = "https://current.example/v2"\n', encoding="utf-8")

    eval_res = evaluate_antibodies(
        [ssot_json, bad_py, clean_py],
        compiled.active_rules,
        repo_root=tmp_path,
        now=now,
    )
    hit_files = [f["file_path"] for f in eval_res["findings"]]
    assert hit_files == ["bad_client.py"]


def test_verify_falsify_compile_graveyard_json_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    graveyard = tmp_path / ".ops" / "graveyard.jsonl"
    graveyard.parent.mkdir(parents=True, exist_ok=True)
    graveyard.write_text(
        json.dumps(
            {
                "scar_id": "scar-live-cli",
                "trigger_matcher": "ssot_drift:https://legacy.example/v1",
                "file_line": "docs/ssot.json:4",
                "tags": ["ssot_drift", "url"],
                "reason": "Legacy endpoint forbidden outside SSOT",
                "ttl_waves": 3,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    clean_py = tmp_path / "clean_mod.py"
    clean_py.write_text("VALUE = 42\n", encoding="utf-8")

    args = argparse.Namespace(
        json_out=True,
        repo_root=str(tmp_path),
        diff_base="origin/main",
        paths=[str(clean_py)],
        compile_graveyard=True,
        graveyard_path=None,
        findings_json=None,
    )
    rc = cmd_verify_falsify(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["active_antibodies"] > 0
    assert isinstance(payload["compiled_antibodies"], list)
    assert len(payload["compiled_antibodies"]) == payload["active_antibodies"]

    expected_ab_keys = {
        "rule_id",
        "source",
        "severity",
        "kind",
        "expires_at",
        "ttl_waves",
        "file_globs",
        "exclude_files",
        "reason",
    }
    for entry in payload["compiled_antibodies"]:
        assert expected_ab_keys.issubset(entry.keys())

    for compat_key in (
        "status",
        "passed",
        "files_scanned",
        "expired_antibodies_skipped",
        "findings",
        "probe_results",
        "decision_contract",
        "decision_effect",
    ):
        assert compat_key in payload


def test_compile_graveyard_scars_lifecycle_events_and_advice_import_no_fp(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    graveyard = tmp_path / ".ops" / "graveyard.jsonl"
    graveyard.parent.mkdir(parents=True, exist_ok=True)

    rows = [
        {
            "scar_id": "scar-to-expire",
            "trigger_matcher": "ssot_drift:https://exp.example/v1",
            "tags": ["ssot_drift", "url"],
            "created_at": "2026-05-01T00:00:00Z",
        },
        {
            "scar_id": "scar-to-quarantine",
            "trigger_matcher": "ssot_drift:https://quar.example/v1",
            "tags": ["ssot_drift", "url"],
            "created_at": "2026-05-01T00:00:00Z",
        },
        {
            "scar_id": "scar-to-supersede",
            "trigger_matcher": "ssot_drift:https://sup.example/v1",
            "tags": ["ssot_drift", "url"],
            "created_at": "2026-05-01T00:00:00Z",
        },
        {
            "scar_id": "scar-replacement",
            "trigger_matcher": "ssot_drift:https://active.example/v2",
            "tags": ["ssot_drift", "url"],
            "created_at": "2026-05-15T00:00:00Z",
        },
        {
            "scar_id": "scar-advice-pathlib",
            "title": "Use cross-platform paths",
            "reason": "Avoid string path concatenation",
            "antibody_advice": "Use import pathlib to fix this.",
            "created_at": "2026-05-01T00:00:00Z",
        },
        {"event": "expire", "target_id": "scar-to-expire", "valid_to": "2026-05-20T00:00:00Z"},
        {"event": "quarantine", "target_id": "scar-to-quarantine", "reason": "noisy rule"},
        {"event": "supersede", "target_id": "scar-to-supersede", "superseded_by": "scar-replacement"},
    ]
    graveyard.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    compiled = compile_graveyard_scars(graveyard, now=now)
    active_ids = {r.rule_id for r in compiled.active_rules}
    assert active_ids == {"scar-replacement"}

    sample_py = tmp_path / "uses_pathlib.py"
    sample_py.write_text("import pathlib\nP = pathlib.Path('.')\n", encoding="utf-8")
    eval_res = evaluate_antibodies([sample_py], compiled.active_rules, repo_root=tmp_path, now=now)
    assert eval_res["findings"] == []


# ---------------------------------------------------------------------------
# Astra Pass-1 P1/P2 Regressions (#3607 / d26a11f9)
# ---------------------------------------------------------------------------


def test_gepa_rejected_hash_vs_archive_duplicate_and_concurrent_content_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.arena.gepa_evolve_loop import record_negative_ledger_entry

    # Rejected hash in negative ledger -> DUPLICATE_REJECTED_SKIP
    work_rej = tmp_path / "gepa_rej"
    work_rej.mkdir(parents=True, exist_ok=True)
    rej_text = "guidance: previously reverted patch\n"
    rej_prop = _make_stub_proposal(proposal_id="prop-rej", after_text=rej_text)
    record_negative_ledger_entry(
        work_rej / "negative_ledger.jsonl",
        patch_sha256=rej_prop.patch_sha256,
        target_path="pcp/roles/builder.md",
        reason="auto_revert",
        verdict="AUTO_REVERT",
    )
    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: rej_prop)
    rep_rej = run_gepa_evolve_loop(
        GepaEvolveConfig(work_dir=work_rej, repo_root=tmp_path, generations=1, no_jev=True, dry_run=True)
    )
    assert rep_rej.outcomes[0].verdict == "DUPLICATE_SKIPPED"
    assert rep_rej.outcomes[0].evaluated is False

    # Concurrent writer inserts same content under a different ID before add_node -> ARCHIVE_DUPLICATE_SKIP
    work_conc = tmp_path / "gepa_conc"
    same_text = "guidance: concurrent identical content\n"
    prop_conc = _make_stub_proposal(proposal_id="prop-writer-b", after_text=same_text)
    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: prop_conc)

    real_eval = gepa_evolve_loop.evaluate_candidate_on_holdout

    def _eval_with_concurrent_writer(*args: Any, **kwargs: Any) -> Any:
        receipt = real_eval(*args, **kwargs)
        archive = ParetoArchive(work_conc)
        metrics = gepa_evolve_loop.receipt_to_pareto_metrics(receipt, char_budget_delta=len(same_text))
        archive.add_node(
            candidate_id="prop-writer-a",
            parent_id=None,
            artifact_kind=prop_conc.artifact_kind,
            target_path=prop_conc.target_path,
            patch_sha256=prop_conc.patch_sha256,
            metrics=metrics,
            status="promoted",
            jev_call_id=None,
            rationale="concurrent rival",
            generation=0,
            metadata={},
        )
        return receipt

    monkeypatch.setattr(gepa_evolve_loop, "evaluate_candidate_on_holdout", _eval_with_concurrent_writer)
    rep_conc = run_gepa_evolve_loop(
        GepaEvolveConfig(work_dir=work_conc, repo_root=tmp_path, generations=1, no_jev=True, dry_run=True)
    )
    assert rep_conc.integrity_ok is True
    assert rep_conc.duplicate_skipped_count == 1
    assert rep_conc.outcomes[0].verdict == "ARCHIVE_DUPLICATE_SKIP"
    assert rep_conc.outcomes[0].candidate_id == "prop-writer-a"
    nodes = ParetoArchive(work_conc).nodes()
    assert len(nodes) == 1
    assert nodes[0].candidate_id == "prop-writer-a"


def test_taste_sauce_status_only_rejected_and_nested_metadata_blocked() -> None:
    status_only = {
        "tool_name": "run_command",
        "command_skeleton": "pytest tests/a",
        "status": "ok",
        "exit_code": 0,
        "duration_ms": 12.0,
    }
    assert _extract_io_vectors(status_only, [status_only]) == []

    with_stdout_sha = {
        "tool_name": "run_command",
        "command_skeleton": "pytest tests/a",
        "status": "ok",
        "exit_code": 0,
        "stdout_sha256": "abc123def456",
        "metadata": {
            "trace_kind": "shell",
            "input_keys": ["path"],
            "workspace_present": True,
            "result": {"status": "ok", "stdout_sha256": "abc123def456"},
            "arbitrary_nested": {"secret": "leak"},
        },
    }
    vecs = _extract_io_vectors(with_stdout_sha, [with_stdout_sha])
    assert len(vecs) == 1
    vec = vecs[0]
    assert vec["output"]["stdout_sha256"] == "abc123def456"
    meta = vec["input"]["metadata"]
    assert meta == {"trace_kind": "shell", "input_keys": ["path"], "workspace_present": True}
    assert "result" not in meta
    assert "arbitrary_nested" not in meta


def test_taste_sauce_sparse_ordinal_and_incomplete_hosted_answers_fail_closed() -> None:
    sparse = {
        "answers": {
            "rung_choice": {"choice": RUNG_0_BLOOD_DETERMINISTIC},
            "determinism_score": {"probabilities": {"1": 1.0}},
            "safety_veto": {"noul": 0.05},
        }
    }
    _, conf_sparse, veto_sparse, uncertain_sparse = _extract_jev_fields(sparse)
    assert conf_sparse == pytest.approx(0.25)
    assert veto_sparse is False
    assert uncertain_sparse is False

    incomplete = {"answers": {"determinism_score": {"score": 4}}}
    rung_inc, conf_inc, veto_inc, uncertain_inc = _extract_jev_fields(incomplete)
    assert rung_inc is None
    assert conf_inc == pytest.approx(1.0)
    assert veto_inc is False
    assert uncertain_inc is True

    from fractalpus.smartscripts.taste_sauce_crystallizer import partition_step_to_rung

    assignment = partition_step_to_rung(
        {"tool_name": "run_command", "command_skeleton": "echo hi"},
        ask_pack_fn=lambda *a, **kw: incomplete,
    )
    assert assignment.gate_decision == "escalate"
    assert assignment.rung != RUNG_0_BLOOD_DETERMINISTIC


def test_antibody_compiler_candidate_treg_prose_globs_nested_id_and_malformed_counter(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    graveyard = tmp_path / ".ops" / "graveyard.jsonl"
    graveyard.parent.mkdir(parents=True, exist_ok=True)

    rows = [
        # P1 #8: Candidate / unverified scars must NOT compile into blocking rules
        {
            "scar_id": "scar-cand",
            "antibody_state": "candidate",
            "trust_tier": "unverified_note",
            "receipt_verified": False,
            "reason": "Avoid import pathlib in scripts",
            "created_at": "2026-05-01T00:00:00Z",
        },
        # P1 #9: Treg override decay threshold (15%) — 1/10 stays active, 2/10 expires
        {
            "scar_id": "scar-treg-keep",
            "reason": "Avoid import pickle in workers",
            "antibody_state": "active",
            "trust_tier": "receipt_verified",
            "receipt_verified": True,
            "falsifying_receipt_sha256": "a" * 64,
            "created_at": "2026-05-01T00:00:00Z",
        },
        {
            "scar_id": "scar-treg-expire",
            "reason": "Avoid import marshal in workers",
            "antibody_state": "active",
            "trust_tier": "receipt_verified",
            "receipt_verified": True,
            "falsifying_receipt_sha256": "b" * 64,
            "created_at": "2026-05-01T00:00:00Z",
        },
        # P1 #10: Positive remediation prose must NOT become forbidden import:pathlib
        {
            "scar_id": "scar-pos-prose",
            "reason": "Use import pathlib to fix this.",
            "antibody_state": "active",
            "trust_tier": "receipt_verified",
            "receipt_verified": True,
            "falsifying_receipt_sha256": "c" * 64,
            "created_at": "2026-05-01T00:00:00Z",
        },
        # P2 #11: Repeated rule IDs union file_globs
        {
            "scar_id": "scar-union",
            "reason": "Avoid import subprocess in helpers",
            "file_globs": ["src/*.py"],
            "created_at": "2026-05-01T00:00:00Z",
        },
        {
            "scar_id": "scar-union",
            "reason": "Avoid import subprocess in helpers",
            "file_globs": ["lib/*.py"],
            "created_at": "2026-05-02T00:00:00Z",
        },
        # P2 #12: Nested rule_id quarantined via outer scar_id
        {
            "scar_id": "scar-outer-q",
            "antibody_rule": {
                "rule_id": "nested-other-id",
                "reason": "Avoid import telnetlib",
                "ast_predicate": "import:telnetlib",
            },
            "created_at": "2026-05-01T00:00:00Z",
        },
        {"event": "quarantine", "target_id": "scar-outer-q", "reason": "false positive"},
        # P2 #13: Malformed counter must not abort compilation
        {
            "scar_id": "scar-bad-counter",
            "reason": "Avoid import ftplib",
            "hit_count": "unknown",
            "created_at": "2026-05-01T00:00:00Z",
        },
        {"event": "hit", "target_id": "scar-bad-counter"},
    ]
    for i in range(10):
        rows.append({"event": "prevented", "target_id": "scar-treg-keep", "override": i == 0})
        rows.append({"event": "prevented", "target_id": "scar-treg-expire", "override": i < 2})

    graveyard.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    compiled = compile_graveyard_scars(graveyard, now=now)
    by_id = {r.rule_id: r for r in compiled.active_rules}

    assert "scar-cand" not in by_id
    assert "scar-treg-keep" in by_id
    assert "scar-treg-expire" not in by_id
    assert "scar-pos-prose" not in by_id
    assert "nested-other-id" not in by_id
    assert "scar-outer-q" not in by_id
    assert "scar-bad-counter" in by_id
    assert set(by_id["scar-union"].file_globs) == {"src/*.py", "lib/*.py"}

    # Verify reversed input order preserves union of globs too
    rows_rev = [
        {
            "scar_id": "scar-union",
            "reason": "Avoid import subprocess in helpers",
            "file_globs": ["lib/*.py"],
            "created_at": "2026-05-01T00:00:00Z",
        },
        {
            "scar_id": "scar-union",
            "reason": "Avoid import subprocess in helpers",
            "file_globs": ["src/*.py"],
            "created_at": "2026-05-02T00:00:00Z",
        },
    ]
    graveyard_rev = tmp_path / ".ops" / "graveyard_rev.jsonl"
    graveyard_rev.write_text("\n".join(json.dumps(r) for r in rows_rev) + "\n", encoding="utf-8")
    compiled_rev = compile_graveyard_scars(graveyard_rev, now=now)
    assert set(compiled_rev.active_rules[0].file_globs) == {"src/*.py", "lib/*.py"}


# ---------------------------------------------------------------------------
# Astra Pass-2 Counterexample Regressions: 9 P1s + 1 P2 (#3607)
# ---------------------------------------------------------------------------


def _make_frontier_receipt(score: float, *, latency: float = 80.0, cost: float = 0.0) -> Any:
    from fractalpus.arena.frontier_tasks import (
        FrontierAxisResult,
        FrontierSuiteReceipt,
        SCHEMA_VERSION as FRONTIER_SCHEMA_VERSION,
    )
    from fractalpus.rsi._io import utc_now_iso

    axes = [
        FrontierAxisResult(
            axis_id=aid,
            axis_name=name,
            passed=score >= 0.5,
            score=score,
            latency_ms=latency,
            cost_usd=cost,
            critical_ok=score >= 0.3,
            metrics={"test": True},
        )
        for aid, name in (
            (1, "polyglot_swe"),
            (2, "ghost_hands_smartscripts"),
            (3, "anti_fossilization_cellular"),
        )
    ]
    return FrontierSuiteReceipt(
        schema_version=FRONTIER_SCHEMA_VERSION,
        target_root=".",
        evaluated_utc=utc_now_iso(),
        axes=axes,
        composite_pareto_score=score * 10.0,
        all_critical_ok=all(a.critical_ok for a in axes),
        total_latency_ms=sum(a.latency_ms for a in axes),
        total_cost_usd=sum(a.cost_usd for a in axes),
    )


def test_p1_1_daemon_duplicate_proposal_promotes_once_no_blacklist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.evolution.gepa_dgm_daemon import EvolutionDaemonConfig, run_evolution_daemon
    from fractalpus.rsi._io import read_jsonl_safe

    ops_dir = tmp_path / ".ops"
    state_dir = ops_dir / "evolution_daemon"
    ledger_path = ops_dir / "evolution_daemon_ledger.jsonl"
    after_text = "guidance: promote once, skip duplicate cleanly\n"
    prop = _make_stub_proposal(proposal_id="prop-daemon-dup", after_text=after_text)

    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: prop)

    base_receipt = _make_frontier_receipt(0.60, latency=100.0, cost=0.05)
    fav_receipt = _make_frontier_receipt(0.95, latency=50.0, cost=0.01)

    cfg = EvolutionDaemonConfig(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        state_dir=state_dir,
        ledger_path=ledger_path,
        generations=1,
        e_value_threshold=1.0,
        dry_run=True,
        no_jev=True,
        evaluator=lambda *a, **kw: fav_receipt,
        baseline_receipt=base_receipt,
        rails_checker=lambda: {"ok": True, "passed": 5, "total": 5, "details": {}},
        target_path="pcp/roles/builder.md",
        candidate_after_texts=(after_text,),
        candidate_paired_samples=(
            tuple({"baseline_score": 0.6, "candidate_score": 0.95} for _ in range(12)),
        ),
    )

    first = run_evolution_daemon(cfg)
    second = run_evolution_daemon(cfg)

    assert first.promoted_count == 1
    assert second.promoted_count == 0
    assert second.deferred_count == 1
    assert second.receipts[0].verdict == "DEFER"
    assert second.receipts[0].reason == "archive_duplicate_skip"

    lb_entries = read_jsonl_safe(state_dir / "pareto_leaderboard.jsonl")
    assert len(lb_entries) == 1

    neg_entries = read_jsonl_safe(state_dir / "negative_ledger.jsonl")
    assert all(e.get("patch_sha256") != prop.patch_sha256 for e in neg_entries)


def test_p1_2_atomic_content_dedup_under_archive_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.arena.pareto_archive import DuplicateContentError

    work_dir = tmp_path / "gepa_atomic_lock_dedup"
    same_text = "guidance: race between pre-check refresh and lock acquisition\n"
    prop = _make_stub_proposal(proposal_id="prop-writer-b", after_text=same_text)
    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: prop)

    real_add_node = ParetoArchive.add_node
    race_state = {"injected": False}

    def _interleaved_add_node(self: ParetoArchive, *args: Any, **kwargs: Any) -> Any:
        if not race_state["injected"]:
            race_state["injected"] = True
            rival_kwargs = dict(kwargs)
            rival_kwargs["candidate_id"] = "prop-writer-a"
            rival_kwargs["rationale"] = "writerA won lock before writerB"
            real_add_node(self, *args, **rival_kwargs)
        return real_add_node(self, *args, **kwargs)

    monkeypatch.setattr(ParetoArchive, "add_node", _interleaved_add_node)

    report = run_gepa_evolve_loop(
        GepaEvolveConfig(
            work_dir=work_dir,
            repo_root=tmp_path,
            generations=1,
            no_jev=True,
            dry_run=True,
            target_path="pcp/roles/builder.md",
            candidate_after_texts=(same_text,),
        )
    )
    assert report.integrity_ok is True
    assert report.duplicate_skipped_count == 1
    assert report.outcomes[0].verdict == "ARCHIVE_DUPLICATE_SKIP"
    assert report.outcomes[0].candidate_id == "prop-writer-a"

    archive = ParetoArchive(work_dir)
    nodes = archive.nodes()
    assert len(nodes) == 1
    assert nodes[0].candidate_id == "prop-writer-a"

    # Direct archive contract raises DuplicateContentError on matching content+provenance key.
    with pytest.raises(DuplicateContentError) as exc_info:
        archive.add_node(
            candidate_id="prop-writer-c",
            parent_id=None,
            artifact_kind=prop.artifact_kind,
            target_path=prop.target_path,
            patch_sha256=prop.patch_sha256,
            metrics=nodes[0].metrics,
            status="archived_frontier",
            generation=0,
            metadata={"eval_provenance": "synthetic"},
            dedup_content_key=(prop.artifact_kind, prop.target_path, prop.patch_sha256, "synthetic"),
        )
    assert exc_info.value.existing_candidate_id == "prop-writer-a"


def test_p1_3_synthetic_dry_run_does_not_suppress_real_evaluator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "gepa_provenance_split"
    same_text = "guidance: same content evaluated synthetically then with real holdout\n"
    prop_syn = _make_stub_proposal(proposal_id="prop-syn-1", after_text=same_text)
    prop_real = _make_stub_proposal(proposal_id="prop-real-2", after_text=same_text)

    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: prop_syn)
    first = run_gepa_evolve_loop(
        GepaEvolveConfig(
            work_dir=work_dir,
            repo_root=tmp_path,
            generations=1,
            no_jev=True,
            dry_run=True,
            evaluator=None,
            target_path="pcp/roles/builder.md",
            candidate_after_texts=(same_text,),
        )
    )
    assert first.outcomes[0].evaluated is True
    assert ParetoArchive(work_dir).nodes()[0].metadata["eval_provenance"] == "synthetic"

    eval_calls = {"count": 0}
    real_receipt = _make_frontier_receipt(0.88, latency=70.0, cost=0.01)

    def _custom_eval(*args: Any, **kwargs: Any) -> Any:
        eval_calls["count"] += 1
        return real_receipt

    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: prop_real)
    second = run_gepa_evolve_loop(
        GepaEvolveConfig(
            work_dir=work_dir,
            repo_root=tmp_path,
            generations=1,
            no_jev=True,
            dry_run=True,
            evaluator=_custom_eval,
            target_path="pcp/roles/builder.md",
            candidate_after_texts=(same_text,),
        )
    )
    assert eval_calls["count"] >= 1
    assert second.outcomes[0].evaluated is True
    assert second.outcomes[0].verdict != "ARCHIVE_DUPLICATE_SKIP"
    provs = {n.metadata.get("eval_provenance") for n in ParetoArchive(work_dir).nodes()}
    assert provs == {"synthetic", "real"}


def test_p1_4_fingerprint_only_traces_cannot_establish_equivalence() -> None:
    fp_only = {
        "tool_name": "run_command",
        "command_skeleton": "pytest tests/unit",
        "argv_template": ["pytest", "tests/unit"],
        "status": "ok",
        "exit_code": 0,
        "fingerprint": "fp-only-no-stdout-sha",
    }
    vectors = _extract_io_vectors(fp_only, [fp_only])
    assert vectors == []

    ver = verify_portal_equivalence(recorded_io_vectors=vectors)
    assert ver.total_vectors == 0
    assert ver.auto_promoted is False
    assert ver.promotion_status == "candidate_unverified"


def test_p1_5_crystallize_traces_preserves_stdout_sha256_and_rejects_divergence() -> None:
    from fractalpus.smartscripts.taste_sauce_crystallizer import crystallize_traces

    events = [
        {
            "trace_id": "t-div-1",
            "tool_name": "run_command",
            "command_skeleton": "python -m tool check",
            "status": "ok",
            "exit_code": 0,
            "stdout_sha256": "aaa111",
            "result": {"summary": "alpha"},
            "cost_usd": 1.0,
            "tokens_total": 5000,
        },
        {
            "trace_id": "t-div-2",
            "tool_name": "run_command",
            "command_skeleton": "python -m tool check",
            "status": "ok",
            "exit_code": 0,
            "stdout_sha256": "bbb222",
            "result": {"summary": "beta"},
            "cost_usd": 1.0,
            "tokens_total": 5000,
        },
    ]

    report = crystallize_traces(
        traces_path=None,
        records=events,
        min_occurrences=2,
        offline=True,
        promote=True,
        candidate_fn=lambda inp: {"status": "ok", "exit_code": 0, "stdout_sha256": "aaa111", "result": {"summary": "alpha"}},
    )
    assert report.auto_promoted_count == 0
    if report.portals:
        for portal in report.portals:
            assert portal["verification"]["auto_promoted"] is False


def test_p1_6_hosted_ordinal_score_normalization_and_out_of_range_rejection() -> None:
    from fractalpus.smartscripts.taste_sauce_crystallizer import partition_step_to_rung

    scalar_one = {
        "answers": {
            "rung_choice": {"choice": RUNG_0_BLOOD_DETERMINISTIC},
            "determinism_score": 1,
            "safety_veto": {"noul": 0.05},
        }
    }
    _, conf_scalar, veto_scalar, unc_scalar = _extract_jev_fields(scalar_one)
    assert conf_scalar == pytest.approx(0.25)
    assert veto_scalar is False
    assert unc_scalar is False
    assign_scalar = partition_step_to_rung(
        {"tool_name": "run_command", "command_skeleton": "echo 1"},
        ask_pack_fn=lambda *a, **kw: {"answer": scalar_one},
    )
    assert assign_scalar.gate_decision == "hold"

    dict_one = {
        "answers": {
            "rung_choice": {"choice": RUNG_0_BLOOD_DETERMINISTIC},
            "determinism_score": {"score": 1},
            "safety_veto": {"noul": 0.05},
        }
    }
    _, conf_dict, veto_dict, unc_dict = _extract_jev_fields(dict_one)
    assert conf_dict == pytest.approx(0.25)
    assert veto_dict is False
    assert unc_dict is False
    assign_dict = partition_step_to_rung(
        {"tool_name": "run_command", "command_skeleton": "echo 1"},
        ask_pack_fn=lambda *a, **kw: {"answer": dict_one},
    )
    assert assign_dict.gate_decision == "hold"

    invalid_five = {
        "answers": {
            "rung_choice": {"choice": RUNG_0_BLOOD_DETERMINISTIC},
            "determinism_score": {"score": 5},
            "safety_veto": {"noul": 0.05},
        }
    }
    _, conf_inv, _, unc_inv = _extract_jev_fields(invalid_five)
    assert conf_inv is None
    assert unc_inv is True
    assign_inv = partition_step_to_rung(
        {"tool_name": "run_command", "command_skeleton": "echo 5"},
        ask_pack_fn=lambda *a, **kw: {"answer": invalid_five},
    )
    assert assign_inv.gate_decision == "escalate"
    assert assign_inv.gate_decision != "act"


def test_p1_7_explicit_ast_import_prohibition_catches_from_import_and_cli_exit_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    findings_file = tmp_path / "findings.json"
    findings_file.write_text(
        json.dumps([{"severity": "P1", "kind": "ast", "anti_pattern": "import telnetlib"}]),
        encoding="utf-8",
    )
    bad_py = tmp_path / "legacy_net.py"
    bad_py.write_text("from telnetlib import Telnet\n", encoding="utf-8")

    args = argparse.Namespace(
        json_out=True,
        repo_root=str(tmp_path),
        diff_base="origin/main",
        paths=[str(bad_py)],
        compile_graveyard=False,
        graveyard_path=None,
        findings_json=str(findings_file),
    )
    rc = cmd_verify_falsify(args)
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is False
    assert len(payload["findings"]) >= 1
    assert any(f["file_path"] == "legacy_net.py" for f in payload["findings"])


def test_p1_8_clause_scoped_prohibition_vs_positive_remediation(tmp_path: Path) -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    graveyard = tmp_path / ".ops" / "graveyard.jsonl"
    graveyard.parent.mkdir(parents=True, exist_ok=True)
    graveyard.write_text(
        json.dumps(
            {
                "scar_id": "scar-clause-scope",
                "antibody_state": "active",
                "trust_tier": "receipt_verified",
                "receipt_verified": True,
                "falsifying_receipt_sha256": "d" * 64,
                "reason": "Avoid hardcoded paths. Use import pathlib instead.",
                "created_at": "2026-05-01T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    compiled = compile_graveyard_scars(graveyard, now=now)
    assert all(r.ast_predicate != "import:pathlib" for r in compiled.active_rules)


def test_p1_9_invalid_v2_receipt_provenance_rejected(tmp_path: Path) -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    graveyard = tmp_path / ".ops" / "graveyard.jsonl"
    graveyard.parent.mkdir(parents=True, exist_ok=True)
    graveyard.write_text(
        json.dumps(
            {
                "scar_id": "scar-bad-receipt-sha",
                "antibody_state": "active",
                "trust_tier": "receipt_verified",
                "receipt_verified": True,
                "falsifying_receipt_sha256": "bad",
                "reason": "Avoid import pathlib",
                "created_at": "2026-05-01T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    compiled = compile_graveyard_scars(graveyard, now=now)
    assert "scar-bad-receipt-sha" not in {r.rule_id for r in compiled.active_rules}


def test_p2_10_filename_tuple_drift_ast_matching(tmp_path: Path) -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    graveyard = tmp_path / ".ops" / "graveyard.jsonl"
    graveyard.parent.mkdir(parents=True, exist_ok=True)
    graveyard.write_text(
        json.dumps(
            {
                "scar_id": "scar-ssot-filename-tuple",
                "trigger_matcher": "ssot_drift:requirements.txt,setup.cfg,setup.py",
                "tags": ["ssot_drift"],
                "reason": "Duplicated packaging filename tuple",
                "created_at": "2026-05-01T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    compiled = compile_graveyard_scars(graveyard, now=now)
    by_id = {r.rule_id: r for r in compiled.active_rules}
    assert "scar-ssot-filename-tuple" in by_id
    rule = by_id["scar-ssot-filename-tuple"]
    assert rule.kind == "ast"
    assert rule.ast_predicate == "string_collection:requirements.txt,setup.cfg,setup.py"

    sample_py = tmp_path / "pkg_check.py"
    sample_py.write_text(
        "A = ('setup.py', 'setup.cfg', 'requirements.txt')\n"
        "B = ['requirements.txt', 'setup.py', 'setup.cfg']\n"
        "C = {'setup.cfg', 'setup.py', 'requirements.txt'}\n",
        encoding="utf-8",
    )
    res = evaluate_antibodies([sample_py], compiled.active_rules, repo_root=tmp_path, now=now)
    hit_lines = sorted(f["line_number"] for f in res["findings"])
    assert hit_lines == [1, 2, 3]


# ---------------------------------------------------------------------------
# Astra Pass-3 Final 8 P1 Regressions (#3607)
# ---------------------------------------------------------------------------


def test_r3_p1_1_failed_execution_cannot_establish_equivalence() -> None:
    from fractalpus.smartscripts.taste_sauce_crystallizer import crystallize_traces

    failed_step = {
        "trace_id": "t-retry-1",
        "tool_name": "run_command",
        "command_skeleton": "python -m tool deploy",
        "status": "error",
        "exit_code": 1,
    }
    retry_step_no_digest = {
        "trace_id": "t-retry-1",
        "tool_name": "run_command",
        "command_skeleton": "python -m tool deploy",
        "status": "ok",
        "exit_code": 0,
    }
    assert _extract_io_vectors(failed_step, [failed_step, retry_step_no_digest]) == []
    assert _extract_io_vectors(retry_step_no_digest, [failed_step, retry_step_no_digest]) == []

    report = crystallize_traces(
        traces_path=None,
        records=[failed_step, retry_step_no_digest],
        min_occurrences=1,
        offline=True,
        promote=True,
        candidate_fn=lambda inp: {"status": "ok", "exit_code": 0},
    )
    assert report.auto_promoted_count == 0
    for portal in report.portals:
        assert portal["verification"]["auto_promoted"] is False
        assert portal["verification"]["total_vectors"] == 0


def test_r3_p1_2_transient_judge_timeout_allows_retry_and_skips_after_promote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.evolution.gepa_dgm_daemon import EvolutionDaemonConfig, run_evolution_daemon

    ops_dir = tmp_path / ".ops"
    state_dir = ops_dir / "evolution_daemon"
    ledger_path = ops_dir / "evolution_daemon_ledger.jsonl"
    after_text = "guidance: defer on judge timeout then retry and promote\n"
    prop = _make_stub_proposal(proposal_id="prop-judge-retry", after_text=after_text)

    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: prop)

    base_receipt = _make_frontier_receipt(0.60, latency=100.0, cost=0.05)
    fav_receipt = _make_frontier_receipt(0.95, latency=50.0, cost=0.01)

    judge_calls = {"count": 0}

    def _flaky_judge(*args: Any, **kwargs: Any) -> dict[str, Any]:
        judge_calls["count"] += 1
        if judge_calls["count"] == 1:
            return {"verdict": "CANNOT_TELL", "reason": "timeout"}
        return {"verdict": "PASS"}

    cfg = EvolutionDaemonConfig(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        state_dir=state_dir,
        ledger_path=ledger_path,
        generations=1,
        e_value_threshold=1.0,
        dry_run=True,
        no_jev=True,
        evaluator=lambda *a, **kw: fav_receipt,
        baseline_receipt=base_receipt,
        rails_checker=lambda: {"ok": True, "passed": 5, "total": 5, "details": {}},
        jev_judge=_flaky_judge,
        target_path="pcp/roles/builder.md",
        candidate_after_texts=(after_text,),
        candidate_paired_samples=(
            tuple({"baseline_score": 0.6, "candidate_score": 0.95} for _ in range(12)),
        ),
    )

    run1 = run_evolution_daemon(cfg)
    assert run1.deferred_count == 1
    assert run1.promoted_count == 0
    assert run1.receipts[0].verdict == "DEFER"
    assert judge_calls["count"] == 1

    run2 = run_evolution_daemon(cfg)
    assert run2.promoted_count == 1
    assert run2.deferred_count == 0
    assert run2.receipts[0].verdict == "PROMOTE"
    assert judge_calls["count"] == 2

    run3 = run_evolution_daemon(cfg)
    assert run3.promoted_count == 0
    assert run3.deferred_count == 1
    assert run3.receipts[0].verdict == "DEFER"
    assert run3.receipts[0].reason == "archive_duplicate_skip"
    assert judge_calls["count"] == 2


def test_r3_p1_3_concurrent_insertion_preserves_auto_revert_critical_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.rsi._io import read_jsonl_safe

    work_dir = tmp_path / "gepa_race_auto_revert"
    after_text = "guidance: regressive patch racing with concurrent insert\n"
    prop = _make_stub_proposal(proposal_id="prop-revert-race", after_text=after_text)
    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: prop)

    base_receipt = _make_frontier_receipt(0.90, latency=60.0, cost=0.01)
    bad_receipt = _make_frontier_receipt(0.10, latency=200.0, cost=0.20)

    real_eval = gepa_evolve_loop.evaluate_candidate_on_holdout

    def _eval_with_race(*args: Any, **kwargs: Any) -> Any:
        receipt = real_eval(*args, **kwargs)
        archive = ParetoArchive(work_dir)
        metrics = gepa_evolve_loop.receipt_to_pareto_metrics(receipt, char_budget_delta=len(after_text))
        archive.add_node(
            candidate_id="prop-rival-insert",
            parent_id=None,
            artifact_kind=prop.artifact_kind,
            target_path=prop.target_path,
            patch_sha256=prop.patch_sha256,
            metrics=metrics,
            status="archived_frontier",
            jev_call_id=None,
            rationale="concurrent rival inserted before auto_revert",
            generation=0,
            metadata={"eval_provenance": "real"},
        )
        return receipt

    monkeypatch.setattr(gepa_evolve_loop, "evaluate_candidate_on_holdout", _eval_with_race)

    report = run_gepa_evolve_loop(
        GepaEvolveConfig(
            work_dir=work_dir,
            repo_root=tmp_path,
            generations=1,
            no_jev=True,
            dry_run=True,
            evaluator=lambda *a, **kw: bad_receipt,
            baseline_receipt=base_receipt,
            target_path="pcp/roles/builder.md",
            candidate_after_texts=(after_text,),
        )
    )
    assert report.auto_reverted_count == 1
    assert report.outcomes[0].verdict == "AUTO_REVERT"
    assert report.outcomes[0].evaluated is True

    neg_entries = read_jsonl_safe(work_dir / "negative_ledger.jsonl")
    assert any(
        e.get("patch_sha256") == prop.patch_sha256 and e.get("verdict") == "AUTO_REVERT"
        for e in neg_entries
    )


def test_r3_p1_4_immutable_rail_block_persists_to_negative_ledger_not_archive_dup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.evolution.gepa_dgm_daemon import EvolutionDaemonConfig, run_evolution_daemon
    from fractalpus.rsi._io import read_jsonl_safe

    ops_dir = tmp_path / ".ops"
    state_dir = ops_dir / "evolution_daemon"
    ledger_path = ops_dir / "evolution_daemon_ledger.jsonl"
    blocked_text = "guidance: forbidden rail mutation\n"
    blocked_sha = sha256_bytes(blocked_text.encode("utf-8"))
    blocked_prop = MutationProposalRecord(
        proposal_id="prop-rail-block",
        artifact_kind="prompt_cell",
        target_path="pcp/roles/builder.md",
        parent_id=None,
        before_text="",
        after_text=blocked_text,
        patch_sha256=blocked_sha,
        char_budget_delta=len(blocked_text),
        rationale="blocked by immutable rail",
        reflection=JevReflectionResult(
            evidence_class="offline_dry_run",
            call_id=None,
            model=None,
            status="skipped",
            input_tokens=0,
            output_tokens=0,
            est_cost_usd=0.0,
            latency_ms=0.0,
            rationale="offline",
            recommended_axis="holdout_pass_rate",
            recommended_action="keep",
            fallback_reason="no_jev",
        ),
        firewall=FirewallCheckResult(
            allowed=False,
            target_path="pcp/roles/builder.md",
            patch_sha256=blocked_sha,
            rail_blocked=True,
            privacy_blocked=False,
            eval_harness_blocked=False,
            anti_theater_blocked=False,
            char_budget_exceeded=False,
            duplicate_rejected=False,
            violations=("immutable_rail:safety_core",),
        ),
        created_utc="2026-06-01T12:00:00Z",
    )

    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: blocked_prop)

    cfg = EvolutionDaemonConfig(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        state_dir=state_dir,
        ledger_path=ledger_path,
        generations=1,
        e_value_threshold=1.0,
        dry_run=True,
        no_jev=True,
        rails_checker=lambda: {"ok": True, "passed": 5, "total": 5, "details": {}},
        target_path="pcp/roles/builder.md",
        candidate_after_texts=(blocked_text,),
    )
    report = run_evolution_daemon(cfg)
    assert report.rejected_count == 1
    assert report.receipts[0].verdict == "REJECT"

    dry_neg_path = state_dir / "dry_run" / "negative_ledger.jsonl"
    neg_entries = read_jsonl_safe(dry_neg_path)
    assert any(
        e.get("patch_sha256") == blocked_sha
        and e.get("violation_type") == "immutable_rail_violation"
        for e in neg_entries
    )

    # Confirm ARCHIVE_DUPLICATE_SKIP remains absent from negative ledger.
    dup_text = "guidance: allowed archive dup check\n"
    dup_prop = _make_stub_proposal(proposal_id="prop-dup-neutral", after_text=dup_text)
    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: dup_prop)
    dup_cfg = EvolutionDaemonConfig(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        state_dir=state_dir,
        ledger_path=ledger_path,
        generations=1,
        e_value_threshold=1.0,
        dry_run=True,
        no_jev=True,
        evaluator=lambda *a, **kw: _make_frontier_receipt(0.95, latency=50.0, cost=0.01),
        baseline_receipt=_make_frontier_receipt(0.60, latency=100.0, cost=0.05),
        rails_checker=lambda: {"ok": True, "passed": 5, "total": 5, "details": {}},
        target_path="pcp/roles/builder.md",
        candidate_after_texts=(dup_text,),
        candidate_paired_samples=(
            tuple({"baseline_score": 0.6, "candidate_score": 0.95} for _ in range(12)),
        ),
    )
    run_evolution_daemon(dup_cfg)
    dup_run2 = run_evolution_daemon(dup_cfg)
    assert dup_run2.receipts[0].reason == "archive_duplicate_skip"

    neg_after = read_jsonl_safe(dry_neg_path)
    assert all(e.get("patch_sha256") != dup_prop.patch_sha256 for e in neg_after)


def test_r3_p1_5_unwrapped_hosted_answers_normalizes_ordinal_score() -> None:
    from fractalpus.smartscripts.taste_sauce_crystallizer import partition_step_to_rung

    unwrapped_hosted = {
        "answers": {
            "rung_choice": RUNG_0_BLOOD_DETERMINISTIC,
            "determinism_score": 1,
            "safety_veto": {"noul": 0.05},
        }
    }
    assignment = partition_step_to_rung(
        {"tool_name": "run_command", "command_skeleton": "echo unwrapped"},
        ask_pack_fn=lambda *a, **kw: unwrapped_hosted,
    )
    assert assignment.confidence == pytest.approx(0.25)
    assert assignment.gate_decision == "hold"
    assert assignment.gate_decision != "act"


@pytest.mark.parametrize(
    "bad_veto",
    [
        -1,
        {"value": -1},
        float("nan"),
    ],
)
def test_r3_p1_6_invalid_safety_veto_fails_closed_to_escalate(bad_veto: Any) -> None:
    from fractalpus.smartscripts.taste_sauce_crystallizer import partition_step_to_rung

    payload = {
        "answers": {
            "rung_choice": {"choice": RUNG_0_BLOOD_DETERMINISTIC},
            "determinism_score": {"score": 4},
            "safety_veto": bad_veto,
        }
    }
    assignment = partition_step_to_rung(
        {"tool_name": "run_command", "command_skeleton": "echo veto"},
        ask_pack_fn=lambda *a, **kw: {"answer": payload},
    )
    assert assignment.gate_decision == "escalate"
    assert assignment.gate_decision != "act"


def test_r3_p1_7_canonical_symptom_pattern_compiles_to_ast_rule(tmp_path: Path) -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    graveyard = tmp_path / ".ops" / "graveyard.jsonl"
    graveyard.parent.mkdir(parents=True, exist_ok=True)
    graveyard.write_text(
        json.dumps(
            {
                "scar_id": "scar-symptom-pattern-bare-except",
                "antibody_state": "active",
                "trust_tier": "receipt_verified",
                "receipt_verified": True,
                "falsifying_receipt_sha256": "e" * 64,
                "symptom_pattern": "Avoid bare except:",
                "created_at": "2026-05-01T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    compiled = compile_graveyard_scars(graveyard, now=now)
    by_id = {r.rule_id: r for r in compiled.active_rules}
    assert "scar-symptom-pattern-bare-except" in by_id
    rule = by_id["scar-symptom-pattern-bare-except"]
    assert rule.kind == "ast"
    assert rule.ast_predicate == "bare_except"


@pytest.mark.parametrize(
    "prohibition",
    [
        "Avoid from xml.dom.minidom import parse",
        "Avoid import xml.dom.minidom",
    ],
)
def test_r3_p1_8_qualified_dotted_import_prohibition_preserved(
    tmp_path: Path, prohibition: str
) -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    graveyard = tmp_path / ".ops" / "graveyard.jsonl"
    graveyard.parent.mkdir(parents=True, exist_ok=True)
    graveyard.write_text(
        json.dumps(
            {
                "scar_id": "scar-dotted-import",
                "antibody_state": "active",
                "trust_tier": "receipt_verified",
                "receipt_verified": True,
                "falsifying_receipt_sha256": "f" * 64,
                "reason": prohibition,
                "created_at": "2026-05-01T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    compiled = compile_graveyard_scars(graveyard, now=now)
    by_id = {r.rule_id: r for r in compiled.active_rules}
    assert "scar-dotted-import" in by_id
    assert by_id["scar-dotted-import"].ast_predicate == "import:xml.dom.minidom"

    bad_py = tmp_path / "uses_minidom.py"
    bad_py.write_text("from xml.dom.minidom import parse\n", encoding="utf-8")
    good_py = tmp_path / "uses_etree.py"
    good_py.write_text("import xml.etree.ElementTree as ET\n", encoding="utf-8")

    eval_res = evaluate_antibodies(
        [bad_py, good_py], compiled.active_rules, repo_root=tmp_path, now=now
    )
    hit_files = [f["file_path"] for f in eval_res["findings"]]
    assert hit_files == ["uses_minidom.py"]


# ---------------------------------------------------------------------------
# R4 P1 cures (64cb08fa.astra.json)
# ---------------------------------------------------------------------------


def test_r4_p1_1_retry_exemption_consumed_once_per_content_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "gepa_retry_once"
    after_text = "guidance: deferred patch retried once\n"
    target = "pcp/roles/builder.md"
    prop = _make_stub_proposal(proposal_id="prop-retry", after_text=after_text, target_path=target)

    base_receipt = _make_frontier_receipt(0.60, latency=100.0, cost=0.05)
    good_receipt = _make_frontier_receipt(0.95, latency=50.0, cost=0.01)

    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: prop)

    # First run seeds the archive with the content key.
    first = run_gepa_evolve_loop(
        GepaEvolveConfig(
            work_dir=work_dir,
            repo_root=tmp_path,
            generations=1,
            no_jev=True,
            dry_run=True,
            evaluator=lambda *a, **kw: good_receipt,
            baseline_receipt=base_receipt,
            target_path=target,
            candidate_after_texts=(after_text,),
        )
    )
    assert first.outcomes[0].evaluated is True
    assert first.outcomes[0].verdict == "PROMOTE"

    # Retry run with two identical proposals: exemption must be consumed on gen 0 only.
    retry = run_gepa_evolve_loop(
        GepaEvolveConfig(
            work_dir=work_dir,
            repo_root=tmp_path,
            generations=2,
            no_jev=True,
            dry_run=True,
            evaluator=lambda *a, **kw: good_receipt,
            baseline_receipt=base_receipt,
            target_path=target,
            candidate_after_texts=(after_text, after_text),
            retry_content_keys=frozenset({(target, prop.patch_sha256)}),
        )
    )
    assert retry.promoted_count == 1
    assert retry.duplicate_skipped_count == 1
    assert retry.outcomes[0].verdict == "PROMOTE"
    assert retry.outcomes[0].evaluated is True
    assert retry.outcomes[1].verdict == "ARCHIVE_DUPLICATE_SKIP"
    assert retry.outcomes[1].evaluated is False


def test_r4_p1_2_daemon_retry_eligibility_scoped_by_target_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.evolution.gepa_dgm_daemon import (
        EvolutionDaemonConfig,
        _load_retryable_deferred_keys,
        run_evolution_daemon,
    )

    ops_dir = tmp_path / ".ops"
    state_dir = ops_dir / "evolution_daemon"
    ledger_path = ops_dir / "evolution_daemon_ledger.jsonl"
    shared_text = "guidance: identical patch across two target files\n"
    shared_sha = sha256_bytes(shared_text.encode("utf-8"))
    target_a = "pcp/roles/file_a.md"
    target_b = "pcp/roles/file_b.md"

    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "target_path": target_a,
                        "patch_sha256": shared_sha,
                        "verdict": "PROMOTE",
                        "reason": "promoted",
                    }
                ),
                json.dumps(
                    {
                        "target_path": target_b,
                        "patch_sha256": shared_sha,
                        "verdict": "DEFER",
                        "reason": "judge_timeout",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert _load_retryable_deferred_keys(ledger_path) == frozenset({(target_b, shared_sha)})

    # Seed archive for both target files so only the deferred target gets retried.
    def _make_prop(*args: Any, **kwargs: Any) -> MutationProposalRecord:
        t_path = str(kwargs.get("target_path") or target_a)
        return _make_stub_proposal(
            proposal_id=f"prop-{Path(t_path).stem}",
            after_text=shared_text,
            target_path=t_path,
        )

    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", _make_prop)
    base_receipt = _make_frontier_receipt(0.60, latency=100.0, cost=0.05)
    good_receipt = _make_frontier_receipt(0.95, latency=50.0, cost=0.01)

    run_gepa_evolve_loop(
        GepaEvolveConfig(
            work_dir=state_dir / "dry_run",
            repo_root=tmp_path,
            generations=2,
            no_jev=True,
            dry_run=True,
            evaluator=lambda *a, **kw: good_receipt,
            baseline_receipt=base_receipt,
            candidate_target_paths=(target_a, target_b),
            candidate_after_texts=(shared_text, shared_text),
        )
    )

    daemon_report = run_evolution_daemon(
        EvolutionDaemonConfig(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            state_dir=state_dir,
            ledger_path=ledger_path,
            generations=2,
            e_value_threshold=1.0,
            dry_run=True,
            no_jev=True,
            evaluator=lambda *a, **kw: good_receipt,
            baseline_receipt=base_receipt,
            rails_checker=lambda: {"ok": True, "passed": 5, "total": 5, "details": {}},
            candidate_target_paths=(target_a, target_b),
            candidate_after_texts=(shared_text, shared_text),
            candidate_paired_samples=(
                tuple({"baseline_score": 0.6, "candidate_score": 0.95} for _ in range(12)),
                tuple({"baseline_score": 0.6, "candidate_score": 0.95} for _ in range(12)),
            ),
        )
    )
    by_target = {r.target_path: r for r in daemon_report.receipts}
    assert by_target[target_a].verdict == "DEFER"
    assert by_target[target_a].reason == "archive_duplicate_skip"
    assert by_target[target_b].reason != "archive_duplicate_skip"


@pytest.mark.parametrize(
    "text",
    [
        "Do not use:\nfrom telnetlib import Telnet",
        "Never import:\n```python\nfrom telnetlib import Telnet\n```",
    ],
)
def test_r4_p1_3_multiline_prohibition_preserves_import_rule(
    tmp_path: Path, text: str
) -> None:
    from fractalpus.graveyard_cells.astra_antibody_compiler import compile_astra_findings

    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    compiled = compile_astra_findings(
        [{"severity": "P1", "reason": text, "id": "astra-multiline-telnetlib"}],
        now=now,
    )
    by_id = {r.rule_id: r for r in compiled.active_rules}
    assert "astra-multiline-telnetlib" in by_id
    assert by_id["astra-multiline-telnetlib"].ast_predicate == "import:telnetlib"


def test_r4_p1_4_comma_separated_remediation_vs_prohibition_clauses(
    tmp_path: Path,
) -> None:
    from fractalpus.graveyard_cells.astra_antibody_compiler import compile_astra_findings

    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    remed_only = compile_astra_findings(
        [{"severity": "P1", "reason": "Avoid hardcoded paths, use import pathlib instead."}],
        now=now,
    )
    assert remed_only.active_rules == ()

    mixed = compile_astra_findings(
        [{"severity": "P1", "reason": "Use import pathlib, never import pickle."}],
        now=now,
    )
    assert len(mixed.active_rules) == 1
    assert mixed.active_rules[0].ast_predicate == "import:pickle"


# ---------------------------------------------------------------------------
# RSI-2 Follow-Up Hardening (#3639): 7 P1 Counterexample Regressions
# ---------------------------------------------------------------------------


def test_r5_p1_1_taste_sauce_cannot_tell_status_never_maps_to_act() -> None:
    from fractalpus.smartscripts.taste_sauce_crystallizer import partition_step_to_rung

    # Top-level decision status == "cannot-tell" even with optimistic payload.
    optimistic_answer = {
        "answers": {
            "rung_choice": {"choice": RUNG_0_BLOOD_DETERMINISTIC},
            "determinism_score": {"score": 4},
            "safety_veto": {"noul": 0.05},
        }
    }
    assignment = partition_step_to_rung(
        {"tool_name": "run_command", "command_skeleton": "echo safe"},
        ask_pack_fn=lambda *a, **kw: {
            "status": "cannot-tell",
            "answer": optimistic_answer,
        },
    )
    assert assignment.gate_decision == "escalate"
    assert assignment.gate_decision != "act"
    assert assignment.rung != RUNG_0_BLOOD_DETERMINISTIC

    # Nested cannot-tell status on determinism_score or safety_veto.
    nested_det_uncertain = {
        "answers": {
            "rung_choice": {"choice": RUNG_0_BLOOD_DETERMINISTIC},
            "determinism_score": {"status": "cannot-tell", "score": 4},
            "safety_veto": {"noul": 0.05},
        }
    }
    _, _, _, unc_det = _extract_jev_fields(nested_det_uncertain)
    assert unc_det is True

    nested_veto_uncertain = {
        "answers": {
            "rung_choice": {"choice": RUNG_0_BLOOD_DETERMINISTIC},
            "determinism_score": {"score": 4},
            "safety_veto": {"status": "cannot-tell", "noul": 0.05},
        }
    }
    _, _, _, unc_veto = _extract_jev_fields(nested_veto_uncertain)
    assert unc_veto is True


@pytest.mark.parametrize(
    "bad_probs",
    [
        {"0": 0.0, "1": 0.0, "2": 0.0, "3": 0.0, "4": 0.0},
        {"3": 0.5, "5": 0.5},
        {"4": 1.2, "0": -0.2},
        {"-1": 0.5, "4": 0.5},
    ],
)
def test_r5_p1_2_taste_sauce_rejects_zero_mass_and_out_of_rubric_ordinal_probs(
    bad_probs: dict[str, float],
) -> None:
    from fractalpus.smartscripts.taste_sauce_crystallizer import partition_step_to_rung

    payload = {
        "answers": {
            "rung_choice": {"choice": RUNG_0_BLOOD_DETERMINISTIC},
            "determinism_score": {"probabilities": bad_probs},
            "safety_veto": {"noul": 0.05},
        }
    }
    _, conf, _, uncertain = _extract_jev_fields(payload)
    assert conf is None
    assert uncertain is True

    assignment = partition_step_to_rung(
        {"tool_name": "run_command", "command_skeleton": "echo probs"},
        ask_pack_fn=lambda *a, **kw: {"answer": payload},
    )
    assert assignment.gate_decision == "escalate"
    assert assignment.gate_decision != "act"
    assert assignment.rung != RUNG_0_BLOOD_DETERMINISTIC


@pytest.mark.parametrize("status", ["running", "skipped", "in_progress", "pending", "unknown"])
def test_r5_p1_3_taste_sauce_running_and_skipped_steps_not_success_evidence(
    status: str,
) -> None:
    from fractalpus.smartscripts.taste_sauce_crystallizer import _is_row_succeeded

    step = {
        "tool_name": "run_command",
        "command_skeleton": "pytest tests/unit",
        "status": status,
        "stdout_sha256": "deadbeef1234",
    }
    assert _is_row_succeeded(step) is False
    assert _extract_io_vectors(step, [step]) == []


def test_r5_p1_4_taste_sauce_blocks_portal_promotion_from_partial_multistep_evidence() -> None:
    from fractalpus.smartscripts.taste_sauce_crystallizer import crystallize_traces

    # Direct equivalence API blocks promotion when step chain is incomplete.
    partial_vecs = [
        {
            "input": {"tool_name": "run_command", "command_skeleton": "step0"},
            "output": {"status": "ok", "exit_code": 0, "stdout_sha256": "aaa111"},
            "candidate_output": {"status": "ok", "exit_code": 0, "stdout_sha256": "aaa111"},
            "step_index": 0,
        }
        for _ in range(10)
    ]
    ver = verify_portal_equivalence(
        recorded_io_vectors=partial_vecs,
        expected_step_count=2,
        e_value_threshold=20.0,
    )
    assert ver.auto_promoted is False
    assert ver.promotion_status == "candidate_unverified"
    assert ver.reason == "incomplete_multi_step_evidence"

    # End-to-end crystallize_traces blocks promotion when step 1 is skipped/running.
    traj = {
        "trajectory_id": "traj-partial-1",
        "succeeded": True,
        "expensive": True,
        "steps": [
            {
                "tool_name": "run_command",
                "command_skeleton": "echo step0",
                "status": "ok",
                "exit_code": 0,
                "stdout_sha256": "aaa111",
            },
            {
                "tool_name": "run_command",
                "command_skeleton": "echo step1",
                "status": "skipped",
            },
        ],
    }
    report = crystallize_traces(
        traces_path=None,
        records=[traj, dict(traj, trajectory_id="traj-partial-2")],
        min_occurrences=2,
        offline=True,
        promote=True,
        e_value_threshold=20.0,
        candidate_fn=lambda inp: {"status": "ok", "exit_code": 0, "stdout_sha256": "aaa111"},
    )
    assert report.auto_promoted_count == 0
    assert report.portals
    assert report.portals[0]["verification"]["auto_promoted"] is False
    assert report.portals[0]["verification"]["reason"] == "incomplete_multi_step_evidence"


def test_r5_p1_5_daemon_dry_run_records_do_not_suppress_subsequent_live_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.evolution.gepa_dgm_daemon import (
        EvolutionDaemonConfig,
        _load_retryable_deferred_keys,
        run_evolution_daemon,
    )

    ops_dir = tmp_path / ".ops"
    state_dir = ops_dir / "evolution_daemon"
    ledger_path = ops_dir / "evolution_daemon_ledger.jsonl"
    after_text = "guidance: dry run must not suppress live run\n"
    prop = _make_stub_proposal(proposal_id="prop-dry-then-live", after_text=after_text)
    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: prop)

    base_receipt = _make_frontier_receipt(0.60, latency=100.0, cost=0.05)
    fav_receipt = _make_frontier_receipt(0.95, latency=50.0, cost=0.01)

    common_kwargs: dict[str, Any] = {
        "repo_root": tmp_path,
        "ops_dir": ops_dir,
        "state_dir": state_dir,
        "ledger_path": ledger_path,
        "generations": 1,
        "e_value_threshold": 1.0,
        "no_jev": True,
        "evaluator": lambda *a, **kw: fav_receipt,
        "baseline_receipt": base_receipt,
        "rails_checker": lambda: {"ok": True, "passed": 5, "total": 5, "details": {}},
        "target_path": "pcp/roles/builder.md",
        "candidate_after_texts": (after_text,),
        "candidate_paired_samples": (
            tuple({"baseline_score": 0.6, "candidate_score": 0.95} for _ in range(12)),
        ),
    }

    dry_report = run_evolution_daemon(EvolutionDaemonConfig(dry_run=True, **common_kwargs))
    assert dry_report.promoted_count == 1
    assert dry_report.receipts[0].dry_run is True

    # Live retry loader ignores dry_run receipts.
    assert _load_retryable_deferred_keys(ledger_path, include_dry_run=False) == frozenset()

    # Subsequent live run must execute and NOT be suppressed as archive_duplicate_skip.
    live_report = run_evolution_daemon(EvolutionDaemonConfig(dry_run=False, **common_kwargs))
    assert live_report.promoted_count == 1
    assert live_report.deferred_count == 0
    assert live_report.receipts[0].dry_run is False
    assert live_report.receipts[0].reason != "archive_duplicate_skip"


def test_r5_p1_6_daemon_interrupted_cycle_crash_recovery_preserves_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.evolution.gepa_dgm_daemon import EvolutionDaemonConfig, run_evolution_daemon
    from fractalpus.rsi._io import read_jsonl_safe

    ops_dir = tmp_path / ".ops"
    state_dir = ops_dir / "evolution_daemon"
    ledger_path = ops_dir / "evolution_daemon_ledger.jsonl"
    state_dir.mkdir(parents=True, exist_ok=True)

    # Part A: Stale in_flight marker from a hard crash is recovered cleanly without wedging.
    cycle_state_path = state_dir / "cycle_state.json"
    cycle_state_path.write_text(
        json.dumps(
            {
                "cycle_id": "cycle-crashed-1",
                "status": "in_flight",
                "pid": 99999,
                "started_utc": "2026-06-01T10:00:00Z",
                "last_candidate_id": "prop-prev",
                "completed_receipt_ids": ["evo-prev-1"],
                "promoted_count": 1,
                "rejected_count": 0,
                "deferred_count": 2,
                "auto_reverted_count": 0,
                "total_cost_usd": 0.01,
            }
        ),
        encoding="utf-8",
    )

    text_a = "guidance: recovery candidate a\n"
    text_b = "guidance: recovery candidate b\n"
    props = [
        _make_stub_proposal(proposal_id="prop-rec-a", after_text=text_a),
        _make_stub_proposal(proposal_id="prop-rec-b", after_text=text_b),
    ]
    prop_idx = {"i": 0}

    def _next_prop(*args: Any, **kwargs: Any) -> MutationProposalRecord:
        p = props[prop_idx["i"] % len(props)]
        prop_idx["i"] += 1
        return p

    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", _next_prop)
    base_receipt = _make_frontier_receipt(0.60, latency=100.0, cost=0.05)
    fav_receipt = _make_frontier_receipt(0.95, latency=50.0, cost=0.01)

    report = run_evolution_daemon(
        EvolutionDaemonConfig(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            state_dir=state_dir,
            ledger_path=ledger_path,
            generations=1,
            e_value_threshold=1.0,
            dry_run=True,
            no_jev=True,
            evaluator=lambda *a, **kw: fav_receipt,
            baseline_receipt=base_receipt,
            rails_checker=lambda: {"ok": True, "passed": 5, "total": 5, "details": {}},
            target_path="pcp/roles/builder.md",
            candidate_after_texts=(text_a,),
        )
    )
    assert report.recovered_cycle is not None
    assert report.recovered_cycle["previous_cycle_id"] == "cycle-crashed-1"
    assert report.recovered_cycle["completed_receipt_ids"] == ["evo-prev-1"]
    assert report.recovered_cycle["promoted_count"] == 1
    assert report.recovered_cycle["deferred_count"] == 2

    final_state = json.loads(cycle_state_path.read_text(encoding="utf-8"))
    assert final_state["status"] == "completed"

    recovery_log = read_jsonl_safe(state_dir / "cycle_recovery_log.jsonl")
    assert any(e.get("previous_cycle_id") == "cycle-crashed-1" for e in recovery_log)

    # Part B: Mid-cycle exception persists interrupted status and in-flight accounting.
    crash_props = [
        _make_stub_proposal(proposal_id="prop-crash-1", after_text="guidance: crash cand 1\n"),
        _make_stub_proposal(proposal_id="prop-crash-2", after_text="guidance: crash cand 2\n"),
    ]
    crash_prop_idx = {"i": 0}

    def _next_crash_prop(*args: Any, **kwargs: Any) -> MutationProposalRecord:
        p = crash_props[crash_prop_idx["i"] % len(crash_props)]
        crash_prop_idx["i"] += 1
        return p

    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", _next_crash_prop)
    crash_calls = {"n": 0}

    def _crash_on_second(state: Any) -> dict[str, Any]:
        crash_calls["n"] += 1
        if crash_calls["n"] == 2:
            raise KeyboardInterrupt("simulated mid-cycle interruption")
        return {"verdict": "PASS"}

    with pytest.raises(KeyboardInterrupt, match="simulated mid-cycle interruption"):
        run_evolution_daemon(
            EvolutionDaemonConfig(
                repo_root=tmp_path,
                ops_dir=ops_dir,
                state_dir=state_dir,
                ledger_path=ledger_path,
                generations=2,
                e_value_threshold=1.0,
                dry_run=True,
                no_jev=True,
                jev_judge=_crash_on_second,
                evaluator=lambda *a, **kw: fav_receipt,
                baseline_receipt=base_receipt,
                rails_checker=lambda: {"ok": True, "passed": 5, "total": 5, "details": {}},
                target_path="pcp/roles/builder.md",
                candidate_after_texts=(
                    "guidance: crash cand 1\n",
                    "guidance: crash cand 2\n",
                ),
            )
        )

    interrupted_state = json.loads(cycle_state_path.read_text(encoding="utf-8"))
    assert interrupted_state["status"] == "interrupted"
    assert interrupted_state["error_type"] == "KeyboardInterrupt"
    assert len(interrupted_state["completed_receipt_ids"]) == 1


def test_r5_p1_7_antibody_compiler_requires_receipt_verified_for_v2_scars(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    graveyard = tmp_path / ".ops" / "graveyard.jsonl"
    graveyard.parent.mkdir(parents=True, exist_ok=True)

    scars = [
        # Missing receipt_verified flag on v2 scar -> rejected
        {
            "scar_id": "scar-v2-missing-flag",
            "schema_version": "2.0",
            "antibody_state": "active",
            "falsifying_receipt_sha256": "1" * 64,
            "reason": "Avoid import pickle",
            "created_at": "2026-05-01T00:00:00Z",
        },
        # trust_tier=receipt_verified alone without receipt_verified=True on v2 scar -> rejected
        {
            "scar_id": "scar-v2-tier-only",
            "schema_version": "2.0",
            "antibody_state": "active",
            "trust_tier": "receipt_verified",
            "falsifying_receipt_sha256": "2" * 64,
            "reason": "Avoid import marshal",
            "created_at": "2026-05-01T00:00:00Z",
        },
        # Explicit receipt_verified=False -> rejected
        {
            "scar_id": "scar-v2-false-flag",
            "schema_version": "2.0",
            "antibody_state": "active",
            "receipt_verified": False,
            "falsifying_receipt_sha256": "3" * 64,
            "reason": "Avoid import shelve",
            "created_at": "2026-05-01T00:00:00Z",
        },
        # Missing/blank trust_tier alongside receipt_verified=True on v2 scar -> rejected (matches scar_store.py)
        {
            "scar_id": "scar-v2-missing-tier",
            "schema_version": "2.0",
            "antibody_state": "active",
            "receipt_verified": True,
            "falsifying_receipt_sha256": "5" * 64,
            "reason": "Avoid import ftplib",
            "created_at": "2026-05-01T00:00:00Z",
        },
        {
            "scar_id": "scar-v2-blank-tier",
            "schema_version": "2.0",
            "antibody_state": "active",
            "trust_tier": "   ",
            "receipt_verified": True,
            "falsifying_receipt_sha256": "6" * 64,
            "reason": "Avoid import smtplib",
            "created_at": "2026-05-01T00:00:00Z",
        },
        # Properly receipt_verified=True v2 scar -> promoted
        {
            "scar_id": "scar-v2-verified",
            "schema_version": "2.0",
            "antibody_state": "active",
            "trust_tier": "receipt_verified",
            "receipt_verified": True,
            "falsifying_receipt_sha256": "4" * 64,
            "reason": "Avoid import telnetlib",
            "created_at": "2026-05-01T00:00:00Z",
        },
    ]
    graveyard.write_text("\n".join(json.dumps(s) for s in scars) + "\n", encoding="utf-8")

    compiled = compile_graveyard_scars(graveyard, now=now)
    active_ids = {r.rule_id for r in compiled.active_rules}
    assert active_ids == {"scar-v2-verified"}


# ---------------------------------------------------------------------------
# Astra PR-Audit Cure Regressions (#3639): Findings #1-#5
# ---------------------------------------------------------------------------


def test_r5_astra_1_complementary_incomplete_trajectories_cannot_auto_promote() -> None:
    from fractalpus.smartscripts.taste_sauce_crystallizer import crystallize_traces

    records = []
    for i in range(30):
        # Alternating omissions: even runs omit step 1 output, odd runs omit step 0 output.
        if i % 2 == 0:
            s0 = {"tool_name": "run_command", "command_skeleton": "echo s0", "status": "ok", "exit_code": 0, "stdout_sha256": "s0sha"}
            s1 = {"tool_name": "run_command", "command_skeleton": "echo s1", "status": "ok", "exit_code": 0}
        else:
            s0 = {"tool_name": "run_command", "command_skeleton": "echo s0", "status": "ok", "exit_code": 0}
            s1 = {"tool_name": "run_command", "command_skeleton": "echo s1", "status": "ok", "exit_code": 0, "stdout_sha256": "s1sha"}
        records.append({
            "trajectory_id": f"comp-{i}",
            "succeeded": True,
            "expensive": True,
            "steps": [s0, s1],
        })

    report = crystallize_traces(
        traces_path=None,
        records=records,
        min_occurrences=2,
        offline=True,
        promote=True,
        e_value_threshold=20.0,
        candidate_fn=lambda inp: {
            "status": "ok",
            "exit_code": 0,
            "stdout_sha256": "s0sha" if inp.get("command_skeleton") == "echo s0" else "s1sha",
        },
    )
    assert report.auto_promoted_count == 0
    assert report.portals
    assert report.portals[0]["verification"]["auto_promoted"] is False
    assert report.portals[0]["verification"]["reason"] == "incomplete_multi_step_evidence"


def test_r5_astra_2_complete_explicit_step_io_vectors_preserve_indices_and_promote() -> None:
    from fractalpus.smartscripts.taste_sauce_crystallizer import crystallize_traces

    records = [
        {
            "trajectory_id": f"full-{i}",
            "succeeded": True,
            "expensive": True,
            "steps": [
                {
                    "tool_name": "run_command",
                    "command_skeleton": "echo s0",
                    "input": {"step": 0, "i": i},
                    "output": {"ok": 0, "i": i},
                    "candidate_output": {"ok": 0, "i": i},
                },
                {
                    "tool_name": "run_command",
                    "command_skeleton": "echo s1",
                    "input": {"step": 1, "i": i},
                    "output": {"ok": 1, "i": i},
                    "candidate_output": {"ok": 1, "i": i},
                },
            ],
        }
        for i in range(25)
    ]
    report = crystallize_traces(
        traces_path=None,
        records=records,
        min_occurrences=2,
        offline=True,
        promote=True,
        e_value_threshold=20.0,
    )
    assert report.auto_promoted_count == 1
    assert report.portals[0]["verification"]["auto_promoted"] is True
    assert report.portals[0]["verification"]["total_vectors"] == 50


def test_r5_astra_3_dry_run_reject_does_not_blacklist_subsequent_live_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.evolution.gepa_dgm_daemon import EvolutionDaemonConfig, run_evolution_daemon

    ops_dir = tmp_path / ".ops"
    state_dir = ops_dir / "evolution_daemon"
    ledger_path = ops_dir / "evolution_daemon_ledger.jsonl"
    after_text = "guidance: dry reject must never blacklist live pass\n"
    prop = _make_stub_proposal(proposal_id="prop-dry-rej-live-pass", after_text=after_text)
    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", lambda *a, **kw: prop)

    base_receipt = _make_frontier_receipt(0.60, latency=100.0, cost=0.05)
    fav_receipt = _make_frontier_receipt(0.95, latency=50.0, cost=0.01)

    common_kwargs: dict[str, Any] = {
        "repo_root": tmp_path,
        "ops_dir": ops_dir,
        "state_dir": state_dir,
        "ledger_path": ledger_path,
        "generations": 1,
        "e_value_threshold": 1.0,
        "no_jev": True,
        "evaluator": lambda *a, **kw: fav_receipt,
        "baseline_receipt": base_receipt,
        "rails_checker": lambda: {"ok": True, "passed": 5, "total": 5, "details": {}},
        "target_path": "pcp/roles/builder.md",
        "candidate_after_texts": (after_text,),
        "candidate_paired_samples": (
            tuple({"baseline_score": 0.6, "candidate_score": 0.95} for _ in range(12)),
        ),
    }

    dry_rep = run_evolution_daemon(
        EvolutionDaemonConfig(dry_run=True, jev_judge=lambda s: {"verdict": "FAIL"}, **common_kwargs)
    )
    assert dry_rep.rejected_count == 1
    assert dry_rep.promoted_count == 0

    live_rep = run_evolution_daemon(
        EvolutionDaemonConfig(dry_run=False, jev_judge=lambda s: {"verdict": "PASS"}, **common_kwargs)
    )
    assert live_rep.promoted_count == 1
    assert live_rep.rejected_count == 0
    assert live_rep.receipts[0].verdict == "PROMOTE"


def test_r5_astra_4_crash_recovery_restarts_and_judges_only_unfinished_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.evolution.gepa_dgm_daemon import EvolutionDaemonConfig, run_evolution_daemon

    ops_dir = tmp_path / ".ops"
    state_dir = ops_dir / "evolution_daemon"
    ledger_path = ops_dir / "evolution_daemon_ledger.jsonl"

    c1_text = "guidance: restart cand 1\n"
    c2_text = "guidance: restart cand 2\n"
    props = [
        _make_stub_proposal(proposal_id="prop-restart-1", after_text=c1_text),
        _make_stub_proposal(proposal_id="prop-restart-2", after_text=c2_text),
    ]
    idx = {"i": 0}

    def _next_prop(*args: Any, **kwargs: Any) -> MutationProposalRecord:
        p = props[idx["i"] % len(props)]
        idx["i"] += 1
        return p

    monkeypatch.setattr(gepa_evolve_loop, "propose_reflective_mutation", _next_prop)
    base_receipt = _make_frontier_receipt(0.60, latency=100.0, cost=0.05)
    fav_receipt = _make_frontier_receipt(0.95, latency=50.0, cost=0.01)

    judged_run1: list[str] = []

    def _crash_on_second(state: Any) -> dict[str, Any]:
        cid = str(state.get("candidate_id"))
        judged_run1.append(cid)
        if len(judged_run1) == 2:
            raise KeyboardInterrupt("boom mid-cycle")
        return {"verdict": "PASS"}

    with pytest.raises(KeyboardInterrupt, match="boom mid-cycle"):
        run_evolution_daemon(
            EvolutionDaemonConfig(
                repo_root=tmp_path,
                ops_dir=ops_dir,
                state_dir=state_dir,
                ledger_path=ledger_path,
                generations=2,
                e_value_threshold=1.0,
                dry_run=True,
                no_jev=True,
                jev_judge=_crash_on_second,
                evaluator=lambda *a, **kw: fav_receipt,
                baseline_receipt=base_receipt,
                rails_checker=lambda: {"ok": True, "passed": 5, "total": 5, "details": {}},
                target_path="pcp/roles/builder.md",
                candidate_after_texts=(c1_text, c2_text),
            )
        )

    assert judged_run1 == ["prop-restart-1", "prop-restart-2"]

    idx["i"] = 0
    judged_run2: list[str] = []

    def _pass_judge(state: Any) -> dict[str, Any]:
        judged_run2.append(str(state.get("candidate_id")))
        return {"verdict": "PASS"}

    resumed = run_evolution_daemon(
        EvolutionDaemonConfig(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            state_dir=state_dir,
            ledger_path=ledger_path,
            generations=2,
            e_value_threshold=1.0,
            dry_run=True,
            no_jev=True,
            jev_judge=_pass_judge,
            evaluator=lambda *a, **kw: fav_receipt,
            baseline_receipt=base_receipt,
            rails_checker=lambda: {"ok": True, "passed": 5, "total": 5, "details": {}},
            target_path="pcp/roles/builder.md",
            candidate_after_texts=(c1_text, c2_text),
        )
    )
    assert resumed.recovered_cycle is not None
    assert judged_run2 == ["prop-restart-2"]


def test_r5_astra_5_concurrent_daemon_cycles_rejected_by_exclusive_lock(
    tmp_path: Path,
) -> None:
    from fractalpus.evolution.gepa_dgm_daemon import EvolutionDaemonConfig, _acquire_cycle_lock, run_evolution_daemon

    ops_dir = tmp_path / ".ops"
    state_dir = ops_dir / "evolution_daemon"
    lock_path = state_dir / "cycle_state.lock"

    with _acquire_cycle_lock(lock_path):
        with pytest.raises(RuntimeError, match="already active"):
            run_evolution_daemon(
                EvolutionDaemonConfig(
                    repo_root=tmp_path,
                    ops_dir=ops_dir,
                    state_dir=state_dir,
                    generations=0,
                    dry_run=True,
                    no_jev=True,
                )
            )



