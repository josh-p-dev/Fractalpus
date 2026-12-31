"""Behavioral hardening tests for multi-repo autopilot hub routing & playbooks (#6274)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.autopilot.multi_repo_hub import (
    MultiRepoAutopilotHub,
    enroll_repo,
    resolve_repo_scoped_parent_cid,
    unenroll_repo,
)
from fractalpus.autopilot.multi_repo_playbooks import (
    FleetConcurrencyGovernor,
    run_fleet_playbooks,
    run_repo_playbooks,
)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_resolve_parent_cid_rejects_cross_repo_bus_directory_mapping(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    # @l0 mapping in repo_a points to a CID bound to repo_b.
    _write_json(
        repo_a / ".ops" / "bus_directory.json",
        {"@l0": {"cid": "foreign-l0-cid", "repo_root": str(repo_b)}},
    )
    assert resolve_repo_scoped_parent_cid(repo_a) == ""


def test_resolve_parent_cid_accepts_matching_repo_bus_directory_mapping(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()

    _write_json(
        repo_a / ".ops" / "bus_directory.json",
        {"@l0": {"cid": "local-l0-cid", "repo_root": str(repo_a)}},
    )
    assert resolve_repo_scoped_parent_cid(repo_a) == "local-l0-cid"


@pytest.mark.parametrize("bad_repo_dir", ["", "   ", "\t\n"])
def test_enroll_repo_rejects_blank_path(tmp_path: Path, bad_repo_dir: str) -> None:
    with pytest.raises(ValueError, match="non-empty"):
        enroll_repo(bad_repo_dir, hub_dir=tmp_path / "hub")


def test_hub_run_once_emits_backpressure_observability_and_prunes_fault_streaks(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub"
    repo_ok = tmp_path / "repo_ok"
    repo_fail = tmp_path / "repo_fail"
    repo_ok.mkdir()
    repo_fail.mkdir()

    enroll_repo(repo_ok, interval=0.05, hub_dir=hub_dir)
    enroll_repo(repo_fail, interval=0.05, hub_dir=hub_dir)

    def _tick(repo_dir: Path, _entry: dict) -> dict:
        if repo_dir.resolve() == repo_fail.resolve():
            raise RuntimeError("boom")
        return {"status": "running"}

    hub = MultiRepoAutopilotHub(
        hub_dir=hub_dir,
        tick_fn=_tick,
        enable_rsi_flywheel=False,
        enable_cross_repo_smartscript_sync=False,
        use_adaptive_scheduler=False,
    )

    receipts = hub.run_once()
    by_name = {Path(r["repo_dir"]).name: r for r in receipts}

    assert by_name["repo_ok"]["backoff_active"] is False
    assert by_name["repo_ok"]["fault_streak"] == 0
    assert by_name["repo_ok"]["next_delay_s"] == pytest.approx(0.05)

    assert by_name["repo_fail"]["backoff_active"] is True
    assert by_name["repo_fail"]["fault_streak"] == 1
    assert by_name["repo_fail"]["next_delay_s"] == pytest.approx(0.1)

    # Unenrolling repo_fail must prune its cached fault streak.
    unenroll_repo(repo_fail, hub_dir=hub_dir)
    hub.run_once()
    assert len(hub._repo_fault_streaks) == 0


def test_run_repo_playbooks_rejects_non_mapping_playbook_spec(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    res = run_repo_playbooks(
        repo,
        playbooks=("pr_triage",),
        context={"playbook_spec": ["not", "a", "mapping"]},
    )
    assert res["ok"] is False
    assert "mapping" in res["errors"]["playbook_spec"]
    assert res["results"] == {}


def test_run_repo_playbooks_rejects_cross_repo_playbook_spec(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    res = run_repo_playbooks(
        repo_a,
        playbooks=("pr_triage",),
        context={"playbook_spec": {"repo_dir": str(repo_b), "name": "demo"}},
    )
    assert res["ok"] is False
    assert "cross-repo" in res["errors"]["playbook_spec"]
    assert res["results"] == {}


def test_run_fleet_playbooks_reports_backpressure_active(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    # Unconstrained headroom -> backpressure_active is False.
    gov_free = FleetConcurrencyGovernor(
        ram_probe=lambda: 8192.0,
        cpu_probe=lambda: 10.0,
    )
    free_res = run_fleet_playbooks(
        [repo],
        playbooks=("pr_triage",),
        dry_run=True,
        governor=gov_free,
    )
    assert free_res["backpressure_active"] is False

    # High CPU watermark -> backpressure_active is True.
    gov_hot = FleetConcurrencyGovernor(
        ram_probe=lambda: 8192.0,
        cpu_probe=lambda: 99.0,
    )
    hot_res = run_fleet_playbooks(
        [repo],
        playbooks=("pr_triage",),
        dry_run=True,
        governor=gov_hot,
    )
    assert hot_res["backpressure_active"] is True
