"""Dynamic Kokoro-82M multi-backend interpreter discovery and batch synthesis."""

from __future__ import annotations

import json
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from fractalpus.podcast.accelerator_discovery import CLI_ENTRYPOINTS as _CLI_ENTRYPOINTS  # noqa: F401
from fractalpus.podcast.accelerator_discovery import (
    CONDA_HOME_NAMES as _CONDA_HOME_NAMES,  # noqa: F401
)
from fractalpus.podcast.accelerator_discovery import (
    CONDA_SYSTEM_RELPATHS as _CONDA_SYSTEM_RELPATHS,  # noqa: F401
)
from fractalpus.podcast.accelerator_discovery import (
    DEEP_PROBE_SCRIPT as _DEEP_PROBE_SCRIPT,
)
from fractalpus.podcast.accelerator_discovery import (
    DEEP_PROBE_TIMEOUT_S as _DEEP_PROBE_TIMEOUT_S,  # noqa: F401
)
from fractalpus.podcast.accelerator_discovery import (
    FAST_PROBE_SCRIPT as _FAST_PROBE_SCRIPT,  # noqa: F401
)
from fractalpus.podcast.accelerator_discovery import (
    MACOS_CHILD_ENV_PRELUDE as _MACOS_CHILD_ENV_PRELUDE,
)
from fractalpus.podcast.accelerator_discovery import (
    MACOS_ESPEAK_DYLIBS as _MACOS_ESPEAK_DYLIBS,  # noqa: F401
)
from fractalpus.podcast.accelerator_discovery import (
    PROBE_TIMEOUT_ENV_VAR as _PROBE_TIMEOUT_ENV_VAR,  # noqa: F401
)
from fractalpus.podcast.accelerator_discovery import PROBE_TIMEOUT_S as _PROBE_TIMEOUT_S  # noqa: F401
from fractalpus.podcast.accelerator_discovery import (
    build_subprocess_env as _build_subprocess_env,  # noqa: F401
)
from fractalpus.podcast.accelerator_discovery import (
    candidate_interpreters as _candidate_interpreters,  # noqa: F401
)
from fractalpus.podcast.accelerator_discovery import (
    clear_probe_cache,  # noqa: F401
    discover_accelerator_runtime,
    probe_python_interpreter,
    resolve_probe_timeout_s,  # noqa: F401
)
from fractalpus.podcast.accelerator_discovery import (
    macos_extra_bin_dirs as _macos_extra_bin_dirs,  # noqa: F401
)
from fractalpus.podcast.accelerator_discovery import (
    rank_backend_candidate as _select_backend_and_rank,  # noqa: F401
)
from fractalpus.podcast.accelerator_discovery import (
    run_probe_subprocess as _run_subprocess,
)
from fractalpus.podcast.accelerator_discovery import (
    shebang_interpreter as _shebang_interpreter,  # noqa: F401
)
from fractalpus.podcast.accelerator_discovery import which_tool as _which_tool  # noqa: F401

KOKORO_SAMPLE_RATE = 24000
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
LEAKED_SPEAKER_RE = re.compile(
    r"^\s*(?:[-•*]\s+)?(?:\*\*)?\[?(?:Maya|Leo|Narrator|(?:Co-?)?Host(?:\s*\d+)?|Guest(?:\s*[A-Za-z0-9]+)?|Interviewer(?:\s*\d+)?|Speaker(?:[_\s-]*[A-Za-z0-9]+)?)\]?\s*(?::\*\*|\*\*:|:)",
    re.IGNORECASE,
)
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
    cuda_ok = False
    gpu_name = "cpu"
    try:
        if bool(torch.cuda.is_available()):
            count_fn = getattr(torch.cuda, "device_count", None)
            if (int(count_fn()) if callable(count_fn) else 1) > 0:
                name = str(torch.cuda.get_device_name(0))
                if name.strip():
                    cuda_ok, gpu_name = True, name
    except Exception:
        cuda_ok, gpu_name = False, "cpu"
    mps_b = getattr(getattr(torch, "backends", None), "mps", None)
    mps_ok = bool(mps_b.is_available()) if mps_b is not None else False
    device, gpu_name = ("cuda", gpu_name) if cuda_ok else (("mps", "Apple Silicon (MPS)") if mps_ok else ("cpu", "cpu"))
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


def _probe_python(
    python_path: Path,
    *,
    timeout_s: float | None = None,
    deep_import: bool = False,
    env: Mapping[str, str] | None = None,
    use_cache: bool = True,
) -> dict[str, Any] | None:
    return probe_python_interpreter(
        python_path,
        timeout_s=timeout_s,
        deep_import=deep_import,
        runner=_run_subprocess,
        env=env,
        use_cache=use_cache,
    )


def discover_kokoro_runtime(
    *,
    timeout_s: float | None = None,
    deep_import: bool = True,
    candidates: Sequence[Path | str] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Dynamically discover a Kokoro-capable Python interpreter and ffmpeg/ffprobe."""
    return discover_accelerator_runtime(
        timeout_s=timeout_s,
        deep_import=deep_import,
        candidates=candidates,
        runner=_run_subprocess,
        env=env,
    )


def run_kokoro_batch(
    cue_sheet_path: Path | str, out_dir: Path | str, *, python_exe: str | None = None,
    candidates: Sequence[Path | str] | None = None, speed: float = 1.0,
    workers: int = 1, timeout_s: float = 3600.0,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run single-process or chapter-sharded multi-process Kokoro synthesis for a ``CueSheetV1`` file."""
    cue_path, out_path = Path(cue_sheet_path), Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    py, backend = python_exe, "auto"
    if not py:
        runtime = discover_kokoro_runtime(deep_import=True, candidates=candidates, env=env)
        if not runtime["available"] or not runtime["python"]:
            if runtime.get("explicit_python"):
                detail = runtime.get("explicit_python_error") or (
                    f"FRACTALPUS_KOKORO_PYTHON={runtime['explicit_python']} is not usable"
                )
                raise RuntimeError(f"Configured Kokoro interpreter failed verification: {detail}")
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
