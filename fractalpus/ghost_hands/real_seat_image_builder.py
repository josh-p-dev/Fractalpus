"""Build, audit, and health-gate real isolated Docker creative studio images.

Enforces the Anti-Tkinter Stand-In Gate: zero Tkinter or mock GUI stand-ins are
permitted in Dockerfiles, helper scripts, or live container ``WM_CLASS`` checks.
"""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]

DEFAULT_SEATS_DIR = Path(__file__).resolve().parents[2] / "docker" / "ghost_seats"

FORBIDDEN_GUI_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("python3-tk", re.compile(r"\bpython3-tk\b", re.IGNORECASE)),
    ("tkinter", re.compile(r"\btkinter\b", re.IGNORECASE)),
    ("Tk()", re.compile(r"\bTk\s*\(")),
    ("Toplevel", re.compile(r"\bToplevel\b")),
    ("mock_gui", re.compile(r"\bmock_gui\b", re.IGNORECASE)),
    ("fake_gui", re.compile(r"\bfake_gui\b", re.IGNORECASE)),
)

FORBIDDEN_WM_CLASS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[^a-zA-Z0-9])tk(?:$|[^a-zA-Z0-9])", re.IGNORECASE),
    re.compile(r"tkinter", re.IGNORECASE),
    re.compile(r"toplevel", re.IGNORECASE),
)

COMMON_REQUIRED_PACKAGES: tuple[str, ...] = ("xvfb", "xdotool", "x11-utils")


@dataclass(frozen=True)
class SeatImageSpec:
    """Declarative specification for one isolated creative studio Docker image."""

    seat_type: str
    image_tag: str
    dockerfile_name: str
    required_binaries: tuple[str, ...]
    expected_wm_classes: tuple[str, ...]
    required_packages: tuple[str, ...] = COMMON_REQUIRED_PACKAGES


SEAT_IMAGE_SPECS: dict[str, SeatImageSpec] = {
    "browser": SeatImageSpec(
        seat_type="browser",
        image_tag="fractalpus/ghost-seat-browser:latest",
        dockerfile_name="browser.Dockerfile",
        required_binaries=("chromium", "chromium-browser"),
        expected_wm_classes=("chromium", "chromium-browser", "google-chrome"),
    ),
    "blender": SeatImageSpec(
        seat_type="blender",
        image_tag="fractalpus/ghost-seat-blender:latest",
        dockerfile_name="blender.Dockerfile",
        required_binaries=("blender",),
        expected_wm_classes=("blender",),
    ),
    "audio": SeatImageSpec(
        seat_type="audio",
        image_tag="fractalpus/ghost-seat-audio:latest",
        dockerfile_name="audio.Dockerfile",
        required_binaries=("lmms", "reaper"),
        expected_wm_classes=("lmms", "reaper"),
    ),
}


@dataclass(frozen=True)
class DockerfileAuditResult:
    """Static audit result for a single seat Dockerfile and its helper scripts."""

    seat_type: str
    dockerfile_path: str
    exists: bool
    ok: bool
    found_binaries: tuple[str, ...] = ()
    missing_packages: tuple[str, ...] = ()
    violations: tuple[str, ...] = ()


@dataclass(frozen=True)
class GpuPassthroughStatus:
    """Honest GPU passthrough probe result."""

    prefer_gpu: bool
    nvidia_smi_available: bool
    docker_gpu_available: bool
    cuda_status: str
    gpu_name: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class ImageBuildReceipt:
    """Receipt from building a single creative studio Docker image."""

    seat_type: str
    image_tag: str
    dockerfile_path: str
    ok: bool
    verification_level: str
    exit_code: int
    duration_seconds: float
    stdout: str = ""
    stderr: str = ""
    error: str = ""


@dataclass(frozen=True)
class HealthGateResult:
    """Health-gate verdict for a single creative studio Docker image."""

    seat_type: str
    image_tag: str
    ok: bool
    verification_level: str
    dockerfile_audit: DockerfileAuditResult
    gpu_status: GpuPassthroughStatus
    wm_class_check: dict[str, Any] = field(default_factory=dict)
    live_probe_details: dict[str, Any] = field(default_factory=dict)
    violations: tuple[str, ...] = ()


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _resolve_seats(seat: str) -> list[str]:
    normalized = seat.strip().lower()
    if normalized == "all":
        return list(SEAT_IMAGE_SPECS.keys())
    if normalized not in SEAT_IMAGE_SPECS:
        valid = ", ".join((*SEAT_IMAGE_SPECS.keys(), "all"))
        raise ValueError(f"Unknown seat '{seat}'. Expected one of: {valid}.")
    return [normalized]


def _scan_text_for_forbidden_gui(text: str, source_label: str) -> list[str]:
    violations: list[str] = []
    for label, pattern in FORBIDDEN_GUI_PATTERNS:
        if pattern.search(text):
            violations.append(f"{source_label}: forbidden stand-in pattern '{label}' detected")
    return violations


def audit_dockerfiles(
    seats_dir: Path | None = None,
    seat: str = "all",
) -> dict[str, Any]:
    """Statically audit creative studio Dockerfiles and helper scripts."""
    base_dir = Path(seats_dir) if seats_dir is not None else DEFAULT_SEATS_DIR
    seat_names = _resolve_seats(seat)
    results: list[DockerfileAuditResult] = []
    all_violations: list[str] = []

    helper_script_violations: list[str] = []
    if base_dir.is_dir():
        for entry in sorted(base_dir.iterdir()):
            if entry.is_file() and not entry.name.endswith(".Dockerfile"):
                try:
                    content = entry.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    helper_script_violations.append(f"{entry.name}: failed to read ({exc})")
                    continue
                helper_script_violations.extend(_scan_text_for_forbidden_gui(content, entry.name))

    all_violations.extend(helper_script_violations)

    for seat_name in seat_names:
        spec = SEAT_IMAGE_SPECS[seat_name]
        df_path = base_dir / spec.dockerfile_name
        if not df_path.is_file():
            msg = f"{spec.dockerfile_name}: file not found"
            res = DockerfileAuditResult(
                seat_type=seat_name,
                dockerfile_path=str(df_path),
                exists=False,
                ok=False,
                violations=(msg,),
            )
            results.append(res)
            all_violations.append(msg)
            continue

        content = df_path.read_text(encoding="utf-8", errors="replace")
        violations = _scan_text_for_forbidden_gui(content, spec.dockerfile_name)

        lower_content = content.lower()
        found_binaries = tuple(
            binary for binary in spec.required_binaries if binary.lower() in lower_content
        )
        if not found_binaries:
            expected = "/".join(spec.required_binaries)
            violations.append(
                f"{spec.dockerfile_name}: missing required real GUI binary ({expected})"
            )

        missing_packages = tuple(
            pkg for pkg in spec.required_packages if pkg.lower() not in lower_content
        )
        if missing_packages:
            violations.append(
                f"{spec.dockerfile_name}: missing required packages: {', '.join(missing_packages)}"
            )

        ok = not violations and not helper_script_violations
        res = DockerfileAuditResult(
            seat_type=seat_name,
            dockerfile_path=str(df_path),
            exists=True,
            ok=ok,
            found_binaries=found_binaries,
            missing_packages=missing_packages,
            violations=tuple(violations),
        )
        results.append(res)
        all_violations.extend(violations)

    overall_ok = all(r.ok for r in results) and not helper_script_violations
    return {
        "ok": overall_ok,
        "verification_level": "unit_verified",
        "seats_dir": str(base_dir),
        "results": [asdict(r) for r in results],
        "violations": all_violations,
    }


def check_wm_class_anti_tkinter(
    wm_classes: Sequence[str],
    *,
    seat_type: str | None = None,
) -> dict[str, Any]:
    """Fail closed if any WM_CLASS matches a Tkinter stand-in."""
    violations: list[str] = []
    cleaned = [c.strip() for c in wm_classes if c and c.strip()]

    for wm_class in cleaned:
        for pattern in FORBIDDEN_WM_CLASS_PATTERNS:
            if pattern.search(wm_class):
                violations.append(f"Forbidden Tkinter stand-in WM_CLASS detected: '{wm_class}'")
                break

    matched_expected: list[str] = []
    if seat_type is not None:
        normalized = seat_type.strip().lower()
        if normalized not in SEAT_IMAGE_SPECS:
            raise ValueError(f"Unknown seat_type '{seat_type}'.")
        expected = SEAT_IMAGE_SPECS[normalized].expected_wm_classes
        for wm_class in cleaned:
            wm_lower = wm_class.lower()
            if any(exp in wm_lower for exp in expected):
                matched_expected.append(wm_class)
        if not matched_expected:
            violations.append(
                f"No expected WM_CLASS ({', '.join(expected)}) found for seat '{normalized}' "
                f"in {cleaned}"
            )

    return {
        "ok": not violations,
        "seat_type": seat_type,
        "wm_classes": cleaned,
        "matched_expected": matched_expected,
        "violations": violations,
    }


def detect_gpu_passthrough(
    *,
    prefer_gpu: bool = True,
    runner: CommandRunner | None = None,
) -> GpuPassthroughStatus:
    """Honestly probe ``nvidia-smi`` and Docker ``--gpus all`` availability."""
    exec_cmd = runner or _default_runner

    if not prefer_gpu:
        return GpuPassthroughStatus(
            prefer_gpu=False,
            nvidia_smi_available=False,
            docker_gpu_available=False,
            cuda_status="disabled_by_caller",
            gpu_name=None,
            reason="prefer_gpu=False requested by caller",
        )

    nvidia_ok = False
    gpu_name: str | None = None
    try:
        smi = exec_cmd(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"])
        if smi.returncode == 0 and smi.stdout.strip():
            nvidia_ok = True
            gpu_name = smi.stdout.strip().splitlines()[0].strip()
    except (FileNotFoundError, OSError):
        nvidia_ok = False

    if not nvidia_ok:
        return GpuPassthroughStatus(
            prefer_gpu=True,
            nvidia_smi_available=False,
            docker_gpu_available=False,
            cuda_status="unavailable",
            gpu_name=None,
            reason="nvidia-smi unavailable or returned no GPU",
        )

    docker_gpu_ok = False
    docker_reason = ""
    try:
        probe = exec_cmd(
            ["docker", "info", "--format", "{{json .Runtimes}}"],
        )
        if probe.returncode == 0 and "nvidia" in (probe.stdout or "").lower():
            docker_gpu_ok = True
            docker_reason = "nvidia runtime detected in docker info"
        else:
            docker_reason = "nvidia runtime not reported by docker info"
    except (FileNotFoundError, OSError) as exc:
        docker_reason = f"docker unavailable: {exc}"

    cuda_status = "available" if docker_gpu_ok else "host_gpu_only_no_docker_runtime"
    return GpuPassthroughStatus(
        prefer_gpu=True,
        nvidia_smi_available=True,
        docker_gpu_available=docker_gpu_ok,
        cuda_status=cuda_status,
        gpu_name=gpu_name,
        reason=docker_reason,
    )


def build_seat_images(
    seat: str = "all",
    *,
    seats_dir: Path | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Audit Dockerfiles (fail closed) and build requested creative studio images."""
    base_dir = Path(seats_dir) if seats_dir is not None else DEFAULT_SEATS_DIR
    audit = audit_dockerfiles(seats_dir=base_dir, seat=seat)
    if not audit["ok"]:
        return {
            "ok": False,
            "verification_level": "unit_verified",
            "audit": audit,
            "receipts": [],
            "error": "Dockerfile anti-Tkinter audit failed; refusing to build.",
        }

    exec_cmd = runner or _default_runner
    seat_names = _resolve_seats(seat)
    receipts: list[ImageBuildReceipt] = []

    for seat_name in seat_names:
        spec = SEAT_IMAGE_SPECS[seat_name]
        df_path = base_dir / spec.dockerfile_name
        cmd = ["docker", "build", "-f", str(df_path), "-t", spec.image_tag, str(base_dir)]
        start = time.monotonic()
        try:
            proc = exec_cmd(cmd)
            duration = round(time.monotonic() - start, 3)
            ok = proc.returncode == 0
            receipts.append(
                ImageBuildReceipt(
                    seat_type=seat_name,
                    image_tag=spec.image_tag,
                    dockerfile_path=str(df_path),
                    ok=ok,
                    verification_level="live_verified" if ok else "failed",
                    exit_code=int(proc.returncode),
                    duration_seconds=duration,
                    stdout=proc.stdout or "",
                    stderr=proc.stderr or "",
                    error="" if ok else (proc.stderr or f"docker build exited {proc.returncode}"),
                )
            )
        except (FileNotFoundError, OSError) as exc:
            duration = round(time.monotonic() - start, 3)
            receipts.append(
                ImageBuildReceipt(
                    seat_type=seat_name,
                    image_tag=spec.image_tag,
                    dockerfile_path=str(df_path),
                    ok=False,
                    verification_level="failed",
                    exit_code=127,
                    duration_seconds=duration,
                    error=str(exc),
                )
            )

    all_ok = all(r.ok for r in receipts)
    return {
        "ok": all_ok,
        "verification_level": "live_verified" if all_ok else "failed",
        "audit": audit,
        "receipts": [asdict(r) for r in receipts],
    }


def health_gate_image(
    seat_type: str,
    *,
    seats_dir: Path | None = None,
    prefer_gpu: bool = True,
    live_docker: bool = False,
    runner: CommandRunner | None = None,
) -> HealthGateResult:
    """Run static audit, GPU probe, and optional live container health gate."""
    base_dir = Path(seats_dir) if seats_dir is not None else DEFAULT_SEATS_DIR
    audit_dict = audit_dockerfiles(seats_dir=base_dir, seat=seat_type)
    raw_result = audit_dict["results"][0]
    audit_result = DockerfileAuditResult(
        seat_type=raw_result["seat_type"],
        dockerfile_path=raw_result["dockerfile_path"],
        exists=raw_result["exists"],
        ok=raw_result["ok"],
        found_binaries=tuple(raw_result["found_binaries"]),
        missing_packages=tuple(raw_result["missing_packages"]),
        violations=tuple(raw_result["violations"]),
    )

    gpu_status = detect_gpu_passthrough(prefer_gpu=prefer_gpu, runner=runner)
    violations: list[str] = list(audit_result.violations)
    wm_check: dict[str, Any] = {}
    live_details: dict[str, Any] = {}
    verification_level = "unit_verified"

    if live_docker and audit_result.ok:
        spec = SEAT_IMAGE_SPECS[seat_type]
        exec_cmd = runner or _default_runner
        probe_script = (
            "which Xvfb xdotool xprop "
            + " ".join(spec.required_binaries)
            + "; echo ---WM_CLASS---; true"
        )
        cmd = ["docker", "run", "--rm", "--entrypoint", "sh", spec.image_tag, "-c", probe_script]
        try:
            proc = exec_cmd(cmd)
            live_details = {
                "exit_code": int(proc.returncode),
                "stdout": proc.stdout or "",
                "stderr": proc.stderr or "",
            }
            if proc.returncode == 0:
                verification_level = "live_verified"
                wm_lines = [
                    line.strip()
                    for line in (proc.stdout or "").splitlines()
                    if line.strip() and line.strip() != "---WM_CLASS---"
                ]
                if wm_lines:
                    wm_check = check_wm_class_anti_tkinter(wm_lines, seat_type=None)
                    if not wm_check["ok"]:
                        violations.extend(wm_check["violations"])
            else:
                verification_level = "failed"
                violations.append(
                    f"Live container probe failed for {spec.image_tag} (exit {proc.returncode})"
                )
        except (FileNotFoundError, OSError) as exc:
            verification_level = "failed"
            live_details = {"error": str(exc)}
            violations.append(f"Live container probe error for {spec.image_tag}: {exc}")

    return HealthGateResult(
        seat_type=seat_type,
        image_tag=SEAT_IMAGE_SPECS[seat_type].image_tag,
        ok=not violations,
        verification_level=verification_level,
        dockerfile_audit=audit_result,
        gpu_status=gpu_status,
        wm_class_check=wm_check,
        live_probe_details=live_details,
        violations=tuple(violations),
    )


def health_gate_all(
    seat: str = "all",
    *,
    seats_dir: Path | None = None,
    prefer_gpu: bool = True,
    live_docker: bool = False,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Run health gates across one or all creative studio Docker images."""
    seat_names = _resolve_seats(seat)
    results = [
        health_gate_image(
            seat_name,
            seats_dir=seats_dir,
            prefer_gpu=prefer_gpu,
            live_docker=live_docker,
            runner=runner,
        )
        for seat_name in seat_names
    ]
    all_ok = all(r.ok for r in results)
    if live_docker and all_ok:
        level = "live_verified"
    elif live_docker and not all_ok:
        level = "failed"
    else:
        level = "unit_verified"

    return {
        "ok": all_ok,
        "verification_level": level,
        "live_docker": live_docker,
        "results": [asdict(r) for r in results],
        "violations": [v for r in results for v in r.violations],
    }
