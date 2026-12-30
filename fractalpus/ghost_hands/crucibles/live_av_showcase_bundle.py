"""Final Live A/V Showcase Proof Bundle & Multimodal Verification Pack.

Assembles and cryptographically verifies a privacy-safe A/V showcase proof
bundle combining:
1. Live hardware-input purity audit (``purity_auditor.audit_capture_bundle``)
2. Read-only WAV audio quality gate (``audio_quality_gate.evaluate_wav_file``)
3. Concurrent frame-sequence coherence verification (``_decode_rgb_png``)
4. Real ``ffmpeg`` A/V muxing when available (never fakes an ``.mp4``)
5. Optional hosted Jev visual effect verification (honest receipt or explicit
   ``skipped_unconfigured`` / ``not_requested`` status; never fabricates scores)
6. Tamper-evident canonical SHA-256 manifest with per-artifact verification
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.audio_quality_gate import (
    AUDIO_QUALITY_GATE_EXIT_CODE,
    AudioQualityReceipt,
    evaluate_wav_file,
)
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    _decode_rgb_png,
)
from fractalpus.ghost_hands.crucibles.studio_3pane_hardware_proof import (
    validate_studio_output_path,
)
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
)
from fractalpus.ghost_hands.jev_verifier import JevVisualEffectVerifier
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    validate_private_output_dir,
)
from fractalpus.ghost_hands.purity_auditor import (
    PurityAuditReport,
    audit_capture_bundle,
)
from fractalpus.vitals.common import windows_silent_subprocess_kwargs

__all__ = [
    "DEFAULT_OUTPUT_DIR",
    "MANIFEST_SCHEMA",
    "assemble_live_av_showcase_bundle",
    "inspect_av_showcase_manifest",
    "mux_av_showcase",
    "select_distinct_animation_frames",
    "validate_showcase_output_dir",
    "verify_av_showcase_manifest",
    "verify_frame_sequence_coherence",
]

MANIFEST_SCHEMA = "fractalpus.live_av_showcase_bundle.v1"
DEFAULT_OUTPUT_DIR: Path = Path(".ops") / "captures" / "showcase_proof"


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_file(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
            size += len(chunk)
    return size, h.hexdigest()


def _artifact_record(path: Path) -> dict[str, Any]:
    size_bytes, sha256_hex = _sha256_file(path)
    return {
        "path": str(path),
        "size_bytes": size_bytes,
        "sha256": sha256_hex,
    }


def _canonical_manifest_sha256(manifest: Mapping[str, Any]) -> str:
    payload = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_hosted_jev_configured() -> bool:
    return bool(
        (os.environ.get("JEV_API_KEY") or os.environ.get("SYSTEMONE_API_KEY") or "").strip()
    )


def validate_showcase_output_dir(
    path: str | Path,
    *,
    repo_root: Path | None = None,
) -> Path:
    """Validate showcase output directory under the Hard Privacy Rail.

    Accepts ONLY:
    (a) git-ignored ``<repo_root>/.ops/captures/...`` via
        :func:`validate_studio_output_path`, OR
    (b) strictly outside every git repo/worktree via
        :func:`validate_private_output_dir`.

    Fail-closed rejects git-tracked repo paths, ``..``, symlinks/junctions, and
    UNC/device paths with :class:`PrivatePathViolationError`.
    """
    studio_err: PrivatePathViolationError | None = None
    try:
        return validate_studio_output_path(
            path,
            repo_root=repo_root,
            allowed_subdirs=(".ops/captures",),
        )
    except PrivatePathViolationError as exc:
        studio_err = exc

    try:
        return validate_private_output_dir(path)
    except PrivatePathViolationError as private_err:
        raise PrivatePathViolationError(
            f"Showcase output directory rejected by privacy rail: {path!r} "
            f"(studio_check={studio_err}; private_check={private_err})"
        ) from private_err


def _decode_and_summarize_frame(
    frame_path: Path,
) -> tuple[Path, int, str, int, int, bytearray, float, float] | tuple[Path, str]:
    try:
        data = frame_path.read_bytes()
    except OSError as exc:
        return (frame_path, f"unreadable frame {frame_path}: {exc}")
    decoded = _decode_rgb_png(data)
    if decoded is None:
        return (frame_path, f"invalid or unsupported PNG: {frame_path}")
    width, height, rgb = decoded
    pixel_count = width * height
    luma_sum = 0.0
    luma_sq_sum = 0.0
    for i in range(0, len(rgb), 3):
        luma = 0.299 * rgb[i] + 0.587 * rgb[i + 1] + 0.114 * rgb[i + 2]
        luma_sum += luma
        luma_sq_sum += luma * luma
    mean_luma = luma_sum / pixel_count
    variance = max(0.0, (luma_sq_sum / pixel_count) - (mean_luma * mean_luma))
    std_luma = math.sqrt(variance)
    sha256_hex = hashlib.sha256(data).hexdigest()
    return (frame_path, len(data), sha256_hex, width, height, rgb, mean_luma, std_luma)


def verify_frame_sequence_coherence(
    frames_or_dir: str | Path | Sequence[str | Path],
    *,
    min_frames: int = 2,
    min_mean_luminance: float = 4.0,
    max_mean_luminance: float = 251.0,
    min_luma_std: float = 1.0,
    min_inter_frame_delta: float = 0.002,
) -> dict[str, Any]:
    """Verify coherence, non-blank luminance, and motion across a PNG sequence."""
    reasons: list[str] = []
    if isinstance(frames_or_dir, (str, Path)):
        target = Path(frames_or_dir)
        if not target.is_dir():
            return {
                "ok": False,
                "frame_count": 0,
                "dimensions": None,
                "mean_luminance": 0.0,
                "mean_motion_ratio": 0.0,
                "frames": [],
                "reasons": [f"frames directory does not exist: {target}"],
            }
        frame_paths = sorted(p for p in target.glob("*.png") if p.is_file())
    else:
        frame_paths = [Path(p) for p in frames_or_dir]

    if len(frame_paths) < min_frames:
        return {
            "ok": False,
            "frame_count": len(frame_paths),
            "dimensions": None,
            "mean_luminance": 0.0,
            "mean_motion_ratio": 0.0,
            "frames": [],
            "reasons": [
                f"insufficient frames: found {len(frame_paths)}, required >= {min_frames}"
            ],
        }

    max_workers = os.cpu_count() or 1
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        results = list(pool.map(_decode_and_summarize_frame, frame_paths))

    decoded_frames: list[tuple[Path, int, str, int, int, bytearray, float, float]] = []
    for item in results:
        if len(item) == 2:
            reasons.append(item[1])
        else:
            decoded_frames.append(item)

    if len(decoded_frames) < min_frames:
        return {
            "ok": False,
            "frame_count": len(decoded_frames),
            "dimensions": None,
            "mean_luminance": 0.0,
            "mean_motion_ratio": 0.0,
            "frames": [
                {"path": str(f[0]), "size_bytes": f[1], "sha256": f[2]}
                for f in decoded_frames
            ],
            "reasons": reasons or [f"fewer than {min_frames} decodable frames"],
        }

    base_w, base_h = decoded_frames[0][3], decoded_frames[0][4]
    dimensions: list[int] = [base_w, base_h]
    luma_means: list[float] = []
    frame_records: list[dict[str, Any]] = []

    for fpath, size_bytes, sha256_hex, w, h, _rgb, mean_luma, std_luma in decoded_frames:
        frame_records.append(
            {"path": str(fpath), "size_bytes": size_bytes, "sha256": sha256_hex}
        )
        luma_means.append(mean_luma)
        if (w, h) != (base_w, base_h):
            reasons.append(
                f"dimension mismatch in {fpath.name}: expected {(base_w, base_h)}, got {(w, h)}"
            )
        if mean_luma < min_mean_luminance or mean_luma > max_mean_luminance:
            reasons.append(
                f"blank luminance in {fpath.name}: mean={mean_luma:.3f} "
                f"outside [{min_mean_luminance}, {max_mean_luminance}]"
            )
        if std_luma < min_luma_std:
            reasons.append(
                f"flat frame in {fpath.name}: luma_std={std_luma:.3f} < {min_luma_std}"
            )

    motion_ratios: list[float] = []
    for i in range(1, len(decoded_frames)):
        prev_f = decoded_frames[i - 1]
        curr_f = decoded_frames[i]
        if (prev_f[3], prev_f[4]) != (curr_f[3], curr_f[4]):
            continue
        prev_rgb = prev_f[5]
        curr_rgb = curr_f[5]
        total_channels = len(prev_rgb)
        if total_channels == 0:
            continue
        abs_diff_sum = sum(abs(a - b) for a, b in zip(prev_rgb, curr_rgb))
        ratio = abs_diff_sum / (total_channels * 255.0)
        motion_ratios.append(ratio)
        if ratio < min_inter_frame_delta:
            reasons.append(
                f"frozen frame pair ({prev_f[0].name} -> {curr_f[0].name}): "
                f"delta={ratio:.6f} < {min_inter_frame_delta}"
            )

    mean_luminance = sum(luma_means) / len(luma_means)
    mean_motion_ratio = sum(motion_ratios) / len(motion_ratios) if motion_ratios else 0.0
    if motion_ratios and mean_motion_ratio < min_inter_frame_delta:
        reasons.append(
            f"mean_motion_ratio={mean_motion_ratio:.6f} < {min_inter_frame_delta}"
        )

    return {
        "ok": len(reasons) == 0,
        "frame_count": len(decoded_frames),
        "dimensions": dimensions,
        "mean_luminance": round(mean_luminance, 4),
        "mean_motion_ratio": round(mean_motion_ratio, 6),
        "frames": frame_records,
        "reasons": reasons,
    }


def select_distinct_animation_frames(
    frames_or_dir: str | Path | Sequence[str | Path],
    *,
    min_mean_luminance: float = 4.0,
    max_mean_luminance: float = 251.0,
    min_luma_std: float = 1.0,
    min_inter_frame_delta: float = 0.002,
) -> dict[str, Any]:
    """Select distinct, non-blank animation frames from a directory or sequence."""
    if isinstance(frames_or_dir, (str, Path)):
        target = Path(frames_or_dir)
        if not target.is_dir():
            return {
                "selected_frames": [],
                "rejected_frames": [
                    {"path": str(target), "reason": f"frames directory does not exist: {target}"}
                ],
                "total_candidates": 0,
                "distinct_frame_count": 0,
            }
        anim_frames = sorted(p for p in target.glob("anim_frame_*.png") if p.is_file())
        if anim_frames:
            frame_paths = anim_frames
        else:
            frame_paths = sorted(p for p in target.glob("*.png") if p.is_file())
    else:
        frame_paths = [Path(p) for p in frames_or_dir]

    selected_frames: list[Path] = []
    rejected_frames: list[dict[str, str]] = []
    last_kept: tuple[int, int, bytearray] | None = None

    for fpath in frame_paths:
        res = _decode_and_summarize_frame(fpath)
        if len(res) == 2:
            rejected_frames.append({"path": str(fpath), "reason": res[1]})
            continue
        _p, _size, _sha, w, h, rgb, mean_luma, std_luma = res
        if mean_luma < min_mean_luminance or mean_luma > max_mean_luminance:
            rejected_frames.append(
                {
                    "path": str(fpath),
                    "reason": (
                        f"blank luminance: mean={mean_luma:.3f} "
                        f"outside [{min_mean_luminance}, {max_mean_luminance}]"
                    ),
                }
            )
            continue
        if std_luma < min_luma_std:
            rejected_frames.append(
                {
                    "path": str(fpath),
                    "reason": f"flat frame: luma_std={std_luma:.3f} < {min_luma_std}",
                }
            )
            continue
        if last_kept is not None:
            prev_w, prev_h, prev_rgb = last_kept
            if (w, h) == (prev_w, prev_h) and len(prev_rgb) > 0:
                abs_diff_sum = sum(abs(a - b) for a, b in zip(prev_rgb, rgb))
                delta = abs_diff_sum / (len(prev_rgb) * 255.0)
                if delta < min_inter_frame_delta:
                    rejected_frames.append(
                        {
                            "path": str(fpath),
                            "reason": f"static duplicate: delta={delta:.6f} < {min_inter_frame_delta}",
                        }
                    )
                    continue
        selected_frames.append(fpath)
        last_kept = (w, h, rgb)

    return {
        "selected_frames": selected_frames,
        "rejected_frames": rejected_frames,
        "total_candidates": len(frame_paths),
        "distinct_frame_count": len(selected_frames),
    }


def _probe_media_duration_s(media_path: Path) -> float | None:
    ffprobe_path = shutil.which("ffprobe")
    if not ffprobe_path:
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe_path,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(media_path),
            ],
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return round(float(proc.stdout.strip()), 4)
    except (OSError, ValueError):
        return None
    return None


def mux_av_showcase(
    *,
    audio_path: str | Path,
    output_dir: str | Path,
    video_path: str | Path | None = None,
    frames_dir: str | Path | None = None,
    fps: int = 24,
    min_duration_s: float = 4.0,
    min_distinct_frames: int | None = None,
    filter_frames: bool = True,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Mux video/frames + audio into ``<output_dir>/showcase_final.mp4`` via ``ffmpeg``.

    Never fakes an ``.mp4`` when ``ffmpeg`` is unavailable.
    """
    validated_dir = validate_showcase_output_dir(output_dir, repo_root=repo_root)
    ffmpeg_path = shutil.which("ffmpeg")
    if not ffmpeg_path:
        return {
            "ok": False,
            "ffmpeg_mux_status": "unavailable",
            "output_path": None,
            "size_bytes": 0,
            "sha256": None,
            "ffmpeg_path": None,
            "returncode": None,
            "error": "ffmpeg not found in PATH",
            "frame_count": 0,
            "distinct_frame_count": 0,
            "effective_fps": None,
            "duration_s": None,
        }

    audio_file = Path(audio_path)
    if not audio_file.is_file():
        return {
            "ok": False,
            "ffmpeg_mux_status": "error",
            "output_path": None,
            "size_bytes": 0,
            "sha256": None,
            "ffmpeg_path": ffmpeg_path,
            "returncode": None,
            "error": f"audio file not found: {audio_file}",
            "frame_count": 0,
            "distinct_frame_count": 0,
            "effective_fps": None,
            "duration_s": None,
        }

    if video_path is None and frames_dir is None:
        return {
            "ok": False,
            "ffmpeg_mux_status": "error",
            "output_path": None,
            "size_bytes": 0,
            "sha256": None,
            "ffmpeg_path": ffmpeg_path,
            "returncode": None,
            "error": "either video_path or frames_dir must be provided",
            "frame_count": 0,
            "distinct_frame_count": 0,
            "effective_fps": None,
            "duration_s": None,
        }

    validated_dir.mkdir(parents=True, exist_ok=True)
    out_mp4 = validated_dir / "showcase_final.mp4"
    concat_file: Path | None = None
    frame_count = 0
    distinct_frame_count = 0
    effective_fps: float | None = None
    computed_duration_s: float | None = None
    try:
        cmd: list[str] = [ffmpeg_path, "-y"]
        if video_path is not None:
            cmd.extend(["-i", str(Path(video_path))])
        else:
            fdir = Path(frames_dir)  # type: ignore[arg-type]
            if filter_frames:
                selection = select_distinct_animation_frames(fdir)
                selected_frames: list[Path] = selection["selected_frames"]
                distinct_frame_count = int(selection["distinct_frame_count"])
            else:
                anim_frames = sorted(p for p in fdir.glob("anim_frame_*.png") if p.is_file())
                selected_frames = (
                    anim_frames
                    if anim_frames
                    else sorted(p for p in fdir.glob("*.png") if p.is_file())
                )
                distinct_frame_count = len(selected_frames)
            frame_count = len(selected_frames)
            if not selected_frames:
                return {
                    "ok": False,
                    "ffmpeg_mux_status": "error",
                    "output_path": None,
                    "size_bytes": 0,
                    "sha256": None,
                    "ffmpeg_path": ffmpeg_path,
                    "returncode": None,
                    "error": f"no valid animation PNG frames found in {fdir}",
                    "frame_count": 0,
                    "distinct_frame_count": 0,
                    "effective_fps": None,
                    "duration_s": None,
                }
            if min_distinct_frames is not None and distinct_frame_count < min_distinct_frames:
                return {
                    "ok": False,
                    "ffmpeg_mux_status": "error",
                    "output_path": None,
                    "size_bytes": 0,
                    "sha256": None,
                    "ffmpeg_path": ffmpeg_path,
                    "returncode": None,
                    "error": (
                        f"insufficient distinct frames in {fdir}: "
                        f"found {distinct_frame_count}, required >= {min_distinct_frames}"
                    ),
                    "frame_count": frame_count,
                    "distinct_frame_count": distinct_frame_count,
                    "effective_fps": None,
                    "duration_s": None,
                }
            effective_fps = max(1.0, float(fps))
            if frame_count >= 2 and (frame_count / effective_fps) < float(min_duration_s):
                effective_fps = max(0.5, frame_count / float(min_duration_s))
            frame_dur = 1.0 / effective_fps
            computed_duration_s = round(frame_count * frame_dur, 4)
            fd, tmp_name = tempfile.mkstemp(prefix="ffconcat_", suffix=".txt", dir=str(validated_dir))
            concat_file = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as cf:
                for p in selected_frames:
                    escaped = str(p.resolve()).replace("'", "'\\''")
                    cf.write(f"file '{escaped}'\n")
                    cf.write(f"duration {frame_dur:.6f}\n")
                last_escaped = str(selected_frames[-1].resolve()).replace("'", "'\\''")
                cf.write(f"file '{last_escaped}'\n")
            cmd.extend(["-f", "concat", "-safe", "0", "-i", str(concat_file)])

        cmd.extend(
            [
                "-i",
                str(audio_file),
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-shortest",
                str(out_mp4),
            ]
        )
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0 or not out_mp4.is_file():
            return {
                "ok": False,
                "ffmpeg_mux_status": "error",
                "output_path": None,
                "size_bytes": 0,
                "sha256": None,
                "ffmpeg_path": ffmpeg_path,
                "returncode": proc.returncode,
                "error": (proc.stderr or proc.stdout or "ffmpeg mux failed").strip()[-500:],
                "frame_count": frame_count,
                "distinct_frame_count": distinct_frame_count,
                "effective_fps": round(effective_fps, 4) if effective_fps is not None else None,
                "duration_s": None,
            }
        size_bytes, sha256_hex = _sha256_file(out_mp4)
        if size_bytes <= 0:
            return {
                "ok": False,
                "ffmpeg_mux_status": "error",
                "output_path": None,
                "size_bytes": 0,
                "sha256": None,
                "ffmpeg_path": ffmpeg_path,
                "returncode": proc.returncode,
                "error": "ffmpeg produced empty output file",
                "frame_count": frame_count,
                "distinct_frame_count": distinct_frame_count,
                "effective_fps": round(effective_fps, 4) if effective_fps is not None else None,
                "duration_s": None,
            }
        probed_duration = _probe_media_duration_s(out_mp4)
        duration_s = probed_duration if probed_duration is not None else computed_duration_s
        return {
            "ok": True,
            "ffmpeg_mux_status": "muxed",
            "output_path": str(out_mp4),
            "size_bytes": size_bytes,
            "sha256": sha256_hex,
            "ffmpeg_path": ffmpeg_path,
            "returncode": proc.returncode,
            "error": None,
            "frame_count": frame_count,
            "distinct_frame_count": distinct_frame_count,
            "effective_fps": round(effective_fps, 4) if effective_fps is not None else None,
            "duration_s": duration_s,
        }
    finally:
        if concat_file is not None and concat_file.exists():
            try:
                concat_file.unlink()
            except OSError:
                pass


def _collect_receipt_artifacts(receipts_dir: Path) -> list[dict[str, Any]]:
    if receipts_dir.is_file():
        return [_artifact_record(receipts_dir)]
    if receipts_dir.is_dir():
        files = sorted(
            p for p in receipts_dir.iterdir() if p.is_file() and p.suffix.lower() in {".json", ".jsonl"}
        )
        return [_artifact_record(p) for p in files]
    return []


def assemble_live_av_showcase_bundle(
    *,
    audio_path: str | Path,
    receipts_dir: str | Path,
    output_dir: str | Path | None = None,
    video_path: str | Path | None = None,
    frames_dir: str | Path | None = None,
    fps: int = 24,
    live: bool = False,
    run_jev_vision: bool = False,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Assemble and verify the final Live A/V Showcase Proof Bundle."""
    target_out = DEFAULT_OUTPUT_DIR if output_dir is None else output_dir
    validated_out = validate_showcase_output_dir(target_out, repo_root=repo_root)
    validated_out.mkdir(parents=True, exist_ok=True)

    audio_file = Path(audio_path)
    receipts_path = Path(receipts_dir)

    purity_report: PurityAuditReport = audit_capture_bundle(receipts_path, strict=True)
    purity_ok = (
        purity_report.ok
        and purity_report.exit_code == 0
        and not purity_report.shortcut_bypass_detected
    )

    audio_receipt: AudioQualityReceipt = evaluate_wav_file(audio_file)
    audio_ok = bool(audio_receipt.passed)

    frame_coherence: dict[str, Any] | None = None
    frames_ok = True
    if frames_dir is not None:
        frame_coherence = verify_frame_sequence_coherence(frames_dir)
        frames_ok = bool(frame_coherence["ok"])

    ffmpeg_mux = mux_av_showcase(
        audio_path=audio_file,
        output_dir=validated_out,
        video_path=video_path,
        frames_dir=frames_dir,
        fps=fps,
        repo_root=repo_root,
    )

    jev_vision_status = "not_requested"
    jev_vision_receipt: dict[str, Any] | None = None
    if run_jev_vision:
        if _is_hosted_jev_configured():
            frame_paths: list[Path] = []
            if frames_dir is not None and Path(frames_dir).is_dir():
                frame_paths = sorted(p for p in Path(frames_dir).glob("*.png") if p.is_file())
            if frame_paths:
                verifier = JevVisualEffectVerifier(model=HOSTED_JEV_MODEL_ID)
                first_bytes = frame_paths[0].read_bytes()
                last_bytes = frame_paths[-1].read_bytes()
                v_receipt = verifier.verify_effect(
                    {
                        "before_image": first_bytes,
                        "after_image": last_bytes,
                    },
                    "Visible progression occurred between the first and last showcase frames.",
                )
                jev_vision_status = str(v_receipt.status)
                jev_vision_receipt = {
                    "execution_kind": "hosted_jev",
                    "model": HOSTED_JEV_MODEL_ID,
                    "receipt": v_receipt.to_dict(),
                }
            else:
                jev_vision_status = "skipped_no_frames"
        else:
            jev_vision_status = "skipped_unconfigured"

    # Determine exit code and overall ok status (fail-closed).
    exit_code = 0
    if not purity_ok:
        exit_code = INPUT_PURITY_EXIT_CODE
    elif not audio_ok:
        exit_code = AUDIO_QUALITY_GATE_EXIT_CODE
    elif not frames_ok:
        exit_code = 1

    ok = exit_code == 0

    if live and ffmpeg_mux.get("ffmpeg_mux_status") == "muxed" and purity_ok and audio_ok and frames_ok:
        verification_level = "live_verified"
    else:
        verification_level = "unit_verified"

    artifacts: dict[str, Any] = {
        "mp4": (
            _artifact_record(Path(ffmpeg_mux["output_path"]))
            if ffmpeg_mux.get("ok") and ffmpeg_mux.get("output_path")
            else None
        ),
        "wav": _artifact_record(audio_file) if audio_file.is_file() else None,
        "frames": frame_coherence["frames"] if frame_coherence is not None else [],
        "receipts": _collect_receipt_artifacts(receipts_path),
    }

    manifest_path = validated_out / "showcase_proof_manifest.json"
    manifest: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "created_utc": _utc_now_iso(),
        "ok": ok,
        "exit_code": exit_code,
        "live": bool(live),
        "verification_level": verification_level,
        "output_dir": str(validated_out),
        "manifest_path": str(manifest_path),
        "purity_audit": purity_report.to_dict(),
        "audio_quality": audio_receipt.to_dict(),
        "frame_coherence": frame_coherence,
        "ffmpeg_mux": ffmpeg_mux,
        "jev_vision_status": jev_vision_status,
        "jev_vision_receipt": jev_vision_receipt,
        "artifacts": artifacts,
    }
    manifest["manifest_sha256"] = _canonical_manifest_sha256(manifest)

    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False),
        encoding="utf-8",
    )
    return manifest


def inspect_av_showcase_manifest(manifest_path: str | Path) -> dict[str, Any]:
    """Load, verify canonical SHA-256, and check every artifact on disk."""
    mpath = Path(manifest_path)
    reasons: list[str] = []
    if not mpath.is_file():
        return {
            "ok": False,
            "manifest_path": str(mpath),
            "manifest_sha256_valid": False,
            "artifacts_checked": 0,
            "artifacts_valid": 0,
            "reasons": [f"manifest file not found: {mpath}"],
            "manifest": None,
        }

    try:
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "manifest_path": str(mpath),
            "manifest_sha256_valid": False,
            "artifacts_checked": 0,
            "artifacts_valid": 0,
            "reasons": [f"failed to parse manifest JSON: {exc}"],
            "manifest": None,
        }

    if not isinstance(manifest, dict):
        return {
            "ok": False,
            "manifest_path": str(mpath),
            "manifest_sha256_valid": False,
            "artifacts_checked": 0,
            "artifacts_valid": 0,
            "reasons": ["manifest root must be a JSON object"],
            "manifest": None,
        }

    recorded_sha = manifest.get("manifest_sha256")
    computed_sha = _canonical_manifest_sha256(manifest)
    sha_valid = isinstance(recorded_sha, str) and recorded_sha == computed_sha
    if not sha_valid:
        reasons.append(
            f"manifest_sha256 mismatch: recorded={recorded_sha!r} computed={computed_sha!r}"
        )

    artifacts = manifest.get("artifacts")
    checked = 0
    valid = 0
    if not isinstance(artifacts, dict):
        reasons.append("manifest artifacts field missing or invalid")
    else:
        records: list[tuple[str, Any]] = []
        for key in ("mp4", "wav"):
            val = artifacts.get(key)
            if val is not None:
                records.append((key, val))
        for key in ("frames", "receipts"):
            val = artifacts.get(key)
            if isinstance(val, list):
                for idx, item in enumerate(val):
                    records.append((f"{key}[{idx}]", item))

        for label, rec in records:
            checked += 1
            if not isinstance(rec, dict):
                reasons.append(f"artifact {label} is not an object")
                continue
            p_str = rec.get("path")
            exp_size = rec.get("size_bytes")
            exp_sha = rec.get("sha256")
            if not isinstance(p_str, str) or not p_str:
                reasons.append(f"artifact {label} missing valid path")
                continue
            p = Path(p_str)
            if not p.is_file():
                reasons.append(f"artifact {label} missing on disk: {p}")
                continue
            actual_size, actual_sha = _sha256_file(p)
            if actual_size != exp_size:
                reasons.append(
                    f"artifact {label} size mismatch: expected={exp_size} actual={actual_size}"
                )
                continue
            if actual_sha != exp_sha:
                reasons.append(
                    f"artifact {label} sha256 mismatch: expected={exp_sha} actual={actual_sha}"
                )
                continue
            valid += 1

    return {
        "ok": sha_valid and len(reasons) == 0,
        "manifest_path": str(mpath),
        "manifest_sha256_valid": sha_valid,
        "artifacts_checked": checked,
        "artifacts_valid": valid,
        "reasons": reasons,
        "manifest": manifest,
    }


def verify_av_showcase_manifest(manifest_path: str | Path) -> bool:
    """Return ``True`` iff the manifest and all referenced artifacts are intact."""
    return bool(inspect_av_showcase_manifest(manifest_path)["ok"])
