"""Unit and live-entrypoint behavioral tests for Lossless Shift-Handoff Fidelity Verifier (#5764)."""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
from datetime import datetime, timezone

from fractalpus import epistemic
from fractalpus.bus.handoff_verifier import verify_shift_handoff
from fractalpus.commands import discover_commands
from fractalpus.epistemic.handoff_fidelity_verifier import (
    HandoffFidelityReceipt,
    verify_handoff_fidelity,
)

OUTGOING_PARENT_CID = "11111111-1111-4111-8111-111111111111"
INCOMING_PARENT_CID = "22222222-2222-4222-8222-222222222222"
CHILD_CID_A = "aaaa1111-1111-4111-8111-111111111111"
CHILD_CID_B = "bbbb2222-2222-4222-8222-222222222222"


def _base_outgoing_state() -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "parent_cid": OUTGOING_PARENT_CID,
        "active_epics": [5759, {"number": 5760, "status": "open"}],
        "open_prs": [5763, "https://github.com/josh-p-dev/Fractalpus/pull/5764"],
        "active_children": [CHILD_CID_A, CHILD_CID_B],
        "cid_bindings": {
            CHILD_CID_A: OUTGOING_PARENT_CID,
            CHILD_CID_B: OUTGOING_PARENT_CID,
        },
        "founder_invariants": [
            "Zero secrets in git",
            "Honesty Ladder receipts required",
        ],
        "context_budget": {"status": "healthy", "ok": True},
    }


def _base_incoming_state() -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "parent_cid": INCOMING_PARENT_CID,
        "previous_parent_cid": OUTGOING_PARENT_CID,
        "active_epics": ["#5759", "#5760"],
        "open_prs": ["#5763", "#5764"],
        "active_children": [CHILD_CID_A, CHILD_CID_B],
        "cid_bindings": {
            CHILD_CID_A: INCOMING_PARENT_CID,
            CHILD_CID_B: INCOMING_PARENT_CID,
        },
        "founder_invariants": [
            "Zero secrets in git",
            "Honesty Ladder receipts required",
        ],
    }


def test_lazy_epistemic_export_resolves_verifier() -> None:
    mod = epistemic.handoff_fidelity_verifier
    assert mod.verify_handoff_fidelity is verify_handoff_fidelity
    assert epistemic.verify_handoff_fidelity is verify_handoff_fidelity
    assert epistemic.HandoffFidelityReceipt is HandoffFidelityReceipt


def test_clean_handoff_passes_with_dict_and_json_files(tmp_path: pathlib.Path) -> None:
    outgoing = _base_outgoing_state()
    incoming = _base_incoming_state()

    receipt = verify_handoff_fidelity(outgoing, incoming)
    assert receipt.passed is True
    assert receipt.status == "PASS"
    assert receipt.dropped_epics == []
    assert receipt.dropped_prs == []
    assert receipt.stale_parent_cids == []
    assert receipt.missing_invariants == []
    assert receipt.findings == []
    payload = receipt.to_dict()
    assert payload["passed"] is True
    assert payload["status"] == "PASS"

    out_file = tmp_path / "SHIFT_HANDOFF.json"
    in_file = tmp_path / "SHIFT_HANDOFF_ARRIVAL.json"
    out_file.write_text(json.dumps(outgoing), encoding="utf-8")
    in_file.write_text(json.dumps(incoming), encoding="utf-8")

    file_receipt = verify_handoff_fidelity(out_file, in_file)
    assert file_receipt.passed is True
    assert file_receipt.status == "PASS"
    assert file_receipt.outgoing_source == str(out_file)
    assert file_receipt.incoming_source == str(in_file)


def test_dropped_epic_detected() -> None:
    outgoing = _base_outgoing_state()
    incoming = _base_incoming_state()
    incoming["active_epics"] = ["#5759"]

    receipt = verify_handoff_fidelity(outgoing, incoming)
    assert receipt.passed is False
    assert receipt.status == "DRIFT"
    assert receipt.dropped_epics == ["#5760"]
    assert any(f.category == "dropped_epic" and f.item == "#5760" for f in receipt.findings)


def test_dropped_open_pr_detected() -> None:
    outgoing = _base_outgoing_state()
    incoming = _base_incoming_state()
    incoming["open_prs"] = ["#5763"]

    receipt = verify_handoff_fidelity(outgoing, incoming)
    assert receipt.passed is False
    assert receipt.status == "DRIFT"
    assert receipt.dropped_prs == ["#5764"]
    assert any(f.category == "dropped_pr" and f.item == "#5764" for f in receipt.findings)


def test_stale_parent_cid_and_missing_binding_detected() -> None:
    outgoing = _base_outgoing_state()
    incoming = _base_incoming_state()
    incoming["cid_bindings"] = {
        CHILD_CID_A: OUTGOING_PARENT_CID,  # stale pointer to retired Shift N parent
    }
    incoming["active_children"] = [CHILD_CID_A]  # CHILD_CID_B dropped

    receipt = verify_handoff_fidelity(outgoing, incoming)
    assert receipt.passed is False
    assert receipt.status == "DRIFT"
    by_child = {item["child_cid"]: item for item in receipt.stale_parent_cids}
    assert by_child[CHILD_CID_A]["reason"] == "stale_retired_parent_cid"
    assert by_child[CHILD_CID_A]["observed_parent_cid"] == OUTGOING_PARENT_CID
    assert by_child[CHILD_CID_A]["expected_parent_cid"] == INCOMING_PARENT_CID
    assert by_child[CHILD_CID_B]["reason"] == "missing_child_binding"


def test_missing_founder_invariant_detected() -> None:
    outgoing = _base_outgoing_state()
    incoming = _base_incoming_state()
    incoming["founder_invariants"] = ["Zero secrets in git"]

    receipt = verify_handoff_fidelity(outgoing, incoming)
    assert receipt.passed is False
    assert receipt.status == "DRIFT"
    assert receipt.missing_invariants == ["Honesty Ladder receipts required"]
    assert any(f.category == "missing_invariant" for f in receipt.findings)


def test_missing_file_fails_closed(tmp_path: pathlib.Path) -> None:
    receipt = verify_handoff_fidelity(
        tmp_path / "missing_out.json",
        tmp_path / "missing_in.json",
    )
    assert receipt.passed is False
    assert receipt.status == "DRIFT"
    assert len(receipt.findings) == 2
    assert all(f.category == "load_error" for f in receipt.findings)


def _seed_live_repo(tmp_path: pathlib.Path, *, init_git: bool = False) -> pathlib.Path:
    repo = tmp_path / "fidelity_repo"
    ops = repo / ".ops"
    shifts = ops / "shifts"
    shifts.mkdir(parents=True, exist_ok=True)

    (ops / "MISSION.json").write_text(
        json.dumps(
            {
                "status": "active",
                "superseded_by": None,
                "scope_repo": "fidelity_repo",
                "goal": "Verify lossless handoff fidelity via live seam",
            }
        ),
        encoding="utf-8",
    )
    (ops / "CURRENT.md").write_text("# Current Shift\n- Active EM-2 verification\n", encoding="utf-8")

    for cid in (CHILD_CID_A, CHILD_CID_B):
        (shifts / f"{cid}.json").write_text(
            json.dumps({"conversation_id": cid, "level": "L1", "status": "active"}),
            encoding="utf-8",
        )

    (shifts / "SHIFT_HANDOFF.json").write_text(
        json.dumps(_base_outgoing_state(), indent=2),
        encoding="utf-8",
    )
    (shifts / "SHIFT_HANDOFF.md").write_text(
        f"# Shift Handoff\n- {CHILD_CID_A}\n- {CHILD_CID_B}\n",
        encoding="utf-8",
    )

    if init_git:
        subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=str(repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test User"],
            cwd=str(repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "seed clean handoff repo"],
            cwd=str(repo),
            check=True,
            capture_output=True,
        )

    return repo


def _clean_git(_repo_root: pathlib.Path) -> tuple[int, str, str]:
    return 0, "", ""


def test_live_bus_handoff_verifier_consumes_fidelity_check(tmp_path: pathlib.Path) -> None:
    repo = _seed_live_repo(tmp_path)

    # Clean arrival state passes all 6 checks and attaches fidelity_receipt.
    clean_report = verify_shift_handoff(
        repo_root=repo,
        incoming_handoff=_base_incoming_state(),
        git_status_fn=_clean_git,
        now_utc=datetime.now(timezone.utc),
    )
    assert clean_report.ready is True
    assert clean_report.failing_checks == []
    assert clean_report.fidelity_receipt is not None
    assert clean_report.fidelity_receipt.status == "PASS"
    assert clean_report.to_dict()["fidelity_receipt"]["passed"] is True

    # Drifted arrival state (dropped PR + stale parent CID) fails closed.
    drifted = _base_incoming_state()
    drifted["open_prs"] = ["#5763"]
    drifted["cid_bindings"] = {
        CHILD_CID_A: OUTGOING_PARENT_CID,
        CHILD_CID_B: INCOMING_PARENT_CID,
    }
    drifted_report = verify_shift_handoff(
        repo_root=repo,
        incoming_handoff=drifted,
        git_status_fn=_clean_git,
        now_utc=datetime.now(timezone.utc),
    )
    assert drifted_report.ready is False
    assert "shift_handoff_fidelity" in drifted_report.failing_checks
    assert drifted_report.fidelity_receipt is not None
    assert drifted_report.fidelity_receipt.status == "DRIFT"
    assert drifted_report.fidelity_receipt.dropped_prs == ["#5764"]
    assert len(drifted_report.fidelity_receipt.stale_parent_cids) == 1


def test_live_cli_handoff_verify_entrypoint_blocks_on_arrival_drift(
    tmp_path: pathlib.Path, capsys
) -> None:
    repo = _seed_live_repo(tmp_path, init_git=True)
    arrival_path = repo / ".ops" / "shifts" / "SHIFT_HANDOFF_ARRIVAL.json"

    # Seed clean arrival state and commit so git checkout is clean.
    arrival_path.write_text(json.dumps(_base_incoming_state(), indent=2), encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "add clean arrival handoff"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )

    specs = discover_commands()
    spec = specs["handoff-verify"]
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    ns_ok = parser.parse_args(["handoff-verify", "--repo-root", str(repo), "--json"])
    assert ns_ok.func(ns_ok) == 0
    payload_ok = json.loads(capsys.readouterr().out)
    assert payload_ok["ready"] is True
    assert payload_ok["fidelity_receipt"]["status"] == "PASS"

    # Mutate arrival state to drop an invariant and commit so only fidelity fails.
    drifted = _base_incoming_state()
    drifted["founder_invariants"] = ["Zero secrets in git"]
    arrival_path.write_text(json.dumps(drifted, indent=2), encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "introduce arrival invariant drift"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )

    ns_fail = parser.parse_args(["handoff-verify", "--repo-root", str(repo), "--json"])
    assert ns_fail.func(ns_fail) == 1
    payload_fail = json.loads(capsys.readouterr().out)
    assert payload_fail["ready"] is False
    assert payload_fail["failing_checks"] == ["shift_handoff_fidelity"]
    assert payload_fail["fidelity_receipt"]["status"] == "DRIFT"
    assert payload_fail["fidelity_receipt"]["missing_invariants"] == [
        "Honesty Ladder receipts required"
    ]
