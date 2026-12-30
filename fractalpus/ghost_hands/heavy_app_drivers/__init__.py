"""Heavy application drivers for Ghost Hands (Browser/IDE)."""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

from .browser_ide_driver import (
    BrowserIdeWorkflowDriver,
    DeoptPolicy,
    probe_browser_ide_capability,
    validate_capture_path,
    validate_remote_target_url,
)


def discover_heavy_app_drivers() -> dict[str, Any]:
    """Run non-intrusive capability probes across all heavy application drivers."""
    return {
        "browser_ide": probe_browser_ide_capability(),
    }


def run_heavy_app_crucible_checks(
    drivers: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Run protocol-loopback crucible checks for the requested heavy app drivers."""
    selected = tuple(drivers) if drivers is not None else ("browser_ide",)
    results: list[dict[str, Any]] = []

    for driver_name in selected:
        started = time.perf_counter()
        capability: dict[str, Any] = {}
        details: dict[str, Any] = {}
        error: str | None = None
        ok = False
        try:
            if driver_name == "browser_ide":
                capability = probe_browser_ide_capability()
                policy = DeoptPolicy()
                driver = BrowserIdeWorkflowDriver(policy)
                empty_plan = driver.plan_workflow([])
                blocked_urls: list[str] = []
                for bad_url in ("file:///etc/passwd", "http://169.254.169.254/latest/meta-data/"):
                    try:
                        driver.plan_workflow([{"url": bad_url}])
                    except ValueError:
                        blocked_urls.append(bad_url)
                details = {
                    "empty_plan_count": empty_plan.get("count", 0),
                    "ssrf_blocked_count": len(blocked_urls),
                }
                ok = empty_plan.get("count", -1) == 0 and len(blocked_urls) == 2
            else:
                error = f"Unknown heavy app driver: {driver_name!r}"
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
            ok = False

        duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
        results.append(
            {
                "driver": driver_name,
                "ok": ok,
                "execution_mode": "protocol_loopback",
                "live_verified": False,
                "os_app_state_delta": False,
                "capability": capability,
                "details": details,
                "error": error,
                "duration_ms": duration_ms,
            }
        )

    return results


__all__ = [
    "BrowserIdeWorkflowDriver",
    "DeoptPolicy",
    "discover_heavy_app_drivers",
    "probe_browser_ide_capability",
    "run_heavy_app_crucible_checks",
    "validate_capture_path",
    "validate_remote_target_url",
]
