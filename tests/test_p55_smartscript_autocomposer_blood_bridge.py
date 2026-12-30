"""End-to-end real-runtime tests for SmartScript Auto-Composer & Blood bridges."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.__main__ import main as smartscripts_main
from fractalpus.smartscripts.auto_composer import (
    compose_motifs_to_smartscript_v2,
    crystallize_composition,
    load_crystallized_composition,
    seal_smartscript_manifest,
    verify_smartscript_manifest_seal,
)
from fractalpus.smartscripts.blood_motif_bridge import (
    BACKEND_PYTHON,
    ENV_BIN_OVERRIDE,
    crystallize_motifs_s0,
    extract_graduation_candidates,
    mine_wal_motifs,
)
from fractalpus.smartscripts.blood_runner_bridge import (
    ENV_RUNNER_BIN,
    SCHEMA_VERSION,
    benchmark_native_vs_python,
    build_sample_dag,
    run_smartscript_dag,
    validate_smartscript_dag,
)


def _write_wal_records(wal_path: Path, actions: list[str], *, append: bool = False) -> None:
    mode = "a" if append else "w"
    with wal_path.open(mode, encoding="utf-8", newline="\n") as fh:
        for idx, action in enumerate(actions):
            fh.write(json.dumps({"seq": idx, "tool": action}) + "\n")


# ---------------------------------------------------------------------------
# 1. Motif extraction (fractalpus.smartscripts.blood_motif_bridge)
# ---------------------------------------------------------------------------


def test_mine_wal_motifs_incremental_checkpointing_and_append(tmp_path: Path) -> None:
    wal = tmp_path / "trajectory.wal.jsonl"
    ckpt = tmp_path / "trajectory.wal.checkpoint.json"
    initial_actions = ["git_status", "pytest_run", "git_status", "pytest_run"]
    _write_wal_records(wal, initial_actions)

    first = mine_wal_motifs(
        wal,
        checkpoint_path=ckpt,
        min_ngram=2,
        max_ngram=3,
        min_support=2,
        force_python=True,
        persist_checkpoint=True,
    )
    assert first["ok"] is True
    assert first["backend"] == BACKEND_PYTHON
    assert first["start_offset"] == 0
    assert first["bytes_scanned"] == wal.stat().st_size
    assert first["next_offset"] == wal.stat().st_size
    assert ckpt.is_file()
    first_keys = {m["key"] for m in first["motifs"]}
    assert "git_status -> pytest_run" in first_keys

    # Re-scanning with no new bytes should scan 0 bytes and keep offset stable.
    idle = mine_wal_motifs(
        wal,
        checkpoint_path=ckpt,
        min_ngram=2,
        max_ngram=3,
        min_support=2,
        force_python=True,
        persist_checkpoint=True,
    )
    assert idle["ok"] is True
    assert idle["start_offset"] == first["next_offset"]
    assert idle["bytes_scanned"] == 0
    assert idle["next_offset"] == first["next_offset"]

    # Append new actions and verify only newly appended bytes are scanned.
    prev_size = wal.stat().st_size
    appended_actions = ["ruff_check", "git_diff", "ruff_check", "git_diff"]
    _write_wal_records(wal, appended_actions, append=True)
    new_size = wal.stat().st_size
    delta_bytes = new_size - prev_size
    assert delta_bytes > 0

    second = mine_wal_motifs(
        wal,
        checkpoint_path=ckpt,
        min_ngram=2,
        max_ngram=3,
        min_support=2,
        force_python=True,
        persist_checkpoint=True,
    )
    assert second["ok"] is True
    assert second["start_offset"] == prev_size
    assert second["bytes_scanned"] == delta_bytes
    assert second["next_offset"] == new_size
    second_keys = {m["key"] for m in second["motifs"]}
    assert "ruff_check -> git_diff" in second_keys
    assert "git_status -> pytest_run" not in second_keys


def test_mine_wal_motifs_missing_binary_fallback_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wal = tmp_path / "parity.wal.jsonl"
    actions = ["scan", "lint", "test", "scan", "lint", "test"]
    _write_wal_records(wal, actions)

    missing_bin = tmp_path / "nonexistent_wal_motif_miner_bin"
    monkeypatch.setenv(ENV_BIN_OVERRIDE, str(missing_bin))

    fallback_res = mine_wal_motifs(
        wal,
        offset=0,
        min_ngram=2,
        max_ngram=3,
        min_support=2,
        force_python=False,
        persist_checkpoint=False,
    )
    forced_py_res = mine_wal_motifs(
        wal,
        offset=0,
        min_ngram=2,
        max_ngram=3,
        min_support=2,
        force_python=True,
        persist_checkpoint=False,
    )

    assert fallback_res["ok"] is True
    assert fallback_res["backend"] == BACKEND_PYTHON
    assert fallback_res["fallback_reason"] is not None
    assert "env_override_missing" in fallback_res["fallback_reason"]
    assert fallback_res["motif_count"] == forced_py_res["motif_count"]
    assert [m["key"] for m in fallback_res["motifs"]] == [
        m["key"] for m in forced_py_res["motifs"]
    ]
    assert [m["count"] for m in fallback_res["motifs"]] == [
        m["count"] for m in forced_py_res["motifs"]
    ]


def test_crystallize_motifs_s0_and_extract_graduation_candidates_manifest_stub(
    tmp_path: Path,
) -> None:
    tokens = ["read_diff", "run_tests", "summarize", "read_diff", "run_tests", "summarize"]
    s0_res = crystallize_motifs_s0(
        tokens,
        min_ngram=2,
        max_ngram=3,
        min_support=2,
        force_python=True,
    )
    assert s0_res["ok"] is True
    assert s0_res["graduation_candidates"]

    wal = tmp_path / "grad.wal.jsonl"
    _write_wal_records(wal, tokens)
    grad_res = extract_graduation_candidates(
        wal,
        min_ngram=2,
        max_ngram=3,
        min_support=2,
        force_python=True,
        persist_checkpoint=False,
    )
    assert grad_res["ok"] is True
    assert grad_res["graduation_candidates"]

    for bundle in (s0_res["graduation_candidates"], grad_res["graduation_candidates"]):
        for candidate in bundle:
            stub = candidate["manifest_stub"]
            assert stub["schema_version"] == SCHEMA_VERSION
            assert stub["workflow_id"]
            steps = stub["steps"]
            assert steps
            for idx, step in enumerate(steps):
                assert step["id"] == f"step_{idx}"
                assert step["kind"] == "noop"
                assert step["payload"]
                if idx == 0:
                    assert step["depends_on"] == []
                else:
                    assert step["depends_on"] == [f"step_{idx - 1}"]


# ---------------------------------------------------------------------------
# 2. Auto-composition into smartscript.v2 (fractalpus.smartscripts.auto_composer)
# ---------------------------------------------------------------------------


def test_compose_motifs_to_smartscript_v2_and_seal_verification(tmp_path: Path) -> None:
    wal = tmp_path / "compose.wal.jsonl"
    _write_wal_records(
        wal,
        ["fetch_state", "verify_state", "emit_report", "fetch_state", "verify_state", "emit_report"],
    )
    mined = mine_wal_motifs(
        wal,
        min_ngram=2,
        max_ngram=3,
        min_support=2,
        force_python=True,
        persist_checkpoint=False,
    )
    assert mined["graduation_candidates"]

    manifest = compose_motifs_to_smartscript_v2(
        mined["graduation_candidates"],
        workflow_id="motif_pipeline_v2",
        description="Auto-composed from mined WAL motifs",
    )
    assert manifest["schema_version"] == SCHEMA_VERSION
    assert manifest["workflow_id"] == "motif_pipeline_v2"
    assert manifest["steps"]
    assert isinstance(manifest.get("content_sha256"), str)
    assert len(manifest["content_sha256"]) == 64
    assert verify_smartscript_manifest_seal(manifest) is True

    # Tampering with any field invalidates the SHA-256 seal.
    tampered = dict(manifest)
    tampered["description"] = "tampered description"
    assert verify_smartscript_manifest_seal(tampered) is False

    # Re-sealing restores a valid seal.
    resealed = seal_smartscript_manifest(tampered)
    assert verify_smartscript_manifest_seal(resealed) is True
    assert resealed["content_sha256"] != manifest["content_sha256"]


def test_crystallize_and_load_composition_round_trip_and_tamper_detection(
    tmp_path: Path,
) -> None:
    motifs = [
        {"ngram": ["inspect_repo", "run_pytest", "report_status"], "count": 3},
    ]
    manifest = compose_motifs_to_smartscript_v2(
        motifs,
        workflow_id="sealed_roundtrip_v2",
    )
    store_dir = tmp_path / "smartscripts_store"
    saved_path = crystallize_composition(
        manifest,
        "sealed_roundtrip_v2",
        store_dir=store_dir,
        overwrite=False,
    )
    assert saved_path.is_file()

    loaded = load_crystallized_composition("sealed_roundtrip_v2", store_dir=store_dir)
    assert loaded["schema_version"] == SCHEMA_VERSION
    assert loaded["workflow_id"] == "sealed_roundtrip_v2"
    assert verify_smartscript_manifest_seal(loaded) is True

    # Tamper with the saved JSON file on disk without updating content_sha256.
    on_disk: dict[str, Any] = json.loads(saved_path.read_text(encoding="utf-8"))
    on_disk["description"] = "unauthorized on-disk mutation"
    saved_path.write_text(json.dumps(on_disk, indent=2), encoding="utf-8")

    with pytest.raises(ValueError, match="SHA-256 seal mismatch"):
        load_crystallized_composition("sealed_roundtrip_v2", store_dir=store_dir)


# ---------------------------------------------------------------------------
# 3. Blood runner bridge execution & fallback parity
# ---------------------------------------------------------------------------


def test_blood_runner_bridge_sample_and_composed_dag_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing_runner = tmp_path / "nonexistent_smartscript_runner_bin"
    monkeypatch.setenv(ENV_RUNNER_BIN, str(missing_runner))

    sample_dag = build_sample_dag(step_count=4)
    composed_dag = compose_motifs_to_smartscript_v2(
        [{"ngram": ["step_alpha", "step_beta", "step_gamma"], "count": 2}],
        workflow_id="composed_exec_v2",
    )

    for dag in (sample_dag, composed_dag):
        val_py = validate_smartscript_dag(dag, force_python=True)
        val_fb = validate_smartscript_dag(dag, force_python=False)
        assert val_py["ok"] is True
        assert val_fb["ok"] is True
        assert val_py["execution_order"] == val_fb["execution_order"]
        assert val_py["waves"] == val_fb["waves"]

        for dry_run in (True, False):
            run_py = run_smartscript_dag(dag, dry_run=dry_run, force_python=True)
            run_fb = run_smartscript_dag(dag, dry_run=dry_run, force_python=False)
            assert run_py["ok"] is True
            assert run_fb["ok"] is True
            assert run_py["execution_order"] == run_fb["execution_order"]
            assert [s["id"] for s in run_py["steps"]] == [s["id"] for s in run_fb["steps"]]
            assert all(s["ok"] is True for s in run_py["steps"])


def test_blood_runner_bridge_benchmark_native_vs_python(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing_runner = tmp_path / "nonexistent_smartscript_runner_bin"
    monkeypatch.setenv(ENV_RUNNER_BIN, str(missing_runner))

    bench = benchmark_native_vs_python(iterations=5, step_count=3, force_python=False)
    assert bench["ok"] is True
    assert bench["parity_ok"] is True
    assert bench["python"]["ok"] is True
    assert bench["iterations"] == 5


def test_blood_runner_bridge_canon_law_1_rejection() -> None:
    forbidden_dag = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "canon_law_1_violation_dag",
        "steps": [
            {
                "id": "step_0",
                "kind": "command",
                "depends_on": [],
                "command": "blender --background scene.blend --render-frame 1",
                "payload": "",
            }
        ],
    }
    res = run_smartscript_dag(forbidden_dag, dry_run=True, force_python=True)
    assert res["ok"] is False
    assert res["error_code"] == "CANON_LAW_1_VIOLATION"


def test_blood_runner_bridge_cycle_detection() -> None:
    cyclic_dag = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "cyclic_dag",
        "steps": [
            {"id": "a", "kind": "noop", "depends_on": ["b"], "payload": "a"},
            {"id": "b", "kind": "noop", "depends_on": ["a"], "payload": "b"},
        ],
    }
    res = validate_smartscript_dag(cyclic_dag, force_python=True)
    assert res["ok"] is False
    assert res["error_code"] == "CYCLE_DETECTED"


# ---------------------------------------------------------------------------
# 4. Live fractalpus.smartscripts entrypoint dispatch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("verb", ["status", "list"])
def test_smartscripts_cli_entrypoint_dispatch(
    verb: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store_dir = tmp_path / "cli_store"
    exit_code = smartscripts_main([verb, "--store-dir", str(store_dir), "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    envelope = json.loads(captured.out)
    assert envelope["schema"] == "fractalpus.ss.v1"
    assert envelope["ok"] is True
    assert envelope["verb"] == verb
