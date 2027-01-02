"""Tests for BH-8C (#9490): Prompt-Assembly Per-Layer Budget & Hygiene Diagnostics."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path

import pytest

from fractalpus.commands import prompt_audit_cmd, prompt_cmd


def _run_prompt_audit(argv: list[str]) -> tuple[int, str, str]:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    prompt_audit_cmd.register_parser(sub)
    args = parser.parse_args(argv)
    out = io.StringIO()
    err = io.StringIO()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sys.stdout", out)
        mp.setattr("sys.stderr", err)
        code = prompt_audit_cmd.cmd_prompt_audit(args)
    return code, out.getvalue(), err.getvalue()


def _run_prompt(argv: list[str]) -> tuple[int, str, str]:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    prompt_cmd.register_parser(sub)
    args = parser.parse_args(argv)
    out = io.StringIO()
    err = io.StringIO()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sys.stdout", out)
        mp.setattr("sys.stderr", err)
        code = prompt_cmd.cmd_prompt(args)
    return code, out.getvalue(), err.getvalue()


def test_per_layer_metrics_utf8_and_empty_layer() -> None:
    text = (
        "intro line\n"
        "## Empty\n"
        "## Unicode\n"
        "caf\u00e9\n"
        "line two\n"
    )
    report = prompt_audit_cmd.analyze_prompt_assembly(text)
    assert report["ok"] is True
    assert report["findings"] == []

    by_name = {layer["name"]: layer for layer in report["layers"]}
    assert list(by_name) == ["preamble", "Empty", "Unicode"]

    empty = by_name["Empty"]
    assert empty["bytes"] == 0
    assert empty["chars"] == 0
    assert empty["lines"] == 0
    assert empty["estimated_tokens"] == 0

    uni = by_name["Unicode"]
    uni_body = "caf\u00e9\nline two\n"
    assert uni["bytes"] == len(uni_body.encode("utf-8"))
    assert uni["chars"] == len(uni_body)
    assert uni["bytes"] > uni["chars"]
    assert uni["lines"] == 2
    assert uni["estimated_tokens"] == max(1, (uni["bytes"] + 3) // 4)

    assert report["total_bytes"] == sum(layer["bytes"] for layer in report["layers"])
    assert report["total_chars"] == sum(layer["chars"] for layer in report["layers"])
    assert report["total_lines"] == sum(layer["lines"] for layer in report["layers"])
    assert report["total_estimated_tokens"] == sum(
        layer["estimated_tokens"] for layer in report["layers"]
    )


def test_duplicate_scar_detection() -> None:
    clean = "## A\nSingle ref [scar:scar-abcdef12]\n## B\nNo duplicates here.\n"
    clean_report = prompt_audit_cmd.analyze_prompt_assembly(clean)
    assert clean_report["ok"] is True
    assert clean_report["duplicate_scars"] == []

    dirty = (
        "## A\nSee [scar:scar-abcdef12] for context.\n"
        "## B\nAgain scar-ABCDEF12 here.\n"
    )
    dirty_report = prompt_audit_cmd.analyze_prompt_assembly(dirty)
    assert dirty_report["ok"] is False
    assert dirty_report["duplicate_scars"] == [
        {"scar_id": "scar-abcdef12", "count": 2, "layers": ["A", "B"]}
    ]


def test_unredacted_host_prefixes_and_placeholders() -> None:
    win_path = "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "repo"
    mac_path = "/" + "Users" + "/" + "bob" + "/project"
    lin_path = "/" + "home" + "/" + "carol" + "/work"
    placeholder_win = "C:" + "\\" + "Users" + "\\" + "<USER_HOME>"
    placeholder_lin = "/" + "home" + "/" + "<LOCAL_PATH>"

    clean = f"## Paths\nUse {placeholder_win} or {placeholder_lin}.\n"
    clean_report = prompt_audit_cmd.analyze_prompt_assembly(clean)
    assert clean_report["ok"] is True
    assert clean_report["unredacted_host_prefixes"] == []

    dirty = f"## Win\n{win_path}\n## Mac\n{mac_path}\n## Lin\n{lin_path}\n"
    dirty_report = prompt_audit_cmd.analyze_prompt_assembly(dirty)
    assert dirty_report["ok"] is False
    kinds = [item["kind"] for item in dirty_report["unredacted_host_prefixes"]]
    assert kinds == ["windows", "macos", "linux"]


def test_eta_token_detection_and_no_false_positives() -> None:
    clean = "## Notes\nSee issue #8277 for details. Normal prose about time.\n"
    clean_report = prompt_audit_cmd.analyze_prompt_assembly(clean)
    assert clean_report["ok"] is True
    assert clean_report["eta_tokens"] == []

    dirty = "## Status\nETA: ~15 min.\n## Update\nAbout 2 hours remaining.\n"
    dirty_report = prompt_audit_cmd.analyze_prompt_assembly(dirty)
    assert dirty_report["ok"] is False
    assert len(dirty_report["eta_tokens"]) == 2
    assert {item["layer"] for item in dirty_report["eta_tokens"]} == {"Status", "Update"}


def test_cli_prompt_audit_assembly_and_prompt_budget(tmp_path: Path) -> None:
    clean_file = tmp_path / "clean.md"
    clean_file.write_text("## Layer1\nClean content.\n", encoding="utf-8")

    code, out, _ = _run_prompt_audit(
        ["prompt-audit", "assembly", "--file", str(clean_file), "--json"]
    )
    assert code == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["findings"] == []

    code2, out2, _ = _run_prompt(
        ["prompt", "budget", "--file", str(clean_file), "--json"]
    )
    assert code2 == 0
    payload2 = json.loads(out2)
    assert payload2["ok"] is True
    assert payload2["findings"] == []

    dirty_file = tmp_path / "dirty.md"
    dirty_file.write_text("## Layer1\nETA: 10\n", encoding="utf-8")

    code3, out3, _ = _run_prompt_audit(
        ["prompt-audit", "assembly", "--file", str(dirty_file), "--json"]
    )
    assert code3 == 1
    assert json.loads(out3)["ok"] is False

    code4, out4, _ = _run_prompt(
        ["prompt", "budget", "--file", str(dirty_file), "--json"]
    )
    assert code4 == 1
    assert json.loads(out4)["ok"] is False

    # Human-readable output
    code5, out5, _ = _run_prompt(["prompt", "budget", "--text", "## A\nOK\n"])
    assert code5 == 0
    assert "prompt-assembly budget (OK)" in out5


def test_existing_cli_contracts_intact(tmp_path: Path) -> None:
    code, out, _ = _run_prompt(
        [
            "prompt",
            "list",
            "--repo-root",
            str(tmp_path),
            "--global-dir",
            str(tmp_path / "global"),
            "--json",
        ]
    )
    assert code == 0
    assert isinstance(json.loads(out), list)

    code2, out2, _ = _run_prompt_audit(
        ["prompt-audit", "duplicates", "--repo", str(tmp_path), "--json"]
    )
    assert code2 == 0
    payload = json.loads(out2)
    assert "duplicate_count" in payload
    assert "receipt_sha256" in payload
