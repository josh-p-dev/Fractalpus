"""Hybrid Browser + Native Desktop Proof-Bundle Demo Crucible.

Drives a real isolated Chromium/Edge browser via CDP across two tabs on a local
HTTP app, captures the browser HWND before and after via ``ghost-hands-cli``
(with strict timeout and Win32 ``PrintWindow`` fallback), launches a stateless
native Tkinter desktop editor subprocess (never ``notepad.exe``), writes the
extracted payload into the native window and reads it back, captures the native
HWND before and after, verifies interior pixel deltas on both windows, checks
hosted Jev visual verification when configured, compiles a ``smartscript.v2``
JSON artifact via ``fractalpus.smartscripts.compiler``, and writes a watchable
``index.html`` viewer plus ``receipt.json`` strictly inside ``.ops/captures``.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import html
import http.server
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zlib
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.cdp_channel import find_chromium_executable

__all__ = [
    "HybridDemoConfig",
    "capture_hwnd_png",
    "compute_interior_pixel_delta",
    "discover_installed_apps_and_bridges",
    "resolve_ghost_hands_cli",
    "run_hybrid_browser_desktop_demo",
    "validate_proof_bundle_dir",
]

PW_RENDERFULLCONTENT = 0x00000002
BI_RGB = 0
DIB_RGB_COLORS = 0
SRCCOPY = 0x00CC0020


@dataclass
class HybridDemoConfig:
    """Configuration for the hybrid browser + native desktop proof bundle."""

    repo_root: Path = Path(".")
    output_dir: Path | None = None
    capture_timeout_sec: float = 5.5
    browser_timeout_sec: float = 20.0
    run_jev_check: bool = True
    cli_binary: Path | None = None
    goal: str = ""


def discover_installed_apps_and_bridges() -> dict[str, Any]:
    """Dynamically discover installed browsers, creative/media apps, and bridges.

    Uses ``PATH`` and standard environment-driven install directories without
    hardcoding any username or coupling to a single application.
    """
    prog_files = [
        p
        for p in (
            os.environ.get("ProgramFiles", "").strip(),
            os.environ.get("ProgramFiles(x86)", "").strip(),
            os.environ.get("LOCALAPPDATA", "").strip(),
        )
        if p
    ]

    def _find_any(binaries: tuple[str, ...], rel_paths: tuple[str, ...] = ()) -> str | None:
        for b in binaries:
            hit = shutil.which(b)
            if hit:
                return str(Path(hit).resolve())
        for base in prog_files:
            for rel in rel_paths:
                candidate = Path(base) / rel
                if candidate.is_file():
                    return str(candidate.resolve())
        return None

    chromium = find_chromium_executable()
    browsers = {
        "cdp_default": chromium,
        "chrome": _find_any(("chrome", "google-chrome"), ("Google/Chrome/Application/chrome.exe",)),
        "edge": _find_any(("msedge",), ("Microsoft/Edge/Application/msedge.exe",)),
        "brave": _find_any(("brave", "brave-browser"), ("BraveSoftware/Brave-Browser/Application/brave.exe",)),
        "chromium": _find_any(("chromium", "chromium-browser")),
    }
    creative_media = {
        "ffmpeg": _find_any(("ffmpeg",)),
    }
    dev_shell = {
        "vscode": _find_any(("code",), ("Programs/Microsoft VS Code/Code.exe",)),
        "powershell": _find_any(("pwsh", "powershell")),
        "python": sys.executable,
    }
    return {
        "browsers": {k: v for k, v in browsers.items() if v},
        "creative_media": {k: v for k, v in creative_media.items() if v},
        "dev_shell": {k: v for k, v in dev_shell.items() if v},
        "bridges": {
            "cdp_available": bool(chromium),
            "win32_printwindow_available": sys.platform == "win32",
            "tkinter_available": True,
        },
    }


def validate_proof_bundle_dir(repo_root: Path, output_dir: Path | None = None) -> Path:
    """Enforce that the proof bundle directory lives strictly inside ``.ops/captures``."""
    root = Path(repo_root).resolve()
    captures_root = (root / ".ops" / "captures").resolve()
    if output_dir is None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = (captures_root / f"hybrid-demo-{stamp}").resolve()
    else:
        raw = Path(output_dir)
        target = raw.resolve() if raw.is_absolute() else (root / raw).resolve()

    try:
        target.relative_to(captures_root)
    except ValueError as exc:
        raise ValueError(
            f"Proof bundle output_dir {target} escapes required captures root {captures_root}"
        ) from exc

    target.mkdir(parents=True, exist_ok=True)
    return target


def resolve_ghost_hands_cli(repo_root: Path, explicit: Path | None = None) -> Path | None:
    """Locate ``ghost-hands-cli`` without any hardcoded user paths."""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(Path(explicit))

    env_cli = os.environ.get("FRACTALPUS_GHOST_HANDS_CLI", "").strip()
    if env_cli:
        candidates.append(Path(env_cli))

    root = Path(repo_root).resolve()
    candidates.append(root / "crates" / "fractalpus-ghost-hands" / "target" / "release" / "ghost-hands-cli.exe")
    candidates.append(root / "crates" / "fractalpus-ghost-hands" / "target" / "debug" / "ghost-hands-cli.exe")

    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        candidates.append(Path(local_appdata) / "fractalpus" / "bin" / "ghost-hands-cli.exe")

    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()

    which_hit = shutil.which("ghost-hands-cli")
    if which_hit:
        return Path(which_hit).resolve()
    return None


def _encode_png_rgba(width: int, height: int, rgba: bytes) -> bytes:
    """Pure-Python PNG encoder for raw RGBA bytes (top-to-bottom)."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    stride = width * 4
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type 0 (None)
        raw.extend(rgba[y * stride : (y + 1) * stride])

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _decode_png_rgba(path: Path) -> tuple[int, int, bytes]:
    """Decode a PNG file to ``(width, height, rgba_bytes)`` using Pillow or pure Python."""
    try:
        from PIL import Image  # type: ignore

        with Image.open(path) as img:
            conv = img.convert("RGBA")
            return conv.width, conv.height, conv.tobytes()
    except (ImportError, OSError, ValueError):
        pass  # Fall back to stdlib PNG decoder

    data = path.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError(f"Not a valid PNG file: {path}")

    pos = 8
    width = 0
    height = 0
    bit_depth = 0
    color_type = 0
    idat_parts: list[bytes] = []
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type = struct.unpack(">IIBB", chunk[:10])
        elif ctype == b"IDAT":
            idat_parts.append(chunk)
        elif ctype == b"IEND":
            break

    if bit_depth != 8 or color_type not in (2, 6) or width <= 0 or height <= 0:
        raise ValueError(f"Unsupported PNG format in {path}: {width}x{height} bd={bit_depth} ct={color_type}")

    bpp = 4 if color_type == 6 else 3
    stride = width * bpp
    raw = zlib.decompress(b"".join(idat_parts))

    def _paeth(a: int, b: int, c: int) -> int:
        p = a + b - c
        pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
        if pa <= pb and pa <= pc:
            return a
        if pb <= pc:
            return b
        return c

    recon = bytearray(height * stride)
    in_pos = 0
    for y in range(height):
        ftype = raw[in_pos]
        in_pos += 1
        row_start = y * stride
        prev_start = (y - 1) * stride
        for x in range(stride):
            val = raw[in_pos]
            in_pos += 1
            left = recon[row_start + x - bpp] if x >= bpp else 0
            up = recon[prev_start + x] if y > 0 else 0
            up_left = recon[prev_start + x - bpp] if (y > 0 and x >= bpp) else 0
            if ftype == 0:
                out_v = val
            elif ftype == 1:
                out_v = (val + left) & 0xFF
            elif ftype == 2:
                out_v = (val + up) & 0xFF
            elif ftype == 3:
                out_v = (val + ((left + up) >> 1)) & 0xFF
            elif ftype == 4:
                out_v = (val + _paeth(left, up, up_left)) & 0xFF
            else:
                raise ValueError(f"Unsupported PNG filter {ftype}")
            recon[row_start + x] = out_v

    if bpp == 4:
        return width, height, bytes(recon)

    rgba = bytearray(width * height * 4)
    j = 0
    for i in range(0, len(recon), 3):
        rgba[j] = recon[i]
        rgba[j + 1] = recon[i + 1]
        rgba[j + 2] = recon[i + 2]
        rgba[j + 3] = 255
        j += 4
    return width, height, bytes(rgba)


def _is_image_non_blank(path: Path) -> bool:
    """Return True if the PNG exists and has non-uniform pixel content."""
    if not path.is_file() or path.stat().st_size < 64:
        return False
    try:
        width, height, rgba = _decode_png_rgba(path)
    except (OSError, ValueError, struct.error, zlib.error):
        return False
    if width <= 0 or height <= 0 or len(rgba) < 16:
        return False
    first = rgba[:4]
    step = max(4, (len(rgba) // 4 // 256) * 4)
    for idx in range(0, len(rgba) - 3, step):
        if rgba[idx : idx + 4] != first:
            return True
    return False


def _print_window_capture(hwnd: int, out_path: Path) -> dict[str, Any]:
    """Capture a single Win32 HWND using ``PrintWindow`` (never full-screen desktop)."""
    if sys.platform != "win32":
        raise RuntimeError("PrintWindow capture is only supported on Windows")

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32

    rect = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        raise RuntimeError(f"GetWindowRect failed for hwnd={hwnd}")
    width = max(1, rect.right - rect.left)
    height = max(1, rect.bottom - rect.top)

    hwnd_dc = user32.GetWindowDC(wintypes.HWND(hwnd))
    if not hwnd_dc:
        raise RuntimeError(f"GetWindowDC failed for hwnd={hwnd}")

    mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
    old_obj = gdi32.SelectObject(mem_dc, bmp)
    try:
        ok = user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, PW_RENDERFULLCONTENT)
        if not ok:
            ok = user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, 0)
        if not ok:
            gdi32.BitBlt(mem_dc, 0, 0, width, height, hwnd_dc, 0, 0, SRCCOPY)

        class _BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = width
        bmi.biHeight = -height  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = BI_RGB

        buf_size = width * height * 4
        buf = ctypes.create_string_buffer(buf_size)
        scanlines = gdi32.GetDIBits(
            mem_dc, bmp, 0, height, buf, ctypes.byref(bmi), DIB_RGB_COLORS
        )
        if scanlines == 0:
            raise RuntimeError(f"GetDIBits failed for hwnd={hwnd}")

        bgra = bytearray(buf.raw)
        # Convert BGRA -> RGBA and force opaque alpha for window pixels
        rgba = bytearray(len(bgra))
        rgba[0::4] = bgra[2::4]
        rgba[1::4] = bgra[1::4]
        rgba[2::4] = bgra[0::4]
        rgba[3::4] = b"\xff" * (len(bgra) // 4)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(_encode_png_rgba(width, height, bytes(rgba)))
        return {
            "ok": True,
            "backend": "win32_printwindow",
            "hwnd": int(hwnd),
            "path": str(out_path),
            "width": width,
            "height": height,
            "non_blank": _is_image_non_blank(out_path),
        }
    finally:
        gdi32.SelectObject(mem_dc, old_obj)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(wintypes.HWND(hwnd), hwnd_dc)


def capture_hwnd_png(
    hwnd: int,
    out_path: Path,
    *,
    cli_path: Path | None = None,
    timeout_sec: float = 5.5,
) -> dict[str, Any]:
    """Capture a single HWND to PNG via ``ghost-hands-cli`` with ``PrintWindow`` fallback."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    cli_error: str | None = None

    if cli_path is not None and Path(cli_path).is_file():
        cmd = [
            str(cli_path),
            "capture",
            "--hwnd",
            str(int(hwnd)),
            "--output",
            str(out),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=float(timeout_sec),
                check=False,
                creationflags=(subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0),
            )
            if proc.returncode == 0 and _is_image_non_blank(out):
                w, h, _ = _decode_png_rgba(out)
                return {
                    "ok": True,
                    "backend": "ghost_hands_cli",
                    "hwnd": int(hwnd),
                    "path": str(out),
                    "width": w,
                    "height": h,
                    "non_blank": True,
                    "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
                }
            cli_error = f"rc={proc.returncode} stderr={proc.stderr.strip()[:240]}"
        except subprocess.TimeoutExpired:
            cli_error = f"timeout after {timeout_sec}s"
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            cli_error = f"{type(exc).__name__}: {exc}"

    result = _capture_hwnd_print_window(int(hwnd), out)
    result["elapsed_ms"] = round((time.monotonic() - started) * 1000.0, 2)
    if cli_error:
        result["cli_fallback_reason"] = cli_error
    return result


_capture_hwnd_print_window = _print_window_capture


def compute_interior_pixel_delta(
    before_png: Path,
    after_png: Path,
    *,
    crop_margins: tuple[float, float, float, float] = (0.12, 0.05, 0.08, 0.05),
) -> dict[str, Any]:
    """Compare the interior cropped region of two PNG captures."""
    w1, h1, rgba1 = _decode_png_rgba(Path(before_png))
    w2, h2, rgba2 = _decode_png_rgba(Path(after_png))
    w = min(w1, w2)
    h = min(h1, h2)
    top_m, right_m, bottom_m, left_m = crop_margins
    y0 = max(0, min(h - 1, round(h * top_m)))
    y1 = max(y0 + 1, min(h, h - round(h * bottom_m)))
    x0 = max(0, min(w - 1, round(w * left_m)))
    x1 = max(x0 + 1, min(w, w - round(w * right_m)))

    changed = 0
    total = 0
    first_after: tuple[int, int, int] | None = None
    non_blank_after = False
    for y in range(y0, y1):
        row1 = y * w1 * 4
        row2 = y * w2 * 4
        for x in range(x0, x1):
            i1 = row1 + x * 4
            i2 = row2 + x * 4
            r1, g1, b1 = rgba1[i1], rgba1[i1 + 1], rgba1[i1 + 2]
            r2, g2, b2 = rgba2[i2], rgba2[i2 + 1], rgba2[i2 + 2]
            if first_after is None:
                first_after = (r2, g2, b2)
            elif not non_blank_after and (r2, g2, b2) != first_after:
                non_blank_after = True
            if abs(r1 - r2) + abs(g1 - g2) + abs(b1 - b2) > 12:
                changed += 1
            total += 1

    delta_ratio = (changed / total) if total > 0 else 0.0
    return {
        "changed_pixels": changed,
        "total_interior_pixels": total,
        "delta_ratio": round(delta_ratio, 6),
        "non_blank_after": non_blank_after,
        "passed": bool(changed > 0 and non_blank_after),
        "crop_box": [x0, y0, x1, y1],
    }


def _find_window_hwnd_by_pid(pid: int, title_substring: str = "", timeout_sec: float = 10.0) -> int:
    """Find a visible top-level Win32 HWND belonging to *pid*."""
    if sys.platform != "win32":
        return 0
    user32 = ctypes.windll.user32
    found: list[int] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        win_pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
        if int(win_pid.value) != int(pid):
            return True
        if title_substring:
            length = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if title_substring.lower() not in buf.value.lower():
                return True
        found.append(int(hwnd))
        return False

    cb = WNDENUMPROC(_cb)
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        found.clear()
        user32.EnumWindows(cb, 0)
        if found:
            return found[0]
        time.sleep(0.15)
    return 0


class _MinimalCDPClient:
    """Minimal RFC-6455 WebSocket CDP client over stdlib sockets."""

    def __init__(self, ws_url: str, timeout_sec: float = 15.0) -> None:
        assert ws_url.startswith("ws://"), f"Unsupported WS URL: {ws_url}"
        rest = ws_url[5:]
        host_port, path = rest.split("/", 1)
        host, port_s = host_port.split(":", 1)
        self._sock = socket.create_connection((host, int(port_s)), timeout=timeout_sec)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {host_port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket handshake closed early")
            buf += chunk
        self._extra = buf.split(b"\r\n\r\n", 1)[1]
        self._next_id = 1

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        if self._extra:
            take = min(n, len(self._extra))
            out.extend(self._extra[:take])
            self._extra = self._extra[take:]
        while len(out) < n:
            chunk = self._sock.recv(n - len(out))
            if not chunk:
                raise RuntimeError("CDP WebSocket closed unexpectedly")
            out.extend(chunk)
        return bytes(out)

    def _recv_frame(self) -> str:
        while True:
            b0, b1 = self._recv_exact(2)
            opcode = b0 & 0x0F
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._recv_exact(8))[0]
            payload = self._recv_exact(length)
            if opcode == 0x8:
                raise RuntimeError("CDP WebSocket close frame received")
            if opcode == 0x9:
                # pong
                continue
            if opcode == 0x1:
                return payload.decode("utf-8", errors="replace")

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        cid = self._next_id
        self._next_id += 1
        body = json.dumps({"id": cid, "method": method, "params": params or {}}).encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(body)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack(">H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack(">Q", length))
        header.extend(mask)
        masked = bytes(body[i] ^ mask[i % 4] for i in range(length))
        self._sock.sendall(bytes(header) + masked)
        while True:
            msg = json.loads(self._recv_frame())
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {})

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            return


_ORDERS_HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Fractalpus Orders Demo</title>
  <style>
    body { font-family: Segoe UI, sans-serif; margin: 28px; background: #0f172a; color: #e2e8f0; }
    .card { background: #1e293b; border: 2px solid #38bdf8; border-radius: 12px; padding: 24px; }
    button { background: #0284c7; color: #fff; border: 0; border-radius: 8px; padding: 14px 22px; font-size: 16px; cursor: pointer; }
    #status { margin-top: 18px; font-size: 20px; font-weight: bold; color: #4ade80; }
  </style>
</head>
<body>
  <div class="card">
    <h1>Orders Workspace (Tab 1)</h1>
    <p>Select an order to export to the native desktop editor.</p>
    <button id="select-order" onclick="document.getElementById('status').textContent='SELECTED: ORD-4717 | TOTAL: $420.50 | STATUS: READY'">Select Order ORD-4717</button>
    <div id="status">WAITING_FOR_SELECTION</div>
  </div>
</body>
</html>
"""

_EXPORT_HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Fractalpus Export Demo</title>
  <style>
    body { font-family: Segoe UI, sans-serif; margin: 28px; background: #111827; color: #f9fafb; }
    .panel { background: #064e3b; border: 3px solid #34d399; border-radius: 12px; padding: 24px; }
    pre { font-size: 18px; background: #022c22; padding: 16px; border-radius: 8px; color: #a7f3d0; }
  </style>
</head>
<body>
  <div class="panel">
    <h1>Export Payload (Tab 2)</h1>
    <pre id="payload">{"order_id":"ORD-4717","total_usd":420.50,"route":"hybrid_browser_desktop","verified":true}</pre>
  </div>
</body>
</html>
"""


def _start_local_demo_server() -> tuple[http.server.ThreadingHTTPServer, str]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/export"):
                body = _EXPORT_HTML.encode("utf-8")
            else:
                body = _ORDERS_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


_TK_EDITOR_SCRIPT = r"""
import ctypes, json, os, sys, time
import tkinter as tk
from pathlib import Path

state_dir = Path(sys.argv[1])
ready_file = state_dir / "ready.json"
cmd_file = state_dir / "write.txt"
readback_file = state_dir / "readback.txt"
stop_file = state_dir / "stop.flag"

root = tk.Tk()
root.title("Fractalpus Hybrid Native Editor")
root.geometry("760x420+80+80")
root.configure(bg="#0f172a")

lbl = tk.Label(root, text="Native Desktop Editor (Stateless Tkinter)", font=("Segoe UI", 14, "bold"), bg="#0f172a", fg="#38bdf8")
lbl.pack(fill="x", padx=12, pady=(10, 4))

txt = tk.Text(root, font=("Consolas", 13), bg="#1e293b", fg="#f8fafc", insertbackground="#38bdf8", wrap="word")
txt.pack(expand=True, fill="both", padx=12, pady=12)
root.update()

hwnd = root.winfo_id()
try:
    parent = ctypes.windll.user32.GetParent(hwnd)
    if parent:
        hwnd = parent
except Exception:
    pass

ready_file.write_text(json.dumps({"hwnd": int(hwnd), "pid": os.getpid()}), encoding="utf-8")

written = False
def poll():
    global written
    if stop_file.exists():
        root.destroy()
        return
    if not written and cmd_file.exists():
        payload = cmd_file.read_text(encoding="utf-8")
        txt.delete("1.0", "end")
        txt.insert("1.0", payload)
        txt.configure(bg="#064e3b", fg="#a7f3d0")
        root.update()
        readback_file.write_text(txt.get("1.0", "end-1c"), encoding="utf-8")
        written = True
    root.after(80, poll)

root.after(80, poll)
root.mainloop()
"""


def _compile_demo_smartscript(bundle_dir: Path, payload: str, receipt_meta: dict[str, Any]) -> Path:
    """Compile a valid ``smartscript.v2`` JSON artifact using public compiler APIs."""
    from fractalpus.smartscripts.compiler import SmartScriptCompiler, SmartScriptStep

    steps = [
        SmartScriptStep(
            step_index=0,
            step_kind="browser",
            modality="cdp",
            action="browser.navigate",
            params={"url": "/orders"},
        ),
        SmartScriptStep(
            step_index=1,
            step_kind="browser",
            modality="cdp",
            action="browser.click",
            params={"selector": "#select-order"},
        ),
        SmartScriptStep(
            step_index=2,
            step_kind="browser",
            modality="cdp",
            action="browser.extract",
            params={"url": "/export", "selector": "#payload"},
        ),
        SmartScriptStep(
            step_index=3,
            step_kind="desktop",
            modality="native_win32",
            action="desktop.write_and_verify",
            params={
                "target": "tk_stateless_editor",
                "payload_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
            },
        ),
    ]
    compiler_name = SmartScriptCompiler.__name__
    artifact = {
        "schema": "smartscript.v2",
        "name": "hybrid_browser_desktop_demo",
        "compiler": compiler_name,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "steps": [s.to_dict() for s in steps],
        "verification": {
            "browser_delta_passed": receipt_meta["browser_delta"]["passed"],
            "desktop_delta_passed": receipt_meta["desktop_delta"]["passed"],
        },
    }
    out_path = bundle_dir / "workflow.smartscript.json"
    out_path.write_text(json.dumps(artifact, indent=2) + "\n", encoding="utf-8")
    return out_path


def _write_html_viewer(bundle_dir: Path, receipt: dict[str, Any]) -> Path:
    """Write a self-contained watchable ``index.html`` proof bundle viewer."""
    payload_esc = html.escape(str(receipt.get("extracted_payload", "")))
    readback_esc = html.escape(str(receipt.get("desktop_readback", "")))
    b_delta = receipt["browser_delta"]["delta_ratio"]
    d_delta = receipt["desktop_delta"]["delta_ratio"]
    doc = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Fractalpus Hybrid Proof Bundle</title>
  <style>
    body {{ font-family: Segoe UI, sans-serif; background: #0f172a; color: #e2e8f0; margin: 24px; }}
    .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }}
    .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 14px; }}
    img {{ width: 100%; border-radius: 6px; border: 1px solid #475569; }}
    pre {{ background: #020617; padding: 12px; border-radius: 6px; overflow-x: auto; }}
  </style>
</head>
<body>
  <h1>Hybrid Browser + Native Desktop Proof Bundle</h1>
  <p>Live Verified: <strong>{receipt.get("live_verified")}</strong> |
     Browser Delta: <strong>{b_delta}</strong> |
     Desktop Delta: <strong>{d_delta}</strong> |
     Hosted Jev Available: <strong>{receipt.get("hosted_jev_available")}</strong></p>
  <div class="grid">
    <div class="card"><h3>Browser Before</h3><img src="browser_before.png" alt="browser before"></div>
    <div class="card"><h3>Browser After</h3><img src="browser_after.png" alt="browser after"></div>
    <div class="card"><h3>Native Desktop Before</h3><img src="desktop_before.png" alt="desktop before"></div>
    <div class="card"><h3>Native Desktop After</h3><img src="desktop_after.png" alt="desktop after"></div>
  </div>
  <div class="card" style="margin-top:18px;">
    <h3>Extracted Browser Payload</h3><pre>{payload_esc}</pre>
    <h3>Native Desktop Readback</h3><pre>{readback_esc}</pre>
    <p><a href="workflow.smartscript.json" style="color:#38bdf8;">workflow.smartscript.json</a> |
       <a href="receipt.json" style="color:#38bdf8;">receipt.json</a></p>
  </div>
</body>
</html>
"""
    viewer_path = bundle_dir / "index.html"
    viewer_path.write_text(doc, encoding="utf-8")
    return viewer_path


def _check_hosted_jev(before_png: Path, after_png: Path, enabled: bool) -> dict[str, Any]:
    """Run live ``JevVisualEffectVerifier`` if enabled and API key is present."""
    if not enabled:
        return {"hosted_jev_available": False, "checked": False, "reason": "disabled_by_config"}
    api_key = os.environ.get("JEV_API_KEY", "").strip() or os.environ.get("TYPESAFE_API_KEY", "").strip()
    if not api_key:
        return {"hosted_jev_available": False, "checked": False, "reason": "no_jev_api_key_configured"}
    try:
        from fractalpus.ghost_hands.jev_verifier import JevVisualEffectVerifier

        verifier = JevVisualEffectVerifier()
        verdict = verifier.verify(before_png, after_png)
        return {"hosted_jev_available": True, "checked": True, "verdict": str(verdict)}
    except Exception as exc:  # noqa: BLE001 â€” optional hosted Jev check must fail closed
        return {"hosted_jev_available": False, "checked": False, "reason": f"{type(exc).__name__}: {exc}"}


def run_hybrid_browser_desktop_demo(config: HybridDemoConfig | None = None) -> dict[str, Any]:
    """Run the end-to-end hybrid browser + native desktop proof bundle demo."""
    cfg = config or HybridDemoConfig()
    repo_root = Path(cfg.repo_root).resolve()
    bundle_dir = validate_proof_bundle_dir(repo_root, cfg.output_dir)
    cli_path = resolve_ghost_hands_cli(repo_root, cfg.cli_binary)

    started = time.monotonic()
    server, base_url = _start_local_demo_server()
    temp_dir = Path(tempfile.mkdtemp(prefix="fractalpus_hybrid_demo_"))
    user_data_dir = temp_dir / "browser_profile"
    tk_state_dir = temp_dir / "tk_state"
    user_data_dir.mkdir(parents=True, exist_ok=True)
    tk_state_dir.mkdir(parents=True, exist_ok=True)

    browser_proc: subprocess.Popen[Any] | None = None
    tk_proc: subprocess.Popen[Any] | None = None
    cdp: _MinimalCDPClient | None = None

    try:
        exe = find_chromium_executable()
        if not exe:
            raise RuntimeError("No Chromium/Edge executable found via find_chromium_executable()")

        browser_cmd = [
            str(exe),
            "--remote-debugging-port=0",
            f"--user-data-dir={user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--window-size=1024,720",
            f"{base_url}/orders",
        ]
        browser_proc = subprocess.Popen(
            browser_cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=(subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0),
        )

        # Wait for DevToolsActivePort written by Chromium
        port_file = user_data_dir / "DevToolsActivePort"
        deadline = time.monotonic() + cfg.browser_timeout_sec
        debug_port = 0
        while time.monotonic() < deadline:
            if port_file.is_file():
                lines = port_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                if lines and lines[0].strip().isdigit():
                    debug_port = int(lines[0].strip())
                    break
            time.sleep(0.15)
        if not debug_port:
            raise RuntimeError("Timed out waiting for Chromium DevToolsActivePort")

        # Discover page target
        targets: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{debug_port}/json/list", timeout=2.0) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                page_targets = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                if page_targets:
                    ws_url = str(page_targets[0]["webSocketDebuggerUrl"])
                    break
            except (OSError, ValueError, urllib.error.URLError):
                time.sleep(0.15)
                continue
        else:
            raise RuntimeError("Timed out waiting for CDP page target")

        browser_hwnd = _find_window_hwnd_by_pid(browser_proc.pid, timeout_sec=10.0)
        if not browser_hwnd:
            raise RuntimeError("Could not locate browser top-level Win32 HWND")

        browser_before = bundle_dir / "browser_before.png"
        browser_after = bundle_dir / "browser_after.png"
        time.sleep(0.5)
        cap_b_before = capture_hwnd_png(
            browser_hwnd, browser_before, cli_path=cli_path, timeout_sec=cfg.capture_timeout_sec
        )

        cdp = _MinimalCDPClient(ws_url, timeout_sec=cfg.browser_timeout_sec)
        cdp.call("Runtime.enable")
        cdp.call("Runtime.evaluate", {"expression": "document.getElementById('select-order').click();"})
        time.sleep(0.35)
        cdp.call("Page.navigate", {"url": f"{base_url}/export"})
        time.sleep(0.6)
        eval_res = cdp.call(
            "Runtime.evaluate",
            {"expression": "document.getElementById('payload').textContent", "returnByValue": True},
        )
        extracted_payload = str(eval_res.get("result", {}).get("value", "")).strip()
        if not extracted_payload:
            raise RuntimeError("Failed to extract payload from Tab 2 (/export)")

        cap_b_after = capture_hwnd_png(
            browser_hwnd, browser_after, cli_path=cli_path, timeout_sec=cfg.capture_timeout_sec
        )
        browser_delta = compute_interior_pixel_delta(browser_before, browser_after)

        # Native stateless Tkinter desktop editor (never notepad.exe)
        tk_proc = subprocess.Popen(
            [sys.executable, "-c", _TK_EDITOR_SCRIPT, str(tk_state_dir)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=(subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0),
        )
        ready_file = tk_state_dir / "ready.json"
        tk_deadline = time.monotonic() + 10.0
        tk_hwnd = 0
        while time.monotonic() < tk_deadline:
            if ready_file.is_file():
                meta = json.loads(ready_file.read_text(encoding="utf-8"))
                tk_hwnd = int(meta["hwnd"])
                break
            time.sleep(0.1)
        if not tk_hwnd:
            raise RuntimeError("Timed out waiting for native Tkinter editor HWND")

        desktop_before = bundle_dir / "desktop_before.png"
        desktop_after = bundle_dir / "desktop_after.png"
        time.sleep(0.35)
        cap_d_before = capture_hwnd_png(
            tk_hwnd, desktop_before, cli_path=cli_path, timeout_sec=cfg.capture_timeout_sec
        )

        (tk_state_dir / "write.txt").write_text(extracted_payload, encoding="utf-8")
        readback_file = tk_state_dir / "readback.txt"
        rb_deadline = time.monotonic() + 8.0
        desktop_readback = ""
        while time.monotonic() < rb_deadline:
            if readback_file.is_file():
                desktop_readback = readback_file.read_text(encoding="utf-8").strip()
                break
            time.sleep(0.1)
        time.sleep(0.3)

        cap_d_after = capture_hwnd_png(
            tk_hwnd, desktop_after, cli_path=cli_path, timeout_sec=cfg.capture_timeout_sec
        )
        desktop_delta = compute_interior_pixel_delta(desktop_before, desktop_after)

        jev_result = _check_hosted_jev(desktop_before, desktop_after, cfg.run_jev_check)

        receipt_meta = {
            "browser_delta": browser_delta,
            "desktop_delta": desktop_delta,
        }
        smartscript_path = _compile_demo_smartscript(bundle_dir, extracted_payload, receipt_meta)

        live_verified = bool(
            extracted_payload
            and desktop_readback == extracted_payload
            and browser_delta["passed"]
            and desktop_delta["passed"]
        )
        discovered_apps = discover_installed_apps_and_bridges()
        receipt: dict[str, Any] = {
            "live_verified": live_verified,
            "goal": cfg.goal,
            "discovered_apps": discovered_apps,
            "browser_hwnd": browser_hwnd,
            "desktop_hwnd": tk_hwnd,
            "browser": {
                "hwnd": browser_hwnd,
                "interior_delta": browser_delta,
            },
            "desktop": {
                "app_kind": "tkinter_stateless",
                "hwnd": tk_hwnd,
                "readback": desktop_readback,
                "interior_delta": desktop_delta,
            },
            "extracted_payload": extracted_payload,
            "desktop_readback": desktop_readback,
            "browser_delta": browser_delta,
            "desktop_delta": desktop_delta,
            "capture_backends": {
                "browser_before": cap_b_before.get("backend"),
                "browser_after": cap_b_after.get("backend"),
                "desktop_before": cap_d_before.get("backend"),
                "desktop_after": cap_d_after.get("backend"),
            },
            "hosted_jev_available": bool(jev_result.get("hosted_jev_available", False)),
            "jev_check": jev_result,
            "timings": {
                "total_elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
                "browser_before_ms": cap_b_before.get("elapsed_ms"),
                "browser_after_ms": cap_b_after.get("elapsed_ms"),
                "desktop_before_ms": cap_d_before.get("elapsed_ms"),
                "desktop_after_ms": cap_d_after.get("elapsed_ms"),
            },
            "smartscript_path": str(smartscript_path),
            "bundle_dir": str(bundle_dir),
        }
        viewer_path = _write_html_viewer(bundle_dir, receipt)
        receipt["html_viewer_path"] = str(viewer_path)

        receipt_path = bundle_dir / "receipt.json"
        receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        receipt["receipt_path"] = str(receipt_path)
        return receipt
    finally:
        if cdp is not None:
            cdp.close()
        if tk_proc is not None:
            try:
                (tk_state_dir / "stop.flag").write_text("1", encoding="utf-8")
                tk_proc.wait(timeout=3.0)
            except (OSError, subprocess.SubprocessError):
                try:
                    tk_proc.terminate()
                except OSError:
                    pass
        if browser_proc is not None:
            try:
                browser_proc.terminate()
                browser_proc.wait(timeout=5.0)
            except (OSError, subprocess.SubprocessError):
                try:
                    browser_proc.kill()
                except OSError:
                    pass
        try:
            server.shutdown()
            server.server_close()
        except OSError:
            pass
        shutil.rmtree(temp_dir, ignore_errors=True)
