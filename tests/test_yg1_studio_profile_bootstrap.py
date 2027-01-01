"""Tests for YG-1 (#7574) studio_profile_bootstrap and wizard wiring."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.onboarding.studio_profile_bootstrap import (
    DEFAULT_TIER_B_PAUSES,
    REQUIRED_CAPTURE_GITIGNORE_PATTERNS,
    STAGE_B_ISSUE,
    audit_canon_law_1,
    bootstrap_studio_profile,
    build_studio_profile,
    check_capture_gitignore_hygiene,
    find_bucket_a_violations,
)
from fractalpus.onboarding.zero_to_swarm_wizard import run_zero_to_swarm_wizard


def test_build_studio_profile_defaults_and_governance() -> None:
    profile = build_studio_profile(profile_name="balanced")
    payload = profile.to_dict()

    assert payload["profile_name"] == "balanced"
    assert payload["canon_law_1"]["hardware_write_required"] is True
    assert payload["canon_law_1"]["hollowing_shortcuts_banned"] is True
    assert payload["tier_b_pauses"]["default_enabled"] is True
    for category in DEFAULT_TIER_B_PAUSES:
        assert category in payload["tier_b_pauses"]["categories"]
    assert payload["governance"]["stage_b_paused"] is True
    assert payload["governance"]["stage_b_issue"] == STAGE_B_ISSUE
    assert payload["governance"]["sole_founder_wall_strict"] is True
    assert payload["concurrency_policy"] == "backpressure_adaptive"


def test_audit_canon_law_1_flags_hollowing_shortcuts() -> None:
    clean = audit_canon_law_1(["move mouse to button", "click OK"])
    assert clean.ok is True
    assert clean.violations == ()

    bad = audit_canon_law_1(
        [
            "blender --background --python render.py",
            "reaper -renderproject song.rpp",
            "cdp Runtime.evaluate click()",
            "SendMessage WM_SETTEXT",
        ]
    )
    assert bad.ok is False
    assert any("blender --background --python" in v for v in bad.violations)
    assert any("reaper -renderproject" in v for v in bad.violations)
    assert any("runtime.evaluate" in v for v in bad.violations)
    assert any("wm_settext" in v for v in bad.violations)

    no_hw = audit_canon_law_1([], write_modes=())
    assert no_hw.ok is False
    assert "missing_hardware_write_modes" in no_hw.violations


def test_find_bucket_a_violations_detects_host_paths() -> None:
    clean_profile = build_studio_profile().to_dict()
    assert find_bucket_a_violations(clean_profile) == ()

    win_sample = "C:" + "\\Users\\" + "demo_user" + "\\project"
    mac_sample = "/" + "Users/" + "demo_user" + "/project"
    linux_sample = "/" + "home/" + "demo_user" + "/project"

    assert find_bucket_a_violations({"p": win_sample}) == ("host_path_detected:$.p",)
    assert find_bucket_a_violations({"p": mac_sample}) == ("host_path_detected:$.p",)
    assert find_bucket_a_violations({"p": linux_sample}) == ("host_path_detected:$.p",)


def test_capture_gitignore_hygiene_and_bootstrap_write(tmp_path: Path) -> None:
    missing = check_capture_gitignore_hygiene(tmp_path)
    assert missing.ok is False
    assert set(REQUIRED_CAPTURE_GITIGNORE_PATTERNS) == set(missing.missing_patterns)

    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".ops" / ".gitignore").write_text(
        "\n".join(REQUIRED_CAPTURE_GITIGNORE_PATTERNS) + "\n",
        encoding="utf-8",
    )

    covered = check_capture_gitignore_hygiene(tmp_path)
    assert covered.ok is True
    assert covered.missing_patterns == ()

    out_path = tmp_path / ".ops" / "studio_profile.json"
    receipt = bootstrap_studio_profile(
        tmp_path,
        profile_name="balanced",
        profile_output_path=out_path,
        write_profile=True,
    )
    assert receipt.ok is True
    assert receipt.written_profile_path == ".ops/studio_profile.json"
    assert out_path.is_file()
    loaded = json.loads(out_path.read_text(encoding="utf-8"))
    assert loaded["governance"]["stage_b_paused"] is True
    assert find_bucket_a_violations(loaded) == ()


def test_zero_to_swarm_wizard_emits_studio_profile_receipt(tmp_path: Path) -> None:
    user_cfg = tmp_path / "user_cfg.json"
    result = run_zero_to_swarm_wizard(
        tmp_path,
        non_interactive=True,
        profile="balanced",
        user_config_path=user_cfg,
        skip_doctor=True,
        env={},
    )
    assert result.ok is True
    assert result.studio_profile is not None
    assert result.studio_profile["ok"] is True
    assert result.studio_profile["profile"]["governance"]["stage_b_paused"] is True
    assert result.studio_profile["profile"]["governance"]["sole_founder_wall_strict"] is True
    assert result.to_dict()["studio_profile"]["canon_law_audit"]["ok"] is True
    assert not user_cfg.exists()
