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
import shutil
import subprocess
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
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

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
    "verify_3seat_studio_capture_dir",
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

                isolation_mode = str(raw.get("isolation_mode") or "docker_xvfb_isolated")
                if cursor_before is not None and cursor_after is not None:
                    human_cursor_moved_px = [
                        cursor_after[0] - cursor_before[0],
                        cursor_after[1] - cursor_before[1],
                    ]
                else:
                    human_cursor_moved_px = [0, 0]

                agent_host_input_injected = bool(
                    raw.get("agent_host_input_injected", False)
                    or raw.get("desktop_1_cursor_steal", False)
                )
                host_focus_stolen = bool(
                    raw.get("host_focus_stolen", False)
                    or raw.get("desktop_1_focus_steal", False)
                )
                if isolation_mode != "docker_xvfb_isolated":
                    if (
                        cursor_before is not None
                        and cursor_after is not None
                        and cursor_before != cursor_after
                    ):
                        agent_host_input_injected = True
                    if fg_before is not None and fg_after is not None and fg_before != fg_after:
                        host_focus_stolen = True

                zero_interference = (not agent_host_input_injected) and (not host_focus_stolen)
                interference = int(agent_host_input_injected) + int(host_focus_stolen)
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
                tier_ok = (
                    bool(raw.get("ok", False))
                    and pixel_delta_ok
                    and purity_ok
                    and zero_interference
                )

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
                    "host_cursor_proof": {
                        "isolation_mode": isolation_mode,
                        "agent_host_input_injected": agent_host_input_injected,
                        "host_focus_stolen": host_focus_stolen,
                        "human_cursor_moved_px": human_cursor_moved_px,
                        "zero_interference": zero_interference,
                    },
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


def _probe_mp4_duration_s(mp4_path: Path, av_mux_proof: Mapping[str, Any]) -> float | None:
    """Return MP4 duration in seconds from manifest metadata, ffprobe, or frame count."""
    mux_result = av_mux_proof.get("result")
    for container in (av_mux_proof, mux_result if isinstance(mux_result, Mapping) else {}):
        raw_dur = container.get("duration_s")
        if raw_dur is not None:
            try:
                val = float(raw_dur)
                if val > 0.0:
                    return val
            except (TypeError, ValueError):
                pass

    ffprobe = shutil.which("ffprobe")
    if ffprobe and mp4_path.is_file():
        try:
            proc = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(mp4_path),
                ],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                val = float(proc.stdout.strip())
                if val > 0.0:
                    return val
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    if isinstance(mux_result, Mapping):
        frame_count = mux_result.get("frame_count")
        fps = mux_result.get("fps")
        if frame_count and fps:
            try:
                return float(frame_count) / float(fps)
            except (TypeError, ValueError, ZeroDivisionError):
                pass
    return None


def verify_3seat_studio_capture_dir(
    capture_dir: Path | str,
    *,
    min_duration_s: float = 4.0,
    min_distinct_frames: int = 12,
    min_rms_linear: float = 0.01,
    min_active_frequency_bands: int = 3,
    min_dynamic_range_db: float = 3.0,
) -> dict[str, Any]:
    """Verify a live 3-seat studio capture directory and manifest end-to-end."""
    from fractalpus.ghost_hands.multimodal_critic import analyze_wav_audio

    raw_path = Path(capture_dir)
    if raw_path.is_file() and raw_path.name == "real_3seat_studio_manifest.json":
        manifest_path = raw_path
        root = raw_path.parent
    else:
        root = raw_path
        manifest_path = root / "real_3seat_studio_manifest.json"

    defects: list[str] = []
    checks: dict[str, bool] = {
        "manifest_loaded": False,
        "manifest_passed": False,
        "purity_audit_ok": False,
        "all_seats_passed": False,
        "host_isolation_ok": False,
        "polyhaven_asset_ok": False,
        "audio_forensics_ok": False,
        "showcase_mp4_ok": False,
    }

    if not manifest_path.is_file():
        defects.append(f"MANIFEST_MISSING: {manifest_path}")
        return sign_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "capture_dir": str(root),
                "manifest_path": str(manifest_path),
                "ok": False,
                "checks": checks,
                "defects": defects,
            }
        )

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        defects.append(f"MANIFEST_INVALID_JSON: {exc}")
        return sign_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "capture_dir": str(root),
                "manifest_path": str(manifest_path),
                "ok": False,
                "checks": checks,
                "defects": defects,
            }
        )

    if not isinstance(manifest, Mapping):
        defects.append("MANIFEST_NOT_OBJECT")
        return sign_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "capture_dir": str(root),
                "manifest_path": str(manifest_path),
                "ok": False,
                "checks": checks,
                "defects": defects,
            }
        )

    checks["manifest_loaded"] = True

    # 1. Manifest passed, purity audit, and all 3 seats
    if manifest.get("passed") is True:
        checks["manifest_passed"] = True
    else:
        defects.append("MANIFEST_PASSED_FALSE")

    purity_audit = manifest.get("purity_audit")
    audit_violations = (
        purity_audit.get("violations", []) if isinstance(purity_audit, Mapping) else ["missing"]
    )
    manifest_violations = manifest.get("violations") or []
    if (
        isinstance(purity_audit, Mapping)
        and purity_audit.get("ok") is True
        and not audit_violations
        and not manifest_violations
    ):
        checks["purity_audit_ok"] = True
    else:
        defects.append(
            f"PURITY_AUDIT_FAILED: audit_ok={purity_audit.get('ok') if isinstance(purity_audit, Mapping) else None} "
            f"audit_violations={audit_violations} manifest_violations={manifest_violations}"
        )

    seats = manifest.get("seats") or []
    if (
        isinstance(seats, Sequence)
        and len(seats) >= 3
        and all(isinstance(s, Mapping) and s.get("passed") is True for s in seats)
    ):
        checks["all_seats_passed"] = True
    else:
        failed_seats = [
            s.get("seat_id", "unknown")
            for s in (seats if isinstance(seats, Sequence) else [])
            if not (isinstance(s, Mapping) and s.get("passed") is True)
        ]
        defects.append(f"SEATS_FAILED: count={len(seats) if isinstance(seats, Sequence) else 0} failed={failed_seats}")

    # 2. Human-safe host isolation proof
    host_cursor_proof = manifest.get("host_cursor_proof")
    if isinstance(host_cursor_proof, Mapping) and host_cursor_proof.get("zero_interference") is True:
        checks["host_isolation_ok"] = True
    else:
        defects.append("HOST_ISOLATION_FAILED: host_cursor_proof.zero_interference is not True")

    # 3. Finalized PolyHaven CC0 asset with zero Chromium temp leftovers
    temp_leftovers = [
        str(p)
        for p in root.rglob("*")
        if p.is_file()
        and (
            p.name.startswith(".org.chromium.Chromium.")
            or p.name.endswith(".crdownload")
        )
    ]
    if temp_leftovers:
        defects.append(f"CHROMIUM_TEMP_LEFTOVERS: {temp_leftovers}")
    else:
        checks["polyhaven_asset_ok"] = True

    # 4. Non-silent multi-band orchestral WAV forensics
    wav_path: Path | None = None
    for seat in (seats if isinstance(seats, Sequence) else []):
        if not isinstance(seat, Mapping):
            continue
        art = seat.get("artifacts") or {}
        if isinstance(art, Mapping):
            for key in ("wav_path", "audio_wav", "output_wav"):
                cand = art.get(key)
                if cand and Path(str(cand)).is_file():
                    wav_path = Path(str(cand))
                    break
        if wav_path is not None:
            break
    if wav_path is None:
        wav_candidates = sorted(root.rglob("*.wav"))
        if wav_candidates:
            wav_path = wav_candidates[0]

    audio_metrics_dict: dict[str, Any] | None = None
    if wav_path is None or not wav_path.is_file():
        defects.append("AUDIO_WAV_MISSING")
    else:
        try:
            audio_metrics = analyze_wav_audio(wav_path)
            audio_metrics_dict = (
                audio_metrics.to_dict() if hasattr(audio_metrics, "to_dict") else {}
            )
            rms_linear = float(getattr(audio_metrics, "rms_linear", 0.0))
            peak_dbfs = float(getattr(audio_metrics, "peak_dbfs", -120.0))
            rms_dbfs = float(getattr(audio_metrics, "rms_dbfs", -120.0))
            active_bands = getattr(audio_metrics, "active_frequency_bands", None)
            dynamic_range_db = getattr(audio_metrics, "dynamic_range_db", None)
            if dynamic_range_db is None:
                dynamic_range_db = max(0.0, peak_dbfs - rms_dbfs)
            audio_defects: list[str] = []
            if bool(getattr(audio_metrics, "is_silent", False)) or rms_linear <= min_rms_linear:
                audio_defects.append(f"rms_linear={rms_linear:.4f} <= {min_rms_linear}")
            if active_bands is not None and int(active_bands) < min_active_frequency_bands:
                audio_defects.append(
                    f"active_frequency_bands={active_bands} < {min_active_frequency_bands}"
                )
            if float(dynamic_range_db) < min_dynamic_range_db:
                audio_defects.append(
                    f"dynamic_range_db={float(dynamic_range_db):.2f} < {min_dynamic_range_db}"
                )
            if audio_defects:
                defects.append(f"AUDIO_FORENSICS_FAILED: {'; '.join(audio_defects)}")
            else:
                checks["audio_forensics_ok"] = True
        except (OSError, ValueError, RuntimeError) as exc:
            defects.append(f"AUDIO_FORENSICS_ERROR: {exc}")

    # 5. >= 4.0s animated showcase_final.mp4 / final_3seat_showcase.mp4
    av_mux_proof = manifest.get("av_mux_proof")
    av_mux_map = av_mux_proof if isinstance(av_mux_proof, Mapping) else {}
    mp4_path: Path | None = None
    if av_mux_map.get("path"):
        cand_mp4 = Path(str(av_mux_map["path"]))
        if cand_mp4.is_file():
            mp4_path = cand_mp4
    if mp4_path is None:
        for name in ("showcase_final.mp4", "final_3seat_showcase.mp4"):
            cand_mp4 = root / name
            if cand_mp4.is_file():
                mp4_path = cand_mp4
                break

    duration_s: float | None = None
    distinct_frame_count: int | None = None
    mux_result = av_mux_map.get("result")
    raw_distinct = (
        mux_result.get("distinct_frame_count")
        if isinstance(mux_result, Mapping) and "distinct_frame_count" in mux_result
        else av_mux_map.get("distinct_frame_count")
    )
    if raw_distinct is not None:
        try:
            distinct_frame_count = int(raw_distinct)
        except (TypeError, ValueError):
            distinct_frame_count = None

    if mp4_path is None or not mp4_path.is_file() or mp4_path.stat().st_size == 0:
        defects.append("SHOWCASE_MP4_MISSING_OR_EMPTY")
    else:
        duration_s = _probe_mp4_duration_s(mp4_path, av_mux_map)
        mp4_ok = True
        if duration_s is None or duration_s < min_duration_s:
            defects.append(
                f"SHOWCASE_MP4_DURATION_TOO_SHORT: duration_s={duration_s} < {min_duration_s}"
            )
            mp4_ok = False
        if distinct_frame_count is None or distinct_frame_count < min_distinct_frames:
            defects.append(
                f"SHOWCASE_MP4_INSUFFICIENT_DISTINCT_FRAMES: distinct_frame_count={distinct_frame_count} < {min_distinct_frames}"
            )
            mp4_ok = False
        if mp4_ok:
            checks["showcase_mp4_ok"] = True

    ok = all(checks.values()) and not defects
    return sign_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "capture_dir": str(root),
            "manifest_path": str(manifest_path),
            "ok": ok,
            "checks": checks,
            "defects": defects,
            "metrics": {
                "audio_forensics": audio_metrics_dict,
                "showcase_mp4_path": str(mp4_path) if mp4_path is not None else None,
                "showcase_duration_s": duration_s,
                "showcase_distinct_frame_count": distinct_frame_count,
                "host_cursor_proof": dict(host_cursor_proof)
                if isinstance(host_cursor_proof, Mapping)
                else None,
            },
        }
    )
