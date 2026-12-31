"""Parity tests for native Blood hook dispatch across all 5 hook events and aliases."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOKS_DIR = REPO_ROOT / "fractalpus-native" / "hooks"
MAIN_BLOOD = HOOKS_DIR / "main.blood"
DISPATCHERS_BLOOD = HOOKS_DIR / "dispatchers.blood"
CUTOVER_TESTS_BLOOD = HOOKS_DIR / "hook_cutover_tests.blood"

EVENT_ALIASES: dict[str, tuple[str, ...]] = {
    "session-start": ("session-start", "session_start"),
    "stop": ("stop", "session-end", "session_end"),
    "pre-tool-use": ("pre-tool-use", "pre-tool"),
    "pre-invocation": ("pre-invocation",),
    "post-tool-use": ("post-tool-use", "post-tool"),
}

ALL_EVENT_NAMES: tuple[str, ...] = tuple(
    name for aliases in EVENT_ALIASES.values() for name in aliases
)

HANDLER_FUNCTIONS: tuple[str, ...] = (
    "run_session_start",
    "run_stop",
    "run_pre_tool_use",
    "run_pre_invocation",
    "run_post_tool_use",
)


def _find_native_hooks_binary() -> Path | None:
    env_bin = os.environ.get("FRACTALPUS_HOOKS_BIN", "").strip()
    candidates: list[Path] = []
    if env_bin:
        candidates.append(Path(env_bin))
    for name in ("fractalpus-hooks.exe", "fractalpus-hooks"):
        candidates.extend(
            [
                REPO_ROOT / "fractalpus-native" / "build" / name,
                REPO_ROOT / "fractalpus-native" / "target" / "release" / name,
                REPO_ROOT / "fractalpus-native" / "target" / "debug" / name,
            ]
        )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _extract_blood_fn_body(source: str, fn_name: str) -> str:
    match = re.search(rf"priv fn {re.escape(fn_name)}\b.*?{{", source, re.DOTALL)
    assert match is not None, f"Missing function {fn_name} in dispatchers.blood"
    start = match.end() - 1
    if source[match.start() : start].rstrip().endswith("needs"):
        depth = 0
        for idx in range(start, len(source)):
            if source[idx] == "{":
                depth += 1
            elif source[idx] == "}":
                depth -= 1
                if depth == 0:
                    start = source.index("{", idx + 1)
                    break
    depth = 0
    for idx in range(start, len(source)):
        ch = source[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[start : idx + 1]
    raise AssertionError(f"Unclosed function body for {fn_name}")


def test_main_blood_dispatches_all_events_aliases_and_strips_prefix() -> None:
    src = MAIN_BLOOD.read_text(encoding="utf-8")
    assert 'args[0] == "hook" || args[0] == "hooks"' in src
    assert "args[1..]" in src

    for name in ALL_EVENT_NAMES:
        assert f'subcmd == "{name}"' in src, f"Missing dispatch for {name} in main.blood"

    for handler in HANDLER_FUNCTIONS:
        assert f"return {handler}()" in src, f"Missing handler call {handler}() in main.blood"


def test_dispatchers_blood_defines_all_handlers_with_stdin_and_empty_json() -> None:
    src = DISPATCHERS_BLOOD.read_text(encoding="utf-8")

    for handler in HANDLER_FUNCTIONS:
        body = _extract_blood_fn_body(src, handler)
        if handler == "run_pre_invocation":
            assert "run_pre_invocation_with_global(" in body
            helper_body = _extract_blood_fn_body(src, "run_pre_invocation_with_global")
            assert "read_stdin_text()" in helper_body
            assert '"{}"' in helper_body
        elif handler == "run_pre_tool_use":
            assert "read_stdin_text()" in body
            assert "prepare_pre_tool_payload(" in body
            helper_body = _extract_blood_fn_body(src, "prepare_pre_tool_payload")
            assert '"{}"' in helper_body
        else:
            assert "read_stdin_text()" in body, f"{handler} must call read_stdin_text()"
            assert '"{}"' in body, f"{handler} must handle empty JSON fallback"


def test_hook_cutover_tests_blood_covers_all_events_aliases_and_malformed_json() -> None:
    src = CUTOVER_TESTS_BLOOD.read_text(encoding="utf-8")
    assert (
        'test "cutover: all 5 hook events handle empty stdin, malformed JSON, and aliases"'
        in src
    )
    assert '"{not-json"' in src

    for name in ALL_EVENT_NAMES:
        assert f'"{name}"' in src, f"Missing {name} in hook_cutover_tests.blood"


@pytest.mark.parametrize("event_name", ALL_EVENT_NAMES)
def test_native_hooks_binary_live_empty_and_malformed_stdin(event_name: str) -> None:
    binary = _find_native_hooks_binary()
    if binary is None:
        pytest.skip("compiled fractalpus-hooks binary not present on disk")

    for payload in ("", "{}", "{not-json"):
        proc = subprocess.run(
            [str(binary), event_name],
            input=payload,
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
        assert proc.returncode == 0, (
            f"{event_name} exited {proc.returncode} for {payload!r}: {proc.stderr}"
        )
        parsed = json.loads(proc.stdout.strip())
        assert isinstance(parsed, dict)
        if payload == "{not-json" and event_name in ("pre-tool-use", "pre-tool"):
            assert parsed.get("decision") == "deny"
        else:
            assert parsed == {}
