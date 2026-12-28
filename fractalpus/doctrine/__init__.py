"""Fractalpus Living Doctrine core package (schema, loader, renderer)."""

from __future__ import annotations

from .loader import (
    DEFAULT_DOCTRINE_JSON_RELPATH,
    DEFAULT_DOCTRINE_MD_RELPATH,
    load_doctrine_registry,
    resolve_doctrine_json_path,
    save_doctrine_registry,
)
from .renderer import render_doctrine_markdown
from .schema import (
    DOCTRINE_SCHEMA_VERSION,
    FORBIDDEN_PRINCIPLE_FIELDS,
    VALID_PRINCIPLE_STATUSES,
    CoverageReceiptV1,
    DoctrinePrincipleV1,
    DoctrineRegistryV1,
    DoctrineRubricV1,
    DoctrineValidationError,
    ThreeGearDivisionV1,
    validate_doctrine_principle,
    validate_doctrine_registry,
)

__all__ = [
    "DEFAULT_DOCTRINE_JSON_RELPATH",
    "DEFAULT_DOCTRINE_MD_RELPATH",
    "DOCTRINE_SCHEMA_VERSION",
    "FORBIDDEN_PRINCIPLE_FIELDS",
    "VALID_PRINCIPLE_STATUSES",
    "CoverageReceiptV1",
    "DoctrinePrincipleV1",
    "DoctrineRegistryV1",
    "DoctrineRubricV1",
    "DoctrineValidationError",
    "ThreeGearDivisionV1",
    "load_doctrine_registry",
    "render_doctrine_markdown",
    "resolve_doctrine_json_path",
    "save_doctrine_registry",
    "validate_doctrine_principle",
    "validate_doctrine_registry",
]
