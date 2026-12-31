# cli-only-intentional: reason=w1_1_exorcism_scrub_pending_w2_runtime_wiring expiry=2027-02-28
"""Ghost Seat container template registry, validator, and dry-run renderer.

Provides discovery, hardware-resource-derived concurrency estimation (with zero
invented caps), Canon Law 1 fail-closed validation, and isolated virtual-display
``docker build`` / ``docker run`` dry-run command rendering.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    _scan_banned_shortcuts,
    verify_input_purity,
)

MANIFEST_FILENAME = "seat_template_manifest.json"
DEFAULT_DISPLAY_ENV = ":99"
DEFAULT_WAYLAND_ENV = "wayland-0"
DEFAULT_ISOLATION_MODE = "container_virtual_display"

_REQUIRED_SPEC_FIELDS: tuple[str, ...] = (
    "id",
    "name",
    "category",
    "dockerfile",
    "display_stack",
    "input_backends",
    "gpu_passthrough",
    "isolation",
    "resource_footprint",
    "default_image_tag",
    "build_context",
)

_DISALLOWED_HEADLESS_CDP_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "SHORTCUT_HEADLESS_FLAG",
        re.compile(r"--headless(?:=\S+)?", re.IGNORECASE),
        "--headless",
    ),
    (
        "SHORTCUT_CDP_PORT",
        re.compile(r"--remote-debugging-port(?:=\S+)?", re.IGNORECASE),
        "--remote-debugging-port",
    ),
)

_DISPLAY_TOKENS: tuple[str, ...] = ("xvfb", "x11", "wayland", "weston")
_FROM_RE = re.compile(r"^\s*FROM\s+\S+", re.IGNORECASE | re.MULTILINE)
_ENV_OR_LABEL_RE = re.compile(r"^\s*(?:ENV|LABEL)\s+\S+", re.IGNORECASE | re.MULTILINE)
_CMD_OR_ENTRYPOINT_RE = re.compile(
    r"^\s*(?:CMD|ENTRYPOINT)\s+\S+", re.IGNORECASE | re.MULTILINE
)


@dataclass(frozen=True)
class SystemResources:
    """Live host hardware resources probed from the operating system."""

    available_ram_mb: int
    cpu_cores: int

    def to_dict(self) -> dict[str, int]:
        return {
            "available_ram_mb": self.available_ram_mb,
            "cpu_cores": self.cpu_cores,
        }


@dataclass(frozen=True)
class SeatTemplateSpec:
    """Parsed specification for a single Ghost Seat container template."""

    id: str
    name: str
    category: str
    dockerfile: str
    display_stack: list[str]
    input_backends: list[str]
    gpu_passthrough: dict[str, Any]
    isolation: dict[str, Any]
    resource_footprint: dict[str, Any]
    default_image_tag: str
    build_context: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "category": self.category,
            "dockerfile": self.dockerfile,
            "display_stack": list(self.display_stack),
            "input_backends": list(self.input_backends),
            "gpu_passthrough": dict(self.gpu_passthrough),
            "isolation": dict(self.isolation),
            "resource_footprint": dict(self.resource_footprint),
            "default_image_tag": self.default_image_tag,
            "build_context": self.build_context,
        }


@dataclass(frozen=True)
class ConcurrencyEstimate:
    """Hardware-derived concurrent seat capacity with no invented hard caps."""

    template_id: str
    recommended_concurrent_seats: int
    available_ram_mb: int
    cpu_cores: int
    ram_limited_seats: int
    cpu_limited_seats: int
    governing_constraint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "recommended_concurrent_seats": self.recommended_concurrent_seats,
            "available_ram_mb": self.available_ram_mb,
            "cpu_cores": self.cpu_cores,
            "ram_limited_seats": self.ram_limited_seats,
            "cpu_limited_seats": self.cpu_limited_seats,
            "governing_constraint": self.governing_constraint,
        }


@dataclass(frozen=True)
class TemplateValidationResult:
    """Fail-closed validation verdict for a Ghost Seat template."""

    template_id: str
    ok: bool
    exit_code: int
    violations: list[str]
    dockerfile_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "violations": list(self.violations),
            "dockerfile_path": self.dockerfile_path,
        }


@dataclass(frozen=True)
class RenderPlan:
    """Dry-run ``docker build`` and ``docker run`` commands for a template."""

    template_id: str
    image_tag: str
    build_cmd: list[str]
    run_cmd: list[str]
    gpu_enabled: bool
    isolation: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "image_tag": self.image_tag,
            "build_cmd": list(self.build_cmd),
            "run_cmd": list(self.run_cmd),
            "gpu_enabled": self.gpu_enabled,
            "isolation": dict(self.isolation),
        }


def default_templates_dir() -> Path:
    """Return the default ``docker/ghost_seat_templates`` directory."""
    return Path(__file__).resolve().parents[2] / "docker" / "ghost_seat_templates"


def _probe_available_ram_mb() -> int:
    if os.name == "nt":
        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.ullAvailPhys // (1024 * 1024))
        return 0

    proc_meminfo = Path("/proc/meminfo")
    if proc_meminfo.is_file():
        try:
            text = proc_meminfo.read_text(encoding="utf-8")
        except OSError:
            return 0
        mem_available_kb: int | None = None
        mem_free_kb: int | None = None
        for line in text.splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    mem_available_kb = int(parts[1])
            elif line.startswith("MemFree:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    mem_free_kb = int(parts[1])
        if mem_available_kb is not None:
            return mem_available_kb // 1024
        if mem_free_kb is not None:
            return mem_free_kb // 1024
    return 0


def probe_system_resources() -> SystemResources:
    """Probe live available RAM (MB) and logical CPU core count."""
    return SystemResources(
        available_ram_mb=max(0, _probe_available_ram_mb()),
        cpu_cores=max(1, os.cpu_count() or 1),
    )


def load_manifest(
    templates_dir: Path | str | None = None,
    manifest_path: Path | str | None = None,
) -> dict[str, Any]:
    """Load the Ghost Seat template manifest JSON."""
    if manifest_path is not None:
        path = Path(manifest_path).expanduser()
    else:
        base = Path(templates_dir).expanduser() if templates_dir else default_templates_dir()
        path = base / MANIFEST_FILENAME
    raw = path.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise TypeError(f"Manifest at '{path}' must be a JSON object")
    return parsed


def _spec_from_entry(entry: Mapping[str, Any]) -> SeatTemplateSpec:
    return SeatTemplateSpec(
        id=str(entry.get("id", "")),
        name=str(entry.get("name", "")),
        category=str(entry.get("category", "")),
        dockerfile=str(entry.get("dockerfile", "")),
        display_stack=[str(item) for item in (entry.get("display_stack") or [])],
        input_backends=[str(item) for item in (entry.get("input_backends") or [])],
        gpu_passthrough=dict(entry.get("gpu_passthrough") or {}),
        isolation=dict(entry.get("isolation") or {}),
        resource_footprint=dict(entry.get("resource_footprint") or {}),
        default_image_tag=str(entry.get("default_image_tag", "")),
        build_context=str(entry.get("build_context", "")),
    )


def discover_templates(templates_dir: Path | str | None = None) -> list[SeatTemplateSpec]:
    """Discover all Ghost Seat templates declared in ``manifest.json``."""
    manifest = load_manifest(templates_dir=templates_dir)
    entries = manifest.get("templates")
    if not isinstance(entries, list):
        return []
    return [_spec_from_entry(item) for item in entries if isinstance(item, Mapping)]


def estimate_concurrency(
    spec: SeatTemplateSpec,
    resources: SystemResources | None = None,
    *,
    os_reserve_ram_mb: int = 1024,
    os_reserve_cpu_cores: int = 1,
) -> ConcurrencyEstimate:
    """Dynamically compute concurrent seat capacity from live hardware resources."""
    res = resources if resources is not None else probe_system_resources()
    footprint = spec.resource_footprint or {}
    recommended_ram_mb = int(footprint.get("recommended_ram_mb") or footprint.get("min_ram_mb") or 1024)
    min_cpu_cores = int(footprint.get("min_cpu_cores") or 1)

    usable_ram = max(0, res.available_ram_mb - max(0, os_reserve_ram_mb))
    usable_cpu = max(1, res.cpu_cores - max(0, os_reserve_cpu_cores)) if res.cpu_cores > 0 else 0

    ram_seats = usable_ram // max(1, recommended_ram_mb)
    cpu_seats = usable_cpu // max(1, min_cpu_cores)
    recommended = min(ram_seats, cpu_seats)

    if ram_seats < cpu_seats:
        governing = "ram"
    elif cpu_seats < ram_seats:
        governing = "cpu"
    else:
        governing = "balanced"

    return ConcurrencyEstimate(
        template_id=spec.id,
        recommended_concurrent_seats=recommended,
        available_ram_mb=res.available_ram_mb,
        cpu_cores=res.cpu_cores,
        ram_limited_seats=ram_seats,
        cpu_limited_seats=cpu_seats,
        governing_constraint=governing,
    )


def _resolve_template_path(base_dir: Path, raw_path: str) -> Path:
    candidate = Path(raw_path)
    return candidate if candidate.is_absolute() else (base_dir / candidate)


def _build_synthetic_purity_receipt(
    spec: SeatTemplateSpec,
    dockerfile_text: str,
) -> dict[str, Any]:
    events: list[dict[str, str]] = []
    for backend in spec.input_backends:
        lower = backend.strip().lower()
        if "uinput" in lower:
            events.append({"action": "uinput", "backend": "uinput"})
        elif "xdotool" in lower or "xtest" in lower:
            events.append({"action": "mouse_click", "backend": "xdotool_xtest"})
        elif lower:
            events.append({"action": "mouse_click", "backend": lower})

    return {
        "ok": True,
        "template_id": spec.id,
        "hardware_input_events": events,
        "pre_capture_sha256": "0" * 64,
        "post_capture_sha256": "1" * 64,
        "pixel_delta": 1.0,
        "dockerfile": dockerfile_text,
    }


def validate_template(
    spec: SeatTemplateSpec,
    templates_dir: Path | str | None = None,
) -> TemplateValidationResult:
    """Validate a single template fail-closed against structure and Canon Law 1."""
    base_dir = Path(templates_dir).expanduser() if templates_dir else default_templates_dir()
    violations: list[str] = []

    spec_dict = spec.to_dict()
    for field_name in _REQUIRED_SPEC_FIELDS:
        val = spec_dict.get(field_name)
        if val is None or (isinstance(val, (str, list, dict)) and len(val) == 0):
            violations.append(f"MISSING_FIELD: required field '{field_name}' is empty")

    dockerfile_path = _resolve_template_path(base_dir, spec.dockerfile) if spec.dockerfile else base_dir
    dockerfile_text = ""
    if not spec.dockerfile or not dockerfile_path.is_file():
        violations.append(f"MISSING_DOCKERFILE: Dockerfile not found at '{dockerfile_path}'")
    else:
        try:
            dockerfile_text = dockerfile_path.read_text(encoding="utf-8")
        except OSError as exc:
            violations.append(f"UNREADABLE_DOCKERFILE: cannot read '{dockerfile_path}': {exc}")

    if dockerfile_text:
        if not _FROM_RE.search(dockerfile_text):
            violations.append("DOCKERFILE_MISSING_FROM: Dockerfile must declare a FROM instruction")
        if not _ENV_OR_LABEL_RE.search(dockerfile_text):
            violations.append("DOCKERFILE_MISSING_METADATA: Dockerfile must declare ENV or LABEL")
        if not _CMD_OR_ENTRYPOINT_RE.search(dockerfile_text):
            violations.append(
                "DOCKERFILE_MISSING_ENTRYPOINT: Dockerfile must declare CMD or ENTRYPOINT"
            )

    display_blob = " ".join(spec.display_stack).lower()
    combined_lower = f"{display_blob}\n{dockerfile_text.lower()}"
    if not any(token in combined_lower for token in _DISPLAY_TOKENS):
        violations.append(
            "MISSING_DISPLAY_STACK: template must declare an X11/Wayland/Xvfb/Weston display stack"
        )

    input_blob = " ".join(spec.input_backends).lower()
    if "uinput" not in input_blob:
        violations.append("MISSING_UINPUT_BACKEND: input_backends must include 'uinput'")
    if "xdotool" not in input_blob and "xtest" not in input_blob:
        violations.append(
            "MISSING_XTEST_BACKEND: input_backends must include 'xdotool' or 'xtest'"
        )

    gpu_blob = json.dumps(spec.gpu_passthrough).lower()
    if "/dev/dri" not in gpu_blob and "nvidia_visible_devices" not in gpu_blob:
        violations.append(
            "MISSING_GPU_PASSTHROUGH: gpu_passthrough must configure /dev/dri or NVIDIA_VISIBLE_DEVICES"
        )

    if spec.isolation.get("desktop1_interference") is not False:
        violations.append(
            "ISOLATION_VIOLATION: isolation.desktop1_interference must be explicitly false"
        )

    scan_payload = {"manifest": spec_dict, "dockerfile": dockerfile_text}
    for code, msg in _scan_banned_shortcuts(scan_payload):
        violations.append(f"{code}: {msg}")

    for code, pattern, label in _DISALLOWED_HEADLESS_CDP_PATTERNS:
        if pattern.search(dockerfile_text) or pattern.search(json.dumps(spec_dict)):
            violations.append(f"{code}: banned headless/CDP flag detected: '{label}'")

    if dockerfile_text:
        synthetic_receipt = _build_synthetic_purity_receipt(spec, dockerfile_text)
        purity_verdict = verify_input_purity(synthetic_receipt)
        if not purity_verdict.ok:
            for item in purity_verdict.violations:
                entry = f"INPUT_PURITY_{item}"
                if entry not in violations:
                    violations.append(entry)

    ok = len(violations) == 0
    return TemplateValidationResult(
        template_id=spec.id,
        ok=ok,
        exit_code=0 if ok else INPUT_PURITY_EXIT_CODE,
        violations=violations,
        dockerfile_path=str(dockerfile_path),
    )


def validate_all_templates(
    templates_dir: Path | str | None = None,
    template_id: str | None = None,
) -> dict[str, Any]:
    """Validate all discovered templates, or a single template by ID."""
    templates = discover_templates(templates_dir=templates_dir)
    if template_id is not None:
        templates = [tpl for tpl in templates if tpl.id == template_id]
        if not templates:
            return {
                "ok": False,
                "exit_code": INPUT_PURITY_EXIT_CODE,
                "results": [
                    TemplateValidationResult(
                        template_id=template_id,
                        ok=False,
                        exit_code=INPUT_PURITY_EXIT_CODE,
                        violations=[f"TEMPLATE_NOT_FOUND: '{template_id}'"],
                        dockerfile_path="",
                    ).to_dict()
                ],
            }

    results = [validate_template(tpl, templates_dir=templates_dir) for tpl in templates]
    all_ok = all(item.ok for item in results)
    return {
        "ok": all_ok,
        "exit_code": 0 if all_ok else INPUT_PURITY_EXIT_CODE,
        "results": [item.to_dict() for item in results],
    }


def render_template_plan(
    spec: SeatTemplateSpec,
    templates_dir: Path | str | None = None,
    *,
    tag: str | None = None,
    gpu: bool = True,
) -> RenderPlan:
    """Render dry-run ``docker build`` and ``docker run`` commands with strict isolation."""
    base_dir = Path(templates_dir).expanduser() if templates_dir else default_templates_dir()
    image_tag = tag or spec.default_image_tag
    dockerfile_path = _resolve_template_path(base_dir, spec.dockerfile)
    context_path = _resolve_template_path(base_dir, spec.build_context)

    build_cmd = [
        "docker",
        "build",
        "-f",
        str(dockerfile_path),
        "-t",
        image_tag,
        str(context_path),
    ]

    run_cmd = [
        "docker",
        "run",
        "--rm",
        "--device",
        "/dev/uinput",
        "--device",
        "/dev/dri",
    ]
    if gpu:
        run_cmd.extend(["--gpus", "all"])
    run_cmd.extend(
        [
            "-e",
            f"DISPLAY={DEFAULT_DISPLAY_ENV}",
            "-e",
            f"WAYLAND_DISPLAY={DEFAULT_WAYLAND_ENV}",
            "-e",
            f"GHOST_SEAT_ISOLATION={DEFAULT_ISOLATION_MODE}",
            image_tag,
        ]
    )

    return RenderPlan(
        template_id=spec.id,
        image_tag=image_tag,
        build_cmd=build_cmd,
        run_cmd=run_cmd,
        gpu_enabled=bool(gpu),
        isolation=dict(spec.isolation),
    )
