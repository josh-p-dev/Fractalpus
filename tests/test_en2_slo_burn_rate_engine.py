"""Behavioral and adversarial tests for EN-2 #8799 SLO Burn Rate Engine."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from fractalpus.hud.fleet_sla_aggregator import aggregate_fleet_sla
from fractalpus.telemetry_cells.slo_burn_rate_engine import (
    DEFAULT_SLO_TARGETS,
    FAST_BURN_THRESHOLD,
    FLEET_SLIS,
    SLOW_BURN_THRESHOLD,
    FleetBurnRateReportV1,
    SliBurnAlertV1,
    WorkspaceSliRecordV1,
    evaluate_fleet_burn_rates,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_ENGINE_PATH = _REPO_ROOT / "fractalpus" / "telemetry_cells" / "slo_burn_rate_engine.py"
_INIT_PATH = _REPO_ROOT / "fractalpus" / "telemetry_cells" / "__init__.py"

_ETA_PATTERN = re.compile(r"\beta\b", re.IGNORECASE)
_TTE_PATTERN = re.compile(r"time[- ]to[- ]exhaustion", re.IGNORECASE)
_INVENTED_CAP_PATTERN = re.compile(
    r"\b(?:HARD_CAP_[A-Za-z0-9_]*|MAX_WORKERS|MAX_TABS|clamp_[A-Za-z0-9_]*_concurrency)\b"
)


def _assert_no_eta(text: str) -> None:
    assert _ETA_PATTERN.search(text) is None, f"Unexpected ETA text found in: {text!r}"
    assert _TTE_PATTERN.search(text) is None, (
        f"Unexpected time-to-exhaustion text found in: {text!r}"
    )


def _alerts_by_sli(report: FleetBurnRateReportV1) -> dict[str, SliBurnAlertV1]:
    alerts = report.alerts
    if isinstance(alerts, dict):
        return dict(alerts)
    return {alert.sli: alert for alert in alerts}


def test_module_constants_and_contract() -> None:
    assert FLEET_SLIS == (
        "ci_first_pass",
        "release_health",
        "auto_upgrade_convergence",
        "autopilot_liveness",
    )
    assert FAST_BURN_THRESHOLD == 14.4
    assert SLOW_BURN_THRESHOLD == 6.0
    for sli in FLEET_SLIS:
        assert sli in DEFAULT_SLO_TARGETS
        assert 0.0 < DEFAULT_SLO_TARGETS[sli] < 1.0


def test_empty_and_zero_sample_input_reports_no_data() -> None:
    empty_report = evaluate_fleet_burn_rates([])
    assert empty_report.overall_severity == "NO_DATA"
    assert empty_report.record_count == 0
    alerts = _alerts_by_sli(empty_report)
    assert tuple(alerts.keys()) == FLEET_SLIS or set(alerts.keys()) == set(FLEET_SLIS)
    for sli in FLEET_SLIS:
        assert alerts[sli].severity == "NO_DATA"
    _assert_no_eta(json.dumps(empty_report.to_dict()))
    _assert_no_eta(empty_report.render_markdown())

    zero_report = evaluate_fleet_burn_rates(
        [
            {"workspace": "ws-0", "sli": "ci_first_pass", "window": "1h", "total": 0, "bad": 0},
            WorkspaceSliRecordV1(
                workspace="ws-1",
                sli="release_health",
                window="6h",
                total=0,
                bad=0,
            ),
        ]
    )
    assert zero_report.overall_severity == "NO_DATA"
    zero_alerts = _alerts_by_sli(zero_report)
    for sli in FLEET_SLIS:
        assert zero_alerts[sli].severity == "NO_DATA"
    _assert_no_eta(json.dumps(zero_report.to_dict()))
    _assert_no_eta(zero_report.render_markdown())


def test_all_four_slis_healthy_within_budget() -> None:
    targets = {sli: 0.99 for sli in FLEET_SLIS}
    records: list[dict[str, Any]] = []
    for sli in FLEET_SLIS:
        records.append({"workspace": "ws-a", "sli": sli, "window": "1h", "total": 1000, "bad": 10})
        records.append({"workspace": "ws-a", "sli": sli, "window": "6h", "total": 1000, "bad": 10})
    report = evaluate_fleet_burn_rates(records, slo_targets=targets)
    assert report.overall_severity == "HEALTHY"
    alerts = _alerts_by_sli(report)
    assert set(FLEET_SLIS).issubset(alerts)
    for sli in FLEET_SLIS:
        assert alerts[sli].severity == "HEALTHY"
    _assert_no_eta(json.dumps(report.to_dict()))
    _assert_no_eta(report.render_markdown())


def test_fast_burn_critical_dual_window_and_single_1h_window() -> None:
    targets = {"ci_first_pass": 0.99}

    dual_report = evaluate_fleet_burn_rates(
        [
            {"workspace": "ws-a", "sli": "ci_first_pass", "window": "1h", "total": 1000, "bad": 200},
            {"workspace": "ws-a", "sli": "ci_first_pass", "window": "6h", "total": 1000, "bad": 180},
        ],
        slo_targets=targets,
    )
    dual_alerts = _alerts_by_sli(dual_report)
    assert dual_report.overall_severity == "CRITICAL"
    assert dual_alerts["ci_first_pass"].severity == "CRITICAL"
    _assert_no_eta(json.dumps(dual_report.to_dict()))
    _assert_no_eta(dual_report.render_markdown())

    single_report = evaluate_fleet_burn_rates(
        [
            {"workspace": "ws-a", "sli": "ci_first_pass", "window": "1h", "total": 1000, "bad": 200},
        ],
        slo_targets=targets,
    )
    single_alerts = _alerts_by_sli(single_report)
    assert single_report.overall_severity == "CRITICAL"
    assert single_alerts["ci_first_pass"].severity == "CRITICAL"


def test_exact_fast_burn_boundary_precision() -> None:
    targets = {"ci_first_pass": 0.99}

    at_threshold = evaluate_fleet_burn_rates(
        [
            {"workspace": "ws-b", "sli": "ci_first_pass", "window": "1h", "total": 1000, "bad": 144},
            {"workspace": "ws-b", "sli": "ci_first_pass", "window": "6h", "total": 1000, "bad": 144},
        ],
        slo_targets=targets,
    )
    at_alert = _alerts_by_sli(at_threshold)["ci_first_pass"]
    assert at_alert.severity == "WARNING"
    assert at_alert.severity != "CRITICAL"
    assert at_threshold.overall_severity == "WARNING"

    above_threshold = evaluate_fleet_burn_rates(
        [
            {"workspace": "ws-b", "sli": "ci_first_pass", "window": "1h", "total": 1000, "bad": 145},
            {"workspace": "ws-b", "sli": "ci_first_pass", "window": "6h", "total": 1000, "bad": 145},
        ],
        slo_targets=targets,
    )
    above_alert = _alerts_by_sli(above_threshold)["ci_first_pass"]
    assert above_alert.severity == "CRITICAL"
    assert above_threshold.overall_severity == "CRITICAL"


def test_exact_slow_burn_boundary_precision() -> None:
    targets = {"release_health": 0.99}

    at_threshold = evaluate_fleet_burn_rates(
        [
            {"workspace": "ws-c", "sli": "release_health", "window": "1h", "total": 1000, "bad": 60},
            {"workspace": "ws-c", "sli": "release_health", "window": "6h", "total": 1000, "bad": 60},
        ],
        slo_targets=targets,
    )
    at_alert = _alerts_by_sli(at_threshold)["release_health"]
    assert at_alert.severity == "HEALTHY"
    assert at_alert.severity != "WARNING"
    assert at_threshold.overall_severity == "HEALTHY"

    above_threshold = evaluate_fleet_burn_rates(
        [
            {"workspace": "ws-c", "sli": "release_health", "window": "1h", "total": 1000, "bad": 61},
            {"workspace": "ws-c", "sli": "release_health", "window": "6h", "total": 1000, "bad": 61},
        ],
        slo_targets=targets,
    )
    above_alert = _alerts_by_sli(above_threshold)["release_health"]
    assert above_alert.severity == "WARNING"
    assert above_threshold.overall_severity == "WARNING"


def test_transient_1h_spike_with_calm_6h_is_warning_not_critical() -> None:
    targets = {"autopilot_liveness": 0.99}
    report = evaluate_fleet_burn_rates(
        [
            {
                "workspace": "ws-spike",
                "sli": "autopilot_liveness",
                "window": "1h",
                "total": 1000,
                "bad": 250,
            },
            {
                "workspace": "ws-spike",
                "sli": "autopilot_liveness",
                "window": "6h",
                "total": 1000,
                "bad": 20,
            },
        ],
        slo_targets=targets,
    )
    alert = _alerts_by_sli(report)["autopilot_liveness"]
    assert alert.severity == "WARNING"
    assert alert.severity != "CRITICAL"
    assert report.overall_severity == "WARNING"


def test_good_field_support_for_dict_and_dataclass() -> None:
    targets = {"ci_first_pass": 0.99, "release_health": 0.99}
    report = evaluate_fleet_burn_rates(
        [
            {"workspace": "ws-dict", "sli": "ci_first_pass", "window": "1h", "total": 1000, "good": 800},
            {"workspace": "ws-dict", "sli": "ci_first_pass", "window": "6h", "total": 1000, "good": 800},
            WorkspaceSliRecordV1(
                workspace="ws-dc",
                sli="release_health",
                window="1h",
                total=1000,
                good=920,
                bad=0,
            ),
            WorkspaceSliRecordV1(
                workspace="ws-dc",
                sli="release_health",
                window="6h",
                total=1000,
                good=920,
                bad=0,
            ),
        ],
        slo_targets=targets,
    )
    alerts = _alerts_by_sli(report)
    assert alerts["ci_first_pass"].severity == "CRITICAL"
    assert alerts["release_health"].severity == "WARNING"


def test_zero_error_budget_does_not_raise_zero_division() -> None:
    report = evaluate_fleet_burn_rates(
        [
            {
                "workspace": "ws-zero-budget",
                "sli": "ci_first_pass",
                "window": "1h",
                "total": 100,
                "bad": 1,
            },
            {
                "workspace": "ws-zero-budget",
                "sli": "release_health",
                "window": "1h",
                "total": 100,
                "bad": 0,
            },
        ],
        slo_targets={"ci_first_pass": 1.0, "release_health": 1.0},
    )
    alerts = _alerts_by_sli(report)
    assert alerts["ci_first_pass"].severity in {"CRITICAL", "WARNING", "HEALTHY"}
    assert alerts["release_health"].severity == "HEALTHY"
    _assert_no_eta(json.dumps(report.to_dict()))
    _assert_no_eta(report.render_markdown())


def test_custom_slo_targets_override_is_respected() -> None:
    records = [
        {
            "workspace": "ws-custom",
            "sli": "auto_upgrade_convergence",
            "window": "1h",
            "total": 1000,
            "bad": 50,
        },
        {
            "workspace": "ws-custom",
            "sli": "auto_upgrade_convergence",
            "window": "6h",
            "total": 1000,
            "bad": 50,
        },
    ]
    # With 0.90 target (budget=0.10), error_rate=0.05 -> burn_rate=0.5x (HEALTHY).
    relaxed = evaluate_fleet_burn_rates(records, slo_targets={"auto_upgrade_convergence": 0.90})
    assert _alerts_by_sli(relaxed)["auto_upgrade_convergence"].severity == "HEALTHY"

    # With 0.999 target (budget=0.001), error_rate=0.05 -> burn_rate=50x (CRITICAL).
    strict = evaluate_fleet_burn_rates(records, slo_targets={"auto_upgrade_convergence": 0.999})
    assert _alerts_by_sli(strict)["auto_upgrade_convergence"].severity == "CRITICAL"


def test_unknown_slis_and_invalid_windows_ignored_safely() -> None:
    report = evaluate_fleet_burn_rates(
        [
            {"workspace": "ws-u", "sli": "unknown_sli", "window": "1h", "total": 100, "bad": 100},
            {"workspace": "ws-u", "sli": "ci_first_pass", "window": "99d", "total": 100, "bad": 100},
            {"workspace": "ws-u", "sli": "ci_first_pass", "window": "1h", "total": 1000, "bad": 5},
        ],
        slo_targets={"ci_first_pass": 0.99},
    )
    alerts = _alerts_by_sli(report)
    assert set(FLEET_SLIS).issubset(alerts)
    assert alerts["ci_first_pass"].severity == "HEALTHY"
    assert report.overall_severity == "HEALTHY"


def test_performance_ten_thousand_dict_and_dataclass_records() -> None:
    n = 10_000
    sli_count = len(FLEET_SLIS)
    dict_records = [
        {
            "workspace": f"ws-{i}",
            "sli": FLEET_SLIS[i % sli_count],
            "window": "1h" if (i & 1) == 0 else "6h",
            "total": 100,
            "bad": 1 if (i % 50 == 0) else 0,
        }
        for i in range(n)
    ]
    dict_report = evaluate_fleet_burn_rates(dict_records)
    assert dict_report.record_count == n
    assert math.isfinite(dict_report.elapsed_ms)
    assert dict_report.elapsed_ms < 100.0
    _assert_no_eta(json.dumps(dict_report.to_dict()))
    _assert_no_eta(dict_report.render_markdown())

    dc_records = [
        WorkspaceSliRecordV1(
            workspace=f"ws-{i}",
            sli=FLEET_SLIS[i % sli_count],
            window="1h" if (i & 1) == 0 else "6h",
            total=100,
            bad=1 if (i % 50 == 0) else 0,
        )
        for i in range(n)
    ]
    dc_report = evaluate_fleet_burn_rates(dc_records)
    assert dc_report.record_count == n
    assert math.isfinite(dc_report.elapsed_ms)
    assert dc_report.elapsed_ms < 100.0


def test_source_hygiene_no_invented_caps_no_datetime_utc_and_init_parity() -> None:
    assert _INIT_PATH.is_file(), (
        f"Missing __init__.py at {_INIT_PATH}; telemetry_cells requires explicit __init__.py for wheel-packaging parity"
    )
    assert _ENGINE_PATH.is_file(), f"Missing engine module at {_ENGINE_PATH}"
    source = _ENGINE_PATH.read_text(encoding="utf-8")
    assert _INVENTED_CAP_PATTERN.search(source) is None
    assert ("from datetime import " + "UTC") not in source


def test_fleet_sla_aggregator_wiring() -> None:
    # Omitting slo_records preserves backward compatibility.
    plain = aggregate_fleet_sla(
        [
            {
                "repo": "repo-a",
                "p50_ms": 20.0,
                "p99_ms": 90.0,
                "ci_first_pass_green": 10,
                "ci_total_runs": 10,
            }
        ]
    )
    assert plain.slo_burn_report is None
    assert "slo_burn_report" not in plain.to_dict()
    assert "## Multi-Window SLO Burn Rate" not in plain.render_markdown()

    slo_records = [
        {"workspace": "ws-a", "sli": "ci_first_pass", "window": "1h", "total": 1000, "bad": 200},
        {"workspace": "ws-a", "sli": "ci_first_pass", "window": "6h", "total": 1000, "bad": 200},
    ]

    # Passing slo_records populates report, dict, and markdown with zero ETA text.
    wired = aggregate_fleet_sla(
        [
            {
                "repo": "repo-a",
                "p50_ms": 20.0,
                "p99_ms": 90.0,
                "ci_first_pass_green": 10,
                "ci_total_runs": 10,
            }
        ],
        slo_records=slo_records,
    )
    assert wired.slo_burn_report is not None
    wired_dict = wired.to_dict()
    assert "slo_burn_report" in wired_dict
    wired_md = wired.render_markdown()
    assert "## Multi-Window SLO Burn Rate" in wired_md
    _assert_no_eta(json.dumps(wired_dict))
    _assert_no_eta(wired_md)

    # Empty repos with slo_records still attaches slo_burn_report cleanly.
    empty_repos = aggregate_fleet_sla([], slo_records=slo_records)
    assert empty_repos.fleet_status == "NO_DATA"
    assert empty_repos.slo_burn_report is not None
    empty_dict = empty_repos.to_dict()
    assert "slo_burn_report" in empty_dict
    empty_md = empty_repos.render_markdown()
    assert "## Multi-Window SLO Burn Rate" in empty_md
    _assert_no_eta(json.dumps(empty_dict))
    _assert_no_eta(empty_md)
