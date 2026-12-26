"""Falsify mesh effectiveness claims against a fresh physical ledger per call."""

import json
from pathlib import Path

import pytest

from fractalpus.octopus_mesh import (
    emit_organ_receipt,
    live_probes,
    mesh_status,
    polyglot_onboard,
    quorum_decide,
    release_intelligence,
    route_task,
    wire_dispatch,
)


@pytest.mark.parametrize(
    "case",
    [
        "empty_route",
        "dry_route",
        "missing_root",
        "empty_ballot",
        "missing_target",
        "empty_release",
        "noop",
        "empty_probes",
        "empty_probe_ids",
        "dry_wire_route",
        "dry_release",
        "dry_ballot",
    ],
)
def test_null_work_never_credits_any_child(tmp_path: Path, case: str):
    root = tmp_path / "repo"
    if case != "missing_root":
        root.mkdir()
    if case == "empty_route":
        result = route_task({}, root)
    elif case == "dry_route":
        result = route_task({"dry_run": True, "task": "review"}, root)
    elif case == "missing_root":
        result = route_task({"task": "review"}, root)
    elif case == "empty_ballot":
        result = quorum_decide({}, [], root)
        assert not result["approved"]
    elif case == "missing_target":
        result = polyglot_onboard(tmp_path / "missing", root)
        assert not result["ok"]
        assert not (tmp_path / "missing").exists()
    elif case == "empty_release":
        result = release_intelligence({}, root)
    elif case == "noop":
        result = emit_organ_receipt(root, capability_id="noop")
        assert result["effective"] is False
    elif case in {"empty_probes", "empty_probe_ids"}:
        result = live_probes([] if case == "empty_probes" else {"probe_ids": []}, root)
        assert result["live_probes_result"]["report"]["probes"] == []
        assert result["self_host_dogfood_result"]["mode"] == "skipped"
    elif case == "dry_wire_route":
        result = route_task({
            "task": "review", "dry_run": True,
            "propagate_wire": {"ci_event": {"write": True, "out_path": "test.yml"}},
        }, root)
        assert not (root / "test.yml").exists()
        assert not (root / ".ops" / "wire_shadow_telemetry.jsonl").exists()
    elif case == "dry_release":
        result = release_intelligence({
            "dry_run": True, "exercise_lock": True, "prs": [{"number": 1, "files": ["a.py"]}],
        }, root)
    else:
        result = quorum_decide(
            {"proposal_id": "review", "dry_run": True, "min_voters": 2},
            [
                {"voter_id": "a", "model_family": "gemini", "choice": "APPROVE"},
                {"voter_id": "b", "model_family": "jev", "choice": "APPROVE"},
            ],
            root,
        )

    ledger = root / ".ops" / "capability_ledger.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert {row["stage"] for row in rows} == {"invoked", "executed"}
    assert mesh_status(root)["total_effective"] == 0
    assert not (root / ".ops" / "topology_eval_ledger.jsonl").exists()
    for event in result.get("ledger_events", result.get("events", [])):
        assert event.get("stage") != "effective"
        assert not event.get("effective")


@pytest.mark.parametrize("detail", [None, {}, {"ok": True}, {"dry_run": True}, {"skipped": True}])
def test_requested_credit_without_evidence_is_insufficient(tmp_path: Path, detail):
    receipt = emit_organ_receipt(tmp_path, capability_id="noop", effective=True, detail=detail)
    assert receipt["effective_event_id"] is None
    assert mesh_status(tmp_path)["total_effective"] == 0


def test_dry_wire_dispatch_cannot_write_workflow_or_telemetry(tmp_path: Path):
    result = wire_dispatch({
        "dry_run": True,
        "state_delta": {"status": "merged"},
        "github_actions": {"write": True, "out_path": "ci.yml"},
    }, tmp_path)
    assert result["roundtrip_verified"] is True
    assert result["gh_bridge_result"]["written_result"] is None
    assert not list(tmp_path.iterdir())
