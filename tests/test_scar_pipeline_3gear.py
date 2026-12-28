"""Focused tests for the 3-Gear smartscript.v2 scar pipeline (#3745)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.rsi import scar_compiler
from scripts import scar_harvester


def test_smartscript_dag_artifact_valid() -> None:
    dag_path = Path(__file__).resolve().parents[1] / scar_compiler.SCAR_PIPELINE_SMARTSCRIPT_RELPATH
    assert dag_path.is_file(), f"Missing {dag_path}"
    data = json.loads(dag_path.read_text(encoding="utf-8"))
    assert data["schema_version"] == "smartscript.v2"
    assert data["extends"] == "base-3gear-core"
    nodes = data["composition"]["nodes"]
    kinds = [n["kind"] for n in nodes]
    assert "call" in kinds
    assert "jev_s1" in kinds
    assert "agentic_explore" in kinds
    ids = [n["id"] for n in nodes]
    assert ids == [
        "s0_structural_extract",
        "s1_jev_signal_gate",
        "s2_openrouter_synthesize",
        "s0_receipt_and_persist",
    ]


def test_s0_drops_autophagy_literal_drift_noise() -> None:
    candidates = [
        {
            "scar_id": "scar-autophagy-6ee0cb249d4c",
            "source": "sleep_autophagy",
            "tags": ["autophagy", "ssot_drift", "model_slug"],
            "title": "SSOT literal drift (model_slug): MODEL_SLUG_JEV_1_16_0",
            "severity": "P2",
        },
        {
            "id": "scar-autophagy-27063a303911",
            "source": "sleep_autophagy",
            "tags": ["autophagy", "cement_test"],
            "title": "Cement test churn: tests/test_wheel_smoke_gate.py",
            "severity": "P2",
        },
        {
            "scar_id": "scar-9e8f2b257eec",
            "source": "astra",
            "title": "Broken installations shadow working interpreters.",
            "reason": "fractalpus/podcast/kokoro_driver.py:23 raises OSError exit code 1",
            "severity": "P1",
            "owned_globs": ["fractalpus/podcast/kokoro_driver.py"],
        },
    ]
    kept, receipt = scar_compiler.run_scar_pipeline_3gear(candidates, offline=True)
    assert receipt["engine"] == "deterministic_s0_offline"
    assert receipt["autophagy_noise_dropped"] == 2
    assert receipt["signal_kept_count"] == 1
    assert kept[0]["scar_id"] == "scar-9e8f2b257eec"
    facts = kept[0]["structural_facts"]
    assert "fractalpus/podcast/kokoro_driver.py" in facts["paths"]
    assert 1 in facts["exit_codes"]
    assert "fractalpus/podcast/kokoro_driver.py:23" in facts["stack_frames"]


def test_3gear_s1_and_s2_gating_dedup_and_receipts() -> None:
    candidates = [
        {
            "scar_id": "scar-real-1",
            "title": "Broken interpreter shadows working fallback",
            "reason": "OSError on import causes exit code 1 in kokoro_driver.py:23",
            "severity": "P1",
            "owned_globs": ["fractalpus/podcast/kokoro_driver.py"],
        },
        {
            "scar_id": "scar-real-dup",
            "title": "Broken interpreter shadows fallback (duplicate)",
            "reason": "Same OSError import issue in kokoro_driver.py:23",
            "severity": "P1",
            "owned_globs": ["fractalpus/podcast/kokoro_driver.py"],
        },
        {
            "scar_id": "scar-low-signal",
            "title": "Minor typo in comment",
            "reason": "Cosmetic wording drift only",
            "severity": "P2",
        },
    ]

    def fake_jev(item: dict[str, Any], model: str) -> dict[str, Any]:
        if item["scar_id"] == "scar-low-signal":
            return {
                "is_genuine_scar": False,
                "p_yes": 0.12,
                "signal_strength": 0.1,
                "category": "general",
                "call_id": "jev-test-001",
                "model": model,
                "latency_ms": 42.0,
            }
        return {
            "is_genuine_scar": True,
            "p_yes": 0.94,
            "signal_strength": 0.88,
            "category": "general",
            "call_id": "jev-test-002",
            "model": model,
            "latency_ms": 51.0,
        }

    def fake_s2(item: dict[str, Any], model: str) -> dict[str, Any]:
        return {
            "is_noise": False,
            "one_line_summary": "Validate interpreter imports before selecting it.",
            "category": "general",
            "dedupe_signature": "kokoro-interpreter-import-validation",
            "expected_behavior": "Skip broken interpreters and continue probing.",
            "model": model,
            "cache_hit": True,
            "latency_ms": 12.5,
        }

    kept, receipt = scar_harvester.run_3gear_pipeline(
        candidates, jev_fn=fake_jev, s2_fn=fake_s2
    )
    assert receipt["engine"] == "3gear_s0_s1_s2"
    assert receipt["jev_call_id"] == "jev-test-002"
    assert "jev-test-001" in receipt["jev_call_ids"]
    assert receipt["openrouter_model"].endswith(":floor")
    assert receipt["cache_hit"] is True
    assert receipt["s1_noise_dropped"] == 1
    assert receipt["deduped_count"] == 1
    assert receipt["signal_kept_count"] == 1
    assert kept[0]["synthesized_summary"] == "Validate interpreter imports before selecting it."
    assert kept[0]["dedupe_signature"] == "kokoro-interpreter-import-validation"


def test_readonly_s2_tool_sandbox(tmp_path: Path) -> None:
    target = tmp_path / "pkg" / "mod.py"
    target.parent.mkdir(parents=True)
    target.write_text("def hello():\n    return 42\n", encoding="utf-8")

    ok = scar_compiler._run_readonly_s2_tool("read_file", {"path": "pkg/mod.py"}, tmp_path)
    assert ok["ok"] is True
    assert "return 42" in ok["content"]

    listed = scar_compiler._run_readonly_s2_tool("list_files", {"subdir": "pkg"}, tmp_path)
    assert listed["ok"] is True
    assert "pkg/mod.py" in listed["entries"]

    denied = scar_compiler._run_readonly_s2_tool("read_file", {"path": "../../etc/passwd"}, tmp_path)
    assert denied["ok"] is False

    unknown = scar_compiler._run_readonly_s2_tool("rm_rf", {}, tmp_path)
    assert unknown["ok"] is False


def test_compile_scars_from_findings_attaches_pipeline_receipt(tmp_path: Path) -> None:
    findings = [
        {
            "scar_id": "scar-autophagy-noise-1",
            "source": "sleep_autophagy",
            "tags": ["autophagy", "ssot_drift"],
            "severity": "P1",
            "verdict": "FAIL",
            "title": "SSOT literal drift: SEMVER_3_0_0",
            "affected_paths": ["scripts/org_vitals.py"],
        }
    ]
    res = scar_compiler.compile_scars_from_findings(
        findings,
        repo_root=tmp_path,
        emit_ledger=False,
        offline=True,
    )
    assert res["promoted_count"] == 0
    assert res["graveyard_count"] == 0
    assert res["pipeline_receipt"] is not None
    assert res["pipeline_receipt"]["autophagy_noise_dropped"] == 1
