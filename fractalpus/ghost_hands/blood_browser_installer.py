"""Fail-closed installer, config loader, and runtime prober for Blood Browser.

Pure Python 3.10+ standard library module. Reuses ``fractalpus.ghost_hands.binary_installer``
primitives for allowlisted HTTPS downloads, dual-layer SHA-256 verification,
decompression-bomb-capped gzip extraction, and atomic receipt commits.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, astuple, dataclass
from datetime import datetime, timezone
import hmac
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from fractalpus.ghost_hands.binary_installer import (
    BinaryInstallerError,
    ChecksumVerificationError,
    UnsafeArchiveError,
    _default_fetch,
    _sha256_file,
    _write_json_atomic,
    default_install_dir,
    normalize_release_tag,
    parse_sha256sums,
    resolve_release_asset_urls,
    safe_extract_gzip_binary,
    validate_download_url,
    verify_sha256_bytes,
)

SCHEMA_VERSION = "1.0"

BLOOD_BROWSER_REPO = "context-dot-dev/blood-browser"
BLOOD_BROWSER_PINNED_VERSION = "v0.1.1"
BLOOD_BROWSER_PINNED_SHA256: dict[str, str] = {
    "linux-x64": "0456b8a9be60a4f03fc6be2628e568885d238a7a9d7c631fa8f5a024e8e0bf03",
    "linux-arm64": "68735ad734c40b1f287fbab69e0e225f20948fc62ed1cedff243294e7f8d53a8",
    "macos-arm64": "2d508b1d5e221196461ce174948debb32d02461e9aff038a359c37355ff5b34b",
    "NOTICES.txt": "c480c66433815ad4954c83dfebbade012eb7218411ef9c1e10c17c11bc947ba0",
}
BLOOD_BROWSER_ASSET_NAMES: dict[str, str] = {
    "linux-x64": "blood-browser-linux-x64.gz",
    "linux-arm64": "blood-browser-linux-arm64.gz",
    "macos-arm64": "blood-browser-macos-arm64.gz",
}
BLOOD_BROWSER_CHECKSUMS_ASSET = "SHA256SUMS"
BLOOD_BROWSER_RECEIPT_FILENAME = "blood_browser_install_receipt.json"

_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_VERSION_RE = re.compile(r"(v?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9_.-]+)?)")
_MIN_LINUX_GLIBC: tuple[int, int] = (2, 28)


def _resolve_default_linux_gz_fallback() -> Path | None:
    asset_name = BLOOD_BROWSER_ASSET_NAMES["linux-x64"]
    ops_root = (
        os.environ.get("FRACTALPUS_OPS_ROOT", "").strip()
        or os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    )
    if ops_root:
        return Path(ops_root) / "research" / "blood_browser" / "l2_b" / "dist_linux" / asset_name

    if sys.platform.startswith("win"):
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if not local_app_data:
            return None
        candidate = Path(local_app_data) / "fractalpus" / "cache" / "blood-browser" / asset_name
    else:
        xdg_cache_home = os.environ.get("XDG_CACHE_HOME", "").strip()
        cache_base = Path(xdg_cache_home) if xdg_cache_home else Path.home() / ".cache"
        candidate = cache_base / "fractalpus" / "blood-browser" / asset_name

    return candidate if candidate.is_file() else None

_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: tuple[tuple[Any, ...], "BloodBrowserRuntimeProbe"] | None = None


def _emit_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    provenance: str = "live_execution",
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.blood_browser_installer"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


@dataclass
class BloodBrowserConfig:
    """Runtime configuration for Blood Browser (default-ON)."""

    enabled: bool = True
    transport: str = "mcp_stdio"
    pinned_version: str = "v0.1.1"
    per_tab_ram_mb: float = 32.0
    allow_private_networks: bool = False
    unauthenticated_only: bool = True
    max_redirects: int = 5
    block_https_downgrade: bool = True
    affinity_ttl_sec: float = 3600.0
    probe_ttl_sec: float = 300.0
    docker_bridge_enabled: bool = True
    wsl2_bridge_enabled: bool = True
    wsl2_distro: str | None = None
    docker_image: str = "blood-bench-wsl2:local"
    fallback_tier: str = "chromium_tier2"


@dataclass(frozen=True)
class BloodBrowserRuntimeProbe:
    """Immutable result of probing for a runnable Blood Browser backend."""

    available: bool
    backend_kind: str
    command: tuple[str, ...]
    binary_path: str | None
    version: str | None
    reason: str
    probed_at_monotonic: float


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _extract_blood_browser_section(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    for key in ("ghost_hands", "ghost_hands"):
        section_parent = payload.get(key)
        if isinstance(section_parent, Mapping):
            section = section_parent.get("blood_browser")
            if isinstance(section, Mapping):
                return section
    return {}


def _resolve_repo_root(repo_root: str | Path | None) -> Path:
    if repo_root is not None:
        return Path(repo_root)
    cwd = Path.cwd()
    if (cwd / "fractalpus.config.json").is_file() or (cwd / ".ops" / "fractalpus.json").is_file():
        return cwd
    pkg_root = Path(__file__).resolve().parents[2]
    if (pkg_root / "fractalpus.config.json").is_file() or (
        pkg_root / ".ops" / "fractalpus.json"
    ).is_file():
        return pkg_root
    return cwd


def _is_env_truthy(name: str) -> bool:
    raw = os.environ.get(name, "")
    return raw.strip().lower() in _TRUTHY_ENV_VALUES


def load_blood_browser_config(repo_root: str | Path | None = None) -> BloodBrowserConfig:
    """Load ``BloodBrowserConfig`` from repo config + ``.ops/fractalpus.json`` + env."""
    root = _resolve_repo_root(repo_root)
    merged: dict[str, Any] = asdict(BloodBrowserConfig())

    for config_path in (
        root / "fractalpus.config.json",
        root / ".ops" / "fractalpus.json",
    ):
        section = _extract_blood_browser_section(_read_json_dict(config_path))
        for key, value in section.items():
            if key not in merged:
                continue
            merged[key] = value

    if _is_env_truthy("FRACTALPUS_BLOOD_BROWSER_DISABLED"):
        merged["enabled"] = False

    wsl2_distro_raw = merged.get("wsl2_distro")
    wsl2_distro = (
        str(wsl2_distro_raw).strip()
        if isinstance(wsl2_distro_raw, str) and wsl2_distro_raw.strip()
        else None
    )

    return BloodBrowserConfig(
        enabled=bool(merged["enabled"]),
        transport=str(merged["transport"]),
        pinned_version=str(merged["pinned_version"]),
        per_tab_ram_mb=float(merged["per_tab_ram_mb"]),
        allow_private_networks=bool(merged["allow_private_networks"]),
        unauthenticated_only=bool(merged["unauthenticated_only"]),
        max_redirects=int(merged["max_redirects"]),
        block_https_downgrade=bool(merged["block_https_downgrade"]),
        affinity_ttl_sec=float(merged["affinity_ttl_sec"]),
        probe_ttl_sec=float(merged["probe_ttl_sec"]),
        docker_bridge_enabled=bool(merged["docker_bridge_enabled"]),
        wsl2_bridge_enabled=bool(merged["wsl2_bridge_enabled"]),
        wsl2_distro=wsl2_distro,
        docker_image=str(merged["docker_image"]),
        fallback_tier=str(merged["fallback_tier"]),
    )


def build_docker_mcp_command(
    binary_dir: Path | str,
    *,
    docker_image: str = "blood-bench-wsl2:local",
    allow_private_networks: bool = False,
    add_host_gateway: bool = False,
    extra_args: Sequence[str] = (),
    container_name: str | None = None,
) -> tuple[str, ...]:
    """Build hardened ``docker run`` argv for Blood Browser MCP over stdio.

    Mounts ``binary_dir`` read-only at ``/opt/blood-browser:ro`` and never
    executes binaries out of ``noexec`` ``/tmp``.
    """
    resolved_dir = str(Path(binary_dir).resolve())
    cmd: list[str] = [
        "docker",
        "run",
        "-i",
        "--rm",
        "--read-only",
        "--cap-drop=ALL",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid",
        "-e",
        "HOME=/tmp/bb_home",
        "-e",
        "XDG_CACHE_HOME=/tmp/bb_cache",
    ]
    if container_name:
        cmd.extend(["--name", container_name])
    if add_host_gateway:
        cmd.append("--add-host=host.docker.internal:host-gateway")
    cmd.extend(
        [
            "-v",
            f"{resolved_dir}:/opt/blood-browser:ro",
            docker_image,
            "/opt/blood-browser/blood-browser",
            "mcp",
        ]
    )
    if allow_private_networks:
        cmd.append("--allow-private-networks")
    if extra_args:
        cmd.extend(str(arg) for arg in extra_args)
    return tuple(cmd)


def clear_runtime_probe_cache() -> None:
    """Invalidate the cached ``BloodBrowserRuntimeProbe`` entry."""
    global _PROBE_CACHE
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE = None


def _parse_version_output(stdout: str, stderr: str = "") -> str | None:
    combined = f"{stdout}\n{stderr}".strip()
    if not combined:
        return None
    match = _VERSION_RE.search(combined)
    if match is not None:
        return match.group(1)
    first_line = combined.splitlines()[0].strip()
    return first_line or None


def _run_probe_subprocess(
    argv: Sequence[str],
    *,
    timeout: float = 5.0,
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _check_linux_host_requirements() -> tuple[bool, str]:
    """Verify Linux CPU ISA floor (AVX2 on x86_64, ASIMDDP on arm64) and glibc >= 2.28."""
    arch = platform.machine().lower()
    libc_name, libc_ver = platform.libc_ver()
    if libc_name.lower() == "glibc" and libc_ver:
        parts = libc_ver.split(".")
        try:
            major = int(parts[0])
            minor = int(parts[1]) if len(parts) > 1 else 0
        except ValueError:
            major, minor = 0, 0
        if (major, minor) < _MIN_LINUX_GLIBC:
            return False, f"linux_glibc_too_old:{libc_ver}"

    cpuinfo_path = Path("/proc/cpuinfo")
    if cpuinfo_path.is_file():
        try:
            cpuinfo = cpuinfo_path.read_text(encoding="utf-8", errors="ignore").lower()
        except OSError:
            cpuinfo = ""
        if arch in {"x86_64", "amd64", "x64"} and cpuinfo:
            if not re.search(r"\bavx2\b", cpuinfo):
                return False, "linux_cpu_missing_avx2"
        elif arch in {"arm64", "aarch64"} and cpuinfo:
            if not re.search(r"\basimddp\b", cpuinfo):
                return False, "linux_cpu_missing_asimddp"

    return True, "ok"


def _probe_native_backend(now: float) -> BloodBrowserRuntimeProbe | None:
    candidates: list[str] = []
    env_bin = os.environ.get("FRACTALPUS_BLOOD_BROWSER_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)

    default_name = "blood-browser.exe" if sys.platform.startswith("win") else "blood-browser"
    default_candidate = default_install_dir() / default_name
    candidates.append(str(default_candidate))

    which_bin = shutil.which("blood-browser")
    if which_bin:
        candidates.append(which_bin)

    seen: set[str] = set()
    unique_candidates: list[str] = []
    for cand in candidates:
        if cand not in seen:
            seen.add(cand)
            unique_candidates.append(cand)

    existing = [cand for cand in unique_candidates if Path(cand).is_file()]
    if not existing:
        return None

    if sys.platform.startswith("linux"):
        ok, _reason = _check_linux_host_requirements()
        if not ok:
            return None

    for bin_path in existing:
        proc = _run_probe_subprocess([bin_path, "--version"], timeout=5.0)
        if proc is not None and proc.returncode == 0:
            version = _parse_version_output(proc.stdout, proc.stderr)
            return BloodBrowserRuntimeProbe(
                available=True,
                backend_kind="native",
                command=(bin_path, "mcp"),
                binary_path=bin_path,
                version=version,
                reason="native_binary_verified",
                probed_at_monotonic=now,
            )
    return None


def _probe_wsl2_backend(
    cfg: BloodBrowserConfig,
    now: float,
) -> BloodBrowserRuntimeProbe | None:
    if not sys.platform.startswith("win") or not cfg.wsl2_bridge_enabled:
        return None

    wsl_exe = shutil.which("wsl.exe")
    if not wsl_exe:
        return None

    base_argv: list[str] = ["wsl.exe"]
    if cfg.wsl2_distro:
        base_argv.extend(["-d", cfg.wsl2_distro])

    candidate_bins: list[str] = []
    env_wsl_bin = os.environ.get("FRACTALPUS_BLOOD_BROWSER_WSL_BIN", "").strip()
    if env_wsl_bin:
        candidate_bins.append(env_wsl_bin)
    candidate_bins.extend(
        [
            "/usr/local/bin/blood-browser",
            "blood-browser",
        ]
    )

    for wsl_bin in candidate_bins:
        probe_argv = [*base_argv, "--exec", wsl_bin, "--version"]
        proc = _run_probe_subprocess(probe_argv, timeout=5.0)
        if proc is None or proc.returncode != 0:
            continue
        combined = f"{proc.stdout}\n{proc.stderr}"
        if "ERROR_PATH_NOT_FOUND" in combined or "ext4.vhdx" in combined:
            return None
        version = _parse_version_output(proc.stdout, proc.stderr)
        return BloodBrowserRuntimeProbe(
            available=True,
            backend_kind="wsl2",
            command=(*base_argv, "--exec", wsl_bin, "mcp"),
            binary_path=wsl_bin,
            version=version,
            reason="wsl2_bridge_verified",
            probed_at_monotonic=now,
        )
    return None


def _write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _verify_extracted_sidecar(binary_path: Path) -> bool:
    sidecar = binary_path.with_name(f"{binary_path.name}.sha256")
    if not binary_path.is_file() or not sidecar.is_file():
        return False
    try:
        recorded = sidecar.read_text(encoding="utf-8").strip().split()[0].lower()
    except (OSError, UnicodeDecodeError, IndexError):
        return False
    if _HEX64_RE.fullmatch(recorded) is None:
        return False
    try:
        actual = _sha256_file(binary_path)
    except OSError:
        return False
    return hmac.compare_digest(actual, recorded)


def _prepare_linux_x64_binary_for_docker() -> tuple[Path | None, str]:
    """Locate or extract the SHA-256-verified linux-x64 binary for Docker execution."""
    install_dir = default_install_dir()
    extracted_bin = install_dir / "linux-x64" / "blood-browser"

    if _verify_extracted_sidecar(extracted_bin):
        return extracted_bin, "verified_sidecar"

    gz_candidates: list[Path] = []
    env_gz = os.environ.get("FRACTALPUS_BLOOD_BROWSER_LINUX_GZ", "").strip()
    if env_gz:
        gz_candidates.append(Path(env_gz))
    gz_candidates.append(install_dir / BLOOD_BROWSER_ASSET_NAMES["linux-x64"])
    fallback_gz = _resolve_default_linux_gz_fallback()
    if fallback_gz is not None:
        gz_candidates.append(fallback_gz)

    pinned_sha = BLOOD_BROWSER_PINNED_SHA256["linux-x64"]
    for gz_path in gz_candidates:
        if not gz_path.is_file():
            continue
        try:
            actual_gz_sha = _sha256_file(gz_path)
        except OSError:
            continue
        if not hmac.compare_digest(actual_gz_sha, pinned_sha):
            return None, "docker_gz_sha256_mismatch"
        try:
            safe_extract_gzip_binary(
                gz_path,
                extracted_bin,
                chmod_executable=True,
            )
            extracted_sha = _sha256_file(extracted_bin)
            sidecar = extracted_bin.with_name(f"{extracted_bin.name}.sha256")
            _write_text_atomic(sidecar, f"{extracted_sha}\n")
        except (BinaryInstallerError, UnsafeArchiveError, OSError):
            return None, "docker_gz_extract_failed"
        return extracted_bin, "extracted_from_verified_gz"

    return None, "docker_linux_binary_not_found"


def _probe_docker_backend(
    cfg: BloodBrowserConfig,
    now: float,
) -> tuple[BloodBrowserRuntimeProbe | None, str]:
    if not cfg.docker_bridge_enabled:
        return None, "docker_bridge_disabled"

    info_proc = _run_probe_subprocess(["docker", "info"], timeout=5.0)
    if info_proc is None or info_proc.returncode != 0:
        return None, "docker_daemon_unavailable"

    inspect_proc = _run_probe_subprocess(
        ["docker", "image", "inspect", cfg.docker_image],
        timeout=5.0,
    )
    if inspect_proc is None or inspect_proc.returncode != 0:
        return None, f"docker_image_missing:{cfg.docker_image}"

    extracted_bin, prep_reason = _prepare_linux_x64_binary_for_docker()
    if extracted_bin is None:
        return None, prep_reason

    bin_dir = str(extracted_bin.parent.resolve())
    verify_cmd = [
        "docker",
        "run",
        "--rm",
        "--read-only",
        "--cap-drop=ALL",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid",
        "-e",
        "HOME=/tmp/bb_home",
        "-e",
        "XDG_CACHE_HOME=/tmp/bb_cache",
        "-v",
        f"{bin_dir}:/opt/blood-browser:ro",
        cfg.docker_image,
        "/opt/blood-browser/blood-browser",
        "--version",
    ]
    ver_proc = _run_probe_subprocess(verify_cmd, timeout=15.0)
    if ver_proc is None or ver_proc.returncode != 0:
        return None, "docker_binary_version_check_failed"

    version = _parse_version_output(ver_proc.stdout, ver_proc.stderr)
    mcp_cmd = build_docker_mcp_command(
        extracted_bin.parent,
        docker_image=cfg.docker_image,
        allow_private_networks=False,
    )
    return (
        BloodBrowserRuntimeProbe(
            available=True,
            backend_kind="docker",
            command=mcp_cmd,
            binary_path=str(extracted_bin),
            version=version,
            reason="docker_bridge_verified",
            probed_at_monotonic=now,
        ),
        "docker_bridge_verified",
    )


def probe_blood_browser_runtime(
    config: BloodBrowserConfig | None = None,
    *,
    force: bool = False,
) -> BloodBrowserRuntimeProbe:
    """Probe for a runnable Blood Browser backend with TTL caching."""
    global _PROBE_CACHE
    cfg = config if config is not None else load_blood_browser_config()
    cfg_key = astuple(cfg)
    now = time.monotonic()

    if not force:
        with _PROBE_CACHE_LOCK:
            if _PROBE_CACHE is not None:
                cached_key, cached_probe = _PROBE_CACHE
                if (
                    cached_key == cfg_key
                    and (now - cached_probe.probed_at_monotonic) < cfg.probe_ttl_sec
                ):
                    return cached_probe

    if not cfg.enabled:
        result = BloodBrowserRuntimeProbe(
            available=False,
            backend_kind="unavailable",
            command=(),
            binary_path=None,
            version=None,
            reason="disabled_by_config",
            probed_at_monotonic=now,
        )
    else:
        native_probe = _probe_native_backend(now)
        if native_probe is not None:
            result = native_probe
        else:
            wsl2_probe = _probe_wsl2_backend(cfg, now)
            if wsl2_probe is not None:
                result = wsl2_probe
            else:
                docker_probe, docker_reason = _probe_docker_backend(cfg, now)
                if docker_probe is not None:
                    result = docker_probe
                else:
                    result = BloodBrowserRuntimeProbe(
                        available=False,
                        backend_kind="unavailable",
                        command=(),
                        binary_path=None,
                        version=None,
                        reason=f"no_backend_available:{docker_reason}",
                        probed_at_monotonic=now,
                    )

    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE = (cfg_key, result)
    _emit_decision_effect(
        action="probe_blood_browser_runtime",
        consumer_id="ghost_hands.blood_browser_runtime_consumer",
        activation_mechanism="fractalpus/ghost_hands/blood_browser_installer.py:probe_blood_browser_runtime",
        before="unprobed",
        after=f"{result.backend_kind}:{result.available}:{result.reason}",
        receipt_id=f"bb_probe:{result.backend_kind}:{result.version or 'none'}",
        effective=bool(result.available),
        provenance="live_execution",
    )
    return result


def _detect_platform_key(
    *,
    sys_platform: str | None = None,
    machine: str | None = None,
) -> tuple[str | None, str, str]:
    plat = (sys_platform if sys_platform is not None else sys.platform).lower()
    arch = (machine if machine is not None else platform.machine()).lower()

    if plat.startswith("linux"):
        if arch in {"x86_64", "amd64", "x64"}:
            return "linux-x64", plat, arch
        if arch in {"arm64", "aarch64"}:
            return "linux-arm64", plat, arch
    elif plat == "darwin":
        if arch in {"arm64", "aarch64"}:
            return "macos-arm64", plat, arch

    return None, plat, arch


def install_blood_browser_binary(
    *,
    version: str = BLOOD_BROWSER_PINNED_VERSION,
    target_dir: Path | str | None = None,
    repo: str = BLOOD_BROWSER_REPO,
    platform_key: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    fetcher: Callable[[str], bytes] | None = None,
    sys_platform: str | None = None,
    machine: str | None = None,
    timeout: float = 60.0,
    max_uncompressed_bytes: int = 128 * 1024 * 1024,
) -> dict[str, Any]:
    """Download, dual-layer SHA-256 verify, and atomically install Blood Browser.

    Never mutates ``os.environ["PATH"]``.
    """
    if platform_key is None:
        resolved_platform_key, plat, arch = _detect_platform_key(
            sys_platform=sys_platform,
            machine=machine,
        )
        if resolved_platform_key is None:
            _emit_decision_effect(
                action="install_blood_browser_binary",
                consumer_id="ghost_hands.blood_browser_install_consumer",
                activation_mechanism="fractalpus/ghost_hands/blood_browser_installer.py:install_blood_browser_binary",
                before="uninstalled",
                after="unsupported_platform",
                receipt_id=f"bb_install:{plat}:{arch}:unsupported",
                effective=False,
                provenance="live_execution",
            )
            return {
                "schema_version": SCHEMA_VERSION,
                "ok": True,
                "supported": False,
                "status": "unsupported_platform",
                "platform": plat,
                "machine": arch,
                "reason": (
                    f"Prebuilt Blood Browser binaries are published for "
                    f"{', '.join(sorted(BLOOD_BROWSER_ASSET_NAMES))} "
                    f"(detected {plat}/{arch})."
                ),
            }
    else:
        if platform_key not in BLOOD_BROWSER_ASSET_NAMES:
            raise ValueError(f"Unsupported blood-browser platform_key: {platform_key!r}")
        resolved_platform_key = platform_key

    tag = normalize_release_tag(version)
    asset_name = BLOOD_BROWSER_ASSET_NAMES[resolved_platform_key]
    dest = Path(target_dir).resolve() if target_dir is not None else default_install_dir()
    binary_dest = dest / "blood-browser"
    receipt_path = dest / BLOOD_BROWSER_RECEIPT_FILENAME

    resolved = resolve_release_asset_urls(
        version=tag,
        repo=repo,
        asset_name=asset_name,
        checksums_asset=BLOOD_BROWSER_CHECKSUMS_ASSET,
        fetcher=fetcher,
        timeout=timeout,
    )

    if dry_run:
        _emit_decision_effect(
            action="install_blood_browser_binary",
            consumer_id="ghost_hands.blood_browser_install_consumer",
            activation_mechanism="fractalpus/ghost_hands/blood_browser_installer.py:install_blood_browser_binary",
            before="uninstalled",
            after=f"dry_run:{resolved['tag']}",
            receipt_id=f"bb_install_dry:{resolved_platform_key}:{resolved['tag']}",
            effective=False,
            provenance="dry_run",
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "supported": True,
            "status": "dry_run",
            "dry_run": True,
            "repo": resolved["repo"],
            "tag": resolved["tag"],
            "version": resolved["version"],
            "platform_key": resolved_platform_key,
            "asset_name": resolved["asset_name"],
            "asset_url": resolved["asset_url"],
            "checksums_url": resolved["checksums_url"],
            "install_dir": str(dest),
            "binary_path": str(binary_dest),
        }

    if not force and binary_dest.is_file() and receipt_path.is_file():
        receipt = _read_json_dict(receipt_path)
        recorded_bin_sha = receipt.get("binary_sha256")
        if (
            receipt.get("tag") == resolved["tag"]
            and receipt.get("repo") == resolved["repo"]
            and receipt.get("platform_key") == resolved_platform_key
            and isinstance(recorded_bin_sha, str)
            and _HEX64_RE.fullmatch(recorded_bin_sha.strip()) is not None
            and hmac.compare_digest(_sha256_file(binary_dest), recorded_bin_sha.strip().lower())
        ):
            _emit_decision_effect(
                action="install_blood_browser_binary",
                consumer_id="ghost_hands.blood_browser_install_consumer",
                activation_mechanism="fractalpus/ghost_hands/blood_browser_installer.py:install_blood_browser_binary",
                before="present",
                after=f"already_installed:{resolved['tag']}",
                receipt_id=f"bb_install:{resolved_platform_key}:{resolved['tag']}",
                effective=True,
                provenance="live_execution",
            )
            return {
                "schema_version": SCHEMA_VERSION,
                "ok": True,
                "supported": True,
                "status": "already_installed",
                "dry_run": False,
                "repo": resolved["repo"],
                "tag": resolved["tag"],
                "version": resolved["version"],
                "platform_key": resolved_platform_key,
                "asset_name": resolved["asset_name"],
                "sha256": receipt.get("asset_sha256"),
                "binary_sha256": recorded_bin_sha.strip().lower(),
                "verified_sha256": True,
                "install_dir": str(dest),
                "binary_path": str(binary_dest),
                "receipt_path": str(receipt_path),
            }

    checksums_url = validate_download_url(resolved["checksums_url"])
    asset_url = validate_download_url(resolved["asset_url"])
    fetch_fn = fetcher if fetcher is not None else lambda u: _default_fetch(u, timeout=timeout)

    raw_checksums = fetch_fn(checksums_url)
    try:
        checksums_text = raw_checksums.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ChecksumVerificationError(
            f"{BLOOD_BROWSER_CHECKSUMS_ASSET} is not valid UTF-8: {exc}"
        ) from exc

    sums = parse_sha256sums(checksums_text)
    upstream_hex = sums.get(asset_name)
    if upstream_hex is None:
        raise ChecksumVerificationError(
            f"Asset {asset_name!r} not found in {BLOOD_BROWSER_CHECKSUMS_ASSET}."
        )

    pinned_hex = BLOOD_BROWSER_PINNED_SHA256.get(resolved_platform_key)
    if pinned_hex is None:
        raise ChecksumVerificationError(
            f"No pinned SHA-256 found for platform_key {resolved_platform_key!r}."
        )
    if not hmac.compare_digest(upstream_hex.lower(), pinned_hex.lower()):
        raise ChecksumVerificationError(
            f"Upstream {BLOOD_BROWSER_CHECKSUMS_ASSET} digest for {asset_name} "
            f"({upstream_hex}) does not match pinned SHA-256 ({pinned_hex})."
        )

    gz_bytes = fetch_fn(asset_url)
    matched_upstream, actual_hex = verify_sha256_bytes(gz_bytes, upstream_hex)
    if not matched_upstream:
        raise ChecksumVerificationError(
            f"SHA-256 mismatch for {asset_name} against upstream {BLOOD_BROWSER_CHECKSUMS_ASSET}: "
            f"expected {upstream_hex}, got {actual_hex}."
        )
    matched_pinned, _ = verify_sha256_bytes(gz_bytes, pinned_hex)
    if not matched_pinned:
        raise ChecksumVerificationError(
            f"SHA-256 mismatch for {asset_name} against pinned digest: "
            f"expected {pinned_hex}, got {actual_hex}."
        )

    dest.mkdir(parents=True, exist_ok=True)
    fd, tmp_gz_name = tempfile.mkstemp(
        prefix=f".{asset_name}.",
        suffix=".tmp",
        dir=str(dest),
    )
    tmp_gz_path = Path(tmp_gz_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(gz_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        extracted_path = safe_extract_gzip_binary(
            tmp_gz_path,
            binary_dest,
            max_uncompressed_bytes=max_uncompressed_bytes,
            chmod_executable=True,
        )
    finally:
        try:
            tmp_gz_path.unlink(missing_ok=True)
        except OSError:
            pass

    binary_sha256 = _sha256_file(extracted_path)
    receipt_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "repo": resolved["repo"],
        "tag": resolved["tag"],
        "version": resolved["version"],
        "platform_key": resolved_platform_key,
        "asset_name": resolved["asset_name"],
        "asset_sha256": actual_hex,
        "binary_sha256": binary_sha256,
        "binary_path": str(extracted_path),
        "installed_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _write_json_atomic(receipt_path, receipt_payload)

    _emit_decision_effect(
        action="install_blood_browser_binary",
        consumer_id="ghost_hands.blood_browser_install_consumer",
        activation_mechanism="fractalpus/ghost_hands/blood_browser_installer.py:install_blood_browser_binary",
        before="uninstalled",
        after=f"installed:{resolved['tag']}",
        receipt_id=f"bb_install:{resolved_platform_key}:{resolved['tag']}:{binary_sha256[:12]}",
        effective=True,
        provenance="live_execution",
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "supported": True,
        "status": "installed",
        "dry_run": False,
        "repo": resolved["repo"],
        "tag": resolved["tag"],
        "version": resolved["version"],
        "platform_key": resolved_platform_key,
        "asset_name": resolved["asset_name"],
        "sha256": actual_hex,
        "binary_sha256": binary_sha256,
        "verified_sha256": True,
        "install_dir": str(dest),
        "binary_path": str(extracted_path),
        "receipt_path": str(receipt_path),
    }


__all__ = [
    "BLOOD_BROWSER_ASSET_NAMES",
    "BLOOD_BROWSER_CHECKSUMS_ASSET",
    "BLOOD_BROWSER_PINNED_SHA256",
    "BLOOD_BROWSER_PINNED_VERSION",
    "BLOOD_BROWSER_RECEIPT_FILENAME",
    "BLOOD_BROWSER_REPO",
    "BloodBrowserConfig",
    "BloodBrowserRuntimeProbe",
    "SCHEMA_VERSION",
    "build_docker_mcp_command",
    "clear_runtime_probe_cache",
    "install_blood_browser_binary",
    "load_blood_browser_config",
    "probe_blood_browser_runtime",
]
