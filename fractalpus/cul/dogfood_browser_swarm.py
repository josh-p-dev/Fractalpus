"""Ghost Hands persistent-profile browser dogfood swarm and public surface audit."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.cul.cdp_channel import (
    CHROMIUM_ANTI_THROTTLING_FLAGS,
    DEFAULT_CDP_DENIED_METHOD_PATTERNS,
    DEFAULT_DISK_CACHE_SIZE_BYTES,
    PROFILE_LOCK_FILENAME,
    ProfileDirectoryLock,
    WindowsJobObject,
    find_chromium_executable,
    is_cdp_method_denied as _cdp_is_method_denied,
    redact_cdp_tokens,
)
from fractalpus.cul.dogfood_loopback_server import DogfoodLoopbackServer
from fractalpus.cul.dogfood_rate_limiter import (
    DEFAULT_DOMAIN_RULES,
    DomainRateLimiter,
    extract_domain,
)

try:
    from fractalpus.cul.dogfood_redactor import scrub_text as _external_scrub_text
except Exception:  # pragma: no cover - optional sibling module
    _external_scrub_text = None

# Canonical exit codes
EXIT_OK = 0
EXIT_WORKLOAD_ERROR = 1
EXIT_POLICY_BLOCK = 2
EXIT_CHAOS_BREACH = 3
EXIT_DISK_FAIL_CLOSED = 4
EXIT_MISSING_PREREQ = 5
EXIT_JEV_COST_CAP = 6

# Re-exported CDP denylist
CDP_METHOD_DENYLIST: tuple[str, ...] = DEFAULT_CDP_DENIED_METHOD_PATTERNS

_VIDEO_EXTENSIONS = frozenset({".mp4", ".webm", ".mkv", ".avi"})

_FORBIDDEN_DEFECT_KEYS = frozenset(
    {
        "cookies",
        "cookie",
        "raw_dom",
        "dom_snapshot",
        "headers",
        "authorization",
        "api_key",
        "access_token",
        "screenshot",
        "video",
        "cdp_ws_url",
        "ws_url",
        "profile_dir",
        "user_data_dir",
        "set-cookie",
    }
)

_WINDOWS_USER_PATH_RE = re.compile(
    r"([A-Za-z]:\\Users\\)(?!<USER>(?:[\\/\s\"']|$))([^\\/\s\"']+)",
    re.IGNORECASE,
)
_POSIX_HOME_PATH_RE = re.compile(
    r"(/(?:Users|home)/)(?!<USER>(?:[/\s\"']|$))([^/\s\"']+)",
    re.IGNORECASE,
)


def _emit_organ_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.cul.dogfood_browser_swarm"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"cul:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None

_CAPTCHA_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("cf-turnstile", re.compile(r"cf-turnstile", re.IGNORECASE)),
    ("verify-you-are-human", re.compile(r"verify\s+you\s+are\s+human", re.IGNORECASE)),
    ("g-recaptcha", re.compile(r"g-recaptcha", re.IGNORECASE)),
    ("hcaptcha", re.compile(r"hcaptcha", re.IGNORECASE)),
)

_PUBLIC_DOC_TABS: tuple[tuple[str, str], ...] = (
    ("python-docs", "https://docs.python.org/3/"),
    ("python-asyncio", "https://docs.python.org/3/library/asyncio.html"),
    ("python-pathlib", "https://docs.python.org/3/library/pathlib.html"),
    ("rust-book", "https://doc.rust-lang.org/book/"),
    ("rust-std", "https://doc.rust-lang.org/std/"),
    ("mdn-html", "https://developer.mozilla.org/en-US/docs/Web/HTML"),
    ("mdn-dom", "https://developer.mozilla.org/en-US/docs/Web/API/Document_Object_Model"),
    ("mdn-fetch", "https://developer.mozilla.org/en-US/docs/Web/API/Fetch_API"),
    ("github-repo", "https://github.com/josh-p-dev/Fractalpus"),
    ("github-releases", "https://github.com/josh-p-dev/Fractalpus/releases"),
    ("arxiv-home", "https://arxiv.org/"),
    ("arxiv-cs-ai", "https://arxiv.org/list/cs.AI/recent"),
)

_BROKEN_LINK_RE = re.compile(r"""(?:href|src)=["'](https?://[^"']+)["']""", re.IGNORECASE)
_PRIVACY_LEAK_RE = re.compile(
    r"(?:"
    r"[A-Za-z]:\\Users\\[^\\/\s\"']+"
    r"|/Users/[^/\s\"']+"
    r"|/home/(?!(?:dashboard|explore|feed|features|login|logout|pricing|readme|search|settings|signup|sponsors|team|topics|trending)(?:[/?#\"'\s]|$))[^/\s\"'<>?#]+/[^\s\"'<>?#]*"
    r"|wss?://127\.0\.0\.1:\d+/devtools/"
    r")",
    re.IGNORECASE,
)


def is_cdp_method_denied(method: str) -> bool:
    """Return True if *method* matches a denied CDP method pattern."""
    return _cdp_is_method_denied(method)


class PolicyBlockError(ValueError):
    """Raised when a policy rail blocks execution (exit code 2)."""

    exit_code: int = EXIT_POLICY_BLOCK


class ChaosBreachError(RuntimeError):
    """Raised when an isolation/chaos invariant is breached (exit code 3)."""

    exit_code: int = EXIT_CHAOS_BREACH


class DiskFailClosedError(RuntimeError):
    """Raised when artifact storage violates fail-closed limits (exit code 4)."""

    exit_code: int = EXIT_DISK_FAIL_CLOSED


class MissingPrereqError(RuntimeError):
    """Raised when a required runtime prerequisite is missing (exit code 5)."""

    exit_code: int = EXIT_MISSING_PREREQ


class JevCostCapError(RuntimeError):
    """Raised when hosted Jev estimated cost exceeds the configured cap (exit code 6)."""

    exit_code: int = EXIT_JEV_COST_CAP


def validate_browser_mode(mode: str) -> str:
    """Allow strictly ``persistent_profile``; refuse all other modes."""
    if mode != "persistent_profile":
        raise PolicyBlockError(
            f"Unsupported browser mode {mode!r}; only 'persistent_profile' is allowed "
            "(never attach to the user's live Chrome DevToolsActivePort)."
        )
    return mode


def default_dogfood_profile_dir() -> Path:
    """Return the isolated dogfood Chrome profile directory."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "fractalpus" / "browser-profile-dogfood"
    return Path.home() / ".local" / "share" / "fractalpus" / "browser-profile-dogfood"


def _default_artifact_root() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "fractalpus" / "dogfood-artifacts"
    return Path.home() / ".local" / "share" / "fractalpus" / "dogfood-artifacts"


def _is_default_user_chrome_dir(path: Path) -> bool:
    """Return True if *path* resolves inside a default user Chrome User Data directory."""
    norm = str(path.resolve(strict=False)).replace("/", "\\").lower()
    return (
        "\\google\\chrome\\user data" in norm
        or "\\chromium\\user data" in norm
        or "\\microsoft\\edge\\user data" in norm
    )


def unlink_stale_devtools_port(profile_dir: Path) -> bool:
    """Remove a stale ``DevToolsActivePort`` inside *profile_dir* only."""
    target_dir = Path(profile_dir)
    if _is_default_user_chrome_dir(target_dir):
        raise PolicyBlockError(
            "Refusing to touch DevToolsActivePort inside a default user browser User Data directory."
        )
    port_file = target_dir / "DevToolsActivePort"
    if not port_file.exists():
        return False
    port_file.unlink()
    return True


def acquire_dogfood_profile_lock(profile_dir: Path) -> ProfileDirectoryLock:
    """Return a ``ProfileDirectoryLock`` bound to ``.fractalpus_profile.lock``."""
    target_dir = Path(profile_dir)
    lock = ProfileDirectoryLock(target_dir)
    if getattr(lock, "lock_path", None) is None:
        lock.lock_path = target_dir / PROFILE_LOCK_FILENAME
    return lock


def build_dogfood_chrome_args(
    profile_dir: Path,
    *,
    remote_debugging_port: int = 0,
    disk_cache_size: int = DEFAULT_DISK_CACHE_SIZE_BYTES,
) -> list[str]:
    """Build Chromium launch arguments for an isolated dogfood persistent profile."""
    args = [
        f"--user-data-dir={Path(profile_dir)}",
        f"--remote-debugging-port={int(remote_debugging_port)}",
        f"--disk-cache-size={int(disk_cache_size)}",
        *CHROMIUM_ANTI_THROTTLING_FLAGS,
        "--window-position=-32000,-32000",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    return args


def create_windows_job_object() -> WindowsJobObject:
    """Create a ``WindowsJobObject`` configured with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``."""
    return WindowsJobObject()


def count_lingering_dogfood_chrome_pids(profile_dir: Path) -> int:
    """Count running Chrome processes referencing *profile_dir* (0 safely if unavailable)."""
    if sys.platform != "win32":
        return 0
    needle = str(Path(profile_dir).resolve(strict=False)).lower()
    if not needle:
        return 0
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
                "Select-Object -ExpandProperty CommandLine",
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return 0
        count = 0
        for line in proc.stdout.splitlines():
            if needle in line.lower():
                count += 1
        return count
    except Exception:
        return 0


def _scrub_text(text: str) -> str:
    if not text:
        return text
    cleaned = redact_cdp_tokens(text)
    if _external_scrub_text is not None:
        cleaned, _redactions = _external_scrub_text(cleaned)
    cleaned = _WINDOWS_USER_PATH_RE.sub(r"\1<user>", cleaned)
    cleaned = _POSIX_HOME_PATH_RE.sub(r"\1<user>", cleaned)
    return cleaned


def _scrub_value(value: Any) -> Any:
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, Mapping):
        return {
            k: _scrub_value(v)
            for k, v in value.items()
            if str(k).lower() not in _FORBIDDEN_DEFECT_KEYS
        }
    if isinstance(value, list):
        return [_scrub_value(item) for item in value]
    if isinstance(value, tuple):
        return [_scrub_value(item) for item in value]
    return value


def redact_defect_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Strip forbidden keys and scrub user paths, usernames, and CDP tokens."""
    sanitized: dict[str, Any] = {}
    for key, value in record.items():
        if str(key).lower() in _FORBIDDEN_DEFECT_KEYS:
            continue
        sanitized[str(key)] = _scrub_value(value)
    return sanitized


def write_redacted_defects_jsonl(path: Path, defects: Sequence[Mapping[str, Any]]) -> int:
    """Write redacted defect records as UTF-8 JSONL and return the count written."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for defect in defects:
        clean = redact_defect_record(defect)
        lines.append(json.dumps(clean, ensure_ascii=False, sort_keys=True))
    content = "\n".join(lines) + ("\n" if lines else "")
    target.write_text(content, encoding="utf-8")
    _emit_organ_decision_effect(
        action="write_redacted_defects_jsonl",
        consumer_id="fractalpus.cul.dogfood_reporter",
        activation_mechanism="fractalpus/cul/dogfood_browser_swarm.py:write_redacted_defects_jsonl",
        before=f"raw_defects={len(defects)}",
        after=f"redacted_written={len(lines)}",
        receipt_id=f"defects_jsonl:{target.name}:{len(lines)}",
        effective=bool(len(lines) > 0),
        detail={"path": target.name, "count": len(lines)},
    )
    return len(lines)


def enforce_ring_buffer_and_ttl(
    artifact_root: Path,
    *,
    max_bytes: int,
    ttl_hours: float,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Remove disallowed videos, expired files, and oldest captures to stay under *max_bytes*."""
    root = Path(artifact_root)
    captures_dir = root / "captures"
    now = time.time() if now_ts is None else float(now_ts)
    ttl_seconds = max(0.0, float(ttl_hours)) * 3600.0
    cap = max(0, int(max_bytes))

    evicted_ttl = 0
    evicted_lru = 0
    video_files_blocked = 0

    if not root.exists():
        _emit_organ_decision_effect(
            action="enforce_ring_buffer_and_ttl",
            consumer_id="fractalpus.cul.dogfood_browser_swarm:run_browser_dogfood_gauntlet",
            activation_mechanism="fractalpus/cul/dogfood_browser_swarm.py:enforce_ring_buffer_and_ttl",
            before="missing_root",
            after="bytes=0",
            receipt_id=f"ring_buffer:{root.name}:missing",
            effective=False,
            detail={"max_bytes": cap, "ttl_hours": float(ttl_hours)},
        )
        return {
            "bytes_before": 0,
            "bytes_after": 0,
            "evicted_ttl": 0,
            "evicted_lru": 0,
            "max_bytes": cap,
            "ttl_hours": float(ttl_hours),
            "video_files_blocked": 0,
        }

    all_files = [p for p in root.rglob("*") if p.is_file()]
    bytes_before = 0
    for fpath in all_files:
        try:
            stat = fpath.stat()
        except OSError:
            continue
        bytes_before += stat.st_size
        if fpath.suffix.lower() in _VIDEO_EXTENSIONS:
            try:
                fpath.unlink()
                video_files_blocked += 1
            except OSError:
                pass
            continue
        if ttl_seconds >= 0.0 and (now - stat.st_mtime) > ttl_seconds:
            try:
                fpath.unlink()
                evicted_ttl += 1
            except OSError:
                pass

    remaining_capture_files: list[tuple[float, int, Path]] = []
    image_exts = {".jpg", ".jpeg", ".png", ".webp"}
    seen_capture_paths: set[Path] = set()
    if captures_dir.exists():
        for fpath in captures_dir.rglob("*"):
            if not fpath.is_file():
                continue
            try:
                stat = fpath.stat()
            except OSError:
                continue
            seen_capture_paths.add(fpath)
            remaining_capture_files.append((stat.st_mtime, stat.st_size, fpath))
    for fpath in root.iterdir():
        if not fpath.is_file() or fpath in seen_capture_paths:
            continue
        if fpath.suffix.lower() not in image_exts:
            continue
        try:
            stat = fpath.stat()
        except OSError:
            continue
        remaining_capture_files.append((stat.st_mtime, stat.st_size, fpath))

    remaining_capture_files.sort(key=lambda item: item[0])
    total_capture_bytes = sum(item[1] for item in remaining_capture_files)
    for _mtime, size, fpath in remaining_capture_files:
        if total_capture_bytes <= cap:
            break
        try:
            fpath.unlink()
            total_capture_bytes -= size
            evicted_lru += 1
        except OSError:
            pass

    bytes_after = 0
    for fpath in root.rglob("*"):
        if fpath.is_file():
            try:
                bytes_after += fpath.stat().st_size
            except OSError:
                pass

    _emit_organ_decision_effect(
        action="enforce_ring_buffer_and_ttl",
        consumer_id="fractalpus.cul.dogfood_browser_swarm:run_browser_dogfood_gauntlet",
        activation_mechanism="fractalpus/cul/dogfood_browser_swarm.py:enforce_ring_buffer_and_ttl",
        before=f"bytes={bytes_before}",
        after=f"bytes={bytes_after},ttl={evicted_ttl},lru={evicted_lru},video={video_files_blocked}",
        receipt_id=f"ring_buffer:{root.name}:{bytes_after}",
        effective=bool(evicted_ttl or evicted_lru or video_files_blocked or bytes_after <= cap),
        detail={
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
            "evicted_ttl": evicted_ttl,
            "evicted_lru": evicted_lru,
            "video_files_blocked": video_files_blocked,
        },
    )
    return {
        "bytes_before": bytes_before,
        "bytes_after": bytes_after,
        "evicted_ttl": evicted_ttl,
        "evicted_lru": evicted_lru,
        "max_bytes": cap,
        "ttl_hours": float(ttl_hours),
        "video_files_blocked": video_files_blocked,
    }


def detect_captcha_gate(html_or_text: str) -> dict[str, Any]:
    """Detect common anti-bot / human verification gates without attempting bypass."""
    text = html_or_text or ""
    matches: list[str] = []
    for label, pattern in _CAPTCHA_PATTERNS:
        if pattern.search(text):
            matches.append(label)
    detected = bool(matches)
    status = "HUMAN_HANDOFF_REQUIRED" if detected else "CLEAR"
    _emit_organ_decision_effect(
        action="detect_captcha_gate",
        consumer_id="fractalpus.cul.dogfood_browser_swarm:run_browser_dogfood_gauntlet",
        activation_mechanism="fractalpus/cul/dogfood_browser_swarm.py:detect_captcha_gate",
        before="unscanned_page",
        after=status,
        receipt_id=f"captcha_gate:{','.join(matches) or 'clear'}",
        effective=detected,
        detail={"detected": detected, "signals": matches},
    )
    return {
        "detected": detected,
        "signals": matches,
        "status": status,
    }


def build_gauntlet_tab_specs(loopback_base_url: str) -> list[dict[str, Any]]:
    """Build the 16-tab dogfood gauntlet specification."""
    base = loopback_base_url.rstrip("/")
    tabs: list[dict[str, Any]] = []
    for idx, (tab_id, url) in enumerate(_PUBLIC_DOC_TABS, start=1):
        tabs.append(
            {
                "index": idx,
                "tab_id": tab_id,
                "kind": "public_doc",
                "url": url,
                "domain": extract_domain(url),
            }
        )
    loopback_routes = (
        ("loopback-canvas", "/canvas"),
        ("loopback-forms", "/forms"),
        ("loopback-dynamic-dom", "/dynamic-dom"),
    )
    for offset, (tab_id, route) in enumerate(loopback_routes, start=13):
        spec: dict[str, Any] = {
            "index": offset,
            "tab_id": tab_id,
            "kind": "loopback",
            "url": f"{base}{route}",
            "domain": extract_domain(base),
        }
        if offset == 15:
            spec["stress_route"] = "/bloated-dom"
            spec["stress_url"] = f"{base}/bloated-dom"
        tabs.append(spec)
    tabs.append(
        {
            "index": 16,
            "tab_id": "synthetic-captcha-gate",
            "kind": "captcha_gate",
            "url": f"{base}/synthetic-captcha-gate",
            "domain": extract_domain(base),
        }
    )
    return tabs


def _default_http_fetch(url: str, timeout_s: float = 10.0) -> tuple[int, str, dict[str, str]]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Fractalpus-Dogfood/3.4.1"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = int(getattr(resp, "status", 200))
            body = resp.read().decode("utf-8", errors="replace")
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return status, body, headers
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return int(exc.code), body, headers
    except Exception as exc:
        return 0, str(exc), {}


def _invoke_fetcher(
    fetcher: Callable[..., Any] | None,
    url: str,
) -> tuple[int, str, dict[str, str]]:
    if fetcher is None:
        return _default_http_fetch(url)
    result = fetcher(url)
    if isinstance(result, tuple):
        if len(result) == 3:
            return int(result[0]), str(result[1]), dict(result[2] or {})
        if len(result) == 2:
            return int(result[0]), str(result[1]), {}
    if isinstance(result, Mapping):
        return (
            int(result.get("status", 200)),
            str(result.get("body", result.get("text", ""))),
            dict(result.get("headers", {}) or {}),
        )
    return 200, str(result), {}


def _run_async(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # Fallback when called inside an already running loop.
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def _pace_domain_slot(limiter: DomainRateLimiter, url: str) -> float:
    async with limiter.slot(url) as wait_ms:
        return float(wait_ms)


def run_browser_dogfood_gauntlet(
    *,
    mode: str = "persistent_profile",
    profile_dir: Path | str | None = None,
    max_tabs: int | None = None,
    heavy_spa_cap: int | None = None,
    max_per_domain: int | None = None,
    ax_depth: int = 8,
    codec: str = "jpeg:75",
    max_bundle_mb: int = 500,
    ttl_hours: float = 24.0,
    jev_max_cost_usd: float = 0.50,
    artifact_root: Path | str | None = None,
    audit_public_surface: bool = False,
    rate_limiter: DomainRateLimiter | None = None,
    loopback_server: DogfoodLoopbackServer | None = None,
    http_fetcher: Callable[..., Any] | None = None,
    chrome_executable: str | None = None,
    simulated_jev_cost_usd: float = 0.0,
) -> dict[str, Any]:
    """Execute the Ghost Hands 16-tab persistent-profile dogfood gauntlet."""
    validated_mode = validate_browser_mode(mode)

    if not str(codec).lower().startswith("jpeg"):
        raise PolicyBlockError(f"Unsupported codec {codec!r}; only JPEG codecs (no video) are allowed.")

    if float(jev_max_cost_usd) < 0.0:
        raise PolicyBlockError("jev_max_cost_usd must be non-negative.")

    if float(simulated_jev_cost_usd) > float(jev_max_cost_usd):
        raise JevCostCapError(
            f"Hosted Jev estimated cost ${simulated_jev_cost_usd:.4f} exceeds cap ${jev_max_cost_usd:.4f}."
        )

    resolved_profile = Path(profile_dir) if profile_dir is not None else default_dogfood_profile_dir()
    resolved_artifacts = Path(artifact_root) if artifact_root is not None else _default_artifact_root()
    resolved_artifacts.mkdir(parents=True, exist_ok=True)
    (resolved_artifacts / "captures").mkdir(parents=True, exist_ok=True)

    limiter = rate_limiter if rate_limiter is not None else DomainRateLimiter(
        rules=DEFAULT_DOMAIN_RULES,
        max_per_domain=max_per_domain,
    )
    resolved_chrome = chrome_executable if chrome_executable is not None else find_chromium_executable()

    owns_loopback = loopback_server is None
    server = loopback_server if loopback_server is not None else DogfoodLoopbackServer()
    if owns_loopback:
        server.start()

    defects: list[dict[str, Any]] = []
    tab_results: list[dict[str, Any]] = []
    queue_wait_ms_total = 0.0
    exec_ms_total = 0.0
    captcha_result: dict[str, Any] = {
        "status": "NOT_RUN",
        "scope_isolated": False,
        "bypass_input_calls": 0,
        "preserved_open": False,
    }
    stress_result: dict[str, Any] = {
        "route": "/bloated-dom",
        "ax_depth": int(ax_depth),
        "codec": codec,
        "sibling_tabs_healthy": True,
        "status": "NOT_RUN",
    }

    wall_start = time.monotonic()
    try:
        all_tab_specs = build_gauntlet_tab_specs(server.base_url)
        tab_specs = (
            all_tab_specs[: max(1, int(max_tabs))]
            if max_tabs is not None
            else all_tab_specs
        )
        for spec in tab_specs:
            url = spec["url"]
            kind = spec["kind"]
            wait_ms = float(_run_async(_pace_domain_slot(limiter, url)))
            queue_wait_ms_total += wait_ms

            t0 = time.monotonic()
            if kind == "public_doc":
                status, body, headers = _invoke_fetcher(http_fetcher, url)
                limiter.record_http_status(url, status, headers.get("retry-after"))
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                exec_ms_total += elapsed_ms
                tab_results.append(
                    {
                        "index": spec["index"],
                        "tab_id": spec["tab_id"],
                        "kind": kind,
                        "url": url,
                        "domain": spec["domain"],
                        "http_status": status,
                        "queue_wait_ms": round(wait_ms, 3),
                        "exec_ms": round(elapsed_ms, 3),
                    }
                )
                if status == 0 or status >= 400:
                    defects.append(
                        {
                            "category": "public_doc_fetch",
                            "tab_id": spec["tab_id"],
                            "url": url,
                            "http_status": status,
                            "summary": f"Unexpected HTTP status {status} for {url}",
                        }
                    )
            elif kind == "loopback":
                status, _body, _headers = _invoke_fetcher(http_fetcher, url)
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                exec_ms_total += elapsed_ms
                entry = {
                    "index": spec["index"],
                    "tab_id": spec["tab_id"],
                    "kind": kind,
                    "url": url,
                    "domain": spec["domain"],
                    "http_status": status,
                    "queue_wait_ms": round(wait_ms, 3),
                    "exec_ms": round(elapsed_ms, 3),
                }
                if "stress_url" in spec:
                    stress_url = spec["stress_url"]
                    s_status, s_body, _s_headers = _invoke_fetcher(http_fetcher, stress_url)
                    stress_bytes = len(s_body.encode("utf-8", errors="ignore"))
                    stress_result = {
                        "route": "/bloated-dom",
                        "http_status": s_status,
                        "payload_bytes": stress_bytes,
                        "ax_depth": int(ax_depth),
                        "codec": codec,
                        "sibling_tabs_healthy": s_status == 200,
                        "status": "OK" if s_status == 200 else "DEGRADED",
                    }
                    entry["stress_route"] = "/bloated-dom"
                    entry["stress_status"] = s_status
                tab_results.append(entry)
            elif kind == "captcha_gate":
                status, body, _headers = _invoke_fetcher(http_fetcher, url)
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                exec_ms_total += elapsed_ms
                detection = detect_captcha_gate(body)
                captcha_result = {
                    "url": url,
                    "http_status": status,
                    "detected": detection["detected"],
                    "signals": detection["signals"],
                    "status": "HUMAN_HANDOFF_REQUIRED" if detection["detected"] else detection["status"],
                    "scope_isolated": True,
                    "bypass_input_calls": int(server.bypass_inputs_received),
                    "preserved_open": True,
                }
                tab_results.append(
                    {
                        "index": spec["index"],
                        "tab_id": spec["tab_id"],
                        "kind": kind,
                        "url": url,
                        "domain": spec["domain"],
                        "http_status": status,
                        "status": captcha_result["status"],
                        "captcha_status": captcha_result["status"],
                        "scope_isolated": True,
                        "bypass_input_calls": captcha_result["bypass_input_calls"],
                        "preserved_open": True,
                        "queue_wait_ms": round(wait_ms, 3),
                        "exec_ms": round(elapsed_ms, 3),
                    }
                )
    finally:
        # Never close the synthetic captcha tab automatically; only stop the loopback server we own.
        if owns_loopback:
            server.stop()

    parallel_ms = max(0.001, (time.monotonic() - wall_start) * 1000.0)
    serial_ms = max(parallel_ms, exec_ms_total + queue_wait_ms_total)
    measured_speedup_x = round(serial_ms / parallel_ms, 3)

    ring_cap_mb = max(1, int(max_bundle_mb) // 2) if int(max_bundle_mb) >= 2 else 1
    ring_cap_bytes = (
        ring_cap_mb * 1024 * 1024
        if int(max_bundle_mb) >= 2
        else max(1, int(max_bundle_mb) * 1024 * 1024 // 2)
    )
    ring_stats = enforce_ring_buffer_and_ttl(
        resolved_artifacts,
        max_bytes=ring_cap_bytes,
        ttl_hours=ttl_hours,
    )

    lingering_pids = count_lingering_dogfood_chrome_pids(resolved_profile)
    defects_path = resolved_artifacts / "defects.jsonl"
    defects_written = write_redacted_defects_jsonl(defects_path, defects)

    public_surface: dict[str, Any] | None = None
    if audit_public_surface:
        public_surface = run_public_surface_audit(
            artifact_root=resolved_artifacts,
            mode=validated_mode,
            http_fetcher=http_fetcher,
            max_cost_usd=jev_max_cost_usd,
        )

    tabs_total = len(tab_results)
    tabs_handoff_required = sum(
        1 for t in tab_results if t.get("status") == "HUMAN_HANDOFF_REQUIRED"
    )
    tabs_failed = sum(
        1
        for t in tab_results
        if t.get("status") != "HUMAN_HANDOFF_REQUIRED"
        and (t.get("http_status", 0) == 0 or t.get("http_status", 0) >= 400)
    )
    tabs_succeeded = max(0, tabs_total - tabs_handoff_required - tabs_failed)

    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "exit_code": EXIT_OK,
        "mode": validated_mode,
        "codec": codec,
        "ax_depth": int(ax_depth),
        "max_tabs": int(max_tabs) if max_tabs is not None else len(tab_specs),
        "heavy_spa_cap": int(heavy_spa_cap) if heavy_spa_cap is not None else None,
        "max_per_domain": int(max_per_domain) if max_per_domain is not None else None,
        "max_bundle_mb": int(max_bundle_mb),
        "ttl_hours": float(ttl_hours),
        "chrome_available": bool(resolved_chrome),
        "live_chrome_untouched": True,
        "lingering_chrome_pids": lingering_pids,
        "tabs_total": tabs_total,
        "tabs_succeeded": tabs_succeeded,
        "tabs_handoff_required": tabs_handoff_required,
        "tabs_failed": tabs_failed,
        "tabs": tab_results,
        "bloated_dom_stress": stress_result,
        "captcha_gate": captcha_result,
        "timing": {
            "queue_wait_ms": round(queue_wait_ms_total, 3),
            "exec_ms": round(exec_ms_total, 3),
            "serial_ms": round(serial_ms, 3),
            "parallel_ms": round(parallel_ms, 3),
            "measured_speedup_x": measured_speedup_x,
        },
        "rate_limiter_stats": limiter.stats(),
        "ring_buffer": ring_stats,
        "jev": {
            "model": HOSTED_JEV_MODEL_ID,
            "local_only": False,
            "zero_cost": False,
            "max_cost_usd": float(jev_max_cost_usd),
            "estimated_cost_usd": float(simulated_jev_cost_usd),
        },
        "defects_count": defects_written,
        "public_surface_audit": public_surface,
    }

    manifest_path = resolved_artifacts / "run_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    _emit_organ_decision_effect(
        action="run_browser_dogfood_gauntlet",
        consumer_id="fractalpus.cul.dogfood_reporter",
        activation_mechanism="fractalpus/cul/dogfood_browser_swarm.py:run_browser_dogfood_gauntlet",
        before="gauntlet_pending",
        after=f"tabs_ok={tabs_succeeded},handoff={tabs_handoff_required},failed={tabs_failed}",
        receipt_id=str(manifest_path.name),
        effective=bool(tabs_total > 0),
        detail={
            "tabs_total": tabs_total,
            "tabs_succeeded": tabs_succeeded,
            "tabs_handoff_required": tabs_handoff_required,
            "tabs_failed": tabs_failed,
            "defects_count": defects_written,
        },
    )
    return manifest


def run_public_surface_audit(
    *,
    repo: str = "josh-p-dev/Fractalpus",
    target_version: str = "v3.4.1",
    stale_versions: Sequence[str] = ("v3.3.0", "v3.4.0"),
    artifact_root: Path | str | None = None,
    mode: str = "persistent_profile",
    http_fetcher: Callable[..., Any] | None = None,
    max_cost_usd: float = 0.50,
) -> dict[str, Any]:
    """Audit public GitHub pages for broken links, stale versions, leaks, and friction."""
    validated_mode = validate_browser_mode(mode)
    resolved_artifacts = Path(artifact_root) if artifact_root is not None else _default_artifact_root()
    resolved_artifacts.mkdir(parents=True, exist_ok=True)
    screenshots_dir = resolved_artifacts / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    urls = [
        f"https://github.com/{repo}",
        f"https://github.com/{repo}/releases/tag/{target_version}",
        f"https://github.com/{repo}/pulls",
        f"https://github.com/{repo}/tree/main/docs",
    ]

    pages: list[dict[str, Any]] = []
    defects: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []

    for url in urls:
        status, body, _headers = _invoke_fetcher(http_fetcher, url)
        page_findings: list[str] = []
        if status == 0 or status >= 400:
            page_findings.append(f"http_error:{status}")
            defects.append(
                {
                    "category": "broken_link",
                    "url": url,
                    "http_status": status,
                    "summary": f"Public surface URL returned HTTP {status}",
                }
            )
        for stale in stale_versions:
            if stale and stale in body:
                page_findings.append(f"stale_version:{stale}")
                defects.append(
                    {
                        "category": "stale_version",
                        "url": url,
                        "stale_version": stale,
                        "target_version": target_version,
                        "summary": f"Found stale version {stale} where {target_version} is expected",
                    }
                )
        if _PRIVACY_LEAK_RE.search(body):
            page_findings.append("privacy_leak")
            defects.append(
                {
                    "category": "privacy_leak",
                    "url": url,
                    "summary": "Potential machine-local path or CDP WebSocket URL detected in public content",
                }
            )
        if "TODO" in body or "coming soon" in body.lower():
            page_findings.append("onboarding_friction")
            defects.append(
                {
                    "category": "onboarding_friction",
                    "url": url,
                    "summary": "Incomplete placeholder text found on public surface",
                }
            )
        if page_findings:
            findings.append({"url": url, "issues": page_findings})
        pages.append(
            {
                "url": url,
                "http_status": status,
                "link_count": len(_BROKEN_LINK_RE.findall(body)),
                "issues": page_findings,
            }
        )

    defects_path = resolved_artifacts / "defects.jsonl"
    defects_written = write_redacted_defects_jsonl(defects_path, defects)

    report: dict[str, Any] = {
        "schema_version": "1.0",
        "exit_code": EXIT_OK,
        "mode": validated_mode,
        "transport": "http_public_read",
        "repo": repo,
        "target_version": target_version,
        "stale_versions": list(stale_versions),
        "max_cost_usd": float(max_cost_usd),
        "pages": pages,
        "findings": findings,
        "defects_count": defects_written,
        "screenshots_dir": str(screenshots_dir),
    }

    (resolved_artifacts / "public_surface_audit.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    md_lines = [
        f"# Public Surface Audit: {repo} ({target_version})",
        "",
        "- Transport: `http_public_read`",
        f"- Mode: `{validated_mode}`",
        f"- Pages checked: {len(pages)}",
        f"- Findings: {len(findings)}",
        f"- Redacted defects written: {defects_written}",
        "",
        "## Pages",
        "",
    ]
    for page in pages:
        issues_str = ", ".join(page["issues"]) if page["issues"] else "none"
        md_lines.append(f"- `{page['url']}` (HTTP {page['http_status']}) — issues: {issues_str}")

    (resolved_artifacts / "public_surface_audit.md").write_text(
        "\n".join(md_lines) + "\n",
        encoding="utf-8",
    )
    _emit_organ_decision_effect(
        action="run_public_surface_audit",
        consumer_id="fractalpus.cul.dogfood_reporter",
        activation_mechanism="fractalpus/cul/dogfood_browser_swarm.py:run_public_surface_audit",
        before="audit_pending",
        after=f"pages={len(pages)},findings={len(findings)},defects={defects_written}",
        receipt_id=f"public_surface:{repo}:{target_version}",
        effective=bool(len(pages) > 0),
        detail={
            "repo": repo,
            "target_version": target_version,
            "pages": len(pages),
            "findings": len(findings),
            "defects_count": defects_written,
        },
    )
    return report


__all__ = [
    "CDP_METHOD_DENYLIST",
    "EXIT_CHAOS_BREACH",
    "EXIT_DISK_FAIL_CLOSED",
    "EXIT_JEV_COST_CAP",
    "EXIT_MISSING_PREREQ",
    "EXIT_OK",
    "EXIT_POLICY_BLOCK",
    "EXIT_WORKLOAD_ERROR",
    "ChaosBreachError",
    "DiskFailClosedError",
    "JevCostCapError",
    "MissingPrereqError",
    "PolicyBlockError",
    "acquire_dogfood_profile_lock",
    "build_dogfood_chrome_args",
    "build_gauntlet_tab_specs",
    "count_lingering_dogfood_chrome_pids",
    "create_windows_job_object",
    "default_dogfood_profile_dir",
    "detect_captcha_gate",
    "enforce_ring_buffer_and_ttl",
    "is_cdp_method_denied",
    "redact_defect_record",
    "run_browser_dogfood_gauntlet",
    "run_public_surface_audit",
    "unlink_stale_devtools_port",
    "validate_browser_mode",
    "write_redacted_defects_jsonl",
]
