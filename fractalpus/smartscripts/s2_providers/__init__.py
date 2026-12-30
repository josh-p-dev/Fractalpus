"""Multimodal S2 provider package public exports."""

from __future__ import annotations

from .base import (
    CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS,
    EXTENSION_MODALITY_MAP,
    SUPPORTED_MODALITIES,
    Modality,
    MultimodalMediaAttachment,
    MultimodalS2Provider,
    MultimodalS2Request,
    MultimodalS2Response,
    S2CapabilityMismatchError,
    S2PolicyViolationError,
    S2ProviderError,
    S2ProviderUnavailableError,
    enforce_pre_dispatch_guards,
    is_model_banned_safe,
    kill_process_tree,
    redact_egress_text,
    resolve_forbidden_patterns_safe,
    windows_silent_subprocess_kwargs,
)
from .default_handler import build_default_s2_handler
from .registry import (
    S2ProviderRegistry,
    dispatch_s2,
    get_default_registry,
    list_s2_providers,
    register_s2_provider,
)

# Optional / sibling provider exports (safe when not yet present).
try:
    from .antigravity_ephemeral import (  # type: ignore[import-not-found]
        AntigravityEphemeralProvider,
        sweep_orphaned_ephemeral_leases,
    )
except ImportError:
    AntigravityEphemeralProvider = None  # type: ignore[assignment,misc]
    sweep_orphaned_ephemeral_leases = None  # type: ignore[assignment]

try:
    from .openrouter import OpenRouterS2Provider  # type: ignore[import-not-found]
except ImportError:
    OpenRouterS2Provider = None  # type: ignore[assignment,misc]

try:
    from .custom_cli import CustomCliS2Provider, load_custom_cli_providers  # type: ignore[import-not-found]
except ImportError:
    CustomCliS2Provider = None  # type: ignore[assignment,misc]
    load_custom_cli_providers = None  # type: ignore[assignment]

__all__ = [
    "CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS",
    "EXTENSION_MODALITY_MAP",
    "SUPPORTED_MODALITIES",
    "AntigravityEphemeralProvider",
    "CustomCliS2Provider",
    "Modality",
    "MultimodalMediaAttachment",
    "MultimodalS2Provider",
    "MultimodalS2Request",
    "MultimodalS2Response",
    "OpenRouterS2Provider",
    "S2CapabilityMismatchError",
    "S2PolicyViolationError",
    "S2ProviderError",
    "S2ProviderRegistry",
    "S2ProviderUnavailableError",
    "build_default_s2_handler",
    "dispatch_s2",
    "enforce_pre_dispatch_guards",
    "get_default_registry",
    "is_model_banned_safe",
    "kill_process_tree",
    "list_s2_providers",
    "load_custom_cli_providers",
    "redact_egress_text",
    "register_s2_provider",
    "resolve_forbidden_patterns_safe",
    "sweep_orphaned_ephemeral_leases",
    "windows_silent_subprocess_kwargs",
]
