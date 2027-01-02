"""Local Kokoro-82M TTS provider cell (CUDA / MLX / MPS / ONNX / CPU)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.podcast.cuda_turbo_engine import (
    TurboConfig,
    detect_cuda_turbo_capabilities,
    run_kokoro_turbo_batch,
    select_acceleration_backend,
)
from fractalpus.podcast.kokoro_driver import discover_kokoro_runtime, run_kokoro_batch

__all__ = ["KokoroLocalProvider"]


class KokoroLocalProvider:
    """Self-contained local Kokoro-82M provider ($0 local synthesis)."""

    provider_id: str = "kokoro_local"
    kind: str = "local"
    supports_multispeaker: bool = True

    def probe(
        self,
        *,
        deep_import: bool = True,
        prefer_onnx_cuda: bool = False,
    ) -> dict[str, Any]:
        info = discover_kokoro_runtime(deep_import=deep_import)
        available = bool(info.get("available"))
        raw_gpu = info.get("gpu_available")
        gpu_available = None if raw_gpu is None else bool(raw_gpu)
        backend = str(info.get("selected_backend") or info.get("backend") or "unavailable")
        result: dict[str, Any] = {
            "provider_id": self.provider_id,
            "kind": self.kind,
            "cost_tier": "local_free",
            "supports_multispeaker": self.supports_multispeaker,
            "available": available,
            "gpu_available": gpu_available,
            "backend": backend,
            "reason": "ready" if available else str(info.get("reason") or "kokoro_runtime_not_found"),
            "runtime": info,
        }
        if deep_import and available and str(info.get("accelerator") or "") == "cuda":
            caps = detect_cuda_turbo_capabilities(python_exe=info.get("python"))
            turbo_cfg = TurboConfig(prefer_onnx_cuda=prefer_onnx_cuda)
            selected = select_acceleration_backend(caps, turbo_cfg)
            result["turbo_capabilities"] = caps.to_dict()
            result["selected_acceleration_backend"] = selected
        return result

    def synthesize_cues(
        self,
        cues: Mapping[str, Any],
        out_dir: Path | str,
        voice_map: Mapping[str, str],
        speed: float = 1.0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        cue_path = kwargs.get("cue_path")
        if cue_path is None:
            cue_path = out / "cue_sheet.json"
            Path(cue_path).write_text(json.dumps(dict(cues), indent=2, sort_keys=True), encoding="utf-8")
        python_exe = kwargs.get("python_exe")
        workers = int(kwargs.get("workers", 3))
        use_turbo = bool(kwargs.get("use_turbo", False) or kwargs.get("turbo", False))
        if use_turbo:
            turbo_config = kwargs.get("turbo_config")
            cfg = (
                turbo_config
                if isinstance(turbo_config, TurboConfig)
                else (
                    TurboConfig.from_dict({**dict(turbo_config), "speed": float(speed)})
                    if isinstance(turbo_config, Mapping)
                    else TurboConfig(speed=float(speed))
                )
            )
            manifest = run_kokoro_turbo_batch(
                cue_path,
                out,
                config=cfg,
                python_exe=python_exe,
            )
        else:
            manifest = run_kokoro_batch(
                cue_path,
                out,
                python_exe=python_exe,
                speed=float(speed),
                workers=workers,
            )
        manifest["provider_id"] = self.provider_id
        manifest["provider_kind"] = self.kind
        return manifest
