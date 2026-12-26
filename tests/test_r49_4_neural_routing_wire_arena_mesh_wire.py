"""Integration tests for fractalpus.octopus_mesh.wire_mesh (R49.4 Lane B, #2433).

Zero mocks: exercises real wire_protocol, wire_fleet_bridge, gh_actions_bridge,
and capability_discovery ledger persistence inside pytest tmp_path.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bridges.gh_actions_bridge import DEFAULT_WORKFLOW_REL_PATH
from fractalpus.octopus_mesh.wire_mesh import (
    bridge_ci_event,
    dispatch_wire_frame,
    roundtrip_wire_frame,
)

EXPECTED_ORGANS = ("wire_protocol", "wire_fleet_bridge", "bridges.gh_actions_bridge")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    assert path.exists(), f"Expected JSONL file to exist: {path}"
    rows: list[dict[str, Any]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        obj = json.loads(stripped)
        assert isinstance(obj, dict), f"Line {lineno} in {path} is not a JSON object"
        rows.append(obj)
    return rows


def _read_ledger(repo_root: Path) -> list[dict[str, Any]]:
    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    if not ledger_path.exists():
        return []
    return _read_jsonl(ledger_path)


def test_roundtrip_wire_frame_fwp3_real_encode_decode(tmp_path: Path) -> None:
    state_delta = {"status": "in_review", "priority": "high", "count": 3}
    res = roundtrip_wire_frame(
        {
            "msg_type": "STATUS_UPDATE",
            "entity_id": "issue:42",
            "state_delta": state_delta,
        },
        repo_root=tmp_path,
    )

    assert res["ok"] is True
    assert res["roundtrip_verified"] is True
    assert res["errors"] == []
    assert res["organs_invoked"] == ["wire_protocol"]
    assert isinstance(res["wire_frame"], str)
    assert res["wire_frame"].startswith("!FWP3|STATUS_UPDATE @issue:42 \u03941")

    decoded = res["decoded"]
    assert isinstance(decoded, dict)
    decoded_payload = decoded.get("payload", decoded)
    decoded_state = decoded_payload.get("state", {})
    assert isinstance(decoded_state, dict)
    for k, v in state_delta.items():
        assert decoded_state[k] == v

    ledger = _read_ledger(tmp_path)
    wp_events = [e for e in ledger if e.get("capability_id") == "wire_protocol"]
    stages = {e.get("stage") for e in wp_events}
    assert {"invoked", "executed", "effective"}.issubset(stages)


@pytest.mark.parametrize(
    "case_name,bad_frame",
    [
        ("malformed_header", "NOT_A_WIRE_FRAME garbage"),
        ("unknown_rev", "!FWP3|STATUS_UPDATE @issue:42 \u0394999"),
        ("zero_width_stego", "!FWP3|STATUS_UPDATE @issue:42 \u03941\u200b"),
        (
            "opaque_blob",
            "!FWP3|STATUS_UPDATE @issue:42 \u03941|note=" + ("A" * 48),
        ),
        ("inline_delta_corruption", "!FWP3|STATUS_UPDATE @issue:42 \u03941|brokenpair"),
    ],
)
def test_roundtrip_wire_frame_corrupted_fwp3_fails_closed(
    tmp_path: Path,
    case_name: str,
    bad_frame: str,
) -> None:
    res = roundtrip_wire_frame(
        {
            "msg_type": "STATUS_UPDATE",
            "entity_id": "issue:42",
            "state_delta": {"status": "in_review"},
            "wire_frame": bad_frame,
        },
        repo_root=tmp_path,
    )

    assert res["ok"] is False, f"{case_name}: expected ok=False"
    assert res["roundtrip_verified"] is False, f"{case_name}: expected roundtrip_verified=False"
    assert res["errors"], f"{case_name}: expected non-empty errors"

    ledger = _read_ledger(tmp_path)
    effective_events = [
        e
        for e in ledger
        if e.get("capability_id") == "wire_protocol" and e.get("stage") == "effective"
    ]
    assert effective_events == [], f"{case_name}: must not emit effective ledger event on failure"


def test_dispatch_wire_frame_standing_rule_elimination_and_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cwd_dir = tmp_path / "clean_cwd"
    cwd_dir.mkdir()
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    monkeypatch.chdir(cwd_dir)

    res = dispatch_wire_frame(
        {
            "msg_type": "STATUS_UPDATE",
            "entity_id": "issue:42",
            "state_delta": {"status": "in_review"},
            "prose_text": "Issue 42 moved into in_review and needs reviewer notification.",
            "expected_action": "notify_reviewer_and_sync_board",
            "event_eliminable": True,
        },
        repo_root=repo_root,
    )

    assert res["ok"] is True
    assert res["roundtrip_verified"] is True
    assert res["errors"] == []

    fleet = res["fleet_bridge_result"]
    assert isinstance(fleet, dict)
    assert fleet["zero_token_eliminated"] is True
    assert fleet["wire_tokens"] == 0
    assert fleet["register_used"] == "EVENT_ELIMINATED"
    assert fleet["roundtrip_ok"] is True
    assert fleet["error"] is None

    telemetry_path = repo_root / ".ops" / "wire_shadow_telemetry.jsonl"
    rows = _read_jsonl(telemetry_path)
    assert len(rows) >= 1
    assert rows[-1]["entity_id"] == "issue:42"
    assert rows[-1]["zero_token_eliminated"] is True
    assert rows[-1]["wire_tokens"] == 0

    # Zero .ops/ pollution in cwd
    assert not (cwd_dir / ".ops").exists()


def test_dispatch_wire_frame_with_gh_actions_writes_workflow_and_chains_ledger(
    tmp_path: Path,
) -> None:
    res = dispatch_wire_frame(
        {
            "msg_type": "STATUS_UPDATE",
            "entity_id": "issue:42",
            "state_delta": {"status": "in_review"},
            "expected_action": "notify_reviewer_and_sync_board",
            "event_eliminable": True,
            "bridge": "gh_actions",
            "ci_event": {"write": True},
        },
        repo_root=tmp_path,
    )

    assert res["ok"] is True
    assert res["errors"] == []

    gh = res["gh_bridge_result"]
    assert isinstance(gh, dict)
    assert gh["ok"] is True
    assert gh["validation"]["valid"] is True

    wf_path = tmp_path / DEFAULT_WORKFLOW_REL_PATH
    assert wf_path.exists(), f"Expected workflow file at {wf_path}"
    wf_text = wf_path.read_text(encoding="utf-8")
    assert "jobs:" in wf_text
    assert "fractalpus-guard:" in wf_text

    # Real capability ledger assertions for all 3 organs
    ledger = _read_ledger(tmp_path)
    assert ledger, "Expected non-empty capability_ledger.jsonl"

    seen_exec_ids: set[str] = set()
    for organ in EXPECTED_ORGANS:
        organ_events = [e for e in ledger if e.get("capability_id") == organ]
        invoked = [e for e in organ_events if e.get("stage") == "invoked"]
        executed = [e for e in organ_events if e.get("stage") == "executed"]
        effective = [e for e in organ_events if e.get("stage") == "effective"]

        assert len(invoked) > 0, f"{organ}: expected invoked > 0"
        assert len(executed) > 0, f"{organ}: expected executed > 0"
        assert len(effective) > 0, f"{organ}: expected effective > 0"

        exec_id = invoked[0].get("execution_id")
        assert isinstance(exec_id, str) and exec_id
        assert exec_id not in seen_exec_ids, f"Duplicate execution_id across organs: {exec_id}"
        seen_exec_ids.add(exec_id)

        assert executed[0].get("parent_event_id") == invoked[0].get("event_id"), (
            f"{organ}: executed.parent_event_id must chain to invoked.event_id"
        )
        assert effective[0].get("parent_event_id") == executed[0].get("event_id"), (
            f"{organ}: effective.parent_event_id must chain to executed.event_id"
        )


def test_bridge_ci_event_path_traversal_fails_closed(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    escape_path = tmp_path / "escape.yml"

    res = bridge_ci_event(
        {"write": True, "out_path": "../escape.yml"},
        repo_root=repo_root,
    )

    assert res["ok"] is False
    assert res["errors"]
    assert not escape_path.exists()

    ledger = _read_ledger(repo_root)
    effective_events = [
        e
        for e in ledger
        if e.get("capability_id") == "bridges.gh_actions_bridge" and e.get("stage") == "effective"
    ]
    assert effective_events == []


def test_bridge_ci_event_invalid_yaml_and_secret_literal_fail_closed(tmp_path: Path) -> None:
    bad_yaml = (
        "name: Broken Workflow\n"
        "on:\n"
        "  push:\n"
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    env:\n"
        "\t  BAD_TAB: 1\n"
        "      OPENAI_API_KEY: " + "sk-" + "FAKE1234567890abcdefghij\n"
    )
    res = bridge_ci_event(
        {"workflow_yaml": bad_yaml, "write": False},
        repo_root=tmp_path,
    )

    assert res["ok"] is False
    assert res["errors"]
    assert res["validation"]["valid"] is False

    ledger = _read_ledger(tmp_path)
    effective_events = [
        e
        for e in ledger
        if e.get("capability_id") == "bridges.gh_actions_bridge" and e.get("stage") == "effective"
    ]
    assert effective_events == []


def test_dispatch_wire_frame_repo_root_none_writes_zero_ops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    res = dispatch_wire_frame(
        {
            "msg_type": "STATUS_UPDATE",
            "entity_id": "issue:99",
            "state_delta": {"status": "in_review"},
        },
        repo_root=None,
    )

    assert res["ok"] is True
    assert res["ledger_events"] == []
    assert not (tmp_path / ".ops").exists()


@pytest.mark.parametrize("bad_input", [None, "not-a-dict", 123, ["a", "b"]])
def test_non_dict_inputs_fail_closed(bad_input: Any, tmp_path: Path) -> None:
    for fn in (dispatch_wire_frame, roundtrip_wire_frame, bridge_ci_event):
        res = fn(bad_input, repo_root=tmp_path)  # type: ignore[arg-type]
        assert isinstance(res, dict)
        assert res["ok"] is False
        assert res["errors"]
