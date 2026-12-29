"""RTX 4070 Ada Lovelace (sm_89) CUDA TTS Turbo Engine for Kokoro-82M.

Provides:
- Dynamic hardware capability probing (CUDA, sm_80+/sm_89 Ada Tensor Cores,
  TF32, BF16, Triton, ONNX Runtime CUDA/TensorRT EPs).
- Mandatory FP32 ISTFT/STFT guardrail so AMP (BF16/FP16) never corrupts
  spectral waveform synthesis in ``KModel.decoder.generator``.
- Windows-safe ``torch.compile`` guard that gracefully falls back to eager
  execution when Triton is unavailable.
- Async CPU G2P prefetching, one-time GPU voice pack caching, length-sorted
  micro-scheduling, and exact original cue-order audio reassembly.
- Single-process warm GPU batch synthesis (``SynthManifestV1`` compatible)
  and live hardware A/B benchmarking (``TTSBenchmarkV1``).
"""

# ruff: noqa: BLE001, S110
from __future__ import annotations

import importlib.util
import json
import math
import queue
import re
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.podcast.kokoro_driver import KOKORO_SAMPLE_RATE, discover_kokoro_runtime
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    import numpy as np
except ImportError:  # pragma: no cover - optional in minimal stdlib-only envs
    np = None  # type: ignore[assignment]

SILENCE_RMS_THRESHOLD = 1e-4
LEAKED_SPEAKER_RE = re.compile(
    r"^\s*(?:[-•*]\s+)?(?:\*\*)?\[?(?:Maya|Leo|Narrator|(?:Co-?)?Host(?:\s*\d+)?|Guest(?:\s*[A-Za-z0-9]+)?|Interviewer(?:\s*\d+)?|Speaker(?:[_\s-]*[A-Za-z0-9]+)?)\]?\s*(?::\*\*|\*\*:|:)",
    re.IGNORECASE,
)

VALID_PRECISIONS = frozenset({"fp32", "tf32", "bf16", "fp16", "auto"})


@dataclass(frozen=True)
class TurboConfig:
    """Configuration for the CUDA TTS Turbo Engine."""

    precision: str = "tf32"
    enable_tf32: bool = True
    enable_cudnn_benchmark: bool = False
    use_inference_mode: bool = True
    keep_istft_fp32: bool = True
    g2p_prefetch_queue_size: int = 32
    g2p_workers: int = 1
    length_sort: bool = True
    enable_torch_compile: bool = False
    compile_mode: str = "reduce-overhead"
    prefer_onnx_cuda: bool = False
    use_cuda_stream: bool = True
    speed: float = 1.0
    lang_code: str = "a"
    repo_id: str = "hexgrad/Kokoro-82M"

    def __post_init__(self) -> None:
        if self.precision not in VALID_PRECISIONS:
            raise ValueError(
                f"Invalid precision {self.precision!r}; expected one of {sorted(VALID_PRECISIONS)}"
            )
        if self.g2p_prefetch_queue_size < 1:
            raise ValueError("g2p_prefetch_queue_size must be >= 1")
        if self.g2p_workers < 1:
            raise ValueError("g2p_workers must be >= 1")
        if self.speed <= 0:
            raise ValueError("speed must be > 0")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TurboConfig:
        valid_keys = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid_keys}
        return cls(**filtered)


@dataclass
class HardwareCapabilities:
    """Probed GPU, PyTorch, Triton, and ONNX Runtime capabilities."""

    python: str | None = None
    cuda_available: bool = False
    gpu_name: str | None = None
    device_capability: tuple[int, int] | None = None
    sm_arch: str | None = None
    is_ampere_or_newer: bool = False
    is_ada_or_newer: bool = False
    tf32_supported: bool = False
    bf16_supported: bool = False
    torch_version: str | None = None
    cuda_version: str | None = None
    has_triton: bool = False
    has_onnxruntime: bool = False
    onnx_runtime_providers: list[str] = field(default_factory=list)
    has_kokoro_onnx: bool = False
    platform: str = sys.platform

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        if self.device_capability is not None:
            out["device_capability"] = list(self.device_capability)
        return out


def configure_ada_tensor_cores(torch_mod: Any, config: TurboConfig) -> dict[str, Any]:
    """Configure TF32 / cuDNN Tensor Core knobs on Ampere/Ada (sm_80+) GPUs.

    Honest receipts: never reports TF32 or cuDNN benchmark as enabled when CUDA
    is unavailable or the GPU is older than sm_80.
    """
    cuda_mod = getattr(torch_mod, "cuda", None)
    raw_cuda_available = bool(
        cuda_mod is not None and getattr(cuda_mod, "is_available", lambda: False)()
    )

    cuda_available = False
    device_capability: tuple[int, int] | None = None
    if raw_cuda_available:
        try:
            count_fn = getattr(cuda_mod, "device_count", None)
            device_count = int(count_fn()) if callable(count_fn) else 1
            if device_count > 0:
                cap = cuda_mod.get_device_capability(0)
                device_capability = (int(cap[0]), int(cap[1]))
                cuda_available = True
        except Exception:
            cuda_available = False
            device_capability = None

    is_sm80_plus = bool(
        cuda_available and device_capability is not None and device_capability[0] >= 8
    )

    bf16_supported = False
    if cuda_available:
        try:
            bf16_fn = getattr(cuda_mod, "is_bf16_supported", None)
            bf16_supported = bool(bf16_fn()) if callable(bf16_fn) else is_sm80_plus
        except Exception:
            bf16_supported = is_sm80_plus

    want_tf32 = bool(
        cuda_available
        and is_sm80_plus
        and config.enable_tf32
        and config.precision != "fp32"
    )

    matmul_precision = "highest"
    tf32_enabled = False
    cudnn_tf32_enabled = False
    cudnn_benchmark_enabled = False

    backends = getattr(torch_mod, "backends", None)
    cuda_backend = getattr(backends, "cuda", None)
    matmul_backend = getattr(cuda_backend, "matmul", None)
    cudnn_backend = getattr(backends, "cudnn", None)

    if want_tf32:
        set_prec = getattr(torch_mod, "set_float32_matmul_precision", None)
        if callable(set_prec):
            try:
                set_prec("high")
                matmul_precision = "high"
            except Exception:
                pass
        if matmul_backend is not None and hasattr(matmul_backend, "allow_tf32"):
            matmul_backend.allow_tf32 = True
            tf32_enabled = True
        if cudnn_backend is not None and hasattr(cudnn_backend, "allow_tf32"):
            cudnn_backend.allow_tf32 = True
            cudnn_tf32_enabled = True
    elif cuda_available:
        set_prec = getattr(torch_mod, "set_float32_matmul_precision", None)
        if callable(set_prec):
            try:
                set_prec("highest")
                matmul_precision = "highest"
            except Exception:
                pass
        if matmul_backend is not None and hasattr(matmul_backend, "allow_tf32"):
            matmul_backend.allow_tf32 = False
        if cudnn_backend is not None and hasattr(cudnn_backend, "allow_tf32"):
            cudnn_backend.allow_tf32 = False

    if cudnn_backend is not None and hasattr(cudnn_backend, "benchmark"):
        bench_flag = bool(cuda_available and config.enable_cudnn_benchmark)
        cudnn_backend.benchmark = bench_flag
        cudnn_benchmark_enabled = bench_flag

    resolved_precision = config.precision
    if resolved_precision == "auto":
        if cuda_available and is_sm80_plus and bf16_supported and config.keep_istft_fp32:
            resolved_precision = "bf16"
        elif want_tf32:
            resolved_precision = "tf32"
        else:
            resolved_precision = "fp32"

    amp_dtype: str | None = None
    if cuda_available:
        if resolved_precision == "bf16" and bf16_supported:
            amp_dtype = "bfloat16"
        elif resolved_precision == "fp16":
            amp_dtype = "float16"

    return {
        "cuda_available": cuda_available,
        "device_capability": list(device_capability) if device_capability else None,
        "is_sm80_plus": is_sm80_plus,
        "bf16_supported": bf16_supported,
        "tf32_enabled": tf32_enabled,
        "cudnn_tf32_enabled": cudnn_tf32_enabled,
        "cudnn_benchmark_enabled": cudnn_benchmark_enabled,
        "float32_matmul_precision": matmul_precision,
        "resolved_precision": resolved_precision,
        "amp_dtype": amp_dtype,
    }


def _cast_to_fp32(obj: Any, fp32_dtype: Any) -> Any:
    """Recursively cast floating-point tensor-like objects to float32."""
    is_floating = getattr(obj, "is_floating_point", None)
    if callable(is_floating):
        try:
            if is_floating() and getattr(obj, "dtype", None) != fp32_dtype:
                return obj.to(dtype=fp32_dtype)
        except Exception:
            return obj
        return obj
    if isinstance(obj, tuple):
        return tuple(_cast_to_fp32(x, fp32_dtype) for x in obj)
    if isinstance(obj, list):
        return [_cast_to_fp32(x, fp32_dtype) for x in obj]
    if isinstance(obj, dict):
        return {k: _cast_to_fp32(v, fp32_dtype) for k, v in obj.items()}
    return obj


def _make_autocast_disabled_ctx(torch_mod: Any) -> Any:
    amp_mod = getattr(torch_mod, "amp", None)
    if amp_mod is not None and callable(getattr(amp_mod, "autocast", None)):
        return amp_mod.autocast("cuda", enabled=False)
    cuda_mod = getattr(torch_mod, "cuda", None)
    cuda_amp = getattr(cuda_mod, "amp", None)
    if cuda_amp is not None and callable(getattr(cuda_amp, "autocast", None)):
        return cuda_amp.autocast(enabled=False)
    from contextlib import nullcontext

    return nullcontext()


def install_fp32_istft_guard(model: Any, torch_mod: Any) -> dict[str, Any]:
    """Ensure KModel.decoder.generator and its STFT/ISTFT run strictly in FP32.

    Idempotent: calling multiple times will not double-wrap methods.
    """
    fp32_dtype = getattr(torch_mod, "float32", "float32")
    decoder = getattr(model, "decoder", None)
    generator = getattr(decoder, "generator", None)
    if generator is None:
        return {
            "guarded": False,
            "guarded_modules": [],
            "istft_dtype": "float32",
            "already_guarded": False,
        }

    if getattr(generator, "_fractalpus_fp32_istft_guarded", False):
        prev = list(getattr(generator, "_fractalpus_guarded_modules", []))
        return {
            "guarded": bool(prev),
            "guarded_modules": prev,
            "istft_dtype": "float32",
            "already_guarded": True,
        }

    guarded_modules: list[str] = []

    def _wrap_method(owner: Any, attr_name: str, label: str) -> None:
        orig = getattr(owner, attr_name, None)
        if not callable(orig):
            return

        def _guarded(*args: Any, **kwargs: Any) -> Any:
            fp32_args = _cast_to_fp32(args, fp32_dtype)
            fp32_kwargs = _cast_to_fp32(kwargs, fp32_dtype)
            with _make_autocast_disabled_ctx(torch_mod):
                return orig(*fp32_args, **fp32_kwargs)

        setattr(owner, attr_name, _guarded)
        guarded_modules.append(label)

    _wrap_method(generator, "forward", "decoder.generator.forward")
    stft = getattr(generator, "stft", None)
    if stft is not None:
        _wrap_method(stft, "transform", "decoder.generator.stft.transform")
        _wrap_method(stft, "inverse", "decoder.generator.stft.inverse")

    generator._fractalpus_fp32_istft_guarded = True
    generator._fractalpus_guarded_modules = list(guarded_modules)
    return {
        "guarded": bool(guarded_modules),
        "guarded_modules": guarded_modules,
        "istft_dtype": "float32",
        "already_guarded": False,
    }


def maybe_compile_model(
    model: Any,
    torch_mod: Any,
    config: TurboConfig,
    *,
    platform_name: str | None = None,
    has_triton: bool | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Windows-safe ``torch.compile`` wrapper with graceful eager fallback."""
    if not config.enable_torch_compile:
        return model, {"compiled": False, "skipped_reason": "disabled_by_config"}

    compile_fn = getattr(torch_mod, "compile", None)
    if not callable(compile_fn):
        return model, {"compiled": False, "skipped_reason": "torch_compile_unavailable"}

    plat = platform_name if platform_name is not None else sys.platform
    triton_ok = (
        has_triton
        if has_triton is not None
        else (importlib.util.find_spec("triton") is not None)
    )

    if plat == "win32" and not triton_ok:
        return model, {"compiled": False, "skipped_reason": "triton_unavailable_on_windows"}
    if not triton_ok:
        return model, {"compiled": False, "skipped_reason": "triton_unavailable"}

    try:
        compiled = compile_fn(model, mode=config.compile_mode)
        return compiled, {"compiled": True, "compile_mode": config.compile_mode, "skipped_reason": None}
    except Exception as exc:
        return model, {
            "compiled": False,
            "skipped_reason": f"compile_runtime_error:{type(exc).__name__}",
            "error": str(exc),
        }


def detect_onnx_cuda_backend(
    ort_mod: Any = None,
    *,
    has_kokoro_onnx: bool | None = None,
) -> dict[str, Any]:
    """Inspect ONNX Runtime GPU execution providers and kokoro_onnx availability."""
    if ort_mod is None:
        try:
            import onnxruntime as ort_mod  # type: ignore[no-redef]
        except Exception:
            ort_mod = None

    providers: list[str] = []
    if ort_mod is not None:
        get_providers = getattr(ort_mod, "get_available_providers", None)
        if callable(get_providers):
            try:
                providers = [str(p) for p in get_providers()]
            except Exception:
                providers = []

    kokoro_onnx_ok = (
        has_kokoro_onnx
        if has_kokoro_onnx is not None
        else (importlib.util.find_spec("kokoro_onnx") is not None)
    )

    has_trt = "TensorrtExecutionProvider" in providers
    has_cuda = "CUDAExecutionProvider" in providers
    preferred_ep: str | None = None
    if has_trt:
        preferred_ep = "TensorrtExecutionProvider"
    elif has_cuda:
        preferred_ep = "CUDAExecutionProvider"

    return {
        "has_onnxruntime": ort_mod is not None,
        "providers": providers,
        "has_tensorrt_ep": has_trt,
        "has_cuda_ep": has_cuda,
        "preferred_gpu_ep": preferred_ep,
        "has_kokoro_onnx": bool(kokoro_onnx_ok),
        "onnx_gpu_ready": bool(kokoro_onnx_ok and preferred_ep is not None),
    }


def select_acceleration_backend(
    caps: HardwareCapabilities | dict[str, Any],
    config: TurboConfig,
) -> dict[str, Any]:
    """Select the optimal TTS execution backend based on hardware and config."""
    c = caps.to_dict() if isinstance(caps, HardwareCapabilities) else dict(caps)
    providers = [str(p) for p in (c.get("onnx_runtime_providers") or [])]
    has_kokoro_onnx = bool(c.get("has_kokoro_onnx", False))
    cuda_available = bool(c.get("cuda_available", False))

    if config.prefer_onnx_cuda and has_kokoro_onnx:
        if "TensorrtExecutionProvider" in providers:
            return {
                "backend": "onnx_tensorrt",
                "provider": "TensorrtExecutionProvider",
                "reason": "prefer_onnx_cuda_with_tensorrt_ep",
            }
        if "CUDAExecutionProvider" in providers:
            return {
                "backend": "onnx_cuda",
                "provider": "CUDAExecutionProvider",
                "reason": "prefer_onnx_cuda_with_cuda_ep",
            }

    if cuda_available:
        return {
            "backend": "pytorch_cuda_turbo",
            "provider": "CUDA",
            "reason": "cuda_available",
        }

    return {
        "backend": "pytorch_cpu",
        "provider": "CPU",
        "reason": "cuda_unavailable",
    }


def trim_tail(
    audio: Any,
    threshold: float = 0.003,
    keep_samples: int = 2400,
) -> Any:
    """Trim trailing silence beyond ``keep_samples`` after the last sample above ``threshold``."""
    if np is not None:
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return arr
        above = np.flatnonzero(np.abs(arr) > threshold)
        if above.size == 0:
            return arr[: min(arr.size, keep_samples)]
        end = min(arr.size, int(above[-1]) + keep_samples)
        return arr[:end]

    seq = [float(x) for x in audio]
    if not seq:
        return seq
    last_above = -1
    for idx, val in enumerate(seq):
        if abs(val) > threshold:
            last_above = idx
    if last_above < 0:
        return seq[: min(len(seq), keep_samples)]
    end = min(len(seq), last_above + keep_samples)
    return seq[:end]


class AsyncG2PPrefetcher:
    """Background CPU G2P prefetcher with bounded queue for GPU overlap."""

    def __init__(
        self,
        segments: Sequence[dict[str, Any]],
        g2p_fn: Callable[[dict[str, Any]], list[str]],
        *,
        queue_size: int = 32,
        workers: int = 1,
    ) -> None:
        self._segments = list(segments)
        self._g2p_fn = g2p_fn
        self._queue: queue.Queue[tuple[int, dict[str, Any], list[str] | None, Exception | None] | None] = (
            queue.Queue(maxsize=max(1, int(queue_size)))
        )
        self._workers = max(1, int(workers))
        self._threads: list[threading.Thread] = []
        self._started = False

    def start(self) -> AsyncG2PPrefetcher:
        if self._started:
            return self
        self._started = True

        if self._workers == 1:
            t = threading.Thread(target=self._run_single, daemon=True, name="cuda-turbo-g2p")
            self._threads.append(t)
            t.start()
        else:
            work_q: queue.Queue[tuple[int, dict[str, Any]] | None] = queue.Queue()
            for idx, seg in enumerate(self._segments):
                work_q.put((idx, seg))
            for _ in range(self._workers):
                work_q.put(None)

            done_lock = threading.Lock()
            remaining = [self._workers]

            def _worker() -> None:
                while True:
                    item = work_q.get()
                    if item is None:
                        with done_lock:
                            remaining[0] -= 1
                            if remaining[0] == 0:
                                self._queue.put(None)
                        return
                    idx, seg = item
                    try:
                        chunks = self._g2p_fn(seg)
                        self._queue.put((idx, seg, chunks, None))
                    except Exception as exc:
                        self._queue.put((idx, seg, None, exc))

            for w_idx in range(self._workers):
                t = threading.Thread(target=_worker, daemon=True, name=f"cuda-turbo-g2p-{w_idx}")
                self._threads.append(t)
                t.start()
        return self

    def _run_single(self) -> None:
        try:
            for idx, seg in enumerate(self._segments):
                try:
                    chunks = self._g2p_fn(seg)
                    self._queue.put((idx, seg, chunks, None))
                except Exception as exc:
                    self._queue.put((idx, seg, None, exc))
        finally:
            self._queue.put(None)

    def drain(self) -> list[tuple[int, dict[str, Any], list[str] | None, Exception | None]]:
        self.start()
        results: list[tuple[int, dict[str, Any], list[str] | None, Exception | None]] = []
        while True:
            item = self._queue.get()
            if item is None:
                break
            results.append(item)
        self.close()
        results.sort(key=lambda x: x[0])
        return results

    def close(self) -> None:
        for t in self._threads:
            t.join(timeout=5.0)


def schedule_and_reassemble_chapter(
    segments: Sequence[dict[str, Any]],
    *,
    g2p_fn: Callable[[dict[str, Any]], list[str]],
    load_voice_fn: Callable[[str], Any],
    synth_fn: Callable[[str, Any, str], Any],
    sample_rate: int = KOKORO_SAMPLE_RATE,
    length_sort: bool = True,
    prefetch_queue_size: int = 32,
    g2p_workers: int = 1,
    trim_tail_fn: Callable[[Any], Any] = trim_tail,
) -> dict[str, Any]:
    """Prefetch G2P, cache voice packs once, length-sort synth, and reassemble in exact cue order."""
    prefetcher = AsyncG2PPrefetcher(
        segments,
        g2p_fn,
        queue_size=prefetch_queue_size,
        workers=g2p_workers,
    )
    prefetched = prefetcher.drain()

    voice_cache: dict[str, Any] = {}
    jobs: list[tuple[int, int, str, str]] = []
    cue_meta: dict[int, tuple[str, int]] = {}
    ch_missing = 0
    ch_leaked = 0

    for cue_idx, seg, ps_chunks, err in prefetched:
        text = str(seg.get("text") or "").strip()
        voice = str(seg.get("voice") or "af_heart")
        pause_ms = int(seg.get("pause_ms_after", 250))
        if not text:
            continue
        if LEAKED_SPEAKER_RE.search(text):
            ch_leaked += 1
        if err is not None or not ps_chunks:
            ch_missing += 1
            continue
        cue_meta[cue_idx] = (voice, pause_ms)
        if voice not in voice_cache:
            voice_cache[voice] = load_voice_fn(voice)
        for chunk_idx, ps in enumerate(ps_chunks):
            if ps:
                jobs.append((cue_idx, chunk_idx, voice, ps))

    if length_sort:
        scheduled_jobs = sorted(jobs, key=lambda j: (len(j[3]), j[0], j[1]))
    else:
        scheduled_jobs = list(jobs)

    execution_order: list[tuple[int, int, int]] = []
    per_cue_parts: dict[int, dict[int, Any]] = {}
    failed_cues: set[int] = set()

    for cue_idx, chunk_idx, voice, ps in scheduled_jobs:
        execution_order.append((cue_idx, chunk_idx, len(ps)))
        try:
            audio_chunk = synth_fn(ps, voice_cache[voice], voice)
            if np is not None:
                arr = np.asarray(audio_chunk, dtype=np.float32).reshape(-1)
                if arr.size > 0:
                    per_cue_parts.setdefault(cue_idx, {})[chunk_idx] = arr
            else:
                seq = [float(x) for x in audio_chunk]
                if seq:
                    per_cue_parts.setdefault(cue_idx, {})[chunk_idx] = seq
        except Exception:
            failed_cues.add(cue_idx)

    chunks_out: list[Any] = []
    ch_voices: dict[str, int] = {}

    for cue_idx in sorted(cue_meta.keys()):
        voice, pause_ms = cue_meta[cue_idx]
        if cue_idx in failed_cues:
            ch_missing += 1
            continue
        parts_map = per_cue_parts.get(cue_idx)
        if not parts_map:
            ch_missing += 1
            continue
        ordered_parts = [parts_map[k] for k in sorted(parts_map.keys())]
        if np is not None:
            seg_audio = trim_tail_fn(np.concatenate(ordered_parts))
            chunks_out.append(seg_audio)
            if pause_ms > 0:
                pad_samples = int(sample_rate * (pause_ms / 1000.0))
                if pad_samples > 0:
                    chunks_out.append(np.zeros(pad_samples, dtype=np.float32))
        else:
            flat: list[float] = []
            for p in ordered_parts:
                flat.extend(p)
            seg_audio = trim_tail_fn(flat)
            chunks_out.append(seg_audio)
            if pause_ms > 0:
                pad_samples = int(sample_rate * (pause_ms / 1000.0))
                if pad_samples > 0:
                    chunks_out.append([0.0] * pad_samples)
        ch_voices[voice] = ch_voices.get(voice, 0) + 1

    if np is not None:
        chapter_audio = (
            np.concatenate(chunks_out)
            if chunks_out
            else np.zeros(sample_rate, dtype=np.float32)
        )
        n_samples = int(chapter_audio.size)
        rms = float(np.sqrt(np.mean(np.square(chapter_audio)))) if n_samples else 0.0
    else:
        chapter_audio = []
        for c in chunks_out:
            chapter_audio.extend(c)
        if not chapter_audio:
            chapter_audio = [0.0] * sample_rate
        n_samples = len(chapter_audio)
        rms = math.sqrt(sum(x * x for x in chapter_audio) / n_samples) if n_samples else 0.0

    is_silent = rms < SILENCE_RMS_THRESHOLD
    return {
        "audio": chapter_audio,
        "samples": n_samples,
        "duration_seconds": round(float(n_samples) / float(sample_rate), 3),
        "rms": round(rms, 6),
        "is_silent": is_silent,
        "missing_segments": ch_missing,
        "leaked_speaker_prefixes": ch_leaked,
        "voice_counts": ch_voices,
        "voice_packs_cached": len(voice_cache),
        "execution_order": execution_order,
        "length_sorted": length_sort,
        "g2p_prefetch_used": True,
    }


def compute_audio_fidelity_metrics(
    baseline_audio: Any,
    turbo_audio: Any,
    *,
    sample_rate: int = KOKORO_SAMPLE_RATE,
) -> dict[str, Any]:
    """Compute objective waveform & STFT magnitude spectral SNR fidelity metrics."""
    _ = sample_rate
    if np is not None:
        a = np.asarray(baseline_audio, dtype=np.float32).reshape(-1)
        b = np.asarray(turbo_audio, dtype=np.float32).reshape(-1)
        has_nan_inf = bool(
            (not np.all(np.isfinite(a))) or (not np.all(np.isfinite(b)))
        )
        if has_nan_inf or a.size == 0 or b.size == 0:
            return {
                "baseline_rms": 0.0,
                "turbo_rms": 0.0,
                "rms_delta_db": 999.0,
                "spectral_snr_db": -999.0,
                "turbo_peak": float("inf") if has_nan_inf else 0.0,
                "has_nan_inf": has_nan_inf,
                "fidelity_ok": False,
            }
        a_rms = float(np.sqrt(np.mean(np.square(a))))
        b_rms = float(np.sqrt(np.mean(np.square(b))))
        b_peak = float(np.max(np.abs(b)))
        rms_delta_db = float(20.0 * math.log10((b_rms + 1e-12) / (a_rms + 1e-12)))

        n = min(a.size, b.size)
        a_aligned = a[:n]
        b_aligned = b[:n]

        frame_len = min(1024, n)
        hop = max(1, frame_len // 4)
        win = np.hanning(frame_len).astype(np.float32)

        sig_power = 0.0
        err_power = 0.0
        if n >= frame_len:
            for start in range(0, n - frame_len + 1, hop):
                fa = np.abs(np.fft.rfft(a_aligned[start : start + frame_len] * win))
                fb = np.abs(np.fft.rfft(b_aligned[start : start + frame_len] * win))
                sig_power += float(np.sum(fa * fa))
                diff = fa - fb
                err_power += float(np.sum(diff * diff))
        else:
            fa = np.abs(np.fft.rfft(a_aligned))
            fb = np.abs(np.fft.rfft(b_aligned))
            sig_power = float(np.sum(fa * fa))
            err_power = float(np.sum((fa - fb) ** 2))

        if sig_power <= 1e-18:
            spectral_snr_db = -999.0
        elif err_power <= 1e-18:
            spectral_snr_db = 120.0
        else:
            spectral_snr_db = float(10.0 * math.log10(sig_power / err_power))
    else:  # pragma: no cover - stdlib fallback
        a_list = [float(x) for x in baseline_audio]
        b_list = [float(x) for x in turbo_audio]
        has_nan_inf = any(not math.isfinite(x) for x in a_list) or any(
            not math.isfinite(x) for x in b_list
        )
        if has_nan_inf or not a_list or not b_list:
            return {
                "baseline_rms": 0.0,
                "turbo_rms": 0.0,
                "rms_delta_db": 999.0,
                "spectral_snr_db": -999.0,
                "turbo_peak": float("inf") if has_nan_inf else 0.0,
                "has_nan_inf": has_nan_inf,
                "fidelity_ok": False,
            }
        a_rms = math.sqrt(sum(x * x for x in a_list) / len(a_list))
        b_rms = math.sqrt(sum(x * x for x in b_list) / len(b_list))
        b_peak = max(abs(x) for x in b_list)
        rms_delta_db = 20.0 * math.log10((b_rms + 1e-12) / (a_rms + 1e-12))
        n = min(len(a_list), len(b_list))
        sig_power = sum(a_list[i] * a_list[i] for i in range(n))
        err_power = sum((a_list[i] - b_list[i]) ** 2 for i in range(n))
        spectral_snr_db = (
            120.0
            if err_power <= 1e-18 and sig_power > 1e-18
            else (-999.0 if sig_power <= 1e-18 else 10.0 * math.log10(sig_power / err_power))
        )

    is_silent = b_rms < SILENCE_RMS_THRESHOLD or a_rms < SILENCE_RMS_THRESHOLD
    fidelity_ok = bool(
        (not has_nan_inf)
        and (not is_silent)
        and (b_peak <= 1.05)
        and (abs(rms_delta_db) <= 1.5)
        and (spectral_snr_db >= 18.0)
    )
    return {
        "baseline_rms": round(a_rms, 6),
        "turbo_rms": round(b_rms, 6),
        "rms_delta_db": round(rms_delta_db, 4),
        "spectral_snr_db": round(spectral_snr_db, 3),
        "turbo_peak": round(b_peak, 6),
        "has_nan_inf": has_nan_inf,
        "fidelity_ok": fidelity_ok,
    }


def build_default_benchmark_cuesheet(
    num_segments: int = 8,
    voices: Sequence[str] = ("af_heart", "am_michael"),
) -> dict[str, Any]:
    """Build a realistic dual-voice CueSheetV1 with varied segment lengths."""
    voice_list = [v.strip() for v in voices if v.strip()] or ["af_heart", "am_michael"]
    templates = [
        "Welcome back to the systems engineering deep dive.",
        "Today we are benchmarking Ada Lovelace tensor core acceleration for neural speech synthesis, comparing eager float thirty two execution against TF32 and asynchronous grapheme to phoneme prefetching.",
        "That sounds fast.",
        "Notice how keeping the inverse short time Fourier transform strictly in float thirty two prevents phase distortion while still accelerating the acoustic backbone.",
        "Short check.",
        "By pre-caching voice embedding tensors on the GPU once per speaker and sorting phoneme chunks by sequence length before reassembling in exact cue order, we eliminate redundant host to device transfers.",
        "Let us inspect the real time factor and tail latency numbers.",
        "Every single measurement is synchronized on CUDA events so the wall clock reflects true kernel completion.",
    ]
    segments = []
    for idx in range(max(1, int(num_segments))):
        segments.append(
            {
                "id": f"seg_{idx + 1:03d}",
                "text": templates[idx % len(templates)],
                "voice": voice_list[idx % len(voice_list)],
                "pause_ms_after": 150 + (idx % 3) * 100,
            }
        )
    return {
        "schema": "CueSheetV1",
        "title": "CUDA TTS Turbo Benchmark",
        "chapters": [
            {
                "id": "bench_ch_01",
                "title": "Benchmark Chapter 1",
                "segments": segments,
            }
        ],
    }


_CAPABILITY_PROBE_SCRIPT = r"""
import importlib.util, json, sys

def _has(name):
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False

out = {
    "python": sys.executable,
    "cuda_available": False,
    "gpu_name": None,
    "device_capability": None,
    "sm_arch": None,
    "is_ampere_or_newer": False,
    "is_ada_or_newer": False,
    "tf32_supported": False,
    "bf16_supported": False,
    "torch_version": None,
    "cuda_version": None,
    "has_triton": _has("triton"),
    "has_onnxruntime": False,
    "onnx_runtime_providers": [],
    "has_kokoro_onnx": _has("kokoro_onnx"),
    "platform": sys.platform,
}

try:
    import torch
    out["torch_version"] = str(getattr(torch, "__version__", ""))
    out["cuda_version"] = getattr(getattr(torch, "version", None), "cuda", None)
    raw_cuda_ok = bool(torch.cuda.is_available())
    if raw_cuda_ok:
        count_fn = getattr(torch.cuda, "device_count", None)
        dev_count = int(count_fn()) if callable(count_fn) else 1
        if dev_count > 0:
            gpu_name = str(torch.cuda.get_device_name(0))
            cap = torch.cuda.get_device_capability(0)
            major, minor = int(cap[0]), int(cap[1])
            if gpu_name.strip():
                out["cuda_available"] = True
                out["gpu_name"] = gpu_name
                out["device_capability"] = [major, minor]
                out["sm_arch"] = f"sm_{major}{minor}"
                out["is_ampere_or_newer"] = major >= 8
                out["is_ada_or_newer"] = (major, minor) >= (8, 9)
                out["tf32_supported"] = major >= 8
                bf16_fn = getattr(torch.cuda, "is_bf16_supported", None)
                out["bf16_supported"] = bool(bf16_fn()) if callable(bf16_fn) else (major >= 8)
except Exception:
    pass

try:
    import onnxruntime as ort
    out["has_onnxruntime"] = True
    out["onnx_runtime_providers"] = [str(p) for p in ort.get_available_providers()]
except Exception:
    pass

print(json.dumps(out))
"""


def detect_cuda_turbo_capabilities(
    python_exe: str | Path | None = None,
    *,
    candidates: Sequence[Path | str] | None = None,
    timeout_s: float = 45.0,
) -> HardwareCapabilities:
    """Dynamically probe GPU/PyTorch/Triton/ONNX capabilities in the Kokoro runtime."""
    resolved_py: str | None = str(python_exe) if python_exe else None
    if not resolved_py:
        runtime = discover_kokoro_runtime(deep_import=True, candidates=candidates)
        resolved_py = runtime.get("python") or sys.executable

    try:
        proc = subprocess.run(
            [str(resolved_py), "-c", _CAPABILITY_PROBE_SCRIPT],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0 and (proc.stdout or "").strip():
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            cap_raw = data.get("device_capability")
            cap_tuple = (
                (int(cap_raw[0]), int(cap_raw[1]))
                if isinstance(cap_raw, list) and len(cap_raw) == 2
                else None
            )
            return HardwareCapabilities(
                python=data.get("python"),
                cuda_available=bool(data.get("cuda_available", False)),
                gpu_name=data.get("gpu_name"),
                device_capability=cap_tuple,
                sm_arch=data.get("sm_arch"),
                is_ampere_or_newer=bool(data.get("is_ampere_or_newer", False)),
                is_ada_or_newer=bool(data.get("is_ada_or_newer", False)),
                tf32_supported=bool(data.get("tf32_supported", False)),
                bf16_supported=bool(data.get("bf16_supported", False)),
                torch_version=data.get("torch_version"),
                cuda_version=data.get("cuda_version"),
                has_triton=bool(data.get("has_triton", False)),
                has_onnxruntime=bool(data.get("has_onnxruntime", False)),
                onnx_runtime_providers=list(data.get("onnx_runtime_providers") or []),
                has_kokoro_onnx=bool(data.get("has_kokoro_onnx", False)),
                platform=str(data.get("platform") or sys.platform),
            )
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        pass

    return HardwareCapabilities(python=resolved_py, platform=sys.platform)


_TURBO_BATCH_SCRIPT = r"""
import contextlib
import hashlib
import importlib.util
import json
from pathlib import Path
import queue
import re
import sys
import threading

import numpy as np
import soundfile as sf
import torch
from kokoro import KPipeline

SAMPLE_RATE = 24000
SILENCE_RMS_THRESHOLD = 1e-4
LEAKED_SPEAKER_RE = re.compile(
    r"^\s*(?:[-•*]\s+)?(?:\*\*)?\[?(?:Maya|Leo|Narrator|(?:Co-?)?Host(?:\s*\d+)?|Guest(?:\s*[A-Za-z0-9]+)?|Interviewer(?:\s*\d+)?|Speaker(?:[_\s-]*[A-Za-z0-9]+)?)\]?\s*(?::\*\*|\*\*:|:)",
    re.IGNORECASE,
)


def trim_tail(audio: np.ndarray, threshold: float = 0.003, keep_samples: int = 2400) -> np.ndarray:
    if audio.size == 0:
        return audio
    above = np.flatnonzero(np.abs(audio) > threshold)
    if above.size == 0:
        return audio[: min(audio.size, keep_samples)]
    end = min(audio.size, int(above[-1]) + keep_samples)
    return audio[:end]


def _cast_fp32(obj):
    if torch.is_tensor(obj) and obj.is_floating_point() and obj.dtype != torch.float32:
        return obj.to(dtype=torch.float32)
    if isinstance(obj, tuple):
        return tuple(_cast_fp32(x) for x in obj)
    if isinstance(obj, list):
        return [_cast_fp32(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _cast_fp32(v) for k, v in obj.items()}
    return obj


def install_fp32_istft_guard(model):
    decoder = getattr(model, "decoder", None)
    generator = getattr(decoder, "generator", None)
    if generator is None:
        return {"guarded": False, "guarded_modules": [], "istft_dtype": "float32"}
    if getattr(generator, "_fractalpus_fp32_istft_guarded", False):
        return {
            "guarded": True,
            "guarded_modules": list(getattr(generator, "_fractalpus_guarded_modules", [])),
            "istft_dtype": "float32",
        }
    guarded = []

    def _wrap(owner, attr, label):
        orig = getattr(owner, attr, None)
        if not callable(orig):
            return

        def _fn(*args, **kwargs):
            with torch.amp.autocast("cuda", enabled=False):
                return orig(*_cast_fp32(args), **_cast_fp32(kwargs))

        setattr(owner, attr, _fn)
        guarded.append(label)

    _wrap(generator, "forward", "decoder.generator.forward")
    stft = getattr(generator, "stft", None)
    if stft is not None:
        _wrap(stft, "transform", "decoder.generator.stft.transform")
        _wrap(stft, "inverse", "decoder.generator.stft.inverse")
    generator._fractalpus_fp32_istft_guarded = True
    generator._fractalpus_guarded_modules = list(guarded)
    return {"guarded": bool(guarded), "guarded_modules": guarded, "istft_dtype": "float32"}


def g2p_segment(pipeline, text: str, lang_code: str) -> list[str]:
    if lang_code in "ab":
        _, tokens = pipeline.g2p(text)
        out = []
        for _, ps, _ in pipeline.en_tokenize(tokens):
            if ps:
                out.append(ps[:510])
        return out
    ps, _ = pipeline.g2p(text)
    return [ps[:510]] if ps else []


def main() -> int:
    cue_path = Path(sys.argv[1])
    out_dir = Path(sys.argv[2])
    cfg = json.loads(sys.argv[3])

    cue_sheet = json.loads(cue_path.read_text(encoding="utf-8"))
    chapters_dir = out_dir / "chapters"
    chapters_dir.mkdir(parents=True, exist_ok=True)

    cuda_available = bool(torch.cuda.is_available())
    device = "cuda" if cuda_available else "cpu"
    gpu_name = str(torch.cuda.get_device_name(0)) if cuda_available else "cpu"
    cap = torch.cuda.get_device_capability(0) if cuda_available else None
    is_sm80 = bool(cuda_available and cap is not None and cap[0] >= 8)
    bf16_ok = bool(cuda_available and getattr(torch.cuda, "is_bf16_supported", lambda: is_sm80)())

    precision = str(cfg.get("precision", "tf32"))
    enable_tf32 = bool(cfg.get("enable_tf32", True))
    want_tf32 = bool(cuda_available and is_sm80 and enable_tf32 and precision != "fp32")
    if want_tf32:
        torch.set_float32_matmul_precision("high")
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
    elif cuda_available:
        torch.set_float32_matmul_precision("highest")
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
    if cuda_available:
        torch.backends.cudnn.benchmark = bool(cfg.get("enable_cudnn_benchmark", False))

    resolved_prec = precision
    if resolved_prec == "auto":
        resolved_prec = "bf16" if (cuda_available and is_sm80 and bf16_ok and cfg.get("keep_istft_fp32", True)) else ("tf32" if want_tf32 else "fp32")

    amp_dtype = None
    if cuda_available:
        if resolved_prec == "bf16" and bf16_ok:
            amp_dtype = torch.bfloat16
        elif resolved_prec == "fp16":
            amp_dtype = torch.float16

    lang_code = str(cfg.get("lang_code", "a"))
    repo_id = str(cfg.get("repo_id", "hexgrad/Kokoro-82M"))
    speed = float(cfg.get("speed", 1.0))
    length_sort = bool(cfg.get("length_sort", True))
    use_inference_mode = bool(cfg.get("use_inference_mode", True))

    pipeline = KPipeline(lang_code=lang_code, repo_id=repo_id, device=device)
    istft_guard = (
        install_fp32_istft_guard(pipeline.model)
        if bool(cfg.get("keep_istft_fp32", True))
        else {"guarded": False, "guarded_modules": [], "istft_dtype": "native"}
    )

    compile_status = {"compiled": False, "skipped_reason": "disabled_by_config"}
    if bool(cfg.get("enable_torch_compile", False)):
        has_triton = importlib.util.find_spec("triton") is not None
        if sys.platform == "win32" and not has_triton:
            compile_status = {"compiled": False, "skipped_reason": "triton_unavailable_on_windows"}
        elif not has_triton:
            compile_status = {"compiled": False, "skipped_reason": "triton_unavailable"}
        else:
            try:
                pipeline.model = torch.compile(pipeline.model, mode=str(cfg.get("compile_mode", "reduce-overhead")))
                compile_status = {"compiled": True, "skipped_reason": None}
            except Exception as exc:
                compile_status = {"compiled": False, "skipped_reason": f"compile_runtime_error:{type(exc).__name__}"}

    voice_cache = {}
    chapter_records = []
    voice_counts = {}
    total_samples = 0
    missing_segments = 0
    silent_chapters = 0
    leaked_speaker_prefixes = 0

    for ch in cue_sheet.get("chapters", []):
        ch_id = str(ch.get("id") or f"ch_{len(chapter_records) + 1:02d}")
        segments = ch.get("segments", [])
        checksum = hashlib.sha256(
            json.dumps({"segments": segments, "turbo_config": cfg}, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]

        wav_path = chapters_dir / f"{ch_id}.wav"
        meta_path = chapters_dir / f"{ch_id}.meta.json"

        resumed = False
        if wav_path.is_file() and meta_path.is_file():
            try:
                cached = json.loads(meta_path.read_text(encoding="utf-8"))
                cached_missing = int(cached.get("missing_segments", 0))
                if cached.get("checksum") == checksum and not cached.get("is_silent", True) and cached_missing == 0:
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

        q_out = queue.Queue(maxsize=max(1, int(cfg.get("g2p_prefetch_queue_size", 32))))

        def _g2p_worker():
            try:
                for idx, seg in enumerate(segments):
                    txt = str(seg.get("text") or "").strip()
                    if not txt:
                        q_out.put((idx, seg, [], None))
                        continue
                    try:
                        q_out.put((idx, seg, g2p_segment(pipeline, txt, lang_code), None))
                    except Exception as exc:
                        q_out.put((idx, seg, None, exc))
            finally:
                q_out.put(None)

        t = threading.Thread(target=_g2p_worker, daemon=True)
        t.start()
        prefetched = []
        while True:
            item = q_out.get()
            if item is None:
                break
            prefetched.append(item)
        t.join(timeout=5.0)
        prefetched.sort(key=lambda x: x[0])

        jobs = []
        cue_meta = {}
        ch_missing = 0
        ch_leaked = 0
        for cue_idx, seg, ps_chunks, err in prefetched:
            txt = str(seg.get("text") or "").strip()
            voice = str(seg.get("voice") or "af_heart")
            pause_ms = int(seg.get("pause_ms_after", 250))
            if not txt:
                continue
            if LEAKED_SPEAKER_RE.search(txt):
                ch_leaked += 1
            if err is not None or not ps_chunks:
                ch_missing += 1
                continue
            cue_meta[cue_idx] = (voice, pause_ms)
            if voice not in voice_cache:
                voice_cache[voice] = pipeline.load_voice(voice).to(device)
            for chunk_idx, ps in enumerate(ps_chunks):
                if ps:
                    jobs.append((cue_idx, chunk_idx, voice, ps))

        if length_sort:
            jobs.sort(key=lambda j: (len(j[3]), j[0], j[1]))

        per_cue_parts = {}
        failed_cues = set()
        grad_ctx = torch.inference_mode() if use_inference_mode else torch.no_grad()
        amp_ctx = (
            torch.amp.autocast("cuda", dtype=amp_dtype)
            if (cuda_available and amp_dtype is not None)
            else contextlib.nullcontext()
        )
        stream_ctx = (
            torch.cuda.stream(torch.cuda.Stream())
            if (cuda_available and bool(cfg.get("use_cuda_stream", True)))
            else contextlib.nullcontext()
        )

        with grad_ctx, stream_ctx, amp_ctx:
            for cue_idx, chunk_idx, voice, ps in jobs:
                try:
                    pack = voice_cache[voice]
                    out = pipeline.model(ps, pack[len(ps) - 1], speed, return_output=True)
                    arr = out.audio.detach().float().cpu().numpy().reshape(-1)
                    if arr.size > 0:
                        per_cue_parts.setdefault(cue_idx, {})[chunk_idx] = arr
                except Exception:
                    failed_cues.add(cue_idx)

        if cuda_available:
            torch.cuda.synchronize()

        chunks_out = []
        ch_voices = {}
        for cue_idx in sorted(cue_meta.keys()):
            voice, pause_ms = cue_meta[cue_idx]
            if cue_idx in failed_cues or cue_idx not in per_cue_parts:
                ch_missing += 1
                continue
            parts_map = per_cue_parts[cue_idx]
            ordered = [parts_map[k] for k in sorted(parts_map.keys())]
            seg_audio = trim_tail(np.concatenate(ordered))
            chunks_out.append(seg_audio)
            if pause_ms > 0:
                pad = int(SAMPLE_RATE * (pause_ms / 1000.0))
                if pad > 0:
                    chunks_out.append(np.zeros(pad, dtype=np.float32))
            ch_voices[voice] = ch_voices.get(voice, 0) + 1

        chapter_audio = np.concatenate(chunks_out) if chunks_out else np.zeros(SAMPLE_RATE, dtype=np.float32)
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
        "turbo_telemetry": {
            "tf32_enabled": want_tf32,
            "resolved_precision": resolved_prec,
            "amp_dtype": str(amp_dtype).replace("torch.", "") if amp_dtype is not None else None,
            "istft_fp32_guard": istft_guard,
            "compile_status": compile_status,
            "voice_packs_cached": len(voice_cache),
            "length_sorted": length_sort,
            "g2p_prefetch_used": True,
        },
    }
    (out_dir / "synth_manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(manifest))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def run_kokoro_turbo_batch(
    cue_sheet_path: str | Path,
    out_dir: str | Path,
    *,
    config: TurboConfig | None = None,
    python_exe: str | Path | None = None,
    candidates: Sequence[Path | str] | None = None,
    timeout_s: float = 1800.0,
) -> dict[str, Any]:
    """Run single-process warm GPU Kokoro turbo synthesis on a CueSheetV1 JSON."""
    cfg = config or TurboConfig()
    resolved_py: str | None = str(python_exe) if python_exe else None
    if not resolved_py:
        runtime = discover_kokoro_runtime(deep_import=True, candidates=candidates)
        if not runtime.get("available") or not runtime.get("python"):
            return {
                "schema": "SynthManifestV1",
                "ok": False,
                "error": "No Kokoro-capable Python interpreter discovered.",
                "runtime": runtime,
            }
        resolved_py = str(runtime["python"])

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", suffix="_turbo_batch.py", encoding="utf-8", delete=False
    ) as tf:
        tf.write(_TURBO_BATCH_SCRIPT)
        script_path = Path(tf.name)

    try:
        proc = subprocess.run(
            [resolved_py, str(script_path), str(cue_sheet_path), str(out_path), json.dumps(cfg.to_dict())],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    finally:
        try:
            script_path.unlink(missing_ok=True)
        except OSError:
            pass

    if proc.returncode != 0:
        return {
            "schema": "SynthManifestV1",
            "ok": False,
            "error": (proc.stderr or proc.stdout or f"exit_code={proc.returncode}").strip()[:1200],
            "returncode": proc.returncode,
        }

    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        try:
            parsed = json.loads(ln)
            if isinstance(parsed, dict) and parsed.get("schema") == "SynthManifestV1":
                parsed["ok"] = True
                return parsed
        except json.JSONDecodeError:
            continue
    return {
        "schema": "SynthManifestV1",
        "ok": False,
        "error": "Turbo batch subprocess did not emit SynthManifestV1 JSON.",
    }


_BENCHMARK_SCRIPT = r"""
import contextlib
import importlib.util
import json
import math
from pathlib import Path
import queue
import sys
import threading
import time

import numpy as np
import torch
from kokoro import KPipeline

SAMPLE_RATE = 24000
SILENCE_RMS_THRESHOLD = 1e-4


def trim_tail(audio: np.ndarray, threshold: float = 0.003, keep_samples: int = 2400) -> np.ndarray:
    if audio.size == 0:
        return audio
    above = np.flatnonzero(np.abs(audio) > threshold)
    if above.size == 0:
        return audio[: min(audio.size, keep_samples)]
    end = min(audio.size, int(above[-1]) + keep_samples)
    return audio[:end]


def _cast_fp32(obj):
    if torch.is_tensor(obj) and obj.is_floating_point() and obj.dtype != torch.float32:
        return obj.to(dtype=torch.float32)
    if isinstance(obj, tuple):
        return tuple(_cast_fp32(x) for x in obj)
    if isinstance(obj, list):
        return [_cast_fp32(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _cast_fp32(v) for k, v in obj.items()}
    return obj


def install_fp32_istft_guard(model):
    decoder = getattr(model, "decoder", None)
    generator = getattr(decoder, "generator", None)
    if generator is None:
        return {"guarded": False, "guarded_modules": [], "istft_dtype": "float32"}
    if getattr(generator, "_fractalpus_fp32_istft_guarded", False):
        return {
            "guarded": True,
            "guarded_modules": list(getattr(generator, "_fractalpus_guarded_modules", [])),
            "istft_dtype": "float32",
        }
    guarded = []

    def _wrap(owner, attr, label):
        orig = getattr(owner, attr, None)
        if not callable(orig):
            return

        def _fn(*args, **kwargs):
            with torch.amp.autocast("cuda", enabled=False):
                return orig(*_cast_fp32(args), **_cast_fp32(kwargs))

        setattr(owner, attr, _fn)
        guarded.append(label)

    _wrap(generator, "forward", "decoder.generator.forward")
    stft = getattr(generator, "stft", None)
    if stft is not None:
        _wrap(stft, "transform", "decoder.generator.stft.transform")
        _wrap(stft, "inverse", "decoder.generator.stft.inverse")
    generator._fractalpus_fp32_istft_guarded = True
    generator._fractalpus_guarded_modules = list(guarded)
    return {"guarded": bool(guarded), "guarded_modules": guarded, "istft_dtype": "float32"}


def g2p_segment(pipeline, text: str, lang_code: str) -> list[str]:
    if lang_code in "ab":
        _, tokens = pipeline.g2p(text)
        out = []
        for _, ps, _ in pipeline.en_tokenize(tokens):
            if ps:
                out.append(ps[:510])
        return out
    ps, _ = pipeline.g2p(text)
    return [ps[:510]] if ps else []


def compute_fidelity(a: np.ndarray, b: np.ndarray) -> dict:
    a = np.asarray(a, dtype=np.float32).reshape(-1)
    b = np.asarray(b, dtype=np.float32).reshape(-1)
    has_nan_inf = bool((not np.all(np.isfinite(a))) or (not np.all(np.isfinite(b))))
    if has_nan_inf or a.size == 0 or b.size == 0:
        return {
            "rms_delta_db": 999.0,
            "spectral_snr_db": -999.0,
            "turbo_peak": float("inf") if has_nan_inf else 0.0,
            "has_nan_inf": has_nan_inf,
            "fidelity_ok": False,
        }
    a_rms = float(np.sqrt(np.mean(np.square(a))))
    b_rms = float(np.sqrt(np.mean(np.square(b))))
    b_peak = float(np.max(np.abs(b)))
    rms_delta_db = float(20.0 * math.log10((b_rms + 1e-12) / (a_rms + 1e-12)))

    n = min(a.size, b.size)
    a_al = a[:n]
    b_al = b[:n]
    frame_len = min(1024, n)
    hop = max(1, frame_len // 4)
    win = np.hanning(frame_len).astype(np.float32)
    sig_p = 0.0
    err_p = 0.0
    for start in range(0, max(1, n - frame_len + 1), hop):
        fa = np.abs(np.fft.rfft(a_al[start : start + frame_len] * win))
        fb = np.abs(np.fft.rfft(b_al[start : start + frame_len] * win))
        sig_p += float(np.sum(fa * fa))
        diff = fa - fb
        err_p += float(np.sum(diff * diff))
    if sig_p <= 1e-18:
        snr = -999.0
    elif err_p <= 1e-18:
        snr = 120.0
    else:
        snr = float(10.0 * math.log10(sig_p / err_p))

    is_silent = b_rms < SILENCE_RMS_THRESHOLD or a_rms < SILENCE_RMS_THRESHOLD
    ok = (not has_nan_inf) and (not is_silent) and (b_peak <= 1.05) and (abs(rms_delta_db) <= 1.5) and (snr >= 18.0)
    return {
        "rms_delta_db": round(rms_delta_db, 4),
        "spectral_snr_db": round(snr, 3),
        "turbo_peak": round(b_peak, 6),
        "has_nan_inf": has_nan_inf,
        "fidelity_ok": bool(ok),
    }


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(float(s[idx]), 2)


def main() -> int:
    cue_path = Path(sys.argv[1])
    cfg = json.loads(sys.argv[2])
    cue_sheet = json.loads(cue_path.read_text(encoding="utf-8"))
    segments = []
    for ch in cue_sheet.get("chapters", []):
        segments.extend(ch.get("segments", []))

    cuda_available = bool(torch.cuda.is_available())
    device = "cuda" if cuda_available else "cpu"
    gpu_name = str(torch.cuda.get_device_name(0)) if cuda_available else "cpu"
    cap = torch.cuda.get_device_capability(0) if cuda_available else None
    is_sm80 = bool(cuda_available and cap is not None and cap[0] >= 8)
    bf16_ok = bool(cuda_available and getattr(torch.cuda, "is_bf16_supported", lambda: is_sm80)())

    ort_providers = []
    try:
        import onnxruntime as ort
        ort_providers = [str(p) for p in ort.get_available_providers()]
    except Exception:
        pass
    has_kokoro_onnx = importlib.util.find_spec("kokoro_onnx") is not None

    backend_selected = "pytorch_cuda_turbo" if cuda_available else "pytorch_cpu"
    if bool(cfg.get("prefer_onnx_cuda", False)) and has_kokoro_onnx:
        if "TensorrtExecutionProvider" in ort_providers:
            backend_selected = "onnx_tensorrt"
        elif "CUDAExecutionProvider" in ort_providers:
            backend_selected = "onnx_cuda"

    lang_code = str(cfg.get("lang_code", "a"))
    repo_id = str(cfg.get("repo_id", "hexgrad/Kokoro-82M"))
    speed = float(cfg.get("speed", 1.0))

    pipeline = KPipeline(lang_code=lang_code, repo_id=repo_id, device=device)

    # Warmup pass
    if segments:
        first_txt = str(segments[0].get("text") or "Warmup.")
        first_voice = str(segments[0].get("voice") or "af_heart")
        with torch.no_grad():
            for _, _, _ in pipeline(first_txt, voice=first_voice, speed=speed):
                pass
        if cuda_available:
            torch.cuda.synchronize()

    # ---------------- BASELINE (eager FP32, no_grad, TF32 off, sync G2P) ----------------
    if cuda_available:
        torch.set_float32_matmul_precision("highest")
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
        torch.backends.cudnn.benchmark = False
        torch.cuda.reset_peak_memory_stats()
        torch.cuda.synchronize()

    base_chunks = []
    base_seg_audios = []
    base_seg_ms = []
    base_t0 = time.perf_counter()
    with torch.no_grad():
        for seg in segments:
            txt = str(seg.get("text") or "").strip()
            voice = str(seg.get("voice") or "af_heart")
            pause_ms = int(seg.get("pause_ms_after", 250))
            if not txt:
                continue
            s0 = time.perf_counter()
            parts = []
            for _, _, audio in pipeline(txt, voice=voice, speed=speed):
                arr = np.asarray(audio, dtype=np.float32).reshape(-1)
                if arr.size > 0:
                    parts.append(arr)
            if cuda_available:
                torch.cuda.synchronize()
            base_seg_ms.append((time.perf_counter() - s0) * 1000.0)
            if parts:
                trimmed = trim_tail(np.concatenate(parts))
                base_seg_audios.append(trimmed)
                base_chunks.append(trimmed)
                if pause_ms > 0:
                    base_chunks.append(np.zeros(int(SAMPLE_RATE * (pause_ms / 1000.0)), dtype=np.float32))
    if cuda_available:
        torch.cuda.synchronize()
    base_wall = max(1e-6, time.perf_counter() - base_t0)
    base_vram_mb = round(float(torch.cuda.max_memory_allocated()) / (1024.0 * 1024.0), 2) if cuda_available else 0.0
    base_audio = np.concatenate(base_chunks) if base_chunks else np.zeros(SAMPLE_RATE, dtype=np.float32)
    base_dur = float(base_audio.size) / float(SAMPLE_RATE)
    base_rms = float(np.sqrt(np.mean(np.square(base_audio)))) if base_audio.size else 0.0

    # ---------------- TURBO (TF32/BF16+FP32-ISTFT, cached voices, async G2P, length-sort) ----------------
    precision = str(cfg.get("precision", "tf32"))
    enable_tf32 = bool(cfg.get("enable_tf32", True))
    want_tf32 = bool(cuda_available and is_sm80 and enable_tf32 and precision != "fp32")
    if want_tf32:
        torch.set_float32_matmul_precision("high")
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
    if cuda_available:
        torch.backends.cudnn.benchmark = bool(cfg.get("enable_cudnn_benchmark", False))

    resolved_prec = precision
    if resolved_prec == "auto":
        resolved_prec = "bf16" if (cuda_available and is_sm80 and bf16_ok and cfg.get("keep_istft_fp32", True)) else ("tf32" if want_tf32 else "fp32")

    amp_dtype = None
    if cuda_available:
        if resolved_prec == "bf16" and bf16_ok:
            amp_dtype = torch.bfloat16
        elif resolved_prec == "fp16":
            amp_dtype = torch.float16

    istft_guard = (
        install_fp32_istft_guard(pipeline.model)
        if bool(cfg.get("keep_istft_fp32", True))
        else {"guarded": False, "guarded_modules": [], "istft_dtype": "native"}
    )

    compile_status = {"compiled": False, "skipped_reason": "disabled_by_config"}
    if bool(cfg.get("enable_torch_compile", False)):
        has_triton = importlib.util.find_spec("triton") is not None
        if sys.platform == "win32" and not has_triton:
            compile_status = {"compiled": False, "skipped_reason": "triton_unavailable_on_windows"}
        elif not has_triton:
            compile_status = {"compiled": False, "skipped_reason": "triton_unavailable"}
        else:
            try:
                pipeline.model = torch.compile(pipeline.model, mode=str(cfg.get("compile_mode", "reduce-overhead")))
                compile_status = {"compiled": True, "skipped_reason": None}
            except Exception as exc:
                compile_status = {"compiled": False, "skipped_reason": f"compile_runtime_error:{type(exc).__name__}"}

    # Pre-cache voice packs once on GPU
    voice_cache = {}
    for seg in segments:
        v = str(seg.get("voice") or "af_heart")
        if v not in voice_cache:
            voice_cache[v] = pipeline.load_voice(v).to(device)

    length_sort = bool(cfg.get("length_sort", True))
    use_inference_mode = bool(cfg.get("use_inference_mode", True))

    if cuda_available:
        torch.cuda.reset_peak_memory_stats()
        torch.cuda.synchronize()

    turbo_t0 = time.perf_counter()
    q_out = queue.Queue(maxsize=max(1, int(cfg.get("g2p_prefetch_queue_size", 32))))

    def _g2p_worker():
        try:
            for idx, seg in enumerate(segments):
                txt = str(seg.get("text") or "").strip()
                if not txt:
                    q_out.put((idx, seg, []))
                    continue
                q_out.put((idx, seg, g2p_segment(pipeline, txt, lang_code)))
        finally:
            q_out.put(None)

    t = threading.Thread(target=_g2p_worker, daemon=True)
    t.start()
    prefetched = []
    while True:
        item = q_out.get()
        if item is None:
            break
        prefetched.append(item)
    t.join(timeout=5.0)
    prefetched.sort(key=lambda x: x[0])

    jobs = []
    cue_meta = {}
    for cue_idx, seg, ps_chunks in prefetched:
        txt = str(seg.get("text") or "").strip()
        if not txt or not ps_chunks:
            continue
        voice = str(seg.get("voice") or "af_heart")
        pause_ms = int(seg.get("pause_ms_after", 250))
        cue_meta[cue_idx] = (voice, pause_ms)
        for chunk_idx, ps in enumerate(ps_chunks):
            if ps:
                jobs.append((cue_idx, chunk_idx, voice, ps))

    if length_sort:
        jobs.sort(key=lambda j: (len(j[3]), j[0], j[1]))

    per_cue_parts = {}
    turbo_seg_ms = []
    grad_ctx = torch.inference_mode() if use_inference_mode else torch.no_grad()
    amp_ctx = (
        torch.amp.autocast("cuda", dtype=amp_dtype)
        if (cuda_available and amp_dtype is not None)
        else contextlib.nullcontext()
    )
    stream_ctx = (
        torch.cuda.stream(torch.cuda.Stream())
        if (cuda_available and bool(cfg.get("use_cuda_stream", True)))
        else contextlib.nullcontext()
    )

    with grad_ctx, stream_ctx, amp_ctx:
        for cue_idx, chunk_idx, voice, ps in jobs:
            s0 = time.perf_counter()
            pack = voice_cache[voice]
            out = pipeline.model(ps, pack[len(ps) - 1], speed, return_output=True)
            arr = out.audio.detach().float().cpu().numpy().reshape(-1)
            if cuda_available:
                torch.cuda.synchronize()
            turbo_seg_ms.append((time.perf_counter() - s0) * 1000.0)
            if arr.size > 0:
                per_cue_parts.setdefault(cue_idx, {})[chunk_idx] = arr

    if cuda_available:
        torch.cuda.synchronize()

    turbo_chunks = []
    turbo_seg_audios = []
    for cue_idx in sorted(cue_meta.keys()):
        _, pause_ms = cue_meta[cue_idx]
        parts_map = per_cue_parts.get(cue_idx)
        if not parts_map:
            continue
        ordered = [parts_map[k] for k in sorted(parts_map.keys())]
        trimmed = trim_tail(np.concatenate(ordered))
        turbo_seg_audios.append(trimmed)
        turbo_chunks.append(trimmed)
        if pause_ms > 0:
            turbo_chunks.append(np.zeros(int(SAMPLE_RATE * (pause_ms / 1000.0)), dtype=np.float32))

    turbo_wall = max(1e-6, time.perf_counter() - turbo_t0)
    turbo_vram_mb = round(float(torch.cuda.max_memory_allocated()) / (1024.0 * 1024.0), 2) if cuda_available else 0.0
    turbo_audio = np.concatenate(turbo_chunks) if turbo_chunks else np.zeros(SAMPLE_RATE, dtype=np.float32)
    turbo_dur = float(turbo_audio.size) / float(SAMPLE_RATE)
    turbo_rms = float(np.sqrt(np.mean(np.square(turbo_audio)))) if turbo_audio.size else 0.0

    base_rtf = base_dur / base_wall
    turbo_rtf = turbo_dur / turbo_wall
    if base_seg_audios and len(base_seg_audios) == len(turbo_seg_audios):
        seg_snrs = [compute_fidelity(ba, ta)["spectral_snr_db"] for ba, ta in zip(base_seg_audios, turbo_seg_audios)]
        fidelity = compute_fidelity(base_audio, turbo_audio)
        mean_snr = round(float(sum(seg_snrs) / len(seg_snrs)), 3)
        fidelity["spectral_snr_db"] = mean_snr
        fidelity["fidelity_ok"] = bool(
            (not fidelity["has_nan_inf"])
            and (turbo_rms >= SILENCE_RMS_THRESHOLD)
            and (fidelity["turbo_peak"] <= 1.05)
            and (abs(fidelity["rms_delta_db"]) <= 1.5)
            and (mean_snr >= 18.0)
        )
    else:
        fidelity = compute_fidelity(base_audio, turbo_audio)

    receipt = {
        "schema": "TTSBenchmarkV1",
        "available": True,
        "ok": bool(fidelity["fidelity_ok"]),
        "device": device,
        "gpu_name": gpu_name,
        "device_capability": list(cap) if cap else None,
        "torch_version": str(getattr(torch, "__version__", "")),
        "cuda_version": getattr(getattr(torch, "version", None), "cuda", None),
        "onnx_runtime_providers": ort_providers,
        "backend_selected": backend_selected,
        "compile_status": compile_status,
        "istft_fp32_guard": istft_guard,
        "baseline": {
            "audio_duration_s": round(base_dur, 3),
            "wall_time_s": round(base_wall, 4),
            "rtf": round(base_rtf, 2),
            "p50_segment_ms": _pct(base_seg_ms, 50),
            "p95_segment_ms": _pct(base_seg_ms, 95),
            "cuda_max_memory_allocated_mb": base_vram_mb,
            "rms": round(base_rms, 6),
            "segments_synthesized": len(base_seg_ms),
        },
        "turbo": {
            "audio_duration_s": round(turbo_dur, 3),
            "wall_time_s": round(turbo_wall, 4),
            "rtf": round(turbo_rtf, 2),
            "p50_segment_ms": _pct(turbo_seg_ms, 50),
            "p95_segment_ms": _pct(turbo_seg_ms, 95),
            "cuda_max_memory_allocated_mb": turbo_vram_mb,
            "rms": round(turbo_rms, 6),
            "segments_synthesized": len(turbo_seg_ms),
            "tf32_enabled": want_tf32,
            "amp_dtype": str(amp_dtype).replace("torch.", "") if amp_dtype is not None else None,
            "resolved_precision": resolved_prec,
            "length_sorted": length_sort,
            "g2p_prefetch_used": True,
            "voice_packs_cached": len(voice_cache),
        },
        "comparison": {
            "speedup_x": round(turbo_rtf / max(1e-6, base_rtf), 3),
            "rtf_delta": round(turbo_rtf - base_rtf, 2),
            "vram_delta_mb": round(turbo_vram_mb - base_vram_mb, 2),
            "rms_delta_db": fidelity["rms_delta_db"],
            "spectral_snr_db": fidelity["spectral_snr_db"],
            "turbo_peak": fidelity["turbo_peak"],
            "fidelity_ok": fidelity["fidelity_ok"],
        },
    }
    print(json.dumps(receipt))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def benchmark_tts_turbo(
    *,
    cue_sheet_path: str | Path | None = None,
    num_segments: int = 8,
    voices: Sequence[str] = ("af_heart", "am_michael"),
    config: TurboConfig | None = None,
    python_exe: str | Path | None = None,
    candidates: Sequence[Path | str] | None = None,
    timeout_s: float = 600.0,
) -> dict[str, Any]:
    """Run a live hardware A/B benchmark comparing Baseline vs CUDA Turbo TTS."""
    cfg = config or TurboConfig()
    resolved_py: str | None = str(python_exe) if python_exe else None
    if not resolved_py:
        runtime = discover_kokoro_runtime(deep_import=True, candidates=candidates)
        if not runtime.get("available") or not runtime.get("python"):
            return {
                "schema": "TTSBenchmarkV1",
                "available": False,
                "ok": False,
                "error": "No Kokoro-capable Python interpreter discovered.",
            }
        resolved_py = str(runtime["python"])

    temp_files: list[Path] = []
    try:
        if cue_sheet_path is not None:
            cue_file = Path(cue_sheet_path)
        else:
            cue_data = build_default_benchmark_cuesheet(num_segments=num_segments, voices=voices)
            with tempfile.NamedTemporaryFile(
                mode="w", suffix="_bench_cues.json", encoding="utf-8", delete=False
            ) as cf:
                json.dump(cue_data, cf)
                cue_file = Path(cf.name)
                temp_files.append(cue_file)

        with tempfile.NamedTemporaryFile(
            mode="w", suffix="_bench_tts.py", encoding="utf-8", delete=False
        ) as sf_tmp:
            sf_tmp.write(_BENCHMARK_SCRIPT)
            script_file = Path(sf_tmp.name)
            temp_files.append(script_file)

        proc = subprocess.run(
            [resolved_py, str(script_file), str(cue_file), json.dumps(cfg.to_dict())],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    finally:
        for tf in temp_files:
            try:
                tf.unlink(missing_ok=True)
            except OSError:
                pass

    if proc.returncode != 0:
        return {
            "schema": "TTSBenchmarkV1",
            "available": False,
            "ok": False,
            "error": (proc.stderr or proc.stdout or f"exit_code={proc.returncode}").strip()[:1200],
            "returncode": proc.returncode,
        }

    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        try:
            parsed = json.loads(ln)
            if isinstance(parsed, dict) and parsed.get("schema") == "TTSBenchmarkV1":
                return parsed
        except json.JSONDecodeError:
            continue

    return {
        "schema": "TTSBenchmarkV1",
        "available": False,
        "ok": False,
        "error": "Benchmark subprocess did not emit TTSBenchmarkV1 JSON.",
    }
