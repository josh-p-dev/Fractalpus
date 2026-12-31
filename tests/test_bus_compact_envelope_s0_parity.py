"""Behavioral parity and fail-closed tests for Pure-Blood bus_compact_s0 & bus_envelope_lint_s0."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_TERMINAL_KINDS = ("done", "blocked", "error", "ack", "handoff")
_VALID_KINDS = frozenset(
    {
        "message",
        "handoff",
        "status",
        "blocker",
        "result",
        "directive",
        "heartbeat",
        "alert",
        "receipt",
    }
)
_VALID_PRIORITIES = frozenset({"", "low", "normal", "high", "urgent", "critical"})
_VALID_LEVELS = frozenset({"L0", "L1", "L2", "L3"})


def _find_binary(crate: str, env_var: str) -> Path | None:
    override = os.environ.get(env_var, "").strip()
    if override:
        p = Path(override)
        return p if p.is_file() else None
    exe_names = (f"{crate}.exe", crate)
    for rel in ("target/release", "target/debug"):
        for exe in exe_names:
            candidate = _REPO_ROOT / "fractalpus-native" / crate / rel / exe
            if candidate.is_file():
                return candidate
    return None


def _run_cli(binary: Path, args: list[str], stdin_payload: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary), *args],
        input=stdin_payload,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _strip_bom(text: str) -> str:
    return text.lstrip("\ufeff")


def _ref_compact_jsonl(
    jsonl: str,
    *,
    terminal_kinds: list[str] | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    kinds_lower = (
        [k.strip().lower() for k in terminal_kinds if k.strip()]
        if terminal_kinds is not None
        else list(_DEFAULT_TERMINAL_KINDS)
    )
    bytes_in = len(jsonl.encode("utf-8"))
    latest_by_key: dict[str, int] = {}
    kept_lines: list[str] = []
    keep_flags: list[bool] = []
    input_events = 0
    preserved_terminals = 0
    malformed_lines = 0

    for raw_line in jsonl.splitlines():
        trimmed = _strip_bom(raw_line).strip()
        if not trimmed:
            continue
        try:
            obj = json.loads(trimmed)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            input_events += 1
            sender = (
                str(obj.get("sender") or "")
                or str(obj.get("from") or "")
                or str(obj.get("agent") or "")
                or str(obj.get("cid") or "")
            )
            topic = (
                str(obj.get("topic") or "")
                or str(obj.get("channel") or "")
                or str(obj.get("kind") or "")
                or str(obj.get("event_type") or "")
                or str(obj.get("type") or "")
            )
            is_terminal = False
            for field in ("kind", "event_type", "type", "status"):
                val = obj.get(field)
                if isinstance(val, str):
                    low = val.strip().lower()
                    if low in kinds_lower or "[handoff_ack]" in low or "done.json" in low:
                        is_terminal = True
            for field in ("message", "content", "body", "event"):
                val = obj.get(field)
                if isinstance(val, str):
                    low = val.lower()
                    if "[handoff_ack]" in low or "done.json" in low:
                        is_terminal = True

            if is_terminal:
                preserved_terminals += 1
                kept_lines.append(trimmed)
                keep_flags.append(True)
            else:
                key = f"{len(sender)}:{sender}|{len(topic)}:{topic}"
                prev_idx = latest_by_key.get(key)
                if prev_idx is not None:
                    keep_flags[prev_idx] = False
                latest_by_key[key] = len(kept_lines)
                kept_lines.append(trimmed)
                keep_flags.append(True)
        else:
            malformed_lines += 1
            if strict:
                return {"ok": False, "error_code": "MALFORMED_JSONL"}
            low = trimmed.lower()
            if "[handoff_ack]" in low or "done.json" in low or any(k in low for k in kinds_lower):
                input_events += 1
                preserved_terminals += 1
                kept_lines.append(trimmed)
                keep_flags.append(True)

    compacted_lines = [line for line, keep in zip(kept_lines, keep_flags, strict=True) if keep]
    compacted_jsonl = "\n".join(compacted_lines)
    bytes_out = len(compacted_jsonl.encode("utf-8"))
    output_events = len(compacted_lines)
    return {
        "ok": True,
        "input_events": input_events,
        "output_events": output_events,
        "coalesced_events": max(0, input_events - output_events),
        "bytes_in": bytes_in,
        "bytes_out": bytes_out,
        "bytes_saved": max(0, bytes_in - bytes_out),
        "preserved_terminals": preserved_terminals,
        "malformed_lines": malformed_lines,
        "compacted_jsonl": compacted_jsonl,
    }


def _has_ws(s: str) -> bool:
    return any(ch in (" ", "\t", "\n", "\r") for ch in s)


def _is_valid_iso_ts(ts: str) -> bool:
    return len(ts) >= 10 and "-" in ts and ":" in ts and ("T" in ts or " " in ts)


def _ref_lint_envelope(env: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    if not str(env.get("id", "")).strip():
        errors.append("missing_field:id")
    sender = str(env.get("sender", ""))
    if not sender.strip():
        errors.append("missing_field:sender")
    elif _has_ws(sender):
        errors.append("malformed_id:sender")
    recipient = str(env.get("recipient", ""))
    if not recipient.strip():
        errors.append("missing_field:recipient")
    elif _has_ws(recipient):
        errors.append("malformed_id:recipient")
    kind = str(env.get("kind", ""))
    if not kind.strip():
        errors.append("missing_field:kind")
    elif kind not in _VALID_KINDS:
        errors.append(f"invalid_kind:{kind}")
    priority = str(env.get("priority", ""))
    if priority not in _VALID_PRIORITIES:
        errors.append(f"invalid_priority:{priority}")
    ts = str(env.get("timestamp", ""))
    if not ts.strip():
        errors.append("missing_field:timestamp")
    elif not _is_valid_iso_ts(ts):
        errors.append(f"invalid_timestamp:{ts}")
    return {"ok": True, "valid": len(errors) == 0, "errors": errors}


def _ref_lint_card(card: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    if not str(card.get("slot", "")).strip():
        errors.append("missing_field:slot")
    cid = str(card.get("cid", ""))
    if not cid.strip():
        errors.append("missing_field:cid")
    elif _has_ws(cid):
        errors.append("malformed_id:cid")
    level = str(card.get("level", ""))
    if not level.strip():
        errors.append("missing_field:level")
    elif level not in _VALID_LEVELS:
        errors.append(f"invalid_level:{level}")
    if not str(card.get("role", "")).strip():
        errors.append("missing_field:role")
    updated = str(card.get("updated_utc", ""))
    if not updated.strip():
        errors.append("missing_field:updated_utc")
    elif not _is_valid_iso_ts(updated):
        errors.append(f"invalid_timestamp:{updated}")
    return {"ok": True, "valid": len(errors) == 0, "errors": errors}


def test_reference_compaction_invariants_and_idempotency() -> None:
    jsonl = (
        '{"sender":"a|b","topic":"c","seq":1,"msg":"ab-c-1"}\n'
        '{"sender":"a","topic":"b|c","seq":1,"msg":"a-bc-1"}\n'
        '{"sender":"a|b","topic":"c","seq":2,"msg":"ab-c-2"}\n'
        '{"sender":"a","topic":"b|c","seq":2,"msg":"a-bc-2"}\n'
        '{"sender":"w1","topic":"t","kind":"DONE","seq":9}\n'
        "corrupt line with DONE marker\n"
        "noise line"
    )
    r1 = _ref_compact_jsonl(jsonl)
    assert r1["ok"] is True
    assert r1["input_events"] == r1["output_events"] + r1["coalesced_events"]
    assert r1["bytes_saved"] == r1["bytes_in"] - r1["bytes_out"]
    assert r1["preserved_terminals"] == 2
    assert r1["malformed_lines"] == 2

    r2 = _ref_compact_jsonl(r1["compacted_jsonl"])
    assert r2["compacted_jsonl"] == r1["compacted_jsonl"]
    assert r2["coalesced_events"] == 0
    assert _ref_compact_jsonl(jsonl, strict=True) == {"ok": False, "error_code": "MALFORMED_JSONL"}


def test_reference_envelope_and_card_lint_contracts() -> None:
    bad_env = _ref_lint_envelope(
        {
            "id": "  ",
            "sender": "bad\tsender",
            "recipient": "bad\nrecipient",
            "kind": "bogus",
            "priority": "p0",
            "timestamp": "2026-12-31",
        }
    )
    assert bad_env["valid"] is False
    assert bad_env["errors"] == [
        "missing_field:id",
        "malformed_id:sender",
        "malformed_id:recipient",
        "invalid_kind:bogus",
        "invalid_priority:p0",
        "invalid_timestamp:2026-12-31",
    ]

    bad_card = _ref_lint_card(
        {
            "slot": "",
            "cid": "has space",
            "level": "L4",
            "role": "",
            "updated_utc": "bad",
        }
    )
    assert bad_card["valid"] is False
    assert bad_card["errors"] == [
        "missing_field:slot",
        "malformed_id:cid",
        "invalid_level:L4",
        "missing_field:role",
        "invalid_timestamp:bad",
    ]


def test_bus_compact_s0_native_parity_and_latency() -> None:
    binary = _find_binary("bus_compact_s0", "FRACTALPUS_BUS_COMPACT_S0_BIN")
    if binary is None:
        pytest.skip("bus_compact_s0 native binary not built in this environment")

    ver = _run_cli(binary, ["--version"])
    assert ver.returncode == 0
    assert "bus_compact_s0" in ver.stdout

    jsonl = (
        '{"sender":"w1","topic":"hb","seq":1}\n'
        '{"sender":"w1","topic":"hb","seq":2}\n'
        '{"sender":"w1","topic":"hb","kind":"DONE","seq":3}\n'
        '{"sender":"w2","topic":"hb","seq":1}'
    )
    req = json.dumps({"op": "compact", "jsonl": jsonl, "strict": False})
    t0 = time.perf_counter()
    proc = _run_cli(binary, [], stdin_payload=req)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert proc.returncode == 0
    native = json.loads(proc.stdout)
    expected = _ref_compact_jsonl(jsonl)
    for key, val in expected.items():
        assert native[key] == val
    assert elapsed_ms < 5000.0

    bad = _run_cli(binary, [], stdin_payload="{not-json")
    assert bad.returncode == 1
    assert json.loads(bad.stdout)["error_code"] == "INVALID_JSON"


def test_bus_envelope_lint_s0_native_parity_and_latency() -> None:
    binary = _find_binary("bus_envelope_lint_s0", "FRACTALPUS_BUS_ENVELOPE_LINT_S0_BIN")
    if binary is None:
        pytest.skip("bus_envelope_lint_s0 native binary not built in this environment")

    ver = _run_cli(binary, ["--version"])
    assert ver.returncode == 0
    assert "bus_envelope_lint_s0" in ver.stdout

    env_payload = {
        "id": "msg-1",
        "sender": "l2-coord",
        "recipient": "l3-worker",
        "kind": "directive",
        "priority": "high",
        "timestamp": "2026-12-31T02:00:00Z",
        "body": "hello",
        "raw_line_bytes": 64,
    }
    t0 = time.perf_counter()
    proc = _run_cli(binary, [], stdin_payload=json.dumps({"op": "lint_envelope", "envelope": env_payload}))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert proc.returncode == 0
    native = json.loads(proc.stdout)
    expected = _ref_lint_envelope(env_payload)
    assert native["valid"] == expected["valid"]
    assert native["errors"] == expected["errors"]
    assert elapsed_ms < 5000.0

    bad = _run_cli(binary, [], stdin_payload=json.dumps({"op": "lint_envelope"}))
    assert bad.returncode == 1
    assert json.loads(bad.stdout)["error_code"] == "MISSING_ENVELOPE"
