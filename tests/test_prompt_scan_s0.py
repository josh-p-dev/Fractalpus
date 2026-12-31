"""Tests for the Pure-Blood S0 prompt anchor & slash-command scanner bridge."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.prompts.native_scan_bridge import (
    extract_prompt_anchors,
    resolve_prompt_scan_s0_binary,
    scan_prompt_and_commands,
    scan_slash_commands,
)


def test_trailing_punctuation_stripping() -> None:
    text = (
        "@prompt:AmbitionMaxx. @prompt:Foo, (@prompt:Bar) @prompt:Baz! "
        "@prompt:Qux? @prompt:Quux; @prompt:Corge: @prompt:Grault] "
        '"@prompt:Garply" \'@prompt:Waldo\''
    )
    res = scan_prompt_and_commands(text, force_python=True)
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert res["fallback_reason"] == "force_python"
    assert [m["name"] for m in res["prompts"]] == [
        "AmbitionMaxx",
        "Foo",
        "Bar",
        "Baz",
        "Qux",
        "Quux",
        "Corge",
        "Grault",
        "Garply",
        "Waldo",
    ]


def test_fenced_code_blocks_skipped_backticks_and_tildes() -> None:
    text = (
        "Before @prompt:Real1 /status\n"
        "```markdown\n"
        "@prompt:InsideBacktick /hidden1 [h](slashCommand;hidden1)\n"
        "```\n"
        "Middle @prompt:Real2\n"
        "~~~~\n"
        "~~~\n"
        "@prompt:StillInsideTilde /hidden2\n"
        "~~~~\n"
        "After @prompt:Real3 /plan\n"
    )
    res = scan_prompt_and_commands(text, force_python=True)
    assert res["fenced_blocks_skipped"] == 2
    assert [m["name"] for m in res["prompts"]] == ["Real1", "Real2", "Real3"]
    assert [m["name"] for m in res["bare_slash_commands"]] == ["status", "plan"]
    assert res["dual_surface_commands"] == []


def test_inline_backtick_spans_single_and_double() -> None:
    text = (
        "Keep @prompt:One, skip `@prompt:Skip1 /skipcmd [s](slashCommand;skip)`, "
        "skip ``@prompt:Skip2 `still inside` /skip2``, keep @prompt:Two /go."
    )
    res = scan_prompt_and_commands(text, force_python=True)
    assert [m["name"] for m in res["prompts"]] == ["One", "Two"]
    assert [m["name"] for m in res["bare_slash_commands"]] == ["go"]
    assert res["dual_surface_commands"] == []


def test_url_and_file_path_exclusion() -> None:
    text = (
        "URLs: https://example.com/status http://localhost/plan "
        "file:///etc/hosts mailto:a@b.com ftp://files.example.com/get\n"
        "Paths: /usr/bin/python /tmp/foo.txt a/b/c ./plan\n"
        "Actual: /ship\n"
    )
    res = scan_prompt_and_commands(text, force_python=True)
    assert [m["name"] for m in res["bare_slash_commands"]] == ["ship"]
    assert res["prompts"] == []


def test_dual_surface_vs_bare_slash_commands() -> None:
    text = (
        "Use [ambitionmaxx](slashCommand;ambitionmaxx) and [ship](slashCommand;ship) "
        "plus /status and /plan."
    )
    res = scan_prompt_and_commands(text, force_python=True)
    assert [m["name"] for m in res["dual_surface_commands"]] == ["ambitionmaxx", "ship"]
    assert [m["name"] for m in res["bare_slash_commands"]] == ["status", "plan"]


def test_email_and_identifier_prefix_not_matched() -> None:
    text = "user@prompt:Nope foo_@prompt:Nope2 bar-@prompt:Nope3 @prompt:Yes"
    res = scan_prompt_and_commands(text, force_python=True)
    assert [m["name"] for m in res["prompts"]] == ["Yes"]


def test_dedup_order_and_utf8_byte_offsets_and_lines() -> None:
    text = (
        "héllo 🚀 line\n"
        "First @prompt:Alpha then @prompt:Beta then @prompt:Alpha\n"
        "Cmd /Status then /status then [Ship](slashCommand;Ship) then [ship](slashCommand;ship)\n"
    )
    data = text.encode("utf-8")
    res = scan_prompt_and_commands(text, force_python=True)

    assert res["prompts"] == [
        {"name": "Alpha", "byte_offset": data.index(b"@prompt:Alpha"), "line": 2},
        {"name": "Beta", "byte_offset": data.index(b"@prompt:Beta"), "line": 2},
    ]
    assert res["bare_slash_commands"] == [
        {"name": "Status", "byte_offset": data.index(b"/Status"), "line": 3},
    ]
    assert res["dual_surface_commands"] == [
        {"name": "Ship", "byte_offset": data.index(b"[Ship](slashCommand;Ship)"), "line": 3},
    ]


def test_helper_functions() -> None:
    text = "Run @prompt:First and @prompt:Second with [go](slashCommand;go) and /check."
    assert extract_prompt_anchors(text, force_python=True) == ["First", "Second"]

    slash_res = scan_slash_commands(text, force_python=True)
    assert slash_res["backend"] == "python_fallback"
    assert slash_res["used_native"] is False
    assert slash_res["fallback_reason"] == "force_python"
    assert slash_res["fenced_blocks_skipped"] == 0
    assert [m["name"] for m in slash_res["dual_surface_commands"]] == ["go"]
    assert [m["name"] for m in slash_res["bare_slash_commands"]] == ["check"]


def test_env_disable_and_missing_binary_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("FRACTALPUS_PROMPT_SCAN_S0_DISABLE", "1")
    res_disabled = scan_prompt_and_commands("@prompt:One")
    assert res_disabled["backend"] == "python_fallback"
    assert res_disabled["used_native"] is False
    assert res_disabled["fallback_reason"] == "disabled_by_env"

    monkeypatch.delenv("FRACTALPUS_PROMPT_SCAN_S0_DISABLE", raising=False)
    missing = tmp_path / "does_not_exist_prompt_scan_s0.exe"
    assert resolve_prompt_scan_s0_binary(binary_path=missing) is None
    res_missing = scan_prompt_and_commands("@prompt:One", binary_path=missing)
    assert res_missing["backend"] == "python_fallback"
    assert res_missing["used_native"] is False
    assert res_missing["fallback_reason"] == "native_binary_not_found"


@pytest.mark.skipif(
    resolve_prompt_scan_s0_binary() is None,
    reason="prompt_scan_s0 native binary not built",
)
def test_native_blood_s0_parity() -> None:
    text = (
        "héllo 🚀 prefix\n"
        "Run @prompt:AmbitionMaxx. (@prompt:Bar) \"@prompt:Garply\" user@prompt:Nope\n"
        "Skip `@prompt:Inline1 /inline1` and ``@prompt:Inline2 `nested` /inline2``.\n"
        "```python\n"
        "@prompt:Fenced1 /fenced1 [f](slashCommand;fenced1)\n"
        "```\n"
        "~~~~\n"
        "~~~\n"
        "@prompt:Fenced2 /fenced2\n"
        "~~~~\n"
        "URLs https://example.com/status http://localhost/plan file:///etc/hosts mailto:a@b.com\n"
        "Paths /usr/bin/python /tmp/foo.txt a/b/c ./plan\n"
        "Live [ambitionmaxx](slashCommand;ambitionmaxx) [Ship](slashCommand;Ship) "
        "[ship](slashCommand;ship) /Status /status /plan @prompt:Bar\n"
    )
    py_res = scan_prompt_and_commands(text, force_python=True)
    native_res = scan_prompt_and_commands(text, force_python=False)

    assert native_res["ok"] is True
    assert native_res["backend"] == "native_blood_s0"
    assert native_res["used_native"] is True
    assert native_res["fallback_reason"] is None

    assert native_res["prompts"] == py_res["prompts"]
    assert native_res["dual_surface_commands"] == py_res["dual_surface_commands"]
    assert native_res["bare_slash_commands"] == py_res["bare_slash_commands"]
    assert native_res["fenced_blocks_skipped"] == py_res["fenced_blocks_skipped"]
