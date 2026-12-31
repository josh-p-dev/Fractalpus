"""Behavioral tests for WL-2 Dual-Blade Anti-Monkey-Paw structured receipts."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.anti_sandbag_auditor import (
    BLADE_1_HOLLOW_COMPLIANCE,
    BLADE_2_SECOND_ORDER_CONSEQUENCES,
    audit_repo,
    build_dual_blade_verdicts,
)
from fractalpus.quality.frontier_sandbag_inquisitor import (
    EvidenceDossier,
    SemanticSuspect,
    run_frontier_inquisition,
)

_REQUIRED_VERDICT_KEYS = {
    "blade",
    "verdict",
    "severity",
    "summary",
    "citations",
    "honesty_ladder_tier",
}
_REQUIRED_CITATION_KEYS = {"file", "symbol", "line_start", "line_end"}


def test_build_dual_blade_verdicts_schema_and_citations() -> None:
    dossiers = [
        EvidenceDossier(
            file="pkg/module_a.py",
            line=10,
            end_line=15,
            snippet="10: SHADOW_MODE = True",
            signals=("shadow_default:SHADOW_MODE", "noop_stub:verify_gate"),
            structural_score=0.85,
        ),
        EvidenceDossier(
            file="pkg/module_b.py",
            line=20,
            end_line=22,
            snippet="20: MAX_ITEMS = 5",
            signals=("timid_ceiling:MAX_ITEMS=5", "small_slice_truncation:[:5]"),
            structural_score=0.75,
        ),
    ]
    suspects = [
        SemanticSuspect(
            dimension="proxy_or_simulation_substitution",
            file="pkg/module_a.py",
            line=12,
            excuse_detected="placeholder for rollout",
            why_sandbagging="substitutes static response for real check",
            rip_out_prescription="wire real verification call",
            severity="P0",
            source_tier="embedded_s2",
        ),
        SemanticSuspect(
            dimension="hidden_coupling_regression",
            file="pkg/module_b.py",
            line=21,
            excuse_detected="conservative cap",
            why_sandbagging="silently drops items past index 5",
            rip_out_prescription="remove artificial cap",
            severity="P1",
            source_tier="embedded_s2",
        ),
    ]

    verdicts = build_dual_blade_verdicts(
        dossiers=dossiers,
        suspects=suspects,
        scanned_files=2,
        full_semantic_pass=True,
        live_verified=True,
    )
    assert len(verdicts) == 2

    # Must be strictly JSON-serializable and deterministic.
    round_trip = json.loads(json.dumps(verdicts))
    assert round_trip == verdicts

    by_blade = {v["blade"]: v for v in verdicts}
    assert {
        BLADE_1_HOLLOW_COMPLIANCE,
        BLADE_2_SECOND_ORDER_CONSEQUENCES,
    } <= set(by_blade.keys())

    blade1 = by_blade[BLADE_1_HOLLOW_COMPLIANCE]
    assert _REQUIRED_VERDICT_KEYS <= set(blade1.keys())
    assert blade1["verdict"] == "fail"
    assert blade1["severity"] == "P0"
    assert blade1["honesty_ladder_tier"] == "live_verified"
    assert len(blade1["citations"]) >= 2
    for cite in blade1["citations"]:
        assert _REQUIRED_CITATION_KEYS <= set(cite.keys())
        assert cite["line_start"] >= 1
        assert cite["line_end"] >= cite["line_start"]
    assert any(c["symbol"] == "SHADOW_MODE" and c["file"] == "pkg/module_a.py" for c in blade1["citations"])

    blade2 = by_blade[BLADE_2_SECOND_ORDER_CONSEQUENCES]
    assert _REQUIRED_VERDICT_KEYS <= set(blade2.keys())
    assert blade2["verdict"] == "fail"
    assert blade2["severity"] == "P1"
    assert blade2["honesty_ladder_tier"] == "live_verified"
    assert any(c["symbol"] == "MAX_ITEMS" and c["file"] == "pkg/module_b.py" for c in blade2["citations"])


def test_honesty_ladder_never_auto_promotes_unverified() -> None:
    empty_verdicts = build_dual_blade_verdicts(
        dossiers=(),
        suspects=(),
        scanned_files=0,
        full_semantic_pass=False,
        live_verified=False,
    )
    for v in empty_verdicts:
        assert v["honesty_ladder_tier"] == "unverified"
        assert v["verdict"] == "indeterminate"
        assert v["severity"] == "none"

    offline_verdicts = build_dual_blade_verdicts(
        dossiers=(),
        suspects=(),
        scanned_files=3,
        full_semantic_pass=False,
        live_verified=False,
    )
    for v in offline_verdicts:
        assert v["honesty_ladder_tier"] == "unit_verified"
        assert v["verdict"] == "pass"

    # Even if live_verified=True, without full_semantic_pass it stays unit_verified.
    partial_verdicts = build_dual_blade_verdicts(
        dossiers=(),
        suspects=(),
        scanned_files=2,
        full_semantic_pass=False,
        live_verified=True,
    )
    for v in partial_verdicts:
        assert v["honesty_ladder_tier"] == "unit_verified"


def test_run_frontier_inquisition_offline_emits_dual_blade_receipts(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "SHADOW_MODE = True\n"
        "MAX_WORKERS = 4\n"
        "def noop_check():\n"
        "    pass\n",
        encoding="utf-8",
    )

    result = run_frontier_inquisition(
        tmp_path,
        target_paths=[sample],
        allow_live_network=False,
        offline=True,
        enable_astra=False,
    )
    payload = result.to_dict()
    verdicts = payload["dual_blade_verdicts"]
    assert len(verdicts) == 2

    by_blade = {v["blade"]: v for v in verdicts}
    b1 = by_blade[BLADE_1_HOLLOW_COMPLIANCE]
    b2 = by_blade[BLADE_2_SECOND_ORDER_CONSEQUENCES]

    assert b1["honesty_ladder_tier"] == "unit_verified"
    assert b2["honesty_ladder_tier"] == "unit_verified"
    assert b1["verdict"] == "fail"
    assert b2["verdict"] == "fail"
    assert any(c["file"] == "sample.py" and c["symbol"] == "SHADOW_MODE" for c in b1["citations"])
    assert any(c["file"] == "sample.py" and c["symbol"] == "MAX_WORKERS" for c in b2["citations"])


def test_audit_repo_frontier_disabled_includes_unverified_dual_blade(tmp_path: Path) -> None:
    (tmp_path / "ok.py").write_text("VALUE = 42\n", encoding="utf-8")
    result = audit_repo(tmp_path, target_paths=[tmp_path / "ok.py"], frontier=False)
    verdicts = result["dual_blade_verdicts"]
    assert len(verdicts) == 2
    for v in verdicts:
        assert _REQUIRED_VERDICT_KEYS <= set(v.keys())
        assert v["honesty_ladder_tier"] == "unverified"
        assert v["verdict"] == "indeterminate"
