from __future__ import annotations

import argparse
import json
import pathlib
import sys
import urllib.error

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import org_bus  # noqa: E402


def _write_valid_done(tmp_path: pathlib.Path, **overrides) -> tuple[pathlib.Path, pathlib.Path]:
    deliv = tmp_path / "deliverable.md"
    deliv.write_text("# Deliverable\n\nVerified.\n", encoding="utf-8")
    payload = {
        "slot": "l3_w8c_org_bus",
        "role": "builder",
        "level": "L3",
        "model": "gemini-helium-low",
        "status": "completed",
        "conversation_id": "conv-123",
        "deliverable_path": str(deliv),
        "completed_utc": "2026-12-19T23:25:00Z",
        "gh_issue_updated": True,
        "summary": "All checks passed.",
        "l3_subagents_count": 1,
    }
    payload.update(overrides)
    done_path = tmp_path / "DONE.json"
    done_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return done_path, deliv


def test_required_done_keys_match_schema() -> None:
    schema_path = REPO_ROOT / "schemas" / "done.schema.json"
    assert schema_path.is_file()
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    expected = {
        "slot",
        "role",
        "level",
        "model",
        "status",
        "conversation_id",
        "deliverable_path",
        "completed_utc",
        "gh_issue_updated",
    }
    assert set(org_bus.STRICT_REQUIRED_DONE_KEYS) == expected
    assert set(schema["required"]) == expected
    assert set(org_bus.REQUIRED_DONE_KEYS) == {
        "slot",
        "status",
        "conversation_id",
        "deliverable_path",
        "completed_utc",
    }


def test_validate_done_accepts_complete_packet(tmp_path: pathlib.Path) -> None:
    done_path, _ = _write_valid_done(tmp_path)
    errs = org_bus.validate_json_packet(done_path, "done", strict=True)
    assert errs == []


@pytest.mark.parametrize(
    "missing_key",
    ["slot", "role", "level", "model", "status", "conversation_id", "deliverable_path", "completed_utc", "gh_issue_updated"],
)
def test_validate_done_rejects_missing_required_key(tmp_path: pathlib.Path, missing_key: str) -> None:
    done_path, _ = _write_valid_done(tmp_path)
    data = json.loads(done_path.read_text(encoding="utf-8"))
    data.pop(missing_key)
    done_path.write_text(json.dumps(data), encoding="utf-8")
    errs = org_bus.validate_json_packet(done_path, "done", strict=True)
    assert f"missing_required_key:{missing_key}" in errs


def test_validate_done_rejects_non_bool_gh_issue_updated(tmp_path: pathlib.Path) -> None:
    done_path, _ = _write_valid_done(tmp_path, gh_issue_updated="true")
    errs = org_bus.validate_json_packet(done_path, "done", strict=True)
    assert "invalid_or_non_bool:gh_issue_updated" in errs


def test_validate_done_legacy_compat(tmp_path: pathlib.Path) -> None:
    done_path, _ = _write_valid_done(tmp_path)
    data = json.loads(done_path.read_text(encoding="utf-8"))
    for k in ("role", "level", "model", "gh_issue_updated"):
        data.pop(k, None)
    done_path.write_text(json.dumps(data), encoding="utf-8")
    assert org_bus.validate_json_packet(done_path, "done") == []
    strict_errs = org_bus.validate_json_packet(done_path, "done", strict=True)
    assert "missing_required_key:role" in strict_errs
    data["schema_version"] = 2
    done_path.write_text(json.dumps(data), encoding="utf-8")
    assert "missing_required_key:role" in org_bus.validate_json_packet(done_path, "done")


def test_get_conv_state_uses_bounded_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_timeouts: list[float] = []

    def fake_call_cs(method: str, payload: dict, *, timeout: float = 30.0) -> dict:
        assert method == "GetConversation"
        seen_timeouts.append(timeout)
        raise urllib.error.URLError("timed out")

    monkeypatch.setenv("FRACTALPUS_CS_STATUS_TIMEOUT_S", "0.5")
    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    state = org_bus.get_conv_state("cid-timeout")
    assert state == "ERR(URLError)"
    assert seen_timeouts == [0.5]


def test_cmd_status_skips_rpc_when_card_has_status(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    card = {
        "conversation_id": "cid-known",
        "slot": "l3_known",
        "level": "L3",
        "role": "builder",
        "model": "gemini-helium-low",
        "status": "completed",
    }
    (shifts_dir / "cid-known.json").write_text(json.dumps(card), encoding="utf-8")

    calls: list[tuple[tuple, dict]] = []

    def tracking_call_cs(*args, **kwargs):
        calls.append((args, kwargs))
        return {}

    monkeypatch.setattr(org_bus, "call_cs", tracking_call_cs)
    args = argparse.Namespace(
        manifest="",
        shifts_dir=str(shifts_dir),
        repo_root="",
        include_retired=False,
        all=False,
        max_age_hours=24.0,
        tree=False,
        json=True,
        ascii=False,
    )
    rc = org_bus.cmd_status(args)
    assert rc == 0
    assert len(calls) == 0, f"call_cs should not be invoked when status is already known, got {calls}"
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1
    assert rows[0]["conversation_id"] == "cid-known"
    assert rows[0]["run_state"] == "completed"


def test_done_schema_enums_match_org_bus_constants() -> None:
    schema_path = REPO_ROOT / "schemas" / "done.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    props = schema["properties"]
    assert set(props["status"]["enum"]) == set(org_bus.VALID_DONE_STATUSES)
    assert set(props["verification_tier"]["enum"]) == set(org_bus.VALID_VERIFICATION_TIERS)
    assert set(props["delegation_mode"]["enum"]) == set(org_bus.VALID_DELEGATION_MODES)


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "not_a_real_status"},
        {"verification_tier": "rumored_verified"},
        {"delegation_mode": "yolo_mode"},
        {"l3_children_count": -1},
        {"l3_subagents_count": -2},
        {"independent_verifier_used": "yes"},
        {"activated_live": "true"},
        {"capability_accounting": [{"new_home": "somewhere"}]},
        {"capability_accounting": [{"removed_capability": "old_thing"}]},
        {"capability_accounting": "not-a-list"},
    ],
)
def test_validate_done_rejects_invalid_enum_and_typed_fields(
    tmp_path: pathlib.Path, overrides: dict
) -> None:
    done_path, _ = _write_valid_done(tmp_path, **overrides)
    errs = org_bus.validate_json_packet(done_path, "done", strict=True)
    assert errs, f"Expected validation error for overrides={overrides!r}"
