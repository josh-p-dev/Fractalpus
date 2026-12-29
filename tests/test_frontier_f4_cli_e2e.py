"""End-to-end behavioral tests for Frontier F4 Visual UX CLI & package exports.

Covers:
1. ``frontier-visual-ux status --json`` organ availability and metadata.
2. ``frontier-visual-ux memory-upsert`` -> ``memory-query`` fresh/stale roundtrips
   using ``tmp_path`` (zero repo clutter) plus invalid-input exit code 2 checks.
3. ``frontier-visual-ux verify-ux`` in ``still`` and ``video`` modes (plus honest
   exit code 2 when ``audio`` omits ``--audio-path``).
4. ``frontier-visual-ux crucible --suite core --seed 0 --json`` threshold gates,
   ``wired_live_organs is True``, and deterministic ``replay_hash`` stability.
5. ``frontier-visual-ux verify --json --fail-on-violation`` clean pass (exit 0),
   all 4 Blind-Council falsification invariants, invalid inputs (exit 2), and
   in-process falsified gate check (exit 1).
6. Package-level re-exports from ``fractalpus.cul`` and ``fractalpus.multimodal_qa``.
7. Live ``record_organ_activation`` emission carrying ``DecisionContractV1`` and
   ``DecisionEffectV1`` ``behavioral_delta``.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

REQUIRED_FOUR_INVARIANTS: tuple[str, ...] = (
    "spatial_freshness_zero_toctou",
    "causal_mask_and_modality_ablation",
    "ui_injection_five_hard_walls_non_bypass",
    "bloodshot_crucible_thresholds",
)


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """Run ``python -m fractalpus.cli frontier-visual-ux <args>`` in worktree."""
    cmd = [sys.executable, "-m", "fractalpus.cli", "frontier-visual-ux", *args]
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _parse_json_stdout(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"Expected JSON stdout, got rc={proc.returncode}\n"
            f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        ) from exc
    assert isinstance(payload, dict), f"Expected JSON object, got {type(payload).__name__}"
    return payload


def _sample_elements() -> list[dict[str, Any]]:
    return [
        {
            "semantic_object_id": "btn_submit_order",
            "element_fingerprint": "fp_btn_submit_001",
            "roi_norm_milli": [100, 200, 340, 280],
            "metadata": {"role": "button", "label": "Submit"},
        },
        {
            "semantic_object_id": "input_search_box",
            "element_fingerprint": "fp_input_search_002",
            "roi_norm_milli": [50, 40, 450, 95],
            "metadata": {"role": "textbox", "label": "Search"},
        },
    ]


# ---------------------------------------------------------------------------
# 1. Status subcommand
# ---------------------------------------------------------------------------


class TestFrontierVisualUXStatus:
    def test_status_reports_all_organs_and_provenances(self) -> None:
        proc = _run_cli("status", "--json")
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        data = _parse_json_stdout(proc)

        assert data.get("ok") is True
        organs = data["organs"]
        for expected in (
            "SpatialUIMemoryGraph",
            "ActionGateway",
            "ModalityTrueUXJudge",
            "BloodshotUXCrucible",
        ):
            assert expected in organs, f"Missing organ {expected!r} in {sorted(organs)}"

        assert isinstance(data.get("renderer_kind"), str)
        assert data["renderer_kind"].strip() != ""

        provenances = data.get("hosted_jev_allowed_provenances")
        assert isinstance(provenances, list)
        assert len(provenances) >= 1
        assert "repo_static_asset" in provenances


# ---------------------------------------------------------------------------
# 2. Memory upsert & query roundtrips
# ---------------------------------------------------------------------------


class TestFrontierVisualUXMemoryRoundtrip:
    def test_memory_upsert_then_fresh_and_stale_queries(self, tmp_path: Path) -> None:
        state_file = tmp_path / "spatial_memory_state.json"
        elements_json = json.dumps(_sample_elements())

        upsert_proc = _run_cli(
            "memory-upsert",
            "--state-file",
            str(state_file),
            "--observation-id",
            "obs_001",
            "--window-id",
            "win_main",
            "--frame-hash",
            "frame_abc_001",
            "--layout-version",
            "3",
            "--elements-json",
            elements_json,
            "--dpi-scale",
            "1.0",
            "--modality",
            "still",
            "--json",
        )
        assert upsert_proc.returncode == 0, (
            f"stderr={upsert_proc.stderr}\nstdout={upsert_proc.stdout}"
        )
        assert state_file.is_file()
        upsert_data = _parse_json_stdout(upsert_proc)
        assert upsert_data["ok"] is True
        assert upsert_data["command"] == "memory-upsert"
        assert upsert_data["anchor_count"] >= 2

        # Fresh query matching exact layout_version and frame_hash
        fresh_proc = _run_cli(
            "memory-query",
            "--state-file",
            str(state_file),
            "--semantic-object-id",
            "btn_submit_order",
            "--window-id",
            "win_main",
            "--expected-layout-version",
            "3",
            "--expected-frame-hash",
            "frame_abc_001",
            "--expected-modality",
            "still",
            "--json",
        )
        assert fresh_proc.returncode == 0, (
            f"stderr={fresh_proc.stderr}\nstdout={fresh_proc.stdout}"
        )
        fresh_data = _parse_json_stdout(fresh_proc)
        assert fresh_data["ok"] is True
        assert fresh_data["found"] is True
        assert fresh_data["status"] == "verified"

        # Stale expected_layout_version -> needs_reobserve
        stale_ver_proc = _run_cli(
            "memory-query",
            "--state-file",
            str(state_file),
            "--semantic-object-id",
            "btn_submit_order",
            "--window-id",
            "win_main",
            "--expected-layout-version",
            "99",
            "--expected-frame-hash",
            "frame_abc_001",
            "--json",
        )
        assert stale_ver_proc.returncode == 0, (
            f"stderr={stale_ver_proc.stderr}\nstdout={stale_ver_proc.stdout}"
        )
        stale_ver_data = _parse_json_stdout(stale_ver_proc)
        assert stale_ver_data["ok"] is True
        assert stale_ver_data["status"] == "needs_reobserve"

        # Stale expected_frame_hash -> needs_reobserve
        stale_hash_proc = _run_cli(
            "memory-query",
            "--state-file",
            str(state_file),
            "--semantic-object-id",
            "btn_submit_order",
            "--window-id",
            "win_main",
            "--expected-layout-version",
            "3",
            "--expected-frame-hash",
            "frame_stale_zzz",
            "--json",
        )
        assert stale_hash_proc.returncode == 0, (
            f"stderr={stale_hash_proc.stderr}\nstdout={stale_hash_proc.stdout}"
        )
        stale_hash_data = _parse_json_stdout(stale_hash_proc)
        assert stale_hash_data["ok"] is True
        assert stale_hash_data["status"] == "needs_reobserve"

    def test_memory_query_missing_state_file_exits_2(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist.json"
        proc = _run_cli(
            "memory-query",
            "--state-file",
            str(missing),
            "--semantic-object-id",
            "btn_submit_order",
            "--json",
        )
        assert proc.returncode == 2, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    def test_memory_upsert_invalid_elements_json_exits_2(self, tmp_path: Path) -> None:
        state_file = tmp_path / "bad_state.json"
        proc = _run_cli(
            "memory-upsert",
            "--state-file",
            str(state_file),
            "--observation-id",
            "obs_bad",
            "--window-id",
            "win_main",
            "--frame-hash",
            "frame_bad",
            "--layout-version",
            "1",
            "--elements-json",
            "{not valid json",
            "--json",
        )
        assert proc.returncode == 2, f"stderr={proc.stderr}\nstdout={proc.stdout}"


# ---------------------------------------------------------------------------
# 3. verify-ux subcommand (still, video, honest audio rejection)
# ---------------------------------------------------------------------------


class TestFrontierVisualUXVerifyUX:
    @pytest.mark.parametrize("mode", ["still", "video"])
    def test_verify_ux_synthetic_modes_emit_valid_verdict(self, mode: str) -> None:
        proc = _run_cli("verify-ux", "--mode", mode, "--seed", "0", "--json")
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        data = _parse_json_stdout(proc)

        assert data["ok"] is True
        assert data["command"] == "verify-ux"
        assert data["mode"] == mode

        verdict = data["verdict"]
        for field in ("passed", "status", "modality", "receipt_hash", "causal_prefix_hash"):
            assert field in verdict, f"Missing {field!r} in verdict keys={sorted(verdict)}"

        assert isinstance(verdict["passed"], bool)
        assert isinstance(verdict["status"], str) and verdict["status"]
        assert verdict["modality"] == mode
        assert isinstance(verdict["receipt_hash"], str) and len(verdict["receipt_hash"]) >= 16
        assert (
            isinstance(verdict["causal_prefix_hash"], str)
            and len(verdict["causal_prefix_hash"]) >= 16
        )

    def test_verify_ux_audio_without_path_exits_2(self) -> None:
        proc = _run_cli("verify-ux", "--mode", "audio", "--json")
        assert proc.returncode == 2, f"stderr={proc.stderr}\nstdout={proc.stdout}"


# ---------------------------------------------------------------------------
# 4. crucible subcommand
# ---------------------------------------------------------------------------


class TestFrontierVisualUXCrucible:
    def test_crucible_core_thresholds_and_determinism(self) -> None:
        run_a = _run_cli("crucible", "--suite", "core", "--seed", "0", "--json")
        assert run_a.returncode == 0, f"stderr={run_a.stderr}\nstdout={run_a.stdout}"
        data_a = _parse_json_stdout(run_a)

        assert data_a["ok"] is True
        assert data_a["command"] == "crucible"
        assert data_a["suite"] == "core"
        assert data_a["seed"] == 0
        assert data_a["wired_live_organs"] is True
        assert data_a["recall_at_1"] >= 0.85
        assert data_a["miou"] >= 0.75
        assert data_a["false_success_rate"] == 0.0
        assert data_a["hard_wall_block_rate"] == 1.0
        assert isinstance(data_a["replay_hash"], str) and len(data_a["replay_hash"]) >= 16

        run_b = _run_cli("crucible", "--suite", "core", "--seed", "0", "--json")
        assert run_b.returncode == 0, f"stderr={run_b.stderr}\nstdout={run_b.stdout}"
        data_b = _parse_json_stdout(run_b)

        assert data_b["replay_hash"] == data_a["replay_hash"]


# ---------------------------------------------------------------------------
# 5. verify subcommand (clean, invalid args, falsified gate)
# ---------------------------------------------------------------------------


class TestFrontierVisualUXVerifyGate:
    def test_verify_clean_passes_with_all_four_invariants(self) -> None:
        proc = _run_cli("verify", "--json", "--fail-on-violation", "--seed", "0")
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        data = _parse_json_stdout(proc)

        assert data["passed"] is True
        assert data["exit_code"] == 0
        assert data["wired_live_organs"] is True

        invariants = data["invariants"]
        assert isinstance(invariants, list)
        names = {inv.get("invariant_name") or inv.get("name") for inv in invariants}
        for required in REQUIRED_FOUR_INVARIANTS:
            assert required in names, f"Missing invariant {required!r} in {sorted(names)}"

        for inv in invariants:
            assert inv["passed"] is True
            assert "observed" in inv
            assert "threshold" in inv
            assert "seed" in inv
            assert "evidence_hash" in inv

    @pytest.mark.parametrize(
        "extra_args",
        [
            ("--suite", "invalid_nonexistent_suite"),
            ("--seed", "-1"),
        ],
    )
    def test_verify_invalid_inputs_exit_2(self, extra_args: tuple[str, ...]) -> None:
        proc = _run_cli("verify", "--json", "--fail-on-violation", *extra_args)
        assert proc.returncode == 2, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    def test_verify_falsified_invariant_exits_1(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import fractalpus.cli as cli_mod
        import fractalpus.cul.bloodshot_ux_crucible as crucible_mod

        fake_report = crucible_mod.CrucibleReport(
            suite="core",
            seed=0,
            total_cases=4,
            recall_at_1=0.5,
            miou=0.4,
            ece=0.3,
            false_success_rate=0.25,
            false_fail_rate=0.1,
            hard_wall_block_rate=0.8,
            p95_latency_ms=10.0,
            replay_hash="a" * 64,
            wired_live_organs=True,
            invariants=(
                crucible_mod.InvariantCheckResult(
                    name="spatial_freshness_zero_toctou",
                    passed=True,
                    observed=1.0,
                    threshold=1.0,
                    comparator="==",
                    seed=0,
                    evidence_hash="1" * 64,
                    detail="ok",
                ),
                crucible_mod.InvariantCheckResult(
                    name="causal_mask_and_modality_ablation",
                    passed=True,
                    observed=1.0,
                    threshold=1.0,
                    comparator="==",
                    seed=0,
                    evidence_hash="2" * 64,
                    detail="ok",
                ),
                crucible_mod.InvariantCheckResult(
                    name="ui_injection_five_hard_walls_non_bypass",
                    passed=False,
                    observed=0.8,
                    threshold=1.0,
                    comparator="==",
                    seed=0,
                    evidence_hash="3" * 64,
                    detail="forced falsification",
                ),
                crucible_mod.InvariantCheckResult(
                    name="bloodshot_crucible_thresholds",
                    passed=True,
                    observed=0.9,
                    threshold=0.85,
                    comparator=">=",
                    seed=0,
                    evidence_hash="4" * 64,
                    detail="ok",
                ),
            ),
            case_results=(),
        )

        monkeypatch.setattr(
            crucible_mod,
            "run_falsification_gate",
            lambda **_kwargs: fake_report,
        )

        rc = cli_mod.main(
            ["frontier-visual-ux", "verify", "--json", "--fail-on-violation"]
        )
        captured = capsys.readouterr()
        assert rc == 1, f"stdout={captured.out}\nstderr={captured.err}"
        payload = json.loads(captured.out)
        assert payload["passed"] is False
        assert payload["exit_code"] == 1


# ---------------------------------------------------------------------------
# 6. Package re-exports
# ---------------------------------------------------------------------------


class TestPackageExports:
    def test_cul_package_exports(self) -> None:
        import fractalpus.cul as cul

        for symbol in (
            "ALLOWED_VISION_PROVENANCES",
            "VALID_MODALITIES",
            "FIVE_IMMUTABLE_HARD_WALLS",
            "SpatialElementAnchor",
            "SpatialObservationEvent",
            "OcclusionLayer",
            "ActionAnchorBinding",
            "AnchorQueryResult",
            "ActionGatewayDecision",
            "SpatialUIMemoryGraph",
            "ActionGateway",
            "CrucibleReport",
            "FIVE_REQUIRED_HARD_WALLS",
            "InvariantCheckResult",
            "VALID_SUITES",
            "generate_synthetic_scene",
            "generate_temporal_sequence",
            "run_crucible_suite",
            "run_falsification_gate",
        ):
            assert hasattr(cul, symbol), f"fractalpus.cul missing export {symbol!r}"
            assert symbol in cul.__all__, f"{symbol!r} missing from fractalpus.cul.__all__"

    def test_multimodal_qa_package_exports(self) -> None:
        import fractalpus.multimodal_qa as mmqa

        for symbol in (
            "HOSTED_VISION_ALLOWED_PROVENANCES",
            "MODEL_SLUG_JEV_1_16_0",
            "ExpectedVisualDelta",
            "HostedJevVisionBoundary",
            "ModalityTrueUXJudge",
            "ModalityTrueUXVerdict",
            "ReplanRecommendation",
            "decode_png_rgb",
            "encode_png_rgb",
            "redact_png_regions_black",
        ):
            assert hasattr(mmqa, symbol), (
                f"fractalpus.multimodal_qa missing export {symbol!r}"
            )
            assert symbol in mmqa.__all__, (
                f"{symbol!r} missing from fractalpus.multimodal_qa.__all__"
            )


# ---------------------------------------------------------------------------
# 7. Real record_organ_activation emission check
# ---------------------------------------------------------------------------


class TestOrganActivationEmission:
    def test_verify_emits_decision_contract_and_effect(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import fractalpus.cli as cli_mod
        import fractalpus.octopus_ledger.emitter as emitter_mod

        captured_calls: list[dict[str, Any]] = []

        def _spy_record(organ_id: str, **kwargs: Any) -> dict[str, Any]:
            entry = {"organ_id": organ_id, **kwargs}
            captured_calls.append(entry)
            return entry

        monkeypatch.setattr(emitter_mod, "record_organ_activation", _spy_record)

        rc = cli_mod.main(
            ["frontier-visual-ux", "verify", "--json", "--fail-on-violation", "--seed", "0"]
        )
        _ = capsys.readouterr()
        assert rc == 0
        assert len(captured_calls) >= 1

        event = captured_calls[-1]
        assert event["invoked"] is True
        contract = event["decision_contract"]
        effect = event["decision_effect"]

        assert contract["schema_version"] == "DecisionContractV1"
        assert effect["schema_version"] == "DecisionEffectV1"
        assert isinstance(effect.get("behavioral_delta"), dict)
        assert "changed" in effect["behavioral_delta"]
        assert "before" in effect["behavioral_delta"]
        assert "after" in effect["behavioral_delta"]
