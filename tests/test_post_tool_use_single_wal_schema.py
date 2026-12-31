"""Behavioral tests for Issue #6105: single canonical WAL write per PostToolUse event.

Ensures `hooks/post_tool_use_dispatcher.py` never writes duplicate dual-schema
records to `.ops/trajectory_wal.jsonl` when the native Blood hook or IPC daemon
handles the event, while preserving fail-open fallback writes when native is
disabled, unavailable, or fails.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from hooks import post_tool_use_dispatcher as dispatcher


def _make_payload(
    repo_root: Path,
    command: str,
    *,
    tool: str = "run_command",
    exit_code: int = 0,
    cwd: str | None = None,
) -> dict[str, Any]:
    return {
        "hook_event_name": "PostToolUse",
        "tool_name": tool,
        "cwd": cwd if cwd is not None else str(repo_root),
        "workspace_root": str(repo_root),
        "tool_input": {"CommandLine": command},
        "tool_result": {"exit_code": exit_code, "stdout": "ok"},
    }


def _read_wal(repo_root: Path) -> list[dict[str, Any]]:
    wal_path = repo_root / ".ops" / "trajectory_wal.jsonl"
    if not wal_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in wal_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped:
            rows.append(json.loads(stripped))
    return rows


def test_python_fallback_writes_exactly_one_canonical_record(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    payload = _make_payload(
        tmp_path,
        "fractalpus do my-portal",
        tool="bash",
        exit_code=0,
    )
    dispatcher.dispatch_post_tool_use(payload, allow_native=False)

    rows = _read_wal(tmp_path)
    assert len(rows) == 1
    rec = rows[0]
    required = {"ts", "tool", "command", "exit_code", "cwd", "smartscript_id"}
    assert required.issubset(rec.keys())
    assert isinstance(rec["ts"], str) and rec["ts"].endswith("Z")
    assert rec["tool"] == "bash"
    assert rec["command"] == "fractalpus do my-portal"
    assert rec["exit_code"] == 0
    assert rec["smartscript_id"] == "my-portal"


def test_native_ok_skips_python_wal_write_preventing_duplicate(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    wal_path = ops_dir / "trajectory_wal.jsonl"

    def _fake_native_phase(
        phase: str,
        payload: dict[str, Any],
        *,
        event: Any = None,
        include_user_bins: bool = False,
    ) -> Any:
        assert phase == "post-tool-use"
        # Simulate jit_wal_post.blood writing its own single WAL record.
        native_row = {
            "ts_ns": 123456789,
            "tool": "run_command",
            "command": "echo native-owned",
            "exit_code": 0,
            "source": "native_blood",
        }
        wal_path.write_text(json.dumps(native_row) + "\n", encoding="utf-8")
        return SimpleNamespace(ok=True, response={}, certified_s0=True)

    fake_nc = SimpleNamespace(
        try_native_hook_phase=_fake_native_phase,
        is_double_check_s0_enabled=lambda: False,
    )
    monkeypatch.setattr(dispatcher, "_get_native_cutover", lambda: fake_nc)

    payload = _make_payload(tmp_path, "echo native-owned", tool="run_command", exit_code=0)
    dispatcher.dispatch_post_tool_use(payload, allow_native=True)

    rows = _read_wal(tmp_path)
    assert len(rows) == 1, f"Expected 1 WAL record, got {len(rows)}: {rows}"
    assert rows[0]["source"] == "native_blood"


def test_native_failure_falls_back_to_single_python_wal_record(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)

    def _fake_native_fail(
        phase: str,
        payload: dict[str, Any],
        *,
        event: Any = None,
        include_user_bins: bool = False,
    ) -> Any:
        return SimpleNamespace(ok=False, response=None, certified_s0=False)

    fake_nc = SimpleNamespace(
        try_native_hook_phase=_fake_native_fail,
        is_double_check_s0_enabled=lambda: False,
    )
    monkeypatch.setattr(dispatcher, "_get_native_cutover", lambda: fake_nc)
    monkeypatch.setattr(dispatcher, "_try_s0_daemon_fallback", lambda payload, event: None)

    payload = _make_payload(tmp_path, "echo fallback-after-fail", tool="run_command", exit_code=3)
    dispatcher.dispatch_post_tool_use(payload, allow_native=True)

    rows = _read_wal(tmp_path)
    assert len(rows) == 1
    assert rows[0]["command"] == "echo fallback-after-fail"
    assert rows[0]["exit_code"] == 3


def test_native_exception_falls_back_to_single_python_wal_record(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)

    def _fake_native_boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("native binary unavailable")

    fake_nc = SimpleNamespace(
        try_native_hook_phase=_fake_native_boom,
        is_double_check_s0_enabled=lambda: False,
    )
    monkeypatch.setattr(dispatcher, "_get_native_cutover", lambda: fake_nc)
    monkeypatch.setattr(dispatcher, "_try_s0_daemon_fallback", lambda payload, event: None)

    payload = _make_payload(tmp_path, "echo fallback-after-exc", tool="bash", exit_code=1)
    dispatcher.dispatch_post_tool_use(payload, allow_native=True)

    rows = _read_wal(tmp_path)
    assert len(rows) == 1
    assert rows[0]["command"] == "echo fallback-after-exc"
    assert rows[0]["exit_code"] == 1


def test_daemon_fallback_skips_outer_duplicate_wal_write(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)

    fake_nc = SimpleNamespace(
        try_native_hook_phase=lambda *a, **kw: SimpleNamespace(ok=False, response=None, certified_s0=False),
        is_double_check_s0_enabled=lambda: False,
    )
    monkeypatch.setattr(dispatcher, "_get_native_cutover", lambda: fake_nc)
    monkeypatch.setattr(
        dispatcher,
        "_try_s0_daemon_fallback",
        lambda payload, event: {"additionalContext": "handled-by-daemon"},
    )

    payload = _make_payload(tmp_path, "echo daemon-owned", tool="run_command", exit_code=0)
    resp = dispatcher.dispatch_post_tool_use(payload, allow_native=True)

    assert resp.get("additionalContext") == "handled-by-daemon"
    assert _read_wal(tmp_path) == []


def test_multiple_events_append_in_order_without_duplicates(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    commands = ["echo first", "echo second", "echo third"]
    for idx, cmd in enumerate(commands):
        dispatcher.dispatch_post_tool_use(
            _make_payload(tmp_path, cmd, tool="run_command", exit_code=idx),
            allow_native=False,
        )

    rows = _read_wal(tmp_path)
    assert [r["command"] for r in rows] == commands
    assert [r["exit_code"] for r in rows] == [0, 1, 2]


def test_empty_payload_writes_no_wal_record(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    assert dispatcher.dispatch_post_tool_use({}, allow_native=False) == {}
    assert _read_wal(tmp_path) == []
