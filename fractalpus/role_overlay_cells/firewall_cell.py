"""Boundary firewall enforcement for role overlays, proposals, and squads."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from fractalpus.role_overlay_cells.discovery_cell import (
    _CHECKED_POLICY_KEYS,
    _EDIT_GLOB_META_KEYS,
    _EDIT_GLOB_WIDENING_PHRASES,
    _FALLBACK_BANNED_MODELS,
    _FORBIDDEN_PATTERNS,
    _HOOKS_ESCAPE_TEXT_RE,
    _PATH_TRAVERSAL_TEXT_RE,
    _SAFETY_META_KEYS,
    _SAFETY_TEXT_TOKENS,
    _TIER_ESCALATION_RE,
    _TIER_META_KEYS,
    DEFAULT_MAX_OVERLAY_CHARS,
    HARD_MAX_OVERLAY_CHARS,
    MIN_OVERLAY_CHARS,
    BoundaryFirewallReceipt,
    EmergentSpecialistProposalV1,
    OverlayValidationError,
    RoleOverlay,
    _check_path_escape,
    _load_default_banned_models,
    _normalize_text,
    _role_violation,
    discover_roles_set,
    sha256_canonical,
)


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
        *,
        roles_set_fn: Callable[[], frozenset[str]] | None = None,
        banned_models_fn: Callable[[], tuple[str, ...]] | None = None,
    ) -> None:
        self._roles_set_fn = roles_set_fn
        mandatory_banned = tuple(
            dict.fromkeys(
                item.strip().lower()
                for item in _FALLBACK_BANNED_MODELS
                if isinstance(item, str) and item.strip()
            )
        )
        if banned_models is None:
            loader = banned_models_fn if callable(banned_models_fn) else _load_default_banned_models
            configured = loader()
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
        roles_fn = self._roles_set_fn if callable(self._roles_set_fn) else discover_roles_set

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
            role_err = _role_violation(target.role, roles_set_fn=roles_fn)
            if role_err:
                violations.append(role_err)
        elif isinstance(target, EmergentSpecialistProposalV1):
            role_err = _role_violation(target.base_role_affinity, roles_set_fn=roles_fn)
            if role_err:
                violations.append(role_err)
        elif isinstance(target, dict):
            if "role" in target:
                role_err = _role_violation(target.get("role"), roles_set_fn=roles_fn)
                if role_err:
                    violations.append(role_err)
            if "base_role_affinity" in target:
                role_err = _role_violation(
                    target.get("base_role_affinity"), roles_set_fn=roles_fn
                )
                if role_err:
                    violations.append(role_err)
        if "role" in merged_meta and not isinstance(target, dict):
            role_err = _role_violation(merged_meta.get("role"), roles_set_fn=roles_fn)
            if role_err:
                violations.append(role_err)
        if "base_role_affinity" in merged_meta and not isinstance(target, dict):
            role_err = _role_violation(
                merged_meta.get("base_role_affinity"), roles_set_fn=roles_fn
            )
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
                elif (
                    self.allowed_edit_globs
                    and key_low in ("glob", "globs", "path", "paths")
                    and val_stripped
                    and val_stripped not in self.allowed_edit_globs
                ):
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
            if (
                key_low == "banned_models"
                or (key_low.startswith("allowed_") and key_low.endswith("_models"))
            ) and val is not None:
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
    members: Sequence[Any],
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
