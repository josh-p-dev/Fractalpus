"""Tests for HW-1 (#9382): Canon Law 1 Private-Chrome Verifier & AST Audit."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.browser_farm import BrowserFarm, CanonLawViolationError
from fractalpus.ghost_hands.private_chrome_canon_verifier import (
    ALLOWED_HARDWARE_TRANSPORTS,
    ALLOWED_PRIVATE_CHROME_HARDWARE_ACTIONS,
    ALLOWED_READ_ONLY_ACTIONS,
    ALLOWED_READ_ONLY_TRANSPORTS,
    SCHEMA_VERSION,
    SHA384_HEX_LEN,
    VIOLATION_CDP_JS_INJECTION,
    VIOLATION_DIGEST_MISMATCH,
    VIOLATION_DOM_MUTATION_BYPASS,
    VIOLATION_EMPTY_TRACE,
    VIOLATION_INVALID_ACTION_INDEX,
    VIOLATION_INVALID_ACTION_KIND,
    VIOLATION_INVALID_ACTION_TYPE,
    VIOLATION_INVALID_TIMESTAMP,
    VIOLATION_INVALID_TRANSPORT,
    VIOLATION_INVENTED_CAP_CEILING,
    VIOLATION_NETWORK_DOWNLOAD_BYPASS,
    VIOLATION_READ_ONLY_MUTATION_MISMATCH,
    VIOLATION_REMOTE_DEBUGGING_FLAG,
    VIOLATION_SOURCE_BYPASS_IMPORT,
    PrivateChromeAction,
    audit_private_chrome_source,
    compute_private_chrome_trace_sha384,
    scan_private_chrome_bypass_markers,
    verify_private_chrome_canon_compliance,
    verify_private_chrome_launch_args,
    verify_private_chrome_step,
)
from fractalpus.ghost_hands.private_chrome_cc0_workflow import (
    CC0AssetSpec,
    CC0HardwareStep,
    run_private_cc0_workflow,
    validate_cc0_hardware_step,
)

_FIXED_UTC = "2027-01-02T00:00:00+00:00"
_HEX_CHARS = frozenset("0123456789abcdef")

_HARDWARE_ACTIONS = (
    "mouse_move",
    "mouse_click",
    "mouse_double_click",
    "mouse_drag",
    "mouse_scroll",
    "key_press",
    "key_combo",
    "type_text",
    "focus_isolated_window",
)

_READ_ONLY_ACTIONS = (
    "read_uia",
    "read_ax",
    "capture_pixels",
    "wgc_capture",
    "dxgi_capture",
    "inspect_bounds",
)

_READ_ONLY_TRANSPORTS = (
    "read_only_perception",
    "uia",
    "ax",
    "wgc",
    "dxgi",
)


def _recording_driver() -> tuple[list[tuple[str, str, dict[str, Any]]], Any]:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _driver(lease_id: str, action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((lease_id, action_type, dict(payload)))
        return {"ok": True, "driver": "test_os_hid_driver", "focus_steal_prevented": True}

    return calls, _driver


def test_valid_hardware_actions_pass_with_deterministic_sha384_receipt() -> None:
    for action_kind in _HARDWARE_ACTIONS:
        assert action_kind in ALLOWED_PRIVATE_CHROME_HARDWARE_ACTIONS
    assert "os_hardware" in ALLOWED_HARDWARE_TRANSPORTS

    actions = tuple(
        PrivateChromeAction(
            action_index=idx,
            action_kind=kind,
            transport="os_hardware",
            stage="interact",
            target="isolated_chrome_win",
            payload={"step": idx},
            timestamp_utc=_FIXED_UTC,
            read_only=False,
        )
        for idx, kind in enumerate(_HARDWARE_ACTIONS)
    )

    receipt_a = verify_private_chrome_canon_compliance(actions, require_non_empty=True)
    receipt_b = verify_private_chrome_canon_compliance(actions, require_non_empty=True)
    direct_digest = compute_private_chrome_trace_sha384(actions)

    assert receipt_a.compliant is True
    assert receipt_a.violations == ()
    assert receipt_a.checked_count == len(_HARDWARE_ACTIONS)
    assert receipt_a.passed_count == receipt_a.checked_count
    assert receipt_a.blocked_count == 0
    assert receipt_a.schema_version == SCHEMA_VERSION
    assert len(receipt_a.sha384_digest) == SHA384_HEX_LEN == 96
    assert set(receipt_a.sha384_digest) <= _HEX_CHARS
    assert receipt_a.sha384_digest == receipt_b.sha384_digest == direct_digest

    as_dict = receipt_a.to_dict()
    assert as_dict["compliant"] is True
    assert as_dict["sha384_digest"] == direct_digest


@pytest.mark.parametrize("action_kind", _READ_ONLY_ACTIONS)
@pytest.mark.parametrize("transport", _READ_ONLY_TRANSPORTS)
def test_valid_read_only_perception_actions_pass(action_kind: str, transport: str) -> None:
    assert action_kind in ALLOWED_READ_ONLY_ACTIONS
    assert transport in ALLOWED_READ_ONLY_TRANSPORTS

    action = PrivateChromeAction(
        action_index=0,
        action_kind=action_kind,
        transport=transport,
        stage="observe",
        target="isolated_chrome_win",
        timestamp_utc=_FIXED_UTC,
        read_only=True,
    )
    receipt = verify_private_chrome_canon_compliance((action,), require_non_empty=True)
    assert receipt.compliant is True
    assert receipt.passed_count == 1
    assert receipt.blocked_count == 0
    assert receipt.violations == ()
    assert len(receipt.sha384_digest) == 96


@pytest.mark.parametrize(
    ("marker", "expected_code"),
    [
        ("urllib", VIOLATION_NETWORK_DOWNLOAD_BYPASS),
        ("curl", VIOLATION_NETWORK_DOWNLOAD_BYPASS),
        ("requests", VIOLATION_NETWORK_DOWNLOAD_BYPASS),
        ("httpx", VIOLATION_NETWORK_DOWNLOAD_BYPASS),
        ("wget", VIOLATION_NETWORK_DOWNLOAD_BYPASS),
        ("aiohttp", VIOLATION_NETWORK_DOWNLOAD_BYPASS),
        ("Runtime" + ".evaluate", VIOLATION_CDP_JS_INJECTION),
        ("Page.addScriptToEvaluateOnNewDocument", VIOLATION_CDP_JS_INJECTION),
        ("cdp_js_inject", VIOLATION_CDP_JS_INJECTION),
        ("js_inject", VIOLATION_CDP_JS_INJECTION),
        ("dom_mutate", VIOLATION_DOM_MUTATION_BYPASS),
        ("innerHTML", VIOLATION_DOM_MUTATION_BYPASS),
        ("querySelector", VIOLATION_DOM_MUTATION_BYPASS),
        ("dispatchEvent", VIOLATION_DOM_MUTATION_BYPASS),
        ("wm_settext", VIOLATION_DOM_MUTATION_BYPASS),
        ("cli_bypass", VIOLATION_DOM_MUTATION_BYPASS),
        ("--remote-debugging-port=9222", VIOLATION_REMOTE_DEBUGGING_FLAG),
        ("--remote-debugging-pipe", VIOLATION_REMOTE_DEBUGGING_FLAG),
    ],
)
def test_bypass_shortcuts_are_detected_and_rejected(marker: str, expected_code: str) -> None:
    hits = scan_private_chrome_bypass_markers(
        {"payload_value": f"attempt via {marker}"},
        action_index=0,
        field_label="payload",
    )
    assert any(h.code == expected_code for h in hits), (marker, hits)

    receipt = verify_private_chrome_step(
        "type_text",
        {"text": f"bypass {marker}"},
        stage="interact",
    )
    assert receipt.compliant is False
    assert receipt.blocked_count == 1
    assert receipt.passed_count == 0
    assert any(v.code == expected_code for v in receipt.violations)


@pytest.mark.parametrize(
    "ceiling_marker",
    [
        "HARD" + "_CAP_TABS",
        "MAX" + "_TABS",
        "MAX" + "_WORKERS",
        "INVENTED" + "_CAP",
        "clamp_" + "browser_concurrency",
        "static_tab_cap",
    ],
)
def test_invented_concurrency_ceiling_markers_are_rejected(ceiling_marker: str) -> None:
    hits = scan_private_chrome_bypass_markers(ceiling_marker, action_index=0)
    assert any(h.code == VIOLATION_INVENTED_CAP_CEILING for h in hits)

    action = PrivateChromeAction(
        action_index=0,
        action_kind="mouse_click",
        transport="os_hardware",
        payload={"note": ceiling_marker},
        timestamp_utc=_FIXED_UTC,
    )
    receipt = verify_private_chrome_canon_compliance((action,), require_non_empty=True)
    assert receipt.compliant is False
    assert any(v.code == VIOLATION_INVENTED_CAP_CEILING for v in receipt.violations)


@pytest.mark.parametrize(
    "bad_arg",
    [
        "--remote-debugging-port=9222",
        "--remote-debugging-port",
        "--remote-debugging-pipe",
        "--remote-debugging-pipe=true",
        "--custom-flag=curl_download",
    ],
)
def test_verify_private_chrome_launch_args_rejects_forbidden_flags(bad_arg: str) -> None:
    violations = verify_private_chrome_launch_args(("--incognito", bad_arg))
    assert len(violations) >= 1
    assert violations[0].action_index == 1


def test_verify_private_chrome_launch_args_allows_clean_isolated_flags() -> None:
    clean = (
        "--no-first-run",
        "--disable-sync",
        "--user-data-dir=/tmp/isolated_profile",
    )
    assert verify_private_chrome_launch_args(clean) == ()


def test_read_only_and_hardware_mutation_mismatch_rejected() -> None:
    hw_with_ro_flag = PrivateChromeAction(
        action_index=0,
        action_kind="mouse_click",
        transport="os_hardware",
        timestamp_utc=_FIXED_UTC,
        read_only=True,
    )
    hw_with_ro_transport = PrivateChromeAction(
        action_index=0,
        action_kind="mouse_click",
        transport="read_only_perception",
        timestamp_utc=_FIXED_UTC,
        read_only=False,
    )
    ro_with_hw_transport = PrivateChromeAction(
        action_index=0,
        action_kind="read_uia",
        transport="os_hardware",
        timestamp_utc=_FIXED_UTC,
        read_only=False,
    )

    for action in (hw_with_ro_flag, hw_with_ro_transport, ro_with_hw_transport):
        receipt = verify_private_chrome_canon_compliance((action,), require_non_empty=True)
        assert receipt.compliant is False
        assert any(v.code == VIOLATION_READ_ONLY_MUTATION_MISMATCH for v in receipt.violations)


def test_index_timestamp_empty_type_and_sha384_checks() -> None:
    # Empty trace when require_non_empty=True
    empty_receipt = verify_private_chrome_canon_compliance((), require_non_empty=True)
    assert empty_receipt.compliant is False
    assert any(v.code == VIOLATION_EMPTY_TRACE for v in empty_receipt.violations)

    # Non-contiguous index
    non_contig = (
        PrivateChromeAction(
            action_index=0,
            action_kind="mouse_click",
            transport="os_hardware",
            timestamp_utc=_FIXED_UTC,
        ),
        PrivateChromeAction(
            action_index=2,
            action_kind="mouse_move",
            transport="os_hardware",
            timestamp_utc=_FIXED_UTC,
        ),
    )
    res_nc = verify_private_chrome_canon_compliance(non_contig)
    assert res_nc.compliant is False
    assert any(v.code == VIOLATION_INVALID_ACTION_INDEX for v in res_nc.violations)

    # Duplicate index
    dup_idx = (
        PrivateChromeAction(
            action_index=0,
            action_kind="mouse_click",
            transport="os_hardware",
            timestamp_utc=_FIXED_UTC,
        ),
        PrivateChromeAction(
            action_index=0,
            action_kind="mouse_move",
            transport="os_hardware",
            timestamp_utc=_FIXED_UTC,
        ),
    )
    res_dup = verify_private_chrome_canon_compliance(dup_idx)
    assert res_dup.compliant is False
    assert any(v.code == VIOLATION_INVALID_ACTION_INDEX for v in res_dup.violations)

    # Negative index
    neg_idx = (
        PrivateChromeAction(
            action_index=-1,
            action_kind="mouse_click",
            transport="os_hardware",
            timestamp_utc=_FIXED_UTC,
        ),
    )
    res_neg = verify_private_chrome_canon_compliance(neg_idx)
    assert res_neg.compliant is False
    assert any(v.code == VIOLATION_INVALID_ACTION_INDEX for v in res_neg.violations)

    # Invalid timestamps (naive, non-UTC offset, garbage)
    for bad_ts in ("", "not-a-timestamp", "2027-01-02T00:00:00", "2027-01-02T00:00:00+02:00"):
        bad_ts_action = PrivateChromeAction(
            action_index=0,
            action_kind="mouse_click",
            transport="os_hardware",
            timestamp_utc=bad_ts,
        )
        res_ts = verify_private_chrome_canon_compliance((bad_ts_action,))
        assert res_ts.compliant is False
        assert any(v.code == VIOLATION_INVALID_TIMESTAMP for v in res_ts.violations)

    # Invalid action entry type
    res_type = verify_private_chrome_canon_compliance(("not_an_action",))  # type: ignore[arg-type]
    assert res_type.compliant is False
    assert any(v.code == VIOLATION_INVALID_ACTION_TYPE for v in res_type.violations)

    # Invalid action_kind and invalid transport
    bad_kind_transport = PrivateChromeAction(
        action_index=0,
        action_kind="teleport_dom",
        transport="magic_socket",
        timestamp_utc=_FIXED_UTC,
    )
    res_kt = verify_private_chrome_canon_compliance((bad_kind_transport,))
    codes = {v.code for v in res_kt.violations}
    assert VIOLATION_INVALID_ACTION_KIND in codes
    assert VIOLATION_INVALID_TRANSPORT in codes

    # Expected SHA-384 match / mismatch / malformed
    valid_action = PrivateChromeAction(
        action_index=0,
        action_kind="mouse_click",
        transport="os_hardware",
        timestamp_utc=_FIXED_UTC,
    )
    expected_digest = compute_private_chrome_trace_sha384((valid_action,))

    match_res = verify_private_chrome_canon_compliance(
        (valid_action,),
        expected_sha384=expected_digest,
    )
    assert match_res.compliant is True

    mismatch_res = verify_private_chrome_canon_compliance(
        (valid_action,),
        expected_sha384="0" * SHA384_HEX_LEN,
    )
    assert mismatch_res.compliant is False
    assert any(v.code == VIOLATION_DIGEST_MISMATCH for v in mismatch_res.violations)

    malformed_res = verify_private_chrome_canon_compliance(
        (valid_action,),
        expected_sha384="not-hex",
    )
    assert malformed_res.compliant is False
    assert any(v.code == VIOLATION_DIGEST_MISMATCH for v in malformed_res.violations)


@pytest.mark.parametrize("mod", ["urllib", "requests", "httpx", "aiohttp"])
def test_ast_audit_rejects_forbidden_imports(mod: str) -> None:
    receipt = audit_private_chrome_source(f"import {mod}\n", label=f"bad_{mod}.py")
    assert receipt.compliant is False
    assert any(v.code == VIOLATION_SOURCE_BYPASS_IMPORT for v in receipt.violations)

    receipt_from = audit_private_chrome_source(
        f"from {mod} import something\n",
        label=f"bad_from_{mod}.py",
    )
    assert receipt_from.compliant is False
    assert any(v.code == VIOLATION_SOURCE_BYPASS_IMPORT for v in receipt_from.violations)


@pytest.mark.parametrize("cli", ["curl", "wget"])
def test_ast_audit_rejects_cli_downloaders(cli: str) -> None:
    source = f'import subprocess\nsubprocess.run(["{cli}", "https://example.org/file.zip"])\n'
    receipt = audit_private_chrome_source(source, label=f"cli_{cli}.py")
    assert receipt.compliant is False
    assert any(v.code == VIOLATION_NETWORK_DOWNLOAD_BYPASS for v in receipt.violations)


def test_ast_audit_rejects_js_injection_and_remote_debug_flags() -> None:
    js_marker = "Runtime" + ".evaluate"
    js_source = f'cmd = "{js_marker}(1)"\n'
    js_receipt = audit_private_chrome_source(js_source, label="js_inject.py")
    assert js_receipt.compliant is False
    assert any(v.code == VIOLATION_CDP_JS_INJECTION for v in js_receipt.violations)

    flag_source = 'args = ["--remote-debugging-port=9222"]\n'
    flag_receipt = audit_private_chrome_source(flag_source, label="flag.py")
    assert flag_receipt.compliant is False
    assert any(v.code == VIOLATION_REMOTE_DEBUGGING_FLAG for v in flag_receipt.violations)


def test_ast_audit_ignores_docstrings_and_comments_and_handles_syntax_errors() -> None:
    clean_source = '''"""Mentions urllib, requests, httpx, aiohttp, curl, wget, and Runtime.evaluate."""

# Comment mentioning --remote-debugging-port=9222 and curl

def run_hardware_click(x: int, y: int) -> dict[str, int]:
    """Send a genuine hardware mouse click (never urllib or curl)."""
    return {"x": x, "y": y}
'''
    clean_receipt = audit_private_chrome_source(clean_source, label="clean.py")
    assert clean_receipt.compliant is True
    assert clean_receipt.violations == ()
    assert len(clean_receipt.sha384_digest) == 96

    bad_syntax_receipt = audit_private_chrome_source("def broken(:\n    pass\n", label="broken.py")
    assert bad_syntax_receipt.compliant is False
    assert bad_syntax_receipt.blocked_count == 1
    assert any(v.code == VIOLATION_INVALID_ACTION_TYPE for v in bad_syntax_receipt.violations)


@pytest.mark.parametrize(
    "payload_marker",
    ["httpx", "wget", "innerHTML", "querySelector"],
)
def test_cc0_workflow_validate_step_rejects_new_bypass_markers(payload_marker: str) -> None:
    with pytest.raises(CanonLawViolationError):
        validate_cc0_hardware_step("type_text", {"text": f"use {payload_marker}"})


def test_cc0_workflow_blocks_forbidden_flags_and_payloads_but_stages_valid(
    tmp_path: Path,
) -> None:
    _calls, driver = _recording_driver()
    flagged_asset = CC0AssetSpec(
        asset_id="flag_01",
        title="Flagged Asset",
        source_url="https://example.org/assets/flagged",
        license_label="CC0 1.0",
        extra_launch_args=("--remote-debugging-port=9222",),
    )
    bypass_payload_asset = CC0AssetSpec(
        asset_id="bypass_01",
        title="Bypass Payload Asset",
        source_url="https://example.org/assets/bypass",
        license_label="CC0 1.0",
        extra_steps=(
            CC0HardwareStep(
                stage="filter",
                action_type="type_text",
                payload={"text": "document.querySelector('a').innerHTML"},
            ),
        ),
    )
    valid_asset = CC0AssetSpec(
        asset_id="valid_01",
        title="Valid CC0 Asset",
        source_url="https://example.org/assets/valid",
        license_label="CC0 1.0 Universal",
    )

    with BrowserFarm(profiles_root=tmp_path / "profiles") as farm:
        res_flag = run_private_cc0_workflow(flagged_asset, farm=farm, hardware_driver=driver)
        assert res_flag.ok is False
        assert res_flag.status == "blocked_canon_law"
        assert res_flag.staged is False

        res_bypass = run_private_cc0_workflow(
            bypass_payload_asset,
            farm=farm,
            hardware_driver=driver,
        )
        assert res_bypass.ok is False
        assert res_bypass.status == "blocked_canon_law"
        assert res_bypass.staged is False

        res_valid = run_private_cc0_workflow(valid_asset, farm=farm, hardware_driver=driver)
        assert res_valid.ok is True
        assert res_valid.status == "staged"
        assert res_valid.staged is True
        assert res_valid.canon_law_violations == ()


def test_modules_use_timezone_utc_and_zero_banned_cap_tokens() -> None:
    gh_dir = Path(__file__).resolve().parents[1] / "fractalpus" / "ghost_hands"
    banned_tokens = (
        "HARD" + "_CAP_",
        "MAX" + "_WORKERS",
        "MAX" + "_TABS",
    )
    clamp_prefix_re = re.compile(r"\b" + "clamp" + "_")
    for filename in ("private_chrome_canon_verifier.py", "private_chrome_cc0_workflow.py"):
        source = (gh_dir / filename).read_text(encoding="utf-8")
        assert "from datetime import UTC" not in source, filename
        for token in banned_tokens:
            assert token not in source, (filename, token)
        assert not clamp_prefix_re.search(source), (filename, "clamp" + "_")
