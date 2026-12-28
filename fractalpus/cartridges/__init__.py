"""Portable domain cartridges for Fractalpus.

Pure Python 3.10+ stdlib namespace with lazy ``__getattr__`` exports so
``import fractalpus.cartridges`` triggers zero eager submodule imports.
"""

# ruff: noqa: F401
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import composer, genius_capsule, packager, schema, verifier
    from .composer import compose_cartridges, import_cartridge, list_cartridges
    from .genius_capsule import (
        GENIUS_CAPSULE_FILE_SUFFIX,
        GENIUS_CAPSULE_SCHEMA_VERSION,
        GeniusCapsuleReport,
        GeniusCapsuleV1,
        export_genius_capsule,
        import_genius_capsule,
    )
    from .packager import (
        attach_cartridge_merkle_proofs,
        export_cartridge,
        find_privacy_leaks,
        scrub_structure,
        scrub_text,
        sign_cartridge,
    )
    from .schema import (
        CARTRIDGE_FILE_SUFFIX,
        CARTRIDGE_MERKLE_SECTIONS,
        CARTRIDGE_SCHEMA_VERSION,
        CartridgeImportReport,
        CartridgeV1,
        CartridgeVerificationResult,
        CartridgeVerificationViolation,
        PrivacyScrubReport,
    )
    from .verifier import replay_ast_witnesses, verify_cartridge

_SUBMODULES = frozenset(
    {
        "composer",
        "genius_capsule",
        "packager",
        "schema",
        "verifier",
    }
)

_EXPORT_MAP: dict[str, str] = {
    # composer
    "compose_cartridges": "composer",
    "import_cartridge": "composer",
    "list_cartridges": "composer",
    # genius_capsule
    "GENIUS_CAPSULE_FILE_SUFFIX": "genius_capsule",
    "GENIUS_CAPSULE_SCHEMA_VERSION": "genius_capsule",
    "GeniusCapsuleReport": "genius_capsule",
    "GeniusCapsuleV1": "genius_capsule",
    "export_genius_capsule": "genius_capsule",
    "import_genius_capsule": "genius_capsule",
    # packager
    "attach_cartridge_merkle_proofs": "packager",
    "export_cartridge": "packager",
    "find_privacy_leaks": "packager",
    "scrub_structure": "packager",
    "scrub_text": "packager",
    "sign_cartridge": "packager",
    # schema
    "CARTRIDGE_FILE_SUFFIX": "schema",
    "CARTRIDGE_MERKLE_SECTIONS": "schema",
    "CARTRIDGE_SCHEMA_VERSION": "schema",
    "CartridgeImportReport": "schema",
    "CartridgeV1": "schema",
    "CartridgeVerificationResult": "schema",
    "CartridgeVerificationViolation": "schema",
    "PrivacyScrubReport": "schema",
    # verifier
    "replay_ast_witnesses": "verifier",
    "verify_cartridge": "verifier",
}

__all__ = sorted(_EXPORT_MAP.keys())


def __getattr__(name: str) -> Any:
    if name in _SUBMODULES:
        return importlib.import_module(f"{__name__}.{name}")
    mod_name = _EXPORT_MAP.get(name)
    if mod_name is not None:
        mod = importlib.import_module(f"{__name__}.{mod_name}")
        return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(__all__))
