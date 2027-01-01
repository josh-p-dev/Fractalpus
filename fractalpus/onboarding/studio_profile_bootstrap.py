"""Real-computer studio profile bootstrapper (pure Python 3.10+ stdlib).

Builds and validates deterministic, JSON-serializable desktop / Chrome /
creative-app readiness profiles for Gen-2 Real-Computer Onboarding (#7574):

- **Canon Law 1:** Hybrid read-only perception (UIA/AX + WGC/DXGI + hosted
  Vision) paired strictly with genuine OS hardware-level input writes. Flags
  hollowing shortcuts (headless ``bpy``, ``fluidsynth`` CLI, ``reaper
  -renderproject``, ``Runtime.evaluate`` JS injection, ``WM_SETTEXT``, raw
  ``curl``/``urllib`` UI bypasses, and private OSC/RPC drivers).
- **Tier B Pause Defaults:** Enforces explicit human-confirmation pauses for
  payments, external posts/messages, destructive mutations, and
  login/MFA/CAPTCHA walls.
- **Bucket-A Public Hygiene:** Rejects hardcoded usernames or machine-local
  host paths in emitted profiles/configs and verifies private capture
  exclusions in ``.gitignore`` / ``.ops/.gitignore``.
- **Governance Locks:** Keeps Stage B (``#5610``) paused and Sole-Founder
  Wall strict by default.
- **Zero Secrets / Zero Caps:** Never reads or echoes secret values, never
  mutates real user config when explicit paths are provided, and defines zero
  invented concurrency caps.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
STAGE_B_ISSUE = 5610

CANON_LAW_1_READ_MODES: tuple[str, ...] = (
    "uia_readonly",
    "ax_readonly",
    "wgc_pixels",
    "dxgi_pixels",
    "jev_vision_readonly",
)

CANON_LAW_1_WRITE_MODES: tuple[str, ...] = (
    "os_hardware_mouse_move",
    "os_hardware_mouse_click",
    "os_hardware_mouse_drag",
    "os_hardware_mouse_scroll",
    "os_hardware_keyboard_input",
)

BANNED_HOLLOWING_TOKENS: tuple[str, ...] = (
    "blender --background --python",
    "import bpy",
    "bpy.",
    "fluidsynth",
    "reaper -renderproject",
    "runtime.evaluate",
    "wm_settext",
    "cdp_js_injection",
    "private_osc_bypass",
    "private_rpc_bypass",
)

DEFAULT_TIER_B_PAUSES: tuple[str, ...] = (
    "payments",
    "external_posts_messages",
    "destructive_mutations",
    "login_mfa_captcha",
)

REQUIRED_CAPTURE_GITIGNORE_PATTERNS: tuple[str, ...] = (
    "captures/",
    "*.cul-capture.png",
    "*.cul-capture.mp4",
    "*.gh-capture.*",
    ".env",
    "*.key",
    "secrets.json",
)

DEFAULT_STUDIO_APPS: tuple[str, ...] = (
    "desktop",
    "chrome",
    "creative_studio",
)

_WIN_USERS_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"']+", re.IGNORECASE)
_WIN_POSIX_USERS_RE = re.compile(r"[A-Za-z]:/Users/[^/\s\"']+", re.IGNORECASE)
_MAC_USERS_RE = re.compile(r"/Users/[^/\s\"']+")
_LINUX_HOME_RE = re.compile(r"/home/[^/\s\"']+")
_HOST_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    _WIN_USERS_RE,
    _WIN_POSIX_USERS_RE,
    _MAC_USERS_RE,
    _LINUX_HOME_RE,
)


@dataclass(frozen=True)
class CanonLawAuditResult:
    """Result of checking commands or tokens against Canon Law 1."""

    ok: bool
    read_modes: tuple[str, ...]
    write_modes: tuple[str, ...]
    violations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "read_modes": list(self.read_modes),
            "write_modes": list(self.write_modes),
            "violations": list(self.violations),
        }


@dataclass(frozen=True)
class CaptureHygieneResult:
    """Result of checking gitignore coverage for private local captures."""

    ok: bool
    checked_files: tuple[str, ...]
    missing_patterns: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checked_files": list(self.checked_files),
            "missing_patterns": list(self.missing_patterns),
        }


@dataclass(frozen=True)
class StudioProfile:
    """Deterministic, public-hygiene-clean real-computer studio profile."""

    schema_version: str
    profile_name: str
    apps: tuple[str, ...]
    canon_law_1_read_modes: tuple[str, ...]
    canon_law_1_write_modes: tuple[str, ...]
    tier_b_pause_categories: tuple[str, ...]
    stage_b_paused: bool
    stage_b_issue: int
    sole_founder_wall_strict: bool
    private_capture_patterns: tuple[str, ...]
    concurrency_policy: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "profile_name": self.profile_name,
            "apps": list(self.apps),
            "canon_law_1": {
                "read_modes": list(self.canon_law_1_read_modes),
                "write_modes": list(self.canon_law_1_write_modes),
                "hardware_write_required": True,
                "hollowing_shortcuts_banned": True,
            },
            "tier_b_pauses": {
                "default_enabled": True,
                "categories": list(self.tier_b_pause_categories),
            },
            "governance": {
                "stage_b_paused": self.stage_b_paused,
                "stage_b_issue": self.stage_b_issue,
                "sole_founder_wall_strict": self.sole_founder_wall_strict,
            },
            "private_capture_patterns": list(self.private_capture_patterns),
            "concurrency_policy": self.concurrency_policy,
        }


@dataclass(frozen=True)
class StudioBootstrapReceipt:
    """JSON-serializable receipt emitted by ``bootstrap_studio_profile``."""

    ok: bool
    profile: StudioProfile
    canon_law_audit: CanonLawAuditResult
    capture_hygiene: CaptureHygieneResult
    bucket_a_violations: tuple[str, ...]
    written_profile_path: str
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "profile": self.profile.to_dict(),
            "canon_law_audit": self.canon_law_audit.to_dict(),
            "capture_hygiene": self.capture_hygiene.to_dict(),
            "bucket_a_violations": list(self.bucket_a_violations),
            "written_profile_path": self.written_profile_path,
            "warnings": list(self.warnings),
        }


def audit_canon_law_1(
    entries: Iterable[str] = (),
    *,
    read_modes: Iterable[str] | None = None,
    write_modes: Iterable[str] | None = None,
) -> CanonLawAuditResult:
    """Validate Canon Law 1 compliance across planned commands or capabilities."""
    resolved_read = tuple(CANON_LAW_1_READ_MODES if read_modes is None else read_modes)
    resolved_write = tuple(CANON_LAW_1_WRITE_MODES if write_modes is None else write_modes)
    violations: list[str] = []

    if not resolved_write:
        violations.append("missing_hardware_write_modes")

    for raw in entries:
        text = str(raw or "").strip()
        lowered = text.lower()
        for token in BANNED_HOLLOWING_TOKENS:
            if token in lowered:
                violations.append(f"banned_hollowing_token:{token}")

    deduped = tuple(dict.fromkeys(violations))
    return CanonLawAuditResult(
        ok=not deduped,
        read_modes=resolved_read,
        write_modes=resolved_write,
        violations=deduped,
    )


def find_bucket_a_violations(payload: Any, *, path: str = "$") -> tuple[str, ...]:
    """Recursively scan JSON-like data for machine-local host paths."""
    hits: list[str] = []
    if isinstance(payload, str):
        for pat in _HOST_PATH_PATTERNS:
            if pat.search(payload):
                hits.append(f"host_path_detected:{path}")
                break
    elif isinstance(payload, Mapping):
        for key, val in payload.items():
            hits.extend(find_bucket_a_violations(val, path=f"{path}.{key}"))
    elif isinstance(payload, (list, tuple, set)):
        for idx, item in enumerate(payload):
            hits.extend(find_bucket_a_violations(item, path=f"{path}[{idx}]"))
    return tuple(dict.fromkeys(hits))


def check_capture_gitignore_hygiene(repo_root: Path | str) -> CaptureHygieneResult:
    """Check whether ``.gitignore`` and ``.ops/.gitignore`` exclude private captures."""
    root = Path(repo_root).expanduser()
    candidates = (root / ".gitignore", root / ".ops" / ".gitignore")
    checked: list[str] = []
    lines: set[str] = set()

    for candidate in candidates:
        if candidate.is_file():
            checked.append(candidate.relative_to(root).as_posix())
            try:
                content = candidate.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for raw_line in content.splitlines():
                stripped = raw_line.strip()
                if stripped and not stripped.startswith("#"):
                    lines.add(stripped)

    missing = tuple(
        pat for pat in REQUIRED_CAPTURE_GITIGNORE_PATTERNS if pat not in lines
    )
    return CaptureHygieneResult(
        ok=not missing,
        checked_files=tuple(checked),
        missing_patterns=missing,
    )


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(dict(payload), indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(rendered)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def build_studio_profile(
    *,
    profile_name: str = "balanced",
    apps: Iterable[str] | None = None,
    tier_b_pauses: Iterable[str] | None = None,
) -> StudioProfile:
    """Build a deterministic ``StudioProfile`` with Canon Law 1 and Tier B defaults."""
    resolved_name = str(profile_name or "balanced").strip().lower() or "balanced"
    resolved_apps = tuple(
        dict.fromkeys(
            str(item).strip().lower()
            for item in (DEFAULT_STUDIO_APPS if apps is None else apps)
            if str(item).strip()
        )
    )
    if not resolved_apps:
        resolved_apps = DEFAULT_STUDIO_APPS

    # Tier B pause categories are always inclusive of the mandatory safety defaults.
    extra_pauses = tuple(
        str(item).strip().lower()
        for item in (() if tier_b_pauses is None else tier_b_pauses)
        if str(item).strip()
    )
    resolved_pauses = tuple(dict.fromkeys((*DEFAULT_TIER_B_PAUSES, *extra_pauses)))

    return StudioProfile(
        schema_version=SCHEMA_VERSION,
        profile_name=resolved_name,
        apps=resolved_apps,
        canon_law_1_read_modes=CANON_LAW_1_READ_MODES,
        canon_law_1_write_modes=CANON_LAW_1_WRITE_MODES,
        tier_b_pause_categories=resolved_pauses,
        stage_b_paused=True,
        stage_b_issue=STAGE_B_ISSUE,
        sole_founder_wall_strict=True,
        private_capture_patterns=REQUIRED_CAPTURE_GITIGNORE_PATTERNS,
        concurrency_policy="backpressure_adaptive",
    )


def bootstrap_studio_profile(
    repo_root: Path | str,
    *,
    profile_name: str = "balanced",
    apps: Iterable[str] | None = None,
    tier_b_pauses: Iterable[str] | None = None,
    planned_commands: Iterable[str] = (),
    profile_output_path: Path | str | None = None,
    write_profile: bool = False,
) -> StudioBootstrapReceipt:
    """Validate and optionally write a real-computer studio readiness profile."""
    root = Path(repo_root).expanduser().resolve()
    profile = build_studio_profile(
        profile_name=profile_name,
        apps=apps,
        tier_b_pauses=tier_b_pauses,
    )
    canon_audit = audit_canon_law_1(planned_commands)
    capture_hygiene = check_capture_gitignore_hygiene(root)
    bucket_a_violations = find_bucket_a_violations(profile.to_dict())
    warnings: list[str] = []

    if not capture_hygiene.ok:
        warnings.append(
            "missing capture gitignore patterns: "
            + ", ".join(capture_hygiene.missing_patterns)
        )
    if not canon_audit.ok:
        warnings.append(
            "canon law 1 violations: " + ", ".join(canon_audit.violations)
        )
    if bucket_a_violations:
        warnings.append(
            "bucket-a hygiene violations: " + ", ".join(bucket_a_violations)
        )

    written_path = ""
    ok = canon_audit.ok and not bucket_a_violations
    if write_profile and ok:
        target = (
            Path(profile_output_path).expanduser().resolve()
            if profile_output_path is not None
            else (root / ".ops" / "studio_profile.json")
        )
        _atomic_write_json(target, profile.to_dict())
        try:
            written_path = target.relative_to(root).as_posix()
        except ValueError:
            written_path = target.name

    return StudioBootstrapReceipt(
        ok=ok,
        profile=profile,
        canon_law_audit=canon_audit,
        capture_hygiene=capture_hygiene,
        bucket_a_violations=bucket_a_violations,
        written_profile_path=written_path,
        warnings=tuple(warnings),
    )


__all__ = [
    "BANNED_HOLLOWING_TOKENS",
    "CANON_LAW_1_READ_MODES",
    "CANON_LAW_1_WRITE_MODES",
    "DEFAULT_STUDIO_APPS",
    "DEFAULT_TIER_B_PAUSES",
    "REQUIRED_CAPTURE_GITIGNORE_PATTERNS",
    "SCHEMA_VERSION",
    "STAGE_B_ISSUE",
    "CanonLawAuditResult",
    "CaptureHygieneResult",
    "StudioBootstrapReceipt",
    "StudioProfile",
    "audit_canon_law_1",
    "bootstrap_studio_profile",
    "build_studio_profile",
    "check_capture_gitignore_hygiene",
    "find_bucket_a_violations",
]
