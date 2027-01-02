"""Shared constants, regexes, path/config/IO helpers for RSI metrics."""
from __future__ import annotations

import datetime as _dt
import fnmatch
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parent.parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path = [_REPO_ROOT, *sys.path]

from fractalpus.strangler_cells.rsi_metrics_helpers import (
    _is_number,
    _norm_level,
)

try:
    from _sibling_loader import (
        load_sibling_module,
        try_load_sibling_module,
    )
except ImportError:
    from scripts._sibling_loader import (
        load_sibling_module,
        try_load_sibling_module,
    )

__all__ = [
    "load_sibling_module",
    "try_load_sibling_module",
]

_STEPS_REASON_RE = re.compile(r"\bsteps\s*=\s*(\d+)\b", re.IGNORECASE)
_WAVE_DIR_RE = re.compile(r"^wave[-_]?\d+.*$", re.IGNORECASE)
_NON_WAVE_TOP_DIRS: frozenset[str] = frozenset({"shifts", "briefs", "blackboard", "logs", "tmp"})

# Role/slot keywords used ONLY for the explicitly labeled ops-to-strategy conversation proxy.
_OPS_ROLES: frozenset[str] = frozenset({
    "chief_of_staff",
    "hygiene",
    "ci",
    "release",
    "packaging",
    "docs",
    "chore",
    "triage",
    "integrator",
    "qa",
    "ops",
    "verifier",
})
_STRATEGY_ROLES: frozenset[str] = frozenset({
    "coordinator",
    "architect",
    "researcher",
    "research",
    "recon",
    "planner",
    "scout",
})
_OPS_HINT_TOKENS: tuple[str, ...] = (
    "hygiene",
    "ci_release",
    "ci-",
    "packaging",
    "runtime_qa",
    "docs",
    "chore",
    "triage",
    "hotfix",
    "chief_of_staff",
    "integrator",
    "verifier",
    "release",
    "install",
    "upgrade",
)
_CI_FAIL_TEXT_RE = re.compile(
    r"(?:\bci\b.{0,40}\b(?:fail|failed|red|error|broken|bug)\b|\b(?:fail|failed|red|broken)\b.{0,40}\bci\b)",
    re.IGNORECASE,
)
_WINDOWS_CI_TEXT_RE = re.compile(r"\bwindows\b.{0,40}\b(?:ci|winerror|symlink|bom|fail|red)\b", re.IGNORECASE)
_PACKAGING_TEXT_RE = re.compile(r"\b(?:pyproject\.toml|manifest\.in|wheel|sdist|packaging|setuptools)\b", re.IGNORECASE)

_SCORECARD_DOWNGRADE_MIN_TELEMETRY: int = 5
_DEFAULT_BRAIN_DIR: Path = Path.home() / ".gemini" / "antigravity" / "brain"
_UUID_CID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_WAVE_NUM_RE = re.compile(r"wave[-_]?(\d+)", re.IGNORECASE)
_THIRD_PARTY_LLAMA_RE = re.compile(r"(?:^|[-_\s])llama[-_]?(?:l)?3(?:$|[-_\s\d])", re.IGNORECASE)
_COMPLETED_STATUSES: frozenset[str] = frozenset({"completed", "done", "succeeded", "success"})
_FAILED_OR_BLOCKED_STATUSES: frozenset[str] = frozenset({
    "failed",
    "error",
    "blocked",
    "timeout",
    "aborted",
    "cancelled",
    "canceled",
})
_TERMINAL_STATUSES: frozenset[str] = _COMPLETED_STATUSES | _FAILED_OR_BLOCKED_STATUSES
_EXPLICIT_LEVELS: frozenset[str] = frozenset({"L0", "L1", "L2", "L3"})
_LIGHTWEIGHT_ROLES: frozenset[str] = frozenset({
    "chief_of_staff",
    "researcher",
    "research",
    "recon",
    "scout",
    "verifier",
    "skeptic",
    "hygiene",
    "docs",
    "chore",
    "qa",
})
_TIER_COST_RANK: dict[str, int] = {
    "l3_subagent": 0,
    "l3": 0,
    "worker": 0,
    "l2": 1,
    "l1": 2,
    "l0": 3,
}
_TIER_COST_UNITS: dict[str, int] = {
    "l0": 8,
    "l1": 4,
    "l2": 2,
    "l3": 1,
    "l3_subagent": 1,
    "worker": 1,
}
_VERIFIER_ROLES: frozenset[str] = frozenset({"verifier", "skeptic"})
_L3_TOKEN_RE = re.compile(r"(?:^|[-_\s])l3(?:$|[-_\s])", re.IGNORECASE)
_L3_SUBAGENT_TOKEN_RE = re.compile(r"(?:^|[-_\s])l3[-_]?subagent(?:$|[-_\s])", re.IGNORECASE)
_SCORECARD_HIGH_SUCCESS: float = 0.85
_SCORECARD_LOW_SUCCESS: float = 0.60
_SCORECARD_HIGH_COMPACTION_RATE: float = 1.5
_SCORECARD_HIGH_HANDOFF_RATE: float = 0.5
_SCORECARD_LIGHT_STEPS_MAX: float = 60.0
_SCORECARD_LIGHT_COST_MAX: float = 0.50


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: Any) -> _dt.datetime | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = _dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return dt.astimezone(_dt.timezone.utc)


def _is_finite_nonneg_number(val: Any) -> bool:
    return _is_number(val) and math.isfinite(float(val)) and float(val) >= 0.0


def _classify_model_tier(model: str, level: str = "") -> str:
    """Map an explicit model slug (and optional level) to a tier without fabricating missing values."""
    if not model:
        return "unknown"
    m = model.strip().lower()
    if "neon-high" in m or "neon_high" in m or "neon-xhigh" in m:
        return "l0"
    if "neon-medium" in m or "neon-low" in m or "neon_medium" in m or "neon_low" in m:
        return "l1"
    if "helium-high" in m or "helium_high" in m:
        return "l2"
    if "helium-medium" in m or "helium-low" in m or "helium_medium" in m or "helium_low" in m:
        if _norm_level(level) == "L3":
            return "l3"
        return "worker"
    if "astra" in m:
        return "peer_sniper"
    # P1-E8: Exclude third-party model families like llama-l3-8b / llama3 from Fractalpus L3 tier.
    if _THIRD_PARTY_LLAMA_RE.search(m):
        return "other"
    if _L3_SUBAGENT_TOKEN_RE.search(m):
        return "l3_subagent"
    if _L3_TOKEN_RE.search(m):
        return "l3"
    return "other"


def _load_json_file(path: Path, warnings: list[str], ops_dir: Path) -> Any | None:
    try:
        rel = _rel_label(path, ops_dir)
    except ValueError:
        rel = path.name
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        warnings.append(f"unreadable_file: {rel} ({exc.__class__.__name__})")
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        warnings.append(f"malformed_json: {rel} (line {exc.lineno}, col {exc.colno})")
        return None


def _unlinked_cid(path: Path, ops_dir: Path, file_wave: str, slot_fb: str, extra: str = "") -> str:
    """Build a collision-free synthetic CID for unlinked artifacts using a sha256 path hash."""
    try:
        rel = _rel_label(path, ops_dir)
    except ValueError:
        rel = path.name
    raw_key = f"{rel}:{extra}" if extra else rel
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:8]
    return f"unlinked:{file_wave}:{slot_fb}:{digest}"


def _is_valid_uuid_cid(cid: str) -> bool:
    return bool(cid and _UUID_CID_RE.match(cid))


def _rel_label(path: Path, ops_dir: Path) -> str:
    return path.resolve().relative_to(ops_dir.resolve()).as_posix()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".rsi_metrics_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        last_exc: Exception | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                return
            except PermissionError as exc:
                last_exc = exc
                time.sleep(0.05 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _infer_wave_from_path(path: Path, ops_dir: Path) -> str:
    try:
        rel_parts = path.resolve().relative_to(ops_dir.resolve()).parts
    except ValueError:
        return "root"
    if len(rel_parts) >= 2:
        top = rel_parts[0]
        if top.lower() in _NON_WAVE_TOP_DIRS:
            return "root"
        return top
    return "root"


def _infer_wave_from_output_dir(output_dir: str, ops_dir: Path) -> str:
    if not output_dir:
        return ""
    norm = output_dir.replace("\\", "/").strip("/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return ""

    ops_name = ops_dir.name.lower()
    for idx, part in enumerate(parts):
        if part.lower() == ops_name and idx + 1 < len(parts):
            nxt = parts[idx + 1]
            if nxt.lower() in _NON_WAVE_TOP_DIRS:
                return "root"
            if idx + 2 < len(parts) or _WAVE_DIR_RE.match(nxt):
                return nxt
            return "root"

    for part in parts:
        if _WAVE_DIR_RE.match(part):
            return part
        if part.lower() == "shifts":
            return "root"
    return ""


def _load_config_loader() -> Any | None:
    """Import sibling config_loader module if available."""
    return try_load_sibling_module("config_loader")


def _resolve_default_ops_dir() -> Path | None:
    """Resolve ops runtime dir via sibling config_loader if available."""
    config_loader = _load_config_loader()
    if config_loader is None:
        return None
    try:
        cfg = config_loader.load_config(Path.cwd())
        paths = config_loader.resolve_paths(Path.cwd(), cfg)
        raw = str(paths.get("ops_runtime_dir") or "").strip()
        return Path(raw) if raw else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _is_registry_or_manifest_name(name: str) -> bool:
    low = name.lower()
    return fnmatch.fnmatchcase(low, "*registry*.json") or fnmatch.fnmatchcase(low, "manifest*.json")
