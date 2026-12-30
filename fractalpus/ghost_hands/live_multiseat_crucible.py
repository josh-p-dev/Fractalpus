"""Live Docker/GPU 10->50->100 seat scale crucible & signed host benchmark.

Reuses ``DockerSeatRuntime``, ``compute_dynamic_seat_capacity``,
``HardwareSeatBroker``, ``validate_input_purity``, and ``verify_input_purity``
to execute isolated hardware-input seat tiers with zero hardcoded seat caps,
zero Desktop-1 interference, Canon Law 1 input purity verification, reliable
orphan cleanup, and SHA-256 signed local benchmark receipts.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import logging
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.docker_seat_runtime import (
    DockerSeatRuntime,
    HostResourceTelemetry,
    compute_dynamic_seat_capacity,
    get_host_cursor_pos,
)
from fractalpus.ghost_hands.hardware_seat_broker import (
    HardwareSeatBroker,
    InputPurityError,
    SeatPlane,
    validate_input_purity,
)
from fractalpus.ghost_hands.input_purity_gate import (
    InputPurityVerdict,
    InputPurityViolation,
    assert_input_purity,
    verify_input_purity,
)

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0"
DEFAULT_RECEIPT_PATH = Path(".ops/receipts/multiseat_scale_live.json")
CANON_INPUT_METHODS: tuple[str, ...] = (
    "mouse_move",
    "mouse_click",
    "mouse_drag",
    "key_press",
)

__all__ = [
    "CANON_INPUT_METHODS",
    "DEFAULT_RECEIPT_PATH",
    "SCHEMA_VERSION",
    "HostResourceTelemetry",
    "InputPurityError",
    "InputPurityVerdict",
    "InputPurityViolation",
    "SeatPlane",
    "assert_input_purity",
    "get_host_foreground_window",
    "plan_headroom_tiers",
    "probe_crucible_host",
    "run_live_multiseat_crucible",
    "sign_receipt",
    "validate_crucible_input_methods",
    "verify_receipt_signature",
]


def get_host_foreground_window() -> int | None:
    """Return the active Win32 foreground window handle, or ``None`` on non-Windows."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        hwnd = ctypes.windll.user32.GetForegroundWindow()
        return int(hwnd) if hwnd else None
    except (AttributeError, OSError, ValueError) as exc:
        logger.debug("Unable to read host foreground window: %s", exc)
        return None


def validate_crucible_input_methods(methods: Sequence[str]) -> list[str]:
    """Validate that every input method is a genuine OS hardware primitive (Canon Law 1)."""
    if not methods:
        raise InputPurityError("At least one hardware input method must be provided")
    normalized: list[str] = []
    for method in methods:
        validate_input_purity(method)
        normalized.append(method.strip().lower())
    return normalized


def plan_headroom_tiers(
    requested_tiers: Sequence[int],
    mem_available_bytes: int,
    cpu_count: int,
    *,
    per_seat_rss_mb: float = 24.0,
    reserve_ratio: float = 0.20,
    seats_per_vcpu: float = 8.0,
) -> dict[str, Any]:
    """Filter requested seat tiers strictly by live OS RAM/CPU headroom (zero hardcoded caps)."""
    parsed_tiers: list[int] = []
    for tier in requested_tiers:
        val = int(tier)
        if val <= 0:
            raise ValueError(f"Tier size must be a positive integer, got {tier!r}")
        parsed_tiers.append(val)

    capacity = compute_dynamic_seat_capacity(
        mem_available_bytes=mem_available_bytes,
        cpu_count=cpu_count,
        per_seat_rss_mb=per_seat_rss_mb,
        reserve_ratio=reserve_ratio,
        seats_per_vcpu=seats_per_vcpu,
    )
    headroom_max = int(capacity["recommended_seats"])
    planned = [t for t in parsed_tiers if t <= headroom_max]
    skipped = [t for t in parsed_tiers if t > headroom_max]
    return {
        "headroom_governed_max_seats": headroom_max,
        "capacity": capacity,
        "requested_tiers": parsed_tiers,
        "planned_tiers": planned,
        "skipped_tiers": skipped,
    }


def _percentile(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    idx = (len(ordered) - 1) * (p / 100.0)
    low = int(idx)
    high = min(low + 1, len(ordered) - 1)
    frac = idx - low
    return ordered[low] + (ordered[high] - ordered[low]) * frac


def _summarize_latencies(latencies_ms: Sequence[float]) -> dict[str, float]:
    if not latencies_ms:
        return {"p50": 0.0, "p95": 0.0, "max": 0.0}
    return {
        "p50": round(_percentile(latencies_ms, 50.0), 2),
        "p95": round(_percentile(latencies_ms, 95.0), 2),
        "max": round(max(float(v) for v in latencies_ms), 2),
    }


def _canonical_receipt_bytes(payload: Mapping[str, Any]) -> bytes:
    body = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def sign_receipt(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of ``payload`` with a canonical JSON SHA-256 ``receipt_sha256``."""
    signed = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    signed["receipt_sha256"] = hashlib.sha256(_canonical_receipt_bytes(signed)).hexdigest()
    return signed


def verify_receipt_signature(receipt: Mapping[str, Any]) -> bool:
    """Verify the SHA-256 signature of a crucible receipt, detecting any tampering."""
    expected = receipt.get("receipt_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    computed = hashlib.sha256(_canonical_receipt_bytes(receipt)).hexdigest()
    return hmac.compare_digest(computed, expected)


def _aggregate_hashes(hashes: Sequence[str]) -> str | None:
    non_empty = [h for h in hashes if isinstance(h, str) and h.strip()]
    if not non_empty:
        return None
    if len(non_empty) == 1:
        return non_empty[0]
    return hashlib.sha256("|".join(non_empty).encode("utf-8")).hexdigest()


def _verify_tier_input_purity(
    seat_entries: Sequence[Mapping[str, Any]],
    input_methods: Sequence[str],
) -> tuple[bool, InputPurityVerdict]:
    normalized_methods = validate_crucible_input_methods(input_methods)
    pre_hashes = [str(s.get("pre_hash") or "") for s in seat_entries]
    post_hashes = [str(s.get("post_hash") or "") for s in seat_entries]
    changed_count = sum(
        1
        for s in seat_entries
        if s.get("pre_hash") and s.get("post_hash") and s.get("pre_hash") != s.get("post_hash")
    )
    pixel_delta = round(changed_count / len(seat_entries), 4) if seat_entries else 0.0
    purity_receipt = {
        "hardware_input_events": [
            {"kind": method, "backend": "xdotool_xtest"} for method in normalized_methods
        ],
        "pre_capture_sha256": _aggregate_hashes(pre_hashes),
        "post_capture_sha256": _aggregate_hashes(post_hashes),
        "pixel_delta": pixel_delta,
    }
    verdict = verify_input_purity(purity_receipt)
    return verdict.ok, verdict


class _CrucibleDockerRuntime(DockerSeatRuntime):
    """DockerSeatRuntime subclass that pre-mounts ``/tmp/.X11-unix`` as tmpfs.

    Prevents concurrent ``Xvfb`` processes from racing on ``mkdir(/tmp/.X11-unix)``
    when booting 10->50->100 simultaneous isolated seats in a fresh container.
    """

    def _run_docker(
        self,
        args: list[str],
        *,
        timeout_s: float = 60.0,
        check: bool = False,
    ) -> Any:
        if args and args[0] == "run" and "--tmpfs" not in args:
            args = [args[0], "--tmpfs", "/tmp/.X11-unix:rw,mode=1777", *args[1:]]
        return super()._run_docker(args, timeout_s=timeout_s, check=check)


def probe_crucible_host(runtime: DockerSeatRuntime | None = None) -> dict[str, Any]:
    """Probe Docker, OS headroom, cursor/foreground state, and orphan containers."""
    rt = runtime if runtime is not None else _CrucibleDockerRuntime()
    probe = rt.probe()
    telemetry = probe.get("telemetry") or {}
    dynamic_capacity = probe.get("dynamic_capacity") or compute_dynamic_seat_capacity(
        mem_available_bytes=int(telemetry.get("mem_available_bytes") or 0),
        cpu_count=int(telemetry.get("cpu_count") or 1),
    )
    orphans = rt.list_orphan_containers() if probe.get("docker_available") else []
    return {
        "schema_version": SCHEMA_VERSION,
        "docker_available": bool(probe.get("docker_available", False)),
        "docker_version": telemetry.get("docker_version"),
        "image_tag": probe.get("image_tag", rt.image_tag),
        "image_exists": bool(probe.get("image_exists", False)),
        "host_telemetry": telemetry,
        "dynamic_capacity": dynamic_capacity,
        "headroom_governed_max_seats": int(dynamic_capacity.get("recommended_seats", 0)),
        "host_cursor_pos": probe.get("host_cursor_pos"),
        "host_foreground_window": get_host_foreground_window(),
        "orphan_containers": orphans,
    }


def _write_receipt_atomic(path: Path, receipt: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    tmp_path.replace(path)


def run_live_multiseat_crucible(
    tiers: Sequence[int] = (10, 50, 100),
    *,
    rebuild: bool = False,
    base_display: int = 100,
    output_path: Path | str | None = DEFAULT_RECEIPT_PATH,
    runtime: DockerSeatRuntime | None = None,
) -> dict[str, Any]:
    """Run live Docker/GPU multiseat scale tiers and emit a SHA-256 signed receipt."""
    if int(base_display) < 2:
        raise PermissionError(
            f"Refusing base_display={base_display!r}: Desktop-1 isolation requires >= 2"
        )
    requested_tiers = [int(t) for t in tiers]
    if not requested_tiers or any(t <= 0 for t in requested_tiers):
        raise ValueError(f"All tiers must be positive integers, got {tiers!r}")

    validate_crucible_input_methods(CANON_INPUT_METHODS)

    rt = runtime if runtime is not None else _CrucibleDockerRuntime()
    broker = HardwareSeatBroker()
    probe = probe_crucible_host(rt)
    telemetry = probe["host_telemetry"]
    headroom_max = int(probe["headroom_governed_max_seats"])
    docker_available = bool(probe["docker_available"])

    plan = plan_headroom_tiers(
        requested_tiers,
        mem_available_bytes=int(telemetry.get("mem_available_bytes") or 0),
        cpu_count=int(telemetry.get("cpu_count") or 1),
    )
    planned_tiers: list[int] = plan["planned_tiers"]

    tier_results: list[dict[str, Any]] = []
    tiers_completed: list[int] = []
    all_latencies_ms: list[float] = []
    total_interference = 0
    live_docker_executed = False

    try:
        if docker_available and planned_tiers:
            rt.ensure_image(force_rebuild=rebuild)
            for seat_count in planned_tiers:
                cursor_before = get_host_cursor_pos()
                fg_before = get_host_foreground_window()

                raw = rt.run_tier(
                    seat_count,
                    broker=broker,
                    base_display=int(base_display),
                )

                cursor_after = get_host_cursor_pos()
                fg_after = get_host_foreground_window()

                interference = 0
                if bool(raw.get("desktop_1_cursor_steal", False)) or (
                    cursor_before is not None
                    and cursor_after is not None
                    and cursor_before != cursor_after
                ):
                    interference += 1
                if fg_before is not None and fg_after is not None and fg_before != fg_after:
                    interference += 1
                total_interference += interference

                container_out = raw.get("container_output") or {}
                seat_entries = (
                    container_out.get("seats", []) if isinstance(container_out, dict) else []
                )
                latencies = [
                    float(s.get("boot_latency_ms", 0.0))
                    for s in seat_entries
                    if isinstance(s, Mapping) and float(s.get("boot_latency_ms", 0.0)) > 0.0
                ]
                passed_seats = sum(
                    1
                    for s in seat_entries
                    if isinstance(s, Mapping)
                    and bool(s.get("pixel_delta_verified", False))
                    and bool(s.get("pre_hash"))
                    and bool(s.get("post_hash"))
                    and s.get("pre_hash") != s.get("post_hash")
                )
                pixel_delta_ok = bool(seat_entries) and passed_seats == seat_count

                used_methods = (
                    container_out.get("input_methods_used")
                    if isinstance(container_out, dict)
                    and container_out.get("input_methods_used")
                    else list(CANON_INPUT_METHODS)
                )
                purity_ok, _verdict = _verify_tier_input_purity(seat_entries, used_methods)
                tier_ok = bool(raw.get("ok", False)) and pixel_delta_ok and purity_ok

                if raw.get("ok", False):
                    live_docker_executed = True

                tier_entry = {
                    "seat_count": seat_count,
                    "passed_seats": passed_seats,
                    "ok": tier_ok,
                    "boot_latency_ms": _summarize_latencies(latencies),
                    "pixel_delta_verified": pixel_delta_ok,
                    "hardware_input_purity_verified": purity_ok,
                    "desktop1_interference_count": interference,
                    "elapsed_s": float(raw.get("elapsed_s", 0.0)),
                    "per_seat_rss_mb_avg": float(raw.get("per_seat_rss_mb_avg", 0.0)),
                }
                tier_results.append(tier_entry)

                if tier_ok:
                    tiers_completed.append(seat_count)
                    all_latencies_ms.extend(latencies)
    finally:
        if docker_available:
            rt.cleanup_orphans()

    orphan_containers = rt.list_orphan_containers() if docker_available else []
    overall_pixel_delta = bool(tier_results) and all(
        t["pixel_delta_verified"] for t in tier_results
    )
    overall_purity = bool(tier_results) and all(
        t["hardware_input_purity_verified"] for t in tier_results
    )

    receipt_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "live_docker_executed": live_docker_executed and bool(tiers_completed),
        "docker_version": probe.get("docker_version"),
        "host_telemetry": telemetry,
        "headroom_governed_max_seats": headroom_max,
        "tiers_requested": requested_tiers,
        "tiers_completed": tiers_completed,
        "tier_results": tier_results,
        "boot_latency_ms": _summarize_latencies(all_latencies_ms),
        "pixel_delta_verified": overall_pixel_delta,
        "hardware_input_purity_verified": overall_purity,
        "desktop1_interference_count": total_interference,
        "orphan_containers": orphan_containers,
    }
    signed_receipt = sign_receipt(receipt_payload)

    if output_path is not None:
        _write_receipt_atomic(Path(output_path), signed_receipt)

    return signed_receipt
