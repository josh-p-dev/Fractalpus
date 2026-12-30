"""Discovery, selection, and dispatch registry for multimodal S2 providers."""

from __future__ import annotations

import importlib
import pkgutil
from pathlib import Path
from typing import Any

from .base import (
    MultimodalS2Provider,
    MultimodalS2Request,
    MultimodalS2Response,
    S2CapabilityMismatchError,
    S2ProviderUnavailableError,
)

_REGISTERED_PROVIDERS: dict[str, type[MultimodalS2Provider]] = {}
_SKIP_MODULES = frozenset({"base", "registry", "default_handler"})
_DEFAULT_REGISTRY: S2ProviderRegistry | None = None


def register_s2_provider(cls: type[MultimodalS2Provider]) -> type[MultimodalS2Provider]:
    """Class decorator registering a ``MultimodalS2Provider`` subclass by ``provider_id``."""
    provider_id = getattr(cls, "provider_id", "")
    if not provider_id:
        raise ValueError(f"Provider class {cls.__name__} must define a non-empty provider_id")
    _REGISTERED_PROVIDERS[provider_id] = cls
    return cls


class S2ProviderRegistry:
    """Registry managing discovery, selection, and dispatch of S2 providers."""

    def __init__(self) -> None:
        self._providers: dict[str, MultimodalS2Provider] = {}

    def register(self, provider: MultimodalS2Provider) -> None:
        if not provider.provider_id:
            raise ValueError("Provider instance must define a non-empty provider_id")
        self._providers[provider.provider_id] = provider

    def get(self, provider_id: str) -> MultimodalS2Provider | None:
        return self._providers.get(provider_id)

    def list_providers(self, *, cwd: Path | str | None = None) -> list[MultimodalS2Provider]:
        del cwd  # Reserved for future per-cwd filtering.
        return sorted(
            self._providers.values(),
            key=lambda p: (not p.marginal_subscription, p.priority, p.provider_id),
        )

    def discover(self, *, cwd: Path | str | None = None, include_custom_cli: bool = True) -> None:
        """Auto-import sibling provider modules and instantiate registered classes."""
        pkg_name = __package__ or "fractalpus.smartscripts.s2_providers"
        pkg_dir = Path(__file__).resolve().parent

        for module_info in pkgutil.iter_modules([str(pkg_dir)]):
            name = module_info.name
            if name.startswith("_") or name in _SKIP_MODULES:
                continue
            full_name = f"{pkg_name}.{name}"
            try:
                importlib.import_module(full_name)
            except (ImportError, OSError, RuntimeError):
                continue

        for provider_id, cls in list(_REGISTERED_PROVIDERS.items()):
            if provider_id not in self._providers:
                try:
                    self._providers[provider_id] = cls()
                except (TypeError, ValueError, RuntimeError, OSError):
                    continue

        if include_custom_cli:
            try:
                custom_mod = importlib.import_module(f"{pkg_name}.custom_cli")
                loader = getattr(custom_mod, "load_custom_cli_providers", None)
                if callable(loader):
                    loaded = loader(cwd=cwd)
                    if loaded:
                        for provider in loaded:
                            self.register(provider)
            except (ImportError, OSError, ValueError, TypeError, RuntimeError):
                pass

    def select_provider(self, request: MultimodalS2Request) -> MultimodalS2Provider:
        """Select the best provider for *request*, failing closed on capability mismatch."""
        required = request.required_modalities()

        if request.preferred_provider:
            provider = self.get(request.preferred_provider)
            if provider is None:
                raise S2ProviderUnavailableError(
                    f"Preferred provider {request.preferred_provider!r} is not registered"
                )
            missing = sorted(required - provider.supported_modalities)
            if missing:
                raise S2CapabilityMismatchError(
                    f"Preferred provider {provider.provider_id!r} missing required modalities: "
                    f"{', '.join(missing)}"
                )
            if not provider.is_available(cwd=request.repo_root):
                raise S2ProviderUnavailableError(
                    f"Preferred provider {provider.provider_id!r} is not available"
                )
            return provider

        all_providers = self.list_providers(cwd=request.repo_root)
        capable = [p for p in all_providers if required.issubset(p.supported_modalities)]
        if not capable:
            raise S2CapabilityMismatchError(
                f"No registered provider supports required modalities: "
                f"{', '.join(sorted(required))}"
            )

        available = [p for p in capable if p.is_available(cwd=request.repo_root)]
        if not available:
            raise S2ProviderUnavailableError(
                f"No available provider supports required modalities: "
                f"{', '.join(sorted(required))}"
            )

        available.sort(key=lambda p: (not p.marginal_subscription, p.priority, p.provider_id))
        return available[0]

    def dispatch(self, request: MultimodalS2Request) -> MultimodalS2Response:
        """Select an eligible provider and invoke it with *request*."""
        provider = self.select_provider(request)
        return provider.invoke(request)


def get_default_registry(
    *,
    cwd: Path | str | None = None,
    refresh: bool = False,
) -> S2ProviderRegistry:
    """Return the process-wide default ``S2ProviderRegistry``."""
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None or refresh:
        reg = S2ProviderRegistry()
        reg.discover(cwd=cwd, include_custom_cli=True)
        _DEFAULT_REGISTRY = reg
    return _DEFAULT_REGISTRY


def list_s2_providers(*, cwd: Path | str | None = None) -> list[dict[str, Any]]:
    """Return JSON-serializable metadata for all discovered S2 providers."""
    registry = get_default_registry(cwd=cwd)
    return [
        {
            "provider_id": p.provider_id,
            "supported_modalities": sorted(p.supported_modalities),
            "marginal_subscription": bool(p.marginal_subscription),
            "priority": int(p.priority),
            "available": bool(p.is_available(cwd=cwd)),
        }
        for p in registry.list_providers(cwd=cwd)
    ]


def dispatch_s2(request: MultimodalS2Request) -> MultimodalS2Response:
    """Dispatch *request* through the default S2 provider registry."""
    registry = get_default_registry(cwd=request.repo_root)
    return registry.dispatch(request)
