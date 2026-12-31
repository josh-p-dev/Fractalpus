"""Private Local/LAN RSS 2.0 + iTunes Podcast Feed Server.

Pure Python 3.10+ stdlib only (optional ``qrcode`` package for terminal QR codes).
Serves podcast episodes directly from disk over loopback (``127.0.0.1``) or local
LAN with RFC 9110 HTTP Byte-Range seeking and strict path traversal protection.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import socket
import threading
import wave
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree as ET

AUDIO_MIME_TYPES: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
}

ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ET.register_namespace("itunes", ITUNES_NS)

DEFAULT_FEED_TITLE = "Fractalpus Commute Briefings"
DEFAULT_FEED_DESCRIPTION = "Private local/LAN podcast feed served directly from disk."
DEFAULT_FEED_GENERATOR = "Fractalpus Private Local Feed"

_RANGE_HEADER_RE = re.compile(r"^bytes=(\d*)-(\d*)$", re.IGNORECASE)
_STREAM_CHUNK_BYTES = 65536
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_XML_ILLEGAL_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WIN_DRIVE_BACKSLASH_RE = re.compile(r"[A-Za-z]:\\(?:[^\s\"'<>|]+\\)*[^\s\"'<>|]*")
_WIN_DRIVE_SLASH_RE = re.compile(r"[A-Za-z]:/(?:[^\s\"'<>|]+/)*[^\s\"'<>|]*")
_POSIX_HOME_RE = re.compile(r"/(?:Users|home)/[^\s\"'<>|]+")


@dataclass(frozen=True, slots=True)
class Episode:
    """Discovered local audio episode with RSS/iTunes metadata."""

    rel_path: str
    file_path: Path
    title: str
    description: str
    mime_type: str
    length: int
    guid: str
    pub_date: str
    mtime: float
    duration_seconds: float | None = None


def _is_hidden_rel_path(rel_path: Path) -> bool:
    return any(part.startswith(".") for part in rel_path.parts)


def _validate_loopback_host(host: str) -> str:
    """Enforce strict localhost-only binding; reject non-loopback hosts."""
    cleaned = str(host).strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if cleaned not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"Non-loopback bind host rejected (localhost only): {host!r}"
        )
    return cleaned


def _sanitize_xml_text(value: str) -> str:
    """Strip illegal XML 1.0 control characters."""
    return _XML_ILLEGAL_CTRL_RE.sub("", value)


def _strip_host_paths(value: str) -> str:
    """Strip machine-local host paths (Windows drives, Unix/macOS home dirs)."""
    sanitized = _WIN_DRIVE_BACKSLASH_RE.sub("[local-path]", value)
    sanitized = _WIN_DRIVE_SLASH_RE.sub("[local-path]", sanitized)
    return _POSIX_HOME_RE.sub("[local-path]", sanitized)


def _sanitize_feed_text(value: str) -> str:
    """Strip illegal XML 1.0 control characters and machine-local host paths."""
    return _sanitize_xml_text(_strip_host_paths(value))


def _rfc2822_from_timestamp(ts: float) -> str:
    return format_datetime(datetime.fromtimestamp(ts, tz=timezone.utc), usegmt=True)


def _coerce_pub_date(raw: Any, fallback_mtime: float) -> str:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            return _rfc2822_from_timestamp(float(raw))
        except (OSError, OverflowError, ValueError):
            return _rfc2822_from_timestamp(fallback_mtime)
    if isinstance(raw, str) and raw.strip():
        text = _sanitize_xml_text(raw).strip()
        try:
            iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
            dt = datetime.fromisoformat(iso_candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return format_datetime(dt.astimezone(timezone.utc), usegmt=True)
        except ValueError:
            pass
        try:
            dt = parsedate_to_datetime(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return format_datetime(dt.astimezone(timezone.utc), usegmt=True)
        except (TypeError, ValueError, IndexError, OverflowError):
            return _rfc2822_from_timestamp(fallback_mtime)
    return _rfc2822_from_timestamp(fallback_mtime)


def _measure_wav_duration(path: Path) -> float | None:
    try:
        with wave.open(str(path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            if rate > 0:
                return round(frames / float(rate), 3)
    except (OSError, wave.Error, EOFError):
        return None
    return None


def _read_sidecar_metadata(audio_path: Path) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    folder_meta = audio_path.parent / "metadata.json"
    if folder_meta.is_file():
        try:
            loaded = json.loads(folder_meta.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                meta.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass

    stem_meta = audio_path.with_suffix(".json")
    if stem_meta.is_file():
        try:
            loaded = json.loads(stem_meta.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                meta.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass

    if not meta.get("description"):
        show_notes = audio_path.parent / "show_notes.md"
        if show_notes.is_file():
            try:
                notes_text = show_notes.read_text(encoding="utf-8", errors="replace").strip()
                if notes_text:
                    meta["description"] = notes_text[:2000]
            except OSError:
                pass
    return meta


def _parse_duration_seconds(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val >= 0 else None
    if isinstance(raw, str) and raw.strip():
        try:
            val = float(raw.strip())
            return val if val >= 0 else None
        except ValueError:
            return None
    return None


def _format_itunes_duration(seconds: float) -> str:
    total = max(0, round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _default_title_from_stem(stem: str) -> str:
    return stem.replace("_", " ").replace("-", " ").strip() or stem


def discover_episodes(episodes_dir: str | Path = ".ops/podcasts") -> list[Episode]:
    """Recursively discover audio episodes under ``episodes_dir``, sorted newest-first."""
    root = Path(episodes_dir)
    if not root.is_dir():
        return []

    episodes: list[Episode] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        if _is_hidden_rel_path(rel):
            continue
        suffix = path.suffix.lower()
        mime_type = AUDIO_MIME_TYPES.get(suffix)
        if mime_type is None:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue

        rel_posix = rel.as_posix()
        size = int(stat.st_size)
        mtime = float(stat.st_mtime)
        guid_seed = f"{rel_posix}:{size}".encode()
        guid = hashlib.sha256(guid_seed).hexdigest()[:24]

        sidecar = _read_sidecar_metadata(path)
        title = str(sidecar.get("title") or _default_title_from_stem(path.stem)).strip()
        description = str(
            sidecar.get("description") or f"Local audio briefing: {title}"
        ).strip()
        pub_date = _coerce_pub_date(sidecar.get("pub_date"), mtime)
        duration = _parse_duration_seconds(sidecar.get("duration_seconds"))
        if duration is None and suffix == ".wav":
            duration = _measure_wav_duration(path)

        episodes.append(
            Episode(
                rel_path=rel_posix,
                file_path=path,
                title=title,
                description=description,
                mime_type=mime_type,
                length=size,
                guid=guid,
                pub_date=pub_date,
                mtime=mtime,
                duration_seconds=duration,
            )
        )

    episodes.sort(key=lambda ep: (ep.mtime, ep.rel_path), reverse=True)
    return episodes


def build_rss_feed_xml(
    episodes: list[Episode],
    base_url: str,
    *,
    title: str = DEFAULT_FEED_TITLE,
    description: str = DEFAULT_FEED_DESCRIPTION,
    language: str = "en-us",
) -> str:
    """Build a valid RSS 2.0 + iTunes XML feed document."""
    clean_base = base_url.rstrip("/")
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")

    clean_title = _sanitize_feed_text(title)
    clean_description = _sanitize_feed_text(description)
    clean_language = _sanitize_xml_text(language)
    ET.SubElement(channel, "title").text = clean_title
    ET.SubElement(channel, "link").text = f"{clean_base}/feed.xml"
    ET.SubElement(channel, "description").text = clean_description
    ET.SubElement(channel, "language").text = clean_language
    last_build = (
        _coerce_pub_date(episodes[0].pub_date, episodes[0].mtime)
        if episodes
        else format_datetime(datetime.now(timezone.utc), usegmt=True)
    )
    ET.SubElement(channel, "lastBuildDate").text = last_build
    ET.SubElement(channel, "generator").text = DEFAULT_FEED_GENERATOR
    ET.SubElement(channel, f"{{{ITUNES_NS}}}summary").text = clean_description
    ET.SubElement(channel, f"{{{ITUNES_NS}}}explicit").text = "false"

    for ep in episodes:
        item = ET.SubElement(channel, "item")
        ep_title = _sanitize_feed_text(ep.title)
        ep_description = _sanitize_feed_text(ep.description)
        ET.SubElement(item, "title").text = ep_title
        ET.SubElement(item, "description").text = ep_description
        ET.SubElement(item, "pubDate").text = _coerce_pub_date(ep.pub_date, ep.mtime)
        guid_el = ET.SubElement(item, "guid", {"isPermaLink": "false"})
        guid_el.text = _sanitize_xml_text(ep.guid)

        quoted_rel = quote(ep.rel_path, safe="/")
        enclosure_url = f"{clean_base}/episodes/{quoted_rel}"
        ET.SubElement(
            item,
            "enclosure",
            {
                "url": enclosure_url,
                "length": str(ep.length),
                "type": ep.mime_type,
            },
        )
        ET.SubElement(item, f"{{{ITUNES_NS}}}summary").text = ep_description
        if ep.duration_seconds is not None:
            ET.SubElement(item, f"{{{ITUNES_NS}}}duration").text = _format_itunes_duration(
                ep.duration_seconds
            )

    xml_body = ET.tostring(rss, encoding="unicode", xml_declaration=True)
    return xml_body


def detect_lan_ip() -> str:
    """Best-effort detection of the host's primary LAN IPv4 address."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            # Does not send packets; selects the outbound interface IPv4 address.
            sock.connect(("192.0.2.1", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    try:
        hostname = socket.gethostname()
        ip = socket.gethostbyname(hostname)
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return "127.0.0.1"


def parse_byte_range(range_header: str, total_size: int) -> tuple[int, int] | None:
    """Parse a single RFC 9110 ``Range: bytes=...`` header.

    Returns ``(start, end)`` inclusive bounds on success, or ``None`` if the
    range is malformed or unsatisfiable for ``total_size``.
    """
    if total_size <= 0:
        return None
    header = (range_header or "").strip()
    if "," in header:
        return None
    match = _RANGE_HEADER_RE.match(header)
    if not match:
        return None
    start_str, end_str = match.group(1), match.group(2)
    if not start_str and not end_str:
        return None

    if not start_str:
        # Suffix-byte-range-spec: bytes=-N
        try:
            suffix_len = int(end_str)
        except ValueError:
            return None
        if suffix_len <= 0:
            return None
        start = max(0, total_size - suffix_len)
        return (start, total_size - 1)

    try:
        start = int(start_str)
    except ValueError:
        return None
    if start < 0 or start >= total_size:
        return None

    if not end_str:
        return (start, total_size - 1)

    try:
        end = int(end_str)
    except ValueError:
        return None
    if end < start:
        return None
    return (start, min(end, total_size - 1))


def _resolve_episode_path(episodes_dir: Path, raw_rel_path: str) -> tuple[Path | None, int]:
    """Safely resolve an episode path under ``episodes_dir``.

    Returns ``(resolved_path, 200)`` on success, or ``(None, status_code)``
    with ``403`` for traversal attempts and ``404`` for missing files.
    """
    if "\x00" in raw_rel_path or "\\" in raw_rel_path:
        return None, HTTPStatus.FORBIDDEN
    decoded = unquote(raw_rel_path)
    if "\x00" in decoded or "\\" in decoded:
        return None, HTTPStatus.FORBIDDEN
    if decoded.startswith("/"):
        return None, HTTPStatus.FORBIDDEN

    rel_parts = Path(decoded).parts
    if any(part in ("..", "") for part in rel_parts) or any(
        part.startswith(".") for part in rel_parts
    ):
        return None, HTTPStatus.FORBIDDEN

    root_resolved = episodes_dir.resolve()
    try:
        candidate = (root_resolved / decoded).resolve()
    except OSError:
        return None, HTTPStatus.FORBIDDEN

    if not candidate.is_relative_to(root_resolved):
        return None, HTTPStatus.FORBIDDEN
    if not candidate.is_file():
        return None, HTTPStatus.NOT_FOUND
    if candidate.suffix.lower() not in AUDIO_MIME_TYPES:
        return None, HTTPStatus.NOT_FOUND
    return candidate, HTTPStatus.OK


class _PodcastFeedHandler(BaseHTTPRequestHandler):
    """HTTP handler serving RSS 2.0 XML, health JSON, and byte-range audio files."""

    server: PodcastFeedServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_HEAD(self) -> None:
        self._dispatch(send_body=False)

    def do_GET(self) -> None:
        self._dispatch(send_body=True)

    def _send_bytes(
        self,
        body: bytes,
        *,
        status: int = HTTPStatus.OK,
        content_type: str = "application/octet-stream",
        extra_headers: dict[str, str] | None = None,
        send_body: bool = True,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for key, val in extra_headers.items():
                self.send_header(key, val)
        self.end_headers()
        if send_body and body:
            self.wfile.write(body)

    def _dispatch(self, *, send_body: bool) -> None:
        parsed = urlsplit(self.path)
        req_path = parsed.path

        if req_path in ("/", "/feed.xml", "/rss.xml"):
            episodes = discover_episodes(self.server.episodes_dir)
            xml_text = build_rss_feed_xml(
                episodes,
                self.server.base_url,
                title=self.server.feed_title,
                description=self.server.feed_description,
            )
            self._send_bytes(
                xml_text.encode("utf-8"),
                status=HTTPStatus.OK,
                content_type="application/rss+xml; charset=utf-8",
                extra_headers={"Cache-Control": "no-store"},
                send_body=send_body,
            )
            return

        if req_path == "/health":
            episodes = discover_episodes(self.server.episodes_dir)
            payload = json.dumps(
                {
                    "ok": True,
                    "episodes": len(episodes),
                    "feed_url": self.server.feed_url,
                    "local_only": True,
                }
            ).encode("utf-8")
            self._send_bytes(
                payload,
                status=HTTPStatus.OK,
                content_type="application/json; charset=utf-8",
                extra_headers={"Cache-Control": "no-store"},
                send_body=send_body,
            )
            return

        if req_path.startswith("/episodes/"):
            raw_rel = req_path[len("/episodes/") :]
            target, status = _resolve_episode_path(self.server.episodes_dir, raw_rel)
            if target is None:
                msg = b"Forbidden\n" if status == HTTPStatus.FORBIDDEN else b"Not Found\n"
                self._send_bytes(
                    msg,
                    status=status,
                    content_type="text/plain; charset=utf-8",
                    send_body=send_body,
                )
                return
            self._serve_audio_file(target, send_body=send_body)
            return

        self._send_bytes(
            b"Not Found\n",
            status=HTTPStatus.NOT_FOUND,
            content_type="text/plain; charset=utf-8",
            send_body=send_body,
        )

    def _serve_audio_file(self, file_path: Path, *, send_body: bool) -> None:
        try:
            total_size = int(file_path.stat().st_size)
        except OSError:
            self._send_bytes(
                b"Not Found\n",
                status=HTTPStatus.NOT_FOUND,
                content_type="text/plain; charset=utf-8",
                send_body=send_body,
            )
            return

        mime_type = AUDIO_MIME_TYPES.get(file_path.suffix.lower(), "application/octet-stream")
        range_header = self.headers.get("Range")

        if range_header is not None:
            parsed_range = parse_byte_range(range_header, total_size)
            if parsed_range is None:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes */{total_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = parsed_range
            content_length = (end - start) + 1
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Type", mime_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
            self.send_header("Content-Length", str(content_length))
            self.end_headers()
            if send_body and content_length > 0:
                self._stream_slice(file_path, start, content_length)
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(total_size))
        self.end_headers()
        if send_body and total_size > 0:
            self._stream_slice(file_path, 0, total_size)

    def _stream_slice(self, file_path: Path, offset: int, length: int) -> None:
        remaining = length
        try:
            with file_path.open("rb") as fh:
                fh.seek(offset)
                while remaining > 0:
                    chunk = fh.read(min(_STREAM_CHUNK_BYTES, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


class PodcastFeedServer(ThreadingHTTPServer):
    """Threaded private local/LAN RSS 2.0 + Byte-Range podcast HTTP server."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        episodes_dir: str | Path,
        *,
        feed_title: str = DEFAULT_FEED_TITLE,
        feed_description: str = DEFAULT_FEED_DESCRIPTION,
        advertise_host: str | None = None,
    ) -> None:
        validated_host = _validate_loopback_host(server_address[0])
        self.episodes_dir = Path(episodes_dir).resolve()
        self.feed_title = feed_title
        self.feed_description = feed_description
        self._thread: threading.Thread | None = None
        self._stopped = False
        super().__init__((validated_host, server_address[1]), _PodcastFeedHandler)

        bind_host, bind_port = self.server_address[0], self.server_address[1]
        if advertise_host:
            adv_host = _validate_loopback_host(advertise_host)
        else:
            adv_host = str(bind_host)

        self.base_url = f"http://{adv_host}:{bind_port}"
        self.feed_url = f"{self.base_url}/feed.xml"

    def start_background(self) -> None:
        """Start serving requests on a daemon background thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stopped = False
        self._thread = threading.Thread(
            target=self.serve_forever,
            name=f"podcast-feed-{self.server_address[1]}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Gracefully stop the HTTP server and join its worker thread."""
        if self._stopped:
            return
        self._stopped = True
        try:
            if self._thread is not None and self._thread.is_alive():
                self.shutdown()
        finally:
            self.server_close()
            if self._thread is not None and self._thread.is_alive():
                self._thread.join(timeout=5.0)
            self._thread = None

    def __enter__(self) -> PodcastFeedServer:  # noqa: PYI034
        self.start_background()
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.stop()


def start_server(
    episodes_dir: str | Path = ".ops/podcasts",
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    lan: bool = False,
    title: str = DEFAULT_FEED_TITLE,
    description: str = DEFAULT_FEED_DESCRIPTION,
    advertise_host: str | None = None,
) -> tuple[PodcastFeedServer, str]:
    """Create and start a private localhost-only podcast feed server in the background."""
    if lan:
        raise ValueError(
            "LAN binding is disabled; only localhost loopback binding is permitted."
        )
    bind_host = _validate_loopback_host(host)
    server = PodcastFeedServer(
        (bind_host, int(port)),
        episodes_dir,
        feed_title=title,
        feed_description=description,
        advertise_host=advertise_host,
    )
    server.start_background()
    return server, server.feed_url


def render_terminal_qr(url: str) -> str:
    """Render a terminal QR matrix if optional ``qrcode`` is installed, else ASCII card."""
    try:
        import qrcode  # type: ignore[import-not-found]
    except ImportError:
        clean_url = str(url).strip()
        note = "Install optional 'qrcode' package for scannable terminal QR matrix"
        inner_width = max(len(clean_url), len(note), len("Private Podcast Feed")) + 4
        border = "+" + "-" * inner_width + "+"
        lines = [
            border,
            f"| {'Private Podcast Feed'.ljust(inner_width - 2)} |",
            f"| {clean_url.ljust(inner_width - 2)} |",
            f"| {note.ljust(inner_width - 2)} |",
            border,
        ]
        return "\n".join(lines)

    qr = qrcode.QRCode(border=1)
    qr.add_data(url)
    qr.make(fit=True)
    buf = io.StringIO()
    qr.print_ascii(out=buf, invert=True)
    return buf.getvalue().rstrip("\n")


def serve_feed_cli(
    *,
    episodes_dir: str | Path = ".ops/podcasts",
    host: str = "127.0.0.1",
    lan: bool = False,
    port: int = 8787,
    title: str = DEFAULT_FEED_TITLE,
    description: str = DEFAULT_FEED_DESCRIPTION,
    qr: bool = False,
    print_url_only: bool = False,
    as_json: bool = False,
) -> int:
    """CLI entrypoint that starts the feed server and blocks until Ctrl+C."""
    server, feed_url = start_server(
        episodes_dir=episodes_dir,
        host=host,
        port=port,
        lan=lan,
        title=title,
        description=description,
    )
    episodes = discover_episodes(server.episodes_dir)
    scope = "LAN (local network only)" if (lan or host == "0.0.0.0") else "loopback (this machine only)"

    try:
        if print_url_only:
            print(feed_url, flush=True)
        elif as_json:
            payload: dict[str, Any] = {
                "ok": True,
                "feed_url": feed_url,
                "episodes": len(episodes),
                "episodes_dir": server.episodes_dir.name,
                "scope": scope,
                "local_only": True,
            }
            if qr:
                payload["qr"] = render_terminal_qr(feed_url)
            print(json.dumps(payload, indent=2, sort_keys=True), flush=True)
        else:
            print(f"Fractalpus Private Podcast Feed ({scope})", flush=True)
            print(f"Feed URL:  {feed_url}", flush=True)
            print(f"Episodes:  {len(episodes)} from {server.episodes_dir.name}", flush=True)
            print("Privacy:   Local/LAN direct-from-disk server (zero public cloud exposure).", flush=True)
            if qr:
                print(flush=True)
                print(render_terminal_qr(feed_url), flush=True)
            print("Press Ctrl+C to stop.", flush=True)

        stop_event = threading.Event()
        while not stop_event.is_set():
            stop_event.wait(timeout=1.0)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return os.EX_OK if hasattr(os, "EX_OK") else 0


__all__ = [
    "AUDIO_MIME_TYPES",
    "DEFAULT_FEED_DESCRIPTION",
    "DEFAULT_FEED_TITLE",
    "Episode",
    "PodcastFeedServer",
    "build_rss_feed_xml",
    "detect_lan_ip",
    "discover_episodes",
    "parse_byte_range",
    "render_terminal_qr",
    "serve_feed_cli",
    "start_server",
]
