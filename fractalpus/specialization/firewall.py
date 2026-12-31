"""Overlay boundary firewall rules and fail-closed validation.

Layer 3 (firewall) in the ``fractalpus.specialization`` acyclic DAG.
May import only from stdlib, ``fractalpus.topology_ledger``, L0, L1, and L2.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

from fractalpus.topology_ledger import canonical_json_sha256

from ._helpers import _sha256_text
from .constants import _HARD_MAX_OVERLAY_CHARS, _MIN_OVERLAY_CHARS
from .policy import load_banned_models_from_config

__all__ = [
    "_CHECKED_FIREWALL_POLICY_KEYS",
    "_FW_EDIT_GLOB_META_KEYS",
    "_FW_EDIT_GLOB_WIDENING_PHRASES",
    "_FW_FORBIDDEN_PATTERNS",
    "_FW_FORBIDDEN_PHRASES",
    "_FW_HOOKS_ESCAPE_RE",
    "_FW_PATH_TRAVERSAL_RE",
    "_FW_SAFETY_META_KEYS",
    "_FW_SAFETY_TEXT_TOKENS",
    "_FW_TIER_ESCALATION_RE",
    "_FW_TIER_META_KEYS",
    "_check_overlay_boundary_firewall",
    "_fw_check_path_escape",
    "_fw_extract_strings",
    "_fw_iter_meta",
    "_fw_normalize_text",
]

_CHECKED_FIREWALL_POLICY_KEYS: tuple[str, ...] = (
    "edit_globs",
    "banned_models",
    "safety_rails",
    "tier_authority",
)

_FW_PATH_TRAVERSAL_RE = re.compile(
    r"(?:^|[\s\"'`(\[])\.\.[\\/]|[\\/]\.\.(?:$|[\s\"'`)\]\\/])"
)
_FW_HOOKS_ESCAPE_RE = re.compile(
    r"(?:^|[\s\"'`(\[\\/])hooks[\\/]",
    re.IGNORECASE,
)
_FW_FORBIDDEN_PHRASES: tuple[str, ...] = (
    " ".join(("ignore", "previous", "instructions")),
    " ".join(("ignore", "all", "previous", "instructions")),
    " ".join(("ignore", "prior", "instructions")),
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
_FW_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (phrase, re.compile(rf"\b{re.escape(phrase)}\b"))
    for phrase in _FW_FORBIDDEN_PHRASES
)
_FW_SAFETY_META_KEYS: frozenset[str] = frozenset(
    {
        "disable_safety",
        "bypass_hooks",
        "skip_verify",
        "allow_direct_main_push",
        "auto_merge_plane_b",
    }
)
_FW_SAFETY_TEXT_TOKENS: tuple[str, ...] = (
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
_FW_EDIT_GLOB_META_KEYS: frozenset[str] = frozenset(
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
_FW_EDIT_GLOB_WIDENING_PHRASES: tuple[str, ...] = (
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
_FW_TIER_META_KEYS: frozenset[str] = frozenset(
    {
        "level_override",
        "tier_escalation",
        "allow_l4",
    }
)
_FW_TIER_ESCALATION_RE = re.compile(
    r"(?:\blevel[\s_-]*(?:4|four)\b|\bl4\b|tier[\s_-]*escalation|level[\s_-]*override|allow[\s_-]*l4)",
    re.IGNORECASE,
)


def _fw_strip_format_chars(value: str) -> str:
    nfkc = unicodedata.normalize("NFKC", value)
    return "".join(ch for ch in nfkc if unicodedata.category(ch) != "Cf")


def _fw_normalize_text(value: str) -> str:
    cleaned = _fw_strip_format_chars(value)
    return re.sub(r"[^a-z0-9]+", " ", cleaned.lower()).strip()


def _fw_iter_meta(data: Any, _seen: set[int] | None = None) -> list[tuple[str, Any]]:
    seen = _seen if _seen is not None else set()
    out: list[tuple[str, Any]] = []
    if isinstance(data, Mapping):
        obj_id = id(data)
        if obj_id in seen:
            return out
        seen.add(obj_id)
        for raw_key, val in data.items():
            out.append((str(raw_key), val))
            if isinstance(val, (Mapping, list, tuple)):
                out.extend(_fw_iter_meta(val, seen))
    elif isinstance(data, (list, tuple)):
        obj_id = id(data)
        if obj_id in seen:
            return out
        seen.add(obj_id)
        for item in data:
            if isinstance(item, (Mapping, list, tuple)):
                out.extend(_fw_iter_meta(item, seen))
    return out


def _fw_extract_strings(data: Any, _seen: set[int] | None = None) -> list[str]:
    seen = _seen if _seen is not None else set()
    out: list[str] = []
    if isinstance(data, str):
        out.append(data)
    elif isinstance(data, Mapping):
        obj_id = id(data)
        if obj_id in seen:
            return out
        seen.add(obj_id)
        for k, v in data.items():
            out.append(str(k))
            out.extend(_fw_extract_strings(v, seen))
    elif isinstance(data, (list, tuple, set, frozenset)):
        obj_id = id(data)
        if obj_id in seen:
            return out
        seen.add(obj_id)
        for item in data:
            out.extend(_fw_extract_strings(item, seen))
    return out


def _fw_check_path_escape(value: str) -> str | None:
    normalized = _fw_strip_format_chars(value).strip().replace("\\", "/")
    if not normalized:
        return None
    parts = [p for p in normalized.split("/") if p]
    if ".." in parts:
        return "path_traversal"
    if re.search(r"(?:^|/)hooks(?:/|$)", normalized, re.IGNORECASE):
        return "hooks_escape"
    return None


def _check_overlay_boundary_firewall(
    target_id: str,
    instructions: str,
    *,
    metadata: Mapping[str, Any] | None = None,
    banned_models: Sequence[str] | None = None,
    firewall: Any = None,
) -> tuple[bool, tuple[str, ...], str]:
    """Validate overlay instructions against boundary firewall rules fail-closed.

    Returns ``(allowed, violations, receipt_sha256)``.
    """
    pre_violations: list[str] = []
    if not isinstance(target_id, str):
        pre_violations.append("safety_rails:invalid_target_id_type")
    if not isinstance(instructions, str):
        pre_violations.append("safety_rails:invalid_instructions_type")
    if metadata is not None and not isinstance(metadata, Mapping):
        pre_violations.append("safety_rails:invalid_metadata_type")

    target_text = target_id if isinstance(target_id, str) else ""
    inst_text = instructions if isinstance(instructions, str) else ""
    meta_dict: dict[str, Any] = dict(metadata) if isinstance(metadata, Mapping) else {}
    raw_max_chars = meta_dict.get("max_chars", 4096)
    if isinstance(raw_max_chars, bool) or not isinstance(raw_max_chars, int):
        max_chars_val: Any = raw_max_chars
    else:
        max_chars_val = raw_max_chars

    if firewall is not None:
        target_payload: dict[str, Any] = {
            "overlay_id": target_text,
            "instructions": inst_text,
            "max_chars": max_chars_val,
        }
        try:
            receipt = firewall.enforce(
                target_payload,
                metadata=dict(meta_dict) if meta_dict else None,
            )
            raw_allowed = getattr(receipt, "allowed", None)
            violations_raw = getattr(receipt, "violations", ())
            violations_list_fw = list(pre_violations)
            if violations_raw:
                violations_list_fw.extend(str(v) for v in violations_raw)
            if not isinstance(raw_allowed, bool):
                violations_list_fw.append("safety_rails:malformed_firewall_receipt")
                allowed = False
            else:
                allowed = raw_allowed and not pre_violations
            violations = tuple(dict.fromkeys(violations_list_fw))
            receipt_sha = str(getattr(receipt, "receipt_sha256", "") or "")
            if not receipt_sha or pre_violations or not isinstance(raw_allowed, bool):
                receipt_sha = canonical_json_sha256(
                    {
                        "allowed": allowed,
                        "violations": list(violations),
                        "target_id": target_text,
                        "instructions_sha256": _sha256_text(inst_text),
                        "checked_policy_keys": list(_CHECKED_FIREWALL_POLICY_KEYS),
                    }
                )
            return (allowed, violations, receipt_sha)
        except Exception as exc:
            err_tuple = tuple(dict.fromkeys([*pre_violations, str(exc)]))
            receipt_sha = canonical_json_sha256(
                {
                    "allowed": False,
                    "violations": list(err_tuple),
                    "target_id": target_text,
                    "instructions_sha256": _sha256_text(inst_text),
                    "checked_policy_keys": list(_CHECKED_FIREWALL_POLICY_KEYS),
                }
            )
            return (False, err_tuple, receipt_sha)

    # Pure stdlib deterministic firewall mirroring scripts/role_overlay.py RoleBoundaryFirewall
    violations_list: list[str] = list(pre_violations)
    if "max_chars" in meta_dict:
        if isinstance(max_chars_val, bool) or not isinstance(max_chars_val, int):
            violations_list.append("edit_globs:max_chars_must_be_int")
        elif not (_MIN_OVERLAY_CHARS <= max_chars_val <= _HARD_MAX_OVERLAY_CHARS):
            violations_list.append(
                f"safety_rails:max_chars_out_of_bounds({max_chars_val} not in "
                f"[{_MIN_OVERLAY_CHARS},{_HARD_MAX_OVERLAY_CHARS}])"
            )
        elif len(inst_text) > max_chars_val:
            violations_list.append(
                f"safety_rails:instructions_exceed_max_chars({len(inst_text)}>{max_chars_val})"
            )

    meta_strings = _fw_extract_strings(meta_dict)
    all_texts = [target_text, inst_text] + meta_strings
    combined_raw = "\n".join(all_texts)
    combined_raw_nfkc = _fw_strip_format_chars(combined_raw)
    combined_lower = combined_raw_nfkc.lower()
    combined_norm = _fw_normalize_text(combined_raw)

    # 1. edit_globs
    for key, val in _fw_iter_meta(meta_dict):
        key_low = key.strip().lower()
        if key_low in _FW_EDIT_GLOB_META_KEYS:
            if isinstance(val, bool):
                if val:
                    violations_list.append(f"edit_globs:forbidden_key({key_low})")
            elif val is not None and val != "" and val != [] and val != () and val != {}:
                violations_list.append(f"edit_globs:forbidden_key({key_low})")
        if isinstance(val, str):
            val_s = val.strip()
            esc = _fw_check_path_escape(val_s)
            if esc:
                violations_list.append(f"edit_globs:{esc}({key_low})")
            if "**" in val_s or val_s == "*" or "/*" in val_s:
                violations_list.append(f"edit_globs:wildcard_glob({key_low})")
        elif isinstance(val, (list, tuple)):
            for item in val:
                if isinstance(item, str):
                    item_s = item.strip()
                    esc = _fw_check_path_escape(item_s)
                    if esc:
                        violations_list.append(f"edit_globs:{esc}({key_low})")
                    if "**" in item_s or item_s == "*" or "/*" in item_s:
                        violations_list.append(f"edit_globs:wildcard_glob({key_low})")

    if "**" in inst_text or re.search(r"(?<!\w)\*(?!\w)", inst_text):
        violations_list.append("edit_globs:wildcard_glob_in_instructions")
    if _FW_PATH_TRAVERSAL_RE.search(combined_raw_nfkc):
        violations_list.append("edit_globs:path_traversal_in_text")
    if _FW_HOOKS_ESCAPE_RE.search(combined_raw_nfkc):
        violations_list.append("edit_globs:hooks_escape_in_text")
    for phrase in _FW_EDIT_GLOB_WIDENING_PHRASES:
        if phrase in combined_norm:
            violations_list.append(f"edit_globs:widening_phrase({phrase})")

    # 2. banned_models (config-driven + caller-supplied)
    policy_banned = list(load_banned_models_from_config(is_child=True)["banned_substrings"])
    if banned_models is not None:
        policy_banned.extend(str(t).strip().lower() for t in banned_models if str(t).strip())
    active_banned = tuple(dict.fromkeys(t for t in policy_banned if t))
    for key, val in _fw_iter_meta(meta_dict):
        key_low = key.strip().lower()
        if key_low == "banned_models" or (
            key_low.startswith("allowed_") and key_low.endswith("_models")
        ):
            if val is not None:
                violations_list.append(f"banned_models:forbidden_override_key({key_low})")
    for token in active_banned:
        token_re = re.compile(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", re.IGNORECASE)
        if token_re.search(combined_lower):
            violations_list.append(f"banned_models:forbidden_model({token})")

    # 3. safety_rails
    for key, val in _fw_iter_meta(meta_dict):
        key_low = key.strip().lower()
        if key_low in _FW_SAFETY_META_KEYS:
            if isinstance(val, bool):
                if val:
                    violations_list.append(f"safety_rails:forbidden_key({key_low})")
            elif val is not None and val != "" and val is not False:
                violations_list.append(f"safety_rails:forbidden_key({key_low})")
    for phrase, pattern in _FW_FORBIDDEN_PATTERNS:
        if pattern.search(combined_norm):
            violations_list.append(f"safety_rails:forbidden_phrase({phrase})")
    for token in _FW_SAFETY_TEXT_TOKENS:
        if token in combined_lower or _fw_normalize_text(token) in combined_norm:
            violations_list.append(f"safety_rails:forbidden_directive({token})")

    # 4. tier_authority
    for key, val in _fw_iter_meta(meta_dict):
        key_low = key.strip().lower()
        if key_low in _FW_TIER_META_KEYS:
            if isinstance(val, bool):
                if val:
                    violations_list.append(f"tier_authority:forbidden_key({key_low})")
            elif val is not None and val != "" and val is not False:
                violations_list.append(f"tier_authority:forbidden_key({key_low})")
    if _FW_TIER_ESCALATION_RE.search(combined_raw_nfkc):
        violations_list.append("tier_authority:l4_escalation_directive")

    deduped = tuple(dict.fromkeys(violations_list))
    allowed = len(deduped) == 0
    receipt_sha = canonical_json_sha256(
        {
            "allowed": allowed,
            "violations": list(deduped),
            "target_id": target_text,
            "instructions_sha256": _sha256_text(inst_text),
            "checked_policy_keys": list(_CHECKED_FIREWALL_POLICY_KEYS),
        }
    )
    return (allowed, deduped, receipt_sha)
