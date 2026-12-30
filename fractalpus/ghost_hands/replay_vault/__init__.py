"""Ghost Hands Local Encrypted Replay Vault & Interactive Time-Travel Debugger."""

from __future__ import annotations

from fractalpus.ghost_hands.replay_vault.crypto import (
    VaultKeyManager,
    decrypt_envelope,
    derive_subkeys,
    encrypt_envelope,
)
from fractalpus.ghost_hands.replay_vault.debugger import (
    FrameDiff,
    RebranchPlan,
    RebranchReceipt,
    ReplayCursor,
    TimeTravelDebugger,
)
from fractalpus.ghost_hands.replay_vault.errors import (
    PrivacyRailViolationError,
    ReplayVaultError,
    VaultImmutabilityError,
    VaultNotFoundError,
    VaultTamperError,
)
from fractalpus.ghost_hands.replay_vault.privacy import (
    default_key_path,
    default_vault_dir,
    find_enclosing_git_root,
    validate_vault_path,
)
from fractalpus.ghost_hands.replay_vault.vault import (
    FrameRecord,
    FrameSummary,
    ReplayVault,
    SessionInfo,
    VerifyResult,
)

__all__ = [
    "FrameDiff",
    "FrameRecord",
    "FrameSummary",
    "PrivacyRailViolationError",
    "RebranchPlan",
    "RebranchReceipt",
    "ReplayCursor",
    "ReplayVault",
    "ReplayVaultError",
    "SessionInfo",
    "TimeTravelDebugger",
    "VaultImmutabilityError",
    "VaultKeyManager",
    "VaultNotFoundError",
    "VaultTamperError",
    "VerifyResult",
    "decrypt_envelope",
    "default_key_path",
    "default_vault_dir",
    "derive_subkeys",
    "encrypt_envelope",
    "find_enclosing_git_root",
    "validate_vault_path",
]
