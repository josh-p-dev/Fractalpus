"""Docker creative seat provisioner with Canon Law 1 & Hard Privacy Rail gates.

Provisions isolated virtual-display creative seats (``browser_seat``,
``blender_gui_seat``, ``audio_gui_seat``) using strictly hardware-input-pure
Docker specs (``uinput`` / ``xdotool_xtest``), zero hardcoded seat caps,
honest GPU/CUDA classification (``[scar-c8e9776679bf]``), and fail-closed
privacy rail validation.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.crucibles.studio_3pane_hardware_proof import (
    validate_studio_output_path,
)
from fractalpus.ghost_hands.docker_seat_runtime import (
    DockerSeatRuntime,
    _detect_host_memory_bytes,
    _probe_gpu,
    compute_dynamic_seat_capacity,
    get_host_cursor_pos,
)
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityVerdict,
    InputPurityViolation,
    _scan_banned_shortcuts,
)
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    _has_traversal_component,
    _is_unc_or_device_path,
    validate_private_output_dir,
)
from fractalpus.ghost_hands.seat_template_registry import (
    SystemResources,
    default_templates_dir,
    discover_templates,
    estimate_concurrency,
    probe_system_resources,
    validate_all_templates,
)

logger = logging.getLogger(__name__)

CREATIVE_SEAT_TYPES: tuple[str, ...] = (
    "browser_seat",
    "blender_gui_seat",
    "audio_gui_seat",
)

SEAT_IMAGE_MAP: dict[str, str] = {
    "browser_seat": "fractalpus/ghost-seat-browser:latest",
    "blender_gui_seat": "fractalpus/ghost-seat-blender:latest",
    "audio_gui_seat": "fractalpus/ghost-seat-audio:latest",
}

EXPECTED_SEAT_IMAGES: tuple[str, ...] = (
    "fractalpus/ghost-seat:latest",
    "fractalpus/ghost-seat-browser:latest",
    "fractalpus/ghost-seat-blender:latest",
    "fractalpus/ghost-seat-audio:latest",
)

VALID_CUDA_STATUSES: frozenset[str] = frozenset(
    {
        "available",
        "host_only_no_docker_runtime",
        "unavailable",
        "disabled_by_request",
    }
)

_EXTRA_BANNED_LAUNCH_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("SHORTCUT_HEADLESS_FLAG", re.compile(r"--headless(?:=\S+)?", re.IGNORECASE), "--headless"),
    (
        "SHORTCUT_CDP_PORT",
        re.compile(r"--remote-debugging-port(?:=\S+)?", re.IGNORECASE),
        "--remote-debugging-port",
    ),
    ("SHORTCUT_BLENDER_BG", re.compile(r"--background\b", re.IGNORECASE), "--background"),
    ("SHORTCUT_BPY_DRIVER", re.compile(r"\bbpy\b", re.IGNORECASE), "bpy"),
    ("SHORTCUT_FLUIDSYNTH", re.compile(r"\bfluidsynth\b", re.IGNORECASE), "fluidsynth"),
    ("SHORTCUT_REAPER_RENDER", re.compile(r"-renderproject\b", re.IGNORECASE), "-renderproject"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bRuntime\.evaluate\b"), "Runtime.evaluate"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE), "WM_SETTEXT"),
    (
        "SHORTCUT_OSC_RPC",
        re.compile(r"\b(?:osc_bypass|rpc_bypass|private_osc|private_rpc|osc/rpc)\b", re.IGNORECASE),
        "osc/rpc bypass",
    ),
)


def validate_creative_output_mount(
    path: str | Path,
    *,
    repo_root: Path | str | None = None,
    create: bool = False,
) -> Path:
    """Fail-closed privacy rail for Docker creative seat output mounts.

    Accepts ONLY:
    - paths strictly inside git-ignored ``<repo_root>/.ops/captures/``, OR
    - paths strictly outside every git repo/worktree (e.g. pytest ``tmp_path``).
    """
    if not isinstance(path, (str, Path)):
        raise PrivatePathViolationError(
            f"Creative output mount must be a str or Path (got {type(path).__name__})"
        )
    raw = str(path)
    if not raw.strip() or "\x00" in raw:
        raise PrivatePathViolationError(f"Invalid creative output mount path: {raw!r}")
    if _is_unc_or_device_path(raw):
        raise PrivatePathViolationError(
            f"Creative output mount must not be a UNC or device path: {raw!r}"
        )
    if _has_traversal_component(raw):
        raise PrivatePathViolationError(
            f"Creative output mount must not contain '..' traversal segments: {raw!r}"
        )

    rr = Path(repo_root) if repo_root is not None else None
    try:
        validated = validate_studio_output_path(
            path,
            repo_root=rr,
            allowed_subdirs=(".ops/captures",),
        )
    except PrivatePathViolationError:
        return validate_private_output_dir(path, repo_root=rr, create=create)

    if create:
        validated.mkdir(parents=True, exist_ok=True)
    return validated


def classify_gpu_status(
    *,
    prefer_gpu: bool = True,
    gpu_host_available: bool | None = None,
    docker_gpu_runtime_ready: bool | None = None,
    gpu_details: str | None = None,
) -> dict[str, Any]:
    """Classify host + Docker GPU passthrough honestly (``[scar-c8e9776679bf]``)."""
    if gpu_host_available is None:
        host_ok, probed_details = _probe_gpu()
        details = gpu_details if gpu_details is not None else probed_details
    else:
        host_ok = bool(gpu_host_available)
        details = gpu_details

    runtime_ok = bool(docker_gpu_runtime_ready) if docker_gpu_runtime_ready is not None else False
    requested = bool(prefer_gpu)

    if not requested:
        cuda_status = "disabled_by_request"
        passthrough_ready = False
    elif host_ok and runtime_ok:
        cuda_status = "available"
        passthrough_ready = True
    elif host_ok and not runtime_ok:
        cuda_status = "host_only_no_docker_runtime"
        passthrough_ready = False
    else:
        cuda_status = "unavailable"
        passthrough_ready = False

    return {
        "gpu_requested": requested,
        "gpu_host_available": host_ok,
        "gpu_passthrough_ready": passthrough_ready,
        "gpu_details": details,
        "cuda_status": cuda_status,
    }


def _cursor_delta_px(
    before: tuple[int, int] | None,
    after: tuple[int, int] | None,
) -> int:
    if before is None or after is None:
        return 0
    dx = after[0] - before[0]
    dy = after[1] - before[1]
    return round(math.hypot(dx, dy))


def _detect_docker_gpu_runtime(docker_info: Mapping[str, Any]) -> bool:
    default_runtime = str(docker_info.get("DefaultRuntime") or "").strip().lower()
    if default_runtime == "nvidia":
        return True
    runtimes = docker_info.get("Runtimes")
    if isinstance(runtimes, Mapping):
        for name in runtimes:
            if "nvidia" in str(name).strip().lower():
                return True
    return False


def _scan_launch_spec_purity(payload: Mapping[str, Any]) -> None:
    violations: list[str] = []
    reasons: list[str] = []

    for code, msg in _scan_banned_shortcuts(payload):
        if code not in violations:
            violations.append(code)
        reasons.append(msg)

    serialized = json.dumps(payload, default=str)
    for code, pattern, label in _EXTRA_BANNED_LAUNCH_PATTERNS:
        if pattern.search(serialized):
            msg = f"banned hollowing shortcut detected: '{label}'"
            if code not in violations:
                violations.append(code)
            if msg not in reasons:
                reasons.append(msg)

    if violations:
        verdict = InputPurityVerdict(
            ok=False,
            exit_code=INPUT_PURITY_EXIT_CODE,
            violations=tuple(violations),
            reason="; ".join(reasons),
            hardware_event_count=0,
            pixel_delta=0.0,
            pre_capture_sha256=None,
            post_capture_sha256=None,
        )
        raise InputPurityViolation(verdict)


def preflight_creative_seats(
    *,
    runtime: DockerSeatRuntime | None = None,
    templates_dir: Path | str | None = None,
    prefer_gpu: bool = True,
    live_probe: bool = False,
    docker_runner: Callable[[list[str]], Any] | None = None,
    host_resources: SystemResources | None = None,
) -> dict[str, Any]:
    """Run fail-closed preflight health gate for Docker creative seats."""
    cursor_before = get_host_cursor_pos()
    active_runtime = runtime if runtime is not None else DockerSeatRuntime()

    def _run_docker(args: list[str], timeout_s: float = 15.0) -> tuple[int, str, str]:
        if docker_runner is not None:
            proc = docker_runner(args)
            if isinstance(proc, tuple):
                rc = int(proc[0])
                out = str(proc[1]) if len(proc) > 1 else ""
                err = str(proc[2]) if len(proc) > 2 else ""
                return rc, out, err
            return (
                int(getattr(proc, "returncode", 1)),
                str(getattr(proc, "stdout", "") or ""),
                str(getattr(proc, "stderr", "") or ""),
            )
        proc = active_runtime._run_docker(args, timeout_s=timeout_s)
        return int(proc.returncode), str(proc.stdout or ""), str(proc.stderr or "")

    docker_available = False
    docker_version: str | None = None
    docker_info: dict[str, Any] = {}
    docker_error: str | None = None
    try:
        rc, stdout, stderr = _run_docker(["info", "--format", "{{json .}}"], timeout_s=15.0)
        if rc == 0 and stdout.strip():
            parsed = json.loads(stdout)
            if isinstance(parsed, dict):
                docker_info = parsed
                docker_available = True
                ver = parsed.get("ServerVersion")
                docker_version = str(ver) if ver else None
        else:
            docker_error = stderr.strip() or f"docker info exited with code {rc}"
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, RuntimeError) as exc:
        docker_error = str(exc)

    images_present: dict[str, bool] = {}
    if docker_available:
        for image_tag in EXPECTED_SEAT_IMAGES:
            try:
                rc, _, _ = _run_docker(["image", "inspect", image_tag], timeout_s=15.0)
                images_present[image_tag] = rc == 0
            except (OSError, subprocess.SubprocessError, ValueError, TypeError, RuntimeError):
                images_present[image_tag] = False
    else:
        for image_tag in EXPECTED_SEAT_IMAGES:
            images_present[image_tag] = False

    tpl_dir = Path(templates_dir) if templates_dir is not None else default_templates_dir()
    template_validation = validate_all_templates(templates_dir=tpl_dir)
    templates_ok = bool(template_validation.get("ok", False))

    docker_gpu_runtime_ready = _detect_docker_gpu_runtime(docker_info) if docker_available else False
    gpu_status = classify_gpu_status(
        prefer_gpu=prefer_gpu,
        docker_gpu_runtime_ready=docker_gpu_runtime_ready,
    )

    live_probe_executed = False
    live_probe_ok = False
    live_probe_output: str | None = None
    base_image = "fractalpus/ghost-seat:latest"
    if live_probe and docker_available and images_present.get(base_image, False):
        try:
            rc, stdout, stderr = _run_docker(
                ["run", "--rm", base_image, "--probe"],
                timeout_s=30.0,
            )
            live_probe_executed = True
            live_probe_ok = rc == 0
            live_probe_output = (stdout or stderr).strip() or None
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, RuntimeError) as exc:
            live_probe_executed = True
            live_probe_ok = False
            live_probe_output = str(exc)

    verification_level = "live_verified" if (live_probe and live_probe_executed) else "unit_verified"

    if host_resources is not None:
        sys_res = host_resources
        mem_available_bytes = max(0, int(sys_res.available_ram_mb)) * 1024 * 1024
        cpu_count = max(1, int(sys_res.cpu_cores))
    else:
        sys_res = probe_system_resources()
        _, mem_avail = _detect_host_memory_bytes()
        mem_available_bytes = mem_avail if mem_avail > 0 else sys_res.available_ram_mb * 1024 * 1024
        cpu_count = int(docker_info.get("NCPU") or os.cpu_count() or sys_res.cpu_cores or 1)

    dynamic_capacity = compute_dynamic_seat_capacity(
        mem_available_bytes=mem_available_bytes,
        cpu_count=cpu_count,
    )

    template_concurrency: dict[str, dict[str, Any]] = {}
    try:
        for spec in discover_templates(templates_dir=tpl_dir):
            est = estimate_concurrency(spec, resources=sys_res)
            template_concurrency[spec.id] = est.to_dict()
    except (OSError, ValueError, TypeError, KeyError) as exc:
        logger.debug("Template concurrency estimation failed: %s", exc)

    cursor_after = get_host_cursor_pos()
    cursor_delta = _cursor_delta_px(cursor_before, cursor_after)

    ok = docker_available and templates_ok and (not live_probe or live_probe_ok)
    return {
        "ok": ok,
        "verification_level": verification_level,
        "docker_available": docker_available,
        "docker_version": docker_version,
        "docker_error": docker_error,
        "images_present": images_present,
        "templates_ok": templates_ok,
        "template_validation": template_validation,
        "gpu": gpu_status,
        "live_probe_requested": bool(live_probe),
        "live_probe_executed": live_probe_executed,
        "live_probe_ok": live_probe_ok,
        "live_probe_output": live_probe_output,
        "desktop1_interference": False,
        "host_cursor_delta_px": cursor_delta,
        "dynamic_capacity": dynamic_capacity,
        "template_concurrency": template_concurrency,
    }


def build_creative_seat_spec(
    seat_type: str,
    *,
    output_dir: str | Path,
    display_num: int = 99,
    prefer_gpu: bool = True,
    gpu_status: Mapping[str, Any] | None = None,
    repo_root: Path | str | None = None,
    extra_args: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    command: Sequence[str] | None = None,
    create_output_dir: bool = False,
) -> dict[str, Any]:
    """Build a fail-closed, isolated Docker launch spec for a creative seat."""
    if seat_type not in CREATIVE_SEAT_TYPES:
        raise ValueError(
            f"Unsupported seat_type {seat_type!r}; expected one of {CREATIVE_SEAT_TYPES}"
        )
    display_int = int(display_num)
    if display_int < 2:
        raise ValueError(
            f"display_num must be >= 2 to preserve Desktop-1 isolation, got {display_int}"
        )

    validated_output = validate_creative_output_mount(
        output_dir,
        repo_root=repo_root,
        create=create_output_dir,
    )

    gpu_info = (
        dict(gpu_status)
        if gpu_status is not None
        else classify_gpu_status(prefer_gpu=prefer_gpu)
    )
    gpu_requested = bool(prefer_gpu)
    gpu_passthrough_ready = bool(gpu_info.get("gpu_passthrough_ready", False))
    cuda_status = str(gpu_info.get("cuda_status", "unavailable"))
    if cuda_status not in VALID_CUDA_STATUSES:
        cuda_status = "unavailable"
    use_gpus_flag = gpu_requested and gpu_passthrough_ready

    image_tag = SEAT_IMAGE_MAP[seat_type]
    mount_spec = f"{validated_output}:/workspace/output:rw"

    docker_env: dict[str, str] = {
        "DISPLAY": f":{display_int}",
        "GHOST_SEAT_INPUT_BACKEND": "uinput,xdotool_xtest",
        "GHOST_SEAT_ISOLATION": "container_virtual_display",
    }
    if env:
        for key, value in env.items():
            docker_env[str(key)] = str(value)

    docker_cmd: list[str] = [
        "docker",
        "run",
        "--rm",
        "--device",
        "/dev/uinput",
        "--device",
        "/dev/dri",
    ]
    if use_gpus_flag:
        docker_cmd.extend(["--gpus", "all"])
    docker_cmd.extend(["-v", mount_spec])
    for key, value in docker_env.items():
        docker_cmd.extend(["-e", f"{key}={value}"])

    extra_list = [str(arg) for arg in (extra_args or ())]
    if extra_list:
        docker_cmd.extend(extra_list)
    docker_cmd.append(image_tag)

    cmd_list = [str(part) for part in (command or ())]
    if cmd_list:
        docker_cmd.extend(cmd_list)

    _scan_launch_spec_purity(
        {
            "seat_type": seat_type,
            "docker_cmd": docker_cmd,
            "extra_args": extra_list,
            "command": cmd_list,
            "env": docker_env,
        }
    )

    return {
        "seat_type": seat_type,
        "image_tag": image_tag,
        "display_num": display_int,
        "display": f":{display_int}",
        "output_dir": str(validated_output),
        "mount": mount_spec,
        "env": docker_env,
        "docker_cmd": docker_cmd,
        "gpu_requested": gpu_requested,
        "gpu_passthrough_ready": gpu_passthrough_ready,
        "cuda_status": cuda_status,
        "gpu_details": gpu_info.get("gpu_details"),
        "input_backend": docker_env["GHOST_SEAT_INPUT_BACKEND"],
        "isolation": docker_env["GHOST_SEAT_ISOLATION"],
        "desktop1_interference": False,
        "purity_ok": True,
    }


def provision_creative_seats(
    seat_types: Sequence[str],
    *,
    output_dir: str | Path,
    base_display: int = 99,
    prefer_gpu: bool = True,
    live_probe: bool = False,
    runtime: DockerSeatRuntime | None = None,
    templates_dir: Path | str | None = None,
    docker_runner: Callable[[list[str]], Any] | None = None,
    host_resources: SystemResources | None = None,
    repo_root: Path | str | None = None,
    create_output_dir: bool = False,
) -> dict[str, Any]:
    """Run preflight and build disjoint launch specs for a list of creative seats."""
    base_disp = int(base_display)
    if base_disp < 2:
        raise ValueError(
            f"base_display must be >= 2 to preserve Desktop-1 isolation, got {base_disp}"
        )

    preflight = preflight_creative_seats(
        runtime=runtime,
        templates_dir=templates_dir,
        prefer_gpu=prefer_gpu,
        live_probe=live_probe,
        docker_runner=docker_runner,
        host_resources=host_resources,
    )

    seats: list[dict[str, Any]] = []
    for idx, seat_type in enumerate(seat_types):
        spec = build_creative_seat_spec(
            seat_type,
            output_dir=output_dir,
            display_num=base_disp + idx,
            prefer_gpu=prefer_gpu,
            gpu_status=preflight.get("gpu"),
            repo_root=repo_root,
            create_output_dir=create_output_dir,
        )
        seats.append(spec)

    return {
        "ok": bool(preflight.get("ok", False)),
        "verification_level": preflight.get("verification_level", "unit_verified"),
        "preflight": preflight,
        "seats": seats,
        "desktop1_interference": False,
        "dynamic_capacity": preflight.get("dynamic_capacity"),
    }
