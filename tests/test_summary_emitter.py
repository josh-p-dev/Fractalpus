"""Unit tests for scripts.summary_emitter."""

from __future__ import annotations

import datetime
import enum
import io
import json
import pathlib
import sys

# Ensure worktree root is importable if pytest is invoked directly.
_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.summary_emitter import MAX_SUMMARY_BYTES, emit_summary, format_summary


class _SampleStatus(enum.Enum):
    OK = "ok"
    FAILED = "failed"


class _CustomObj:
    def __str__(self) -> str:
        return "custom-value"


def test_compact_single_line_output() -> None:
    payload = {"b": 1, "a": "line1\nline2", "c": [1, 2, 3]}
    result = format_summary(payload)

    assert "\n" not in result
    assert "\r" not in result
    assert result == '{"a":"line1\\nline2","b":1,"c":[1,2,3]}'
    assert json.loads(result) == payload


def test_key_ordering() -> None:
    payload = {"z": 1, "a": 2, "m": 3}

    sorted_out = format_summary(payload, sort_keys=True)
    assert list(json.loads(sorted_out).keys()) == ["a", "m", "z"]
    assert sorted_out == '{"a":2,"m":3,"z":1}'

    unsorted_out = format_summary(payload, sort_keys=False)
    assert list(json.loads(unsorted_out).keys()) == ["z", "a", "m"]
    assert unsorted_out == '{"z":1,"a":2,"m":3}'


def test_deterministic_truncation_under_2kb() -> None:
    payload = {
        "status": "ok",
        "items": [f"item-{i}-" + ("x" * 100) for i in range(40)],
        "message": "y" * 3000,
    }

    first = format_summary(payload)
    second = format_summary(payload)

    assert first == second
    assert "\n" not in first
    assert len(first.encode("utf-8")) <= MAX_SUMMARY_BYTES
    assert len(first.encode("utf-8")) < 2048

    parsed = json.loads(first)
    assert parsed["truncated"] is True


def test_non_ascii_utf8_byte_budget() -> None:
    # Each emoji / CJK char is 3-4 UTF-8 bytes.
    payload = {"text": "日本語テスト🚀" * 200}

    result = format_summary(payload)
    assert len(result.encode("utf-8")) <= MAX_SUMMARY_BYTES
    assert len(result.encode("utf-8")) < 2048

    parsed = json.loads(result)
    assert parsed["truncated"] is True

    # Small non-ASCII payload should remain intact and unescaped.
    small = {"msg": "café 日本語 🚀"}
    small_out = format_summary(small)
    assert "café 日本語 🚀" in small_out
    assert json.loads(small_out) == small


def test_special_types_serialization() -> None:
    dt = datetime.datetime(2026, 12, 21, 10, 30, 0, tzinfo=datetime.timezone.utc)
    payload = {
        "path": pathlib.Path("scripts/summary_emitter.py"),
        "set": {"b", "a", "c"},
        "frozenset": frozenset([3, 1, 2]),
        "enum": _SampleStatus.OK,
        "datetime": dt,
        "custom": _CustomObj(),
    }

    result = format_summary(payload)
    parsed = json.loads(result)

    assert parsed["path"] == str(pathlib.Path("scripts/summary_emitter.py"))
    assert parsed["set"] == ["a", "b", "c"]
    assert parsed["frozenset"] == [1, 2, 3]
    assert parsed["enum"] == "ok"
    assert parsed["datetime"] == dt.isoformat()
    assert parsed["custom"] == "custom-value"


def test_emit_summary_stream_and_capsys(capsys) -> None:
    payload = {"b": 2, "a": 1}

    buf = io.StringIO()
    returned_buf = emit_summary(payload, stream=buf)
    assert returned_buf == '{"a":1,"b":2}'
    assert buf.getvalue() == '{"a":1,"b":2}\n'

    returned_stdout = emit_summary(payload)
    captured = capsys.readouterr()
    assert returned_stdout == '{"a":1,"b":2}'
    assert captured.out == '{"a":1,"b":2}\n'
    assert captured.err == ""
