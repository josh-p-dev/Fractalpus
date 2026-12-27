"""Reproducible CLI & module for the FOOM Humanizer + Podcast Showcase.

Chains:
1. Sovereign Investigative Humanizer 5-stage portal (`investigative-humanizer-portal`)
2. Ops-pack two-host dialogue briefing (`humanize-briefing`, `as_dialogue=True`)
3. Blood-first podcast episode planner & CueSheetV1 compiler
4. Dynamic Kokoro-82M GPU runtime probe (and optional out-of-repo audio synthesis)
5. Leak-scrubbed markdown investigation report + SHA-256 verification receipt
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any
import uuid
import wave

try:
    from fractalpus.humanizer.investigative_engine import (
        detect_secret_or_path_leaks,
        scrub_egress_text,
    )
    from fractalpus.podcast import (
        compile_cues,
        discover_kokoro_runtime,
        plan_episode,
        run_kokoro_batch,
        verify_manifest,
    )
    from fractalpus.smartscripts.humanizer_portal_pack import (
        run_investigative_humanizer_portal,
    )
    from fractalpus.smartscripts.ops_pack import run_ops_pack_skill
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:
    _REPO_ROOT = Path(__file__).resolve().parents[1]
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from fractalpus.humanizer.investigative_engine import (
        detect_secret_or_path_leaks,
        scrub_egress_text,
    )
    from fractalpus.podcast import (
        compile_cues,
        discover_kokoro_runtime,
        plan_episode,
        run_kokoro_batch,
        verify_manifest,
    )
    from fractalpus.smartscripts.humanizer_portal_pack import (
        run_investigative_humanizer_portal,
    )
    from fractalpus.smartscripts.ops_pack import run_ops_pack_skill
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "compute_sha256",
    "default_foom_source_text",
    "format_synthesis_receipt_markdown",
    "hash_audio_artifacts",
    "is_path_inside_git_repo",
    "main",
    "run_showcase",
    "scrub_public_text",
]

_WINDOWS_DRIVE_BACKSLASH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:\\[^\s\"'`<>|()\[\]{},;:]*"
)
_WINDOWS_DRIVE_SLASH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:/(?!/)[^\s\"'`<>|()\[\]{},;:]*"
)
_UNIX_USER_PATH_RE = re.compile(
    r"/(?:Users|home)/[^\s\"'`<>|()\[\]{},;:]+"
)
_CHAPTER_HEADING_RE = re.compile(r"^##\s+.+$", re.MULTILINE)
_AUDIO_SUFFIXES = frozenset({".wav", ".mp3"})
_HASH_CHUNK_BYTES = 65536


def default_foom_source_text() -> str:
    """Return grounded, zero-path FOOM evolution source text for showcase runs."""
    return (
        "FOOM Evolution Field Report\n\n"
        "Release v3.9.2 (MERGED, TESTED): Stabilized parallel worktree isolation "
        "and deterministic Blood S0 verification gates across 42/42 regression checks, "
        "with 0 secret leaks and 100% reproducible receipts.\n\n"
        "Release v4.0.0 (MERGED, TESTED): Replaced manual coordinator polling with "
        "reactive swarm wakeups and SmartScript v2 pipelines, cutting idle turn overhead "
        "by 60% while keeping 100% disjoint file ownership.\n\n"
        "Release v4.1.0 (MERGED, VERIFIED_LIVE): Added the Sovereign Investigative "
        "Humanizer portal and dynamic Kokoro-82M podcast cue compiler with 420-character "
        "sentence-boundary chunking and fail-closed manifest checks.\n\n"
        "Release v5.0.0 (IMPLEMENTED, TESTED): Unified native Blood hotpaths, "
        "compost/autophagy hygiene, and standalone yin-yang portal execution outside the "
        "harness with 0 hardcoded machine-local paths.\n\n"
        "Caught Ourselves Lying & Fixed It (MERGED, VERIFIED_LIVE): Earlier fast-probe "
        "output implied CUDA availability without importing torch. We fixed discovery to "
        "report cuda_available as null and cuda_verified as false during find_spec probes, "
        "requiring a real deep_import check before claiming GPU synthesis readiness. "
        "Every honesty label now requires an attached command receipt."
    )


def scrub_public_text(text: str) -> str:
    """Scrub secrets, API tokens, usernames, and machine-local paths from public text."""
    cleaned = scrub_egress_text(text or "")
    cleaned = _WINDOWS_DRIVE_BACKSLASH_RE.sub("<REDACTED_LOCAL_PATH>", cleaned)
    cleaned = _WINDOWS_DRIVE_SLASH_RE.sub("<REDACTED_LOCAL_PATH>", cleaned)
    cleaned = _UNIX_USER_PATH_RE.sub("<REDACTED_USER_PATH>", cleaned)
    return cleaned


def _nearest_existing_dir(path: Path) -> Path:
    resolved = path.resolve(strict=False)
    current = resolved
    while not current.exists():
        parent = current.parent
        if parent == current:
            break
        current = parent
    return current if current.is_dir() else current.parent


def is_path_inside_git_repo(path: Path | str) -> bool:
    """Fail-closed check returning True if ``path`` lies inside any git repo or worktree."""
    candidate = Path(path).resolve(strict=False)

    # 1. Walk parent chain checking for `.git` directory or worktree pointer file.
    for ancestor in (candidate, *candidate.parents):
        git_marker = ancestor / ".git"
        if git_marker.exists():
            return True

    # 2. Ask git directly against the nearest existing directory.
    existing_dir = _nearest_existing_dir(candidate)
    if existing_dir.is_dir():
        try:
            proc = subprocess.run(
                ["git", "-C", str(existing_dir), "rev-parse", "--is-inside-work-tree"],
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10.0,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and (proc.stdout or "").strip().lower() == "true":
                return True
        except (OSError, subprocess.SubprocessError):
            pass

    return False


def compute_sha256(path: Path | str) -> str:
    """Return lowercase streaming SHA-256 hex digest for ``path``."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def hash_audio_artifacts(audio_dir: Path | str) -> dict[str, str]:
    """Return sorted ``{relative_posix_path: sha256_hex}`` for audio & manifest artifacts."""
    root = Path(audio_dir)
    if not root.is_dir():
        return {}

    hashes: dict[str, str] = {}
    for entry in root.rglob("*"):
        if not entry.is_file():
            continue
        name_low = entry.name.lower()
        is_audio = entry.suffix.lower() in _AUDIO_SUFFIXES
        is_manifest = "manifest" in name_low and name_low.endswith(".json")
        if is_audio or is_manifest:
            rel_posix = entry.relative_to(root).as_posix()
            hashes[rel_posix] = compute_sha256(entry)

    return dict(sorted(hashes.items()))


def _sanitize_probe_for_public(tts_probe: Mapping[str, Any]) -> dict[str, Any]:
    """Return a path-safe copy of a ``discover_kokoro_runtime`` result."""
    safe: dict[str, Any] = {}
    for key, value in tts_probe.items():
        if key in {"python", "ffmpeg", "ffprobe"}:
            if value is None or value == "":
                safe[key] = None
            else:
                safe[key] = Path(str(value)).name
        elif isinstance(value, str):
            safe[key] = scrub_public_text(value)
        else:
            safe[key] = value
    return safe


def _format_binary_status(value: Any) -> str:
    if value is None or value == "":
        return "missing (null)"
    return f"present (`{Path(str(value)).name}`)"


def format_synthesis_receipt_markdown(
    tts_probe: Mapping[str, Any],
    *,
    audio_rendered: bool,
    audio_hashes: Mapping[str, str],
    manifest: Mapping[str, Any] | None = None,
    verification: Mapping[str, Any] | None = None,
) -> str:
    """Render a leak-scrubbed Kokoro-82M GPU synthesis & verification receipt section."""
    safe_probe = _sanitize_probe_for_public(tts_probe)
    gpu_name = safe_probe.get("gpu_name") or "none"
    available = safe_probe.get("available")
    probe_mode = safe_probe.get("probe_mode") or "unknown"
    cuda_available = safe_probe.get("cuda_available")
    cuda_verified = safe_probe.get("cuda_verified")
    ffmpeg_status = _format_binary_status(safe_probe.get("ffmpeg"))
    ffprobe_status = _format_binary_status(safe_probe.get("ffprobe"))

    cuda_str = "null (unverified)" if cuda_available is None else str(cuda_available)

    lines: list[str] = [
        "## Kokoro-82M GPU Synthesis & Verification Receipt",
        "",
        f"- **Runtime Available:** `{available}` (probe mode: `{probe_mode}`)",
        f"- **GPU Model:** `{gpu_name}`",
        f"- **CUDA Available:** `{cuda_str}` (`cuda_verified={cuda_verified}`)",
        f"- **ffmpeg:** {ffmpeg_status}",
        f"- **ffprobe:** {ffprobe_status}",
        f"- **Audio Rendered:** `{audio_rendered}`",
    ]

    if verification is not None:
        ver_ok = bool(verification.get("ok"))
        reasons = list(verification.get("reasons") or [])
        lines.append(f"- **Manifest Verification OK:** `{ver_ok}`")
        if reasons:
            lines.append(f"- **Verification Reasons:** {', '.join(f'`{r}`' for r in reasons)}")
        else:
            lines.append("- **Verification Reasons:** none")

    if manifest is not None:
        chapters = manifest.get("chapters") or []
        lines.extend(
            [
                "",
                "### Chapter Duration & RMS Verification",
                "",
                "| Chapter | Title | Duration (s) | RMS | Silent | Missing |",
                "| --- | --- | ---: | ---: | --- | ---: |",
            ]
        )
        for ch in chapters:
            if not isinstance(ch, Mapping):
                continue
            ch_id = str(ch.get("id") or "")
            title = str(ch.get("title") or ch_id).replace("|", "/")
            dur = float(ch.get("duration_seconds") or 0.0)
            rms = float(ch.get("rms") or 0.0)
            silent = bool(ch.get("is_silent", False))
            missing = int(ch.get("missing_segments") or 0)
            lines.append(f"| `{ch_id}` | {title} | {dur:.3f} | {rms:.6f} | `{silent}` | {missing} |")

    lines.append("")
    if audio_rendered and audio_hashes:
        lines.extend(
            [
                "### Audio & Manifest SHA-256 Hashes",
                "",
                "| Relative Artifact Path | SHA-256 |",
                "| --- | --- |",
            ]
        )
        for rel_path, digest in sorted(audio_hashes.items()):
            lines.append(f"| `{rel_path}` | `{digest}` |")
    elif not audio_rendered:
        lines.append(
            "Audio rendering was not executed for this run (`render_audio=False`). "
            "No binary audio artifacts were generated."
        )
    else:
        lines.append("Audio rendering ran, but no `.wav`, `.mp3`, or `*manifest*.json` artifacts were found.")

    return scrub_public_text("\n".join(lines).strip() + "\n")


def _normalize_str_list(raw: Sequence[str] | str, default: Sequence[str]) -> list[str]:
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        items = [str(part).strip() for part in raw if str(part).strip()]
    return items if items else list(default)


def _assert_no_leaks(text: str, *, label: str) -> None:
    leaks = detect_secret_or_path_leaks(text)
    if leaks:
        raise RuntimeError(f"Leak check failed for {label}: {', '.join(leaks)}")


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


def _hash_invocation_artifacts(
    run_dir: Path,
    manifest: Mapping[str, Any],
) -> dict[str, str]:
    """Hash ONLY the exact files produced by this render invocation inside ``run_dir``."""
    candidates: list[Path] = []
    for ch in manifest.get("chapters") or []:
        if isinstance(ch, Mapping) and ch.get("wav_path"):
            candidates.append(Path(str(ch["wav_path"])))
    for name in (
        "cue_sheet.json",
        "synth_manifest.json",
        "podcast_receipt.json",
        "podcast.wav",
        "podcast.mp3",
    ):
        candidates.append(run_dir / name)

    resolved_run = run_dir.resolve(strict=False)
    hashes: dict[str, str] = {}
    for path in candidates:
        if not path.is_file():
            continue
        resolved = path.resolve(strict=False)
        try:
            rel_posix = resolved.relative_to(resolved_run).as_posix()
        except ValueError:
            rel_posix = resolved.name
        hashes[rel_posix] = compute_sha256(resolved)

    return dict(sorted(hashes.items()))


def run_showcase(
    *,
    out_dir: Path | str,
    repo_root: Path | str = ".",
    audio_out_dir: Path | str | None = None,
    render_audio: bool = False,
    deterministic: bool = False,
    min_minutes: int = 1,
    metaphor: str = "kitchen",
    hosts: Sequence[str] | str = ("Maya", "Leo"),
    voices: Sequence[str] | str = ("af_heart", "am_michael"),
    max_chunk_chars: int = 420,
    audience: str = "exhausted_founder",
    source_text: str | None = None,
    topic: str | None = None,
) -> dict[str, Any]:
    """Run the full FOOM Humanizer + Podcast Showcase pipeline."""
    if audio_out_dir is not None and is_path_inside_git_repo(audio_out_dir):
        raise ValueError(
            "Refusing to use audio_out_dir inside a git repository or worktree; "
            "pass an external directory to keep binary audio blobs out of git."
        )
    if render_audio and audio_out_dir is None:
        raise ValueError("audio_out_dir must be provided when render_audio=True.")

    host_list = _normalize_str_list(hosts, ("Maya", "Leo"))
    voice_list = _normalize_str_list(voices, ("af_heart", "am_michael"))
    effective_topic = (topic or "FOOM Evolution v3.9.2 to v5.0.0").strip()
    effective_source = source_text if source_text is not None else default_foom_source_text()

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    # 1. Sovereign Investigative Humanizer 5-stage portal
    portal_receipt = run_investigative_humanizer_portal(
        topic=effective_topic,
        source_text=effective_source,
        repo_root=repo_root,
        metaphor=metaphor,
        audience=audience,
        deterministic=deterministic,
    )
    scrubbed_prose = scrub_public_text(str(portal_receipt.get("prose") or ""))
    claims_preserved_ratio = float(portal_receipt.get("claims_preserved_ratio") or 0.0)
    secret_leak_count = int(portal_receipt.get("secret_leak_count") or 0)
    humanizer_engine = str(portal_receipt.get("engine") or "unknown")
    active_metaphor = str(portal_receipt.get("metaphor") or metaphor)

    _assert_no_leaks(scrubbed_prose, label="humanized_prose")
    if claims_preserved_ratio < 1.0:
        raise RuntimeError(
            f"Claim preservation gate failed: claims_preserved_ratio={claims_preserved_ratio:.4f} < 1.0"
        )
    if secret_leak_count > 0:
        raise RuntimeError(
            f"Secret/path leak gate failed: secret_leak_count={secret_leak_count}"
        )

    # 2. Two-host conversational dialogue briefing
    dialogue_result = run_ops_pack_skill(
        "humanize-briefing",
        text=scrubbed_prose,
        as_dialogue=True,
        hosts=host_list,
        metaphor=active_metaphor,
        deterministic=deterministic,
    )
    dialogue_md = scrub_public_text(str(dialogue_result.get("markdown") or "")).strip() + "\n"
    _assert_no_leaks(dialogue_md, label="foom_dialogue_script.md")
    script_path = out_path / "foom_dialogue_script.md"
    script_path.write_text(dialogue_md, encoding="utf-8")

    # 3. Episode planning & CueSheetV1 compilation
    script_chapters = max(1, len(_CHAPTER_HEADING_RE.findall(dialogue_md)))
    episode_plan = plan_episode(min_minutes=min_minutes, chapters=script_chapters)
    cuesheet = compile_cues(
        dialogue_md,
        min_minutes=min_minutes,
        voices=voice_list,
        max_chunk_chars=max_chunk_chars,
    )
    if cuesheet.get("schema") != "CueSheetV1":
        raise RuntimeError(f"Unexpected cuesheet schema: {cuesheet.get('schema')!r}")
    chapters = cuesheet.get("chapters") or []
    if not chapters:
        raise RuntimeError("Compiled cuesheet contains zero chapters.")

    max_segment_chars = 0
    total_segments = 0
    for ch in chapters:
        for seg in ch.get("segments") or []:
            text = str(seg.get("text") or "")
            total_segments += 1
            if len(text) > max_segment_chars:
                max_segment_chars = len(text)
            if len(text) > max_chunk_chars:
                raise RuntimeError(
                    f"Cue segment exceeds max_chunk_chars ({len(text)} > {max_chunk_chars})."
                )
    if total_segments == 0:
        raise RuntimeError("Compiled cuesheet contains zero segments.")

    cuesheet_json = scrub_public_text(json.dumps(cuesheet, indent=2, sort_keys=True)) + "\n"
    _assert_no_leaks(cuesheet_json, label="foom_podcast_cuesheet.json")
    cuesheet_path = out_path / "foom_podcast_cuesheet.json"
    cuesheet_path.write_text(cuesheet_json, encoding="utf-8")

    # 4. Kokoro-82M GPU + ffmpeg discovery (fast find_spec when not rendering audio)
    raw_tts_probe = discover_kokoro_runtime(deep_import=bool(render_audio))
    safe_tts_probe = _sanitize_probe_for_public(raw_tts_probe)

    # 5. Optional real audio synthesis & fail-closed manifest verification
    audio_rendered = False
    audio_hashes: dict[str, str] = {}
    manifest: dict[str, Any] | None = None
    verification: dict[str, Any] | None = None
    cue_sheet_sha256_match: bool | None = None
    ok = True

    if render_audio and audio_out_dir is not None:
        audio_root = Path(audio_out_dir)
        audio_root.mkdir(parents=True, exist_ok=True)
        run_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        run_dir = audio_root / f"run_{run_stamp}_{uuid.uuid4().hex[:8]}"
        run_dir.mkdir(parents=True, exist_ok=False)

        run_cue_path = run_dir / "cue_sheet.json"
        run_cue_path.write_text(cuesheet_json, encoding="utf-8")
        published_cue_sha = compute_sha256(cuesheet_path)
        synthesized_cue_sha = compute_sha256(run_cue_path)
        if published_cue_sha != synthesized_cue_sha:
            raise RuntimeError(
                "Published cuesheet SHA-256 does not match synthesized cue_sheet.json."
            )
        cue_sheet_sha256_match = True

        manifest = dict(run_kokoro_batch(run_cue_path, run_dir, speed=1.0) or {})

        chapter_wavs = [
            Path(str(ch["wav_path"]))
            for ch in manifest.get("chapters") or []
            if isinstance(ch, Mapping) and ch.get("wav_path")
        ]
        podcast_wav = run_dir / "podcast.wav"
        podcast_mp3 = run_dir / "podcast.mp3"
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg and chapter_wavs and all(p.is_file() for p in chapter_wavs):
            concat_list = run_dir / "concat_list.txt"
            concat_lines = [f"file '{p.resolve().as_posix()}'" for p in chapter_wavs]
            concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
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

        final_audio = podcast_mp3 if podcast_mp3.is_file() else podcast_wav
        if final_audio.is_file():
            measured_duration = _measure_audio_duration(final_audio)
        elif manifest.get("actual_duration_seconds") is not None:
            measured_duration = float(manifest.get("actual_duration_seconds") or 0.0)
        else:
            measured_duration = sum(
                float(ch.get("duration_seconds") or 0.0)
                for ch in manifest.get("chapters") or []
                if isinstance(ch, Mapping)
            )
        manifest["actual_duration_seconds"] = round(measured_duration, 3)

        verification = verify_manifest(manifest, min_minutes=min_minutes)
        podcast_receipt = {
            "ok": bool(verification.get("ok")),
            "cue_sheet_sha256": synthesized_cue_sha,
            "cue_sheet_sha256_match": cue_sheet_sha256_match,
            "manifest": manifest,
            "verification": verification,
        }
        (run_dir / "podcast_receipt.json").write_text(
            json.dumps(podcast_receipt, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        audio_hashes = _hash_invocation_artifacts(run_dir, manifest)
        audio_rendered = True
        ok = bool(verification.get("ok"))

    # 6. Write leak-scrubbed markdown investigation report
    synthesis_md = format_synthesis_receipt_markdown(
        safe_tts_probe,
        audio_rendered=audio_rendered,
        audio_hashes=audio_hashes,
        manifest=manifest,
        verification=verification,
    )

    report_lines = [
        "# FOOM Humanizer Investigation Report",
        "",
        "## Evolution Summary",
        "",
        "- **v3.9.2** — Parallel worktree isolation & deterministic Blood S0 verification gates.",
        "- **v4.0.0** — Reactive swarm wakeups & SmartScript v2 pipelines cutting idle turn overhead.",
        "- **v4.1.0** — Sovereign Investigative Humanizer portal & dynamic Kokoro-82M podcast cue compiler.",
        "- **v5.0.0** — Unified native Blood hotpaths, autophagy hygiene, and standalone yin-yang portal.",
        "- **Caught Ourselves Lying & Fixed It** — Fixed fast-probe CUDA reporting so `find_spec` reports `cuda_available=null` / `cuda_verified=false` until a real `deep_import` runs.",
        "",
        "## Humanized Narrative",
        "",
        scrubbed_prose,
        "",
        "## Fidelity & Pipeline Metrics",
        "",
        f"- **Engine:** `{humanizer_engine}`",
        f"- **Metaphor:** `{active_metaphor}`",
        f"- **Claims Preserved Ratio (`claims_preserved_ratio`):** `{claims_preserved_ratio:.4f}`",
        f"- **Secret/Path Leak Count (`secret_leak_count`):** `{secret_leak_count}`",
        f"- **CueSheet Schema:** `{cuesheet['schema']}`",
        f"- **Chapters / Segments:** `{len(chapters)}` / `{total_segments}` (max chunk: `{max_segment_chars}` chars)",
        f"- **Hosts:** {', '.join(f'`{h}`' for h in host_list)}",
        f"- **Voices:** {', '.join(f'`{v}`' for v in voice_list)}",
        "",
        synthesis_md.strip(),
        "",
    ]
    report_text = scrub_public_text("\n".join(report_lines))
    _assert_no_leaks(report_text, label="FOOM_HUMANIZER_INVESTIGATION.md")
    report_path = out_path / "FOOM_HUMANIZER_INVESTIGATION.md"
    report_path.write_text(report_text, encoding="utf-8")

    return {
        "ok": ok,
        "deterministic": bool(deterministic),
        "out_dir": str(out_path),
        "report_path": str(report_path),
        "cuesheet_path": str(cuesheet_path),
        "script_path": str(script_path),
        "claims_preserved_ratio": claims_preserved_ratio,
        "secret_leak_count": secret_leak_count,
        "humanizer_engine": humanizer_engine,
        "metaphor": active_metaphor,
        "cuesheet_schema": str(cuesheet["schema"]),
        "chapter_count": len(chapters),
        "segment_count": total_segments,
        "max_segment_chars": max_segment_chars,
        "voices": voice_list,
        "hosts": host_list,
        "episode_plan": episode_plan,
        "tts_probe": safe_tts_probe,
        "audio_rendered": audio_rendered,
        "audio_hashes": audio_hashes,
        "artifact_sha256": audio_hashes,
        "cue_sheet_sha256_match": cue_sheet_sha256_match,
        "verification": verification,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="render_foom_showcase",
        description="Run the reproducible FOOM Humanizer + Podcast Showcase pipeline.",
    )
    parser.add_argument("--out-dir", required=True, help="Output directory for report, script, and cuesheet.")
    parser.add_argument("--repo-root", default=".", help="Repository root for investigative reads.")
    parser.add_argument(
        "--audio-out-dir",
        default=None,
        help="External (non-git) directory for optional Kokoro audio artifacts.",
    )
    parser.add_argument(
        "--render-audio",
        action="store_true",
        help="Synthesize audio via Kokoro-82M GPU driver into --audio-out-dir.",
    )
    parser.add_argument(
        "--deterministic",
        action="store_true",
        help="Force deterministic offline Blood S0 execution with zero LLM calls.",
    )
    parser.add_argument("--min-minutes", type=int, default=1, help="Minimum target episode duration in minutes.")
    parser.add_argument("--metaphor", default="kitchen", help="Extensible metaphor pack name.")
    parser.add_argument("--hosts", default="Maya,Leo", help="Comma-separated podcast host names.")
    parser.add_argument("--voices", default="af_heart,am_michael", help="Comma-separated Kokoro voice IDs.")
    parser.add_argument("--max-chunk-chars", type=int, default=420, help="Maximum characters per TTS cue segment.")
    parser.add_argument("--audience", default="exhausted_founder", help="Target audience profile.")
    parser.add_argument("--json", action="store_true", help="Print JSON execution receipt to stdout.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        receipt = run_showcase(
            out_dir=args.out_dir,
            repo_root=args.repo_root,
            audio_out_dir=args.audio_out_dir,
            render_audio=args.render_audio,
            deterministic=args.deterministic,
            min_minutes=args.min_minutes,
            metaphor=args.metaphor,
            hosts=args.hosts,
            voices=args.voices,
            max_chunk_chars=args.max_chunk_chars,
            audience=args.audience,
        )
    except (ValueError, RuntimeError, subprocess.SubprocessError, OSError) as exc:
        scrubbed_error = scrub_public_text(str(exc))
        exit_code = 2 if isinstance(exc, ValueError) else 1
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": scrubbed_error,
                        "error_type": type(exc).__name__,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        print(f"ERROR: {scrubbed_error}", file=sys.stderr)
        return exit_code

    if args.json:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0 if receipt.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
