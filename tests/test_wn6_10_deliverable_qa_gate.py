"""Behavioral tests for WN6-10 Fail-Closed DeliverableQAGate."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

from fractalpus.quality.deliverable_qa_gate import (
    verify_deliverable_qa,
    verify_receipt_signature,
    write_deliverable_qa_receipt,
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_good_podcast_dir(tmp_path: Path) -> Path:
    ep = tmp_path / "ep04"
    ep.mkdir(parents=True, exist_ok=True)
    briefing = (
        "## Wave N+6 Shipped Architecture\n"
        "Release v5.2.0 landed issue #3053 (WN6-10) with DeliverableQAGate and GhostHands.\n"
        "The total security bounty pool is $58K across eight targets.\n\n"
        "## Real Browser Verification\n"
        "Every UI workflow must prove live GhostHands execution against real endpoints.\n"
    )
    script = (
        "## Wave N+6 Shipped Architecture\n"
        "**Maya:** Release v5.2.0 shipped issue #3053 and WN6-10 with DeliverableQAGate.\n"
        "**Leo:** The security bounty pool totals $58K across eight targets, all grounded in source facts.\n\n"
        "## Real Browser Verification\n"
        "**Maya:** GhostHands verifies real browser sessions instead of static HTML mockups.\n"
    )
    (ep / "source_briefing.md").write_text(briefing, encoding="utf-8", newline="\n")
    (ep / "script.md").write_text(script, encoding="utf-8", newline="\n")
    (ep / "podcast.wav").write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64)
    (ep / "synth_manifest.json").write_text(
        json.dumps(
            {
                "missing_segments": 0,
                "silent_chapters": 0,
                "leaked_speaker_prefixes": 0,
                "chapters": [{"id": 1, "missing_segments": 0, "silent": False, "leaked_speaker_prefixes": 0}],
            }
        ),
        encoding="utf-8",
    )
    (ep / "readback_attestation.json").write_text(
        json.dumps(
            {
                "attested_sha256": _sha256(script),
                "reviewer": "independent-qa-reviewer",
                "author": "podcast-builder",
                "full_content_read": True,
            }
        ),
        encoding="utf-8",
    )
    return ep


def test_all_four_deliverable_kinds_pass_end_to_end(tmp_path: Path) -> None:
    # 1. podcast_episode
    ep = _make_good_podcast_dir(tmp_path)
    pod_receipt = verify_deliverable_qa(
        kind="podcast_episode",
        artifact_path=ep,
        deterministic_only=True,
    )
    assert pod_receipt.ok is True
    assert pod_receipt.grounding_provenance == "deterministic_fallback"
    assert verify_receipt_signature(pod_receipt) is True

    # 2. ui_or_portal_workflow
    ui_doc = tmp_path / "ui_workflow.md"
    ui_text = (
        "Executed the live portal checkout workflow using GhostHands against the staging URL "
        "and captured a verified DOM snapshot after submitting the form."
    )
    ui_doc.write_text(ui_text, encoding="utf-8")
    ui_receipt = verify_deliverable_qa(
        kind="ui_or_portal_workflow",
        artifact_path=ui_doc,
        attested_sha256=_sha256(ui_text),
        reviewer="qa-verifier",
        cul_receipt={
            "live_ghost_hands_invoked": True,
            "backend_used": "cdp_browser",
            "url": "https://portal.example.org/dashboard",
            "dom_snapshot_sha256": "a" * 64,
        },
        deterministic_only=True,
    )
    assert ui_receipt.ok is True
    assert verify_receipt_signature(ui_receipt) is True

    # 3. external_oss_bounty_pr
    pr_doc = tmp_path / "pr_summary.md"
    pr_text = (
        "PR #412 fixes the race condition in DeliverableQAGate for release v5.2.0 by "
        "validating canonical SHA-256 digests before persisting receipts to disk."
    )
    pr_doc.write_text(pr_text, encoding="utf-8")
    pr_receipt = verify_deliverable_qa(
        kind="external_oss_bounty_pr",
        artifact_path=pr_doc,
        attested_sha256=_sha256(pr_text),
        reviewer="oss-reviewer",
        deterministic_only=True,
    )
    assert pr_receipt.ok is True

    # 4. security_bounty_submission with .ops/ghost_hands_outcomes.jsonl
    bounty_dir = tmp_path / "bounty_sub"
    bounty_dir.mkdir()
    report_text = (
        "Confirmed authentication bypass on target portal during live GhostHands verification "
        "and paused cleanly at the Tier B submission gate for human approval."
    )
    (bounty_dir / "SUBMISSION_REPORT.md").write_text(report_text, encoding="utf-8")
    outcomes_jsonl = tmp_path / "ghost_hands_outcomes.jsonl"
    outcomes_jsonl.write_text(
        json.dumps(
            {
                "abstained": False,
                "backend_used": "playwright_cdp",
                "executed_count": 3,
                "paused_tier_b_count": 1,
                "url": "https://hackerone.com/reports/new",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    bounty_receipt = verify_deliverable_qa(
        kind="security_bounty_submission",
        artifact_path=bounty_dir,
        attested_sha256=_sha256(report_text),
        reviewer="security-lead",
        cul_receipt_path=outcomes_jsonl,
        deterministic_only=True,
    )
    assert bounty_receipt.ok is True


def test_check1_readback_failures(tmp_path: Path) -> None:
    doc = tmp_path / "pr.md"
    text = (
        "This is a substantive pull request summary describing the concrete bug fix "
        "and verification steps executed across the test suite."
    )
    doc.write_text(text, encoding="utf-8")

    # Missing attestation
    r_missing = verify_deliverable_qa(kind="external_oss_bounty_pr", artifact_path=doc)
    assert r_missing.ok is False
    assert "READBACK_ATTESTATION_MISSING" in r_missing.errors

    # Stale / mismatched SHA-256
    r_bad_sha = verify_deliverable_qa(
        kind="external_oss_bounty_pr",
        artifact_path=doc,
        attested_sha256="0" * 64,
        reviewer="qa-reviewer",
    )
    assert r_bad_sha.ok is False
    assert "READBACK_SHA256_MISMATCH" in r_bad_sha.errors

    # Self-attestation forbidden
    r_self = verify_deliverable_qa(
        kind="external_oss_bounty_pr",
        artifact_path=doc,
        attested_sha256=_sha256(text),
        reviewer="Agent-Alpha",
        author="agent-alpha",
    )
    assert r_self.ok is False
    assert "READBACK_SELF_ATTESTATION_FORBIDDEN" in r_self.errors

    # Empty / stub artifact
    stub = tmp_path / "stub.md"
    stub.write_text("Too short.", encoding="utf-8")
    r_stub = verify_deliverable_qa(
        kind="external_oss_bounty_pr",
        artifact_path=stub,
        attested_sha256=_sha256("Too short."),
        reviewer="qa-reviewer",
    )
    assert r_stub.ok is False
    assert "EMPTY_OR_INSUFFICIENT_CONTENT" in r_stub.errors


def test_check2_episode04_hallucination_and_currency_distortion_regression(tmp_path: Path) -> None:
    ep = _make_good_podcast_dir(tmp_path)
    hallucinated_script = (
        "## Wave N+6 Shipped Architecture\n"
        "**Maya:** It was fine for weeks until the system suddenly broke on Friday.\n"
        "**Leo:** We shipped 58K live-verified bounties in release v5.2.0 for issue #3053 and WN6-10.\n\n"
        "## Real Browser Verification\n"
        "**Maya:** GhostHands ran against the live portal.\n"
    )
    (ep / "script.md").write_text(hallucinated_script, encoding="utf-8")
    (ep / "readback_attestation.json").write_text(
        json.dumps(
            {
                "attested_sha256": _sha256(hallucinated_script),
                "reviewer": "independent-qa-reviewer",
                "full_content_read": True,
            }
        ),
        encoding="utf-8",
    )

    receipt = verify_deliverable_qa(
        kind="podcast_episode",
        artifact_path=ep,
        deterministic_only=True,
    )
    assert receipt.ok is False
    assert "HALLUCINATED_TIMELINE_FABRICATION" in receipt.errors
    assert "CURRENCY_TO_COUNT_DISTORTION" in receipt.errors


def test_check2_missing_core_anchors_and_jev_provenance(tmp_path: Path) -> None:
    source = (
        "## DeliverableQAGate Spec\n"
        "Release v5.2.0 tracks #3053 and WN6-10 with a $58K security budget and GhostHands.\n"
    )
    unrelated = (
        "Today we talk about baking sourdough bread with flour, water, salt, and patience "
        "in a warm kitchen until the crust turns golden brown and crisp."
    )
    doc = tmp_path / "doc.md"
    doc.write_text(unrelated, encoding="utf-8")

    r_anchors = verify_deliverable_qa(
        kind="external_oss_bounty_pr",
        artifact_path=doc,
        source_text=source,
        attested_sha256=_sha256(unrelated),
        reviewer="qa-reviewer",
        deterministic_only=True,
    )
    assert r_anchors.ok is False
    assert "MISSING_CORE_SOURCE_ANCHORS" in r_anchors.errors
    assert r_anchors.grounding_provenance == "deterministic_fallback"

    # Hosted Jev S1 pass via injectable evaluator
    good_text = (
        "Release v5.2.0 implements DeliverableQAGate for #3053 and WN6-10 with $58K budget "
        "and real GhostHands verification."
    )
    doc.write_text(good_text, encoding="utf-8")

    def _jev_pass(_state, _questions):
        return {
            "answers": {
                "contains_hallucinated_backstory": {"value": False, "prob": 0.05},
                "contradicts_or_distorts_source_facts": {"value": False, "prob": 0.04},
                "ready_for_human_without_embarrassment": {"value": True, "prob": 0.96},
            }
        }

    r_jev_pass = verify_deliverable_qa(
        kind="external_oss_bounty_pr",
        artifact_path=doc,
        source_text=source,
        attested_sha256=_sha256(good_text),
        reviewer="qa-reviewer",
        jev_evaluator=_jev_pass,
    )
    assert r_jev_pass.ok is True
    assert r_jev_pass.grounding_provenance == "hosted_jev"

    # Hosted Jev S1 fail
    def _jev_fail(_state, _questions):
        return {
            "answers": {
                "contains_hallucinated_backstory": {"value": True, "prob": 0.88},
                "contradicts_or_distorts_source_facts": {"value": False, "prob": 0.12},
                "ready_for_human_without_embarrassment": {"value": False, "prob": 0.20},
            }
        }

    r_jev_fail = verify_deliverable_qa(
        kind="external_oss_bounty_pr",
        artifact_path=doc,
        source_text=source,
        attested_sha256=_sha256(good_text),
        reviewer="qa-reviewer",
        jev_evaluator=_jev_fail,
    )
    assert r_jev_fail.ok is False
    assert r_jev_fail.grounding_provenance == "hosted_jev"
    assert "JEV_S1_HALLUCINATION_OR_DISTORTION_DETECTED" in r_jev_fail.errors


def test_check3_static_html_proxy_meta_substitution_rejected(tmp_path: Path) -> None:
    doc = tmp_path / "SUBMISSION_REPORT.md"
    text = (
        "8/8 STAGED_AT_TIER_B_GATE rendered into submission_queue.html via regex dataclass prefill "
        "ready for review without launching a browser."
    )
    doc.write_text(text, encoding="utf-8")

    receipt = verify_deliverable_qa(
        kind="security_bounty_submission",
        artifact_path=doc,
        attested_sha256=_sha256(text),
        reviewer="qa-reviewer",
        cul_receipt={
            "status": "8/8 STAGED_AT_TIER_B_GATE",
            "live_ghost_hands_invoked": False,
            "mode": "regex_prefill",
            "output_path": "file:///tmp/submission_queue.html",
        },
        deterministic_only=True,
    )
    assert receipt.ok is False
    assert "INTENT_META_SUBSTITUTION_STATIC_PROXY_REJECTED" in receipt.errors


def test_check4_audio_integrity_and_canned_chapter_blueprints(tmp_path: Path) -> None:
    # Missing audio
    ep1 = _make_good_podcast_dir(tmp_path / "case1")
    (ep1 / "podcast.wav").unlink()
    r1 = verify_deliverable_qa(kind="podcast_episode", artifact_path=ep1, deterministic_only=True)
    assert r1.ok is False
    assert "MISSING_PODCAST_AUDIO_ARTIFACT" in r1.errors

    # Manifest defects
    ep2 = _make_good_podcast_dir(tmp_path / "case2")
    (ep2 / "synth_manifest.json").write_text(
        json.dumps(
            {
                "missing_segments": 2,
                "silent_chapters": 1,
                "leaked_speaker_prefixes": 3,
            }
        ),
        encoding="utf-8",
    )
    r2 = verify_deliverable_qa(kind="podcast_episode", artifact_path=ep2, deterministic_only=True)
    assert r2.ok is False
    assert "AUDIO_MISSING_SEGMENTS" in r2.errors
    assert "AUDIO_SILENT_CHAPTERS" in r2.errors
    assert "AUDIO_LEAKED_SPEAKER_PREFIXES" in r2.errors

    # Canned _CHAPTER_BLUEPRINTS headings
    ep3 = _make_good_podcast_dir(tmp_path / "case3")
    canned_script = (
        "## Why This Problem Refuses to Stay Quiet\n"
        "**Maya:** Release v5.2.0 shipped issue #3053 and WN6-10 with DeliverableQAGate and $58K.\n\n"
        "## Tracing the Real Data Path\n"
        "**Leo:** GhostHands verifies real browser sessions end to end.\n"
    )
    (ep3 / "script.md").write_text(canned_script, encoding="utf-8")
    (ep3 / "readback_attestation.json").write_text(
        json.dumps(
            {
                "attested_sha256": _sha256(canned_script),
                "reviewer": "independent-qa-reviewer",
                "full_content_read": True,
            }
        ),
        encoding="utf-8",
    )
    r3 = verify_deliverable_qa(kind="podcast_episode", artifact_path=ep3, deterministic_only=True)
    assert r3.ok is False
    assert "CANNED_CHAPTER_BLUEPRINTS_DETECTED" in r3.errors


def test_receipt_signature_tamper_detection_and_cli_end_to_end(tmp_path: Path) -> None:
    ep = _make_good_podcast_dir(tmp_path)
    out_file = tmp_path / "qa_receipt.json"

    # CLI pass (exit 0)
    proc_ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "deliverable-qa",
            "verify",
            "--kind",
            "podcast_episode",
            "--artifact",
            str(ep),
            "--deterministic",
            "--out",
            str(out_file),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert out_file.is_file()
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["ok"] is True
    assert verify_receipt_signature(saved) is True

    # Tamper detection
    tampered = dict(saved)
    tampered["errors"] = ["INJECTED"]
    assert verify_receipt_signature(tampered) is False
    tampered_ok = dict(saved)
    tampered_ok["ok"] = False
    assert verify_receipt_signature(tampered_ok) is False

    # CLI fail-closed (exit 1)
    bad_out = tmp_path / "bad_receipt.json"
    proc_fail = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "deliverable-qa",
            "verify",
            "--kind",
            "unsupported_kind",
            "--artifact",
            str(ep),
            "--out",
            str(bad_out),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_fail.returncode == 1
    bad_saved = json.loads(bad_out.read_text(encoding="utf-8"))
    assert bad_saved["ok"] is False
    assert "UNSUPPORTED_DELIVERABLE_KIND" in bad_saved["errors"]
    assert verify_receipt_signature(bad_saved) is True
    write_deliverable_qa_receipt(
        verify_deliverable_qa(kind="podcast_episode", artifact_path=ep, deterministic_only=True),
        tmp_path / "written.json",
    )
    assert (tmp_path / "written.json").is_file()

    # CLI verify-receipt: valid signed receipt -> exit 0
    proc_vr_ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "deliverable-qa",
            "verify-receipt",
            "--receipt",
            str(out_file),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_vr_ok.returncode == 0, proc_vr_ok.stderr

    # CLI verify-receipt: tampered receipt -> exit 1
    tampered_path = tmp_path / "tampered_receipt.json"
    tampered_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
    proc_vr_bad = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "deliverable-qa",
            "verify-receipt",
            "--receipt",
            str(tampered_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_vr_bad.returncode == 1


def test_jev_wire_schema_noul_parsing_ledger_and_https_html_url(
    tmp_path: Path, monkeypatch
) -> None:
    from enum import Enum
    from types import SimpleNamespace

    from fractalpus.quality.deliverable_qa_gate import (
        _JEV_GROUNDING_QUESTIONS,
        _emit_ledger_best_effort,
        _parse_jev_noul,
    )

    # (a) Hosted Jev 1.16.0 wire schema keys (behavioral membership, non-cement)
    assert len(_JEV_GROUNDING_QUESTIONS) == 3
    for q in _JEV_GROUNDING_QUESTIONS:
        assert {"id", "type", "instructions"}.issubset(q)
        assert "kind" not in q and "prompt" not in q
        assert q["type"] == "noul"
        assert isinstance(q["instructions"], str) and q["instructions"].strip()

    assert _parse_jev_noul({"noul": 0.91}) == (True, 0.91)
    assert _parse_jev_noul({"noul": 0.04}) == (False, 0.04)

    class _FakeStatus(Enum):
        OK = "ok"

    source = "## DeliverableQAGate\nRelease v5.2.0 tracks #3053 and WN6-10 ($58K).\n"
    good_text = (
        "Release v5.2.0 implements DeliverableQAGate for #3053 and WN6-10 with $58K budget "
        "and verified live checks."
    )
    doc = tmp_path / "jev_doc.md"
    doc.write_text(good_text, encoding="utf-8", newline="\n")

    def _jev_enum_decision(_state, questions):
        assert all(q["type"] == "noul" and "instructions" in q for q in questions)
        return SimpleNamespace(
            status=_FakeStatus.OK,
            call_id="call-wn6-10-test",
            model="jev-1.16.0",
            answers={
                "contains_hallucinated_backstory": {"noul": 0.04},
                "contradicts_or_distorts_source_facts": {"noul": 0.03},
                "ready_for_human_without_embarrassment": {"noul": 0.95},
            },
        )

    r_jev = verify_deliverable_qa(
        kind="external_oss_bounty_pr",
        artifact_path=doc,
        source_text=source,
        attested_sha256=_sha256(good_text),
        reviewer="qa-reviewer",
        jev_evaluator=_jev_enum_decision,
    )
    assert r_jev.ok is True
    assert r_jev.grounding_provenance == "hosted_jev"
    jev_ans = r_jev.checks["factual_grounding"]["jev_answers"]
    assert jev_ans["call_id"] == "call-wn6-10-test"
    assert jev_ans["model"] == "jev-1.16.0"

    # (b) Ledger telemetry records cleanly to temp FRACTALPUS_OPS_DIR
    ops_dir = tmp_path / "ops_ledger"
    ops_dir.mkdir()
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    _emit_ledger_best_effort("podcast_episode", True, [])
    ledger_file = ops_dir / "capability_ledger.jsonl"
    assert ledger_file.is_file()
    assert "fractalpus.quality.deliverable_qa_gate" in ledger_file.read_text(encoding="utf-8")

    # (c) Real https://*.html URL with live_ghost_hands_invoked=True passes
    ui_doc = tmp_path / "https_html_ui.md"
    ui_text = (
        "Submitted the live security form via GhostHands on https://portal.example.org/submit.html "
        "and verified the live server response."
    )
    ui_doc.write_text(ui_text, encoding="utf-8", newline="\n")
    r_https_html = verify_deliverable_qa(
        kind="ui_or_portal_workflow",
        artifact_path=ui_doc,
        attested_sha256=_sha256(ui_text),
        reviewer="qa-reviewer",
        cul_receipt={
            "live_ghost_hands_invoked": True,
            "backend_used": "cdp_browser",
            "url": "https://portal.example.org/submit.html",
        },
        deterministic_only=True,
    )
    assert r_https_html.ok is True


def test_live_commands_entrypoint_discovery_and_dispatch(tmp_path: Path) -> None:
    from fractalpus.commands import discover_commands, get_command_spec

    discover_commands()
    spec = get_command_spec("deliverable-qa")
    assert spec is not None
    assert spec.register_parser is not None
    assert spec.handler is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    ep = _make_good_podcast_dir(tmp_path)
    out_file = tmp_path / "live_qa_receipt.json"
    args = parser.parse_args(
        [
            "deliverable-qa",
            "verify",
            "--kind",
            "podcast_episode",
            "--artifact",
            str(ep),
            "--deterministic",
            "--out",
            str(out_file),
            "--json",
        ]
    )
    rc = spec.handler(args)
    assert rc == 0
    assert out_file.is_file()
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["ok"] is True
    assert verify_receipt_signature(saved) is True

    vr_args = parser.parse_args(
        [
            "deliverable-qa",
            "verify-receipt",
            "--receipt",
            str(out_file),
            "--json",
        ]
    )
    assert spec.handler(vr_args) == 0

    proxy_doc = tmp_path / "SUBMISSION_REPORT.md"
    proxy_text = (
        "8/8 STAGED_AT_TIER_B_GATE rendered into submission_queue.html via regex dataclass prefill "
        "ready for review without launching a browser."
    )
    proxy_doc.write_text(proxy_text, encoding="utf-8", newline="\n")
    proxy_cul = tmp_path / "proxy_cul_receipt.json"
    proxy_cul.write_text(
        json.dumps(
            {
                "status": "8/8 STAGED_AT_TIER_B_GATE",
                "live_ghost_hands_invoked": False,
                "mode": "regex_prefill",
                "output_path": "file:///tmp/submission_queue.html",
            }
        ),
        encoding="utf-8",
    )
    proxy_out = tmp_path / "proxy_qa_receipt.json"
    proxy_args = parser.parse_args(
        [
            "deliverable-qa",
            "verify",
            "--kind",
            "security_bounty_submission",
            "--artifact",
            str(proxy_doc),
            "--cul-receipt",
            str(proxy_cul),
            "--attested-sha256",
            _sha256(proxy_text),
            "--reviewer",
            "qa-reviewer",
            "--deterministic",
            "--out",
            str(proxy_out),
            "--json",
        ]
    )
    proxy_rc = spec.handler(proxy_args)
    assert proxy_rc == 1
    assert proxy_out.is_file()
    proxy_saved = json.loads(proxy_out.read_text(encoding="utf-8"))
    assert proxy_saved["ok"] is False
    assert "INTENT_META_SUBSTITUTION_STATIC_PROXY_REJECTED" in proxy_saved["errors"]


