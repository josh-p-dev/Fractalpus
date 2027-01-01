"""Behavioral and adversarial falsification tests for Canon Law 1 latency crucible."""

from __future__ import annotations

import datetime
import hashlib
import json
import math
from typing import Any

import pytest

from fractalpus.ghost_hands.canon_law1_bypass_audit import (
    audit_canon_law1_latency_crucible,
)
from fractalpus.ghost_hands.canon_law1_bypass_audit import (
    run_canon_law1_latency_crucible as bypass_run_canon_law1_latency_crucible,
)
from fractalpus.ghost_hands.canon_law1_latency_crucible import (
    READ_ONLY_A11Y_MODES,
    SUPPORTED_OS_PROFILES,
    CanonLaw1CrucibleReceipt,
    HardwareActionSample,
    run_canon_law1_latency_crucible,
)
from fractalpus.ghost_hands.safety_walls import INPUT_PURITY_EXIT_CODE


def _join(*parts: str) -> str:
    return "".join(parts)


def _canonical_sha256(payload: dict[str, Any]) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()


def _nearest_rank_percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return float(ordered[rank])


def _clean_3os_samples(
    win_latencies: list[float] | None = None,
    mac_latencies: list[float] | None = None,
    linux_latencies: list[float] | None = None,
) -> list[HardwareActionSample]:
    w_lats = win_latencies if win_latencies is not None else [float(i) for i in range(1, 21)]
    m_lats = mac_latencies if mac_latencies is not None else [float(i) + 0.5 for i in range(1, 21)]
    l_lats = linux_latencies if linux_latencies is not None else [float(i) * 0.5 for i in range(1, 21)]

    samples: list[HardwareActionSample] = []
    for idx, lat in enumerate(w_lats):
        samples.append(
            HardwareActionSample(
                sample_id=f"win-{idx}",
                os_name="windows",
                action="mouse_click",
                backend="win32_sendinput",
                latency_ms=lat,
                a11y_hook="uia",
                a11y_mode="read_only",
                metadata={"phase": "capture", "seq": idx},
            )
        )
    for idx, lat in enumerate(m_lats):
        samples.append(
            HardwareActionSample(
                sample_id=f"mac-{idx}",
                os_name="macos",
                action="key_press",
                backend="cgevent",
                latency_ms=lat,
                a11y_hook="ax",
                a11y_mode="observe",
                metadata={"phase": "capture", "seq": idx},
            )
        )
    for idx, lat in enumerate(l_lats):
        samples.append(
            HardwareActionSample(
                sample_id=f"lin-{idx}",
                os_name="linux",
                action="mouse_move",
                backend="uinput",
                latency_ms=lat,
                a11y_hook="at-spi",
                a11y_mode="inspect",
                metadata={"phase": "capture", "seq": idx},
            )
        )
    return samples


def test_clean_3os_crucible_receipt_metrics_and_tamper_evidence() -> None:
    w_lats = [float(i) for i in range(1, 101)]
    m_lats = [float(i) * 0.5 for i in range(1, 101)]
    l_lats = [2.0 + (i * 0.25) for i in range(1, 101)]
    samples = _clean_3os_samples(w_lats, m_lats, l_lats)

    receipt = run_canon_law1_latency_crucible(
        samples,
        p95_threshold_ms={"windows": 100.0, "macos": 55.0, "linux": 30.0},
        p99_threshold_ms=105.0,
    )

    assert isinstance(receipt, CanonLaw1CrucibleReceipt)
    assert receipt.compliant is True
    assert receipt.exit_code == 0
    assert receipt.required_os_profiles == SUPPORTED_OS_PROFILES
    assert receipt.violations == ()
    assert receipt.offending_sample_ids == ()

    parsed_ts = datetime.datetime.fromisoformat(receipt.timestamp_utc)
    assert parsed_ts.tzinfo is not None

    expected_by_os = {
        "windows": (w_lats, 100.0, 105.0),
        "macos": (m_lats, 55.0, 105.0),
        "linux": (l_lats, 30.0, 105.0),
    }
    assert set(SUPPORTED_OS_PROFILES).issubset(receipt.per_os_metrics)
    for os_name, (lats, th_p95, th_p99) in expected_by_os.items():
        metrics = receipt.per_os_metrics[os_name]
        assert metrics.os_name == os_name
        assert metrics.sample_count == len(lats)
        assert metrics.p95_ms == _nearest_rank_percentile(lats, 95.0)
        assert metrics.p99_ms == _nearest_rank_percentile(lats, 99.0)
        assert metrics.max_ms == max(lats)
        assert metrics.threshold_p95_ms == th_p95
        assert metrics.threshold_p99_ms == th_p99

    as_dict = receipt.to_dict()
    required_fields = {
        "compliant",
        "exit_code",
        "timestamp_utc",
        "required_os_profiles",
        "per_os_metrics",
        "violations",
        "offending_sample_ids",
        "receipt_sha256",
    }
    assert required_fields.issubset(as_dict)
    body_without_digest = {k: v for k, v in as_dict.items() if k != "receipt_sha256"}
    assert _canonical_sha256(body_without_digest) == receipt.receipt_sha256

    tampered = json.loads(json.dumps(body_without_digest))
    tampered["per_os_metrics"]["windows"]["max_ms"] = 9999.0
    assert _canonical_sha256(tampered) != receipt.receipt_sha256


@pytest.mark.parametrize("mode", sorted(READ_ONLY_A11Y_MODES))
def test_all_read_only_a11y_modes_are_accepted(mode: str) -> None:
    samples = [
        HardwareActionSample("win-ro", "windows", "mouse_click", "sendinput", 4.0, "uia", mode),
        HardwareActionSample("mac-ro", "macos", "key_press", "cgevent", 5.0, "ax", mode),
        HardwareActionSample("lin-ro", "linux", "mouse_move", "evdev", 6.0, "at-spi", mode),
    ]
    receipt = run_canon_law1_latency_crucible(samples)
    assert receipt.compliant is True
    assert receipt.exit_code == 0


def test_samples_without_a11y_hook_pass() -> None:
    samples = [
        HardwareActionSample("win-0", "windows", "mouse_click", "win32_sendinput", 3.0),
        HardwareActionSample("mac-0", "macos", "key_press", "cgevent", 4.0),
        HardwareActionSample("lin-0", "linux", "mouse_scroll", "uinput", 5.0),
    ]
    receipt = run_canon_law1_latency_crucible(samples)
    assert receipt.compliant is True
    assert receipt.exit_code == 0


@pytest.mark.parametrize(
    "os_name,backend,hook",
    [
        ("windows", "win32_sendinput", "uia"),
        ("macos", "cgevent", "ax"),
        ("linux", "uinput", "at-spi"),
    ],
)
@pytest.mark.parametrize(
    "mode",
    [
        "write",
        "mutate",
        "set_value",
        "invoke_mutate",
        "read_write",
        "modify",
        "send_keys",
        "set_text",
        "edit",
        "replace",
        "click_via_a11y",
        "type_via_a11y",
        "custom_write_probe",
    ],
)
def test_a11y_mutation_modes_fail_closed(
    os_name: str,
    backend: str,
    hook: str,
    mode: str,
) -> None:
    samples = _clean_3os_samples([5.0], [5.0], [5.0])
    offender_id = f"bad-a11y-{os_name}-{mode}"
    samples.append(
        HardwareActionSample(
            sample_id=offender_id,
            os_name=os_name,
            action="mouse_click",
            backend=backend,
            latency_ms=4.0,
            a11y_hook=hook,
            a11y_mode=mode,
        )
    )

    receipt = run_canon_law1_latency_crucible(samples)
    assert receipt.compliant is False
    assert receipt.exit_code == INPUT_PURITY_EXIT_CODE
    assert offender_id in receipt.offending_sample_ids
    assert any(
        v.code == "A11Y_MUTATION_VIOLATION" and v.sample_id == offender_id
        for v in receipt.violations
    )


@pytest.mark.parametrize(
    "hook,mode",
    [
        ("uia", None),
        ("ax", ""),
        ("at-spi", "   "),
        ("uia", "unrecognized_probe_mode"),
        ("ax", "elevated_access"),
        ("at-spi", "shadow_query"),
    ],
)
def test_a11y_missing_or_unknown_mode_fails_closed(hook: str, mode: str | None) -> None:
    samples = _clean_3os_samples([5.0], [5.0], [5.0])
    offender_id = "bad-non-readonly"
    samples.append(
        HardwareActionSample(
            sample_id=offender_id,
            os_name="windows",
            action="mouse_click",
            backend="win32_sendinput",
            latency_ms=3.0,
            a11y_hook=hook,
            a11y_mode=mode,
        )
    )

    receipt = run_canon_law1_latency_crucible(samples)
    assert receipt.compliant is False
    assert receipt.exit_code == INPUT_PURITY_EXIT_CODE
    assert offender_id in receipt.offending_sample_ids
    assert any(
        v.code == "A11Y_NON_READONLY_HOOK" and v.sample_id == offender_id
        for v in receipt.violations
    )


_BANNED_BYPASS_COMMANDS: list[str] = [
    _join("WM_", "SETTEXT"),
    _join("Runtime", ".evaluate('1+1')"),
    _join("import ", "b", "py"),
    _join("blen", "der ", "--back", "ground ", "--py", "thon script.py"),
    _join("rea", "per ", "-render", "project proj.rpp"),
    _join("fluid", "synth font.sf2 song.mid"),
    _join("private_", "osc trigger"),
    _join("private_", "rpc call"),
]


@pytest.mark.parametrize("payload_str", _BANNED_BYPASS_COMMANDS)
def test_banned_bypass_in_command_fails_closed(payload_str: str) -> None:
    samples = _clean_3os_samples([5.0], [5.0], [5.0])
    offender_id = "bypass-cmd-sample"
    samples.append(
        HardwareActionSample(
            sample_id=offender_id,
            os_name="windows",
            action="key_press",
            backend="win32_sendinput",
            latency_ms=4.0,
            command=payload_str,
        )
    )

    receipt = run_canon_law1_latency_crucible(samples)
    assert receipt.compliant is False
    assert receipt.exit_code == INPUT_PURITY_EXIT_CODE
    assert offender_id in receipt.offending_sample_ids
    assert any(
        v.code.startswith("SHORTCUT_") and v.sample_id == offender_id
        for v in receipt.violations
    )


@pytest.mark.parametrize("payload_str", _BANNED_BYPASS_COMMANDS)
def test_banned_bypass_in_metadata_fails_closed(payload_str: str) -> None:
    samples = _clean_3os_samples([5.0], [5.0], [5.0])
    offender_id = "bypass-meta-sample"
    samples.append(
        HardwareActionSample(
            sample_id=offender_id,
            os_name="linux",
            action="mouse_click",
            backend="uinput",
            latency_ms=4.0,
            metadata={"nested": {"steps": [payload_str]}},
        )
    )

    receipt = run_canon_law1_latency_crucible(samples)
    assert receipt.compliant is False
    assert receipt.exit_code == INPUT_PURITY_EXIT_CODE
    assert offender_id in receipt.offending_sample_ids
    assert any(
        v.code.startswith("SHORTCUT_") and v.sample_id == offender_id
        for v in receipt.violations
    )


def test_latency_p95_and_p99_global_threshold_exceeded() -> None:
    w_lats = [5.0] * 18 + [60.0, 120.0]
    samples = _clean_3os_samples(w_lats, [5.0] * 20, [5.0] * 20)

    receipt = run_canon_law1_latency_crucible(
        samples,
        p95_threshold_ms=50.0,
        p99_threshold_ms=80.0,
    )
    assert receipt.compliant is False
    assert receipt.exit_code == INPUT_PURITY_EXIT_CODE
    assert "win-18" in receipt.offending_sample_ids
    assert "win-19" in receipt.offending_sample_ids
    codes_18 = {v.code for v in receipt.violations if v.sample_id == "win-18"}
    codes_19 = {v.code for v in receipt.violations if v.sample_id == "win-19"}
    assert "LATENCY_P95_EXCEEDED" in codes_18
    assert "LATENCY_P95_EXCEEDED" in codes_19
    assert "LATENCY_P99_EXCEEDED" in codes_19


def test_latency_per_os_threshold_mapping_exceeded() -> None:
    samples = _clean_3os_samples(
        win_latencies=[10.0] * 19 + [15.0],
        mac_latencies=[8.0] * 18 + [40.0, 90.0],
        linux_latencies=[4.0] * 19 + [6.0],
    )
    receipt = run_canon_law1_latency_crucible(
        samples,
        p95_threshold_ms={"windows": 20.0, "macos": 25.0, "linux": 10.0},
        p99_threshold_ms={"windows": 20.0, "macos": 50.0, "linux": 10.0},
    )
    assert receipt.compliant is False
    assert receipt.exit_code == INPUT_PURITY_EXIT_CODE
    assert set(receipt.offending_sample_ids) == {"mac-18", "mac-19"}
    assert {v.code for v in receipt.violations} == {"LATENCY_P95_EXCEEDED", "LATENCY_P99_EXCEEDED"}


@pytest.mark.parametrize("bad_threshold", [-1.0, float("nan"), float("inf"), float("-inf"), True])
def test_invalid_threshold_fails_closed(bad_threshold: float) -> None:
    samples = _clean_3os_samples([5.0], [5.0], [5.0])

    r_p95 = run_canon_law1_latency_crucible(samples, p95_threshold_ms=bad_threshold)
    assert r_p95.compliant is False
    assert r_p95.exit_code == INPUT_PURITY_EXIT_CODE
    assert any(v.code == "INVALID_THRESHOLD" for v in r_p95.violations)

    r_p99 = run_canon_law1_latency_crucible(samples, p99_threshold_ms={"windows": bad_threshold})
    assert r_p99.compliant is False
    assert r_p99.exit_code == INPUT_PURITY_EXIT_CODE
    assert any(v.code == "INVALID_THRESHOLD" and v.os_name == "windows" for v in r_p99.violations)


def test_missing_os_profile_fails_closed() -> None:
    samples = [s for s in _clean_3os_samples([5.0], [5.0], [5.0]) if s.os_name != "linux"]
    receipt = run_canon_law1_latency_crucible(samples)
    assert receipt.compliant is False
    assert receipt.exit_code == INPUT_PURITY_EXIT_CODE
    assert any(v.code == "MISSING_OS_PROFILE" and v.os_name == "linux" for v in receipt.violations)


def test_invalid_os_profile_in_sample_and_required_os_fails_closed() -> None:
    samples = _clean_3os_samples([5.0], [5.0], [5.0])
    samples.append(
        HardwareActionSample("sol-0", "solaris", "mouse_click", "hardware_hid", 5.0)
    )
    receipt = run_canon_law1_latency_crucible(
        samples,
        required_os=("windows", "macos", "linux", "plan9"),
    )
    assert receipt.compliant is False
    assert receipt.exit_code == INPUT_PURITY_EXIT_CODE
    assert "sol-0" in receipt.offending_sample_ids
    assert any(
        v.code == "INVALID_OS_PROFILE" and v.sample_id == "sol-0" for v in receipt.violations
    )
    assert any(
        v.code == "INVALID_OS_PROFILE" and v.os_name == "plan9" for v in receipt.violations
    )


def test_empty_samples_fails_closed() -> None:
    receipt = run_canon_law1_latency_crucible([])
    assert receipt.compliant is False
    assert receipt.exit_code == INPUT_PURITY_EXIT_CODE
    body_without_digest = {k: v for k, v in receipt.to_dict().items() if k != "receipt_sha256"}
    assert receipt.receipt_sha256 == _canonical_sha256(body_without_digest)
    assert any(v.code == "EMPTY_SAMPLES" for v in receipt.violations)


@pytest.mark.parametrize(
    "bad_latency",
    [-0.1, float("nan"), float("inf"), float("-inf"), True, False],
)
def test_invalid_latency_fails_closed(bad_latency: Any) -> None:
    samples = _clean_3os_samples([5.0], [5.0], [5.0])
    samples.append(
        HardwareActionSample("bad-lat", "windows", "mouse_click", "win32_sendinput", bad_latency)
    )
    receipt = run_canon_law1_latency_crucible(samples)
    assert receipt.compliant is False
    assert receipt.exit_code == INPUT_PURITY_EXIT_CODE
    assert "bad-lat" in receipt.offending_sample_ids
    assert any(
        v.code == "INVALID_LATENCY" and v.sample_id == "bad-lat" for v in receipt.violations
    )


def test_invalid_action_and_missing_or_banned_backend_fail_closed() -> None:
    samples = _clean_3os_samples([5.0], [5.0], [5.0]) + [
        HardwareActionSample("bad-act", "windows", "teleport_cursor", "win32_sendinput", 4.0),
        HardwareActionSample("no-back", "macos", "mouse_click", "", 4.0),
        HardwareActionSample("banned-back", "linux", "key_press", "cdp", 4.0),
        HardwareActionSample("unknown-back", "linux", "key_press", "mystery_driver", 4.0),
    ]
    receipt = run_canon_law1_latency_crucible(samples)
    assert receipt.compliant is False
    assert receipt.exit_code == INPUT_PURITY_EXIT_CODE
    by_id = {(v.sample_id, v.code) for v in receipt.violations}
    assert ("bad-act", "INVALID_HARDWARE_ACTION") in by_id
    assert ("no-back", "MISSING_HARDWARE_BACKEND") in by_id
    assert ("banned-back", "INVALID_HARDWARE_BACKEND") in by_id
    assert ("unknown-back", "INVALID_HARDWARE_BACKEND") in by_id


def test_wiring_through_canon_law1_bypass_audit() -> None:
    assert bypass_run_canon_law1_latency_crucible is run_canon_law1_latency_crucible

    clean = _clean_3os_samples([3.0, 5.0], [4.0, 6.0], [2.0, 4.0])
    clean_receipt = audit_canon_law1_latency_crucible(clean, p95_threshold_ms=10.0)
    assert clean_receipt.compliant is True
    assert clean_receipt.exit_code == 0
    clean_body = {k: v for k, v in clean_receipt.to_dict().items() if k != "receipt_sha256"}
    assert clean_receipt.receipt_sha256 == _canonical_sha256(clean_body)

    dirty = list(clean) + [
        HardwareActionSample(
            sample_id="wire-bypass",
            os_name="windows",
            action="key_press",
            backend="win32_sendinput",
            latency_ms=2.0,
            command=_join("import ", "b", "py"),
        )
    ]
    dirty_receipt = audit_canon_law1_latency_crucible(dirty)
    assert dirty_receipt.compliant is False
    assert dirty_receipt.exit_code == INPUT_PURITY_EXIT_CODE
    assert "wire-bypass" in dirty_receipt.offending_sample_ids
    assert any(
        v.code.startswith("SHORTCUT_") and v.sample_id == "wire-bypass"
        for v in dirty_receipt.violations
    )
