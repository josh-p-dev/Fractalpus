"""Tests for Cross-Harness Dual-Surface & *maxx Handoff Auditor (#5721 / SG-2)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import prompt_audit_cmd
from fractalpus.skills_mesh.handoff_auditor import (
    audit_handoffs,
    format_handoff_audit_report,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def test_detects_dual_surface_leaks_in_github_docs(tmp_path: Path) -> None:
    _write(
        tmp_path / "README.md",
        "# Demo\nRun [ship](slashCommand;ship) to deploy.\n",
    )
    _write(
        tmp_path / "docs" / "GUIDE.md",
        "Use [guide](slashCommand;guide) for help.\n",
    )

    report = audit_handoffs(repo_root=tmp_path)
    assert not report.ok
    assert report.files_scanned == 2
    assert report.dual_surface_leak_count == 2
    assert report.malformed_slash_command_count == 0
    assert report.maxx_naming_drift_count == 0

    files_and_lines = {(f.file, f.line, f.rule, f.surface) for f in report.findings}
    assert ("README.md", 2, "dual_surface_leak", "github_doc") in files_and_lines
    assert ("docs/GUIDE.md", 1, "dual_surface_leak", "github_doc") in files_and_lines
    assert all("/ship" in f.remediation or "/guide" in f.remediation for f in report.findings)


def test_detects_malformed_slash_command_links_in_skills(tmp_path: Path) -> None:
    _write(
        tmp_path / "skills" / "demo" / "SKILL.md",
        (
            "# Demo Skill\n"
            "Valid: [ship](slashCommand;ship)\n"
            "Leading slash: [ship](slashCommand;/ship)\n"
            "Whitespace: [ship](slashCommand; ship)\n"
            "Empty target: [ship](slashCommand;)\n"
            "```markdown\n"
            "Ignored inside fence: [ship](slashCommand;/ship)\n"
            "```\n"
        ),
    )

    report = audit_handoffs(repo_root=tmp_path)
    assert not report.ok
    assert report.malformed_slash_command_count == 3
    lines = [f.line for f in report.findings if f.rule == "malformed_slash_command"]
    assert lines == [3, 4, 5]


def test_detects_maxx_naming_drift_without_false_positives(tmp_path: Path) -> None:
    _write(
        tmp_path / "README.md",
        (
            "Good: ambitionmaxx, tokenmaxx, max_tokens, max-width.\n"
            "Drift 1: ambition-max\n"
            "Drift 2: ambition-maxx\n"
            "Drift 3: ambitionmax\n"
            "```\n"
            "Ignored in fence: token-max ambition-max\n"
            "```\n"
        ),
    )
    _write(
        tmp_path / "skills" / "demo" / "SKILL.md",
        (
            "Drift 4: token-max\n"
            "Drift 5: token-maxx\n"
            "Drift 6: tokenmax\n"
            "Safe: max_tokens=4096 and max-width: 100px.\n"
        ),
    )

    report = audit_handoffs(repo_root=tmp_path)
    assert not report.ok
    assert report.maxx_naming_drift_count == 6
    snippets = [f.snippet for f in report.findings if f.rule == "maxx_naming_drift"]
    assert snippets == [
        "ambition-max",
        "ambition-maxx",
        "ambitionmax",
        "token-max",
        "token-maxx",
        "tokenmax",
    ]
    formatted = format_handoff_audit_report(report)
    assert "handoff-audit FAIL" in formatted
    assert "ambitionmaxx" in formatted
    assert "tokenmaxx" in formatted


def test_live_repository_passes_handoff_audit_cleanly() -> None:
    report = audit_handoffs(repo_root=REPO_ROOT)
    assert report.files_scanned > 0
    assert report.ok, format_handoff_audit_report(report)
    assert report.findings == []


def test_prompt_audit_cli_handoffs_flag_json_and_text(
    tmp_path: Path, capsys: object
) -> None:
    _write(tmp_path / "README.md", "# Clean\nUse /ship to deploy.\n")
    _write(
        tmp_path / "skills" / "clean" / "SKILL.md",
        "Invoke [ship](slashCommand;ship) with ambitionmaxx.\n",
    )

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    prompt_audit_cmd.register_parser(subparsers)

    args_json = parser.parse_args(
        ["prompt-audit", "--handoffs", "--repo", str(tmp_path), "--json"]
    )
    rc_json = prompt_audit_cmd.cmd_prompt_audit(args_json)
    assert rc_json == 0
    out_json = capsys.readouterr().out  # type: ignore[attr-defined]
    payload = json.loads(out_json)
    assert payload["ok"] is True
    assert payload["files_scanned"] == 2
    assert payload["findings"] == []

    _write(tmp_path / "README.md", "Leak [ship](slashCommand;ship) and token-max.\n")
    args_text = parser.parse_args(
        ["prompt-audit", "--handoffs", "--repo", str(tmp_path)]
    )
    rc_text = prompt_audit_cmd.cmd_prompt_audit(args_text)
    assert rc_text == 1
    out_text = capsys.readouterr().out  # type: ignore[attr-defined]
    assert "handoff-audit FAIL" in out_text
    assert "dual_surface_leak" in out_text
    assert "maxx_naming_drift" in out_text
