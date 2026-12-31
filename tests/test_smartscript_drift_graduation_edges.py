"""Behavioral edge tests for SmartScript v2 drift_recompiler & graduation_pipeline (#6425)."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
)
from fractalpus.smartscripts.drift_recompiler import (
    DRIFT_SCHEMA_OR_SHA_DRIFT,
    CandidatePack,
    detect_pack_drift,
    recompile_drifted_pack,
    shadow_verify_candidate,
)
from fractalpus.smartscripts.graduation_pipeline import (
    _check_already_graduated,
    _run_argv,
    crystallize_live_trajectories,
    mine_and_graduate,
    replay_graduated_skill,
    shadow_verify_skill,
    validate_graduation_promotion_gate,
)

_BAD_TIMEOUTS: list[Any] = [
    float("nan"),
    float("inf"),
    float("-inf"),
    0,
    0.0,
    -1.0,
    True,
    False,
    "30",
]


def _make_minimal_pack(tmp_path: Path, skill_id: str = "demo-skill") -> tuple[Path, Path, CandidatePack]:
    store_dir = tmp_path / "store"
    pack_dir = store_dir / skill_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    script_src = "import sys\nsys.exit(0)\n"
    script_path = pack_dir / "v1.py"
    script_path.write_text(script_src, encoding="utf-8")
    script_sha = _sha256_hex(script_src)

    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=skill_id,
        version=1,
        schema_version="2.1",
        manifest_schema_version="2.1",
        compiler_abi="smartscripts.v2",
        steps=[
            SmartScriptStep(
                step_index=0,
                step_kind="shell",
                modality="cli",
                action="python -c 'pass'",
                params={"argv": ["python", "-c", "pass"]},
                expected_exit_code=0,
                timeout_s=5.0,
            )
        ],
        script_filename="v1.py",
        script_sha256=script_sha,
    )
    manifest.manifest_sha256 = manifest.compute_sha256()
    manifest_path = pack_dir / "v1.manifest.json"
    manifest_path.write_text(json.dumps(manifest.to_dict(), indent=2), encoding="utf-8")
    active = {
        "skill_id": skill_id,
        "active_version": 1,
        "versions": [1],
        "script_sha256": script_sha,
        "manifest_sha256": manifest.manifest_sha256,
    }
    (pack_dir / "active.json").write_text(json.dumps(active, indent=2), encoding="utf-8")
    candidate = CandidatePack(
        skill_id=skill_id,
        version=1,
        staging_dir=pack_dir,
        manifest_path=manifest_path,
        script_path=script_path,
        manifest=manifest,
        script_sha256=script_sha,
        manifest_sha256=manifest.manifest_sha256,
        source_dir=pack_dir,
    )
    return store_dir, pack_dir, candidate


class TestDriftRecompilerEdges:
    @pytest.mark.parametrize("bad_timeout", _BAD_TIMEOUTS)
    def test_detect_pack_drift_rejects_invalid_timeout(
        self, tmp_path: Path, bad_timeout: Any
    ) -> None:
        _store, pack_dir, _cand = _make_minimal_pack(tmp_path)
        with pytest.raises((TypeError, ValueError), match="timeout_s"):
            detect_pack_drift(pack_dir, timeout_s=bad_timeout)

    @pytest.mark.parametrize("bad_timeout", _BAD_TIMEOUTS)
    def test_shadow_verify_candidate_rejects_invalid_timeout(
        self, tmp_path: Path, bad_timeout: Any
    ) -> None:
        _store, _pack_dir, cand = _make_minimal_pack(tmp_path)
        with pytest.raises((TypeError, ValueError), match="timeout_s"):
            shadow_verify_candidate(cand, timeout_s=bad_timeout)

    @pytest.mark.parametrize("bad_timeout", _BAD_TIMEOUTS)
    def test_recompile_drifted_pack_rejects_invalid_timeout(
        self, tmp_path: Path, bad_timeout: Any
    ) -> None:
        store, _pack_dir, _cand = _make_minimal_pack(tmp_path)
        with pytest.raises((TypeError, ValueError), match="timeout_s"):
            recompile_drifted_pack(store, "demo-skill", timeout_s=bad_timeout)

    def test_detect_pack_drift_flags_bool_active_version(self, tmp_path: Path) -> None:
        _store, pack_dir, _cand = _make_minimal_pack(tmp_path)
        active_path = pack_dir / "active.json"
        active = json.loads(active_path.read_text(encoding="utf-8"))
        active["active_version"] = True
        active_path.write_text(json.dumps(active), encoding="utf-8")

        report = detect_pack_drift(pack_dir)
        assert report.drifted is True
        assert DRIFT_SCHEMA_OR_SHA_DRIFT in report.drift_kinds

    def test_detect_pack_drift_flags_malformed_active_json(self, tmp_path: Path) -> None:
        _store, pack_dir, _cand = _make_minimal_pack(tmp_path)
        (pack_dir / "active.json").write_text("{not-json", encoding="utf-8")

        report = detect_pack_drift(pack_dir)
        assert report.drifted is True
        assert DRIFT_SCHEMA_OR_SHA_DRIFT in report.drift_kinds

    def test_detect_pack_drift_flags_escaping_script_filename(self, tmp_path: Path) -> None:
        _store, pack_dir, _cand = _make_minimal_pack(tmp_path)
        manifest_path = pack_dir / "v1.manifest.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        data["script_filename"] = "../../outside.py"
        manifest_path.write_text(json.dumps(data), encoding="utf-8")

        report = detect_pack_drift(pack_dir)
        assert report.drifted is True
        assert DRIFT_SCHEMA_OR_SHA_DRIFT in report.drift_kinds

    @pytest.mark.parametrize("bad_skill_id", ["", ".", "..", "a/b", "a\\b"])
    def test_recompile_rejects_path_traversal_skill_id(
        self, tmp_path: Path, bad_skill_id: str
    ) -> None:
        store, _pack_dir, _cand = _make_minimal_pack(tmp_path)
        with pytest.raises(ValueError, match="path traversal"):
            recompile_drifted_pack(store, bad_skill_id)


class TestGraduationPipelineEdges:
    @pytest.mark.parametrize("bad_timeout", _BAD_TIMEOUTS)
    def test_run_argv_rejects_invalid_timeout(self, tmp_path: Path, bad_timeout: Any) -> None:
        rc, _out, _err, err = _run_argv(["python", "-c", "pass"], cwd=tmp_path, timeout_sec=bad_timeout)
        assert rc == -1
        assert "timeout_sec" in err

    @pytest.mark.parametrize("bad_timeout", _BAD_TIMEOUTS)
    def test_shadow_verify_skill_rejects_invalid_timeout(
        self, tmp_path: Path, bad_timeout: Any
    ) -> None:
        store, _pack_dir, _cand = _make_minimal_pack(tmp_path)
        with pytest.raises(ValueError, match="timeout_sec"):
            shadow_verify_skill(
                "demo-skill",
                store_dir=store,
                expected_commands=[],
                cwd=tmp_path,
                timeout_sec=bad_timeout,
            )

    @pytest.mark.parametrize("bad_timeout", _BAD_TIMEOUTS)
    def test_replay_graduated_skill_rejects_invalid_timeout(
        self, tmp_path: Path, bad_timeout: Any
    ) -> None:
        store, _pack_dir, _cand = _make_minimal_pack(tmp_path)
        with pytest.raises(ValueError, match="timeout_sec"):
            replay_graduated_skill(
                "demo-skill",
                store_dir=store,
                repo_root=tmp_path,
                timeout_sec=bad_timeout,
            )

    @pytest.mark.parametrize("bad_timeout", _BAD_TIMEOUTS)
    def test_mine_and_graduate_rejects_invalid_timeout(
        self, tmp_path: Path, bad_timeout: Any
    ) -> None:
        wal = tmp_path / "wal.jsonl"
        wal.write_text("", encoding="utf-8")
        with pytest.raises(ValueError, match="timeout_sec"):
            mine_and_graduate(
                wal,
                store_dir=tmp_path / "store",
                repo_root=tmp_path,
                timeout_sec=bad_timeout,
            )

    @pytest.mark.parametrize("bad_timeout", _BAD_TIMEOUTS)
    def test_crystallize_rejects_invalid_timeout(
        self, tmp_path: Path, bad_timeout: Any
    ) -> None:
        with pytest.raises(ValueError, match="timeout_sec"):
            crystallize_live_trajectories(
                [],
                store_dir=tmp_path / "store",
                repo_root=tmp_path,
                timeout_sec=bad_timeout,
            )

    def test_check_already_graduated_fails_closed_on_missing_sha(self, tmp_path: Path) -> None:
        store, pack_dir, _cand = _make_minimal_pack(tmp_path)
        manifest_path = pack_dir / "v1.manifest.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        data["motif_sha256"] = "abc123"
        data["script_sha256"] = ""
        manifest_path.write_text(json.dumps(data), encoding="utf-8")

        already, _ver, _sha, _mp, _sp = _check_already_graduated(store, "demo-skill", "abc123")
        assert already is False

    def test_shadow_verify_skill_fails_closed_on_missing_sha(self, tmp_path: Path) -> None:
        store, pack_dir, _cand = _make_minimal_pack(tmp_path)
        manifest_path = pack_dir / "v1.manifest.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        data["script_sha256"] = ""
        manifest_path.write_text(json.dumps(data), encoding="utf-8")

        result = shadow_verify_skill(
            "demo-skill",
            store_dir=store,
            expected_commands=[],
            cwd=tmp_path,
        )
        assert result.passed is False
        assert any("missing script_sha256" in m for m in result.mismatches)

    def test_crystallize_skips_bool_and_malformed_exit_codes(self, tmp_path: Path) -> None:
        trajectories = [
            {
                "trajectory_id": "t1",
                "session_id": "s1",
                "steps": ["echo one", "echo two"],
                "verified": True,
                "exit_codes": [False, False],
            },
            {
                "trajectory_id": "t2",
                "session_id": "s2",
                "steps": ["echo one", "echo two"],
                "verified": True,
                "exit_codes": ["0", "0"],
            },
            {
                "trajectory_id": "t3",
                "session_id": "s3",
                "steps": ["echo one", "echo two"],
                "verified": True,
                "exit_codes": [None, 0],
            },
        ]
        report = crystallize_live_trajectories(
            trajectories,
            store_dir=tmp_path / "store",
            repo_root=tmp_path,
            min_occurrences=1,
            min_steps=2,
        )
        assert report.recurring_candidates == 0
        assert report.graduated_count == 0

    def test_validate_graduation_promotion_gate_fail_closed(self) -> None:
        valid_receipt = {
            "status": "graduated",
            "pass_rate": 1.0,
            "error_rate": 0.0,
            "duration_ms": 12.5,
            "cost_usd": 0.0,
            "shadow_verify": {"passed": True, "rolled_back": False, "duration_ms": 10.0},
            "canary_receipt": {"passed": True},
        }
        assert validate_graduation_promotion_gate(valid_receipt) == (True, "ok")

        ok, reason = validate_graduation_promotion_gate(None)
        assert ok is False and reason == "missing_receipt"

        ok, reason = validate_graduation_promotion_gate(
            valid_receipt, min_pass_rate=math.nan
        )
        assert ok is False and reason == "invalid_min_pass_rate_threshold"

        bad_nan = {**valid_receipt, "pass_rate": float("nan")}
        ok, reason = validate_graduation_promotion_gate(bad_nan)
        assert ok is False and "non_finite" in reason

        bad_bool = {**valid_receipt, "score": True}
        ok, reason = validate_graduation_promotion_gate(bad_bool)
        assert ok is False and reason == "bool_as_number:score"

        missing_sv = {k: v for k, v in valid_receipt.items() if k != "shadow_verify"}
        ok, reason = validate_graduation_promotion_gate(missing_sv)
        assert ok is False and reason == "missing_shadow_verify"

        missing_canary = {k: v for k, v in valid_receipt.items() if k != "canary_receipt"}
        ok, reason = validate_graduation_promotion_gate(missing_canary)
        assert ok is False and reason == "missing_canary_receipt"
