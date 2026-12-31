"""Real behavioral edge-case tests for RSI autonomous loop state and daemon."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.rsi.autonomous_loop_state import (
    SCHEMA_VERSION,
    RSILoopPhase,
    RSILoopStateV1,
    StateGenerationConflictError,
    advance_loop_state,
    is_scar_quarantined,
    load_loop_state,
    record_scar_oscillation,
    save_loop_state_cas,
)
from fractalpus.rsi.daemon import (
    ShadowRSIDaemon,
    _clamp01,
    _load_or_create_archive,
    _save_archive_atomic,
    _split_train_holdout,
)


class _DummyArchive:
    def __init__(self, bins_per_axis: int = 4) -> None:
        self.bins_per_axis = bins_per_axis
        self._cas_generation = 0

    def to_dict(self) -> dict[str, Any]:
        return {"bins_per_axis": self.bins_per_axis}

    @classmethod
    def load_from_disk(cls, path: Path) -> _DummyArchive:
        data = json.loads(path.read_text(encoding="utf-8"))
        inst = cls(bins_per_axis=int(data.get("bins_per_axis", 4)))
        inst._cas_generation = int(data.get("generation", 0))
        return inst


class TestAutonomousLoopStateEdges:
    def test_from_dict_rejects_bool_and_negative_generation(self) -> None:
        base = {"schema_version": SCHEMA_VERSION, "phase": RSILoopPhase.OBSERVE}
        with pytest.raises(ValueError):
            RSILoopStateV1.from_dict({**base, "generation": True})
        with pytest.raises(ValueError):
            RSILoopStateV1.from_dict({**base, "generation": -1})
        with pytest.raises(ValueError):
            RSILoopStateV1.from_dict({**base, "generation": "1"})

    def test_from_dict_rejects_bad_collection_and_string_fields(self) -> None:
        base = {
            "schema_version": SCHEMA_VERSION,
            "phase": RSILoopPhase.OBSERVE,
            "generation": 0,
        }
        with pytest.raises(TypeError):
            RSILoopStateV1.from_dict({**base, "scar_oscillations": {"k": "not-a-dict"}})
        with pytest.raises(TypeError):
            RSILoopStateV1.from_dict({**base, "quarantined_scars": {1: {}}})  # type: ignore[dict-item]
        with pytest.raises(TypeError):
            RSILoopStateV1.from_dict({**base, "history": ["not-a-dict"]})
        with pytest.raises(TypeError):
            RSILoopStateV1.from_dict({**base, "cycle_id": 123})
        with pytest.raises(TypeError):
            RSILoopStateV1.from_dict({**base, "updated_utc": None})

    def test_corrupt_state_quarantined_and_recovered(self, tmp_path: Path) -> None:
        state_path = tmp_path / "loop_state.json"
        state_path.write_text("{corrupt json", encoding="utf-8")
        state, receipt = load_loop_state(state_path, quarantine_dir=tmp_path / "q")
        assert state.generation == 0
        assert state.phase == RSILoopPhase.OBSERVE
        assert receipt is not None
        assert receipt["status"] == "quarantined"
        assert Path(receipt["quarantine_path"]).is_file()
        assert not state_path.exists()

    def test_cas_save_rejects_mismatch_and_bool_expected_gen(self, tmp_path: Path) -> None:
        state_path = tmp_path / "loop_state.json"
        s0 = RSILoopStateV1(phase=RSILoopPhase.OBSERVE)
        s1 = save_loop_state_cas(s0, state_path, expected_generation=0)
        assert s1.generation == 1
        with pytest.raises(StateGenerationConflictError):
            save_loop_state_cas(s0, state_path, expected_generation=0)
        with pytest.raises(ValueError):
            save_loop_state_cas(s1, state_path, expected_generation=True)  # type: ignore[arg-type]

    def test_advance_loop_state_rejects_non_mapping_detail(self, tmp_path: Path) -> None:
        state_path = tmp_path / "loop_state.json"
        with pytest.raises(TypeError):
            advance_loop_state(
                state_path,
                next_phase=RSILoopPhase.DIAGNOSE,
                detail="not-a-mapping",  # type: ignore[arg-type]
            )

    def test_record_scar_oscillation_validates_inputs_and_quarantines(self) -> None:
        state = RSILoopStateV1()
        with pytest.raises(ValueError):
            record_scar_oscillation(state, scar_fingerprint="", touched_glob="a/*.py")
        with pytest.raises(ValueError):
            record_scar_oscillation(state, scar_fingerprint="fp1", touched_glob="  ")
        with pytest.raises(ValueError):
            record_scar_oscillation(
                state, scar_fingerprint="fp1", touched_glob="a/*.py", now_ts=True
            )
        with pytest.raises(ValueError):
            record_scar_oscillation(
                state,
                scar_fingerprint="fp1",
                touched_glob="a/*.py",
                now_ts=float("nan"),
            )

        r1 = record_scar_oscillation(
            state, scar_fingerprint="fp1", touched_glob="a/*.py", now_ts=1000.0
        )
        assert r1["quarantined"] is False
        r2 = record_scar_oscillation(
            state, scar_fingerprint="fp1", touched_glob="a/*.py", now_ts=1100.0
        )
        assert r2["quarantined"] is True
        assert state.phase == RSILoopPhase.QUARANTINE
        assert is_scar_quarantined(
            state, scar_fingerprint="fp1", touched_glob="a/*.py", now_ts=1200.0
        )
        assert not is_scar_quarantined(
            state,
            scar_fingerprint="fp1",
            touched_glob="a/*.py",
            now_ts=float(r2["quarantine_until_ts"]) + 1.0,
        )

    def test_is_scar_quarantined_fails_closed_on_corrupt_until_ts(self) -> None:
        state = RSILoopStateV1(
            quarantined_scars={
                "fp1::a/*.py": {"quarantine_until_ts": True},
                "fp2::a/*.py": {"quarantine_until_ts": float("inf")},
            }
        )
        assert not is_scar_quarantined(
            state, scar_fingerprint="fp1", touched_glob="a/*.py", now_ts=1.0
        )
        assert not is_scar_quarantined(
            state, scar_fingerprint="fp2", touched_glob="a/*.py", now_ts=1.0
        )
        with pytest.raises(ValueError):
            is_scar_quarantined(
                state, scar_fingerprint="fp1", touched_glob="a/*.py", now_ts=math.nan
            )


class TestDaemonEdges:
    def test_clamp01_rejects_bool_and_non_finite(self) -> None:
        assert _clamp01(-0.5) == 0.0
        assert _clamp01(0.4) == 0.4
        assert _clamp01(1.5) == 1.0
        with pytest.raises(ValueError):
            _clamp01(True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            _clamp01(float("nan"))
        with pytest.raises(ValueError):
            _clamp01(float("inf"))

    def test_split_train_holdout_rejects_invalid_fraction(self) -> None:
        for bad in (0.0, 1.0, -0.1, 1.5, float("nan"), True):
            with pytest.raises(ValueError):
                _split_train_holdout([{"id": "1"}, {"id": "2"}], holdout_fraction=bad)  # type: ignore[arg-type]

    def test_load_or_create_archive_quarantines_bool_or_negative_generation(
        self, tmp_path: Path
    ) -> None:
        for bad_gen in (True, -3, "abc", 1.5):
            arch_path = tmp_path / f"arch_{bad_gen!r}.json"
            arch_path.write_text(json.dumps({"generation": bad_gen}), encoding="utf-8")
            arch = _load_or_create_archive(_DummyArchive, arch_path)
            assert arch._cas_generation == 0
            assert hasattr(arch, "_quarantine_receipt")
            assert not arch_path.exists()

    def test_save_archive_atomic_rejects_invalid_expected_and_disk_generation(
        self, tmp_path: Path
    ) -> None:
        arch_path = tmp_path / "archive.json"
        arch = _DummyArchive()
        with pytest.raises(ValueError):
            _save_archive_atomic(arch, arch_path, expected_generation=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            _save_archive_atomic(arch, arch_path, expected_generation=-1)

        gen1 = _save_archive_atomic(arch, arch_path, expected_generation=0)
        assert gen1 == 1

        arch_path.write_text(json.dumps({"generation": True}), encoding="utf-8")
        with pytest.raises(RuntimeError, match="archive_cas_unreadable_on_disk"):
            _save_archive_atomic(arch, arch_path, expected_generation=1)

    def test_run_cycle_rejects_invalid_alpha(self) -> None:
        daemon = ShadowRSIDaemon()
        for bad_alpha in (0.0, 1.0, -0.05, float("nan"), True):
            with pytest.raises(ValueError):
                daemon.run_cycle(None, alpha=bad_alpha, dry_run=True)  # type: ignore[arg-type]
