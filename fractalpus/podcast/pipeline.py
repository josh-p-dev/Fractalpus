"""Blood-first podcast episode planner, CueSheetV1 compiler, renderer, and fail-closed verifier."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
import wave

from fractalpus.humanizer.bridge import discover_native_binary
from fractalpus.podcast.kokoro_driver import run_kokoro_batch
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_NATIVE_TIMEOUT_S = 15.0
_CHAPTER_RE = re.compile(r"^##\s+(.+)$")
_SPEAKER_RE = re.compile(r"^\*\*([A-Za-z0-9 _-]+):\*\*\s*(.+)$")
_URL_RE = re.compile(r"https?://\S+")
_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
_MD_SYNTAX_RE = re.compile(r"[`*_~#]+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _try_native_podcast(
    subcommand: str,
    args: Sequence[str],
    *,
    stdin_text: str | None = None,
    native_bin: str | None = None,
) -> dict[str, Any] | None:
    binary = native_bin if native_bin is not None else discover_native_binary()
    if not binary:
        return None
    argv = [binary, "podcast", subcommand, *args, "--json"]
    try:
        proc = subprocess.run(
            argv,
            input=stdin_text,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_NATIVE_TIMEOUT_S,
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
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, Mapping):
        out = dict(parsed)
        out.setdefault("backend", "blood_native")
        return out
    return None


def _sanitize_spoken_text(text: str) -> str:
    cleaned = _URL_RE.sub("", text or "")
    cleaned = _SHA_RE.sub("", cleaned)
    cleaned = _MD_SYNTAX_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _chunk_text(text: str, max_chunk_chars: int = 420) -> list[str]:
    clean = _sanitize_spoken_text(text)
    if not clean:
        return []
    if len(clean) <= max_chunk_chars:
        return [clean]

    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(clean) if s.strip()]
    chunks: list[str] = []
    current = ""
    for sent in sentences:
        if len(sent) > max_chunk_chars:
            if current:
                chunks.append(current)
                current = ""
            words = sent.split()
            buf = ""
            for w in words:
                candidate = f"{buf} {w}".strip()
                if len(candidate) <= max_chunk_chars:
                    buf = candidate
                else:
                    if buf:
                        chunks.append(buf)
                    buf = w[:max_chunk_chars]
            if buf:
                chunks.append(buf)
            continue

        candidate = f"{current} {sent}".strip()
        if len(candidate) <= max_chunk_chars:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = sent
    if current:
        chunks.append(current)
    return chunks


def plan_episode(
    *,
    min_minutes: int = 45,
    wpm: int = 148,
    chapters: int = 9,
    buffer_minutes: int = 5,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Compute chapter word-count and duration budgets for a podcast episode."""
    if prefer_native:
        native = _try_native_podcast(
            "plan",
            [
                "--min-minutes",
                str(min_minutes),
                "--wpm",
                str(wpm),
                "--chapters",
                str(chapters),
                "--buffer-minutes",
                str(buffer_minutes),
            ],
        )
        if native is not None:
            return native

    target_minutes = max(1, int(min_minutes)) + max(0, int(buffer_minutes))
    chapter_count = max(1, int(chapters))
    rate = max(60, int(wpm))
    total_words = target_minutes * rate
    per_chapter_words = total_words // chapter_count
    per_chapter_minutes = round(target_minutes / chapter_count, 2)

    return {
        "backend": "python_fallback",
        "min_minutes": int(min_minutes),
        "min_seconds": float(min_minutes) * 60.0,
        "buffer_minutes": int(buffer_minutes),
        "target_minutes": target_minutes,
        "wpm": rate,
        "chapters": chapter_count,
        "target_total_words": total_words,
        "target_words_per_chapter": per_chapter_words,
        "target_minutes_per_chapter": per_chapter_minutes,
    }


def compile_cues(
    markdown_text: str,
    *,
    min_minutes: int = 45,
    voices: Sequence[str] = ("af_heart", "am_michael"),
    max_chunk_chars: int = 420,
    wpm: int = 148,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Compile a markdown podcast script into a ``CueSheetV1`` structure."""
    voice_list = [v.strip() for v in voices if v and v.strip()] or ["af_heart", "am_michael"]
    if prefer_native:
        native = _try_native_podcast(
            "compile-cues",
            [
                "--input",
                "-",
                "--min-minutes",
                str(min_minutes),
                "--voices",
                ",".join(voice_list),
                "--max-chunk-chars",
                str(max_chunk_chars),
            ],
            stdin_text=markdown_text,
        )
        if native is not None:
            return native

    chapters: list[dict[str, Any]] = []
    speaker_to_voice: dict[str, str] = {}
    current_chapter: dict[str, Any] | None = None
    total_words = 0
    total_segments = 0

    def _ensure_chapter(title: str = "Chapter 1") -> dict[str, Any]:
        nonlocal current_chapter
        if current_chapter is None:
            ch_id = f"ch_{len(chapters) + 1:02d}"
            current_chapter = {"id": ch_id, "title": title, "segments": []}
            chapters.append(current_chapter)
        return current_chapter

    for raw_line in (markdown_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        ch_match = _CHAPTER_RE.match(line)
        if ch_match:
            ch_id = f"ch_{len(chapters) + 1:02d}"
            current_chapter = {"id": ch_id, "title": ch_match.group(1).strip(), "segments": []}
            chapters.append(current_chapter)
            continue

        sp_match = _SPEAKER_RE.match(line)
        if sp_match:
            speaker = sp_match.group(1).strip()
            spoken = sp_match.group(2).strip()
        else:
            speaker = "Narrator"
            spoken = line

        if speaker not in speaker_to_voice:
            speaker_to_voice[speaker] = voice_list[len(speaker_to_voice) % len(voice_list)]
        voice = speaker_to_voice[speaker]

        ch = _ensure_chapter()
        for chunk in _chunk_text(spoken, max_chunk_chars=max(80, int(max_chunk_chars))):
            total_segments += 1
            total_words += len(chunk.split())
            ch["segments"].append(
                {
                    "id": f"{ch['id']}_seg_{len(ch['segments']) + 1:04d}",
                    "speaker": speaker,
                    "voice": voice,
                    "text": chunk,
                    "pause_ms_after": 280,
                }
            )

    est_seconds = round((total_words / max(60, int(wpm))) * 60.0, 2)
    return {
        "schema": "CueSheetV1",
        "backend": "python_fallback",
        "min_minutes": int(min_minutes),
        "max_chunk_chars": int(max_chunk_chars),
        "voices": voice_list,
        "speaker_voice_map": speaker_to_voice,
        "chapter_count": len(chapters),
        "segment_count": total_segments,
        "total_words": total_words,
        "estimated_duration_seconds": est_seconds,
        "chapters": chapters,
    }


def verify_manifest(
    manifest: Mapping[str, Any],
    *,
    min_minutes: int = 45,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Fail-closed verification of a synthesis or episode manifest."""
    if prefer_native:
        native = _try_native_podcast(
            "verify",
            ["--input", "-", "--min-minutes", str(min_minutes)],
            stdin_text=json.dumps(dict(manifest)),
        )
        if native is not None:
            return native

    min_seconds = float(min_minutes) * 60.0
    actual_seconds = float(manifest.get("actual_duration_seconds") or 0.0)
    missing_segments = int(manifest.get("missing_segments") or 0)
    silent_chapters = int(manifest.get("silent_chapters") or 0)
    chapters = manifest.get("chapters") or []
    if isinstance(chapters, list):
        silent_chapters = max(
            silent_chapters,
            sum(1 for ch in chapters if isinstance(ch, Mapping) and ch.get("is_silent") is True),
        )

    reasons: list[str] = []
    if actual_seconds < min_seconds:
        reasons.append(
            f"duration_below_minimum: {actual_seconds:.2f}s < {min_seconds:.2f}s"
        )
    if missing_segments > 0:
        reasons.append(f"missing_segments: {missing_segments}")
    if silent_chapters > 0:
        reasons.append(f"silent_chapters: {silent_chapters}")

    return {
        "backend": "python_fallback",
        "ok": len(reasons) == 0,
        "min_minutes": int(min_minutes),
        "min_seconds": min_seconds,
        "actual_duration_seconds": round(actual_seconds, 3),
        "missing_segments": missing_segments,
        "silent_chapters": silent_chapters,
        "reasons": reasons,
    }


def _measure_audio_duration(audio_path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            proc = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(audio_path),
                ],
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20.0,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and (proc.stdout or "").strip():
                return float(proc.stdout.strip())
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    if audio_path.suffix.lower() == ".wav":
        with wave.open(str(audio_path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            return float(frames) / float(rate) if rate else 0.0
    return 0.0


def render_episode(
    script_path: Path | str,
    out_dir: Path | str,
    *,
    min_minutes: int = 45,
    voices: Sequence[str] = ("af_heart", "am_michael"),
    wpm: int = 148,
    speed: float = 1.0,
    output_format: str = "mp3",
    python_exe: str | None = None,
) -> dict[str, Any]:
    """Compile cues, synthesize via Kokoro GPU driver, loudness-master, and fail-closed verify."""
    src = Path(script_path)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    markdown_text = src.read_text(encoding="utf-8")
    cue_sheet = compile_cues(
        markdown_text,
        min_minutes=min_minutes,
        voices=voices,
        wpm=wpm,
    )
    cue_path = out / "cue_sheet.json"
    cue_path.write_text(json.dumps(cue_sheet, indent=2, sort_keys=True), encoding="utf-8")

    manifest = run_kokoro_batch(cue_path, out, python_exe=python_exe, speed=speed)

    chapter_wavs = [
        Path(ch["wav_path"])
        for ch in manifest.get("chapters", [])
        if isinstance(ch, Mapping) and ch.get("wav_path")
    ]
    concat_list = out / "concat_list.txt"
    concat_lines = [f"file '{p.resolve().as_posix()}'" for p in chapter_wavs]
    concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

    podcast_wav = out / "podcast.wav"
    podcast_mp3 = out / "podcast.mp3"
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg and chapter_wavs:
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list),
                "-af",
                "loudnorm=I=-16:TP=-1.5:LRA=11",
                str(podcast_wav),
            ],
            shell=False,
            capture_output=True,
            text=True,
            check=True,
            **windows_silent_subprocess_kwargs(),
        )
        if output_format == "mp3":
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-i",
                    str(podcast_wav),
                    "-codec:a",
                    "libmp3lame",
                    "-b:a",
                    "192k",
                    str(podcast_mp3),
                ],
                shell=False,
                capture_output=True,
                text=True,
                check=True,
                **windows_silent_subprocess_kwargs(),
            )

    final_audio = podcast_mp3 if (output_format == "mp3" and podcast_mp3.is_file()) else podcast_wav
    measured_duration = (
        _measure_audio_duration(final_audio)
        if final_audio.is_file()
        else float(manifest.get("actual_duration_seconds") or 0.0)
    )
    manifest["actual_duration_seconds"] = round(measured_duration, 3)

    verification = verify_manifest(manifest, min_minutes=min_minutes)
    receipt = {
        "ok": verification["ok"],
        "script_path": str(src),
        "out_dir": str(out),
        "cue_sheet_path": str(cue_path),
        "podcast_wav": str(podcast_wav) if podcast_wav.is_file() else None,
        "podcast_mp3": str(podcast_mp3) if podcast_mp3.is_file() else None,
        "manifest": manifest,
        "verification": verification,
    }
    receipt_path = out / "podcast_receipt.json"
    receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    return receipt
