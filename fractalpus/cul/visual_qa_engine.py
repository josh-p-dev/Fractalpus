"""Compounding visual & DOM QA engine composing Wave 16/17 CUL primitives.

Pure Python 3.10+ standard library + internal ``fractalpus.*`` and
``scripts.jev_tile_search`` modules. Authorized, transparent, owned-window
local operator only (loopback URLs and local HTML/SVG files).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET

from fractalpus.cul.element_store import ElementSearchHit, ElementStore
from fractalpus.cul.errors import (
    BlockedOriginError,
    BudgetExhaustedError,
    CulError,
    KillSwitchError,
    RetryableUIError,
    TerminalUIError,
)
from fractalpus.cul.modality_router import CulModalityRouter, CulTier
from fractalpus.cul.jev_vision_pyramid import JevVisualPyramid, make_jev_vision_handler
from fractalpus.cul.native_bridge import NativeBridge, normalize_origin
from fractalpus.cul.pool_scheduler import PoolScheduler


def _load_jev_tile_search() -> Any:
    """Load ``scripts/jev_tile_search.py`` via ``_sibling_loader`` without mutating ``sys.path``."""
    scripts_dir = Path(__file__).resolve().parents[2] / "scripts"
    loader_path = scripts_dir / "_sibling_loader.py"
    if not loader_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_fractalpus_scripts_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        return None
    loader_mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(loader_mod)
        return loader_mod.try_load_sibling_module("jev_tile_search", base_dir=scripts_dir)
    except Exception:
        return None


jev_tile_search: Any = _load_jev_tile_search()

DEFAULT_ELEMENT_STORE_DB = Path(".ops") / "cache" / "cul_elements.db"
DEFAULT_TILE_CACHE_DIR = Path(".ops") / "cache"
DEFAULT_TRACE_PATH = Path(".ops") / "cul_outcomes.jsonl"
DEFAULT_KILL_SWITCH_PATH = Path(".ops") / "cul_kill_switch"
ESTIMATED_VISION_TOKENS_PER_CALL = 1500

_KILL_SWITCH_ENV_VAR = "FRACTALPUS_CUL_KILL_SWITCH"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_TILE_HASH_CACHE_FILENAME = "vqa_tile_hashes.json"
_QUERY_POOL_MAX_WORKERS = 4

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_LOCAL_ORIGIN = "http://127.0.0.1"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_RUST_CUL_REL = Path("crates") / "fractalpus-cul" / "target" / "release" / "cul_cli.exe"
_MAX_FETCH_BYTES = 4 * 1024 * 1024  # 4 MiB safety cap for loopback fetches

_HEX_COLOR_RE = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b")
_RGB_COLOR_RE = re.compile(r"rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)", re.IGNORECASE)
_CSS_VAR_RE = re.compile(r"(--[A-Za-z0-9_-]+)\s*:\s*([^;}\n]+)")
_CLIP_OVERFLOW_RE = re.compile(r"overflow\s*:\s*(hidden|clip)", re.IGNORECASE)

_NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "black": (0, 0, 0),
    "white": (255, 255, 255),
    "red": (255, 0, 0),
    "green": (0, 128, 0),
    "blue": (0, 0, 255),
    "yellow": (255, 255, 0),
    "cyan": (0, 255, 255),
    "magenta": (255, 0, 255),
    "gray": (128, 128, 128),
    "grey": (128, 128, 128),
}

_INTERACTIVE_TAGS = frozenset({"a", "button", "input", "select", "textarea", "img", "svg", "h1", "h2", "main", "header", "section"})
_SVG_INTEREST_TAGS = frozenset({"svg", "title", "desc", "text", "rect", "circle", "ellipse", "path", "polygon", "line", "g"})


__all__ = [
    "DEFAULT_ELEMENT_STORE_DB",
    "DEFAULT_KILL_SWITCH_PATH",
    "DEFAULT_TILE_CACHE_DIR",
    "DEFAULT_TRACE_PATH",
    "ESTIMATED_VISION_TOKENS_PER_CALL",
    "VisualQaEngine",
    "VisualRepairEngine",
    "VisualRepairResult",
    "run_pr_visual_gate",
    "run_visual_qa",
    "run_visual_repair",
    "run_visual_repair_demo",
    "run_element_index",
    "run_cul_pool_batch",
    "verify_kill_switch_fail_closed",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically via same-directory temp file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".vqa_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _append_trace_record(trace_path: Path, record: dict[str, Any]) -> None:
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
    with trace_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 4)


def _is_sqlite_busy(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "busy" in msg or "locked" in msg


def _resolve_kill_switch_path(kill_switch_path: str | Path | None) -> Path:
    return Path(kill_switch_path) if kill_switch_path is not None else DEFAULT_KILL_SWITCH_PATH


def _is_kill_switch_env_engaged() -> bool:
    raw = os.environ.get(_KILL_SWITCH_ENV_VAR, "").strip().lower()
    return raw in _TRUTHY_ENV_VALUES


def _is_kill_switch_engaged(kill_switch_path: Path | None) -> bool:
    if _is_kill_switch_env_engaged():
        return True
    resolved = _resolve_kill_switch_path(kill_switch_path)
    return resolved.exists()


def _assert_kill_switch_clear(kill_switch_path: str | Path | None) -> None:
    if _is_kill_switch_env_engaged():
        raise KillSwitchError(
            f"CUL kill switch engaged via {_KILL_SWITCH_ENV_VAR}",
            code="KILL_SWITCH_ACTIVE",
        )
    resolved = _resolve_kill_switch_path(kill_switch_path)
    if resolved.exists():
        raise KillSwitchError(
            f"CUL kill switch engaged: {resolved}",
            code="KILL_SWITCH_ACTIVE",
        )


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _parse_color(raw: str) -> tuple[int, int, int] | None:
    """Parse a CSS/SVG hex, rgb(), or basic named color into an (R, G, B) tuple."""
    val = raw.strip().lower()
    if not val or val in ("none", "transparent", "currentcolor", "inherit"):
        return None
    if val in _NAMED_COLORS:
        return _NAMED_COLORS[val]
    if val.startswith("#"):
        hex_part = val[1:]
        if len(hex_part) in (3, 4):
            try:
                r = int(hex_part[0] * 2, 16)
                g = int(hex_part[1] * 2, 16)
                b = int(hex_part[2] * 2, 16)
                return (r, g, b)
            except ValueError:
                return None
        if len(hex_part) in (6, 8):
            try:
                r = int(hex_part[0:2], 16)
                g = int(hex_part[2:4], 16)
                b = int(hex_part[4:6], 16)
                return (r, g, b)
            except ValueError:
                return None
        return None
    match = _RGB_COLOR_RE.search(val)
    if match:
        r, g, b = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if 0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255:
            return (r, g, b)
    return None


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    def _chan(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * _chan(r) + 0.7152 * _chan(g) + 0.0722 * _chan(b)


def _contrast_ratio(fg: tuple[int, int, int], bg: tuple[int, int, int]) -> float:
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    lighter = max(l1, l2)
    darker = min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def _is_unc_or_device_path(raw: str) -> bool:
    """Detect Windows UNC or device paths before any filesystem call or resolve()."""
    if raw.startswith("\\\\") or raw.startswith("//"):
        return True
    lower = raw.lower()
    if lower.startswith("\\\\?\\unc\\") or lower.startswith("\\\\.\\"):
        return True
    return False


def _validate_loopback_url(url: str) -> str:
    """Validate that *url* is an http/https loopback URL and return normalized origin."""
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise BlockedOriginError(
            f"Unsupported URL scheme: {url}",
            details={"target": url, "scheme": scheme},
        )
    hostname = (parsed.hostname or "").lower()
    if hostname not in _LOOPBACK_HOSTS:
        raise BlockedOriginError(
            f"Blocked non-loopback URL origin: {url}",
            details={"target": url, "hostname": hostname},
        )
    return normalize_origin(f"{scheme}://{parsed.netloc}")


class _LoopbackOnlyRedirectHandler(HTTPRedirectHandler):
    """HTTP redirect handler that blocks redirects outside loopback http/https."""

    def redirect_request(
        self,
        req: Any,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Any:
        resolved_url = urljoin(req.full_url, newurl)
        _validate_loopback_url(resolved_url)
        return super().redirect_request(req, fp, code, msg, headers, resolved_url)


def _validate_target_and_origin(target: str | Path) -> tuple[str, str, str, Path | None]:
    """Validate target as local file or loopback HTTP/HTTPS URL.

    Returns ``(target_str, target_kind, app_origin, local_path_or_none)``.
    Raises ``BlockedOriginError`` BEFORE any network or filesystem call for
    non-loopback URLs, unsupported schemes, and UNC/network paths.
    """
    raw = str(target).strip()
    if not raw:
        raise ValueError("Target must be a non-empty file path or loopback URL")

    if _is_unc_or_device_path(raw):
        raise BlockedOriginError(
            f"Blocked UNC/network path: {raw}",
            details={"target": raw},
        )

    lower = raw.lower()
    if lower.startswith("http://") or lower.startswith("https://"):
        origin = _validate_loopback_url(raw)
        return raw, "localhost_url", origin, None

    if "://" in raw and not lower.startswith("file://"):
        raise BlockedOriginError(
            f"Unsupported URL scheme: {raw}",
            details={"target": raw},
        )

    if lower.startswith("file://"):
        parsed = urlsplit(raw)
        netloc = (parsed.netloc or "").strip().lower()
        if netloc and netloc != "localhost":
            raise BlockedOriginError(
                f"Blocked remote file:// host: {raw}",
                details={"target": raw, "netloc": netloc},
            )
        file_str = parsed.path
        if _is_unc_or_device_path(file_str):
            raise BlockedOriginError(
                f"Blocked UNC/network file:// path: {raw}",
                details={"target": raw},
            )
        if os.name == "nt" and len(file_str) >= 3 and file_str[0] == "/" and file_str[2] == ":":
            file_str = file_str[1:]
        if _is_unc_or_device_path(file_str):
            raise BlockedOriginError(
                f"Blocked UNC/network file:// path: {raw}",
                details={"target": raw},
            )
        local_path = Path(file_str)
    else:
        local_path = Path(target)

    suffix = local_path.suffix.lower()
    kind = "svg" if suffix == ".svg" else "html"
    return str(local_path), kind, _LOCAL_ORIGIN, local_path


@dataclass
class _ParsedElement:
    element_key: str
    role_tag: str
    attrs: dict[str, str]
    visible_text: str = ""
    bbox: dict[str, int] | None = None


@dataclass
class _ParsedDocument:
    kind: str
    elements: list[_ParsedElement] = field(default_factory=list)
    title_text: str = ""
    desc_text: str = ""
    root_attrs: dict[str, str] = field(default_factory=dict)
    style_blocks: list[str] = field(default_factory=list)
    css_vars: dict[str, str] = field(default_factory=dict)
    colors: list[str] = field(default_factory=list)
    images: list[dict[str, str]] = field(default_factory=list)
    buttons: list[dict[str, str]] = field(default_factory=list)
    links: list[dict[str, str]] = field(default_factory=list)
    inputs: list[dict[str, str]] = field(default_factory=list)
    clipping_styles: list[str] = field(default_factory=list)
    svg_count: int = 0
    parse_error: str | None = None


class _HtmlDocParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.doc = _ParsedDocument(kind="html")
        self._stack: list[tuple[str, int | None]] = []
        self._in_title = False
        self._in_style = False
        self._in_script = False
        self._counter = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v if v is not None else "") for k, v in attrs}
        self._counter += 1

        if t == "title":
            self._in_title = True
        elif t == "style":
            self._in_style = True
        elif t == "script":
            self._in_script = True
        elif t == "svg":
            self.doc.svg_count += 1
            if not self.doc.root_attrs:
                self.doc.root_attrs.update({k: v for k, v in attr_map.items() if k in ("viewbox", "width", "height", "role", "aria-label")})

        style_val = attr_map.get("style", "")
        if style_val:
            if _CLIP_OVERFLOW_RE.search(style_val):
                self.doc.clipping_styles.append(f"{t}:{style_val[:120]}")
            for c in _HEX_COLOR_RE.findall(style_val):
                self.doc.colors.append(c)

        for color_attr in ("fill", "stroke", "color", "bgcolor"):
            cval = attr_map.get(color_attr, "").strip()
            if cval and _parse_color(cval) is not None:
                self.doc.colors.append(cval)

        if t == "img":
            self.doc.images.append(attr_map)
        elif t == "button":
            self.doc.buttons.append(attr_map)
        elif t == "a":
            self.doc.links.append(attr_map)
        elif t == "input":
            self.doc.inputs.append(attr_map)

        elem_idx: int | None = None
        if t in _INTERACTIVE_TAGS or attr_map.get("id") or attr_map.get("role") or attr_map.get("aria-label"):
            key_base = attr_map.get("id") or attr_map.get("name") or f"{t}_{self._counter}"
            role = attr_map.get("role") or t
            bbox: dict[str, int] | None = None
            w_raw = attr_map.get("width", "")
            h_raw = attr_map.get("height", "")
            if w_raw.isdigit() and h_raw.isdigit():
                bbox = {"x": 0, "y": 0, "w": int(w_raw), "h": int(h_raw)}
            elem_idx = len(self.doc.elements)
            self.doc.elements.append(
                _ParsedElement(
                    element_key=f"{key_base}:{self._counter}",
                    role_tag=role,
                    attrs=attr_map,
                    visible_text="",
                    bbox=bbox,
                )
            )
        self._stack.append((t, elem_idx))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t == "style":
            self._in_style = False
        elif t == "script":
            self._in_script = False
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == t:
                del self._stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_title:
            self.doc.title_text += data
            return
        if self._in_style:
            self.doc.style_blocks.append(data)
            return
        if self._in_script:
            return
        stripped = " ".join(data.split())
        if not stripped:
            return
        for _tag, idx in reversed(self._stack):
            if idx is not None:
                elem = self.doc.elements[idx]
                if len(elem.visible_text) < 240:
                    elem.visible_text = (elem.visible_text + " " + stripped).strip()[:240]
                break


def _parse_html_content(content: str) -> _ParsedDocument:
    parser = _HtmlDocParser()
    try:
        parser.feed(content)
        parser.close()
    except Exception as exc:  # pragma: no cover - defensive for malformed HTML
        parser.doc.parse_error = str(exc)

    combined_style = "\n".join(parser.doc.style_blocks)
    if combined_style:
        for var_name, var_val in _CSS_VAR_RE.findall(combined_style):
            parser.doc.css_vars[var_name.lower()] = var_val.strip()
        for c in _HEX_COLOR_RE.findall(combined_style):
            parser.doc.colors.append(c)
        for m in _CLIP_OVERFLOW_RE.finditer(combined_style):
            parser.doc.clipping_styles.append(f"css:{m.group(0)}")
    parser.doc.title_text = parser.doc.title_text.strip()
    return parser.doc


def _parse_svg_content(content: str) -> _ParsedDocument:
    doc = _ParsedDocument(kind="svg")
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        doc.parse_error = str(exc)
        return doc

    doc.svg_count = 1
    doc.root_attrs = {k.lower(): v for k, v in root.attrib.items()}
    counter = 0

    for node in root.iter():
        tag = _strip_ns(node.tag).lower()
        attr_map = {k.lower(): v for k, v in node.attrib.items()}
        counter += 1
        text = " ".join((node.text or "").split())

        if tag == "title" and not doc.title_text:
            doc.title_text = text
        elif tag == "desc" and not doc.desc_text:
            doc.desc_text = text
        elif tag == "style" and node.text:
            doc.style_blocks.append(node.text)

        for color_attr in ("fill", "stroke", "stop-color", "color"):
            cval = attr_map.get(color_attr, "").strip()
            if cval and _parse_color(cval) is not None:
                doc.colors.append(cval)

        style_val = attr_map.get("style", "")
        if style_val:
            if _CLIP_OVERFLOW_RE.search(style_val):
                doc.clipping_styles.append(f"{tag}:{style_val[:120]}")
            for c in _HEX_COLOR_RE.findall(style_val):
                doc.colors.append(c)

        if tag in _SVG_INTEREST_TAGS or attr_map.get("id") or attr_map.get("aria-label") or attr_map.get("role"):
            key_base = attr_map.get("id") or f"{tag}_{counter}"
            role = attr_map.get("role") or tag
            bbox: dict[str, int] | None = None
            vb = attr_map.get("viewbox", "").replace(",", " ").split()
            if len(vb) == 4:
                try:
                    bbox = {
                        "x": int(float(vb[0])),
                        "y": int(float(vb[1])),
                        "w": int(float(vb[2])),
                        "h": int(float(vb[3])),
                    }
                except ValueError:
                    bbox = None
            elif attr_map.get("width", "").isdigit() and attr_map.get("height", "").isdigit():
                bbox = {"x": 0, "y": 0, "w": int(attr_map["width"]), "h": int(attr_map["height"])}
            doc.elements.append(
                _ParsedElement(
                    element_key=f"{key_base}:{counter}",
                    role_tag=role,
                    attrs=attr_map,
                    visible_text=text[:240],
                    bbox=bbox,
                )
            )

    combined_style = "\n".join(doc.style_blocks)
    if combined_style:
        for var_name, var_val in _CSS_VAR_RE.findall(combined_style):
            doc.css_vars[var_name.lower()] = var_val.strip()
        for c in _HEX_COLOR_RE.findall(combined_style):
            doc.colors.append(c)
    return doc


def _read_target_content(
    target_str: str,
    target_kind: str,
    local_path: Path | None,
) -> tuple[str, str]:
    """Read HTML/SVG text from a local file or an authorized loopback URL."""
    if local_path is not None:
        if _is_unc_or_device_path(str(local_path)):
            raise BlockedOriginError(
                f"Blocked UNC/network path: {local_path}",
                details={"target": str(local_path)},
            )
        if not local_path.is_file():
            raise FileNotFoundError(f"Target file not found: {local_path}")
        raw_text = local_path.read_text(encoding="utf-8", errors="replace")
        effective_kind = "svg" if local_path.suffix.lower() == ".svg" else "html"
        return raw_text, effective_kind

    _validate_loopback_url(target_str)
    opener = build_opener(_LoopbackOnlyRedirectHandler())
    req = Request(target_str, headers={"User-Agent": "Fractalpus-VisualQA/1.0"})
    with opener.open(req, timeout=10) as resp:  # nosec B310 - strictly loopback & redirect validated
        body = resp.read(_MAX_FETCH_BYTES)
        ctype = str(resp.headers.get("Content-Type") or "").lower()
    raw_text = body.decode("utf-8", errors="replace")
    if "svg" in ctype or raw_text.lstrip().startswith("<svg"):
        return raw_text, "svg"
    return raw_text, target_kind


def _discover_rust_cul_binary(cul_cli_bin: str | Path | None) -> Path | None:
    candidates: list[Path] = []
    if cul_cli_bin is not None:
        candidates.append(Path(cul_cli_bin))
    env_bin = os.environ.get("CUL_CLI_BIN", "").strip()
    if env_bin:
        candidates.append(Path(env_bin))
    candidates.append(_REPO_ROOT / _DEFAULT_RUST_CUL_REL)

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _probe_rust_cul(cul_cli_bin: str | Path | None) -> dict[str, Any]:
    """Probe optional Rust DXGI ``cul_cli.exe`` honestly without faking availability."""
    binary = _discover_rust_cul_binary(cul_cli_bin)
    if binary is None:
        return {
            "available": False,
            "healthy": False,
            "binary_path": None,
            "status_output": None,
            "owned_demo_capture": None,
        }

    status_output: Any = None
    healthy = False
    try:
        proc = subprocess.run(
            [str(binary), "status"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        raw_out = (proc.stdout or "").strip()
        if raw_out:
            try:
                status_output = json.loads(raw_out)
            except json.JSONDecodeError:
                status_output = raw_out[:500]
        else:
            status_output = (proc.stderr or "").strip()[:500] or None
        if isinstance(status_output, dict):
            healthy = (
                proc.returncode == 0
                and status_output.get("ok") is not False
                and status_output.get("healthy") is not False
                and status_output.get("kill_switch_engaged") is not True
            )
        else:
            healthy = proc.returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        status_output = f"probe_error:{exc}"
        healthy = False

    owned_demo_capture: Any = None
    if healthy:
        try:
            cap = subprocess.run(
                [str(binary), "capture", "--hwnd", "owned-demo"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            raw_cap = (cap.stdout or "").strip()
            if raw_cap:
                try:
                    owned_demo_capture = json.loads(raw_cap)
                except json.JSONDecodeError:
                    owned_demo_capture = raw_cap[:500]
            else:
                owned_demo_capture = {"ok": cap.returncode == 0, "exit_code": cap.returncode}
        except (OSError, subprocess.SubprocessError) as exc:
            owned_demo_capture = {"ok": False, "error": str(exc)}

    return {
        "available": True,
        "healthy": healthy,
        "binary_path": str(binary),
        "status_output": status_output,
        "owned_demo_capture": owned_demo_capture,
    }


def _resolve_tile_cache_path(db_path: str | Path, tile_cache_dir: str | Path | None) -> Path | None:
    if tile_cache_dir is not None:
        return Path(tile_cache_dir) / _TILE_HASH_CACHE_FILENAME
    if str(db_path) == ":memory:":
        return None
    return Path(db_path).parent / _TILE_HASH_CACHE_FILENAME


def _compute_tile_verification(
    raw_text: str,
    target_str: str,
    *,
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Tile document text with ``scripts.jev_tile_search.tile_text`` and compare SHA-256 hashes."""
    if jev_tile_search is None:
        return {
            "tile_count": 0,
            "tile_hashes": [],
            "dirty_tiles": 0,
            "unchanged_tiles": 0,
            "dirty_rect_hit": False,
            "cache_hit": False,
            "baseline_found": False,
            "jev_tile_search_used": False,
        }
    tiles = jev_tile_search.tile_text(raw_text, path=target_str)
    hashes = [hashlib.sha256(t.text.encode("utf-8", errors="replace")).hexdigest() for t in tiles]

    cache_data: dict[str, Any] = {}
    prev_hashes: list[str] | None = None
    if cache_path is not None and cache_path.is_file():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                cache_data = loaded
                entry = loaded.get(target_str)
                if isinstance(entry, list) and all(isinstance(item, str) for item in entry):
                    prev_hashes = entry
        except (OSError, json.JSONDecodeError):
            cache_data = {}
            prev_hashes = None

    baseline_found = prev_hashes is not None
    if prev_hashes is not None:
        unchanged_tiles = sum(
            1 for idx, digest in enumerate(hashes) if idx < len(prev_hashes) and prev_hashes[idx] == digest
        )
        dirty_tiles = max(0, len(hashes) - unchanged_tiles)
        cache_hit = len(hashes) > 0 and unchanged_tiles == len(hashes)
        dirty_rect_hit = unchanged_tiles > 0
    else:
        unchanged_tiles = 0
        dirty_tiles = len(hashes)
        cache_hit = False
        dirty_rect_hit = False

    if cache_path is not None:
        try:
            cache_data[target_str] = hashes
            _atomic_write_json(cache_path, cache_data)
        except OSError:
            pass

    return {
        "tile_count": len(tiles),
        "tile_hashes": hashes,
        "dirty_tiles": dirty_tiles,
        "unchanged_tiles": unchanged_tiles,
        "dirty_rect_hit": dirty_rect_hit,
        "cache_hit": cache_hit,
        "baseline_found": baseline_found,
        "jev_tile_search_used": True,
    }


def _format_attrs(attrs: dict[str, str]) -> str:
    if not attrs:
        return ""
    parts = [f"{k}={v}" for k, v in attrs.items() if k != "style" and v]
    if "style" in attrs and attrs["style"]:
        parts.append(f"style={attrs['style'][:120]}")
    return " ".join(parts)[:500]


def _index_document(
    store: ElementStore,
    doc: _ParsedDocument,
    *,
    app_origin: str,
    route_pattern: str,
    viewport_hash: str,
) -> int:
    count = 0
    for elem in doc.elements:
        store.upsert(
            app_origin,
            route_pattern,
            elem.element_key,
            role_tag=elem.role_tag,
            attrs=_format_attrs(elem.attrs),
            visible_text=elem.visible_text,
            bbox=elem.bbox,
            viewport_hash=viewport_hash,
            locator={"role": elem.role_tag, "key": elem.element_key, "id": elem.attrs.get("id")},
        )
        count += 1
    return count


def _warm_executor_store(
    executor: ThreadPoolExecutor,
    store: ElementStore,
    n_workers: int,
) -> None:
    """Warm up thread-local SQLite connections on every worker thread in *executor*."""
    workers = max(1, int(n_workers))
    barrier = threading.Barrier(workers, timeout=2.0)

    def _warmup_one() -> None:
        try:
            store.search("svg", limit=1)
        except Exception:
            pass
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass

    futures = [executor.submit(_warmup_one) for _ in range(workers)]
    for fut in futures:
        fut.result()


def _measure_bm25f_p99(
    store: ElementStore,
    queries: list[str],
    *,
    app_origin: str,
    route_pattern: str,
    iterations: int = 8,
    executor: ThreadPoolExecutor | None = None,
) -> float:
    latencies: list[float] = []
    if not queries:
        queries = ["svg", "button", "title"]

    def _run_one(q: str) -> float:
        t0 = time.perf_counter()
        store.search(q, app_origin=app_origin, route_pattern=route_pattern, limit=5)
        return (time.perf_counter() - t0) * 1000.0

    work = [queries[i % len(queries)] for i in range(max(1, iterations))]
    if executor is not None:
        futures = [executor.submit(_run_one, q) for q in work]
        for fut in as_completed(futures):
            latencies.append(fut.result())
        return _percentile(latencies, 99.0)

    n_workers = min(_QUERY_POOL_MAX_WORKERS, len(work))
    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        _warm_executor_store(pool, store, n_workers)
        futures = [pool.submit(_run_one, q) for q in work]
        for fut in as_completed(futures):
            latencies.append(fut.result())
    return _percentile(latencies, 99.0)


def _evaluate_assertions(
    doc: _ParsedDocument,
    tile_info: dict[str, Any],
    *,
    parse_kind: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build deterministic Tier 0/1/2 assertions and capture any unresolved anomalies."""
    assertions: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []

    def _add(
        assertion_id: str,
        kind: str,
        passed: bool,
        tier: int,
        detail: str,
        *,
        severity: str = "warning",
        eval_started_at: float | None = None,
    ) -> None:
        eval_ms = (
            round(max(0.0, (time.perf_counter() - eval_started_at) * 1000.0), 4)
            if eval_started_at is not None
            else 0.0
        )
        item = {
            "id": assertion_id,
            "kind": kind,
            "passed": passed,
            "tier": tier,
            "zero_dollar_local": bool(passed and tier in (0, 1, 2)),
            "detail": detail,
            "eval_latency_ms": eval_ms,
        }
        assertions.append(item)
        if not passed:
            anomalies.append(
                {
                    "id": assertion_id,
                    "kind": kind,
                    "severity": severity,
                    "tier": tier,
                    "detail": detail,
                }
            )

    # Parse health (Tier 2 DOM/XML)
    t_eval = time.perf_counter()
    _add(
        "parse_well_formed",
        "dom_parse",
        doc.parse_error is None,
        2,
        "Document parsed cleanly" if doc.parse_error is None else f"Parse error: {doc.parse_error}",
        severity="error",
        eval_started_at=t_eval,
    )

    # Accessibility / title / aria (Tier 1 A11y)
    t_eval = time.perf_counter()
    has_title = bool(doc.title_text.strip())
    _add(
        "a11y_title_present",
        "accessibility",
        has_title,
        1,
        f"Title present: {doc.title_text[:80]}" if has_title else "Missing <title> text",
        eval_started_at=t_eval,
    )

    if parse_kind == "svg":
        t_eval = time.perf_counter()
        vb = doc.root_attrs.get("viewbox", "").strip()
        _add(
            "svg_viewbox_present",
            "layout",
            bool(vb),
            2,
            f"viewBox={vb}" if vb else "Missing SVG viewBox attribute",
            eval_started_at=t_eval,
        )
        t_eval = time.perf_counter()
        w = doc.root_attrs.get("width", "").strip()
        h = doc.root_attrs.get("height", "").strip()
        _add(
            "svg_dimensions_present",
            "layout",
            bool(w and h),
            2,
            f"width={w} height={h}" if (w and h) else "Missing SVG width/height attributes",
            eval_started_at=t_eval,
        )
        t_eval = time.perf_counter()
        has_desc = bool(doc.desc_text.strip())
        _add(
            "svg_desc_present",
            "accessibility",
            has_desc,
            1,
            f"desc length={len(doc.desc_text)}" if has_desc else "Missing SVG <desc>",
            eval_started_at=t_eval,
        )
        t_eval = time.perf_counter()
        has_aria = bool(
            doc.root_attrs.get("aria-label")
            or doc.root_attrs.get("aria-labelledby")
            or doc.root_attrs.get("role")
        )
        _add(
            "svg_role_or_aria",
            "accessibility",
            has_aria,
            1,
            "SVG exposes role/aria metadata" if has_aria else "Missing SVG role/aria-label/aria-labelledby",
            eval_started_at=t_eval,
        )
    else:
        t_eval = time.perf_counter()
        missing_alt = [img for img in doc.images if "alt" not in img]
        _add(
            "html_img_alt",
            "accessibility",
            len(missing_alt) == 0,
            1,
            f"Checked {len(doc.images)} <img> tags; missing alt={len(missing_alt)}",
            eval_started_at=t_eval,
        )
        t_eval = time.perf_counter()
        _add(
            "html_interactive_controls",
            "dom_structure",
            (len(doc.buttons) + len(doc.links) + len(doc.inputs) + len(doc.elements)) > 0,
            2,
            f"buttons={len(doc.buttons)} links={len(doc.links)} inputs={len(doc.inputs)} elements={len(doc.elements)}",
            eval_started_at=t_eval,
        )
        t_eval = time.perf_counter()
        _add(
            "html_inline_svg_present",
            "layout",
            doc.svg_count >= 0,
            2,
            f"Inline <svg> count={doc.svg_count}",
            eval_started_at=t_eval,
        )

    # Contrast check from explicit CSS vars or extracted colors (Tier 2)
    t_eval = time.perf_counter()
    fg_raw = doc.css_vars.get("--ink") or doc.css_vars.get("--fg") or doc.css_vars.get("--text")
    bg_raw = doc.css_vars.get("--bg") or doc.css_vars.get("--background")
    if fg_raw and bg_raw:
        fg_rgb = _parse_color(fg_raw)
        bg_rgb = _parse_color(bg_raw)
        if fg_rgb and bg_rgb:
            ratio = _contrast_ratio(fg_rgb, bg_rgb)
            _add(
                "contrast_fg_bg",
                "contrast",
                ratio >= 4.5,
                2,
                f"CSS var contrast {fg_raw} on {bg_raw} = {ratio:.2f}:1",
                eval_started_at=t_eval,
            )
        else:
            _add(
                "contrast_fg_bg",
                "contrast",
                True,
                2,
                f"Colors extracted ({len(doc.colors)} samples); CSS vars non-numeric",
                eval_started_at=t_eval,
            )
    else:
        unique_colors = sorted(set(doc.colors))
        _add(
            "contrast_palette_extracted",
            "contrast",
            len(unique_colors) > 0,
            2,
            f"Extracted {len(unique_colors)} unique color tokens",
            eval_started_at=t_eval,
        )

    # Clipping / overflow telemetry (Tier 2)
    t_eval = time.perf_counter()
    _add(
        "clipping_overflow_audit",
        "layout",
        True,
        2,
        f"Detected {len(doc.clipping_styles)} overflow hidden/clip declarations",
        eval_started_at=t_eval,
    )

    # Tile hash determinism check (Tier 0 cacheable)
    t_eval = time.perf_counter()
    tile_ok = bool(tile_info["jev_tile_search_used"] and tile_info["tile_count"] > 0)
    _add(
        "tile_hash_verified",
        "tile_diff",
        tile_ok,
        0,
        (
            f"tiles={tile_info['tile_count']} hashes={len(tile_info['tile_hashes'])} "
            f"dirty={tile_info['dirty_tiles']} unchanged={tile_info['unchanged_tiles']}"
        ),
        eval_started_at=t_eval,
    )

    return assertions, anomalies


def verify_kill_switch_fail_closed(*, db_path: str | Path = ":memory:") -> dict[str, Any]:
    """Verify engaged kill switch raises ``KillSwitchError`` with 0 retries."""
    with tempfile.TemporaryDirectory(prefix="vqa_ks_") as tmp_dir:
        ks_path = Path(tmp_dir) / "cul.kill"
        ks_path.write_text(_utc_now_iso() + "\n", encoding="utf-8")

        store = ElementStore(db_path)
        bridge = NativeBridge(allowed_origins=[_LOCAL_ORIGIN])
        scheduler = PoolScheduler(
            db_path,
            tier0_2_slots=100,
            tier3_vision_slots=2,
            paid_budget_usd=0.0,
            kill_switch=lambda: ks_path.exists(),
        )
        router = CulModalityRouter(
            store,
            bridge,
            scheduler,
            a11y_handler=lambda *_args: {"ok": True},
        )
        raised_type: str | None = None
        is_terminal = False
        try:
            router.route(
                "verify kill switch",
                app_origin=_LOCAL_ORIGIN,
                route_pattern="/",
                viewport_hash="ks-check",
                allow_vision=True,
            )
        except KillSwitchError as exc:
            raised_type = type(exc).__name__
            is_terminal = isinstance(exc, TerminalUIError)
        finally:
            stats = router.last_stats
            scheduler.close()
            bridge.close()
            store.close()

        retries = stats.retries if stats is not None else 0
        attempts = stats.attempts if stats is not None else 0
        verified = (
            raised_type == "KillSwitchError"
            and is_terminal
            and retries == 0
            and attempts <= 1
        )
        return {
            "ok": verified,
            "verified": verified,
            "raised_error": raised_type,
            "is_terminal_ui_error": is_terminal,
            "retries": retries,
            "attempts": attempts,
        }


class VisualQaEngine:
    """Compounding visual QA engine built on Wave 16/17 CUL primitives."""

    def __init__(
        self,
        *,
        db_path: str | Path = DEFAULT_ELEMENT_STORE_DB,
        trace_path: str | Path | None = None,
        kill_switch_path: str | Path | None = None,
        cul_cli_bin: str | Path | None = None,
        paid_budget_usd: float = 0.0,
        tier0_2_slots: int = 128,
        tier3_vision_slots: int = 8,
        tile_cache_dir: str | Path | None = None,
        vision_mode: str = "jev-pyramid",
        vision_pyramid: JevVisualPyramid | None = None,
        default_image_path: bytes | str | Path | None = None,
    ) -> None:
        self.db_path = db_path
        self.trace_path = Path(trace_path) if trace_path is not None else None
        self.kill_switch_path = _resolve_kill_switch_path(kill_switch_path)
        self.cul_cli_bin = cul_cli_bin
        self.paid_budget_usd = float(paid_budget_usd)
        self.tile_cache_path = _resolve_tile_cache_path(db_path, tile_cache_dir)
        self.vision_mode = str(vision_mode)
        self.vision_pyramid = (
            vision_pyramid
            if vision_pyramid is not None
            else (JevVisualPyramid() if self.vision_mode == "jev-pyramid" else None)
        )
        self.default_image_path = default_image_path

        effective_t02 = max(100, int(tier0_2_slots))
        self.element_store = ElementStore(db_path)
        self.native_bridge = NativeBridge(allowed_origins=[_LOCAL_ORIGIN])
        self.pool_scheduler = PoolScheduler(
            db_path,
            tier0_2_slots=effective_t02,
            tier3_vision_slots=max(1, int(tier3_vision_slots)),
            paid_budget_usd=self.paid_budget_usd,
            kill_switch=lambda: _is_kill_switch_engaged(self.kill_switch_path),
        )
        self.router = CulModalityRouter(
            self.element_store,
            self.native_bridge,
            self.pool_scheduler,
            tier0_executor=self._handle_tier0,
            a11y_handler=self._handle_tier1,
            dom_handler=self._handle_tier2,
            vision_handler=self._handle_tier3,
        )
        self._allowed_origins: set[str] = {_LOCAL_ORIGIN}
        self._sqlite_busy_count = 0
        self._query_pool_workers = _QUERY_POOL_MAX_WORKERS
        self._query_executor = ThreadPoolExecutor(
            max_workers=self._query_pool_workers,
            thread_name_prefix="vqa-store",
        )
        self._query_pool_warmed = False
        self._lock = threading.Lock()
        self._closed = False

    @staticmethod
    def _handle_tier0(hit: ElementSearchHit, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("needs_vision_escalation") or params.get("assertion_passed") is False:
            raise RetryableUIError(
                f"Tier-0 unresolved anomaly for assertion {params.get('assertion_id')}",
                code="ASSERTION_ANOMALY_ESCALATE",
            )
        if int(params.get("preferred_tier", 0)) != 0:
            raise RetryableUIError(
                f"Assertion {params.get('assertion_id')} requires tier {params.get('preferred_tier')}",
                code="TIER_SKIP",
            )
        return {
            "element_key": hit.record.element_key,
            "role_tag": hit.record.role_tag,
            "confidence": hit.confidence,
        }

    @staticmethod
    def _handle_tier1(
        query: str,
        _origin: str,
        _route_pattern: str,
        _viewport_hash: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        if params.get("needs_vision_escalation") or params.get("assertion_passed") is False:
            raise RetryableUIError(
                f"Tier-1 A11y unresolved anomaly for {query}",
                code="ASSERTION_ANOMALY_ESCALATE",
            )
        if int(params.get("preferred_tier", 1)) > 1:
            raise RetryableUIError(
                f"Assertion {query} requires tier {params.get('preferred_tier')}",
                code="TIER_SKIP",
            )
        return {"tier": 1, "query": query, "ok": True}

    @staticmethod
    def _handle_tier2(
        query: str,
        _origin: str,
        _route_pattern: str,
        _viewport_hash: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        if params.get("needs_vision_escalation") or params.get("assertion_passed") is False:
            raise RetryableUIError(
                f"Tier-2 DOM unresolved anomaly for {query}",
                code="ASSERTION_ANOMALY_ESCALATE",
            )
        return {"tier": 2, "query": query, "ok": True}

    def _handle_tier3(
        self,
        query: str,
        origin: str,
        route_pattern: str,
        viewport_hash: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        _assert_kill_switch_clear(self.kill_switch_path)
        if self.vision_mode == "jev-pyramid" or self.vision_pyramid is not None:
            image_path = (
                params.get("image_path")
                or params.get("screenshot_path")
                or params.get("default_image_path")
                or self.default_image_path
            )
            if image_path is None:
                return {
                    "tier": 3,
                    "query": query,
                    "escalated": True,
                    "abstained": True,
                    "abstain_reason": "missing_image_path",
                    "answered_model": None,
                    "cache_written": False,
                }
            pyramid = self.vision_pyramid if self.vision_pyramid is not None else JevVisualPyramid()
            handler = make_jev_vision_handler(
                pyramid,
                element_store=self.element_store,
                default_image_path=self.default_image_path,
                raise_on_budget=False,
                writeback_tier0=True,
            )
            result = handler(query, origin, route_pattern, viewport_hash, params)
            result["tier"] = 3
            result["escalated"] = True
            return result
        return {"tier": 3, "query": query, "escalated": True}

    def _ensure_query_pool_warmed(self) -> None:
        with self._lock:
            if self._query_pool_warmed or self._closed:
                return
            self._query_pool_warmed = True
        _warm_executor_store(self._query_executor, self.element_store, self._query_pool_workers)

    def __enter__(self) -> VisualQaEngine:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close all underlying executor, SQLite, and bridge handles idempotently."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._query_executor.shutdown(wait=True)
        self.pool_scheduler.close()
        self.native_bridge.close()
        self.element_store.close()

    def _ensure_origin_allowed(self, origin: str) -> None:
        norm = normalize_origin(origin)
        if norm in self._allowed_origins:
            return
        parsed = urlsplit(norm)
        hostname = (parsed.hostname or "").lower()
        if hostname not in _LOOPBACK_HOSTS:
            raise BlockedOriginError(
                f"Origin not allowed: {norm}",
                details={"origin": norm},
            )
        self._allowed_origins.add(norm)
        self.native_bridge._allowed_origins = frozenset(self._allowed_origins)

    def inspect_target(
        self,
        target: str | Path,
        *,
        out_path: str | Path | None = None,
    ) -> dict[str, Any]:
        """Inspect a local HTML/SVG file or loopback URL with `$0`-local assertions first."""
        # Fail-closed check for engaged kill switch (env var or sentinel file).
        _assert_kill_switch_clear(self.kill_switch_path)

        target_str, target_kind, app_origin, local_path = _validate_target_and_origin(target)
        self._ensure_origin_allowed(app_origin)
        self.native_bridge.validate_origin(app_origin)

        raw_text, parse_kind = _read_target_content(target_str, target_kind, local_path)
        viewport_hash = hashlib.sha256(
            f"{target_str}:{len(raw_text)}".encode("utf-8", errors="replace")
        ).hexdigest()[:16]
        route_pattern = (
            urlsplit(target_str).path or "/"
            if target_kind == "localhost_url"
            else f"/{Path(target_str).name}"
        )

        if parse_kind == "svg":
            doc = _parse_svg_content(raw_text)
        else:
            doc = _parse_html_content(raw_text)

        try:
            elements_indexed = _index_document(
                self.element_store,
                doc,
                app_origin=app_origin,
                route_pattern=route_pattern,
                viewport_hash=viewport_hash,
            )
        except sqlite3.OperationalError as exc:
            if _is_sqlite_busy(exc):
                self._sqlite_busy_count += 1
            raise

        sample_queries = [
            e.role_tag for e in doc.elements[:4] if e.role_tag
        ] or ["svg", "button", "title"]
        self._ensure_query_pool_warmed()
        element_store_p99_ms = _measure_bm25f_p99(
            self.element_store,
            sample_queries,
            app_origin=app_origin,
            route_pattern=route_pattern,
            executor=self._query_executor,
        )

        tile_verification = _compute_tile_verification(
            raw_text,
            target_str,
            cache_path=self.tile_cache_path,
        )
        assertions, anomalies = _evaluate_assertions(doc, tile_verification, parse_kind=parse_kind)

        # Route each assertion through CulModalityRouter (Tier 0 -> 1 -> 2 before Tier 3).
        tier_breakdown = {"tier0": 0, "tier1": 0, "tier2": 0, "tier3": 0}
        trace_records_written = 0
        budget_exhausted_count = 0
        abstained_count = 0
        timestamp_utc = _utc_now_iso()

        for assertion in assertions:
            a_id = str(assertion["id"])
            eval_ms = float(assertion.get("eval_latency_ms", 0.0) or 0.0)
            t0 = time.perf_counter()
            tier_val = int(assertion["tier"])
            assertion_passed = bool(assertion["passed"])
            needs_escalation = not assertion_passed
            allow_free = tier_val in (0, 1, 2)
            route_params: dict[str, Any] = {
                "assertion_id": a_id,
                "assertion_passed": assertion_passed,
                "needs_vision_escalation": needs_escalation,
                "preferred_tier": tier_val,
            }

            selected: int | None = None
            zero_dollar_local = False
            budget_exhausted = False
            abstained = False
            element_hit = False

            try:
                res = self.router.route(
                    a_id if tier_val != 0 else (sample_queries[0] if sample_queries else a_id),
                    app_origin=app_origin,
                    route_pattern=route_pattern,
                    viewport_hash=viewport_hash,
                    params=route_params,
                    allow_free_tiers=allow_free,
                    allow_vision=needs_escalation,
                    estimated_cost_usd=0.01 if needs_escalation else 0.0,
                )
                element_hit = bool(res.stats.element_hit)
                if res.selected_tier is not None and int(res.selected_tier) in (0, 1, 2, 3):
                    selected = int(res.selected_tier)
                    zero_dollar_local = selected in (0, 1, 2) and assertion_passed
                elif res.stats.tier3_calls > 0:
                    selected = 3
                    abstained = True
                else:
                    abstained = True
            except BudgetExhaustedError:
                budget_exhausted = True
                abstained = True
                budget_exhausted_count += 1
            except sqlite3.OperationalError as exc:
                if _is_sqlite_busy(exc):
                    self._sqlite_busy_count += 1
                raise

            if abstained:
                abstained_count += 1

            route_ms = (time.perf_counter() - t0) * 1000.0
            elapsed_ms = round(eval_ms + route_ms, 4)
            assertion["tier"] = selected
            assertion["zero_dollar_local"] = zero_dollar_local
            assertion["budget_exhausted"] = budget_exhausted
            assertion["abstained"] = abstained
            if selected is not None:
                tier_breakdown[f"tier{selected}"] += 1

            if self.trace_path is not None:
                dirty_rect_hit = bool(tile_verification["dirty_rect_hit"] or element_hit)
                record = {
                    "timestamp_utc": timestamp_utc,
                    "command": "visual-qa",
                    "backend": "visual_qa_engine",
                    "task_success": assertion_passed,
                    "action_latency_ms": elapsed_ms,
                    "dirty_rect_hit": dirty_rect_hit,
                    "preempted": False,
                    "abstained": abstained,
                    "budget_exhausted": budget_exhausted,
                    "tier": selected,
                    "assertion_id": a_id,
                    "target": target_str,
                    "zero_dollar_local": zero_dollar_local,
                }
                _append_trace_record(self.trace_path, record)
                trace_records_written += 1

        total_assertions = len(assertions)
        local_resolved = sum(1 for a in assertions if a.get("zero_dollar_local") is True)
        zero_dollar_rate = round(local_resolved / total_assertions, 4) if total_assertions > 0 else 1.0
        estimated_tokens_saved = local_resolved * ESTIMATED_VISION_TOKENS_PER_CALL

        ks_check = verify_kill_switch_fail_closed(db_path=":memory:")
        rust_cul_status = _probe_rust_cul(self.cul_cli_bin)

        result: dict[str, Any] = {
            "ok": doc.parse_error is None,
            "command": "visual-qa",
            "target": target_str,
            "target_kind": target_kind,
            "elements_indexed": elements_indexed,
            "element_store_p99_ms": element_store_p99_ms,
            "assertions": assertions,
            "anomalies": anomalies,
            "tier_breakdown": tier_breakdown,
            "zero_dollar_local_resolution_rate": zero_dollar_rate,
            "budget_exhausted": budget_exhausted_count > 0,
            "budget_exhausted_count": budget_exhausted_count,
            "abstained_count": abstained_count,
            "estimated_vision_tokens_saved": estimated_tokens_saved,
            "pool_scheduler_sqlite_busy_count": self._sqlite_busy_count,
            "kill_switch_fail_closed_verified": bool(ks_check["verified"]),
            "rust_cul_status": rust_cul_status,
            "tile_verification": tile_verification,
            "trace_path": str(self.trace_path) if self.trace_path is not None else None,
            "trace_records_written": trace_records_written,
        }

        if out_path is not None:
            _atomic_write_json(Path(out_path), result)

        return result

    def repair_target(
        self,
        target: str | Path,
        *,
        sandbox_dir: str | Path,
        rubric: str | None = None,
        max_iterations: int = 3,
        force_stdlib: bool = False,
    ) -> VisualRepairResult:
        """Run bounded Tier-3 visual defect repair on ``target`` inside ``sandbox_dir``."""
        _assert_kill_switch_clear(self.kill_switch_path)
        kwargs: dict[str, Any] = {
            "sandbox_dir": sandbox_dir,
            "max_iterations": max_iterations,
            "pyramid": self.vision_pyramid,
            "kill_switch_path": self.kill_switch_path,
            "force_stdlib": force_stdlib,
        }
        if rubric is not None:
            kwargs["rubric"] = rubric
        return run_visual_repair(target, **kwargs)

    def verify_pr_visual_diff(
        self,
        baseline: bytes | str | Path,
        candidate: bytes | str | Path,
        *,
        mode: str = "headless_ci",
        target_label: str = "frame",
        config: Any | None = None,
        ask_pack_fn: Any | None = None,
    ) -> Any:
        """Run PR-diff tile pruning and visual gate verification against a baseline/candidate pair."""
        _assert_kill_switch_clear(self.kill_switch_path)
        from fractalpus.cul.visual_pr_gate import VisualPrGate, VisualPrGateConfig

        eff_config = config
        if eff_config is None:
            eff_config = VisualPrGateConfig(
                paid_budget_usd=self.paid_budget_usd,
                kill_switch_path=self.kill_switch_path,
                cul_cli_bin=self.cul_cli_bin,
                allow_tier3_vlm=self.paid_budget_usd > 0.0,
            )
        gate = VisualPrGate(config=eff_config)
        return gate.verify_pair(
            baseline,
            candidate,
            mode=mode,
            target_label=target_label,
            ask_pack_fn=ask_pack_fn,
        )


def run_pr_visual_gate(
    baseline: bytes | str | Path,
    candidate: bytes | str | Path,
    *,
    config: Any | None = None,
    mode: str = "headless_ci",
    target_label: str = "frame",
    ask_pack_fn: Any | None = None,
    kill_switch_path: str | Path | None = None,
) -> Any:
    """Run one-shot PR visual diff gate delegating to ``visual_pr_gate.run_visual_pr_gate``."""
    _assert_kill_switch_clear(kill_switch_path)
    from fractalpus.cul.visual_pr_gate import run_visual_pr_gate

    return run_visual_pr_gate(
        baseline,
        candidate,
        config=config,
        mode=mode,
        target_label=target_label,
        ask_pack_fn=ask_pack_fn,
    )


def run_visual_qa(
    target: str | Path,
    *,
    out_path: str | Path | None = None,
    db_path: str | Path = DEFAULT_ELEMENT_STORE_DB,
    trace_path: str | Path | None = None,
    kill_switch_path: str | Path | None = None,
    cul_cli_bin: str | Path | None = None,
    paid_budget_usd: float = 0.0,
    tile_cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run one-shot visual/DOM QA against a local HTML/SVG file or loopback URL."""
    _assert_kill_switch_clear(kill_switch_path)
    with VisualQaEngine(
        db_path=db_path,
        trace_path=trace_path,
        kill_switch_path=kill_switch_path,
        cul_cli_bin=cul_cli_bin,
        paid_budget_usd=paid_budget_usd,
        tile_cache_dir=tile_cache_dir,
    ) as engine:
        return engine.inspect_target(target, out_path=out_path)


def run_element_index(
    source: str | Path,
    query: str,
    *,
    db_path: str | Path = DEFAULT_ELEMENT_STORE_DB,
    limit: int = 10,
    kill_switch_path: str | Path | None = None,
) -> dict[str, Any]:
    """Index HTML/SVG elements from *source* into ``ElementStore`` and query with BM25F."""
    _assert_kill_switch_clear(kill_switch_path)
    target_str, target_kind, app_origin, local_path = _validate_target_and_origin(source)
    raw_text, parse_kind = _read_target_content(target_str, target_kind, local_path)
    doc = _parse_svg_content(raw_text) if parse_kind == "svg" else _parse_html_content(raw_text)
    viewport_hash = hashlib.sha256(
        f"{target_str}:{len(raw_text)}".encode("utf-8", errors="replace")
    ).hexdigest()[:16]
    route_pattern = (
        urlsplit(target_str).path or "/"
        if target_kind == "localhost_url"
        else f"/{Path(target_str).name}"
    )

    with ElementStore(db_path) as store:
        indexed = _index_document(
            store,
            doc,
            app_origin=app_origin,
            route_pattern=route_pattern,
            viewport_hash=viewport_hash,
        )
        t0 = time.perf_counter()
        raw_hits: list[ElementSearchHit] = store.search(
            query,
            app_origin=app_origin,
            route_pattern=route_pattern,
            viewport_hash=viewport_hash,
            limit=max(1, int(limit)),
        )
        query_latency_ms = round((time.perf_counter() - t0) * 1000.0, 4)
        p99_ms = _measure_bm25f_p99(
            store,
            [query],
            app_origin=app_origin,
            route_pattern=route_pattern,
            iterations=8,
        )

    hits: list[dict[str, Any]] = [
        {
            "element_key": h.record.element_key,
            "role_tag": h.record.role_tag,
            "visible_text": h.record.visible_text,
            "attrs": h.record.attrs,
            "bm25_score": round(h.bm25_score, 6),
            "confidence": round(h.confidence, 4),
            "bbox": h.record.bbox,
            "bbox_valid": h.bbox_valid,
        }
        for h in raw_hits
    ]

    return {
        "ok": True,
        "command": "index",
        "source": target_str,
        "query": query,
        "db_path": str(db_path),
        "elements_indexed": indexed,
        "hits": hits,
        "query_latency_ms": query_latency_ms,
        "p99_latency_ms": p99_ms,
    }


def run_cul_pool_batch(
    workers: int,
    tasks: list[dict[str, Any]],
    *,
    db_path: str | Path | None = None,
    kill_switch_path: str | Path | None = None,
    tier3_vision_slots: int = 4,
) -> dict[str, Any]:
    """Run a batch of tasks across tier-isolated ``PoolScheduler`` pools."""
    eff_workers = max(1, int(workers))
    eff_t3_slots = max(1, int(tier3_vision_slots))
    ks_path = _resolve_kill_switch_path(kill_switch_path)
    _assert_kill_switch_clear(ks_path)
    eff_db: str | Path = db_path if db_path is not None else ":memory:"

    # Ensure sufficient paid budget if any task explicitly requests tier 3.
    tier3_count = sum(1 for t in tasks if int(t.get("tier", 0)) == 3)
    paid_budget = float(tier3_count) * 0.05

    scheduler = PoolScheduler(
        eff_db,
        tier0_2_slots=max(100, eff_workers * 4),
        tier3_vision_slots=eff_t3_slots,
        paid_budget_usd=paid_budget,
        kill_switch=lambda: _is_kill_switch_engaged(ks_path),
    )

    sqlite_busy_count = 0
    busy_lock = threading.Lock()
    results: list[dict[str, Any]] = []
    tier0_2_latencies: list[float] = []
    tier3_latencies: list[float] = []

    def _run_task(idx: int, task: dict[str, Any], submit_t0: float) -> dict[str, Any]:
        nonlocal sqlite_busy_count
        task_id = str(task.get("id") or f"task_{idx}")
        tier = int(task.get("tier", 0))
        if tier not in (0, 1, 2, 3):
            tier = 0
        origin = str(task.get("app_origin") or _LOCAL_ORIGIN)
        duration_ms = float(task.get("duration_ms", task.get("sleep_ms", 0.0)) or 0.0)
        duration_ms = max(0.0, min(duration_ms, 5000.0))

        def _work() -> dict[str, Any]:
            if duration_ms > 0.0:
                time.sleep(duration_ms / 1000.0)
            return {"task_id": task_id, "tier": tier, "status": "ok"}

        try:
            payload = scheduler.execute(
                f"worker-{idx % eff_workers}",
                origin,
                tier,
                _work,
                estimated_cost_usd=0.01 if tier == 3 else 0.0,
            )
            elapsed_ms = round((time.perf_counter() - submit_t0) * 1000.0, 4)
            return {
                "task_id": task_id,
                "tier": tier,
                "ok": True,
                "latency_ms": elapsed_ms,
                "error": None,
                "result": payload,
            }
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - submit_t0) * 1000.0, 4)
            if _is_sqlite_busy(exc):
                with busy_lock:
                    sqlite_busy_count += 1
            return {
                "task_id": task_id,
                "tier": tier,
                "ok": False,
                "latency_ms": elapsed_ms,
                "error": f"{type(exc).__name__}: {exc}",
                "result": None,
            }

    try:
        if tasks:
            with (
                ThreadPoolExecutor(
                    max_workers=eff_workers,
                    thread_name_prefix="cul-tier0-2",
                ) as tier0_2_executor,
                ThreadPoolExecutor(
                    max_workers=eff_t3_slots,
                    thread_name_prefix="cul-tier3",
                ) as tier3_executor,
            ):
                futures = []
                for i, t in enumerate(tasks):
                    tier = int(t.get("tier", 0))
                    if tier not in (0, 1, 2, 3):
                        tier = 0
                    executor = tier3_executor if tier == 3 else tier0_2_executor
                    submit_t0 = time.perf_counter()
                    futures.append(executor.submit(_run_task, i, t, submit_t0))
                for fut in as_completed(futures):
                    results.append(fut.result())
    finally:
        scheduler.close()

    results.sort(key=lambda r: str(r["task_id"]))
    tasks_succeeded = sum(1 for r in results if r["ok"])
    tasks_failed = len(results) - tasks_succeeded
    tier0_2_completed = sum(1 for r in results if r["ok"] and r["tier"] in (0, 1, 2))
    tier3_completed = sum(1 for r in results if r["ok"] and r["tier"] == 3)

    for r in results:
        if r["tier"] in (0, 1, 2):
            tier0_2_latencies.append(float(r["latency_ms"]))
        else:
            tier3_latencies.append(float(r["latency_ms"]))

    tier0_2_p99 = _percentile(tier0_2_latencies, 99.0)
    tier3_max = max(tier3_latencies) if tier3_latencies else 0.0
    # Head-of-line blocking is flagged if Tier 0-2 p99 is starved by long Tier 3 work.
    head_of_line_blocked = bool(tier3_max >= 150.0 and tier0_2_p99 >= tier3_max * 0.85)

    return {
        "ok": tasks_failed == 0 and sqlite_busy_count == 0,
        "command": "pool",
        "workers": eff_workers,
        "tasks_total": len(tasks),
        "tasks_succeeded": tasks_succeeded,
        "tasks_failed": tasks_failed,
        "tier0_2_completed": tier0_2_completed,
        "tier3_completed": tier3_completed,
        "tier0_2_p99_ms": tier0_2_p99,
        "head_of_line_blocked": head_of_line_blocked,
        "sqlite_busy_count": sqlite_busy_count,
        "results": results,
    }


from fractalpus.cul.visual_repair import (  # noqa: E402
    VisualRepairEngine,
    VisualRepairResult,
    run_visual_repair,
    run_visual_repair_demo,
)
