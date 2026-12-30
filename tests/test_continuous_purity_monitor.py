"""Comprehensive behavioral tests for ContinuousPurityMonitor & gh-purity-mon CLI."""

from __future__ import annotations

import argparse
import dataclasses
import json
from pathlib import Path

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands import discover_commands, register_all_commands
from fractalpus.ghost_hands.continuous_purity_monitor import (
    GENESIS_PREV_HASH,
    INPUT_PURITY_EXIT_CODE,
    ContinuousPurityMonitor,
    PurityReceipt,
    monitor_stream_file,
    sanitize_privacy_text,
    verify_chain,
    verify_chain_file,
)


def _fake_secret() -> str:
    prefix = "s" + "k"
    return f"{prefix}-testsecret1234567890abcd"


def _fake_win_user_path() -> str:
    return "C:" + "\\Us" + "ers\\alice\\captures\\seat1.png"


def _fake_mac_user_path() -> str:
    return "/" + "Users" + "/alice/captures/seat1.png"


def _fake_linux_user_path() -> str:
    return "/" + "home" + "/alice/captures/seat1.png"


def _write_jsonl(path: Path, items: list[dict[str, object]]) -> Path:
    lines = [json.dumps(item, sort_keys=True) for item in items]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return path


def test_receipt_chain_valid_and_tamper_detection() -> None:
    mon = ContinuousPurityMonitor(verification_level="unit_verified")
    mon.record_focus_sample("seat-1", "sess-a", hwnd=101, pid=4200, title="App A", is_baseline=True)
    mon.record_action("seat-1", "sess-a", "mouse_click", backend="sendinput", command="click 10 20")
    mon.record_action("seat-2", "sess-b", "key_press", backend="sendinput", command="press Enter")
    mon.record_focus_sample("seat-1", "sess-a", hwnd=101, pid=4200, title="App A")

    receipts = mon.receipts()
    assert len(receipts) == 4
    assert receipts[0].prev_hash == GENESIS_PREV_HASH
    assert receipts[0].seq == 1
    assert receipts[3].seq == 4

    valid = verify_chain(receipts)
    assert valid.ok is True
    assert valid.exit_code == 0
    assert valid.receipt_count == 4
    assert valid.broken_at_seq is None

    # 1) Payload mutation fails verify_chain
    mutated_payload = list(receipts)
    mutated_payload[1] = dataclasses.replace(mutated_payload[1], payload_summary="action=tampered")
    res_payload = verify_chain(mutated_payload)
    assert res_payload.ok is False
    assert res_payload.exit_code == INPUT_PURITY_EXIT_CODE
    assert res_payload.broken_at_seq == 2

    # 2) Broken prev_hash fails verify_chain
    broken_prev = list(receipts)
    broken_prev[2] = dataclasses.replace(broken_prev[2], prev_hash="0" * 64)
    res_prev = verify_chain(broken_prev)
    assert res_prev.ok is False
    assert res_prev.exit_code == INPUT_PURITY_EXIT_CODE
    assert res_prev.broken_at_seq == 3

    # 3) Sequence gap fails verify_chain
    seq_gap = list(receipts)
    seq_gap[1] = dataclasses.replace(seq_gap[1], seq=9)
    res_gap = verify_chain(seq_gap)
    assert res_gap.ok is False
    assert res_gap.exit_code == INPUT_PURITY_EXIT_CODE
    assert res_gap.broken_at_seq == 2

    # 4) Reordered receipts fail verify_chain
    reordered = [receipts[0], receipts[2], receipts[1], receipts[3]]
    res_reorder = verify_chain(reordered)
    assert res_reorder.ok is False
    assert res_reorder.exit_code == INPUT_PURITY_EXIT_CODE

    # 5) Altered receipt_hash fails verify_chain
    altered_hash = list(receipts)
    altered_hash[3] = dataclasses.replace(altered_hash[3], receipt_hash="f" * 64)
    res_hash = verify_chain(altered_hash)
    assert res_hash.ok is False
    assert res_hash.exit_code == INPUT_PURITY_EXIT_CODE
    assert res_hash.broken_at_seq == 4


@pytest.mark.parametrize(
    ("label", "command"),
    [
        ("blender_bg_python", "blender --background --python render.py"),
        ("bpy_import", "python -c 'import bpy; bpy.ops.render.render()'"),
        ("fluidsynth", "fluidsynth -ni soundfont.sf2 song.mid"),
        ("reaper_renderproject", "reaper -renderproject session.rpp"),
        ("urllib", "python -c 'import urllib.request; urllib.request.urlopen(\"https://example.com\")'"),
        ("curl", "curl -s https://example.com/asset.bin -o asset.bin"),
        ("cdp_runtime_evaluate", "cdp Runtime.evaluate expression=document.title"),
        ("wm_settext", "PostMessage hwnd WM_SETTEXT hello"),
        ("osc_bypass", "osc_bypass /track/1/volume 0.9"),
        ("rpc_bypass", "rpc_bypass invoke_internal_setter"),
    ],
)
def test_instant_quarantine_on_banned_canon_law_1_shortcuts(label: str, command: str) -> None:
    mon = ContinuousPurityMonitor()
    seat_id = f"seat-{label}"
    receipt = mon.record_action(
        seat_id,
        "sess-canon",
        "key_press",
        backend="sendinput",
        command=command,
    )
    assert receipt.ok is False
    assert receipt.violations
    assert mon.is_quarantined(seat_id) is True

    snap = mon.snapshot()
    assert snap.ok is False
    assert snap.exit_code == INPUT_PURITY_EXIT_CODE
    assert seat_id in snap.quarantined_seats
    assert any(r.seat_id == seat_id for r in mon.quarantine_records())


def test_instant_quarantine_on_desktop1_focus_steal_explicit_and_drift() -> None:
    # Explicit focus_steal_count > 0 on action
    mon_explicit = ContinuousPurityMonitor()
    rec = mon_explicit.record_action(
        "seat-steal-1",
        "sess-focus",
        "mouse_click",
        backend="sendinput",
        focus_steal_count=2,
    )
    assert rec.ok is False
    assert mon_explicit.is_quarantined("seat-steal-1") is True
    snap_explicit = mon_explicit.snapshot()
    assert snap_explicit.ok is False
    assert snap_explicit.exit_code == INPUT_PURITY_EXIT_CODE
    assert snap_explicit.total_focus_steals == 2

    # Foreground window identity drift against baseline
    mon_drift = ContinuousPurityMonitor()
    base = mon_drift.record_focus_sample(
        "seat-drift-1",
        "sess-focus",
        hwnd=5001,
        pid=900,
        title="Editor Window",
        is_baseline=True,
    )
    assert base.ok is True
    assert mon_drift.is_quarantined("seat-drift-1") is False

    drifted = mon_drift.record_focus_sample(
        "seat-drift-1",
        "sess-focus",
        hwnd=9999,
        pid=1234,
        title="Hijacked Window",
    )
    assert drifted.ok is False
    assert mon_drift.is_quarantined("seat-drift-1") is True
    snap_drift = mon_drift.snapshot()
    assert snap_drift.ok is False
    assert snap_drift.exit_code == INPUT_PURITY_EXIT_CODE
    assert snap_drift.total_focus_steals > 0
    assert "seat-drift-1" in snap_drift.quarantined_seats


def test_hard_privacy_rail_redacts_secrets_and_paths_and_validates_capture_ref() -> None:
    secret = _fake_secret()
    win_path = _fake_win_user_path()
    mac_path = _fake_mac_user_path()
    linux_path = _fake_linux_user_path()

    cleaned = sanitize_privacy_text(f"token={secret} win={win_path} mac={mac_path} linux={linux_path}")
    assert secret not in cleaned
    assert win_path not in cleaned
    assert mac_path not in cleaned
    assert linux_path not in cleaned
    assert "[REDACTED_USER_PATH]" in cleaned

    mon = ContinuousPurityMonitor()
    r_ok = mon.record_action(
        "seat-priv-ok",
        "sess-priv",
        "mouse_click",
        backend="sendinput",
        command=f"echo {secret} {win_path}",
        capture_ref=".ops/captures/seat1.png",
    )
    assert secret not in r_ok.payload_summary
    assert win_path not in r_ok.payload_summary
    assert r_ok.capture_ref == ".ops/captures/seat1.png"
    assert r_ok.ok is True

    r_user_ref = mon.record_action(
        "seat-priv-bad-ref",
        "sess-priv",
        "mouse_click",
        backend="sendinput",
        capture_ref=win_path,
    )
    assert r_user_ref.ok is False
    assert "PRIVACY_USER_PATH_IN_CAPTURE_REF" in r_user_ref.violations
    assert win_path not in (r_user_ref.capture_ref or "")

    r_trav = mon.record_action(
        "seat-priv-trav",
        "sess-priv",
        "mouse_click",
        backend="sendinput",
        capture_ref="../outside/seat1.png",
    )
    assert r_trav.ok is False
    assert "PRIVACY_PATH_TRAVERSAL" in r_trav.violations


def test_multi_hundred_seat_monitoring_without_hardcoded_caps(tmp_path: Path) -> None:
    seat_count = 250
    events: list[dict[str, object]] = []
    for i in range(seat_count):
        seat_id = f"seat-{i:03d}"
        session_id = f"sess-{i:03d}"
        events.append(
            {
                "event_kind": "focus_sample",
                "seat_id": seat_id,
                "session_id": session_id,
                "hwnd": 1000 + i,
                "pid": 5000 + i,
                "title": f"Desktop-1 App {i}",
                "is_baseline": True,
                "focus_steal_count": 0,
            }
        )
        events.append(
            {
                "event_kind": "action",
                "seat_id": seat_id,
                "session_id": session_id,
                "action": "mouse_click" if i % 2 == 0 else "key_press",
                "backend": "sendinput",
                "command": "input ok",
                "focus_steal_count": 0,
            }
        )

    stream_file = _write_jsonl(tmp_path / "stream_250.jsonl", events)
    snapshot, receipts = monitor_stream_file(stream_file)

    assert snapshot.ok is True
    assert snapshot.exit_code == 0
    assert len(snapshot.seats_seen) == seat_count
    assert snapshot.total_focus_steals == 0
    assert snapshot.total_receipts == seat_count * 2
    assert verify_chain(receipts).ok is True


def test_organ_wiring_gate_live_cli_entrypoint(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # 1) Passing stream -> exit 0, valid JSON, --write-receipts creates verifiable chain
    good_stream = _write_jsonl(
        tmp_path / "good_stream.jsonl",
        [
            {
                "event_kind": "focus_sample",
                "seat_id": "seat-cli-1",
                "session_id": "sess-cli-1",
                "hwnd": 2001,
                "pid": 8001,
                "title": "Workspace",
                "is_baseline": True,
            },
            {
                "event_kind": "action",
                "seat_id": "seat-cli-1",
                "session_id": "sess-cli-1",
                "action": "mouse_click",
                "backend": "sendinput",
                "capture_ref": ".ops/captures/seat-cli-1.png",
            },
        ],
    )
    receipts_out = tmp_path / "good_receipts.jsonl"
    rc_good = cli_main(
        [
            "gh-purity-mon",
            "--stream",
            str(good_stream),
            "--write-receipts",
            str(receipts_out),
            "--json",
        ]
    )
    out_good = capsys.readouterr().out
    payload_good = json.loads(out_good)
    assert rc_good == 0
    assert payload_good["ok"] is True
    assert receipts_out.exists()
    assert verify_chain_file(receipts_out).ok is True

    # 2) --verify-chain on valid receipts -> exit 0
    rc_verify_ok = cli_main(["gh-purity-mon", "--verify-chain", str(receipts_out), "--json"])
    out_verify_ok = json.loads(capsys.readouterr().out)
    assert rc_verify_ok == 0
    assert out_verify_ok["ok"] is True

    # 3) --verify-chain on tampered receipts -> exit INPUT_PURITY_EXIT_CODE (3)
    raw_lines = [json.loads(line) for line in receipts_out.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert isinstance(PurityReceipt.from_dict(raw_lines[0]), PurityReceipt)
    raw_lines[0]["payload_summary"] = "tampered"
    tampered_path = _write_jsonl(tmp_path / "tampered_receipts.jsonl", raw_lines)
    rc_verify_bad = cli_main(["gh-purity-mon", "--verify-chain", str(tampered_path), "--json"])
    out_verify_bad = json.loads(capsys.readouterr().out)
    assert rc_verify_bad == INPUT_PURITY_EXIT_CODE
    assert out_verify_bad["ok"] is False

    # 4) Failing stream (Canon Law 1 violation) -> exit 3, --quarantine --json lists quarantined seat
    bad_stream = _write_jsonl(
        tmp_path / "bad_stream.jsonl",
        [
            {
                "event_kind": "action",
                "seat_id": "seat-bad-99",
                "session_id": "sess-bad-99",
                "action": "key_press",
                "backend": "sendinput",
                "command": "blender --background --python evil.py",
            }
        ],
    )
    rc_bad = cli_main(
        [
            "gh-purity-mon",
            "--stream",
            str(bad_stream),
            "--quarantine",
            "--json",
        ]
    )
    out_bad = json.loads(capsys.readouterr().out)
    assert rc_bad == INPUT_PURITY_EXIT_CODE
    assert out_bad["ok"] is False
    assert "seat-bad-99" in out_bad["quarantined_seats"]


def test_organ_wiring_gate_commands_discovery_and_dispatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    specs = discover_commands()
    assert "gh-purity-mon" in specs
    assert specs["gh-purity-mon"].group == "ghost-hands"

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_all_commands(subparsers)

    stream_file = _write_jsonl(
        tmp_path / "discover_stream.jsonl",
        [
            {
                "event_kind": "focus_sample",
                "seat_id": "seat-disc-1",
                "session_id": "sess-disc-1",
                "hwnd": 3001,
                "pid": 9001,
                "title": "Workspace",
                "is_baseline": True,
            },
            {
                "event_kind": "action",
                "seat_id": "seat-disc-1",
                "session_id": "sess-disc-1",
                "action": "key_press",
                "backend": "sendinput",
                "capture_ref": ".ops/captures/seat-disc-1.png",
            },
        ],
    )
    args = parser.parse_args(["gh-purity-mon", "--stream", str(stream_file), "--json"])
    rc = args.func(args)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["total_receipts"] == 2

