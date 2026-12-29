"""Local Kokoro-82M TTS provider cell (CUDA / MLX / MPS / ONNX / CPU)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.podcast.kokoro_driver import discover_kokoro_runtime, run_kokoro_batch

__all__ = ["KokoroLocalProvider"]


class KokoroLocalProvider:
    """Self-contained local Kokoro-82M provider ($0 local synthesis)."""

    provider_id: str = "kokoro_local"
    kind: str = "local"
    supports_multispeaker: bool = True

    def probe(self, *, deep_import: bool = False) -> dict[str, Any]:
        info = discover_kokoro_runtime(deep_import=deep_import)
        available = bool(info.get("available"))
        gpu_available = bool(info.get("gpu_available"))
        backend = str(info.get("selected_backend") or info.get("backend") or "unavailable")
        return {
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
