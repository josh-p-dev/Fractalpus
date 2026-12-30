"""Behavioral tests for native Blood MCP honesty parity and the Jev/CUL experiential oracle."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.ghost_hands_pool import (
    BACKEND_HEADLESS_BROWSER_CDP,
    CulSessionPool,
    KillSwitchTrippedError,
    validate_synthetic_capture_payload,
)
from fractalpus.eval_firewall import (
    ExperientialCheckResult,
    check_synthetic_privacy_rail,
    evaluate_experiential_tdd_theater_oracle,
    pin_evaluator_manifest,
)
from fractalpus.jev_triage_reflex import (
    build_portal_triage_signals,
    collect_experiential_ui_paths,
)
from fractalpus.portal_composer import (
    compose_portal_with_triage_and_oracle,
    select_autonomic_skill_reflexes,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _extract_blood_fn_body(source: str, fn_marker: str) -> str:
    start = source.index(fn_marker)
    next_banner = source.find("\n// ===", start)
    next_pub = source.find("\npub fn ", start + len(fn_marker))
    candidates = [idx for idx in (next_banner, next_pub) if idx != -1]
    end = min(candidates) if candidates else len(source)
    return source[start:end]


def _find_blood_fn_body(module_sources: list[tuple[str, str]], fn_marker: str) -> str:
    matches = [(name, src) for name, src in module_sources if fn_marker in src]
    assert len(matches) == 1, (
        f"Expected exactly 1 definition of {fn_marker!r} across octopus_tools*.blood, "
        f"found {len(matches)}: {[name for name, _ in matches]}"
    )
    return _extract_blood_fn_body(matches[0][1], fn_marker)


def test_blood_mcp_unexecuted_handlers_never_emit_fake_effective_credit() -> None:
    mcp_dir = REPO_ROOT / "fractalpus-native" / "mcp"
    module_paths = sorted(mcp_dir.glob("octopus_tools*.blood"))
    assert module_paths, f"Expected octopus_tools*.blood modules in {mcp_dir}"
    module_sources = [
        (path.name, path.read_text(encoding="utf-8"))
        for path in module_paths
    ]

    blood_bench_body = _find_blood_fn_body(module_sources, "pub fn tool_blood_bench(")
    assert "effective: false" in blood_bench_body
    assert "effective: true" not in blood_bench_body
    assert 'inventory_only' in blood_bench_body
    assert '\\"executed\\":false' in blood_bench_body
    assert '\\"benchmark_executed\\":false' in blood_bench_body

    astra_sniper_body = _find_blood_fn_body(module_sources, "pub fn tool_astra_sniper(")
    assert "effective: false" in astra_sniper_body
    assert "effective: true" not in astra_sniper_body
    assert '\\"executed\\":false' in astra_sniper_body
    assert '\\"sniper_executed\\":false' in astra_sniper_body
    assert '\\"external_calls_made\\":0' in astra_sniper_body

    brain_body = _find_blood_fn_body(module_sources, "pub fn tool_octopus_brain(")
    assert '\\"mutation_executed\\":false' in brain_body
    assert '\\"inspection_completed\\":' in brain_body


def test_jev_triage_signals_route_ui_and_stub_changes_to_portal_combos() -> None:
    ui_paths = collect_experiential_ui_paths(
        ["fractalpus/portal_composer.py", "web/dashboard.tsx", "docs/notes.md"]
    )
    assert ui_paths == ("fractalpus/portal_composer.py", "web/dashboard.tsx")

    report = {
        "verdict": "WARN",
        "risk_tier": "high",
        "fast_path_used": False,
        "live_verified": False,
        "jev_status": "offline",
        "changed_files": ["web/dashboard.tsx", "fractalpus/demo_mod.py"],
        "findings": [
            {
                "code": "BORAX_UNWIRED_OR_STUB",
                "severity": "BLOCK",
                "path": "fractalpus/demo_mod.py",
                "line": 12,
                "message": "stub detected",
                "remediation": "implement real logic",
            }
        ],
        "smartscript_candidates": [{"candidate_id": "cand-1"}],
    }
    signals = build_portal_triage_signals(report)
    assert signals["requires_experiential_ui_check"] is True
    assert signals["requires_tdd_theater_audit"] is True
    assert "browser_jev_visual_reflex" in signals["recommended_portal_combos"]
    assert "tournament_jev_repograph" in signals["recommended_portal_combos"]
    assert "smartscripts_sleep_flywheel" in signals["recommended_portal_combos"]
    assert signals["privacy_rail"] == "synthetic_local_only"


def test_experiential_oracle_catches_simulated_only_and_broken_witness_and_privacy_leak(
    tmp_path: Path,
) -> None:
    sim_only = evaluate_experiential_tdd_theater_oracle(
        [
            ExperientialCheckResult(
                check_id="sim_ui",
                surface="ui_runtime",
                passed=True,
                simulated=True,
            )
        ],
        require_live_execution=True,
    )
    assert sim_only.verdict == "TDD_THEATER"
    assert sim_only.tdd_theater_detected is True
    assert "all_checks_simulated_no_real_execution" in sim_only.theater_reasons

    # Uncalibrated witness that passes on a defect mutant MUST fail as TDD_THEATER.
    uncal = evaluate_experiential_tdd_theater_oracle(
        [
            ExperientialCheckResult(
                check_id="real_ui",
                surface="ui_runtime",
                passed=True,
                simulated=False,
            )
        ],
        witness_fn=lambda _impl: True,
        defect_mutant={"broken": True},
        clean_impl={"broken": False},
    )
    assert uncal.verdict == "TDD_THEATER"
    assert uncal.calibration is not None
    assert uncal.calibration.calibrated is False

    # Contradicted pass claim catches TDD_THEATER empirically.
    contradicted = evaluate_experiential_tdd_theater_oracle(
        [
            ExperientialCheckResult(
                check_id="render_check",
                surface="dom_snapshot",
                passed=False,
                simulated=False,
                reason="missing_button",
            )
        ],
        declared_all_pass=True,
    )
    assert contradicted.verdict == "TDD_THEATER"
    assert any(
        r.startswith("declared_pass_contradicted_by_runtime_check:")
        for r in contradicted.theater_reasons
    )

    # Hard Privacy Rail rejects real capture filenames and local user-home paths.
    privacy_fail = evaluate_experiential_tdd_theater_oracle(
        [
            ExperientialCheckResult(
                check_id="leak_check",
                surface="ui_runtime",
                passed=True,
                simulated=False,
                reason="captured demo.cul-capture.png",
            )
        ]
    )
    assert privacy_fail.verdict == "PRIVACY_VIOLATION"
    assert privacy_fail.privacy_rail_ok is False
    ok_rail, rail_reasons = check_synthetic_privacy_rail({"note": "synthetic frame ok"})
    assert ok_rail is True
    assert rail_reasons == ()

    # Tampered evaluator manifest fails closed as TDD_THEATER.
    eval_file = tmp_path / "evaluator.py"
    eval_file.write_text("assert True\n", encoding="utf-8")
    manifest = pin_evaluator_manifest([eval_file], allowed_root=tmp_path)
    eval_file.write_text("assert False\n", encoding="utf-8")
    tampered = evaluate_experiential_tdd_theater_oracle(
        [
            ExperientialCheckResult(
                check_id="manifest_ui",
                surface="ui_runtime",
                passed=True,
                simulated=False,
            )
        ],
        manifest=manifest,
    )
    assert tampered.verdict == "TDD_THEATER"
    assert tampered.manifest_ok is False


def test_ghost_hands_pool_routes_experiential_oracle_with_privacy_and_kill_switch(
    tmp_path: Path,
) -> None:
    pool = CulSessionPool(
        kill_switch_path=tmp_path / "ghost_hands_kill_switch",
        telemetry_path=tmp_path / "cul_telemetry.jsonl",
        allow_simulated=True,
    )
    try:
        bad_ok, _bad_reasons = validate_synthetic_capture_payload(
            {"capture": "frame.cul-capture.mp4"}
        )
        assert bad_ok is False
        with pytest.raises(ValueError, match="hard_privacy_rail_violation"):
            pool.run_experiential_tdd_theater_check(
                BACKEND_HEADLESS_BROWSER_CDP,
                "agent-privacy",
                payload={"capture": "frame.cul-capture.mp4"},
            )

        # Simulated built-in driver is honestly flagged as TDD_THEATER when live execution is required.
        sim_receipt = pool.run_experiential_tdd_theater_check(
            BACKEND_HEADLESS_BROWSER_CDP,
            "agent-sim",
            check_id="sim_builtin",
            require_live_execution=True,
        )
        assert sim_receipt.verdict == "TDD_THEATER"
        assert sim_receipt.simulated_count == 1
        assert sim_receipt.executed_count == 0

        # Real probe function with calibrated witness yields PASS.
        pass_receipt = pool.run_experiential_tdd_theater_check(
            BACKEND_HEADLESS_BROWSER_CDP,
            "agent-live",
            probe_fn=lambda lease, _p: {
                "ok": bool(lease.session_id),
                "simulated": False,
                "privacy_mode": "synthetic_local_only",
                "reason": "synthetic_dom_verified",
            },
            witness_fn=lambda impl: bool(impl.get("healthy")),
            defect_mutant={"healthy": False},
            clean_impl={"healthy": True},
            require_live_execution=True,
        )
        assert pass_receipt.verdict == "PASS"
        assert pass_receipt.executed_count == 1
        assert pass_receipt.privacy_rail_ok is True

        # Kill switch blocks further experiential checks fail-closed.
        pool.trigger_kill_switch("operator_stop")
        with pytest.raises(KillSwitchTrippedError):
            pool.run_experiential_tdd_theater_check(
                BACKEND_HEADLESS_BROWSER_CDP,
                "agent-after-kill",
            )
    finally:
        pool.close()


def test_portal_composer_integrates_jev_triage_and_experiential_oracle_end_to_end(
    tmp_path: Path,
) -> None:
    (tmp_path / ".ops").mkdir()
    triage_report = {
        "verdict": "WARN",
        "risk_tier": "high",
        "fast_path_used": False,
        "live_verified": False,
        "jev_status": "offline",
        "changed_files": ["web/portal_view.tsx"],
        "findings": [
            {
                "code": "TEST_COVERAGE_GAP",
                "severity": "WARN",
                "path": "web/portal_view.tsx",
                "line": 1,
                "message": "missing UI test",
                "remediation": "add runtime check",
            }
        ],
        "smartscript_candidates": [],
    }

    reflex = select_autonomic_skill_reflexes(
        tmp_path,
        "update portal dashboard UI",
        triage_report=triage_report,
        experiential_check_fn=lambda _sig: {"verdict": "TDD_THEATER"},
    )
    assert reflex.evaluator_used == "jev_triage_reflex"
    skill_ids = {s.skill_id for s in reflex.active_skills}
    assert "anti-tdd-theater-blocker" in skill_ids
    assert any(c.source == "jev_triage_reflex" for c in reflex.portal_combos)

    pool = CulSessionPool(
        kill_switch_path=tmp_path / "kill",
        telemetry_path=tmp_path / "telemetry.jsonl",
        allow_simulated=False,
    )
    try:
        result = compose_portal_with_triage_and_oracle(
            tmp_path,
            "verify portal dashboard UI",
            triage_report=triage_report,
            pool=pool,
            probe_fn=lambda _lease, _p: {
                "ok": True,
                "simulated": False,
                "privacy_mode": "synthetic_local_only",
                "reason": "synthetic_ui_pass",
            },
            witness_fn=lambda impl: bool(impl.get("rendered")),
            defect_mutant={"rendered": False},
            clean_impl={"rendered": True},
        )
        assert result["gate_passed"] is True
        assert result["oracle_receipt"]["verdict"] == "PASS"
        assert result["triage_signals"]["requires_experiential_ui_check"] is True
    finally:
        pool.close()


def test_experiential_oracle_rejects_pass1_edge_cases(tmp_path: Path) -> None:
    from fractalpus.ghost_hands_pool import BACKEND_BLOOD_BROWSER_MCP

    (tmp_path / ".ops").mkdir()

    # P1-2: compound token `ghost_hands_pool` matches UI/runtime surface paths.
    assert collect_experiential_ui_paths(["fractalpus/ghost_hands_pool.py"]) == ("fractalpus/ghost_hands_pool.py",)

    # P1-5 & P1-6: malformed bool strings, missing simulated flag, and raw bytes fail closed.
    bad_bool = evaluate_experiential_tdd_theater_oracle(
        [{"check_id": "str_bool", "surface": "ui_runtime", "passed": "false"}]
    )
    assert bad_bool.verdict == "TDD_THEATER"
    assert bad_bool.executed_count == 0
    bytes_ok, bytes_reasons = check_synthetic_privacy_rail({"frame": b"raw-bytes"})
    assert bytes_ok is False
    assert any("unsupported_payload_type" in r for r in bytes_reasons)

    # P1-7: rejected capture filename never survives serialized privacy-violation receipt.
    priv_receipt = evaluate_experiential_tdd_theater_oracle(
        [
            ExperientialCheckResult(
                check_id="secret.cul-capture.png",
                surface="ui_runtime",
                passed=True,
                simulated=False,
                reason="leaked secret.cul-capture.png",
            )
        ]
    )
    assert priv_receipt.verdict == "PRIVACY_VIOLATION"
    assert "secret.cul-capture.png" not in str(priv_receipt.to_dict())

    # P1-1 & P1-2: force_experiential runs on doc-only changes and fails closed on errors/privacy.
    doc_report = {
        "verdict": "ALLOW",
        "risk_tier": "low",
        "changed_files": ["docs/guide.md"],
        "findings": [],
        "smartscript_candidates": [],
    }
    priv_gate = compose_portal_with_triage_and_oracle(
        tmp_path,
        "docs only",
        triage_report=doc_report,
        force_experiential=True,
        probe_payload={"capture": "bad.cul-capture.png"},
    )
    assert priv_gate["gate_passed"] is False
    assert priv_gate["oracle_receipt"]["verdict"] == "PRIVACY_VIOLATION"

    # P1-3 & P1-4: abstained blood_browser_mcp (no URL) and mid-probe kill switch never earn PASS.
    pool = CulSessionPool(
        kill_switch_path=tmp_path / "ks",
        telemetry_path=tmp_path / "tel.jsonl",
        allow_simulated=False,
    )
    try:
        abstained = pool.run_experiential_tdd_theater_check(
            BACKEND_BLOOD_BROWSER_MCP,
            "agent-abstain",
            payload={},
            require_live_execution=True,
        )
        assert abstained.verdict == "TDD_THEATER"
        assert abstained.passed_count == 0

        def _trip_during_probe(_lease: object, _payload: dict[str, object]) -> dict[str, object]:
            pool.trigger_kill_switch("mid_probe_stop")
            return {"ok": True, "simulated": False, "reason": "late_ok"}

        revoked = pool.run_experiential_tdd_theater_check(
            BACKEND_HEADLESS_BROWSER_CDP,
            "agent-revoked",
            probe_fn=_trip_during_probe,
            require_live_execution=True,
        )
        assert revoked.verdict == "TDD_THEATER"
        assert revoked.passed_count == 0
    finally:
        pool.close()

    # P1-8: semantic evaluator cannot erase mandatory anti-tdd-theater-blocker.
    ui_report = {
        "verdict": "WARN",
        "risk_tier": "high",
        "changed_files": ["web/app.tsx"],
        "findings": [],
        "smartscript_candidates": [],
    }
    reflex = select_autonomic_skill_reflexes(
        tmp_path,
        "ui update",
        triage_report=ui_report,
        experiential_check_fn=lambda _sig: {"verdict": "TDD_THEATER"},
        evaluator=lambda _p: {
            "skills": [
                {
                    "skill_id": "unrelated-skill",
                    "micro_instruction": "do something else",
                    "priority": 99,
                }
            ]
        },
        max_skills=1,
    )
    assert [s.skill_id for s in reflex.active_skills] == ["anti-tdd-theater-blocker"]
