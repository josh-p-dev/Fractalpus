"""Unified cross-platform MLX / MPS / CUDA / ONNX / CPU accelerator discovery for Kokoro-82M.

Guarantees:
- Deep-import verification by default (``deep_import=True``) so shallow ``find_spec`` hits
  never masquerade as working GPU/TTS runtimes.
- Broken or CPU-only interpreters never shadow working CUDA/MLX/MPS/ONNX interpreters.
- Honest hardware receipts: never reports ``cuda_available=True``, ``mlx_available=True``,
  or ``gpu_available=True`` when the verified runtime probe failed or lacked a device.
- Zero hardcoded user-home paths and zero invented concurrency caps.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

BACKEND_RANK_CUDA = 5
BACKEND_RANK_MLX = 4
BACKEND_RANK_MPS = 3
BACKEND_RANK_ONNX = 2
BACKEND_RANK_CPU = 1

BACKEND_RANKS: dict[str, int] = {
    "cuda": BACKEND_RANK_CUDA,
    "mlx": BACKEND_RANK_MLX,
    "mps": BACKEND_RANK_MPS,
    "onnx": BACKEND_RANK_ONNX,
    "cpu": BACKEND_RANK_CPU,
}

PROBE_TIMEOUT_S = 15.0
DEEP_PROBE_TIMEOUT_S = 90.0
PROBE_TIMEOUT_ENV_VAR = "FRACTALPUS_KOKORO_PROBE_TIMEOUT_S"
_PROBE_CACHE: dict[tuple[str, int, int, bool], dict[str, Any]] = {}


def resolve_probe_timeout_s(
    *,
    deep_import: bool,
    timeout_s: float | None = None,
    env: Mapping[str, str] | None = None,
) -> float:
    """Resolve the effective probe timeout in seconds with optional env override."""
    if timeout_s is not None:
        return float(timeout_s)
    eff_env = os.environ if env is None else env
    raw = str(eff_env.get(PROBE_TIMEOUT_ENV_VAR, "")).strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = -1.0
        if math.isfinite(parsed) and parsed > 0:
            return parsed
    return DEEP_PROBE_TIMEOUT_S if deep_import else PROBE_TIMEOUT_S


def clear_probe_cache() -> None:
    """Clear the in-memory probe receipt cache."""
    _PROBE_CACHE.clear()


def _probe_cache_key(python_path: Path, deep_import: bool) -> tuple[str, int, int, bool] | None:
    try:
        st = python_path.stat()
    except OSError:
        return None
    norm = os.path.normcase(os.path.abspath(str(python_path)))
    return (norm, int(st.st_mtime_ns), int(st.st_size), bool(deep_import))
CLI_ENTRYPOINTS = ("mlx_audio.tts.generate", "kokoro-tts", "kokoro")
CONDA_HOME_NAMES = ("miniforge3", "mambaforge", "miniconda3", "anaconda3", "micromamba")
CONDA_SYSTEM_RELPATHS = (
    ("Caskroom", "miniforge", "base"),
    ("Caskroom", "miniconda", "base"),
    ("Caskroom", "mambaforge", "base"),
    ("anaconda3",),
    ("miniforge3",),
    ("miniconda3",),
)
MACOS_ESPEAK_DYLIBS = (
    "/opt/homebrew/lib/libespeak-ng.dylib",
    "/opt/homebrew/opt/espeak-ng/lib/libespeak-ng.dylib",
    "/usr/local/lib/libespeak-ng.dylib",
    "/usr/local/opt/espeak-ng/lib/libespeak-ng.dylib",
)
_PYTHON_BIN_RE = re.compile(r"^python3(?:\.\d+)?$")
_EXEC_SHEBANG_RE = re.compile(r"""exec['"]?\s+['"]([^'"]+)['"]""")

MACOS_CHILD_ENV_PRELUDE = (
    "if sys.platform == 'darwin':\n"
    "    os.environ.setdefault('PYTORCH_ENABLE_MPS_FALLBACK', '1')\n"
    "    if not os.environ.get('PHONEMIZER_ESPEAK_LIBRARY', '').strip():\n"
    f"        for _p in {MACOS_ESPEAK_DYLIBS!r}:\n"
    "            if os.path.isfile(_p):\n"
    "                os.environ['PHONEMIZER_ESPEAK_LIBRARY'] = _p\n"
    "                break\n"
)

FAST_PROBE_SCRIPT = r"""
import importlib.util, json, sys
def _has(name):
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False
print(json.dumps({
    "python": sys.executable, "kokoro": _has("kokoro"), "soundfile": _has("soundfile"),
    "torch": _has("torch"), "mlx_audio": _has("mlx_audio"), "kokoro_onnx": _has("kokoro_onnx"),
    "cuda_available": None, "cuda_verified": False, "device_count": 0,
    "mps_available": None, "mlx_available": None, "gpu_name": None,
    "probe_mode": "find_spec",
}))
"""

DEEP_PROBE_SCRIPT = (
    "import importlib, json, os, sys\n"
    + MACOS_CHILD_ENV_PRELUDE
    + r"""
out = {
    "python": sys.executable, "kokoro": False, "soundfile": False, "torch": False,
    "mlx_audio": False, "kokoro_onnx": False, "cuda_available": None, "cuda_verified": False,
    "device_count": 0, "mps_available": False, "mlx_available": False, "gpu_name": None,
    "mps_gpu_name": None, "mlx_gpu_name": None, "probe_errors": {}, "probe_mode": "deep_import",
}
try:
    from kokoro import KPipeline  # noqa: F401
    out["kokoro"] = True
except Exception as exc:
    out["probe_errors"]["kokoro"] = f"{type(exc).__name__}: {exc}"
try:
    import soundfile  # noqa: F401
    out["soundfile"] = True
except Exception as exc:
    out["probe_errors"]["soundfile"] = f"{type(exc).__name__}: {exc}"
try:
    import torch
    out["torch"] = True
    out["cuda_verified"] = True
    try:
        raw_cuda_ok = bool(torch.cuda.is_available())
    except Exception as exc:
        raw_cuda_ok = False
        out["probe_errors"]["cuda"] = f"{type(exc).__name__}: {exc}"
    cuda_ok = False
    device_count = 0
    gpu_name = None
    if raw_cuda_ok:
        try:
            count_fn = getattr(torch.cuda, "device_count", None)
            device_count = int(count_fn()) if callable(count_fn) else 1
            if device_count > 0:
                gpu_name = str(torch.cuda.get_device_name(0))
                cuda_ok = bool(gpu_name.strip())
                if not cuda_ok:
                    device_count = 0
                    out["probe_errors"]["cuda"] = "empty_cuda_device_name"
            else:
                out["probe_errors"]["cuda"] = "cuda_device_count_zero"
        except Exception as exc:
            cuda_ok = False
            device_count = 0
            gpu_name = None
            out["probe_errors"]["cuda"] = f"{type(exc).__name__}: {exc}"
    mps_b = getattr(getattr(torch, "backends", None), "mps", None)
    try:
        mps_ok = bool(mps_b.is_available()) if mps_b is not None else False
    except Exception as exc:
        mps_ok = False
        out["probe_errors"]["mps"] = f"{type(exc).__name__}: {exc}"
    out.update({
        "cuda_available": cuda_ok,
        "device_count": device_count,
        "mps_available": mps_ok,
        "gpu_name": gpu_name,
    })
    if mps_ok:
        out["mps_gpu_name"] = "Apple Silicon (MPS)"
except Exception as exc:
    out["probe_errors"]["torch"] = f"{type(exc).__name__}: {exc}"
try:
    importlib.import_module("mlx_audio.tts")
    import mlx.core as mx
    out["mlx_audio"] = True
    metal = getattr(mx, "metal", None)
    is_avail_fn = getattr(metal, "is_available", None) if metal is not None else None
    mlx_ok = False
    if callable(is_avail_fn):
        try:
            mlx_ok = bool(is_avail_fn())
        except Exception as exc:
            mlx_ok = False
            out["probe_errors"]["mlx"] = f"{type(exc).__name__}: {exc}"
    else:
        out["probe_errors"]["mlx"] = "mlx_metal_probe_unavailable"
    mlx_gpu = None
    if mlx_ok and metal is not None and callable(getattr(metal, "device_info", None)):
        try:
            info = metal.device_info()
            mlx_gpu = str(info["device_name"]) if isinstance(info, dict) and info.get("device_name") else None
        except Exception:
            pass
    out["mlx_available"] = mlx_ok
    if mlx_ok:
        out["mlx_gpu_name"] = mlx_gpu or "Apple Silicon (MLX)"
except Exception as exc:
    out["probe_errors"]["mlx_audio"] = f"{type(exc).__name__}: {exc}"
try:
    from kokoro_onnx import Kokoro  # noqa: F401
    out["kokoro_onnx"] = True
except Exception as exc:
    out["probe_errors"]["kokoro_onnx"] = f"{type(exc).__name__}: {exc}"
print(json.dumps(out))
"""
)


def macos_extra_bin_dirs(home: Path) -> list[Path]:
    return [Path("/opt/homebrew/bin"), Path("/usr/local/bin"), home / ".local" / "bin"]


def which_tool(
    name: str,
    *,
    platform: str | None = None,
    extra_dirs: Sequence[Path] | None = None,
    home: Path | None = None,
) -> str | None:
    """Resolve an executable on PATH, falling back to Homebrew/local dirs on macOS."""
    if found := shutil.which(name):
        return found
    if (sys.platform if platform is None else platform) != "darwin" and extra_dirs is None:
        return None
    dirs = (
        list(extra_dirs)
        if extra_dirs is not None
        else macos_extra_bin_dirs(Path.home() if home is None else home)
    )
    if (path_str := os.pathsep.join(str(d) for d in dirs if d.is_dir())) and (
        found := shutil.which(name, path=path_str)
    ):
        return found
    return next(
        (
            str(d / name)
            for d in dirs
            if (d / name).is_file() and (os.name == "nt" or os.access(d / name, os.X_OK))
        ),
        None,
    )


def discover_espeak_ng_path(
    *,
    base_env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: Path | None = None,
    extra_dirs: Sequence[Path] | None = None,
    espeak_candidates: Sequence[Path] | None = None,
) -> str | None:
    """Locate ``libespeak-ng.dylib`` or ``espeak-ng`` executable cross-platform."""
    env = os.environ if base_env is None else base_env
    plat = sys.platform if platform is None else platform
    env_lib = str(env.get("PHONEMIZER_ESPEAK_LIBRARY", "")).strip()
    if env_lib and Path(env_lib).is_file():
        return env_lib
    if plat == "darwin" or espeak_candidates is not None:
        dylibs = (
            tuple(espeak_candidates)
            if espeak_candidates is not None
            else tuple(Path(p) for p in MACOS_ESPEAK_DYLIBS)
        )
        if found_dylib := next((str(p) for p in dylibs if p.is_file()), None):
            return found_dylib
    return which_tool("espeak-ng", platform=plat, extra_dirs=extra_dirs, home=home)


def build_subprocess_env(
    base_env: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
    home: Path | None = None,
    extra_bin_dirs: Sequence[Path] | None = None,
    espeak_candidates: Sequence[Path] | None = None,
) -> dict[str, str]:
    """Build subprocess environment with macOS GUI PATH, espeak-ng, and MPS fallback."""
    env = dict(os.environ) if base_env is None else dict(base_env)
    plat = sys.platform if platform is None else platform
    if plat != "darwin":
        return env
    add_dirs = (
        list(extra_bin_dirs)
        if extra_bin_dirs is not None
        else macos_extra_bin_dirs(Path.home() if home is None else home)
    )
    existing = [p for p in env.get("PATH", "").split(":") if p]
    for d in add_dirs:
        if (s := d.as_posix()) and s not in existing:
            existing.append(s)
    env["PATH"] = ":".join(existing)
    if not env.get("PHONEMIZER_ESPEAK_LIBRARY", "").strip():
        dylibs = (
            tuple(espeak_candidates)
            if espeak_candidates is not None
            else tuple(Path(p) for p in MACOS_ESPEAK_DYLIBS)
        )
        if found_dylib := next((str(p) for p in dylibs if p.is_file()), None):
            env["PHONEMIZER_ESPEAK_LIBRARY"] = found_dylib
    if not env.get("PYTORCH_ENABLE_MPS_FALLBACK", "").strip():
        env["PYTORCH_ENABLE_MPS_FALLBACK"] = "1"
    return env


def shebang_interpreter(
    script_path: Path,
    *,
    platform: str | None = None,
    extra_dirs: Sequence[Path] | None = None,
    home: Path | None = None,
) -> Path | None:
    """Extract a Python interpreter path from a CLI entrypoint script's shebang."""
    try:
        head = script_path.read_bytes()[:1024]
    except OSError:
        return None
    if not head.startswith(b"#!"):
        return None
    lines = head.decode("utf-8", errors="replace").splitlines()
    first = lines[0][2:].strip() if lines else ""
    if not first:
        return None
    if (direct := Path(first)).is_file() and "python" in direct.name.lower():
        return direct
    try:
        parts = shlex.split(first, posix=(os.name != "nt"))
    except ValueError:
        parts = first.split()
    if not parts:
        return None
    head_name = Path(parts[0]).name.lower()
    if head_name == "sh" and len(lines) >= 2:
        match = _EXEC_SHEBANG_RE.search(lines[1])
        target = Path(match.group(1)) if match else None
        return target if target and target.is_file() and "python" in target.name.lower() else None
    if head_name == "env":
        for tok in parts[1:]:
            if tok.startswith("-") or "=" in tok:
                continue
            resolved = (
                which_tool(tok, platform=platform, extra_dirs=extra_dirs, home=home)
                if "python" in tok.lower()
                else None
            )
            return Path(resolved) if resolved else None
        return None
    cand = Path(parts[0])
    return cand if cand.is_file() and "python" in cand.name.lower() else None


def candidate_interpreters(
    *,
    home: Path | None = None,
    cwd: Path | None = None,
    platform: str | None = None,
    system_prefixes: Sequence[Path] | None = None,
    extra_bin_dirs: Sequence[Path] | None = None,
) -> list[Path]:
    """Build a deduplicated list of candidate Python interpreters without hardcoded user paths."""
    plat = sys.platform if platform is None else platform
    is_posix = plat != "win32" and (plat == "darwin" or os.name != "nt")
    resolved_home = Path.home() if home is None else home
    resolved_cwd = Path.cwd() if cwd is None else cwd
    sys_prefixes = (
        list(system_prefixes)
        if system_prefixes is not None
        else ([Path("/opt/homebrew"), Path("/usr/local")] if is_posix else [])
    )
    bin_dirs = (
        list(extra_bin_dirs)
        if extra_bin_dirs is not None
        else (macos_extra_bin_dirs(resolved_home) if plat == "darwin" else [])
    )
    candidates: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        key = os.path.normcase(os.path.abspath(str(p)))
        if key not in seen and p.is_file():
            seen.add(key)
            candidates.append(p)

    def _add_env_dir(env_dir: Path) -> None:
        rels = (
            (Path("bin") / "python3", Path("bin") / "python")
            if is_posix
            else (Path("python.exe"), Path("Scripts") / "python.exe")
        )
        for rel in rels:
            if (env_dir / rel).is_file():
                _add(env_dir / rel)
                return

    def _add_subdirs(parent: Path) -> None:
        try:
            for child in sorted(parent.iterdir()) if parent.is_dir() else ():
                if child.is_dir():
                    _add_env_dir(child)
        except OSError:
            return

    def _add_conda_base(base_dir: Path) -> None:
        if base_dir.is_dir():
            _add_env_dir(base_dir)
            _add_subdirs(base_dir / "envs")

    def _add_bin_pythons(bin_dir: Path) -> None:
        try:
            if not bin_dir.is_dir():
                return
            _add(bin_dir / "python3")
            for entry in sorted(bin_dir.iterdir()):
                if _PYTHON_BIN_RE.match(entry.name) and entry.is_file():
                    _add(entry)
        except OSError:
            return

    if env_override := os.environ.get("FRACTALPUS_KOKORO_PYTHON", "").strip():
        _add(Path(env_override))
    if sys.executable:
        _add(Path(sys.executable))
    for env_var in ("VIRTUAL_ENV", "CONDA_PREFIX"):
        if val := os.environ.get(env_var, "").strip():
            _add_env_dir(Path(val))
    for cli_name in CLI_ENTRYPOINTS:
        if (
            cli_path := which_tool(cli_name, platform=plat, extra_dirs=bin_dirs, home=resolved_home)
        ) and (
            interp := shebang_interpreter(
                Path(cli_path), platform=plat, extra_dirs=bin_dirs, home=resolved_home
            )
        ):
            _add(interp)

    for venv_dir in (resolved_cwd / ".venv", resolved_cwd / "venv", resolved_home / ".venv"):
        _add_env_dir(venv_dir)
    try:
        for entry in sorted(resolved_home.iterdir()) if resolved_home.is_dir() else ():
            if entry.is_dir() and entry.name.lower().startswith(("kokoro", "tts", "mlx")):
                _add_env_dir(entry / ".venv")
                _add_env_dir(entry / "venv")
    except OSError:
        pass

    for base_name in CONDA_HOME_NAMES:
        _add_conda_base(resolved_home / base_name)
    if (conda_envs_txt := resolved_home / ".conda" / "environments.txt").is_file():
        try:
            for line in conda_envs_txt.read_text(encoding="utf-8", errors="replace").splitlines():
                if (stripped := line.strip()) and not stripped.startswith("#"):
                    _add_env_dir(Path(stripped).expanduser())
        except OSError:
            pass

    for prefix in sys_prefixes:
        for rel_parts in CONDA_SYSTEM_RELPATHS:
            _add_conda_base(prefix.joinpath(*rel_parts))
    for rel_tool in (
        (".local", "share", "uv", "tools"),
        ("Library", "Application Support", "uv", "tools"),
        (".local", "pipx", "venvs"),
        ("Library", "Application Support", "pipx", "venvs"),
    ):
        _add_subdirs(resolved_home.joinpath(*rel_tool))
    try:
        pyenv_versions = resolved_home / ".pyenv" / "versions"
        for ver_dir in sorted(pyenv_versions.iterdir()) if pyenv_versions.is_dir() else ():
            if ver_dir.is_dir():
                _add_env_dir(ver_dir)
                _add_subdirs(ver_dir / "envs")
    except OSError:
        pass

    if is_posix:
        for prefix in sys_prefixes:
            _add_bin_pythons(prefix / "bin")
            try:
                opt_dir = prefix / "opt"
                for py_opt in sorted(opt_dir.glob("python@3.*")) if opt_dir.is_dir() else ():
                    if py_opt.is_dir():
                        _add_bin_pythons(py_opt / "bin")
            except OSError:
                continue
    return candidates


def run_probe_subprocess(
    cmd: list[str],
    *,
    timeout: float,
    use_macos_env: bool = False,
) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "shell": False,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if use_macos_env and sys.platform == "darwin":
        kwargs["env"] = build_subprocess_env()
    try:
        return subprocess.run(
            cmd,
            check=False,
            **kwargs,
            **windows_silent_subprocess_kwargs(),
        )
    except TypeError as exc:
        if "env" in kwargs and "multiple values for keyword argument 'env'" in str(exc):
            kwargs.pop("env", None)
            return subprocess.run(
                cmd,
                check=False,
                **kwargs,
                **windows_silent_subprocess_kwargs(),
            )
        raise


def _probe_python_detailed(
    python_path: Path,
    *,
    timeout_s: float | None = None,
    deep_import: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    env: Mapping[str, str] | None = None,
    use_cache: bool = True,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Probe a single Python interpreter and return ``(receipt, failure_detail)``."""
    effective_timeout = resolve_probe_timeout_s(
        deep_import=deep_import,
        timeout_s=timeout_s,
        env=env,
    )
    can_cache = use_cache and runner is None
    cache_key = _probe_cache_key(python_path, deep_import) if can_cache else None
    if cache_key is not None and cache_key in _PROBE_CACHE:
        return dict(_PROBE_CACHE[cache_key]), None

    run_fn = run_probe_subprocess if runner is None else runner
    script = DEEP_PROBE_SCRIPT if deep_import else FAST_PROBE_SCRIPT
    try:
        proc = run_fn(
            [str(python_path), "-c", script],
            timeout=effective_timeout,
            use_macos_env=deep_import,
        )
    except subprocess.TimeoutExpired:
        return None, {
            "reason": "timeout",
            "timeout_s": effective_timeout,
            "error": f"probe timed out after {effective_timeout:g}s",
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return None, {
            "reason": "probe_error",
            "timeout_s": effective_timeout,
            "error": f"{type(exc).__name__}: {exc}",
        }
    if proc.returncode != 0:
        err_text = (proc.stderr or proc.stdout or "").strip()
        return None, {
            "reason": "probe_failed_or_broken",
            "timeout_s": effective_timeout,
            "returncode": proc.returncode,
            "error": err_text or f"exit code {proc.returncode}",
        }
    if not (raw := (proc.stdout or "").strip()):
        return None, {
            "reason": "invalid_probe_output",
            "timeout_s": effective_timeout,
            "error": "empty probe output",
        }
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return None, {
                "reason": "invalid_probe_output",
                "timeout_s": effective_timeout,
                "error": "probe output was not a JSON object",
            }
        receipt = dict(parsed)
        if cache_key is not None:
            _PROBE_CACHE[cache_key] = dict(receipt)
        return receipt, None
    except json.JSONDecodeError as exc:
        return None, {
            "reason": "invalid_probe_output",
            "timeout_s": effective_timeout,
            "error": f"JSONDecodeError: {exc}",
        }


def probe_python_interpreter(
    python_path: Path,
    *,
    timeout_s: float | None = None,
    deep_import: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    env: Mapping[str, str] | None = None,
    use_cache: bool = True,
) -> dict[str, Any] | None:
    """Probe a single candidate Python interpreter using fast ``find_spec`` or deep imports."""
    receipt, _detail = _probe_python_detailed(
        python_path,
        timeout_s=timeout_s,
        deep_import=deep_import,
        runner=runner,
        env=env,
        use_cache=use_cache,
    )
    return receipt


def _normalize_preferred_accelerator(value: str | None) -> str | None:
    """Normalize an accelerator preference; ``None``/``""``/``"none"``/``"auto"`` mean auto."""
    if value is None:
        return None
    norm = str(value).strip().lower()
    if norm in ("", "none", "auto"):
        return None
    return norm


def rank_backend_candidate(
    info: Mapping[str, Any],
    *,
    deep_import: bool,
    preferred_accelerator: str | None = None,
) -> tuple[int, str, str | None, str | None] | None:
    """Return ``(rank, backend, device, gpu_name)`` for the strongest verified backend.

    Deep-import ranking order:
    ``cuda`` (5) > ``mlx`` (4) > ``mps`` (3) > ``kokoro_onnx`` (2) > ``cpu`` (1).
    """
    pref = _normalize_preferred_accelerator(preferred_accelerator)
    kokoro_ready = bool(info.get("kokoro") and info.get("soundfile") and info.get("torch"))
    mlx_ready = bool(info.get("mlx_audio"))
    onnx_ready = bool(info.get("kokoro_onnx"))
    if not deep_import:
        if mlx_ready:
            return (BACKEND_RANK_MLX, "mlx_audio", None, None)
        if kokoro_ready:
            return (BACKEND_RANK_ONNX, "kokoro", None, None)
        if onnx_ready:
            return (BACKEND_RANK_CPU, "kokoro_onnx", None, None)
        return None

    options: list[tuple[int, str, str | None, str | None]] = []
    if kokoro_ready:
        raw_device_count = info.get("device_count")
        cuda_verified_flag = info.get("cuda_verified")
        cuda_count_ok = raw_device_count is not None and int(raw_device_count) > 0
        cuda_verified_ok = (cuda_verified_flag is True) if "cuda_verified" in info else (
            info.get("cuda_available") is True and cuda_count_ok
        )
        if info.get("cuda_available") is True and cuda_verified_ok and cuda_count_ok:
            gpu_name_raw = info.get("gpu_name")
            options.append((BACKEND_RANK_CUDA, "kokoro", "cuda", gpu_name_raw))
        elif info.get("mps_available") is True:
            options.append(
                (
                    BACKEND_RANK_MPS,
                    "kokoro",
                    "mps",
                    str(info.get("mps_gpu_name") or info.get("gpu_name") or "Apple Silicon (MPS)"),
                )
            )
        else:
            options.append((BACKEND_RANK_CPU, "kokoro", "cpu", None))
    if mlx_ready:
        if info.get("mlx_available") is True:
            options.append(
                (
                    BACKEND_RANK_MLX,
                    "mlx_audio",
                    "mlx",
                    str(info.get("mlx_gpu_name") or info.get("gpu_name") or "Apple Silicon (MLX)"),
                )
            )
        else:
            options.append((BACKEND_RANK_CPU, "mlx_audio", "cpu", None))
    if onnx_ready:
        options.append((BACKEND_RANK_ONNX, "kokoro_onnx", "onnx", None))

    if not options:
        return None

    if pref == "cpu":
        cpu_priority = {"kokoro": 3, "mlx_audio": 2, "kokoro_onnx": 1}
        best_cpu_backend = max(
            (opt[1] for opt in options),
            key=lambda b: cpu_priority.get(b, 0),
        )
        return (BACKEND_RANK_CPU, best_cpu_backend, "cpu", None)

    if pref in ("cuda", "mlx", "mps", "onnx"):
        matching = [opt for opt in options if opt[2] == pref]
        if matching:
            return max(matching, key=lambda item: item[0])

    return max(options, key=lambda item: item[0])


def discover_accelerator_runtime(
    *,
    timeout_s: float | None = None,
    deep_import: bool = True,
    candidates: Sequence[Path | str] | None = None,
    platform: str | None = None,
    probe_fn: Callable[..., dict[str, Any] | None] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    env: Mapping[str, str] | None = None,
    preferred_accelerator: str | None = None,
) -> dict[str, Any]:
    """Discover the strongest verified Kokoro accelerator runtime and media toolchain."""
    plat = sys.platform if platform is None else platform
    eff_env = os.environ if env is None else env
    raw_pref = (
        preferred_accelerator
        if preferred_accelerator is not None
        else eff_env.get("FRACTALPUS_KOKORO_ACCELERATOR")
    )
    pref = _normalize_preferred_accelerator(raw_pref)
    ffmpeg_path = which_tool("ffmpeg", platform=plat)
    ffprobe_path = which_tool("ffprobe", platform=plat)
    espeak_ng_path = discover_espeak_ng_path(base_env=eff_env, platform=plat)

    fast_timeout = resolve_probe_timeout_s(deep_import=False, timeout_s=timeout_s, env=eff_env)
    deep_timeout = resolve_probe_timeout_s(deep_import=True, timeout_s=timeout_s, env=eff_env)
    early_stop_rank = (
        BACKEND_RANK_MLX
        if (plat == "darwin" and candidates is None)
        else BACKEND_RANK_CUDA
    )

    probed: list[dict[str, Any]] = []
    rejected_candidates: list[dict[str, Any]] = []
    best: dict[str, Any] | None = None
    best_rank = -1
    best_backend: str | None = None
    best_device: str | None = None
    best_gpu_name: str | None = None
    best_matches_pref = False
    _cpu_backend_priority = {"kokoro": 3, "mlx_audio": 2, "kokoro_onnx": 1}

    explicit_env_raw = str(eff_env.get("FRACTALPUS_KOKORO_PYTHON", "")).strip()
    explicit_python: str | None = None
    explicit_python_key: str | None = None
    explicit_python_error: str | None = None

    candidate_paths = (
        candidate_interpreters(platform=plat)
        if candidates is None
        else [Path(c) for c in candidates]
    )

    if explicit_env_raw:
        explicit_path = Path(explicit_env_raw).expanduser().resolve(strict=False)
        explicit_python = str(explicit_path)
        explicit_python_key = os.path.normcase(os.path.abspath(explicit_python))
        if not explicit_path.is_file():
            explicit_python_error = (
                f"FRACTALPUS_KOKORO_PYTHON={explicit_python} does not exist or is not a file"
            )
            rejected_candidates.append(
                {
                    "python": explicit_python,
                    "stage": "explicit_env",
                    "reason": "not_found",
                    "explicit_env": True,
                    "env_var": "FRACTALPUS_KOKORO_PYTHON",
                    "error": explicit_python_error,
                }
            )
        else:
            deduped: list[Path] = [explicit_path]
            seen_keys = {explicit_python_key}
            for c in candidate_paths:
                ck = os.path.normcase(os.path.abspath(str(c)))
                if ck not in seen_keys:
                    seen_keys.add(ck)
                    deduped.append(c)
            candidate_paths = deduped

    def _run_probe(
        cand: Path,
        *,
        t_out: float,
        is_deep: bool,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        if probe_fn is None:
            return _probe_python_detailed(
                cand,
                timeout_s=t_out,
                deep_import=is_deep,
                runner=runner,
                env=eff_env,
            )
        try:
            res = probe_fn(cand, timeout_s=t_out, deep_import=is_deep)
        except subprocess.TimeoutExpired:
            return None, {
                "reason": "timeout",
                "timeout_s": t_out,
                "error": f"probe timed out after {t_out:g}s",
            }
        except (OSError, subprocess.SubprocessError) as exc:
            return None, {
                "reason": "probe_error",
                "timeout_s": t_out,
                "error": f"{type(exc).__name__}: {exc}",
            }
        if res is None:
            return None, {
                "reason": "deep_import_probe_failed" if is_deep else "probe_failed_or_broken",
                "timeout_s": t_out,
            }
        return res, None

    for candidate in candidate_paths:
        cand_str = str(candidate)
        cand_key = os.path.normcase(os.path.abspath(cand_str))
        is_explicit = explicit_python_key is not None and cand_key == explicit_python_key
        fast_info, fast_err = _run_probe(candidate, t_out=fast_timeout, is_deep=False)
        if fast_info is None:
            reason = str((fast_err or {}).get("reason") or "probe_failed_or_broken")
            entry: dict[str, Any] = {
                "python": cand_str,
                "stage": "fast_probe",
                "reason": reason,
                "timeout_s": fast_timeout,
            }
            if is_explicit:
                entry["explicit_env"] = True
                entry["env_var"] = "FRACTALPUS_KOKORO_PYTHON"
                err_msg = str((fast_err or {}).get("error") or reason)
                explicit_python_error = (
                    f"FRACTALPUS_KOKORO_PYTHON={cand_str} failed fast_probe: {err_msg}"
                )
                entry["error"] = explicit_python_error
            rejected_candidates.append(entry)
            continue

        fast_choice = rank_backend_candidate(
            fast_info,
            deep_import=False,
            preferred_accelerator=pref,
        )
        if fast_choice is None:
            probed.append(fast_info)
            entry = {
                "python": str(fast_info.get("python") or cand_str),
                "stage": "fast_probe",
                "reason": "no_tts_backend",
            }
            if is_explicit:
                entry["explicit_env"] = True
                entry["env_var"] = "FRACTALPUS_KOKORO_PYTHON"
                explicit_python_error = (
                    f"FRACTALPUS_KOKORO_PYTHON={cand_str} has no supported Kokoro TTS backend installed"
                )
                entry["error"] = explicit_python_error
            rejected_candidates.append(entry)
            continue

        if not deep_import:
            probed.append(fast_info)
            best = fast_info
            best_rank, best_backend, best_device, best_gpu_name = fast_choice
            break

        deep_info, deep_err = _run_probe(candidate, t_out=deep_timeout, is_deep=True)
        if deep_info is None:
            reason = str((deep_err or {}).get("reason") or "deep_import_probe_failed")
            entry = {
                "python": str(fast_info.get("python") or cand_str),
                "stage": "deep_import",
                "reason": reason,
                "timeout_s": deep_timeout,
            }
            if is_explicit:
                entry["explicit_env"] = True
                entry["env_var"] = "FRACTALPUS_KOKORO_PYTHON"
                err_msg = str((deep_err or {}).get("error") or reason)
                explicit_python_error = (
                    f"FRACTALPUS_KOKORO_PYTHON={cand_str} failed deep_import: {err_msg}"
                )
                entry["error"] = explicit_python_error
            rejected_candidates.append(entry)
            continue

        probed.append(deep_info)
        choice = rank_backend_candidate(
            deep_info,
            deep_import=True,
            preferred_accelerator=pref,
        )
        if choice is None:
            entry = {
                "python": str(deep_info.get("python") or cand_str),
                "stage": "deep_import",
                "reason": "deep_import_no_working_backend",
                "probe_errors": dict(deep_info.get("probe_errors") or {}),
            }
            if is_explicit:
                entry["explicit_env"] = True
                entry["env_var"] = "FRACTALPUS_KOKORO_PYTHON"
                explicit_python_error = (
                    f"FRACTALPUS_KOKORO_PYTHON={cand_str} failed deep_import backend verification: "
                    f"{entry['probe_errors']}"
                )
                entry["error"] = explicit_python_error
            rejected_candidates.append(entry)
            continue

        cand_matches_pref = bool(pref is not None and choice[2] == pref)
        should_take = False
        if best is None:
            should_take = True
        elif pref == "cpu":
            cur_pri = _cpu_backend_priority.get(str(choice[1]), 0)
            best_pri = _cpu_backend_priority.get(str(best_backend), 0)
            if cur_pri > best_pri:
                should_take = True
        elif pref is not None:
            if (cand_matches_pref and not best_matches_pref) or (
                cand_matches_pref == best_matches_pref and choice[0] > best_rank
            ):
                should_take = True
        elif choice[0] > best_rank:
            should_take = True

        if should_take:
            best = deep_info
            best_rank, best_backend, best_device, best_gpu_name = choice
            best_matches_pref = cand_matches_pref
            if pref is None and best_rank >= early_stop_rank:
                break
            if pref in ("cuda", "mlx", "mps", "onnx") and best_matches_pref:
                break
            if pref == "cpu" and best_backend == "kokoro":
                break

    if not deep_import:
        cuda_available: bool | None = None
        mps_available: bool | None = None
        mlx_available: bool | None = None
        accelerator_available: bool | None = None
        hardware_gpu_available: bool | None = None
        gpu_available: bool | None = None
        cuda_verified = False
        device_count = 0
        deep_import_verified = False
    elif best is None:
        cuda_available = False
        mps_available = False
        mlx_available = False
        accelerator_available = False
        hardware_gpu_available = False
        gpu_available = False
        cuda_verified = False
        device_count = 0
        deep_import_verified = False
    else:
        raw_cuda = best.get("cuda_available")
        raw_count = best.get("device_count")
        has_cuda_verified_key = "cuda_verified" in best
        cuda_verified = (
            bool(best.get("cuda_verified") is True)
            if has_cuda_verified_key
            else bool(raw_cuda is not None)
        )
        parsed_count = int(raw_count) if raw_count is not None else 0
        cuda_available = bool(raw_cuda is True and cuda_verified and parsed_count > 0)
        device_count = parsed_count if cuda_available else 0
        mps_available = bool(best.get("mps_available") is True)
        mlx_available = bool(best.get("mlx_available") is True)
        hardware_gpu_available = bool(cuda_available or mps_available or mlx_available)
        if best_device == "cpu":
            accelerator_available = False
            gpu_available = False
        else:
            accelerator_available = hardware_gpu_available
            gpu_available = hardware_gpu_available
        deep_import_verified = True

    if best_device in BACKEND_RANKS:
        accelerator: str | None = best_device
    else:
        accelerator = None

    # Never report stale gpu_name when running on CPU or when verified accelerator probe failed.
    if best_device == "cpu" or (deep_import and not accelerator_available):
        best_gpu_name = None

    if pref is None:
        preference_honored = True
        fallback_reason: str | None = None
    elif best is not None and best_device == pref:
        preference_honored = True
        fallback_reason = None
    else:
        preference_honored = False
        fallback_reason = f"preferred_accelerator_unavailable:{pref}"

    return {
        "available": best is not None,
        "python": best.get("python") if best else None,
        "selected_backend": best_backend,
        "backend": best_backend,
        "device": best_device,
        "accelerator": accelerator,
        "gpu_name": best_gpu_name,
        "gpu_available": gpu_available,
        "hardware_gpu_available": hardware_gpu_available,
        "device_count": device_count,
        "cuda_available": cuda_available,
        "cuda_verified": cuda_verified,
        "mps_available": mps_available,
        "mlx_available": mlx_available,
        "accelerator_available": accelerator_available,
        "deep_import_verified": deep_import_verified,
        "preferred_accelerator": pref,
        "preference_honored": preference_honored,
        "fallback_reason": fallback_reason,
        "probe_mode": (
            str(best.get("probe_mode"))
            if best and best.get("probe_mode")
            else ("deep_import" if deep_import else "find_spec")
        ),
        "rejected_candidates": rejected_candidates,
        "espeak_ng_path": espeak_ng_path,
        "ffmpeg": ffmpeg_path,
        "ffmpeg_path": ffmpeg_path,
        "ffprobe": ffprobe_path,
        "ffprobe_path": ffprobe_path,
        "candidates_probed": len(probed),
        "explicit_python": explicit_python,
        "explicit_python_error": explicit_python_error,
        "fast_probe_timeout_s": fast_timeout,
        "deep_probe_timeout_s": deep_timeout,
        "mlx_model_env": str(eff_env.get("FRACTALPUS_KOKORO_MLX_MODEL", "")).strip() or None,
        "onnx_model_env": str(eff_env.get("FRACTALPUS_KOKORO_ONNX_MODEL", "")).strip() or None,
        "onnx_voices_env": str(eff_env.get("FRACTALPUS_KOKORO_ONNX_VOICES", "")).strip() or None,
        "mps_fallback_enabled": (
            plat == "darwin" or str(eff_env.get("PYTORCH_ENABLE_MPS_FALLBACK", "")).strip() == "1"
        ),
    }


__all__ = [
    "BACKEND_RANKS",
    "BACKEND_RANK_CPU",
    "BACKEND_RANK_CUDA",
    "BACKEND_RANK_MLX",
    "BACKEND_RANK_MPS",
    "BACKEND_RANK_ONNX",
    "CLI_ENTRYPOINTS",
    "CONDA_HOME_NAMES",
    "CONDA_SYSTEM_RELPATHS",
    "DEEP_PROBE_SCRIPT",
    "DEEP_PROBE_TIMEOUT_S",
    "FAST_PROBE_SCRIPT",
    "MACOS_CHILD_ENV_PRELUDE",
    "MACOS_ESPEAK_DYLIBS",
    "PROBE_TIMEOUT_ENV_VAR",
    "PROBE_TIMEOUT_S",
    "build_subprocess_env",
    "candidate_interpreters",
    "clear_probe_cache",
    "discover_accelerator_runtime",
    "discover_espeak_ng_path",
    "macos_extra_bin_dirs",
    "probe_python_interpreter",
    "rank_backend_candidate",
    "resolve_probe_timeout_s",
    "run_probe_subprocess",
    "shebang_interpreter",
    "which_tool",
]
