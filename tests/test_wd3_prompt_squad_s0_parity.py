"""WD-3 (#7188) parity and contract tests for prompt_scan_s0 and squad_spec_s0."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from fractalpus.prompts.native_scan_bridge import (
    resolve_prompt_scan_s0_binary,
    scan_prompt_and_commands,
)
from fractalpus.squads.catalog import resolve_squad_spec_s0_binary
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_cli(
    binary: Path,
    args: list[str],
    *,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10.0,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def test_prompt_scan_python_fallback_boundaries_and_unicode() -> None:
    empty = scan_prompt_and_commands("", force_python=True)
    assert empty["ok"] is True
    assert empty["backend"] == "python_fallback"
    assert empty["prompts"] == []
    assert empty["bare_slash_commands"] == []
    assert empty["dual_surface_commands"] == []
    assert empty["fenced_blocks_skipped"] == 0

    text = "caf\u00e9 @prompt:Alpha.\n```\n@prompt:Hidden /skip\n```\n/ship [Go](slashCommand;go)"
    res = scan_prompt_and_commands(text, force_python=True)
    assert res["ok"] is True
    assert res["fenced_blocks_skipped"] == 1
    assert [m["name"] for m in res["prompts"]] == ["Alpha"]
    assert [m["name"] for m in res["bare_slash_commands"]] == ["ship"]
    assert [m["name"] for m in res["dual_surface_commands"]] == ["go"]


def test_prompt_scan_s0_native_cli_parity_and_fail_closed() -> None:
    binary = resolve_prompt_scan_s0_binary(repo_root=REPO_ROOT)
    if binary is None:
        pytest.skip("prompt_scan_s0 binary not built in Python-only CI")

    ver = _run_cli(binary, ["--version"])
    assert ver.returncode == 0
    assert "prompt_scan_s0" in ver.stdout

    sample = "prefix @prompt:One, user@prompt:Nope\n```\n@prompt:Hidden\n```\n/status [Run](slashCommand;run)"
    native_proc = _run_cli(
        binary,
        [],
        stdin_text=json.dumps({"op": "scan", "text": sample}),
    )
    assert native_proc.returncode == 0
    native_json = json.loads(native_proc.stdout)
    py_json = scan_prompt_and_commands(sample, force_python=True)

    assert native_json["ok"] is True
    assert native_json["backend"] == "native_blood_s0"
    assert [m["name"] for m in native_json["prompts"]] == [m["name"] for m in py_json["prompts"]]
    assert [m["name"] for m in native_json["bare_slash_commands"]] == [
        m["name"] for m in py_json["bare_slash_commands"]
    ]
    assert [m["name"] for m in native_json["dual_surface_commands"]] == [
        m["name"] for m in py_json["dual_surface_commands"]
    ]
    assert native_json["fenced_blocks_skipped"] == py_json["fenced_blocks_skipped"]

    bad_proc = _run_cli(binary, [], stdin_text="{not-json")
    assert bad_proc.returncode != 0
    bad_json = json.loads(bad_proc.stdout)
    assert bad_json["ok"] is False
    assert bad_json["error_code"] == "INVALID_JSON"


def test_squad_spec_s0_native_cli_contract_and_fail_closed() -> None:
    binary = resolve_squad_spec_s0_binary(repo_root=REPO_ROOT)
    if binary is None:
        pytest.skip("squad_spec_s0 binary not built in Python-only CI")

    ver = _run_cli(binary, ["--version"])
    assert ver.returncode == 0
    assert "squad_spec_s0" in ver.stdout

    empty_score = _run_cli(
        binary,
        ["score_catalog"],
        stdin_text=json.dumps(
            {
                "extensions": [],
                "filenames": [],
                "path_tokens": [],
                "title_tokens": [],
                "epic_tokens": [],
                "stack_tokens": [],
                "task_family_norm": "",
                "candidates": [],
            }
        ),
    )
    assert empty_score.returncode == 0
    score_json = json.loads(empty_score.stdout)
    assert score_json["ok"] is True
    assert score_json["backend"] == "blood_s0"
    assert score_json["best_squad_id"] == "polyglot-swe-squad"

    bad_score = _run_cli(binary, ["score_catalog"], stdin_text="{bad")
    assert bad_score.returncode != 0
    bad_json = json.loads(bad_score.stdout)
    assert bad_json["ok"] is False
    assert bad_json["error_code"] == "INVALID_JSON"

    unknown_cmd = _run_cli(binary, ["does_not_exist"])
    assert unknown_cmd.returncode != 0
