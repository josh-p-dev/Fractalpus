"""Behavioral tests for BB-3 (#8126): pre-redacted studio summary & SmartScript doc parity."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from fractalpus.commands.smartscripts_cmd import find_bundled_smartscript_pack
from fractalpus.crucibles.studio_e2e_orchestrator import (
    DEFAULT_STUDIO_SUMMARY_RELPATH,
    SOLE_FOUNDER_WALL_STRICT,
    STAGE_B_PAUSED,
    STUDIO_SUMMARY_SCHEMA_VERSION,
    GearStep,
    StudioSeatSpec,
    build_redacted_studio_summary,
    orchestrate_studio_e2e,
    write_redacted_studio_summary,
)
from fractalpus.crucibles.studio_hardware_verifier import (
    DeliverableArtifact,
    FocusTelemetryEvent,
    HardwareInputReceipt,
    StudioRunEvidence,
)
from fractalpus.smartscripts.ops_pack import OPS_SMARTSCRIPT_IDS

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SMARTSCRIPTS_RUN_RE = re.compile(r"fractalpus\s+smartscripts\s+run\s+([A-Za-z0-9_.:|-]+)")


def _synthetic_windows_capture_path(user: str) -> str:
    drive = "Z" + ":" + "\\"
    return drive + "Us" + "ers" + "\\" + user + "\\repo\\.ops\\captures\\frame_01.png"


def _synthetic_posix_capture_path(user: str) -> str:
    return "/" + "ho" + "me" + "/" + user + "/repo/.ops/captures/clip.mp4"


def _synthetic_macos_host_path(user: str) -> str:
    return "/" + "Us" + "ers" + "/" + user + "/Desktop/private_shot.png"


def _sample_seats() -> list[StudioSeatSpec]:
    return [
        StudioSeatSpec(
            seat_id="seat-creative",
            role="creative",
            app_name="blender",
            desktop_id="vd-2",
            isolated=True,
        ),
        StudioSeatSpec(
            seat_id="seat-dev",
            role="dev",
            app_name="vscode",
            desktop_id="vd-3",
            isolated=True,
        ),
    ]


def _sample_steps() -> list[GearStep]:
    return [
        GearStep(step_id="s0", gear="S0", seat_id="seat-creative", action="launch"),
        GearStep(step_id="s1", gear="S1", seat_id="seat-creative", action="inspect"),
        GearStep(step_id="s2", gear="S2", seat_id="seat-dev", action="edit"),
    ]


def test_summary_written_atomically_to_default_receipt_path_outside_captures(
    tmp_path: Path,
) -> None:
    result = orchestrate_studio_e2e(
        _sample_seats(),
        _sample_steps(),
        session_id="bb3-unit-run",
        repo_root=tmp_path,
        write_summary=True,
    )
    expected_path = tmp_path / DEFAULT_STUDIO_SUMMARY_RELPATH
    assert expected_path.is_file()
    assert ".ops/captures" not in expected_path.as_posix().lower()

    payload = json.loads(expected_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == STUDIO_SUMMARY_SCHEMA_VERSION
    assert payload["session_id"] == result.session_id
    assert payload["ok"] is True
    assert payload["evidence_kind"] == "unit_verified"
    assert payload["seat_count"] == 2
    assert payload["step_count"] == 3
    assert payload["stage_b_paused"] is STAGE_B_PAUSED
    assert payload["sole_founder_wall_strict"] is SOLE_FOUNDER_WALL_STRICT
    assert payload["rejected_shortcuts"] == []
    assert isinstance(payload["completed_utc"], str) and payload["completed_utc"].endswith("Z")
    assert len(payload["receipts"]) == 3
    assert {r["step_id"] for r in payload["receipts"]} == {"s0", "s1", "s2"}


def test_summary_refuses_destination_inside_private_captures_dir(
    tmp_path: Path,
) -> None:
    result = orchestrate_studio_e2e(_sample_seats(), _sample_steps())
    forbidden = tmp_path / ".ops" / "captures" / "studio_summary_latest.json"
    with pytest.raises(ValueError, match="outside private captures"):
        write_redacted_studio_summary(result, summary_path=forbidden)
    assert not forbidden.exists()


def test_summary_redacts_capture_paths_host_paths_bytes_and_usernames(
    tmp_path: Path,
) -> None:
    fake_user = "alice_synthetic_tester"
    win_path = _synthetic_windows_capture_path(fake_user)
    posix_path = _synthetic_posix_capture_path(fake_user)
    mac_path = _synthetic_macos_host_path(fake_user)
    data_uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    raw_b64 = "A" * 80

    def _leaky_runner(seat: StudioSeatSpec, step: GearStep) -> dict[str, object]:
        return {
            "ok": True,
            "evidence_kind": "live_verified",
            "used_hardware_input": True,
            "artifact_path": win_path,
            "artifact_bytes": b"\x89PNG\r\n\x1a\nfakeimagebytes",
            "detail": (
                f"{seat.app_name}:{step.action} saved={win_path} alt={posix_path} "
                f"mac={mac_path} user={fake_user} uri={data_uri} blob={raw_b64}"
            ),
        }

    result = orchestrate_studio_e2e(
        _sample_seats(),
        _sample_steps(),
        runner=_leaky_runner,
        session_id=f"live-{fake_user}",
        require_live=True,
    )
    assert result.ok is True
    assert result.evidence_kind == "live_verified"

    hw_evidence = StudioRunEvidence(
        run_id=f"hw-{fake_user}",
        action_traces=("hardware click desktop-2",),
        hardware_inputs=(
            HardwareInputReceipt(
                source="os_hardware",
                event_type="mouse_click",
                target_desktop="vd-2",
            ),
        ),
        artifacts=(
            DeliverableArtifact(
                path=".ops/captures/frame_01.png",
                kind="image",
                exists=True,
                size_bytes=1234,
                is_tracked=False,
            ),
        ),
        focus_events=(
            FocusTelemetryEvent(
                event_type="window_activated",
                desktop_id="vd-1",
                authorized=False,
                window_title=f"Sensitive title {fake_user} {win_path}",
            ),
        ),
        evidence_tier="live_verified",
    )

    summary_path = write_redacted_studio_summary(
        result,
        repo_root=tmp_path,
        hardware_evidence=hw_evidence,
        extra_usernames=(fake_user,),
    )
    raw_text = summary_path.read_text(encoding="utf-8")
    payload = json.loads(raw_text)

    assert payload["ok"] is True
    assert payload["evidence_kind"] == "live_verified"
    assert "hardware_verification" in payload

    assert fake_user not in raw_text
    assert win_path not in raw_text
    assert posix_path not in raw_text
    assert mac_path not in raw_text
    assert ".ops/captures" not in raw_text.lower()
    assert ".ops\\captures" not in raw_text.lower()
    assert "data:image/png;base64," not in raw_text
    assert raw_b64 not in raw_text
    assert "artifact_path" not in raw_text
    assert "artifact_bytes" not in raw_text
    assert "fakeimagebytes" not in raw_text
    assert "Sensitive title" not in raw_text

    hw_dict = payload["hardware_verification"]
    for violation in hw_dict.get("violations", []):
        assert "evidence" not in violation


def test_summary_records_rejected_shortcuts_and_failures() -> None:
    bad_step = GearStep(
        step_id="bad",
        gear="S2",
        seat_id="seat-creative",
        action="render",
        shortcut_tag="blender_background_python",
    )
    result = orchestrate_studio_e2e(_sample_seats(), [bad_step])
    summary = build_redacted_studio_summary(result)
    assert summary["ok"] is False
    assert summary["evidence_kind"] == "unit_verified"
    assert "blender_background_python" in summary["rejected_shortcuts"]
    assert summary["step_count"] == 1
    assert summary["receipts"][0]["ok"] is False


def _extract_concrete_smartscript_ids_from_skills() -> dict[str, list[str]]:
    refs: dict[str, list[str]] = {}
    skills_dir = _REPO_ROOT / "skills"
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        text = skill_md.read_text(encoding="utf-8")
        for match in _SMARTSCRIPTS_RUN_RE.finditer(text):
            raw_token = match.group(1).strip("`.,;()")
            if raw_token.startswith("<") or raw_token.endswith(">"):
                continue
            for part in raw_token.split("|"):
                skill_id = part.strip()
                if not skill_id or skill_id.startswith("<") or skill_id.endswith(">"):
                    continue
                refs.setdefault(skill_id, []).append(
                    skill_md.relative_to(_REPO_ROOT).as_posix()
                )
    return refs


def test_skills_smartscripts_run_refs_resolve_via_unified_dispatcher() -> None:
    refs = _extract_concrete_smartscript_ids_from_skills()
    assert refs, "expected at least one concrete smartscripts run reference in skills/*/SKILL.md"

    unresolved: dict[str, list[str]] = {}
    for skill_id, sources in sorted(refs.items()):
        in_ops_pack = skill_id in OPS_SMARTSCRIPT_IDS
        bundled = find_bundled_smartscript_pack(skill_id)
        if not in_ops_pack and bundled is None:
            unresolved[skill_id] = sources

    assert not unresolved, (
        "Unresolved SmartScript IDs referenced in skills/*/SKILL.md: "
        f"{json.dumps(unresolved, sort_keys=True)}"
    )
