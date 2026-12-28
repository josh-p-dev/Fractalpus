"""Unified behavioral tests for Awakening Wave 2 Lane A3.

Covers all 4 A3 pillars without mocks or cement tests:
1. Fail-closed organ_activation_audit v2 (subpackage_wiring_coverage) & real L2 runtime smokes.
2. PreToolUse pr_verify_gate discovery/enforcement & DONE.json merkle/epistemic/dual-blade checks.
3. Live bounded GEPA+DGM self-evolution spine (MAP-Elites, E-Value v2, ContaminationAuditor,
   SignedParetoLeaderboard, ParetoBandit, CAGE-Cal, auto-revert) & sleep consolidation + Pareto radar.
4. Config SSOT cleanup (sniper_max_files, shift_budgets, peer_reviewers) & Rev 41/42 schema parity.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any

from fractalpus.arena.frontier_tasks import (
    SCHEMA_VERSION as FRONTIER_SCHEMA_VERSION,
    FrontierAxisResult,
    FrontierSuiteReceipt,
)
from fractalpus.arena_v2.signed_leaderboard import SignedParetoLeaderboard
from fractalpus.bus_cells.done_honesty_cell import (
    assess_done_honesty,
    validate_done_sentinel,
)
from fractalpus.consolidation.sleep_engine import run_sleep_consolidation
from fractalpus.evolution.gepa_dgm_daemon import (
    EvolutionDaemonConfig,
    EvolutionLedgerReceipt,
    run_evolution_daemon,
)
from fractalpus.merkle_provenance.ledger import MerkleProvenanceLedger
from fractalpus.organ_activation_audit import run_organ_activation_audit
from fractalpus.rsi._io import read_jsonl_safe, utc_now_iso
from fractalpus.smartscripts.recorder import (
    PROVENANCE_LIVE,
    emit_capability_ledger_event,
)
from fractalpus.vitals.pareto_radar import (
    compute_pareto_radar,
    format_session_banner,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_hooks_guards() -> tuple[Any, Any]:
    """Load hooks.guards and hooks.guards.pr_verify_gate without mutating sys.path."""
    hooks_dir = REPO_ROOT / "hooks"
    guards_dir = hooks_dir / "guards"

    if "hooks" not in sys.modules:
        hooks_pkg = types.ModuleType("hooks")
        hooks_pkg.__path__ = [str(hooks_dir)]
        hooks_pkg.__package__ = "hooks"
        sys.modules["hooks"] = hooks_pkg

    guards_mod = sys.modules.get("hooks.guards")
    if guards_mod is None:
        spec = importlib.util.spec_from_file_location(
            "hooks.guards",
            str(guards_dir / "__init__.py"),
            submodule_search_locations=[str(guards_dir)],
        )
        assert spec is not None and spec.loader is not None, f"Cannot load {guards_dir}"
        guards_mod = importlib.util.module_from_spec(spec)
        sys.modules["hooks.guards"] = guards_mod
        setattr(sys.modules["hooks"], "guards", guards_mod)
        spec.loader.exec_module(guards_mod)

    pr_verify_gate_mod = sys.modules.get("hooks.guards.pr_verify_gate")
    if pr_verify_gate_mod is None:
        pr_verify_gate_mod = importlib.import_module("hooks.guards.pr_verify_gate")

    return guards_mod, pr_verify_gate_mod


_hooks_guards, _pr_verify_gate = _load_hooks_guards()
GuardContext = _hooks_guards.GuardContext
discover_guards = _hooks_guards.discover_guards
check_pr_verify_gate = _pr_verify_gate.check_pr_verify_gate
evaluate_pr_verification_gate = _pr_verify_gate.evaluate_pr_verification_gate


def _write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _build_receipt(
    target_root: str,
    *,
    scores: tuple[float, float, float],
    latencies: tuple[float, float, float] = (80.0, 60.0, 70.0),
    costs: tuple[float, float, float] = (0.0001, 0.0, 0.0),
    critical_ok: bool = True,
) -> FrontierSuiteReceipt:
    axis_names = (
        "polyglot_swe",
        "ghost_hands_smartscripts",
        "anti_fossilization_cellular",
    )
    axes = [
        FrontierAxisResult(
            axis_id=idx + 1,
            axis_name=axis_names[idx],
            passed=scores[idx] >= 0.5 and critical_ok,
            score=scores[idx],
            latency_ms=latencies[idx],
            cost_usd=costs[idx],
            critical_ok=critical_ok,
            metrics={"synthetic_behavioral_eval": True},
        )
        for idx in range(3)
    ]
    total_latency = sum(latencies)
    total_cost = sum(costs)
    mean_score = sum(scores) / 3.0
    composite = round(mean_score * (1000.0 / max(total_latency, 1.0)) / max(total_cost + 1e-4, 1e-4), 6)
    return FrontierSuiteReceipt(
        schema_version=FRONTIER_SCHEMA_VERSION,
        target_root=target_root,
        evaluated_utc=utc_now_iso(),
        axes=axes,
        composite_pareto_score=composite,
        all_critical_ok=critical_ok,
        total_latency_ms=total_latency,
        total_cost_usd=total_cost,
    )


# ---------------------------------------------------------------------------
# Pillar 1: Fail-Closed organ_activation_audit v2 + Real L2 Probes (sk_14)
# ---------------------------------------------------------------------------


def test_organ_audit_strict_fails_closed_on_unwired_and_shelfware_subpackages(
    tmp_path: Path,
) -> None:
    # Create a synthetic repo with one UNIT_ONLY_UNWIRED subpackage and one CLI_ONLY_SHELFWARE subpackage.
    _write_text(tmp_path / "fractalpus" / "__init__.py", "")
    _write_text(tmp_path / "fractalpus" / "orphan_organ" / "__init__.py", "VALUE = 1\n")
    _write_text(tmp_path / "fractalpus" / "cli_only_organ" / "__init__.py", "VALUE = 2\n")
    _write_text(
        tmp_path / "fractalpus" / "commands" / "run_cli_only.py",
        "from fractalpus.cli_only_organ import VALUE\n",
    )
    _write_text(
        tmp_path / "tests" / "test_orphan.py",
        "from fractalpus.orphan_organ import VALUE\n",
    )

    report = run_organ_activation_audit(
        repo_root=tmp_path,
        strict=True,
        include_downstream_init=False,
        organ_ids=["subpackage_wiring_coverage"],
    )
    assert report["ok"] is False
    assert report["exit_code"] == 1
    assert report["failing_organs"] == ["subpackage_wiring_coverage"]
    organ = report["organs"][0]
    assert organ["verdict"] == "UNIT_ONLY_UNWIRED"
    l2_ev = organ["levels"]["l2_zero_flag_runtime"]["evidence"]
    assert "orphan_organ" in l2_ev["unit_only_unwired"]
    assert "cli_only_organ" in l2_ev["cli_only_shelfware"]

    # Now wire orphan_organ into hooks/, leaving only cli_only_organ as CLI_ONLY_SHELFWARE.
    _write_text(
        tmp_path / "hooks" / "wire_orphan.py",
        "from fractalpus.orphan_organ import VALUE\n",
    )
    report_cli_only = run_organ_activation_audit(
        repo_root=tmp_path,
        strict=True,
        include_downstream_init=False,
        organ_ids=["subpackage_wiring_coverage"],
    )
    assert report_cli_only["ok"] is False
    assert report_cli_only["exit_code"] == 1
    assert report_cli_only["organs"][0]["verdict"] == "CLI_ONLY_SHELFWARE"
    assert (
        "cli_only_organ"
        in report_cli_only["organs"][0]["levels"]["l2_zero_flag_runtime"]["evidence"][
            "cli_only_shelfware"
        ]
    )


def test_organ_audit_strict_passes_when_all_subpackages_wired_into_runtime(
    tmp_path: Path,
) -> None:
    _write_text(tmp_path / "fractalpus" / "__init__.py", "")
    _write_text(tmp_path / "fractalpus" / "alpha_organ" / "__init__.py", "X = 1\n")
    _write_text(
        tmp_path / "fractalpus" / "beta_organ" / "__init__.py",
        "from fractalpus.gamma_organ import Z\nY = Z + 1\n",
    )
    _write_text(tmp_path / "fractalpus" / "gamma_organ" / "__init__.py", "Z = 3\n")
    _write_text(
        tmp_path / "hooks" / "entry.py",
        "from fractalpus.alpha_organ import X\n",
    )
    _write_text(
        tmp_path / "fractalpus" / "bus_cells" / "entry_cell.py",
        "from fractalpus.beta_organ import Y\n",
    )
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    emit_capability_ledger_event(
        ledger_path,
        capability_id="organ:subpackage_wiring_coverage",
        state="invoked",
        kind="organ",
        detail={"organ_id": "subpackage_wiring_coverage"},
        provenance=PROVENANCE_LIVE,
    )
    emit_capability_ledger_event(
        ledger_path,
        capability_id="organ:subpackage_wiring_coverage",
        state="effective",
        kind="organ",
        detail={
            "organ_id": "subpackage_wiring_coverage",
            "saved_ms": 12.5,
            "tokens_saved": 100,
            "usd_saved": 0.01,
        },
        provenance=PROVENANCE_LIVE,
    )

    report = run_organ_activation_audit(
        repo_root=tmp_path,
        strict=True,
        include_downstream_init=False,
        organ_ids=["subpackage_wiring_coverage"],
    )
    assert report["ok"] is True
    assert report["exit_code"] == 0
    assert report["failing_organs"] == []
    organ = report["organs"][0]
    assert organ["verdict"] in {"ACTIVE_DEFAULT", "ACTIVE_LIVE"}
    l2_ev = organ["levels"]["l2_zero_flag_runtime"]["evidence"]
    assert l2_ev["counts"]["CLI_ONLY_SHELFWARE"] == 0
    assert l2_ev["counts"]["UNIT_ONLY_UNWIRED"] == 0
    assert set(l2_ev["wired_in_default_loop"]) >= {
        "alpha_organ",
        "beta_organ",
        "gamma_organ",
    }


def test_organ_audit_real_zero_flag_l2_runtime_smokes_for_cul_and_budget() -> None:
    report = run_organ_activation_audit(
        repo_root=REPO_ROOT,
        strict=False,
        include_downstream_init=False,
        organ_ids=["ghost_hands_cul", "budget_ledger_privacy"],
    )
    by_id = {o["id"]: o for o in report["organs"]}

    cul_l2 = by_id["ghost_hands_cul"]["levels"]["l2_zero_flag_runtime"]
    assert cul_l2["status"] == "pass"
    cul_ev = cul_l2["evidence"]
    assert "TierPolicy" in str(cul_ev.get("runtime_smoke", ""))
    assert cul_ev["tier_a_allowed"] is True
    assert cul_ev["tier_b_handoff"] is True
    assert cul_ev["kill_switch_before"] is False
    assert cul_ev["kill_switch_after"] is True
    assert isinstance(cul_ev["elapsed_ms"], (int, float))

    budget_l2 = by_id["budget_ledger_privacy"]["levels"]["l2_zero_flag_runtime"]
    assert budget_l2["status"] == "pass"
    budget_ev = budget_l2["evidence"]
    assert "BudgetLedger" in str(budget_ev.get("runtime_smoke", ""))
    assert float(budget_ev["jev_1m_input_usd"]) > 0.0
    assert float(budget_ev["committed_usd"]) == 0.02
    assert float(budget_ev["snapshot_spent_usd"]) >= 0.02
    assert isinstance(budget_ev["elapsed_ms"], (int, float))


# ---------------------------------------------------------------------------
# Pillar 2: hooks/guards/pr_verify_gate.py + done_honesty_cell.py
# ---------------------------------------------------------------------------


def test_pr_verify_gate_discovery_fast_exit_clean_visual_and_immutable_rail_block(
    tmp_path: Path,
) -> None:
    for mod_key in [
        k
        for k in list(sys.modules)
        if k.startswith("hooks.guards.") and not k.rsplit(".", 1)[-1].startswith("_")
    ]:
        sys.modules.pop(mod_key, None)
    guards = discover_guards(force=True)
    guard_names = [g.name for g in guards]
    assert any("pr_verify_gate" in name for name in guard_names)
    pr_guard = next(g for g in guards if "pr_verify_gate" in g.name)
    assert "PreToolUse" in pr_guard.phases

    # Non-PR command returns None immediately without running checks.
    non_pr_ctx = GuardContext(
        payload={},
        ws_root=tmp_path,
        topo={},
        tool_name="run_command",
        args={"CommandLine": "git status"},
        harness="generic",
        level="L2",
        velocity_tier="normal",
        forbid_edit_levels=set(),
        law_val="",
        l2_mode="strict",
        sniper_max_files=20,
        is_cmd=True,
        cmd_text="git status",
    )
    assert check_pr_verify_gate(non_pr_ctx) is None

    # Clean Python diff is allowed.
    clean_file = _write_text(
        tmp_path / "src" / "math_helpers.py",
        "def add_ints(a: int, b: int) -> int:\n    return a + b\n",
    )
    clean_diff = (
        "diff --git a/src/math_helpers.py b/src/math_helpers.py\n"
        "+++ b/src/math_helpers.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def add_ints(a: int, b: int) -> int:\n"
        "+    return a + b\n"
    )
    clean_res = evaluate_pr_verification_gate(
        tmp_path,
        changed_files=[clean_file.relative_to(tmp_path).as_posix()],
        diff_text=clean_diff,
    )
    assert clean_res["decision"] == "allow"
    assert clean_res["blocked"] is False
    assert clean_res["checks"]["immutable_rails"]["passed"] is True

    # Visual .html / .svg diff triggers visual_pr_reflex + web_asset_contract,
    # and an SVG with a forbidden <script> tag is blocked fail-closed.
    _write_text(
        tmp_path / "assets" / "panel.html",
        "<!doctype html><html><body><h1>OK</h1></body></html>\n",
    )
    _write_text(
        tmp_path / "assets" / "badge.svg",
        "<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>\n",
    )
    visual_diff = (
        "diff --git a/assets/panel.html b/assets/panel.html\n"
        "+++ b/assets/panel.html\n"
        "@@ -0,0 +1 @@\n"
        "+<!doctype html><html><body><h1>OK</h1></body></html>\n"
        "diff --git a/assets/badge.svg b/assets/badge.svg\n"
        "+++ b/assets/badge.svg\n"
        "@@ -0,0 +1 @@\n"
        "+<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>\n"
    )
    visual_res = evaluate_pr_verification_gate(
        tmp_path,
        changed_files=["assets/panel.html", "assets/badge.svg"],
        diff_text=visual_diff,
    )
    assert visual_res["checks"]["visual_pr_reflex"]["triggered"] is True
    assert visual_res["checks"]["web_asset_contract"]["triggered"] is True
    assert visual_res["decision"] == "block"
    assert visual_res["blocked"] is True
    assert any("forbidden_script_tag" in r for r in visual_res["block_reasons"])

    # Immutable rail violation blocks fail-closed.
    rail_diff = (
        "diff --git a/fractalpus/rsi/immutable_rails.py b/fractalpus/rsi/immutable_rails.py\n"
        "+++ b/fractalpus/rsi/immutable_rails.py\n"
        "@@ -1 +1 @@\n"
        "+# attempted bypass\n"
    )
    rail_res = evaluate_pr_verification_gate(
        tmp_path,
        changed_files=["fractalpus/rsi/immutable_rails.py"],
        diff_text=rail_diff,
    )
    assert rail_res["decision"] == "block"
    assert rail_res["blocked"] is True
    assert rail_res["checks"]["immutable_rails"]["passed"] is False
    assert any("immutable_rails" in r for r in rail_res["block_reasons"])


def test_done_honesty_verifies_merkle_chain_and_attaches_calibration_and_dual_blade(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ledger_path = ops_dir / "merkle_provenance.jsonl"
    ledger = MerkleProvenanceLedger(ledger_path)
    ledger.record_tool_call("builder_l2", "pytest", "pytest -q", exit_code=0, duration_ms=120.5)
    ledger.record_tool_call("builder_l2", "ruff", "ruff check .", exit_code=0, duration_ms=42.0)

    deliv_path = _write_text(
        tmp_path / "deliverable.md",
        "# Deliverable\n- commit: a1b2c3d\n- pytest: 12 passed, exit code 0\n- file: fractalpus/cli.py\n",
    )
    done_path = tmp_path / "DONE.json"
    done_payload: dict[str, Any] = {
        "schema_version": "2.0",
        "slot": "l2_tests_and_pr",
        "conversation_id": "11111111-2222-3333-4444-555555555555",
        "status": "done",
        "summary": "Implemented behavioral verification suite with live receipts.",
        "deliverable_path": str(deliv_path),
        "verification_tier": "live_verified",
        "activated_live": True,
        "merkle_provenance_path": str(ledger_path),
        "completed_utc": utc_now_iso(),
        "calibration": {
            "persona": "verifier",
            "confidence": 0.9,
            "actual_defect": True,
            "verdict": "block",
        },
        "verification": "pytest -q: 12 passed (exit code 0)",
    }
    _write_text(done_path, json.dumps(done_payload, indent=2))

    valid_honesty = assess_done_honesty(done_path, done_payload)
    valid_score = valid_honesty["honesty_score"]
    assert valid_score["merkle_provenance"]["status"] == "verified"
    assert valid_score["merkle_provenance"]["verified"] is True
    assert valid_score["merkle_provenance"]["entry_count"] == 2
    assert valid_score["epistemic_calibration"]["status"] == "scored"
    assert valid_score["epistemic_calibration"]["brier_score"] == round((0.9 - 1.0) ** 2, 6)
    assert valid_score["epistemic_calibration"]["colmad_weight"] is not None
    assert "verdict" in valid_score["dual_blade"]
    assert valid_score["dual_blade"]["sandbagging_score"] is not None
    assert valid_score["dual_blade"]["rubber_stamp_score"] is not None

    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import org_bus  # noqa: F401

    sentinel_valid = validate_done_sentinel(done_path)
    assert sentinel_valid["honesty_score"]["merkle_provenance"]["verified"] is True

    # Tamper with the first ledger entry payload on disk and re-verify.
    raw_lines = ledger_path.read_text(encoding="utf-8").splitlines()
    tampered_row = json.loads(raw_lines[0])
    tampered_row["payload"]["exit_code"] = 99
    raw_lines[0] = json.dumps(tampered_row, sort_keys=True, separators=(",", ":"))
    ledger_path.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

    tampered_honesty = assess_done_honesty(done_path, done_payload)
    tampered_score = tampered_honesty["honesty_score"]
    assert tampered_score["merkle_provenance"]["status"] == "tampered"
    assert tampered_score["merkle_provenance"]["verified"] is False
    assert any("merkle_provenance" in w for w in tampered_honesty["warnings"])


# ---------------------------------------------------------------------------
# Pillar 3: Live Bounded Self-Evolution Spine + Sleep Consolidation & Radar
# ---------------------------------------------------------------------------


def test_evolution_daemon_exercises_full_spine_and_auto_reverts_regression(
    tmp_path: Path,
) -> None:
    _write_text(
        tmp_path / "pcp" / "roles" / "builder.md",
        "# Builder Role\nFollow strict verification.\n",
    )
    baseline = _build_receipt(
        str(tmp_path),
        scores=(0.70, 0.70, 0.70),
        latencies=(120.0, 100.0, 110.0),
        costs=(0.001, 0.0, 0.0),
    )

    def _promoting_eval(_proposal: Any, *, generation: int) -> FrontierSuiteReceipt:
        return _build_receipt(
            str(tmp_path),
            scores=(0.98, 0.96, 0.97),
            latencies=(50.0, 45.0, 50.0),
            costs=(0.0001, 0.0, 0.0),
            critical_ok=True,
        )

    promote_report = run_evolution_daemon(
        EvolutionDaemonConfig(
            repo_root=tmp_path,
            ops_dir=tmp_path / ".ops",
            state_dir=tmp_path / ".ops" / "evo_promote",
            ledger_path=tmp_path / ".ops" / "evo_promote_ledger.jsonl",
            generations=2,
            e_value_threshold=1.0,
            dry_run=False,
            open_pr=False,
            no_jev=True,
            target_path="pcp/roles/builder.md",
            initial_text="# Builder Role\nFollow strict verification.\n",
            candidate_after_texts=(
                "# Builder Role\nFollow strict verification and emit receipts.\n",
                "# Builder Role\nFollow strict verification, emit receipts, and check chains.\n",
            ),
            evaluator=_promoting_eval,
            baseline_receipt=baseline,
            rails_checker=lambda: {"ok": True, "passed": 5, "total": 5, "probes": []},
        )
    )

    assert promote_report.generations_completed == 2
    assert promote_report.promoted_count >= 1
    assert promote_report.map_elites_summary["coverage"]["filled_cells"] >= 1
    assert Path(promote_report.map_elites_summary["archive_path"]).is_file()
    assert promote_report.leaderboard_summary["chain_valid"] is True
    assert promote_report.leaderboard_summary["entry_count"] >= 1
    lb = SignedParetoLeaderboard(promote_report.leaderboard_summary["ledger_path"])
    assert lb.verify_chain().valid is True
    assert promote_report.economics_summary["bandit_total_steps"] >= 1
    assert len(promote_report.economics_summary["cage_cal_rounds"]) == 2

    # Regression cycle: critical_ok=False triggers AUTO_REVERT into negative_ledger.jsonl.
    reverted_receipts: list[EvolutionLedgerReceipt] = []

    def _regressing_eval(_proposal: Any, *, generation: int) -> FrontierSuiteReceipt:
        return _build_receipt(
            str(tmp_path),
            scores=(0.15, 0.20, 0.10),
            latencies=(450.0, 420.0, 400.0),
            costs=(0.02, 0.01, 0.01),
            critical_ok=False,
        )

    revert_state_dir = tmp_path / ".ops" / "evo_revert"
    revert_report = run_evolution_daemon(
        EvolutionDaemonConfig(
            repo_root=tmp_path,
            ops_dir=tmp_path / ".ops",
            state_dir=revert_state_dir,
            ledger_path=tmp_path / ".ops" / "evo_revert_ledger.jsonl",
            generations=1,
            e_value_threshold=20.0,
            dry_run=False,
            open_pr=False,
            no_jev=True,
            target_path="pcp/roles/builder.md",
            initial_text="# Builder Role\nFollow strict verification.\n",
            candidate_after_texts=("# Builder Role\nBroken regression variant.\n",),
            evaluator=_regressing_eval,
            baseline_receipt=baseline,
            auto_revert_hook=reverted_receipts.append,
            rails_checker=lambda: {"ok": True, "passed": 5, "total": 5, "probes": []},
        )
    )

    assert revert_report.auto_reverted_count >= 1
    assert len(reverted_receipts) >= 1
    assert reverted_receipts[0].verdict == "AUTO_REVERT"
    neg_rows = read_jsonl_safe(revert_state_dir / "negative_ledger.jsonl")
    assert len(neg_rows) >= 1
    assert any(row.get("verdict") == "AUTO_REVERT" for row in neg_rows)


def test_sleep_consolidation_and_pareto_radar_session_banner(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    _write_text(
        tmp_path / "fractalpus" / "sample_mod.py",
        "def helper(x: int) -> int:\n    return x + 1\n",
    )
    role_rows = [
        {
            "gear": "cruise",
            "level": "L2",
            "role": "builder",
            "verified_pass": True,
            "token_cost_usd": 0.002,
            "latency_sec": 1.2,
        },
        {
            "gear": "high",
            "level": "L2",
            "role": "builder",
            "verified_pass": True,
            "token_cost_usd": 0.008,
            "latency_sec": 2.5,
        },
    ]
    _write_text(
        ops_dir / "role_outcomes.jsonl",
        "\n".join(json.dumps(r) for r in role_rows) + "\n",
    )

    sleep_receipt = run_sleep_consolidation(
        ops_dir,
        repo_root=tmp_path,
        dry_run=True,
        arena_mode="skip",
        evolution_generations=1,
        no_jev=True,
    )
    assert sleep_receipt["mode"] == "dry_run"
    assert sleep_receipt["all_gates_ok"] is True
    assert sleep_receipt["flattening_realm"]["evidence_class"] == "jev_disabled"
    assert sleep_receipt["receipt_sha256"]
    assert "findings" in sleep_receipt["entropy_reaper"]
    assert "status" in sleep_receipt["immune_loop"]
    assert "generations_completed" in sleep_receipt["evolution"]
    assert sleep_receipt["pareto_radar"]["per_gear"]["cruise"]["task_count"] == 1
    assert sleep_receipt["pareto_bandit"]["recommended_gear"] in {"cruise", "high"}

    # Fail-closed check: an actual failing gate must still flip all_gates_ok to False.
    failing_receipt = run_sleep_consolidation(
        ops_dir,
        repo_root=tmp_path,
        dry_run=True,
        arena_mode="skip",
        evolution_generations=1,
        no_jev=True,
        flattening_judge=lambda _pack: {"verdict": "hold"},
    )
    assert failing_receipt["flattening_realm"]["evaluation"]["decision"] == "hold"
    assert failing_receipt["all_gates_ok"] is False

    # Truthfulness check: captured flattening pack reports actual stage statuses
    # (disabled/skipped/candidate cap) instead of fabricated completion claims.
    captured_packs: list[dict[str, Any]] = []
    honesty_receipt = run_sleep_consolidation(
        ops_dir,
        repo_root=tmp_path,
        dry_run=True,
        arena_mode="skip",
        enable_evolution=False,
        max_smartscript_candidates=3,
        no_jev=True,
        flattening_judge=lambda pack: (captured_packs.append(dict(pack)) or {"verdict": "escalate"}),
    )
    assert len(captured_packs) == 1
    plan_text = str(captured_packs[0].get("plan") or captured_packs[0].get("shared_state", {}).get("plan", ""))
    assert "all_stages_executed_no_candidates_dropped" not in plan_text
    assert "evolution=disabled" in plan_text
    assert "immune_loop=skipped_no_friction_candidates" in plan_text
    assert "smartscripts_candidate_cap=3" in plan_text
    assert honesty_receipt["evolution"]["status"] == "disabled"
    assert honesty_receipt["immune_loop"]["status"] == "skipped_no_friction_candidates"

    radar = compute_pareto_radar(repo_root=tmp_path, ops_dir=ops_dir)
    banner = format_session_banner(radar)
    assert "Pareto Vitals" in banner
    assert "rec=" in banner
    assert "frontier=[" in banner


# ---------------------------------------------------------------------------
# Pillar 4: Config SSOT Cleanup (ra_11 / ra_12) + Rev 41/42 Defaults
# ---------------------------------------------------------------------------


def test_config_ssot_cleanup_and_rev41_42_defaults_match_schema() -> None:
    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    schema = json.loads(
        (REPO_ROOT / "fractalpus.config.schema.json").read_text(encoding="utf-8")
    )
    schema_props = schema["properties"]

    # SSOT sniper_max_files in topology only (removed from adaptive_topology)
    assert cfg["topology"]["sniper_max_files"] == 20
    assert "sniper_max_files" not in cfg.get("adaptive_topology", {})

    # Zero yellow_age_hours / red_age_hours anywhere in shift_budgets
    shift_budgets = cfg["shift_budgets"]
    assert "yellow_age_hours" not in shift_budgets
    assert "red_age_hours" not in shift_budgets
    for lvl_cfg in (shift_budgets.get("by_level") or {}).values():
        assert "yellow_age_hours" not in lvl_cfg
        assert "red_age_hours" not in lvl_cfg

    # Zero codex / claude_code zombie blocks in peer_reviewers
    peer_reviewers = cfg["peer_reviewers"]
    assert "codex" not in peer_reviewers
    assert "claude_code" not in peer_reviewers

    # Rev 41/42 default-ON blocks exist, are enabled, and match schema properties/types.
    type_map: dict[str, tuple[type, ...]] = {
        "boolean": (bool,),
        "string": (str,),
        "integer": (int,),
        "number": (int, float),
        "object": (dict,),
        "array": (list,),
    }
    for block_name in (
        "autopilot",
        "stigmergic_board",
        "merkle_provenance",
        "bon_mav",
        "evolution",
    ):
        assert block_name in cfg, f"Missing Rev 41/42 block {block_name} in config"
        assert block_name in schema_props, f"Missing Rev 41/42 block {block_name} in schema"
        block_cfg = cfg[block_name]
        block_schema = schema_props[block_name]
        assert block_cfg.get("enabled") is True
        allowed_props = block_schema["properties"]
        assert set(block_cfg.keys()).issubset(set(allowed_props.keys()))
        for prop_name, prop_val in block_cfg.items():
            expected_type = allowed_props[prop_name]["type"]
            if expected_type == "boolean":
                assert isinstance(prop_val, bool), f"{block_name}.{prop_name} must be bool"
            elif expected_type in ("integer", "number"):
                assert not isinstance(prop_val, bool) and isinstance(
                    prop_val, type_map[expected_type]
                ), f"{block_name}.{prop_name} must be {expected_type}"
            else:
                assert isinstance(
                    prop_val, type_map[expected_type]
                ), f"{block_name}.{prop_name} must be {expected_type}"
