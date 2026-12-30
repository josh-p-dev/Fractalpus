"""Append-only live execution telemetry for Ghost Hands (#4624).

Pure Python 3.10+ standard library module. Records only verified live
executions (``is_live is True`` and non-mock/non-stub adapters) to
``.ops/ghost_hands_live_telemetry.jsonl`` with home-directory masking.
"""

from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TELEMETRY_REL_PATH = ".ops/ghost_hands_live_telemetry.jsonl"
TELEMETRY_SCHEMA_VERSION = "ghost_hands_live_telemetry.v1"

_SEGMENT_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_MOCK_SEGMENTS = frozenset(
    {
        "mock",
        "stub",
        "fake",
        "dummy",
        "noop",
        "synthetic",
        "simulated",
    }
)
_MOCK_SUBSTRINGS = (
    "dry_run",
    "dry-run",
    "plan_only",
    "plan-only",
    "no-op",
    "no_op",
    "test_adapter",
    "test-adapter",
)


def is_mock_or_stub_adapter(adapter: str | None) -> bool:
    """Return True if ``adapter`` is empty or names a mock/stub/non-live backend."""
    if not isinstance(adapter, str):
        return True
    norm = adapter.strip().lower()
    if not norm:
        return True
    for token in _MOCK_SUBSTRINGS:
        if token in norm:
            return True
    segments = [seg for seg in _SEGMENT_SPLIT_RE.split(norm) if seg]
    if not segments:
        return True
    for seg in segments:
        if seg in _MOCK_SEGMENTS:
            return True
    return False


def _home_prefixes() -> list[str]:
    try:
        home = str(Path.home())
    except (OSError, RuntimeError):
        return []
    if not home or len(home) < 3:
        return []
    prefixes = [home.rstrip("/\\")]
    posix = home.replace("\\", "/").rstrip("/")
    if posix not in prefixes:
        prefixes.append(posix)
    return prefixes


def _mask_home(value: str) -> str:
    """Mask local home-directory prefixes in strings with ``~``."""
    out = value
    for prefix in _home_prefixes():
        if not prefix:
            continue
        pattern = re.compile(re.escape(prefix), re.IGNORECASE if os.name == "nt" else 0)
        out = pattern.sub("~", out)
    return out


def _mask_value(value: Any) -> Any:
    if isinstance(value, str):
        return _mask_home(value)
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _mask_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_value(item) for item in value]
    return _mask_home(str(value))


def _sanitize_non_negative_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        if not math.isfinite(fval) or fval < 0.0:
            return None
        return round(fval, 3)
    return None


def _sanitize_non_negative_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return max(value, 0)
    if isinstance(value, float) and math.isfinite(value) and value >= 0.0:
        return int(value)
    return 0


def _empty_summary(*, exists: bool = False) -> dict[str, Any]:
    return {
        "path": TELEMETRY_REL_PATH,
        "exists": exists,
        "total_live_executions": 0,
        "apps_exercised": [],
        "surfaces": [],
        "avg_measured_hz": None,
        "total_duration_ms": 0.0,
        "tier_b_handoffs_total": 0,
        "last_execution_utc": None,
        "last_app": None,
        "rejected_non_live_lines": 0,
    }


def record_live_execution(
    repo_root: str | Path,
    *,
    app: str,
    surface: str,
    adapter: str,
    measured_hz: float | None = None,
    duration_ms: float | None = None,
    tier_b_handoffs: int = 0,
    is_live: bool = True,
    action: str = "",
    desktop_tier: str = "",
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a verified live Ghost Hands execution record to JSONL.

    Strictly rejects ``is_live is not True`` or mock/stub adapter names
    without writing anything to disk.
    """
    if is_live is not True:
        return {"recorded": False, "reason": "non_live_execution"}
    if is_mock_or_stub_adapter(adapter):
        return {"recorded": False, "reason": "mock_or_stub_adapter"}

    masked_detail = _mask_value(detail) if isinstance(detail, dict) else {}
    entry: dict[str, Any] = {
        "schema_version": TELEMETRY_SCHEMA_VERSION,
        "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "app": _mask_home(str(app)),
        "surface": _mask_home(str(surface)),
        "adapter": _mask_home(str(adapter)),
        "measured_hz": _sanitize_non_negative_float(measured_hz),
        "duration_ms": _sanitize_non_negative_float(duration_ms),
        "tier_b_handoffs": _sanitize_non_negative_int(tier_b_handoffs),
        "is_live": True,
        "action": _mask_home(str(action)),
        "desktop_tier": _mask_home(str(desktop_tier)),
        "detail": masked_detail,
    }

    target = Path(repo_root) / TELEMETRY_REL_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, separators=(",", ":"), sort_keys=False) + "\n"
    with target.open("a", encoding="utf-8") as fh:
        fh.write(line)

    return {"recorded": True, "path": TELEMETRY_REL_PATH, "entry": entry}


def read_live_telemetry_summary(
    repo_root: str | Path,
    *,
    max_bytes: int = 256 * 1024,
) -> dict[str, Any]:
    """Read and aggregate verified live Ghost Hands telemetry strictly read-only.

    Uses a bounded tail read, never fails if the file is missing, and skips
    (while counting) malformed, non-live, or mock/stub entries.
    """
    target = Path(repo_root) / TELEMETRY_REL_PATH
    try:
        with target.open("rb") as fh:
            st = os.fstat(fh.fileno())
            size = st.st_size
            truncated = False
            if max_bytes > 0 and size > max_bytes:
                fh.seek(size - max_bytes)
                raw = fh.read(max_bytes)
                truncated = True
            else:
                raw = fh.read()
    except FileNotFoundError:
        return _empty_summary(exists=False)
    except OSError:
        return _empty_summary(exists=False)

    if truncated:
        nl = raw.find(b"\n")
        if nl == -1:
            return _empty_summary(exists=True)
        raw = raw[nl + 1 :]

    total_live = 0
    rejected = 0
    apps: set[str] = set()
    surfaces: set[str] = set()
    hz_values: list[float] = []
    total_duration_ms = 0.0
    tier_b_handoffs_total = 0
    last_execution_utc: str | None = None
    last_app: str | None = None

    loads = json.loads
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            rejected += 1
            continue
        if not isinstance(rec, dict):
            rejected += 1
            continue
        if rec.get("is_live") is not True:
            rejected += 1
            continue
        if is_mock_or_stub_adapter(rec.get("adapter")):
            rejected += 1
            continue

        total_live += 1
        app_val = rec.get("app")
        app_str = app_val.strip() if isinstance(app_val, str) else ""
        if app_str:
            apps.add(app_str)
        surface_val = rec.get("surface")
        surface_str = surface_val.strip() if isinstance(surface_val, str) else ""
        if surface_str:
            surfaces.add(surface_str)

        hz_val = _sanitize_non_negative_float(rec.get("measured_hz"))
        if hz_val is not None:
            hz_values.append(hz_val)

        dur_val = _sanitize_non_negative_float(rec.get("duration_ms"))
        if dur_val is not None:
            total_duration_ms += dur_val

        tier_b_handoffs_total += _sanitize_non_negative_int(rec.get("tier_b_handoffs"))

        ts_val = rec.get("ts_utc")
        if isinstance(ts_val, str) and ts_val.strip():
            last_execution_utc = ts_val.strip()
        if app_str:
            last_app = app_str

    avg_hz = round(sum(hz_values) / len(hz_values), 3) if hz_values else None
    return {
        "path": TELEMETRY_REL_PATH,
        "exists": True,
        "total_live_executions": total_live,
        "apps_exercised": sorted(apps),
        "surfaces": sorted(surfaces),
        "avg_measured_hz": avg_hz,
        "total_duration_ms": round(total_duration_ms, 3),
        "tier_b_handoffs_total": tier_b_handoffs_total,
        "last_execution_utc": last_execution_utc,
        "last_app": last_app,
        "rejected_non_live_lines": rejected,
    }
