"""Unit tests for WN6-07: RTX 4070 Ada Lovelace (sm_89) CUDA TTS Turbo Engine."""

from __future__ import annotations

from contextlib import contextmanager
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.commands import get_command_spec
from fractalpus.podcast.cuda_turbo_engine import (
    HardwareCapabilities,
    TurboConfig,
    compute_audio_fidelity_metrics,
    configure_ada_tensor_cores,
    detect_onnx_cuda_backend,
    install_fp32_istft_guard,
    maybe_compile_model,
    schedule_and_reassemble_chapter,
    select_acceleration_backend,
)


# ---------------------------------------------------------------------------
# 1. Ada Lovelace / Ampere TF32 & sm_80+ configuration tests
# ---------------------------------------------------------------------------


def _make_fake_torch(
    *,
    cuda_available: bool = True,
    capability: tuple[int, int] = (8, 9),
    bf16_supported: bool = True,
) -> SimpleNamespace:
    state: dict[str, Any] = {"matmul_precision": "highest"}

    def _set_prec(val: str) -> None:
        state["matmul_precision"] = val

    matmul = SimpleNamespace(allow_tf32=False)
    cudnn = SimpleNamespace(allow_tf32=False, benchmark=False)
    backends = SimpleNamespace(cuda=SimpleNamespace(matmul=matmul), cudnn=cudnn)
    cuda = SimpleNamespace(
        is_available=lambda: cuda_available,
        get_device_capability=lambda idx=0: capability,
        is_bf16_supported=lambda: bf16_supported,
    )
    return SimpleNamespace(
        cuda=cuda,
        backends=backends,
        set_float32_matmul_precision=_set_prec,
        _state=state,
    )


def test_configure_ada_tensor_cores_enables_tf32_on_sm89() -> None:
    fake_torch = _make_fake_torch(cuda_available=True, capability=(8, 9), bf16_supported=True)
    receipt = configure_ada_tensor_cores(
        fake_torch, TurboConfig(precision="tf32", enable_cudnn_benchmark=True)
    )
    assert receipt["cuda_available"] is True
    assert receipt["is_sm80_plus"] is True
    assert receipt["tf32_enabled"] is True
    assert receipt["cudnn_tf32_enabled"] is True
    assert receipt["cudnn_benchmark_enabled"] is True
    assert receipt["float32_matmul_precision"] == "high"
    assert fake_torch.backends.cuda.matmul.allow_tf32 is True
    assert fake_torch.backends.cudnn.allow_tf32 is True
    assert fake_torch.backends.cudnn.benchmark is True


def test_configure_ada_tensor_cores_honest_on_cpu_and_pre_ampere() -> None:
    cpu_torch = _make_fake_torch(cuda_available=False)
    cpu_receipt = configure_ada_tensor_cores(cpu_torch, TurboConfig(precision="tf32"))
    assert cpu_receipt["cuda_available"] is False
    assert cpu_receipt["tf32_enabled"] is False
    assert cpu_receipt["cudnn_benchmark_enabled"] is False

    turing_torch = _make_fake_torch(cuda_available=True, capability=(7, 5), bf16_supported=False)
    turing_receipt = configure_ada_tensor_cores(turing_torch, TurboConfig(precision="tf32"))
    assert turing_receipt["cuda_available"] is True
    assert turing_receipt["is_sm80_plus"] is False
    assert turing_receipt["tf32_enabled"] is False
    assert turing_torch.backends.cuda.matmul.allow_tf32 is False


# ---------------------------------------------------------------------------
# 2. FP32 ISTFT/STFT guardrail tests
# ---------------------------------------------------------------------------


class _FakeTensor:
    def __init__(self, dtype: str) -> None:
        self.dtype = dtype

    def is_floating_point(self) -> bool:
        return True

    def to(self, *, dtype: str) -> _FakeTensor:
        return _FakeTensor(dtype)


def test_install_fp32_istft_guard_forces_fp32_and_disables_autocast() -> None:
    autocast_stack: list[bool] = [True]
    observed: list[tuple[str, bool, str]] = []

    @contextmanager
    def _fake_autocast(device_type: str, enabled: bool = True):
        _ = device_type
        autocast_stack.append(enabled)
        try:
            yield
        finally:
            autocast_stack.pop()

    fake_torch = SimpleNamespace(
        float32="float32",
        amp=SimpleNamespace(autocast=_fake_autocast),
    )

    class _FakeSTFT:
        def transform(self, x: _FakeTensor) -> _FakeTensor:
            observed.append(("transform", autocast_stack[-1], x.dtype))
            return x

        def inverse(self, spec: _FakeTensor, phase: _FakeTensor) -> _FakeTensor:
            observed.append(("inverse", autocast_stack[-1], f"{spec.dtype}/{phase.dtype}"))
            return spec

    class _FakeGenerator:
        def __init__(self) -> None:
            self.stft = _FakeSTFT()

        def forward(self, x: _FakeTensor) -> _FakeTensor:
            observed.append(("forward", autocast_stack[-1], x.dtype))
            h = self.stft.transform(x)
            return self.stft.inverse(h, h)

    model = SimpleNamespace(decoder=SimpleNamespace(generator=_FakeGenerator()))

    rec1 = install_fp32_istft_guard(model, fake_torch)
    assert rec1["guarded"] is True
    assert rec1["already_guarded"] is False
    assert "decoder.generator.forward" in rec1["guarded_modules"]
    assert "decoder.generator.stft.transform" in rec1["guarded_modules"]
    assert "decoder.generator.stft.inverse" in rec1["guarded_modules"]

    # Idempotency check
    rec2 = install_fp32_istft_guard(model, fake_torch)
    assert rec2["already_guarded"] is True

    # Simulate active BF16 autocast calling generator
    out = model.decoder.generator.forward(_FakeTensor("bfloat16"))
    assert out.dtype == "float32"
    assert observed == [
        ("forward", False, "float32"),
        ("transform", False, "float32"),
        ("inverse", False, "float32/float32"),
    ]
    assert autocast_stack == [True]


# ---------------------------------------------------------------------------
# 3. Async G2P prefetch + voice caching + length-sort + exact cue reassembly
# ---------------------------------------------------------------------------


def test_async_g2p_voice_cache_length_sort_and_exact_reassembly() -> None:
    segments = [
        {"text": "long segment one", "voice": "af_heart", "pause_ms_after": 100},
        {"text": "short", "voice": "am_michael", "pause_ms_after": 200},
        {"text": "medium seg", "voice": "af_heart", "pause_ms_after": 50},
        {"text": "x", "voice": "am_michael", "pause_ms_after": 0},
    ]
    phoneme_map = {
        "long segment one": ["p" * 40],
        "short": ["p" * 10],
        "medium seg": ["p" * 25],
        "x": ["p" * 3],
    }
    voice_loads: list[str] = []

    def _g2p(seg: dict[str, Any]) -> list[str]:
        return phoneme_map[seg["text"]]

    def _load_voice(voice: str) -> str:
        voice_loads.append(voice)
        return f"PACK:{voice}"

    # Emit distinct constant amplitudes per phoneme length so we can verify exact cue order!
    amp_by_len = {40: 0.4, 10: 0.1, 25: 0.25, 3: 0.03}

    def _synth(ps: str, pack: str, voice: str) -> list[float]:
        assert pack == f"PACK:{voice}"
        val = amp_by_len[len(ps)]
        return [val] * 20

    res = schedule_and_reassemble_chapter(
        segments,
        g2p_fn=_g2p,
        load_voice_fn=_load_voice,
        synth_fn=_synth,
        sample_rate=100,  # 100 Hz -> 100ms = 10 samples, 200ms = 20 samples, 50ms = 5 samples
        length_sort=True,
        trim_tail_fn=lambda x: x,
    )

    # Voice packs loaded strictly ONCE per distinct voice
    assert sorted(voice_loads) == ["af_heart", "am_michael"]
    assert res["voice_packs_cached"] == 2

    # Execution order must be strictly sorted by phoneme length ascending: 3, 10, 25, 40
    exec_lens = [item[2] for item in res["execution_order"]]
    assert exec_lens == [3, 10, 25, 40]

    # Output audio must be in EXACT original cue order with exact pause_ms_after zeros
    audio = [round(float(x), 3) for x in res["audio"]]
    expected = (
        [0.4] * 20
        + [0.0] * 10
        + [0.1] * 20
        + [0.0] * 20
        + [0.25] * 20
        + [0.0] * 5
        + [0.03] * 20
    )
    assert audio == expected
    assert res["missing_segments"] == 0


# ---------------------------------------------------------------------------
# 4. Windows no-Triton torch.compile graceful fallback tests
# ---------------------------------------------------------------------------


def test_maybe_compile_model_skips_cleanly_on_windows_without_triton() -> None:
    sentinel_model = object()
    called = []

    def _compile(m: Any, mode: str = "reduce-overhead") -> Any:
        called.append(mode)
        return m

    fake_torch = SimpleNamespace(compile=_compile)
    cfg = TurboConfig(enable_torch_compile=True)

    model_out, status = maybe_compile_model(
        sentinel_model, fake_torch, cfg, platform_name="win32", has_triton=False
    )
    assert model_out is sentinel_model
    assert status["compiled"] is False
    assert status["skipped_reason"] == "triton_unavailable_on_windows"
    assert called == []


def test_maybe_compile_model_catches_runtime_compile_error() -> None:
    sentinel_model = object()

    def _boom(m: Any, mode: str = "reduce-overhead") -> Any:
        raise RuntimeError("inductor failed")

    fake_torch = SimpleNamespace(compile=_boom)
    cfg = TurboConfig(enable_torch_compile=True)

    model_out, status = maybe_compile_model(
        sentinel_model, fake_torch, cfg, platform_name="linux", has_triton=True
    )
    assert model_out is sentinel_model
    assert status["compiled"] is False
    assert status["skipped_reason"] == "compile_runtime_error:RuntimeError"


# ---------------------------------------------------------------------------
# 5. ONNX Runtime CUDA / TensorRT EP backend selection tests
# ---------------------------------------------------------------------------


def test_onnx_backend_detection_and_priority() -> None:
    fake_ort = SimpleNamespace(
        get_available_providers=lambda: [
            "TensorrtExecutionProvider",
            "CUDAExecutionProvider",
            "CPUExecutionProvider",
        ]
    )
    ort_info = detect_onnx_cuda_backend(fake_ort, has_kokoro_onnx=True)
    assert ort_info["onnx_gpu_ready"] is True
    assert ort_info["preferred_gpu_ep"] == "TensorrtExecutionProvider"

    caps_trt = HardwareCapabilities(
        cuda_available=True,
        onnx_runtime_providers=["TensorrtExecutionProvider", "CUDAExecutionProvider"],
        has_kokoro_onnx=True,
    )
    assert select_acceleration_backend(caps_trt, TurboConfig(prefer_onnx_cuda=True))["backend"] == "onnx_tensorrt"

    caps_cuda_ep = HardwareCapabilities(
        cuda_available=True,
        onnx_runtime_providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
        has_kokoro_onnx=True,
    )
    assert select_acceleration_backend(caps_cuda_ep, TurboConfig(prefer_onnx_cuda=True))["backend"] == "onnx_cuda"

    # Without kokoro_onnx, falls back to pytorch_cuda_turbo
    caps_no_ko = HardwareCapabilities(
        cuda_available=True,
        onnx_runtime_providers=["CUDAExecutionProvider"],
        has_kokoro_onnx=False,
    )
    assert select_acceleration_backend(caps_no_ko, TurboConfig(prefer_onnx_cuda=True))["backend"] == "pytorch_cuda_turbo"

    # CPU-only fallback
    caps_cpu = HardwareCapabilities(cuda_available=False)
    assert select_acceleration_backend(caps_cpu, TurboConfig())["backend"] == "pytorch_cpu"


# ---------------------------------------------------------------------------
# 6. Audio fidelity metric tests
# ---------------------------------------------------------------------------


def test_compute_audio_fidelity_metrics_identical_and_corrupted() -> None:
    sine = [0.25 * math.sin(2.0 * math.pi * 440.0 * i / 24000.0) for i in range(4096)]
    ok_metrics = compute_audio_fidelity_metrics(sine, sine)
    assert ok_metrics["fidelity_ok"] is True
    assert abs(ok_metrics["rms_delta_db"]) < 1e-3
    assert ok_metrics["spectral_snr_db"] >= 100.0

    silent = [0.0] * 4096
    bad_metrics = compute_audio_fidelity_metrics(sine, silent)
    assert bad_metrics["fidelity_ok"] is False

    nan_wave = [float("nan")] * 128
    nan_metrics = compute_audio_fidelity_metrics(sine, nan_wave)
    assert nan_metrics["fidelity_ok"] is False
    assert nan_metrics["has_nan_inf"] is True


# ---------------------------------------------------------------------------
# 7. CLI discovery, --probe-only, and public hygiene checks
# ---------------------------------------------------------------------------


def test_podcast_bench_cli_discovery_and_probe_only(capsys: pytest.CaptureFixture[str]) -> None:
    spec = get_command_spec("podcast-bench")
    assert spec is not None
    assert spec.name == "podcast-bench"

    args = SimpleNamespace(
        json=True,
        probe_only=True,
        precision="tf32",
        length_sort=True,
        compile=False,
        prefer_onnx_cuda=False,
        speed=1.0,
        python=None,
        timeout=30.0,
    )
    rc = spec.handler(args)
    assert rc == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["schema"] == "TTSCapabilityProbeV1"
    assert captured["ok"] is True
    assert "capabilities" in captured
    assert "backend_selected" in captured


def test_no_hardcoded_user_paths_in_new_files() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    targets = [
        repo_root / "fractalpus" / "podcast" / "cuda_turbo_engine.py",
        repo_root / "fractalpus" / "commands" / "podcast_bench_cmd.py",
    ]
    forbidden = ("C:\\Users\\", "/Users/", "/home/")
    for path in targets:
        text = path.read_text(encoding="utf-8")
        for needle in forbidden:
            assert needle not in text, f"Found forbidden path {needle!r} in {path.name}"
