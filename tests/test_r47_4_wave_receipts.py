"""Observe the compiler's validated ledger records at the persistence boundary."""

import json
import os
from pathlib import Path
from typing import Any

import pytest

from fractalpus.architect import ast_conflict_cones, wave_compiler
from fractalpus.architect.__main__ import main
from fractalpus.smartscripts import recorder


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    records = []

    def capture(path, payload):
        if payload.get("capability_id") == "architect.wave_compile":
            records.append(payload)
        return True

    monkeypatch.setattr(recorder, "atomic_append_jsonl", capture)
    return records


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "module.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    "targets", [None, [], ["missing99999.py"]], ids=["empty", "none-selected", "missing"]
)
def test_no_real_sources_get_invocation_only(tmp_path, targets, events):
    if targets is not None:
        # Neither an explicit empty selection nor a typo should trigger discovery.
        (tmp_path / "unselected.py").write_text("value = 1\n", encoding="utf-8")
    report = wave_compiler.compile_parallel_wave(tmp_path, target_files=targets)

    assert [event["state"] for event in events] == ["invoked"]
    assert report["file_count"] == report["lane_count"] == 0
    assert not report["capability_ledger_receipt"].get("effective_event_id")


def test_invalid_granularity_gets_no_credit(repo, events):
    with pytest.raises(ValueError, match="granularity"):
        wave_compiler.compile_parallel_wave(repo, granularity="invalid")
    assert events == []


def test_dry_run_plans_real_work_without_writes_or_credit(repo, events):
    output = repo / "artifacts"
    report = wave_compiler.compile_parallel_wave(
        repo, dry_run=True, output_dir=output, board_plan_out=output / "extra.json"
    )
    assert report["lane_count"] > 0
    assert not output.exists()
    assert events == []
    assert not report["capability_ledger_receipt"].get("effective_event_id")


@pytest.mark.parametrize(
    "failed_artifact",
    [".md", "board_apply_plan.json", "bus_launch_manifest.json", "wave_compile_report.json"],
)
def test_failed_artifact_write_never_earns_credit(repo, events, monkeypatch, failed_artifact):
    replace = os.replace

    def fail_selected_write(src, dst, **kwargs):
        if Path(dst).name.endswith(failed_artifact):
            raise OSError("injected artifact failure")
        return replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", fail_selected_write)
    with pytest.raises(OSError, match="injected artifact failure"):
        wave_compiler.compile_parallel_wave(repo, output_dir=repo / "artifacts")
    assert [event["state"] for event in events] == ["invoked"]


@pytest.mark.parametrize("option", ["--board-plan-out", "--bus-manifest-out"])
def test_cli_extra_destination_failure_never_earns_credit(repo, events, capsys, option):
    # The file module.py cannot be a directory, even on a privileged test runner.
    destination = repo / "module.py" / "blocked.json"
    status = main(["wave-compile", str(repo), option, str(destination), "--json"])
    assert status == 2
    error = json.loads(capsys.readouterr().out)
    assert error["ok"] is False
    assert "module.py" in error["error"]
    assert [event["state"] for event in events] == ["invoked"]


def test_cone_failure_blocks_dispatch_and_credit(repo, events, monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError("cone analysis unavailable")

    monkeypatch.setattr(ast_conflict_cones, "compute_conflict_cones", unavailable)
    report = wave_compiler.compile_parallel_wave(repo)

    assert report["lane_count"] > 0
    audit = report["stage2_cone_audit"]
    assert audit["safe_for_parallel_dispatch"] is False
    assert audit["overall_risk_band"] in {"high", "unknown"}
    assert [event["state"] for event in events] == ["invoked"]
    assert not report["capability_ledger_receipt"].get("effective_event_id")


def test_success_earns_one_linked_receipt(repo, events):
    report = wave_compiler.compile_parallel_wave(repo, output_dir=repo / "artifacts")

    assert [event["state"] for event in events] == ["invoked", "effective"]
    invoked, effective = events
    assert effective["execution_id"] == invoked["execution_id"] != ""
    assert effective["parent_event_id"] == invoked["event_id"]
    assert effective["detail"]["file_count"] == 1
    assert effective["detail"]["lane_count"] == report["lane_count"] > 0
    assert report["capability_ledger_receipt"]["effective_event_id"] == effective["event_id"]
    assert (repo / "artifacts" / "wave_compile_report.json").is_file()
