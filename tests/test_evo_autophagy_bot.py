"""Behavioral tests for #2097 Active Sleep-Time Consolidation & Entropy-Reaper PR Bot."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess

from fractalpus.autophagy.entropy_reaper_bot import (
    ReaperFinding,
    ReaperPlan,
    compute_test_churn_to_catch_ratios,
    detect_dead_compatibility_shims,
    detect_obsolete_scars,
    detect_ssot_constant_drifts,
    run_entropy_reaper_bot,
)
from fractalpus.commands import discover_commands
from fractalpus.commands.autophagy_bot_cmd import COMMAND_SPEC, cmd_autophagy_bot, register_parser
from fractalpus.consolidation.autophagy import _COMMIT_SENTINEL


def test_churn_to_catch_ratio_from_mocked_git_log(tmp_path: Path) -> None:
    log_text = "\n".join(
        [
            f"{_COMMIT_SENTINEL}aaa111\x1frefactor: rename helper",
            "12\t4\ttests/test_brittle.py",
            f"{_COMMIT_SENTINEL}aaa222\x1fchore: tidy formatting",
            "8\t2\ttests/test_brittle.py",
            f"{_COMMIT_SENTINEL}aaa333\x1fdocs: update comments",
            "5\t5\ttests/test_brittle.py",
            f"{_COMMIT_SENTINEL}bbb111\x1ffix: prevent crash on empty input",
            "10\t1\ttests/test_real_bug.py",
        ]
    )
    metrics = compute_test_churn_to_catch_ratios(tmp_path, git_log_output=log_text)
    by_path = {m["path"]: m for m in metrics}
    assert by_path["tests/test_brittle.py"]["churn_commits"] == 3
    assert by_path["tests/test_brittle.py"]["bugfix_commits"] == 0
    assert by_path["tests/test_brittle.py"]["churn_to_catch_ratio"] == 3.0
    assert by_path["tests/test_real_bug.py"]["bugfix_commits"] == 1
    assert by_path["tests/test_real_bug.py"]["churn_to_catch_ratio"] == 0.0


def test_churn_to_catch_ratio_handles_non_git_temp_dir(tmp_path: Path) -> None:
    metrics = compute_test_churn_to_catch_ratios(tmp_path)
    assert metrics == []


def test_detect_dead_compatibility_shims(tmp_path: Path) -> None:
    pkg = tmp_path / "fractalpus" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "legacy_compat_shim.py").write_text(
        '"""Deprecated shim for old callers."""\nOLD_FLAG = True\n',
        encoding="utf-8",
    )
    (pkg / "active_compat_shim.py").write_text(
        '"""Compatibility shim still imported."""\nACTIVE_FLAG = True\n',
        encoding="utf-8",
    )
    (pkg / "consumer.py").write_text(
        "from fractalpus.demo.active_compat_shim import ACTIVE_FLAG\n",
        encoding="utf-8",
    )

    findings = detect_dead_compatibility_shims(tmp_path)
    paths = [f.path for f in findings]
    assert "fractalpus/demo/legacy_compat_shim.py" in paths
    assert "fractalpus/demo/active_compat_shim.py" not in paths
    assert all(isinstance(f, ReaperFinding) and f.estimated_lines_removed >= 2 for f in findings)


def test_detect_ssot_constant_drifts(tmp_path: Path) -> None:
    src = tmp_path / "pkg"
    src.mkdir()
    (src / "config.py").write_text(
        'ENDPOINT = "https://api.service.example.io/v2/reaper"\n',
        encoding="utf-8",
    )
    (src / "client.py").write_text(
        'ENDPOINT = "https://api.service.example.io/v2/reaper"\n',
        encoding="utf-8",
    )

    findings = detect_ssot_constant_drifts(tmp_path, min_files=2)
    assert len(findings) >= 1
    assert findings[0].category == "ssot_drift"
    assert "api.service.example.io" in findings[0].summary


def test_detect_obsolete_scars(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    scars = [
        {
            "scar_id": "scar-expired-01",
            "status": "active",
            "expires_utc": "2020-01-01T00:00:00Z",
            "globs": [],
        },
        {
            "scar_id": "scar-missing-file-02",
            "status": "active",
            "expires_utc": "2099-01-01T00:00:00Z",
            "globs": ["deleted/module.py"],
        },
        {
            "scar_id": "scar-still-valid-03",
            "status": "active",
            "expires_utc": "2099-01-01T00:00:00Z",
            "globs": ["alive.py"],
        },
    ]
    (tmp_path / "alive.py").write_text("x = 1\n", encoding="utf-8")
    (ops / "graveyard.jsonl").write_text(
        "\n".join(json.dumps(s) for s in scars) + "\n",
        encoding="utf-8",
    )

    findings = detect_obsolete_scars(
        tmp_path,
        ops_dir=ops,
        now_utc=datetime(2026, 6, 1, tzinfo=timezone.utc),
    )
    found_ids = {f.metadata["scar_id"] for f in findings}
    assert "scar-expired-01" in found_ids
    assert "scar-missing-file-02" in found_ids
    assert "scar-still-valid-03" not in found_ids


def test_run_entropy_reaper_bot_unkeyed_deterministic_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    (tmp_path / "old_compat_shim.py").write_text(
        '"""Compatibility shim."""\nX = 1\n',
        encoding="utf-8",
    )

    plan = run_entropy_reaper_bot(tmp_path, dry_run=True, open_pr=False)
    assert isinstance(plan, ReaperPlan)
    assert plan.dry_run is True
    assert plan.triage_mode == "deterministic_fallback"
    assert plan.jev_receipt["status"] == "skipped_no_api_key"
    assert plan.receipt_sha256
    assert len(plan.findings) >= 1
    assert plan.findings[0].priority_rank == 1


def test_run_entropy_reaper_bot_blocks_open_pr_on_dirty_tree(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    subprocess.run(["git", "init"], cwd=str(tmp_path), check=True, capture_output=True)
    (tmp_path / "dirty_shim.py").write_text(
        '"""Compatibility shim."""\nX = 1\n',
        encoding="utf-8",
    )

    plan = run_entropy_reaper_bot(tmp_path, dry_run=False, open_pr=True)
    assert plan.pr_receipt["requested"] is True
    assert plan.pr_receipt["opened"] is False
    assert plan.pr_receipt["dirty_tree_blocked"] is True
    assert plan.pr_receipt["reason"] == "blocked_dirty_working_tree"


def test_cli_cell_registration_and_json_output(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    registry = discover_commands()
    assert "autophagy-bot" in registry
    assert COMMAND_SPEC.name == "autophagy-bot"

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    register_parser(sub)
    args = parser.parse_args(["autophagy-bot", "--repo", str(tmp_path), "--dry-run", "--json"])
    rc = cmd_autophagy_bot(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["triage_mode"] == "deterministic_fallback"
