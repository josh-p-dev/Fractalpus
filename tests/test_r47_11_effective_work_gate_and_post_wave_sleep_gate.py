"""Tests for Rev 47-11 EffectiveWorkGate, dogfood verification, and probe anti-fossilization.

Pure Python 3.10+ stdlib + pytest tests exercising real behavior with isolated
temporary git repositories and live CLI execution.
"""

from __future__ import annotations

import ast
import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.capability_discovery import record_capability_event
from fractalpus.organ_activation_audit import (
    record_organ_effectiveness_wave,
    run_organ_activation_audit,
    summarize_organ_effective_work,
)
from fractalpus.organ_probes import get_organ_probe_registry
from fractalpus.smartscripts.recorder import (
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    emit_capability_ledger_event,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_shipped_config() -> dict[str, Any]:
    cfg_path = REPO_ROOT / "fractalpus.config.json"
    return json.loads(cfg_path.read_text(encoding="utf-8"))


def _core_organ_ids() -> list[str]:
    registry = get_organ_probe_registry()
    core = [
        rec["id"]
        for rec in registry
        if not (bool(rec.get("optional_until_merged")) and not bool(rec.get("required", True)))
    ]
    assert core, "Expected at least one discovered core organ."
    return core


def _init_temp_repo(tmp_path: Path, name: str = "repo") -> Path:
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

    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    shipped_cfg = _load_shipped_config()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(shipped_cfg, indent=2) + "\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(
        ".env\n*.local.json\n.ops/captures/\n",
        encoding="utf-8",
    )
    (repo / "AGENTS.md").write_text(
        "# Test Repo\n",
        encoding="utf-8",
    )
    return repo


def _populate_healthy_ledger(
    ledger_path: Path,
    organ_ids: list[str],
    *,
    skip_effective_for: str | None = None,
) -> None:
    for oid in organ_ids:
        emit_capability_ledger_event(
            ledger_path,
            capability_id=f"organ:{oid}",
            state="invoked",
            kind="organ",
            detail={"organ_id": oid},
            provenance=PROVENANCE_LIVE,
        )
        if oid == skip_effective_for:
            continue
        emit_capability_ledger_event(
            ledger_path,
            capability_id=f"organ:{oid}",
            state="effective",
            kind="organ",
            detail={
                "organ_id": oid,
                "saved_ms": 12.5,
                "tokens_saved": 100,
                "usd_saved": 0.01,
            },
            provenance=PROVENANCE_LIVE,
        )


def _organ_by_id(report: dict[str, Any], organ_id: str) -> dict[str, Any]:
    for organ in report.get("organs", []):
        if organ.get("id") == organ_id:
            return organ
    raise AssertionError(f"Organ {organ_id!r} not found in audit report.")


def test_effective_work_gate_fails_closed_when_one_organ_has_zero_effective(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_LIVE_DOGFOOD", raising=False)
    repo = _init_temp_repo(tmp_path, "one_ineffective")
    core_ids = _core_organ_ids()
    victim_id = core_ids[0]
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    _populate_healthy_ledger(ledger_path, core_ids, skip_effective_for=victim_id)

    # 1) Explicit require_effective_work=True fails closed.
    report = run_organ_activation_audit(
        repo_root=repo,
        strict=True,
        require_effective_work=True,
        include_downstream_init=False,
    )
    assert report["ok"] is False
    assert report["exit_code"] != 0
    gate = report["effective_work_gate"]
    assert gate["enabled"] is True
    assert gate["passed"] is False
    assert victim_id in gate["failing_organs"]
    assert victim_id in report["failing_organs"]
    assert report["summary"]["ineffective_shelfware"] >= 1

    victim = _organ_by_id(report, victim_id)
    assert victim["verdict"] == "INEFFECTIVE_SHELFWARE"
    assert victim["levels"]["l5_effective_work"]["status"] == "fail"

    # 2) Strict mode enables the gate by default.
    auto_report = run_organ_activation_audit(
        repo_root=repo,
        strict=True,
        require_effective_work=None,
        include_downstream_init=False,
    )
    auto_gate = auto_report["effective_work_gate"]
    assert auto_gate["enabled"] is True
    assert auto_gate["auto_enabled_reason"] == "strict"
    assert auto_gate["passed"] is False
    assert auto_report["ok"] is False
    assert auto_report["exit_code"] != 0
    assert victim_id in auto_gate["failing_organs"]

    # 3) A false flag must not weaken strict mode.
    strict_report = run_organ_activation_audit(
        repo_root=repo,
        strict=True,
        require_effective_work=False,
        include_downstream_init=False,
    )
    assert strict_report["effective_work_gate"]["enabled"] is True
    assert strict_report["effective_work_gate"]["passed"] is False
    assert victim_id in strict_report["failing_organs"]


def test_strict_gate_requires_live_evidence_even_on_a_fresh_repo(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    ledger = repo / ".ops" / "capability_ledger.jsonl"
    organs = ["exorcist"]
    missing = run_organ_activation_audit(
        repo, organ_ids=organs, strict=True, include_downstream_init=False,
    )
    assert not ledger.exists()
    assert missing["ok"] is False
    assert missing["exit_code"] == 1
    gate = missing["effective_work_gate"]
    assert gate["enabled"] is True
    assert gate["passed"] is False
    assert gate["failing_organs"] == organs
    explicit_false = run_organ_activation_audit(
        repo, organ_ids=organs, strict=True, require_effective_work=False, include_downstream_init=False,
    )
    assert explicit_false["ok"] is False
    assert explicit_false["effective_work_gate"]["passed"] is False
    assert not ledger.exists()
    _populate_healthy_ledger(ledger, organs)
    healthy = run_organ_activation_audit(
        repo, organ_ids=organs, strict=True, include_downstream_init=False,
    )
    assert healthy["ok"] is True
    assert healthy["effective_work_gate"]["passed"] is True


@pytest.mark.parametrize("provenance", [
    PROVENANCE_SYNTHETIC, "dry_run", "fixture", None, {},
    {"source": "fixture"}, {"source": PROVENANCE_LIVE, "dry_run": True},
])
def test_non_live_rows_never_enter_organ_counts(tmp_path: Path, provenance: Any) -> None:
    ledger = tmp_path / "capability_ledger.jsonl"
    rows = [
        {"capability_id": "organ:exorcist", "state": state, "provenance": provenance,
         "detail": {"saved_ms": 10}}
        for state in ("invoked", "effective")
    ]
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    summary = summarize_organ_effective_work(tmp_path, organ_ids=["exorcist"])
    assert summary["total_records"] == 2
    assert summary["live_records"] == 0
    stats = summary["per_organ"]["exorcist"]
    assert stats["invoked"] == stats["effective"] == stats["effective_with_benefit"] == 0
    assert stats["passed"] is False


@pytest.mark.parametrize(("state", "detail"), [
    ("verified", {"saved_ms": 1}),
    (None, {"saved_ms": 1}),
    ("effective", {"elapsed_ms": 1}),
    ("effective", {"duration_ms": 1}),
    ("effective", {"tokens_saved": 0.1}),
    ("effective", {"effective": 0, "saved_ms": 1}),
    ("effective", {"estimated_benefit": {"saved_ms": 250}}),
    ("effective", {"estimated": True, "saved_ms": 250}),
    ("effective", {"estimated": True, "measured_benefit": {"saved_ms": 250}}),
    ("effective", {"dogfood": True, "saved_ms": 250, "tokens_saved": 800, "usd_saved": 0.0024}),
])
def test_gate_requires_literal_effective_state_and_observed_savings(
    tmp_path: Path, state: str | None, detail: dict[str, Any],
) -> None:
    ledger = tmp_path / "capability_ledger.jsonl"
    _populate_healthy_ledger(ledger, ["exorcist"], skip_effective_for="exorcist")
    row = {"capability_id": "organ:exorcist", "state": state, "stage": "effective",
           "provenance": PROVENANCE_LIVE, "detail": detail}
    with ledger.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row) + "\n")
    summary = summarize_organ_effective_work(tmp_path, organ_ids=["exorcist"])
    stats = summary["per_organ"]["exorcist"]
    assert stats["invoked"] == 1
    assert stats["effective"] == int(state == "effective")
    assert stats["effective_with_benefit"] == 0
    assert stats["passed"] is False


def test_empty_benefit_theater_fails_closed(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path, "empty_benefit_theater")
    core_ids = _core_organ_ids()
    theater_id = core_ids[0]
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    _populate_healthy_ledger(ledger_path, core_ids, skip_effective_for=theater_id)

    # Append multiple effective events that all lack valid positive finite benefit.
    theater_events = [
        # Missing benefit keys entirely
        {
            "capability_id": f"organ:{theater_id}",
            "state": "effective",
            "detail": {"organ_id": theater_id, "note": "empty"},
            "provenance": PROVENANCE_LIVE,
        },
        # Zero values
        {
            "capability_id": f"organ:{theater_id}",
            "state": "effective",
            "detail": {
                "saved_ms": 0,
                "elapsed_ms": 0.0,
                "tokens_saved": 0,
                "usd_saved": 0.0,
            },
            "provenance": PROVENANCE_LIVE,
        },
        # Negative values
        {
            "capability_id": f"organ:{theater_id}",
            "state": "effective",
            "detail": {
                "saved_ms": -4.5,
                "elapsed_ms": -1.0,
                "tokens_saved": -10,
                "usd_saved": -0.02,
            },
            "provenance": PROVENANCE_LIVE,
        },
        # Boolean values (must not be treated as numeric 1)
        {
            "capability_id": f"organ:{theater_id}",
            "state": "effective",
            "detail": {
                "saved_ms": True,
                "elapsed_ms": True,
                "tokens_saved": True,
                "usd_saved": True,
            },
            "provenance": PROVENANCE_LIVE,
        },
        # Non-finite values (NaN / Infinity)
        {
            "capability_id": f"organ:{theater_id}",
            "state": "effective",
            "detail": {
                "saved_ms": float("nan"),
                "elapsed_ms": math.inf,
                "tokens_saved": float("nan"),
                "usd_saved": float("-inf"),
            },
            "provenance": PROVENANCE_LIVE,
        },
    ]
    with ledger_path.open("a", encoding="utf-8") as fh:
        for evt in theater_events:
            fh.write(json.dumps(evt) + "\n")

    report = run_organ_activation_audit(
        repo_root=repo,
        strict=True,
        require_effective_work=True,
        include_downstream_init=False,
    )
    assert report["ok"] is False
    assert report["exit_code"] != 0
    theater_organ = _organ_by_id(report, theater_id)
    assert theater_organ["verdict"] == "INEFFECTIVE_SHELFWARE"
    stats = report["effective_work_gate"]["per_organ"][theater_id]
    assert stats["invoked"] == 1
    assert stats["effective"] == len(theater_events)
    assert stats["effective_with_benefit"] == 0
    assert stats["passed"] is False


def test_summarize_both_schemas_corrupt_lines_and_missing_ledger(tmp_path: Path) -> None:
    # Missing ledger: returns zero counts and creates no files.
    empty_ops = tmp_path / "missing_ops"
    missing_summary = summarize_organ_effective_work(
        empty_ops,
        organ_ids=["organ_a", "organ_b"],
    )
    assert missing_summary["ledger_exists"] is False
    assert missing_summary["total_records"] == 0
    assert missing_summary["live_records"] == 0
    assert missing_summary["corrupt_lines"] == 0
    assert not empty_ops.exists()
    assert not (empty_ops / "capability_ledger.jsonl").exists()

    # Populated ledger exercising Schema A, Schema B, synthetic provenance, and corrupt lines.
    repo = tmp_path / "schema_repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = ops_dir / "capability_ledger.jsonl"

    # Schema A: emit_capability_ledger_event (canonical id + organ: prefix)
    emit_capability_ledger_event(
        ledger_path,
        capability_id="organ_a",
        state="invoked",
        kind="organ",
        detail={"note": "schema_a_invoked"},
        provenance=PROVENANCE_LIVE,
    )
    emit_capability_ledger_event(
        ledger_path,
        capability_id="organ:organ_a",
        state="effective",
        kind="organ",
        detail={"saved_ms": 15.25, "tokens_saved": 40, "usd_saved": 0.005},
        provenance=PROVENANCE_LIVE,
    )
    # Synthetic event must be counted in total_records but excluded from live_records.
    emit_capability_ledger_event(
        ledger_path,
        capability_id="organ:organ_a",
        state="invoked",
        kind="organ",
        detail={"note": "synthetic"},
        provenance=PROVENANCE_SYNTHETIC,
    )

    # Schema B: record_capability_event (stage + provenance dict with alias benefit keys)
    record_capability_event(
        repo,
        stage="invoked",
        capability_id="organ_b",
        execution_id="exec-b-1",
        provenance={"source": PROVENANCE_LIVE},
    )
    record_capability_event(
        repo,
        stage="effective",
        capability_id="organ:organ_b",
        execution_id="exec-b-1",
        provenance={
            "source": PROVENANCE_LIVE,
            "elapsed_ms": 7.5,
            "saved_tokens": 250,
            "cost_saved_usd": 0.02,
        },
    )
    record_capability_event(
        repo,
        stage="effective",
        capability_id="organ_b",
        execution_id="exec-b-2",
        provenance={"source": PROVENANCE_LIVE, "saved_usd": 0.03},
    )

    # Append blank lines, malformed JSON, and non-dict JSON lines.
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write("\n")
        fh.write("   \n")
        fh.write("{not valid json\n")
        fh.write("[1, 2]\n")
        fh.write('"str"\n')

    summary = summarize_organ_effective_work(
        ops_dir,
        organ_ids=["organ_a", "organ_b"],
    )
    assert summary["ledger_exists"] is True
    assert summary["corrupt_lines"] == 3
    assert summary["total_records"] == 6
    assert summary["live_records"] == 5
    assert set(summary["passing_organs"]) == {"organ_a", "organ_b"}
    assert summary["failing_organs"] == []

    a = summary["per_organ"]["organ_a"]
    assert a["invoked"] == 1
    assert a["effective"] == 1
    assert a["effective_with_benefit"] == 1
    assert a["measured_benefit"]["saved_ms"] == pytest.approx(15.25)
    assert a["measured_benefit"]["tokens_saved"] == 40
    assert a["measured_benefit"]["usd_saved"] == pytest.approx(0.005)
    assert a["passed"] is True

    b = summary["per_organ"]["organ_b"]
    assert b["invoked"] == 1
    assert b["effective"] == 2
    assert b["effective_with_benefit"] == 2
    assert "elapsed_ms" not in b["measured_benefit"]
    assert b["measured_benefit"]["tokens_saved"] == 250
    assert b["measured_benefit"]["usd_saved"] == pytest.approx(0.05)
    assert b["passed"] is True


def test_default_audit_is_read_only_and_wave_history_is_append_only(
    tmp_path: Path,
) -> None:
    repo = _init_temp_repo(tmp_path, "wave_history_repo")
    ops_dir = repo / ".ops"
    history_path = ops_dir / "consolidation" / "organ_effectiveness_history.jsonl"
    ledger_path = ops_dir / "capability_ledger.jsonl"

    report = run_organ_activation_audit(
        repo_root=repo,
        strict=False,
        include_downstream_init=False,
    )
    # Default read-only audit must not create ledger or history files.
    assert not history_path.exists()
    assert not ledger_path.exists()

    written_path_1 = record_organ_effectiveness_wave(
        ops_dir,
        report,
        wave_id="w-test-1",
    )
    assert written_path_1 == history_path
    assert history_path.is_file()
    lines_after_wave_1 = [
        json.loads(line)
        for line in history_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    organ_count = len(report["organs"])
    assert len(lines_after_wave_1) == organ_count

    written_path_2 = record_organ_effectiveness_wave(
        ops_dir,
        report,
        wave_id="w-test-2",
    )
    assert written_path_2 == history_path
    lines_after_wave_2 = [
        json.loads(line)
        for line in history_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines_after_wave_2) == organ_count * 2

    required_keys = {
        "schema_version",
        "wave_id",
        "timestamp_utc",
        "organ_id",
        "invoked",
        "effective",
        "measured_benefit",
        "verdict",
    }
    required_benefit_keys = {"saved_ms", "tokens_saved", "usd_saved"}
    seen_waves: set[str] = set()
    for row in lines_after_wave_2:
        assert required_keys.issubset(row.keys())
        assert isinstance(row["measured_benefit"], dict)
        assert required_benefit_keys.issubset(row["measured_benefit"].keys())
        seen_waves.add(row["wave_id"])
    assert seen_waves == {"w-test-1", "w-test-2"}


def test_holdout_dogfood_exposes_cost_without_claiming_static_savings(tmp_path: Path) -> None:
    from fractalpus.organ_probes.holdout_arena_shift_budgets import dogfood_holdout_arena_shift_budgets

    result = dogfood_holdout_arena_shift_budgets(tmp_path, REPO_ROOT, _load_shipped_config())
    assert result["ok"] is True
    assert result["elapsed_ms"] > 0
    assert result["evidence"]["dirty_contamination_hits"] > 0
    assert {"saved_ms", "tokens_saved", "usd_saved"}.isdisjoint(result)


def test_cli_dogfood_reports_smoke_success_without_fabricating_savings() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.organ_activation_audit",
            "--verify-effective-dogfood",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=240,  # Windows full-tree AST scan in subpackage_wiring_coverage takes ~73s (total ~108s)
        check=False,
    )
    # The bundled probes exercise real code, but have no measured savings baseline.
    assert proc.returncode == 1, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["exit_code"] == 1
    assert payload["dogfood_failures"] == []
    core_organs = payload["core_organs"]
    assert set(payload["unverified_organs"]) == set(core_organs)
    assert "holdout_arena_shift_budgets" in core_organs
    gate = payload["audit_report"]["effective_work_gate"]
    assert gate["passed"] is False
    for oid in core_organs:
        result = payload["dogfood_results"][oid]
        assert result["ok"] is True
        assert result["elapsed_ms"] > 0
        assert result["measured_benefit"] == {}
        stats = gate["per_organ"][oid]
        assert stats["invoked"] > 0
        assert stats["effective"] == stats["effective_with_benefit"] == 0


def _is_subprocess_argv_node(
    target: ast.AST,
    parents: dict[ast.AST, ast.AST],
) -> bool:
    parent = parents.get(target)
    if not isinstance(parent, ast.Call):
        return False
    func = parent.func
    if isinstance(func, ast.Attribute) and func.attr in {
        "run",
        "Popen",
        "call",
        "check_call",
        "check_output",
    }:
        if parent.args and parent.args[0] is target:
            return True
    return False


def _assigned_name(
    target: ast.AST,
    parents: dict[ast.AST, ast.AST],
) -> str | None:
    parent = parents.get(target)
    if isinstance(parent, ast.Assign) and len(parent.targets) == 1:
        t = parent.targets[0]
        if isinstance(t, ast.Name):
            return t.id
    if isinstance(parent, ast.AnnAssign) and isinstance(parent.target, ast.Name):
        return parent.target.id
    return None


def test_organ_probes_ast_anti_fossilization() -> None:
    probes_dir = REPO_ROOT / "fractalpus" / "organ_probes"
    py_files = sorted(probes_dir.glob("*.py"))
    assert py_files, f"No Python files found under {probes_dir}"

    allowed_names = {
        "VERDICTS",
        "FAILING_VERDICTS",
        "_DISABLED_MODES",
        "__all__",
    }
    violations: list[str] = []

    for py_file in py_files:
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
        parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent

        for node in ast.walk(tree):
            if not isinstance(node, (ast.Tuple, ast.List)):
                continue
            if len(node.elts) < 3:
                continue
            if not all(
                isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                for elt in node.elts
            ):
                continue
            name = _assigned_name(node, parents)
            if name in allowed_names:
                continue
            if _is_subprocess_argv_node(node, parents):
                continue
            # Also allow sets/frozensets wrapped directly? This checks raw list/tuple literals.
            values = [elt.value for elt in node.elts if isinstance(elt, ast.Constant)]
            violations.append(
                f"{py_file.name}:{node.lineno} (name={name!r}): {values!r}"
            )

    assert not violations, (
        "Hardcoded string tuple/list(s) of len>=3 found in fractalpus/organ_probes/:\n"
        + "\n".join(violations)
    )
