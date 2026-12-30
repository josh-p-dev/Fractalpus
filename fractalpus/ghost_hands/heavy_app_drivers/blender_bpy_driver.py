"""Blender bpy driver with beat-locked keyframe math and loopback JSON-RPC.

Pure standard library implementation with loopback-only guards (GATE-08) and
non-intrusive Windows subprocess flags (GATE-10).
"""

from __future__ import annotations

import glob
import json
import shutil
import socket
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

WINDOWS_CREATE_NO_WINDOW = 0x08000000

_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def beat_ms_to_frame(t_beat_ms: float, fps: float = 60.0) -> int:
    """Convert a beat timestamp in milliseconds to the nearest integer frame.

    At 60 fps, rounding to the nearest frame guarantees <= 8.34 ms sync error.
    """
    fps_val = float(fps)
    if fps_val <= 0:
        raise ValueError(f"fps must be positive, got {fps!r}")
    return round(float(t_beat_ms) * fps_val / 1000.0)


def beat_sync_error_ms(t_beat_ms: float, frame: int, fps: float = 60.0) -> float:
    """Return absolute synchronization error in milliseconds between frame and beat."""
    fps_val = float(fps)
    if fps_val <= 0:
        raise ValueError(f"fps must be positive, got {fps!r}")
    return abs(frame * 1000.0 / fps_val - float(t_beat_ms))


def generate_bpy_scene_script(
    scene_name: str = "FractalpusBeatScene",
    fps: float = 60.0,
    beat_timestamps_ms: Sequence[float] = (0.0, 500.0, 1000.0),
    resolution: tuple[int, int] = (1920, 1080),
    output_mp4: str | None = None,
    camera_keyframes: Sequence[dict[str, Any]] | None = None,
) -> str:
    """Generate a valid Blender ``bpy`` Python script with beat-locked keyframes."""
    fps_val = float(fps)
    if fps_val <= 0:
        raise ValueError(f"fps must be positive, got {fps!r}")
    res_x, res_y = int(resolution[0]), int(resolution[1])
    if res_x <= 0 or res_y <= 0:
        raise ValueError(f"resolution must be positive, got {resolution!r}")

    beat_frames = [
        {
            "t_beat_ms": float(t),
            "frame": beat_ms_to_frame(t, fps=fps_val),
        }
        for t in beat_timestamps_ms
    ]
    end_frame = max((item["frame"] for item in beat_frames), default=1)
    end_frame = max(end_frame, 1)

    cam_keys = list(camera_keyframes) if camera_keyframes is not None else [
        {
            "frame": item["frame"],
            "location": [0.0, -6.0, 2.5 + 0.15 * (idx % 2)],
        }
        for idx, item in enumerate(beat_frames)
    ]

    lines = [
        "import bpy",
        "",
        f"scene_name = {scene_name!r}",
        "scene = bpy.data.scenes.get(scene_name) or bpy.data.scenes.new(scene_name)",
        "bpy.context.window.scene = scene",
        "",
        f"scene.render.fps = {round(fps_val)}",
        f"scene.render.resolution_x = {res_x}",
        f"scene.render.resolution_y = {res_y}",
        "scene.frame_start = 1",
        f"scene.frame_end = {end_frame}",
        "",
        "# Camera setup",
        "cam_data = bpy.data.cameras.get('FractalpusCam') or bpy.data.cameras.new('FractalpusCam')",
        "cam_obj = bpy.data.objects.get('FractalpusCam') or bpy.data.objects.new('FractalpusCam', cam_data)",
        "if cam_obj.name not in scene.collection.objects:",
        "    scene.collection.objects.link(cam_obj)",
        "scene.camera = cam_obj",
        "",
        "# Key light setup",
        "light_data = bpy.data.lights.get('FractalpusKeyLight') or bpy.data.lights.new('FractalpusKeyLight', type='AREA')",
        "light_data.energy = 1000.0",
        "light_obj = bpy.data.objects.get('FractalpusKeyLight') or bpy.data.objects.new('FractalpusKeyLight', light_data)",
        "light_obj.location = (4.0, -4.0, 6.0)",
        "if light_obj.name not in scene.collection.objects:",
        "    scene.collection.objects.link(light_obj)",
        "",
        "# Beat-locked camera keyframes",
        f"camera_keyframes = {cam_keys!r}",
        "for kf in camera_keyframes:",
        "    frame = int(kf['frame'])",
        "    loc = kf.get('location', [0.0, -6.0, 2.5])",
        "    cam_obj.location = tuple(loc)",
        "    cam_obj.keyframe_insert(data_path='location', frame=frame)",
        "",
        "# Beat-locked marker events",
        f"beat_frames = {beat_frames!r}",
        "for bf in beat_frames:",
        "    marker_name = f\"beat_{int(bf['frame'])}\"",
        "    scene.timeline_markers.new(marker_name, frame=int(bf['frame']))",
    ]

    if output_mp4 is not None:
        lines.extend(
            [
                "",
                "# Video output configuration",
                "scene.render.image_settings.file_format = 'FFMPEG'",
                "scene.render.ffmpeg.format = 'MPEG4'",
                "scene.render.ffmpeg.codec = 'H264'",
                f"scene.render.filepath = {str(output_mp4)!r}",
            ]
        )

    lines.append("")
    return "\n".join(lines)


class BlenderBpyDriver:
    """Loopback JSON-RPC client and beat-locked script builder for Blender."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 9876,
        timeout_sec: float = 5.0,
    ) -> None:
        if host not in _ALLOWED_LOOPBACK_HOSTS:
            raise ValueError(
                f"BlenderBpyDriver only allows loopback hosts {sorted(_ALLOWED_LOOPBACK_HOSTS)}, got {host!r}"
            )
        if not (1 <= int(port) <= 65535):
            raise ValueError(f"port must be in 1..65535, got {port!r}")
        if float(timeout_sec) <= 0:
            raise ValueError(f"timeout_sec must be positive, got {timeout_sec!r}")
        self.host = host
        self.port = int(port)
        self.timeout_sec = float(timeout_sec)

    def send_json_rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send a single JSON-RPC 2.0 request over a loopback TCP socket."""
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params if params is not None else {},
        }
        raw = json.dumps(payload).encode("utf-8") + b"\n"
        with socket.create_connection((self.host, self.port), timeout=self.timeout_sec) as sock:
            sock.settimeout(self.timeout_sec)
            sock.sendall(raw)
            chunks: list[bytes] = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
        if not chunks:
            return {"ok": False, "error": "empty_response"}
        line = b"".join(chunks).split(b"\n", 1)[0]
        return json.loads(line.decode("utf-8"))

    def build_beat_keyframes(
        self,
        beat_timestamps_ms: Sequence[float],
        fps: float = 60.0,
    ) -> list[dict[str, Any]]:
        """Build beat-locked keyframe descriptors with frame and sync error."""
        result: list[dict[str, Any]] = []
        for t_ms in beat_timestamps_ms:
            t_val = float(t_ms)
            frame = beat_ms_to_frame(t_val, fps=fps)
            err = beat_sync_error_ms(t_val, frame, fps=fps)
            result.append(
                {
                    "t_beat_ms": t_val,
                    "frame": frame,
                    "sync_error_ms": err,
                }
            )
        return result

    def generate_script(
        self,
        scene_name: str = "FractalpusBeatScene",
        fps: float = 60.0,
        beat_timestamps_ms: Sequence[float] = (0.0, 500.0, 1000.0),
        resolution: tuple[int, int] = (1920, 1080),
        output_mp4: str | None = None,
        camera_keyframes: Sequence[dict[str, Any]] | None = None,
    ) -> str:
        """Delegate to :func:`generate_bpy_scene_script`."""
        return generate_bpy_scene_script(
            scene_name=scene_name,
            fps=fps,
            beat_timestamps_ms=beat_timestamps_ms,
            resolution=resolution,
            output_mp4=output_mp4,
            camera_keyframes=camera_keyframes,
        )


def probe_blender_capability() -> dict[str, Any]:
    """Probe local Blender availability without stealing window focus."""
    binary = shutil.which("blender")
    if binary is None and sys.platform == "win32":
        matches = sorted(
            glob.glob("C:/Program Files/Blender Foundation/Blender*/blender.exe"),
            reverse=True,
        )
        if matches:
            binary = str(Path(matches[0]))

    version: str | None = None
    installed = binary is not None
    if binary is not None:
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "timeout": 10,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = WINDOWS_CREATE_NO_WINDOW
        try:
            proc = subprocess.run([binary, "--version"], check=False, **kwargs)
            if proc.returncode == 0 and proc.stdout:
                version = proc.stdout.splitlines()[0].strip()
        except (OSError, subprocess.SubprocessError):
            installed = False
            binary = None

    return {
        "driver": "blender",
        "installed": installed,
        "binary_path": binary,
        "version": version,
        "mode": "live_os_app" if installed else "protocol_loopback_only",
    }
