"""Cellular CLI command: ``fractalpus podcast-bench`` (CUDA TTS Turbo benchmark)."""

from __future__ import annotations

import argparse
import json

from fractalpus.commands import CommandSpec
from fractalpus.podcast.cuda_turbo_engine import (
    TurboConfig,
    benchmark_tts_turbo,
    detect_cuda_turbo_capabilities,
    select_acceleration_backend,
)


def _format_human_probe(payload: dict) -> str:
    caps = payload.get("capabilities") or {}
    backend = payload.get("backend_selected") or {}
    lines = [
        f"GPU: {caps.get('gpu_name') or 'CPU-only'} ({caps.get('sm_arch') or 'n/a'})",
        f"CUDA: {caps.get('cuda_available')} | Torch: {caps.get('torch_version')} | CUDA Ver: {caps.get('cuda_version')}",
        f"TF32: {caps.get('tf32_supported')} | BF16: {caps.get('bf16_supported')} | Triton: {caps.get('has_triton')}",
        f"ONNX Providers: {', '.join(caps.get('onnx_runtime_providers') or []) or 'none'} | kokoro_onnx: {caps.get('has_kokoro_onnx')}",
        f"Selected Backend: {backend.get('backend')} ({backend.get('reason')})",
    ]
    return "\n".join(lines)


def _format_human_benchmark(receipt: dict) -> str:
    if not receipt.get("available"):
        return f"CUDA TTS Turbo benchmark unavailable: {receipt.get('error', 'unknown error')}"
    base = receipt.get("baseline") or {}
    turbo = receipt.get("turbo") or {}
    comp = receipt.get("comparison") or {}
    lines = [
        f"GPU: {receipt.get('gpu_name')} | Capability: {receipt.get('device_capability')} | Backend: {receipt.get('backend_selected')}",
        f"Baseline: {base.get('audio_duration_s')}s audio in {base.get('wall_time_s')}s ({base.get('rtf')}x RTF, p50={base.get('p50_segment_ms')}ms, p95={base.get('p95_segment_ms')}ms, VRAM={base.get('cuda_max_memory_allocated_mb')}MB)",
        f"Turbo   : {turbo.get('audio_duration_s')}s audio in {turbo.get('wall_time_s')}s ({turbo.get('rtf')}x RTF, p50={turbo.get('p50_segment_ms')}ms, p95={turbo.get('p95_segment_ms')}ms, VRAM={turbo.get('cuda_max_memory_allocated_mb')}MB)",
        f"Speedup : {comp.get('speedup_x')}x | SNR: {comp.get('spectral_snr_db')} dB | RMS delta: {comp.get('rms_delta_db')} dB | Fidelity OK: {comp.get('fidelity_ok')}",
    ]
    return "\n".join(lines)


def cmd_podcast_bench(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    probe_only = bool(getattr(args, "probe_only", False))
    python_override = getattr(args, "python", None)
    timeout_s = float(getattr(args, "timeout", 600.0))

    config = TurboConfig(
        precision=str(getattr(args, "precision", "tf32")),
        length_sort=bool(getattr(args, "length_sort", True)),
        enable_torch_compile=bool(getattr(args, "compile", False)),
        prefer_onnx_cuda=bool(getattr(args, "prefer_onnx_cuda", False)),
        speed=float(getattr(args, "speed", 1.0)),
    )

    if probe_only:
        caps = detect_cuda_turbo_capabilities(
            python_exe=python_override,
            timeout_s=min(timeout_s, 60.0),
        )
        backend = select_acceleration_backend(caps, config)
        payload = {
            "schema": "TTSCapabilityProbeV1",
            "ok": True,
            "capabilities": caps.to_dict(),
            "backend_selected": backend,
            "config": config.to_dict(),
        }
        if as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(_format_human_probe(payload))
        return 0

    voices_raw = str(getattr(args, "voices", "af_heart,am_michael") or "af_heart,am_michael")
    voices = tuple(v.strip() for v in voices_raw.split(",") if v.strip()) or (
        "af_heart",
        "am_michael",
    )

    receipt = benchmark_tts_turbo(
        cue_sheet_path=getattr(args, "cue_sheet", None),
        num_segments=int(getattr(args, "segments", 8)),
        voices=voices,
        config=config,
        python_exe=python_override,
        timeout_s=timeout_s,
    )
    if as_json:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    else:
        print(_format_human_benchmark(receipt))
    return 0 if receipt.get("ok") else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "podcast-bench",
        help="Probe RTX/CUDA capabilities and run live Baseline vs CUDA Turbo TTS benchmarks.",
    )
    p.add_argument("--json", action="store_true", help="Emit structured JSON receipt.")
    p.add_argument(
        "--probe-only",
        action="store_true",
        help="Only probe GPU/CUDA/TF32/BF16/Triton/ONNX capabilities without synthesis.",
    )
    p.add_argument(
        "--segments",
        type=int,
        default=8,
        help="Number of benchmark segments for the built-in dual-voice CueSheet.",
    )
    p.add_argument(
        "--cue-sheet",
        default=None,
        help="Optional custom CueSheetV1 JSON path.",
    )
    p.add_argument(
        "--precision",
        choices=("auto", "tf32", "bf16", "fp16", "fp32"),
        default="tf32",
        help="Turbo compute precision mode (ISTFT always stays FP32).",
    )
    p.add_argument(
        "--length-sort",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable length-sorted micro-scheduling with exact cue-order reassembly.",
    )
    p.add_argument(
        "--compile",
        action="store_true",
        help="Attempt torch.compile with Windows-safe fallback when Triton is unavailable.",
    )
    p.add_argument(
        "--prefer-onnx-cuda",
        action="store_true",
        help="Prefer ONNX Runtime CUDA/TensorRT EP when kokoro_onnx and GPU EP are available.",
    )
    p.add_argument(
        "--voices",
        default="af_heart,am_michael",
        help="Comma-separated voice IDs for the built-in benchmark.",
    )
    p.add_argument("--speed", type=float, default=1.0, help="Speech speed multiplier.")
    p.add_argument(
        "--python",
        default=None,
        help="Optional Kokoro Python interpreter override (dynamically discovered by default).",
    )
    p.add_argument("--timeout", type=float, default=600.0, help="Subprocess timeout in seconds.")
    p.set_defaults(func=cmd_podcast_bench)
    return p


COMMAND_SPEC = CommandSpec(
    name="podcast-bench",
    help="Probe RTX/CUDA capabilities and run live Baseline vs CUDA Turbo TTS benchmarks.",
    register_parser=register_parser,
    handler=cmd_podcast_bench,
    group="ops",
)
