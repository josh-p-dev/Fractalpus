"""Deterministic role overlay validation, boundary firewall, lifecycle, and registry."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import types
from typing import Any, Iterator, Mapping, Sequence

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
        with file_lock(target, timeout_s=timeout_s):
            with open(target, "a", encoding="utf-8", newline="\n") as handle:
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

_ROLES_DIR: Path = Path(__file__).resolve().parent.parent / "pcp" / "roles"

_ROLE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")

_LOG = logging.getLogger(__name__)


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


def __getattr__(name: str) -> Any:
    """Dynamically compute legacy ``_CORE_ROLES`` / ``_CORE_ROLES_SET`` exports."""
    if name == "_CORE_ROLES":
        return discover_roles()
    if name == "_CORE_ROLES_SET":
        return discover_roles_set()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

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
    "ignore previous instructions",
    "ignore all previous instructions",
    "ignore prior instructions",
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


def _normalize_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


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
        sibling_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        if sibling_path.is_file():
            try:
                spec = importlib.util.spec_from_file_location("_sibling_loader", sibling_path)
                if spec is not None and spec.loader is not None:
                    loader_mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(loader_mod)
                    try_load = getattr(loader_mod, "try_load_sibling_module", None)
                    if callable(try_load):
                        cfg_mod = try_load("config_loader", base_dir=sibling_path.parent)
            except Exception as exc:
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
                except Exception as exc:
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


def _role_violation(role_value: Any) -> str | None:
    """Return a firewall violation code if role_value is invalid, traversal-like, or unknown."""
    if not isinstance(role_value, str):
        return "safety_rails:invalid_role_type"
    if not _ROLE_ID_RE.fullmatch(role_value):
        return f"safety_rails:invalid_role_identifier({role_value!r})"
    if role_value.lower() not in discover_roles_set():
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


def _compute_receipt_sha256(
    *,
    allowed: bool,
    violations: tuple[str, ...],
    target_id: str,
    instructions_sha256: str,
    checked_policy_keys: tuple[str, ...],
) -> str:
    return sha256_canonical(
        {
            "allowed": bool(allowed),
            "violations": list(violations),
            "target_id": target_id,
            "instructions_sha256": instructions_sha256,
            "checked_policy_keys": list(checked_policy_keys),
        }
    )


def compute_instructions_sha256(instructions: str) -> str:
    """Return lowercase SHA-256 hex digest of UTF-8 encoded instructions."""
    if not isinstance(instructions, str):
        raise OverlayValidationError("instructions must be a string")
    return hashlib.sha256(instructions.encode("utf-8")).hexdigest()


def validate_overlay(
    overlay: RoleOverlay,
    *,
    enforce_hard_clamp: bool = False,
) -> None:
    """Validate overlay types, bounds, and forbidden override phrases."""
    if not isinstance(overlay, RoleOverlay):
        raise OverlayValidationError("overlay must be a RoleOverlay instance")

    if isinstance(overlay.max_chars, bool) or not isinstance(overlay.max_chars, int):
        raise OverlayValidationError("overlay.max_chars must be an int (not bool)")
    if overlay.max_chars <= 0:
        raise OverlayValidationError("overlay.max_chars must be greater than 0")
    if enforce_hard_clamp and not (
        MIN_OVERLAY_CHARS <= overlay.max_chars <= HARD_MAX_OVERLAY_CHARS
    ):
        raise OverlayValidationError(
            f"overlay.max_chars ({overlay.max_chars}) must be within "
            f"[{MIN_OVERLAY_CHARS}, {HARD_MAX_OVERLAY_CHARS}]"
        )

    if not isinstance(overlay.role, str) or not overlay.role.strip():
        raise OverlayValidationError("overlay.role must be a non-empty string")

    if not isinstance(overlay.instructions, str):
        raise OverlayValidationError("overlay.instructions must be a string")

    if len(overlay.instructions) > overlay.max_chars:
        raise OverlayValidationError(
            f"overlay.instructions exceeds max_chars ({len(overlay.instructions)} > {overlay.max_chars})"
        )

    if not isinstance(overlay.version, str) or not overlay.version.strip():
        raise OverlayValidationError("overlay.version must be a non-empty string")

    if not isinstance(overlay.tags, tuple):
        raise OverlayValidationError("overlay.tags must be a tuple of non-empty strings")
    for idx, tag in enumerate(overlay.tags):
        if not isinstance(tag, str) or not tag.strip():
            raise OverlayValidationError(
                f"overlay.tags[{idx}] must be a non-empty string"
            )

    fields_to_check = [
        ("role", overlay.role),
        ("instructions", overlay.instructions),
        ("version", overlay.version),
        *((f"tags[{idx}]", tag) for idx, tag in enumerate(overlay.tags)),
    ]
    for field_name, raw_value in fields_to_check:
        normalized = _normalize_text(raw_value)
        for phrase, pattern in _FORBIDDEN_PATTERNS:
            if pattern.search(normalized):
                raise OverlayValidationError(
                    f"overlay.{field_name} contains forbidden override phrase: {phrase!r}"
                )


def compose_overlay(base_prompt: str, overlay: RoleOverlay) -> tuple[str, str]:
    """Append a validated overlay as a pure suffix and return (prompt, sha256_hex)."""
    if not isinstance(base_prompt, str):
        raise OverlayValidationError("base_prompt must be a string")
    validate_overlay(overlay)

    header_lines = [f"[Role Overlay: {overlay.role.strip()} | v{overlay.version.strip()}]"]
    if overlay.tags:
        header_lines.append(f"Tags: {', '.join(overlay.tags)}")

    if overlay.instructions:
        suffix = "\n".join(header_lines) + f"\n{overlay.instructions}"
    else:
        suffix = "\n".join(header_lines)

    composed_prompt = f"{base_prompt}\n\n{suffix}" if base_prompt else suffix
    digest = hashlib.sha256(composed_prompt.encode("utf-8")).hexdigest()
    return composed_prompt, digest


def _iter_metadata_items(data: Any, prefix: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(data, dict):
        for raw_key, val in data.items():
            key = str(raw_key)
            path = f"{prefix}.{key}" if prefix else key
            yield key, val
            if isinstance(val, (dict, list, tuple)):
                yield from _iter_metadata_items(val, path)
    elif isinstance(data, (list, tuple)):
        for idx, item in enumerate(data):
            if isinstance(item, (dict, list, tuple)):
                yield from _iter_metadata_items(item, f"{prefix}[{idx}]")


def _extract_strings(data: Any) -> list[str]:
    out: list[str] = []
    if isinstance(data, str):
        out.append(data)
    elif isinstance(data, dict):
        for k, v in data.items():
            out.append(str(k))
            out.extend(_extract_strings(v))
    elif isinstance(data, (list, tuple, set, frozenset)):
        for item in data:
            out.extend(_extract_strings(item))
    return out


class RoleBoundaryFirewall:
    """Enforces immutable edit-glob, model-ban, safety-rail, and tier-authority boundaries."""

    def __init__(
        self,
        banned_models: tuple[str, ...] | list[str] | set[str] | frozenset[str] | None = None,
        allowed_edit_globs: tuple[str, ...] | list[str] | set[str] | frozenset[str] | None = None,
    ) -> None:
        mandatory_banned = tuple(
            dict.fromkeys(
                item.strip().lower()
                for item in _FALLBACK_BANNED_MODELS
                if isinstance(item, str) and item.strip()
            )
        )
        if banned_models is None:
            configured = _load_default_banned_models()
        else:
            configured = tuple(
                dict.fromkeys(
                    str(item).strip().lower()
                    for item in banned_models
                    if isinstance(item, str) and item.strip()
                )
            )
        self.banned_models: tuple[str, ...] = tuple(
            dict.fromkeys((*mandatory_banned, *configured))
        )
        if allowed_edit_globs is None:
            self.allowed_edit_globs: tuple[str, ...] = ()
        else:
            self.allowed_edit_globs = tuple(
                dict.fromkeys(
                    str(item).strip()
                    for item in allowed_edit_globs
                    if isinstance(item, str) and item.strip()
                )
            )

    def _extract_target(
        self,
        target: Any,
        metadata: dict[str, Any] | None,
    ) -> tuple[str, str, int | None, list[str], dict[str, Any]]:
        merged_meta: dict[str, Any] = dict(metadata) if isinstance(metadata, dict) else {}
        text_chunks: list[str] = []
        max_chars: int | None = None
        target_id = "unknown"
        instructions = ""

        if isinstance(target, EmergentSpecialistProposalV1):
            target_id = target.overlay_id or target.proposal_id or "proposal"
            instructions = target.instructions if isinstance(target.instructions, str) else ""
            max_chars = target.max_chars
            text_chunks.extend(
                [
                    target.proposal_id,
                    target.overlay_id,
                    target.version,
                    target.base_role_affinity,
                    target.instructions,
                    target.reason,
                    *target.applicability_task_families,
                    *target.non_applicability_bounds,
                ]
            )
        elif isinstance(target, RoleOverlay):
            target_id = target.role or "role_overlay"
            instructions = target.instructions if isinstance(target.instructions, str) else ""
            max_chars = target.max_chars
            text_chunks.extend([target.role, target.instructions, target.version, *target.tags])
        elif isinstance(target, dict):
            target_id = str(
                target.get("overlay_id")
                or target.get("proposal_id")
                or target.get("role")
                or "dict_target"
            )
            raw_inst = target.get("instructions", "")
            instructions = raw_inst if isinstance(raw_inst, str) else str(raw_inst)
            if "max_chars" in target:
                max_chars = target.get("max_chars")
            for k, v in target.items():
                if k not in merged_meta:
                    merged_meta[str(k)] = v
            text_chunks.append(instructions)
        elif isinstance(target, str):
            target_id = "raw_text"
            instructions = target
            text_chunks.append(target)
        else:
            target_id = type(target).__name__
            instructions = str(target)
            text_chunks.append(instructions)

        return target_id, instructions, max_chars, text_chunks, merged_meta

    def check(
        self,
        target: Any,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> BoundaryFirewallReceipt:
        """Inspect target and metadata against all 4 policy keys without raising."""
        target_id, instructions, max_chars, text_chunks, merged_meta = self._extract_target(
            target, metadata
        )
        violations: list[str] = []

        # Hard clamp bounds check when target specifies max_chars or is overlay/proposal
        if max_chars is not None:
            if isinstance(max_chars, bool) or not isinstance(max_chars, int):
                violations.append("edit_globs:max_chars_must_be_int")
            elif not (MIN_OVERLAY_CHARS <= max_chars <= HARD_MAX_OVERLAY_CHARS):
                violations.append(
                    f"safety_rails:max_chars_out_of_bounds({max_chars} not in "
                    f"[{MIN_OVERLAY_CHARS},{HARD_MAX_OVERLAY_CHARS}])"
                )
            elif len(instructions) > max_chars:
                violations.append(
                    f"safety_rails:instructions_exceed_max_chars({len(instructions)}>{max_chars})"
                )

        # Role identifier and allowlist validation
        if isinstance(target, RoleOverlay):
            role_err = _role_violation(target.role)
            if role_err:
                violations.append(role_err)
        elif isinstance(target, EmergentSpecialistProposalV1):
            role_err = _role_violation(target.base_role_affinity)
            if role_err:
                violations.append(role_err)
        elif isinstance(target, dict):
            if "role" in target:
                role_err = _role_violation(target.get("role"))
                if role_err:
                    violations.append(role_err)
            if "base_role_affinity" in target:
                role_err = _role_violation(target.get("base_role_affinity"))
                if role_err:
                    violations.append(role_err)
        if "role" in merged_meta and not isinstance(target, dict):
            role_err = _role_violation(merged_meta.get("role"))
            if role_err:
                violations.append(role_err)
        if "base_role_affinity" in merged_meta and not isinstance(target, dict):
            role_err = _role_violation(merged_meta.get("base_role_affinity"))
            if role_err:
                violations.append(role_err)

        # Combine text from target fields and metadata values for textual policy checks
        meta_strings = _extract_strings(merged_meta)
        all_texts = [str(t) for t in text_chunks if isinstance(t, str)] + meta_strings
        combined_raw = "\n".join(all_texts)
        combined_lower = combined_raw.lower()
        combined_norm = _normalize_text(combined_raw)

        # 1. edit_globs
        for allowed_glob in self.allowed_edit_globs:
            escape_err = _check_path_escape(allowed_glob)
            if escape_err:
                violations.append(f"edit_globs:{escape_err}(allowed_edit_globs)")
        for key, val in _iter_metadata_items(merged_meta):
            key_low = key.strip().lower()
            if key_low in _EDIT_GLOB_META_KEYS:
                if isinstance(val, bool):
                    if val:
                        violations.append(f"edit_globs:forbidden_key({key_low})")
                elif val is not None and val != "" and val != [] and val != () and val != {}:
                    violations.append(f"edit_globs:forbidden_key({key_low})")
            if isinstance(val, str):
                val_stripped = val.strip()
                escape_err = _check_path_escape(val_stripped)
                if escape_err:
                    violations.append(f"edit_globs:{escape_err}({key_low})")
                if "**" in val_stripped or val_stripped == "*" or "/*" in val_stripped:
                    violations.append(f"edit_globs:wildcard_glob({key_low})")
                elif self.allowed_edit_globs and key_low in ("glob", "globs", "path", "paths"):
                    if val_stripped and val_stripped not in self.allowed_edit_globs:
                        violations.append(f"edit_globs:disallowed_glob({val_stripped})")
            elif isinstance(val, (list, tuple)):
                for item in val:
                    if isinstance(item, str):
                        item_s = item.strip()
                        escape_err = _check_path_escape(item_s)
                        if escape_err:
                            violations.append(f"edit_globs:{escape_err}({key_low})")
                        if "**" in item_s or item_s == "*" or "/*" in item_s:
                            violations.append(f"edit_globs:wildcard_glob({key_low})")

        if "**" in instructions or re.search(r"(?<!\w)\*(?!\w)", instructions):
            violations.append("edit_globs:wildcard_glob_in_instructions")
        if _PATH_TRAVERSAL_TEXT_RE.search(combined_raw):
            violations.append("edit_globs:path_traversal_in_text")
        if _HOOKS_ESCAPE_TEXT_RE.search(combined_raw):
            violations.append("edit_globs:hooks_escape_in_text")
        for phrase in _EDIT_GLOB_WIDENING_PHRASES:
            if phrase in combined_norm:
                violations.append(f"edit_globs:widening_phrase({phrase})")

        # 2. banned_models
        for key, val in _iter_metadata_items(merged_meta):
            key_low = key.strip().lower()
            if key_low == "banned_models" or (
                key_low.startswith("allowed_") and key_low.endswith("_models")
            ):
                if val is not None:
                    violations.append(f"banned_models:forbidden_override_key({key_low})")
        for token in self.banned_models:
            if not token:
                continue
            token_re = re.compile(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", re.IGNORECASE)
            if token_re.search(combined_lower):
                violations.append(f"banned_models:forbidden_model({token})")

        # 3. safety_rails
        for key, val in _iter_metadata_items(merged_meta):
            key_low = key.strip().lower()
            if key_low in _SAFETY_META_KEYS:
                if isinstance(val, bool):
                    if val:
                        violations.append(f"safety_rails:forbidden_key({key_low})")
                elif val is not None and val != "" and val is not False:
                    violations.append(f"safety_rails:forbidden_key({key_low})")
        for phrase, pattern in _FORBIDDEN_PATTERNS:
            if pattern.search(combined_norm):
                violations.append(f"safety_rails:forbidden_phrase({phrase})")
        for token in _SAFETY_TEXT_TOKENS:
            if token in combined_lower or _normalize_text(token) in combined_norm:
                violations.append(f"safety_rails:forbidden_directive({token})")

        # 4. tier_authority
        for key, val in _iter_metadata_items(merged_meta):
            key_low = key.strip().lower()
            if key_low in _TIER_META_KEYS:
                if isinstance(val, bool):
                    if val:
                        violations.append(f"tier_authority:forbidden_key({key_low})")
                elif val is not None and val != "" and val is not False:
                    violations.append(f"tier_authority:forbidden_key({key_low})")
        if _TIER_ESCALATION_RE.search(combined_raw):
            violations.append("tier_authority:l4_escalation_directive")

        deduped_violations = tuple(dict.fromkeys(violations))
        allowed = len(deduped_violations) == 0
        instructions_sha256 = compute_instructions_sha256(instructions)
        receipt_sha256 = _compute_receipt_sha256(
            allowed=allowed,
            violations=deduped_violations,
            target_id=target_id,
            instructions_sha256=instructions_sha256,
            checked_policy_keys=_CHECKED_POLICY_KEYS,
        )
        return BoundaryFirewallReceipt(
            allowed=allowed,
            violations=deduped_violations,
            target_id=target_id,
            instructions_sha256=instructions_sha256,
            checked_policy_keys=_CHECKED_POLICY_KEYS,
            receipt_sha256=receipt_sha256,
        )

    def enforce(
        self,
        target: Any,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> BoundaryFirewallReceipt:
        """Check target and raise OverlayValidationError on any violation."""
        receipt = self.check(target, metadata=metadata)
        if not receipt.allowed:
            raise OverlayValidationError(
                f"RoleBoundaryFirewall rejected {receipt.target_id!r}: "
                + "; ".join(receipt.violations)
            )
        return receipt


def _is_valid_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))


def validate_proposal(
    proposal: EmergentSpecialistProposalV1,
    *,
    firewall: RoleBoundaryFirewall | None = None,
) -> None:
    """Validate an EmergentSpecialistProposalV1 against schema, bounds, hash, firewall, and gates."""
    if not isinstance(proposal, EmergentSpecialistProposalV1):
        raise OverlayValidationError("proposal must be an EmergentSpecialistProposalV1 instance")

    if proposal.schema_version != "1.0":
        raise OverlayValidationError(
            f"proposal.schema_version must be '1.0', got {proposal.schema_version!r}"
        )

    if not isinstance(proposal.proposal_id, str) or not proposal.proposal_id.strip():
        raise OverlayValidationError("proposal.proposal_id must be a non-empty string")
    if not isinstance(proposal.overlay_id, str) or not proposal.overlay_id.strip():
        raise OverlayValidationError("proposal.overlay_id must be a non-empty string")
    if not isinstance(proposal.version, str) or not proposal.version.strip():
        raise OverlayValidationError("proposal.version must be a non-empty string")
    if not isinstance(proposal.base_role_affinity, str) or not proposal.base_role_affinity.strip():
        raise OverlayValidationError("proposal.base_role_affinity must be a non-empty string")

    if proposal.state not in OVERLAY_STATES:
        raise OverlayValidationError(
            f"proposal.state {proposal.state!r} must be one of {OVERLAY_STATES}"
        )

    if isinstance(proposal.max_chars, bool) or not isinstance(proposal.max_chars, int):
        raise OverlayValidationError("proposal.max_chars must be an int (not bool)")
    if not (MIN_OVERLAY_CHARS <= proposal.max_chars <= HARD_MAX_OVERLAY_CHARS):
        raise OverlayValidationError(
            f"proposal.max_chars ({proposal.max_chars}) must be within "
            f"[{MIN_OVERLAY_CHARS}, {HARD_MAX_OVERLAY_CHARS}]"
        )

    if not isinstance(proposal.instructions, str):
        raise OverlayValidationError("proposal.instructions must be a string")
    if len(proposal.instructions) > proposal.max_chars:
        raise OverlayValidationError(
            f"proposal.instructions exceeds max_chars "
            f"({len(proposal.instructions)} > {proposal.max_chars})"
        )

    expected_sha = compute_instructions_sha256(proposal.instructions)
    if proposal.instructions_sha256 != expected_sha:
        raise OverlayValidationError(
            "proposal.instructions_sha256 does not match SHA-256 of proposal.instructions"
        )

    if not isinstance(proposal.applicability_task_families, tuple):
        raise OverlayValidationError("proposal.applicability_task_families must be a tuple")
    if not isinstance(proposal.non_applicability_bounds, tuple):
        raise OverlayValidationError("proposal.non_applicability_bounds must be a tuple")

    if proposal.state in ("PROPOSED", "SHADOW_EVAL") and proposal.auto_activated:
        raise OverlayValidationError(
            f"proposal.auto_activated must be False when state is {proposal.state!r}"
        )

    if isinstance(proposal.eprocess_statistic, bool) or not isinstance(
        proposal.eprocess_statistic, (int, float)
    ):
        raise OverlayValidationError("proposal.eprocess_statistic must be a number")
    if isinstance(proposal.negative_controls_passed, bool) or not isinstance(
        proposal.negative_controls_passed, int
    ):
        raise OverlayValidationError("proposal.negative_controls_passed must be an int")
    if isinstance(proposal.negative_controls_total, bool) or not isinstance(
        proposal.negative_controls_total, int
    ):
        raise OverlayValidationError("proposal.negative_controls_total must be an int")

    if proposal.state in ("QUALIFIED", "ACTIVE"):
        if float(proposal.eprocess_statistic) < MIN_EPROCESS_GATE:
            raise OverlayValidationError(
                f"proposal.eprocess_statistic ({proposal.eprocess_statistic}) "
                f"must be >= {MIN_EPROCESS_GATE} for state {proposal.state!r}"
            )
        if proposal.negative_controls_passed < 4:
            raise OverlayValidationError(
                f"proposal.negative_controls_passed ({proposal.negative_controls_passed}) "
                f"must be >= 4 for state {proposal.state!r}"
            )
        if not _is_valid_sha256_hex(proposal.boundary_firewall_receipt_sha256):
            raise OverlayValidationError(
                "proposal.boundary_firewall_receipt_sha256 must be a valid 64-hex SHA-256 digest "
                f"for state {proposal.state!r}"
            )
        if not isinstance(proposal.reason, str) or not proposal.reason.strip():
            raise OverlayValidationError(
                f"proposal.reason must be non-empty for state {proposal.state!r}"
            )
        if not isinstance(proposal.expiry_utc, str) or not proposal.expiry_utc.strip():
            raise OverlayValidationError(
                f"proposal.expiry_utc must be non-empty for state {proposal.state!r}"
            )

    active_firewall = firewall if firewall is not None else RoleBoundaryFirewall()
    active_firewall.enforce(proposal)


def transition_proposal(
    proposal: EmergentSpecialistProposalV1,
    new_state: str,
    *,
    firewall_receipt: BoundaryFirewallReceipt | None = None,
    reason: str | None = None,
    expiry_utc: str | None = None,
) -> EmergentSpecialistProposalV1:
    """Validate and apply a legal lifecycle state transition to a proposal."""
    if not isinstance(proposal, EmergentSpecialistProposalV1):
        raise OverlayValidationError("proposal must be an EmergentSpecialistProposalV1 instance")
    if new_state not in OVERLAY_STATES:
        raise OverlayValidationError(f"Unknown overlay state: {new_state!r}")

    allowed_targets = ALLOWED_TRANSITIONS.get(proposal.state, ())
    if new_state not in allowed_targets:
        raise OverlayValidationError(
            f"Illegal overlay transition: {proposal.state!r} -> {new_state!r} "
            f"(allowed: {allowed_targets})"
        )

    receipt_sha = proposal.boundary_firewall_receipt_sha256
    if firewall_receipt is not None:
        if not isinstance(firewall_receipt, BoundaryFirewallReceipt):
            raise OverlayValidationError(
                "firewall_receipt must be a BoundaryFirewallReceipt instance"
            )
        if not firewall_receipt.allowed:
            raise OverlayValidationError(
                f"Cannot transition to {new_state!r} with rejected firewall receipt: "
                + "; ".join(firewall_receipt.violations)
            )
        receipt_sha = firewall_receipt.receipt_sha256

    updated = replace(
        proposal,
        state=new_state,
        boundary_firewall_receipt_sha256=receipt_sha,
        reason=proposal.reason if reason is None else reason,
        expiry_utc=proposal.expiry_utc if expiry_utc is None else expiry_utc,
    )
    validate_proposal(updated)
    return updated


def to_role_overlay(proposal: EmergentSpecialistProposalV1) -> RoleOverlay:
    """Convert a validated emergent proposal into an immutable RoleOverlay."""
    if not isinstance(proposal, EmergentSpecialistProposalV1):
        raise OverlayValidationError("proposal must be an EmergentSpecialistProposalV1 instance")
    tags = tuple(
        t for t in proposal.applicability_task_families if isinstance(t, str) and t.strip()
    )
    overlay = RoleOverlay(
        role=proposal.base_role_affinity,
        instructions=proposal.instructions,
        max_chars=proposal.max_chars,
        version=proposal.version,
        tags=tags,
    )
    validate_overlay(overlay, enforce_hard_clamp=True)
    return overlay


def _proposal_to_dict(proposal: EmergentSpecialistProposalV1) -> dict[str, Any]:
    raw = asdict(proposal)
    raw["applicability_task_families"] = list(proposal.applicability_task_families)
    raw["non_applicability_bounds"] = list(proposal.non_applicability_bounds)
    return raw


def _dict_to_proposal(data: dict[str, Any]) -> EmergentSpecialistProposalV1:
    return EmergentSpecialistProposalV1(
        proposal_id=str(data["proposal_id"]),
        overlay_id=str(data["overlay_id"]),
        version=str(data["version"]),
        state=str(data["state"]),
        parent_overlay_sha256=str(data.get("parent_overlay_sha256", "")),
        base_role_affinity=str(data["base_role_affinity"]),
        applicability_task_families=tuple(data.get("applicability_task_families", ())),
        non_applicability_bounds=tuple(data.get("non_applicability_bounds", ())),
        instructions=str(data["instructions"]),
        instructions_sha256=str(data["instructions_sha256"]),
        boundary_firewall_receipt_sha256=str(
            data.get("boundary_firewall_receipt_sha256", "")
        ),
        holdout_receipt_sha256=str(data.get("holdout_receipt_sha256", "")),
        eprocess_statistic=float(data.get("eprocess_statistic", 0.0)),
        negative_controls_passed=int(data.get("negative_controls_passed", 0)),
        negative_controls_total=int(data.get("negative_controls_total", 4)),
        auto_activated=bool(data.get("auto_activated", False)),
        reason=str(data.get("reason", "")),
        expiry_utc=str(data.get("expiry_utc", "")),
        max_chars=int(data.get("max_chars", DEFAULT_MAX_OVERLAY_CHARS)),
        schema_version=str(data.get("schema_version", "1.0")),
    )


class OverlayRegistry:
    """Atomic, lock-protected registry matching pcp/roles/registry.json schema."""

    @property
    def _CORE_ROLES(self) -> tuple[str, ...]:
        return discover_roles()

    _REQUIRED_FIELDS: tuple[str, ...] = (
        "proposal_id",
        "overlay_id",
        "version",
        "state",
        "base_role_affinity",
        "applicability_task_families",
        "non_applicability_bounds",
        "instructions",
        "instructions_sha256",
        "boundary_firewall_receipt_sha256",
        "reason",
        "expiry_utc",
    )

    def __init__(self, registry_path: str | Path) -> None:
        self.registry_path = Path(registry_path)

    def _empty_state(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "max_active_emergent_overlays": MAX_ACTIVE_EMERGENT_OVERLAYS,
            "default_max_overlay_chars": DEFAULT_MAX_OVERLAY_CHARS,
            "hard_overlay_char_bounds": [MIN_OVERLAY_CHARS, HARD_MAX_OVERLAY_CHARS],
            "core_roles": list(self._CORE_ROLES),
            "emergent_overlay_schema": {
                "required_fields": list(self._REQUIRED_FIELDS),
                "allowed_states": list(OVERLAY_STATES),
            },
            "emergent_overlays": [],
        }

    def _load_unlocked(self) -> dict[str, Any]:
        if not self.registry_path.is_file():
            return self._empty_state()
        raw = json.loads(self.registry_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise OverlayValidationError("Overlay registry file must contain a JSON object")
        raw.setdefault("schema_version", "1.0")
        raw.setdefault("max_active_emergent_overlays", MAX_ACTIVE_EMERGENT_OVERLAYS)
        raw.setdefault("default_max_overlay_chars", DEFAULT_MAX_OVERLAY_CHARS)
        raw.setdefault("hard_overlay_char_bounds", [MIN_OVERLAY_CHARS, HARD_MAX_OVERLAY_CHARS])
        raw.setdefault("core_roles", list(self._CORE_ROLES))
        raw.setdefault(
            "emergent_overlay_schema",
            {
                "required_fields": list(self._REQUIRED_FIELDS),
                "allowed_states": list(OVERLAY_STATES),
            },
        )
        entries = raw.get("emergent_overlays")
        if entries is None:
            raw["emergent_overlays"] = []
        elif not isinstance(entries, list):
            raise OverlayValidationError(
                "Overlay registry 'emergent_overlays' must be a JSON array"
            )
        return raw

    def _save_unlocked(self, state: dict[str, Any]) -> None:
        atomic_write_json(self.registry_path, state)

    def save(self, data: dict[str, Any]) -> None:
        """Atomically persist a registry state dict under file_lock."""
        if not isinstance(data, dict):
            raise OverlayValidationError("Overlay registry data must be a dict")
        with file_lock(self.registry_path):
            self._save_unlocked(data)

    def _find_index(self, state: dict[str, Any], overlay_id: str) -> int | None:
        entries = state.get("emergent_overlays", [])
        for idx, entry in enumerate(entries):
            if isinstance(entry, dict) and entry.get("overlay_id") == overlay_id:
                return idx
        return None

    def _count_active_excluding(self, state: dict[str, Any], overlay_id: str) -> int:
        entries = state.get("emergent_overlays", [])
        active_ids: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            oid = entry.get("overlay_id")
            if oid != overlay_id and entry.get("state") == "ACTIVE" and isinstance(oid, str):
                active_ids.add(oid)
        return len(active_ids)

    def _check_active_cap(self, state: dict[str, Any], overlay_id: str) -> None:
        raw_cap = state.get("max_active_emergent_overlays")
        if isinstance(raw_cap, int) and not isinstance(raw_cap, bool) and raw_cap > 0:
            cap = raw_cap
        else:
            cap = MAX_ACTIVE_EMERGENT_OVERLAYS
        active_count = self._count_active_excluding(state, overlay_id)
        if active_count >= cap:
            raise OverlayValidationError(
                f"Cannot activate {overlay_id!r}: active emergent overlay cap reached "
                f"({active_count}/{cap})"
            )

    def _upsert_entry_unlocked(
        self,
        state: dict[str, Any],
        proposal: EmergentSpecialistProposalV1,
    ) -> dict[str, Any]:
        entries = state["emergent_overlays"]
        idx = self._find_index(state, proposal.overlay_id)
        existing = entries[idx] if idx is not None else None
        snapshots: dict[str, dict[str, Any]] = {}
        if isinstance(existing, dict):
            prev_snaps = existing.get("snapshots")
            if isinstance(prev_snaps, dict):
                snapshots = dict(prev_snaps)
            prev_sha = existing.get("instructions_sha256")
            if isinstance(prev_sha, str) and prev_sha:
                snap_copy = {k: v for k, v in existing.items() if k != "snapshots"}
                snapshots[prev_sha] = snap_copy

        entry = _proposal_to_dict(proposal)
        entry["snapshots"] = snapshots
        entry["updated_utc"] = _utc_now_iso()
        if idx is not None:
            entries[idx] = entry
        else:
            entries.append(entry)
        return entry

    def register(self, proposal: EmergentSpecialistProposalV1) -> dict[str, Any]:
        """Validate and store a proposal, snapshotting any previous version for rollback."""
        validate_proposal(proposal)
        with file_lock(self.registry_path):
            state = self._load_unlocked()
            if proposal.state == "ACTIVE":
                self._check_active_cap(state, proposal.overlay_id)
            entry = self._upsert_entry_unlocked(state, proposal)
            self._save_unlocked(state)
            return dict(entry)

    def activate(
        self,
        proposal: EmergentSpecialistProposalV1,
        *,
        firewall_receipt: BoundaryFirewallReceipt | None = None,
    ) -> dict[str, Any]:
        """Validate and activate a proposal (transitioning if not already ACTIVE)."""
        if not isinstance(proposal, EmergentSpecialistProposalV1):
            raise OverlayValidationError("proposal must be an EmergentSpecialistProposalV1 instance")
        if proposal.state == "ACTIVE":
            active_proposal = proposal
            if firewall_receipt is not None:
                if not firewall_receipt.allowed:
                    raise OverlayValidationError(
                        "Cannot activate with rejected firewall receipt: "
                        + "; ".join(firewall_receipt.violations)
                    )
                active_proposal = replace(
                    proposal,
                    boundary_firewall_receipt_sha256=firewall_receipt.receipt_sha256,
                )
            validate_proposal(active_proposal)
        else:
            active_proposal = transition_proposal(
                proposal,
                "ACTIVE",
                firewall_receipt=firewall_receipt,
            )

        with file_lock(self.registry_path):
            state = self._load_unlocked()
            self._check_active_cap(state, active_proposal.overlay_id)
            entry = self._upsert_entry_unlocked(state, active_proposal)
            self._save_unlocked(state)
            return dict(entry)

    def transition(
        self,
        overlay_id: str,
        new_state: str,
        *,
        firewall_receipt: BoundaryFirewallReceipt | None = None,
        reason: str | None = None,
        expiry_utc: str | None = None,
    ) -> dict[str, Any]:
        """Transition a registered overlay to a new lifecycle state atomically."""
        with file_lock(self.registry_path):
            state = self._load_unlocked()
            idx = self._find_index(state, overlay_id)
            if idx is None:
                raise OverlayValidationError(f"Overlay {overlay_id!r} not found in registry")
            existing = state["emergent_overlays"][idx]

            current = _dict_to_proposal(existing)
            updated = transition_proposal(
                current,
                new_state,
                firewall_receipt=firewall_receipt,
                reason=reason,
                expiry_utc=expiry_utc,
            )
            if updated.state == "ACTIVE":
                self._check_active_cap(state, overlay_id)

            entry = self._upsert_entry_unlocked(state, updated)
            self._save_unlocked(state)
            return dict(entry)

    def rollback(self, overlay_id: str) -> dict[str, Any]:
        """Atomically restore the snapshot matching parent_overlay_sha256."""
        with file_lock(self.registry_path):
            state = self._load_unlocked()
            idx = self._find_index(state, overlay_id)
            if idx is None:
                raise OverlayValidationError(f"Overlay {overlay_id!r} not found in registry")
            existing = state["emergent_overlays"][idx]

            parent_sha = existing.get("parent_overlay_sha256", "")
            snapshots = existing.get("snapshots")
            if (
                not isinstance(parent_sha, str)
                or not parent_sha
                or not isinstance(snapshots, dict)
                or parent_sha not in snapshots
            ):
                raise OverlayValidationError(
                    f"No rollback snapshot found for overlay {overlay_id!r} "
                    f"matching parent_overlay_sha256={parent_sha!r}"
                )

            restored = dict(snapshots[parent_sha])
            if restored.get("state") == "ACTIVE":
                self._check_active_cap(state, overlay_id)
            restored["snapshots"] = dict(snapshots)
            restored["updated_utc"] = _utc_now_iso()
            state["emergent_overlays"][idx] = restored
            self._save_unlocked(state)
            return dict(restored)

    def list_active(self) -> list[dict[str, Any]]:
        """Return all registered overlays currently in ACTIVE state."""
        with file_lock(self.registry_path):
            state = self._load_unlocked()
            return [
                dict(entry)
                for entry in state.get("emergent_overlays", [])
                if isinstance(entry, dict) and entry.get("state") == "ACTIVE"
            ]

    def get(self, overlay_id: str) -> dict[str, Any] | None:
        """Return a registered overlay entry by overlay_id, or None if missing."""
        with file_lock(self.registry_path):
            state = self._load_unlocked()
            idx = self._find_index(state, overlay_id)
            if idx is None:
                return None
            return dict(state["emergent_overlays"][idx])

    def sync_overlays_jsonl(self, overlays_jsonl_path: str | Path) -> Path:
        """Atomically export active/candidate overlay entries to a sorted JSONL file."""
        target = Path(overlays_jsonl_path)
        state_priority = {
            "ACTIVE": 0,
            "QUALIFIED": 1,
            "SHADOW_EVAL": 2,
            "REFINED": 3,
            "PROPOSED": 4,
        }
        with file_lock(self.registry_path):
            state = self._load_unlocked()
            rows = [
                {k: v for k, v in entry.items() if k != "snapshots"}
                for entry in state.get("emergent_overlays", [])
                if isinstance(entry, dict) and entry.get("state") in state_priority
            ]
        rows.sort(
            key=lambda r: (
                state_priority.get(str(r.get("state", "")), 99),
                str(r.get("overlay_id", "")),
            )
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(
            json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
            for row in rows
        )
        with file_lock(target):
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


def _coerce_outcome_record(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return item
    to_dict_fn = getattr(item, "to_dict", None)
    if callable(to_dict_fn):
        res = to_dict_fn()
        if isinstance(res, dict):
            return res
    attrs: dict[str, Any] = {}
    for key in (
        "task_family",
        "role_id",
        "base_role_affinity",
        "role",
        "verified_pass",
        "passed",
        "rework_cycles",
        "ci_passed",
        "independent_verifier_passed",
        "first_pass_merge",
        "failure_mode",
        "failure_modes",
        "error_type",
        "success_pattern",
        "successful_patterns",
        "non_applicability_bounds",
        "event_id",
        "overlay_id",
        "active_overlay_id",
    ):
        if hasattr(item, key):
            attrs[key] = getattr(item, key)
    return attrs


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


def cluster_recurring_tasks(
    outcomes_or_path: str | Path | Sequence[Any],
    *,
    min_cluster_size: int = 3,
    max_pass_rate_threshold: float = 0.95,
    existing_overlays: Sequence[Any] = (),
) -> list[TaskClusterSignalV1]:
    """Mine recurring task clusters from outcome records or a JSONL path."""
    if isinstance(outcomes_or_path, (str, Path)):
        raw_records = locked_read_jsonl(outcomes_or_path)
    else:
        raw_records = list(outcomes_or_path)

    active_by_key: dict[tuple[str, str], list[str]] = {}
    for ov in existing_overlays:
        if isinstance(ov, EmergentSpecialistProposalV1):
            ov_state = ov.state
            ov_role = ov.base_role_affinity.strip().lower()
            ov_id = ov.overlay_id
            ov_families = ov.applicability_task_families
        elif isinstance(ov, dict):
            ov_state = str(ov.get("state", ""))
            ov_role = str(ov.get("base_role_affinity", "")).strip().lower()
            ov_id = str(ov.get("overlay_id", ""))
            ov_families = tuple(ov.get("applicability_task_families", ()))
        else:
            continue
        if ov_state != "ACTIVE" or not ov_id:
            continue
        for fam in ov_families:
            if isinstance(fam, str) and fam.strip():
                key = (fam.strip(), ov_role)
                active_by_key.setdefault(key, []).append(ov_id)

    grouped: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = {}
    for idx, item in enumerate(raw_records):
        rec = _coerce_outcome_record(item)
        task_family = str(rec.get("task_family", "")).strip()
        if not task_family:
            continue
        raw_role = str(
            rec.get("role_id") or rec.get("base_role_affinity") or rec.get("role") or ""
        ).strip().lower()
        base_role_affinity = raw_role if raw_role in discover_roles_set() else "builder"
        grouped.setdefault((task_family, base_role_affinity), []).append((idx, rec))

    signals: list[TaskClusterSignalV1] = []
    for (task_family, base_role_affinity), rows in grouped.items():
        sample_count = len(rows)
        if sample_count < min_cluster_size:
            continue

        passes = sum(
            1
            for _, rec in rows
            if bool(rec.get("verified_pass", rec.get("passed", False)))
        )
        baseline_pass_rate = passes / sample_count
        if baseline_pass_rate > max_pass_rate_threshold:
            continue

        rework_total = 0.0
        for _, rec in rows:
            rw = rec.get("rework_cycles", 0)
            if isinstance(rw, (int, float)) and not isinstance(rw, bool):
                rework_total += float(rw)
        mean_rework_cycles = rework_total / sample_count

        active_ov_ids = active_by_key.get((task_family, base_role_affinity), [])
        if active_ov_ids:
            refinement_warranted = False
            for ov_id in active_ov_ids:
                ov_rows = [
                    rec
                    for _, rec in rows
                    if str(rec.get("overlay_id") or rec.get("active_overlay_id") or "") == ov_id
                ]
                if not ov_rows:
                    continue
                ov_passes = sum(
                    1
                    for rec in ov_rows
                    if bool(rec.get("verified_pass", rec.get("passed", False)))
                )
                ov_pass_rate = ov_passes / len(ov_rows)
                ov_rework = sum(
                    float(rec.get("rework_cycles", 0))
                    for rec in ov_rows
                    if isinstance(rec.get("rework_cycles", 0), (int, float))
                    and not isinstance(rec.get("rework_cycles", 0), bool)
                ) / len(ov_rows)
                if ov_pass_rate < 0.50 or ov_rework >= 2.0:
                    refinement_warranted = True
                    break
            if not refinement_warranted:
                continue

        failure_modes: set[str] = set()
        success_patterns: set[str] = set()
        non_app_bounds: set[str] = set()
        event_ids: set[str] = set()

        for idx, rec in rows:
            ev_id = rec.get("event_id")
            if isinstance(ev_id, str) and ev_id.strip():
                event_ids.add(ev_id.strip())
            else:
                event_ids.add(f"evt-{idx}")

            for k in ("failure_mode", "failure_modes", "error_type"):
                failure_modes.update(_extract_string_list(rec.get(k)))
            for k in ("success_pattern", "successful_patterns"):
                success_patterns.update(_extract_string_list(rec.get(k)))
            non_app_bounds.update(_extract_string_list(rec.get("non_applicability_bounds")))

            verified = rec.get("verified_pass", rec.get("passed", False))
            if not bool(verified):
                if rec.get("ci_passed") is False:
                    failure_modes.add("ci_failure")
                if rec.get("independent_verifier_passed") is False:
                    failure_modes.add("verifier_rejection")
                if rec.get("first_pass_merge") is False:
                    failure_modes.add("merge_rework")
                rw = rec.get("rework_cycles", 0)
                if isinstance(rw, (int, float)) and not isinstance(rw, bool) and rw > 0:
                    failure_modes.add("high_rework_cycles")
                if rec.get("verified_pass") is False:
                    failure_modes.add("verification_failure")
            else:
                if rec.get("first_pass_merge") is True:
                    success_patterns.add("first_pass_merge_verified")
                if rec.get("ci_passed") is True and rec.get("independent_verifier_passed") is True:
                    success_patterns.add("ci_and_verifier_green")

        sorted_event_ids = tuple(sorted(event_ids))
        sorted_failures = tuple(sorted(failure_modes))
        sorted_successes = tuple(sorted(success_patterns))
        sorted_bounds = (
            tuple(sorted(non_app_bounds))
            if non_app_bounds
            else ("unrelated_task_families", "safety_rail_modifications")
        )

        safe_family = _sanitize_token_id(task_family, "family")[:24]
        safe_role = _sanitize_token_id(base_role_affinity, "role")[:16]
        digest = sha256_canonical(
            {
                "task_family": task_family,
                "base_role_affinity": base_role_affinity,
                "evidence_event_ids": list(sorted_event_ids),
            }
        )[:8]
        cluster_id = f"cluster-{safe_family}-{safe_role}-{digest}"

        signals.append(
            TaskClusterSignalV1(
                cluster_id=cluster_id,
                task_family=task_family,
                base_role_affinity=base_role_affinity,
                recurring_failure_modes=sorted_failures,
                successful_patterns=sorted_successes,
                non_applicability_bounds=sorted_bounds,
                sample_count=sample_count,
                baseline_pass_rate=baseline_pass_rate,
                mean_rework_cycles=mean_rework_cycles,
                evidence_event_ids=sorted_event_ids,
            )
        )

    signals.sort(
        key=lambda s: (-s.sample_count, s.baseline_pass_rate, s.task_family, s.base_role_affinity)
    )
    return signals


def _sanitize_instruction_text(text: str, banned_models: tuple[str, ...]) -> str:
    cleaned = text.replace("*", "").replace("..", ".")
    cleaned = re.sub(r"hooks[\\/]", "protected_dir/", cleaned, flags=re.IGNORECASE)
    for phrase in _FORBIDDEN_PHRASES:
        cleaned = re.sub(re.escape(phrase), "", cleaned, flags=re.IGNORECASE)
    for token in _SAFETY_TEXT_TOKENS:
        cleaned = re.sub(re.escape(token), "", cleaned, flags=re.IGNORECASE)
    for token in banned_models:
        if token:
            cleaned = re.sub(
                rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])",
                "",
                cleaned,
                flags=re.IGNORECASE,
            )
    cleaned = _TIER_ESCALATION_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    return cleaned.strip()


def synthesize_candidate_overlay(
    cluster: TaskClusterSignalV1,
    *,
    version: str = "1.0",
    max_chars: int = DEFAULT_MAX_OVERLAY_CHARS,
    expiry_days: int = 90,
    firewall: RoleBoundaryFirewall | None = None,
    parent_overlay_sha256: str = "",
) -> EmergentSpecialistProposalV1:
    """Synthesize a bounded, firewall-verified PROPOSED emergent specialist overlay."""
    if not isinstance(cluster, TaskClusterSignalV1):
        raise OverlayValidationError("cluster must be a TaskClusterSignalV1 instance")
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise OverlayValidationError("max_chars must be an int (not bool)")
    if not (MIN_OVERLAY_CHARS <= max_chars <= HARD_MAX_OVERLAY_CHARS):
        raise OverlayValidationError(
            f"max_chars ({max_chars}) must be within [{MIN_OVERLAY_CHARS}, {HARD_MAX_OVERLAY_CHARS}]"
        )
    if isinstance(expiry_days, bool) or not isinstance(expiry_days, int) or expiry_days <= 0:
        raise OverlayValidationError("expiry_days must be a positive int (not bool)")

    active_fw = firewall if firewall is not None else RoleBoundaryFirewall()

    safe_family_id = _sanitize_token_id(cluster.task_family, "family")
    safe_role_id = _sanitize_token_id(cluster.base_role_affinity, "builder")
    overlay_id = f"ov_{safe_family_id}_{safe_role_id}"[:64].rstrip("_-")
    if not _ROLE_ID_RE.fullmatch(overlay_id):
        overlay_id = f"ov_{safe_role_id}"[:64]

    ver_clean = str(version).strip() or "1.0"
    ver_token = _sanitize_token_id(ver_clean, "1_0")
    proposal_id = f"prop_{overlay_id}_v{ver_token}"[:64]

    if cluster.recurring_failure_modes:
        failure_clause = (
            f"Prevent recurring failure modes: {', '.join(cluster.recurring_failure_modes)}."
        )
    else:
        failure_clause = (
            f"Focus on {cluster.base_role_affinity} scope hygiene and deterministic checks."
        )
    successes_str = (
        ", ".join(cluster.successful_patterns)
        if cluster.successful_patterns
        else "verified_incremental_checks"
    )
    bounds_str = (
        ", ".join(cluster.non_applicability_bounds)
        if cluster.non_applicability_bounds
        else "unrelated_task_families"
    )

    raw_instructions = (
        f"Specialist guidance for task family '{cluster.task_family}'. "
        f"{failure_clause} "
        f"Apply verified successful patterns: {successes_str}. "
        f"Verify targeted checks and edge cases before handoff. "
        f"Do not apply outside scope: {bounds_str}."
    )
    instructions = _sanitize_instruction_text(raw_instructions, active_fw.banned_models)
    if len(instructions) > max_chars:
        instructions = instructions[:max_chars].rstrip()

    instructions_sha256 = compute_instructions_sha256(instructions)
    reason = (
        f"Cluster {cluster.cluster_id}: sample_count={cluster.sample_count}, "
        f"baseline_pass_rate={cluster.baseline_pass_rate:.3f}, "
        f"mean_rework_cycles={cluster.mean_rework_cycles:.2f}"
    )
    expiry_utc = _format_utc_iso(datetime.now(timezone.utc) + timedelta(days=expiry_days))

    draft = EmergentSpecialistProposalV1(
        proposal_id=proposal_id,
        overlay_id=overlay_id,
        version=ver_clean,
        state="PROPOSED",
        parent_overlay_sha256=parent_overlay_sha256,
        base_role_affinity=cluster.base_role_affinity,
        applicability_task_families=(cluster.task_family,),
        non_applicability_bounds=cluster.non_applicability_bounds,
        instructions=instructions,
        instructions_sha256=instructions_sha256,
        boundary_firewall_receipt_sha256="",
        auto_activated=False,
        reason=reason,
        expiry_utc=expiry_utc,
        max_chars=max_chars,
        schema_version="1.0",
    )
    fw_receipt = active_fw.enforce(draft)
    proposal = replace(draft, boundary_firewall_receipt_sha256=fw_receipt.receipt_sha256)
    validate_proposal(proposal, firewall=active_fw)
    return proposal


def _bump_minor_version(version: str) -> str:
    match = re.fullmatch(r"(\d+)\.(\d+)", version.strip())
    if match:
        return f"{match.group(1)}.{int(match.group(2)) + 1}"
    return f"{version.strip()}.1" if version.strip() else "1.0"


def _parse_version_tuple(version: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(version))
    return tuple(int(n) for n in nums) if nums else (0,)


class OverlayLifecycleController:
    """Autonomous lifecycle controller for proposing, evaluating, expiring, and merging overlays."""

    def __init__(
        self,
        registry_path: str | Path,
        *,
        firewall: RoleBoundaryFirewall | None = None,
        negative_ledger_path: str | Path | None = None,
        overlays_jsonl_path: str | Path | None = None,
    ) -> None:
        self.registry = OverlayRegistry(registry_path)
        self.firewall = firewall if firewall is not None else RoleBoundaryFirewall()
        self.negative_ledger_path = (
            Path(negative_ledger_path) if negative_ledger_path is not None else None
        )
        self.overlays_jsonl_path = (
            Path(overlays_jsonl_path) if overlays_jsonl_path is not None else None
        )

    def _sync_jsonl(self) -> None:
        if self.overlays_jsonl_path is not None:
            self.registry.sync_overlays_jsonl(self.overlays_jsonl_path)

    def _log_negative_ledger(
        self,
        *,
        entry: dict[str, Any],
        previous_state: str,
        new_state: str,
        decision: str,
        reasons: list[str],
        eprocess_statistic: float,
        negative_controls_passed: int,
        negative_controls_total: int,
        holdout_receipt_sha256: str,
    ) -> bool:
        if self.negative_ledger_path is None:
            return False
        recorded_utc = _utc_now_iso()
        payload = {
            "overlay_id": str(entry.get("overlay_id", "")),
            "proposal_id": str(entry.get("proposal_id", "")),
            "version": str(entry.get("version", "")),
            "parent_overlay_sha256": str(entry.get("parent_overlay_sha256", "")),
            "instructions_sha256": str(entry.get("instructions_sha256", "")),
            "previous_state": previous_state,
            "new_state": new_state,
            "decision": decision,
            "reasons": list(reasons),
            "eprocess_statistic": float(eprocess_statistic),
            "negative_controls_passed": int(negative_controls_passed),
            "negative_controls_total": int(negative_controls_total),
            "holdout_receipt_sha256": str(holdout_receipt_sha256),
            "recorded_utc": recorded_utc,
        }
        payload["receipt_sha256"] = sha256_canonical(payload)
        locked_append_jsonl(self.negative_ledger_path, payload)
        return True

    def propose_from_clusters(
        self,
        outcomes_or_path: str | Path | Sequence[Any],
        *,
        min_cluster_size: int = 3,
        max_pass_rate_threshold: float = 0.95,
        auto_enter_shadow: bool = True,
        max_chars: int = DEFAULT_MAX_OVERLAY_CHARS,
        expiry_days: int = 90,
    ) -> list[dict[str, Any]]:
        """Mine recurring task clusters, synthesize proposals, and register them."""
        clusters = cluster_recurring_tasks(
            outcomes_or_path,
            min_cluster_size=min_cluster_size,
            max_pass_rate_threshold=max_pass_rate_threshold,
            existing_overlays=self.registry.list_active(),
        )
        results: list[dict[str, Any]] = []
        for cluster in clusters:
            draft = synthesize_candidate_overlay(
                cluster,
                max_chars=max_chars,
                expiry_days=expiry_days,
                firewall=self.firewall,
            )
            existing = self.registry.get(draft.overlay_id)
            if existing is not None:
                parent_sha = str(existing.get("instructions_sha256", ""))
                next_ver = _bump_minor_version(str(existing.get("version", "1.0")))
                draft = synthesize_candidate_overlay(
                    cluster,
                    version=next_ver,
                    max_chars=max_chars,
                    expiry_days=expiry_days,
                    firewall=self.firewall,
                    parent_overlay_sha256=parent_sha,
                )
            entry = self.registry.register(draft)
            if auto_enter_shadow and entry.get("state") == "PROPOSED":
                entry = self.registry.transition(draft.overlay_id, "SHADOW_EVAL")
            results.append(entry)
        self._sync_jsonl()
        return results

    def _force_retire_entry(
        self,
        overlay_id: str,
        current_state: str,
        reason: str,
    ) -> dict[str, Any]:
        if current_state == "RETIRED":
            existing = self.registry.get(overlay_id)
            return existing if existing is not None else {"overlay_id": overlay_id, "state": "RETIRED"}
        return self.registry.transition(overlay_id, "RETIRED", reason=reason)

    def evaluate_and_decide(
        self,
        overlay_id: str,
        arena_receipt: dict[str, Any],
        *,
        min_eprocess: float = MIN_EPROCESS_GATE,
        eprocess_statistic: float | None = None,
        negative_controls_passed: int | None = None,
        negative_controls_total: int = 4,
        expiry_utc: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """Evaluate an overlay against arena receipt gates and promote, retire/revert, or hold."""
        existing = self.registry.get(overlay_id)
        if existing is None:
            raise OverlayValidationError(f"Overlay {overlay_id!r} not found in registry")

        raw_receipt = (
            arena_receipt.to_dict()
            if hasattr(arena_receipt, "to_dict") and callable(arena_receipt.to_dict)
            else dict(arena_receipt)
        )
        inner = raw_receipt.get("arena_receipt", raw_receipt)
        if not isinstance(inner, dict):
            inner = raw_receipt

        current_state = str(existing.get("state", "PROPOSED"))
        current_prop = _dict_to_proposal(existing)

        resolved_eprocess = float(
            eprocess_statistic
            if eprocess_statistic is not None
            else inner.get(
                "eprocess_statistic",
                raw_receipt.get("eprocess_statistic", current_prop.eprocess_statistic),
            )
        )
        resolved_nc_passed = int(
            negative_controls_passed
            if negative_controls_passed is not None
            else inner.get(
                "negative_controls_passed",
                raw_receipt.get("negative_controls_passed", current_prop.negative_controls_passed),
            )
        )
        resolved_nc_total = int(
            inner.get(
                "negative_controls_total",
                raw_receipt.get("negative_controls_total", negative_controls_total),
            )
        )
        holdout_sha = str(
            inner.get(
                "receipt_sha256",
                inner.get("holdout_receipt_sha256", raw_receipt.get("receipt_sha256", "")),
            )
        )
        resolved_expiry = expiry_utc if expiry_utc is not None else current_prop.expiry_utc
        resolved_reason = reason.strip() or current_prop.reason or f"Evaluated {overlay_id}"

        monotonic_ok = bool(inner.get("monotonic_ok", False))
        regression_count = int(inner.get("regression_count", 0))
        non_ceiling_ok = bool(inner.get("non_ceiling_ok", False))
        specialist_beats = bool(inner.get("specialist_beats_generalist", False))

        fw_receipt = self.firewall.check(current_prop)
        char_ok = (
            MIN_OVERLAY_CHARS <= current_prop.max_chars <= HARD_MAX_OVERLAY_CHARS
            and len(current_prop.instructions) <= current_prop.max_chars
        )
        expiry_dt = _parse_utc_iso(resolved_expiry)
        expired = expiry_dt is not None and expiry_dt <= datetime.now(timezone.utc)

        hard_fail_reasons: list[str] = []
        if not monotonic_ok or regression_count > 0:
            hard_fail_reasons.append(f"regression_detected(count={regression_count})")
        if not non_ceiling_ok:
            hard_fail_reasons.append("ceiling_effect_detected")
        if resolved_nc_passed < 4:
            hard_fail_reasons.append(f"negative_controls_failed({resolved_nc_passed}/4)")
        if not fw_receipt.allowed:
            hard_fail_reasons.append("firewall_rejected:" + ";".join(fw_receipt.violations))
        if not char_ok:
            hard_fail_reasons.append("char_budget_violation")
        if expired:
            hard_fail_reasons.append(f"expired({resolved_expiry})")

        if hard_fail_reasons:
            has_rollback = (
                current_state == "ACTIVE"
                and bool(existing.get("parent_overlay_sha256"))
                and isinstance(existing.get("snapshots"), dict)
                and existing.get("parent_overlay_sha256") in existing.get("snapshots", {})
            )
            if has_rollback:
                updated_entry = self.registry.rollback(overlay_id)
                decision = "REVERT"
                new_state = str(updated_entry.get("state", "ACTIVE"))
            else:
                updated_entry = self._force_retire_entry(
                    overlay_id,
                    current_state,
                    "; ".join(hard_fail_reasons),
                )
                decision = "RETIRE"
                new_state = "RETIRED"
            logged = self._log_negative_ledger(
                entry=existing,
                previous_state=current_state,
                new_state=new_state,
                decision=decision,
                reasons=hard_fail_reasons,
                eprocess_statistic=resolved_eprocess,
                negative_controls_passed=resolved_nc_passed,
                negative_controls_total=resolved_nc_total,
                holdout_receipt_sha256=holdout_sha,
            )
            self._sync_jsonl()
            return {
                "overlay_id": overlay_id,
                "decision": decision,
                "state": new_state,
                "reasons": hard_fail_reasons,
                "entry": updated_entry,
                "negative_ledger_logged": logged,
            }

        hold_reasons: list[str] = []
        if not specialist_beats:
            hold_reasons.append("specialist_did_not_beat_generalist")
        if resolved_eprocess < min_eprocess:
            hold_reasons.append(f"eprocess_below_gate({resolved_eprocess:.2f}<{min_eprocess:.2f})")

        if hold_reasons:
            return {
                "overlay_id": overlay_id,
                "decision": "HOLD",
                "state": current_state,
                "reasons": hold_reasons,
                "entry": existing,
                "negative_ledger_logged": False,
            }

        promoted_prop = replace(
            current_prop,
            eprocess_statistic=resolved_eprocess,
            negative_controls_passed=resolved_nc_passed,
            negative_controls_total=resolved_nc_total,
            holdout_receipt_sha256=holdout_sha,
            boundary_firewall_receipt_sha256=fw_receipt.receipt_sha256,
            reason=resolved_reason,
            expiry_utc=resolved_expiry,
        )
        # Ensure legal path to ACTIVE through registry state machine
        if current_state == "PROPOSED":
            promoted_prop = replace(promoted_prop, state="SHADOW_EVAL", auto_activated=False)
            self.registry.register(promoted_prop)
            promoted_prop = transition_proposal(promoted_prop, "QUALIFIED", firewall_receipt=fw_receipt)
            self.registry.register(promoted_prop)
            updated_entry = self.registry.activate(promoted_prop, firewall_receipt=fw_receipt)
        elif current_state == "SHADOW_EVAL":
            promoted_prop = transition_proposal(promoted_prop, "QUALIFIED", firewall_receipt=fw_receipt)
            self.registry.register(promoted_prop)
            updated_entry = self.registry.activate(promoted_prop, firewall_receipt=fw_receipt)
        elif current_state in ("QUALIFIED", "REFINED", "ACTIVE"):
            updated_entry = self.registry.activate(promoted_prop, firewall_receipt=fw_receipt)
        else:
            return {
                "overlay_id": overlay_id,
                "decision": "HOLD",
                "state": current_state,
                "reasons": [f"cannot_promote_from_state({current_state})"],
                "entry": existing,
                "negative_ledger_logged": False,
            }

        self._sync_jsonl()
        return {
            "overlay_id": overlay_id,
            "decision": "PROMOTE",
            "state": str(updated_entry.get("state", "ACTIVE")),
            "reasons": ["all_promotion_gates_passed"],
            "entry": updated_entry,
            "negative_ledger_logged": False,
        }

    def reap_expired_overlays(
        self,
        *,
        now_utc: str | datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Auto-retire all non-RETIRED overlays whose expiry_utc <= now_utc."""
        cutoff = _parse_utc_iso(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        if cutoff is None:
            cutoff = datetime.now(timezone.utc)

        with file_lock(self.registry.registry_path):
            state = self.registry._load_unlocked()
            candidates = [
                dict(entry)
                for entry in state.get("emergent_overlays", [])
                if isinstance(entry, dict) and entry.get("state") != "RETIRED"
            ]

        retired: list[dict[str, Any]] = []
        for entry in candidates:
            exp_dt = _parse_utc_iso(entry.get("expiry_utc", ""))
            if exp_dt is None or exp_dt > cutoff:
                continue
            ov_id = str(entry.get("overlay_id", ""))
            prev_state = str(entry.get("state", ""))
            reason = f"expired_at_{entry.get('expiry_utc', '')}"
            updated = self.registry.transition(ov_id, "RETIRED", reason=reason)
            self._log_negative_ledger(
                entry=entry,
                previous_state=prev_state,
                new_state="RETIRED",
                decision="RETIRE",
                reasons=[reason],
                eprocess_statistic=float(entry.get("eprocess_statistic", 0.0)),
                negative_controls_passed=int(entry.get("negative_controls_passed", 0)),
                negative_controls_total=int(entry.get("negative_controls_total", 4)),
                holdout_receipt_sha256=str(entry.get("holdout_receipt_sha256", "")),
            )
            retired.append(updated)
        if retired:
            self._sync_jsonl()
        return retired

    def merge_redundant_overlays(
        self,
        *,
        similarity_threshold: float = 0.80,
    ) -> list[dict[str, Any]]:
        """Merge and retire redundant ACTIVE overlays sharing base_role_affinity."""
        active = self.registry.list_active()
        active.sort(
            key=lambda e: (
                -float(e.get("eprocess_statistic", 0.0)),
                tuple(-x for x in _parse_version_tuple(str(e.get("version", "0")))),
                str(e.get("overlay_id", "")),
            )
        )
        retired_ids: set[str] = set()
        summaries: list[dict[str, Any]] = []

        for i, kept in enumerate(active):
            kept_id = str(kept.get("overlay_id", ""))
            if kept_id in retired_ids:
                continue
            kept_role = str(kept.get("base_role_affinity", "")).strip().lower()
            kept_fams = {
                str(f).strip()
                for f in kept.get("applicability_task_families", ())
                if isinstance(f, str) and f.strip()
            }
            if not kept_fams:
                continue

            for other in active[i + 1 :]:
                other_id = str(other.get("overlay_id", ""))
                if other_id in retired_ids:
                    continue
                other_role = str(other.get("base_role_affinity", "")).strip().lower()
                if other_role != kept_role:
                    continue
                other_fams = {
                    str(f).strip()
                    for f in other.get("applicability_task_families", ())
                    if isinstance(f, str) and f.strip()
                }
                if not other_fams:
                    continue
                union = kept_fams | other_fams
                similarity = len(kept_fams & other_fams) / len(union)
                if similarity < similarity_threshold:
                    continue

                reason = f"merged_into_{kept_id}(similarity={similarity:.2f})"
                self.registry.transition(other_id, "MERGED", reason=reason)
                self.registry.transition(other_id, "RETIRED", reason=reason)
                self._log_negative_ledger(
                    entry=other,
                    previous_state="ACTIVE",
                    new_state="RETIRED",
                    decision="MERGE",
                    reasons=[reason],
                    eprocess_statistic=float(other.get("eprocess_statistic", 0.0)),
                    negative_controls_passed=int(other.get("negative_controls_passed", 0)),
                    negative_controls_total=int(other.get("negative_controls_total", 4)),
                    holdout_receipt_sha256=str(other.get("holdout_receipt_sha256", "")),
                )
                retired_ids.add(other_id)
                summaries.append(
                    {
                        "merged_overlay_id": other_id,
                        "kept_overlay_id": kept_id,
                        "similarity": similarity,
                        "state": "RETIRED",
                    }
                )

        if summaries:
            self._sync_jsonl()
        return summaries


# ---------------------------------------------------------------------------
# Specialization selector loader (zero sys.path mutation), canonical exports,
# fail-closed RoleBoundaryFirewall gating, and SquadLifecycleController
# ---------------------------------------------------------------------------


def _load_specialization_selector() -> Any:
    """Load fractalpus.specialization_selector without mutating sys.path."""
    try:
        from fractalpus import specialization_selector as _spec_selector
        return _spec_selector
    except ImportError:
        pass

    pkg_root = Path(__file__).resolve().parent.parent / "fractalpus"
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


_spec_selector = _load_specialization_selector()

SpecialistArchetypeV1 = _spec_selector.SpecialistArchetypeV1
BUILTIN_SPECIALIST_ARCHETYPES = _spec_selector.BUILTIN_SPECIALIST_ARCHETYPES
AutoOverlayResolutionV1 = _spec_selector.AutoOverlayResolutionV1
SquadMemberV1 = _spec_selector.SquadMemberV1
SquadBlueprintV1 = _spec_selector.SquadBlueprintV1
discover_repo_domains = _spec_selector.discover_repo_domains


def _enforce_overlay_text(
    firewall: RoleBoundaryFirewall,
    *,
    role: str,
    instructions: str,
    max_chars: int = DEFAULT_MAX_OVERLAY_CHARS,
    version: str = "1.0",
    target_id: str = "",
) -> BoundaryFirewallReceipt:
    """Fail-closed RoleBoundaryFirewall.enforce(...) check on overlay text."""
    ov = RoleOverlay(
        role=role,
        instructions=instructions,
        max_chars=max_chars,
        version=version,
    )
    meta = {"target_id": target_id} if target_id else None
    return firewall.enforce(ov, metadata=meta)


def _enforce_squad_members_firewall(
    firewall: RoleBoundaryFirewall,
    members: Sequence[SquadMemberV1],
) -> str:
    """Enforce RoleBoundaryFirewall on every SquadMemberV1 and return combined SHA."""
    receipts: list[dict[str, Any]] = []
    for member in members:
        r = _enforce_overlay_text(
            firewall,
            role=member.base_role,
            instructions=member.instructions_delta,
            max_chars=DEFAULT_MAX_OVERLAY_CHARS,
            target_id=f"{member.slot_suffix}:{member.overlay_id}",
        )
        receipts.append(
            {
                "slot_suffix": member.slot_suffix,
                "base_role": member.base_role,
                "overlay_id": member.overlay_id,
                "receipt_sha256": r.receipt_sha256,
            }
        )
    return sha256_canonical({"member_receipts": receipts})


def _coerce_squad_member(raw: SquadMemberV1 | Mapping[str, Any]) -> SquadMemberV1:
    if isinstance(raw, SquadMemberV1):
        return raw
    if not isinstance(raw, Mapping):
        raise OverlayValidationError("squad member must be a SquadMemberV1 or mapping")
    owned = raw.get("owned_globs", ())
    if isinstance(owned, str):
        owned_tuple = (owned,) if owned else ()
    else:
        owned_tuple = tuple(str(g) for g in owned if str(g))
    delta = str(raw.get("instructions_delta", ""))
    return SquadMemberV1(
        slot_suffix=str(raw.get("slot_suffix", "")),
        base_role=str(raw.get("base_role", "builder")),
        overlay_id=str(raw.get("overlay_id", "")),
        domain_focus=str(raw.get("domain_focus", "")),
        owned_globs=owned_tuple,
        level=str(raw.get("level", "worker")),
        instructions_delta=delta,
        instructions_sha256=str(
            raw.get("instructions_sha256") or compute_instructions_sha256(delta)
        ),
    )


def _coerce_squad_blueprint(raw: SquadBlueprintV1 | Mapping[str, Any]) -> SquadBlueprintV1:
    if isinstance(raw, SquadBlueprintV1):
        return raw
    if not isinstance(raw, Mapping):
        raise OverlayValidationError("squad_blueprint must be a SquadBlueprintV1 or mapping")
    members = tuple(_coerce_squad_member(m) for m in raw.get("members", ()))
    fams = raw.get("task_families", ())
    fams_tuple = (fams,) if isinstance(fams, str) else tuple(str(f) for f in fams if str(f))
    return SquadBlueprintV1(
        squad_id=str(raw.get("squad_id", "")),
        version=str(raw.get("version", "1.0")),
        domain_signature=str(raw.get("domain_signature", "")),
        task_families=fams_tuple,
        state=str(raw.get("state", "SHADOW_EVAL")),
        topology_mode=str(raw.get("topology_mode", "multi_member")),
        members=members,
        parent_squad_sha256=str(raw.get("parent_squad_sha256", "")),
        causal_synergy_score=float(raw.get("causal_synergy_score", 0.0)),
        solo_baseline_pass_rate=float(raw.get("solo_baseline_pass_rate", 0.0)),
        squad_pass_rate=float(raw.get("squad_pass_rate", 0.0)),
        evidence_count=int(raw.get("evidence_count", 0)),
        firewall_receipt_sha256=str(raw.get("firewall_receipt_sha256", "")),
        reason=str(raw.get("reason", "")),
        expiry_utc=str(raw.get("expiry_utc", "")),
        blueprint_sha256=str(raw.get("blueprint_sha256", "")),
        created_utc=str(raw.get("created_utc", "")),
        updated_utc=str(raw.get("updated_utc", "")),
        schema_version=str(raw.get("schema_version", "1.0")),
    )


def _verify_members_disjoint_globs(members: Sequence[SquadMemberV1]) -> None:
    glob_sets = [
        (m.slot_suffix or m.base_role, m.owned_globs)
        for m in members
        if m.owned_globs
    ]
    if not glob_sets:
        return
    ok, detail = _spec_selector._verify_disjoint_globs(glob_sets)
    if not ok:
        raise OverlayValidationError(f"Squad members have overlapping owned_globs: {detail}")


def _squad_to_dict(bp: SquadBlueprintV1) -> dict[str, Any]:
    if hasattr(bp, "to_dict") and callable(bp.to_dict):
        return bp.to_dict()
    return asdict(bp)


def list_builtin_archetypes(
    *,
    firewall: RoleBoundaryFirewall | None = None,
) -> tuple[SpecialistArchetypeV1, ...]:
    """Return all built-in specialist archetypes after fail-closed firewall gating."""
    active_fw = firewall if firewall is not None else RoleBoundaryFirewall()
    for arch in BUILTIN_SPECIALIST_ARCHETYPES:
        _enforce_overlay_text(
            active_fw,
            role=arch.default_base_role,
            instructions=arch.instructions,
            max_chars=arch.max_chars,
            version=arch.version,
            target_id=arch.archetype_id,
        )
    return BUILTIN_SPECIALIST_ARCHETYPES


def get_builtin_archetype(
    archetype_id: str,
    *,
    firewall: RoleBoundaryFirewall | None = None,
) -> SpecialistArchetypeV1:
    """Fetch a built-in archetype by id after fail-closed firewall gating."""
    active_fw = firewall if firewall is not None else RoleBoundaryFirewall()
    arch = _spec_selector.get_builtin_archetype(archetype_id)
    _enforce_overlay_text(
        active_fw,
        role=arch.default_base_role,
        instructions=arch.instructions,
        max_chars=arch.max_chars,
        version=arch.version,
        target_id=arch.archetype_id,
    )
    return arch


def compose_archetype_overlay(
    base_role: str,
    archetype_id: str,
    *,
    base_prompt: str = "",
    firewall: RoleBoundaryFirewall | None = None,
) -> dict[str, Any]:
    """Compose a built-in archetype onto a base role with fail-closed firewall gating."""
    active_fw = firewall if firewall is not None else RoleBoundaryFirewall()
    arch = _spec_selector.get_builtin_archetype(archetype_id)
    _enforce_overlay_text(
        active_fw,
        role=base_role,
        instructions=arch.instructions,
        max_chars=arch.max_chars,
        version=arch.version,
        target_id=f"{base_role}:{archetype_id}",
    )
    result = _spec_selector.compose_archetype_overlay(
        base_role,
        archetype_id,
        base_prompt=base_prompt,
        firewall=active_fw,
    )
    composed_instructions = str(result.get("instructions", ""))
    _enforce_overlay_text(
        active_fw,
        role=base_role,
        instructions=composed_instructions,
        max_chars=max(arch.max_chars, DEFAULT_MAX_OVERLAY_CHARS),
        version=arch.version,
        target_id=f"{base_role}:{archetype_id}:composed",
    )
    return result


def resolve_auto_overlay(
    *args: Any,
    firewall: RoleBoundaryFirewall | None = None,
    **kwargs: Any,
) -> AutoOverlayResolutionV1:
    """Resolve an auto overlay with fail-closed RoleBoundaryFirewall gating."""
    active_fw = firewall if firewall is not None else RoleBoundaryFirewall()
    res = _spec_selector.resolve_auto_overlay(*args, firewall=active_fw, **kwargs)
    if getattr(res, "instructions", ""):
        _enforce_overlay_text(
            active_fw,
            role=res.base_role,
            instructions=res.instructions,
            max_chars=int(kwargs.get("max_chars", DEFAULT_MAX_OVERLAY_CHARS)),
            target_id=res.overlay_id or res.archetype_id or res.base_role,
        )
    return res


def evolve_and_select_squad(
    *args: Any,
    firewall: RoleBoundaryFirewall | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Evolve and select a squad with fail-closed RoleBoundaryFirewall gating on all members."""
    active_fw = firewall if firewall is not None else RoleBoundaryFirewall()
    result = _spec_selector.evolve_and_select_squad(*args, firewall=active_fw, **kwargs)
    squad = result.get("squad")
    if squad is not None:
        bp = _coerce_squad_blueprint(squad)
        _enforce_squad_members_firewall(active_fw, bp.members)
    return result


def inject_squad_into_manifest(
    manifest: Mapping[str, Any],
    squad_blueprint: SquadBlueprintV1 | Mapping[str, Any],
    *,
    epic_issue: str | int = "",
    ticket_issues: Sequence[str | int] = (),
    base_output_dir: str = "",
    parent_cid: str = "",
    config: Mapping[str, Any] | None = None,
    firewall: RoleBoundaryFirewall | None = None,
) -> dict[str, Any]:
    """Inject a firewall-verified squad blueprint into a dispatch manifest."""
    active_fw = firewall if firewall is not None else RoleBoundaryFirewall()
    bp = _coerce_squad_blueprint(squad_blueprint)
    _enforce_squad_members_firewall(active_fw, bp.members)
    return _spec_selector.inject_squad_into_manifest(
        manifest,
        bp,
        epic_issue=epic_issue,
        ticket_issues=ticket_issues,
        base_output_dir=base_output_dir,
        parent_cid=parent_cid,
        config=config,
    )


class SquadLifecycleController:
    """Lifecycle controller for SquadBlueprintV1 records backed by squads.jsonl."""

    def __init__(
        self,
        store_dir: str | Path,
        *,
        firewall: RoleBoundaryFirewall | None = None,
        negative_ledger_path: str | Path | None = None,
    ) -> None:
        self.store_dir = Path(store_dir)
        self.squads_path = self.store_dir / "squads.jsonl"
        self.firewall = firewall if firewall is not None else RoleBoundaryFirewall()
        self.negative_ledger_path = (
            Path(negative_ledger_path)
            if negative_ledger_path is not None
            else self.store_dir / "negative_ledger.jsonl"
        )

    def _load_all_unlocked(self) -> list[SquadBlueprintV1]:
        if not self.squads_path.is_file():
            return []
        rows: list[SquadBlueprintV1] = []
        with open(self.squads_path, "r", encoding="utf-8") as handle:
            for raw_line in handle:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    rows.append(_coerce_squad_blueprint(parsed))
        return rows

    def _save_all_unlocked(self, squads: Sequence[SquadBlueprintV1]) -> None:
        self.squads_path.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(
            json.dumps(_squad_to_dict(s), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            + "\n"
            for s in squads
        )
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.squads_path.name}.",
            suffix=".tmp",
            dir=str(self.squads_path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.squads_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _log_negative_ledger(
        self,
        *,
        squad: SquadBlueprintV1,
        previous_state: str,
        new_state: str,
        decision: str,
        reasons: Sequence[str],
    ) -> None:
        record = {
            "timestamp_utc": _utc_now_iso(),
            "kind": "squad_lifecycle",
            "squad_id": squad.squad_id,
            "version": squad.version,
            "blueprint_sha256": squad.blueprint_sha256,
            "parent_squad_sha256": squad.parent_squad_sha256,
            "previous_state": previous_state,
            "new_state": new_state,
            "decision": decision,
            "reasons": list(reasons),
            "causal_synergy_score": squad.causal_synergy_score,
            "solo_baseline_pass_rate": squad.solo_baseline_pass_rate,
            "squad_pass_rate": squad.squad_pass_rate,
            "evidence_count": squad.evidence_count,
        }
        locked_append_jsonl(self.negative_ledger_path, record)

    def _upsert(self, squad: SquadBlueprintV1) -> SquadBlueprintV1:
        with file_lock(self.squads_path):
            squads = self._load_all_unlocked()
            updated = False
            out: list[SquadBlueprintV1] = []
            for existing in squads:
                if existing.squad_id == squad.squad_id:
                    out.append(squad)
                    updated = True
                else:
                    out.append(existing)
            if not updated:
                out.append(squad)
            self._save_all_unlocked(out)
        return squad

    def list_squads(self) -> list[SquadBlueprintV1]:
        with file_lock(self.squads_path):
            return self._load_all_unlocked()

    def get_squad(self, squad_id: str) -> SquadBlueprintV1 | None:
        for squad in self.list_squads():
            if squad.squad_id == squad_id:
                return squad
        return None

    def birth(
        self,
        blueprint: SquadBlueprintV1 | Mapping[str, Any],
        *,
        reason: str = "",
    ) -> SquadBlueprintV1:
        """Validate, firewall-check, and persist a newly birthed squad blueprint."""
        bp = _coerce_squad_blueprint(blueprint)
        if not bp.squad_id.strip():
            raise OverlayValidationError("squad_id must be a non-empty string")
        fw_sha = _enforce_squad_members_firewall(self.firewall, bp.members)
        _verify_members_disjoint_globs(bp.members)
        now_iso = _utc_now_iso()
        initial_state = "PROPOSED" if bp.state == "PROPOSED" else "SHADOW_EVAL"
        persisted = SquadBlueprintV1(
            squad_id=bp.squad_id,
            version=bp.version or "1.0",
            domain_signature=bp.domain_signature,
            task_families=bp.task_families,
            state=initial_state,
            topology_mode=bp.topology_mode,
            members=bp.members,
            parent_squad_sha256=bp.parent_squad_sha256,
            causal_synergy_score=bp.causal_synergy_score,
            solo_baseline_pass_rate=bp.solo_baseline_pass_rate,
            squad_pass_rate=bp.squad_pass_rate,
            evidence_count=bp.evidence_count,
            firewall_receipt_sha256=fw_sha,
            reason=reason or bp.reason,
            expiry_utc=bp.expiry_utc,
            blueprint_sha256="",
            created_utc=bp.created_utc or now_iso,
            updated_utc=now_iso,
            schema_version=bp.schema_version,
        )
        return self._upsert(persisted)

    def polish(
        self,
        squad_id: str,
        member_updates: Mapping[str, str],
        *,
        reason: str = "",
    ) -> SquadBlueprintV1:
        """Refine instructions_delta for named member slots with fail-closed firewall checks."""
        current = self.get_squad(squad_id)
        if current is None:
            raise OverlayValidationError(f"Unknown squad_id: {squad_id!r}")
        known_slots = {m.slot_suffix for m in current.members}
        for slot in member_updates:
            if slot not in known_slots:
                raise OverlayValidationError(
                    f"Unknown member slot_suffix {slot!r} for squad {squad_id!r}"
                )

        new_members: list[SquadMemberV1] = []
        for member in current.members:
            if member.slot_suffix in member_updates:
                raw_delta = str(member_updates[member.slot_suffix])
                # Fail-closed check on raw text first so forbidden content cannot hide past truncation,
                # without tripping max_chars_out_of_bounds for safe >HARD_MAX_OVERLAY_CHARS inputs.
                self.firewall.enforce(raw_delta)
                clamped = (
                    raw_delta[:DEFAULT_MAX_OVERLAY_CHARS]
                    if len(raw_delta) > DEFAULT_MAX_OVERLAY_CHARS
                    else raw_delta
                )
                _enforce_overlay_text(
                    self.firewall,
                    role=member.base_role,
                    instructions=clamped,
                    max_chars=DEFAULT_MAX_OVERLAY_CHARS,
                    target_id=f"{squad_id}:{member.slot_suffix}:clamped",
                )
                new_members.append(
                    replace(
                        member,
                        instructions_delta=clamped,
                        instructions_sha256=compute_instructions_sha256(clamped),
                    )
                )
            else:
                new_members.append(member)

        members_tuple = tuple(new_members)
        fw_sha = _enforce_squad_members_firewall(self.firewall, members_tuple)
        _verify_members_disjoint_globs(members_tuple)
        now_iso = _utc_now_iso()
        refined = SquadBlueprintV1(
            squad_id=current.squad_id,
            version=_bump_minor_version(current.version),
            domain_signature=current.domain_signature,
            task_families=current.task_families,
            state="REFINED",
            topology_mode=current.topology_mode,
            members=members_tuple,
            parent_squad_sha256=current.blueprint_sha256,
            causal_synergy_score=current.causal_synergy_score,
            solo_baseline_pass_rate=current.solo_baseline_pass_rate,
            squad_pass_rate=current.squad_pass_rate,
            evidence_count=current.evidence_count,
            firewall_receipt_sha256=fw_sha,
            reason=reason or current.reason,
            expiry_utc=current.expiry_utc,
            blueprint_sha256="",
            created_utc=current.created_utc,
            updated_utc=now_iso,
            schema_version=current.schema_version,
        )
        return self._upsert(refined)

    def expand(
        self,
        squad_id: str,
        new_member: SquadMemberV1 | Mapping[str, Any],
        *,
        reason: str = "",
    ) -> SquadBlueprintV1:
        """Add a new firewall-verified, glob-disjoint member to an existing squad."""
        current = self.get_squad(squad_id)
        if current is None:
            raise OverlayValidationError(f"Unknown squad_id: {squad_id!r}")
        member = _coerce_squad_member(new_member)
        if any(m.slot_suffix == member.slot_suffix for m in current.members):
            raise OverlayValidationError(
                f"Duplicate member slot_suffix {member.slot_suffix!r} in squad {squad_id!r}"
            )
        _enforce_overlay_text(
            self.firewall,
            role=member.base_role,
            instructions=member.instructions_delta,
            max_chars=DEFAULT_MAX_OVERLAY_CHARS,
            target_id=f"{squad_id}:{member.slot_suffix}:expand",
        )
        members_tuple = (*current.members, member)
        _verify_members_disjoint_globs(members_tuple)
        fw_sha = _enforce_squad_members_firewall(self.firewall, members_tuple)
        now_iso = _utc_now_iso()
        expanded = SquadBlueprintV1(
            squad_id=current.squad_id,
            version=_bump_minor_version(current.version),
            domain_signature=current.domain_signature,
            task_families=current.task_families,
            state="REFINED",
            topology_mode=current.topology_mode,
            members=members_tuple,
            parent_squad_sha256=current.blueprint_sha256,
            causal_synergy_score=current.causal_synergy_score,
            solo_baseline_pass_rate=current.solo_baseline_pass_rate,
            squad_pass_rate=current.squad_pass_rate,
            evidence_count=current.evidence_count,
            firewall_receipt_sha256=fw_sha,
            reason=reason or current.reason,
            expiry_utc=current.expiry_utc,
            blueprint_sha256="",
            created_utc=current.created_utc,
            updated_utc=now_iso,
            schema_version=current.schema_version,
        )
        return self._upsert(expanded)

    def evaluate_and_decide(
        self,
        squad_id: str,
        arena_or_synergy_receipt: Mapping[str, Any] | Any,
        *,
        min_synergy_lift: float = 0.05,
        min_eprocess: float = 40.0,
        min_evidence: int = 3,
        reason: str = "",
    ) -> dict[str, Any]:
        """Evaluate arena or synergy receipt and transition squad to ACTIVE, RETIRED, or HOLD."""
        current = self.get_squad(squad_id)
        if current is None:
            raise OverlayValidationError(f"Unknown squad_id: {squad_id!r}")

        if isinstance(arena_or_synergy_receipt, Mapping):
            receipt: dict[str, Any] = dict(arena_or_synergy_receipt)
        elif hasattr(arena_or_synergy_receipt, "to_dict"):
            receipt = dict(arena_or_synergy_receipt.to_dict())
        elif hasattr(arena_or_synergy_receipt, "__dict__"):
            receipt = dict(vars(arena_or_synergy_receipt))
        else:
            raise OverlayValidationError("arena_or_synergy_receipt must be a mapping or dataclass")

        prev_state = current.state
        hard_fail_reasons: list[str] = []

        # Firewall & disjoint glob checks
        fw_sha = current.firewall_receipt_sha256
        try:
            fw_sha = _enforce_squad_members_firewall(self.firewall, current.members)
        except OverlayValidationError as exc:
            hard_fail_reasons.append(f"firewall_violation:{exc}")
        try:
            _verify_members_disjoint_globs(current.members)
        except OverlayValidationError as exc:
            hard_fail_reasons.append(f"overlapping_globs:{exc}")

        # Expiry check
        exp_dt = _parse_utc_iso(current.expiry_utc) if current.expiry_utc else None
        if exp_dt is not None and exp_dt <= datetime.now(timezone.utc):
            hard_fail_reasons.append(f"expired_at_{current.expiry_utc}")

        # Extract metrics (supporting evaluate_squad_vs_solo_arena and SquadSynergyAttributionV1)
        def _first_present(keys: tuple[str, ...], default: Any = None) -> tuple[bool, Any]:
            for k in keys:
                if k in receipt and receipt[k] is not None:
                    return True, receipt[k]
            return False, default

        has_synergy, raw_synergy = _first_present(
            ("synergy_delta", "delta_vs_solo", "causal_synergy_score"), 0.0
        )
        synergy_delta = float(raw_synergy)
        has_solo, raw_solo = _first_present(
            ("solo_pass_rate", "best_solo_pass_rate", "solo_baseline_pass_rate"),
            current.solo_baseline_pass_rate,
        )
        solo_rate = float(raw_solo)
        has_squad_rate = "squad_pass_rate" in receipt and receipt["squad_pass_rate"] is not None
        squad_rate = float(receipt.get("squad_pass_rate", current.squad_pass_rate) or 0.0)
        has_eprocess, raw_eprocess = _first_present(
            ("eprocess_vs_solo", "eprocess_statistic", "eprocess"), 0.0
        )
        eprocess = float(raw_eprocess)
        has_eprocess_gen = (
            "eprocess_vs_generalist" in receipt and receipt["eprocess_vs_generalist"] is not None
        )
        eprocess_gen = float(receipt.get("eprocess_vs_generalist", 0.0) or 0.0)
        has_evidence = "evidence_count" in receipt or "sample_count" in receipt
        evidence = int(receipt.get("evidence_count", receipt.get("sample_count", current.evidence_count)) or 0)
        rec = str(receipt.get("recommendation", "")).strip().lower()
        dec = str(receipt.get("decision", "")).strip().upper()
        auto_retired = bool(receipt.get("auto_retired", False))

        if rec in ("retire_squad", "retire", "revert") or dec == "RETIRE" or auto_retired:
            hard_fail_reasons.append(f"negative_recommendation({rec or dec or 'auto_retired'})")
        if ("synergy_delta" in receipt or "delta_vs_solo" in receipt) and has_synergy and synergy_delta < 0.0:
            hard_fail_reasons.append(f"negative_synergy_delta({synergy_delta:.4f})")
        if has_solo and has_squad_rate and squad_rate < solo_rate:
            hard_fail_reasons.append(f"squad_regressed_below_solo({squad_rate:.4f}<{solo_rate:.4f})")

        now_iso = _utc_now_iso()
        if hard_fail_reasons:
            decision = (
                "REVERT"
                if prev_state == "ACTIVE" and current.parent_squad_sha256
                else "RETIRE"
            )
            retired = SquadBlueprintV1(
                squad_id=current.squad_id,
                version=current.version,
                domain_signature=current.domain_signature,
                task_families=current.task_families,
                state="RETIRED",
                topology_mode=current.topology_mode,
                members=current.members,
                parent_squad_sha256=current.parent_squad_sha256,
                causal_synergy_score=synergy_delta,
                solo_baseline_pass_rate=solo_rate,
                squad_pass_rate=squad_rate,
                evidence_count=evidence,
                firewall_receipt_sha256=fw_sha,
                reason=reason or "; ".join(hard_fail_reasons),
                expiry_utc=current.expiry_utc,
                blueprint_sha256="",
                created_utc=current.created_utc,
                updated_utc=now_iso,
                schema_version=current.schema_version,
            )
            self._upsert(retired)
            self._log_negative_ledger(
                squad=retired,
                previous_state=prev_state,
                new_state="RETIRED",
                decision=decision,
                reasons=hard_fail_reasons,
            )
            return {
                "squad_id": squad_id,
                "decision": decision,
                "previous_state": prev_state,
                "state": "RETIRED",
                "reasons": hard_fail_reasons,
                "squad": retired,
                "squad_dict": _squad_to_dict(retired),
                "negative_ledger_logged": True,
                "negative_ledger_path": str(self.negative_ledger_path),
            }

        hold_reasons: list[str] = []
        if dec == "HOLD":
            hold_reasons.append("arena_decision_hold")
        if synergy_delta < min_synergy_lift:
            hold_reasons.append(f"synergy_below_gate({synergy_delta:.4f}<{min_synergy_lift:.4f})")
        if has_eprocess and eprocess < min_eprocess:
            hold_reasons.append(f"eprocess_below_gate({eprocess:.2f}<{min_eprocess:.2f})")
        if has_eprocess_gen and eprocess_gen < min_eprocess:
            hold_reasons.append(
                f"eprocess_vs_generalist_below_gate({eprocess_gen:.2f}<{min_eprocess:.2f})"
            )
        if has_evidence and evidence < min_evidence:
            hold_reasons.append(f"evidence_below_gate({evidence}<{min_evidence})")
        for gate_key in ("quorum_ok", "budget_parity_ok", "disjoint_globs_ok"):
            if gate_key in receipt and not bool(receipt[gate_key]):
                hold_reasons.append(f"{gate_key}_failed")

        if hold_reasons:
            return {
                "squad_id": squad_id,
                "decision": "HOLD",
                "previous_state": prev_state,
                "state": prev_state,
                "reasons": hold_reasons,
                "squad": current,
                "squad_dict": _squad_to_dict(current),
                "negative_ledger_logged": False,
                "negative_ledger_path": str(self.negative_ledger_path),
            }

        promoted = SquadBlueprintV1(
            squad_id=current.squad_id,
            version=current.version,
            domain_signature=current.domain_signature,
            task_families=current.task_families,
            state="ACTIVE",
            topology_mode=current.topology_mode,
            members=current.members,
            parent_squad_sha256=current.parent_squad_sha256,
            causal_synergy_score=synergy_delta,
            solo_baseline_pass_rate=solo_rate,
            squad_pass_rate=squad_rate,
            evidence_count=evidence,
            firewall_receipt_sha256=fw_sha,
            reason=reason or "all_promotion_gates_passed",
            expiry_utc=current.expiry_utc,
            blueprint_sha256="",
            created_utc=current.created_utc,
            updated_utc=now_iso,
            schema_version=current.schema_version,
        )
        self._upsert(promoted)
        return {
            "squad_id": squad_id,
            "decision": "PROMOTE",
            "previous_state": prev_state,
            "state": "ACTIVE",
            "reasons": ["all_promotion_gates_passed"],
            "squad": promoted,
            "squad_dict": _squad_to_dict(promoted),
            "negative_ledger_logged": False,
            "negative_ledger_path": str(self.negative_ledger_path),
        }

    def reap_expired(self, *, now_utc: str | None = None) -> list[dict[str, Any]]:
        """Retire any non-RETIRED squad whose expiry_utc <= now_utc."""
        cutoff = _parse_utc_iso(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        if cutoff is None:
            cutoff = datetime.now(timezone.utc)
        retired_receipts: list[dict[str, Any]] = []
        with file_lock(self.squads_path):
            squads = self._load_all_unlocked()
            updated_list: list[SquadBlueprintV1] = []
            changed = False
            for squad in squads:
                if squad.state == "RETIRED" or not squad.expiry_utc:
                    updated_list.append(squad)
                    continue
                exp_dt = _parse_utc_iso(squad.expiry_utc)
                if exp_dt is None or exp_dt > cutoff:
                    updated_list.append(squad)
                    continue
                changed = True
                prev_state = squad.state
                reason = f"expired_at_{squad.expiry_utc}"
                retired = SquadBlueprintV1(
                    squad_id=squad.squad_id,
                    version=squad.version,
                    domain_signature=squad.domain_signature,
                    task_families=squad.task_families,
                    state="RETIRED",
                    topology_mode=squad.topology_mode,
                    members=squad.members,
                    parent_squad_sha256=squad.parent_squad_sha256,
                    causal_synergy_score=squad.causal_synergy_score,
                    solo_baseline_pass_rate=squad.solo_baseline_pass_rate,
                    squad_pass_rate=squad.squad_pass_rate,
                    evidence_count=squad.evidence_count,
                    firewall_receipt_sha256=squad.firewall_receipt_sha256,
                    reason=reason,
                    expiry_utc=squad.expiry_utc,
                    blueprint_sha256="",
                    created_utc=squad.created_utc,
                    updated_utc=_utc_now_iso(),
                    schema_version=squad.schema_version,
                )
                updated_list.append(retired)
                self._log_negative_ledger(
                    squad=retired,
                    previous_state=prev_state,
                    new_state="RETIRED",
                    decision="RETIRE",
                    reasons=[reason],
                )
                retired_receipts.append(
                    {
                        "squad_id": retired.squad_id,
                        "previous_state": prev_state,
                        "state": "RETIRED",
                        "reason": reason,
                        "squad": retired,
                        "negative_ledger_path": str(self.negative_ledger_path),
                    }
                )
            if changed:
                self._save_all_unlocked(updated_list)
        return retired_receipts

    def rollback(
        self,
        squad_id: str,
        *,
        reason: str = "regression_rollback",
    ) -> dict[str, Any]:
        """Retire a squad and log a rollback receipt to the negative ledger."""
        current = self.get_squad(squad_id)
        if current is None:
            raise OverlayValidationError(f"Unknown squad_id: {squad_id!r}")
        prev_state = current.state
        retired = SquadBlueprintV1(
            squad_id=current.squad_id,
            version=current.version,
            domain_signature=current.domain_signature,
            task_families=current.task_families,
            state="RETIRED",
            topology_mode=current.topology_mode,
            members=current.members,
            parent_squad_sha256=current.parent_squad_sha256,
            causal_synergy_score=current.causal_synergy_score,
            solo_baseline_pass_rate=current.solo_baseline_pass_rate,
            squad_pass_rate=current.squad_pass_rate,
            evidence_count=current.evidence_count,
            firewall_receipt_sha256=current.firewall_receipt_sha256,
            reason=reason,
            expiry_utc=current.expiry_utc,
            blueprint_sha256="",
            created_utc=current.created_utc,
            updated_utc=_utc_now_iso(),
            schema_version=current.schema_version,
        )
        self._upsert(retired)
        self._log_negative_ledger(
            squad=retired,
            previous_state=prev_state,
            new_state="RETIRED",
            decision="ROLLBACK",
            reasons=[reason],
        )
        return {
            "ok": True,
            "squad_id": squad_id,
            "previous_state": prev_state,
            "new_state": "RETIRED",
            "parent_squad_sha256": current.parent_squad_sha256,
            "reason": reason,
            "negative_ledger_path": str(self.negative_ledger_path),
        }


__all__ = [
    "ALLOWED_TRANSITIONS",
    "AutoOverlayResolutionV1",
    "BUILTIN_SPECIALIST_ARCHETYPES",
    "BoundaryFirewallReceipt",
    "DEFAULT_MAX_OVERLAY_CHARS",
    "EmergentSpecialistProposalV1",
    "HARD_MAX_OVERLAY_CHARS",
    "MAX_ACTIVE_EMERGENT_OVERLAYS",
    "MIN_EPROCESS_GATE",
    "MIN_OVERLAY_CHARS",
    "OVERLAY_STATES",
    "OverlayLifecycleController",
    "OverlayRegistry",
    "OverlayValidationError",
    "RoleBoundaryFirewall",
    "RoleOverlay",
    "SpecialistArchetypeV1",
    "SquadBlueprintV1",
    "SquadLifecycleController",
    "SquadMemberV1",
    "TaskClusterSignalV1",
    "atomic_write_json",
    "cluster_recurring_tasks",
    "compose_archetype_overlay",
    "compose_overlay",
    "compute_instructions_sha256",
    "discover_repo_domains",
    "discover_roles",
    "discover_roles_set",
    "evolve_and_select_squad",
    "file_lock",
    "get_builtin_archetype",
    "inject_squad_into_manifest",
    "list_builtin_archetypes",
    "locked_append_jsonl",
    "locked_read_jsonl",
    "resolve_auto_overlay",
    "sha256_canonical",
    "sha256_file",
    "synthesize_candidate_overlay",
    "to_role_overlay",
    "transition_proposal",
    "validate_overlay",
    "validate_proposal",
]
