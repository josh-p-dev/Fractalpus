"""Behavioral tests for Blood-native autopilot IPC bridge and CLI command."""

from __future__ import annotations

import argparse
import ast
import json
import re
from pathlib import Path

import pytest

from fractalpus.autopilot import blood_ipc_bridge as bridge
from fractalpus.cli import main as cli_main

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_PATH = REPO_ROOT / "fractalpus" / "autopilot" / "blood_ipc_bridge.py"
CMD_PATH = REPO_ROOT / "fractalpus" / "commands" / "autopilot_ipc_cmd.py"

_INVENTED_CAP_RE = re.compile(r"\b(?:HARD_CAP_\w*|MAX_WORKERS|MAX_TABS)\b")


def _run_cli_json(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, dict]:
    code = cli_main(argv)
    out = capsys.readouterr().out.strip()
    assert out, f"Expected JSON stdout for {argv!r}, got empty output (exit={code})"
    return code, json.loads(out)


def _has_scripts_import(py_path: Path) -> list[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "scripts" or alias.name.startswith("scripts."):
                    offenders.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "scripts" or mod.startswith("scripts."):
                offenders.append(mod)
    return offenders


# ---------------------------------------------------------------------------
# 1. Tick scheduling (bridge + CLI)
# ---------------------------------------------------------------------------


def test_schedule_tick_due_and_not_due_python_fallback() -> None:
    not_due = bridge.schedule_tick(
        now_ms=1050,
        last_tick_ms=1000,
        interval_ms=200,
        pending=10,
        batch_limit=4,
        prefer_native=False,
    )
    assert not_due["ok"] is True
    assert not_due["due"] is False
    assert not_due["dispatch"] == 0
    assert not_due["remaining"] == 10
    assert not_due["next_tick_ms"] >= 1200

    due = bridge.schedule_tick(
        now_ms=1500,
        last_tick_ms=1000,
        interval_ms=200,
        pending=10,
        batch_limit=4,
        prefer_native=False,
    )
    assert due["ok"] is True
    assert due["due"] is True
    assert due["dispatch"] == 4
    assert due["remaining"] == 6
    assert due["next_tick_ms"] > 1500


def test_cli_tick_due_monotonic_and_batch_limit(capsys: pytest.CaptureFixture[str]) -> None:
    code, payload = _run_cli_json(
        capsys,
        [
            "autopilot-ipc",
            "tick",
            "--now-ms",
            "5000",
            "--last-tick-ms",
            "4000",
            "--interval-ms",
            "500",
            "--pending",
            "7",
            "--batch-limit",
            "3",
            "--no-native",
            "--json",
        ],
    )
    assert code == 0
    assert payload["ok"] is True
    assert payload["due"] is True
    assert payload["dispatch"] == 3
    assert payload["remaining"] == 4
    assert payload["next_tick_ms"] > 5000

    code_nd, payload_nd = _run_cli_json(
        capsys,
        [
            "autopilot-ipc",
            "tick",
            "--now-ms",
            "4100",
            "--last-tick-ms",
            "4000",
            "--interval-ms",
            "500",
            "--pending",
            "7",
            "--batch-limit",
            "3",
            "--no-native",
            "--json",
        ],
    )
    assert code_nd == 0
    assert payload_nd["ok"] is True
    assert payload_nd["due"] is False
    assert payload_nd["dispatch"] == 0
    assert payload_nd["remaining"] == 7
    assert payload_nd["next_tick_ms"] == 4500


# ---------------------------------------------------------------------------
# 2. Crash-safe heartbeat framing & corruption rejection (bridge + CLI)
# ---------------------------------------------------------------------------


def test_heartbeat_roundtrip_and_checksum_wire_format() -> None:
    enc = bridge.encode_heartbeat_frame(
        seq=42,
        ts_ms=1700000000123,
        worker_id="w-alpha",
        state="alive",
        payload="ok=1",
        prefer_native=False,
    )
    assert enc["ok"] is True
    frame = enc["frame"]
    assert frame.startswith("FP_HB_V1|42|1700000000123|w-alpha|alive|4|ok=1|")

    dec = bridge.decode_heartbeat_frame(frame, prefer_native=False)
    assert dec["ok"] is True
    assert dec["seq"] == 42
    assert dec["ts_ms"] == 1700000000123
    assert dec["worker_id"] == "w-alpha"
    assert dec["state"] == "alive"
    assert dec["payload"] == "ok=1"


def test_heartbeat_corruption_and_validation_errors() -> None:
    enc = bridge.encode_heartbeat_frame(
        seq=7,
        ts_ms=1700000000999,
        worker_id="w-beta",
        state="busy",
        payload="task=42",
        prefer_native=False,
    )
    frame = enc["frame"]

    # Bitflip in payload -> checksum_mismatch
    flipped = frame.replace("task=42", "task=43", 1)
    res_flip = bridge.decode_heartbeat_frame(flipped, prefer_native=False)
    assert res_flip["ok"] is False
    assert res_flip["error"] == "checksum_mismatch"

    # Truncated -> truncated or malformed
    res_trunc = bridge.decode_heartbeat_frame(frame[:18], prefer_native=False)
    assert res_trunc["ok"] is False
    assert res_trunc["error"] in {"truncated", "malformed"}

    # Bad magic -> bad_magic
    bad_magic = "BAD_MAG|" + frame.split("|", 1)[1]
    res_magic = bridge.decode_heartbeat_frame(bad_magic, prefer_native=False)
    assert res_magic["ok"] is False
    assert res_magic["error"] == "bad_magic"

    # Length mismatch -> length_mismatch
    parts = frame.split("|")
    parts[5] = "99"
    res_len = bridge.decode_heartbeat_frame("|".join(parts), prefer_native=False)
    assert res_len["ok"] is False
    assert res_len["error"] == "length_mismatch"

    # Invalid delimiter characters -> invalid_field_chars
    for bad_val in ("a|b", "a\nb", "a\rb"):
        res_bad = bridge.encode_heartbeat_frame(
            seq=1,
            ts_ms=10,
            worker_id=bad_val,
            state="alive",
            payload="",
            prefer_native=False,
        )
        assert res_bad["ok"] is False
        assert res_bad["error"] == "invalid_field_chars"


def test_heartbeat_atomic_file_write_read_and_on_disk_corruption(tmp_path: Path) -> None:
    hb_path = tmp_path / "hb.frame"

    missing = bridge.read_heartbeat_verified(hb_path, prefer_native=False)
    assert missing["ok"] is False
    assert missing["error"] == "file_not_found"

    written = bridge.write_heartbeat_atomic(
        hb_path,
        seq=9,
        ts_ms=1700000001000,
        worker_id="w-disk",
        state="alive",
        payload="slot=3",
        prefer_native=False,
    )
    assert written["ok"] is True
    assert hb_path.is_file()

    verified = bridge.read_heartbeat_verified(hb_path, prefer_native=False)
    assert verified["ok"] is True
    assert verified["worker_id"] == "w-disk"
    assert verified["payload"] == "slot=3"

    # Corrupt on disk and verify rejection
    raw = hb_path.read_text(encoding="utf-8")
    hb_path.write_text(raw.replace("slot=3", "slot=9", 1), encoding="utf-8")
    corrupted = bridge.read_heartbeat_verified(hb_path, prefer_native=False)
    assert corrupted["ok"] is False
    assert corrupted["error"] == "checksum_mismatch"


def test_cli_heartbeat_encode_decode_and_file_corrupt_check(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code_enc, enc = _run_cli_json(
        capsys,
        [
            "autopilot-ipc",
            "heartbeat",
            "--seq",
            "11",
            "--ts-ms",
            "1700000002000",
            "--worker-id",
            "w-cli",
            "--state",
            "alive",
            "--payload",
            "ping",
            "--no-native",
            "--json",
        ],
    )
    assert code_enc == 0
    assert enc["ok"] is True
    frame = enc["frame"]

    code_dec, dec = _run_cli_json(
        capsys,
        ["autopilot-ipc", "heartbeat", "--frame", frame, "--no-native", "--json"],
    )
    assert code_dec == 0
    assert dec["ok"] is True
    assert dec["worker_id"] == "w-cli"
    assert dec["payload"] == "ping"

    hb_file = tmp_path / "cli_hb.frame"
    hb_file.write_text(frame.replace("ping", "pong", 1), encoding="utf-8")
    code_bad, bad = _run_cli_json(
        capsys,
        [
            "autopilot-ipc",
            "heartbeat",
            "--file",
            str(hb_file),
            "--corrupt-check",
            "--no-native",
            "--json",
        ],
    )
    assert code_bad != 0 or bad["ok"] is False
    assert bad["ok"] is False
    assert bad["error"] == "checksum_mismatch"


# ---------------------------------------------------------------------------
# 3. Sub-ms benchmark proof via live CLI
# ---------------------------------------------------------------------------


def test_cli_bench_sub_ms(capsys: pytest.CaptureFixture[str]) -> None:
    code, payload = _run_cli_json(
        capsys,
        ["autopilot-ipc", "bench", "--iterations", "200", "--json"],
    )
    assert code == 0
    assert payload["ok"] is True
    assert payload["sub_ms"] is True
    assert payload["avg_us"] < 1000
    assert payload["frames_verified"] == 200


# ---------------------------------------------------------------------------
# 4. OS-headroom dynamic sizing & zero invented caps guard
# ---------------------------------------------------------------------------


def test_dynamic_tick_budget_and_cli_budget(capsys: pytest.CaptureFixture[str]) -> None:
    budget = bridge.compute_dynamic_tick_budget(per_worker_mb=128)
    assert budget["cpu_count"] >= 1
    assert budget["recommended_concurrency"] >= 1
    assert budget["batch_limit"] >= 1
    assert budget["per_worker_mb"] == 128
    assert isinstance(budget["source"], str) and budget["source"]

    code, cli_budget = _run_cli_json(capsys, ["autopilot-ipc", "budget", "--json"])
    assert code == 0
    assert cli_budget["batch_limit"] >= 1
    assert cli_budget["recommended_concurrency"] >= 1
    assert cli_budget["cpu_count"] >= 1


def test_no_invented_caps_in_bridge() -> None:
    source = BRIDGE_PATH.read_text(encoding="utf-8")
    matches = _INVENTED_CAP_RE.findall(source)
    assert not matches, f"Invented cap identifiers found in {BRIDGE_PATH}: {matches}"


# ---------------------------------------------------------------------------
# 5. Wheel-safe site-packages import hygiene
# ---------------------------------------------------------------------------


def test_no_scripts_imports_in_bridge_and_command() -> None:
    for path in (BRIDGE_PATH, CMD_PATH):
        offenders = _has_scripts_import(path)
        assert not offenders, f"Wheel-unsafe scripts.* imports in {path}: {offenders}"


# ---------------------------------------------------------------------------
# 6. Native vs fallback honesty
# ---------------------------------------------------------------------------


def test_missing_binary_reports_python_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_AUTOPILOT_IPC_BIN", raising=False)
    located = bridge.locate_autopilot_ipc_binary(repo_root=tmp_path)
    assert located is None

    enc = bridge.encode_heartbeat_frame(
        seq=1,
        ts_ms=100,
        worker_id="w-fb",
        state="alive",
        payload="x",
        prefer_native=True,
        repo_root=tmp_path,
    )
    assert enc["ok"] is True
    assert enc["backend"] == "python_fallback"
    assert isinstance(enc.get("fallback_reason"), str) and enc["fallback_reason"].strip()


def test_native_binary_wire_compatible_with_python_decoder() -> None:
    native_bin = bridge.locate_autopilot_ipc_binary(repo_root=REPO_ROOT)
    if native_bin is None:
        pytest.skip("Compiled Blood autopilot IPC native binary not present in this checkout")

    enc = bridge.encode_heartbeat_frame(
        seq=123,
        ts_ms=1700000005555,
        worker_id="w-native",
        state="alive",
        payload="native=1",
        prefer_native=True,
        repo_root=REPO_ROOT,
    )
    assert enc["ok"] is True
    assert enc["backend"] == "blood_native"

    dec_py = bridge.decode_heartbeat_frame(enc["frame"], prefer_native=False)
    assert dec_py["ok"] is True
    assert dec_py["backend"] == "python_fallback"
    assert dec_py["seq"] == 123
    assert dec_py["ts_ms"] == 1700000005555
    assert dec_py["worker_id"] == "w-native"
    assert dec_py["state"] == "alive"
    assert dec_py["payload"] == "native=1"


# ---------------------------------------------------------------------------
# 7. Live command-registry discovery & argparse entrypoint dispatch
# ---------------------------------------------------------------------------


def test_command_registry_discovers_and_dispatches_autopilot_ipc(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.commands import discover_commands, register_all_commands

    discovered = discover_commands()
    assert "autopilot-ipc" in discovered

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    registered = register_all_commands(subparsers)
    assert "autopilot-ipc" in registered

    # tick
    tick_args = parser.parse_args(
        [
            "autopilot-ipc",
            "tick",
            "--now-ms",
            "2000",
            "--last-tick-ms",
            "1000",
            "--interval-ms",
            "500",
            "--pending",
            "5",
            "--batch-limit",
            "2",
            "--no-native",
            "--json",
        ]
    )
    assert tick_args.func(tick_args) == 0
    tick_out = json.loads(capsys.readouterr().out.strip())
    assert tick_out["ok"] is True
    assert tick_out["due"] is True
    assert tick_out["dispatch"] == 2
    assert tick_out["remaining"] == 3

    # heartbeat
    hb_args = parser.parse_args(
        [
            "autopilot-ipc",
            "heartbeat",
            "--seq",
            "3",
            "--ts-ms",
            "1700000003000",
            "--worker-id",
            "w-reg",
            "--state",
            "alive",
            "--payload",
            "ok",
            "--no-native",
            "--json",
        ]
    )
    assert hb_args.func(hb_args) == 0
    hb_out = json.loads(capsys.readouterr().out.strip())
    assert hb_out["ok"] is True
    assert hb_out["frame"].startswith("FP_HB_V1|3|1700000003000|w-reg|alive|2|ok|")

    # bench
    bench_args = parser.parse_args(
        ["autopilot-ipc", "bench", "--iterations", "50", "--json"]
    )
    assert bench_args.func(bench_args) == 0
    bench_out = json.loads(capsys.readouterr().out.strip())
    assert bench_out["ok"] is True
    assert bench_out["frames_verified"] == 50
    assert bench_out["sub_ms"] is True

    # budget
    budget_args = parser.parse_args(["autopilot-ipc", "budget", "--json"])
    assert budget_args.func(budget_args) == 0
    budget_out = json.loads(capsys.readouterr().out.strip())
    assert budget_out["batch_limit"] >= 1
    assert budget_out["recommended_concurrency"] >= 1
    assert budget_out["cpu_count"] >= 1
