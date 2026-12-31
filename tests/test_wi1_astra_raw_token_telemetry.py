"""Behavioral tests for WI-1 (#7233): Codex Astra & multi-pass peer review raw token telemetry."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from scripts import invoke_astra_portable as astra
from scripts import peer_reviewer as pr


def test_parse_codex_usage_tokens_jsonl_accumulation() -> None:
    stream = "\n".join(
        [
            "starting codex session...",
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {
                        "input_tokens": 1200,
                        "cached_input_tokens": 400,
                        "output_tokens": 300,
                        "reasoning_tokens": 150,
                    },
                }
            ),
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {
                        "input_tokens": 800,
                        "input_tokens_details": {"cached_tokens": 200},
                        "output_tokens": 250,
                        "output_tokens_details": {"reasoning_tokens": 90},
                    },
                }
            ),
        ]
    )
    parsed = astra.parse_codex_usage_tokens(stream, prompt_chars=4000, output_chars=2000)
    assert parsed["token_source"] == "measured"
    assert parsed["input_tokens"] == 2000
    assert parsed["cached_input_tokens"] == 600
    assert parsed["output_tokens"] == 550
    assert parsed["reasoning_tokens"] == 240


def test_parse_codex_usage_tokens_prefers_total_token_usage_summary() -> None:
    stream = "\n".join(
        [
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 100, "output_tokens": 50},
                }
            ),
            json.dumps(
                {
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 500,
                            "cached_input_tokens": 120,
                            "output_tokens": 210,
                            "reasoning_tokens": 75,
                        }
                    }
                }
            ),
        ]
    )
    parsed = astra.parse_codex_usage_tokens(stream)
    assert parsed == {
        "input_tokens": 500,
        "cached_input_tokens": 120,
        "output_tokens": 210,
        "reasoning_tokens": 75,
        "token_source": "measured",
    }


def test_parse_codex_usage_tokens_estimated_from_chars_fallback() -> None:
    parsed = astra.parse_codex_usage_tokens(
        "plain text output without any json usage payload",
        prompt_chars=400,
        output_chars=120,
    )
    assert parsed["token_source"] == "estimated_from_chars"
    assert parsed["input_tokens"] == 100
    assert parsed["output_tokens"] == 30
    assert parsed["cached_input_tokens"] == 0
    assert parsed["reasoning_tokens"] == 0


def test_portable_astra_receipt_serializes_token_fields(tmp_path: Path) -> None:
    receipt = astra.PortableAstraReceipt(
        mode="audit",
        model=astra.MODEL_SLUG_GPT_6_3_ASTRA,
        effort="high",
        codex_exe="codex",
        cwd=str(tmp_path),
        exit_code=0,
        elapsed_s=1.25,
        session_id="abc-123",
        output_path=None,
        output_bytes=42,
        output_sha256="deadbeef",
        log_path=None,
        argv=[],
        input_tokens=1000,
        cached_input_tokens=250,
        output_tokens=400,
        reasoning_tokens=100,
        token_source="measured",
    )
    data = asdict(receipt)
    assert data["input_tokens"] == 1000
    assert data["cached_input_tokens"] == 250
    assert data["output_tokens"] == 400
    assert data["reasoning_tokens"] == 100
    assert data["token_source"] == "measured"


def _configure_codex_repo(repo: Path, *, max_passes_per_pr: int = 2) -> None:
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(
        json.dumps(
            {
                "peer_reviewers": {
                    "max_passes_per_pr": max_passes_per_pr,
                    "codex": {"enabled": True, "cli": "codex", "effort": "high"},
                }
            }
        ),
        encoding="utf-8",
    )


def _fake_astra_module(responses: list[tuple[int, str, dict[str, object]]]):
    calls: list[list[str]] = []

    class _FakeAstra:
        @staticmethod
        def main(argv: list[str]) -> int:
            calls.append(list(argv))
            idx = min(len(calls) - 1, len(responses) - 1)
            rc, out_text, meta = responses[idx]
            out_path = Path(argv[argv.index("-o") + 1])
            meta_path = Path(argv[argv.index("--meta-json") + 1])
            out_path.write_text(out_text, encoding="utf-8")
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            return rc

    return _FakeAstra, calls


def test_peer_reviewer_clean_lgtm_exits_early_with_multi_pass(
    tmp_path: Path, monkeypatch
) -> None:
    _configure_codex_repo(tmp_path, max_passes_per_pr=2)
    fake_astra, calls = _fake_astra_module(
        [
            (
                0,
                "VERDICT: PASS\nLGTM - no blocking findings.",
                {
                    "input_tokens": 900,
                    "cached_input_tokens": 300,
                    "output_tokens": 120,
                    "reasoning_tokens": 40,
                    "token_source": "measured",
                },
            )
        ]
    )
    monkeypatch.setattr(pr, "_get_astra_portable", lambda: fake_astra)
    monkeypatch.setattr(pr, "_can_discover_codex", lambda: True)

    res1 = pr.run_peer_review(
        tmp_path,
        provider="codex",
        pr="7233",
        diff_files=["scripts/peer_reviewer.py"],
        diff_hash="hash_lgtm",
    )
    assert res1["ok"] is True
    assert res1["clean_lgtm"] is True
    assert res1["verdict"] == "LGTM"
    assert res1["pass_index"] == 1
    assert res1["token_source"] == "measured"
    assert res1["input_tokens"] == 900
    assert res1["cached_input_tokens"] == 300
    assert res1["output_tokens"] == 120
    assert res1["reasoning_tokens"] == 40
    assert len(calls) == 1

    # Pass 2 must exit early without invoking Codex again
    res2 = pr.run_peer_review(
        tmp_path,
        provider="codex",
        pr="7233",
        diff_files=["scripts/peer_reviewer.py"],
        diff_hash="hash_lgtm",
    )
    assert res2["ok"] is True
    assert res2["skipped"] is True
    assert res2["status"] == "skipped_clean_lgtm"
    assert len(calls) == 1

    ledger_lines = (tmp_path / ".ops" / "peer_review_ledger.jsonl").read_text(
        encoding="utf-8"
    ).strip().splitlines()
    assert len(ledger_lines) == 1
    rec = json.loads(ledger_lines[0])
    assert rec["token_source"] == "measured"
    assert rec["input_tokens"] == 900
    assert rec["cached_input_tokens"] == 300
    assert rec["output_tokens"] == 120
    assert rec["reasoning_tokens"] == 40
    assert rec["clean_lgtm"] is True


def test_peer_reviewer_pass2_convergence_and_ledger_receipts(
    tmp_path: Path, monkeypatch
) -> None:
    _configure_codex_repo(tmp_path, max_passes_per_pr=2)
    fake_astra, calls = _fake_astra_module(
        [
            (
                0,
                "[P1] Missing token_source provenance on fallback path.",
                {
                    "input_tokens": 1100,
                    "cached_input_tokens": 0,
                    "output_tokens": 200,
                    "reasoning_tokens": 50,
                    "token_source": "measured",
                },
            ),
            (
                0,
                "VERDICT: PASS\nLGTM after fix.",
                {},  # No token fields -> honest estimated_from_chars fallback
            ),
        ]
    )
    monkeypatch.setattr(pr, "_get_astra_portable", lambda: fake_astra)
    monkeypatch.setattr(pr, "_can_discover_codex", lambda: True)

    res1 = pr.run_peer_review(
        tmp_path,
        provider="codex",
        pr="7233",
        diff_files=["scripts/invoke_astra_portable.py"],
        diff_hash="hash_conv",
    )
    assert res1["ok"] is True
    assert res1["clean_lgtm"] is False
    assert res1["verdict"] == "FINDINGS"
    assert res1["pass_index"] == 1
    assert res1["token_source"] == "measured"

    res2 = pr.run_peer_review(
        tmp_path,
        provider="codex",
        pr="7233",
        diff_files=["scripts/invoke_astra_portable.py"],
        diff_hash="hash_conv",
    )
    assert res2["ok"] is True
    assert res2["clean_lgtm"] is True
    assert res2["verdict"] == "LGTM"
    assert res2["pass_index"] == 2
    assert res2["token_source"] == "estimated_from_chars"
    assert res2["input_tokens"] > 0
    assert res2["output_tokens"] > 0
    assert len(calls) == 2

    # Pass 3 blocked by max_passes_per_pr == 2
    res3 = pr.run_peer_review(
        tmp_path,
        provider="codex",
        pr="7233",
        diff_files=["scripts/invoke_astra_portable.py"],
        diff_hash="hash_conv",
    )
    assert res3["skipped"] is True
    assert res3["status"] == "skipped_max_passes_reached"
    assert len(calls) == 2

    ledger_lines = (tmp_path / ".ops" / "peer_review_ledger.jsonl").read_text(
        encoding="utf-8"
    ).strip().splitlines()
    assert len(ledger_lines) == 2
    r1, r2 = (json.loads(line) for line in ledger_lines)
    assert r1["pass_index"] == 1 and r1["token_source"] == "measured" and r1["verdict"] == "FINDINGS"
    assert r2["pass_index"] == 2 and r2["token_source"] == "estimated_from_chars" and r2["verdict"] == "LGTM"
