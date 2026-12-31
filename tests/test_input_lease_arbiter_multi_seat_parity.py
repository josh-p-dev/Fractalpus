"""Multi-seat parity tests for the Pure-Blood input_lease_arbiter package."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ARBITER_DIR = REPO_ROOT / "fractalpus-native" / "input_lease_arbiter"
MAIN_BLOOD = ARBITER_DIR / "main.blood"

INVENTED_CAP_RE = re.compile(
    r"\b(?:HARD_CAP_[A-Z0-9_]*|MAX_WORKERS|MAX_TABS|MAX_SEATS|SEAT_CAP)\b"
)


def _find_blood_bin() -> str | None:
    found = shutil.which("blood")
    if found:
        return found
    candidate = (
        Path.home()
        / "AppData"
        / "Local"
        / "Programs"
        / "Blood"
        / "bin"
        / "blood.exe"
    )
    if candidate.is_file():
        return str(candidate)
    return None


BLOOD_BIN = _find_blood_bin()
requires_blood = pytest.mark.skipif(
    BLOOD_BIN is None,
    reason="blood binary not available on PATH or default Windows install location",
)


def _run_blood(
    *args: str, stdin_text: str | None = None, timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    assert BLOOD_BIN is not None
    return subprocess.run(
        [BLOOD_BIN, *args],
        cwd=ARBITER_DIR,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


def _parse_json_lines(stdout: str) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line or not line.startswith("{"):
            continue
        parsed = json.loads(line)
        assert isinstance(parsed, dict)
        records.append(parsed)
    return records


def _serve_commands(commands: list[dict[str, object]]) -> list[dict[str, object]]:
    payload = "\n".join(json.dumps(cmd, separators=(",", ":")) for cmd in commands) + "\n"
    proc = _run_blood("run", "--", "--serve", stdin_text=payload)
    assert proc.returncode == 0, (
        f"blood run -- --serve failed (rc={proc.returncode})\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    return _parse_json_lines(proc.stdout)


def _cmd(
    op: str,
    *,
    seat_id: str = "",
    desktop_id: str = "",
    hwnd: str = "",
    input_channel: str = "",
    clipboard_slot: str = "",
    generation: int = 0,
    ttl_ms: int = 0,
    now_ms: int = 0,
) -> dict[str, object]:
    return {
        "op": op,
        "seat_id": seat_id,
        "desktop_id": desktop_id,
        "hwnd": hwnd,
        "input_channel": input_channel,
        "clipboard_slot": clipboard_slot,
        "generation": generation,
        "ttl_ms": ttl_ms,
        "now_ms": now_ms,
    }


def test_zero_invented_concurrency_caps_in_main_blood() -> None:
    assert MAIN_BLOOD.is_file(), f"missing {MAIN_BLOOD}"
    source = MAIN_BLOOD.read_text(encoding="utf-8")
    hits = INVENTED_CAP_RE.findall(source)
    assert hits == [], f"invented concurrency caps found in main.blood: {hits}"


@requires_blood
def test_blood_test_suite_passes() -> None:
    proc = _run_blood("test", timeout=300)
    assert proc.returncode == 0, (
        f"blood test failed (rc={proc.returncode})\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


@requires_blood
def test_health_and_ping_json_receipts() -> None:
    health_proc = _run_blood("run", "--", "health")
    assert health_proc.returncode == 0, (
        f"health failed (rc={health_proc.returncode})\nstderr:\n{health_proc.stderr}"
    )
    health_records = _parse_json_lines(health_proc.stdout)
    assert health_records, f"no JSON receipt from health: {health_proc.stdout!r}"
    health = health_records[-1]
    assert health["ok"] is True
    assert health["engine"] == "blood_s0"
    assert health["unsafe_used"] is False
    assert health["secure_map_enforced"] is True
    assert health["zero_seat_caps"] is True

    ping_proc = _run_blood("run", "--", "ping")
    assert ping_proc.returncode == 0, (
        f"ping failed (rc={ping_proc.returncode})\nstderr:\n{ping_proc.stderr}"
    )
    ping_records = _parse_json_lines(ping_proc.stdout)
    assert ping_records, f"no JSON receipt from ping: {ping_proc.stdout!r}"
    ping = ping_records[-1]
    assert ping["ok"] is True
    assert ping["engine"] == "blood_s0"
    assert ping["pong"] is True


@requires_blood
def test_serve_disjoint_per_hdesk_acquire_succeeds() -> None:
    cmds = [
        _cmd(
            "acquire",
            seat_id="seat-hdesk-a",
            desktop_id="hdesk-1",
            hwnd="hwnd-1",
            input_channel="input-1",
            clipboard_slot="clip-1",
            ttl_ms=5000,
            now_ms=1000,
        ),
        _cmd(
            "acquire",
            seat_id="seat-hdesk-b",
            desktop_id="hdesk-2",
            hwnd="hwnd-2",
            input_channel="input-2",
            clipboard_slot="clip-2",
            ttl_ms=5000,
            now_ms=1000,
        ),
        _cmd("status", now_ms=1000),
        _cmd("quit"),
    ]
    res = _serve_commands(cmds)
    assert len(res) == 4
    assert res[0]["ok"] is True
    assert res[0]["generation"] == 1
    assert res[1]["ok"] is True
    assert res[1]["generation"] == 2
    assert res[2]["ok"] is True
    assert res[2]["active_seats"] == 2
    assert res[2]["active_resources"] == 8
    assert res[3]["ok"] is True


@requires_blood
def test_serve_double_acquire_and_resource_conflict_fail_closed() -> None:
    cmds = [
        _cmd(
            "acquire",
            seat_id="seat-a",
            desktop_id="hdesk-1",
            hwnd="hwnd-1",
            input_channel="input-1",
            clipboard_slot="clip-1",
            ttl_ms=5000,
            now_ms=1000,
        ),
        _cmd(
            "acquire",
            seat_id="seat-a",
            desktop_id="hdesk-9",
            hwnd="hwnd-9",
            input_channel="input-9",
            clipboard_slot="clip-9",
            ttl_ms=5000,
            now_ms=1100,
        ),
        _cmd(
            "acquire",
            seat_id="seat-b",
            desktop_id="hdesk-2",
            hwnd="hwnd-2",
            input_channel="input-2",
            clipboard_slot="clip-1",
            ttl_ms=5000,
            now_ms=1200,
        ),
        _cmd("quit"),
    ]
    res = _serve_commands(cmds)
    assert len(res) == 4

    assert res[0]["ok"] is True
    assert res[0]["generation"] == 1

    # Fail-closed double-acquire on same seat_id.
    assert res[1]["ok"] is False
    assert res[1]["error"] == "double_acquire"
    assert res[1]["holder_seat_id"] == "seat-a"
    assert res[1]["holder_generation"] == 1

    # Cross-seat conflict on shared clipboard resource.
    assert res[2]["ok"] is False
    assert res[2]["error"] == "resource_conflict"
    assert res[2]["holder_seat_id"] == "seat-a"
    assert res[2]["conflict_resource"] == "clipboard:clip-1"
    assert res[3]["ok"] is True


@requires_blood
def test_serve_human_yield_preemption() -> None:
    cmds = [
        _cmd(
            "acquire",
            seat_id="seat-1",
            desktop_id="hdesk-alpha",
            hwnd="hwnd-1",
            input_channel="input-1",
            clipboard_slot="clip-1",
            ttl_ms=10000,
            now_ms=1000,
        ),
        _cmd(
            "acquire",
            seat_id="seat-2",
            desktop_id="hdesk-beta",
            hwnd="hwnd-2",
            input_channel="input-2",
            clipboard_slot="clip-2",
            ttl_ms=10000,
            now_ms=1000,
        ),
        _cmd("human_yield", desktop_id="hdesk-alpha", now_ms=1500),
        _cmd("status", seat_id="seat-1", now_ms=1500),
        _cmd("status", seat_id="seat-2", now_ms=1500),
        _cmd("quit"),
    ]
    res = _serve_commands(cmds)
    assert len(res) == 6
    assert res[0]["ok"] is True
    assert res[1]["ok"] is True
    assert res[2]["ok"] is True
    assert res[2]["released"] is True
    assert res[3]["ok"] is False
    assert res[3]["error"] == "lease_not_found"
    assert res[4]["ok"] is True
    assert res[4]["holder_seat_id"] == "seat-2"
    assert res[5]["ok"] is True


@requires_blood
def test_serve_release_and_ttl_expiry_monotonic_fencing() -> None:
    cmds = [
        _cmd(
            "acquire",
            seat_id="seat-a",
            desktop_id="hdesk-1",
            hwnd="hwnd-1",
            input_channel="input-1",
            clipboard_slot="clip-1",
            ttl_ms=1000,
            now_ms=100,
        ),
        _cmd("release", seat_id="seat-a", generation=1, now_ms=200),
        _cmd(
            "acquire",
            seat_id="seat-b",
            desktop_id="hdesk-1",
            hwnd="hwnd-1",
            input_channel="input-1",
            clipboard_slot="clip-1",
            ttl_ms=500,
            now_ms=300,
        ),
        # Expired at now_ms=800 (300 + 500 == 800), seat-c takes over cleanly.
        _cmd(
            "acquire",
            seat_id="seat-c",
            desktop_id="hdesk-1",
            hwnd="hwnd-1",
            input_channel="input-1",
            clipboard_slot="clip-1",
            ttl_ms=1000,
            now_ms=800,
        ),
        _cmd("quit"),
    ]
    res = _serve_commands(cmds)
    assert len(res) == 5
    assert res[0]["ok"] is True
    assert res[0]["generation"] == 1
    assert res[1]["ok"] is True
    assert res[1]["released"] is True
    assert res[2]["ok"] is True
    assert res[2]["generation"] == 2
    assert res[3]["ok"] is True
    assert res[3]["generation"] == 3
    assert res[4]["ok"] is True
