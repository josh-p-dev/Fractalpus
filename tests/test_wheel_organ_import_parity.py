"""Permanent CI smoke test for wheel/organ import parity and degraded-organ timestamps."""

from __future__ import annotations

import importlib
from datetime import datetime

from fractalpus.wheel_import_bridge import (
    ORGAN_IMPORT_PARITY_REGISTRY,
    audit_organ_import_parity,
    format_degraded_organ_last_seen,
)


def _assert_iso_utc(ts: str) -> None:
    assert isinstance(ts, str)
    assert ts
    assert ts.lower() != "unknown"
    parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None


def test_required_registered_organs_import_cleanly() -> None:
    for entry in ORGAN_IMPORT_PARITY_REGISTRY:
        if not entry.get("required", True):
            continue
        mod = importlib.import_module(entry["module"])
        attr = entry.get("attr")
        if attr is not None:
            assert hasattr(mod, attr), f"{entry['module']} missing {attr}"


def test_audit_organ_import_parity_passes_with_real_timestamps() -> None:
    report = audit_organ_import_parity()
    assert report["status"] == "pass"
    assert report["required_failures"] == []
    _assert_iso_utc(report["timestamp_utc"])
    for item in report["passed"]:
        _assert_iso_utc(item["last_seen"])
    for item in report["degraded"]:
        _assert_iso_utc(item["last_seen"])


def test_degraded_organ_last_seen_never_unknown() -> None:
    for raw in (None, "", "   ", "unknown", "UNKNOWN"):
        _assert_iso_utc(format_degraded_organ_last_seen(raw))
    assert format_degraded_organ_last_seen("2026-12-31T00:00:00Z") == "2026-12-31T00:00:00Z"


def test_missing_required_organ_reports_failure_with_real_last_seen() -> None:
    report = audit_organ_import_parity(
        [
            {
                "name": "missing_synthetic",
                "module": "fractalpus._nonexistent_organ_parity_sentinel",
                "attr": None,
                "required": True,
            }
        ]
    )
    assert report["status"] == "fail"
    assert len(report["required_failures"]) == 1
    _assert_iso_utc(report["required_failures"][0]["last_seen"])
