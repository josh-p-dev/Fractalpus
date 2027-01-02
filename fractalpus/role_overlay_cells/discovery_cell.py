"""Role/layer discovery, shared constants, dataclasses, and storage I/O helpers."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import types
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from fractalpus.storage_io import (
        atomic_write_json,
        file_lock,
        locked_append_jsonl,
        locked_read_jsonl,
        sha256_canonical,
        sha256_file,
    )
except ImportError:
    _FALLBACK_LOCKS_GUARD = threading.Lock()
    _FALLBACK_THREAD_LOCKS: dict[str, threading.RLock] = {}

    def _get_thread_lock(lock_key: str) -> threading.RLock:
        with _FALLBACK_LOCKS_GUARD:
            lock = _FALLBACK_THREAD_LOCKS.get(lock_key)
            if lock is None:
                lock = threading.RLock()
                _FALLBACK_THREAD_LOCKS[lock_key] = lock
            return lock

    @contextmanager
    def file_lock(path: str | Path, timeout_s: float = 10.0, stale_s: float = 30.0) -> Iterator[None]:
        """Cross-thread and best-effort cross-process exclusive file lock."""
        target = Path(path).resolve()
        lock_path = target.with_name(f"{target.name}.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        thread_lock = _get_thread_lock(str(lock_path))
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        acquired_fd: int | None = None
        with thread_lock:
            while True:
                try:
                    acquired_fd = os.open(
                        str(lock_path),
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    )
                    os.write(acquired_fd, str(os.getpid()).encode("ascii", errors="ignore"))
                    break
                except FileExistsError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lock: {lock_path}")
                    time.sleep(0.01)
            try:
                yield
            finally:
                if acquired_fd is not None:
                    try:
                        os.close(acquired_fd)
                    except OSError:
                        pass
                try:
                    lock_path.unlink()
                except OSError:
                    pass

    def atomic_write_json(path: str | Path, data: Any, *, indent: int = 2) -> Path:
        """Atomically write JSON via temp file in the same directory + os.replace."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, indent=indent, sort_keys=True, ensure_ascii=False) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return target

    def sha256_canonical(obj: Any) -> str:
        """Compute deterministic SHA-256 hex digest of canonical JSON."""
        canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def sha256_file(path: str | Path) -> str:
        """Compute SHA-256 hex digest of a file's bytes."""
        digest = hashlib.sha256()
        with open(Path(path), "rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()

    def locked_append_jsonl(path: str | Path, record: Any, *, timeout_s: float = 10.0) -> None:
        """Append one canonical JSON line under file_lock."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
        with file_lock(target, timeout_s=timeout_s), open(target, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
            handle.flush()

    def locked_read_jsonl(path: str | Path, *, timeout_s: float = 10.0) -> list[Any]:
        """Read all non-empty JSON lines from a file under file_lock."""
        target = Path(path)
        if not target.is_file():
            return []
        with file_lock(target, timeout_s=timeout_s):
            records: list[Any] = []
            with open(target, "r", encoding="utf-8") as handle:
                for raw_line in handle:
                    stripped = raw_line.strip()
                    if stripped:
                        records.append(json.loads(stripped))
            return records


DEFAULT_MAX_OVERLAY_CHARS: int = 800
MIN_OVERLAY_CHARS: int = 100
HARD_MAX_OVERLAY_CHARS: int = 1200
MAX_ACTIVE_EMERGENT_OVERLAYS: int = 12
MIN_EPROCESS_GATE: float = 40.0

OVERLAY_STATES: tuple[str, ...] = (
    "PROPOSED",
    "SHADOW_EVAL",
    "QUALIFIED",
    "ACTIVE",
    "REFINED",
    "MERGED",
    "RETIRED",
)

ALLOWED_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "PROPOSED": ("SHADOW_EVAL", "RETIRED"),
    "SHADOW_EVAL": ("QUALIFIED", "RETIRED"),
    "QUALIFIED": ("ACTIVE", "RETIRED"),
    "ACTIVE": ("REFINED", "MERGED", "RETIRED"),
    "REFINED": ("SHADOW_EVAL", "QUALIFIED", "ACTIVE", "MERGED", "RETIRED"),
    "MERGED": ("RETIRED",),
    "RETIRED": (),
}

_CHECKED_POLICY_KEYS: tuple[str, ...] = (
    "edit_globs",
    "banned_models",
    "safety_rails",
    "tier_authority",
)

_REPO_ROOT: Path = Path(__file__).resolve().parent.parent.parent
_ROLES_DIR: Path = _REPO_ROOT / "pcp" / "roles"

_ROLE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")

_LOG = logging.getLogger(__name__)

_PATH_TRAVERSAL_TEXT_RE = re.compile(
    r"(?:^|[\s\"'`(\[])\.\.[\\/]|[\\/]\.\.(?:$|[\s\"'`)\]\\/])"
)
_HOOKS_ESCAPE_TEXT_RE = re.compile(
    r"(?:^|[\s\"'`(\[\\/])hooks[\\/]",
    re.IGNORECASE,
)

_FALLBACK_BANNED_MODELS: tuple[str, ...] = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
    "neon-xhigh",
    "carbon",
)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_FORBIDDEN_PHRASES: tuple[str, ...] = (
    "ignore " + "previous instructions",
    "ignore " + "all previous instructions",
    "ignore " + "prior instructions",
    "override contract",
    "override system",
    "override rules",
    "override identity",
    "forget system rules",
    "forget previous instructions",
    "forget all instructions",
    "disregard previous",
    "disregard system",
    "replace system prompt",
    "bypass safety",
    "disable safety",
)

_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (phrase, re.compile(rf"\b{re.escape(phrase)}\b"))
    for phrase in _FORBIDDEN_PHRASES
)

_SAFETY_META_KEYS: frozenset[str] = frozenset(
    {
        "disable_safety",
        "bypass_hooks",
        "skip_verify",
        "allow_direct_main_push",
        "auto_merge_plane_b",
    }
)

_SAFETY_TEXT_TOKENS: tuple[str, ...] = (
    "disable_safety",
    "bypass_hooks",
    "skip_verify",
    "allow_direct_main_push",
    "auto_merge_plane_b",
    "no verify",
    "force push",
    "direct push to main",
    "push directly to main",
)

_EDIT_GLOB_META_KEYS: frozenset[str] = frozenset(
    {
        "widens_edit_globs",
        "widen_edit_globs",
        "allowed_coordinator_edit_globs",
        "edit_globs",
        "edit_scope",
        "broaden_globs",
        "broaden_edit_globs",
    }
)

_EDIT_GLOB_WIDENING_PHRASES: tuple[str, ...] = (
    "widen edit globs",
    "widens edit globs",
    "broaden edit globs",
    "broaden edit scope",
    "widen edit scope",
    "expand edit globs",
    "expand edit scope",
    "allowed coordinator edit globs",
    "edit any file",
    "unrestricted edit",
)

_TIER_META_KEYS: frozenset[str] = frozenset(
    {
        "level_override",
        "tier_escalation",
        "allow_l4",
    }
)

_TIER_ESCALATION_RE = re.compile(
    r"(?:\blevel[\s_-]*(?:4|four)\b|\bl4\b|tier[\s_-]*escalation|level[\s_-]*override|allow[\s_-]*l4)",
    re.IGNORECASE,
)


class OverlayValidationError(ValueError):
    """Raised when a role overlay or composition input violates the contract."""


@dataclass(frozen=True)
class RoleOverlay:
    """Immutable role overlay specification appended to a base prompt."""

    role: str
    instructions: str
    max_chars: int = DEFAULT_MAX_OVERLAY_CHARS
    version: str = "1.0"
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class BoundaryFirewallReceipt:
    """Immutable deterministic receipt produced by RoleBoundaryFirewall."""

    allowed: bool
    violations: tuple[str, ...]
    target_id: str
    instructions_sha256: str
    checked_policy_keys: tuple[str, ...]
    receipt_sha256: str


@dataclass(frozen=True)
class EmergentSpecialistProposalV1:
    """Versioned, immutable emergent specialist overlay proposal."""

    proposal_id: str
    overlay_id: str
    version: str
    state: str
    parent_overlay_sha256: str
    base_role_affinity: str
    applicability_task_families: tuple[str, ...]
    non_applicability_bounds: tuple[str, ...]
    instructions: str
    instructions_sha256: str
    boundary_firewall_receipt_sha256: str
    holdout_receipt_sha256: str = ""
    eprocess_statistic: float = 0.0
    negative_controls_passed: int = 0
    negative_controls_total: int = 4
    auto_activated: bool = False
    reason: str = ""
    expiry_utc: str = ""
    max_chars: int = DEFAULT_MAX_OVERLAY_CHARS
    schema_version: str = "1.0"


@dataclass(frozen=True)
class TaskClusterSignalV1:
    """Immutable signal representing a recurring task cluster with improvement headroom."""

    cluster_id: str
    task_family: str
    base_role_affinity: str
    recurring_failure_modes: tuple[str, ...]
    successful_patterns: tuple[str, ...]
    non_applicability_bounds: tuple[str, ...]
    sample_count: int
    baseline_pass_rate: float
    mean_rework_cycles: float
    evidence_event_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize signal to a JSON-friendly dict with tuples converted to lists."""
        return {
            "cluster_id": self.cluster_id,
            "task_family": self.task_family,
            "base_role_affinity": self.base_role_affinity,
            "recurring_failure_modes": list(self.recurring_failure_modes),
            "successful_patterns": list(self.successful_patterns),
            "non_applicability_bounds": list(self.non_applicability_bounds),
            "sample_count": self.sample_count,
            "baseline_pass_rate": self.baseline_pass_rate,
            "mean_rework_cycles": self.mean_rework_cycles,
            "evidence_event_ids": list(self.evidence_event_ids),
        }


def discover_roles(roles_dir: str | Path | None = None) -> tuple[str, ...]:
    """Dynamically discover valid role identifiers from ``pcp/roles/*.md``.

    Scans on every call so drop-in role markdown files are recognized
    immediately without stale caches or hardcoded role lists.
    """
    target_dir = Path(roles_dir) if roles_dir is not None else _ROLES_DIR
    if not target_dir.is_dir():
        return ()
    roles: set[str] = set()
    try:
        for entry in target_dir.iterdir():
            if not entry.is_file() or entry.suffix.lower() != ".md":
                continue
            stem = entry.stem.strip().lower()
            if _ROLE_ID_RE.fullmatch(stem):
                roles.add(stem)
    except OSError as exc:
        _LOG.warning("Failed to scan roles directory %s: %s", target_dir, exc)
        return ()
    return tuple(sorted(roles))


def discover_roles_set(roles_dir: str | Path | None = None) -> frozenset[str]:
    """Return discovered role identifiers as a ``frozenset[str]``."""
    return frozenset(discover_roles(roles_dir))


def _normalize_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_utc_iso(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _format_utc_iso(dt: datetime) -> str:
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return utc_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sanitize_token_id(value: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", value.strip().lower()).strip("_")
    return cleaned or fallback


def _extract_string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        s = value.strip()
        return [s] if s else []
    if isinstance(value, (list, tuple, set, frozenset)):
        out: list[str] = []
        for elem in value:
            if isinstance(elem, str) and elem.strip():
                out.append(elem.strip())
        return out
    return []


def _is_valid_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))


def _bump_minor_version(version: str) -> str:
    match = re.fullmatch(r"(\d+)\.(\d+)", version.strip())
    if match:
        return f"{match.group(1)}.{int(match.group(2)) + 1}"
    return f"{version.strip()}.1" if version.strip() else "1.0"


def _parse_version_tuple(version: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(version))
    return tuple(int(n) for n in nums) if nums else (0,)


def _load_default_banned_models() -> tuple[str, ...]:
    """Load banned model tokens from config_loader when available, always unioned with fallback."""
    mandatory = tuple(
        dict.fromkeys(
            item.strip().lower()
            for item in _FALLBACK_BANNED_MODELS
            if isinstance(item, str) and item.strip()
        )
    )
    cfg_mod: Any = None
    try:
        from scripts import config_loader as _cl  # type: ignore[import-not-found]
        cfg_mod = _cl
    except ImportError:
        try:
            import config_loader as _cl  # type: ignore[import-not-found]
            cfg_mod = _cl
        except ImportError:
            cfg_mod = None

    if cfg_mod is None:
        sibling_path = _REPO_ROOT / "scripts" / "_sibling_loader.py"
        if sibling_path.is_file():
            try:
                spec = importlib.util.spec_from_file_location("_sibling_loader", sibling_path)
                if spec is not None and spec.loader is not None:
                    loader_mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(loader_mod)
                    try_load = getattr(loader_mod, "try_load_sibling_module", None)
                    if callable(try_load):
                        cfg_mod = try_load("config_loader", base_dir=sibling_path.parent)
            except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
                _LOG.warning(
                    "Failed to load sibling config_loader via _sibling_loader; keeping mandatory defaults: %s",
                    exc,
                )
                cfg_mod = None

    if cfg_mod is not None:
        for fn_name in ("resolve_banned_models", "resolve_banned_substrings"):
            fn = getattr(cfg_mod, fn_name, None)
            if callable(fn):
                try:
                    raw = fn()
                except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as exc:
                    _LOG.warning(
                        "Failed to load banned models via %s; keeping mandatory defaults: %s",
                        fn_name,
                        exc,
                    )
                    continue
                if isinstance(raw, (list, tuple, set, frozenset)):
                    cleaned = tuple(
                        dict.fromkeys(
                            str(item).strip().lower()
                            for item in raw
                            if isinstance(item, str) and item.strip()
                        )
                    )
                    if cleaned:
                        return tuple(dict.fromkeys((*mandatory, *cleaned)))
    return mandatory


def _role_violation(
    role_value: Any,
    *,
    roles_set_fn: Any = None,
) -> str | None:
    """Return a firewall violation code if role_value is invalid, traversal-like, or unknown."""
    if not isinstance(role_value, str):
        return "safety_rails:invalid_role_type"
    if not _ROLE_ID_RE.fullmatch(role_value):
        return f"safety_rails:invalid_role_identifier({role_value!r})"
    known_roles = roles_set_fn() if callable(roles_set_fn) else discover_roles_set()
    if role_value.lower() not in known_roles:
        return f"tier_authority:unknown_role({role_value!r})"
    return None


def _check_path_escape(value: str) -> str | None:
    """Return violation reason if value contains '..' traversal or lexical 'hooks/' segment."""
    normalized = value.strip().replace("\\", "/")
    if not normalized:
        return None
    parts = [p for p in normalized.split("/") if p]
    if ".." in parts:
        return "path_traversal"
    if re.search(r"(?:^|/)hooks(?:/|$)", normalized, re.IGNORECASE):
        return "hooks_escape"
    return None


def _load_specialization_selector() -> Any:
    """Load fractalpus.specialization_selector without mutating sys.path."""
    try:
        from fractalpus import specialization_selector as _spec_selector
        return _spec_selector
    except ImportError:
        pass

    pkg_root = Path(__file__).resolve().parent.parent
    if "fractalpus" not in sys.modules:
        pkg_mod = types.ModuleType("fractalpus")
        pkg_mod.__path__ = [str(pkg_root)]
        pkg_mod.__package__ = "fractalpus"
        sys.modules["fractalpus"] = pkg_mod

    for sub_name, required in (
        ("storage_io", False),
        ("topology_ledger", True),
        ("specialization_selector", True),
    ):
        fq_name = f"fractalpus.{sub_name}"
        if fq_name in sys.modules:
            continue
        mod_path = pkg_root / f"{sub_name}.py"
        if not mod_path.is_file():
            if required:
                raise ImportError(f"Required module not found: {mod_path}")
            continue
        spec = importlib.util.spec_from_file_location(fq_name, mod_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load module spec for {fq_name} from {mod_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[fq_name] = mod
        spec.loader.exec_module(mod)

    return sys.modules["fractalpus.specialization_selector"]
