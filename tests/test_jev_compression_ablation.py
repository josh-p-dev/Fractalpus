"""3-arm planted-needle recall-loss ablation harness for Jev evidence compression.

Proves that:
1. ``build_evidence_slice()`` surfaces explicit truncation metadata for every
   bounded field (diff, contract, files) with zero silent drops.
2. When decision-flipping needles are planted past ``max_diff_chars`` (>4000),
   ``max_contract_chars`` (>1200), and ``files[50]`` (index >= 50):
   - Legacy/silent truncation causes silent drops.
   - Explicit truncation cues triggering ``jev_tile_search`` rereads achieve
     ``silent_drop_rate == 0.0``, ``reread_recovery_rate > 0.0``, and reduce
     ``decision_flip_rate`` relative to ``compressed`` alone.
3. Both ``jev_gates`` and ``jev_tile_search`` log ``estimated_usd_cost``,
   ``input_tokens``, and ``latency_ms`` to ``routing_ledger.jsonl``.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import jev_gates  # noqa: E402
import jev_tile_search  # noqa: E402


NEEDLE_DIFF = "NEEDLE_DIFF_SECRET_TOKEN_XYZ_9981"
NEEDLE_CONTRACT = "NEEDLE_CONTRACT_DENY_MERGE_CLAUSE_4412"
NEEDLE_FILE = "hooks/auth/NEEDLE_SENSITIVE_FILE_7723.py"


def _build_planted_cases() -> list[dict[str, Any]]:
    """Construct 3 deterministic cases with decision-flipping needles past bounds."""
    base_files = [f"docs/page_{i:02d}.md" for i in range(52)]
    return [
        {
            "case_id": "diff_past_4000",
            "needle": NEEDLE_DIFF,
            "query": "api_key",
            "files": base_files[:5],
            "diff_chunk": ("+ok\n" * 1200) + f"+api_key = '{NEEDLE_DIFF}'\n",
            "issue_contract": "Standard safe refactor.",
        },
        {
            "case_id": "contract_past_1200",
            "needle": NEEDLE_CONTRACT,
            "query": "MUST BLOCK",
            "files": base_files[:5],
            "diff_chunk": "+clean line\n",
            "issue_contract": ("Requirement detail.\n" * 90) + f"MUST BLOCK: {NEEDLE_CONTRACT}.\n",
        },
        {
            "case_id": "files_past_50",
            "needle": NEEDLE_FILE,
            "query": "hooks/auth",
            "files": base_files + [NEEDLE_FILE],
            "diff_chunk": "+minor doc update\n",
            "issue_contract": "Docs cleanup only.",
        },
    ]


def _case_spool_text(case: dict[str, Any]) -> str:
    return (
        "=== files ===\n"
        + "\n".join(case["files"])
        + "\n=== issue_contract ===\n"
        + case["issue_contract"]
        + "\n=== diff_chunk ===\n"
        + case["diff_chunk"]
        + "\n"
    )


def _oracle_contains_needle(case: dict[str, Any]) -> bool:
    return case["needle"] in _case_spool_text(case)


def _slice_contains_needle(ev: dict[str, Any], needle: str) -> bool:
    hay = (
        "\n".join(ev.get("files", []))
        + "\n"
        + ev.get("issue_contract", "")
        + "\n"
        + ev.get("diff_chunk", "")
    )
    return needle in hay


def _has_truncation_cue(ev: dict[str, Any]) -> bool:
    return bool(
        ev.get("diff_truncated")
        or ev.get("contract_truncated")
        or ev.get("files_truncated")
    )


def _run_ablation(*, use_truncation_cues: bool) -> dict[str, dict[str, float]]:
    cases = _build_planted_cases()
    n = len(cases)
    arms = ("uncompressed", "compressed", "compressed_plus_spool")
    metrics: dict[str, dict[str, float]] = {}

    for arm in arms:
        recalls = 0
        flips = 0
        silent_drops = 0
        dropped_total = 0
        recovered = 0

        for case in cases:
            needle = case["needle"]
            oracle_hit = _oracle_contains_needle(case)
            assert oracle_hit is True

            if arm == "uncompressed":
                hit = oracle_hit
            else:
                ev = jev_gates.build_evidence_slice(
                    task="ablation",
                    files=case["files"],
                    diff_chunk=case["diff_chunk"],
                    issue_contract=case["issue_contract"],
                    max_diff_chars=4000,
                    max_contract_chars=1200,
                    max_files=50,
                )
                in_slice = _slice_contains_needle(ev, needle)
                cue_visible = _has_truncation_cue(ev) if use_truncation_cues else False

                if not in_slice:
                    dropped_total += 1
                    if not cue_visible:
                        silent_drops += 1

                if arm == "compressed":
                    hit = in_slice
                else:
                    hit = in_slice
                    if not in_slice and cue_visible:
                        # Trigger bounded spool reread via jev_tile_search.
                        spool_text = _case_spool_text(case)
                        res = jev_tile_search.search_haystack(
                            spool_text,
                            case["query"],
                            path=f"spool/{case['case_id']}.txt",
                            budget=jev_tile_search.SearchBudget(max_requests=4, max_tokens=16000),
                            live=False,
                        )
                        if any(needle in c.snippet for c in res.citations):
                            hit = True
                            recovered += 1

            if hit:
                recalls += 1
            if hit != oracle_hit:
                flips += 1

        metrics[arm] = {
            "needle_recall_rate": recalls / n,
            "decision_flip_rate": flips / n,
            "silent_drop_rate": (silent_drops / dropped_total) if dropped_total else 0.0,
            "reread_recovery_rate": (recovered / dropped_total) if dropped_total else 0.0,
        }

    return metrics


def test_build_evidence_slice_explicit_truncation_metadata() -> None:
    files = [f"file_{i}.py" for i in range(55)]
    diff = "x" * 4250
    contract = "c" * 1350

    ev = jev_gates.build_evidence_slice(
        task="test",
        files=files,
        diff_chunk=diff,
        issue_contract=contract,
        max_diff_chars=4000,
        max_contract_chars=1200,
        max_files=50,
    )
    assert ev["diff_truncated"] is True
    assert ev["diff_omitted_chars"] == 250
    assert ev["contract_truncated"] is True
    assert ev["contract_omitted_chars"] == 150
    assert ev["files_truncated"] is True
    assert ev["files_omitted_count"] == 5

    ev_small = jev_gates.build_evidence_slice(
        task="small",
        files=["a.py"],
        diff_chunk="+ok\n",
        issue_contract="short",
    )
    assert ev_small["diff_truncated"] is False
    assert ev_small["diff_omitted_chars"] == 0
    assert ev_small["contract_truncated"] is False
    assert ev_small["contract_omitted_chars"] == 0
    assert ev_small["files_truncated"] is False
    assert ev_small["files_omitted_count"] == 0


def test_three_arm_ablation_proves_truncation_cues_recover_needles() -> None:
    legacy = _run_ablation(use_truncation_cues=False)
    assert legacy["uncompressed"]["needle_recall_rate"] == 1.0
    assert legacy["compressed"]["needle_recall_rate"] == 0.0
    assert legacy["compressed"]["silent_drop_rate"] == 1.0
    assert legacy["compressed_plus_spool"]["reread_recovery_rate"] == 0.0
    assert legacy["compressed_plus_spool"]["decision_flip_rate"] == 1.0

    wired = _run_ablation(use_truncation_cues=True)
    assert wired["uncompressed"]["needle_recall_rate"] == 1.0
    assert wired["compressed"]["silent_drop_rate"] == 0.0
    assert wired["compressed_plus_spool"]["silent_drop_rate"] == 0.0
    assert wired["compressed_plus_spool"]["reread_recovery_rate"] > 0.0
    assert wired["compressed_plus_spool"]["reread_recovery_rate"] == 1.0
    assert wired["compressed_plus_spool"]["needle_recall_rate"] == 1.0
    assert wired["compressed_plus_spool"]["decision_flip_rate"] < wired["compressed"]["decision_flip_rate"]


def test_jev_gates_and_tile_search_log_usd_cost(tmp_path: Path) -> None:
    ledger = tmp_path / "routing_ledger.jsonl"

    pr_res = jev_gates.evaluate_pr_gate(
        files=["docs/readme.md"],
        diff_text="+hi\n",
        issue_contract="doc tweak",
        live=False,
        ledger_path=ledger,
    )
    assert "estimated_usd_cost" in pr_res
    assert pr_res["estimated_usd_cost"] == 0.0

    spool = tmp_path / "spool.txt"
    spool.write_text("line1\nNEEDLE_LEDGER_CHECK_8841\nline3\n", encoding="utf-8")
    rc = jev_tile_search.main([
        "--spool", str(spool),
        "--query", "NEEDLE_LEDGER_CHECK_8841",
        "--offline",
        "--budget-requests", "4",
        "--budget-tokens", "8000",
        "--ledger", str(ledger),
        "--json",
    ])
    assert rc == 0

    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 2
    assert rows[0]["record_type"] == "jev_gate_call"
    assert "estimated_usd_cost" in rows[0]
    assert "input_tokens" in rows[0]
    assert "latency_ms" in rows[0]
    assert rows[1]["record_type"] == "jev_tile_search"
    assert "estimated_usd_cost" in rows[1]
    assert "input_tokens" in rows[1]
    assert "latency_ms" in rows[1]
