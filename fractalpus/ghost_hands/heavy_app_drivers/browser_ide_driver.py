"""Browser and IDE workflow driver with fail-closed security and deopt rails.

Enforces deopt bailout semantics (GATE-05), remote URL SSRF blocking (GATE-08),
strict capture path containment inside ``.ops/captures/``, and zero invented
concurrency/tab caps (GATE-02).
"""

from __future__ import annotations

import ipaddress
import os
import shutil
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


@dataclass(frozen=True)
class DeoptPolicy:
    """Fail-closed deoptimization policy for browser/IDE UI steps (GATE-05)."""

    fallback_tier: str = "s1_jev_vision"
    secondary_tier: str = "s2_multimodal"
    max_selector_retries: int = 2
    emit_deopt_bailout: bool = True
    allow_regex_semantic_verdicts: bool = False

    def __post_init__(self) -> None:
        if self.allow_regex_semantic_verdicts:
            raise ValueError("DeoptPolicy forbids allow_regex_semantic_verdicts=True (GATE-05)")
        if not self.emit_deopt_bailout:
            raise ValueError("DeoptPolicy requires emit_deopt_bailout=True (GATE-05)")


def validate_remote_target_url(url: str, *, allow_loopback: bool = False) -> str:
    """Validate a target URL, failing closed on unsafe schemes or private IPs (GATE-08)."""
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Disallowed URL scheme {scheme!r}; only http/https are permitted")

    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError(f"URL is missing a host: {url!r}")

    if host == "localhost":
        if not allow_loopback:
            raise ValueError(f"Loopback host {host!r} is disallowed unless allow_loopback=True")
        return url.strip()

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Hostname (not an IP literal)
        return url.strip()

    if ip.is_loopback:
        if not allow_loopback:
            raise ValueError(f"Loopback IP {host!r} is disallowed unless allow_loopback=True")
        return url.strip()

    if ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        raise ValueError(f"Private/link-local/metadata IP {host!r} is disallowed (GATE-08)")

    return url.strip()


def validate_capture_path(
    path: str | os.PathLike[str],
    repo_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Ensure a capture output path resolves strictly inside ``.ops/captures/``."""
    base = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    captures_root = (base / ".ops" / "captures").resolve()
    target = Path(path)
    resolved = target.resolve() if target.is_absolute() else (base / target).resolve()
    try:
        resolved.relative_to(captures_root)
    except ValueError as exc:
        raise ValueError(
            f"Capture path {resolved} must be strictly inside {captures_root}"
        ) from exc
    return resolved


class BrowserIdeWorkflowDriver:
    """Planner for browser and IDE workflows with fail-closed deopt bailouts."""

    def __init__(self, deopt_policy: DeoptPolicy | None = None) -> None:
        self.deopt_policy = deopt_policy if deopt_policy is not None else DeoptPolicy()

    def plan_workflow(self, steps: Sequence[dict[str, Any]]) -> dict[str, Any]:
        """Plan an ordered workflow without imposing artificial tab/concurrency caps."""
        planned: list[dict[str, Any]] = []
        for idx, step in enumerate(steps):
            step_id = str(step.get("id") or f"step_{idx}")
            entry = dict(step)
            entry["id"] = step_id
            if "url" in entry and entry["url"] is not None:
                entry["url"] = validate_remote_target_url(
                    str(entry["url"]),
                    allow_loopback=bool(entry.get("allow_loopback", False)),
                )
            entry["fallback_tier"] = self.deopt_policy.fallback_tier
            entry["secondary_tier"] = self.deopt_policy.secondary_tier
            entry["max_selector_retries"] = self.deopt_policy.max_selector_retries
            planned.append(entry)
        return {
            "steps": planned,
            "count": len(planned),
            "deopt_policy": {
                "fallback_tier": self.deopt_policy.fallback_tier,
                "secondary_tier": self.deopt_policy.secondary_tier,
                "max_selector_retries": self.deopt_policy.max_selector_retries,
                "emit_deopt_bailout": self.deopt_policy.emit_deopt_bailout,
                "allow_regex_semantic_verdicts": self.deopt_policy.allow_regex_semantic_verdicts,
            },
        }

    def emit_deopt_bailout(
        self,
        step_id: str,
        reason: str,
        fallback_tier: str | None = None,
    ) -> dict[str, Any]:
        """Emit a structured deoptimization bailout event for a workflow step."""
        return {
            "event": "deopt_bailout",
            "step_id": str(step_id),
            "reason": str(reason),
            "fallback_tier": fallback_tier or self.deopt_policy.fallback_tier,
            "secondary_tier": self.deopt_policy.secondary_tier,
        }


def probe_browser_ide_capability() -> dict[str, Any]:
    """Probe local Chrome, Edge, and VS Code binaries without launching them."""
    win_candidates: dict[str, list[str]] = {
        "chrome": [
            "C:/Program Files/Google/Chrome/Application/chrome.exe",
            "C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
        ],
        "msedge": [
            "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
            "C:/Program Files/Microsoft/Edge/Application/msedge.exe",
        ],
        "code": [
            "C:/Program Files/Microsoft VS Code/Code.exe",
        ],
    }
    detected: dict[str, str | None] = {}
    for app in ("chrome", "msedge", "code"):
        found = shutil.which(app)
        if found is None and sys.platform == "win32":
            for candidate in win_candidates[app]:
                if Path(candidate).exists():
                    found = candidate
                    break
        detected[app] = found

    installed = any(v is not None for v in detected.values())
    return {
        "driver": "browser_ide",
        "installed": installed,
        "detected_apps": detected,
        "mode": "live_os_app" if installed else "protocol_loopback_only",
    }
