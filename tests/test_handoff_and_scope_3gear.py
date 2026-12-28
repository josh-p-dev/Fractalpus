"""Focused tests for the 3-Gear handoff & dual-blade scope SmartScript facade (#3745)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.consolidation.lossless_handoff_compressor import (
    compress_handoff,
    extract_irreducible_anchors,
)
from fractalpus.epistemic_calibration.dual_blade_scope_scorer import (
    score_scope_delivery,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DAG_PATH = REPO_ROOT / "smartscripts" / "handoff_and_scope_3gear.smartscript.json"


def test_smartscript_dag_schema_and_p0_doctrine() -> None:
    assert DAG_PATH.is_file(), f"Missing DAG artifact: {DAG_PATH}"
    data = json.loads(DAG_PATH.read_text(encoding="utf-8"))
    assert data.get("schema_version") == "smartscript.v2"
    assert data.get("composition_id") == "handoff-and-scope-3gear"
    assert data.get("extends") == "base-3gear-core"

    nodes_by_id = {n["id"]: n for n in data["nodes"]}
    for required_id in (
        "s0_extract_anchors",
        "s0_parse_brief_and_diff",
        "s1_handoff_preservation_gate",
        "s1_scope_sandbag_gate",
        "s2_distill_handoff",
        "s2_epistemic_rationale",
    ):
        assert required_id in nodes_by_id, f"Missing node {required_id}"

    for s2_id in ("s2_distill_handoff", "s2_epistemic_rationale"):
        assert nodes_by_id[s2_id].get("kind") == "agentic_explore"
        spec = nodes_by_id[s2_id]["spec"]
        assert spec.get("context_policy") == "full_architectural_neighborhood"
        assert spec.get("curiosity_loop") is True
        tools = set(spec.get("read_only_tools") or [])
        assert {"read_file", "search_code", "list_files", "git_log"}.issubset(tools)
        assert "tool_calls_count" in (spec.get("receipt_fields") or [])


def test_compress_handoff_offline_hermetic() -> None:
    payload = (
        "Founder ruling: Keep 3-Gear S0/S1/S2 architecture strict.\n"
        "Commit e8cb57e7 merged PR #3738 in fractalpus/consolidation/lossless_handoff_compressor.py.\n"
        "Exit code: 0\n"
        "Risk: verify live hosted Jev receipts before merge.\n"
    )
    anchors = extract_irreducible_anchors(payload)
    assert "e8cb57e7" in anchors["commit_shas"]
    assert "#3738" in anchors["issue_pr_refs"]

    capsule = compress_handoff(payload, max_bytes=4096, offline=True, dry_run=True)
    assert capsule.within_budget is True
    assert capsule.verification["passed"] is True
    assert capsule.three_gear_receipt is not None
    assert capsule.three_gear_receipt["s1_status"] == "offline"
    assert capsule.three_gear_receipt["s2_status"] == "offline"


def test_compress_handoff_injected_s1_s2_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_3GEAR_OFFLINE", raising=False)

    def fake_jev_ask_pack(state, questions, **kwargs):
        return SimpleNamespace(
            status="ok",
            call_id="jev-test-handoff-001",
            answered_model="jev-1.16.0",
            answer={
                "founder_rulings_preserved": 0.96,
                "tensions_and_hedges_preserved": 0.94,
                "anchors_complete": 0.99,
            },
            latency_ms=42.5,
        )

    def fake_openrouter(messages, **kwargs):
        return {
            "content": "Concise 3-gear summary: PR #3738 commit e8cb57e7 exit code 0.",
            "model": "deepseek/deepseek-v4.1-flash-1214:floor",
            "tool_calls_count": 0,
        }

    payload = (
        "Founder ruling: Preserve irreducible anchors.\n"
        "Commit e8cb57e7 merged PR #3738.\n"
        "Exit code: 0\n"
        "Caveat: check cache hit path.\n"
    )
    capsule = compress_handoff(
        payload,
        max_bytes=4096,
        offline=False,
        ops_dir=tmp_path,
        explicit_ops_dir=True,
        dry_run=True,
        jev_ask_pack_fn=fake_jev_ask_pack,
        openrouter_fn=fake_openrouter,
    )
    receipt = capsule.three_gear_receipt
    assert receipt is not None
    assert receipt["s1_status"] in {"live", "live_ok"}
    assert receipt["jev_call_id"] == "jev-test-handoff-001"
    assert receipt["s2_status"] in {"live", "live_ok", "cache_hit"}
    assert "tool_calls_count" in receipt
    assert "context_files_count" in receipt
    assert capsule.verification["passed"] is True


def test_score_scope_delivery_injected_s1_s2_and_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_3GEAR_OFFLINE", raising=False)

    def fake_jev_ask_pack(state, questions, **kwargs):
        return SimpleNamespace(
            status="ok",
            call_id="jev-test-scope-001",
            answered_model="jev-1.16.0",
            answer={
                "deferred_to_v2": 0.85,
                "dropped_requirements": 0.12,
                "toy_happy_path_slice": 0.08,
                "lowered_thresholds": 0.05,
                "scope_verdict": "escalate",
            },
            latency_ms=55.0,
        )

    def fake_openrouter(**kwargs):
        return {
            "content": "Scope review indicates a potential ungrounded deferral; verify before merge.",
            "model": "deepseek/deepseek-v4.1-flash-1214:floor",
            "tool_calls_count": 0,
        }

    brief = "Implement `greet(name)` in `fractalpus/example_mod.py`."
    diff = (
        "diff --git a/fractalpus/example_mod.py b/fractalpus/example_mod.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/fractalpus/example_mod.py\n"
        "@@ -0,0 +1,3 @@\n"
        "+def greet(name: str) -> str:\n"
        "+    # will handle edge cases later\n"
        "+    return f'hi {name}'\n"
    )
    report = score_scope_delivery(
        brief,
        diff,
        ops_dir=str(tmp_path),
        offline=False,
        jev_ask_pack_fn=fake_jev_ask_pack,
        openrouter_fn=fake_openrouter,
    )
    assert report.verdict in {"escalate", "hold"}
    assert any(f.family == "deferred_to_v2" for f in report.findings)
    receipt = report.three_gear_receipt
    assert receipt["s1_status"] in {"ok", "live", "live_ok"}
    assert receipt["jev_call_id"] == "jev-test-scope-001"
    assert receipt["s2_status"] in {"ok", "live", "live_ok", "cache_hit"}
    assert "tool_calls_count" in receipt
    assert "context_files_count" in receipt
    assert "three_gear_receipt" in report.to_dict()
