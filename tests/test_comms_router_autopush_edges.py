"""Behavioral edge tests for fail-closed validation in comms router and auto_push."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.comms.auto_push import _parse_non_negative_int, handle_auto_push_event
from fractalpus.comms.envelope import EnvelopeKind, EnvelopePriority, make_envelope
from fractalpus.comms.router import (
    _extract_status_code_from_result,
    route_envelope,
    send_comms_message,
)


@pytest.mark.parametrize(
    ("result", "error_text", "expected"),
    [
        ({"http_status": 429}, "", 429),
        ({"status_code": 503}, "", 503),
        ({"status": 100}, "", 100),
        ({"code": 599}, "", 599),
        ({"status": True}, "", None),
        ({"status": False}, "", None),
        ({"status": math.nan}, "", None),
        ({"status": math.inf}, "", None),
        ({"status": -math.inf}, "", None),
        ({"status": 99}, "", None),
        ({"status": 600}, "", None),
        ({"status": -200}, "", None),
        ({}, "HTTP 502 Bad Gateway", 502),
        ({}, "status=099 invalid", None),
        ({}, "status=700 invalid", None),
    ],
)
def test_extract_status_code_strict_bounds_and_types(
    result: Any, error_text: str, expected: int | None
) -> None:
    assert _extract_status_code_from_result(result, error_text) == expected


@pytest.mark.parametrize(
    "bad_value",
    [True, False, 0, -1, math.nan, math.inf, -math.inf, 1.5, "5"],
)
def test_route_envelope_rejects_invalid_milestone_batch_size(
    tmp_path: Path, bad_value: Any
) -> None:
    env = make_envelope(
        to="@l0",
        kind=EnvelopeKind.PROGRESS,
        priority=EnvelopePriority.DIGEST,
        message="tick",
    )
    with pytest.raises(ValueError, match="milestone_batch_size"):
        route_envelope(env, ops_dir=tmp_path, milestone_batch_size=bad_value)


@pytest.mark.parametrize(
    "bad_ttl",
    [True, False, 0, -10, math.nan, math.inf, -math.inf, 2.5, "10"],
)
def test_send_comms_message_rejects_invalid_ttl_s(
    tmp_path: Path, bad_ttl: Any
) -> None:
    with pytest.raises(ValueError, match="ttl_s"):
        send_comms_message(
            to="@parent",
            kind=EnvelopeKind.DONE,
            message="done",
            ttl_s=bad_ttl,
            ops_dir=tmp_path,
        )


def test_route_envelope_spools_unresolved_recipient_without_silent_drop(
    tmp_path: Path,
) -> None:
    env = make_envelope(
        to="cid-nonexistent-6595",
        kind=EnvelopeKind.BLOCKED,
        priority=EnvelopePriority.URGENT,
        message="need help",
    )
    res = route_envelope(
        env,
        ops_dir=tmp_path,
        transport=lambda _cid, _text, _env: {"ok": True, "transport": "fake"},
    )
    assert res["ok"] is True
    assert res["pushed_count"] == 0
    assert res["spooled_count"] == 1
    assert res["delivery_state"] == "spooled_inbox"


def test_route_envelope_spools_on_non_bool_ok_from_transport(tmp_path: Path) -> None:
    dir_path = tmp_path / "bus_directory.json"
    dir_path.write_text(
        json.dumps(
            {
                "entries": {
                    "cid-worker-1": {
                        "conversation_id": "cid-worker-1",
                        "logical_key": "@parent",
                        "role": "l2",
                        "status": "active",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    env = make_envelope(
        to="cid-worker-1",
        kind=EnvelopeKind.BLOCKED,
        priority=EnvelopePriority.URGENT,
        message="blocked",
    )
    res = route_envelope(
        env,
        ops_dir=tmp_path,
        transport=lambda _cid, _text, _env: {"ok": 1, "transport": "truthy_int"},
    )
    assert res["ok"] is True
    assert res["pushed_count"] == 0
    assert res["spooled_count"] == 1
    assert res["delivery_state"] == "spooled_inbox"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 0),
        (True, 0),
        (False, 0),
        (-1, 0),
        (-100, 0),
        (math.nan, 0),
        (math.inf, 0),
        (-math.inf, 0),
        (1.5, 0),
        ("abc", 0),
        ("-5", 0),
        (0, 0),
        (3, 3),
        ("7", 7),
        (4.0, 4),
    ],
)
def test_parse_non_negative_int_rejects_bad_values(raw: Any, expected: int) -> None:
    assert _parse_non_negative_int(raw, default=0) == expected


@pytest.mark.parametrize(
    "corrupt_stop_count",
    [True, -5, "not_a_number", float("inf")],
)
def test_auto_push_stop_silence_sanitizes_corrupt_stop_count(
    tmp_path: Path, corrupt_stop_count: Any
) -> None:
    cid = "cid-corrupt-6595"
    silence_dir = tmp_path / "comms_silence"
    silence_dir.mkdir(parents=True, exist_ok=True)
    marker_path = silence_dir / f"{cid}.json"
    marker_path.write_text(
        json.dumps({"stop_count": corrupt_stop_count, "first_seen_utc": "2026-01-01T00:00:00Z"}),
        encoding="utf-8",
    )

    ws = tmp_path / "ws"
    ws.mkdir()
    res = handle_auto_push_event(
        {
            "hook_event_name": "Stop",
            "conversation_id": cid,
            "cwd": str(ws),
        },
        ops_dir=tmp_path,
        push_heartbeat_alert_on_stop=False,
    )
    assert res["ok"] is True
    assert res["triggered"] is True
    saved = json.loads(marker_path.read_text(encoding="utf-8"))
    assert saved["stop_count"] == 1
