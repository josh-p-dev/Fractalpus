"""Behavioral test suite for lifecycle consumption auditing, post-wave organ
autowiring, live closed-loop wiring, and the ``lifecycle-audit`` CLI cell.
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.auditor_cells.lifecycle_consumption_auditor import (
    CLI_WRAPPER_ONLY,
    LIFECYCLE_CALLER_PREFIXES,
    TRUE_LIFECYCLE_CONSUMED,
    UNREALIZED_POTENTIAL,
    LifecycleConsumptionReport,
    build_audit_decision_receipts,
    build_highest_leverage_backlog,
    find_cli_wrapper_only_organs,
    format_consumption_summary,
    scan_lifecycle_consumption,
)
from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.consolidation.post_wave_organ_autowirer import (
    POST_WAVE_ORGAN_IDS,
    format_post_wave_summary,
    run_post_wave_consolidation_pipeline,
    verify_receipt_integrity,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

AUTOWIRED_ORGANS: tuple[str, ...] = (
    "fractalpus.epistemic_calibration.verifier_brier_engine",
    "fractalpus.immune.negative_ledger_antibodies",
    "fractalpus.evolution.shinka_novelty_ucb1",
    "fractalpus.smartscripts.native_wal_motif_miner",
    "fractalpus.rsi.retire",
)


def _write_py(root: Path, rel_path: str, content: str) -> Path:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _write_jsonl(path: Path, rows: list[dict[str, Any] | str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for row in rows:
        if isinstance(row, str):
            lines.append(row)
        else:
            lines.append(json.dumps(row, sort_keys=True))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _record_by_id(report: LifecycleConsumptionReport, organ_id: str) -> Any:
    for rec in report.records:
        if rec.organ_id == organ_id:
            return rec
    raise AssertionError(f"Organ {organ_id!r} not found in {[r.organ_id for r in report.records]}")


def _snapshot_tree(base: Path) -> dict[str, bytes]:
    if not base.exists():
        return {}
    return {
        p.relative_to(base).as_posix(): p.read_bytes()
        for p in sorted(base.rglob("*"))
        if p.is_file()
    }


def _populate_full_ops_and_repo(base: Path) -> tuple[Path, Path]:
    """Create schema-valid inputs for all 5 post-wave autowirer organs."""
    repo_dir = base / "repo"
    ops_dir = repo_dir / ".ops"
    repo_dir.mkdir(parents=True, exist_ok=True)
    ops_dir.mkdir(parents=True, exist_ok=True)

    # 1. VerifierBrierEngine input
    _write_jsonl(
        ops_dir / "verifier_predictions.jsonl",
        [
            {
                "verifier_id": "ver_alpha",
                "p_bug": 0.85,
                "verdict": "block",
                "outcome": 1,
                "outcome_type": "ci_failure",
                "timestamp_utc": "2026-10-01T00:00:00Z",
                "pr_ref": "PR-101",
            },
            {
                "verifier_id": "ver_alpha",
                "p_bug": 0.15,
                "verdict": "pass",
                "outcome": 0,
                "outcome_type": "clean_merge",
                "timestamp_utc": "2026-10-01T00:05:00Z",
                "pr_ref": "PR-102",
            },
            {
                "verifier_id": "ver_beta",
                "p_bug": 0.10,
                "verdict": "pass",
                "outcome": 1,
                "outcome_type": "post_merge_bug",
                "timestamp_utc": "2026-10-01T00:10:00Z",
                "pr_ref": "PR-103",
            },
            {
                "verifier_id": "ver_beta",
                "p_bug": 0.70,
                "verdict": "block",
                "outcome": 0,
                "outcome_type": "clean_merge",
                "timestamp_utc": "2026-10-01T00:15:00Z",
                "pr_ref": "PR-104",
            },
        ],
    )

    # 2. NegativeLedgerAntibodies inputs (+ expired graveyard entry for PromptRetirementAuditor)
    _write_jsonl(
        ops_dir / "negative_ledger.jsonl",
        [
            {
                "id": "nl-1",
                "file_patterns": ["fractalpus/bus/dispatch.py"],
                "command_patterns": ["pytest tests/test_dispatch.py"],
                "error_patterns": ["TimeoutError"],
                "summary": "Dispatch timeout under unbounded retry",
                "safe_alternative": "Add explicit deadline check before retry",
                "is_auto_revert": True,
                "severity": "block",
                "timestamp_utc": "2026-10-01T00:20:00Z",
            },
            {
                "id": "nl-2",
                "file_patterns": ["fractalpus/ship/release.py"],
                "error_patterns": ["KeyError"],
                "summary": "Missing release tag key",
                "safe_alternative": "Validate tag mapping before release",
                "severity": "warn",
                "timestamp_utc": "2026-10-01T00:25:00Z",
            },
        ],
    )
    _write_jsonl(
        ops_dir / "graveyard.jsonl",
        [
            {
                "id": "gy-1",
                "expiry": "2020-01-15",
                "file_patterns": ["fractalpus/legacy/old.py"],
                "error_patterns": ["ImportError"],
                "reason": "Legacy shim Expiry: 2020-01-15 caused import cycle",
                "safe_alternative": "Use canonical module path",
            }
        ],
    )

    # 3. ShinkaNoveltyUCB1 inputs (outcomes + candidates)
    _write_jsonl(
        ops_dir / "arena_trajectory.jsonl",
        [
            {
                "id": "traj-1",
                "mutation_operator": "algorithmic_rewrite",
                "e_value_delta": 0.42,
            },
            {
                "id": "traj-2",
                "mutation_operator": "boundary_hardening",
                "decision_effect": {
                    "behavioral_delta": {
                        "e_value_delta": 0.15,
                    }
                },
            },
        ],
    )
    _write_jsonl(
        ops_dir / "shinka_candidates.jsonl",
        [
            {
                "candidate_id": "cand-a",
                "source": "def compute(items):\n    total = 0\n    for x in items:\n        total += x\n    return total\n",
            },
            {
                "candidate_id": "cand-b",
                "source": "def compute(values):\n    acc = 0\n    for y in values:\n        acc += y\n    return acc\n",
            },
            {
                "candidate_id": "cand-c",
                "source": "def clamp(v, lo, hi):\n    return max(lo, min(hi, v))\n",
            },
        ],
    )

    # 4. NativeWalMotifMiner input (repeated 2-step safe motif across 2 sessions)
    _write_jsonl(
        ops_dir / "wal" / "post_tool_use.jsonl",
        [
            {
                "session_id": "sess-1",
                "tool_name": "run_command",
                "command": "pytest tests/test_alpha.py",
                "exit_code": 0,
                "tokens": 120,
                "latency_ms": 300.0,
            },
            {
                "session_id": "sess-1",
                "tool_name": "run_command",
                "command": "ruff check fractalpus/alpha.py",
                "exit_code": 0,
                "tokens": 80,
                "latency_ms": 150.0,
            },
            {
                "session_id": "sess-2",
                "tool_name": "run_command",
                "command": "pytest tests/test_beta.py",
                "exit_code": 0,
                "tokens": 130,
                "latency_ms": 320.0,
            },
            {
                "session_id": "sess-2",
                "tool_name": "run_command",
                "command": "ruff check fractalpus/beta.py",
                "exit_code": 0,
                "tokens": 90,
                "latency_ms": 160.0,
            },
        ],
    )

    # 5. PromptRetirementAuditor markdown Expiry marker
    (repo_dir / "AGENTS.md").write_text(
        "# Test Rules\n- Temporary rule (Expiry: 2020-01-01)\n",
        encoding="utf-8",
    )

    return repo_dir, ops_dir


def _run_cli_inprocess(argv: list[str]) -> int:
    spec = get_command_spec("lifecycle-audit")
    assert spec is not None, "lifecycle-audit command spec must be registered"
    assert spec.register_parser is not None
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)
    try:
        args = parser.parse_args(["lifecycle-audit", *argv])
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    func = getattr(args, "func", spec.handler)
    assert func is not None
    try:
        return int(func(args))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2


@pytest.fixture(scope="module")
def live_repo_report() -> LifecycleConsumptionReport:
    return scan_lifecycle_consumption(REPO_ROOT)


# ===========================================================================
# 1. Synthetic temp-repo AST graph tests
# ===========================================================================


@pytest.mark.parametrize("prefix", LIFECYCLE_CALLER_PREFIXES)
def test_direct_lifecycle_consumed_all_prefixes(tmp_path: Path, prefix: str) -> None:
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/demo/__init__.py", "")
    _write_py(
        tmp_path,
        "fractalpus/demo/sensor.py",
        "def measure():\n    return 42\n",
    )
    caller_rel = f"{prefix}caller.py"
    _write_py(
        tmp_path,
        caller_rel,
        "from fractalpus.demo.sensor import measure\nVAL = measure()\n",
    )

    report = scan_lifecycle_consumption(tmp_path)
    rec = _record_by_id(report, "fractalpus.demo.sensor")

    assert rec.classification == TRUE_LIFECYCLE_CONSUMED
    assert rec.is_direct_lifecycle is True
    assert caller_rel in rec.lifecycle_callers
    assert caller_rel in rec.invoked_by
    assert rec.compost_eligible is False
    assert rec.recommended_action == "keep_active"


def test_transitive_lifecycle_consumption_and_no_transitive_flag(tmp_path: Path) -> None:
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/core/__init__.py", "")
    _write_py(tmp_path, "fractalpus/core/leaf.py", "def leaf_fn():\n    return 1\n")
    _write_py(
        tmp_path,
        "fractalpus/core/mid.py",
        "from fractalpus.core.leaf import leaf_fn\ndef mid_fn():\n    return leaf_fn()\n",
    )
    _write_py(
        tmp_path,
        "hooks/entry.py",
        "from fractalpus.core.mid import mid_fn\nRES = mid_fn()\n",
    )

    report_trans = scan_lifecycle_consumption(tmp_path, include_transitive=True)
    leaf_trans = _record_by_id(report_trans, "fractalpus.core.leaf")
    assert leaf_trans.classification == TRUE_LIFECYCLE_CONSUMED
    assert leaf_trans.is_direct_lifecycle is False
    assert leaf_trans.is_transitive_lifecycle is True
    assert "hooks/entry.py" in leaf_trans.transitive_lifecycle_callers

    report_direct = scan_lifecycle_consumption(tmp_path, include_transitive=False)
    leaf_direct = _record_by_id(report_direct, "fractalpus.core.leaf")
    assert leaf_direct.classification == UNREALIZED_POTENTIAL
    assert leaf_direct.is_direct_lifecycle is False
    assert leaf_direct.is_transitive_lifecycle is True
    assert leaf_direct.compost_eligible is False
    assert leaf_direct.recommended_action == "wire_into_lifecycle"


def test_cli_wrapper_only_classification_and_finder(tmp_path: Path) -> None:
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/commands/__init__.py", "")
    _write_py(tmp_path, "fractalpus/tools/__init__.py", "")
    _write_py(tmp_path, "fractalpus/tools/planner.py", "def plan():\n    return []\n")
    _write_py(
        tmp_path,
        "fractalpus/commands/planner_cmd.py",
        "from fractalpus.tools.planner import plan\ndef cmd():\n    return plan()\n",
    )
    _write_py(
        tmp_path,
        "tests/test_planner.py",
        "from fractalpus.tools.planner import plan\ndef test_p():\n    assert plan() == []\n",
    )

    report = scan_lifecycle_consumption(tmp_path)
    rec = _record_by_id(report, "fractalpus.tools.planner")
    assert rec.classification == CLI_WRAPPER_ONLY
    assert rec.cli_wrapper_callers == ("fractalpus/commands/planner_cmd.py",)
    assert rec.test_callers == ("tests/test_planner.py",)
    assert rec.compost_eligible is False
    assert rec.recommended_action == "wire_cli_into_lifecycle"

    cli_only = find_cli_wrapper_only_organs(tmp_path)
    assert [r.organ_id for r in cli_only] == ["fractalpus.tools.planner"]


def test_unrealized_potential_self_and_test_imports_pillar4(tmp_path: Path) -> None:
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/orphan/__init__.py", "")
    _write_py(
        tmp_path,
        "fractalpus/orphan/lonely.py",
        "def helper():\n    return 'x'\n",
    )
    _write_py(
        tmp_path,
        "fractalpus/orphan/tested_only.py",
        "import fractalpus.orphan.tested_only\ndef ping():\n    return 'pong'\n",
    )
    _write_py(
        tmp_path,
        "tests/test_tested_only.py",
        "from fractalpus.orphan.tested_only import ping\ndef test_ping():\n    assert ping() == 'pong'\n",
    )

    report = scan_lifecycle_consumption(tmp_path)
    for oid in ("fractalpus.orphan.lonely", "fractalpus.orphan.tested_only"):
        rec = _record_by_id(report, oid)
        assert rec.classification == UNREALIZED_POTENTIAL
        assert rec.compost_eligible is False
        assert rec.recommended_action == "wire_into_lifecycle"
        assert rec.suggested_target_surface != ""


def test_relative_imports_same_and_parent_package(tmp_path: Path) -> None:
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/sub/__init__.py", "")
    _write_py(tmp_path, "fractalpus/sub/peer.py", "def peer_fn():\n    return 2\n")
    _write_py(tmp_path, "fractalpus/bus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/bus/sibling.py", "def sib_fn():\n    return 3\n")
    _write_py(
        tmp_path,
        "fractalpus/bus/root.py",
        (
            "from .sibling import sib_fn\n"
            "from ..sub.peer import peer_fn\n"
            "OUT = sib_fn() + peer_fn()\n"
        ),
    )

    report = scan_lifecycle_consumption(tmp_path)
    sib = _record_by_id(report, "fractalpus.bus.sibling")
    peer = _record_by_id(report, "fractalpus.sub.peer")

    assert sib.classification == TRUE_LIFECYCLE_CONSUMED
    assert peer.classification == TRUE_LIFECYCLE_CONSUMED
    assert "fractalpus/bus/root.py" in sib.lifecycle_callers
    assert "fractalpus/bus/root.py" in peer.lifecycle_callers


def test_dynamic_import_module_plain_alias_and_chained(tmp_path: Path) -> None:
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/dyn/__init__.py", "")
    _write_py(tmp_path, "fractalpus/dyn/plain.py", "def run():\n    return 1\n")
    _write_py(tmp_path, "fractalpus/dyn/aliased.py", "def go():\n    return 2\n")
    _write_py(tmp_path, "fractalpus/dyn/chained.py", "def exec_it():\n    return 3\n")
    _write_py(
        tmp_path,
        "hooks/dyn_loader.py",
        (
            "import importlib\n"
            "from importlib import import_module as load_mod\n"
            "importlib.import_module('fractalpus.dyn.plain')\n"
            "mod = load_mod(name='fractalpus.dyn.aliased')\n"
            "mod.go()\n"
            "importlib.import_module('fractalpus.dyn.chained').exec_it()\n"
        ),
    )

    report = scan_lifecycle_consumption(tmp_path)
    for oid in ("fractalpus.dyn.plain", "fractalpus.dyn.aliased", "fractalpus.dyn.chained"):
        rec = _record_by_id(report, oid)
        assert rec.classification == TRUE_LIFECYCLE_CONSUMED
        assert "hooks/dyn_loader.py" in rec.lifecycle_callers
    assert "hooks/dyn_loader.py" in _record_by_id(report, "fractalpus.dyn.aliased").invoked_by
    assert "hooks/dyn_loader.py" in _record_by_id(report, "fractalpus.dyn.chained").invoked_by


def test_syntax_error_resilience(tmp_path: Path) -> None:
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/bad/broken.py", "def broken(:\n    pass\n")
    _write_py(tmp_path, "fractalpus/good/ok.py", "def fine():\n    return True\n")
    _write_py(
        tmp_path,
        "hooks/use_ok.py",
        "from fractalpus.good.ok import fine\nX = fine()\n",
    )

    report = scan_lifecycle_consumption(tmp_path)
    assert any(err["path"] == "fractalpus/bad/broken.py" for err in report.parse_errors)
    ok_rec = _record_by_id(report, "fractalpus.good.ok")
    assert ok_rec.classification == TRUE_LIFECYCLE_CONSUMED


def test_backlog_ranking_determinism_ties_and_limit(tmp_path: Path) -> None:
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/commands/__init__.py", "")
    _write_py(tmp_path, "fractalpus/lab/__init__.py", "")
    _write_py(
        tmp_path,
        "fractalpus/lab/high_value.py",
        (
            "DECISION_CONTRACT_SCHEMA = 'DecisionContractV1'\n"
            "def alpha():\n    return 1\n"
            "def beta():\n    return 2\n"
            "def gamma():\n    return 3\n"
        ),
    )
    _write_py(
        tmp_path,
        "fractalpus/commands/hv_cmd.py",
        "from fractalpus.lab.high_value import alpha\n",
    )
    _write_py(
        tmp_path,
        "tests/test_hv.py",
        "from fractalpus.lab.high_value import alpha\n",
    )
    _write_py(tmp_path, "fractalpus/lab/tie_b.py", "def f():\n    return 1\n")
    _write_py(tmp_path, "fractalpus/lab/tie_a.py", "def f():\n    return 1\n")

    report1 = scan_lifecycle_consumption(tmp_path)
    report2 = scan_lifecycle_consumption(tmp_path)
    assert report1.graph_digest == report2.graph_digest

    backlog = report1.highest_leverage_unconsumed
    assert backlog[0].organ_id == "fractalpus.lab.high_value"
    assert backlog[0].rank == 1
    assert backlog[0].compost_eligible is False
    assert backlog[0].leverage_score > backlog[1].leverage_score

    # Ties broken alphabetically by organ_id.
    tie_ids = [e.organ_id for e in backlog if e.organ_id.startswith("fractalpus.lab.tie_")]
    assert tie_ids == ["fractalpus.lab.tie_a", "fractalpus.lab.tie_b"]

    assert len(build_highest_leverage_backlog(report1.records, limit=1)) == 1
    assert build_highest_leverage_backlog(report1.records, limit=0) == []


def test_build_audit_decision_receipts_dry_run_vs_live(tmp_path: Path) -> None:
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/demo/mod.py", "def run():\n    return 0\n")
    report = scan_lifecycle_consumption(tmp_path)

    ops_dry = tmp_path / "ops_dry"
    dry = build_audit_decision_receipts(report, dry_run=True, emit=True, ops_dir=ops_dry)
    assert dry["dry_run"] is True
    assert dry["provenance"] == "dry_run"
    assert dry["emitted"] is False
    assert dry["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert dry["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert not ops_dry.exists()

    ops_live = tmp_path / "ops_live"
    live = build_audit_decision_receipts(report, dry_run=False, emit=True, ops_dir=ops_live)
    assert live["dry_run"] is False
    assert live["provenance"] == "live_execution"
    assert live["emitted"] is True
    assert (
        isinstance(live["receipt_digest"], str)
        and bool(live["receipt_digest"])
        and all(ch in "0123456789abcdef" for ch in live["receipt_digest"])
    )
    assert (ops_live / "capability_ledger.jsonl").is_file()


def test_format_consumption_summary_key_sections(tmp_path: Path) -> None:
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/demo/unused.py", "def run():\n    return 0\n")
    report = scan_lifecycle_consumption(tmp_path)
    text = format_consumption_summary(report)

    assert "Lifecycle Consumption Audit" in text
    assert report.graph_digest in text
    assert UNREALIZED_POTENTIAL in text
    assert "fractalpus.demo.unused" in text
    assert "compost_eligible=False" in text


# ===========================================================================
# 2. Post-wave autowirer tests
# ===========================================================================


def test_post_wave_all_five_organs_ok_and_artifacts_written(tmp_path: Path) -> None:
    repo_dir, ops_dir = _populate_full_ops_and_repo(tmp_path)
    report = run_post_wave_consolidation_pipeline(ops_dir, repo_root=repo_dir, dry_run=False)

    assert report.crash_count == 0
    assert report.changed is True
    assert report.claimed_state == "EFFECTIVE"
    assert report.provenance == "live_execution"
    assert report.organs_executed == POST_WAVE_ORGAN_IDS
    assert report.organs_effective == POST_WAVE_ORGAN_IDS
    assert report.organs_errored == ()
    assert report.organs_skipped == ()

    for rec in report.receipts:
        assert rec.status == "ok", f"{rec.organ_id} failed: {rec.error}"
        assert rec.invoked is True
        assert rec.changed is True
        assert rec.crash_count == 0
        assert rec.artifact_path is not None and Path(rec.artifact_path).is_file()
        assert rec.before_sha256 == "absent"
        assert rec.after_sha256 != "absent"
        assert (
            isinstance(rec.after_sha256, str)
            and bool(rec.after_sha256)
            and all(ch in "0123456789abcdef" for ch in rec.after_sha256)
        )

    assert report.receipts_ledger_path is not None
    assert Path(report.receipts_ledger_path).is_file()
    assert report.ledger_emitted is True
    assert verify_receipt_integrity(report.to_dict()) is True


def test_post_wave_dry_run_zero_writes_under_ops_dir(tmp_path: Path) -> None:
    repo_dir, ops_dir = _populate_full_ops_and_repo(tmp_path)
    before_snap = _snapshot_tree(ops_dir)

    report = run_post_wave_consolidation_pipeline(ops_dir, repo_root=repo_dir, dry_run=True)
    after_snap = _snapshot_tree(ops_dir)

    assert after_snap == before_snap
    assert report.dry_run is True
    assert report.changed is False
    assert report.provenance == "dry_run"
    assert report.ledger_emitted is False
    assert report.receipts_ledger_path is None
    assert report.crash_count == 0
    assert all(r.status == "ok" and r.changed is False for r in report.receipts)
    assert verify_receipt_integrity(report.to_dict()) is True


def test_post_wave_live_first_run_changed_second_run_idempotent(tmp_path: Path) -> None:
    repo_dir, ops_dir = _populate_full_ops_and_repo(tmp_path)

    r1 = run_post_wave_consolidation_pipeline(ops_dir, repo_root=repo_dir, dry_run=False)
    assert r1.changed is True
    assert r1.organs_effective == POST_WAVE_ORGAN_IDS

    r2 = run_post_wave_consolidation_pipeline(ops_dir, repo_root=repo_dir, dry_run=False)
    assert r2.changed is False
    assert r2.organs_effective == ()
    assert r2.claimed_state == "INVOKED"
    assert r2.crash_count == 0

    for rec1, rec2 in zip(r1.receipts, r2.receipts):
        assert rec2.status == "ok"
        assert rec2.changed is False
        assert rec2.before_sha256 == rec1.after_sha256
        assert rec2.after_sha256 == rec1.after_sha256


def test_verify_receipt_integrity_valid_organ_and_aggregate(tmp_path: Path) -> None:
    repo_dir, ops_dir = _populate_full_ops_and_repo(tmp_path)
    report = run_post_wave_consolidation_pipeline(ops_dir, repo_root=repo_dir, dry_run=True)

    assert verify_receipt_integrity(report.to_dict()) is True
    for rec in report.receipts:
        assert verify_receipt_integrity(rec.to_dict()) is True


@pytest.mark.parametrize(
    "mutator_name",
    [
        "changed",
        "before_sha256",
        "after_sha256",
        "organ_id",
        "nested_receipt",
        "truncated_sha",
        "corrupted_sha",
        "missing_contract",
    ],
)
def test_verify_receipt_integrity_rejects_tampering(
    tmp_path: Path, mutator_name: str
) -> None:
    repo_dir, ops_dir = _populate_full_ops_and_repo(tmp_path)
    report = run_post_wave_consolidation_pipeline(ops_dir, repo_root=repo_dir, dry_run=True)
    agg = copy.deepcopy(report.to_dict())
    organ = copy.deepcopy(report.receipts[0].to_dict())

    if mutator_name == "changed":
        organ["changed"] = not organ["changed"]
        assert verify_receipt_integrity(organ) is False
    elif mutator_name == "before_sha256":
        organ["before_sha256"] = "0" * 64
        assert verify_receipt_integrity(organ) is False
    elif mutator_name == "after_sha256":
        organ["after_sha256"] = "f" * 64
        assert verify_receipt_integrity(organ) is False
    elif mutator_name == "organ_id":
        organ["organ_id"] = "TamperedOrgan"
        assert verify_receipt_integrity(organ) is False
    elif mutator_name == "nested_receipt":
        agg["receipts"][0]["status"] = "tampered"
        assert verify_receipt_integrity(agg) is False
    elif mutator_name == "truncated_sha":
        organ["receipt_sha256"] = organ["receipt_sha256"][:16]
        assert verify_receipt_integrity(organ) is False
    elif mutator_name == "corrupted_sha":
        last = "0" if organ["receipt_sha256"][-1] != "0" else "1"
        organ["receipt_sha256"] = organ["receipt_sha256"][:-1] + last
        assert verify_receipt_integrity(organ) is False
    elif mutator_name == "missing_contract":
        del organ["decision_contract"]
        assert verify_receipt_integrity(organ) is False


def test_post_wave_fail_open_when_one_organ_raises(tmp_path: Path) -> None:
    repo_dir, ops_dir = _populate_full_ops_and_repo(tmp_path)
    # Replace verifier_predictions.jsonl with a directory to trigger a real
    # OSError (PermissionError on Windows / IsADirectoryError on POSIX) inside
    # VerifierBrierEngine without mocking.
    pred_path = ops_dir / "verifier_predictions.jsonl"
    pred_path.unlink()
    pred_path.mkdir()

    report = run_post_wave_consolidation_pipeline(ops_dir, repo_root=repo_dir, dry_run=False)
    by_id = {r.organ_id: r for r in report.receipts}

    assert by_id["VerifierBrierEngine"].status == "error"
    assert by_id["VerifierBrierEngine"].crash_count == 1
    assert by_id["VerifierBrierEngine"].error
    assert report.organs_errored == ("VerifierBrierEngine",)
    assert report.crash_count == 1

    for oid in POST_WAVE_ORGAN_IDS:
        if oid == "VerifierBrierEngine":
            continue
        assert by_id[oid].status == "ok"
        assert by_id[oid].crash_count == 0
        assert by_id[oid].changed is True


def test_post_wave_fail_open_on_corrupt_jsonl_lines(tmp_path: Path) -> None:
    repo_dir, ops_dir = _populate_full_ops_and_repo(tmp_path)
    for rel in (
        "verifier_predictions.jsonl",
        "negative_ledger.jsonl",
        "arena_trajectory.jsonl",
        "wal/post_tool_use.jsonl",
    ):
        p = ops_dir / rel
        p.write_text(
            p.read_text(encoding="utf-8") + "{not json\n[1, 2, 3]\n",
            encoding="utf-8",
        )

    report = run_post_wave_consolidation_pipeline(ops_dir, repo_root=repo_dir, dry_run=False)
    assert report.crash_count == 0
    assert report.organs_errored == ()
    by_id = {r.organ_id: r for r in report.receipts}
    for oid in POST_WAVE_ORGAN_IDS:
        assert by_id[oid].status == "ok"
        assert by_id[oid].crash_count == 0
    for oid in (
        "VerifierBrierEngine",
        "NegativeLedgerAntibodies",
        "ShinkaNoveltyUCB1",
        "NativeWalMotifMiner",
    ):
        assert by_id[oid].malformed_count >= 1


def test_post_wave_empty_ops_dir_clean_no_changes(tmp_path: Path) -> None:
    repo_dir = tmp_path / "empty_repo"
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True)

    report = run_post_wave_consolidation_pipeline(ops_dir, repo_root=repo_dir, dry_run=False)
    assert report.changed is False
    assert report.crash_count == 0
    assert report.organs_executed == POST_WAVE_ORGAN_IDS
    assert report.organs_effective == ()
    assert report.organs_errored == ()


def test_post_wave_subset_organs_selection(tmp_path: Path) -> None:
    repo_dir, ops_dir = _populate_full_ops_and_repo(tmp_path)
    subset = ["VerifierBrierEngine", "NativeWalMotifMiner"]

    report = run_post_wave_consolidation_pipeline(
        ops_dir,
        repo_root=repo_dir,
        dry_run=False,
        organs=subset,
    )
    assert report.organs_executed == ("VerifierBrierEngine", "NativeWalMotifMiner")
    assert report.organs_skipped == (
        "NegativeLedgerAntibodies",
        "ShinkaNoveltyUCB1",
        "PromptRetirementAuditor",
    )
    assert report.crash_count == 0
    assert report.changed is True


def test_format_post_wave_summary_renders_all_organs(tmp_path: Path) -> None:
    repo_dir, ops_dir = _populate_full_ops_and_repo(tmp_path)
    report = run_post_wave_consolidation_pipeline(ops_dir, repo_root=repo_dir, dry_run=True)
    summary = format_post_wave_summary(report)

    assert report.run_id in summary
    assert "dry_run=True" in summary
    for oid in POST_WAVE_ORGAN_IDS:
        assert oid in summary


# ===========================================================================
# 3. Live repo closed-loop verification
# ===========================================================================


def test_live_repo_five_autowired_organs_true_lifecycle_consumed(
    live_repo_report: LifecycleConsumptionReport,
) -> None:
    for organ_id in AUTOWIRED_ORGANS:
        rec = _record_by_id(live_repo_report, organ_id)
        assert rec.classification == TRUE_LIFECYCLE_CONSUMED, (
            f"{organ_id} classified as {rec.classification} instead of TRUE_LIFECYCLE_CONSUMED"
        )


def test_live_repo_pillar4_compost_eligible_always_false(
    live_repo_report: LifecycleConsumptionReport,
) -> None:
    assert live_repo_report.total_organs > 0
    assert all(rec.compost_eligible is False for rec in live_repo_report.records)
    assert all(
        entry.compost_eligible is False
        for entry in live_repo_report.highest_leverage_unconsumed
    )


# ===========================================================================
# 4. Drop-in CLI tests (lifecycle-audit)
# ===========================================================================


def test_cli_discovery_registers_lifecycle_audit() -> None:
    discovered = discover_commands(reload=True)
    assert "lifecycle-audit" in discovered
    spec = get_command_spec("lifecycle-audit")
    assert spec is not None
    assert spec.name == "lifecycle-audit"
    assert spec.register_parser is not None
    assert spec.handler is not None


def test_cli_scan_json_top_and_no_transitive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/c/__init__.py", "")
    _write_py(tmp_path, "fractalpus/c/leaf.py", "def f():\n    return 1\n")
    _write_py(
        tmp_path,
        "fractalpus/c/mid.py",
        "from fractalpus.c.leaf import f\ndef g():\n    return f()\n",
    )
    _write_py(tmp_path, "hooks/root.py", "from fractalpus.c.mid import g\nX = g()\n")
    _write_py(tmp_path, "fractalpus/c/u1.py", "def a():\n    return 1\n")
    _write_py(tmp_path, "fractalpus/c/u2.py", "def b():\n    return 2\n")

    rc = _run_cli_inprocess(
        ["scan", "--repo-root", str(tmp_path), "--top", "1", "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["highest_leverage_unconsumed"]) == 1
    by_id = {r["organ_id"]: r for r in payload["records"]}
    assert by_id["fractalpus.c.leaf"]["classification"] == TRUE_LIFECYCLE_CONSUMED

    rc2 = _run_cli_inprocess(
        ["scan", "--repo-root", str(tmp_path), "--no-transitive", "--json"]
    )
    assert rc2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    by_id2 = {r["organ_id"]: r for r in payload2["records"]}
    assert by_id2["fractalpus.c.leaf"]["classification"] == UNREALIZED_POTENTIAL


def test_cli_only_subcommand_and_fail_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/commands/__init__.py", "")
    _write_py(tmp_path, "fractalpus/mod/only_cli.py", "def run():\n    return 1\n")
    _write_py(
        tmp_path,
        "fractalpus/commands/only_cli_cmd.py",
        "from fractalpus.mod.only_cli import run\n",
    )

    rc = _run_cli_inprocess(["cli-only", "--repo-root", str(tmp_path), "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert set(data.keys()) >= {
        "repo_root",
        "include_transitive",
        "count",
        "organs",
        "fail_on_cli_only",
    }
    assert data["count"] == 1

    rc_fail = _run_cli_inprocess(
        ["cli-only", "--repo-root", str(tmp_path), "--fail-on-cli-only", "--json"]
    )
    assert rc_fail == 1
    capsys.readouterr()

    clean_repo = tmp_path / "clean"
    _write_py(clean_repo, "fractalpus/__init__.py", "")
    _write_py(clean_repo, "fractalpus/mod/active.py", "def run():\n    return 1\n")
    _write_py(clean_repo, "hooks/h.py", "from fractalpus.mod.active import run\n")
    rc_clean = _run_cli_inprocess(
        ["cli-only", "--repo-root", str(clean_repo), "--fail-on-cli-only", "--json"]
    )
    assert rc_clean == 0


def test_cli_run_post_wave_dry_run_zero_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir, ops_dir = _populate_full_ops_and_repo(tmp_path)
    before = _snapshot_tree(ops_dir)

    rc = _run_cli_inprocess(
        [
            "run-post-wave",
            "--ops-dir",
            str(ops_dir),
            "--repo-root",
            str(repo_dir),
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    assert _snapshot_tree(ops_dir) == before
    data = json.loads(capsys.readouterr().out)
    assert data["dry_run"] is True
    assert data["changed"] is False
    assert data["provenance"] == "dry_run"
    assert verify_receipt_integrity(data) is True


def test_cli_run_post_wave_live_and_idempotent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir, ops_dir = _populate_full_ops_and_repo(tmp_path)

    rc1 = _run_cli_inprocess(
        [
            "run-post-wave",
            "--ops-dir",
            str(ops_dir),
            "--repo-root",
            str(repo_dir),
            "--json",
        ]
    )
    assert rc1 == 0
    data1 = json.loads(capsys.readouterr().out)
    assert data1["changed"] is True
    assert data1["crash_count"] == 0
    assert verify_receipt_integrity(data1) is True

    rc2 = _run_cli_inprocess(
        [
            "run-post-wave",
            "--ops-dir",
            str(ops_dir),
            "--repo-root",
            str(repo_dir),
            "--json",
        ]
    )
    assert rc2 == 0
    data2 = json.loads(capsys.readouterr().out)
    assert data2["changed"] is False
    assert data2["crash_count"] == 0


def test_cli_run_post_wave_organs_comma_and_invalid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir, ops_dir = _populate_full_ops_and_repo(tmp_path)

    rc = _run_cli_inprocess(
        [
            "run-post-wave",
            "--ops-dir",
            str(ops_dir),
            "--repo-root",
            str(repo_dir),
            "--organs",
            "VerifierBrierEngine,NativeWalMotifMiner",
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["organs_executed"] == ["VerifierBrierEngine", "NativeWalMotifMiner"]
    assert len(data["organs_skipped"]) == 3

    rc_bad = _run_cli_inprocess(
        [
            "run-post-wave",
            "--ops-dir",
            str(ops_dir),
            "--repo-root",
            str(repo_dir),
            "--organs",
            "NonExistentOrgan",
            "--dry-run",
        ]
    )
    assert rc_bad != 0


@pytest.mark.parametrize(
    "argv",
    [
        ["scan", "--repo-root", ""],
        ["scan", "--repo-root", "   "],
        ["scan", "--repo-root", "bad\x00path"],
        ["cli-only", "--repo-root", ""],
        ["run-post-wave", "--ops-dir", "", "--repo-root", "."],
        ["run-post-wave", "--ops-dir", "bad\x00ops", "--repo-root", "."],
        ["run-post-wave", "--ops-dir", ".", "--repo-root", "bad\x00repo"],
    ],
)
def test_cli_rejects_empty_and_nul_byte_paths(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    rc = _run_cli_inprocess(argv)
    assert rc == 2
    err = capsys.readouterr().err
    assert err.strip() != ""


def test_cli_module_subprocess_smoke(tmp_path: Path) -> None:
    _write_py(tmp_path, "fractalpus/__init__.py", "")
    _write_py(tmp_path, "fractalpus/s/organ.py", "def ok():\n    return 1\n")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "lifecycle-audit",
            "scan",
            "--repo-root",
            str(tmp_path),
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    parsed = json.loads(proc.stdout)
    assert parsed["total_organs"] == 1
