"""Blood-first podcast episode planner, CueSheetV1 compiler, renderer, and fail-closed verifier."""

# ruff: noqa: BLE001
from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import threading
import time
import wave
from array import array
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.podcast.kokoro_driver import discover_kokoro_runtime
from fractalpus.podcast.post_render_integrity import (
    verify_podcast_render_integrity,
)
from fractalpus.quality.deliverable_qa_gate import (
    compute_source_sha256,
    load_and_validate_deliverable_qa_receipt,
    validate_deliverable_qa_receipt,
    verify_deliverable_qa,
    write_deliverable_qa_receipt,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_NATIVE_TIMEOUT_S = 15.0
_OS_NATIVE_SAPI_LOCK = threading.Lock()
_CHAPTER_RE = re.compile(r"^##\s+(.+)$")
_H1_RE = re.compile(r"^#(?!#)\s+")
_HR_RE = re.compile(r"^(?:-\s*){3,}$|^(?:\*\s*){3,}$|^(?:_\s*){3,}$")
_FENCE_RE = re.compile(r"^(?:```|~~~)")
_BULLET_PREFIX_RE = re.compile(r"^(?:-\s+|•\s+|\*\s+)")
_SPEAKER_BOLD_BRACKET_RE = re.compile(
    r"^\*\*\[([A-Za-z][A-Za-z0-9 _-]{0,31})\]\s*(?::\*\*|\*\*:)\s*(.+)$"
)
_SPEAKER_BOLD_RE = re.compile(
    r"^\*\*([A-Za-z][A-Za-z0-9 _-]{0,31})\s*(?::\*\*|\*\*:)\s*(.+)$"
)
_SPEAKER_BRACKET_RE = re.compile(r"^\[([A-Za-z][A-Za-z0-9 _-]{0,31})\]:\s*(.+)$")
_SPEAKER_BARE_RE = re.compile(
    r"^([A-Za-z][A-Za-z0-9_-]*(?:\s+[A-Za-z0-9][A-Za-z0-9_-]*)?):\s*(.+)$"
)
_CHAPTER_LABEL_RE = re.compile(r"^chapter\s+\d+\b", re.IGNORECASE)
_NON_SPEAKER_LABELS = frozenset(
    {
        "http",
        "https",
        "ftp",
        "ftps",
        "file",
        "mailto",
        "ssh",
        "git",
        "urn",
        "data",
        "note",
        "notes",
        "warning",
        "tip",
        "important",
        "caution",
        "example",
        "summary",
        "chapter",
        "section",
        "source",
        "sources",
        "link",
        "links",
        "ref",
        "refs",
        "url",
        "output",
        "input",
        "error",
        "status",
        "todo",
        "fixme",
        "title",
        "subtitle",
        "topic",
        "duration",
        "date",
        "episode",
        "tl",
        "tldr",
    }
)
_LEAKED_SPEAKER_RE = re.compile(
    r"^\s*(?:[-•*]\s+)?(?:\*\*)?\[?(?:Maya|Leo|Narrator|(?:Co-?)?Host(?:\s*\d+)?|Guest(?:\s*[A-Za-z0-9]+)?|Interviewer(?:\s*\d+)?|Speaker(?:[_\s-]*[A-Za-z0-9]+)?)\]?\s*(?::\*\*|\*\*:|:)",
    re.IGNORECASE,
)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_URL_RE = re.compile(r"https?://\S+")
_SHA_RE = re.compile(
    r"(?=\b[0-9a-f]{7,40}\b)(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}",
    re.IGNORECASE,
)
_VERSION_RE = re.compile(r"\bv(\d+)\.(\d+)(?:\.(\d+))?\b", re.IGNORECASE)
_ISSUE_REF_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_-]*)\s+#(\d+)\b")
_SUBCENT_DOLLAR_RE = re.compile(r"\$(0\.00\d+)\b")
_ARROW_RE = re.compile(r"(?:[-=]{2,}>|->|=>|→|⇒)")
_LONG_SYMBOL_RUN_RE = re.compile(r"[-_=]{3,}")
_DOUBLE_DASH_RE = re.compile(r"\s--\s")
_PIPE_RE = re.compile(r"\|+")
_MD_SYNTAX_RE = re.compile(r"[`*_~#]+")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?])")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

TARGET_RMS = 0.085
PEAK_CEILING_DBTP = -1.5
PEAK_CEILING = 10.0 ** (PEAK_CEILING_DBTP / 20.0)
EBU_R128_TARGET_I_LUFS = -16.0
EBU_R128_TARGET_TP_DBTP = -1.5
EBU_R128_TARGET_LRA_LU = 11.0
EBU_R128_LOUDNORM_FILTER = "loudnorm=I=-16:TP=-1.5:LRA=11"

_PYTHON_MASTER_SCRIPT = r"""
import json
from pathlib import Path
import sys

import numpy as np
import soundfile as sf

TARGET_RMS = 0.085
PEAK_CEILING = 10.0 ** (-1.5 / 20.0)


def main() -> int:
    wav_paths = [Path(p) for p in json.loads(sys.argv[1])]
    out_wav = Path(sys.argv[2])
    arrays = []
    target_sr = None
    for path in wav_paths:
        data, sr = sf.read(str(path), dtype="float32", always_2d=False)
        arr = np.asarray(data, dtype=np.float32)
        if arr.ndim == 2:
            arr = arr.mean(axis=1)
        if arr.size == 0:
            continue
        if target_sr is None:
            target_sr = int(sr)
        elif int(sr) != target_sr and arr.size > 1:
            new_len = max(1, int(round(arr.size * (float(target_sr) / float(sr)))))
            arr = np.interp(
                np.linspace(0, arr.size - 1, new_len, dtype=np.float32),
                np.arange(arr.size, dtype=np.float32),
                arr,
            ).astype(np.float32)
        arrays.append(arr)
    if not arrays or target_sr is None:
        return 2
    audio = np.concatenate(arrays)
    rms = float(np.sqrt(np.mean(np.square(audio)))) if audio.size else 0.0
    if rms > 1e-6:
        audio = audio * (TARGET_RMS / rms)
    knee = 0.70 * PEAK_CEILING
    abs_x = np.abs(audio)
    over = abs_x > knee
    if np.any(over):
        headroom = PEAK_CEILING - knee
        audio = audio.copy()
        audio[over] = np.sign(audio[over]) * (
            knee + headroom * np.tanh((abs_x[over] - knee) / headroom)
        )
    audio = np.clip(audio, -PEAK_CEILING, PEAK_CEILING)
    sf.write(str(out_wav), audio, target_sr, subtype="PCM_16")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _try_native_podcast(
    subcommand: str,
    args: Sequence[str],
    *,
    stdin_text: str | None = None,
    native_bin: str | None = None,
) -> dict[str, Any] | None:
    if native_bin is not None:
        binary = native_bin
    else:
        from fractalpus.humanizer.bridge import discover_native_binary

        binary = discover_native_binary()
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


def _replace_version(match: re.Match[str]) -> str:
    major, minor, patch = match.group(1), match.group(2), match.group(3)
    if major == "5" and minor == "0" and patch == "0":
        return "version 5"
    if patch is None or patch == "0":
        return f"version {major}.{minor}"
    return f"version {major}.{minor}.{patch}"


def _replace_subcent_dollar(match: re.Match[str]) -> str:
    val = float(match.group(1))
    cents = val * 100.0
    if cents < 0.01:
        cents_str = f"{cents:.10f}".rstrip("0").rstrip(".")
    else:
        cents_str = f"{cents:.2f}".rstrip("0").rstrip(".")
    return f"{cents_str} cents"


def has_leaked_speaker_prefix(text: str) -> bool:
    """Return ``True`` if ``text`` begins with a spoken speaker label prefix."""
    return bool(_LEAKED_SPEAKER_RE.search(text or ""))


def strip_speaker_prefixes(text: str) -> str:
    """Repeatedly strip leading speaker label prefixes (plain, bold, bracketed, numbered)."""
    cleaned = text or ""
    while True:
        match = _LEAKED_SPEAKER_RE.match(cleaned)
        if not match:
            break
        cleaned = cleaned[match.end() :].lstrip()
    return cleaned


def normalize_spoken_text(text: str) -> str:
    """Normalize script text into natural spoken English for TTS synthesis."""
    cleaned = strip_speaker_prefixes(text or "")
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = _SHA_RE.sub("", cleaned)
    cleaned = _VERSION_RE.sub(_replace_version, cleaned)
    cleaned = _ISSUE_REF_RE.sub(r"\1 \2", cleaned)
    cleaned = _SUBCENT_DOLLAR_RE.sub(_replace_subcent_dollar, cleaned)
    cleaned = _ARROW_RE.sub(" ", cleaned)
    cleaned = _LONG_SYMBOL_RUN_RE.sub(" ", cleaned)
    cleaned = _DOUBLE_DASH_RE.sub(" ", cleaned)
    cleaned = _PIPE_RE.sub(" ", cleaned)
    cleaned = _MD_SYNTAX_RE.sub("", cleaned)
    cleaned = strip_speaker_prefixes(cleaned)
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _sanitize_spoken_text(text: str) -> str:
    return normalize_spoken_text(text)


def _parse_speaker_line(line: str) -> tuple[str, str] | None:
    """Parse common markdown/plain dialogue speaker prefixes and return ``(speaker, text)``."""
    stripped = _BULLET_PREFIX_RE.sub("", line).strip()
    if not stripped:
        return None

    for pattern in (_SPEAKER_BOLD_BRACKET_RE, _SPEAKER_BOLD_RE, _SPEAKER_BRACKET_RE):
        match = pattern.match(stripped)
        if match:
            speaker = match.group(1).strip()
            spoken = match.group(2).strip()
            if _CHAPTER_LABEL_RE.match(speaker):
                return None
            return (speaker, spoken)

    bare_match = _SPEAKER_BARE_RE.match(stripped)
    if bare_match:
        speaker = bare_match.group(1).strip()
        spoken = bare_match.group(2).strip()
        if (
            len(speaker) <= 24
            and speaker.lower() not in _NON_SPEAKER_LABELS
            and not _CHAPTER_LABEL_RE.match(speaker)
            and not spoken.startswith("//")
        ):
            return (speaker, spoken)

    return None


def _count_leaked_in_container(container: Mapping[str, Any] | None) -> int:
    if not isinstance(container, Mapping):
        return 0
    leaked = 0
    chapters = container.get("chapters")
    if isinstance(chapters, list) and chapters:
        for ch in chapters:
            if not isinstance(ch, Mapping):
                continue
            for seg in ch.get("segments") or []:
                if isinstance(seg, Mapping) and _LEAKED_SPEAKER_RE.search(str(seg.get("text") or "")):
                    leaked += 1
        return leaked
    for seg in container.get("segments") or []:
        if isinstance(seg, Mapping) and _LEAKED_SPEAKER_RE.search(str(seg.get("text") or "")):
            leaked += 1
    return leaked


def _aggregate_voice_counts(
    manifest: Mapping[str, Any],
    cue_sheet: Mapping[str, Any] | None = None,
) -> dict[str, int]:
    raw_vc = manifest.get("voice_counts")
    if isinstance(raw_vc, Mapping) and raw_vc:
        return {str(k): int(v) for k, v in raw_vc.items()}

    counts: dict[str, int] = {}
    chapters = manifest.get("chapters")
    if isinstance(chapters, list) and chapters:
        for ch in chapters:
            if not isinstance(ch, Mapping):
                continue
            ch_vc = ch.get("voice_counts")
            if isinstance(ch_vc, Mapping) and ch_vc:
                for k, v in ch_vc.items():
                    counts[str(k)] = counts.get(str(k), 0) + int(v)
            else:
                for seg in ch.get("segments") or []:
                    if isinstance(seg, Mapping) and seg.get("voice"):
                        v = str(seg["voice"])
                        counts[v] = counts.get(v, 0) + 1
        if counts:
            return counts

    if isinstance(cue_sheet, Mapping):
        cue_vc = cue_sheet.get("voice_counts")
        if isinstance(cue_vc, Mapping) and cue_vc:
            return {str(k): int(v) for k, v in cue_vc.items()}
        cue_chapters = cue_sheet.get("chapters")
        if isinstance(cue_chapters, list) and cue_chapters:
            for ch in cue_chapters:
                if not isinstance(ch, Mapping):
                    continue
                for seg in ch.get("segments") or []:
                    if isinstance(seg, Mapping) and seg.get("voice"):
                        v = str(seg["voice"])
                        counts[v] = counts.get(v, 0) + 1
        else:
            for seg in cue_sheet.get("segments") or []:
                if isinstance(seg, Mapping) and seg.get("voice"):
                    v = str(seg["voice"])
                    counts[v] = counts.get(v, 0) + 1
    return counts


def _normalize_cue_sheet(raw: Mapping[str, Any], *, voice_list: list[str]) -> dict[str, Any]:
    out = dict(raw)
    raw_chapters = out.get("chapters")
    raw_segments = out.get("segments")
    if (not isinstance(raw_chapters, list) or not raw_chapters) and isinstance(raw_segments, list) and raw_segments:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for seg in raw_segments:
            if not isinstance(seg, Mapping):
                continue
            ch_title = str(seg.get("chapter") or "Chapter 1").strip() or "Chapter 1"
            grouped.setdefault(ch_title, []).append(dict(seg))
        chapters = [
            {"id": f"ch_{idx:02d}", "title": title, "segments": segs}
            for idx, (title, segs) in enumerate(grouped.items(), start=1)
        ]
        out["chapters"] = chapters
    else:
        chapters = [dict(ch) for ch in raw_chapters] if isinstance(raw_chapters, list) else []
        out["chapters"] = chapters

    speaker_voice_map: dict[str, str] = {}
    existing_svm = out.get("speaker_voice_map")
    if isinstance(existing_svm, Mapping):
        speaker_voice_map = {str(k): str(v) for k, v in existing_svm.items()}

    voice_counts: dict[str, int] = {}
    leaked = 0
    total_segments = 0
    total_words = 0

    for ch in chapters:
        sanitized_segs: list[dict[str, Any]] = []
        for seg in ch.get("segments") or []:
            if not isinstance(seg, Mapping):
                continue
            seg_dict = dict(seg)
            total_segments += 1
            raw_text = str(seg_dict.get("text") or "")
            text = strip_speaker_prefixes(raw_text)
            seg_dict["text"] = text
            total_words += len(text.split())
            if _LEAKED_SPEAKER_RE.search(text):
                leaked += 1
            speaker = str(seg_dict.get("speaker") or "").strip()
            voice = str(seg_dict.get("voice") or "").strip()
            if speaker and not voice:
                if speaker not in speaker_voice_map:
                    speaker_voice_map[speaker] = voice_list[len(speaker_voice_map) % len(voice_list)]
                voice = speaker_voice_map[speaker]
                seg_dict["voice"] = voice
            elif speaker and voice and speaker not in speaker_voice_map:
                speaker_voice_map[speaker] = voice
            if voice:
                voice_counts[voice] = voice_counts.get(voice, 0) + 1
            sanitized_segs.append(seg_dict)
        ch["segments"] = sanitized_segs

    out["speaker_voice_map"] = speaker_voice_map
    out["voice_counts"] = voice_counts
    out["leaked_speaker_prefixes"] = leaked
    out.setdefault("chapter_count", len(chapters))
    out.setdefault("segment_count", total_segments)
    out.setdefault("total_words", total_words)
    return out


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


_DEFAULT_PANEL_HOSTS: tuple[str, ...] = ("Maya", "Leo", "Sam", "Nora")
_DEFAULT_PANEL_ROLES: tuple[str, ...] = (
    "Lead Architect & Systems Explainer",
    "Skeptical Reviewer & Failure-Mode Challenger",
    "Operations & Production Reliability Pragmatist",
    "Product & Developer-Experience Strategist",
)
_STYLE_TAG_RE = re.compile(r"^\s*(?:\[([A-Za-z][A-Za-z0-9 _-]{1,24})\]|\(([A-Za-z][A-Za-z0-9 _-]{1,24})\))\s+(.+)$")


def _extract_turn_style(text: str) -> tuple[str | None, str]:
    m = _STYLE_TAG_RE.match(text or "")
    if not m:
        return None, text
    style = (m.group(1) or m.group(2) or "").strip().lower()
    rest = (m.group(3) or "").strip()
    return (style or None), rest


def _resolve_plan_hosts(host_count: int, hosts: Sequence[str] | None) -> list[dict[str, str]]:
    n = max(1, int(host_count))
    cleaned = [str(h).strip() for h in (hosts or ()) if str(h).strip()]
    if not cleaned:
        if n == 1:
            cleaned = ["Host"]
        else:
            cleaned = list(_DEFAULT_PANEL_HOSTS[:n])
            while len(cleaned) < n:
                cleaned.append(f"Panelist {len(cleaned) + 1}")
    else:
        n = max(1, len(cleaned))
    out: list[dict[str, str]] = []
    for idx, name in enumerate(cleaned[:n]):
        role = (
            "Solo Technical Narrator"
            if n == 1
            else _DEFAULT_PANEL_ROLES[idx % len(_DEFAULT_PANEL_ROLES)]
        )
        out.append({"name": name, "role": role})
    return out


def plan_episode(
    *,
    min_minutes: int = 45,
    max_minutes: int | None = None,
    wpm: int = 148,
    chapters: int = 9,
    buffer_minutes: int = 5,
    host_count: int = 2,
    hosts: Sequence[str] | None = None,
    tone: str = "analytical",
    technical_level: str = "senior",
    scope: str = "deep_dive",
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Compute chapter word-count, host cast, and duration budgets for a 1..N host episode."""
    eff_hosts = _resolve_plan_hosts(host_count, hosts)
    eff_host_count = len(eff_hosts)
    format_kind = (
        "solo_voice_memo"
        if eff_host_count == 1
        else ("antagonistic_duo" if eff_host_count == 2 else "panel_discussion")
    )
    eff_min = max(1, int(min_minutes))
    eff_max = max(eff_min, int(max_minutes)) if max_minutes is not None else eff_min + max(0, int(buffer_minutes))

    base: dict[str, Any] | None = None
    if prefer_native and max_minutes is None and eff_host_count == 2:
        base = _try_native_podcast(
            "plan",
            [
                "--min-minutes",
                str(eff_min),
                "--wpm",
                str(wpm),
                "--chapters",
                str(chapters),
                "--buffer-minutes",
                str(buffer_minutes),
            ],
        )

    if base is None:
        target_minutes = (
            max(eff_min, min(eff_max, eff_min + max(0, int(buffer_minutes))))
            if max_minutes is not None
            else eff_min + max(0, int(buffer_minutes))
        )
        chapter_count = max(1, int(chapters))
        rate = max(60, int(wpm))
        total_words = target_minutes * rate
        per_chapter_words = max(1, total_words // chapter_count)
        per_chapter_minutes = round(target_minutes / chapter_count, 2)
        base = {
            "backend": "python_fallback",
            "min_minutes": eff_min,
            "min_seconds": float(eff_min) * 60.0,
            "buffer_minutes": int(buffer_minutes),
            "target_minutes": target_minutes,
            "wpm": rate,
            "chapters": chapter_count,
            "target_total_words": total_words,
            "target_words_per_chapter": per_chapter_words,
            "target_minutes_per_chapter": per_chapter_minutes,
        }

    base["max_minutes"] = eff_max
    base["max_seconds"] = float(eff_max) * 60.0
    base["host_count"] = eff_host_count
    base["hosts"] = [h["name"] for h in eff_hosts]
    base["host_roles"] = eff_hosts
    base["format_kind"] = format_kind
    base["tone"] = str(tone or "analytical").strip()
    base["technical_level"] = str(technical_level or "senior").strip()
    base["scope"] = str(scope or "deep_dive").strip()
    return base


def probe_execution_backend(
    *,
    prefer_cuda: bool = True,
    probe_fn: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Probe CUDA/CPU execution backend honestly without fabricating GPU availability."""
    probe: Mapping[str, Any] | None = None
    try:
        raw = probe_fn() if probe_fn is not None else discover_kokoro_runtime(deep_import=False)
        if isinstance(raw, Mapping):
            probe = raw
    except Exception:
        probe = None

    cuda_available = False
    raw_device_name: Any = None
    if isinstance(probe, Mapping):
        backend_str = str(probe.get("backend") or "").lower()
        device_str = str(probe.get("device") or "").lower()
        cuda_available = (
            probe.get("cuda_available") is True
            or "cuda" in backend_str
            or device_str.startswith("cuda")
        )
        raw_device_name = probe.get("cuda_device_name") or probe.get("device_name")

    selected_backend = "cuda" if (prefer_cuda and cuda_available) else "cpu"
    fallback_used = bool(prefer_cuda and not cuda_available)
    fallback_reason = "cuda_unavailable_fallback_cpu" if fallback_used else None
    runtime_backend = (
        str(probe.get("backend") or ("cuda" if cuda_available else "cpu_fallback"))
        if isinstance(probe, Mapping)
        else "cpu_fallback"
    )
    return {
        "schema": "PodcastExecutionBackendReceiptV1",
        "requested_backend": "cuda" if prefer_cuda else "cpu",
        "selected_backend": selected_backend,
        "cuda_available": bool(cuda_available),
        "cuda_device_name": str(raw_device_name) if raw_device_name else None,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
        "runtime_backend": runtime_backend,
        "honest_cuda_claim": bool(selected_backend == "cuda" and cuda_available),
    }


def build_chapter_and_transcript_receipts(
    cue_sheet: Mapping[str, Any],
    manifest: Mapping[str, Any] | None = None,
    *,
    wpm: int = 148,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build deterministic chapter and transcript timestamp receipts from cue sheet + manifest."""
    rate = max(60, int(wpm))
    cue_chapters = cue_sheet.get("chapters") or []
    manifest_chapters = (
        manifest.get("chapters")
        if isinstance(manifest, Mapping) and isinstance(manifest.get("chapters"), list)
        else []
    )

    chapter_entries: list[dict[str, Any]] = []
    transcript_entries: list[dict[str, Any]] = []
    all_speakers: list[str] = []
    seen_speakers: set[str] = set()
    cursor = 0.0
    total_words = 0

    for idx, ch in enumerate(cue_chapters):
        if not isinstance(ch, Mapping):
            continue
        ch_index = len(chapter_entries) + 1
        ch_id = str(ch.get("id") or f"ch_{ch_index:02d}")
        ch_title = str(ch.get("title") or f"Chapter {ch_index}")
        segments = [s for s in (ch.get("segments") or []) if isinstance(s, Mapping)]

        seg_word_counts = [len(str(s.get("text") or "").split()) for s in segments]
        ch_words = sum(seg_word_counts)
        total_words += ch_words

        manifest_ch = (
            manifest_chapters[idx]
            if idx < len(manifest_chapters) and isinstance(manifest_chapters[idx], Mapping)
            else None
        )
        raw_dur = manifest_ch.get("duration_seconds") if isinstance(manifest_ch, Mapping) else None
        actual_dur: float | None = None
        if raw_dur is not None:
            try:
                parsed = float(raw_dur)
                if parsed > 0:
                    actual_dur = parsed
            except (TypeError, ValueError):
                actual_dur = None

        if actual_dur is not None:
            ch_duration = actual_dur
        else:
            ch_duration = (ch_words / rate) * 60.0 if ch_words > 0 else 0.0

        ch_start = round(cursor, 3)
        ch_end = round(cursor + ch_duration, 3)
        ch_speakers: list[str] = []
        ch_seen_speakers: set[str] = set()

        seg_cursor = cursor
        for s_idx, (seg, wc) in enumerate(zip(segments, seg_word_counts, strict=False)):
            speaker = str(seg.get("speaker") or "Narrator")
            if speaker not in ch_seen_speakers:
                ch_seen_speakers.add(speaker)
                ch_speakers.append(speaker)
            if speaker not in seen_speakers:
                seen_speakers.add(speaker)
                all_speakers.append(speaker)

            if actual_dur is not None:
                if ch_words > 0:
                    seg_dur = ch_duration * (wc / ch_words)
                elif segments:
                    seg_dur = ch_duration / len(segments)
                else:
                    seg_dur = 0.0
                if s_idx == len(segments) - 1:
                    seg_end = ch_end
                    seg_dur = max(0.0, seg_end - seg_cursor)
                else:
                    seg_end = round(seg_cursor + seg_dur, 3)
            else:
                seg_dur = (wc / rate) * 60.0 if wc > 0 else 0.0
                seg_end = round(seg_cursor + seg_dur, 3)

            seg_start = round(seg_cursor, 3)
            seg_cursor += seg_dur

            transcript_entries.append(
                {
                    "entry_index": len(transcript_entries) + 1,
                    "chapter_index": ch_index,
                    "chapter_id": ch_id,
                    "chapter_title": ch_title,
                    "segment_id": str(seg.get("id") or f"{ch_id}_seg_{s_idx + 1:04d}"),
                    "speaker": speaker,
                    "voice": str(seg.get("voice") or ""),
                    "text": str(seg.get("text") or ""),
                    "word_count": wc,
                    "start_seconds": seg_start,
                    "end_seconds": seg_end,
                    "duration_seconds": round(seg_dur, 3),
                    "pause_ms_after": int(seg.get("pause_ms_after") or 0),
                }
            )

        chapter_entries.append(
            {
                "chapter_index": ch_index,
                "chapter_id": ch_id,
                "title": ch_title,
                "start_seconds": ch_start,
                "end_seconds": ch_end,
                "duration_seconds": round(ch_duration, 3),
                "segment_count": len(segments),
                "word_count": ch_words,
                "speakers": ch_speakers,
            }
        )
        cursor += ch_duration

    chapter_receipt = {
        "schema": "PodcastChapterReceiptV1",
        "chapter_count": len(chapter_entries),
        "total_duration_seconds": round(cursor, 3),
        "chapters": chapter_entries,
    }
    transcript_receipt = {
        "schema": "PodcastTranscriptReceiptV1",
        "segment_count": len(transcript_entries),
        "total_words": total_words,
        "speakers": all_speakers,
        "entries": transcript_entries,
    }
    return chapter_receipt, transcript_receipt


def _get_anti_slop_prose_gate() -> tuple[
    Callable[..., dict[str, Any]],
    Callable[..., dict[str, Any]],
]:
    """Lazily import anti-slop prose gate helpers to break podcast <-> humanizer cycles."""
    from fractalpus.humanizer.anti_slop_prose_gate import (
        enforce_anti_slop_gate,
        gate_podcast_turn,
    )

    return enforce_anti_slop_gate, gate_podcast_turn


def compile_cues(
    markdown_text: str,
    *,
    min_minutes: int = 45,
    voices: Sequence[str] = ("af_heart", "am_michael"),
    max_chunk_chars: int = 420,
    wpm: int = 148,
    prefer_native: bool = True,
    apply_anti_slop_gate: bool = True,
    auto_repair_slop: bool = True,
    strict_anti_slop: bool = False,
) -> dict[str, Any]:
    """Compile a markdown podcast script into a ``CueSheetV1`` structure."""
    voice_list = [v.strip() for v in voices if v and v.strip()] or ["af_heart", "am_michael"]
    effective_markdown = markdown_text or ""
    anti_slop_gate_receipt: dict[str, Any] | None = None
    gate_podcast_turn: Callable[..., dict[str, Any]] | None = None
    if apply_anti_slop_gate:
        enforce_anti_slop_gate, gate_podcast_turn = _get_anti_slop_prose_gate()
        gate_res = enforce_anti_slop_gate(
            effective_markdown,
            auto_repair=auto_repair_slop,
            strict_zero=strict_anti_slop,
        )
        effective_markdown = str(gate_res.get("text") or "")
        anti_slop_gate_receipt = {k: v for k, v in gate_res.items() if k != "text"}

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
            stdin_text=effective_markdown,
        )
        if native is not None:
            normalized = _normalize_cue_sheet(native, voice_list=voice_list)
            if anti_slop_gate_receipt is not None:
                normalized["anti_slop_gate_receipt"] = anti_slop_gate_receipt
            return normalized

    chapters: list[dict[str, Any]] = []
    speaker_to_voice: dict[str, str] = {}
    voice_counts: dict[str, int] = {}
    turn_receipts: list[dict[str, Any]] = []
    current_chapter: dict[str, Any] | None = None
    total_words = 0
    total_segments = 0
    leaked_speaker_prefixes = 0
    in_code_block = False

    def _ensure_chapter(title: str = "Chapter 1") -> dict[str, Any]:
        nonlocal current_chapter
        if current_chapter is None:
            ch_id = f"ch_{len(chapters) + 1:02d}"
            current_chapter = {"id": ch_id, "title": title, "segments": []}
            chapters.append(current_chapter)
        return current_chapter

    for raw_line in effective_markdown.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _FENCE_RE.match(line):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue
        if _H1_RE.match(line) or _HR_RE.match(line):
            continue
        ch_match = _CHAPTER_RE.match(line)
        if ch_match:
            ch_id = f"ch_{len(chapters) + 1:02d}"
            current_chapter = {"id": ch_id, "title": ch_match.group(1).strip(), "segments": []}
            chapters.append(current_chapter)
            continue

        parsed = _parse_speaker_line(line)
        if parsed is not None:
            speaker, raw_spoken = parsed
            turn_style, spoken = _extract_turn_style(raw_spoken)
        else:
            speaker = "Narrator"
            turn_style, spoken = _extract_turn_style(line)

        if apply_anti_slop_gate and gate_podcast_turn is not None:
            turn_res = gate_podcast_turn(
                speaker,
                spoken,
                auto_repair=auto_repair_slop,
                strict_zero=strict_anti_slop,
            )
            spoken = str(turn_res.get("text") or "")
            turn_receipts.append({k: v for k, v in turn_res.items() if k != "text"})

        if speaker not in speaker_to_voice:
            speaker_to_voice[speaker] = voice_list[len(speaker_to_voice) % len(voice_list)]
        voice = speaker_to_voice[speaker]

        ch = _ensure_chapter()
        for chunk in _chunk_text(spoken, max_chunk_chars=max(80, int(max_chunk_chars))):
            total_segments += 1
            total_words += len(chunk.split())
            voice_counts[voice] = voice_counts.get(voice, 0) + 1
            if _LEAKED_SPEAKER_RE.search(chunk):
                leaked_speaker_prefixes += 1
            seg_entry: dict[str, Any] = {
                "id": f"{ch['id']}_seg_{len(ch['segments']) + 1:04d}",
                "speaker": speaker,
                "voice": voice,
                "text": chunk,
                "pause_ms_after": 280,
            }
            if turn_style:
                seg_entry["style"] = turn_style
            ch["segments"].append(seg_entry)

    est_seconds = round((total_words / max(60, int(wpm))) * 60.0, 2)
    cue_out: dict[str, Any] = {
        "schema": "CueSheetV1",
        "backend": "python_fallback",
        "min_minutes": int(min_minutes),
        "max_chunk_chars": int(max_chunk_chars),
        "voices": voice_list,
        "speaker_voice_map": speaker_to_voice,
        "voice_counts": voice_counts,
        "leaked_speaker_prefixes": leaked_speaker_prefixes,
        "chapter_count": len(chapters),
        "segment_count": total_segments,
        "total_words": total_words,
        "estimated_duration_seconds": est_seconds,
        "chapters": chapters,
    }
    if anti_slop_gate_receipt is not None:
        anti_slop_gate_receipt["turn_receipts"] = turn_receipts
        cue_out["anti_slop_gate_receipt"] = anti_slop_gate_receipt
    return cue_out


def verify_manifest(
    manifest: Mapping[str, Any],
    *,
    min_minutes: int = 45,
    expected_voices: int | None = None,
    cue_sheet: Mapping[str, Any] | None = None,
    audio_path: Path | str | None = None,
    require_audio: bool = False,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Fail-closed verification of a synthesis or episode manifest."""
    raw_expected = (
        expected_voices if expected_voices is not None else manifest.get("expected_voices")
    )
    effective_expected: int | None = None
    policy_reasons: list[str] = []
    if raw_expected is not None:
        if isinstance(raw_expected, bool):
            policy_reasons.append(f"invalid_expected_voices: {raw_expected!r}")
        else:
            try:
                parsed_expected = int(raw_expected)
                if isinstance(raw_expected, float) and not raw_expected.is_integer() or parsed_expected < 1:
                    policy_reasons.append(f"invalid_expected_voices: {raw_expected!r}")
                else:
                    effective_expected = parsed_expected
            except (TypeError, ValueError):
                policy_reasons.append(f"invalid_expected_voices: {raw_expected!r}")

    chapters = manifest.get("chapters")
    chapter_voice_counts: dict[str, int] = {}
    ch_missing_sum = 0
    ch_leaked_sum = 0
    if isinstance(chapters, list):
        for ch in chapters:
            if not isinstance(ch, Mapping):
                continue
            ch_missing_sum += int(ch.get("missing_segments") or 0)
            ch_leaked_sum += int(ch.get("leaked_speaker_prefixes") or 0)
            ch_vc = ch.get("voice_counts")
            if isinstance(ch_vc, Mapping) and ch_vc:
                for k, v in ch_vc.items():
                    chapter_voice_counts[str(k)] = chapter_voice_counts.get(str(k), 0) + int(v)
            else:
                for seg in ch.get("segments") or []:
                    if isinstance(seg, Mapping) and seg.get("voice"):
                        v = str(seg["voice"])
                        chapter_voice_counts[v] = chapter_voice_counts.get(v, 0) + 1

    raw_vc = manifest.get("voice_counts")
    if chapter_voice_counts:
        if isinstance(raw_vc, Mapping) and raw_vc:
            agg_nonzero = {str(k): int(v) for k, v in raw_vc.items() if int(v) > 0}
            ch_nonzero = {k: v for k, v in chapter_voice_counts.items() if v > 0}
            if agg_nonzero != ch_nonzero:
                policy_reasons.append("voice_counts_mismatch")
        voice_counts = chapter_voice_counts
    else:
        voice_counts = _aggregate_voice_counts(manifest, cue_sheet=cue_sheet)

    active_voices = {v: c for v, c in voice_counts.items() if c > 0}
    distinct_active_voices = len(active_voices)
    total_voice_segments = sum(active_voices.values())

    if (
        ("chapters" in manifest or "voice_counts" in manifest)
        and total_voice_segments == 0
        and (
            (isinstance(chapters, list) and len(chapters) == 0)
            or (isinstance(raw_vc, Mapping) and len(raw_vc) == 0)
            or (isinstance(raw_vc, Mapping) and sum(int(v) for v in raw_vc.values()) == 0)
        )
    ):
        policy_reasons.append("zero_segments")

    cue_leaked_count = (
        int(cue_sheet.get("leaked_speaker_prefixes") or 0)
        if isinstance(cue_sheet, Mapping)
        else 0
    )
    leaked_speaker_prefixes = max(
        int(manifest.get("leaked_speaker_prefixes") or 0),
        ch_leaked_sum,
        cue_leaked_count,
        _count_leaked_in_container(cue_sheet),
        _count_leaked_in_container(manifest),
    )

    missing_segments = max(int(manifest.get("missing_segments") or 0), ch_missing_sum)
    raw_missing_indices = manifest.get("missing_segment_indices")
    missing_segment_indices = (
        [int(i) for i in raw_missing_indices if isinstance(i, int) and not isinstance(i, bool)]
        if isinstance(raw_missing_indices, list)
        else []
    )
    raw_missing_details = manifest.get("missing_segment_details")
    missing_segment_details = (
        [dict(d) for d in raw_missing_details if isinstance(d, Mapping)]
        if isinstance(raw_missing_details, list)
        else []
    )
    missing_detail_reason = ""
    if missing_segments > 0 and (missing_segment_indices or missing_segment_details):
        if missing_segment_details:
            parts = []
            for detail in missing_segment_details[:8]:
                ch_id = detail.get("chapter_id") or "?"
                seg_idx = detail.get("segment_index")
                err = detail.get("error") or "failed"
                parts.append(f"{ch_id}[{seg_idx}]: {err}")
            missing_detail_reason = (
                f"missing_segment_details: indices={missing_segment_indices} ({'; '.join(parts)})"
            )
        else:
            missing_detail_reason = f"missing_segment_indices: {missing_segment_indices}"
    if effective_expected is not None and effective_expected >= 2:
        if distinct_active_voices < effective_expected:
            policy_reasons.append(
                f"insufficient_distinct_voices: {distinct_active_voices} < {effective_expected}"
            )
        if total_voice_segments > 0:
            for voice, count in sorted(active_voices.items()):
                share = float(count) / float(total_voice_segments)
                if share < 0.20:
                    policy_reasons.append(
                        f"voice_imbalance: {voice}={count}/{total_voice_segments} "
                        f"({share * 100.0:.1f}% < 20.0%)"
                    )
    if leaked_speaker_prefixes > 0:
        policy_reasons.append(f"leaked_speaker_prefixes: {leaked_speaker_prefixes}")

    if manifest.get("mastering_ok") is False:
        policy_reasons.append("mastering_failed")

    resolved_audio_path: Path | None = None
    if audio_path is not None:
        resolved_audio_path = Path(audio_path)
    elif require_audio:
        for key in ("podcast_mp3", "podcast_wav", "audio_path"):
            val = manifest.get(key)
            if val:
                resolved_audio_path = Path(str(val))
                break

    if audio_path is not None or require_audio:
        if resolved_audio_path is None or not resolved_audio_path.is_file():
            policy_reasons.append("missing_audio_artifact")
        elif resolved_audio_path.stat().st_size <= 0:
            policy_reasons.append("empty_audio_artifact")
    elif "output_audio_size_bytes" in manifest and int(manifest.get("output_audio_size_bytes") or 0) <= 0:
        policy_reasons.append("empty_audio_artifact")

    if prefer_native:
        native_payload = dict(manifest)
        native_payload["missing_segments"] = missing_segments
        native = _try_native_podcast(
            "verify",
            ["--input", "-", "--min-minutes", str(min_minutes)],
            stdin_text=json.dumps(native_payload),
        )
        if native is not None:
            native_reasons = [str(r) for r in (native.get("reasons") or [])]
            for reason in policy_reasons:
                if reason not in native_reasons:
                    native_reasons.append(reason)
            native["reasons"] = native_reasons
            native["ok"] = bool(native.get("ok", True)) and len(native_reasons) == 0
            native["missing_segments"] = missing_segments
            if missing_segment_indices:
                native["missing_segment_indices"] = missing_segment_indices
            if missing_segment_details:
                native["missing_segment_details"] = missing_segment_details
            if missing_detail_reason and missing_detail_reason not in native_reasons:
                native_reasons.append(missing_detail_reason)
                native["reasons"] = native_reasons
            native["voice_counts"] = voice_counts
            native["distinct_active_voices"] = distinct_active_voices
            native["expected_voices"] = effective_expected
            native["leaked_speaker_prefixes"] = leaked_speaker_prefixes
            return native

    min_seconds = float(min_minutes) * 60.0
    actual_seconds = float(manifest.get("actual_duration_seconds") or 0.0)
    silent_chapters = int(manifest.get("silent_chapters") or 0)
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
        if missing_detail_reason:
            reasons.append(missing_detail_reason)
    if silent_chapters > 0:
        reasons.append(f"silent_chapters: {silent_chapters}")
    reasons.extend(policy_reasons)

    return {
        "backend": "python_fallback",
        "ok": len(reasons) == 0,
        "min_minutes": int(min_minutes),
        "min_seconds": min_seconds,
        "actual_duration_seconds": round(actual_seconds, 3),
        "missing_segments": missing_segments,
        "missing_segment_indices": missing_segment_indices,
        "missing_segment_details": missing_segment_details,
        "silent_chapters": silent_chapters,
        "voice_counts": voice_counts,
        "distinct_active_voices": distinct_active_voices,
        "expected_voices": effective_expected,
        "leaked_speaker_prefixes": leaked_speaker_prefixes,
        "reasons": reasons,
    }


def _master_chapters_stdlib(chapter_wavs: Sequence[Path], out_wav: Path) -> bool:
    """Pure-stdlib PCM_16 WAV stitching, RMS normalization, and soft-knee limiting."""
    samples: list[float] = []
    target_sr: int | None = None

    try:
        for path in chapter_wavs:
            with wave.open(str(path), "rb") as wf:
                nchannels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                sr = wf.getframerate()
                nframes = wf.getnframes()
                if sampwidth != 2 or nchannels < 1 or sr <= 0:
                    return False
                raw = wf.readframes(nframes)

            pcm = array("h")
            pcm.frombytes(raw)
            if sys.byteorder != "little":
                pcm.byteswap()
            if not pcm:
                continue

            if nchannels == 1:
                ch_samples = [s / 32768.0 for s in pcm]
            else:
                inv_scale = 1.0 / (32768.0 * float(nchannels))
                ch_samples = [
                    sum(pcm[i : i + nchannels]) * inv_scale
                    for i in range(0, len(pcm) - (len(pcm) % nchannels), nchannels)
                ]
            if not ch_samples:
                continue

            if target_sr is None:
                target_sr = int(sr)
            elif int(sr) != target_sr and len(ch_samples) > 1:
                src_len = len(ch_samples)
                new_len = max(1, round(src_len * (float(target_sr) / float(sr))))
                if new_len == 1:
                    ch_samples = [ch_samples[0]]
                else:
                    scale = float(src_len - 1) / float(new_len - 1)
                    resampled: list[float] = []
                    for idx in range(new_len):
                        pos = idx * scale
                        lo = int(pos)
                        hi = min(lo + 1, src_len - 1)
                        frac = pos - lo
                        resampled.append(ch_samples[lo] * (1.0 - frac) + ch_samples[hi] * frac)
                    ch_samples = resampled

            samples.extend(ch_samples)

        if not samples or target_sr is None:
            return False

        rms = math.sqrt(sum(x * x for x in samples) / float(len(samples)))
        gain = (TARGET_RMS / rms) if rms > 1e-6 else 1.0
        knee = 0.70 * PEAK_CEILING
        headroom = PEAK_CEILING - knee

        out_pcm = array("h")
        for x in samples:
            v = x * gain
            av = abs(v)
            if av > knee:
                v = math.copysign(knee + headroom * math.tanh((av - knee) / headroom), v)
            if v > PEAK_CEILING:
                v = PEAK_CEILING
            elif v < -PEAK_CEILING:
                v = -PEAK_CEILING
            out_pcm.append(max(-32768, min(32767, round(v * 32767.0))))

        if sys.byteorder != "little":
            out_pcm.byteswap()

        with wave.open(str(out_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(target_sr)
            wf.writeframes(out_pcm.tobytes())
        return out_wav.is_file()
    except (OSError, wave.Error, ValueError):
        return False


def _master_chapters_python(
    chapter_wavs: Sequence[Path],
    out_wav: Path,
    *,
    python_exe: str | None = None,
) -> bool:
    """Stitch and loudness-master chapter WAVs in pure Python (PCM_16, -16 LUFS eq, -1.5 dBTP)."""
    existing = [p for p in chapter_wavs if p.is_file()]
    if not existing or len(existing) != len(chapter_wavs):
        return False

    try:
        import numpy as np
        import soundfile as sf

        arrays: list[Any] = []
        target_sr: int | None = None
        for path in existing:
            data, sr = sf.read(str(path), dtype="float32", always_2d=False)
            arr = np.asarray(data, dtype=np.float32)
            if arr.ndim == 2:
                arr = arr.mean(axis=1)
            if arr.size == 0:
                continue
            if target_sr is None:
                target_sr = int(sr)
            elif int(sr) != target_sr and arr.size > 1:
                new_len = max(1, round(arr.size * (float(target_sr) / float(sr))))
                arr = np.interp(
                    np.linspace(0, arr.size - 1, new_len, dtype=np.float32),
                    np.arange(arr.size, dtype=np.float32),
                    arr,
                ).astype(np.float32)
            arrays.append(arr)
        if not arrays or target_sr is None:
            return False
        audio = np.concatenate(arrays)
        rms = float(np.sqrt(np.mean(np.square(audio)))) if audio.size else 0.0
        if rms > 1e-6:
            audio = audio * (TARGET_RMS / rms)
        knee = 0.70 * PEAK_CEILING
        abs_x = np.abs(audio)
        over = abs_x > knee
        if np.any(over):
            headroom = PEAK_CEILING - knee
            audio = audio.copy()
            audio[over] = np.sign(audio[over]) * (
                knee + headroom * np.tanh((abs_x[over] - knee) / headroom)
            )
        audio = np.clip(audio, -PEAK_CEILING, PEAK_CEILING)
        sf.write(str(out_wav), audio, target_sr, subtype="PCM_16")
        return True
    except ImportError:
        pass
    except Exception:
        return False

    py = python_exe
    if not py:
        try:
            runtime = discover_kokoro_runtime(deep_import=False)
            if runtime.get("python"):
                py = str(runtime["python"])
        except Exception:
            py = None
    if py:
        try:
            proc = subprocess.run(
                [
                    py,
                    "-c",
                    _PYTHON_MASTER_SCRIPT,
                    json.dumps([str(p) for p in existing]),
                    str(out_wav),
                ],
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=600.0,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and out_wav.is_file():
                return True
        except (OSError, subprocess.SubprocessError):
            pass

    return _master_chapters_stdlib(existing, out_wav)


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


def _format_lufs_param(val: float) -> str:
    return f"{int(val)}" if float(val).is_integer() else f"{val:g}"


def build_ebu_r128_ffmpeg_cmd(
    ffmpeg_bin: str,
    concat_list: Path | str,
    out_wav: Path | str,
    *,
    target_i_lufs: float = EBU_R128_TARGET_I_LUFS,
    target_tp_dbtp: float = EBU_R128_TARGET_TP_DBTP,
    target_lra_lu: float = EBU_R128_TARGET_LRA_LU,
) -> list[str]:
    """Build explicit ffmpeg concat + EBU R128 loudnorm command."""
    loudnorm_filter = (
        f"loudnorm=I={_format_lufs_param(target_i_lufs)}"
        f":TP={_format_lufs_param(target_tp_dbtp)}"
        f":LRA={_format_lufs_param(target_lra_lu)}"
    )
    return [
        ffmpeg_bin,
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_list),
        "-af",
        loudnorm_filter,
        str(out_wav),
    ]


def master_audio_ebu_r128(
    chapter_wavs: Sequence[Path],
    concat_list: Path,
    podcast_wav: Path,
    podcast_mp3: Path,
    *,
    output_format: str = "mp3",
    python_exe: str | None = None,
    ffmpeg_bin: str | None = None,
    strict_ffmpeg: bool = False,
    target_i_lufs: float = EBU_R128_TARGET_I_LUFS,
    target_tp_dbtp: float = EBU_R128_TARGET_TP_DBTP,
    target_lra_lu: float = EBU_R128_TARGET_LRA_LU,
) -> dict[str, Any]:
    """Master chapter WAVs with EBU R128 loudnorm (ffmpeg) and honest fail-closed receipt."""
    ffmpeg = shutil.which("ffmpeg") if ffmpeg_bin is None else (ffmpeg_bin or None)
    loudnorm_filter = (
        f"loudnorm=I={_format_lufs_param(target_i_lufs)}"
        f":TP={_format_lufs_param(target_tp_dbtp)}"
        f":LRA={_format_lufs_param(target_lra_lu)}"
    )
    if output_format != "mp3" or not ffmpeg:
        podcast_mp3.unlink(missing_ok=True)

    mastering_ok = False
    ebu_r128_applied = False
    mastering_engine = "none"
    mastering_fallback_used = False
    mastering_warnings: list[str] = []

    if ffmpeg and chapter_wavs:
        try:
            cmd = build_ebu_r128_ffmpeg_cmd(
                ffmpeg,
                concat_list,
                podcast_wav,
                target_i_lufs=target_i_lufs,
                target_tp_dbtp=target_tp_dbtp,
                target_lra_lu=target_lra_lu,
            )
            subprocess.run(
                cmd,
                shell=False,
                capture_output=True,
                text=True,
                check=True,
                **windows_silent_subprocess_kwargs(),
            )
            if not podcast_wav.is_file() or podcast_wav.stat().st_size <= 0:
                podcast_wav.unlink(missing_ok=True)
                podcast_mp3.unlink(missing_ok=True)
                mastering_warnings.append("ffmpeg_mastering_empty_output")
            else:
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
                    if not podcast_mp3.is_file() or podcast_mp3.stat().st_size <= 0:
                        podcast_mp3.unlink(missing_ok=True)
                        podcast_wav.unlink(missing_ok=True)
                        mastering_warnings.append("ffmpeg_mp3_empty_output")
                    else:
                        mastering_ok = True
                        ebu_r128_applied = True
                        mastering_engine = "ffmpeg"
                else:
                    mastering_ok = True
                    ebu_r128_applied = True
                    mastering_engine = "ffmpeg"
        except (OSError, subprocess.SubprocessError) as exc:
            mastering_ok = False
            ebu_r128_applied = False
            podcast_mp3.unlink(missing_ok=True)
            podcast_wav.unlink(missing_ok=True)
            mastering_warnings.append(f"ffmpeg_mastering_failed:{exc}")
    elif strict_ffmpeg:
        mastering_warnings.append("ffmpeg_unavailable")

    if not mastering_ok and chapter_wavs and not strict_ffmpeg:
        mastering_ok = _master_chapters_python(chapter_wavs, podcast_wav, python_exe=python_exe)
        if mastering_ok:
            mastering_engine = "python"
            ebu_r128_applied = False
            if ffmpeg:
                mastering_fallback_used = True

    final_audio = podcast_mp3 if (output_format == "mp3" and podcast_mp3.is_file()) else podcast_wav
    audio_exists = final_audio.is_file() and final_audio.stat().st_size > 0
    if not audio_exists:
        mastering_ok = False
        ebu_r128_applied = False
    output_bytes = final_audio.stat().st_size if audio_exists else 0
    measured_duration = _measure_audio_duration(final_audio) if audio_exists else 0.0

    return {
        "ok": mastering_ok and audio_exists,
        "ebu_r128_applied": ebu_r128_applied,
        "loudnorm_filter": loudnorm_filter,
        "target_i_lufs": float(target_i_lufs),
        "target_tp_dbtp": float(target_tp_dbtp),
        "target_lra_lu": float(target_lra_lu),
        "measured_duration_seconds": round(measured_duration, 3),
        "mastering_engine": mastering_engine,
        "mastering_fallback_used": mastering_fallback_used,
        "mastering_warnings": mastering_warnings,
        "final_audio": final_audio,
        "audio_exists": audio_exists,
        "output_bytes": output_bytes,
    }


def generate_show_notes(
    *,
    topic: str,
    cue_sheet: Mapping[str, Any],
    manifest: Mapping[str, Any],
    tts_routing_receipt: Mapping[str, Any] | None = None,
) -> str:
    """Emit markdown show notes with chapter timestamps and honest provenance."""
    lines: list[str] = [f"# {topic or 'Podcast Episode'} — Show Notes", ""]
    provider_id = str(
        (tts_routing_receipt or {}).get("selected_provider")
        or manifest.get("provider_id")
        or "unknown"
    )
    cost_tier = str((tts_routing_receipt or {}).get("cost_tier") or "unknown")
    total_dur = float(manifest.get("actual_duration_seconds") or 0.0)
    mins, secs = divmod(round(total_dur), 60)
    lines.append(f"- **Duration:** {mins:02d}:{secs:02d} ({total_dur:.1f}s)")
    lines.append(f"- **TTS Provider:** `{provider_id}` (`{cost_tier}`)")
    speakers = list((cue_sheet.get("speaker_voice_map") or {}).keys())
    if speakers:
        lines.append(f"- **Hosts / Speakers:** {', '.join(speakers)}")
    lines.extend(["", "## Chapters", ""])

    cursor = 0.0
    chapters = manifest.get("chapters") if isinstance(manifest.get("chapters"), list) else []
    for idx, ch in enumerate(chapters, start=1):
        if not isinstance(ch, Mapping):
            continue
        title = str(ch.get("title") or f"Chapter {idx}")
        dur = float(ch.get("duration_seconds") or 0.0)
        cm, cs = divmod(round(cursor), 60)
        lines.append(f"- `{cm:02d}:{cs:02d}` — **{title}** ({dur:.1f}s)")
        cursor += dur
    lines.append("")
    return "\n".join(lines)


def synthesize_os_native_segment_with_retry(
    text: str,
    out_wav: Path,
    *,
    speed: float = 1.0,
    max_retries: int = 2,
    backoff_seconds: float = 0.1,
    segment_synth: Callable[..., bool] | None = None,
    sleep_fn: Callable[[float], Any] = time.sleep,
    lock: threading.Lock | None = None,
) -> dict[str, Any]:
    """Synthesize a single OS-native TTS segment under a serializing lock with bounded retry."""
    if segment_synth is None:
        from fractalpus.podcast.tts_providers.os_native_tts import _synth_segment_os

        synth_fn: Callable[..., bool] = _synth_segment_os
    else:
        synth_fn = segment_synth

    eff_lock = lock if lock is not None else _OS_NATIVE_SAPI_LOCK
    eff_retries = max(0, int(max_retries))
    total_allowed = 1 + eff_retries
    last_error = ""

    for attempt in range(1, total_allowed + 1):
        try:
            with eff_lock:
                ok = bool(synth_fn(text, out_wav, speed=speed))
            valid_wav = out_wav.is_file() and out_wav.stat().st_size > 44
            if ok and valid_wav:
                return {
                    "ok": True,
                    "attempts": attempt,
                    "recovered": attempt > 1,
                    "error": None,
                }
            if not ok:
                last_error = "synth_returned_false"
            else:
                last_error = "invalid_or_empty_wav"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"

        if attempt < total_allowed and backoff_seconds > 0:
            sleep_fn(float(backoff_seconds) * attempt)

    return {
        "ok": False,
        "attempts": total_allowed,
        "recovered": False,
        "error": last_error or "os_native_segment_failed",
    }


def synthesize_os_native_cues_reliable(
    cues: Mapping[str, Any],
    out_dir: Path | str,
    *,
    speed: float = 1.0,
    max_retries: int = 2,
    backoff_seconds: float = 0.1,
    segment_synth: Callable[..., bool] | None = None,
    sleep_fn: Callable[[float], Any] = time.sleep,
    backend: str | None = None,
    lock: threading.Lock | None = None,
) -> dict[str, Any]:
    """Synthesize CueSheetV1 via OS-native TTS with serialization, bounded retry, and diagnostics."""
    from fractalpus.podcast.tts_providers import (
        measure_wav_duration,
        stitch_wav_files_stdlib,
    )

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    chapters = cues.get("chapters") if isinstance(cues.get("chapters"), list) else []
    chapter_results: list[dict[str, Any]] = []
    voice_counts: dict[str, int] = {}
    missing_segments = 0
    missing_segment_indices: list[int] = []
    missing_segment_details: list[dict[str, Any]] = []
    recovered_segments = 0
    total_attempts = 0
    total_duration = 0.0
    global_seg_index = 0

    for c_idx, ch in enumerate(chapters, start=1):
        if not isinstance(ch, Mapping):
            continue
        ch_id = str(ch.get("id") or f"ch_{c_idx:02d}")
        segments = [
            s
            for s in (ch.get("segments") or [])
            if isinstance(s, Mapping) and str(s.get("text") or "").strip()
        ]
        if not segments:
            continue
        seg_wavs: list[Path] = []
        for s_idx, seg in enumerate(segments):
            seg_path = out / f"{ch_id}_s{s_idx:03d}.wav"
            res = synthesize_os_native_segment_with_retry(
                str(seg.get("text") or ""),
                seg_path,
                speed=speed,
                max_retries=max_retries,
                backoff_seconds=backoff_seconds,
                segment_synth=segment_synth,
                sleep_fn=sleep_fn,
                lock=lock,
            )
            total_attempts += int(res["attempts"])
            if res["ok"]:
                seg_wavs.append(seg_path)
                voice_counts["os_native"] = voice_counts.get("os_native", 0) + 1
                if res["recovered"]:
                    recovered_segments += 1
            else:
                missing_segments += 1
                missing_segment_indices.append(global_seg_index)
                missing_segment_details.append(
                    {
                        "chapter_id": ch_id,
                        "segment_index": s_idx,
                        "attempts": int(res["attempts"]),
                        "error": str(res["error"] or "os_native_segment_failed"),
                    }
                )
            global_seg_index += 1

        ch_wav = out / f"{ch_id}.wav"
        dur = 0.0
        if len(seg_wavs) == 1:
            ch_wav.write_bytes(seg_wavs[0].read_bytes())
            dur = measure_wav_duration(ch_wav)
        elif seg_wavs:
            dur = stitch_wav_files_stdlib(seg_wavs, ch_wav)
        total_duration += dur
        chapter_results.append(
            {
                "id": ch_id,
                "title": str(ch.get("title") or ch_id),
                "wav_path": str(ch_wav) if seg_wavs else "",
                "duration_seconds": round(dur, 3),
                "segment_count": len(segments),
                "missing_segments": sum(
                    1 for d in missing_segment_details if d["chapter_id"] == ch_id
                ),
            }
        )

    return {
        "ok": missing_segments == 0 and len(chapter_results) > 0,
        "provider_id": "os_native",
        "provider_kind": "local",
        "backend": backend or "os_native",
        "chapters": chapter_results,
        "missing_segments": missing_segments,
        "missing_segment_indices": missing_segment_indices,
        "missing_segment_details": missing_segment_details,
        "recovered_segments": recovered_segments,
        "total_attempts": total_attempts,
        "silent_chapters": 0,
        "voice_counts": voice_counts,
        "actual_duration_seconds": round(total_duration, 3),
    }


class _ReliableOSNativeTTSProvider:
    """Adapter wrapping OSNativeTTSProvider with SAPI lock serialization and bounded retry."""

    provider_id: str = "os_native"
    kind: str = "local"
    supports_multispeaker: bool = False

    def __init__(self, base_provider: Any | None = None) -> None:
        if base_provider is None:
            from fractalpus.podcast.tts_providers.os_native_tts import (
                OSNativeTTSProvider,
            )

            self._base = OSNativeTTSProvider()
        else:
            self._base = base_provider

    def probe(self) -> dict[str, Any]:
        return dict(self._base.probe())

    def synthesize_cues(
        self,
        cues: Mapping[str, Any],
        out_dir: Path | str,
        voice_map: Mapping[str, str],
        speed: float = 1.0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del voice_map
        segment_synth = kwargs.get("os_native_segment_synth")
        probe_info = self.probe()
        if segment_synth is None and not probe_info.get("available"):
            return {
                "ok": False,
                "provider_id": self.provider_id,
                "provider_kind": self.kind,
                "error": str(probe_info.get("reason") or "os_native_tts_unavailable"),
                "chapters": [],
                "missing_segments": 1,
                "missing_segment_indices": [],
                "missing_segment_details": [],
                "actual_duration_seconds": 0.0,
            }
        return synthesize_os_native_cues_reliable(
            cues,
            out_dir,
            speed=speed,
            max_retries=int(kwargs.get("os_native_max_retries", 2)),
            backoff_seconds=float(kwargs.get("os_native_backoff_seconds", 0.1)),
            segment_synth=segment_synth,
            sleep_fn=kwargs.get("os_native_sleep_fn", time.sleep),
            backend=str(probe_info.get("backend") or "os_native"),
        )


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
    workers: int = 3,
    tts_provider: str = "auto",
    tts_providers: Mapping[str, Any] | None = None,
    tts_kwargs: Mapping[str, Any] | None = None,
    topic: str | None = None,
    qa_receipt: Mapping[str, Any] | Any = None,
    qa_receipt_path: Path | str | None = None,
    source_text: str | None = None,
    source_path: Path | str | None = None,
    max_receipt_age_seconds: float | None = 3600.0,
    deterministic_qa: bool = True,
    strict_ffmpeg: bool = False,
    prefer_cuda: bool = True,
    accelerator_probe_fn: Callable[[], Mapping[str, Any]] | None = None,
    apply_anti_slop_gate: bool = True,
    auto_repair_slop: bool = True,
    strict_anti_slop: bool = False,
) -> dict[str, Any]:
    """Compile cues, synthesize via modular TTS router, loudness-master, and fail-closed verify."""
    src = Path(script_path)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    voice_list = [v.strip() for v in voices if v and v.strip()] or ["af_heart", "am_michael"]
    execution_backend_receipt = probe_execution_backend(
        prefer_cuda=prefer_cuda,
        probe_fn=accelerator_probe_fn,
    )

    # Read script ONCE into an immutable byte snapshot to prevent TOCTOU
    raw_script_bytes = src.read_bytes()
    script_sha256 = hashlib.sha256(raw_script_bytes).hexdigest()
    markdown_text = raw_script_bytes.decode("utf-8")

    pre_render_qa_receipt_out_path = out / "deliverable_qa_pre_render_receipt.json"
    final_qa_receipt_out_path = out / "deliverable_qa_receipt.json"
    # Invalidate any stale final approval from a previous run in a reused out_dir
    final_qa_receipt_out_path.unlink(missing_ok=True)

    # Resolve source grounding fail-closed before validating any receipt
    # Treat blank inline source_text as absent so available source files are not suppressed.
    effective_source_text = (
        source_text if (source_text is not None and source_text.strip()) else None
    )
    if source_path is not None:
        sp = Path(source_path)
        if not sp.is_file():
            blocked_receipt = {
                "ok": False,
                "error": "deliverable_qa_pre_render_blocked: MISSING_SOURCE_PATH",
                "deliverable_qa_errors": ["MISSING_SOURCE_PATH"],
                "deliverable_qa_receipt": None,
                "deliverable_qa_pre_render_receipt_path": str(pre_render_qa_receipt_out_path),
                "deliverable_qa_receipt_path": None,
                "script_path": str(src),
                "out_dir": str(out),
            }
            (out / "podcast_receipt.json").write_text(
                json.dumps(blocked_receipt, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            return blocked_receipt
        if effective_source_text is None:
            loaded_src = sp.read_text(encoding="utf-8", errors="replace")
            if not loaded_src.strip():
                blocked_receipt = {
                    "ok": False,
                    "error": "deliverable_qa_pre_render_blocked: MISSING_SOURCE_PATH",
                    "deliverable_qa_errors": ["MISSING_SOURCE_PATH"],
                    "deliverable_qa_receipt": None,
                    "deliverable_qa_pre_render_receipt_path": str(pre_render_qa_receipt_out_path),
                    "deliverable_qa_receipt_path": None,
                    "script_path": str(src),
                    "out_dir": str(out),
                }
                (out / "podcast_receipt.json").write_text(
                    json.dumps(blocked_receipt, indent=2, sort_keys=True),
                    encoding="utf-8",
                )
                return blocked_receipt
            effective_source_text = loaded_src
    if effective_source_text is None:
        sibling_briefing = src.parent / "source_briefing.md"
        if sibling_briefing.is_file():
            effective_source_text = sibling_briefing.read_text(encoding="utf-8", errors="replace")

    expected_source_sha256 = compute_source_sha256(effective_source_text)

    if qa_receipt is not None or qa_receipt_path is not None:
        if qa_receipt is not None:
            qa_ok, qa_errors = validate_deliverable_qa_receipt(
                qa_receipt,
                expected_content_sha256=script_sha256,
                expected_source_sha256=expected_source_sha256,
                expected_kind="podcast_episode",
                expected_phase="pre_render",
                max_age_seconds=max_receipt_age_seconds,
            )
            qa_receipt_dict: dict[str, Any] | None = (
                qa_receipt.to_dict()
                if hasattr(qa_receipt, "to_dict")
                else (dict(qa_receipt) if isinstance(qa_receipt, Mapping) else {"raw": repr(qa_receipt)})
            )
        else:
            qa_ok, qa_errors, loaded = load_and_validate_deliverable_qa_receipt(
                qa_receipt_path,
                expected_content_sha256=script_sha256,
                expected_source_sha256=expected_source_sha256,
                expected_kind="podcast_episode",
                expected_phase="pre_render",
                max_age_seconds=max_receipt_age_seconds,
            )
            qa_receipt_dict = loaded
        if not qa_ok:
            blocked_receipt = {
                "ok": False,
                "error": f"deliverable_qa_pre_render_blocked: {', '.join(qa_errors)}",
                "deliverable_qa_errors": list(qa_errors),
                "deliverable_qa_receipt": qa_receipt_dict,
                "deliverable_qa_pre_render_receipt_path": (
                    str(qa_receipt_path)
                    if qa_receipt_path is not None
                    else str(pre_render_qa_receipt_out_path)
                ),
                "deliverable_qa_receipt_path": None,
                "script_path": str(src),
                "out_dir": str(out),
            }
            (out / "podcast_receipt.json").write_text(
                json.dumps(blocked_receipt, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            return blocked_receipt
    else:
        generated_receipt = verify_deliverable_qa(
            kind="podcast_episode",
            artifact_path=src,
            content_text=markdown_text,
            source_text=effective_source_text,
            source_path=source_path,
            attested_sha256=script_sha256,
            reviewer="podcast_pipeline_pre_render",
            author="podcast_pipeline",
            pre_render=True,
            deterministic_only=deterministic_qa,
        )
        write_deliverable_qa_receipt(generated_receipt, pre_render_qa_receipt_out_path)
        qa_ok, qa_errors = validate_deliverable_qa_receipt(
            generated_receipt,
            expected_content_sha256=script_sha256,
            expected_source_sha256=expected_source_sha256,
            expected_kind="podcast_episode",
            expected_phase="pre_render",
            max_age_seconds=max_receipt_age_seconds,
        )
        qa_receipt_dict = generated_receipt.to_dict()
        if not qa_ok:
            blocked_receipt = {
                "ok": False,
                "error": f"deliverable_qa_pre_render_blocked: {', '.join(qa_errors)}",
                "deliverable_qa_errors": list(qa_errors),
                "deliverable_qa_receipt": qa_receipt_dict,
                "deliverable_qa_pre_render_receipt_path": str(pre_render_qa_receipt_out_path),
                "deliverable_qa_receipt_path": None,
                "script_path": str(src),
                "out_dir": str(out),
            }
            (out / "podcast_receipt.json").write_text(
                json.dumps(blocked_receipt, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            return blocked_receipt

    cue_sheet = compile_cues(
        markdown_text,
        min_minutes=min_minutes,
        voices=voice_list,
        wpm=wpm,
        apply_anti_slop_gate=apply_anti_slop_gate,
        auto_repair_slop=auto_repair_slop,
        strict_anti_slop=strict_anti_slop,
    )
    anti_slop_gate_receipt = cue_sheet.get("anti_slop_gate_receipt")
    if strict_anti_slop and isinstance(anti_slop_gate_receipt, Mapping) and not anti_slop_gate_receipt.get("ok", True):
        blocked_receipt = {
            "ok": False,
            "error": "anti_slop_gate_failed",
            "anti_slop_gate_receipt": dict(anti_slop_gate_receipt),
            "execution_backend_receipt": execution_backend_receipt,
            "script_path": str(src),
            "out_dir": str(out),
        }
        (out / "podcast_receipt.json").write_text(
            json.dumps(blocked_receipt, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return blocked_receipt
    cue_path = out / "cue_sheet.json"
    cue_json = json.dumps(cue_sheet, indent=2, sort_keys=True)
    cue_path.write_text(cue_json, encoding="utf-8")
    (out / "cuesheet.json").write_text(cue_json, encoding="utf-8")
    (out / "episode_script.md").write_text(markdown_text, encoding="utf-8")

    from fractalpus.podcast.tts_providers.router import (
        build_default_providers,
        synthesize_with_router,
    )

    merged_tts_kwargs: dict[str, Any] = {
        "cue_path": cue_path,
        "python_exe": python_exe,
        "workers": workers,
    }
    if isinstance(tts_kwargs, Mapping):
        merged_tts_kwargs.update(tts_kwargs)

    effective_providers: Mapping[str, Any] | None = tts_providers
    if effective_providers is None:
        default_map = build_default_providers()
        if "os_native" in default_map:
            default_map["os_native"] = _ReliableOSNativeTTSProvider(default_map["os_native"])
        effective_providers = default_map

    manifest, tts_routing_receipt = synthesize_with_router(
        cue_sheet,
        out,
        voice_map=cue_sheet.get("speaker_voice_map") or {},
        preference=tts_provider,
        speed=speed,
        providers=effective_providers,
        tts_kwargs=merged_tts_kwargs,
    )

    missing_seg_count = int(manifest.get("missing_segments") or 0)
    if missing_seg_count > 0:
        missing_indices = list(manifest.get("missing_segment_indices") or [])
        missing_details = list(manifest.get("missing_segment_details") or [])
        synth_manifest_path = out / "synth_manifest.json"
        synth_manifest_path.write_text(
            json.dumps(manifest, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        verification = verify_manifest(
            manifest,
            min_minutes=min_minutes,
            expected_voices=len(set(voice_list)),
            cue_sheet=cue_sheet,
        )
        verification["ok"] = False
        failed_receipt = {
            "ok": False,
            "error": "missing_segments",
            "missing_segments": missing_seg_count,
            "missing_segment_indices": missing_indices,
            "missing_segment_details": missing_details,
            "script_path": str(src),
            "out_dir": str(out),
            "podcast_wav": None,
            "podcast_mp3": None,
            "tts_routing_receipt": tts_routing_receipt,
            "manifest": manifest,
            "verification": verification,
        }
        (out / "podcast_receipt.json").write_text(
            json.dumps(failed_receipt, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return failed_receipt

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
    chapter_specs = [
        {
            "segment_id": str(ch.get("id") or f"ch_{idx + 1:02d}"),
            "filename": str(ch["wav_path"]) if ch.get("wav_path") else None,
        }
        for idx, ch in enumerate(manifest.get("chapters", []))
        if isinstance(ch, Mapping)
    ]
    post_render_integrity_report = verify_podcast_render_integrity(
        chapter_specs,
        out,
    )
    if post_render_integrity_report.ok:
        mastering = master_audio_ebu_r128(
            chapter_wavs,
            concat_list,
            podcast_wav,
            podcast_mp3,
            output_format=output_format,
            python_exe=python_exe,
            strict_ffmpeg=strict_ffmpeg,
        )
        mastering_ok = bool(mastering["ok"])
        mastering_engine = str(mastering["mastering_engine"])
        mastering_fallback_used = bool(mastering["mastering_fallback_used"])
        mastering_warnings = list(mastering["mastering_warnings"])
        final_audio = Path(mastering["final_audio"])
        audio_exists = bool(mastering["audio_exists"])
        measured_duration = float(mastering["measured_duration_seconds"])
    else:
        mastering = {
            "ok": False,
            "mastering_engine": "skipped_post_render_integrity",
            "mastering_fallback_used": False,
            "mastering_warnings": list(post_render_integrity_report.reason_codes),
            "final_audio": str(podcast_wav),
            "audio_exists": False,
            "measured_duration_seconds": 0.0,
            "ebu_r128_applied": False,
            "loudnorm_filter": "",
            "target_i_lufs": 0.0,
            "target_tp_dbtp": 0.0,
            "target_lra_lu": 0.0,
        }
        mastering_ok = False
        mastering_engine = "skipped_post_render_integrity"
        mastering_fallback_used = False
        mastering_warnings = list(post_render_integrity_report.reason_codes)
        final_audio = podcast_wav
        audio_exists = False
        measured_duration = 0.0
    manifest["actual_duration_seconds"] = round(measured_duration, 3)

    verification = verify_manifest(
        manifest,
        min_minutes=min_minutes,
        expected_voices=len(set(voice_list)),
        cue_sheet=cue_sheet,
        audio_path=final_audio if audio_exists else None,
    )
    if not mastering_ok or not audio_exists:
        reasons = list(verification.get("reasons") or [])
        if "missing_audio_artifact" not in reasons:
            reasons.append("missing_audio_artifact")
        verification["reasons"] = reasons
        verification["ok"] = False

    if not post_render_integrity_report.ok:
        reasons = list(verification.get("reasons") or [])
        for code in post_render_integrity_report.reason_codes:
            if code not in reasons:
                reasons.append(code)
        verification["reasons"] = reasons
        verification["ok"] = False

    synth_manifest_path = out / "synth_manifest.json"
    if isinstance(manifest, Mapping):
        synth_manifest_path.write_text(
            json.dumps(manifest, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    show_notes_path = out / "show_notes.md"
    show_notes_path.write_text(
        generate_show_notes(
            topic=topic or src.stem,
            cue_sheet=cue_sheet,
            manifest=manifest,
            tts_routing_receipt=tts_routing_receipt,
        ),
        encoding="utf-8",
    )

    audio_qa_dict: dict[str, Any] | None = None
    if audio_exists:
        try:
            from fractalpus.multimodal_qa.audio_gate import evaluate_audio_qa

            audio_qa_res = evaluate_audio_qa(
                final_audio,
                min_duration_s=0.1,
                prefer_native=False,
            )
            audio_qa_dict = audio_qa_res.to_dict() if hasattr(audio_qa_res, "to_dict") else None
        except Exception:
            audio_qa_dict = None

    post_render_qa_receipt = verify_deliverable_qa(
        kind="podcast_episode",
        artifact_path=out,
        content_text=markdown_text,
        source_text=effective_source_text,
        attested_sha256=script_sha256,
        reviewer="podcast_pipeline_post_render",
        author="podcast_pipeline",
        audio_path=final_audio if audio_exists else None,
        synth_manifest_path=synth_manifest_path,
        pre_render=False,
        deterministic_only=deterministic_qa,
    )
    post_render_qa_ok, post_render_qa_errors = validate_deliverable_qa_receipt(
        post_render_qa_receipt,
        expected_content_sha256=script_sha256,
        expected_source_sha256=expected_source_sha256,
        expected_kind="podcast_episode",
        expected_phase="final",
        max_age_seconds=max_receipt_age_seconds,
    )
    final_qa_written = False
    final_qa_receipt_dict: dict[str, Any] | None = None
    if verification["ok"] and post_render_qa_ok:
        write_deliverable_qa_receipt(post_render_qa_receipt, final_qa_receipt_out_path)
        final_qa_written = True
        final_qa_receipt_dict = post_render_qa_receipt.to_dict()
    else:
        final_qa_receipt_out_path.unlink(missing_ok=True)
        if not post_render_qa_ok:
            reasons = list(verification.get("reasons") or [])
            for err in post_render_qa_errors:
                if err not in reasons:
                    reasons.append(err)
            verification["reasons"] = reasons
            verification["ok"] = False
            final_qa_receipt_dict = post_render_qa_receipt.to_dict()

    chapter_receipt, transcript_receipt = build_chapter_and_transcript_receipts(
        cue_sheet,
        manifest,
        wpm=wpm,
    )
    chapter_receipt_path = out / "chapter_receipt.json"
    chapter_receipt_path.write_text(
        json.dumps(chapter_receipt, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    transcript_receipt_path = out / "transcript_receipt.json"
    transcript_receipt_path.write_text(
        json.dumps(transcript_receipt, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    receipt = {
        "ok": verification["ok"],
        "script_path": str(src),
        "out_dir": str(out),
        "episode_script_path": str(out / "episode_script.md"),
        "show_notes_path": str(show_notes_path),
        "cue_sheet_path": str(cue_path),
        "cuesheet_path": str(out / "cuesheet.json"),
        "anti_slop_gate_receipt": anti_slop_gate_receipt,
        "execution_backend_receipt": execution_backend_receipt,
        "chapter_receipt": chapter_receipt,
        "chapter_receipt_path": str(chapter_receipt_path),
        "transcript_receipt": transcript_receipt,
        "transcript_receipt_path": str(transcript_receipt_path),
        "tts_routing_receipt": tts_routing_receipt,
        "audio_qa": audio_qa_dict,
        "deliverable_qa_pre_render_receipt_path": (
            str(qa_receipt_path)
            if qa_receipt_path is not None
            else str(pre_render_qa_receipt_out_path)
        ),
        "deliverable_qa_pre_render_receipt": qa_receipt_dict,
        "deliverable_qa_receipt_path": (
            str(final_qa_receipt_out_path) if final_qa_written else None
        ),
        "deliverable_qa_receipt": final_qa_receipt_dict,
        "podcast_wav": str(podcast_wav) if podcast_wav.is_file() else None,
        "podcast_mp3": str(podcast_mp3) if podcast_mp3.is_file() else None,
        "mastering_engine": mastering_engine,
        "mastering_fallback_used": mastering_fallback_used,
        "mastering_warnings": mastering_warnings,
        "ebu_r128_applied": bool(mastering["ebu_r128_applied"]),
        "loudnorm_filter": str(mastering["loudnorm_filter"]),
        "target_i_lufs": float(mastering["target_i_lufs"]),
        "target_tp_dbtp": float(mastering["target_tp_dbtp"]),
        "target_lra_lu": float(mastering["target_lra_lu"]),
        "measured_duration_seconds": round(measured_duration, 3),
        "post_render_integrity": post_render_integrity_report.to_dict(),
        "manifest": manifest,
        "verification": verification,
    }
    receipt_path = out / "podcast_receipt.json"
    receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    return receipt
