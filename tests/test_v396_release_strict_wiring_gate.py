"""Behavioral tests for v3.9.6 clean-runner release.yml gates (Issue #2496).

Verifies:
  - ``--strict-wiring`` enforces all STRICT_FAILING_VERDICTS (L1/L2/L3 + AST
    subpackage wiring) while honestly skipping L5 EffectiveWorkGate on clean
    checkouts without ``.ops/capability_ledger.jsonl``.
  - ``--strict`` and ``--require-effective-work`` remain fail-closed and CANNOT
    be weakened by ``--strict-wiring``.
  - ``--verify-dogfood-smoke`` executes every core organ's self-registered
    ``dogfood_fn`` in an isolated temp repo without fabricating savings metrics.
  - ``.github/workflows/release.yml`` runs both ``--strict-wiring`` and
    ``--verify-dogfood-smoke`` instead of bare ``--strict``.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.organ_activation_audit import (
    main,
    run_dogfood_smoke_verification,
    run_organ_activation_audit,
)
from fractalpus.organ_probes import get_organ_probe_registry

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release.yml"


def _init_fresh_repo_no_ops(tmp_path: Path, name: str = "fresh_no_ops") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "init", "-q"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"git init failed: {proc.stderr}"
    assert not (repo / ".ops").exists()
    return repo


def _core_organ_ids() -> list[str]:
    return [
        rec["id"]
        for rec in get_organ_probe_registry()
        if callable(rec.get("dogfood_fn"))
        or not (bool(rec.get("optional_until_merged")) and not bool(rec.get("required", True)))
    ]


def _organ_by_id(report: dict[str, Any], organ_id: str) -> dict[str, Any]:
    return next(o for o in report["organs"] if o["id"] == organ_id)


def test_strict_wiring_passes_on_fresh_repo_without_ops_and_skips_l5(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fresh = _init_fresh_repo_no_ops(tmp_path, "strict_wiring_fresh")

    report = run_organ_activation_audit(
        repo_root=fresh,
        strict_wiring=True,
        include_downstream_init=False,
    )
    assert report["ok"] is True
    assert report["exit_code"] == 0
    assert report["strict"] is False
    assert report["strict_wiring"] is True
    assert report["failing_organs"] == []
    assert not (fresh / ".ops").exists()

    gate = report["effective_work_gate"]
    assert gate["enabled"] is False
    assert gate["auto_enabled_reason"] is None

    non_optional = [o for o in report["organs"] if o["verdict"] != "OPTIONAL_UNMERGED"]
    assert non_optional
    for organ in non_optional:
        l5 = organ["levels"]["l5_effective_work"]
        assert l5["status"] == "skip"
        assert "--strict-wiring" in l5["detail"]

    rc = main(["--repo", str(fresh), "--strict-wiring", "--no-init", "--json"])
    assert rc == 0
    cli_report = json.loads(capsys.readouterr().out)
    assert cli_report["ok"] is True
    assert cli_report["strict_wiring"] is True
    assert cli_report["effective_work_gate"]["enabled"] is False
    assert not (fresh / ".ops").exists()


def test_strict_wiring_enforces_shadow_and_ast_shelfware_verdicts(
    tmp_path: Path,
) -> None:
    # 1. Shadow config regression MUST fail under strict_wiring=True.
    shadow_repo = _init_fresh_repo_no_ops(tmp_path, "shadow_repo")
    shadow_cfg = {
        "adaptive_routing": {"mode": "shadow"},
        "gear_state": {"auto_transmission": True, "default": "eco"},
        "models": {"role_overrides": {}},
    }
    shadow_report = run_organ_activation_audit(
        repo_root=shadow_repo,
        strict_wiring=True,
        include_downstream_init=False,
        organ_ids=["auto_transmission"],
        shipped_config_override=shadow_cfg,
        config_override=shadow_cfg,
    )
    assert shadow_report["ok"] is False
    assert shadow_report["exit_code"] == 1
    assert _organ_by_id(shadow_report, "auto_transmission")["verdict"] == "SHADOW_ONLY"

    # 2. UNIT_ONLY_UNWIRED subpackage MUST fail under strict_wiring=True.
    unwired_repo = _init_fresh_repo_no_ops(tmp_path, "unwired_pkg_repo")
    pkg = unwired_repo / "fractalpus"
    (pkg / "orphan_mod").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "cli.py").write_text("def main() -> int:\n    return 0\n", encoding="utf-8")
    (pkg / "orphan_mod" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "orphan_mod" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")

    unwired_report = run_organ_activation_audit(
        repo_root=unwired_repo,
        strict_wiring=True,
        include_downstream_init=False,
        organ_ids=["subpackage_wiring_coverage"],
    )
    assert unwired_report["ok"] is False
    assert unwired_report["exit_code"] == 1
    assert _organ_by_id(unwired_report, "subpackage_wiring_coverage")["verdict"] == "UNIT_ONLY_UNWIRED"

    # 3. CLI_ONLY_SHELFWARE subpackage MUST fail under strict_wiring=True.
    cli_repo = _init_fresh_repo_no_ops(tmp_path, "cli_only_repo")
    cli_pkg = cli_repo / "fractalpus"
    (cli_pkg / "cli_only_mod").mkdir(parents=True)
    (cli_pkg / "__init__.py").write_text("", encoding="utf-8")
    (cli_pkg / "cli.py").write_text("def main() -> int:\n    return 0\n", encoding="utf-8")
    (cli_pkg / "cli_only_mod" / "__init__.py").write_text("", encoding="utf-8")
    (cli_pkg / "cli_only_mod" / "core.py").write_text("def run() -> int:\n    return 1\n", encoding="utf-8")
    (cli_repo / "scripts").mkdir(parents=True)
    (cli_repo / "scripts" / "tool.py").write_text(
        "from fractalpus.cli_only_mod import core\n\ndef invoke() -> int:\n    return core.run()\n",
        encoding="utf-8",
    )

    cli_report = run_organ_activation_audit(
        repo_root=cli_repo,
        strict_wiring=True,
        include_downstream_init=False,
        organ_ids=["subpackage_wiring_coverage"],
    )
    assert cli_report["ok"] is False
    assert cli_report["exit_code"] == 1
    assert _organ_by_id(cli_report, "subpackage_wiring_coverage")["verdict"] == "CLI_ONLY_SHELFWARE"


def test_strict_and_require_effective_work_cannot_be_weakened_by_strict_wiring(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fresh = _init_fresh_repo_no_ops(tmp_path, "strict_precedence")

    # Bare --strict still fails closed on a fresh repo with no .ops/.
    rc_strict = main(["--repo", str(fresh), "--strict", "--no-init", "--json"])
    assert rc_strict == 1
    strict_payload = json.loads(capsys.readouterr().out)
    assert strict_payload["ok"] is False
    assert strict_payload["effective_work_gate"]["enabled"] is True
    assert strict_payload["effective_work_gate"]["passed"] is False

    # --strict + --strict-wiring: --strict MUST win (fail closed).
    rc_both = main(["--repo", str(fresh), "--strict", "--strict-wiring", "--no-init", "--json"])
    assert rc_both == 1
    both_payload = json.loads(capsys.readouterr().out)
    assert both_payload["ok"] is False
    assert both_payload["strict"] is True
    assert both_payload["strict_wiring"] is True
    assert both_payload["effective_work_gate"]["enabled"] is True
    assert both_payload["effective_work_gate"]["auto_enabled_reason"] == "strict"
    assert both_payload["effective_work_gate"]["passed"] is False
    for organ in both_payload["organs"]:
        if organ["verdict"] != "OPTIONAL_UNMERGED":
            assert organ["levels"]["l5_effective_work"]["status"] == "fail"

    # --strict-wiring + --require-effective-work: explicit effective-work gate MUST win.
    rc_req = main(
        ["--repo", str(fresh), "--strict-wiring", "--require-effective-work", "--no-init", "--json"]
    )
    assert rc_req == 1
    req_payload = json.loads(capsys.readouterr().out)
    assert req_payload["ok"] is False
    assert req_payload["strict_wiring"] is True
    assert req_payload["effective_work_gate"]["enabled"] is True
    assert req_payload["effective_work_gate"]["auto_enabled_reason"] == "explicit_flag"
    assert req_payload["effective_work_gate"]["passed"] is False
    assert not (fresh / ".ops").exists()


@pytest.mark.parametrize(
    "flag",
    [
        "--strict",
        "--strict-live",
        "--strict-wiring",
        "--require-effective-work",
        "--verify-effective-dogfood",
    ],
)
def test_dogfood_smoke_rejects_mixed_modes(
    flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--verify-dogfood-smoke", flag])
    assert exc.value.code == 2
    assert "--verify-dogfood-smoke must run independently" in capsys.readouterr().err


def test_dogfood_smoke_runs_all_core_organs_without_fabricating_savings(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fresh = _init_fresh_repo_no_ops(tmp_path, "dogfood_smoke_fresh")
    expected_core = _core_organ_ids()
    assert len(expected_core) >= 10

    rc = main(["--verify-dogfood-smoke", "--repo", str(fresh), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "fractalpus.organ_activation_audit.verify_dogfood_smoke"
    assert payload["ok"] is True
    assert payload["exit_code"] == 0
    assert payload["dogfood_failures"] == []
    assert set(payload["core_organs"]) == set(expected_core)
    assert len(payload["core_organs"]) >= 10

    forbidden_savings_keys = {"saved_ms", "tokens_saved", "usd_saved", "measured_benefit"}
    for oid in expected_core:
        entry = payload["dogfood_results"][oid]
        assert entry["ok"] is True
        assert entry["elapsed_ms"] > 0
        assert isinstance(entry["evidence"], dict)
        assert forbidden_savings_keys.isdisjoint(entry.keys())
        assert forbidden_savings_keys.isdisjoint(entry["evidence"].keys())

    # Verify human-readable output mode works on a fast targeted organ.
    rc_human = main(["--verify-dogfood-smoke", "--repo", str(fresh), "--organ", "exorcist"])
    assert rc_human == 0
    human_out = capsys.readouterr().out
    assert "Dogfood Smoke Verification: OK" in human_out
    assert "exorcist" in human_out
    assert not (fresh / ".ops").exists()


def test_dogfood_smoke_fails_closed_on_missing_or_failing_core_organs_and_drops_savings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fresh = _init_fresh_repo_no_ops(tmp_path, "dogfood_smoke_faults")

    synthetic_registry = (
        {
            "id": "missing_fn",
            "name": "Missing",
            "required": True,
            "optional_until_merged": False,
            "audit_fn": lambda _ctx: {},
            "dogfood_fn": None,
        },
        {
            "id": "returns_false",
            "name": "False",
            "required": True,
            "optional_until_merged": False,
            "audit_fn": lambda _ctx: {},
            "dogfood_fn": lambda _s, _p, _c: {"ok": False, "error": "boom"},
        },
        {
            "id": "raises_exc",
            "name": "Raises",
            "required": True,
            "optional_until_merged": False,
            "audit_fn": lambda _ctx: {},
            "dogfood_fn": lambda _s, _p, _c: (_ for _ in ()).throw(RuntimeError("kaboom")),
        },
        {
            "id": "claims_savings",
            "name": "ClaimsSavings",
            "required": True,
            "optional_until_merged": False,
            "audit_fn": lambda _ctx: {},
            "dogfood_fn": lambda _s, _p, _c: {
                "ok": True,
                "saved_ms": 999.0,
                "tokens_saved": 5000,
                "usd_saved": 1.23,
                "measured_benefit": {"saved_ms": 999.0},
                "evidence": {"checked": True},
            },
        },
    )
    monkeypatch.setattr(
        "fractalpus.organ_activation_audit.get_organ_probe_registry",
        lambda: synthetic_registry,
    )

    result = run_dogfood_smoke_verification(
        repo_root=fresh,
        organ_ids=["missing_fn", "returns_false", "raises_exc", "claims_savings"],
    )
    assert result["ok"] is False
    assert result["exit_code"] == 1
    assert set(result["dogfood_failures"]) == {"missing_fn", "returns_false", "raises_exc"}
    savings_entry = result["dogfood_results"]["claims_savings"]
    assert savings_entry["ok"] is True
    assert {"saved_ms", "tokens_saved", "usd_saved", "measured_benefit"}.isdisjoint(savings_entry)


def test_release_workflow_runs_strict_wiring_and_dogfood_smoke_not_bare_strict() -> None:
    nightly_yml = REPO_ROOT / ".github" / "workflows" / "nightly-audits.yml"
    nightly_text = nightly_yml.read_text(encoding="utf-8")
    assert "python -B -m fractalpus.organ_activation_audit --strict-wiring --json" in nightly_text
    assert "python -B -m fractalpus.organ_activation_audit --verify-dogfood-smoke --json" in nightly_text
    assert re.search(r"organ_activation_audit\s+--strict(?![-\w])", nightly_text) is None
    assert "organ_activation_audit" not in RELEASE_YML.read_text(encoding="utf-8")


def test_five_state_effectiveness_and_execution_mode_fail_closed(tmp_path: Path) -> None:
    from fractalpus.effective_work import (
        EFFECTIVENESS_STATES,
        EXECUTION_MODES,
        evaluate_decision_effect_gates,
    )
    from fractalpus.octopus_ledger import EFFECTIVENESS_STATES as LEDGER_STATES
    from fractalpus.octopus_ledger import EXECUTION_MODES as LEDGER_MODES
    from fractalpus.octopus_ledger import (
        emit_organ_event,
        read_ledger_events,
    )
    from fractalpus.octopus_ledger.census import run_organ_census

    assert EFFECTIVENESS_STATES == ("attempted", "executed", "delivered", "consumed", "outcome_verified")
    assert EXECUTION_MODES == ("live", "dry_run", "mock")
    assert LEDGER_STATES == EFFECTIVENESS_STATES
    assert LEDGER_MODES == EXECUTION_MODES

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    pkg = tmp_path / "fractalpus"
    pkg.mkdir(parents=True)
    (pkg / "demo_organ.py").write_text("VALUE = 1\n", encoding="utf-8")
    (pkg / "dry_organ.py").write_text("VALUE = 1\n", encoding="utf-8")
    (pkg / "mock_organ.py").write_text("VALUE = 1\n", encoding="utf-8")

    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": "fractalpus.demo_organ",
        "identified_consumer": "fractalpus.downstream_consumer",
        "activation_mechanism": "hooks/session_start.py",
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": "fractalpus.demo_organ",
        "claimed_state": "EFFECTIVE",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {"changed": True, "before": "a", "after": "b", "receipt_id": "rx-1"},
    }

    # All 5 states emit cleanly with explicit execution_mode.
    for state in ("attempted", "executed", "delivered", "consumed"):
        rec = emit_organ_event(
            "fractalpus.demo_organ",
            state,
            execution_mode="live",
            provenance="live_execution",
            ops_dir=ops_dir,
        )
        assert rec is not None
        assert rec["execution_mode"] == "live"
        assert rec["effectiveness_state"] == state

    # outcome_verified with valid 4-gate live contract earns credit.
    verified = emit_organ_event(
        "fractalpus.demo_organ",
        "outcome_verified",
        execution_mode="live",
        provenance="live_execution",
        decision_contract=contract,
        decision_effect=effect,
        ops_dir=ops_dir,
    )
    assert verified is not None
    assert verified["execution_mode"] == "live"
    assert verified["effectiveness_state"] == "outcome_verified"
    assert verified["detail"]["operational_credit"] == 1.0

    # dry_run and mock modes ALWAYS fail closed (downgraded, credit=0.0, zeroed savings).
    dry = emit_organ_event(
        "fractalpus.dry_organ",
        "outcome_verified",
        execution_mode="dry_run",
        provenance="live_execution",
        tokens_saved_est=500,
        cost_usd_saved=0.5,
        decision_contract={**contract, "producer_id": "fractalpus.dry_organ"},
        decision_effect={**effect, "producer_id": "fractalpus.dry_organ"},
        ops_dir=ops_dir,
    )
    assert dry is not None
    assert dry["execution_mode"] == "dry_run"
    assert dry["event_type"] == "executed"
    assert dry["effectiveness_state"] == "executed"
    assert dry["tokens_saved_est"] == 0
    assert dry["cost_usd_saved"] == 0.0
    assert dry["detail"]["operational_credit"] == 0.0

    mock = emit_organ_event(
        "fractalpus.mock_organ",
        "effective",
        execution_mode="mock",
        provenance="synthetic_test",
        tokens_saved_est=500,
        cost_usd_saved=0.5,
        ops_dir=ops_dir,
    )
    assert mock is not None
    assert mock["execution_mode"] == "mock"
    assert mock["event_type"] == "invoked"
    assert mock["effectiveness_state"] == "executed"
    assert mock["detail"]["operational_credit"] == 0.0

    # Invalid execution_mode raises ValueError on emit and fails closed in gate evaluation.
    with pytest.raises(ValueError):
        emit_organ_event("fractalpus.demo_organ", "executed", execution_mode="invalid", ops_dir=ops_dir)  # type: ignore[arg-type]

    bad_gate = evaluate_decision_effect_gates(
        {"organ_id": "fractalpus.demo_organ", "invoked": True, "execution_mode": "dry_run"},
        contract=contract,
        effect=effect,
    )
    assert bad_gate["operational_credit"] == 0.0
    assert bad_gate["execution_mode"] == "dry_run"
    assert bad_gate["effectiveness_state"] == "executed"

    # Plumbing receipt IDs are rejected by gates even with full 4-gate metadata.
    plumbing_gate = evaluate_decision_effect_gates(
        {"organ_id": "fractalpus.demo_organ", "invoked": True},
        contract=contract,
        effect={
            **effect,
            "behavioral_delta": {
                "changed": True,
                "before": "closed",
                "after": "permit:closed",
                "receipt_id": "permit:conversation_service:closed",
            },
        },
    )
    assert plumbing_gate["operational_credit"] == 0.0
    assert "plumbing_receipt_cannot_earn_credit" in plumbing_gate["gate_failures"]

    # Conflicting top-level vs detail.execution_mode (and null top-level) MUST fail closed.
    bare_conflict = emit_organ_event(
        "fractalpus.dry_organ",
        "effective",
        execution_mode="live",
        provenance="live_execution",
        tokens_saved_est=123,
        detail={"execution_mode": "dry_run"},
        ops_dir=ops_dir,
    )
    assert bare_conflict is not None
    assert bare_conflict["execution_mode"] == "dry_run"
    assert bare_conflict["event_type"] == "invoked"
    assert bare_conflict["tokens_saved_est"] == 0
    assert bare_conflict["detail"]["operational_credit"] == 0.0

    with (ops_dir / "capability_ledger.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"organ_id": "fractalpus.mock_organ", "state": "effective", "provenance": "live_execution", "execution_mode": "live", "detail": {"execution_mode": "dry_run", "operational_credit": 1.0}}) + "\n")
        fh.write(json.dumps({"organ_id": "fractalpus.mock_organ", "state": "effective", "provenance": "live_execution", "execution_mode": None, "detail": {"execution_mode": "dry_run", "operational_credit": 1.0}}) + "\n")

    # Round-trip normalization + census honors live vs dry_run/mock.
    events = read_ledger_events(ops_dir=ops_dir)
    assert all(ev["execution_mode"] in EXECUTION_MODES for ev in events)
    assert all(ev["effectiveness_state"] in EFFECTIVENESS_STATES for ev in events)

    report = run_organ_census(tmp_path)
    by_id = {row["organ_id"]: row for row in report["organs"]}
    assert by_id["fractalpus.demo_organ"]["operational_credit"] == 1.0
    assert by_id["fractalpus.dry_organ"]["effective"] == 0
    assert by_id["fractalpus.dry_organ"]["operational_credit"] == 0.0
    assert by_id["fractalpus.mock_organ"]["effective"] == 0
    assert by_id["fractalpus.mock_organ"]["operational_credit"] == 0.0
