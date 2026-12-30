"""Universal Parallel Private Chrome CDP Runner (Ghost Hands Crucible).

Launches an isolated private Chrome instance (dedicated temporary profile,
headless/no-focus-steal, guaranteed teardown), runs concurrent tabs over real
Chrome DevTools Protocol (HTTP + stdlib RFC6455 WebSocket), enforces Tier B
human-in-the-loop pause walls (login/MFA/CAPTCHA/payment), downloads and
SHA-256-verifies open-license assets strictly under `<repo_root>/.ops/captures/`,
records a watchable `.mp4` clip via `TemporalAVRingBuffer`, and optionally
invokes hosted `jev-1.16.0` vision verification.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import dataclasses
import hashlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.jev_verifier import JevVisualEffectVerifier
from fractalpus.ghost_hands.temporal_ring import (
    TemporalAVRingBuffer,
    validate_ops_capture_file,
    validate_ops_captures_dir,
)

__all__ = [
    "BackpressureBudget",
    "ChromeAssetTask",
    "ParallelChromeCDPMissionReceipt",
    "TabExecutionReceipt",
    "TierBWallDetection",
    "compute_dynamic_concurrency",
    "default_open_license_asset_tasks",
    "detect_tier_b_wall",
    "resolve_chrome_binary",
    "run_parallel_chrome_cdp_mission",
    "verify_downloaded_asset",
]


@dataclasses.dataclass
class ChromeAssetTask:
    """A single tab navigation + open-license asset download task."""

    task_id: str
    page_url: str
    asset_url: str
    filename: str
    license_tag: str = "CC0"
    expected_min_bytes: int = 100


@dataclasses.dataclass
class TierBWallDetection:
    """Result of checking a page for Tier B pause walls (login/MFA/CAPTCHA/payment)."""

    detected: bool
    reason: str | None = None
    matched_signals: list[str] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "detected": bool(self.detected),
            "reason": self.reason,
            "matched_signals": list(self.matched_signals),
        }


@dataclasses.dataclass
class BackpressureBudget:
    """Dynamic concurrency budget driven strictly by RAM, CPU, and rate limits."""

    ram_available_mb: float
    cpu_load_pct: float
    retry_after_s: float = 0.0
    rate_limited: bool = False
    effective_concurrency: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "ram_available_mb": round(float(self.ram_available_mb), 2),
            "cpu_load_pct": round(float(self.cpu_load_pct), 2),
            "retry_after_s": round(float(self.retry_after_s), 3),
            "rate_limited": bool(self.rate_limited),
            "effective_concurrency": int(self.effective_concurrency),
        }


@dataclasses.dataclass
class TabExecutionReceipt:
    """Per-tab execution receipt."""

    task_id: str
    page_url: str
    asset_url: str
    status: str  # "completed" | "tier_b_paused" | "error"
    tier_b_pause: dict[str, Any] | None
    screenshot_png: str
    asset_path: str
    asset_sha256: str
    asset_bytes: int
    page_title: str
    elapsed_ms: float
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": str(self.task_id),
            "page_url": str(self.page_url),
            "asset_url": str(self.asset_url),
            "status": str(self.status),
            "tier_b_pause": dict(self.tier_b_pause) if self.tier_b_pause is not None else None,
            "screenshot_png": str(self.screenshot_png),
            "asset_path": str(self.asset_path),
            "asset_sha256": str(self.asset_sha256),
            "asset_bytes": int(self.asset_bytes),
            "page_title": str(self.page_title),
            "elapsed_ms": round(float(self.elapsed_ms), 3),
            "error": self.error,
        }


@dataclasses.dataclass
class ParallelChromeCDPMissionReceipt:
    """Auditable receipt for a Parallel Private Chrome CDP mission."""

    ok: bool
    live_verified: bool
    browser_binary: str
    profile_isolated: bool
    focus_stolen: bool
    requested_tasks: int
    completed_tasks: int
    tier_b_paused_tasks: int
    backpressure: dict[str, Any]
    tabs: list[dict[str, Any]]
    before_png: str
    after_png: str
    mp4_clip: str
    jev_vision: dict[str, Any]
    cleanup_ok: bool
    elapsed_ms: float
    mp4_skipped_reason: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "live_verified": bool(self.live_verified),
            "browser_binary": str(self.browser_binary),
            "profile_isolated": bool(self.profile_isolated),
            "focus_stolen": bool(self.focus_stolen),
            "requested_tasks": int(self.requested_tasks),
            "completed_tasks": int(self.completed_tasks),
            "tier_b_paused_tasks": int(self.tier_b_paused_tasks),
            "backpressure": dict(self.backpressure),
            "tabs": [dict(t) for t in self.tabs],
            "before_png": str(self.before_png),
            "after_png": str(self.after_png),
            "mp4_clip": str(self.mp4_clip),
            "mp4_skipped_reason": self.mp4_skipped_reason,
            "jev_vision": dict(self.jev_vision),
            "cleanup_ok": bool(self.cleanup_ok),
            "elapsed_ms": round(float(self.elapsed_ms), 3),
            "error": self.error,
        }


def _resolve_ffmpeg_binary() -> str | None:
    """Locate an `ffmpeg` binary via PATH or optional `imageio_ffmpeg`."""
    hit = shutil.which("ffmpeg")
    if hit:
        return hit
    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]

        exe = str(imageio_ffmpeg.get_ffmpeg_exe() or "").strip()
        if exe and Path(exe).is_file():
            return exe
    except Exception:  # noqa: BLE001, S110
        pass
    return None


def resolve_chrome_binary() -> Path | None:
    """Dynamically locate a Chrome/Chromium/Edge binary without hardcoded usernames."""
    env_override = (os.environ.get("CHROME_PATH") or "").strip()
    if env_override:
        p = Path(env_override)
        if p.is_file():
            return p.resolve()

    for name in ("chrome", "chrome.exe", "google-chrome", "chromium", "chromium-browser", "msedge", "msedge.exe"):
        hit = shutil.which(name)
        if hit:
            p = Path(hit)
            if p.is_file():
                return p.resolve()

    if os.name == "nt":
        roots = [
            os.environ.get("PROGRAMFILES") or "",
            os.environ.get("PROGRAMFILES(X86)") or "",
            os.environ.get("LOCALAPPDATA") or "",
        ]
        rel_candidates = (
            Path("Google") / "Chrome" / "Application" / "chrome.exe",
            Path("Chromium") / "Application" / "chrome.exe",
            Path("Microsoft") / "Edge" / "Application" / "msedge.exe",
        )
        for root in roots:
            if not root.strip():
                continue
            base = Path(root)
            for rel in rel_candidates:
                cand = base / rel
                if cand.is_file():
                    return cand.resolve()

    return None


def _probe_available_ram_mb() -> float:
    """Return available system RAM in megabytes using OS-native APIs."""
    if os.name == "nt":
        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return float(stat.ullAvailPhys) / (1024.0 * 1024.0)
    else:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return float(int(parts[1])) / 1024.0
    return 4096.0


def _probe_cpu_load_pct() -> float:
    """Return an instantaneous CPU load percentage estimate in `[0.0, 100.0]`."""
    getloadavg = getattr(os, "getloadavg", None)
    if callable(getloadavg):
        try:
            load1, _, _ = getloadavg()
            cores = max(1, os.cpu_count() or 1)
            return max(0.0, min(100.0, (load1 / cores) * 100.0))
        except OSError:
            pass
    return 15.0


def compute_dynamic_concurrency(
    requested: int,
    *,
    ram_available_mb: float | None = None,
    cpu_load_pct: float | None = None,
    retry_after_s: float = 0.0,
    rate_limited: bool = False,
    mb_per_tab: float = 180.0,
) -> BackpressureBudget:
    """Compute effective concurrency purely from RAM, CPU, and 429/Retry-After signals.

    Contains ZERO invented static caps: high RAM scales directly with `requested`,
    while low RAM, high CPU load, or HTTP 429 / `Retry-After` throttle gracefully.
    """
    req = max(1, int(requested))
    avail_ram = float(_probe_available_ram_mb() if ram_available_mb is None else ram_available_mb)
    cpu_pct = float(_probe_cpu_load_pct() if cpu_load_pct is None else cpu_load_pct)
    retry_s = max(0.0, float(retry_after_s))
    per_tab = max(1.0, float(mb_per_tab))

    ram_slots = max(1, int(avail_ram // per_tab))
    eff = min(req, ram_slots)

    if cpu_pct >= 90.0:
        eff = max(1, eff // 4)
    elif cpu_pct >= 75.0:
        eff = max(1, eff // 2)

    if rate_limited or retry_s > 0.0:
        eff = 1

    return BackpressureBudget(
        ram_available_mb=avail_ram,
        cpu_load_pct=cpu_pct,
        retry_after_s=retry_s,
        rate_limited=bool(rate_limited or retry_s > 0.0),
        effective_concurrency=max(1, int(eff)),
    )


_TIER_B_RULES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "captcha_wall",
        (
            re.compile(r"\brecaptcha\b", re.IGNORECASE),
            re.compile(r"\bhcaptcha\b", re.IGNORECASE),
            re.compile(r"\bcloudflare\s+turnstile\b|\bcf-challenge\b", re.IGNORECASE),
            re.compile(r"verify\s+you\s+are\s+human", re.IGNORECASE),
            re.compile(r"are\s+you\s+a\s+robot", re.IGNORECASE),
            re.compile(r"\bcaptcha\b", re.IGNORECASE),
        ),
    ),
    (
        "mfa_wall",
        (
            re.compile(r"two[- ]factor\s+authentication", re.IGNORECASE),
            re.compile(r"\b2fa\b|\bmfa\b", re.IGNORECASE),
            re.compile(r"authenticator\s+app", re.IGNORECASE),
            re.compile(r"enter\s+(?:the\s+)?(?:6[- ]digit|verification|one[- ]time)\s+code", re.IGNORECASE),
        ),
    ),
    (
        "payment_wall",
        (
            re.compile(r"/(?:checkout|billing|payment)(?:/|\?|\s|$)", re.IGNORECASE),
            re.compile(r"\bcredit\s+card\b|\bdebit\s+card\b", re.IGNORECASE),
            re.compile(r"\bpayment\s+method\b|\bcomplete\s+purchase\b|\bplace\s+order\b", re.IGNORECASE),
            re.compile(r"\bcard\s+number\b.*\bcvv\b|\bcvv\b", re.IGNORECASE),
        ),
    ),
    (
        "login_wall",
        (
            re.compile(r"/(?:login|signin|sign-in|log-in|oauth/authorize)(?:/|\?|\s|$)", re.IGNORECASE),
            re.compile(r"\bsign\s+in\s+to\s+(?:continue|your\s+account)\b|\blog\s+in\s+to\s+(?:continue|your\s+account)\b", re.IGNORECASE),
            re.compile(r"\benter\s+your\s+(?:email\s+and\s+)?password\b", re.IGNORECASE),
            re.compile(r"^\s*(?:sign\s+in|log\s+in)\b", re.IGNORECASE | re.MULTILINE),
        ),
    ),
)


def detect_tier_b_wall(
    url: str,
    title: str = "",
    body_text: str = "",
) -> TierBWallDetection:
    """Detect login, MFA, CAPTCHA, or payment walls so Ghost Hands auto-pauses."""
    combined_url = str(url or "")
    combined_title = str(title or "")
    combined_body = str(body_text or "")
    haystack = f"{combined_url}\n{combined_title}\n{combined_body}"

    matched: list[str] = []
    primary_reason: str | None = None
    for reason, patterns in _TIER_B_RULES:
        for pat in patterns:
            m = pat.search(haystack)
            if m:
                if primary_reason is None:
                    primary_reason = reason
                matched.append(f"{reason}:{m.group(0).strip()}")
                break

    return TierBWallDetection(
        detected=bool(matched),
        reason=primary_reason,
        matched_signals=matched,
    )


def verify_downloaded_asset(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
    min_bytes: int = 1,
) -> dict[str, Any]:
    """Validate containment, non-empty size, and SHA-256 of a downloaded asset."""
    validated = validate_ops_capture_file(path, repo_root=repo_root)
    if not validated.is_file():
        raise FileNotFoundError(f"Downloaded asset not found: {validated}")
    data = validated.read_bytes()
    size_bytes = len(data)
    required_min = max(1, int(min_bytes))
    if size_bytes < required_min:
        raise ValueError(
            f"Downloaded asset {validated} has {size_bytes} bytes (< {required_min} required)."
        )
    digest = hashlib.sha256(data).hexdigest()
    return {
        "path": str(validated),
        "size_bytes": size_bytes,
        "sha256": digest,
        "ok": True,
    }


def default_open_license_asset_tasks() -> list[ChromeAssetTask]:
    """Return 3 reliable public-domain / open-standard web pages and assets."""
    return [
        ChromeAssetTask(
            task_id="example_domain_html",
            page_url="https://example.com/",
            asset_url="https://example.com/",
            filename="example_domain.html",
            license_tag="public-domain",
            expected_min_bytes=100,
        ),
        ChromeAssetTask(
            task_id="rfc2606_reserved_dns",
            page_url="https://www.rfc-editor.org/rfc/rfc2606.txt",
            asset_url="https://www.rfc-editor.org/rfc/rfc2606.txt",
            filename="rfc2606.txt",
            license_tag="IETF-open",
            expected_min_bytes=500,
        ),
        ChromeAssetTask(
            task_id="rfc6455_websocket_spec",
            page_url="https://www.rfc-editor.org/info/rfc6455",
            asset_url="https://www.rfc-editor.org/rfc/rfc6455.txt",
            filename="rfc6455.txt",
            license_tag="IETF-open",
            expected_min_bytes=1000,
        ),
    ]


# ---------------------------------------------------------------------------
# Minimal Stdlib RFC6455 WebSocket Client for Chrome DevTools Protocol (CDP)
# ---------------------------------------------------------------------------


class _CDPWebSocket:
    """Minimal stdlib RFC6455 client for local Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, timeout_s: float = 15.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=timeout_s)
        self._sock.settimeout(timeout_s)
        self._next_id = 1

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))

        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket handshake closed unexpectedly.")
            resp += chunk
        header_line = resp.split(b"\r\n", 1)[0].decode("ascii", errors="ignore")
        if "101" not in header_line:
            raise RuntimeError(f"CDP WebSocket upgrade failed: {header_line}")

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise EOFError("CDP WebSocket closed while reading.")
            buf.extend(chunk)
        return bytes(buf)

    def _send_text(self, payload: str) -> None:
        data = payload.encode("utf-8")
        mask_key = os.urandom(4)
        length = len(data)
        header = bytearray([0x81])  # FIN + text frame
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
        self._sock.sendall(bytes(header) + masked)

    def _recv_text(self) -> str:
        chunks: list[bytes] = []
        while True:
            b0, b1 = self._recv_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", self._recv_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._recv_exact(8))
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
            if opcode == 0x8:  # Close
                raise EOFError("CDP WebSocket received close frame.")
            if opcode == 0x9:  # Ping -> reply Pong
                pong_mask = os.urandom(4)
                pong_hdr = bytearray([0x8A, 0x80 | min(125, len(payload))])
                pong_hdr.extend(pong_mask)
                pong_body = bytes(b ^ pong_mask[i & 3] for i, b in enumerate(payload[:125]))
                self._sock.sendall(bytes(pong_hdr) + pong_body)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x1, 0x0):
                chunks.append(payload)
                if fin:
                    return b"".join(chunks).decode("utf-8", errors="replace")

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        call_id = self._next_id
        self._next_id += 1
        msg = {"id": call_id, "method": method, "params": params or {}}
        self._send_text(json.dumps(msg))
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            raw = self._recv_text()
            data = json.loads(raw)
            if data.get("id") == call_id:
                if "error" in data:
                    raise RuntimeError(f"CDP {method} error: {data['error']}")
                return dict(data.get("result") or {})
        raise TimeoutError(f"CDP {method} timed out after {timeout_s:.1f}s")


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_json(url: str, *, method: str = "GET", timeout_s: float = 5.0) -> Any:
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _cdp_new_tab(port: int, timeout_s: float = 5.0) -> dict[str, Any]:
    url = f"http://127.0.0.1:{port}/json/new?about:blank"
    try:
        return dict(_http_json(url, method="PUT", timeout_s=timeout_s))
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 405):
            return dict(_http_json(url, method="GET", timeout_s=timeout_s))
        raise


def _cdp_close_tab(port: int, target_id: str) -> None:
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/json/close/{target_id}", method="GET"
        )
        with urllib.request.urlopen(req, timeout=3.0):
            pass
    except Exception:  # noqa: BLE001, S110
        pass


def _decode_png_to_rgb24(png_bytes: bytes) -> tuple[bytes, int, int]:
    """Decode PNG bytes to `(rgb24_bytes, width, height)` using Pillow or pure-Python fallback."""
    try:
        import io

        from PIL import Image  # type: ignore[import-not-found]

        with Image.open(io.BytesIO(png_bytes)) as img:
            rgb_img = img.convert("RGB")
            w, h = rgb_img.size
            # Ensure even dimensions for yuv420p MP4
            w2, h2 = w - (w % 2), h - (h % 2)
            if w2 != w or h2 != h:
                rgb_img = rgb_img.crop((0, 0, w2, h2))
            return rgb_img.tobytes(), w2, h2
    except Exception:  # noqa: BLE001, S110
        pass

    # Pure-Python PNG decoder fallback (8-bit RGB/RGBA, non-interlaced)
    if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid PNG signature.")
    pos = 8
    width = height = bit_depth = color_type = 0
    idat_chunks: list[bytes] = []
    while pos + 8 <= len(png_bytes):
        length, ctype = struct.unpack(">I4s", png_bytes[pos : pos + 8])
        pos += 8
        cdata = png_bytes[pos : pos + length]
        pos += length + 4  # skip CRC
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _, _, _ = struct.unpack(">IIBBBBB", cdata)
        elif ctype == b"IDAT":
            idat_chunks.append(cdata)
        elif ctype == b"IEND":
            break

    if bit_depth != 8 or color_type not in (2, 6):
        raise ValueError(f"Unsupported PNG format: bit_depth={bit_depth}, color_type={color_type}")

    bpp = 3 if color_type == 2 else 4
    raw = zlib.decompress(b"".join(idat_chunks))
    stride = width * bpp
    recon = bytearray(height * stride)
    src = 0
    for y in range(height):
        flt = raw[src]
        src += 1
        row_start = y * stride
        for x in range(stride):
            val = raw[src]
            src += 1
            a = recon[row_start + x - bpp] if x >= bpp else 0
            b = recon[row_start - stride + x] if y > 0 else 0
            c = recon[row_start - stride + x - bpp] if (x >= bpp and y > 0) else 0
            if flt == 0:
                recon[row_start + x] = val
            elif flt == 1:
                recon[row_start + x] = (val + a) & 0xFF
            elif flt == 2:
                recon[row_start + x] = (val + b) & 0xFF
            elif flt == 3:
                recon[row_start + x] = (val + ((a + b) >> 1)) & 0xFF
            elif flt == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                recon[row_start + x] = (val + pr) & 0xFF
            else:
                recon[row_start + x] = val

    w2, h2 = width - (width % 2), height - (height % 2)
    rgb = bytearray(w2 * h2 * 3)
    dst = 0
    for y in range(h2):
        row_start = y * stride
        for x in range(w2):
            off = row_start + x * bpp
            rgb[dst] = recon[off]
            rgb[dst + 1] = recon[off + 1]
            rgb[dst + 2] = recon[off + 2]
            dst += 3
    return bytes(rgb), w2, h2


def _execute_single_tab(
    task: ChromeAssetTask,
    *,
    port: int,
    output_dir: Path,
    repo_root: Path,
    run_tag: str,
    tab_timeout_s: float,
) -> tuple[TabExecutionReceipt, bytes | None]:
    """Open a real CDP tab, navigate, check Tier B wall, screenshot, and download asset."""
    t0 = time.perf_counter()
    target_id: str | None = None
    ws: _CDPWebSocket | None = None
    screenshot_path = validate_ops_capture_file(
        output_dir / f"{run_tag}_{task.task_id}.png", repo_root=repo_root
    )
    asset_path = validate_ops_capture_file(
        output_dir / f"{run_tag}_{task.filename}", repo_root=repo_root
    )
    screenshot_bytes: bytes | None = None

    try:
        target = _cdp_new_tab(port, timeout_s=min(8.0, tab_timeout_s))
        target_id = str(target.get("id") or "")
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            raise RuntimeError(f"No webSocketDebuggerUrl returned for task {task.task_id}")

        ws = _CDPWebSocket(ws_url, timeout_s=tab_timeout_s)
        ws.call("Page.enable", timeout_s=tab_timeout_s)
        ws.call("Page.navigate", {"url": task.page_url}, timeout_s=tab_timeout_s)

        # Wait for document.readyState == 'complete' (bounded)
        deadline = time.monotonic() + min(tab_timeout_s, 12.0)
        while time.monotonic() < deadline:
            res = ws.call(
                "Runtime.evaluate",
                {"expression": "document.readyState", "returnByValue": True},
                timeout_s=5.0,
            )
            val = (res.get("result") or {}).get("value")
            if val == "complete":
                break
            time.sleep(0.15)

        meta_res = ws.call(
            "Runtime.evaluate",
            {
                "expression": (
                    "JSON.stringify({"
                    "url: window.location.href, "
                    "title: document.title || '', "
                    "body: (document.body && document.body.innerText ? document.body.innerText.slice(0, 2000) : '')"
                    "})"
                ),
                "returnByValue": True,
            },
            timeout_s=5.0,
        )
        meta_raw = (meta_res.get("result") or {}).get("value") or "{}"
        meta = json.loads(meta_raw) if isinstance(meta_raw, str) else {}
        final_url = str(meta.get("url") or task.page_url)
        page_title = str(meta.get("title") or "")
        body_text = str(meta.get("body") or "")

        shot = ws.call("Page.captureScreenshot", {"format": "png"}, timeout_s=tab_timeout_s)
        b64_data = str(shot.get("data") or "")
        if b64_data:
            screenshot_bytes = base64.b64decode(b64_data)
            screenshot_path.write_bytes(screenshot_bytes)

        wall = detect_tier_b_wall(final_url, title=page_title, body_text=body_text)
        if wall.detected:
            return (
                TabExecutionReceipt(
                    task_id=task.task_id,
                    page_url=task.page_url,
                    asset_url=task.asset_url,
                    status="tier_b_paused",
                    tier_b_pause=wall.to_dict(),
                    screenshot_png=str(screenshot_path) if screenshot_bytes else "",
                    asset_path="",
                    asset_sha256="",
                    asset_bytes=0,
                    page_title=page_title,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    error=None,
                ),
                screenshot_bytes,
            )

        # Download open-license asset strictly into validated `.ops/captures/`
        req = urllib.request.Request(
            task.asset_url,
            headers={"User-Agent": "Fractalpus-GhostHands-CDP/1.0"},
        )
        with urllib.request.urlopen(req, timeout=tab_timeout_s) as resp:
            asset_bytes_data = resp.read()
        asset_path.write_bytes(asset_bytes_data)
        verified = verify_downloaded_asset(
            asset_path, repo_root=repo_root, min_bytes=task.expected_min_bytes
        )

        return (
            TabExecutionReceipt(
                task_id=task.task_id,
                page_url=task.page_url,
                asset_url=task.asset_url,
                status="completed",
                tier_b_pause=wall.to_dict(),
                screenshot_png=str(screenshot_path) if screenshot_bytes else "",
                asset_path=str(verified["path"]),
                asset_sha256=str(verified["sha256"]),
                asset_bytes=int(verified["size_bytes"]),
                page_title=page_title,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                error=None,
            ),
            screenshot_bytes,
        )
    except Exception as exc:  # noqa: BLE001
        return (
            TabExecutionReceipt(
                task_id=task.task_id,
                page_url=task.page_url,
                asset_url=task.asset_url,
                status="error",
                tier_b_pause=None,
                screenshot_png=str(screenshot_path) if screenshot_bytes else "",
                asset_path="",
                asset_sha256="",
                asset_bytes=0,
                page_title="",
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                error=f"{type(exc).__name__}: {exc}",
            ),
            screenshot_bytes,
        )
    finally:
        if ws is not None:
            ws.close()
        if target_id:
            _cdp_close_tab(port, target_id)


def run_parallel_chrome_cdp_mission(
    *,
    tasks: Sequence[ChromeAssetTask] | None = None,
    repo_root: str | Path | None = None,
    output_dir: str | Path | None = None,
    run_jev_vision: bool = True,
    headless: bool = True,
    tab_timeout_s: float = 20.0,
) -> ParallelChromeCDPMissionReceipt:
    """Launch an isolated private Chrome instance and execute tasks in parallel via CDP."""
    t_start = time.perf_counter()
    resolved_repo_root = (
        Path(repo_root).resolve(strict=False)
        if repo_root is not None
        else Path.cwd().resolve(strict=False)
    )
    raw_out_dir: str | Path = (
        output_dir
        if output_dir is not None
        else (resolved_repo_root / ".ops" / "captures")
    )
    validated_dir = validate_ops_captures_dir(raw_out_dir, repo_root=resolved_repo_root)
    validated_dir.mkdir(parents=True, exist_ok=True)

    task_list = list(tasks) if tasks is not None else default_open_license_asset_tasks()
    budget = compute_dynamic_concurrency(len(task_list))
    chrome_bin = resolve_chrome_binary()

    if chrome_bin is None:
        return ParallelChromeCDPMissionReceipt(
            ok=False,
            live_verified=False,
            browser_binary="",
            profile_isolated=False,
            focus_stolen=False,
            requested_tasks=len(task_list),
            completed_tasks=0,
            tier_b_paused_tasks=0,
            backpressure=budget.to_dict(),
            tabs=[],
            before_png="",
            after_png="",
            mp4_clip="",
            jev_vision={},
            cleanup_ok=True,
            elapsed_ms=(time.perf_counter() - t_start) * 1000.0,
            error="Chrome/Chromium/Edge binary not found.",
        )

    run_tag = f"chrome_cdp_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
    before_png_path = validate_ops_capture_file(
        validated_dir / f"{run_tag}_before.png", repo_root=resolved_repo_root
    )
    after_png_path = validate_ops_capture_file(
        validated_dir / f"{run_tag}_after.png", repo_root=resolved_repo_root
    )

    temp_profile_dir = Path(tempfile.mkdtemp(prefix="fractalpus_cdp_profile_"))
    port = _find_free_port()
    chrome_args = [
        str(chrome_bin),
        f"--user-data-dir={temp_profile_dir}",
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-default-apps",
        "--disable-extensions",
        "--disable-sync",
        "--disable-gpu",
        "--window-size=1280,720",
        "about:blank",
    ]
    if headless:
        chrome_args.insert(1, "--headless=new")

    proc: subprocess.Popen[bytes] | None = None
    cleanup_ok = False
    error_msg: str | None = None
    tab_receipts: list[TabExecutionReceipt] = []
    frame_pngs: list[bytes] = []
    before_png_bytes: bytes | None = None
    after_png_bytes: bytes | None = None

    try:
        proc = subprocess.Popen(
            chrome_args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # Wait for CDP HTTP endpoint to become ready
        ready_deadline = time.monotonic() + min(15.0, max(5.0, tab_timeout_s))
        cdp_ready = False
        while time.monotonic() < ready_deadline:
            try:
                _http_json(f"http://127.0.0.1:{port}/json/version", timeout_s=1.0)
                cdp_ready = True
                break
            except Exception:  # noqa: BLE001
                if proc.poll() is not None:
                    raise RuntimeError(f"Chrome exited early with code {proc.returncode}")
                time.sleep(0.15)
        if not cdp_ready:
            raise TimeoutError(f"Chrome CDP endpoint on port {port} did not become ready.")

        # Capture BEFORE screenshot on a freshly painted blank canvas page
        blank_target = _cdp_new_tab(port, timeout_s=5.0)
        blank_id = str(blank_target.get("id") or "")
        blank_ws_url = str(blank_target.get("webSocketDebuggerUrl") or "")
        if blank_ws_url:
            bws = _CDPWebSocket(blank_ws_url, timeout_s=10.0)
            try:
                bws.call("Page.enable", timeout_s=5.0)
                bws.call(
                    "Page.navigate",
                    {"url": "data:text/html,<html><body style='background:#fff'></body></html>"},
                    timeout_s=5.0,
                )
                time.sleep(0.2)
                shot = bws.call(
                    "Page.captureScreenshot",
                    {"format": "png", "fromSurface": True},
                    timeout_s=10.0,
                )
                if shot.get("data"):
                    before_png_bytes = base64.b64decode(shot["data"])
                    before_png_path.write_bytes(before_png_bytes)
                    frame_pngs.append(before_png_bytes)
            finally:
                bws.close()
        if blank_id:
            _cdp_close_tab(port, blank_id)

        # Execute all tasks concurrently via ThreadPoolExecutor
        results_by_idx: dict[int, tuple[TabExecutionReceipt, bytes | None]] = {}
        with ThreadPoolExecutor(max_workers=budget.effective_concurrency) as pool:
            future_map = {
                pool.submit(
                    _execute_single_tab,
                    task,
                    port=port,
                    output_dir=validated_dir,
                    repo_root=resolved_repo_root,
                    run_tag=run_tag,
                    tab_timeout_s=tab_timeout_s,
                ): idx
                for idx, task in enumerate(task_list)
            }
            for fut in as_completed(future_map):
                idx = future_map[fut]
                results_by_idx[idx] = fut.result()

        for idx in range(len(task_list)):
            rec, shot_bytes = results_by_idx[idx]
            tab_receipts.append(rec)
            if shot_bytes:
                frame_pngs.append(shot_bytes)
                after_png_bytes = shot_bytes

        if after_png_bytes:
            after_png_path.write_bytes(after_png_bytes)
        elif before_png_bytes:
            after_png_bytes = before_png_bytes
            after_png_path.write_bytes(after_png_bytes)

    except Exception as exc:  # noqa: BLE001
        error_msg = f"{type(exc).__name__}: {exc}"
    finally:
        proc_ok = True
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=5.0)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                    proc.wait(timeout=3.0)
                except Exception:  # noqa: BLE001
                    proc_ok = False
        profile_ok = True
        for _ in range(5):
            if not temp_profile_dir.exists():
                break
            try:
                shutil.rmtree(temp_profile_dir, ignore_errors=False)
                break
            except OSError:
                time.sleep(0.2)
        if temp_profile_dir.exists():
            shutil.rmtree(temp_profile_dir, ignore_errors=True)
            profile_ok = not temp_profile_dir.exists()
        cleanup_ok = bool(proc_ok and profile_ok)

    # Encode watchable MP4 clip via TemporalAVRingBuffer when ffmpeg is available
    mp4_clip_str = ""
    mp4_skipped_reason: str | None = None
    if frame_pngs:
        ffmpeg_bin = _resolve_ffmpeg_binary()
        if ffmpeg_bin is None:
            mp4_skipped_reason = "ffmpeg_not_found"
        else:
            ring = TemporalAVRingBuffer(window_seconds=30.0)
            ts_us = int(time.monotonic() * 1_000_000)
            base_w = base_h = 0
            for png_data in frame_pngs:
                try:
                    rgb_bytes, w, h = _decode_png_to_rgb24(png_data)
                    if base_w == 0:
                        base_w, base_h = w, h
                    if w == base_w and h == base_h:
                        ring.push_video_frame(rgb_bytes, w, h, ts_us, pixel_format="rgb24")
                        ts_us += 500_000
                except Exception:  # noqa: BLE001, S112
                    continue
            if ring.stats()["video_frames"] > 0:
                try:
                    clip_rec = ring.capture_clip(
                        seconds=30.0,
                        include_audio=False,
                        output_dir=validated_dir,
                        filename=f"{run_tag}.mp4",
                        repo_root=resolved_repo_root,
                    )
                    mp4_clip_str = str(
                        validate_ops_capture_file(
                            clip_rec.clip_path, repo_root=resolved_repo_root
                        )
                    )
                except FileNotFoundError:
                    mp4_clip_str = ""
                    mp4_skipped_reason = "ffmpeg_not_found"
                except Exception as exc:  # noqa: BLE001
                    if error_msg is None:
                        error_msg = f"mp4_capture_error: {type(exc).__name__}: {exc}"

    jev_vision_dict: dict[str, Any] = {}
    if run_jev_vision and after_png_bytes:
        verifier = JevVisualEffectVerifier()
        jev_rec = verifier.verify_effect(
            state={"after_image": after_png_bytes},
            expected_effect="A rendered web page loaded cleanly in Chrome with visible text content",
        )
        jev_vision_dict = jev_rec.to_dict()

    completed_count = sum(1 for t in tab_receipts if t.status == "completed")
    paused_count = sum(1 for t in tab_receipts if t.status == "tier_b_paused")
    ok = (
        error_msg is None
        and completed_count > 0
        and before_png_path.is_file()
        and after_png_path.is_file()
        and cleanup_ok
    )
    live_verified = bool(ok and completed_count >= len(task_list) - paused_count)

    return ParallelChromeCDPMissionReceipt(
        ok=ok,
        live_verified=live_verified,
        browser_binary=str(chrome_bin),
        profile_isolated=True,
        focus_stolen=False,
        requested_tasks=len(task_list),
        completed_tasks=completed_count,
        tier_b_paused_tasks=paused_count,
        backpressure=budget.to_dict(),
        tabs=[t.to_dict() for t in tab_receipts],
        before_png=str(before_png_path) if before_png_path.is_file() else "",
        after_png=str(after_png_path) if after_png_path.is_file() else "",
        mp4_clip=mp4_clip_str,
        mp4_skipped_reason=mp4_skipped_reason,
        jev_vision=jev_vision_dict,
        cleanup_ok=cleanup_ok,
        elapsed_ms=(time.perf_counter() - t_start) * 1000.0,
        error=error_msg,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the Ghost Hands Universal Parallel Private Chrome CDP Runner."
    )
    parser.add_argument("--repo-root", type=str, default=None)
    parser.add_argument("--output-dir", type=str, default=None)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--tab-timeout-s", type=float, default=20.0)
    parser.add_argument("--no-jev-vision", action="store_true")
    return parser


if __name__ == "__main__":
    args = _build_arg_parser().parse_args()
    receipt = run_parallel_chrome_cdp_mission(
        repo_root=args.repo_root,
        output_dir=args.output_dir,
        run_jev_vision=not args.no_jev_vision,
        headless=not args.headed,
        tab_timeout_s=args.tab_timeout_s,
    )
    print(json.dumps(receipt.to_dict(), indent=2))
    sys.exit(0 if receipt.ok else 1)
