"""Dynamic Kokoro-82M multi-backend interpreter discovery and batch synthesis."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

KOKORO_SAMPLE_RATE = 24000
_PROBE_TIMEOUT_S = 12.0
_DEEP_PROBE_TIMEOUT_S = 45.0
_CLI_ENTRYPOINTS = ("mlx_audio.tts.generate", "kokoro-tts", "kokoro")
_CONDA_HOME_NAMES = ("miniforge3", "mambaforge", "miniconda3", "anaconda3", "micromamba")
_CONDA_SYSTEM_RELPATHS = (
    ("Caskroom", "miniforge", "base"),
    ("Caskroom", "miniconda", "base"),
    ("Caskroom", "mambaforge", "base"),
    ("anaconda3",),
    ("miniforge3",),
    ("miniconda3",),
)
_MACOS_ESPEAK_DYLIBS = (
    "/opt/homebrew/lib/libespeak-ng.dylib",
    "/opt/homebrew/opt/espeak-ng/lib/libespeak-ng.dylib",
    "/usr/local/lib/libespeak-ng.dylib",
    "/usr/local/opt/espeak-ng/lib/libespeak-ng.dylib",
)
_PYTHON_BIN_RE = re.compile(r"^python3(?:\.\d+)?$")
_EXEC_SHEBANG_RE = re.compile(r"""exec['"]?\s+['"]([^'"]+)['"]""")

_MACOS_CHILD_ENV_PRELUDE = (
    "if sys.platform == 'darwin':\n"
    "    os.environ.setdefault('PYTORCH_ENABLE_MPS_FALLBACK', '1')\n"
    "    if not os.environ.get('PHONEMIZER_ESPEAK_LIBRARY', '').strip():\n"
    f"        for _p in {_MACOS_ESPEAK_DYLIBS!r}:\n"
    "            if os.path.isfile(_p):\n"
    "                os.environ['PHONEMIZER_ESPEAK_LIBRARY'] = _p\n"
    "                break\n"
)

_FAST_PROBE_SCRIPT = r"""
import importlib.util, json, sys
def _has(name):
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False
print(json.dumps({
    "python": sys.executable, "kokoro": _has("kokoro"), "soundfile": _has("soundfile"),
    "torch": _has("torch"), "mlx_audio": _has("mlx_audio"), "kokoro_onnx": _has("kokoro_onnx"),
    "cuda_available": None, "cuda_verified": False, "mps_available": None,
    "mlx_available": None, "gpu_name": None, "probe_mode": "find_spec",
}))
"""

_DEEP_PROBE_SCRIPT = (
    "import importlib, json, os, sys\n"
    + _MACOS_CHILD_ENV_PRELUDE
    + r"""
out = {
    "python": sys.executable, "kokoro": False, "soundfile": False, "torch": False,
    "mlx_audio": False, "kokoro_onnx": False, "cuda_available": None, "cuda_verified": False,
    "mps_available": False, "mlx_available": False, "gpu_name": None,
    "mps_gpu_name": None, "mlx_gpu_name": None, "probe_mode": "deep_import",
}
try:
    from kokoro import KPipeline  # noqa: F401
    out["kokoro"] = True
except Exception:
    pass
try:
    import soundfile  # noqa: F401
    out["soundfile"] = True
except Exception:
    pass
try:
    import torch
    cuda_ok = bool(torch.cuda.is_available())
    gpu_name = str(torch.cuda.get_device_name(0)) if cuda_ok else None
    mps_b = getattr(getattr(torch, "backends", None), "mps", None)
    try:
        mps_ok = bool(mps_b.is_available()) if mps_b is not None else False
    except Exception:
        mps_ok = False
    out.update({"torch": True, "cuda_available": cuda_ok, "cuda_verified": True, "mps_available": mps_ok, "gpu_name": gpu_name})
    if mps_ok:
        out["mps_gpu_name"] = "Apple Silicon (MPS)"
except Exception:
    pass
try:
    importlib.import_module("mlx_audio.tts")
    import mlx.core as mx
    metal = getattr(mx, "metal", None)
    mlx_ok = bool(metal.is_available()) if metal is not None and hasattr(metal, "is_available") else True
    mlx_gpu = None
    if mlx_ok and metal is not None and callable(getattr(metal, "device_info", None)):
        try:
            info = metal.device_info()
            mlx_gpu = str(info["device_name"]) if isinstance(info, dict) and info.get("device_name") else None
        except Exception:
            pass
    out.update({"mlx_audio": True, "mlx_available": mlx_ok})
    if mlx_ok:
        out["mlx_gpu_name"] = mlx_gpu or "Apple Silicon (MLX)"
except Exception:
    pass
try:
    from kokoro_onnx import Kokoro  # noqa: F401
    out["kokoro_onnx"] = True
except Exception:
    pass
print(json.dumps(out))
"""
)

_PROBE_SCRIPT = _DEEP_PROBE_SCRIPT

_BATCH_SYNTH_SCRIPT = (
    "import hashlib, inspect, json, os, re, sys, wave\n"
    "from pathlib import Path\n"
    + _MACOS_CHILD_ENV_PRELUDE
    + r"""
import numpy as np
try:
    import soundfile as sf
except Exception:
    sf = None

SAMPLE_RATE, SILENCE_RMS_THRESHOLD = 24000, 1e-4
LEAKED_SPEAKER_RE = re.compile(r"^\s*(?:Maya|Leo|Narrator|Host|Speaker)\s*:", re.IGNORECASE)
DEFAULT_MLX_MODELS = ("mlx-community/Kokoro-82M-bf16", "Prince-Canuma/Kokoro-82M-bf16", "hexgrad/Kokoro-82M")


def trim_tail(audio: np.ndarray, threshold: float = 0.003, keep_samples: int = 2400) -> np.ndarray:
    if audio.size == 0:
        return audio
    above = np.flatnonzero(np.abs(audio) > threshold)
    return audio[: min(audio.size, keep_samples)] if above.size == 0 else audio[: min(audio.size, int(above[-1]) + keep_samples)]


def write_wav(wav_path: Path, audio: np.ndarray, sample_rate: int) -> None:
    if sf is not None:
        sf.write(str(wav_path), audio, sample_rate, subtype="FLOAT")
        return
    with wave.open(str(wav_path), "wb") as wf:
        wf.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
        wf.writeframes((np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())


def _find_onnx_assets() -> tuple[Path, Path]:
    model_path = Path(m).expanduser() if (m := os.environ.get("FRACTALPUS_KOKORO_ONNX_MODEL", "").strip()) else None
    voices_path = Path(v).expanduser() if (v := os.environ.get("FRACTALPUS_KOKORO_ONNX_VOICES", "").strip()) else None
    dirs = [Path.cwd(), Path.home() / ".cache" / "kokoro-onnx", Path.home() / ".cache" / "kokoro_onnx", Path.home() / ".local" / "share" / "kokoro-onnx", Path.home() / ".cache" / "huggingface" / "hub"]
    for base in [d for d in dirs if d.is_dir()]:
        if model_path is None:
            model_path = next((base / n for n in ("kokoro-v1.0.onnx", "kokoro-v0_19.onnx", "kokoro.onnx") if (base / n).is_file()), None) or next((p for p in sorted(base.rglob("kokoro*.onnx")) if p.is_file()), None)
        if voices_path is None:
            voices_path = next((base / n for n in ("voices-v1.0.bin", "voices.bin", "voices.json") if (base / n).is_file()), None) or next((p for pat in ("voices*.bin", "voices*.json") for p in sorted(base.rglob(pat)) if p.is_file()), None)
    if not (model_path and model_path.is_file() and voices_path and voices_path.is_file()):
        raise RuntimeError("kokoro_onnx model/voices files not found. Set FRACTALPUS_KOKORO_ONNX_MODEL and FRACTALPUS_KOKORO_ONNX_VOICES.")
    return model_path, voices_path


def _init_mlx_backend(state: dict[str, object]):
    import mlx.core as mx
    try:
        from mlx_audio.tts.utils import load_model
    except Exception:
        from mlx_audio.tts import load_model
    env_model = os.environ.get("FRACTALPUS_KOKORO_MLX_MODEL", "").strip()
    model_ids = [env_model] if env_model else list(DEFAULT_MLX_MODELS)
    model, last_exc = None, None
    for mid in model_ids:
        try:
            model = load_model(mid)
            break
        except Exception as exc:
            last_exc = exc
    if model is None:
        raise RuntimeError(f"Failed to load mlx_audio Kokoro model ({model_ids}): {last_exc}")
    metal, gpu_name = getattr(mx, "metal", None), "Apple Silicon (MLX)"
    try:
        info = metal.device_info() if metal and callable(getattr(metal, "device_info", None)) else None
        gpu_name = str(info["device_name"]) if isinstance(info, dict) and info.get("device_name") else gpu_name
    except Exception:
        pass
    state.update({"backend": "mlx_audio", "device": "mlx", "gpu_name": gpu_name})
    use_lang = "lang_code" in inspect.signature(model.generate).parameters

    def _synth(text: str, voice: str, speed: float) -> list[np.ndarray]:
        kw = {"text": text, "voice": voice, "speed": speed, **({"lang_code": "a"} if use_lang else {})}
        parts = []
        for res in model.generate(**kw):
            if (arr := np.asarray(getattr(res, "audio", res), dtype=np.float32).reshape(-1)).size > 0:
                parts.append(arr)
            if sr := getattr(res, "sample_rate", None):
                state["sample_rate"] = int(sr)
        return parts
    return _synth


def _init_kokoro_backend(state: dict[str, object]):
    import torch
    from kokoro import KPipeline
    cuda_ok = bool(torch.cuda.is_available())
    mps_b = getattr(getattr(torch, "backends", None), "mps", None)
    mps_ok = bool(mps_b.is_available()) if mps_b is not None else False
    device, gpu_name = ("cuda", str(torch.cuda.get_device_name(0))) if cuda_ok else (("mps", "Apple Silicon (MPS)") if mps_ok else ("cpu", "cpu"))
    try:
        pipeline = KPipeline(lang_code="a", repo_id="hexgrad/Kokoro-82M", device=device)
    except Exception:
        if device != "mps":
            raise
        device, gpu_name = "cpu", "cpu"
        pipeline = KPipeline(lang_code="a", repo_id="hexgrad/Kokoro-82M", device="cpu")
    state.update({"backend": "kokoro", "device": device, "gpu_name": gpu_name})
    holder = {"pipeline": pipeline}

    def _synth(text: str, voice: str, speed: float) -> list[np.ndarray]:
        def _run() -> list[np.ndarray]:
            return [arr for _, _, audio in holder["pipeline"](text, voice=voice, speed=speed) if (arr := np.asarray(audio, dtype=np.float32).reshape(-1)).size > 0]
        try:
            return _run()
        except Exception:
            if state["device"] != "mps":
                raise
            holder["pipeline"] = KPipeline(lang_code="a", repo_id="hexgrad/Kokoro-82M", device="cpu")
            state.update({"device": "cpu", "gpu_name": "cpu"})
            return _run()
    return _synth


def _init_onnx_backend(state: dict[str, object]):
    from kokoro_onnx import Kokoro
    engine = Kokoro(*(str(p) for p in _find_onnx_assets()))
    state.update({"backend": "kokoro_onnx", "device": "onnx", "gpu_name": "onnx"})

    def _synth(text: str, voice: str, speed: float) -> list[np.ndarray]:
        samples, sr = engine.create(text, voice=voice, speed=speed, lang="en-us")
        if sr:
            state["sample_rate"] = int(sr)
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        return [arr] if arr.size > 0 else []
    return _synth


def _select_synthesizer(requested: str, state: dict[str, object]):
    factories = {"mlx_audio": _init_mlx_backend, "kokoro": _init_kokoro_backend, "kokoro_onnx": _init_onnx_backend}
    if requested in factories:
        return factories[requested](state)
    errors = []
    for name in ("mlx_audio", "kokoro", "kokoro_onnx"):
        try:
            return factories[name](state)
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    raise RuntimeError("No Kokoro synthesis backend available: " + "; ".join(errors))


def main() -> int:
    cue_path, out_dir = Path(sys.argv[1]), Path(sys.argv[2])
    speed = float(sys.argv[3]) if len(sys.argv) > 3 else 1.0
    requested = str(sys.argv[4]).strip() if len(sys.argv) > 4 else "auto"
    cue_sheet = json.loads(cue_path.read_text(encoding="utf-8"))
    chapters_dir = out_dir / "chapters"
    chapters_dir.mkdir(parents=True, exist_ok=True)
    state: dict[str, object] = {"backend": "kokoro", "device": "cpu", "gpu_name": "cpu", "sample_rate": SAMPLE_RATE}
    synth_fn = _select_synthesizer(requested, state)

    chapter_records, voice_counts = [], {}
    total_samples = missing_segments = silent_chapters = leaked_speaker_prefixes = 0
    for ch in cue_sheet.get("chapters", []):
        ch_id = str(ch.get("id") or f"ch_{len(chapter_records) + 1:02d}")
        segments = ch.get("segments", [])
        checksum = hashlib.sha256(json.dumps({"segments": segments, "speed": speed}, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        wav_path, meta_path = chapters_dir / f"{ch_id}.wav", chapters_dir / f"{ch_id}.meta.json"
        if wav_path.is_file() and meta_path.is_file():
            try:
                cached = json.loads(meta_path.read_text(encoding="utf-8"))
                if cached.get("checksum") == checksum and not cached.get("is_silent", True) and int(cached.get("missing_segments", 0)) == 0:
                    chapter_records.append(cached)
                    total_samples += int(cached.get("samples", 0))
                    leaked_speaker_prefixes += int(cached.get("leaked_speaker_prefixes", 0))
                    for v, cnt in (cached.get("voice_counts") or {}).items():
                        voice_counts[v] = voice_counts.get(v, 0) + int(cnt)
                    continue
            except Exception:
                pass

        chunks: list[np.ndarray] = []
        ch_voices: dict[str, int] = {}
        ch_missing = ch_leaked = 0
        for seg in segments:
            text = str(seg.get("text") or "").strip()
            voice, pause_ms = str(seg.get("voice") or "af_heart"), int(seg.get("pause_ms_after", 250))
            if not text:
                continue
            ch_leaked += int(bool(LEAKED_SPEAKER_RE.search(text)))
            try:
                parts = synth_fn(text, voice, speed)
            except Exception:
                ch_missing += 1
                continue
            if not parts:
                ch_missing += 1
                continue
            chunks.append(trim_tail(np.concatenate(parts)))
            if pause_ms > 0 and (pad := int(int(state["sample_rate"]) * (pause_ms / 1000.0))) > 0:
                chunks.append(np.zeros(pad, dtype=np.float32))
            ch_voices[voice] = ch_voices.get(voice, 0) + 1

        sr = int(state["sample_rate"])
        chapter_audio = np.concatenate(chunks) if chunks else np.zeros(sr, dtype=np.float32)
        rms = float(np.sqrt(np.mean(np.square(chapter_audio)))) if chapter_audio.size else 0.0
        is_silent = rms < SILENCE_RMS_THRESHOLD
        silent_chapters += int(is_silent)
        write_wav(wav_path, chapter_audio, sr)
        total_samples += int(chapter_audio.size)
        missing_segments += ch_missing
        leaked_speaker_prefixes += ch_leaked
        for v, cnt in ch_voices.items():
            voice_counts[v] = voice_counts.get(v, 0) + cnt
        rec = {
            "id": ch_id, "title": str(ch.get("title") or ch_id), "wav_path": str(wav_path),
            "checksum": checksum, "samples": int(chapter_audio.size),
            "duration_seconds": round(float(chapter_audio.size) / float(sr), 3),
            "rms": round(rms, 6), "is_silent": is_silent, "missing_segments": ch_missing,
            "leaked_speaker_prefixes": ch_leaked, "voice_counts": ch_voices, "resumed": False,
        }
        meta_path.write_text(json.dumps(rec, indent=2, sort_keys=True), encoding="utf-8")
        chapter_records.append(rec)

    sr = int(state["sample_rate"])
    manifest = {
        "schema": "SynthManifestV1", "sample_rate": sr, "backend": str(state["backend"]),
        "device": str(state["device"]), "gpu_name": str(state["gpu_name"]),
        "total_samples": total_samples,
        "actual_duration_seconds": round(float(total_samples) / float(sr), 3) if sr else 0.0,
        "missing_segments": missing_segments, "silent_chapters": silent_chapters,
        "leaked_speaker_prefixes": leaked_speaker_prefixes,
        "voice_counts": voice_counts, "chapters": chapter_records,
    }
    (out_dir / "synth_manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(manifest))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""
)


def _macos_extra_bin_dirs(home: Path) -> list[Path]:
    return [Path("/opt/homebrew/bin"), Path("/usr/local/bin"), home / ".local" / "bin"]


def _build_subprocess_env(
    base_env: Mapping[str, str] | None = None, *, platform: str | None = None,
    home: Path | None = None, extra_bin_dirs: Sequence[Path] | None = None,
    espeak_candidates: Sequence[Path] | None = None,
) -> dict[str, str]:
    """Build subprocess environment with macOS GUI PATH, espeak-ng, and MPS fallback."""
    env = dict(os.environ) if base_env is None else dict(base_env)
    if (sys.platform if platform is None else platform) != "darwin":
        return env
    add_dirs = list(extra_bin_dirs) if extra_bin_dirs is not None else _macos_extra_bin_dirs(Path.home() if home is None else home)
    existing = [p for p in env.get("PATH", "").split(":") if p]
    for d in add_dirs:
        if (s := d.as_posix()) and s not in existing:
            existing.append(s)
    env["PATH"] = ":".join(existing)
    if not env.get("PHONEMIZER_ESPEAK_LIBRARY", "").strip():
        dylibs = tuple(espeak_candidates) if espeak_candidates is not None else tuple(Path(p) for p in _MACOS_ESPEAK_DYLIBS)
        if found_dylib := next((str(p) for p in dylibs if p.is_file()), None):
            env["PHONEMIZER_ESPEAK_LIBRARY"] = found_dylib
    if not env.get("PYTORCH_ENABLE_MPS_FALLBACK", "").strip():
        env["PYTORCH_ENABLE_MPS_FALLBACK"] = "1"
    return env


def _which_tool(
    name: str, *, platform: str | None = None,
    extra_dirs: Sequence[Path] | None = None, home: Path | None = None,
) -> str | None:
    """Resolve an executable on PATH, falling back to Homebrew/local dirs on macOS."""
    if found := shutil.which(name):
        return found
    if (sys.platform if platform is None else platform) != "darwin" and extra_dirs is None:
        return None
    dirs = list(extra_dirs) if extra_dirs is not None else _macos_extra_bin_dirs(Path.home() if home is None else home)
    if path_str := os.pathsep.join(str(d) for d in dirs if d.is_dir()):
        if found := shutil.which(name, path=path_str):
            return found
    return next((str(d / name) for d in dirs if (d / name).is_file() and (os.name == "nt" or os.access(d / name, os.X_OK))), None)


def _shebang_interpreter(
    script_path: Path, *, platform: str | None = None,
    extra_dirs: Sequence[Path] | None = None, home: Path | None = None,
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
            resolved = _which_tool(tok, platform=platform, extra_dirs=extra_dirs, home=home) if "python" in tok.lower() else None
            return Path(resolved) if resolved else None
        return None
    cand = Path(parts[0])
    return cand if cand.is_file() and "python" in cand.name.lower() else None


def _candidate_interpreters(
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
    sys_prefixes = list(system_prefixes) if system_prefixes is not None else ([Path("/opt/homebrew"), Path("/usr/local")] if is_posix else [])
    bin_dirs = list(extra_bin_dirs) if extra_bin_dirs is not None else (_macos_extra_bin_dirs(resolved_home) if plat == "darwin" else [])
    candidates: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        key = os.path.normcase(os.path.abspath(str(p)))
        if key not in seen and p.is_file():
            seen.add(key)
            candidates.append(p)

    def _add_env_dir(env_dir: Path) -> None:
        rels = (Path("bin") / "python3", Path("bin") / "python") if is_posix else (Path("python.exe"), Path("Scripts") / "python.exe")
        for rel in rels:
            if (env_dir / rel).is_file():
                _add(env_dir / rel)
                return

    def _add_subdirs(parent: Path) -> None:
        try:
            for child in (sorted(parent.iterdir()) if parent.is_dir() else ()):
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
    for cli_name in _CLI_ENTRYPOINTS:
        if cli_path := _which_tool(cli_name, platform=plat, extra_dirs=bin_dirs, home=resolved_home):
            if interp := _shebang_interpreter(Path(cli_path), platform=plat, extra_dirs=bin_dirs, home=resolved_home):
                _add(interp)

    for venv_dir in (resolved_cwd / ".venv", resolved_cwd / "venv", resolved_home / ".venv"):
        _add_env_dir(venv_dir)
    try:
        for entry in (sorted(resolved_home.iterdir()) if resolved_home.is_dir() else ()):
            if entry.is_dir() and entry.name.lower().startswith(("kokoro", "tts", "mlx")):
                _add_env_dir(entry / ".venv")
                _add_env_dir(entry / "venv")
    except OSError:
        pass

    for base_name in _CONDA_HOME_NAMES:
        _add_conda_base(resolved_home / base_name)
    if (conda_envs_txt := resolved_home / ".conda" / "environments.txt").is_file():
        try:
            for line in conda_envs_txt.read_text(encoding="utf-8", errors="replace").splitlines():
                if (stripped := line.strip()) and not stripped.startswith("#"):
                    _add_env_dir(Path(stripped).expanduser())
        except OSError:
            pass

    for prefix in sys_prefixes:
        for rel_parts in _CONDA_SYSTEM_RELPATHS:
            _add_conda_base(prefix.joinpath(*rel_parts))
    for rel_tool in ((".local", "share", "uv", "tools"), ("Library", "Application Support", "uv", "tools"), (".local", "pipx", "venvs"), ("Library", "Application Support", "pipx", "venvs")):
        _add_subdirs(resolved_home.joinpath(*rel_tool))
    try:
        for ver_dir in (sorted((resolved_home / ".pyenv" / "versions").iterdir()) if (resolved_home / ".pyenv" / "versions").is_dir() else ()):
            if ver_dir.is_dir():
                _add_env_dir(ver_dir)
                _add_subdirs(ver_dir / "envs")
    except OSError:
        pass

    if is_posix:
        for prefix in sys_prefixes:
            _add_bin_pythons(prefix / "bin")
            try:
                for py_opt in (sorted((prefix / "opt").glob("python@3.*")) if (prefix / "opt").is_dir() else ()):
                    if py_opt.is_dir():
                        _add_bin_pythons(py_opt / "bin")
            except OSError:
                continue
    return candidates


def _run_subprocess(cmd: list[str], *, timeout: float, use_macos_env: bool = False) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "shell": False, "capture_output": True, "text": True, "encoding": "utf-8",
        "errors": "replace", "timeout": timeout, "check": False,
        **windows_silent_subprocess_kwargs(),
    }
    if use_macos_env and sys.platform == "darwin":
        kwargs["env"] = _build_subprocess_env()
    try:
        return subprocess.run(cmd, **kwargs)
    except TypeError as exc:
        if "env" in kwargs and "multiple values for keyword argument 'env'" in str(exc):
            kwargs.pop("env", None)
            return subprocess.run(cmd, **kwargs)
        raise


def _probe_python(python_path: Path, *, timeout_s: float | None = None, deep_import: bool = False) -> dict[str, Any] | None:
    effective_timeout = (_DEEP_PROBE_TIMEOUT_S if deep_import else _PROBE_TIMEOUT_S) if timeout_s is None else timeout_s
    try:
        proc = _run_subprocess([str(python_path), "-c", _DEEP_PROBE_SCRIPT if deep_import else _FAST_PROBE_SCRIPT], timeout=effective_timeout, use_macos_env=deep_import)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not (raw := (proc.stdout or "").strip()):
        return None
    try:
        parsed = json.loads(raw)
        return dict(parsed) if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _select_backend_and_rank(info: Mapping[str, Any], *, deep_import: bool) -> tuple[int, str, str | None, str | None] | None:
    """Return ``(rank, backend, device, gpu_name)`` for the strongest working backend."""
    kokoro_ready = bool(info.get("kokoro") and info.get("soundfile") and info.get("torch"))
    mlx_ready, onnx_ready = bool(info.get("mlx_audio")), bool(info.get("kokoro_onnx"))
    if not deep_import:
        return (4, "mlx_audio", None, None) if mlx_ready else ((2, "kokoro", None, None) if kokoro_ready else ((1, "kokoro_onnx", None, None) if onnx_ready else None))

    options: list[tuple[int, str, str | None, str | None]] = []
    if kokoro_ready:
        if info.get("cuda_available"):
            options.append((5, "kokoro", "cuda", info.get("gpu_name")))
        elif info.get("mps_available"):
            options.append((3, "kokoro", "mps", str(info.get("mps_gpu_name") or info.get("gpu_name") or "Apple Silicon (MPS)")))
        else:
            options.append((1, "kokoro", "cpu", None))
    if mlx_ready:
        options.append((4, "mlx_audio", "mlx", str(info.get("mlx_gpu_name") or info.get("gpu_name") or "Apple Silicon (MLX)")) if info.get("mlx_available") else (1, "mlx_audio", "cpu", None))
    if onnx_ready:
        options.append((1, "kokoro_onnx", "onnx", None))
    return max(options, key=lambda item: item[0]) if options else None


def discover_kokoro_runtime(
    *, timeout_s: float | None = None, deep_import: bool = True,
    candidates: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Dynamically discover a Kokoro-capable Python interpreter and ffmpeg/ffprobe."""
    ffmpeg_path, ffprobe_path = _which_tool("ffmpeg"), _which_tool("ffprobe")
    fast_timeout = _PROBE_TIMEOUT_S if timeout_s is None else timeout_s
    deep_timeout = _DEEP_PROBE_TIMEOUT_S if timeout_s is None else timeout_s
    early_stop_rank = 4 if sys.platform == "darwin" else 5
    probed: list[dict[str, Any]] = []
    best: dict[str, Any] | None = None
    best_rank, best_backend, best_device, best_gpu_name = -1, None, None, None
    candidate_paths = _candidate_interpreters() if candidates is None else [Path(c) for c in candidates]

    for candidate in candidate_paths:
        if (fast_info := _probe_python(candidate, timeout_s=fast_timeout, deep_import=False)) is None:
            continue
        if (fast_choice := _select_backend_and_rank(fast_info, deep_import=False)) is None:
            probed.append(fast_info)
            continue
        if not deep_import:
            probed.append(fast_info)
            best, (best_rank, best_backend, best_device, best_gpu_name) = fast_info, fast_choice
            break
        if (deep_info := _probe_python(candidate, timeout_s=deep_timeout, deep_import=True)) is None:
            probed.append(fast_info)
            continue
        probed.append(deep_info)
        choice = _select_backend_and_rank(deep_info, deep_import=True)
        if choice is not None and choice[0] > best_rank:
            best, (best_rank, best_backend, best_device, best_gpu_name) = deep_info, choice
            if best_rank >= early_stop_rank:
                break

    if not deep_import:
        cuda_available = mps_available = mlx_available = accelerator_available = None
        cuda_verified = False
    elif best is None:
        cuda_available = cuda_verified = mps_available = mlx_available = accelerator_available = False
    else:
        raw_cuda = best.get("cuda_available")
        cuda_verified = bool(best.get("cuda_verified", raw_cuda is not None))
        cuda_available = bool(raw_cuda) if raw_cuda is not None else False
        mps_available, mlx_available = bool(best.get("mps_available", False)), bool(best.get("mlx_available", False))
        accelerator_available = bool(cuda_available or mps_available or mlx_available)

    return {
        "available": best is not None, "python": best.get("python") if best else None,
        "cuda_available": cuda_available, "cuda_verified": cuda_verified,
        "mps_available": mps_available, "mlx_available": mlx_available,
        "accelerator_available": accelerator_available, "backend": best_backend,
        "device": best_device, "gpu_name": best_gpu_name,
        "probe_mode": str(best.get("probe_mode")) if best and best.get("probe_mode") else ("deep_import" if deep_import else "find_spec"),
        "ffmpeg": ffmpeg_path, "ffprobe": ffprobe_path, "candidates_probed": len(probed),
    }


def run_kokoro_batch(
    cue_sheet_path: Path | str, out_dir: Path | str, *, python_exe: str | None = None,
    candidates: Sequence[Path | str] | None = None, speed: float = 1.0,
    workers: int = 1, timeout_s: float = 3600.0,
) -> dict[str, Any]:
    """Run single-process or chapter-sharded multi-process Kokoro synthesis for a ``CueSheetV1`` file."""
    cue_path, out_path = Path(cue_sheet_path), Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    py, backend = python_exe, "auto"
    if not py:
        runtime = discover_kokoro_runtime(deep_import=True, candidates=candidates)
        if not runtime["available"] or not runtime["python"]:
            raise RuntimeError(
                "No Kokoro-capable Python interpreter found. "
                "Set FRACTALPUS_KOKORO_PYTHON or install mlx-audio, kokoro + soundfile, or kokoro-onnx."
            )
        py, backend = str(runtime["python"]), str(runtime.get("backend") or "auto")

    runner_script = out_path / "_kokoro_batch_runner.py"
    runner_script.write_text(_BATCH_SYNTH_SCRIPT, encoding="utf-8")
    worker_count = max(1, int(workers))
    try:
        loaded = json.loads(cue_path.read_text(encoding="utf-8"))
        cue_sheet: dict[str, Any] = loaded if isinstance(loaded, dict) else {}
    except (OSError, json.JSONDecodeError):
        cue_sheet = {}
    chapters = cue_sheet.get("chapters") if isinstance(cue_sheet.get("chapters"), list) else []

    if worker_count <= 1 or len(chapters) <= 1:
        proc = _run_subprocess([py, str(runner_script), str(cue_path), str(out_path), str(speed), backend], timeout=timeout_s, use_macos_env=True)
        if proc.returncode != 0:
            raise RuntimeError(f"Kokoro batch synthesis failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        manifest_path = out_path / "synth_manifest.json"
        return json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else json.loads((proc.stdout or "{}").strip())

    seen_ids: set[str] = set()
    normalized_chapters: list[dict[str, Any]] = []
    for idx, ch in enumerate(chapters):
        ch_copy = dict(ch) if isinstance(ch, dict) else {}
        ch_id = str(ch_copy.get("id") or "").strip()
        if not ch_id or ch_id in seen_ids:
            ch_id = f"ch_{idx + 1:02d}"
            while ch_id in seen_ids:
                ch_id = f"{ch_id}_{idx + 1:02d}"
        ch_copy["id"] = ch_id
        seen_ids.add(ch_id)
        normalized_chapters.append(ch_copy)

    shard_count = min(worker_count, len(normalized_chapters))
    shards: list[list[tuple[int, dict[str, Any]]]] = [[] for _ in range(shard_count)]
    for idx, ch in enumerate(normalized_chapters):
        shards[idx % shard_count].append((idx, ch))

    def _run_shard(spec: tuple[int, Path, Path, list[int]]) -> tuple[int, dict[str, Any], list[int], Path]:
        s_idx, shard_dir, shard_cue_path, orig_indices = spec
        proc = _run_subprocess([py, str(runner_script), str(shard_cue_path), str(shard_dir), str(speed), backend], timeout=timeout_s, use_macos_env=True)
        if proc.returncode != 0:
            raise RuntimeError(f"Kokoro shard {s_idx} synthesis failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        smp = shard_dir / "synth_manifest.json"
        return s_idx, (json.loads(smp.read_text(encoding="utf-8")) if smp.is_file() else json.loads((proc.stdout or "{}").strip())), orig_indices, shard_dir

    merged_chapters_dir = out_path / "chapters"
    merged_chapters_dir.mkdir(parents=True, exist_ok=True)
    ordered_records: list[tuple[int, dict[str, Any]]] = []
    voice_counts: dict[str, int] = {}
    total_samples = missing_segments = silent_chapters = leaked_speaker_prefixes = 0
    sample_rate, manifest_backend, device, gpu_name = KOKORO_SAMPLE_RATE, (backend if backend != "auto" else "kokoro"), "cpu", "cpu"

    with ExitStack() as stack:
        shard_specs: list[tuple[int, Path, Path, list[int]]] = []
        for s_idx, shard_items in enumerate(shards):
            shard_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="kokoro_shard_", dir=out_path)))
            shard_cue = {**cue_sheet, "chapters": [ch for _, ch in shard_items]}
            shard_cue_path = shard_dir / "cue_sheet.json"
            shard_cue_path.write_text(json.dumps(shard_cue, indent=2, sort_keys=True), encoding="utf-8")
            shard_specs.append((s_idx, shard_dir, shard_cue_path, [orig_idx for orig_idx, _ in shard_items]))
        with ThreadPoolExecutor(max_workers=shard_count) as pool:
            shard_results = list(pool.map(_run_shard, shard_specs))

        for pos, (_s_idx, sm, orig_indices, _sd) in enumerate(shard_results):
            if pos == 0:
                sample_rate = int(sm.get("sample_rate") or KOKORO_SAMPLE_RATE)
                manifest_backend = str(sm.get("backend") or manifest_backend)
                device, gpu_name = str(sm.get("device") or "cpu"), str(sm.get("gpu_name") or "cpu")
            total_samples += int(sm.get("total_samples") or 0)
            missing_segments += int(sm.get("missing_segments") or 0)
            silent_chapters += int(sm.get("silent_chapters") or 0)
            leaked_speaker_prefixes += int(sm.get("leaked_speaker_prefixes") or 0)
            for v, cnt in (sm.get("voice_counts") or {}).items():
                voice_counts[str(v)] = voice_counts.get(str(v), 0) + int(cnt)
            for local_idx, rec in enumerate(sm.get("chapters") or []):
                orig_idx = orig_indices[local_idx] if local_idx < len(orig_indices) else len(ordered_records) + local_idx
                rec_copy = dict(rec)
                if raw_wav := rec_copy.get("wav_path"):
                    src_wav = Path(str(raw_wav))
                    if src_wav.is_file():
                        dest_wav = merged_chapters_dir / src_wav.name
                        if src_wav.resolve() != dest_wav.resolve():
                            shutil.move(str(src_wav), str(dest_wav))
                        rec_copy["wav_path"] = str(dest_wav)
                        if (src_meta := src_wav.with_suffix(".meta.json")).is_file():
                            dest_meta = merged_chapters_dir / src_meta.name
                            if src_meta.resolve() != dest_meta.resolve():
                                shutil.move(str(src_meta), str(dest_meta))
                ordered_records.append((orig_idx, rec_copy))

    ordered_records.sort(key=lambda item: item[0])
    manifest = {
        "schema": "SynthManifestV1", "sample_rate": sample_rate, "backend": manifest_backend,
        "device": device, "gpu_name": gpu_name, "total_samples": total_samples,
        "actual_duration_seconds": round(float(total_samples) / float(sample_rate), 3) if sample_rate else 0.0,
        "missing_segments": missing_segments, "silent_chapters": silent_chapters,
        "leaked_speaker_prefixes": leaked_speaker_prefixes, "voice_counts": voice_counts,
        "chapters": [rec for _, rec in ordered_records],
    }
    (out_path / "synth_manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    return manifest
