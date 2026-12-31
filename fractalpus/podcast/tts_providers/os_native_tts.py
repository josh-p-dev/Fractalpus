"""Zero-setup Day-0 OS-native local TTS provider cell (Windows SAPI / macOS say / Linux espeak-ng)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.podcast.tts_providers import (
    measure_wav_duration,
    stitch_wav_files_stdlib,
)
from fractalpus.subprocess_utils import (
    build_powershell_command,
    windows_silent_subprocess_kwargs,
)

__all__ = ["OSNativeTTSProvider"]


def _detect_os_backend() -> tuple[bool, str, str]:
    if sys.platform == "win32":
        ps = shutil.which("powershell.exe") or shutil.which("powershell")
        if ps:
            return True, "windows_sapi", ps
        return False, "windows_sapi", "powershell_not_found"
    if sys.platform == "darwin":
        say_bin = shutil.which("say")
        afconvert = shutil.which("afconvert") or shutil.which("ffmpeg")
        if say_bin and afconvert:
            return True, "macos_say", say_bin
        return False, "macos_say", "say_or_afconvert_not_found"
    espeak = shutil.which("espeak-ng") or shutil.which("espeak")
    if espeak:
        return True, "linux_espeak", espeak
    return False, "linux_espeak", "espeak_ng_not_found"


def _synth_segment_os(text: str, out_wav: Path, *, speed: float = 1.0) -> bool:
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        ps = shutil.which("powershell.exe") or shutil.which("powershell")
        if not ps:
            return False
        rate = max(-10, min(10, round((float(speed) - 1.0) * 5.0)))
        safe_text = str(text or "").replace("'", "''")
        safe_path = str(out_wav).replace("'", "''")
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.Rate = {rate}; "
            f"$s.SetOutputToWaveFile('{safe_path}'); "
            f"$s.Speak('{safe_text}'); "
            "$s.Dispose()"
        )
        proc = subprocess.run(
            build_powershell_command(script, executable=ps),
            shell=False,
            capture_output=True,
            text=True,
            timeout=60.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 44

    if sys.platform == "darwin":
        say_bin = shutil.which("say")
        afconvert = shutil.which("afconvert")
        if not say_bin or not afconvert:
            return False
        tmp_aiff = out_wav.with_suffix(".aiff")
        wpm = max(100, min(300, round(175 * float(speed))))
        p1 = subprocess.run(
            [say_bin, "-r", str(wpm), "-o", str(tmp_aiff), str(text or "")],
            shell=False,
            capture_output=True,
            timeout=60.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if p1.returncode != 0 or not tmp_aiff.is_file():
            return False
        p2 = subprocess.run(
            [afconvert, "-f", "WAVE", "-d", "LEI16@24000", str(tmp_aiff), str(out_wav)],
            shell=False,
            capture_output=True,
            timeout=60.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        tmp_aiff.unlink(missing_ok=True)
        return p2.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 44

    espeak = shutil.which("espeak-ng") or shutil.which("espeak")
    if not espeak:
        return False
    wpm = max(100, min(300, round(165 * float(speed))))
    proc = subprocess.run(
        [espeak, "-s", str(wpm), "-w", str(out_wav), str(text or "")],
        shell=False,
        capture_output=True,
        timeout=60.0,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    return proc.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 44


class OSNativeTTSProvider:
    """Zero-setup Day-0 local OS TTS fallback ($0, zero GPU, zero API keys)."""

    provider_id: str = "os_native"
    kind: str = "local"
    supports_multispeaker: bool = False

    def probe(self) -> dict[str, Any]:
        available, backend, detail = _detect_os_backend()
        return {
            "provider_id": self.provider_id,
            "kind": self.kind,
            "cost_tier": "local_free",
            "supports_multispeaker": self.supports_multispeaker,
            "available": available,
            "backend": backend,
            "reason": "ready" if available else detail,
        }

    def synthesize_cues(
        self,
        cues: Mapping[str, Any],
        out_dir: Path | str,
        voice_map: Mapping[str, str],
        speed: float = 1.0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del voice_map, kwargs
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        probe_info = self.probe()
        if not probe_info.get("available"):
            return {
                "ok": False,
                "provider_id": self.provider_id,
                "provider_kind": self.kind,
                "error": str(probe_info.get("reason") or "os_native_tts_unavailable"),
                "chapters": [],
                "missing_segments": 1,
                "actual_duration_seconds": 0.0,
            }

        chapters = cues.get("chapters") if isinstance(cues.get("chapters"), list) else []
        chapter_results: list[dict[str, Any]] = []
        voice_counts: dict[str, int] = {}
        missing_segments = 0
        total_duration = 0.0

        for c_idx, ch in enumerate(chapters, start=1):
            if not isinstance(ch, Mapping):
                continue
            ch_id = str(ch.get("id") or f"ch_{c_idx:02d}")
            segments = [s for s in (ch.get("segments") or []) if isinstance(s, Mapping) and str(s.get("text") or "").strip()]
            if not segments:
                continue
            seg_wavs: list[Path] = []
            for s_idx, seg in enumerate(segments):
                seg_path = out / f"{ch_id}_s{s_idx:03d}.wav"
                ok = _synth_segment_os(str(seg.get("text") or ""), seg_path, speed=speed)
                if ok:
                    seg_wavs.append(seg_path)
                    voice_counts["os_native"] = voice_counts.get("os_native", 0) + 1
                else:
                    missing_segments += 1

            ch_wav = out / f"{ch_id}.wav"
            if len(seg_wavs) == 1:
                ch_wav.write_bytes(seg_wavs[0].read_bytes())
                dur = measure_wav_duration(ch_wav)
            else:
                dur = stitch_wav_files_stdlib(seg_wavs, ch_wav)
            total_duration += dur
            chapter_results.append(
                {
                    "id": ch_id,
                    "title": str(ch.get("title") or ch_id),
                    "wav_path": str(ch_wav),
                    "duration_seconds": round(dur, 3),
                    "segment_count": len(segments),
                }
            )

        return {
            "ok": missing_segments == 0 and len(chapter_results) > 0,
            "provider_id": self.provider_id,
            "provider_kind": self.kind,
            "backend": probe_info.get("backend"),
            "chapters": chapter_results,
            "missing_segments": missing_segments,
            "silent_chapters": 0,
            "voice_counts": voice_counts,
            "actual_duration_seconds": round(total_duration, 3),
        }
