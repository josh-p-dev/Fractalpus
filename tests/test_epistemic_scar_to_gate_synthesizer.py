"""Unit and live-entrypoint behavioral tests for the Scar-to-Gate Proposal Synthesizer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.commands import epistemic_cmd
from fractalpus.epistemic.scar_to_gate_synthesizer import (
    FailureFamilySpec,
    GateProposal,
    ScarRecord,
    ScarToGateReport,
    compute_compounding_roi,
    load_scars_from_path,
    synthesize_scar_to_gate_proposals,
)


def test_clusters_known_failure_families_and_emits_structured_proposals() -> None:
    scars = [
        {
            "scar_id": "scar-bom-1",
            "title": "UTF-8 BOM broke JSON config parser in scripts/sync.py",
            "severity": "high",
        },
        "[scar-bom-2] Byte order mark \\ufeff leaked into fractalpus/config.json",
        {
            "scar_id": "scar-win-1",
            "message": "Windows console-window flash from subprocess.run missing CREATE_NO_WINDOW",
            "target_path": "fractalpus/bus/launcher.py",
        },
        {
            "scar_id": "scar-lock-1",
            "description": "Stale lock contention blocked bus launch after worker crash",
            "hit_count": 2,
        },
        {
            "scar_id": "scar-iso-1",
            "summary": "Path-isolation leak: host-local path escaped worktree root",
            "severity": "critical",
            "target_path": "fractalpus/commands/epistemic_cmd.py",
        },
        "[scar-autophagy-1] Cement test churn: tests/test_wheel_smoke_gate.py — Stop coupling to internal refactors",
    ]

    report = synthesize_scar_to_gate_proposals(scars)
    assert isinstance(report, ScarToGateReport)
    assert report.total_scars_ingested == 6
    assert report.total_hits == 7

    by_family = {proposal.family_id: proposal for proposal in report.proposals}
    assert {
        "bom_parse_error",
        "console_window_leak",
        "stale_lock_contention",
        "path_isolation_leak",
        "cement_test_autophagy",
    }.issubset(by_family.keys())

    bom = by_family["bom_parse_error"]
    assert isinstance(bom, GateProposal)
    assert bom.hit_count == 2
    assert bom.severity == "high"
    assert bom.roi_score > 0
    assert bom.target_invariant
    assert bom.proposed_gate_path.endswith(".py")
    assert "def test_" in bom.proposed_test_case
    assert set(bom.source_scar_ids) == {"scar-bom-1", "scar-bom-2"}

    payload = report.to_dict()
    assert payload["proposal_count"] == len(report.proposals)
    assert all(
        {
            "family_id",
            "hit_count",
            "severity",
            "roi_score",
            "target_invariant",
            "proposed_gate_path",
            "proposed_test_case",
            "source_scar_ids",
        }.issubset(item.keys())
        for item in payload["proposals"]
    )


def test_roi_ranking_order_and_deterministic_tie_breaking() -> None:
    scars = [
        # 1 hit, medium severity (lowest ROI)
        {"scar_id": "s-ssot-1", "title": "SSOT literal drift in version string", "severity": "medium"},
        # 3 hits, high severity (medium-high ROI)
        {"scar_id": "s-bom-1", "title": "BOM parse error in manifest", "hit_count": 3, "severity": "high"},
        # 4 hits, critical severity (highest ROI)
        {"scar_id": "s-iso-1", "title": "Path-isolation leak across worktrees", "hit_count": 4, "severity": "critical"},
    ]

    report = synthesize_scar_to_gate_proposals(scars)
    ranked_ids = [p.family_id for p in report.proposals]
    assert ranked_ids == ["path_isolation_leak", "bom_parse_error", "ssot_literal_drift"]
    scores = [p.roi_score for p in report.proposals]
    assert scores == sorted(scores, reverse=True)

    # Verify deterministic tie-breaking by family_id asc when roi_score and hit_count match.
    custom_families = [
        FailureFamilySpec(
            family_id="zeta_family",
            label="Zeta",
            patterns=(r"zeta_marker",),
            default_severity="medium",
            prevention_leverage=1.0,
            target_invariant="Zeta invariant",
            proposed_gate_path="scripts/check_zeta.py",
            test_template="def test_zeta():\n    assert True\n",
        ),
        FailureFamilySpec(
            family_id="alpha_family",
            label="Alpha",
            patterns=(r"alpha_marker",),
            default_severity="medium",
            prevention_leverage=1.0,
            target_invariant="Alpha invariant",
            proposed_gate_path="scripts/check_alpha.py",
            test_template="def test_alpha():\n    assert True\n",
        ),
    ]
    tie_report = synthesize_scar_to_gate_proposals(
        ["zeta_marker occurred", "alpha_marker occurred"],
        extra_families=custom_families,
    )
    assert [p.family_id for p in tie_report.proposals] == ["alpha_family", "zeta_family"]
    assert tie_report.proposals[0].roi_score == tie_report.proposals[1].roi_score


def test_min_hits_threshold_and_fallback_clustering() -> None:
    scars = [
        ScarRecord(scar_id="fb-1", text="Webhook signature mismatch on retry", category="webhook_sig"),
        ScarRecord(scar_id="fb-2", text="Webhook signature mismatch on callback", category="webhook_sig"),
        ScarRecord(scar_id="one-off", text="Rare transient DNS hiccup"),
    ]
    report = synthesize_scar_to_gate_proposals(scars, min_hits=2)
    assert len(report.proposals) == 1
    prop = report.proposals[0]
    assert prop.family_id == "webhook_sig"
    assert prop.hit_count == 2
    assert prop.source_scar_ids == ("fb-1", "fb-2")
    assert len(report.unpromoted_families) == 1

    # Verify compounding ROI increases superlinearly with hits.
    roi_1 = compute_compounding_roi(hit_count=1, severity="high", prevention_leverage=1.3)
    roi_2 = compute_compounding_roi(hit_count=2, severity="high", prevention_leverage=1.3)
    assert roi_2 > 2.0 * roi_1


def test_load_scars_from_bom_prefixed_jsonl(tmp_path: Path) -> None:
    scar_file = tmp_path / "scars.jsonl"
    content = (
        json.dumps({"scar_id": "bom-jsonl-1", "title": "UTF-8 BOM parse error", "hit_count": 2})
        + "\n"
        + '"[scar-lock-9] Stale lock contention in worker pool"\n'
    )
    scar_file.write_bytes(b"\xef\xbb\xbf" + content.encode("utf-8"))

    loaded = load_scars_from_path(scar_file)
    assert len(loaded) == 2
    assert loaded[0].scar_id == "bom-jsonl-1"
    assert loaded[0].hit_count == 2
    assert loaded[1].scar_id == "scar-lock-9"


def test_live_epistemic_cmd_scar_to_gate_json_and_markdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    scar_log = tmp_path / "scars.jsonl"
    entries = [
        {"scar_id": "live-iso-1", "title": "Path-isolation leak in artifact export", "severity": "critical", "hit_count": 2},
        {"scar_id": "live-iso-2", "title": "Path traversal outside repository root", "severity": "critical"},
        {"scar_id": "live-win-1", "title": "Console-window leak missing CREATE_NO_WINDOW", "hit_count": 2},
        {"scar_id": "live-bom-1", "title": "BOM parse error on config"},
    ]
    scar_log.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    rc_json = epistemic_cmd.main(
        ["scar-to-gate", "--input", str(scar_log), "--min-hits", "2", "--json"]
    )
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total_scars_ingested"] == 4
    assert payload["proposal_count"] == 2
    assert [p["family_id"] for p in payload["proposals"]] == [
        "path_isolation_leak",
        "console_window_leak",
    ]
    assert "bom_parse_error" in payload["unpromoted_families"]

    rc_md = epistemic_cmd.main(["scar-to-gate", "--input", str(scar_log), "--min-hits", "2"])
    assert rc_md == 0
    markdown = capsys.readouterr().out
    assert "# Automated Scar-to-Gate Proposal Report" in markdown
    assert "`path_isolation_leak`" in markdown
    assert "`console_window_leak`" in markdown
    assert "scripts/check_public_hygiene.py" in markdown


def test_live_epistemic_cmd_scar_to_gate_rejects_traversal_and_bad_min_hits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc_path:
        epistemic_cmd.main(["scar-to-gate", "--input", "../outside.jsonl"])
    assert exc_path.value.code == 2
    assert "error:" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc_hits:
        epistemic_cmd.main(["scar-to-gate", "--min-hits", "0"])
    assert exc_hits.value.code == 2
    assert "error:" in capsys.readouterr().err
