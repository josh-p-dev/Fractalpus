"""Real behavioral tests for Issue #4825:
1. Single Canonical WAL (`.ops/trajectory_wal.jsonl`) in `hooks/post_tool_use_dispatcher.py`.
2. Persistent Reflex Crystallization in `hooks/composition_reflex_hook.py`.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from hooks import _hook_envelope as hook_env
from hooks import composition_reflex_hook as reflex_hook
from hooks import post_tool_use_dispatcher as dispatcher


def _make_shell_payload(
    tmp_path: Path,
    command: str,
    *,
    tool: str = "run_command",
    exit_code: int = 0,
    cwd: str | None = None,
) -> dict[str, Any]:
    work_dir = cwd if cwd is not None else str(tmp_path)
    return {
        "hook_event_name": "PostToolUse",
        "tool_name": tool,
        "cwd": work_dir,
        "workspace_root": str(tmp_path),
        "tool_input": {"CommandLine": command},
        "tool_result": {"exit_code": exit_code, "stdout": "ok"},
    }


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    assert path.is_file(), f"Expected JSONL file to exist: {path}"
    records: list[dict[str, Any]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        assert stripped, f"Unexpected blank line at {path}:{lineno}"
        parsed = json.loads(stripped)
        assert isinstance(parsed, dict), f"Expected JSON object at {path}:{lineno}"
        records.append(parsed)
    return records


def _assert_no_leftover_temp_or_split_wal(root: Path) -> None:
    for p in root.rglob("*"):
        name = p.name
        assert name != "tool_wal.jsonl", f"Forbidden split WAL found: {p}"
        assert not name.endswith(".tmp"), f"Leftover .tmp file found: {p}"
        assert not name.endswith(".blood-tmp"), f"Leftover .blood-tmp file found: {p}"


class TestCanonicalWAL:
    def test_dispatch_writes_canonical_wal_and_extracts_smartscript_id(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
        payloads = [
            _make_shell_payload(tmp_path, "echo hello world", tool="run_command", exit_code=0),
            _make_shell_payload(tmp_path, "fractalpus do my-portal", tool="bash", exit_code=0),
            _make_shell_payload(
                tmp_path,
                "fractalpus smartscripts run my-other-portal --json",
                tool="run_command",
                exit_code=2,
            ),
        ]
        for payload in payloads:
            dispatcher.dispatch_post_tool_use(payload, allow_native=False)

        wal_path = tmp_path / ".ops" / "trajectory_wal.jsonl"
        records = _read_jsonl(wal_path)
        assert len(records) == 3

        required_keys = {"ts", "tool", "command", "exit_code", "cwd", "smartscript_id"}
        for rec in records:
            assert required_keys.issubset(rec.keys())
            assert isinstance(rec["ts"], str) and rec["ts"].endswith("Z")
            assert isinstance(rec["tool"], str) and rec["tool"]
            assert isinstance(rec["command"], str) and rec["command"]
            assert isinstance(rec["cwd"], str)

        assert records[0]["tool"] == "run_command"
        assert records[0]["exit_code"] == 0
        assert records[0]["smartscript_id"] is None

        assert records[1]["tool"] == "bash"
        assert records[1]["exit_code"] == 0
        assert records[1]["smartscript_id"] == "my-portal"

        assert records[2]["tool"] == "run_command"
        assert records[2]["exit_code"] == 2
        assert records[2]["smartscript_id"] == "my-other-portal"

        _assert_no_leftover_temp_or_split_wal(tmp_path)

    def test_wal_redacts_secrets_and_machine_local_paths(self, tmp_path: Path) -> None:
        (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
        # Construct synthetic secrets dynamically so static scanners do not flag test fixtures.
        fake_openai = "sk-proj-" + ("A1b2C3d4" * 4)
        fake_ghp = "ghp_" + ("Z9y8X7w6" * 5)
        fake_bearer = "Bearer " + ("tok12345" * 4)
        win_path = "C:\\" + "Users\\" + "alice\\secret\\file.txt"
        mac_path = "/" + "Users/" + "bob/proj/config.json"
        linux_path = "/" + "home/" + "carol/work/notes.md"

        cmd = (
            f"curl -H '{fake_bearer}' "
            f"--key {fake_openai} --gh {fake_ghp} "
            f"{win_path} {mac_path} {linux_path}"
        )
        payload = _make_shell_payload(tmp_path, cmd, tool="bash", exit_code=0, cwd=mac_path)
        dispatcher.dispatch_post_tool_use(payload, allow_native=False)

        wal_path = tmp_path / ".ops" / "trajectory_wal.jsonl"
        raw = wal_path.read_text(encoding="utf-8")
        assert fake_openai not in raw
        assert fake_ghp not in raw
        assert fake_bearer not in raw
        assert win_path not in raw
        assert mac_path not in raw
        assert linux_path not in raw
        assert "alice" not in raw
        assert "bob" not in raw
        assert "carol" not in raw

        records = _read_jsonl(wal_path)
        assert len(records) == 1
        _assert_no_leftover_temp_or_split_wal(tmp_path)

    def test_wal_bounded_rotation_preserves_valid_tail(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
        max_bytes = 2048
        monkeypatch.setenv("FRACTALPUS_WAL_MAX_BYTES", str(max_bytes))

        rec_fn = getattr(dispatcher, "_record_canonical_wal", None)
        assert callable(rec_fn), "Expected dispatcher._record_canonical_wal to exist"

        total_records = 60
        for i in range(total_records):
            payload = _make_shell_payload(
                tmp_path,
                f"echo bounded-wal-entry-{i:03d} " + ("x" * 40),
                tool="run_command",
                exit_code=i % 2,
            )
            event = hook_env.parse_hook_event(payload, default_event=hook_env.EventType.POST_TOOL_USE)
            rec_fn(payload, event, hook_env, max_bytes=max_bytes)

        wal_path = tmp_path / ".ops" / "trajectory_wal.jsonl"
        assert wal_path.is_file()
        assert wal_path.stat().st_size <= max_bytes

        records = _read_jsonl(wal_path)
        assert len(records) >= 1
        assert f"bounded-wal-entry-{total_records - 1:03d}" in records[-1]["command"]
        assert not any("bounded-wal-entry-000" in r["command"] for r in records)

        _assert_no_leftover_temp_or_split_wal(tmp_path)

    def test_wal_warm_path_under_1ms_average(self, tmp_path: Path) -> None:
        (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
        rec_fn = getattr(dispatcher, "_record_canonical_wal", None)
        assert callable(rec_fn), "Expected dispatcher._record_canonical_wal to exist"

        payload = _make_shell_payload(tmp_path, "pytest -q tests/unit", tool="run_command", exit_code=0)
        event = hook_env.parse_hook_event(payload, default_event=hook_env.EventType.POST_TOOL_USE)

        # Warmup call (creates `.ops/trajectory_wal.jsonl` and primes caches).
        rec_fn(payload, event, hook_env)

        iterations = 100
        t0 = time.perf_counter_ns()
        for _ in range(iterations):
            rec_fn(payload, event, hook_env)
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        avg_ms = elapsed_ms / iterations
        assert avg_ms < 1.0, f"Expected <1.0ms average warm WAL append, got {avg_ms:.3f}ms"

        _assert_no_leftover_temp_or_split_wal(tmp_path)


class TestPersistentReflexCrystallization:
    def test_recurring_command_persists_draft_and_notice_with_dedup(
        self, tmp_path: Path
    ) -> None:
        reflex_hook.clear_portal_index_cache()
        cmd = "pytest -q tests/unit/test_alpha.py"
        payload = _make_shell_payload(tmp_path, cmd, tool="run_command", exit_code=0)

        # Trigger 3x to cross default recurrence threshold.
        for _ in range(3):
            reflex_hook.handle_event(payload, repo_root=tmp_path, recurrence_threshold=3)

        drafts_dir = tmp_path / ".ops" / "smartscripts" / "reflex_drafts"
        assert drafts_dir.is_dir(), f"Expected reflex_drafts dir at {drafts_dir}"
        draft_files = sorted(drafts_dir.glob("*.smartscript.json"))
        assert len(draft_files) == 1

        draft = json.loads(draft_files[0].read_text(encoding="utf-8"))
        assert draft["schema_version"] == "smartscript.v2"
        portal_id = draft["portal_id"]
        assert isinstance(portal_id, str) and portal_id
        assert draft_files[0].name == f"{portal_id}.smartscript.json"
        assert isinstance(draft.get("steps"), list) and len(draft["steps"]) > 0

        notices_path = tmp_path / ".ops" / "smartscripts" / "pending_pre_invocation_notices.json"
        assert notices_path.is_file(), f"Expected notices file at {notices_path}"
        notices_data = json.loads(notices_path.read_text(encoding="utf-8"))
        assert isinstance(notices_data, dict)
        notices = notices_data.get("notices")
        assert isinstance(notices, list) and len(notices) == 1

        notice = notices[0]
        assert notice["portal_id"] == portal_id
        expected_rel = f".ops/smartscripts/reflex_drafts/{portal_id}.smartscript.json"
        assert notice["draft_path"] == expected_rel
        assert "\\" not in notice["draft_path"]
        assert isinstance(notice.get("summary"), str) and notice["summary"]
        assert isinstance(notice.get("ts"), str) and notice["ts"].endswith("Z")

        # Repeat 3x to trigger crystallization again and verify deduplication by portal_id.
        for _ in range(3):
            reflex_hook.handle_event(payload, repo_root=tmp_path, recurrence_threshold=3)

        notices_after = json.loads(notices_path.read_text(encoding="utf-8"))["notices"]
        matching = [n for n in notices_after if n.get("portal_id") == portal_id]
        assert len(matching) == 1, f"Expected deduplicated notice for {portal_id}, got {len(matching)}"

        _assert_no_leftover_temp_or_split_wal(tmp_path)

    def test_controller_observe_direct_fresh_repo(self, tmp_path: Path) -> None:
        # Fresh tmp_path without `.ops` directory.
        assert not (tmp_path / ".ops").exists()
        ctrl = reflex_hook.CompositionReflexController(
            tmp_path,
            recurrence_threshold=3,
            persist=True,
        )
        cmd = "ruff check src/app.py"
        for _ in range(2):
            r = ctrl.observe(cmd)
            assert r.state == "IDLE"
        receipt = ctrl.observe(cmd)
        assert receipt.state == "RESUME"
        assert receipt.verification is not None and receipt.verification.passed
        assert receipt.draft is not None

        draft_path = (
            tmp_path
            / ".ops"
            / "smartscripts"
            / "reflex_drafts"
            / f"{receipt.draft.portal_id}.smartscript.json"
        )
        assert draft_path.is_file()
        assert os.path.getsize(draft_path) > 0
        _assert_no_leftover_temp_or_split_wal(tmp_path)
