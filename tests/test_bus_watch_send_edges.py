"""Behavioral edge-case tests for fractalpus.bus.watch and fractalpus.bus.send hardening."""

from __future__ import annotations

import argparse
import json
import pathlib
from types import SimpleNamespace

import pytest

from fractalpus.bus import send as bus_send
from fractalpus.bus import watch as bus_watch


def test_iter_shift_cards_surfaces_parse_and_type_errors(tmp_path: pathlib.Path) -> None:
    sdir = tmp_path / "shifts"
    sdir.mkdir()
    (sdir / "bad.json").write_text("{not-json", encoding="utf-8")
    (sdir / "list.json").write_text('["not", "an", "object"]', encoding="utf-8")
    (sdir / "good.json").write_text('{"conversation_id": "cid-1", "slot": "s1"}', encoding="utf-8")

    errors: list[dict[str, str]] = []
    cards = bus_watch._iter_shift_cards(sdir, errors=errors)

    assert len(cards) == 1
    assert cards[0]["conversation_id"] == "cid-1"
    assert len(errors) == 2
    assert any("bad.json" in e["path"] for e in errors)
    assert any("list.json" in e["path"] and "list" in e["error"] for e in errors)


def test_watch_parent_cid_rejects_empty_and_control_chars(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for bad_cid in ("", "   ", "parent\nwith\nnewline", "parent\x00nul"):
        args = argparse.Namespace(parent_cid=bad_cid, repo_root="", shifts_dir="")
        rc = bus_watch._watch_parent_cid(args)
        assert rc == 2
        payload = json.loads(capsys.readouterr().out.strip())
        assert payload["event"] == "ERROR"
        assert payload["reason"] == "invalid_parent_cid"


def test_watch_parent_cid_surfaces_parse_and_state_errors(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sdir = tmp_path / "shifts"
    sdir.mkdir()
    (sdir / "corrupt.json").write_text("{broken", encoding="utf-8")
    (sdir / "child.json").write_text(
        json.dumps(
            {
                "conversation_id": "child-1",
                "parent_conversation_id": "parent-1",
                "slot": "s1",
                "active": True,
                "retired": False,
            }
        ),
        encoding="utf-8",
    )

    def _boom(_cid: str) -> str:
        raise RuntimeError("state backend offline")

    fake_bus = SimpleNamespace(
        pcp_engine=SimpleNamespace(resolve_shifts_dir=lambda **_kw: sdir),
        _check_matching_done_sentinel=lambda *_a, **_kw: (False, ""),
        get_conv_state=_boom,
        _detect_delivery_failure=lambda *_a, **_kw: "",
    )
    monkeypatch.setattr(bus_watch, "resolve_org_bus", lambda: fake_bus)

    args = argparse.Namespace(parent_cid="parent-1", repo_root="", shifts_dir=str(sdir))
    rc = bus_watch._watch_parent_cid(args)

    assert rc == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["event"] == "PENDING"
    assert payload["pending"] == ["child-1"]
    assert len(payload["parse_errors"]) == 1
    assert "corrupt.json" in payload["parse_errors"][0]["path"]
    assert len(payload["state_errors"]) == 1
    assert payload["state_errors"][0]["child_cid"] == "child-1"
    assert "state backend offline" in payload["state_errors"][0]["error"]


def test_handle_send_rejects_invalid_ttl_s(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bus_send, "_emit_bus_decision_effect", lambda **_kw: None)
    for bad_ttl in (0, -5, False, True, "30"):
        args = argparse.Namespace(
            to="@l0",
            kind="status",
            ops_dir="",
            payload_json="",
            priority="",
            message="hi",
            msg="",
            from_cid="",
            from_slot="",
            from_role="",
            correlation_id="",
            idempotency_key="",
            ttl_s=bad_ttl,
            wave_complete=False,
        )
        rc = bus_send._handle_send(args)
        assert rc == 2
        payload = json.loads(capsys.readouterr().out.strip())
        assert payload["ok"] is False
        assert "ttl" in payload["error"].lower()


def test_handle_send_rejects_control_chars_in_recipient(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bus_send, "_emit_bus_decision_effect", lambda **_kw: None)
    args = argparse.Namespace(
        to="bad\x00recipient",
        kind="status",
        ops_dir="",
        payload_json="",
        priority="",
        message="hi",
        msg="",
        from_cid="",
        from_slot="",
        from_role="",
        correlation_id="",
        idempotency_key="",
        ttl_s=None,
        wave_complete=False,
    )
    rc = bus_send._handle_send(args)
    assert rc == 2
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["ok"] is False
    assert "control" in payload["error"].lower()


@pytest.mark.parametrize(
    ("receipt", "expected_rc", "expected_ok"),
    [
        ("not-a-dict", 2, False),
        ({"ok": False, "error": "boom"}, 1, False),
        ({"ok": True, "envelope_id": "env-1"}, 0, True),
    ],
)
def test_handle_send_fails_closed_on_non_ok_or_non_dict_receipt(
    receipt: object,
    expected_rc: int,
    expected_ok: bool,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bus_send, "_emit_bus_decision_effect", lambda **_kw: None)
    monkeypatch.setattr("fractalpus.comms.router.send_comms_message", lambda **_kw: receipt)
    args = argparse.Namespace(
        to="@l0",
        kind="status",
        ops_dir="",
        payload_json="",
        priority="",
        message="hi",
        msg="",
        from_cid="",
        from_slot="",
        from_role="",
        correlation_id="",
        idempotency_key="",
        ttl_s=10,
        wave_complete=False,
    )
    rc = bus_send._handle_send(args)
    assert rc == expected_rc
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["ok"] is expected_ok


def test_handle_inbox_rejects_control_chars_in_recipient(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bus_send, "_emit_bus_decision_effect", lambda **_kw: None)
    args = argparse.Namespace(
        inbox_action="list",
        recipient=["valid", "bad\nkey"],
        conversation_id="",
        ops_dir="",
    )
    rc = bus_send._handle_inbox(args)
    assert rc == 2
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["ok"] is False
    assert "control" in payload["error"].lower()
