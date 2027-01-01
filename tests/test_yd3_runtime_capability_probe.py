"""Behavioral unit tests for dynamic host real-computer runtime probe (YD-3)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.stack_profiler.detector import profile_repo
from fractalpus.stack_profiler.runtime_capability_probe import (
    estimate_chrome_profile_capacity,
    probe_blood_health,
    probe_runtime_capabilities,
    probe_studio_tools,
)


def test_probe_studio_tools_uses_injectable_which() -> None:
    fake_bins = {
        "chromium": "/usr/bin/chromium",
        "blender": "/opt/blender/blender",
        "git": "/usr/bin/git",
        "python3": "/usr/bin/python3",
    }
    tools = probe_studio_tools(which_fn=lambda cmd: fake_bins.get(cmd))

    assert tools["chrome"].available is True
    assert tools["chrome"].resolved_command == "chromium"
    assert tools["chrome"].provenance == "probed_live"

    assert tools["blender"].available is True
    assert tools["reaper"].available is False
    assert tools["reaper"].provenance == "probed_unavailable"
    assert tools["ffmpeg"].available is False
    assert tools["git"].available is True
    assert tools["python"].available is True


def test_chrome_profile_capacity_scales_without_hard_caps() -> None:
    # 512 GiB RAM, 1 TiB disk — verify no invented ceiling clamps the result.
    ram_bytes = 512 * 1024 * 1024 * 1024
    disk_bytes = 1024 * 1024 * 1024 * 1024
    cap = estimate_chrome_profile_capacity(
        available_ram_bytes=ram_bytes,
        available_disk_bytes=disk_bytes,
        ram_mb_per_profile=512,
        disk_mb_per_profile=256,
    )
    assert cap.provenance == "probed_live"
    assert cap.limiting_resource == "ram"
    assert cap.estimated_profile_capacity == 1024


def test_chrome_profile_capacity_handles_partial_and_unavailable() -> None:
    partial = estimate_chrome_profile_capacity(
        available_ram_bytes=None,
        available_disk_bytes=1024 * 1024 * 1024,
        disk_mb_per_profile=256,
    )
    assert partial.provenance == "probed_partial"
    assert partial.limiting_resource == "disk"
    assert partial.estimated_profile_capacity == 4

    unavailable = estimate_chrome_profile_capacity(
        available_ram_bytes=None,
        available_disk_bytes=None,
    )
    assert unavailable.provenance == "probed_unavailable"
    assert unavailable.estimated_profile_capacity is None
    assert unavailable.limiting_resource is None


def test_probe_blood_health_healthy_and_missing(tmp_path: Path) -> None:
    missing = probe_blood_health(
        which_fn=lambda _cmd: None,
        env={},
        home_dir=tmp_path,
    )
    assert missing.available is False
    assert missing.provenance == "probed_unavailable"
    assert missing.resolved_path is None

    healthy = probe_blood_health(
        which_fn=lambda cmd: "/bin/blood" if cmd == "blood" else None,
        env={},
        home_dir=tmp_path,
        version_runner=lambda _p: (0, "blood 0.4.0\n", ""),
    )
    assert healthy.available is True
    assert healthy.version == "blood 0.4.0"
    assert healthy.provenance == "probed_live"


def test_probe_blood_health_discovers_env_override(tmp_path: Path) -> None:
    fake_blood = tmp_path / "custom-blood"
    fake_blood.write_text("#!/bin/sh\n", encoding="utf-8")

    health = probe_blood_health(
        which_fn=lambda _cmd: None,
        env={"BLOOD_BIN": str(fake_blood)},
        home_dir=tmp_path,
        version_runner=lambda _p: (0, "blood 0.5.0", ""),
    )
    assert health.available is True
    assert health.resolved_path == str(fake_blood)
    assert health.version == "blood 0.5.0"


def test_probe_runtime_capabilities_json_serializable_and_canon_law_1(tmp_path: Path) -> None:
    report = probe_runtime_capabilities(
        which_fn=lambda cmd: f"/fake/{cmd}" if cmd in {"git", "python"} else None,
        available_ram_bytes_fn=lambda: 8 * 1024 * 1024 * 1024,
        available_disk_bytes_fn=lambda _d: 100 * 1024 * 1024 * 1024,
        wgc_uia_probe_fn=lambda _sys: (True, True, ()),
        blood_version_runner=lambda _p: (1, "", "missing"),
        env={},
        home_dir=tmp_path,
    )
    payload = report.to_dict()
    encoded = json.dumps(payload)
    assert encoded
    assert payload["honesty_level"] == "probed_live"
    assert payload["perception_readiness"]["perception_mode"] == "read_only"
    assert payload["perception_readiness"]["mutation_mode"] == "hardware_input_required"
    assert payload["perception_readiness"]["wgc_available"] is True
    assert payload["perception_readiness"]["uia_available"] is True


def test_detector_integration_opt_in(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# Demo\n", encoding="utf-8")

    default_report = profile_repo(tmp_path, emit_ledger=False)
    assert default_report.runtime_capabilities == {}
    assert "runtime_capabilities" not in default_report.to_dict()

    with_caps = profile_repo(
        tmp_path,
        emit_ledger=False,
        include_runtime_capabilities=True,
    )
    assert with_caps.runtime_capabilities["honesty_level"] == "probed_live"
    assert "runtime_capabilities" in with_caps.to_dict()
