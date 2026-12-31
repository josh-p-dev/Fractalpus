"""Behavioral hardening tests for RSI autonomous loop state and ephemeral promoter."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from fractalpus.rsi.autonomous_loop_state import (
    SCHEMA_VERSION,
    RSILoopPhase,
    RSILoopStateV1,
    StateGenerationConflictError,
    _atomic_write_json,
    load_loop_state,
    save_loop_state_cas,
)
from fractalpus.rsi.ephemeral_promoter import (
    EphemeralHelperReceipt,
    _atomic_write_bytes,
    apply_helper_promotion_with_rollback,
    create_promotion_snapshot,
    rollback_promotion_snapshot,
)


def _make_receipt(helper_content: str, *, helper_path: str = "scripts/helper_ok.py") -> EphemeralHelperReceipt:
    digest = hashlib.sha256(helper_content.encode("utf-8")).hexdigest()
    return EphemeralHelperReceipt(
        helper_path=helper_path,
        content_sha256=digest,
        task_id="task-1",
        repo_id="repo-a",
        exit_code=0,
        stdout_digest="abc123",
        ts_utc="2026-01-01T00:00:00Z",
        command_summary="python helper_ok.py",
    )


def test_atomic_write_json_cleans_temp_file_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "loop_state.json"

    def _boom(_src: Path | str, _dst: Path | str) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", _boom)

    with pytest.raises(OSError, match="simulated replace failure"):
        _atomic_write_json(target, {"ok": True})

    assert not target.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_atomic_write_json_rejects_non_mapping(tmp_path: Path) -> None:
    target = tmp_path / "loop_state.json"
    with pytest.raises(TypeError, match="JSON object"):
        _atomic_write_json(target, ["not", "a", "dict"])  # type: ignore[arg-type]
    assert not target.exists()


def test_save_loop_state_cas_rejects_bool_generation_on_disk(tmp_path: Path) -> None:
    target = tmp_path / "loop_state.json"
    target.write_text(
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "generation": False,
                "phase": RSILoopPhase.OBSERVE,
            }
        ),
        encoding="utf-8",
    )
    state = RSILoopStateV1(generation=0, phase=RSILoopPhase.OBSERVE)
    with pytest.raises(StateGenerationConflictError, match="invalid generation"):
        save_loop_state_cas(state, target, expected_generation=0)


def test_save_loop_state_cas_rejects_non_dict_on_disk(tmp_path: Path) -> None:
    target = tmp_path / "loop_state.json"
    target.write_text("[1, 2, 3]", encoding="utf-8")
    state = RSILoopStateV1(generation=0, phase=RSILoopPhase.OBSERVE)
    with pytest.raises(StateGenerationConflictError, match="not a JSON object"):
        save_loop_state_cas(state, target, expected_generation=0)


def test_save_loop_state_cas_rejects_invalid_phase_and_schema(tmp_path: Path) -> None:
    target = tmp_path / "loop_state.json"
    bad_phase = RSILoopStateV1(phase="NOT_A_PHASE")
    with pytest.raises(ValueError, match="Invalid loop phase"):
        save_loop_state_cas(bad_phase, target)

    bad_schema = RSILoopStateV1(schema_version="unknown.v99")
    with pytest.raises(ValueError, match="Unsupported schema_version"):
        save_loop_state_cas(bad_schema, target)

    with pytest.raises(ValueError, match="Invalid expected_generation"):
        save_loop_state_cas(RSILoopStateV1(), target, expected_generation=False)


def test_load_loop_state_quarantines_corrupt_json(tmp_path: Path) -> None:
    target = tmp_path / "loop_state.json"
    qdir = tmp_path / "quarantine"
    target.write_text("{corrupt", encoding="utf-8")

    state, receipt = load_loop_state(target, quarantine_dir=qdir)
    assert state.generation == 0
    assert state.phase == RSILoopPhase.OBSERVE
    assert receipt is not None
    assert receipt["status"] == "quarantined"
    assert not target.exists()
    assert Path(receipt["quarantine_path"]).exists()


def test_atomic_write_bytes_cleans_temp_file_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "scripts" / "helper.py"

    def _boom(_src: Path | str, _dst: Path | str) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", _boom)

    with pytest.raises(OSError, match="replace failed"):
        _atomic_write_bytes(target, b"print('hi')\n")

    assert not target.exists()
    assert list((tmp_path / "scripts").glob("*.tmp")) == []


def test_rollback_promotion_snapshot_rejects_digest_mismatch(tmp_path: Path) -> None:
    dest = tmp_path / "scripts" / "existing.py"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("x = 1\n", encoding="utf-8")

    snap = create_promotion_snapshot(tmp_path, "scripts/existing.py")
    snap["content_utf8"] = "x = 2\n"

    with pytest.raises(ValueError, match="snapshot_digest_mismatch"):
        rollback_promotion_snapshot(tmp_path, snap)


def test_apply_helper_promotion_rolls_back_on_post_write_failure(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    dest = tmp_path / "scripts" / "helper_ok.py"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("ORIGINAL = True\n", encoding="utf-8")

    new_content = "ORIGINAL = False\n"
    receipt = _make_receipt(new_content)

    def _fail(_path: Path) -> None:
        raise RuntimeError("verification failed")

    with pytest.raises(RuntimeError, match="verification failed"):
        apply_helper_promotion_with_rollback(
            tmp_path,
            ops_dir,
            target_relpath="scripts/helper_ok.py",
            helper_content=new_content,
            receipt=receipt,
            post_write_hook=_fail,
        )

    assert dest.read_text(encoding="utf-8") == "ORIGINAL = True\n"


def test_apply_helper_promotion_rejects_sha_mismatch(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    receipt = _make_receipt("VALUE = 1\n")

    with pytest.raises(ValueError, match="receipt_content_sha256_mismatch"):
        apply_helper_promotion_with_rollback(
            tmp_path,
            ops_dir,
            target_relpath="scripts/helper_ok.py",
            helper_content="VALUE = 2\n",
            receipt=receipt,
        )
