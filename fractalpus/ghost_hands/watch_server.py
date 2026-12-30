"""Loopback-only Watch Ghost Hands PiP streaming and handoff HTTP server."""

from __future__ import annotations

import hashlib
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import socket
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlparse

if TYPE_CHECKING:
    from types import TracebackType

    from typing_extensions import Self

from fractalpus.ghost_hands.handoff_queue import HandoffQueue
from fractalpus.ghost_hands.mosaic_pip_v2 import (
    AimdBackpressureController,
    InvalidTransitionError,
    InvalidWallTypeError,
    LocalPrivacyAirlockError,
    MosaicPipControlCenter,
    UnknownTileError,
    resolve_airlocked_capture_path,
    validate_loopback_origin,
    validate_no_external_upload,
    verify_csrf_token,
)

FOCUS_STATUS_TEXT = "Focus Protected: Desktop 1 Untouched"
DEFAULT_TAKE_CONTROL_REASON = "missing_login_or_mfa"
MIN_FPS = 0.5

_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_EXACT_STATUS_VALUES = frozenset({"AUTONOMOUS", "VERIFIED", "ABORTED"})
_PAUSED_STATUS_PREFIX = "PAUSED: TIER-B "
_VALID_HANDOFF_FILTERS = frozenset({"all", "pending", "resumed", "aborted"})

# Minimal valid 1x1 dark PNG used only when a surface has no pushed frame yet.
_PLACEHOLDER_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\x18\x05\xa3"
    b"\x60\x14\x8c\x02\x00\x00\x00\x00\x00\x16\x00\x01\xeb\x1a\x86\x08\x00"
    b"\x00\x00\x00IEND\xaeB`\x82"
)

_RE_SURFACE_STREAM_MJPEG = re.compile(r"^/surfaces/([^/]+)/stream\.mjpeg$")
_RE_SURFACE_STREAM_SSE = re.compile(r"^/surfaces/([^/]+)/stream\.sse$")
_RE_SURFACE_PAUSE = re.compile(r"^/surfaces/([^/]+)/pause$")
_RE_SURFACE_TAKE_CONTROL = re.compile(r"^/surfaces/([^/]+)/take-control$")
_RE_SURFACE_ACK_SUSPENSION = re.compile(r"^/surfaces/([^/]+)/ack-suspension$")
_RE_HANDOFF_RESUME = re.compile(r"^/handoffs/([^/]+)/resume$")
_RE_HANDOFF_ABORT = re.compile(r"^/handoffs/([^/]+)/abort$")
_RE_V2_TILE_MJPEG = re.compile(r"^/api/v2/mosaic/tile/([^/]+)/mjpeg$")
_RE_V2_TILE_PAUSE = re.compile(r"^/api/v2/mosaic/tile/([^/]+)/pause$")
_RE_V2_TILE_TAKE_CONTROL = re.compile(r"^/api/v2/mosaic/tile/([^/]+)/take-control$")
_RE_V2_TILE_ACK_SUSPENSION = re.compile(r"^/api/v2/mosaic/tile/([^/]+)/ack-suspension$")
_RE_V2_TILE_RESUME = re.compile(r"^/api/v2/mosaic/tile/([^/]+)/resume$")
_RE_V2_TILE_COMPLETE = re.compile(r"^/api/v2/mosaic/tile/([^/]+)/complete$")
_RE_V2_TILE_PIP = re.compile(r"^/api/v2/mosaic/tile/([^/]+)/pip$")

_WALL_REASON_TO_V2_WALL_TYPE: dict[str, str] = {
    "captcha_or_turnstile": "captcha_turnstile",
    "captcha_turnstile": "captcha_turnstile",
    "missing_login_or_mfa": "login_mfa",
    "login_mfa": "login_mfa",
    "kyc_identity_verification": "kyc",
    "kyc": "kyc",
    "outbound_financial_spend": "financial_spend",
    "financial_spend": "financial_spend",
    "secret_keystore_or_private_key_access": "keystore_secrets",
    "keystore_secrets": "keystore_secrets",
}


def _map_wall_reason_to_v2_wall_type(wall_reason: str) -> str | None:
    cleaned = str(wall_reason).strip().lower().replace("-", "_").replace(" ", "_")
    return _WALL_REASON_TO_V2_WALL_TYPE.get(cleaned)


def _status_to_mosaic_state(status: str) -> str:
    if status == "VERIFIED":
        return "completed"
    if status == "ABORTED":
        return "error"
    if status.startswith(_PAUSED_STATUS_PREFIX):
        return "tier_b_paused"
    return "autonomous"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_loopback_host(host: str) -> str:
    """Validate that ``host`` is strictly a loopback address.

    Allows ``127.0.0.1``, ``localhost``, and ``::1``.
    Rejects ``0.0.0.0``, ``::``, external IPs, and empty strings.
    """
    if not host or not isinstance(host, str):
        raise ValueError("Host must be a non-empty loopback string.")
    normalized = host.strip().lower()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1].strip()
    if not normalized:
        raise ValueError("Host must not be empty; use 127.0.0.1, localhost, or ::1.")
    if normalized in _ALLOWED_LOOPBACK_HOSTS:
        return normalized
    try:
        ipaddress.ip_address(normalized)
    except ValueError as exc:
        raise ValueError(
            f"Refusing non-loopback host {host!r}; allowed: 127.0.0.1, localhost, ::1."
        ) from exc
    raise ValueError(
        f"Refusing non-loopback IP {host!r}; allowed: 127.0.0.1, localhost, ::1."
    )


def _validate_surface_status(status: str) -> str:
    if not isinstance(status, str) or not status.strip():
        raise ValueError("Surface status must be a non-empty string.")
    cleaned = status.strip()
    if cleaned in _EXACT_STATUS_VALUES:
        return cleaned
    if cleaned.startswith(_PAUSED_STATUS_PREFIX) and len(cleaned) > len(_PAUSED_STATUS_PREFIX):
        return cleaned
    raise ValueError(
        f"Invalid surface status {status!r}; expected AUTONOMOUS, VERIFIED, "
        "ABORTED, or 'PAUSED: TIER-B <WALL>'."
    )


def _format_paused_status(wall_reason: str) -> str:
    return f"{_PAUSED_STATUS_PREFIX}{wall_reason.strip().upper()}"


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@dataclass
class _SurfaceState:
    surface_id: str
    title: str = ""
    status: str = "AUTONOMOUS"
    step_narration: str = ""
    frame_bytes: bytes | None = None
    content_type: str = "image/jpeg"
    frame_hash: str = ""
    frame_seq: int = 0
    last_frame_ts: float = 0.0
    updated_utc: str = field(default_factory=_utc_now_iso)
    live_fps: float = 0.0
    _frame_times: list[float] = field(default_factory=list, repr=False)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "surface_id": self.surface_id,
            "title": self.title or self.surface_id,
            "status": self.status,
            "step_narration": self.step_narration,
            "content_type": self.content_type if self.frame_bytes is not None else "image/png",
            "frame_hash": self.frame_hash,
            "frame_seq": self.frame_seq,
            "has_frame": self.frame_bytes is not None,
            "live_fps": round(self.live_fps, 2),
            "updated_utc": self.updated_utc,
        }


class _IPv6ThreadingHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def _build_dashboard_html(token: str, target_fps: float) -> str:
    safe_token_js = json.dumps(token)
    safe_focus = html.escape(FOCUS_STATUS_TEXT)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Watch Ghost Hands</title>
<style>
  :root {{
    --bg: #0b0e14;
    --panel: #131823;
    --border: #252f42;
    --text: #e6edf7;
    --muted: #8ea0ba;
    --ok: #22c55e;
    --warn: #f59e0b;
    --err: #ef4444;
    --info: #38bdf8;
    --accent: #6366f1;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
  }}
  header {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 14px 20px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
  }}
  .title-group h1 {{
    margin: 0;
    font-size: 18px;
    letter-spacing: 0.01em;
  }}
  .focus-pill {{
    display: inline-block;
    margin-top: 4px;
    padding: 3px 9px;
    border-radius: 999px;
    font-size: 12px;
    color: #bbf7d0;
    background: rgba(34, 197, 94, 0.14);
    border: 1px solid rgba(34, 197, 94, 0.4);
  }}
  .header-right {{
    display: flex;
    align-items: center;
    gap: 10px;
  }}
  .metric {{
    font-size: 12px;
    color: var(--muted);
    background: #0f141e;
    border: 1px solid var(--border);
    padding: 5px 9px;
    border-radius: 6px;
  }}
  button {{
    cursor: pointer;
    font: inherit;
    font-size: 12px;
    font-weight: 600;
    padding: 7px 12px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: #1b2232;
    color: var(--text);
  }}
  button:hover {{ filter: brightness(1.12); }}
  button.btn-kill {{
    background: #7f1d1d;
    border-color: #ef4444;
    color: #fee2e2;
  }}
  button.btn-pause {{
    background: #78350f;
    border-color: #f59e0b;
    color: #fef3c7;
  }}
  button.btn-take {{
    background: #312e81;
    border-color: #6366f1;
    color: #e0e7ff;
  }}
  button.btn-resume {{
    background: #14532d;
    border-color: #22c55e;
    color: #dcfce7;
  }}
  main {{
    padding: 18px 20px;
    max-width: 1440px;
    margin: 0 auto;
  }}
  .grid {{
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(360px, 1fr));
    gap: 16px;
  }}
  .card {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow: hidden;
    display: flex;
    flex-direction: column;
  }}
  .card-head {{
    padding: 10px 12px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    border-bottom: 1px solid var(--border);
  }}
  .card-title {{
    font-weight: 600;
    font-size: 14px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .badge {{
    font-size: 11px;
    font-weight: 700;
    padding: 3px 8px;
    border-radius: 999px;
    white-space: nowrap;
    border: 1px solid var(--border);
    background: #1e293b;
  }}
  .badge.auto {{ color: #bae6fd; background: rgba(56, 189, 248, 0.14); border-color: rgba(56, 189, 248, 0.45); }}
  .badge.paused {{ color: #fde68a; background: rgba(245, 158, 11, 0.16); border-color: rgba(245, 158, 11, 0.5); }}
  .badge.verified {{ color: #bbf7d0; background: rgba(34, 197, 94, 0.14); border-color: rgba(34, 197, 94, 0.45); }}
  .badge.aborted {{ color: #fecaca; background: rgba(239, 68, 68, 0.16); border-color: rgba(239, 68, 68, 0.5); }}
  .viewport {{
    background: #05070a;
    aspect-ratio: 16 / 9;
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
  }}
  .viewport img {{
    width: 100%;
    height: 100%;
    object-fit: contain;
    display: block;
  }}
  .card-body {{
    padding: 10px 12px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }}
  .narration {{
    font-size: 12px;
    color: var(--muted);
    min-height: 18px;
  }}
  .meta-row {{
    display: flex;
    justify-content: space-between;
    font-size: 11px;
    color: var(--muted);
  }}
  .actions {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }}
  .empty {{
    padding: 28px;
    text-align: center;
    color: var(--muted);
    border: 1px dashed var(--border);
    border-radius: 10px;
    background: var(--panel);
  }}
  .handoffs {{
    margin-top: 22px;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
  }}
  .handoffs h2 {{
    margin: 0 0 10px 0;
    font-size: 14px;
  }}
  .handoff-row {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 8px 0;
    border-top: 1px solid var(--border);
    font-size: 12px;
  }}
  .handoff-row:first-of-type {{ border-top: 0; }}
  .status-line {{
    margin-top: 12px;
    font-size: 12px;
    color: var(--muted);
  }}
</style>
</head>
<body>
<header>
  <div class="title-group">
    <h1>Watch Ghost Hands</h1>
    <div id="focus-status" class="focus-pill">{safe_focus}</div>
  </div>
  <div class="header-right">
    <span class="metric">Target FPS: <strong id="target-fps">{target_fps:.1f}</strong></span>
    <span class="metric">Pending Handoffs: <strong id="pending-count">0</strong></span>
    <button class="btn-kill" id="kill-switch-btn" type="button">Kill Switch</button>
  </div>
</header>
<main>
  <div id="surfaces" class="grid"></div>
  <section class="handoffs">
    <h2>Active Handoffs</h2>
    <div id="handoffs-list" class="narration">No pending handoffs.</div>
  </section>
  <div id="toast" class="status-line"></div>
</main>
<script>
(() => {{
  const params = new URLSearchParams(window.location.search);
  const TOKEN = params.get("token") || {safe_token_js};
  const authHeaders = {{
    "Authorization": "Bearer " + TOKEN,
    "Content-Type": "application/json"
  }};

  function setToast(msg) {{
    document.getElementById("toast").textContent = msg;
  }}

  function badgeClass(status) {{
    if (status === "VERIFIED") return "verified";
    if (status === "ABORTED") return "aborted";
    if (status && status.startsWith("PAUSED:")) return "paused";
    return "auto";
  }}

  async function apiPost(path, body) {{
    const res = await fetch(path, {{
      method: "POST",
      headers: authHeaders,
      body: JSON.stringify(body || {{}})
    }});
    const data = await res.json().catch(() => ({{}}));
    if (!res.ok) {{
      setToast("Error " + res.status + ": " + (data.error || "request failed"));
      return null;
    }}
    await refresh();
    return data;
  }}

  async function pauseSurface(surfaceId) {{
    await apiPost("/surfaces/" + encodeURIComponent(surfaceId) + "/pause", {{
      wall_reason: "missing_login_or_mfa"
    }});
    setToast("Paused surface " + surfaceId);
  }}

  async function takeControl(surfaceId) {{
    await apiPost("/surfaces/" + encodeURIComponent(surfaceId) + "/take-control", {{
      wall_reason: "missing_login_or_mfa"
    }});
    setToast("Take Control requested for " + surfaceId);
  }}

  async function resumeHandoff(handoffId) {{
    await apiPost("/handoffs/" + encodeURIComponent(handoffId) + "/resume", {{
      actor: "human",
      note: "Resumed from Watch Ghost Hands UI"
    }});
    setToast("Resumed handoff " + handoffId);
  }}

  async function abortHandoff(handoffId) {{
    await apiPost("/handoffs/" + encodeURIComponent(handoffId) + "/abort", {{
      actor: "human",
      reason: "Aborted from Watch Ghost Hands UI"
    }});
    setToast("Aborted handoff " + handoffId);
  }}

  async function engageKillSwitch() {{
    await apiPost("/kill-switch", {{}});
    setToast("Kill switch engaged. All surfaces marked ABORTED.");
  }}

  document.getElementById("kill-switch-btn").addEventListener("click", engageKillSwitch);

  function renderSurfaces(surfacesMap, handoffsBySurface) {{
    const root = document.getElementById("surfaces");
    const items = Array.isArray(surfacesMap) ? surfacesMap : Object.values(surfacesMap || {{}});
    if (!items.length) {{
      root.innerHTML = '<div class="empty">No surfaces registered yet. Waiting for frames...</div>';
      return;
    }}
    const existing = new Set();
    for (const s of items) {{
      const id = s.surface_id;
      existing.add(id);
      let card = document.querySelector('[data-surface-id="' + CSS.escape(id) + '"]');
      if (!card) {{
        card = document.createElement("article");
        card.className = "card";
        card.dataset.surfaceId = id;
        card.innerHTML =
          '<div class="card-head">' +
            '<span class="card-title"></span>' +
            '<span class="badge"></span>' +
          '</div>' +
          '<div class="viewport"><img alt="Surface live feed"></div>' +
          '<div class="card-body">' +
            '<div class="narration"></div>' +
            '<div class="meta-row"><span class="fps"></span><span class="seq"></span></div>' +
            '<div class="actions">' +
              '<button type="button" class="btn-pause">Pause</button>' +
              '<button type="button" class="btn-take">Take Control</button>' +
              '<button type="button" class="btn-resume">Resume</button>' +
            '</div>' +
          '</div>';
        const img = card.querySelector("img");
        img.src = "/surfaces/" + encodeURIComponent(id) + "/stream.mjpeg?token=" + encodeURIComponent(TOKEN);
        card.querySelector(".btn-pause").addEventListener("click", () => pauseSurface(id));
        card.querySelector(".btn-take").addEventListener("click", () => takeControl(id));
        card.querySelector(".btn-resume").addEventListener("click", () => {{
          const pending = card.dataset.pendingHandoffId;
          if (pending) resumeHandoff(pending);
          else setToast("No pending handoff for " + id);
        }});
        root.appendChild(card);
      }}
      card.querySelector(".card-title").textContent = s.title || id;
      const badge = card.querySelector(".badge");
      badge.textContent = s.status || "AUTONOMOUS";
      badge.className = "badge " + badgeClass(s.status || "AUTONOMOUS");
      card.querySelector(".narration").textContent = s.step_narration || "Waiting for step...";
      card.querySelector(".fps").textContent = "Live FPS: " + (Number(s.live_fps || 0).toFixed(1));
      card.querySelector(".seq").textContent = "Frame #" + (s.frame_seq || 0);
      const pendingHandoff = handoffsBySurface[id];
      card.dataset.pendingHandoffId = pendingHandoff ? pendingHandoff.handoff_id : "";
      const resumeBtn = card.querySelector(".btn-resume");
      resumeBtn.disabled = !pendingHandoff;
    }}
    for (const el of Array.from(root.querySelectorAll("[data-surface-id]"))) {{
      if (!existing.has(el.dataset.surfaceId)) el.remove();
    }}
  }}

  function renderHandoffs(handoffs) {{
    const root = document.getElementById("handoffs-list");
    const pending = (handoffs || []).filter(h => h.status === "pending");
    if (!pending.length) {{
      root.textContent = "No pending handoffs.";
      return;
    }}
    root.innerHTML = "";
    for (const h of pending) {{
      const row = document.createElement("div");
      row.className = "handoff-row";
      const info = document.createElement("span");
      info.textContent = h.surface_id + " | " + h.wall_reason + " | " + (h.step_narration || "");
      const btns = document.createElement("span");
      btns.className = "actions";
      const rBtn = document.createElement("button");
      rBtn.type = "button";
      rBtn.className = "btn-resume";
      rBtn.textContent = "Resume";
      rBtn.addEventListener("click", () => resumeHandoff(h.handoff_id));
      const aBtn = document.createElement("button");
      aBtn.type = "button";
      aBtn.className = "btn-kill";
      aBtn.textContent = "Abort";
      aBtn.addEventListener("click", () => abortHandoff(h.handoff_id));
      btns.appendChild(rBtn);
      btns.appendChild(aBtn);
      row.appendChild(info);
      row.appendChild(btns);
      root.appendChild(row);
    }}
  }}

  async function refresh() {{
    try {{
      const [statusRes, handoffsRes] = await Promise.all([
        fetch("/api/status", {{ headers: authHeaders }}),
        fetch("/api/handoffs?status=pending", {{ headers: authHeaders }})
      ]);
      if (!statusRes.ok) return;
      const status = await statusRes.json();
      const hData = handoffsRes.ok ? await handoffsRes.json() : {{ handoffs: [] }};
      document.getElementById("focus-status").textContent = status.focus_status || {json.dumps(FOCUS_STATUS_TEXT)};
      document.getElementById("target-fps").textContent = Number(status.target_fps || {target_fps:.1f}).toFixed(1);
      document.getElementById("pending-count").textContent = String(status.pending_handoffs_count || 0);
      const bySurface = {{}};
      for (const h of (hData.handoffs || [])) {{
        if (!bySurface[h.surface_id]) bySurface[h.surface_id] = h;
      }}
      renderSurfaces(status.surfaces, bySurface);
      renderHandoffs(hData.handoffs || []);
    }} catch (_err) {{
      setToast("Disconnected from local Watch server.");
    }}
  }}

  refresh();
  setInterval(refresh, 1000);
}})();
</script>
</body>
</html>
"""


class WatchServer:
    """Authenticated, loopback-only HTTP server for Watch Ghost Hands PiP UI."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        handoff_queue: HandoffQueue | None = None,
        repo_root: Path | str = ".",
        target_fps: float = 4.0,
        token: str | None = None,
        notifier: Any = None,
        upload_url: str | None = None,
        relay_url: str | None = None,
    ) -> None:
        self.host = validate_loopback_host(host)
        if upload_url is not None:
            validate_no_external_upload(upload_url)
        if relay_url is not None:
            validate_no_external_upload(relay_url)
        self.upload_url = upload_url
        self.relay_url = relay_url
        self.port = int(port)
        self.repo_root = Path(repo_root)
        initial_fps = max(MIN_FPS, float(target_fps))
        self.aimd = AimdBackpressureController(
            initial_fps=initial_fps,
            min_fps=MIN_FPS,
            max_fps=None,
            auto_telemetry=True,
        )
        self.token = token if token else secrets.token_urlsafe(32)
        self.handoff_queue = handoff_queue if handoff_queue is not None else HandoffQueue(
            repo_root=self.repo_root
        )
        self.notifier = notifier
        self.mosaic = MosaicPipControlCenter(
            notifier=notifier,
            aimd=self.aimd,
            repo_root=self.repo_root,
        )
        self.kill_switch_path = self.repo_root / ".ops" / "ghost_hands_kill_switch"

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._surfaces: dict[str, _SurfaceState] = {}
        self._kill_switch_engaged = False
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._sync_pending_handoffs_to_mosaic()

    def _sync_pending_handoffs_to_mosaic(self) -> None:
        """Mirror any pre-existing pending handoffs into surfaces and Mosaic v2 tiles at startup."""
        try:
            pending = self.handoff_queue.list_handoffs(status="pending")
        except Exception:  # noqa: BLE001
            return
        for item in pending:
            sid = str(item.get("surface_id") or "").strip()
            if not sid:
                continue
            wall_reason = str(item.get("wall_reason") or DEFAULT_TAKE_CONTROL_REASON)
            narration = str(item.get("step_narration") or "")
            self.register_surface(
                sid,
                title=sid,
                status=_format_paused_status(wall_reason),
                step_narration=narration,
            )

    @property
    def target_fps(self) -> float:
        return self.aimd.current_target_fps()

    @target_fps.setter
    def target_fps(self, value: float) -> None:
        with self.aimd._lock:
            self.aimd.current_fps = max(self.aimd.min_fps, float(value))

    @property
    def server_port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self.port

    @property
    def base_url(self) -> str:
        host_fmt = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host_fmt}:{self.server_port}"

    @property
    def authenticated_url(self) -> str:
        return f"{self.base_url}/?token={self.token}"

    @property
    def csrf_token(self) -> str:
        return self.mosaic.csrf_token

    @property
    def is_running(self) -> bool:
        return self._httpd is not None and self._thread is not None and self._thread.is_alive()

    @property
    def kill_switch_engaged(self) -> bool:
        with self._lock:
            return self._kill_switch_engaged

    @property
    def capture_airlock_dir(self) -> Path:
        return self.repo_root / ".ops" / "captures"

    def save_airlocked_capture(self, capture_path: str | Path, data: bytes) -> Path:
        resolved = resolve_airlocked_capture_path(capture_path, repo_root=self.repo_root)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{resolved.name}.",
            suffix=".tmp",
            dir=str(resolved.parent),
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(bytes(data))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, resolved)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return resolved

    def start(self) -> None:
        with self._lock:
            if self.is_running:
                return
            server_cls = _IPv6ThreadingHTTPServer if ":" in self.host else ThreadingHTTPServer
            handler_cls = self._make_handler()
            httpd = server_cls((self.host, self.port), handler_cls)
            httpd.daemon_threads = True
            self._httpd = httpd
            thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.1},
                name="ghost-hands-watch-server",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def stop(self) -> None:
        with self._cond:
            httpd = self._httpd
            thread = self._thread
            self._httpd = None
            self._thread = None
            self._cond.notify_all()
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.stop()

    def _ensure_mosaic_tile(
        self,
        surface_id: str,
        *,
        lane_id: str = "",
        label: str = "",
        surface: str = "desktop",
        state: str = "autonomous",
        seat_id: str = "",
        seat_kind: str = "desktop",
        read_only: bool = True,
    ) -> dict[str, Any]:
        return self.mosaic.register_tile(
            surface_id,
            lane_id=lane_id or surface_id,
            label=label or surface_id,
            surface=surface,
            state=state,
            seat_id=seat_id,
            seat_kind=seat_kind,
            read_only=read_only,
        )

    def _get_mosaic_tile_state(self, surface_id: str) -> str | None:
        snap = self.mosaic.get_state_snapshot()
        for tile in snap.get("tiles", []):
            if tile.get("tile_id") == surface_id:
                return str(tile.get("state") or "")
        return None

    def register_surface(
        self,
        surface_id: str,
        *,
        title: str = "",
        status: str = "AUTONOMOUS",
        step_narration: str = "",
        surface: str = "desktop",
        lane_id: str = "",
        seat_id: str = "",
        seat_kind: str = "desktop",
        read_only: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(surface_id, str) or not surface_id.strip():
            raise ValueError("surface_id must be a non-empty string.")
        validated_status = _validate_surface_status(status)
        sid = surface_id.strip()
        mosaic_state = _status_to_mosaic_state(validated_status)
        with self._cond:
            tile_state = self._get_mosaic_tile_state(sid)
            locked_in_mosaic = tile_state in {"tier_b_paused", "takeover_pending", "human_in_control"}
            state = self._surfaces.get(sid)
            if state is None:
                state = _SurfaceState(
                    surface_id=sid,
                    title=title,
                    status=validated_status,
                    step_narration=step_narration,
                )
                self._surfaces[sid] = state
            else:
                if title:
                    state.title = title
                # Fail-closed: re-registration cannot strip paused/human-controlled status.
                if not (locked_in_mosaic and validated_status == "AUTONOMOUS"):
                    state.status = validated_status
                if step_narration:
                    state.step_narration = step_narration
                state.updated_utc = _utc_now_iso()

            self._ensure_mosaic_tile(
                sid,
                lane_id=lane_id or sid,
                label=title or state.title or sid,
                surface=surface,
                state=mosaic_state if not locked_in_mosaic else tile_state,
                seat_id=seat_id,
                seat_kind=seat_kind,
                read_only=read_only,
            )
            if validated_status.startswith(_PAUSED_STATUS_PREFIX):
                raw_wall = validated_status[len(_PAUSED_STATUS_PREFIX) :].strip()
                v2_wall = _map_wall_reason_to_v2_wall_type(raw_wall)
                if v2_wall is not None and self.mosaic.is_autonomous(sid):
                    self.mosaic.trigger_tier_b_pause(
                        sid,
                        wall_type=v2_wall,
                        reason=step_narration or f"Tier-B hard wall: {v2_wall}",
                        actor="watch_server",
                        notify=False,
                    )
            self._cond.notify_all()
            return state.to_public_dict()

    def update_frame(
        self,
        surface_id: str,
        frame_bytes: bytes,
        *,
        content_type: str = "image/jpeg",
        step_narration: str | None = None,
    ) -> bool:
        if not isinstance(surface_id, str) or not surface_id.strip():
            raise ValueError("surface_id must be a non-empty string.")
        sid = surface_id.strip()
        raw = bytes(frame_bytes)
        digest = hashlib.sha256(raw).hexdigest()
        now = time.monotonic()

        with self._cond:
            state = self._surfaces.get(sid)
            if state is None:
                state = _SurfaceState(surface_id=sid)
                self._surfaces[sid] = state
                self._ensure_mosaic_tile(sid, label=sid, surface="desktop", state="autonomous")
            elif self._get_mosaic_tile_state(sid) is None:
                self._ensure_mosaic_tile(
                    sid,
                    label=state.title or sid,
                    surface="desktop",
                    state=_status_to_mosaic_state(state.status),
                )

            dirty = digest != state.frame_hash or state.frame_bytes is None
            if step_narration is not None:
                state.step_narration = step_narration
            if dirty:
                state.frame_bytes = raw
                state.content_type = content_type
                state.frame_hash = digest
                state.frame_seq += 1
                state.last_frame_ts = now
                state._frame_times.append(now)
                cutoff = now - 2.0
                state._frame_times = [ts for ts in state._frame_times if ts >= cutoff]
                if len(state._frame_times) >= 2:
                    span = max(0.001, state._frame_times[-1] - state._frame_times[0])
                    state.live_fps = (len(state._frame_times) - 1) / span
                else:
                    state.live_fps = self.target_fps
                state.updated_utc = _utc_now_iso()
                self.mosaic.push_frame(sid, raw, content_type=content_type)
                self._cond.notify_all()
            elif step_narration is not None:
                state.updated_utc = _utc_now_iso()
                self._cond.notify_all()
            return dirty

    def set_surface_status(
        self,
        surface_id: str,
        status: str,
        *,
        step_narration: str | None = None,
        actor: str = "ghost_hands",
        explicit_resume: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(surface_id, str) or not surface_id.strip():
            raise ValueError("surface_id must be a non-empty string.")
        validated_status = _validate_surface_status(status)
        sid = surface_id.strip()
        with self._cond:
            state = self._surfaces.get(sid)
            if state is None:
                state = _SurfaceState(surface_id=sid)
                self._surfaces[sid] = state
                self._ensure_mosaic_tile(sid, label=sid, surface="desktop", state="autonomous")
            elif self._get_mosaic_tile_state(sid) is None:
                self._ensure_mosaic_tile(
                    sid,
                    label=state.title or sid,
                    surface="desktop",
                    state="autonomous",
                )

            tile_state = self._get_mosaic_tile_state(sid)
            locked_control = tile_state in {"tier_b_paused", "takeover_pending", "human_in_control"}
            if validated_status == "AUTONOMOUS":
                if locked_control:
                    if explicit_resume or actor == "human":
                        self.mosaic.resume_tile(
                            sid,
                            actor=actor,
                            reason=step_narration or "explicit_resume",
                            csrf_token_verified=False,
                        )
                    else:
                        # Fail-closed: background worker status updates cannot release
                        # paused/takeover/human-control ownership.
                        if step_narration is not None:
                            state.step_narration = step_narration
                        state.updated_utc = _utc_now_iso()
                        self._cond.notify_all()
                        return state.to_public_dict()
            elif validated_status == "VERIFIED":
                if locked_control:
                    # Fail-closed: worker completion cannot overwrite HUMAN_CONTROL / paused state.
                    state.updated_utc = _utc_now_iso()
                    self._cond.notify_all()
                    return state.to_public_dict()
                if tile_state == "autonomous":
                    self.mosaic.complete_tile(
                        sid,
                        actor=actor,
                        reason=step_narration or "surface_verified",
                        csrf_token_verified=False,
                    )
            elif validated_status == "ABORTED":
                if tile_state != "error":
                    self.mosaic.abort_tile(
                        sid,
                        actor=actor,
                        reason=step_narration or "surface_aborted",
                        csrf_token_verified=False,
                    )
            elif validated_status.startswith(_PAUSED_STATUS_PREFIX):
                raw_wall = validated_status[len(_PAUSED_STATUS_PREFIX) :].strip()
                v2_wall = _map_wall_reason_to_v2_wall_type(raw_wall)
                if v2_wall is not None and tile_state == "autonomous":
                    self.mosaic.trigger_tier_b_pause(
                        sid,
                        wall_type=v2_wall,
                        reason=step_narration or f"Tier-B hard wall: {v2_wall}",
                        actor=actor,
                        notify=False,
                    )

            state.status = validated_status
            if step_narration is not None:
                state.step_narration = step_narration
            state.updated_utc = _utc_now_iso()
            self._cond.notify_all()
            return state.to_public_dict()

    def acknowledge_worker_suspension(
        self,
        surface_id: str,
        *,
        worker_id: str = "worker",
        epoch: int | None = None,
        reason: str = "worker_suspended_at_action_boundary",
        csrf_token_verified: bool = False,
    ) -> tuple[dict[str, Any], Any]:
        """Forward a worker suspension acknowledgment to Mosaic v2."""
        return self.mosaic.acknowledge_worker_suspension(
            surface_id,
            worker_id=worker_id,
            epoch=epoch,
            reason=reason,
            csrf_token_verified=csrf_token_verified,
        )

    def get_mission_control_feed(self) -> dict[str, Any]:
        feed = self.mosaic.get_multi_seat_feed_snapshot()
        feed["loopback_host"] = self.host
        feed["base_url"] = self.base_url
        feed["kill_switch_engaged"] = self.kill_switch_engaged
        feed["focus_status"] = FOCUS_STATUS_TEXT
        return feed

    def get_status_payload(self) -> dict[str, Any]:
        pending_handoffs = self.handoff_queue.list_handoffs(status="pending")
        mosaic_snap = self.mosaic.get_state_snapshot()
        aimd_snap = mosaic_snap["aimd"]
        with self._lock:
            surfaces = {
                sid: state.to_public_dict() for sid, state in self._surfaces.items()
            }
            kill_engaged = self._kill_switch_engaged
        return {
            "ok": True,
            "focus_status": FOCUS_STATUS_TEXT,
            "kill_switch_engaged": kill_engaged,
            "target_fps": aimd_snap["current_fps"],
            "max_fps": aimd_snap["max_fps"],
            "pacing_mode": aimd_snap["pacing_mode"],
            "aimd": aimd_snap,
            "live_capture": mosaic_snap.get("live_capture"),
            "surfaces": surfaces,
            "pending_handoffs_count": len(pending_handoffs),
            "mosaic_tile_count": mosaic_snap["tile_count"],
        }

    def _engage_kill_switch(self) -> dict[str, Any]:
        with self._cond:
            self._kill_switch_engaged = True
            ts = _utc_now_iso()
            for sid, state in self._surfaces.items():
                state.status = "ABORTED"
                state.updated_utc = ts
                if self._get_mosaic_tile_state(sid) is not None:
                    self.mosaic.abort_tile(
                        sid,
                        actor="kill_switch",
                        reason="watch_server_kill_switch",
                    )
            for tile in self.mosaic.get_state_snapshot().get("tiles", []):
                tid = str(tile.get("tile_id") or "")
                if tid and tile.get("state") != "error":
                    self.mosaic.abort_tile(
                        tid,
                        actor="kill_switch",
                        reason="watch_server_kill_switch",
                    )
            self._cond.notify_all()
        payload = json.dumps(
            {
                "engaged": True,
                "timestamp_utc": _utc_now_iso(),
                "reason": "watch_server_kill_switch",
            },
            indent=2,
        ) + "\n"
        _atomic_write_text(self.kill_switch_path, payload)
        return {
            "ok": True,
            "kill_switch_engaged": True,
            "kill_switch_path": str(self.kill_switch_path),
        }

    def _extract_token(self, handler: BaseHTTPRequestHandler, query: dict[str, list[str]]) -> str:
        auth_header = handler.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            return auth_header[7:].strip()
        token_vals = query.get("token")
        if token_vals:
            return token_vals[0]
        return ""

    def _is_authorized(self, handler: BaseHTTPRequestHandler, query: dict[str, list[str]]) -> bool:
        candidate = self._extract_token(handler, query)
        if not candidate:
            return False
        return hmac.compare_digest(candidate, self.token)

    def _get_frame_snapshot(self, surface_id: str) -> tuple[bytes, str, dict[str, Any]]:
        with self._lock:
            state = self._surfaces.get(surface_id)
            if state is None:
                return (
                    _PLACEHOLDER_PNG,
                    "image/png",
                    {
                        "surface_id": surface_id,
                        "status": "AUTONOMOUS",
                        "step_narration": "",
                        "frame_seq": 0,
                        "frame_hash": "",
                        "live_fps": 0.0,
                        "updated_utc": _utc_now_iso(),
                        "kill_switch_engaged": self._kill_switch_engaged,
                    },
                )
            data = state.frame_bytes if state.frame_bytes is not None else _PLACEHOLDER_PNG
            ctype = state.content_type if state.frame_bytes is not None else "image/png"
            meta = state.to_public_dict()
            meta["kill_switch_engaged"] = self._kill_switch_engaged
            return data, ctype, meta

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        watch_server = self

        class _WatchRequestHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _read_json_body(self) -> dict[str, Any]:
                length_raw = self.headers.get("Content-Length")
                if not length_raw:
                    return {}
                try:
                    length = int(length_raw)
                except ValueError as exc:
                    raise ValueError("Invalid Content-Length header.") from exc
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                if not raw:
                    return {}
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise TypeError("JSON body must be an object.")
                return parsed

            def _require_auth(self, query: dict[str, list[str]]) -> bool:
                if watch_server._is_authorized(self, query):
                    return True
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
                return False

            def _require_csrf(self, body: dict[str, Any]) -> bool:
                origin = self.headers.get("Origin")
                host = self.headers.get("Host")
                if not validate_loopback_origin(origin, host):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "non_loopback_origin_or_host"},
                    )
                    return False
                provided = self.headers.get("X-CSRF-Token") or body.get("csrf_token")
                if not verify_csrf_token(watch_server.csrf_token, provided):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "invalid_csrf_token"},
                    )
                    return False
                return True

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)

                if not self._require_auth(query):
                    return

                if path == "/":
                    html_bytes = _build_dashboard_html(
                        watch_server.token, watch_server.target_fps
                    ).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_bytes)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(html_bytes)
                    return

                if path in {"/mosaic", "/v2/mosaic"}:
                    html_bytes = watch_server.mosaic.build_mosaic_html(
                        watch_server.token
                    ).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_bytes)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(html_bytes)
                    return

                if path == "/api/v2/mosaic/state":
                    self._send_json(HTTPStatus.OK, watch_server.mosaic.get_state_snapshot())
                    return

                if path == "/api/v2/mosaic/events":
                    self._stream_v2_mosaic_sse(query)
                    return

                if path == "/api/v2/mission-control/feed":
                    if not validate_loopback_origin(
                        self.headers.get("Origin"),
                        self.headers.get("Host"),
                    ):
                        self._send_json(
                            HTTPStatus.FORBIDDEN,
                            {"ok": False, "error": "non_loopback_origin_or_host"},
                        )
                        return
                    self._send_json(HTTPStatus.OK, watch_server.get_mission_control_feed())
                    return

                if path == "/api/v2/mission-control/stream.sse":
                    if not validate_loopback_origin(
                        self.headers.get("Origin"),
                        self.headers.get("Host"),
                    ):
                        self._send_json(
                            HTTPStatus.FORBIDDEN,
                            {"ok": False, "error": "non_loopback_origin_or_host"},
                        )
                        return
                    self._stream_v2_mission_control_sse(query)
                    return

                m_v2_mjpeg = _RE_V2_TILE_MJPEG.match(path)
                if m_v2_mjpeg:
                    tile_id = unquote(m_v2_mjpeg.group(1))
                    self._stream_v2_tile_mjpeg(tile_id, query)
                    return

                if path in {"/api/status", "/health"}:
                    self._send_json(HTTPStatus.OK, watch_server.get_status_payload())
                    return

                if path == "/api/handoffs":
                    status_filter = query.get("status", ["all"])[0].strip().lower()
                    if status_filter not in _VALID_HANDOFF_FILTERS:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": f"invalid status filter: {status_filter!r}"},
                        )
                        return
                    items = watch_server.handoff_queue.list_handoffs(status=status_filter)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "count": len(items), "handoffs": items},
                    )
                    return

                m_mjpeg = _RE_SURFACE_STREAM_MJPEG.match(path)
                if m_mjpeg:
                    surface_id = unquote(m_mjpeg.group(1))
                    self._stream_mjpeg(surface_id, query)
                    return

                m_sse = _RE_SURFACE_STREAM_SSE.match(path)
                if m_sse:
                    surface_id = unquote(m_sse.group(1))
                    self._stream_sse(surface_id, query)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})

            def _stream_mjpeg(self, surface_id: str, query: dict[str, list[str]]) -> None:
                explicit_fps: float | None = None
                if "fps" in query:
                    try:
                        parsed_fps = float(query["fps"][0])
                        if parsed_fps <= 0:
                            raise ValueError("fps must be > 0")
                        explicit_fps = max(MIN_FPS, parsed_fps)
                    except ValueError:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "invalid fps parameter"},
                        )
                        return
                max_frames: int | None = None
                if "max_frames" in query:
                    try:
                        max_frames = int(query["max_frames"][0])
                        if max_frames < 1:
                            raise ValueError("max_frames must be >= 1")
                    except ValueError:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "invalid max_frames parameter"},
                        )
                        return

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Connection", "close")
                self.end_headers()

                sent = 0
                try:
                    while True:
                        t0 = time.monotonic()
                        frame_bytes, content_type, _ = watch_server._get_frame_snapshot(surface_id)
                        header = (
                            f"--frame\r\n"
                            f"Content-Type: {content_type}\r\n"
                            f"Content-Length: {len(frame_bytes)}\r\n\r\n"
                        ).encode("ascii")
                        self.wfile.write(header)
                        self.wfile.write(frame_bytes)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                        elapsed_ms = (time.monotonic() - t0) * 1000.0
                        aimd_state = watch_server.aimd.record_delivery(
                            latency_ms=elapsed_ms,
                            sample_telemetry=True,
                        )
                        sent += 1
                        if max_frames is not None and sent >= max_frames:
                            break
                        if not watch_server.is_running:
                            break
                        fps = (
                            explicit_fps
                            if explicit_fps is not None
                            else max(MIN_FPS, float(aimd_state["current_fps"]))
                        )
                        time.sleep(1.0 / fps)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            def _stream_sse(self, surface_id: str, query: dict[str, list[str]]) -> None:
                max_events: int | None = None
                if "max_events" in query:
                    try:
                        max_events = int(query["max_events"][0])
                        if max_events < 1:
                            raise ValueError("max_events must be >= 1")
                    except ValueError:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "invalid max_events parameter"},
                        )
                        return

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                sent = 0
                last_sig: tuple[Any, ...] | None = None
                try:
                    while True:
                        _, _, meta = watch_server._get_frame_snapshot(surface_id)
                        sig = (
                            meta.get("status"),
                            meta.get("step_narration"),
                            meta.get("frame_seq"),
                            meta.get("kill_switch_engaged"),
                        )
                        if sig != last_sig or sent == 0:
                            event_bytes = (f"data: {json.dumps(meta)}\n\n").encode()
                            self.wfile.write(event_bytes)
                            self.wfile.flush()
                            last_sig = sig
                            sent += 1
                            if max_events is not None and sent >= max_events:
                                break
                        if not watch_server.is_running:
                            break
                        with watch_server._cond:
                            watch_server._cond.wait(timeout=0.5)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            def _stream_v2_tile_mjpeg(self, tile_id: str, query: dict[str, list[str]]) -> None:
                try:
                    watch_server.mosaic.get_tile_frame(tile_id)
                except UnknownTileError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                    return

                max_frames: int | None = None
                if "max_frames" in query:
                    try:
                        max_frames = int(query["max_frames"][0])
                        if max_frames < 1:
                            raise ValueError("max_frames must be >= 1")
                    except ValueError:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "invalid max_frames parameter"},
                        )
                        return

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Connection", "close")
                self.end_headers()

                sent = 0
                try:
                    while True:
                        t0 = time.monotonic()
                        frame_bytes, content_type, _ = watch_server.mosaic.get_tile_frame(tile_id)
                        header = (
                            f"--frame\r\n"
                            f"Content-Type: {content_type}\r\n"
                            f"Content-Length: {len(frame_bytes)}\r\n\r\n"
                        ).encode("ascii")
                        self.wfile.write(header)
                        self.wfile.write(frame_bytes)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                        elapsed_ms = (time.monotonic() - t0) * 1000.0
                        aimd_state = watch_server.mosaic.aimd.record_delivery(
                            latency_ms=elapsed_ms,
                            sample_telemetry=True,
                        )
                        sent += 1
                        if max_frames is not None and sent >= max_frames:
                            break
                        if not watch_server.is_running:
                            break
                        fps = max(0.5, float(aimd_state["current_fps"]))
                        time.sleep(1.0 / fps)
                except (BrokenPipeError, ConnectionResetError, OSError, UnknownTileError):
                    return

            def _stream_v2_mosaic_sse(self, query: dict[str, list[str]]) -> None:
                max_events: int | None = None
                if "max_events" in query:
                    try:
                        max_events = int(query["max_events"][0])
                        if max_events < 1:
                            raise ValueError("max_events must be >= 1")
                    except ValueError:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "invalid max_events parameter"},
                        )
                        return

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                sent = 0
                last_seq = -1
                try:
                    while True:
                        snap = watch_server.mosaic.get_state_snapshot()
                        seq = int(snap["event_seq"])
                        if seq != last_seq or sent == 0:
                            event_bytes = f"data: {json.dumps(snap)}\n\n".encode()
                            self.wfile.write(event_bytes)
                            self.wfile.flush()
                            last_seq = seq
                            sent += 1
                            if max_events is not None and sent >= max_events:
                                break
                        if not watch_server.is_running:
                            break
                        watch_server.mosaic.wait_for_event(last_seq, timeout=0.5)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            def _stream_v2_mission_control_sse(self, query: dict[str, list[str]]) -> None:
                max_events: int | None = None
                if "max_events" in query:
                    try:
                        max_events = int(query["max_events"][0])
                        if max_events < 1:
                            raise ValueError("max_events must be >= 1")
                    except ValueError:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "invalid max_events parameter"},
                        )
                        return

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                sent = 0
                last_seq = -1
                try:
                    while True:
                        feed = watch_server.get_mission_control_feed()
                        seq = int(feed["event_seq"])
                        if seq != last_seq or sent == 0:
                            event_bytes = f"data: {json.dumps(feed)}\n\n".encode()
                            self.wfile.write(event_bytes)
                            self.wfile.flush()
                            last_seq = seq
                            sent += 1
                            if max_events is not None and sent >= max_events:
                                break
                        if not watch_server.is_running:
                            break
                        watch_server.mosaic.wait_for_event(last_seq, timeout=0.5)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)

                if not self._require_auth(query):
                    return

                try:
                    body = self._read_json_body()
                except (ValueError, TypeError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                for url_key in ("upload_url", "relay_url", "external_endpoint"):
                    candidate_url = body.get(url_key)
                    if candidate_url:
                        try:
                            validate_no_external_upload(str(candidate_url))
                        except LocalPrivacyAirlockError:
                            self._send_json(
                                HTTPStatus.FORBIDDEN,
                                {"ok": False, "error": "external_upload_blocked_by_privacy_airlock"},
                            )
                            return

                if path == "/kill-switch":
                    result = watch_server._engage_kill_switch()
                    self._send_json(HTTPStatus.OK, result)
                    return

                m_v2_pause = _RE_V2_TILE_PAUSE.match(path)
                if m_v2_pause:
                    if not self._require_csrf(body):
                        return
                    tile_id = unquote(m_v2_pause.group(1))
                    wall_type = str(body.get("wall_type", ""))
                    reason = str(body.get("reason", ""))
                    actor = str(body.get("actor", "ghost_hands"))
                    audio_cue = bool(body.get("audio_cue", True))
                    auto_pip = bool(body.get("auto_pip", True))
                    try:
                        tile, receipt = watch_server.mosaic.trigger_tier_b_pause(
                            tile_id,
                            wall_type=wall_type,
                            reason=reason,
                            actor=actor,
                            csrf_token_verified=True,
                            audio_cue=audio_cue,
                            auto_pip=auto_pip,
                        )
                    except InvalidWallTypeError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                        return
                    except UnknownTileError as exc:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                        return
                    except InvalidTransitionError as exc:
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
                        return
                    with watch_server._cond:
                        s_state = watch_server._surfaces.get(tile_id)
                        if s_state is None:
                            s_state = _SurfaceState(surface_id=tile_id, title=tile.get("label", tile_id))
                            watch_server._surfaces[tile_id] = s_state
                        s_state.status = _format_paused_status(wall_type)
                        s_state.step_narration = reason or s_state.step_narration
                        s_state.updated_utc = _utc_now_iso()
                        watch_server._cond.notify_all()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "tile": tile,
                            "receipt": receipt.to_dict(),
                            "focus_stolen": False,
                            "cursor_stolen": False,
                            "handoff_status": tile["handoff_status"],
                            "worker_acknowledged": tile["worker_acknowledged"],
                            "control_transfer_completed": tile["control_transfer_completed"],
                        },
                    )
                    return

                m_v2_take = _RE_V2_TILE_TAKE_CONTROL.match(path)
                if m_v2_take:
                    if not self._require_csrf(body):
                        return
                    tile_id = unquote(m_v2_take.group(1))
                    actor = str(body.get("actor", "human"))
                    reason = str(body.get("reason", "human_take_control"))
                    try:
                        tile, receipt = watch_server.mosaic.take_control(
                            tile_id,
                            actor=actor,
                            reason=reason,
                            csrf_token_verified=True,
                        )
                    except UnknownTileError as exc:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                        return
                    except InvalidTransitionError as exc:
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
                        return
                    http_status = (
                        HTTPStatus.OK
                        if tile.get("control_transfer_completed")
                        else HTTPStatus.ACCEPTED
                    )
                    self._send_json(
                        http_status,
                        {
                            "ok": True,
                            "tile": tile,
                            "receipt": receipt.to_dict(),
                            "handoff_status": tile["handoff_status"],
                            "worker_acknowledged": tile["worker_acknowledged"],
                            "control_transfer_completed": tile["control_transfer_completed"],
                        },
                    )
                    return

                m_v2_ack = _RE_V2_TILE_ACK_SUSPENSION.match(path)
                if m_v2_ack:
                    if not self._require_csrf(body):
                        return
                    tile_id = unquote(m_v2_ack.group(1))
                    worker_id = str(body.get("worker_id", "worker"))
                    raw_epoch = body.get("epoch")
                    epoch = int(raw_epoch) if raw_epoch is not None else None
                    reason = str(body.get("reason", "worker_suspended_at_action_boundary"))
                    try:
                        tile, receipt = watch_server.acknowledge_worker_suspension(
                            tile_id,
                            worker_id=worker_id,
                            epoch=epoch,
                            reason=reason,
                            csrf_token_verified=True,
                        )
                    except UnknownTileError as exc:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                        return
                    except InvalidTransitionError as exc:
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "tile": tile,
                            "receipt": receipt.to_dict(),
                            "handoff_status": tile["handoff_status"],
                            "worker_acknowledged": tile["worker_acknowledged"],
                            "control_transfer_completed": tile["control_transfer_completed"],
                        },
                    )
                    return

                m_v2_resume = _RE_V2_TILE_RESUME.match(path)
                if m_v2_resume:
                    if not self._require_csrf(body):
                        return
                    tile_id = unquote(m_v2_resume.group(1))
                    actor = str(body.get("actor", "human"))
                    reason = str(body.get("reason", "human_resumed"))
                    try:
                        tile, receipt = watch_server.mosaic.resume_tile(
                            tile_id,
                            actor=actor,
                            reason=reason,
                            csrf_token_verified=True,
                        )
                    except UnknownTileError as exc:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                        return
                    except InvalidTransitionError as exc:
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
                        return
                    with watch_server._cond:
                        s_state = watch_server._surfaces.get(tile_id)
                        if s_state is not None:
                            s_state.status = "AUTONOMOUS"
                            s_state.step_narration = reason or s_state.step_narration
                            s_state.updated_utc = _utc_now_iso()
                            watch_server._cond.notify_all()
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "tile": tile, "receipt": receipt.to_dict()},
                    )
                    return

                m_v2_complete = _RE_V2_TILE_COMPLETE.match(path)
                if m_v2_complete:
                    if not self._require_csrf(body):
                        return
                    tile_id = unquote(m_v2_complete.group(1))
                    actor = str(body.get("actor", "ghost_hands"))
                    reason = str(body.get("reason", "lane_completed"))
                    try:
                        tile, receipt = watch_server.mosaic.complete_tile(
                            tile_id,
                            actor=actor,
                            reason=reason,
                            csrf_token_verified=True,
                        )
                    except UnknownTileError as exc:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                        return
                    except InvalidTransitionError as exc:
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
                        return
                    with watch_server._cond:
                        s_state = watch_server._surfaces.get(tile_id)
                        if s_state is not None:
                            s_state.status = "VERIFIED"
                            s_state.step_narration = reason or s_state.step_narration
                            s_state.updated_utc = _utc_now_iso()
                            watch_server._cond.notify_all()
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "tile": tile, "receipt": receipt.to_dict()},
                    )
                    return

                m_v2_pip = _RE_V2_TILE_PIP.match(path)
                if m_v2_pip:
                    if not self._require_csrf(body):
                        return
                    tile_id = unquote(m_v2_pip.group(1))
                    pinned = bool(body.get("pinned", True))
                    try:
                        result = watch_server.mosaic.set_pip(
                            tile_id,
                            pinned=pinned,
                            csrf_token_verified=True,
                        )
                    except UnknownTileError as exc:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, **result})
                    return

                m_pause = _RE_SURFACE_PAUSE.match(path)
                if m_pause:
                    surface_id = unquote(m_pause.group(1))
                    wall_reason = body.get("wall_reason", DEFAULT_TAKE_CONTROL_REASON)
                    step_narration = str(body.get("step_narration", ""))
                    notes = str(body.get("notes", ""))
                    try:
                        handoff = watch_server.handoff_queue.pause_surface(
                            surface_id,
                            str(wall_reason),
                            step_narration=step_narration,
                            notes=notes,
                            notifier=watch_server.notifier,
                        )
                    except ValueError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                        return
                    surface = watch_server.set_surface_status(
                        surface_id,
                        _format_paused_status(handoff["wall_reason"]),
                        step_narration=step_narration if step_narration else None,
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "handoff": handoff, "surface": surface},
                    )
                    return

                m_take = _RE_SURFACE_TAKE_CONTROL.match(path)
                if m_take:
                    surface_id = unquote(m_take.group(1))
                    wall_reason = str(body.get("wall_reason") or DEFAULT_TAKE_CONTROL_REASON)
                    step_narration = str(body.get("step_narration", "Human takeover requested"))
                    notes = str(body.get("notes", "Take Control clicked"))

                    pending = [
                        h
                        for h in watch_server.handoff_queue.list_handoffs(status="pending")
                        if h.get("surface_id") == surface_id
                    ]
                    if pending:
                        handoff = pending[0]
                    else:
                        try:
                            handoff = watch_server.handoff_queue.pause_surface(
                                surface_id,
                                wall_reason,
                                step_narration=step_narration,
                                notes=notes,
                                notifier=watch_server.notifier,
                            )
                        except ValueError as exc:
                            self._send_json(
                                HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
                            )
                            return
                    surface = watch_server.set_surface_status(
                        surface_id,
                        _format_paused_status(handoff["wall_reason"]),
                        step_narration=step_narration if step_narration else None,
                    )
                    mosaic_tile: dict[str, Any] | None = None
                    try:
                        mosaic_tile, _ = watch_server.mosaic.take_control(
                            surface_id,
                            actor=str(body.get("actor", "human")),
                            reason=step_narration,
                            csrf_token_verified=False,
                        )
                    except (UnknownTileError, InvalidTransitionError):
                        snap = watch_server.mosaic.get_state_snapshot()
                        for t in snap.get("tiles", []):
                            if t.get("tile_id") == surface_id:
                                mosaic_tile = t
                                break
                    handoff_status = (
                        str(mosaic_tile.get("handoff_status", "pending_worker_ack"))
                        if mosaic_tile is not None
                        else "pending_worker_ack"
                    )
                    worker_acked = (
                        bool(mosaic_tile.get("worker_acknowledged", False))
                        if mosaic_tile is not None
                        else False
                    )
                    transfer_done = (
                        bool(mosaic_tile.get("control_transfer_completed", False))
                        if mosaic_tile is not None
                        else False
                    )
                    http_status = HTTPStatus.OK if transfer_done else HTTPStatus.ACCEPTED
                    self._send_json(
                        http_status,
                        {
                            "ok": True,
                            "handoff": handoff,
                            "surface": surface,
                            "mosaic_tile": mosaic_tile,
                            "handoff_status": handoff_status,
                            "worker_acknowledged": worker_acked,
                            "control_transfer_completed": transfer_done,
                        },
                    )
                    return

                m_ack = _RE_SURFACE_ACK_SUSPENSION.match(path)
                if m_ack:
                    surface_id = unquote(m_ack.group(1))
                    worker_id = str(body.get("worker_id", "worker"))
                    raw_epoch = body.get("epoch")
                    epoch = int(raw_epoch) if raw_epoch is not None else None
                    reason = str(body.get("reason", "worker_suspended_at_action_boundary"))
                    try:
                        tile, receipt = watch_server.acknowledge_worker_suspension(
                            surface_id,
                            worker_id=worker_id,
                            epoch=epoch,
                            reason=reason,
                            csrf_token_verified=False,
                        )
                    except UnknownTileError as exc:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                        return
                    except InvalidTransitionError as exc:
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "tile": tile,
                            "receipt": receipt.to_dict(),
                            "handoff_status": tile["handoff_status"],
                            "worker_acknowledged": tile["worker_acknowledged"],
                            "control_transfer_completed": tile["control_transfer_completed"],
                        },
                    )
                    return

                m_resume = _RE_HANDOFF_RESUME.match(path)
                if m_resume:
                    handoff_id = unquote(m_resume.group(1))
                    actor = str(body.get("actor", "human"))
                    note = str(body.get("note", ""))
                    try:
                        handoff = watch_server.handoff_queue.resume_handoff(
                            handoff_id, actor=actor, note=note
                        )
                    except KeyError:
                        self._send_json(
                            HTTPStatus.NOT_FOUND,
                            {"ok": False, "error": f"handoff not found: {handoff_id}"},
                        )
                        return
                    except ValueError as exc:
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {"ok": False, "error": str(exc)},
                        )
                        return
                    sid = handoff["surface_id"]
                    if not watch_server.handoff_queue.is_surface_paused(sid):
                        watch_server.set_surface_status(
                            sid,
                            "AUTONOMOUS",
                            step_narration=note or None,
                            actor=actor,
                            explicit_resume=True,
                        )
                    self._send_json(HTTPStatus.OK, {"ok": True, "handoff": handoff})
                    return

                m_abort = _RE_HANDOFF_ABORT.match(path)
                if m_abort:
                    handoff_id = unquote(m_abort.group(1))
                    actor = str(body.get("actor", "human"))
                    reason = str(body.get("reason", ""))
                    try:
                        handoff = watch_server.handoff_queue.abort_handoff(
                            handoff_id, actor=actor, reason=reason
                        )
                    except KeyError:
                        self._send_json(
                            HTTPStatus.NOT_FOUND,
                            {"ok": False, "error": f"handoff not found: {handoff_id}"},
                        )
                        return
                    except ValueError as exc:
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {"ok": False, "error": str(exc)},
                        )
                        return
                    watch_server.set_surface_status(handoff["surface_id"], "ABORTED")
                    self._send_json(HTTPStatus.OK, {"ok": True, "handoff": handoff})
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})

        return _WatchRequestHandler
