"""Deterministic role overlay validation, boundary firewall, lifecycle, and registry."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Iterator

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

_CORE_ROLES: tuple[str, ...] = (
    "architect",
    "builder",
    "chief_of_staff",
    "coordinator",
    "integrator",
    "mutation_verifier",
    "researcher",
    "skeptic",
    "verifier",
)
_CORE_ROLES_SET: frozenset[str] = frozenset(_CORE_ROLES)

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
    if role_value.lower() not in _CORE_ROLES_SET:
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
                elif val is not None and val != "" and val != False:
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
                elif val is not None and val != "" and val != False:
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

    _CORE_ROLES: tuple[str, ...] = _CORE_ROLES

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
        active_count = self._count_active_excluding(state, overlay_id)
        if active_count >= MAX_ACTIVE_EMERGENT_OVERLAYS:
            raise OverlayValidationError(
                f"Cannot activate {overlay_id!r}: active emergent overlay cap reached "
                f"({active_count}/{MAX_ACTIVE_EMERGENT_OVERLAYS})"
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


__all__ = [
    "ALLOWED_TRANSITIONS",
    "BoundaryFirewallReceipt",
    "DEFAULT_MAX_OVERLAY_CHARS",
    "EmergentSpecialistProposalV1",
    "HARD_MAX_OVERLAY_CHARS",
    "MAX_ACTIVE_EMERGENT_OVERLAYS",
    "MIN_EPROCESS_GATE",
    "MIN_OVERLAY_CHARS",
    "OVERLAY_STATES",
    "OverlayRegistry",
    "OverlayValidationError",
    "RoleBoundaryFirewall",
    "RoleOverlay",
    "atomic_write_json",
    "compose_overlay",
    "compute_instructions_sha256",
    "file_lock",
    "locked_append_jsonl",
    "locked_read_jsonl",
    "sha256_canonical",
    "sha256_file",
    "to_role_overlay",
    "transition_proposal",
    "validate_overlay",
    "validate_proposal",
]
