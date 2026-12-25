"""Unit tests for v2.1.5 org_bus runtime & resilience deliverables."""

from __future__ import annotations

import argparse
import email.utils
import importlib
import json
import pathlib
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_resilience_mod = sys.modules.get("fractalpus.infra.resilience")
if _resilience_mod is not None:
    _resilience_file = getattr(_resilience_mod, "__file__", None)
    if _resilience_file is not None and not pathlib.Path(_resilience_file).resolve().is_relative_to(REPO_ROOT.resolve()):
        for _mod_name in ("fractalpus", "fractalpus.infra", "fractalpus.infra.resilience", "org_bus"):
            if _mod_name in sys.modules:
                importlib.reload(sys.modules[_mod_name])

import org_bus  # noqa: E402
from fractalpus.infra import resilience  # noqa: E402


# ---------------------------------------------------------------------------
# 1. F-1: Durable Bus Inbox Consumption & CLI
# ---------------------------------------------------------------------------


def _write_inbox_msg(inbox_dir: pathlib.Path, cid: str, name: str, msg: str, status: str = "queued") -> pathlib.Path:
    inbox_dir.mkdir(parents=True, exist_ok=True)
    p = inbox_dir / f"{cid}_{name}.json"
    p.write_text(
        json.dumps({"conversation_id": cid, "message": msg, "status": status}),
        encoding="utf-8",
    )
    return p


def test_consume_unread_inbox_ack_false_leaves_unread(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    cid = "11111111-1111-4111-8111-111111111111"
    msg_path = _write_inbox_msg(ops_dir / "bus_inbox", cid, "001", "hello")

    items = org_bus.consume_unread_inbox(cid, ops_dir=ops_dir, ack=False)
    assert len(items) == 1
    assert items[0]["message"] == "hello"

    persisted = json.loads(msg_path.read_text(encoding="utf-8"))
    assert persisted["status"] == "queued"
    assert "delivered_utc" not in persisted


def test_consume_unread_inbox_ack_true_marks_delivered(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    cid = "22222222-2222-4222-8222-222222222222"
    msg_path = _write_inbox_msg(ops_dir / "bus_inbox", cid, "001", "wake up")

    items = org_bus.consume_unread_inbox(cid, ops_dir=ops_dir, ack=True)
    assert len(items) == 1
    assert items[0]["message"] == "wake up"

    persisted = json.loads(msg_path.read_text(encoding="utf-8"))
    assert persisted["status"] == "delivered"
    assert persisted.get("delivered_utc")

    # Second call should see 0 unread messages
    assert org_bus.consume_unread_inbox(cid, ops_dir=ops_dir, ack=True) == []


def test_cmd_inbox_cli_json_and_ack(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    inbox_dir = tmp_path / "bus_inbox"
    cid = "33333333-3333-4333-8333-333333333333"
    _write_inbox_msg(inbox_dir, cid, "001", "ping")

    rc = org_bus.cmd_inbox(argparse.Namespace(conversation_id=cid, ack=False, inbox_dir=str(inbox_dir)))
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["conversation_id"] == cid
    assert out["count"] == 1
    assert out["acked"] is False

    rc2 = org_bus.cmd_inbox(argparse.Namespace(conversation_id=cid, ack=True, inbox_dir=str(inbox_dir)))
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["count"] == 1
    assert out2["acked"] is True


# ---------------------------------------------------------------------------
# 2. #1446: Central Shift-Card Mirror
# ---------------------------------------------------------------------------


def test_index_shift_card_to_central_dir_mirrors_unless_opted_out(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary_root = tmp_path / "primary"
    central_shifts = primary_root / ".ops" / "shifts"
    custom_shifts = tmp_path / "custom_shifts"
    custom_shifts.mkdir(parents=True)

    monkeypatch.setattr(org_bus, "_resolve_primary_repo_root", lambda _ws: primary_root)
    monkeypatch.setattr(
        org_bus.config_loader,
        "load_config",
        lambda _root: {},
    )
    monkeypatch.setattr(
        org_bus.config_loader,
        "resolve_paths",
        lambda _root, cfg=None: {"shifts_dir": str(central_shifts)},
    )

    cid = "44444444-4444-4444-8444-444444444444"
    card = {"conversation_id": cid, "slot": "l3-test"}
    local_card = custom_shifts / f"{cid}.json"
    local_card.write_text(json.dumps(card), encoding="utf-8")

    # Even with explicit_shifts_dir, central mirror is written when no_central_index=False
    written = org_bus._index_shift_card_to_central_dir(
        card,
        [local_card],
        ws_root=tmp_path,
        explicit_shifts_dir=str(custom_shifts),
        no_central_index=False,
    )
    central_card = central_shifts / f"{cid}.json"
    assert central_card.is_file()
    assert len(written) == 2

    # When no_central_index=True, central mirror is skipped
    central_card.unlink()
    written_opt_out = org_bus._index_shift_card_to_central_dir(
        card,
        [local_card],
        ws_root=tmp_path,
        explicit_shifts_dir=str(custom_shifts),
        no_central_index=True,
    )
    assert not central_card.exists()
    assert written_opt_out == [local_card]


# ---------------------------------------------------------------------------
# 3. F-6 & F-16: Atomic `cmd_done` & Deliverable-Aware Validation
# ---------------------------------------------------------------------------


def test_cmd_done_writes_atomic_utf8_no_bom_and_updates_shift_card(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)
    cid = "55555555-5555-4555-8555-555555555555"
    slot = "l3-done-test"

    deliv = tmp_path / "deliverable.md"
    deliv.write_text("# Deliverable\nAll good.\n", encoding="utf-8")

    shift_card = shifts_dir / f"{cid}.json"
    shift_card.write_text(
        json.dumps({"conversation_id": cid, "slot": slot, "level": "L3", "role": "builder", "model": "helium"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(org_bus, "_resolve_shifts_dir_for_manifest", lambda _m, repo_root="": shifts_dir)
    monkeypatch.setattr(org_bus, "_best_effort_gh_lifecycle_transition", lambda *a, **kw: None)

    done_path = tmp_path / "out" / "DONE.json"
    args = argparse.Namespace(
        slot=slot,
        cid=cid,
        out=str(done_path),
        file="",
        deliverable=str(deliv),
        status="done",
        verify_cmd="pytest -q",
        verify_exit_code=0,
        tests_passed=3,
        tests_failed=0,
        expected_deliverable=[str(deliv)],
        no_change_justified=False,
        no_change_rationale="",
        gh_issue_updated=False,
        pr_url="",
        commit_sha="",
        repo_root=str(tmp_path),
    )
    rc = org_bus.cmd_done(args)
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["valid"] is True

    raw_bytes = done_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8 without BOM
    done_data = json.loads(raw_bytes.decode("utf-8"))
    assert done_data["schema_version"] == "1.0"
    assert done_data["conversation_id"] == cid
    assert done_data["deliverable_sha256"]
    assert done_data["verification"]["tests_passed"] == 3

    updated_card = json.loads(shift_card.read_text(encoding="utf-8"))
    assert updated_card["status"] == "completed"
    assert updated_card["done_sentinel"] == str(done_path)
    assert updated_card.get("completed_utc")


def test_validate_json_packet_fails_on_missing_expected_deliverables(tmp_path: pathlib.Path) -> None:
    deliv = tmp_path / "present.md"
    deliv.write_text("ok", encoding="utf-8")
    missing = tmp_path / "missing_file.py"

    done_path = tmp_path / "DONE.json"
    base_payload = {
        "schema_version": "1.0",
        "conversation_id": "66666666-6666-4666-8666-666666666666",
        "parent_conversation_id": "",
        "slot": "l3-f16",
        "level": "L3",
        "role": "builder",
        "model": "helium",
        "status": "done",
        "deliverable_path": str(deliv),
        "deliverable_sha256": "abc",
        "completed_utc": datetime.now(timezone.utc).isoformat(),
        "verification": {"command": "pytest", "exit_code": 0, "tests_passed": 5, "tests_failed": 0},
        "gh_issue_updated": False,
        "expected_deliverables": [str(missing)],
    }
    done_path.write_text(json.dumps(base_payload), encoding="utf-8")

    errs = org_bus.validate_json_packet(done_path, "done", strict=True)
    assert any("expected_deliverable" in e or "missing" in e for e in errs)

    # With no_change_justified=True and rationale, it should pass
    base_payload["no_change_justified"] = True
    base_payload["no_change_rationale"] = "Verified existing implementation already satisfies contract."
    done_path.write_text(json.dumps(base_payload), encoding="utf-8")
    errs_justified = org_bus.validate_json_packet(done_path, "done", strict=True)
    assert errs_justified == []


# ---------------------------------------------------------------------------
# 4. F-10: Automatic GitHub Lifecycle Hooks (Fail-Soft)
# ---------------------------------------------------------------------------


def test_best_effort_gh_lifecycle_transition_fail_soft(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(org_bus.config_loader, "load_config", lambda _r: {"github": {"repo": "org/repo"}})

    def fake_run_fail(*_a, **_kw):
        return subprocess.CompletedProcess(args=["gh"], returncode=1, stdout="", stderr="offline")

    monkeypatch.setattr(subprocess, "run", fake_run_fail)
    warn = org_bus._best_effort_gh_lifecycle_transition(tmp_path, "#1446", "status:in-review")
    assert warn is not None
    assert "status:in-review" in warn
    assert "offline" in warn


# ---------------------------------------------------------------------------
# 5. F-12 & F-14: Model Provenance, Backpressure & Sniper Cap
# ---------------------------------------------------------------------------


def test_conversation_service_error_and_resilience_retry_after() -> None:
    err = org_bus.ConversationServiceError("rate limited", status_code=429, retry_after_s=12.5)
    assert err.status_code == 429
    assert err.retry_after_s == 12.5
    assert resilience._extract_status_code(err) == 429
    assert resilience._extract_retry_after(err) == 12.5

    # HTTP-date Retry-After parsing
    future = datetime.now(timezone.utc) + timedelta(seconds=30)
    http_date = email.utils.format_datetime(future)

    class _FakeExc(Exception):
        def __init__(self, headers):
            self.headers = headers

    parsed = resilience._extract_retry_after(_FakeExc({"Retry-After": http_date}))
    assert parsed is not None
    assert 15.0 <= parsed <= 35.0


def test_cs_backpressure_persistence(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    assert org_bus.check_cs_backpressure(ops_dir=ops_dir) == 0.0

    state = org_bus.record_cs_backpressure(status_code=429, retry_after_s=20.0, ops_dir=ops_dir)
    assert state["status_code"] == 429
    remaining = org_bus.check_cs_backpressure(ops_dir=ops_dir)
    assert 15.0 <= remaining <= 20.5


def test_max_sniper_files_is_ten() -> None:
    assert org_bus.MAX_SNIPER_FILES == 10
    ten_files = [f"f{i}.py" for i in range(10)]
    assert org_bus.validate_sniper_scope(ten_files) == ten_files
    with pytest.raises(ValueError):
        org_bus.validate_sniper_scope([*ten_files, "f10.py"])


def test_default_sniper_max_files_is_ten() -> None:
    assert org_bus.DEFAULT_SNIPER_MAX_FILES == 10
