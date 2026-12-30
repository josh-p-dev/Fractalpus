"""Watchable Preview Live Studio Mosaic & Privacy-Airlocked Artifact Inspector (#5031).

Provides a strictly read-only multi-pane live preview mosaic composer and
privacy-airlocked artifact inspector for concurrent Ghost Hands studio seats
(Chrome, Blender, REAPER, and arbitrary N-seat topologies).

Invariants:
- Canon Law 1 (Hybrid Read / Hardware Write ONLY): Strictly read-only visual
  inspection and manifest composition; never injects synthetic DOM/IPC
  mutations into observed applications.
- Zero Invented Caps: Scaling is governed strictly by live OS RAM/CPU headroom
  via ``compute_dynamic_seat_capacity`` (no hardcoded seat/pane caps).
- Hard Privacy Rail: Every capture, manifest, composite preview, and receipt
  path is airlocked strictly inside the git-ignored ``.ops/captures/`` tree,
  rejecting tracked git paths, ``..`` traversals, UNC/device paths, symlinks or
  reparse points, and external upload/remote URLs.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import os
import re
import subprocess
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.app_crucible import _resolve_repo_root
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    _decode_rgb_png,
    _encode_rgb_png,
)
from fractalpus.ghost_hands.docker_seat_runtime import (
    _detect_host_memory_bytes,
    compute_dynamic_seat_capacity,
    get_host_cursor_pos,
)
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    _has_traversal_component,
    _is_reparse_or_symlink,
    _is_unc_or_device_path,
)

__all__ = [
    "DEFAULT_CAPTURE_DIR",
    "DEFAULT_MANIFEST_PATH",
    "DEFAULT_RECEIPT_PATH",
    "DEFAULT_SEAT_APPS",
    "build_studio_mosaic_manifest",
    "compute_mosaic_grid",
    "inspect_airlocked_artifacts",
    "probe_studio_mosaic_host",
    "validate_airlocked_capture_path",
]

DEFAULT_CAPTURE_DIR: Path = Path(".ops") / "captures" / "studio_mosaic"
DEFAULT_MANIFEST_PATH: Path = DEFAULT_CAPTURE_DIR / "mosaic_manifest.json"
DEFAULT_RECEIPT_PATH: Path = DEFAULT_CAPTURE_DIR / "inspection_receipt.json"
DEFAULT_SEAT_APPS: tuple[str, ...] = ("chrome", "blender", "reaper")

_EXTERNAL_URL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_DEFAULT_TILE_WIDTH = 320
_DEFAULT_TILE_HEIGHT = 180


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_json(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return _sha256_bytes(canonical.encode("utf-8"))


def _is_git_tracked(root: Path, candidate: Path) -> bool:
    """Return True if ``candidate`` is tracked in git under ``root``."""
    git_marker = root / ".git"
    if not (git_marker.exists() or os.path.lexists(git_marker)):
        return False
    try:
        rel = candidate.relative_to(root).as_posix()
    except ValueError:
        return False
    if not rel or rel == ".":
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--error-unmatch", "--", rel],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def validate_airlocked_capture_path(
    path: str | Path,
    *,
    repo_root: Path | None = None,
    allow_dir_root: bool = False,
    check_git_tracked: bool = True,
) -> Path:
    """Fail-closed privacy airlock for studio mosaic captures and artifacts.

    Accepts ONLY local paths residing strictly inside ``<repo_root>/.ops/captures/``.
    Rejects:
    - External upload/remote URLs (``http://``, ``https://``, ``s3://``, ``gs://``, ``ftp://``, etc.)
    - UNC and Windows device paths
    - ``..`` path-traversal segments
    - Symlinks, NTFS junctions, and reparse points
    - Paths outside ``.ops/captures/`` (including repo source dirs and ``.ops/receipts/``)
    - Paths tracked by git (via ``git ls-files --error-unmatch``)
    """
    if not isinstance(path, (str, Path)):
        raise PrivatePathViolationError(
            f"Airlocked capture path must be a str or Path (got {type(path).__name__})"
        )
    raw = str(path).strip()
    if not raw or "\x00" in raw:
        raise PrivatePathViolationError(f"Invalid airlocked capture path: {path!r}")
    if _EXTERNAL_URL_RE.match(raw):
        raise PrivatePathViolationError(
            f"External upload/remote URL is forbidden by the privacy airlock: {raw!r}"
        )
    if _is_unc_or_device_path(raw):
        raise PrivatePathViolationError(
            f"UNC or device path is forbidden by the privacy airlock: {raw!r}"
        )
    if _has_traversal_component(raw):
        raise PrivatePathViolationError(
            f"Path traversal '..' is forbidden by the privacy airlock: {raw!r}"
        )

    root = Path(_resolve_repo_root(repo_root)).resolve()
    candidate_raw = Path(raw)
    logical = candidate_raw if candidate_raw.is_absolute() else (root / candidate_raw)

    # Reject symlinks/reparse points on the target and every ancestor up to root.
    for comp in (logical, *logical.parents):
        if _is_reparse_or_symlink(comp):
            raise PrivatePathViolationError(
                f"Airlocked capture path must not traverse symlinks/reparse points: {comp}"
            )
        if comp == root:
            break

    resolved = logical.resolve(strict=False)
    captures_root = (root / ".ops" / "captures").resolve(strict=False)
    try:
        rel = resolved.relative_to(captures_root)
    except ValueError as exc:
        raise PrivatePathViolationError(
            f"Airlocked capture path {resolved} must reside inside {captures_root}"
        ) from exc

    if not allow_dir_root and not rel.parts:
        raise PrivatePathViolationError(
            f"Airlocked capture path must target a file or subdirectory inside {captures_root}"
        )
    if ".." in rel.parts:
        raise PrivatePathViolationError(
            f"Airlocked capture path escaped {captures_root}: {resolved}"
        )

    if check_git_tracked and _is_git_tracked(root, resolved):
        raise PrivatePathViolationError(
            f"Tracked git path is forbidden by the privacy airlock: {resolved}"
        )

    return resolved


def compute_mosaic_grid(
    seat_count: int,
    *,
    tile_width: int = _DEFAULT_TILE_WIDTH,
    tile_height: int = _DEFAULT_TILE_HEIGHT,
) -> dict[str, Any]:
    """Compute a balanced 2D mosaic grid for an arbitrary number of seats."""
    n = int(seat_count)
    if n < 0:
        raise ValueError(f"seat_count must be >= 0, got {seat_count!r}")
    w = max(1, int(tile_width))
    h = max(1, int(tile_height))
    if n == 0:
        cols = 0
        rows = 0
    else:
        cols = math.ceil(math.sqrt(n))
        rows = math.ceil(n / cols)
    return {
        "seat_count": n,
        "cols": cols,
        "rows": rows,
        "tile_width": w,
        "tile_height": h,
        "canvas_width": cols * w,
        "canvas_height": rows * h,
    }


def probe_studio_mosaic_host(*, requested_seats: int | None = None) -> dict[str, Any]:
    """Probe live OS headroom for multi-pane studio mosaic observation."""
    mem_total, mem_avail = _detect_host_memory_bytes()
    cpu_count = os.cpu_count() or 1
    seat_capacity = compute_dynamic_seat_capacity(
        mem_available_bytes=mem_avail,
        cpu_count=cpu_count,
    )
    recommended = int(seat_capacity.get("recommended_seats", 0))
    req = int(requested_seats) if requested_seats is not None else len(DEFAULT_SEAT_APPS)
    within_headroom = req <= recommended if recommended > 0 else True
    host_cursor = get_host_cursor_pos()
    return {
        "schema_version": "1.0",
        "read_only": True,
        "airlock_root": ".ops/captures",
        "default_apps": list(DEFAULT_SEAT_APPS),
        "mem_total_bytes": int(mem_total),
        "mem_available_bytes": int(mem_avail),
        "cpu_count": int(cpu_count),
        "seat_capacity": seat_capacity,
        "recommended_seats": recommended,
        "requested_seats": req,
        "within_headroom": bool(within_headroom),
        "host_cursor_pos": list(host_cursor) if host_cursor is not None else None,
        "ready": True,
    }


def _compose_grid_png(
    pane_entries: Sequence[Mapping[str, Any]],
    grid: Mapping[str, Any],
) -> bytes | None:
    """Compose available RGB PNG pane captures into a single grid mosaic PNG."""
    decoded_by_idx: dict[int, tuple[int, int, bytearray]] = {}
    for idx, pane in enumerate(pane_entries):
        cap = pane.get("capture_path")
        if not cap:
            continue
        p = Path(str(cap))
        if not p.is_file():
            continue
        decoded = _decode_rgb_png(p.read_bytes())
        if decoded is not None:
            decoded_by_idx[idx] = decoded

    if not decoded_by_idx:
        return None

    cols = max(1, int(grid["cols"]))
    rows = max(1, int(grid["rows"]))
    tile_w = max(w for w, _, _ in decoded_by_idx.values())
    tile_h = max(h for _, h, _ in decoded_by_idx.values())
    canvas_w = cols * tile_w
    canvas_h = rows * tile_h
    canvas = bytearray([14, 18, 26] * (canvas_w * canvas_h))

    for idx, (pw, ph, rgb) in decoded_by_idx.items():
        row = idx // cols
        col = idx % cols
        x0 = col * tile_w
        y0 = row * tile_h
        copy_w = min(pw, tile_w)
        copy_h = min(ph, tile_h)
        for y in range(copy_h):
            src_start = y * pw * 3
            dst_start = ((y0 + y) * canvas_w + x0) * 3
            canvas[dst_start : dst_start + copy_w * 3] = rgb[src_start : src_start + copy_w * 3]

    return _encode_rgb_png(canvas_w, canvas_h, canvas)


def build_studio_mosaic_manifest(
    *,
    seats: Sequence[Mapping[str, Any]] | None = None,
    seat_count: int | None = None,
    base_display: int = 2,
    capture_dir: str | Path | None = None,
    output_path: str | Path | None = None,
    render_composite: bool = True,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Compose a read-only multi-pane studio mosaic manifest inside ``.ops/captures/``."""
    if base_display < 2:
        raise ValueError(f"base_display must be >= 2 for Desktop-1 isolation, got {base_display}")

    root = Path(_resolve_repo_root(repo_root)).resolve()
    resolved_capture_dir = validate_airlocked_capture_path(
        capture_dir if capture_dir is not None else DEFAULT_CAPTURE_DIR,
        repo_root=root,
        allow_dir_root=True,
    )
    resolved_output_path: Path | None = None
    if output_path is not None:
        resolved_output_path = validate_airlocked_capture_path(
            output_path,
            repo_root=root,
            allow_dir_root=False,
        )

    resolved_capture_dir.mkdir(parents=True, exist_ok=True)

    normalized_seats: list[dict[str, Any]] = []
    if seats is not None:
        for idx, raw_seat in enumerate(seats):
            seat_id = str(raw_seat.get("seat_id") or f"seat-{idx + 1}")
            app = str(raw_seat.get("app") or DEFAULT_SEAT_APPS[idx % len(DEFAULT_SEAT_APPS)])
            display = str(raw_seat.get("display") or f":{base_display + idx}")
            status = str(raw_seat.get("status") or "observing")
            cap_raw = raw_seat.get("capture_path")
            cap_resolved_str: str | None = None
            cap_sha256: str | None = None
            if cap_raw is not None and str(cap_raw).strip():
                cap_resolved = validate_airlocked_capture_path(
                    cap_raw,
                    repo_root=root,
                    allow_dir_root=False,
                )
                cap_resolved_str = str(cap_resolved)
                if cap_resolved.is_file():
                    cap_sha256 = _sha256_bytes(cap_resolved.read_bytes())
            normalized_seats.append(
                {
                    "seat_id": seat_id,
                    "app": app,
                    "display": display,
                    "status": status,
                    "capture_path": cap_resolved_str,
                    "capture_sha256": cap_sha256,
                }
            )
    else:
        count = len(DEFAULT_SEAT_APPS) if seat_count is None else int(seat_count)
        if count < 1:
            raise ValueError(f"seat_count must be >= 1, got {count}")
        for idx in range(count):
            app = DEFAULT_SEAT_APPS[idx % len(DEFAULT_SEAT_APPS)]
            normalized_seats.append(
                {
                    "seat_id": f"{app}-{idx + 1}",
                    "app": app,
                    "display": f":{base_display + idx}",
                    "status": "observing",
                    "capture_path": None,
                    "capture_sha256": None,
                }
            )

    grid = compute_mosaic_grid(len(normalized_seats))
    cols = max(1, int(grid["cols"])) if normalized_seats else 1
    tile_w = int(grid["tile_width"])
    tile_h = int(grid["tile_height"])

    panes: list[dict[str, Any]] = []
    for idx, seat in enumerate(normalized_seats):
        row = idx // cols
        col = idx % cols
        panes.append(
            {
                **seat,
                "pane_index": idx,
                "row": row,
                "col": col,
                "x": col * tile_w,
                "y": row * tile_h,
                "width": tile_w,
                "height": tile_h,
            }
        )

    run_id = f"studio-mosaic-{uuid.uuid4().hex[:12]}"
    composite_path_str: str | None = None
    composite_sha256: str | None = None
    if render_composite:
        composite_bytes = _compose_grid_png(panes, grid)
        if composite_bytes is not None:
            comp_path = validate_airlocked_capture_path(
                resolved_capture_dir / f"mosaic_preview_{run_id}.png",
                repo_root=root,
                allow_dir_root=False,
            )
            comp_path.write_bytes(composite_bytes)
            composite_path_str = str(comp_path)
            composite_sha256 = _sha256_bytes(composite_bytes)

    host_headroom = probe_studio_mosaic_host(requested_seats=len(panes))
    manifest_core: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": run_id,
        "generated_utc": _utc_now_iso(),
        "read_only": True,
        "airlock_verified": True,
        "capture_dir": str(resolved_capture_dir),
        "grid": grid,
        "panes": panes,
        "composite_png_path": composite_path_str,
        "composite_png_sha256": composite_sha256,
        "host_headroom": host_headroom,
    }
    manifest: dict[str, Any] = {
        **manifest_core,
        "manifest_sha256": _sha256_json(manifest_core),
    }

    target_output = (
        resolved_output_path
        if resolved_output_path is not None
        else validate_airlocked_capture_path(
            resolved_capture_dir / "mosaic_manifest.json",
            repo_root=root,
            allow_dir_root=False,
        )
    )
    target_output.parent.mkdir(parents=True, exist_ok=True)
    target_output.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    manifest["manifest_path"] = str(target_output)
    return manifest


def inspect_airlocked_artifacts(
    capture_dir: str | Path | None = None,
    *,
    output_path: str | Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Inspect all artifacts inside ``capture_dir`` and emit a privacy-verified JSON receipt."""
    root = Path(_resolve_repo_root(repo_root)).resolve()
    resolved_dir = validate_airlocked_capture_path(
        capture_dir if capture_dir is not None else DEFAULT_CAPTURE_DIR,
        repo_root=root,
        allow_dir_root=True,
    )
    resolved_output: Path | None = None
    if output_path is not None:
        resolved_output = validate_airlocked_capture_path(
            output_path,
            repo_root=root,
            allow_dir_root=False,
        )

    captures_root = (root / ".ops" / "captures").resolve(strict=False)
    artifacts: list[dict[str, Any]] = []
    violations: list[dict[str, str]] = []

    if resolved_dir.exists():
        for dirpath, dirnames, filenames in os.walk(resolved_dir, followlinks=False):
            current = Path(dirpath)
            # Check subdirectories for symlinks/reparse points before descending.
            safe_subdirs: list[str] = []
            for dname in sorted(dirnames):
                sub = current / dname
                if _is_reparse_or_symlink(sub):
                    violations.append(
                        {"path": str(sub), "reason": "symlink_or_reparse_point"}
                    )
                else:
                    safe_subdirs.append(dname)
            dirnames[:] = safe_subdirs

            for fname in sorted(filenames):
                fpath = current / fname
                try:
                    validated = validate_airlocked_capture_path(
                        fpath,
                        repo_root=root,
                        allow_dir_root=False,
                        check_git_tracked=True,
                    )
                except PrivatePathViolationError as exc:
                    violations.append({"path": str(fpath), "reason": str(exc)})
                    continue

                data = validated.read_bytes()
                artifacts.append(
                    {
                        "name": validated.name,
                        "relative_path": validated.relative_to(captures_root).as_posix(),
                        "size_bytes": len(data),
                        "sha256": _sha256_bytes(data),
                        "suffix": validated.suffix.lower(),
                        "airlock_verified": True,
                    }
                )

    run_id = f"studio-inspect-{uuid.uuid4().hex[:12]}"
    passed = len(violations) == 0
    receipt_core: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": run_id,
        "inspected_utc": _utc_now_iso(),
        "read_only": True,
        "capture_dir": str(resolved_dir),
        "airlock_audit": {
            "passed": passed,
            "checked_count": len(artifacts) + len(violations),
            "verified_count": len(artifacts),
            "violation_count": len(violations),
            "violations": violations,
        },
        "artifacts": artifacts,
        "passed": passed,
    }
    receipt: dict[str, Any] = {
        **receipt_core,
        "receipt_sha256": _sha256_json(receipt_core),
    }

    if resolved_output is not None:
        resolved_output.parent.mkdir(parents=True, exist_ok=True)
        resolved_output.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
        receipt["receipt_path"] = str(resolved_output)

    return receipt
