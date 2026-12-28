"""Behavioral boundary tests for SWB-02 (#3477) Truth-Check Gauntlet Runner."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.commands.truth_check_cmd import cmd_truth_check
from fractalpus.pilots.truth_check import (
    REQUIRED_STAGES,
    run_truth_check_gauntlet,
    verify_truth_check_receipt,
)
from fractalpus.quality.deliverable_qa_gate import verify_receipt_signature

_GROUNDED_SOURCE = """# Release v2.4.0 Checklist (#3477)

Verify TruthCheckReceiptV1 binds repo_root, head_sha, and artifact_sha256.
Confirm BlindWitness isolates builder prose before evaluating evidence.
Confirm DeliverableQAGate checks readback attestation and factual grounding.
Budget ceiling for pilot run is $5,000.
"""

_GROUNDED_ARTIFACT = """# SWB-02 Truth-Check Verification Report (#3477)

Release v2.4.0 ships TruthCheckReceiptV1 with canonical SHA-256 signatures
bound to repo_root, head_sha, artifact_sha256, and all three stage receipts.
BlindWitness strips builder prose and self-praise lines prior to grading.
DeliverableQAGate enforces independent readback attestation and source
grounding against the $5,000 pilot budget without inventing timelines.
"""


def _init_git_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True)
    readme = repo / "README.md"
    readme.write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=str(repo), check=True)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return repo, head_sha


def _write_artifact(repo: Path, text: str = _GROUNDED_ARTIFACT) -> tuple[Path, str]:
    art = repo / "DELIVERABLE.md"
    art.write_text(text, encoding="utf-8")
    sha = hashlib.sha256(art.read_bytes()).hexdigest()
    return art, sha


def _base_spec() -> dict[str, object]:
    return {
        "spec_id": "SWB-02-3477",
        "requirements": [
            "Emit signed TruthCheckReceiptV1 bound to repo_root, head_sha, and artifact_sha256.",
            "Fail closed on timeout, contradiction, or missing evidence.",
        ],
        "acceptance_criteria": [
            "All three gauntlet stages produce signed receipts.",
        ],
    }


def _base_evidence() -> dict[str, object]:
    return {
        "test_outputs": [
            "pytest tests/test_pilot_truth_check_gauntlet.py: 10 passed",
            "All tests passed 100% verified LGTM!",
        ],
        "behavioral_traces": ["stage_1=ok stage_2=ok stage_3=ok"],
        "exit_codes": {"smoke": 0},
        "done_json": {"summary": "Trust me everything works perfectly!"},
        "builder_claims": "Self-certified green build.",
        "pr_body": "Mission accomplished.",
    }


def test_grounded_artifact_passes_all_three_stages(tmp_path: Path) -> None:
    repo, head_sha = _init_git_repo(tmp_path)
    art, art_sha = _write_artifact(repo)
    qa_out = tmp_path / "qa_receipt.json"
    captured_judge_inputs: list[dict[str, object]] = []

    def _judge(payload: dict[str, object]) -> dict[str, object]:
        captured_judge_inputs.append(payload)
        return {"verdict": "act", "covers_goal": True, "missing_safety_gate": False}

    receipt = run_truth_check_gauntlet(
        repo_root=repo,
        artifact_path=art,
        kind="external_oss_bounty_pr",
        spec=_base_spec(),
        evidence=_base_evidence(),
        blind_witness_judge=_judge,
        smoke_command=[sys.executable, "-c", "print('smoke ok')"],
        smoke_timeout_s=10.0,
        source_text=_GROUNDED_SOURCE,
        attested_sha256=art_sha,
        reviewer="independent-auditor-1",
        author="builder-1",
        deterministic_only=True,
        deliverable_qa_out_path=qa_out,
    )

    assert receipt.ok is True, receipt.errors
    assert receipt.errors == []
    assert receipt.repo_root == str(repo.resolve())
    assert receipt.head_sha == head_sha
    assert receipt.artifact_sha256 == art_sha
    for stage_name in REQUIRED_STAGES:
        assert stage_name in receipt.stages

    valid, sig_errors = verify_truth_check_receipt(receipt)
    assert valid is True, sig_errors

    # Verify builder prose and self-praise lines were hidden from blind witness judge
    assert len(captured_judge_inputs) == 1
    judge_json = json.dumps(captured_judge_inputs[0]).lower()
    assert "trust me everything works" not in judge_json
    assert "self-certified green build" not in judge_json
    assert "mission accomplished" not in judge_json
    assert "100% verified lgtm" not in judge_json
    stage1 = receipt.stages["blind_witness_audit"]
    assert "done_json" in stage1["details"]["rejected_fields"]
    assert "builder_claims" in stage1["details"]["rejected_fields"]
    assert "pr_body" in stage1["details"]["rejected_fields"]
    assert stage1["details"]["stripped_praise_lines"] >= 1

    # Verify inner DeliverableQA receipt persisted and signed
    assert qa_out.is_file()
    qa_data = json.loads(qa_out.read_text(encoding="utf-8"))
    assert verify_receipt_signature(qa_data) is True
    assert qa_data["receipt_sha256"] == receipt.stages["deliverable_qa_gate"]["details"]["qa_receipt_sha256"]


def test_smoke_command_timeout_fails_closed(tmp_path: Path) -> None:
    repo, _head_sha = _init_git_repo(tmp_path)
    art, art_sha = _write_artifact(repo)

    receipt = run_truth_check_gauntlet(
        repo_root=repo,
        artifact_path=art,
        spec=_base_spec(),
        evidence=_base_evidence(),
        smoke_command=[sys.executable, "-c", "import time; time.sleep(5)"],
        smoke_timeout_s=0.25,
        source_text=_GROUNDED_SOURCE,
        attested_sha256=art_sha,
        reviewer="independent-auditor-1",
        author="builder-1",
        deterministic_only=True,
    )

    assert receipt.ok is False
    assert "SMOKE_COMMAND_TIMEOUT" in receipt.errors
    assert receipt.stages["real_execution_smoke"]["ok"] is False
    assert receipt.stages["real_execution_smoke"]["details"]["smoke"]["timed_out"] is True
    valid, sig_errors = verify_truth_check_receipt(receipt)
    assert valid is True, sig_errors


def test_smoke_command_nonzero_exit_fails_closed(tmp_path: Path) -> None:
    repo, _head_sha = _init_git_repo(tmp_path)
    art, art_sha = _write_artifact(repo)

    receipt = run_truth_check_gauntlet(
        repo_root=repo,
        artifact_path=art,
        spec=_base_spec(),
        evidence=_base_evidence(),
        smoke_command=[sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(7)"],
        smoke_timeout_s=10.0,
        source_text=_GROUNDED_SOURCE,
        attested_sha256=art_sha,
        reviewer="independent-auditor-1",
        author="builder-1",
        deterministic_only=True,
    )

    assert receipt.ok is False
    assert "SMOKE_COMMAND_NON_ZERO_EXIT" in receipt.errors
    smoke_detail = receipt.stages["real_execution_smoke"]["details"]["smoke"]
    assert smoke_detail["exit_code"] == 7
    assert "boom" in smoke_detail["stderr_tail"]


def test_missing_execution_proof_fails_closed(tmp_path: Path) -> None:
    repo, _head_sha = _init_git_repo(tmp_path)
    art, art_sha = _write_artifact(repo)

    receipt = run_truth_check_gauntlet(
        repo_root=repo,
        artifact_path=art,
        spec=_base_spec(),
        evidence=_base_evidence(),
        source_text=_GROUNDED_SOURCE,
        attested_sha256=art_sha,
        reviewer="independent-auditor-1",
        author="builder-1",
        deterministic_only=True,
    )

    assert receipt.ok is False
    assert "MISSING_EXECUTION_PROOF" in receipt.errors
    assert receipt.stages["real_execution_smoke"]["ok"] is False


def test_static_proxy_cul_receipt_fails_closed(tmp_path: Path) -> None:
    repo, _head_sha = _init_git_repo(tmp_path)
    art, art_sha = _write_artifact(repo)

    proxy_cul = {
        "live_ghost_hands_invoked": False,
        "backend_used": "static_html",
        "output_path": "file:///tmp/fake.html",
    }
    receipt = run_truth_check_gauntlet(
        repo_root=repo,
        artifact_path=art,
        kind="ui_or_portal_workflow",
        spec=_base_spec(),
        evidence=_base_evidence(),
        cul_receipt=proxy_cul,
        source_text=_GROUNDED_SOURCE,
        attested_sha256=art_sha,
        reviewer="independent-auditor-1",
        author="builder-1",
        deterministic_only=True,
    )

    assert receipt.ok is False
    assert "INTENT_META_SUBSTITUTION_STATIC_PROXY_REJECTED" in receipt.errors
    assert receipt.stages["real_execution_smoke"]["ok"] is False


def test_live_cul_receipt_passes_stage_2(tmp_path: Path) -> None:
    repo, _head_sha = _init_git_repo(tmp_path)
    art, art_sha = _write_artifact(repo)

    live_cul = {
        "live_ghost_hands_invoked": True,
        "backend_used": "playwright_cdp",
        "url": "https://example.com/app",
        "dom_nodes_verified": 42,
        "executed_count": 3,
    }
    receipt = run_truth_check_gauntlet(
        repo_root=repo,
        artifact_path=art,
        kind="ui_or_portal_workflow",
        spec=_base_spec(),
        evidence=_base_evidence(),
        cul_receipt=live_cul,
        source_text=_GROUNDED_SOURCE,
        attested_sha256=art_sha,
        reviewer="independent-auditor-1",
        author="builder-1",
        deterministic_only=True,
    )

    assert receipt.ok is True, receipt.errors
    assert receipt.stages["real_execution_smoke"]["ok"] is True


def test_blind_witness_contradiction_and_strict_isolation_fail_closed(tmp_path: Path) -> None:
    repo, _head_sha = _init_git_repo(tmp_path)
    art, art_sha = _write_artifact(repo)

    def _reject_judge(_payload: dict[str, object]) -> dict[str, object]:
        return {"verdict": "hold", "covers_goal": False, "missing_safety_gate": True}

    rejected = run_truth_check_gauntlet(
        repo_root=repo,
        artifact_path=art,
        spec=_base_spec(),
        evidence=_base_evidence(),
        blind_witness_judge=_reject_judge,
        smoke_command=[sys.executable, "-c", "print('ok')"],
        source_text=_GROUNDED_SOURCE,
        attested_sha256=art_sha,
        reviewer="independent-auditor-1",
        author="builder-1",
        deterministic_only=True,
    )
    assert rejected.ok is False
    assert "BLIND_WITNESS_REJECTED" in rejected.errors
    assert rejected.stages["blind_witness_audit"]["ok"] is False

    strict_fail = run_truth_check_gauntlet(
        repo_root=repo,
        artifact_path=art,
        spec=_base_spec(),
        evidence=_base_evidence(),
        strict_isolation=True,
        smoke_command=[sys.executable, "-c", "print('ok')"],
        source_text=_GROUNDED_SOURCE,
        attested_sha256=art_sha,
        reviewer="independent-auditor-1",
        author="builder-1",
        deterministic_only=True,
    )
    assert strict_fail.ok is False
    assert "ISOLATION_VIOLATION" in strict_fail.errors


def test_missing_evidence_and_empty_spec_fail_closed(tmp_path: Path) -> None:
    repo, _head_sha = _init_git_repo(tmp_path)
    art, art_sha = _write_artifact(repo)

    receipt = run_truth_check_gauntlet(
        repo_root=repo,
        artifact_path=art,
        spec={},
        evidence={},
        smoke_command=[sys.executable, "-c", "print('ok')"],
        source_text=_GROUNDED_SOURCE,
        attested_sha256=art_sha,
        reviewer="independent-auditor-1",
        author="builder-1",
        deterministic_only=True,
    )

    assert receipt.ok is False
    assert "UNGROUNDED_EMPTY_SPEC" in receipt.errors
    assert "MISSING_BLIND_WITNESS_EVIDENCE" in receipt.errors


def test_deliverable_qa_failure_blocks_gauntlet(tmp_path: Path) -> None:
    repo, _head_sha = _init_git_repo(tmp_path)
    art, _art_sha = _write_artifact(repo)

    receipt = run_truth_check_gauntlet(
        repo_root=repo,
        artifact_path=art,
        spec=_base_spec(),
        evidence=_base_evidence(),
        smoke_command=[sys.executable, "-c", "print('ok')"],
        source_text=_GROUNDED_SOURCE,
        attested_sha256="0" * 64,
        reviewer="builder-1",
        author="builder-1",
        deterministic_only=True,
    )

    assert receipt.ok is False
    assert "READBACK_SELF_ATTESTATION_FORBIDDEN" in receipt.errors
    assert "READBACK_SHA256_MISMATCH" in receipt.errors
    assert receipt.stages["deliverable_qa_gate"]["ok"] is False


def test_tampered_receipt_fails_signature_verification(tmp_path: Path) -> None:
    repo, _head_sha = _init_git_repo(tmp_path)
    art, art_sha = _write_artifact(repo)

    receipt = run_truth_check_gauntlet(
        repo_root=repo,
        artifact_path=art,
        spec=_base_spec(),
        evidence=_base_evidence(),
        smoke_command=[sys.executable, "-c", "print('ok')"],
        source_text=_GROUNDED_SOURCE,
        attested_sha256=art_sha,
        reviewer="independent-auditor-1",
        author="builder-1",
        deterministic_only=True,
    )
    assert receipt.ok is True

    tampered = receipt.to_dict()
    tampered["head_sha"] = "deadbeef" * 5
    valid, errors = verify_truth_check_receipt(tampered)
    assert valid is False
    assert "OUTER_SIGNATURE_INVALID" in errors

    missing_stage = receipt.to_dict()
    del missing_stage["stages"]["real_execution_smoke"]
    valid2, errors2 = verify_truth_check_receipt(missing_stage)
    assert valid2 is False
    assert any(e.startswith("MISSING_STAGE:") for e in errors2)


def test_cli_run_and_verify_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    discover_commands()
    truth_check_spec = get_command_spec("truth-check")
    assert truth_check_spec is not None
    assert truth_check_spec.register_parser is not None
    assert truth_check_spec.handler is not None

    repo, _head_sha = _init_git_repo(tmp_path)
    art, art_sha = _write_artifact(repo)
    spec_path = tmp_path / "spec.json"
    ev_path = tmp_path / "evidence.json"
    src_path = tmp_path / "source.md"
    out_path = tmp_path / "truth_check_receipt.json"

    spec_path.write_text(json.dumps(_base_spec()), encoding="utf-8")
    ev_path.write_text(json.dumps(_base_evidence()), encoding="utf-8")
    src_path.write_text(_GROUNDED_SOURCE, encoding="utf-8")

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    truth_check_spec.register_parser(sub)

    run_args = parser.parse_args(
        [
            "truth-check",
            "run",
            "--repo",
            str(repo),
            "--artifact",
            str(art),
            "--spec-file",
            str(spec_path),
            "--evidence-file",
            str(ev_path),
            "--source",
            str(src_path),
            "--smoke-cmd",
            f"{sys.executable} -c print(123)",
            "--attested-sha256",
            art_sha,
            "--reviewer",
            "independent-auditor-cli",
            "--author",
            "builder-cli",
            "--deterministic",
            "--out",
            str(out_path),
        ]
    )
    rc_run = truth_check_spec.handler(run_args)
    run_stdout = capsys.readouterr().out
    assert rc_run == 0, run_stdout
    assert out_path.is_file()

    verify_args = parser.parse_args(["truth-check", "verify", "--receipt", str(out_path)])
    rc_verify = truth_check_spec.handler(verify_args)
    verify_stdout = capsys.readouterr().out
    assert rc_verify == 0, verify_stdout
    assert json.loads(verify_stdout)["signature_valid"] is True

    # Tamper saved receipt -> verify must exit 1
    data = json.loads(out_path.read_text(encoding="utf-8"))
    data["artifact_sha256"] = "f" * 64
    out_path.write_text(json.dumps(data), encoding="utf-8")
    rc_tampered = cmd_truth_check(verify_args)
    tampered_stdout = capsys.readouterr().out
    assert rc_tampered == 1
    assert json.loads(tampered_stdout)["signature_valid"] is False
