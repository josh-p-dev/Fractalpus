"""Tests for Tier-1 Tool-Scoped Scar Hint PreToolUse Cell (Issue #8378)."""
from __future__ import annotations

import ast
import json
import time
from pathlib import Path

import pytest

from hooks.pre_tool_use_cells import tier1_scar_hint_cell as cell

_CELL_PATH = Path(__file__).resolve().parent.parent / "hooks" / "pre_tool_use_cells" / "tier1_scar_hint_cell.py"


@pytest.fixture(autouse=True)
def _clean_cell_state() -> None:
    cell.reset_debounce_state()
    cell.reset_index_cache()


def _write_scar_index(tmp_path: Path, scars: list[dict]) -> Path:
    idx = tmp_path / "scars.json"
    idx.write_text(json.dumps({"scars": scars}), encoding="utf-8")
    return idx


def test_unscarred_path_and_command_return_empty_under_1ms(tmp_path: Path) -> None:
    idx = _write_scar_index(
        tmp_path,
        [
            {
                "scar_id": "scar-001",
                "paths": ["scripts/danger.py"],
                "command_patterns": ["rm -rf"],
                "hint": "Avoid touching scripts/danger.py directly.",
            }
        ],
    )
    # Warm the index cache once before measuring steady-state fast path.
    cell.evaluate(
        {"tool_input": {"file_path": "README.md"}, "session_id": "warm"},
        scar_index_path=idx,
    )

    # Warm the index cache once before measuring steady-state lookup latency.
    cell.evaluate(
        {"tool_input": {"file_path": "README.md"}, "session_id": "warm"},
        scar_index_path=idx,
    )

    t0 = time.perf_counter()
    res_path = cell.evaluate(
        {"tool_input": {"file_path": "docs/guide.md"}, "session_id": "s1"},
        scar_index_path=idx,
    )
    dt_path_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    res_cmd = cell.evaluate(
        {"tool_input": {"CommandLine": "git status -s"}, "session_id": "s1"},
        scar_index_path=idx,
    )
    dt_cmd_ms = (time.perf_counter() - t1) * 1000.0

    assert res_path == {}
    assert res_cmd == {}
    assert dt_path_ms < 1.0, f"unscarred path took {dt_path_ms:.3f}ms"
    assert dt_cmd_ms < 1.0, f"unscarred cmd took {dt_cmd_ms:.3f}ms"


def test_scarred_path_and_command_return_bounded_hint_under_5ms(tmp_path: Path) -> None:
    long_hint = "Watch out for encoding errors on Windows PowerShell. " * 20
    idx = _write_scar_index(
        tmp_path,
        [
            {
                "scar_id": "scar-path-1",
                "paths": ["hooks/pre_tool_use_dispatcher.py"],
                "hint": long_hint,
            },
            {
                "scar_id": "scar-cmd-1",
                "command_patterns": [r"anti_theater_guard\.py\s+--files"],
                "hint": "Pass --strict --include-tests and quote Windows paths.",
            },
        ],
    )

    # Warm the index cache once before measuring steady-state lookup latency.
    cell.evaluate(
        {"tool_input": {"file_path": "README.md"}, "session_id": "warm"},
        scar_index_path=idx,
    )

    t0 = time.perf_counter()
    res_path = cell.evaluate(
        {
            "tool_input": {"file_path": r"D:\repo\hooks\pre_tool_use_dispatcher.py"},
            "session_id": "s1",
        },
        scar_index_path=idx,
    )
    dt_path_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    res_cmd = cell.evaluate(
        {
            "tool_input": {"CommandLine": "python -B scripts/anti_theater_guard.py --files foo.py"},
            "session_id": "s1",
        },
        scar_index_path=idx,
    )
    dt_cmd_ms = (time.perf_counter() - t1) * 1000.0

    assert "additionalContext" in res_path
    assert "scar-path-1" in res_path["additionalContext"]
    assert len(res_path["additionalContext"]) <= 400
    assert dt_path_ms < 5.0, f"scarred path took {dt_path_ms:.3f}ms"

    assert "additionalContext" in res_cmd
    assert "scar-cmd-1" in res_cmd["additionalContext"]
    assert len(res_cmd["additionalContext"]) <= 400
    assert dt_cmd_ms < 5.0, f"scarred cmd took {dt_cmd_ms:.3f}ms"


def test_repeat_same_session_and_scar_id_is_debounced(tmp_path: Path) -> None:
    idx = _write_scar_index(
        tmp_path,
        [
            {
                "scar_id": "scar-dup",
                "paths": ["src/core.py"],
                "hint": "Check locking invariant before editing.",
            }
        ],
    )
    payload = {"tool_input": {"file_path": "src/core.py"}, "session_id": "sess-a"}

    first = cell.evaluate(payload, scar_index_path=idx)
    second = cell.evaluate(payload, scar_index_path=idx)

    assert "additionalContext" in first
    assert second == {}


def test_different_session_or_different_scar_id_emits(tmp_path: Path) -> None:
    idx = _write_scar_index(
        tmp_path,
        [
            {
                "scar_id": "scar-a",
                "paths": ["src/mod.py"],
                "hint": "Hint A.",
            },
            {
                "scar_id": "scar-b",
                "paths": ["src/mod.py"],
                "hint": "Hint B.",
            },
        ],
    )
    p_s1 = {"tool_input": {"file_path": "src/mod.py"}, "session_id": "sess-1"}
    p_s2 = {"tool_input": {"file_path": "src/mod.py"}, "session_id": "sess-2"}

    r1 = cell.evaluate(p_s1, scar_index_path=idx)
    r2 = cell.evaluate(p_s1, scar_index_path=idx)
    r3 = cell.evaluate(p_s1, scar_index_path=idx)
    r4 = cell.evaluate(p_s2, scar_index_path=idx)

    assert "scar-a" in r1["additionalContext"]
    assert "scar-b" in r2["additionalContext"]
    assert r3 == {}
    assert "scar-a" in r4["additionalContext"]


def test_zero_top_level_fractalpus_imports() -> None:
    tree = ast.parse(_CELL_PATH.read_text(encoding="utf-8"), filename=str(_CELL_PATH))
    forbidden: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "fractalpus" or alias.name.startswith("fractalpus."):
                    forbidden.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "fractalpus" or mod.startswith("fractalpus."):
                forbidden.append(mod)
    assert forbidden == [], f"Unexpected top-level fractalpus imports: {forbidden}"


def test_fail_open_on_missing_or_malformed_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = tmp_path / "does_not_exist.json"
    assert (
        cell.evaluate(
            {"tool_input": {"file_path": "a.py"}, "session_id": "s1"},
            scar_index_path=missing,
        )
        == {}
    )

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json!!!", encoding="utf-8")
    assert (
        cell.evaluate(
            {"tool_input": {"file_path": "a.py"}, "session_id": "s1"},
            scar_index_path=corrupt,
        )
        == {}
    )

    monkeypatch.setenv("FRACTALPUS_SCAR_INDEX_PATH", str(corrupt))
    assert cell.handle_payload({"tool_input": {"CommandLine": "echo hi"}, "session_id": "s2"}) == {}
