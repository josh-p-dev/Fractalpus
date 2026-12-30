"""Error hierarchy for the Ghost Hands Local Encrypted Replay Vault."""

from __future__ import annotations


class ReplayVaultError(Exception):
    """Base exception for all Replay Vault operations."""


class PrivacyRailViolationError(ReplayVaultError, ValueError):
    """Raised when a vault or key path violates the fail-closed Git Privacy Rail."""


class VaultTamperError(ReplayVaultError):
    """Raised when ciphertext, nonce, header/AAD, MAC tag, or hash chain fails verification."""


class VaultImmutabilityError(ReplayVaultError):
    """Raised when an operation attempts to overwrite or mutate an immutable vault frame."""


class VaultNotFoundError(ReplayVaultError, KeyError):
    """Raised when a requested replay session or frame index does not exist."""


__all__ = [
    "PrivacyRailViolationError",
    "ReplayVaultError",
    "VaultImmutabilityError",
    "VaultNotFoundError",
    "VaultTamperError",
]
