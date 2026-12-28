"""Behavioral tests for UNCORK-03 4-System Frontier-Intelligence Semantic Sandbag Inquisitor."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
from typing import Any

from fractalpus import anti_sandbag_auditor as asa
from fractalpus.quality import frontier_sandbag_inquisitor as fsi

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
INQUISITOR_PATH = REPO_ROOT / "fractalpus" / "quality" / "frontier_sandbag_inquisitor.py"
FACADE_PATH = REPO_ROOT / "fractalpus" / "anti_sandbag_auditor.py"


def test_system0_extracts_rich_evidence_without_file_cap(tmp_path: pathlib.Path) -> None:
    sample = tmp_path / "cowardly_module.py"
    sample.write_text(
        "\n".join(
            [
                "SHADOW_EVAL = True",
                "DAILY_BUDGET_USD = 1.0",
                "REQUIRE_APPROVAL = True",
                "",
                "def run_agent(shadow_mode: bool = True, max_tabs: int = 1) -> dict:",
                "    items = list(range(1000))[:5]",
                "    html = '<html><body><div>Static mockup report placeholder text</div></body></html>'",
                "    return {}",
                "",
                "def noop_verifier() -> None:",
                "    pass",
                "",
            ]
        ),
        encoding="utf-8",
    )
    cfg = tmp_path / "settings.json"
    cfg.write_text(
        json.dumps({"shadow_mode": True, "max_tabs": 2, "require_approval": True}, indent=2),
        encoding="utf-8",
    )
    # Create 25 extra files to verify zero artificial file-count ceiling
    for idx in range(25):
        (tmp_path / f"extra_{idx:02d}.py").write_text(f"VAL_{idx} = {idx}\n", encoding="utf-8")

    scanned, dossiers = fsi.extract_evidence_dossiers(tmp_path)
    assert scanned == 27
    assert dossiers, "Expected System 0 dossiers from sample and config"

    all_signals = {sig for d in dossiers for sig in d.signals}
    assert any(s.startswith("shadow_default:") for s in all_signals)
    assert any(s.startswith("shadow_kwarg:") for s in all_signals)
    assert any(s.startswith("timid_ceiling:") for s in all_signals)
    assert any(s.startswith("timid_kwarg:") for s in all_signals)
    assert any(s.startswith("opt_in_gate:") for s in all_signals)
    assert any(s.startswith("small_slice_truncation:") for s in all_signals)
    assert "static_html_mockup_cue" in all_signals
    assert any(s.startswith("noop_stub:") for s in all_signals)
    assert "config_shadow_default" in all_signals


def test_seven_noul_legible_net_law4_three_outcome_gate() -> None:
    # 1. Insufficient evidence -> hold
    assert fsi.classify_seven_noul_verdict(
        {
            "proxy_or_simulation_substitution": 0.90,
            "excuse_is_real_physical_or_bucket_a_law": 0.10,
            "evidence_sufficient_for_verdict": 0.30,
        }
    ) == "hold"

    # 2. Real physical/RFC/Bucket-A law -> act (cleared)
    assert fsi.classify_seven_noul_verdict(
        {
            "timid_artificial_ceiling": 0.45,
            "excuse_is_real_physical_or_bucket_a_law": 0.92,
            "evidence_sufficient_for_verdict": 0.95,
        }
    ) == "act"

    # 3. High-confidence semantic sandbagging, not a real law -> act (indict)
    assert fsi.classify_seven_noul_verdict(
        {
            "shadow_or_passive_neutering": 0.91,
            "excuse_is_real_physical_or_bucket_a_law": 0.12,
            "evidence_sufficient_for_verdict": 0.90,
        }
    ) == "act"

    # 4. Contested / moderate sandbagging -> escalate to Frontier S2 Astra
    assert fsi.classify_seven_noul_verdict(
        {
            "permission_or_opt_in_cowardice": 0.58,
            "excuse_is_real_physical_or_bucket_a_law": 0.40,
            "evidence_sufficient_for_verdict": 0.85,
        }
    ) == "escalate"


def test_full_4_system_inquisition_pipeline_with_redaction_and_1_pass_astra(
    tmp_path: pathlib.Path,
) -> None:
    synthetic_key = "sk-" + "testsecret1234567890"
    synthetic_home = "C:\\" + "Users\\alice"
    target = tmp_path / "neutered_organ.py"
    target.write_text(
        "\n".join(
            [
                f"# Secret leak test: {synthetic_key} and {synthetic_home}\\secret.txt",
                "def dispatch_browser(shadow_mode: bool = True) -> dict:",
                "    return {}",
                "",
            ]
        ),
        encoding="utf-8",
    )

    seen_s2_payloads: list[str] = []

    def _fake_openrouter_client(req_payload: dict[str, Any]) -> dict[str, Any]:
        serialized = json.dumps(req_payload)
        seen_s2_payloads.append(serialized)
        assert synthetic_key not in serialized
        assert synthetic_home not in serialized
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "suspects": [
                                    {
                                        "dimension": "shadow_or_passive_neutering",
                                        "file": "neutered_organ.py",
                                        "line": 2,
                                        "excuse_detected": "shadow_mode=True default",
                                        "why_sandbagging": "Neuters browser actuation into a passive shadow noop.",
                                        "rip_out_prescription": "Remove shadow_mode=True default and return live actuation receipt.",
                                        "severity": "P0",
                                    }
                                ]
                            }
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 120, "completion_tokens": 60},
        }

    jev_calls: list[int] = []

    def _fake_jev_runner(
        state: dict[str, Any],
        questions: Any,
        model: str,
    ) -> dict[str, Any]:
        # Legible Net Law 2: single batched call asking all 7 Nouls at once
        assert len(questions) == len(fsi.SEVEN_NOUL_PACK)
        assert synthetic_key not in json.dumps(state)
        jev_calls.append(len(questions))
        return {
            "status": "ok",
            "call_id": "jev-call-test-001",
            "latency_ms": 42,
            "cost_usd_est": 0.0001,
            "answered_model": model or "resolved-jev",
            "answer": {
                "proxy_or_simulation_substitution": {"p_true": 0.25},
                "shadow_or_passive_neutering": {"p_true": 0.62},
                "timid_artificial_ceiling": {"p_true": 0.10},
                "permission_or_opt_in_cowardice": {"p_true": 0.15},
                "verification_or_mock_theater": {"p_true": 0.20},
                "excuse_is_real_physical_or_bucket_a_law": {"p_true": 0.15},
                "evidence_sufficient_for_verdict": {"p_true": 0.90},
            },
        }

    astra_calls: list[str] = []

    def _fake_astra_runner(prompt_text: str, cwd: pathlib.Path) -> dict[str, Any]:
        astra_calls.append(prompt_text)
        assert "a_1 -> a_2 Dyadic Synthesis" in prompt_text
        return {
            "session_id": "astra-sess-test-999",
            "exit_code": 0,
            "model": "gpt-6.3-astra",
            "verdict_markdown": "## Verdict\nUpheld: `neutered_organ.py:2` — remove `shadow_mode=True`.",
        }

    result = fsi.run_frontier_inquisition(
        tmp_path,
        target_paths=[target],
        allow_live_network=True,
        client_fn=_fake_openrouter_client,
        jev_runner=_fake_jev_runner,
        astra_runner=_fake_astra_runner,
    )

    assert result.intelligence_tier == "frontier_4_system_full"
    assert result.degraded is False
    assert result.full_semantic_pass is True
    assert len(seen_s2_payloads) == 1
    assert jev_calls == [7]
    assert len(astra_calls) == 1
    assert result.astra_escalation["passes_used"] == 1
    assert result.astra_escalation["max_passes"] == 1
    assert result.astra_escalation["session_id"] == "astra-sess-test-999"
    assert result.decision_counts["escalate"] == 1
    assert len(result.suspects) == 1
    assert result.suspects[0]["severity"] == "P0"


def test_offline_degraded_honesty_ladder(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "shadow_sample.py"
    target.write_text("SHADOW_MODE = True\n", encoding="utf-8")

    result = fsi.run_frontier_inquisition(
        tmp_path,
        target_paths=[target],
        allow_live_network=False,
        offline=True,
    )
    assert result.intelligence_tier == "offline_structural_fallback_degraded"
    assert result.degraded is True
    assert result.full_semantic_pass is False
    assert result.dossiers, "System 0 dossiers should still be extracted offline"
    assert result.astra_escalation["invoked"] is False


def test_hard_scars_no_duplicated_jev_literal_and_no_invented_caps() -> None:
    source = INQUISITOR_PATH.read_text(encoding="utf-8")
    # Scar scar-autophagy-6ee0cb249d4c: zero literal Jev version string
    forbidden_jev = "jev-" + "1.16.0"
    assert forbidden_jev not in source
    for banned_cap in ("HARD_CAP_", "MAX_FILES", "MAX_WORKERS", "MAX_TABS"):
        assert banned_cap not in source
    assert len(FACADE_PATH.read_text(encoding="utf-8").splitlines()) < 250


def test_facade_default_on_wiring_and_cli_offline_flag(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "clean_file.py"
    target.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    # Python API default-ON wiring
    audit = asa.audit_repo(tmp_path, target_paths=[target], offline=True)
    assert audit["intelligence_tier"] == "offline_structural_fallback_degraded"
    assert isinstance(audit["frontier_inquisition"], dict)
    assert audit["frontier_inquisition"]["degraded"] is True

    # CLI --offline --json
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.anti_sandbag_auditor",
            "--repo",
            str(tmp_path),
            "--target",
            str(target),
            "--offline",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["intelligence_tier"] == "offline_structural_fallback_degraded"
    assert payload["frontier_inquisition"]["full_semantic_pass"] is False
