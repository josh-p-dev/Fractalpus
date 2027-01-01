"""End-to-end proof harness for the Mission Control HUD & Control Room stream.

Pure Python stdlib, strictly read-only on ``.ops/``. Streams multiple Mission
Control frames, measures per-frame build+render latency against the budget,
verifies sidebar tentacle rollup visibility, and scans rendered non-verbose
output for raw UUIDs, internal jargon keys, and host-local paths.
"""

from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.hud.control_room_stream import (
    render_control_room_view,
    render_mission_control_frame,
    stream_mission_control_frames,
)
from fractalpus.hud.sidebar_tentacle_hud import (
    load_sidebar_tentacle_hud,
    render_sidebar_tentacle_hud,
)
from fractalpus.rsi.organism_hud import collect_organism_hud

SCHEMA_VERSION: str = "1.0"

_UUID_RE: re.Pattern[str] = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_JARGON_KEYS: tuple[str, ...] = (
    "cid=",
    "parent_cid=",
    "hdesk_name=",
    "budget_reservation_id=",
    "pre_dispatch_binding=",
)
_WINDOWS_PATH_RE: re.Pattern[str] = re.compile(r"\b[A-Za-z]:\\(?:[^\s\"'<>|]+)")
_POSIX_HOME_RE: re.Pattern[str] = re.compile(r"/(?:Users|home)/[^\s\"'<>|]+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return ordered[lo]
    frac = idx - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def _scan_text_for_leaks(text: str, *, label: str) -> list[str]:
    leaks: list[str] = []
    if not text:
        return leaks
    for match in _UUID_RE.finditer(text):
        leaks.append(f"{label}: raw_uuid={match.group(0)[:8]}...")
    lower = text.lower()
    for key in _JARGON_KEYS:
        if key in lower:
            leaks.append(f"{label}: jargon_key={key}")
    for match in _WINDOWS_PATH_RE.finditer(text):
        leaks.append(f"{label}: windows_path_detected")
        break
    for match in _POSIX_HOME_RE.finditer(text):
        leaks.append(f"{label}: posix_home_path_detected")
        break
    return leaks


def _detect_live_ops(root: Path) -> tuple[bool, bool]:
    """Return ``(live_ops_detected, has_pinned_bus_entries)`` strictly read-only."""
    bus_path = root / ".ops" / "bus_directory.json"
    if not bus_path.is_file():
        return False, False
    try:
        data = json.loads(bus_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False, False
    if not isinstance(data, dict):
        return False, False
    entries = data.get("entries")
    if isinstance(entries, dict):
        has_entries = len(entries) > 0
        has_pinned = any(
            isinstance(v, dict) and str(v.get("level", "")).strip().upper() in {"L0", "L1"}
            for v in entries.values()
        )
        return has_entries, has_pinned
    if isinstance(entries, list):
        has_entries = len(entries) > 0
        has_pinned = any(
            isinstance(v, dict) and str(v.get("level", "")).strip().upper() in {"L0", "L1"}
            for v in entries
        )
        return has_entries, has_pinned
    return False, False


def run_mission_control_hud_e2e_proof(
    repo_root: str | Path = ".",
    *,
    frame_count: int = 10,
    latency_budget_ms: float = 50.0,
    verbose: bool = False,
) -> dict[str, Any]:
    """Run the end-to-end Mission Control HUD proof and return a JSON receipt."""
    root = Path(repo_root)
    target_frames = max(1, int(frame_count))
    live_ops_detected, has_pinned_bus_entries = _detect_live_ops(root)

    # Exercise organism HUD collector (read-only) and record elapsed ms.
    hud_snapshot = collect_organism_hud(root)
    organism_hud_elapsed_ms = float(hud_snapshot.elapsed_ms)

    # Exercise sidebar tentacle HUD loader/renderer directly.
    direct_sidebar_hud = load_sidebar_tentacle_hud(root / ".ops")
    direct_sidebar_rendered = render_sidebar_tentacle_hud(direct_sidebar_hud)

    latencies_ms: list[float] = []
    frames_summary: list[dict[str, Any]] = []
    leaks: list[str] = []
    sidebar_rollups_visible = False

    streamer = stream_mission_control_frames(root, count=target_frames)
    for idx in range(target_frames):
        t0 = time.perf_counter()
        frame = next(streamer)
        rendered = render_mission_control_frame(frame)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        latencies_ms.append(elapsed_ms)

        sidebar_hud = frame.get("sidebar_hud") if isinstance(frame.get("sidebar_hud"), dict) else {}
        summary = sidebar_hud.get("summary") if isinstance(sidebar_hud.get("summary"), dict) else {}
        pinned_list = sidebar_hud.get("pinned_tentacles")
        pinned_count = int(summary.get("pinned_count", 0) or 0)
        child_count = int(summary.get("child_count", 0) or 0)

        if (isinstance(pinned_list, list) and len(pinned_list) > 0) or pinned_count > 0:
            if "[PIN " in rendered or "Pinned:" in rendered:
                sidebar_rollups_visible = True
        elif ("Sidebar Tentacle HUD" in rendered or "Pinned:" in rendered) and not has_pinned_bus_entries:
            sidebar_rollups_visible = True

        frames_summary.append(
            {
                "frame_index": int(frame.get("frame_index", idx)),
                "overall_badge": str(frame.get("overall_badge") or "running"),
                "latency_ms": elapsed_ms,
                "pinned_count": pinned_count,
                "child_count": child_count,
            }
        )

        if not verbose:
            leaks.extend(_scan_text_for_leaks(rendered, label=f"frame_{idx}"))

    control_room_view = render_control_room_view(root, verbose=verbose)
    if not verbose:
        leaks.extend(_scan_text_for_leaks(direct_sidebar_rendered, label="sidebar_hud"))
        leaks.extend(_scan_text_for_leaks(control_room_view, label="control_room_view"))

    p50_ms = round(_percentile(latencies_ms, 50.0), 3)
    p95_ms = round(_percentile(latencies_ms, 95.0), 3)
    max_ms = round(max(latencies_ms), 3) if latencies_ms else 0.0
    mean_ms = round(sum(latencies_ms) / len(latencies_ms), 3) if latencies_ms else 0.0
    budget = float(latency_budget_ms)

    passed = (
        p95_ms < budget
        and len(leaks) == 0
        and (not has_pinned_bus_entries or sidebar_rollups_visible)
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "passed": passed,
        "frame_count": len(frames_summary),
        "latency_ms": {
            "p50_ms": p50_ms,
            "p95_ms": p95_ms,
            "max_ms": max_ms,
            "mean_ms": mean_ms,
            "threshold_ms": budget,
        },
        "sidebar_rollups_visible": sidebar_rollups_visible,
        "jargon_leaks_count": len(leaks),
        "leaks": leaks,
        "frames_summary": frames_summary,
        "live_ops_detected": live_ops_detected,
        "organism_hud_elapsed_ms": organism_hud_elapsed_ms,
        "timestamp_utc": _utc_now_iso(),
    }


def format_mission_control_hud_proof_receipt(
    receipt: dict[str, Any],
    *,
    as_json: bool = False,
) -> str:
    """Format a Mission Control HUD e2e proof receipt as JSON or plain English."""
    if as_json:
        return json.dumps(receipt, indent=2)
    status = "PASS" if receipt.get("passed") else "FAIL"
    lat = receipt.get("latency_ms") if isinstance(receipt.get("latency_ms"), dict) else {}
    lines = [
        f"Mission Control HUD E2E Proof: [{status}]",
        f"  Frames streamed: {receipt.get('frame_count', 0)}",
        (
            f"  Latency: p50={lat.get('p50_ms', 0.0):.3f}ms "
            f"p95={lat.get('p95_ms', 0.0):.3f}ms "
            f"max={lat.get('max_ms', 0.0):.3f}ms "
            f"(budget < {lat.get('threshold_ms', 50.0):.1f}ms)"
        ),
        f"  Sidebar rollups visible: {receipt.get('sidebar_rollups_visible', False)}",
        f"  Jargon/UUID/path leaks: {receipt.get('jargon_leaks_count', 0)}",
        f"  Live .ops detected: {receipt.get('live_ops_detected', False)}",
        f"  Organism HUD elapsed: {receipt.get('organism_hud_elapsed_ms', 0.0):.3f}ms",
        f"  Timestamp (UTC): {receipt.get('timestamp_utc', '')}",
    ]
    leaks = receipt.get("leaks")
    if isinstance(leaks, list) and leaks:
        lines.append("  Leaks:")
        for item in leaks:
            lines.append(f"    - {item}")
    return "\n".join(lines)


__all__ = [
    "SCHEMA_VERSION",
    "format_mission_control_hud_proof_receipt",
    "run_mission_control_hud_e2e_proof",
]
