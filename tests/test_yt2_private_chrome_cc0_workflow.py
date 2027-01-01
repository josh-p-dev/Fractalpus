"""Tests for YT-2 (#7660): Private Chrome CC0 Workflow Pack."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.browser_farm import (
    ALLOWED_HARDWARE_ACTIONS,
    BrowserFarm,
    BrowserFarmError,
    CanonLawViolationError,
)
from fractalpus.ghost_hands.private_chrome_cc0_workflow import (
    CC0AssetSpec,
    CC0HardwareStep,
    detect_tier_b_wall,
    run_parallel_cc0_workflows,
    run_private_cc0_workflow,
    validate_cc0_hardware_step,
    verify_cc0_license,
)


def _recording_driver() -> tuple[list[tuple[str, str, dict[str, Any]]], Any]:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _driver(lease_id: str, action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((lease_id, action_type, dict(payload)))
        return {"ok": True, "driver": "test_os_hid_driver", "focus_steal_prevented": True}

    return calls, _driver


def test_valid_cc0_workflow_stages_via_hardware_only_actions(tmp_path: Path) -> None:
    calls, driver = _recording_driver()
    asset = CC0AssetSpec(
        asset_id="wood_01",
        title="Oak Planks CC0",
        source_url="https://example.org/assets/oak-planks",
        search_query="oak planks",
        license_label="CC0 1.0 Universal",
        license_url="https://creativecommons.org/publicdomain/zero/1.0/",
        download_target_name="oak_planks_cc0.zip",
    )
    with BrowserFarm(profiles_root=tmp_path / "profiles") as farm:
        result = run_private_cc0_workflow(
            asset,
            farm=farm,
            hardware_driver=driver,
            dry_run=True,
            staging_dir=tmp_path / "staging",
        )
        assert result.ok is True
        assert result.status == "staged"
        assert result.staged is True
        assert result.paused is False
        assert result.license_verified is True
        assert result.canon_law_violations == ()
        assert len(result.hardware_receipts) > 0
        assert all(r["action_type"] in ALLOWED_HARDWARE_ACTIONS for r in result.hardware_receipts)
        assert all(r["driver"] == "test_os_hid_driver" for r in result.hardware_receipts)
        assert len(calls) == len(result.hardware_receipts)
        assert farm.status()["active_count"] == 0


def test_browser_farm_delegation_wiring(tmp_path: Path) -> None:
    _calls, driver = _recording_driver()
    asset = CC0AssetSpec(
        asset_id="stone_01",
        title="Granite Wall CC0",
        source_url="https://example.org/assets/granite",
        license_label="Public Domain Dedication",
    )
    with BrowserFarm(profiles_root=tmp_path / "profiles") as farm:
        result_dict = farm.run_private_cc0_workflow(
            asset,
            hardware_driver=driver,
            dry_run=True,
        )
        assert result_dict["ok"] is True
        assert result_dict["status"] == "staged"
        assert result_dict["staged"] is True
        assert result_dict["license_verified"] is True


@pytest.mark.parametrize(
    "forbidden_action",
    [
        "urllib_download",
        "urllib",
        "curl_download",
        "curl",
        "requests_download",
        "http_download",
        "runtime.evaluate",
        "cdp_js_inject",
        "cdp_evaluate",
        "js_inject",
        "dom_mutate",
        "wm_settext",
        "cli_bypass",
    ],
)
def test_validate_cc0_hardware_step_rejects_hollowing_actions(forbidden_action: str) -> None:
    with pytest.raises(CanonLawViolationError):
        validate_cc0_hardware_step(forbidden_action, {})


def test_workflow_blocks_forbidden_extra_step_and_payload_marker(tmp_path: Path) -> None:
    _calls, driver = _recording_driver()
    bad_action_asset = CC0AssetSpec(
        asset_id="bad_action",
        title="Bad Action",
        source_url="https://example.org/assets/bad",
        license_label="CC0 1.0",
        extra_steps=(CC0HardwareStep(stage="download", action_type="curl_download"),),
    )
    bad_payload_asset = CC0AssetSpec(
        asset_id="bad_payload",
        title="Bad Payload",
        source_url="https://example.org/assets/bad-payload",
        license_label="CC0 1.0",
        extra_steps=(
            CC0HardwareStep(
                stage="filter",
                action_type="type_text",
                payload={"text": "Runtime.evaluate('document.cookie')"},
            ),
        ),
    )
    with BrowserFarm(profiles_root=tmp_path / "profiles") as farm:
        res1 = run_private_cc0_workflow(bad_action_asset, farm=farm, hardware_driver=driver)
        assert res1.ok is False
        assert res1.status == "blocked_canon_law"
        assert res1.staged is False
        assert len(res1.canon_law_violations) == 1

        res2 = run_private_cc0_workflow(bad_payload_asset, farm=farm, hardware_driver=driver)
        assert res2.ok is False
        assert res2.status == "blocked_canon_law"
        assert res2.staged is False
        assert len(res2.canon_law_violations) == 1


@pytest.mark.parametrize(
    "flag",
    [
        "--remote-debugging-port=9222",
        "--remote-debugging-port",
        "--remote-debugging-pipe",
    ],
)
def test_workflow_rejects_remote_debugging_flags(tmp_path: Path, flag: str) -> None:
    asset = CC0AssetSpec(
        asset_id="cdp_flag",
        title="Blocked CDP",
        source_url="https://example.org/assets/cdp",
        license_label="CC0 1.0",
        extra_launch_args=(flag,),
    )
    with BrowserFarm(profiles_root=tmp_path / "profiles") as farm:
        result = run_private_cc0_workflow(asset, farm=farm, dry_run=True)
        assert result.ok is False
        assert result.status == "blocked_canon_law"
        assert result.staged is False


def test_personal_browser_profile_dir_is_rejected(tmp_path: Path) -> None:
    fake_personal = tmp_path / "AppData" / "Local" / "Google" / "Chrome" / "User Data"
    with pytest.raises(BrowserFarmError):
        BrowserFarm(profiles_root=fake_personal)


@pytest.mark.parametrize(
    ("label", "url", "expected_ok"),
    [
        ("CC0 1.0", "", True),
        ("Creative Commons Zero", "", True),
        ("Public Domain Mark", "", True),
        ("", "https://creativecommons.org/publicdomain/zero/1.0/", True),
        ("CC-BY 4.0", "", False),
        ("CC-BY-NC 4.0", "", False),
        ("GPL v3", "", False),
        ("Proprietary", "", False),
        ("All rights reserved", "", False),
        ("Unknown", "", False),
        ("", "", False),
    ],
)
def test_verify_cc0_license_fail_closed(label: str, url: str, expected_ok: bool) -> None:
    ok, _reason = verify_cc0_license(label, url)
    assert ok is expected_ok


def test_workflow_rejects_non_cc0_asset_without_download_click(tmp_path: Path) -> None:
    calls, driver = _recording_driver()
    asset = CC0AssetSpec(
        asset_id="ccby_01",
        title="Attributed Texture",
        source_url="https://example.org/assets/ccby",
        license_label="CC-BY 4.0",
    )
    with BrowserFarm(profiles_root=tmp_path / "profiles") as farm:
        result = run_private_cc0_workflow(asset, farm=farm, hardware_driver=driver, dry_run=True)
        assert result.ok is False
        assert result.status == "rejected_license"
        assert result.staged is False
        assert result.license_verified is False
        assert not any(payload.get("target") == "download_button" for _, _, payload in calls)


@pytest.mark.parametrize(
    ("signals", "expected_wall"),
    [
        (("Please sign in to continue", "Enter your MFA code"), "login_mfa"),
        (("Cloudflare Turnstile", "Verify you are human"), "captcha_turnstile"),
        (("KYC identity verification required",), "kyc"),
        (("Checkout", "Enter credit card payment details"), "payment_checkout"),
        (("Public domain asset ready to download",), None),
    ],
)
def test_detect_tier_b_wall(signals: tuple[str, ...], expected_wall: str | None) -> None:
    assert detect_tier_b_wall(signals) == expected_wall


def test_workflow_pauses_at_tier_b_wall_without_download(tmp_path: Path) -> None:
    calls, driver = _recording_driver()
    asset = CC0AssetSpec(
        asset_id="walled_01",
        title="Captcha Gated",
        source_url="https://example.org/assets/walled",
        license_label="CC0 1.0",
        page_signals=("Verify you are human", "Cloudflare Turnstile"),
    )
    with BrowserFarm(profiles_root=tmp_path / "profiles") as farm:
        result = run_private_cc0_workflow(asset, farm=farm, hardware_driver=driver, dry_run=True)
        assert result.ok is True
        assert result.status == "tier_b_paused"
        assert result.paused is True
        assert result.staged is False
        assert result.tier_b_pause_reason == "captcha_turnstile"
        assert not any(payload.get("target") == "download_button" for _, _, payload in calls)


def test_parallel_cc0_workflows_headroom_and_backpressure(tmp_path: Path) -> None:
    _calls, driver = _recording_driver()
    assets = [
        CC0AssetSpec(
            asset_id=f"asset_{i}",
            title=f"Asset {i}",
            source_url=f"https://example.org/assets/{i}",
            license_label="CC0 1.0",
        )
        for i in range(3)
    ]
    with BrowserFarm(profiles_root=tmp_path / "profiles") as farm:
        summary_normal = run_parallel_cc0_workflows(
            assets,
            farm=farm,
            hardware_driver=driver,
            dry_run=True,
            cpu_load_probe=lambda: (0.1, "synthetic_low"),
            backpressure_cpu_pct=85.0,
        )
        assert summary_normal["ok"] is True
        assert summary_normal["total"] == 3
        assert summary_normal["staged_count"] == 3
        assert summary_normal["backpressure_applied"] is False
        assert summary_normal["effective_concurrency"] >= 1

        summary_bp = run_parallel_cc0_workflows(
            assets,
            farm=farm,
            hardware_driver=driver,
            dry_run=True,
            cpu_load_probe=lambda: (999.0, "synthetic_saturated"),
            backpressure_cpu_pct=85.0,
        )
        assert summary_bp["ok"] is True
        assert summary_bp["total"] == 3
        assert summary_bp["staged_count"] == 3
        assert summary_bp["backpressure_applied"] is True
        assert summary_bp["effective_concurrency"] == 1
        assert farm.status()["active_count"] == 0


def test_no_invented_concurrency_cap_constants() -> None:
    module_path = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "ghost_hands"
        / "private_chrome_cc0_workflow.py"
    )
    source = module_path.read_text(encoding="utf-8")
    for banned in ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "clamp_"):
        assert banned not in source
