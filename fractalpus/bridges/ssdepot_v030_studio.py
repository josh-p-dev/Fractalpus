# ruff: noqa: BLE001, S110, SIM103
"""Dynamic, fail-open capability bridge for ``smartscript-depot`` Studio (v0.3.0+).

Introspects the installed ``smartscript_depot`` and ``smartscript_depot.studio``
modules at runtime with zero hardcoded version walls so any build exposing
``smartscript_depot.studio`` (even while ``__version__`` is still ``"0.2.3"``)
works automatically. When ``smartscript-depot`` or its ``studio`` subpackage is
absent, every public function fails open with a clean JSON-serializable dict
containing ``installed`` / ``available`` / ``ok`` / ``missing_hint`` instead of
raising ``ImportError``.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import time
import webbrowser
from pathlib import Path
from typing import Any

from fractalpus.bridges.ssdepot_v040_adapter import (
    get_depot_version as _adapter_get_depot_version,
)
from fractalpus.bridges.ssdepot_v040_adapter import (
    probe_v040_capabilities as _adapter_probe_v040_capabilities,
)
from fractalpus.bridges.ssdepot_v040_adapter import (
    safe_import_subpackage as _adapter_safe_import,
)

MISSING_STUDIO_HINT = (
    "Install smartscript-depot with studio support "
    "(providing smartscript_depot.studio) to unlock Cognitive Algebra Studio."
)

STUDIO_MODULE_NAME = "smartscript_depot.studio"
EXPECTED_STUDIO_SYMBOLS: tuple[str, ...] = (
    "SSEEventBroker",
    "StudioAPI",
    "StudioServer",
    "build_studio_registry",
    "is_loopback_host",
    "probe_capabilities",
    "render_studio_html",
    "scrub_payload",
    "scrub_text",
)

_DEFAULT_TITLE = "SmartScript Depot — Cognitive Algebra Studio"
_SKIP_PARTS = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv"})
_SECRET_NAME_TOKENS = (
    "secret",
    "token",
    "credential",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "private_key",
    "id_rsa",
    ".env",
    ".pem",
    ".key",
    ".pfx",
)
_SCRIPT_SUFFIXES = frozenset({".json", ".yaml", ".yml", ".toml", ".ss", ".smartscript"})
_MAX_DISCOVERED_ITEMS = 200
_MAX_FILE_BYTES = 512 * 1024


def _safe_import(module_name: str) -> Any | None:
    """Import ``module_name`` fail-open via ``ssdepot_v040_adapter``."""
    return _adapter_safe_import(module_name)


def _is_secret_like(path: Path) -> bool:
    name_lower = path.name.lower()
    if any(tok in name_lower for tok in _SECRET_NAME_TOKENS):
        return True
    if name_lower.endswith((".env", ".pem", ".key", ".pfx", ".p12")):
        return True
    return False


def _default_repo_root() -> Path:
    return Path.cwd().resolve()


def _resolve_repo_root(repo_root: Path | None) -> Path:
    if repo_root is None:
        return _default_repo_root()
    return Path(repo_root).resolve()


def probe_studio_capability() -> dict[str, Any]:
    """Dynamically probe ``smartscript_depot`` and ``smartscript_depot.studio``.

    Never gates on ``__version__ >= "0.3.0"``; checks live module/symbol
    availability directly.
    """
    base_mod = _safe_import("smartscript_depot")
    installed = base_mod is not None
    version: str | None = None
    if installed:
        raw_version = _adapter_get_depot_version() or getattr(base_mod, "__version__", None)
        version = str(raw_version) if raw_version is not None else None

    studio_mod = _safe_import(STUDIO_MODULE_NAME) if installed else None
    symbols_found: list[str] = []
    symbols_missing: list[str] = []
    capabilities: dict[str, Any] = {}

    if studio_mod is not None:
        for sym in EXPECTED_STUDIO_SYMBOLS:
            if hasattr(studio_mod, sym):
                symbols_found.append(sym)
            else:
                symbols_missing.append(sym)
        probe_fn = getattr(studio_mod, "probe_capabilities", None)
        if callable(probe_fn):
            try:
                raw_caps = probe_fn()
                if isinstance(raw_caps, dict):
                    capabilities = raw_caps
            except Exception:
                capabilities = {}
    else:
        symbols_missing = list(EXPECTED_STUDIO_SYMBOLS)

    available = studio_mod is not None and not symbols_missing
    return {
        "installed": installed,
        "available": available,
        "ok": available,
        "version": version,
        "module": STUDIO_MODULE_NAME if studio_mod is not None else None,
        "symbols_found": symbols_found,
        "symbols_missing": symbols_missing,
        "capabilities": capabilities,
        "v040_capabilities": _adapter_probe_v040_capabilities() if installed else None,
        "missing_hint": None if available else MISSING_STUDIO_HINT,
    }


def _relative_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root).as_posix()
    except Exception:
        return path.name


def discover_fractalpus_studio_state(
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Discover Fractalpus SmartScripts and ``do`` traces/receipts safely.

    Skips secret/credential files and oversized/binary blobs.
    """
    root = _resolve_repo_root(repo_root)
    candidate_script_dirs = (root / ".smartscripts", root / "smartscripts")
    candidate_trace_dirs = (
        root / ".ops" / "traces",
        root / ".ops" / "receipts",
        root / ".ops" / "do_traces",
        root / ".ops",
    )

    scanned_dirs: list[str] = []
    scripts: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    for directory in candidate_script_dirs:
        if not directory.is_dir():
            continue
        scanned_dirs.append(_relative_posix(directory, root))
        for item in sorted(directory.rglob("*")):
            if len(scripts) >= _MAX_DISCOVERED_ITEMS:
                break
            if not item.is_file():
                continue
            if any(part in _SKIP_PARTS for part in item.parts):
                continue
            if _is_secret_like(item):
                continue
            if item.suffix.lower() not in _SCRIPT_SUFFIXES:
                continue
            try:
                stat = item.stat()
            except OSError:
                continue
            if stat.st_size > _MAX_FILE_BYTES:
                continue
            rel = _relative_posix(item, root)
            if rel in seen_paths:
                continue
            seen_paths.add(rel)
            scripts.append(
                {
                    "name": item.stem,
                    "path": rel,
                    "size_bytes": int(stat.st_size),
                    "suffix": item.suffix.lower(),
                }
            )

    for directory in candidate_trace_dirs:
        if not directory.is_dir():
            continue
        rel_dir = _relative_posix(directory, root)
        if rel_dir not in scanned_dirs:
            scanned_dirs.append(rel_dir)
        iterator = directory.glob("*") if directory == root / ".ops" else directory.rglob("*")
        for item in sorted(iterator):
            if len(traces) >= _MAX_DISCOVERED_ITEMS:
                break
            if not item.is_file():
                continue
            if any(part in _SKIP_PARTS for part in item.parts):
                continue
            if _is_secret_like(item):
                continue
            name_lower = item.name.lower()
            suffix = item.suffix.lower()
            if suffix not in {".json", ".jsonl"}:
                continue
            if directory == root / ".ops" and not any(
                tok in name_lower for tok in ("trace", "receipt", "do_", "do-")
            ):
                continue
            try:
                stat = item.stat()
            except OSError:
                continue
            if stat.st_size > _MAX_FILE_BYTES:
                continue
            rel = _relative_posix(item, root)
            if rel in seen_paths:
                continue
            seen_paths.add(rel)
            traces.append(
                {
                    "name": item.stem,
                    "path": rel,
                    "size_bytes": int(stat.st_size),
                    "suffix": suffix,
                }
            )

    return {
        "repo_root": str(root),
        "scripts": scripts,
        "scripts_count": len(scripts),
        "traces": traces,
        "traces_count": len(traces),
        "scanned_dirs": scanned_dirs,
    }


def _scrub_payload_if_available(studio_mod: Any | None, obj: Any) -> Any:
    if studio_mod is None:
        return obj
    scrub_fn = getattr(studio_mod, "scrub_payload", None)
    if callable(scrub_fn):
        try:
            return scrub_fn(obj)
        except Exception:
            return obj
    return obj


def _scrub_text_if_available(studio_mod: Any | None, text: str) -> str:
    if studio_mod is None:
        return text
    scrub_fn = getattr(studio_mod, "scrub_text", None)
    if callable(scrub_fn):
        try:
            return str(scrub_fn(text))
        except Exception:
            return text
    return text


def inspect_studio(repo_root: Path | None = None) -> dict[str, Any]:
    """Combine capability probe, repository discovery, and studio registry info."""
    probe = probe_studio_capability()
    state = discover_fractalpus_studio_state(repo_root=repo_root)
    studio_mod = _safe_import(STUDIO_MODULE_NAME) if probe["available"] else None

    registry_packs: list[Any] = []
    if studio_mod is not None:
        build_reg = getattr(studio_mod, "build_studio_registry", None)
        api_cls = getattr(studio_mod, "StudioAPI", None)
        if callable(build_reg) and api_cls is not None:
            try:
                registry = build_reg()
                api = api_cls(registry=registry)
                list_fn = getattr(api, "list_packs", None)
                if callable(list_fn):
                    raw_packs = list_fn()
                    if isinstance(raw_packs, list):
                        registry_packs = raw_packs
                    elif isinstance(raw_packs, dict) and isinstance(raw_packs.get("packs"), list):
                        registry_packs = list(raw_packs["packs"])
            except Exception:
                registry_packs = []

    result: dict[str, Any] = {
        **probe,
        **state,
        "studio_registry_packs": registry_packs,
    }
    return _scrub_payload_if_available(studio_mod, result)


def export_studio_html(
    output_path: Path | None = None,
    *,
    repo_root: Path | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Render and optionally write a standalone Studio HTML snapshot."""
    probe = probe_studio_capability()
    resolved_title = title or _DEFAULT_TITLE
    if not probe["available"]:
        receipt: dict[str, Any] = {
            "ok": False,
            "installed": probe["installed"],
            "available": False,
            "version": probe["version"],
            "output_path": str(output_path) if output_path is not None else None,
            "sha256": None,
            "bytes_written": 0,
            "scripts_count": 0,
            "traces_count": 0,
            "title": resolved_title,
            "missing_hint": MISSING_STUDIO_HINT,
        }
        return receipt

    studio_mod = _safe_import(STUDIO_MODULE_NAME)
    if studio_mod is None:
        return {
            "ok": False,
            "installed": probe["installed"],
            "available": False,
            "version": probe["version"],
            "output_path": str(output_path) if output_path is not None else None,
            "sha256": None,
            "bytes_written": 0,
            "scripts_count": 0,
            "traces_count": 0,
            "title": resolved_title,
            "missing_hint": MISSING_STUDIO_HINT,
        }

    state = discover_fractalpus_studio_state(repo_root=repo_root)
    scrubbed_state = _scrub_payload_if_available(studio_mod, state)
    state_json = json.dumps(scrubbed_state, sort_keys=True, default=str).replace("</", "<\\/")
    state_tag = (
        '<script type="application/json" id="fractalpus-studio-state">'
        f"{state_json}"
        "</script>"
    )

    render_fn = studio_mod.render_studio_html
    rendered = render_fn(title=resolved_title, version=probe["version"])
    if "</body>" in rendered:
        html = rendered.replace("</body>", f"{state_tag}\n</body>", 1)
    else:
        html = f"{rendered}\n{state_tag}\n"

    html = _scrub_text_if_available(studio_mod, html)
    encoded = html.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()

    out_str: str | None = None
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(encoded)
        out_str = str(out.resolve())

    result: dict[str, Any] = {
        "ok": True,
        "installed": probe["installed"],
        "available": True,
        "version": probe["version"],
        "output_path": out_str,
        "sha256": digest,
        "bytes_written": len(encoded),
        "scripts_count": int(state.get("scripts_count", 0)),
        "traces_count": int(state.get("traces_count", 0)),
        "title": resolved_title,
        "missing_hint": None,
    }
    if output_path is None:
        result["html"] = html
    return result


def _is_loopback_host(host: str) -> bool:
    """Return True iff ``host`` is a loopback address or ``localhost``."""
    normalized = host.strip()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1].strip()
    if normalized.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def launch_studio_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    repo_root: Path | None = None,
    open_browser: bool = False,
    duration_seconds: float | None = None,
) -> dict[str, Any]:
    """Start the loopback-only Studio server and stop cleanly on exit."""
    if not _is_loopback_host(host):
        return {
            "ok": False,
            "installed": False,
            "available": False,
            "version": None,
            "host": host,
            "port": port,
            "url": None,
            "stopped": True,
            "error": f"Refusing to bind non-loopback host: {host!r}",
            "missing_hint": None,
        }

    probe = probe_studio_capability()
    if not probe["available"]:
        return {
            "ok": False,
            "installed": probe["installed"],
            "available": False,
            "version": probe["version"],
            "host": host,
            "port": port,
            "url": None,
            "stopped": True,
            "missing_hint": MISSING_STUDIO_HINT,
        }

    studio_mod = _safe_import(STUDIO_MODULE_NAME)
    if studio_mod is None:
        return {
            "ok": False,
            "installed": probe["installed"],
            "available": False,
            "version": probe["version"],
            "host": host,
            "port": port,
            "url": None,
            "stopped": True,
            "missing_hint": MISSING_STUDIO_HINT,
        }

    is_loopback = studio_mod.is_loopback_host
    if not is_loopback(host):
        return {
            "ok": False,
            "installed": True,
            "available": True,
            "version": probe["version"],
            "host": host,
            "port": port,
            "url": None,
            "stopped": True,
            "error": f"Refusing to bind non-loopback host: {host!r}",
            "missing_hint": None,
        }

    _ = _resolve_repo_root(repo_root)
    broker = studio_mod.SSEEventBroker()
    registry = studio_mod.build_studio_registry()
    api = studio_mod.StudioAPI(registry=registry, broker=broker)
    server = studio_mod.StudioServer(
        host=host,
        port=int(port),
        allow_non_loopback=False,
        api=api,
        broker=broker,
    )

    bound_host = host
    bound_port = int(port)
    url: str | None = None
    stopped = False
    try:
        server.start_background()
        bound_host = getattr(server, "host", host)
        bound_port = int(getattr(server, "port", port))
        url = getattr(server, "url", None) or f"http://{bound_host}:{bound_port}"
        if open_browser and url:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        if duration_seconds is not None:
            wait_s = max(0.0, float(duration_seconds))
            time.sleep(wait_s)
        else:
            try:
                while getattr(server, "is_running", True):
                    time.sleep(0.25)
            except KeyboardInterrupt:
                pass
    finally:
        try:
            server.stop()
        except Exception:
            pass
        stopped = True

    return {
        "ok": True,
        "installed": True,
        "available": True,
        "version": probe["version"],
        "host": bound_host,
        "port": bound_port,
        "url": url,
        "stopped": stopped,
        "missing_hint": None,
    }
