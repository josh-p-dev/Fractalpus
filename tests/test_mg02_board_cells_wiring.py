"""MG02 integration tests for ``fractalpus.gh_board`` and ``fractalpus.board_cells``.

Covers:
1. Live entrypoint execution under ``PYTHONPATH=""``.
2. Direct ``board_cells`` proxy resolution and dynamic ``_common`` import binding.
3. Real ``DecisionEffectV1`` 4-gate operational credit and ``capability_ledger.jsonl`` receipts.
4. LF-only line endings and cellular size invariants (``< 550`` lines).
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import types
from typing import Any

import pytest

from fractalpus import board_cells, gh_board
from fractalpus.board_cells import _common, audit_and_pr, cli, wave_plan
from fractalpus.effective_work import evaluate_decision_effect_gates

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _read_ledger(ops_dir: pathlib.Path) -> list[dict[str, Any]]:
    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.is_file(), f"Expected ledger file at {ledger_path}"
    records: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(json.loads(line))
    return records


def _latest_effective_record(
    records: list[dict[str, Any]],
    producer_id: str,
) -> dict[str, Any]:
    matches = [
        rec
        for rec in records
        if rec.get("organ_id") == producer_id
        and rec.get("event_type") == "effective"
    ]
    assert matches, (
        f"Expected at least one effective ledger record for {producer_id!r}, "
        f"got {[(r.get('organ_id'), r.get('event_type'), r.get('provenance')) for r in records]}"
    )
    return matches[-1]


def _overlapping_plan() -> dict[str, Any]:
    return {
        "repo": "owner/repo",
        "epics": [
            {
                "key": "epic-a",
                "title": "Epic A",
                "labels": ["type:epic", "level:L1"],
                "owned_globs": ["fractalpus/board_cells/*.py"],
            },
            {
                "key": "epic-b",
                "title": "Epic B",
                "labels": ["type:epic", "level:L1"],
                "owned_globs": ["fractalpus/board_cells/wave_plan.py"],
            },
        ],
    }


def test_board_cells_module_self_test_subprocess() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.board_cells", "--self-test"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert "PASS: portable gh_board self-test verified" in proc.stdout


def test_gh_board_module_self_test_subprocess() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.gh_board", "--self-test"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert "PASS:" in proc.stdout


def test_gh_board_main_self_test_direct() -> None:
    assert gh_board.main(["--self-test"]) == 0


def test_set_facade_module_imports_common_when_missing_from_sys_modules() -> None:
    common_key = "fractalpus.board_cells._common"
    orig_common_sys = sys.modules.get(common_key)
    orig_common_cached = board_cells._LOADED_CELLS.get("_common")
    orig_pkg_facade = board_cells.get_facade_module()
    orig_common_facade = _common.get_facade_module()
    dummy = types.ModuleType("dummy_gh_board_facade")

    try:
        sys.modules.pop(common_key, None)
        board_cells._LOADED_CELLS.pop("_common", None)

        board_cells.set_facade_module(dummy)

        imported_common = sys.modules.get(common_key)
        assert imported_common is not None, "_common was not imported into sys.modules"
        assert imported_common.get_facade_module() is dummy
        assert board_cells.get_facade_module() is dummy
    finally:
        if orig_common_sys is not None:
            sys.modules[common_key] = orig_common_sys
            setattr(board_cells, "_common", orig_common_sys)
        else:
            sys.modules.pop(common_key, None)
        if orig_common_cached is not None:
            board_cells._LOADED_CELLS["_common"] = orig_common_cached
        else:
            board_cells._LOADED_CELLS.pop("_common", None)
        _common.set_facade_module(orig_common_facade)
        board_cells.set_facade_module(orig_pkg_facade)


def test_gh_board_facade_resolves_board_cells_symbols_directly() -> None:
    for symbol in (
        "analyze_board_drift",
        "find_epic_glob_overlaps",
        "cmd_audit",
        "validate_wave_plan",
    ):
        assert getattr(gh_board, symbol) is getattr(board_cells, symbol), (
            f"Expected gh_board.{symbol} to be identical to board_cells.{symbol}"
        )

    assert callable(gh_board.main)
    assert board_cells.main is cli.main
    assert gh_board.main(["--self-test"]) == 0


def test_discover_cell_names_excludes_dunder_entrypoints() -> None:
    names = board_cells.discover_cell_names(include_private=True)
    assert "__main__" not in names
    assert "__init__" not in names
    assert "cli" in names
    assert "_common" in names


def test_audit_drift_receipt_earns_four_gate_live_credit(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tmp_ops = tmp_path / "ops"
    tmp_ops.mkdir()
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_ops))

    issues = [
        {
            "number": 42,
            "title": "Issue left open after PR merge",
            "body": "Parent Epic: #1",
            "labels": [{"name": "type:bug"}, {"name": "level:L2"}],
            "state": "OPEN",
            "createdAt": "2026-12-20T00:00:00Z",
            "updatedAt": "2026-12-20T00:00:00Z",
        }
    ]
    merged_prs = [
        {
            "number": 101,
            "title": "Fix #42",
            "body": "Closes #42",
            "mergedAt": "2026-12-21T00:00:00Z",
            "closingIssuesReferences": [{"number": 42}],
        }
    ]

    def _fake_run_gh(args: list[str], **kwargs: Any) -> str:
        assert "-R" not in args or args[args.index("-R") + 1] == "owner/repo"
        if args[:2] == ["issue", "list"]:
            return json.dumps(issues)
        if args[:2] == ["pr", "list"] and "open" in args:
            return json.dumps([])
        if args[:2] == ["pr", "list"] and "merged" in args:
            return json.dumps(merged_prs)
        if args[:2] == ["api", "graphql"]:
            return json.dumps({"data": {"repository": {}}})
        raise AssertionError(f"Unexpected gh command: {args!r}")

    monkeypatch.setattr(_common, "run_gh", _fake_run_gh)
    monkeypatch.setattr(audit_and_pr, "run_gh", _fake_run_gh)
    facade = board_cells.get_facade_module()
    if facade is not None:
        monkeypatch.setattr(facade, "run_gh", _fake_run_gh, raising=False)

    rc = cli.main(["audit", "-R", "owner/repo", "--ops-dir", str(tmp_ops), "--strict", "--json"])
    assert rc == 1

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["strict_failed"] is True
    assert payload["summary"]["by_severity"]["P0"] >= 1

    records = _read_ledger(tmp_ops)
    rec = _latest_effective_record(records, "fractalpus.board_cells.drift_analysis")
    assert rec["provenance"] == "live_execution"
    assert isinstance(rec["provenance"], str)

    gate_eval = evaluate_decision_effect_gates(rec)
    assert gate_eval["effective_state"] == "EFFECTIVE"
    assert gate_eval["operational_credit"] == 1.0
    assert gate_eval["downgraded"] is False
    assert len(gate_eval["gates"]) == 4
    assert all(gate_eval["gates"].values()), gate_eval


def test_wave_plan_overlap_receipt_live_vs_dry_run(tmp_path: pathlib.Path) -> None:
    plan = _overlapping_plan()

    tmp_ops_live = tmp_path / "ops_live"
    tmp_ops_live.mkdir()
    errs = wave_plan.validate_wave_plan(plan, check_disjoint=True, ops_dir=tmp_ops_live)
    assert any("Owned glob overlap detected" in e for e in errs), errs

    live_records = _read_ledger(tmp_ops_live)
    live_matches = [r for r in live_records if r.get("organ_id") == "fractalpus.board_cells.glob_overlap"]
    assert live_matches, live_records
    live_rec = live_matches[-1]
    assert live_rec["provenance"] == "live_execution"
    assert isinstance(live_rec["provenance"], str)
    assert live_rec["detail"]["decision_contract"]["consumer_id"] == "fractalpus.board_cells.wave_plan"
    assert live_rec["detail"]["decision_contract"]["flag_gated"] is True

    live_eval = evaluate_decision_effect_gates(live_rec)
    assert live_eval["gates"]["default_on_activation"] is False
    assert live_eval["effective_state"] == "INVOKED"
    assert live_eval["operational_credit"] == 0.0

    tmp_ops_apply = tmp_path / "ops_apply"
    tmp_ops_apply.mkdir()
    with pytest.raises(ValueError, match="Owned glob overlap detected"):
        wave_plan.apply_wave_plan(
            plan,
            repo="owner/repo",
            check_disjoint=True,
            ops_dir=tmp_ops_apply,
        )
    apply_matches = [
        r for r in _read_ledger(tmp_ops_apply)
        if r.get("organ_id") == "fractalpus.board_cells.glob_overlap"
    ]
    assert apply_matches
    apply_rec = apply_matches[-1]
    apply_eval = evaluate_decision_effect_gates(apply_rec)
    assert apply_eval["gates"]["default_on_activation"] is False
    assert apply_eval["effective_state"] == "INVOKED"
    assert apply_eval["operational_credit"] == 0.0

    tmp_ops_dry = tmp_path / "ops_dry"
    tmp_ops_dry.mkdir()
    dry_errs = wave_plan.validate_wave_plan(
        plan,
        check_disjoint=True,
        dry_run=True,
        ops_dir=tmp_ops_dry,
    )
    assert any("Owned glob overlap detected" in e for e in dry_errs), dry_errs

    dry_records = _read_ledger(tmp_ops_dry)
    dry_matches = [r for r in dry_records if r.get("organ_id") == "fractalpus.board_cells.glob_overlap"]
    assert dry_matches, dry_records
    dry_rec = dry_matches[-1]
    assert dry_rec["provenance"] == "dry_run"
    assert isinstance(dry_rec["provenance"], str)

    dry_eval = evaluate_decision_effect_gates(dry_rec)
    assert dry_eval["gates"]["default_on_activation"] is False
    assert dry_eval["effective_state"] == "INVOKED"
    assert dry_eval["operational_credit"] == 0.0


def test_emit_board_decision_receipt_fail_open_and_provenance_validation(
    tmp_path: pathlib.Path,
) -> None:
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x", encoding="utf-8")

    result = _common.emit_board_decision_receipt(
        producer_id="fractalpus.board_cells.drift_analysis",
        consumer_id="fractalpus.board_cells.audit_and_pr",
        activation_mechanism="fractalpus.board_cells.audit_and_pr:cmd_audit",
        behavioral_delta={"changed": True, "receipt_id": "fail-open-check"},
        provenance="live_execution",
        ops_dir=blocker,
    )
    assert result is None or result.get("emitted") is False

    for bad_prov in ("bogus_provenance", "", {"source": "live_execution"}):
        with pytest.raises(ValueError, match="Invalid provenance"):
            _common.emit_board_decision_receipt(
                producer_id="fractalpus.board_cells.drift_analysis",
                consumer_id="fractalpus.board_cells.audit_and_pr",
                activation_mechanism="fractalpus.board_cells.audit_and_pr:cmd_audit",
                behavioral_delta={"changed": True, "receipt_id": "bad-prov-check"},
                provenance=bad_prov,  # type: ignore[arg-type]
                ops_dir=tmp_path,
            )


def test_board_cells_lf_endings_and_size_invariants() -> None:
    targets = [REPO_ROOT / "fractalpus" / "gh_board.py"]
    targets.extend(sorted((REPO_ROOT / "fractalpus" / "board_cells").glob("*.py")))
    assert len(targets) >= 2

    for path in targets:
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"CRLF detected in {path}"
        line_count = len(raw.decode("utf-8").splitlines())
        assert line_count < 550, f"{path} has {line_count} lines (limit < 550)"


def test_cold_import_audit_and_pr_subprocesses() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    for stmt in (
        "import fractalpus.board_cells.audit_and_pr",
        "from fractalpus.board_cells import cmd_audit",
    ):
        proc = subprocess.run(
            [sys.executable, "-c", stmt],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        assert proc.returncode == 0, f"stmt={stmt!r} stderr={proc.stderr!r} stdout={proc.stdout!r}"


def test_facade_single_instance_unity_and_star_export() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    scripts_first = (
        "import scripts.gh_board as sgb, fractalpus.gh_board as fgb; "
        "assert fgb is sgb; "
        "ns = {}; exec('from fractalpus.gh_board import *', ns); "
        "assert 'cmd_audit' in ns and 'validate_wave_plan' in ns and 'analyze_board_drift' in ns"
    )
    fractalpus_first = (
        "import fractalpus.gh_board as fgb, scripts.gh_board as sgb; "
        "assert fgb is sgb; "
        "called = []; fgb.cmd_board = lambda args: (called.append(True) or 0); "
        "assert fgb.main(['board']) == 0 and called == [True]; "
        "ns = {}; exec('from fractalpus.gh_board import *', ns); "
        "assert 'cmd_audit' in ns and 'validate_wave_plan' in ns and 'analyze_board_drift' in ns"
    )
    for code in (scripts_first, fractalpus_first):
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"


def test_clean_audit_cli_dispatch_invoked_only_and_forwards_ops_dir(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    default_ops = tmp_path / "default_ops"
    other_ops = tmp_path / "other_ops"
    default_ops.mkdir()
    other_ops.mkdir()
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(default_ops))

    def _fake_clean_run_gh(args: list[str], **kwargs: Any) -> str:
        if args[:2] == ["issue", "list"]:
            return json.dumps([])
        if args[:2] == ["pr", "list"]:
            return json.dumps([])
        if args[:2] == ["api", "graphql"]:
            return json.dumps({"data": {"repository": {}}})
        raise AssertionError(f"Unexpected gh command: {args!r}")

    monkeypatch.setattr(_common, "run_gh", _fake_clean_run_gh)
    monkeypatch.setattr(audit_and_pr, "run_gh", _fake_clean_run_gh)
    facade = board_cells.get_facade_module()
    if facade is not None:
        monkeypatch.setattr(facade, "run_gh", _fake_clean_run_gh, raising=False)

    rc = cli.main(["audit", "-R", "owner/repo", "--ops-dir", str(other_ops), "--json"])
    assert rc == 0
    capsys.readouterr()

    assert not (default_ops / "capability_ledger.jsonl").exists()
    records = _read_ledger(other_ops)
    assert records
    assert not any(r.get("event_type") == "effective" for r in records), records
    cli_records = [
        r for r in records
        if r.get("detail", {}).get("decision_contract", {}).get("consumer_id") == "fractalpus.board_cells.cli"
    ]
    assert cli_records
    assert cli_records[-1]["event_type"] == "invoked"
    cli_eval = evaluate_decision_effect_gates(cli_records[-1])
    assert cli_eval["operational_credit"] == 0.0


def test_apply_plan_overlap_exit_one_not_marked_crashed(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tmp_ops = tmp_path / "ops_plan"
    tmp_ops.mkdir()
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_ops))
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(_overlapping_plan()), encoding="utf-8")

    rc = cli.main(["apply-plan", "--file", str(plan_file), "--check-disjoint", "--dry-run"])
    assert rc == 1
    capsys.readouterr()

    records = _read_ledger(tmp_ops)
    cli_records = [
        r for r in records
        if r.get("detail", {}).get("decision_contract", {}).get("consumer_id") == "fractalpus.board_cells.cli"
    ]
    assert cli_records
    assert cli_records[-1]["detail"]["decision_effect"]["crashed"] is False


def test_pr_closes_include_closed_counts_closed_sub_issues_as_changed(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tmp_ops = tmp_path / "ops_pr"
    tmp_ops.mkdir()
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_ops))

    def _fake_fetch_subissues(repo: str, issue: int, *, recursive: bool = True) -> dict[str, Any]:
        return {
            "issue": issue,
            "sub_issues": [{"number": 102, "state": "CLOSED"}],
        }

    facade = board_cells.get_facade_module()
    if facade is not None:
        monkeypatch.setattr(facade, "fetch_issue_subissues", _fake_fetch_subissues, raising=False)
        monkeypatch.setattr(facade, "resolve_repo", lambda r="": "owner/repo", raising=False)

    rc = cli.main(["pr-closes", "-R", "owner/repo", "--issue", "100", "--include-closed"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Closes #100" in out and "Closes #102" in out

    records = _read_ledger(tmp_ops)
    pr_records = [r for r in records if r.get("organ_id") == "fractalpus.board_cells.graphql_fetch"]
    assert pr_records
    assert pr_records[-1]["detail"]["decision_effect"]["behavioral_delta"]["changed"] is True
