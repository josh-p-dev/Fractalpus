"""Dynamic Kokoro-82M GPU interpreter discovery and single-process batch synthesis."""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

KOKORO_SAMPLE_RATE = 24000
_PROBE_TIMEOUT_S = 12.0
_DEEP_PROBE_TIMEOUT_S = 45.0

_FAST_PROBE_SCRIPT = r"""
import importlib.util, json, sys
def _has(name):
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False
out = {
    "python": sys.executable,
    "kokoro": _has("kokoro"),
    "soundfile": _has("soundfile"),
    "torch": _has("torch"),
    "cuda_available": None,
    "cuda_verified": False,
    "gpu_name": None,
    "probe_mode": "find_spec",
}
print(json.dumps(out))
"""

_DEEP_PROBE_SCRIPT = r"""
import json, sys
out = {
    "python": sys.executable,
    "kokoro": False,
    "soundfile": False,
    "torch": False,
    "cuda_available": None,
    "cuda_verified": False,
    "gpu_name": None,
    "probe_mode": "deep_import",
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
    out["torch"] = True
    out["cuda_available"] = cuda_ok
    out["cuda_verified"] = True
    out["gpu_name"] = gpu_name
except Exception:
    pass
print(json.dumps(out))
"""

_PROBE_SCRIPT = _DEEP_PROBE_SCRIPT

_BATCH_SYNTH_SCRIPT = r"""
import hashlib
import json
from pathlib import Path
import re
import sys

import numpy as np
import soundfile as sf
import torch
from kokoro import KPipeline

SAMPLE_RATE = 24000
SILENCE_RMS_THRESHOLD = 1e-4
LEAKED_SPEAKER_RE = re.compile(r"^\s*(?:Maya|Leo|Narrator|Host|Speaker)\s*:", re.IGNORECASE)


def trim_tail(audio: np.ndarray, threshold: float = 0.003, keep_samples: int = 2400) -> np.ndarray:
    if audio.size == 0:
        return audio
    above = np.flatnonzero(np.abs(audio) > threshold)
    if above.size == 0:
        return audio[: min(audio.size, keep_samples)]
    end = min(audio.size, int(above[-1]) + keep_samples)
    return audio[:end]


def main() -> int:
    cue_path = Path(sys.argv[1])
    out_dir = Path(sys.argv[2])
    speed = float(sys.argv[3]) if len(sys.argv) > 3 else 1.0

    cue_sheet = json.loads(cue_path.read_text(encoding="utf-8"))
    chapters_dir = out_dir / "chapters"
    chapters_dir.mkdir(parents=True, exist_ok=True)

    cuda_available = bool(torch.cuda.is_available())
    device = "cuda" if cuda_available else "cpu"
    gpu_name = str(torch.cuda.get_device_name(0)) if cuda_available else "cpu"

    pipeline = KPipeline(lang_code="a", repo_id="hexgrad/Kokoro-82M", device=device)

    chapter_records = []
    voice_counts: dict[str, int] = {}
    total_samples = 0
    missing_segments = 0
    silent_chapters = 0
    leaked_speaker_prefixes = 0

    for ch in cue_sheet.get("chapters", []):
        ch_id = str(ch.get("id") or f"ch_{len(chapter_records) + 1:02d}")
        segments = ch.get("segments", [])
        checksum = hashlib.sha256(
            json.dumps({"segments": segments, "speed": speed}, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]

        wav_path = chapters_dir / f"{ch_id}.wav"
        meta_path = chapters_dir / f"{ch_id}.meta.json"

        resumed = False
        if wav_path.is_file() and meta_path.is_file():
            try:
                cached = json.loads(meta_path.read_text(encoding="utf-8"))
                cached_missing = int(cached.get("missing_segments", 0))
                if (
                    cached.get("checksum") == checksum
                    and not cached.get("is_silent", True)
                    and cached_missing == 0
                ):
                    resumed = True
                    chapter_records.append(cached)
                    total_samples += int(cached.get("samples", 0))
                    missing_segments += cached_missing
                    leaked_speaker_prefixes += int(cached.get("leaked_speaker_prefixes", 0))
                    for v, cnt in (cached.get("voice_counts") or {}).items():
                        voice_counts[v] = voice_counts.get(v, 0) + int(cnt)
            except Exception:
                resumed = False

        if resumed:
            continue

        chunks: list[np.ndarray] = []
        ch_voices: dict[str, int] = {}
        ch_missing = 0
        ch_leaked = 0

        for seg in segments:
            text = str(seg.get("text") or "").strip()
            voice = str(seg.get("voice") or "af_heart")
            pause_ms = int(seg.get("pause_ms_after", 250))
            if not text:
                continue
            if LEAKED_SPEAKER_RE.search(text):
                ch_leaked += 1
            seg_audio_parts: list[np.ndarray] = []
            try:
                for _, _, audio in pipeline(text, voice=voice, speed=speed):
                    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
                    if arr.size > 0:
                        seg_audio_parts.append(arr)
            except Exception:
                ch_missing += 1
                continue

            if not seg_audio_parts:
                ch_missing += 1
                continue

            seg_audio = trim_tail(np.concatenate(seg_audio_parts))
            chunks.append(seg_audio)
            if pause_ms > 0:
                pad_samples = int(SAMPLE_RATE * (pause_ms / 1000.0))
                if pad_samples > 0:
                    chunks.append(np.zeros(pad_samples, dtype=np.float32))
            ch_voices[voice] = ch_voices.get(voice, 0) + 1

        if chunks:
            chapter_audio = np.concatenate(chunks)
        else:
            chapter_audio = np.zeros(SAMPLE_RATE, dtype=np.float32)

        rms = float(np.sqrt(np.mean(np.square(chapter_audio)))) if chapter_audio.size else 0.0
        is_silent = rms < SILENCE_RMS_THRESHOLD
        if is_silent:
            silent_chapters += 1

        sf.write(str(wav_path), chapter_audio, SAMPLE_RATE, subtype="FLOAT")
        duration_s = float(chapter_audio.size) / float(SAMPLE_RATE)
        total_samples += int(chapter_audio.size)
        missing_segments += ch_missing
        leaked_speaker_prefixes += ch_leaked
        for v, cnt in ch_voices.items():
            voice_counts[v] = voice_counts.get(v, 0) + cnt

        rec = {
            "id": ch_id,
            "title": str(ch.get("title") or ch_id),
            "wav_path": str(wav_path),
            "checksum": checksum,
            "samples": int(chapter_audio.size),
            "duration_seconds": round(duration_s, 3),
            "rms": round(rms, 6),
            "is_silent": is_silent,
            "missing_segments": ch_missing,
            "leaked_speaker_prefixes": ch_leaked,
            "voice_counts": ch_voices,
            "resumed": False,
        }
        meta_path.write_text(json.dumps(rec, indent=2, sort_keys=True), encoding="utf-8")
        chapter_records.append(rec)

    manifest = {
        "schema": "SynthManifestV1",
        "sample_rate": SAMPLE_RATE,
        "device": device,
        "gpu_name": gpu_name,
        "total_samples": total_samples,
        "actual_duration_seconds": round(float(total_samples) / float(SAMPLE_RATE), 3),
        "missing_segments": missing_segments,
        "silent_chapters": silent_chapters,
        "leaked_speaker_prefixes": leaked_speaker_prefixes,
        "voice_counts": voice_counts,
        "chapters": chapter_records,
    }
    manifest_path = out_dir / "synth_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(manifest))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _candidate_interpreters() -> list[Path]:
    """Build a deduplicated list of candidate Python interpreters without hardcoded user paths."""
    candidates: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        key = str(p).lower()
        if key not in seen and p.is_file():
            seen.add(key)
            candidates.append(p)

    env_override = os.environ.get("FRACTALPUS_KOKORO_PYTHON", "").strip()
    if env_override:
        _add(Path(env_override))

    if sys.executable:
        _add(Path(sys.executable))

    py_rel = Path("python.exe") if os.name == "nt" else Path("bin") / "python"

    conda_prefix = os.environ.get("CONDA_PREFIX", "").strip()
    if conda_prefix:
        _add(Path(conda_prefix) / py_rel)

    home = Path.home()
    for base_name in ("miniconda3", "anaconda3", "miniforge3"):
        envs_dir = home / base_name / "envs"
        if envs_dir.is_dir():
            try:
                for env_dir in sorted(envs_dir.iterdir()):
                    if env_dir.is_dir():
                        _add(env_dir / py_rel)
            except OSError:
                continue

    return candidates


def _probe_python(
    python_path: Path,
    *,
    timeout_s: float | None = None,
    deep_import: bool = False,
) -> dict[str, Any] | None:
    effective_timeout = (
        (_DEEP_PROBE_TIMEOUT_S if deep_import else _PROBE_TIMEOUT_S)
        if timeout_s is None
        else timeout_s
    )
    probe_script = _DEEP_PROBE_SCRIPT if deep_import else _FAST_PROBE_SCRIPT
    try:
        proc = subprocess.run(
            [str(python_path), "-c", probe_script],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=effective_timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = (proc.stdout or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return dict(parsed) if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def discover_kokoro_runtime(
    *,
    timeout_s: float | None = None,
    deep_import: bool = True,
    candidates: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Dynamically discover a Kokoro-capable Python interpreter and ffmpeg/ffprobe.

    Uses a fast ``importlib.util.find_spec`` prefilter to reject non-Kokoro
    interpreters without importing ``torch`` or ``kokoro``. When ``deep_import``
    is True (the default), prefilter-matched candidates are validated via full
    imports and CUDA probing so broken installations cannot shadow working
    interpreters and CUDA-capable interpreters are preferred over CPU-only ones.
    When ``deep_import`` is False, only spec presence is checked and
    ``cuda_available`` is reported as ``None`` (``cuda_verified=False``).
    Pass ``candidates`` to probe an explicit ordered sequence of interpreter
    paths instead of auto-discovering candidates from the host environment.
    """
    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")
    fast_timeout = _PROBE_TIMEOUT_S if timeout_s is None else timeout_s
    deep_timeout = _DEEP_PROBE_TIMEOUT_S if timeout_s is None else timeout_s

    probed: list[dict[str, Any]] = []
    best: dict[str, Any] | None = None

    candidate_paths = (
        _candidate_interpreters()
        if candidates is None
        else [Path(candidate) for candidate in candidates]
    )

    for candidate in candidate_paths:
        fast_info = _probe_python(candidate, timeout_s=fast_timeout, deep_import=False)
        if fast_info is None:
            continue
        spec_ready = bool(
            fast_info.get("kokoro") and fast_info.get("soundfile") and fast_info.get("torch")
        )
        if not spec_ready:
            probed.append(fast_info)
            continue

        if not deep_import:
            probed.append(fast_info)
            best = fast_info
            break

        deep_info = _probe_python(candidate, timeout_s=deep_timeout, deep_import=True)
        if deep_info is None:
            probed.append(fast_info)
            continue
        probed.append(deep_info)
        ready = bool(
            deep_info.get("kokoro") and deep_info.get("soundfile") and deep_info.get("torch")
        )
        if ready:
            if best is None:
                best = deep_info
            elif deep_info.get("cuda_available") and not best.get("cuda_available"):
                best = deep_info
            if best.get("cuda_available"):
                break

    if not deep_import:
        cuda_available: bool | None = None
        cuda_verified = False
    elif best is None:
        cuda_available = False
        cuda_verified = False
    else:
        raw_cuda = best.get("cuda_available")
        cuda_verified = bool(best.get("cuda_verified", raw_cuda is not None))
        cuda_available = bool(raw_cuda) if raw_cuda is not None else None

    return {
        "available": best is not None,
        "python": best.get("python") if best else None,
        "cuda_available": cuda_available,
        "cuda_verified": cuda_verified,
        "gpu_name": best.get("gpu_name") if best else None,
        "probe_mode": str(best.get("probe_mode")) if best and best.get("probe_mode") else (
            "deep_import" if deep_import else "find_spec"
        ),
        "ffmpeg": ffmpeg_path,
        "ffprobe": ffprobe_path,
        "candidates_probed": len(probed),
    }


def run_kokoro_batch(
    cue_sheet_path: Path | str,
    out_dir: Path | str,
    *,
    python_exe: str | None = None,
    candidates: Sequence[Path | str] | None = None,
    speed: float = 1.0,
    workers: int = 1,
    timeout_s: float = 3600.0,
) -> dict[str, Any]:
    """Run single-process or chapter-sharded multi-process Kokoro synthesis for a ``CueSheetV1`` file."""
    cue_path = Path(cue_sheet_path)
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    py = python_exe
    if not py:
        runtime = discover_kokoro_runtime(deep_import=True, candidates=candidates)
        if not runtime["available"] or not runtime["python"]:
            raise RuntimeError(
                "No Kokoro-capable Python interpreter found. "
                "Set FRACTALPUS_KOKORO_PYTHON or install kokoro + soundfile."
            )
        py = str(runtime["python"])

    runner_script = out_path / "_kokoro_batch_runner.py"
    runner_script.write_text(_BATCH_SYNTH_SCRIPT, encoding="utf-8")

    worker_count = max(1, int(workers))
    cue_sheet: dict[str, Any] = {}
    try:
        loaded = json.loads(cue_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            cue_sheet = loaded
    except (OSError, json.JSONDecodeError):
        cue_sheet = {}
    chapters = cue_sheet.get("chapters") if isinstance(cue_sheet.get("chapters"), list) else []

    if worker_count <= 1 or len(chapters) <= 1:
        proc = subprocess.run(
            [py, str(runner_script), str(cue_path), str(out_path), str(speed)],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Kokoro batch synthesis failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )

        manifest_path = out_path / "synth_manifest.json"
        if manifest_path.is_file():
            return json.loads(manifest_path.read_text(encoding="utf-8"))
        return json.loads((proc.stdout or "{}").strip())

    seen_ids: set[str] = set()
    normalized_chapters: list[dict[str, Any]] = []
    for idx, ch in enumerate(chapters):
        ch_copy = dict(ch) if isinstance(ch, dict) else {}
        raw_id = str(ch_copy.get("id") or "").strip()
        if not raw_id or raw_id in seen_ids:
            ch_id = f"ch_{idx + 1:02d}"
            while ch_id in seen_ids:
                ch_id = f"{ch_id}_{idx + 1:02d}"
            ch_copy["id"] = ch_id
        else:
            ch_copy["id"] = raw_id
        seen_ids.add(ch_copy["id"])
        normalized_chapters.append(ch_copy)
    chapters = normalized_chapters

    shard_count = min(worker_count, len(chapters))
    shards: list[list[tuple[int, dict[str, Any]]]] = [[] for _ in range(shard_count)]
    for idx, ch in enumerate(chapters):
        shards[idx % shard_count].append((idx, ch))

    def _run_shard(spec: tuple[int, Path, Path, list[int]]) -> tuple[int, dict[str, Any], list[int], Path]:
        s_idx, shard_dir, shard_cue_path, orig_indices = spec
        proc = subprocess.run(
            [py, str(runner_script), str(shard_cue_path), str(shard_dir), str(speed)],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Kokoro shard {s_idx} synthesis failed (rc={proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()}"
            )
        shard_manifest_path = shard_dir / "synth_manifest.json"
        if shard_manifest_path.is_file():
            shard_manifest = json.loads(shard_manifest_path.read_text(encoding="utf-8"))
        else:
            shard_manifest = json.loads((proc.stdout or "{}").strip())
        return s_idx, shard_manifest, orig_indices, shard_dir

    merged_chapters_dir = out_path / "chapters"
    merged_chapters_dir.mkdir(parents=True, exist_ok=True)

    ordered_records: list[tuple[int, dict[str, Any]]] = []
    voice_counts: dict[str, int] = {}
    total_samples = 0
    missing_segments = 0
    silent_chapters = 0
    leaked_speaker_prefixes = 0
    sample_rate = KOKORO_SAMPLE_RATE
    device = "cpu"
    gpu_name = "cpu"

    with ExitStack() as stack:
        shard_specs: list[tuple[int, Path, Path, list[int]]] = []
        for s_idx, shard_items in enumerate(shards):
            shard_dir = Path(
                stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="kokoro_shard_", dir=out_path)
                )
            )
            shard_cue = dict(cue_sheet)
            shard_cue["chapters"] = [ch for _, ch in shard_items]
            shard_cue_path = shard_dir / "cue_sheet.json"
            shard_cue_path.write_text(
                json.dumps(shard_cue, indent=2, sort_keys=True), encoding="utf-8"
            )
            shard_specs.append(
                (s_idx, shard_dir, shard_cue_path, [orig_idx for orig_idx, _ in shard_items])
            )

        with ThreadPoolExecutor(max_workers=shard_count) as pool:
            shard_results = list(pool.map(_run_shard, shard_specs))

        for pos, (_s_idx, shard_manifest, orig_indices, _shard_dir) in enumerate(shard_results):
            if pos == 0:
                sample_rate = int(shard_manifest.get("sample_rate") or KOKORO_SAMPLE_RATE)
                device = str(shard_manifest.get("device") or "cpu")
                gpu_name = str(shard_manifest.get("gpu_name") or "cpu")

            total_samples += int(shard_manifest.get("total_samples") or 0)
            missing_segments += int(shard_manifest.get("missing_segments") or 0)
            silent_chapters += int(shard_manifest.get("silent_chapters") or 0)
            leaked_speaker_prefixes += int(shard_manifest.get("leaked_speaker_prefixes") or 0)
            for v, cnt in (shard_manifest.get("voice_counts") or {}).items():
                voice_counts[str(v)] = voice_counts.get(str(v), 0) + int(cnt)

            shard_chapters = shard_manifest.get("chapters") or []
            for local_idx, rec in enumerate(shard_chapters):
                orig_idx = (
                    orig_indices[local_idx]
                    if local_idx < len(orig_indices)
                    else len(ordered_records) + local_idx
                )
                rec_copy = dict(rec)
                raw_wav = rec_copy.get("wav_path")
                if raw_wav:
                    src_wav = Path(str(raw_wav))
                    if src_wav.is_file():
                        dest_wav = merged_chapters_dir / src_wav.name
                        if src_wav.resolve() != dest_wav.resolve():
                            shutil.move(str(src_wav), str(dest_wav))
                        rec_copy["wav_path"] = str(dest_wav)
                        src_meta = src_wav.with_suffix(".meta.json")
                        if src_meta.is_file():
                            dest_meta = merged_chapters_dir / src_meta.name
                            if src_meta.resolve() != dest_meta.resolve():
                                shutil.move(str(src_meta), str(dest_meta))
                ordered_records.append((orig_idx, rec_copy))

    ordered_records.sort(key=lambda item: item[0])
    chapter_records = [rec for _, rec in ordered_records]

    manifest = {
        "schema": "SynthManifestV1",
        "sample_rate": sample_rate,
        "device": device,
        "gpu_name": gpu_name,
        "total_samples": total_samples,
        "actual_duration_seconds": round(float(total_samples) / float(sample_rate), 3)
        if sample_rate
        else 0.0,
        "missing_segments": missing_segments,
        "silent_chapters": silent_chapters,
        "leaked_speaker_prefixes": leaked_speaker_prefixes,
        "voice_counts": voice_counts,
        "chapters": chapter_records,
    }
    manifest_path = out_path / "synth_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    return manifest
