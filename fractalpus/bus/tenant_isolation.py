"""Multi-tenant SHA-384 ``.ops/`` namespace isolation and fail-closed traversal guard.

Implements CNSA 2.0 SHA-384 tenant derivation, isolated per-tenant ``.ops/``
namespace resolution, and fail-closed path containment verification (rejecting
``..`` traversal, external symlinks, null bytes, and out-of-root absolute paths).
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")


class TenantBoundaryViolation(ValueError):
    """Raised when a tenant identifier or path violates namespace isolation."""


def _validate_non_empty_path_str(value: str | Path, *, label: str) -> str:
    if not isinstance(value, (str, Path)):
        raise TenantBoundaryViolation(
            f"{label} must be a str or pathlib.Path, got {type(value).__name__}"
        )
    raw = str(value)
    if "\x00" in raw:
        raise TenantBoundaryViolation(f"{label} contains forbidden null byte")
    stripped = raw.strip()
    if not stripped:
        raise TenantBoundaryViolation(f"{label} must not be empty or whitespace")
    return raw


def derive_tenant_id(repo_root: str | Path) -> str:
    """Derive a deterministic CNSA 2.0 SHA-384 tenant ID (96 lowercase hex chars).

    Canonicalizes ``repo_root`` deterministically and rejects empty, whitespace,
    or null-byte inputs fail-closed with :class:`TenantBoundaryViolation`.
    """
    raw = _validate_non_empty_path_str(repo_root, label="repo_root")
    resolved = Path(raw).expanduser().resolve(strict=False)
    canonical = resolved.as_posix()
    if len(canonical) > 1 and canonical.endswith("/"):
        canonical = canonical.rstrip("/")
    return hashlib.sha384(canonical.encode("utf-8")).hexdigest()


def assert_within_tenant_root(target: str | Path, tenant_root: str | Path) -> Path:
    """Verify ``target`` stays strictly within ``tenant_root`` (fail-closed).

    Rejects ``..`` traversal segments, external symlinks, null bytes, and
    out-of-root absolute paths with :class:`TenantBoundaryViolation`.
    """
    raw_target = _validate_non_empty_path_str(target, label="target")
    raw_root = _validate_non_empty_path_str(tenant_root, label="tenant_root")

    target_path = Path(raw_target)
    if ".." in target_path.parts:
        raise TenantBoundaryViolation(
            f"Traversal segment '..' is forbidden in target path: {raw_target!r}"
        )

    root_resolved = Path(raw_root).expanduser().resolve(strict=False)
    candidate = target_path if target_path.is_absolute() else root_resolved / target_path
    resolved_target = candidate.expanduser().resolve(strict=False)

    if not resolved_target.is_relative_to(root_resolved):
        raise TenantBoundaryViolation(
            f"Path {raw_target!r} resolves outside tenant root {str(root_resolved)!r}"
        )

    return resolved_target


def resolve_isolated_ops_dir(base_dir: str | Path, tenant_id: str) -> Path:
    """Resolve the isolated per-tenant ``.ops/`` directory under ``base_dir``.

    Validates ``tenant_id`` is a strict 96-character lowercase SHA-384 hex digest
    (no traversal or path separators) and verifies the resulting path stays
    within ``base_dir`` via :func:`assert_within_tenant_root`.
    """
    raw_base = _validate_non_empty_path_str(base_dir, label="base_dir")
    if not isinstance(tenant_id, str):
        raise TenantBoundaryViolation(
            f"tenant_id must be a str, got {type(tenant_id).__name__}"
        )
    if "\x00" in tenant_id:
        raise TenantBoundaryViolation("tenant_id contains forbidden null byte")
    if not _SHA384_HEX_RE.fullmatch(tenant_id):
        raise TenantBoundaryViolation(
            "tenant_id must be a 96-character lowercase SHA-384 hex digest"
        )

    base_resolved = Path(raw_base).expanduser().resolve(strict=False)
    tenant_ops = base_resolved / tenant_id / ".ops"
    return assert_within_tenant_root(tenant_ops, base_resolved)


__all__ = [
    "TenantBoundaryViolation",
    "assert_within_tenant_root",
    "derive_tenant_id",
    "resolve_isolated_ops_dir",
]
