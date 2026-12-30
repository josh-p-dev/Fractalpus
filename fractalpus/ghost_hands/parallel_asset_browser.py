"""Parallel open-license asset browser for Ghost Hands.

Acquires real CC0/open-license 3D textures, HDRIs, and audio assets using an
isolated Chrome CDP session with parallel tabs, AIMD concurrency control (no
arbitrary upper caps), Tier-B gate detection (never bypassed), license
verification, SHA-256 manifests, and optional manifest/fabric cache hits.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.browser_farm_v2 import (
    PrivateProfilePartitionManager,
    SeatProfilePartition,
)

_LOG = logging.getLogger(__name__)

_USER_AGENT = "Fractalpus-ParallelAssetBrowser/1.0 (+https://github.com/josh-p-dev/Fractalpus)"

_ALLOWED_STATUSES = frozenset(
    {"downloaded", "cache_hit", "tier_b_gated", "license_rejected", "failed"}
)

_ALLOWED_LICENSE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("CC0-1.0", re.compile(r"\bcc0\b|creative\s+commons\s+zero|cc-0", re.IGNORECASE)),
    ("Public Domain", re.compile(r"\bpublic\s+domain\b|\bpd\b|\bunlicense\b", re.IGNORECASE)),
    ("CC-BY-4.0", re.compile(r"\bcc[-_\s]?by[-_\s]?4(?:\.0)?\b", re.IGNORECASE)),
    ("CC-BY-3.0", re.compile(r"\bcc[-_\s]?by[-_\s]?3(?:\.0)?\b", re.IGNORECASE)),
    ("CC-BY", re.compile(r"\bcc[-_\s]?by\b|creative\s+commons\s+attribution", re.IGNORECASE)),
    ("MIT", re.compile(r"\bmit(?:\s+license)?\b", re.IGNORECASE)),
    ("Apache-2.0", re.compile(r"\bapache[-_\s]?(?:license[-_\s]?)?2(?:\.0)?\b", re.IGNORECASE)),
    ("BSD", re.compile(r"\bbsd(?:[-_\s]?[23][-_\s]?clause)?\b", re.IGNORECASE)),
    ("ISC", re.compile(r"\bisc(?:\s+license)?\b", re.IGNORECASE)),
    ("GPL-3.0", re.compile(r"\bgpl[-_\s]?v?3(?:\.0)?\b", re.IGNORECASE)),
    ("GPL-2.0", re.compile(r"\bgpl[-_\s]?v?2(?:\.0)?\b", re.IGNORECASE)),
    ("LGPL", re.compile(r"\blgpl\b", re.IGNORECASE)),
    ("MPL-2.0", re.compile(r"\bmpl[-_\s]?2(?:\.0)?\b", re.IGNORECASE)),
    ("Permissive", re.compile(r"\bpermissive\b|\bopen[-_\s]?license\b", re.IGNORECASE)),
)

_REJECT_LICENSE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("All Rights Reserved", re.compile(r"all\s+rights\s+reserved", re.IGNORECASE)),
    ("Proprietary", re.compile(r"\bproprietary\b|\bclosed[-_\s]?source\b", re.IGNORECASE)),
    (
        "Commercial-only",
        re.compile(r"\bcommercial[-_\s]?only\b|\bpaid[-_\s]?license\s+only\b|\bnon[-_\s]?free\b", re.IGNORECASE),
    ),
    ("No Derivatives / NC", re.compile(r"\bcc[-_\s]?by[-_\s]?nc\b|\bnon[-_\s]?commercial\b", re.IGNORECASE)),
)

_TIER_B_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("captcha", re.compile(r"\brecaptcha\b|\bhcaptcha\b|\bcaptcha\b|turnstile|cf-challenge", re.IGNORECASE)),
    (
        "anti_bot",
        re.compile(
            r"verify\s+you\s+are\s+human|are\s+you\s+a\s+robot|just\s+a\s+moment|checking\s+your\s+browser|attention\s+required",
            re.IGNORECASE,
        ),
    ),
    (
        "mfa_login",
        re.compile(
            r"\bsign\s+in\b|\blog\s+in\b|\blogin\s+required\b|\bmfa\b|\btwo[-_\s]?factor\b|\bone[-_\s]?time\s+code\b",
            re.IGNORECASE,
        ),
    ),
    (
        "paywall",
        re.compile(
            r"\bpaywall\b|\bsubscribe\s+to\s+continue\b|\bpurchase\s+required\b|\bunlock\s+with\s+pro\b",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True)
class AssetRequest:
    """Request descriptor for a single open-license asset."""

    asset_id: str
    name: str
    category: str
    page_url: str
    download_url: str = ""
    source: str = "custom"
    expected_license: str = "CC0"
    filename: str = ""


@dataclass(frozen=True)
class LicenseVerdict:
    """Result of evaluating license metadata for an asset."""

    allowed: bool
    license_name: str
    reason: str


@dataclass(frozen=True)
class TierBDetection:
    """Result of checking a response/page for a Tier-B human gate."""

    gated: bool
    gate_kind: str = ""
    reason: str = ""


@dataclass
class AssetReceipt:
    """Verifiable receipt for one asset acquisition attempt."""

    asset_id: str
    name: str
    category: str
    source: str
    page_url: str
    download_url: str
    license_name: str
    status: str
    local_path: str = ""
    size_bytes: int = 0
    sha256: str = ""
    cache_hit: bool = False
    gate_kind: str = ""
    error: str = ""
    fetched_utc: str = ""

    def __post_init__(self) -> None:
        if self.status not in _ALLOWED_STATUSES:
            raise ValueError(f"Unsupported AssetReceipt status: {self.status!r}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AcquisitionRunResult:
    """Aggregate result for a parallel asset acquisition run."""

    output_dir: str
    manifest_path: str
    receipts: list[AssetReceipt]
    started_utc: str
    completed_utc: str
    chrome_used: bool
    concurrent_tabs: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_dir": self.output_dir,
            "manifest_path": self.manifest_path,
            "started_utc": self.started_utc,
            "completed_utc": self.completed_utc,
            "chrome_used": self.chrome_used,
            "concurrent_tabs": self.concurrent_tabs,
            "receipts": [r.to_dict() for r in self.receipts],
            "summary": {
                "total": len(self.receipts),
                "downloaded": sum(1 for r in self.receipts if r.status == "downloaded"),
                "cache_hit": sum(1 for r in self.receipts if r.status == "cache_hit"),
                "tier_b_gated": sum(1 for r in self.receipts if r.status == "tier_b_gated"),
                "license_rejected": sum(1 for r in self.receipts if r.status == "license_rejected"),
                "failed": sum(1 for r in self.receipts if r.status == "failed"),
            },
        }


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def evaluate_license(license_text: str) -> LicenseVerdict:
    """Evaluate whether a license string permits autonomous open-asset download."""
    cleaned = (license_text or "").strip()
    if not cleaned:
        return LicenseVerdict(allowed=False, license_name="", reason="empty or unknown license")

    for name, pattern in _REJECT_LICENSE_PATTERNS:
        if pattern.search(cleaned):
            return LicenseVerdict(
                allowed=False,
                license_name=name,
                reason=f"rejected license indicator: {name}",
            )

    for name, pattern in _ALLOWED_LICENSE_PATTERNS:
        if pattern.search(cleaned):
            return LicenseVerdict(
                allowed=True,
                license_name=name,
                reason=f"accepted open license: {name}",
            )

    return LicenseVerdict(
        allowed=False,
        license_name=cleaned,
        reason=f"unrecognized or non-permissive license: {cleaned}",
    )


def detect_tier_b_gate(
    url: str,
    title: str = "",
    body_text: str = "",
    status_code: int = 200,
) -> TierBDetection:
    """Detect Tier-B human gates (CAPTCHA, login/MFA, paywall, 401/402/403).

    Never attempts to solve or bypass any gate.
    """
    if status_code == 401:
        return TierBDetection(gated=True, gate_kind="auth_401", reason="HTTP 401 Unauthorized")
    if status_code == 402:
        return TierBDetection(gated=True, gate_kind="paywall_402", reason="HTTP 402 Payment Required")
    if status_code == 403:
        return TierBDetection(gated=True, gate_kind="challenge_403", reason="HTTP 403 Forbidden/Challenge")

    haystack = "\n".join(part for part in (url, title, body_text[:4000]) if part)
    for gate_kind, pattern in _TIER_B_PATTERNS:
        match = pattern.search(haystack)
        if match:
            return TierBDetection(
                gated=True,
                gate_kind=gate_kind,
                reason=f"matched {gate_kind} indicator: {match.group(0)!r}",
            )

    return TierBDetection(gated=False)


def compute_sha256(path: Path) -> str:
    """Compute hex SHA-256 checksum for a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _find_chrome_executable(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit if Path(explicit).is_file() else None
    candidates: list[str] = []
    if sys.platform == "win32":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if base:
                candidates.append(str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))
                candidates.append(str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    for cand in candidates:
        if cand and Path(cand).is_file():
            return cand
    return None


class _AIMDController:
    """Adaptive concurrency controller governed by AIMD and Retry-After signals."""

    def __init__(self, initial: int = 4) -> None:
        self._lock = threading.Lock()
        self._window = max(1, int(initial))
        self._cooldown_until = 0.0

    @property
    def window(self) -> int:
        with self._lock:
            return self._window

    def on_success(self) -> None:
        with self._lock:
            if time.monotonic() >= self._cooldown_until:
                self._window += 1

    def on_throttle(self, retry_after_seconds: float | None = None) -> None:
        with self._lock:
            self._window = max(1, self._window // 2)
            delay = float(retry_after_seconds) if retry_after_seconds is not None else 2.0
            self._cooldown_until = max(self._cooldown_until, time.monotonic() + max(0.5, delay))


def _polyhaven_pick_file(slug: str, kind: str, preferred_res: str = "2k") -> str:
    """Resolve a direct Poly Haven download URL from its public API."""
    api_url = f"https://api.polyhaven.com/files/{urllib.parse.quote(slug)}"
    req = urllib.request.Request(api_url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    if kind == "hdri":
        hdri_map = payload.get("hdri", {})
        for res in (preferred_res, "2k", "1k", "4k"):
            res_entry = hdri_map.get(res, {})
            for fmt in ("hdr", "exr"):
                url = res_entry.get(fmt, {}).get("url")
                if url:
                    return str(url)
    else:
        branch = payload.get(kind, {})
        for res in (preferred_res, "2k", "1k"):
            res_entry = branch.get(res, {})
            for fmt in ("jpg", "png"):
                url = res_entry.get(fmt, {}).get("url")
                if url:
                    return str(url)
    raise RuntimeError(f"Poly Haven asset {slug!r} did not expose {kind!r} at {preferred_res}")


def _resolve_fantasy_duel_url(slug: str, kind: str, preferred_res: str, fallback_url: str) -> str:
    try:
        return _polyhaven_pick_file(slug, kind, preferred_res)
    except (OSError, urllib.error.URLError, json.JSONDecodeError, RuntimeError, ValueError) as exc:
        _LOG.warning("Poly Haven API lookup failed for %s/%s (%s); using fallback", slug, kind, exc)
        return fallback_url


def default_fantasy_duel_requests() -> list[AssetRequest]:
    """Return real CC0/open-license assets for the Fantasy Duel showcase."""
    hdri_url = _resolve_fantasy_duel_url(
        "kloppenheim_06",
        "hdri",
        "2k",
        "https://dl.polyhaven.org/file/ph-assets/HDRIs/hdr/2k/kloppenheim_06_2k.hdr",
    )
    stone_diff_url = _resolve_fantasy_duel_url(
        "castle_brick_01",
        "Diffuse",
        "2k",
        "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/2k/castle_brick_01/castle_brick_01_diff_2k.jpg",
    )
    stone_rough_url = _resolve_fantasy_duel_url(
        "castle_brick_01",
        "Rough",
        "2k",
        "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/2k/castle_brick_01/castle_brick_01_rough_2k.jpg",
    )
    stone_nor_url = _resolve_fantasy_duel_url(
        "castle_brick_01",
        "nor_gl",
        "2k",
        "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/2k/castle_brick_01/castle_brick_01_nor_gl_2k.jpg",
    )
    metal_diff_url = _resolve_fantasy_duel_url(
        "rusty_metal_02",
        "Diffuse",
        "2k",
        "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/2k/rusty_metal_02/rusty_metal_02_diff_2k.jpg",
    )
    metal_rough_url = _resolve_fantasy_duel_url(
        "rusty_metal_02",
        "Rough",
        "2k",
        "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/2k/rusty_metal_02/rusty_metal_02_rough_2k.jpg",
    )
    return [
        AssetRequest(
            asset_id="hdri_twilight_kloppenheim",
            name="Kloppenheim 06 Twilight HDRI (2K)",
            category="hdri",
            page_url="https://polyhaven.com/a/kloppenheim_06",
            download_url=hdri_url,
            source="polyhaven",
            expected_license="CC0",
            filename="kloppenheim_06_2k.hdr",
        ),
        AssetRequest(
            asset_id="tex_stone_castle_brick_diff",
            name="Castle Brick 01 Diffuse (2K)",
            category="texture_pbr",
            page_url="https://polyhaven.com/a/castle_brick_01",
            download_url=stone_diff_url,
            source="polyhaven",
            expected_license="CC0",
            filename="castle_brick_01_diff_2k.jpg",
        ),
        AssetRequest(
            asset_id="tex_stone_castle_brick_rough",
            name="Castle Brick 01 Roughness (2K)",
            category="texture_pbr",
            page_url="https://polyhaven.com/a/castle_brick_01",
            download_url=stone_rough_url,
            source="polyhaven",
            expected_license="CC0",
            filename="castle_brick_01_rough_2k.jpg",
        ),
        AssetRequest(
            asset_id="tex_stone_castle_brick_nor",
            name="Castle Brick 01 Normal GL (2K)",
            category="texture_pbr",
            page_url="https://polyhaven.com/a/castle_brick_01",
            download_url=stone_nor_url,
            source="polyhaven",
            expected_license="CC0",
            filename="castle_brick_01_nor_gl_2k.jpg",
        ),
        AssetRequest(
            asset_id="tex_metal_rusty_diff",
            name="Rusty Metal 02 Diffuse (2K)",
            category="texture_pbr",
            page_url="https://polyhaven.com/a/rusty_metal_02",
            download_url=metal_diff_url,
            source="polyhaven",
            expected_license="CC0",
            filename="rusty_metal_02_diff_2k.jpg",
        ),
        AssetRequest(
            asset_id="tex_metal_rusty_rough",
            name="Rusty Metal 02 Roughness (2K)",
            category="texture_pbr",
            page_url="https://polyhaven.com/a/rusty_metal_02",
            download_url=metal_rough_url,
            source="polyhaven",
            expected_license="CC0",
            filename="rusty_metal_02_rough_2k.jpg",
        ),
        AssetRequest(
            asset_id="sf2_timidity_gm",
            name="TimGM6mb General MIDI Orchestral SoundFont",
            category="audio_soundfont",
            page_url="https://github.com/craffel/pretty-midi/blob/main/pretty_midi/TimGM6mb.sf2",
            download_url="https://raw.githubusercontent.com/craffel/pretty-midi/main/pretty_midi/TimGM6mb.sf2",
            source="github_open",
            expected_license="MIT",
            filename="TimGM6mb.sf2",
        ),
    ]


class ParallelAssetBrowser:
    """Isolated Chrome CDP parallel asset acquirer with AIMD throttling."""

    def __init__(
        self,
        output_dir: Path,
        chrome_path: str | None = None,
        headless: bool = True,
        aimd_initial: int = 4,
        use_chrome: bool = True,
        profile_manager: PrivateProfilePartitionManager | None = None,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.chrome_path = _find_chrome_executable(chrome_path)
        self.headless = headless
        self.use_chrome = use_chrome
        self._aimd = _AIMDController(initial=aimd_initial)
        self.manifest_path = self.output_dir / "assets_manifest.json"
        self._chrome_proc: subprocess.Popen[bytes] | None = None
        self._owns_profile_manager = profile_manager is None
        self._profile_manager = (
            profile_manager if profile_manager is not None else PrivateProfilePartitionManager()
        )
        self._chrome_seat_id: str | None = None
        self._chrome_partition: SeatProfilePartition | None = None
        self._user_data_dir: Path | None = None
        self._cdp_port: int | None = None

    def _start_chrome(self) -> bool:
        if not self.use_chrome or not self.chrome_path:
            return False
        seat_id = f"asset-chrome-{uuid.uuid4().hex[:12]}"
        partition = self._profile_manager.allocate_seat(seat_id)
        self._chrome_seat_id = seat_id
        self._chrome_partition = partition
        user_data_dir = partition.user_data_dir
        self._user_data_dir = user_data_dir
        args = [
            self.chrome_path,
            *partition.build_chrome_launch_args(
                headless=self.headless,
                remote_debugging_port=0,
                extra_args=[
                    "--disable-extensions",
                    "--disable-background-networking",
                    "about:blank",
                ],
            ),
        ]
        try:
            self._chrome_proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            _LOG.warning("Failed to launch isolated Chrome: %s", exc)
            self._stop_chrome()
            return False

        port_file = user_data_dir / "DevToolsActivePort"
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if port_file.is_file():
                lines = port_file.read_text(encoding="utf-8", errors="replace").splitlines()
                if lines and lines[0].strip().isdigit():
                    self._cdp_port = int(lines[0].strip())
                    return True
            if self._chrome_proc.poll() is not None:
                break
            time.sleep(0.15)
        self._stop_chrome()
        return False

    def _stop_chrome(self) -> None:
        proc = self._chrome_proc
        self._chrome_proc = None
        self._cdp_port = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError as exc:
                    _LOG.debug("Chrome kill failed: %s", exc)
        seat_id = self._chrome_seat_id
        self._chrome_seat_id = None
        self._chrome_partition = None
        self._user_data_dir = None
        if seat_id is not None:
            self._profile_manager.release_seat(seat_id)

    def _cdp_open_and_close_tab(self, url: str) -> str:
        """Open a CDP tab for the given URL, read its title metadata, and close it."""
        if not self._cdp_port:
            return ""
        encoded = urllib.parse.quote(url, safe="")
        new_url = f"http://127.0.0.1:{self._cdp_port}/json/new?{encoded}"
        req = urllib.request.Request(new_url, method="PUT")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                tab_info = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError:
            with urllib.request.urlopen(new_url, timeout=10) as resp:
                tab_info = json.loads(resp.read().decode("utf-8"))
        tab_id = str(tab_info.get("id", ""))
        title = str(tab_info.get("title", ""))
        if tab_id:
            try:
                close_url = f"http://127.0.0.1:{self._cdp_port}/json/close/{tab_id}"
                urllib.request.urlopen(close_url, timeout=5).read()
            except (OSError, urllib.error.URLError) as exc:
                _LOG.debug("CDP tab close failed for %s: %s", tab_id, exc)
        return title

    def _load_existing_manifest(self) -> dict[str, dict[str, Any]]:
        if not self.manifest_path.is_file():
            return {}
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for item in data.get("receipts", []):
            asset_id = item.get("asset_id")
            if isinstance(asset_id, str):
                out[asset_id] = item
        return out

    def _try_fabric_cache(self, asset_id: str) -> dict[str, Any] | None:
        try:
            from fractalpus.world_state_fabric import SharedWorldStateFabric  # type: ignore[import-not-found]

            fabric = SharedWorldStateFabric()
            getter = getattr(fabric, "get_cached_asset", None)
            if callable(getter):
                cached = getter(asset_id)
                if isinstance(cached, dict):
                    return cached
        except (ImportError, OSError, RuntimeError, ValueError):
            return None
        return None

    def _check_cache(
        self,
        req: AssetRequest,
        existing: dict[str, dict[str, Any]],
    ) -> AssetReceipt | None:
        entry = existing.get(req.asset_id) or self._try_fabric_cache(req.asset_id)
        if not entry:
            return None
        local_path = str(entry.get("local_path", ""))
        expected_sha = str(entry.get("sha256", ""))
        if local_path and expected_sha and Path(local_path).is_file():
            actual_sha = compute_sha256(Path(local_path))
            if actual_sha == expected_sha:
                size_bytes = Path(local_path).stat().st_size
                return AssetReceipt(
                    asset_id=req.asset_id,
                    name=req.name,
                    category=req.category,
                    source=req.source,
                    page_url=req.page_url,
                    download_url=req.download_url,
                    license_name=str(entry.get("license_name", req.expected_license)),
                    status="cache_hit",
                    local_path=local_path,
                    size_bytes=size_bytes,
                    sha256=actual_sha,
                    cache_hit=True,
                    fetched_utc=_utc_now_iso(),
                )
        return None

    def _resolve_filename(self, req: AssetRequest) -> str:
        if req.filename:
            return Path(req.filename).name
        parsed = urllib.parse.urlparse(req.download_url or req.page_url)
        name = Path(parsed.path).name
        return name if name else f"{req.asset_id}.bin"

    def _acquire_one(
        self,
        req: AssetRequest,
        existing: dict[str, dict[str, Any]],
        chrome_active: bool,
    ) -> AssetReceipt:
        cached = self._check_cache(req, existing)
        if cached is not None:
            return cached

        license_verdict = evaluate_license(req.expected_license)
        if not license_verdict.allowed:
            return AssetReceipt(
                asset_id=req.asset_id,
                name=req.name,
                category=req.category,
                source=req.source,
                page_url=req.page_url,
                download_url=req.download_url,
                license_name=license_verdict.license_name,
                status="license_rejected",
                error=license_verdict.reason,
                fetched_utc=_utc_now_iso(),
            )

        tab_title = ""
        if chrome_active:
            try:
                tab_title = self._cdp_open_and_close_tab(req.page_url)
            except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError) as exc:
                _LOG.debug("CDP tab inspect skipped for %s: %s", req.asset_id, exc)

        pre_gate = detect_tier_b_gate(req.page_url, title=tab_title)
        if pre_gate.gated:
            return AssetReceipt(
                asset_id=req.asset_id,
                name=req.name,
                category=req.category,
                source=req.source,
                page_url=req.page_url,
                download_url=req.download_url,
                license_name=license_verdict.license_name,
                status="tier_b_gated",
                gate_kind=pre_gate.gate_kind,
                error=pre_gate.reason,
                fetched_utc=_utc_now_iso(),
            )

        if not req.download_url:
            return AssetReceipt(
                asset_id=req.asset_id,
                name=req.name,
                category=req.category,
                source=req.source,
                page_url=req.page_url,
                download_url="",
                license_name=license_verdict.license_name,
                status="failed",
                error="missing download_url",
                fetched_utc=_utc_now_iso(),
            )

        filename = self._resolve_filename(req)
        dest = self.output_dir / filename
        seat_id = f"asset-seat-{req.asset_id}-{uuid.uuid4().hex[:8]}"
        partition = self._profile_manager.allocate_seat(seat_id)
        tmp_dest = partition.download_dir / (filename + ".part")
        try:
            http_req = urllib.request.Request(req.download_url, headers={"User-Agent": _USER_AGENT})
            with urllib.request.urlopen(http_req, timeout=60) as resp:
                status_code = getattr(resp, "status", 200)
                content_type = resp.headers.get("Content-Type", "")
                if "text/html" in content_type.lower():
                    body_sample = resp.read(8192).decode("utf-8", errors="replace")
                    gate = detect_tier_b_gate(req.download_url, title=tab_title, body_text=body_sample, status_code=status_code)
                    if gate.gated:
                        return AssetReceipt(
                            asset_id=req.asset_id,
                            name=req.name,
                            category=req.category,
                            source=req.source,
                            page_url=req.page_url,
                            download_url=req.download_url,
                            license_name=license_verdict.license_name,
                            status="tier_b_gated",
                            gate_kind=gate.gate_kind,
                            error=gate.reason,
                            fetched_utc=_utc_now_iso(),
                        )
                    return AssetReceipt(
                        asset_id=req.asset_id,
                        name=req.name,
                        category=req.category,
                        source=req.source,
                        page_url=req.page_url,
                        download_url=req.download_url,
                        license_name=license_verdict.license_name,
                        status="failed",
                        error=f"unexpected HTML response ({content_type}) instead of asset binary",
                        fetched_utc=_utc_now_iso(),
                    )

                with tmp_dest.open("wb") as out_fh:
                    shutil.copyfileobj(resp, out_fh, length=1024 * 1024)

            shutil.move(str(tmp_dest), str(dest))
            sha256 = compute_sha256(dest)
            size_bytes = dest.stat().st_size
            self._aimd.on_success()
            return AssetReceipt(
                asset_id=req.asset_id,
                name=req.name,
                category=req.category,
                source=req.source,
                page_url=req.page_url,
                download_url=req.download_url,
                license_name=license_verdict.license_name,
                status="downloaded",
                local_path=str(dest),
                size_bytes=size_bytes,
                sha256=sha256,
                cache_hit=False,
                fetched_utc=_utc_now_iso(),
            )
        except urllib.error.HTTPError as exc:
            if tmp_dest.exists():
                tmp_dest.unlink(missing_ok=True)
            if exc.code == 429:
                retry_after = exc.headers.get("Retry-After")
                parsed_retry = float(retry_after) if retry_after and retry_after.isdigit() else None
                self._aimd.on_throttle(parsed_retry)
            gate = detect_tier_b_gate(req.download_url, title=tab_title, status_code=exc.code)
            if gate.gated:
                return AssetReceipt(
                    asset_id=req.asset_id,
                    name=req.name,
                    category=req.category,
                    source=req.source,
                    page_url=req.page_url,
                    download_url=req.download_url,
                    license_name=license_verdict.license_name,
                    status="tier_b_gated",
                    gate_kind=gate.gate_kind,
                    error=gate.reason,
                    fetched_utc=_utc_now_iso(),
                )
            return AssetReceipt(
                asset_id=req.asset_id,
                name=req.name,
                category=req.category,
                source=req.source,
                page_url=req.page_url,
                download_url=req.download_url,
                license_name=license_verdict.license_name,
                status="failed",
                error=f"HTTP {exc.code}: {exc.reason}",
                fetched_utc=_utc_now_iso(),
            )
        except (OSError, urllib.error.URLError, TimeoutError, ValueError) as exc:
            if tmp_dest.exists():
                tmp_dest.unlink(missing_ok=True)
            return AssetReceipt(
                asset_id=req.asset_id,
                name=req.name,
                category=req.category,
                source=req.source,
                page_url=req.page_url,
                download_url=req.download_url,
                license_name=license_verdict.license_name,
                status="failed",
                error=str(exc),
                fetched_utc=_utc_now_iso(),
            )
        finally:
            self._profile_manager.release_seat(seat_id)

    def _write_manifest_atomic(self, result: AcquisitionRunResult) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.manifest_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
        tmp_path.replace(self.manifest_path)

    def acquire(self, requests: Sequence[AssetRequest]) -> AcquisitionRunResult:
        """Acquire all requested assets in parallel and write assets_manifest.json atomically."""
        self.output_dir.mkdir(parents=True, exist_ok=True)
        started = _utc_now_iso()
        existing = self._load_existing_manifest()
        chrome_active = False
        receipts: list[AssetReceipt] = []
        workers = max(1, self._aimd.window)

        try:
            chrome_active = self._start_chrome()
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(self._acquire_one, req, existing, chrome_active): req
                    for req in requests
                }
                for fut in concurrent.futures.as_completed(future_map):
                    receipts.append(fut.result())
        finally:
            self._stop_chrome()
            if self._owns_profile_manager:
                self._profile_manager.cleanup_all()

        order = {req.asset_id: idx for idx, req in enumerate(requests)}
        receipts.sort(key=lambda r: order.get(r.asset_id, len(order)))
        result = AcquisitionRunResult(
            output_dir=str(self.output_dir),
            manifest_path=str(self.manifest_path),
            receipts=receipts,
            started_utc=started,
            completed_utc=_utc_now_iso(),
            chrome_used=chrome_active,
            concurrent_tabs=workers,
        )
        self._write_manifest_atomic(result)
        return result


def run_parallel_asset_acquire(
    output_dir: str | Path,
    requests: Sequence[AssetRequest] | None = None,
    headless: bool = True,
    use_chrome: bool = True,
) -> dict[str, Any]:
    """Run a parallel asset acquisition pass and return the JSON-serializable result dict."""
    target_requests = list(requests) if requests is not None else default_fantasy_duel_requests()
    browser = ParallelAssetBrowser(
        output_dir=Path(output_dir),
        headless=headless,
        use_chrome=use_chrome,
    )
    return browser.acquire(target_requests).to_dict()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Parallel open-license asset browser for Ghost Hands.")
    parser.add_argument("--output-dir", required=True, help="Directory to store downloaded assets and manifest.")
    parser.add_argument("--preset", choices=["fantasy-duel"], default="fantasy-duel", help="Asset preset to acquire.")
    parser.add_argument("--headless", action="store_true", default=False, help="Run isolated Chrome headless.")
    parser.add_argument("--no-chrome", action="store_true", default=False, help="Skip launching isolated Chrome.")
    parser.add_argument("--json", action="store_true", default=False, help="Emit JSON result to stdout.")
    args = parser.parse_args(argv)

    requests = default_fantasy_duel_requests() if args.preset == "fantasy-duel" else []
    payload = run_parallel_asset_acquire(
        output_dir=args.output_dir,
        requests=requests,
        headless=args.headless,
        use_chrome=not args.no_chrome,
    )
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        summary = payload["summary"]
        print(
            f"manifest={payload['manifest_path']} chrome={payload['chrome_used']} "
            f"downloaded={summary['downloaded']} cache_hit={summary['cache_hit']} "
            f"failed={summary['failed']} gated={summary['tier_b_gated']}"
        )
    return 0 if payload["summary"]["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
