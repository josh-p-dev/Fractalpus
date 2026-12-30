"""Docker/GPU isolated hardware-input seat runtime.

Runs disjoint, hardware-input-pure seat batches inside an ephemeral Docker
container without ever touching Desktop-1 or imposing hardcoded seat caps.
Dynamic seat capacity is computed strictly from live host RAM and CPU headroom.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fractalpus.vitals.common import windows_silent_subprocess_kwargs

logger = logging.getLogger(__name__)

CHROMIUM_LOCAL_DOWNLOAD_DIR = "/tmp/gh_downloads"
CHROMIUM_MOUNT_DOWNLOAD_DIR = "/downloads"
INCOMPLETE_DOWNLOAD_SUFFIXES: tuple[str, ...] = (".crdownload", ".part", ".tmp")
INCOMPLETE_DOWNLOAD_PREFIXES: tuple[str, ...] = (
    ".org.chromium.Chromium.",
    ".com.google.Chrome.",
    ".~",
)
_HTML_ERROR_MARKERS: tuple[str, ...] = (
    "<!doctype",
    "<html",
    "<head",
    "<body",
    "<title",
    "404 not found",
    "403 forbidden",
    "500 internal server error",
)


def is_incomplete_chromium_download(filename: str) -> bool:
    """Return True if *filename* looks like an in-progress Chromium temp download."""
    name = Path(filename).name
    if any(name.startswith(prefix) for prefix in INCOMPLETE_DOWNLOAD_PREFIXES):
        return True
    lower = name.lower()
    return any(lower.endswith(suffix) for suffix in INCOMPLETE_DOWNLOAD_SUFFIXES)


def verify_asset_magic_bytes(path: Path) -> dict[str, Any]:
    """Verify that *path* is a non-empty real asset and not an HTML error page."""
    target = Path(path)
    if not target.exists() or not target.is_file():
        return {
            "valid": False,
            "magic_verified": False,
            "detected_format": None,
            "size_bytes": 0,
            "reason": "file_missing",
        }
    size_bytes = target.stat().st_size
    if size_bytes <= 0:
        return {
            "valid": False,
            "magic_verified": False,
            "detected_format": None,
            "size_bytes": 0,
            "reason": "file_empty",
        }

    with target.open("rb") as fh:
        header = fh.read(512)

    text_head = header.decode("utf-8", errors="ignore").lstrip().lower()
    for marker in _HTML_ERROR_MARKERS:
        if marker in text_head[:256]:
            return {
                "valid": False,
                "magic_verified": False,
                "detected_format": "html",
                "size_bytes": size_bytes,
                "reason": f"html_error_page:{marker}",
            }

    detected: str | None = None
    if header.startswith(b"\xff\xd8\xff"):
        detected = "jpeg"
    elif header.startswith(b"\x89PNG\r\n\x1a\n"):
        detected = "png"
    elif header.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        detected = "zip"
    elif header.startswith(b"BLENDER"):
        detected = "blend"
    elif header.startswith((b"#?RADIANCE", b"#?RGBE")):
        detected = "hdr"
    elif header.startswith(b"\x76\x2f\x31\x01"):
        detected = "exr"
    elif header.startswith((b"GIF87a", b"GIF89a")):
        detected = "gif"
    elif header.startswith(b"RIFF") and len(header) >= 12 and header[8:12] == b"WEBP":
        detected = "webp"
    elif header.startswith(b"RIFF") and len(header) >= 12 and header[8:12] == b"WAVE":
        detected = "wav"
    elif len(header) >= 8 and header[4:8] == b"ftyp":
        detected = "mp4"
    elif header.startswith(b"glTF"):
        detected = "gltf"
    elif header.lstrip().startswith(b"{"):
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and "asset" in payload:
                detected = "gltf"
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            detected = None

    if detected is None:
        return {
            "valid": False,
            "magic_verified": False,
            "detected_format": None,
            "size_bytes": size_bytes,
            "reason": "unrecognized_magic_bytes",
        }
    return {
        "valid": True,
        "magic_verified": True,
        "detected_format": detected,
        "size_bytes": size_bytes,
        "reason": "ok",
    }


def build_chromium_atomic_download_mounts(host_download_dir: Path) -> list[str]:
    """Build Docker bind-mount spec targeting ``/downloads`` (never ``/tmp/gh_downloads``)."""
    return [f"{Path(host_download_dir)}:{CHROMIUM_MOUNT_DOWNLOAD_DIR}"]


def build_chromium_local_download_setup_script(
    local_dir: str = CHROMIUM_LOCAL_DOWNLOAD_DIR,
    mount_dir: str = CHROMIUM_MOUNT_DOWNLOAD_DIR,
) -> str:
    """Return a shell script configuring Chromium to download on Linux overlayfs/tmpfs."""
    q_local = shlex.quote(local_dir)
    q_mount = shlex.quote(mount_dir)
    return "\n".join(
        [
            "#!/usr/bin/env sh",
            "set -eu",
            f"mkdir -p {q_local} {q_mount}",
            "if [ -e /root/Downloads ] && [ ! -L /root/Downloads ]; then rm -rf /root/Downloads; fi",
            f"ln -sfn {q_local} /root/Downloads",
            "python3 - <<'PY'",
            "import json",
            "from pathlib import Path",
            f"local_dir = {local_dir!r}",
            "for prefs_path in (",
            "    Path('/root/.config/chromium/Default/Preferences'),",
            "    Path('/root/.config/google-chrome/Default/Preferences'),",
            "):",
            "    prefs_path.parent.mkdir(parents=True, exist_ok=True)",
            "    data = {}",
            "    if prefs_path.exists():",
            "        try:",
            "            data = json.loads(prefs_path.read_text(encoding='utf-8'))",
            "        except Exception:",
            "            data = {}",
            "    data.setdefault('download', {})",
            "    data['download']['default_directory'] = local_dir",
            "    data['download']['prompt_for_download'] = False",
            "    data.setdefault('savefile', {})",
            "    data['savefile']['default_directory'] = local_dir",
            "    prefs_path.write_text(json.dumps(data, indent=2), encoding='utf-8')",
            "PY",
        ]
    ) + "\n"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_copy_to_mount(src: Path, dst: Path) -> str:
    """Copy *src* to *dst* via temp file + ``os.replace``, falling back to SHA256-verified copy."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.parent / f".{dst.name}.{uuid.uuid4().hex[:8]}.tmp"
    src_sha = _sha256_file(src)
    try:
        shutil.copy2(src, tmp_dst)
        os.replace(tmp_dst, dst)
    except OSError:
        if tmp_dst.exists():
            try:
                tmp_dst.unlink()
            except OSError:
                pass
        shutil.copy2(src, dst)
    dst_sha = _sha256_file(dst)
    if dst_sha != src_sha:
        raise OSError(f"SHA256 mismatch after copying {src} to {dst}: {src_sha} != {dst_sha}")
    return dst_sha


def finalize_staged_downloads(
    staging_dir: Path,
    target_mount_dir: Path,
    *,
    baseline_names: set[str] | None = None,
    timeout_s: float = 30.0,
    poll_interval_s: float = 0.25,
) -> list[dict[str, Any]]:
    """Wait for staged downloads to stabilize, verify magic bytes, and copy to *target_mount_dir*."""
    staging = Path(staging_dir)
    target_dir = Path(target_mount_dir)
    baseline = set(baseline_names) if baseline_names is not None else set()
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    prev_sizes: dict[str, int] | None = None

    while True:
        entries = list(staging.iterdir()) if staging.exists() else []
        incomplete = [p for p in entries if p.is_file() and is_incomplete_chromium_download(p.name)]
        candidates = sorted(
            (
                p
                for p in entries
                if p.is_file()
                and p.name not in baseline
                and not is_incomplete_chromium_download(p.name)
            ),
            key=lambda p: p.name,
        )
        curr_sizes = {p.name: p.stat().st_size for p in candidates}
        if not incomplete and candidates and prev_sizes == curr_sizes and all(s > 0 for s in curr_sizes.values()):
            break
        if time.monotonic() >= deadline:
            break
        prev_sizes = curr_sizes
        time.sleep(max(0.01, float(poll_interval_s)))

    receipts: list[dict[str, Any]] = []
    target_dir.mkdir(parents=True, exist_ok=True)
    for src in candidates:
        check = verify_asset_magic_bytes(src)
        if not check["valid"]:
            logger.debug("Skipping invalid staged download %s: %s", src, check["reason"])
            continue
        dst = target_dir / src.name
        sha256 = _safe_copy_to_mount(src, dst)
        receipts.append(
            {
                "path": str(dst),
                "name": src.name,
                "size_bytes": check["size_bytes"],
                "sha256": sha256,
                "detected_format": check["detected_format"],
                "magic_verified": check["magic_verified"],
            }
        )
    return receipts


def compute_dynamic_seat_capacity(
    mem_available_bytes: int,
    cpu_count: int,
    per_seat_rss_mb: float = 24.0,
    reserve_ratio: float = 0.20,
    seats_per_vcpu: float = 8.0,
) -> dict[str, Any]:
    """Derive seat capacity strictly from live RAM/CPU headroom (zero hardcoded caps)."""
    safe_mem_bytes = max(0, int(mem_available_bytes))
    safe_cpu_count = max(1, int(cpu_count))
    safe_rss_mb = max(0.001, float(per_seat_rss_mb))
    safe_reserve = min(max(0.0, float(reserve_ratio)), 0.99)
    safe_seats_per_vcpu = max(0.001, float(seats_per_vcpu))

    usable_mem_bytes = int(safe_mem_bytes * (1.0 - safe_reserve))
    usable_mem_mb = usable_mem_bytes / (1024.0 * 1024.0)
    memory_bound_seats = int(usable_mem_mb // safe_rss_mb)
    cpu_bound_seats = int(safe_cpu_count * safe_seats_per_vcpu)
    recommended_seats = max(0, min(memory_bound_seats, cpu_bound_seats))

    limiting_factor = "memory" if memory_bound_seats <= cpu_bound_seats else "cpu"
    return {
        "mem_available_bytes": safe_mem_bytes,
        "usable_mem_bytes": usable_mem_bytes,
        "usable_mem_mb": round(usable_mem_mb, 2),
        "cpu_count": safe_cpu_count,
        "per_seat_rss_mb": safe_rss_mb,
        "reserve_ratio": safe_reserve,
        "seats_per_vcpu": safe_seats_per_vcpu,
        "memory_bound_seats": memory_bound_seats,
        "cpu_bound_seats": cpu_bound_seats,
        "recommended_seats": recommended_seats,
        "limiting_factor": limiting_factor,
    }


@dataclass(frozen=True)
class HostResourceTelemetry:
    """Snapshot of host Docker, CPU, memory, and GPU telemetry."""

    docker_version: str | None
    cpu_count: int
    mem_total_bytes: int
    mem_available_bytes: int
    gpu_available: bool
    gpu_details: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def get_host_cursor_pos() -> tuple[int, int] | None:
    """Return the host cursor ``(x, y)`` on Windows, or ``None`` on other OSes."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        class _POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        pt = _POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
    except (AttributeError, OSError, ValueError) as exc:
        logger.debug("Unable to read host cursor position: %s", exc)
        return None
    return None


def _detect_host_memory_bytes() -> tuple[int, int]:
    """Return ``(mem_total_bytes, mem_available_bytes)`` best-effort without extra deps."""
    if sys.platform == "win32":
        try:
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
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

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return (int(stat.ullTotalPhys), int(stat.ullAvailPhys))
        except (AttributeError, OSError, ValueError) as exc:
            logger.debug("GlobalMemoryStatusEx failed: %s", exc)
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        total_kb = 0
        avail_kb = 0
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                total_kb = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail_kb = int(line.split()[1])
        if total_kb > 0:
            return (total_kb * 1024, (avail_kb or total_kb) * 1024)
    return (0, 0)


def _probe_gpu() -> tuple[bool, str | None]:
    """Best-effort check for an accessible NVIDIA GPU via ``nvidia-smi``."""
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return (False, None)
    try:
        proc = subprocess.run(
            [nvidia_smi, "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return (True, proc.stdout.strip().splitlines()[0].strip())
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("nvidia-smi probe failed: %s", exc)
    return (False, None)


class DockerSeatRuntime:
    """Manages ephemeral Docker/GPU isolated hardware-input seat batches."""

    IMAGE_TAG: str = "fractalpus/ghost-seat:latest"
    CONTAINER_LABEL: str = "fractalpus.ghost_seat=true"
    DEFAULT_DOCKERFILE_DIR: Path = Path(__file__).resolve().parents[2] / "docker" / "ghost_seat"

    _REQUIRED_INPUT_METHODS: tuple[str, ...] = (
        "mouse_move",
        "mouse_click",
        "mouse_drag",
        "key_press",
    )

    def __init__(
        self,
        *,
        image_tag: str | None = None,
        dockerfile_dir: Path | str | None = None,
        docker_bin: str = "docker",
    ) -> None:
        self.image_tag = image_tag or self.IMAGE_TAG
        self.dockerfile_dir = (
            Path(dockerfile_dir) if dockerfile_dir is not None else self.DEFAULT_DOCKERFILE_DIR
        )
        self.docker_bin = docker_bin

    def _run_docker(
        self,
        args: list[str],
        *,
        timeout_s: float = 60.0,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.docker_bin, *args],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=check,
            **windows_silent_subprocess_kwargs(),
        )

    def _collect_telemetry(self) -> tuple[HostResourceTelemetry, bool, dict[str, Any]]:
        cpu_count = os.cpu_count() or 1
        mem_total, mem_avail = _detect_host_memory_bytes()
        gpu_available, gpu_details = _probe_gpu()
        docker_version: str | None = None
        docker_available = False
        docker_info: dict[str, Any] = {}

        try:
            proc = self._run_docker(["info", "--format", "{{json .}}"], timeout_s=15.0)
            if proc.returncode == 0 and proc.stdout.strip():
                docker_info = json.loads(proc.stdout)
                docker_available = True
                docker_version = str(docker_info.get("ServerVersion") or "") or None
                if docker_info.get("NCPU"):
                    cpu_count = max(1, int(docker_info["NCPU"]))
                if docker_info.get("MemTotal"):
                    docker_mem_total = int(docker_info["MemTotal"])
                    if mem_total <= 0:
                        mem_total = docker_mem_total
                    if mem_avail <= 0:
                        mem_avail = int(docker_mem_total * 0.5)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            logger.debug("Docker telemetry probe failed: %s", exc)
            docker_available = False

        telemetry = HostResourceTelemetry(
            docker_version=docker_version,
            cpu_count=cpu_count,
            mem_total_bytes=mem_total,
            mem_available_bytes=mem_avail,
            gpu_available=gpu_available,
            gpu_details=gpu_details,
        )
        return telemetry, docker_available, docker_info

    def _image_exists(self) -> bool:
        try:
            proc = self._run_docker(["image", "inspect", self.image_tag], timeout_s=15.0)
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("Docker image inspect failed: %s", exc)
            return False

    def probe(self) -> dict[str, Any]:
        """Probe Docker availability, image existence, GPU, cursor, and dynamic capacity."""
        telemetry, docker_available, _ = self._collect_telemetry()
        image_exists = self._image_exists() if docker_available else False
        capacity = compute_dynamic_seat_capacity(
            mem_available_bytes=telemetry.mem_available_bytes,
            cpu_count=telemetry.cpu_count,
        )
        return {
            "docker_available": docker_available,
            "image_tag": self.image_tag,
            "image_exists": image_exists,
            "container_label": self.CONTAINER_LABEL,
            "host_cursor_pos": get_host_cursor_pos(),
            "telemetry": telemetry.to_dict(),
            "dynamic_capacity": capacity,
        }

    def ensure_image(
        self,
        dockerfile_dir: Path | None = None,
        force_rebuild: bool = False,
    ) -> dict[str, Any]:
        """Build ``image_tag`` from ``dockerfile_dir`` if missing or ``force_rebuild=True``."""
        target_dir = Path(dockerfile_dir) if dockerfile_dir is not None else self.dockerfile_dir
        exists = self._image_exists()
        if exists and not force_rebuild:
            return {
                "image_tag": self.image_tag,
                "built": False,
                "dockerfile_dir": str(target_dir),
            }

        t0 = time.monotonic()
        proc = self._run_docker(
            ["build", "-t", self.image_tag, str(target_dir)],
            timeout_s=600.0,
            check=False,
        )
        elapsed_s = round(time.monotonic() - t0, 3)
        return {
            "image_tag": self.image_tag,
            "built": proc.returncode == 0,
            "returncode": proc.returncode,
            "elapsed_s": elapsed_s,
            "dockerfile_dir": str(target_dir),
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }

    def list_orphan_containers(self) -> list[str]:
        """Return names/IDs of any containers still carrying ``CONTAINER_LABEL``."""
        try:
            proc = self._run_docker(
                [
                    "ps",
                    "-a",
                    "--filter",
                    f"label={self.CONTAINER_LABEL}",
                    "--format",
                    "{{.Names}}",
                ],
                timeout_s=15.0,
            )
            if proc.returncode != 0:
                return []
            return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("Listing orphan Docker containers failed: %s", exc)
            return []

    def cleanup_orphans(self) -> int:
        """Force-remove any orphaned seat containers and return the count removed."""
        orphans = self.list_orphan_containers()
        removed = 0
        for name in orphans:
            try:
                proc = self._run_docker(["rm", "-f", name], timeout_s=15.0)
                if proc.returncode == 0:
                    removed += 1
            except (OSError, subprocess.SubprocessError) as exc:
                logger.debug("Failed to remove orphan container %s: %s", name, exc)
        return removed

    def stage_chromium_download_config(
        self,
        *,
        local_dir: str = CHROMIUM_LOCAL_DOWNLOAD_DIR,
        mount_dir: str = CHROMIUM_MOUNT_DOWNLOAD_DIR,
    ) -> dict[str, Any]:
        """Return the Chromium atomic local-download setup configuration and script."""
        return {
            "local_dir": local_dir,
            "mount_dir": mount_dir,
            "setup_script": build_chromium_local_download_setup_script(
                local_dir=local_dir,
                mount_dir=mount_dir,
            ),
        }

    def transfer_finalized_downloads(
        self,
        staging_dir: Path,
        target_mount_dir: Path,
        *,
        baseline_names: set[str] | None = None,
        timeout_s: float = 30.0,
        poll_interval_s: float = 0.25,
    ) -> list[dict[str, Any]]:
        """Finalize verified downloads from container staging into the host mount directory."""
        return finalize_staged_downloads(
            staging_dir,
            target_mount_dir,
            baseline_names=baseline_names,
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
        )

    def run_tier(
        self,
        seat_count: int,
        *,
        broker: Any | None = None,
        base_display: int = 100,
        width: int = 320,
        height: int = 240,
        timeout_s: float = 300.0,
        host_download_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Run an isolated hardware-input seat tier inside an ephemeral Docker container."""
        if int(seat_count) < 1:
            raise ValueError(f"seat_count must be >= 1, got {seat_count!r}")
        if int(base_display) < 2:
            raise PermissionError(
                f"Refusing base_display={base_display!r}: Desktop-1 isolation requires >= 2"
            )

        from fractalpus.ghost_hands.hardware_seat_broker import (
            HardwareSeatBroker,
            SeatPlane,
            validate_input_purity,
        )

        for method in self._REQUIRED_INPUT_METHODS:
            validate_input_purity(method)

        active_broker = broker if broker is not None else HardwareSeatBroker()
        leases = []
        container_name = f"fractalpus-ghost-seat-{uuid.uuid4().hex[:12]}"
        host_cursor_before = get_host_cursor_pos()
        container_payload: dict[str, Any] = {}
        proc_returncode = -1
        proc_stderr = ""
        t0 = time.monotonic()

        try:
            for offset in range(int(seat_count)):
                display_id = int(base_display) + offset
                lease = active_broker.acquire_seat(
                    SeatPlane.DOCKER_GPU_SEAT,
                    display_id=display_id,
                    isolated=True,
                )
                leases.append(lease)

            cmd = [
                "run",
                "--rm",
                "--name",
                container_name,
                "--label",
                self.CONTAINER_LABEL,
                "--shm-size=1g",
            ]
            if host_download_dir is not None:
                for mount_spec in build_chromium_atomic_download_mounts(host_download_dir):
                    cmd.extend(["-v", mount_spec])
            cmd.extend(
                [
                    self.image_tag,
                    "run-seats",
                    "--count",
                    str(int(seat_count)),
                    "--base-display",
                    str(int(base_display)),
                    "--width",
                    str(int(width)),
                    "--height",
                    str(int(height)),
                    "--json",
                ]
            )
            proc = self._run_docker(cmd, timeout_s=timeout_s, check=False)
            proc_returncode = proc.returncode
            proc_stderr = proc.stderr
            if proc.stdout.strip():
                try:
                    container_payload = json.loads(proc.stdout)
                except json.JSONDecodeError:
                    container_payload = {"raw_stdout": proc.stdout}
        finally:
            try:
                self._run_docker(["rm", "-f", container_name], timeout_s=15.0, check=False)
            except (OSError, subprocess.SubprocessError) as exc:
                logger.debug("Best-effort cleanup for %s failed: %s", container_name, exc)
            for lease in leases:
                active_broker.release_seat(lease.seat_id)

        elapsed_s = round(time.monotonic() - t0, 3)
        host_cursor_after = get_host_cursor_pos()
        desktop_1_cursor_steal = (
            host_cursor_before is not None
            and host_cursor_after is not None
            and host_cursor_before != host_cursor_after
        )

        # Publish world-state entries for seats into broker.
        seat_entries = container_payload.get("seats", []) if isinstance(container_payload, dict) else []
        published_count = 0
        for idx, lease in enumerate(leases):
            frame_hash = f"{container_name}-seat-{idx}"
            dirty_tiles: tuple[str, ...] = ()
            if idx < len(seat_entries) and isinstance(seat_entries[idx], dict):
                frame_hash = str(seat_entries[idx].get("frame_hash", frame_hash))
                raw_tiles = seat_entries[idx].get("dirty_tiles", ())
                dirty_tiles = tuple(str(t) for t in raw_tiles)
            active_broker.publish_world_state(
                lease.seat_id,
                plane=SeatPlane.DOCKER_GPU_SEAT,
                dirty_tiles=dirty_tiles,
                frame_hash=frame_hash,
            )
            published_count += 1

        telemetry, _, _ = self._collect_telemetry()
        observed_rss_mb = float(container_payload.get("per_seat_rss_mb_avg", 0.0) or 0.0)
        per_seat_rss_mb = observed_rss_mb if observed_rss_mb > 0.0 else 24.0
        dynamic_capacity = compute_dynamic_seat_capacity(
            mem_available_bytes=telemetry.mem_available_bytes,
            cpu_count=telemetry.cpu_count,
            per_seat_rss_mb=per_seat_rss_mb,
        )

        return {
            "seat_count": int(seat_count),
            "base_display": int(base_display),
            "width": int(width),
            "height": int(height),
            "container_name": container_name,
            "returncode": proc_returncode,
            "ok": proc_returncode == 0,
            "elapsed_s": elapsed_s,
            "host_cursor_before": host_cursor_before,
            "host_cursor_after": host_cursor_after,
            "desktop_1_cursor_steal": desktop_1_cursor_steal,
            "input_methods_verified": list(self._REQUIRED_INPUT_METHODS),
            "world_state_published": published_count,
            "per_seat_rss_mb_avg": observed_rss_mb,
            "dynamic_capacity": dynamic_capacity,
            "container_output": container_payload,
            "stderr": proc_stderr,
        }

    def run_benchmark(
        self,
        tiers: list[int] | tuple[int, ...] = (10, 50, 100),
        *,
        force_rebuild: bool = False,
        base_display: int = 100,
    ) -> dict[str, Any]:
        """Ensure image, run each tier, check for orphans, and return the full report."""
        image_result = self.ensure_image(force_rebuild=force_rebuild)
        tier_results: list[dict[str, Any]] = []
        for count in tiers:
            result = self.run_tier(int(count), base_display=base_display)
            tier_results.append(result)
        orphans = self.list_orphan_containers()
        return {
            "image": image_result,
            "tiers": tier_results,
            "orphan_containers": orphans,
            "clean": len(orphans) == 0,
            "all_ok": all(t.get("ok", False) for t in tier_results),
        }
