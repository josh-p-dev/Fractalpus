"""Zero-leak tests for Prompt Vault usage & /pcp compounding telemetry."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import prompt_cmd
from fractalpus.prompts.vault import PromptVault
from fractalpus.prompts.vault_telemetry import (
    PRIVACY_MODE,
    SCHEMA_VERSION,
    collect_vault_telemetry,
    render_vault_telemetry_summary,
)

# Synthetic canary values built via concatenation to verify zero-leak guarantees.
_SECRET_BODY = "SECRET_BODY_" + "CANARY_999"
_FAKE_KEY = "sk-test-" + "fake-secret-value"
_SECRET_SUMMARY = "PRIVATE_SUMMARY_" + "CANARY_777"
_BANNED_CONTENT = "BANNED_CONTENT_" + "CANARY_111"
_BANNED_TEXT = "BANNED_TEXT_" + "CANARY_222"
_BANNED_BODY = "BANNED_BODY_" + "CANARY_333"
_BANNED_TOKEN = "BANNED_TOKEN_" + "CANARY_444"
_PCP_INLINE = "PCP_INLINE_" + "CANARY_XYZ"
_PCP_CONV_INLINE = "PCP_CONV_" + "CANARY_ABC"
_CONV_ID = "conv-secret-" + "id-888"

_ALL_CANARIES = (
    _SECRET_BODY,
    _FAKE_KEY,
    _SECRET_SUMMARY,
    _BANNED_CONTENT,
    _BANNED_TEXT,
    _BANNED_BODY,
    _BANNED_TOKEN,
    _PCP_INLINE,
    _PCP_CONV_INLINE,
    _CONV_ID,
)


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _seed_fixture(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    global_home = tmp_path / "global_home"
    global_dir = global_home / "prompts"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    global_dir.mkdir(parents=True, exist_ok=True)

    vault = PromptVault(repo_root=repo, global_dir=global_dir)
    vault.save(
        "AlphaPlan",
        f"Always run checks first. {_SECRET_BODY} {_FAKE_KEY}",
        scope="repo",
        summary=_SECRET_SUMMARY,
        normalize_auto_invoke=False,
    )
    vault.save(
        "GlobalAudit",
        f"Audit every boundary carefully. {_SECRET_BODY}",
        scope="global",
        summary=_SECRET_SUMMARY,
        normalize_auto_invoke=False,
    )

    usage_lines = [
        json.dumps(
            {
                "prompt": "AlphaPlan",
                "count": 1,
                "timestamp": "2026-12-30T10:00:00Z",
                "cache_hit": True,
                "dedup_saved_tokens": 40,
                "content": _BANNED_CONTENT,
                "text": _BANNED_TEXT,
                "body": _BANNED_BODY,
                "api_key": _FAKE_KEY,
                "token": _BANNED_TOKEN,
                "secret": _SECRET_BODY,
            }
        ),
        json.dumps(
            {
                "prompt": "@prompt:AlphaPlan",
                "count": 1,
                "timestamp": "2026-12-31T08:30:00Z",
                "cache_hit": False,
            }
        ),
        json.dumps(
            {
                "name": "GlobalAudit",
                "count": 1,
                "timestamp": "2026-12-30T12:00:00Z",
                "body": _BANNED_BODY,
            }
        ),
        "{not valid json",
        json.dumps(
            {
                "name": f"bad name {_FAKE_KEY}",
                "count": 5,
                "secret": _SECRET_BODY,
            }
        ),
    ]
    (ops_dir / "prompt_usage.jsonl").write_text(
        "\n".join(usage_lines) + "\n",
        encoding="utf-8",
    )

    _write_json(
        ops_dir / "prompt_telemetry.json",
        {
            "cache_hits": 2,
            "dedup_savings_tokens": 15,
            "prompts": {
                "AlphaPlan": {"count": 2, "tokens_saved": 25},
                "BetaCheck": 3,
            },
        },
    )

    _write_json(
        global_dir / ".telemetry.json",
        {
            "cache_hits": 0,
            "dedup_savings_tokens": 10,
            "prompts": [
                {
                    "name": "GlobalAudit",
                    "count": 1,
                    "cache_hit": True,
                    "tokens": 50,
                    "timestamp": "2026-12-31T09:00:00Z",
                    "content": _BANNED_CONTENT,
                }
            ],
        },
    )

    _write_json(
        ops_dir / "pcp_anchor.json",
        {
            "schema_version": 1,
            "scope": "repo",
            "active": True,
            "paused": False,
            "prompt_ref": "@prompt:AlphaPlan",
            "inline_text": _PCP_INLINE,
            "compactions_survived": 3,
            "last_injected_at": "2026-12-31T10:00:00Z",
        },
    )

    conv_dir = ops_dir / "pcp_anchors"
    _write_json(
        conv_dir / "conv-1.json",
        {
            "schema_version": 1,
            "scope": "conversation",
            "conversation_id": _CONV_ID,
            "active": True,
            "paused": True,
            "inline_text": _PCP_CONV_INLINE,
            "compactions_survived": 1,
        },
    )
    (conv_dir / "bad.json").write_text("{broken-pcp", encoding="utf-8")

    return repo, global_dir


def _assert_zero_leaks(payload: str) -> None:
    for canary in _ALL_CANARIES:
        assert canary not in payload, f"Zero-leak violation: found canary {canary!r}"


def test_empty_repo_and_global_dir_returns_valid_report(tmp_path: Path) -> None:
    repo = tmp_path / "empty_repo"
    global_dir = tmp_path / "empty_global" / "prompts"

    report = collect_vault_telemetry(repo_root=repo, global_dir=global_dir)

    assert report.schema_version == SCHEMA_VERSION
    assert report.privacy_mode == PRIVACY_MODE
    assert report.prompts_by_scope["repo"] == 0
    assert report.prompts_by_scope["global"] == 0
    assert report.prompts_available == report.prompts_by_scope["builtin"]
    assert report.total_expansions == 0
    assert report.unique_prompts_used == 0
    assert report.top_prompts == ()
    assert report.estimated_tokens_saved == 0
    assert report.dedup_savings_tokens == 0
    assert report.cache_hit_count == 0
    assert report.pcp.anchors_total == 0
    assert report.pcp.anchors_active == 0
    assert report.pcp.anchors_paused == 0
    assert report.pcp.total_compactions_survived == 0
    assert report.pcp.max_compactions_survived == 0
    assert report.pcp.avg_compactions_survived == 0.0
    assert report.malformed_files_skipped == 0

    summary = render_vault_telemetry_summary(report)
    assert "zero-leak metadata only" in summary
    assert "none recorded yet" in summary
    assert "/pcp compounding:" in summary


def test_aggregation_and_zero_leak_privacy(tmp_path: Path) -> None:
    repo, global_dir = _seed_fixture(tmp_path)

    report = collect_vault_telemetry(repo_root=repo, global_dir=global_dir)

    assert report.prompts_by_scope["repo"] == 1
    assert report.prompts_by_scope["global"] == 1
    assert report.prompts_available == (
        report.prompts_by_scope["repo"]
        + report.prompts_by_scope["global"]
        + report.prompts_by_scope["builtin"]
    )

    counts_by_name = {rec.name: rec.count for rec in report.top_prompts}
    # AlphaPlan: 1 + 1 (jsonl) + 2 (telemetry.json) + 3 (pcp_anchor compactions) = 7
    assert counts_by_name["AlphaPlan"] == 7
    assert counts_by_name["BetaCheck"] == 3
    assert counts_by_name["GlobalAudit"] == 2
    assert report.top_prompts[0].name == "AlphaPlan"
    assert report.total_expansions == 12
    assert report.unique_prompts_used == 3

    assert report.estimated_tokens_saved > 0
    assert report.dedup_savings_tokens == 65
    assert report.cache_hit_count == 4

    assert report.pcp.anchors_total == 2
    assert report.pcp.anchors_active == 1
    assert report.pcp.anchors_paused == 1
    assert report.pcp.total_compactions_survived == 4
    assert report.pcp.max_compactions_survived == 3
    assert report.pcp.avg_compactions_survived == 2.0
    assert report.pcp.repo_anchor_present is True
    assert report.pcp.conversation_anchors_count == 1
    assert report.pcp.anchored_prompt_refs == ("AlphaPlan",)

    # Malformed jsonl line + malformed pcp_anchors/bad.json
    assert report.malformed_files_skipped >= 2

    serialized = json.dumps(report.to_dict())
    summary = render_vault_telemetry_summary(report)
    _assert_zero_leaks(serialized)
    _assert_zero_leaks(summary)
    assert "AlphaPlan" in summary
    assert "4 compaction(s) survived" in summary


def test_cli_prompt_telemetry_json_and_summary(tmp_path: Path, capsys: Any) -> None:
    repo, global_dir = _seed_fixture(tmp_path)

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    prompt_cmd.register_parser(subparsers)

    # JSON output mode
    args_json = parser.parse_args(
        ["prompt", "telemetry", "--repo", str(repo), "--global-dir", str(global_dir), "--json"]
    )
    rc_json = prompt_cmd.cmd_prompt(args_json)
    out_json = capsys.readouterr().out
    assert rc_json == 0
    _assert_zero_leaks(out_json)

    data = json.loads(out_json)
    assert data["schema_version"] == SCHEMA_VERSION
    assert data["privacy_mode"] == PRIVACY_MODE
    assert data["total_expansions"] == 12
    assert data["top_prompts"][0]["name"] == "AlphaPlan"
    assert data["dedup_savings_tokens"] == 65
    assert data["cache_hit_count"] == 4
    assert data["pcp"]["anchors_total"] == 2
    assert data["pcp"]["total_compactions_survived"] == 4
    assert data["pcp"]["avg_compactions_survived"] == 2.0

    # Plain-English summary mode
    args_text = parser.parse_args(
        ["prompt", "telemetry", "--repo", str(repo), "--global-dir", str(global_dir)]
    )
    rc_text = prompt_cmd.cmd_prompt(args_text)
    out_text = capsys.readouterr().out
    assert rc_text == 0
    _assert_zero_leaks(out_text)
    assert "Prompt Vault & /pcp Telemetry" in out_text
    assert "@prompt:AlphaPlan" in out_text
    assert "12 across 3 prompt(s)" in out_text
    assert "4 compaction(s) survived" in out_text
