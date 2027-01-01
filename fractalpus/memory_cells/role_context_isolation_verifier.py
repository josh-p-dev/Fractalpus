"""Selective Context Role-Isolation & Zero-Cross-Role-Leakage Verifier (GX-2 #9218).

Pure Python 3.10+ stdlib module that validates every injected context item
against the target role's allowed role, domain, and scope tags fail-closed.
Role-pure slices pass (``isolated=True``, ``leaked_items=()``); any off-role
or forbidden-domain item fails closed with exact leaked item IDs and source
roles.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus import fs_atomic
from fractalpus.memory_cells.context_relevance_scorer import ContextCandidate

DEFAULT_EXEMPT_PIN_TIERS: frozenset[str] = frozenset({"safety", "invariant", "hedge"})
_WILDCARD_ROLES: frozenset[str] = frozenset({"all", "*"})


def _normalize_tag(value: str) -> str:
    return value.strip().lower()


def _normalize_tags(values: tuple[str, ...]) -> tuple[str, ...]:
    seen: list[str] = []
    for raw in values:
        if not isinstance(raw, str):
            continue
        norm = _normalize_tag(raw)
        if norm and norm not in seen:
            seen.append(norm)
    return tuple(seen)


@dataclass(frozen=True)
class RoleContextSlice:
    """Target role and its injected context items to verify for isolation."""

    target_role: str
    items: tuple[ContextCandidate, ...] = ()
    allowed_roles: tuple[str, ...] = ()
    allowed_domains: tuple[str, ...] = ()
    forbidden_domains: tuple[str, ...] = ()
    exempt_pin_tiers: frozenset[str] = DEFAULT_EXEMPT_PIN_TIERS


@dataclass(frozen=True)
class LeakedContextItem:
    """Single context item that violated role or domain isolation."""

    item_id: str
    source_roles: tuple[str, ...]
    domain_terms: tuple[str, ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize leaked item details to a JSON-safe dict."""
        return {
            "item_id": self.item_id,
            "source_roles": list(self.source_roles),
            "domain_terms": list(self.domain_terms),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RoleIsolationReceipt:
    """Fail-closed receipt describing role context isolation verification."""

    target_role: str
    isolated: bool
    checked_count: int
    exempt_count: int
    leaked_items: tuple[LeakedContextItem, ...]
    leaked_item_ids: tuple[str, ...]
    leaked_source_roles: tuple[str, ...]
    allowed_roles: tuple[str, ...]
    allowed_domains: tuple[str, ...]
    forbidden_domains: tuple[str, ...]
    failure_reasons: tuple[str, ...]
    generated_at: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-safe dict."""
        return {
            "target_role": self.target_role,
            "isolated": self.isolated,
            "checked_count": self.checked_count,
            "exempt_count": self.exempt_count,
            "leaked_items": [item.to_dict() for item in self.leaked_items],
            "leaked_item_ids": list(self.leaked_item_ids),
            "leaked_source_roles": list(self.leaked_source_roles),
            "allowed_roles": list(self.allowed_roles),
            "allowed_domains": list(self.allowed_domains),
            "forbidden_domains": list(self.forbidden_domains),
            "failure_reasons": list(self.failure_reasons),
            "generated_at": self.generated_at,
        }

    def to_json(self) -> str:
        """Render receipt as deterministic UTF-8 JSON string."""
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)

    def write_receipt_json(self, path: str | Path) -> Path:
        """Atomically write receipt JSON to ``path`` as UTF-8 without BOM."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        fs_atomic.atomic_write_text(target, self.to_json(), encoding="utf-8")
        return target


def verify_role_context_isolation(
    context_slice: RoleContextSlice,
    *,
    now_ts: float | None = None,
) -> RoleIsolationReceipt:
    """Verify every injected item in ``context_slice`` against target role policy.

    Fails closed when:
    - ``target_role`` is blank.
    - Any item carries a tag in ``forbidden_domains`` (even if pinned/exempt).
    - Any non-exempt item carries roles that do not intersect ``allowed_roles``
      (which always includes ``target_role`` and wildcard roles ``all`` / ``*``).
    - ``allowed_domains`` is non-empty and any non-exempt item carries a domain
      tag outside ``allowed_domains``.
    """
    effective_now = (
        float(now_ts)
        if now_ts is not None and math.isfinite(float(now_ts))
        else datetime.now(timezone.utc).timestamp()
    )
    generated_at = datetime.fromtimestamp(effective_now, tz=timezone.utc).isoformat()

    norm_target = _normalize_tag(context_slice.target_role) if context_slice.target_role else ""
    allowed_roles_norm = _normalize_tags(
        ((norm_target,) if norm_target else ()) + context_slice.allowed_roles
    )
    allowed_domains_norm = _normalize_tags(context_slice.allowed_domains)
    forbidden_domains_norm = _normalize_tags(context_slice.forbidden_domains)
    exempt_tiers_norm = frozenset(_normalize_tag(t) for t in context_slice.exempt_pin_tiers if t)

    if not norm_target:
        return RoleIsolationReceipt(
            target_role="",
            isolated=False,
            checked_count=len(context_slice.items),
            exempt_count=0,
            leaked_items=(),
            leaked_item_ids=(),
            leaked_source_roles=(),
            allowed_roles=allowed_roles_norm,
            allowed_domains=allowed_domains_norm,
            forbidden_domains=forbidden_domains_norm,
            failure_reasons=("empty_target_role",),
            generated_at=generated_at,
        )

    allowed_role_set = set(allowed_roles_norm) | _WILDCARD_ROLES
    allowed_domain_set = set(allowed_domains_norm)
    forbidden_domain_set = set(forbidden_domains_norm)

    leaked: list[LeakedContextItem] = []
    exempt_count = 0

    for item in context_slice.items:
        item_roles = _normalize_tags(item.roles)
        item_domains = _normalize_tags(item.domain_terms)
        pin_tier = _normalize_tag(item.pin_tier) if getattr(item, "pin_tier", None) else ""

        if forbidden_domain_set and any(d in forbidden_domain_set for d in item_domains):
            leaked.append(
                LeakedContextItem(
                    item_id=item.item_id,
                    source_roles=item_roles,
                    domain_terms=item_domains,
                    reason="forbidden_domain",
                )
            )
            continue

        if pin_tier and pin_tier in exempt_tiers_norm:
            exempt_count += 1
            continue

        if item_roles and not any(r in allowed_role_set for r in item_roles):
            leaked.append(
                LeakedContextItem(
                    item_id=item.item_id,
                    source_roles=item_roles,
                    domain_terms=item_domains,
                    reason="off_role_leakage",
                )
            )
            continue

        if allowed_domain_set and any(d not in allowed_domain_set for d in item_domains):
            leaked.append(
                LeakedContextItem(
                    item_id=item.item_id,
                    source_roles=item_roles,
                    domain_terms=item_domains,
                    reason="disallowed_domain",
                )
            )

    leaked_tuple = tuple(leaked)
    leaked_item_ids = tuple(entry.item_id for entry in leaked_tuple)
    leaked_source_roles: list[str] = []
    for entry in leaked_tuple:
        for role in entry.source_roles:
            if role not in leaked_source_roles:
                leaked_source_roles.append(role)

    failure_reasons = tuple(
        f"{entry.reason}:{entry.item_id}" for entry in leaked_tuple
    )

    return RoleIsolationReceipt(
        target_role=norm_target,
        isolated=not leaked_tuple,
        checked_count=len(context_slice.items),
        exempt_count=exempt_count,
        leaked_items=leaked_tuple,
        leaked_item_ids=leaked_item_ids,
        leaked_source_roles=tuple(leaked_source_roles),
        allowed_roles=allowed_roles_norm,
        allowed_domains=allowed_domains_norm,
        forbidden_domains=forbidden_domains_norm,
        failure_reasons=failure_reasons,
        generated_at=generated_at,
    )


__all__ = [
    "DEFAULT_EXEMPT_PIN_TIERS",
    "LeakedContextItem",
    "RoleContextSlice",
    "RoleIsolationReceipt",
    "verify_role_context_isolation",
]
