"""Behavioral tests for Track B4-5 nozzle algebra upgrades and Windows long-prompt fix."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.nozzles import blind_council, board_batch


class _FakeCouncilClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def ask_text(self, prompt: str, *, system: str = "", model: str = "", **kwargs: Any) -> str:
        self.calls.append({"prompt": prompt, "system": system, "model": model})
        return f"MEMO::{model}::len={len(prompt)}"

    def ask_json(self, prompt: str, *, system: str = "", model: str = "", **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"prompt": prompt, "system": system, "model": model, "json": True})
        return {
            "agreements": ["Blind isolation preserved."],
            "conflicts": [],
            "skeptic_challenges": [],
            "recommended_actions": ["Keep algebra pipeline."],
            "markdown": "# Synthesized Report\n\nAll lenses agreed.",
        }


def _fake_graphql_transport(
    calls: list[tuple[str, dict[str, Any], dict[str, str]]],
) -> Any:
    def _transport(query: str, variables: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        calls.append((query, variables, headers))
        if "ResolveBoardBatch" in query:
            return {
                "data": {
                    "repository": {
                        "id": "R_repo",
                        "label_0": {"id": "L_gen3", "name": "gen3"},
                        "epic": {"id": "I_epic", "number": 3920, "url": "https://example.invalid/3920"},
                    }
                }
            }
        if "BatchCreateIssues" in query:
            return {
                "data": {
                    "issue_0": {
                        "issue": {
                            "id": "I_101",
                            "number": 101,
                            "url": "https://example.invalid/101",
                            "title": variables["title_0"],
                        }
                    }
                }
            }
        if "BatchLinkSubIssues" in query:
            return {"data": {"link_0": {"issue": {"number": 3920}, "subIssue": {"number": 101}}}}
        raise AssertionError(f"Unexpected query: {query[:80]}")

    return _transport


def test_blind_council_algebra_pipeline_and_isolation(tmp_path: Path) -> None:
    algebra = pytest.importorskip("smartscript_depot.core.algebra")
    assert blind_council.HAS_SMARTSCRIPT_DEPOT is True
    Comb, ExecContext = algebra.Comb, algebra.ExecContext

    client = _FakeCouncilClient()
    lenses = [
        {"id": "alpha", "role": "Architect", "focus": "TOKEN_ALPHA_ONLY"},
        {"id": "beta", "role": "Perf", "focus": "TOKEN_BETA_ONLY"},
        {"id": "skeptic-redteam", "role": "Skeptic", "focus": "TOKEN_SKEPTIC_ONLY"},
    ]
    pipeline = blind_council.build_blind_council_pipeline(
        redacted_question="Evaluate algebra composition",
        context_blob="",
        root=tmp_path,
        client=client,
        include_astra=False,
        astra_runner=None,
        codex_available=False,
        hmac_secret="test-secret",
        timeout_seconds=10.0,
    )
    assert isinstance(pipeline, Comb)
    assert "pipe(" in pipeline.op
    assert "fanout(" in pipeline.op
    assert "map(" in pipeline.op

    result = pipeline(lenses, ExecContext())
    assert result.ok is True
    receipt = result.value
    assert receipt["status"] == "ok"
    assert receipt["schema_version"] == blind_council.SCHEMA_VERSION
    assert receipt["receipt_schema"] == blind_council.RECEIPT_SCHEMA
    assert [r["lens_id"] for r in receipt["lens_receipts"]] == ["alpha", "beta", "skeptic-redteam"]
    assert blind_council.verify_receipt_signature(receipt, secret="test-secret")

    # Ensure each lens call saw only its own focus token (blind isolation).
    lens_calls = [c for c in client.calls if not c.get("json")]
    assert len(lens_calls) == 3
    for call in lens_calls:
        tokens = [tok for tok in ("TOKEN_ALPHA_ONLY", "TOKEN_BETA_ONLY", "TOKEN_SKEPTIC_ONLY") if tok in call["prompt"]]
        assert len(tokens) == 1


def test_blind_council_windows_long_prompt_uses_prompt_file_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    huge_prompt = "X" * 45_000 + "\nEND_OF_LONG_PROMPT"
    captured: dict[str, Any] = {}

    def _fake_run(cmd: list[str], **kwargs: Any) -> Any:
        captured["cmd"] = list(cmd)
        assert "--prompt" not in cmd, "raw --prompt must not be placed on argv (WinError 206)"
        assert "--prompt-file" in cmd
        pf = Path(cmd[cmd.index("--prompt-file") + 1])
        of = Path(cmd[cmd.index("--output") + 1])
        captured["prompt_file"] = pf
        captured["output_file"] = of
        assert pf.is_file()
        assert pf.read_text(encoding="utf-8") == huge_prompt
        of.write_text("ASTRA_LONG_PROMPT_OK", encoding="utf-8")

        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Proc()

    monkeypatch.setattr(blind_council.subprocess, "run", _fake_run)
    script_path = tmp_path / "invoke_astra_portable.py"
    script_path.write_text("# stub\n", encoding="utf-8")

    res = blind_council._invoke_astra_subprocess(script_path, huge_prompt, tmp_path, 30.0)
    assert res["text"] == "ASTRA_LONG_PROMPT_OK"
    assert res["model"] == blind_council.ASTRA_MODEL_NAME
    assert not captured["prompt_file"].exists()
    assert not captured["output_file"].exists()


def test_blind_council_windows_long_prompt_cleans_up_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Path] = {}

    def _failing_run(cmd: list[str], **kwargs: Any) -> Any:
        captured["prompt_file"] = Path(cmd[cmd.index("--prompt-file") + 1])
        captured["output_file"] = Path(cmd[cmd.index("--output") + 1])

        class _Proc:
            returncode = 2
            stdout = ""
            stderr = "boom"

        return _Proc()

    monkeypatch.setattr(blind_council.subprocess, "run", _failing_run)
    script_path = tmp_path / "invoke_astra_portable.py"
    script_path.write_text("# stub\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="exit_2:boom"):
        blind_council._invoke_astra_subprocess(script_path, "Y" * 42_000, tmp_path, 30.0)

    assert not captured["prompt_file"].exists()
    assert not captured["output_file"].exists()


def test_board_batch_algebra_pipeline_dry_run_airlock_and_execute() -> None:
    algebra = pytest.importorskip("smartscript_depot.core.algebra")
    assert board_batch.HAS_SMARTSCRIPT_DEPOT is True
    Comb, ExecContext = algebra.Comb, algebra.ExecContext

    board_batch.clear_metadata_cache()
    calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []
    transport = _fake_graphql_transport(calls)

    # Dry-run uses real Pipe/FanOut Comb and issues zero GraphQL calls.
    dry_pipe = board_batch.build_board_batch_pipeline(
        repo="josh-p-dev/Fractalpus",
        epic=3920,
        dry_run=True,
        secret_key="test-key",
        transport=transport,
    )
    assert isinstance(dry_pipe, Comb)
    assert "pipe(" in dry_pipe.op
    assert "fanout(" in dry_pipe.op

    dry_res = dry_pipe([{"title": "Safe item", "body": "Body", "labels": ["gen3"]}], ExecContext())
    assert dry_res.ok is True
    assert dry_res.value["status"] == "dry_run"
    assert dry_res.value["planned_count"] == 1
    assert dry_res.value["graphql_roundtrips"] == 0
    assert calls == []

    # Airlock violation short-circuits with VIOLATION before any GraphQL call.
    bad_item = [{"title": "leak ghp_" + "a" * 30, "body": "oops", "labels": ["gen3"]}]
    blocked_res = dry_pipe(bad_item, ExecContext())
    assert blocked_res.ok is False
    assert blocked_res.verdict == "VIOLATION"
    assert calls == []

    blocked_receipt = board_batch.run_board_batch(
        bad_item,
        repo="josh-p-dev/Fractalpus",
        epic=3920,
        dry_run=False,
        secret_key="test-key",
        transport=transport,
    )
    assert blocked_receipt["status"] == "airlock_blocked"
    assert blocked_receipt["airlock_passed"] is False
    assert calls == []

    # Full execution resolves, creates, and links sub-issue.
    exec_receipt = board_batch.run_board_batch(
        [{"title": "Real item", "body": "Body", "labels": ["gen3"]}],
        repo="josh-p-dev/Fractalpus",
        epic=3920,
        dry_run=False,
        secret_key="test-key",
        transport=transport,
    )
    assert exec_receipt["status"] == "ok"
    assert exec_receipt["graphql_roundtrips"] == 3
    assert len(exec_receipt["created"]) == 1
    assert exec_receipt["created"][0]["number"] == 101


def test_blind_council_and_board_batch_fallback_without_smartscript_depot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(blind_council, "HAS_SMARTSCRIPT_DEPOT", False)
    monkeypatch.setattr(board_batch, "HAS_SMARTSCRIPT_DEPOT", False)
    board_batch.clear_metadata_cache()

    client = _FakeCouncilClient()
    bc_receipt = blind_council.run_blind_council(
        question="Fallback execution test",
        lenses=[
            {"id": "alpha", "role": "Architect", "focus": "Focus A"},
            {"id": "beta", "role": "Perf", "focus": "Focus B"},
        ],
        repo_root=tmp_path,
        include_astra=False,
        client=client,
        hmac_secret="fallback-secret",
    )
    assert bc_receipt["status"] == "ok"
    assert len(bc_receipt["lens_receipts"]) == 2
    assert blind_council.verify_receipt_signature(bc_receipt, secret="fallback-secret")

    bb_dry = board_batch.run_board_batch(
        [{"title": "Fallback dry", "body": "ok", "labels": ["gen3"]}],
        repo="josh-p-dev/Fractalpus",
        epic=3920,
        dry_run=True,
        secret_key="fallback-secret",
    )
    assert bb_dry["status"] == "dry_run"
    assert bb_dry["planned_count"] == 1
    assert len(bb_dry["signature"]) == 64

    calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []
    bb_exec = board_batch.run_board_batch(
        [{"title": "Fallback exec", "body": "ok", "labels": ["gen3"]}],
        repo="josh-p-dev/Fractalpus",
        epic=3920,
        dry_run=False,
        secret_key="fallback-secret",
        transport=_fake_graphql_transport(calls),
    )
    assert bb_exec["status"] == "ok"
    assert bb_exec["graphql_roundtrips"] == 3
    assert json.dumps(bb_exec)
