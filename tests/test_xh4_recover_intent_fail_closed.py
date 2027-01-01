"""Regression tests for XH-4 (#7398): recover_intent S2 JSON extraction/retry & fail-closed cure."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from fractalpus.commands import recover_intent_cmd
from fractalpus.intent_archaeology.audit_pipeline import (
    _call_openrouter_floor_json,
    _extract_json_object,
    run_audit_pipeline,
    write_prompts_corpus,
)
from fractalpus.intent_archaeology.harvesters import HarvestedPromptV1


def _sample_prompt() -> HarvestedPromptV1:
    text = "Ensure recover-intent audit fails closed when S2 is not executed."
    return HarvestedPromptV1(
        prompt_id="p-1",
        source_harness="antigravity",
        session_id="sess-1",
        timestamp_utc="2026-12-31T00:00:00Z",
        text=text,
        char_len=len(text),
    )


def _fake_res(*, ok: bool = True, text: str = "", error: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        ok=ok,
        text=text,
        model="deepseek/deepseek-v4.1-flash-1214:floor",
        input_tokens=10,
        output_tokens=20,
        estimated_cost_usd=0.0001,
        cache_hit=False,
        error=error,
    )


class TestExtractJsonObject:
    def test_parses_raw_json(self) -> None:
        parsed = _extract_json_object('{"requirements": [], "rejected_paths": []}')
        assert parsed == {"requirements": [], "rejected_paths": []}

    def test_parses_fenced_markdown_json(self) -> None:
        raw = 'Here is the analysis:\n```json\n{"requirements": [], "rejected_paths": ["x"]}\n```\nDone.'
        parsed = _extract_json_object(raw)
        assert parsed == {"requirements": [], "rejected_paths": ["x"]}

    def test_parses_prose_wrapped_json_object(self) -> None:
        raw = 'Summary follows: {"requirements": [], "rejected_paths": []} Thanks!'
        parsed = _extract_json_object(raw)
        assert parsed == {"requirements": [], "rejected_paths": []}

    def test_rejects_unparseable_text(self) -> None:
        with pytest.raises(ValueError, match="unable to extract valid JSON object"):
            _extract_json_object("no json anywhere here")


class TestOpenRouterJsonRetry:
    def test_retries_once_on_malformed_json_and_succeeds(self) -> None:
        client = MagicMock()
        client._execute_completion.side_effect = [
            (_fake_res(text="not json at all"), {}),
            (_fake_res(text='```json\n{"requirements": [], "rejected_paths": []}\n```'), {}),
        ]
        ok, parsed, meta = _call_openrouter_floor_json(
            client, system="sys", prompt="usr", max_json_retries=1
        )
        assert ok is True
        assert parsed == {"requirements": [], "rejected_paths": []}
        assert meta["attempts"] == 2
        assert client._execute_completion.call_count == 2

    def test_fails_closed_after_exhausted_retries(self) -> None:
        client = MagicMock()
        client._execute_completion.side_effect = [
            (_fake_res(text="bad 1"), {}),
            (_fake_res(text="bad 2"), {}),
        ]
        ok, parsed, meta = _call_openrouter_floor_json(
            client, system="sys", prompt="usr", max_json_retries=1
        )
        assert ok is False
        assert parsed is None
        assert meta["attempts"] == 2
        assert "invalid_json_response" in str(meta["error"])


class TestFailClosedAutoMode:
    def test_auto_mode_fails_closed_when_openrouter_key_missing(self, tmp_path: Path) -> None:
        write_prompts_corpus(tmp_path, [_sample_prompt()])
        with patch(
            "fractalpus.intent_archaeology.audit_pipeline.resolve_openrouter_key",
            return_value="",
        ):
            result = run_audit_pipeline(tmp_path, mode="auto")
        assert result["ok"] is False
        assert result["s2_executed"] is False
        assert result["error"] == "openrouter_key_missing"
        assert result["s2_status"] == "openrouter_key_missing"
        assert Path(result["dyad_manifest_path"]).is_file()

    def test_cli_audit_auto_fails_closed_when_s2_not_executed(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        args = argparse.Namespace(
            repo_root=str(tmp_path),
            mode="auto",
            parent_cid="",
            audit_json=None,
            json=True,
            recover_intent_cmd="audit",
        )
        with patch(
            "fractalpus.commands.recover_intent_cmd.run_audit_pipeline",
            return_value={"ok": True, "mode_executed": "dyad_manifest_ready", "s2_executed": False},
        ):
            rc = recover_intent_cmd.cmd_recover_intent(args)
        assert rc == 1
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False
        assert out["s2_executed"] is False
        assert out["error"] == "s2_not_executed_under_auto_mode"

    def test_dyad_mode_preserved_as_ok_true(self, tmp_path: Path) -> None:
        write_prompts_corpus(tmp_path, [_sample_prompt()])
        result = run_audit_pipeline(tmp_path, mode="dyad")
        assert result["ok"] is True
        assert result["mode_executed"] == "dyad_manifest_ready"
        assert result["s2_executed"] is False
