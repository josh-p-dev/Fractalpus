"""Behavioral contract tests for SmartScript v2 recorder and cerebellum compiler."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.smartscripts.cerebellum_compiler import (
    CEREBELLUM_DAG_SCHEMA_VERSION,
    CerebellumError,
    canonical_compilation_digest,
    compute_replay_metadata,
    validate_compiled_dag_payload,
    validate_compiler_thresholds,
)
from fractalpus.smartscripts.recorder import (
    PROVENANCE_SYNTHETIC,
    RecordedStep,
    RecordedTrajectory,
    TrajectoryRecorder,
    assert_hardware_input_write,
    detect_hollowing_shortcut,
    load_wal,
    validate_recorded_step_graph,
)


class TestHardwareEventPreservation:
    """Genuine OS hardware input events survive recording and WAL round-trip."""

    def test_desktop_and_browser_hardware_events_preserved(
        self, tmp_path: Path
    ) -> None:
        wal = tmp_path / "trajectories.wal.jsonl"
        with TrajectoryRecorder(
            "hw-workflow",
            wal_path=wal,
            provenance=PROVENANCE_SYNTHETIC,
        ) as rec:
            rec.record_desktop_action(
                "click",
                window_title_pattern="Editor",
                process_name="editor.exe",
                params={"button": "left", "x": 320, "y": 240},
            )
            rec.record_browser_action(
                "click",
                url_pattern="https://example.test/*",
                css_selector="button[data-submit]",
                params={"input_mode": "hardware_mouse"},
            )
            rec.record_assertion("ui_updated", True)
            traj = rec.finish()

        loaded = load_wal(wal)
        assert len(loaded) == 1
        rt = loaded[0]
        assert rt.trajectory_id == traj.trajectory_id
        assert len(rt.steps) == 3
        assert rt.steps[0].modality == "desktop"
        assert rt.steps[0].params["x"] == 320
        assert (
            rt.steps[0].params["cerebellum"]["desktop_anchor"]["process_name"]
            == "editor.exe"
        )
        assert rt.steps[1].modality == "browser"
        assert rt.steps[1].params["input_mode"] == "hardware_mouse"
        assert (
            rt.steps[1].params["cerebellum"]["browser_anchor"]["css_selector"]
            == "button[data-submit]"
        )

    def test_gh_action_preserves_hardware_params(self, tmp_path: Path) -> None:
        wal = tmp_path / "gh.wal.jsonl"
        rec = TrajectoryRecorder("gh-hw", wal_path=wal, provenance=PROVENANCE_SYNTHETIC)
        step = rec.record_gh_action(
            "mouse_drag",
            {"start": [10, 20], "end": [100, 200], "device": "os_hid"},
            outputs={"dragged": True},
        )
        assert step.step_kind == "gh_action"
        assert step.params["device"] == "os_hid"
        assert step.succeeded is True


class TestHollowingRejection:
    """Canon Law 1 hollowing bypass shortcuts fail closed everywhere."""

    @pytest.mark.parametrize(
        ("action", "params", "expected_label"),
        [
            (
                "exec",
                {"cmd": "blender --background --python render.py"},
                "blender_headless_python",
            ),
            ("exec", {"cmd": "blender -b -P scene.py"}, "blender_headless_python"),
            ("exec", {"cmd": "reaper -renderproject mix.rpp"}, "reaper_renderproject"),
            ("exec", {"cmd": "fluidsynth soundfont.sf2 song.mid"}, "fluidsynth_cli"),
            (
                "cdp_eval",
                {"method": "Runtime.evaluate", "expr": "1+1"},
                "cdp_runtime_evaluate",
            ),
            ("send_msg", {"win_msg": "WM_SETTEXT"}, "wm_settext_bypass"),
        ],
    )
    def test_detect_and_reject_hollowing_shortcuts(
        self, action: str, params: dict[str, str], expected_label: str
    ) -> None:
        assert detect_hollowing_shortcut(action, params) == expected_label
        with pytest.raises(ValueError, match="Canon Law 1"):
            assert_hardware_input_write(action, params)

    def test_recorder_rejects_hollowing_in_desktop_browser_and_gh_actions(
        self, tmp_path: Path
    ) -> None:
        wal = tmp_path / "reject.wal.jsonl"
        rec = TrajectoryRecorder(
            "reject-wf", wal_path=wal, provenance=PROVENANCE_SYNTHETIC
        )
        with pytest.raises(ValueError, match="Canon Law 1"):
            rec.record_gh_action("inject", {"method": "Runtime.evaluate"})
        with pytest.raises(ValueError, match="Canon Law 1"):
            rec.record_desktop_action("type", params={"win_msg": "WM_SETTEXT"})
        with pytest.raises(ValueError, match="Canon Law 1"):
            rec.record_browser_action(
                "run", params={"cmd": "fluidsynth font.sf2 song.mid"}
            )

    def test_compiler_rejects_hollowing_in_dag_nodes(self) -> None:
        payload = {
            "dag_id": "dag-hollow",
            "nodes": [
                {
                    "node_id": "n1",
                    "action": "render",
                    "params": {"cmd": "blender --background --python build.py"},
                }
            ],
        }
        with pytest.raises(CerebellumError, match="Canon Law 1"):
            validate_compiled_dag_payload(payload)


class TestFailClosedGraphValidation:
    """Malformed, empty, duplicate, or non-finite graphs fail closed."""

    def test_validate_recorded_step_graph_rejects_empty_and_invalid(self) -> None:
        with pytest.raises(ValueError, match="empty"):
            validate_recorded_step_graph([])
        with pytest.raises(ValueError, match="sequence"):
            validate_recorded_step_graph("not-a-sequence")  # type: ignore[arg-type]

        s0 = RecordedStep(
            step_index=0, step_kind="gh_action", modality="desktop", action="click"
        )
        s0_dup = RecordedStep(
            step_index=0, step_kind="gh_action", modality="desktop", action="type"
        )
        with pytest.raises(ValueError, match="duplicate step_index"):
            validate_recorded_step_graph([s0, s0_dup])

        s2 = RecordedStep(
            step_index=2, step_kind="gh_action", modality="desktop", action="click"
        )
        s1 = RecordedStep(
            step_index=1, step_kind="gh_action", modality="desktop", action="type"
        )
        with pytest.raises(ValueError, match="out of order"):
            validate_recorded_step_graph([s2, s1])

        s_bad_kind = RecordedStep(
            step_index=0, step_kind="bogus", modality="desktop", action="click"
        )
        with pytest.raises(ValueError, match="invalid step_kind"):
            validate_recorded_step_graph([s_bad_kind])

        s_empty_action = RecordedStep(
            step_index=0, step_kind="gh_action", modality="desktop", action="  "
        )
        with pytest.raises(ValueError, match="non-empty action"):
            validate_recorded_step_graph([s_empty_action])

        assert validate_recorded_step_graph([s1, s2]) == [s1, s2]

    def test_validate_compiled_dag_payload_fail_closed(self) -> None:
        for bad in ({}, {"nodes": [{"node_id": "a"}]}, {"dag_id": "d1", "nodes": []}):
            with pytest.raises(CerebellumError):
                validate_compiled_dag_payload(bad)

        with pytest.raises(CerebellumError, match="duplicate node_id"):
            validate_compiled_dag_payload(
                {"dag_id": "d1", "nodes": [{"node_id": "n1"}, {"node_id": "n1"}]}
            )

        with pytest.raises(CerebellumError, match="edges"):
            validate_compiled_dag_payload(
                {"dag_id": "d1", "nodes": [{"node_id": "n1"}], "edges": {"a": "b"}}
            )

        with pytest.raises(CerebellumError):
            validate_compiled_dag_payload(
                {"dag_id": "d1", "nodes": [{"node_id": "n1", "score": math.nan}]}
            )

    def test_validate_compiler_thresholds_rejects_bad_values(self) -> None:
        checked = validate_compiler_thresholds(
            min_support=2,
            min_motif_len=3,
            min_motif_occurrences=2,
            timeout_sec=10.0,
            threshold=0.75,
        )
        assert checked["min_support"] == 2
        with pytest.raises(CerebellumError):
            validate_compiler_thresholds(min_support=0)
        with pytest.raises(CerebellumError):
            validate_compiler_thresholds(timeout_sec=-1.0)
        with pytest.raises(CerebellumError):
            validate_compiler_thresholds(threshold=1.5)


class TestDeterministicReplayMetadata:
    """Fingerprints, digests, and replay metadata are stable and order-sensitive."""

    def test_recorded_trajectory_replay_fingerprint_is_deterministic(
        self, tmp_path: Path
    ) -> None:
        wal = tmp_path / "fp.wal.jsonl"
        with TrajectoryRecorder(
            "fp-wf",
            wal_path=wal,
            trajectory_id="traj-fixed-001",
            provenance=PROVENANCE_SYNTHETIC,
        ) as rec:
            rec.record_desktop_action("click", process_name="app.exe")
            rec.record_assertion("done", True)
            traj = rec.finish()

        fp1 = traj.replay_fingerprint()
        fp2 = RecordedTrajectory.from_dict(traj.to_dict()).replay_fingerprint()
        assert fp1 == fp2
        assert len(fp1) == 64

    def test_canonical_digest_invariant_to_key_order(self) -> None:
        a = {"dag_id": "d1", "nodes": [{"node_id": "n1", "action": "click"}]}
        b = {"nodes": [{"action": "click", "node_id": "n1"}], "dag_id": "d1"}
        assert canonical_compilation_digest(a) == canonical_compilation_digest(b)

    def test_compute_replay_metadata_preserves_order_and_schema(self) -> None:
        payload = {
            "dag_id": "dag-replay-1",
            "nodes": [
                {"node_id": "step-a", "action": "click"},
                {"node_id": "step-b", "action": "type"},
            ],
        }
        meta = compute_replay_metadata(payload)
        assert meta["dag_id"] == "dag-replay-1"
        assert meta["schema_version"] == CEREBELLUM_DAG_SCHEMA_VERSION
        assert meta["node_count"] == 2
        assert meta["node_order"] == ["step-a", "step-b"]
        assert meta["digest"] == canonical_compilation_digest(payload)

        reordered = {
            "dag_id": "dag-replay-1",
            "nodes": [
                {"node_id": "step-b", "action": "type"},
                {"node_id": "step-a", "action": "click"},
            ],
        }
        meta_reordered = compute_replay_metadata(reordered)
        assert meta_reordered["node_order"] == ["step-b", "step-a"]
        assert meta_reordered["digest"] != meta["digest"]
