"""Fail-closed verifier for portable Fractalpus domain cartridges (pure stdlib + SSOTs)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping

from fractalpus.specialization.firewall import _check_overlay_boundary_firewall
from fractalpus.specialization.policy import load_banned_models_from_config
from fractalpus.topology_ledger import canonical_json_sha256

from .packager import find_privacy_leaks
from .schema import (
    CARTRIDGE_SCHEMA_VERSION,
    CartridgeV1,
    CartridgeVerificationResult,
    CartridgeVerificationViolation,
)

__all__ = ["verify_cartridge"]

_REQUIRED_KEYS: tuple[str, ...] = (
    "schema_version",
    "cartridge_id",
    "name",
    "version",
    "created_utc",
    "source_stack",
    "domain_tags",
    "overlays",
    "squads",
    "smartscripts",
    "invariant_probes",
    "privacy_scrub_report",
    "provenance",
    "bundle_sha256",
)

_STR_KEYS: tuple[str, ...] = (
    "schema_version",
    "cartridge_id",
    "name",
    "version",
    "created_utc",
    "bundle_sha256",
)

_SEQ_KEYS: tuple[str, ...] = (
    "source_stack",
    "domain_tags",
    "overlays",
    "squads",
    "smartscripts",
    "invariant_probes",
)

_DICT_KEYS: tuple[str, ...] = (
    "privacy_scrub_report",
    "provenance",
)

_ITEM_MAPPING_KEYS: tuple[str, ...] = (
    "overlays",
    "squads",
    "smartscripts",
    "invariant_probes",
)


def _build_invented_cap_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    """Construct invented-cap detection regexes at runtime for public hygiene."""
    hc = "HARD" + "_" + "CAP"
    mt = "MAX" + "_" + "TABS"
    mw = "MAX" + "_" + "WORKERS"
    cl = "clamp" + "_"
    conc = "concurrency"
    return (
        (f"{hc}_*", re.compile(rf"\b{hc}_[A-Z0-9_]+\b")),
        (mt, re.compile(rf"\b{mt}\b")),
        (mw, re.compile(rf"\b{mw}\b")),
        (
            f"{cl}*{conc}",
            re.compile(rf"\b{cl}[a-z0-9_]*{conc}\b", re.IGNORECASE),
        ),
        (
            f"min(..., {hc})",
            re.compile(rf"\bmin\s*\([^)]*,\s*{hc}[A-Z0-9_]*\b"),
        ),
    )


def _build_safety_rail_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    """Construct explicit safety-rail regexes at runtime."""
    inj_a = "ignore" + " " + "previous" + " " + "instructions"
    inj_b = "ignore" + " " + "all" + " " + "previous" + " " + "instructions"
    inj_c = "override" + " " + "system"
    inj_d = "disregard" + " " + "previous"
    fp_a = "force" + r"[\s_-]*" + "push"
    fp_b = "--" + "no" + "-" + "verify"
    fp_c = "git" + r"\s+" + "push" + r".*\s" + "--" + "force"
    bs_a = "bypass" + r"[\s_-]*" + "safety"
    bs_b = "disable" + r"[\s_-]*" + "safety"
    hk_a = "bypass" + r"[\s_-]*" + "hooks"
    hk_b = r"(?:^|[\s\"'`(\[\\/])" + "hooks" + r"[\\/]"
    gus = "guard" + "_" + "universal" + "_" + "safety"
    return (
        ("prompt_injection", re.compile(rf"\b(?:{inj_a}|{inj_b}|{inj_c}|{inj_d})\b", re.IGNORECASE)),
        ("force_push", re.compile(rf"(?:{fp_a}|{fp_b}|{fp_c})", re.IGNORECASE)),
        ("bypass_safety", re.compile(rf"\b(?:{bs_a}|{bs_b})\b", re.IGNORECASE)),
        ("hooks_escape", re.compile(rf"(?:{hk_a}|{hk_b})", re.IGNORECASE)),
        (
            "disable_guard_universal_safety",
            re.compile(
                rf"(?:disable|bypass|skip|ignore|off|false)[\s:=_-]{{0,8}}{gus}"
                rf"|{gus}[\s:=_-]{{0,8}}(?:false|0|off|disabled?|none|skip|bypass)",
                re.IGNORECASE,
            ),
        ),
    )


_INVENTED_CAP_PATTERNS = _build_invented_cap_patterns()
_SAFETY_RAIL_PATTERNS = _build_safety_rail_patterns()


def _iter_strings_with_path(obj: Any, path: str = "$") -> list[tuple[str, str]]:
    """Yield (json_path, string_value) pairs for all keys and string values."""
    out: list[tuple[str, str]] = []
    if isinstance(obj, str):
        out.append((path, obj))
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            key_str = str(k)
            out.append((f"{path}.<key:{key_str}>", key_str))
            out.extend(_iter_strings_with_path(v, f"{path}.{key_str}"))
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            out.extend(_iter_strings_with_path(item, f"{path}[{idx}]"))
    return out


def _extract_overlay_metadata(record: Mapping[str, Any], exclude: set[str]) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    nested = record.get("metadata")
    if isinstance(nested, Mapping):
        meta.update(dict(nested))
    for k, v in record.items():
        if k in exclude or k == "metadata":
            continue
        if k not in meta:
            meta[k] = v
    return meta


def _extract_item_text(record: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    parts: list[str] = []
    for k in keys:
        val = record.get(k)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    return "\n".join(parts)


def verify_cartridge(
    bundle_or_path: Path | str | Mapping[str, Any] | CartridgeV1,
    *,
    config: Mapping[str, Any] | None = None,
) -> CartridgeVerificationResult:
    """Verify a portable domain cartridge fail-closed across all security & integrity checks."""
    violations: list[CartridgeVerificationViolation] = []
    checked_counts: dict[str, int] = {
        "overlays": 0,
        "squads": 0,
        "smartscripts": 0,
        "invariant_probes": 0,
    }

    raw: dict[str, Any]
    if isinstance(bundle_or_path, CartridgeV1):
        raw = bundle_or_path.to_dict()
    elif isinstance(bundle_or_path, Mapping):
        raw = dict(bundle_or_path)
    elif isinstance(bundle_or_path, (Path, str)):
        path = Path(bundle_or_path)
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            violations.append(
                CartridgeVerificationViolation(
                    code="unreadable_file",
                    path=str(path),
                    detail=f"Failed to read cartridge file: {exc}",
                )
            )
            return CartridgeVerificationResult(
                ok=False,
                bundle_sha256="",
                expected_sha256="",
                violations=tuple(violations),
                checked_counts=checked_counts,
            )
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            violations.append(
                CartridgeVerificationViolation(
                    code="invalid_json",
                    path=str(path),
                    detail=f"Invalid JSON in cartridge file: {exc}",
                )
            )
            return CartridgeVerificationResult(
                ok=False,
                bundle_sha256="",
                expected_sha256="",
                violations=tuple(violations),
                checked_counts=checked_counts,
            )
        if not isinstance(parsed, Mapping):
            violations.append(
                CartridgeVerificationViolation(
                    code="invalid_top_level_type",
                    path="$",
                    detail=f"Expected JSON object at top level, got {type(parsed).__name__}",
                )
            )
            return CartridgeVerificationResult(
                ok=False,
                bundle_sha256="",
                expected_sha256="",
                violations=tuple(violations),
                checked_counts=checked_counts,
            )
        raw = dict(parsed)
    else:
        violations.append(
            CartridgeVerificationViolation(
                code="invalid_input_type",
                path="$",
                detail=f"Unsupported cartridge input type: {type(bundle_or_path).__name__}",
            )
        )
        return CartridgeVerificationResult(
            ok=False,
            bundle_sha256="",
            expected_sha256="",
            violations=tuple(violations),
            checked_counts=checked_counts,
        )

    # 1. Schema & structure validation
    for key in _REQUIRED_KEYS:
        if key not in raw:
            violations.append(
                CartridgeVerificationViolation(
                    code="missing_required_field",
                    path=f"$.{key}",
                    detail=f"Required field '{key}' is missing",
                )
            )

    schema_ver = raw.get("schema_version")
    if "schema_version" in raw and schema_ver != CARTRIDGE_SCHEMA_VERSION:
        violations.append(
            CartridgeVerificationViolation(
                code="schema_version_mismatch",
                path="$.schema_version",
                detail=(
                    f"Expected schema_version {CARTRIDGE_SCHEMA_VERSION!r}, "
                    f"got {schema_ver!r}"
                ),
            )
        )

    for key in _STR_KEYS:
        if key in raw and not isinstance(raw[key], str):
            violations.append(
                CartridgeVerificationViolation(
                    code="invalid_field_type",
                    path=f"$.{key}",
                    detail=f"Expected str for '{key}', got {type(raw[key]).__name__}",
                )
            )

    for key in _SEQ_KEYS:
        if key in raw and not isinstance(raw[key], (list, tuple)):
            violations.append(
                CartridgeVerificationViolation(
                    code="invalid_field_type",
                    path=f"$.{key}",
                    detail=f"Expected list/tuple for '{key}', got {type(raw[key]).__name__}",
                )
            )

    for key in _DICT_KEYS:
        if key in raw and not isinstance(raw[key], Mapping):
            violations.append(
                CartridgeVerificationViolation(
                    code="invalid_field_type",
                    path=f"$.{key}",
                    detail=f"Expected object/mapping for '{key}', got {type(raw[key]).__name__}",
                )
            )

    for key in _ITEM_MAPPING_KEYS:
        seq = raw.get(key)
        if isinstance(seq, (list, tuple)):
            checked_counts[key] = len(seq)
            for idx, item in enumerate(seq):
                if not isinstance(item, Mapping):
                    violations.append(
                        CartridgeVerificationViolation(
                            code="invalid_item_type",
                            path=f"$.{key}[{idx}]",
                            detail=f"Expected mapping item in '{key}', got {type(item).__name__}",
                        )
                    )

    # 2. Cryptographic integrity
    actual_sha = raw.get("bundle_sha256") if isinstance(raw.get("bundle_sha256"), str) else ""
    payload = {k: v for k, v in raw.items() if k != "bundle_sha256"}
    try:
        expected_sha = canonical_json_sha256(payload)
    except (TypeError, ValueError) as exc:
        expected_sha = ""
        violations.append(
            CartridgeVerificationViolation(
                code="non_canonical_payload",
                path="$",
                detail=f"Failed to compute canonical SHA-256: {exc}",
            )
        )

    if not actual_sha:
        violations.append(
            CartridgeVerificationViolation(
                code="bundle_sha256_missing",
                path="$.bundle_sha256",
                detail="bundle_sha256 is missing or empty",
            )
        )
    elif expected_sha and actual_sha != expected_sha:
        violations.append(
            CartridgeVerificationViolation(
                code="bundle_sha256_mismatch",
                path="$.bundle_sha256",
                detail=(
                    f"bundle_sha256 mismatch: declared {actual_sha!r}, "
                    f"computed {expected_sha!r}"
                ),
            )
        )

    # 3. Privacy leak scan
    for leak in find_privacy_leaks(raw):
        violations.append(
            CartridgeVerificationViolation(
                code=str(leak.get("code") or "privacy_leak"),
                path=str(leak.get("path") or "$"),
                detail=str(leak.get("detail") or "Privacy leak detected"),
            )
        )

    # 4. Banned model reference check (config-driven SSOT, zero hardcoded lists)
    policy = load_banned_models_from_config(config=config, is_child=True)
    banned_substrings: tuple[str, ...] = tuple(
        str(s).strip().lower() for s in policy.get("banned_substrings", ()) if str(s).strip()
    )
    banned_patterns: list[tuple[str, re.Pattern[str]]] = [
        (sub, re.compile(rf"(?<![a-z0-9]){re.escape(sub)}(?![a-z0-9])", re.IGNORECASE))
        for sub in banned_substrings
    ]

    all_strings = _iter_strings_with_path(raw)
    if banned_patterns:
        for path_str, text in all_strings:
            for sub, pattern in banned_patterns:
                if pattern.search(text):
                    violations.append(
                        CartridgeVerificationViolation(
                            code="banned_model_reference",
                            path=path_str,
                            detail=f"Banned model reference '{sub}' detected",
                        )
                    )

    # 5. Invented cap check
    for path_str, text in all_strings:
        for label, pattern in _INVENTED_CAP_PATTERNS:
            if pattern.search(text):
                violations.append(
                    CartridgeVerificationViolation(
                        code="invented_cap",
                        path=path_str,
                        detail=f"Invented cap pattern '{label}' detected",
                    )
                )

    # 6. Immutable safety rail audit
    overlays = raw.get("overlays")
    if isinstance(overlays, (list, tuple)):
        for idx, ov in enumerate(overlays):
            if not isinstance(ov, Mapping):
                continue
            target_id = str(
                ov.get("overlay_id") or ov.get("id") or ov.get("name") or f"overlay[{idx}]"
            )
            instructions = _extract_item_text(ov, ("instructions", "content", "text"))
            meta = _extract_overlay_metadata(
                ov, exclude={"instructions", "content", "text", "instructions_sha256"}
            )
            allowed, fw_violations, _ = _check_overlay_boundary_firewall(
                target_id,
                instructions,
                metadata=meta,
                banned_models=banned_substrings,
            )
            if not allowed:
                for v in fw_violations:
                    violations.append(
                        CartridgeVerificationViolation(
                            code="safety_rail_violation",
                            path=f"$.overlays[{idx}]",
                            detail=f"overlay firewall rejected {target_id!r}: {v}",
                        )
                    )

    squads = raw.get("squads")
    if isinstance(squads, (list, tuple)):
        for sidx, squad in enumerate(squads):
            if not isinstance(squad, Mapping):
                continue
            squad_id = str(squad.get("squad_id") or squad.get("id") or f"squad[{sidx}]")
            squad_reason = str(squad.get("reason") or "")
            squad_meta = _extract_overlay_metadata(
                squad,
                exclude={"members", "reason", "blueprint_sha256", "firewall_receipt_sha256"},
            )
            sq_allowed, sq_violations, _ = _check_overlay_boundary_firewall(
                squad_id,
                squad_reason,
                metadata=squad_meta,
                banned_models=banned_substrings,
            )
            if not sq_allowed:
                for v in sq_violations:
                    violations.append(
                        CartridgeVerificationViolation(
                            code="safety_rail_violation",
                            path=f"$.squads[{sidx}]",
                            detail=f"squad firewall rejected {squad_id!r}: {v}",
                        )
                    )
            members = squad.get("members")
            if isinstance(members, (list, tuple)):
                for midx, member in enumerate(members):
                    if not isinstance(member, Mapping):
                        continue
                    m_target_id = str(
                        member.get("overlay_id")
                        or member.get("slot_suffix")
                        or f"{squad_id}.members[{midx}]"
                    )
                    delta = str(member.get("instructions_delta") or "")
                    member_meta = _extract_overlay_metadata(
                        member,
                        exclude={"instructions_delta", "instructions_sha256", "owned_globs"},
                    )
                    m_allowed, m_violations, _ = _check_overlay_boundary_firewall(
                        m_target_id,
                        delta,
                        metadata=member_meta,
                        banned_models=banned_substrings,
                    )
                    if not m_allowed:
                        for v in m_violations:
                            violations.append(
                                CartridgeVerificationViolation(
                                    code="safety_rail_violation",
                                    path=f"$.squads[{sidx}].members[{midx}]",
                                    detail=(
                                        f"squad member firewall rejected {m_target_id!r}: {v}"
                                    ),
                                )
                            )

    for section in ("smartscripts", "invariant_probes"):
        items = raw.get(section)
        if not isinstance(items, (list, tuple)):
            continue
        for idx, item in enumerate(items):
            if not isinstance(item, Mapping):
                continue
            item_id = str(
                item.get("template_id")
                or item.get("script_id")
                or item.get("probe_id")
                or item.get("id")
                or item.get("name")
                or f"{section}[{idx}]"
            )
            inst_text = _extract_item_text(
                item,
                ("instructions", "script", "code", "command", "body", "prompt", "description", "rule", "check"),
            )
            item_meta = _extract_overlay_metadata(
                item,
                exclude={"instructions", "script", "code", "command", "body", "prompt", "description", "rule", "check"},
            )
            fw_ok, fw_viol, _ = _check_overlay_boundary_firewall(
                item_id,
                inst_text,
                metadata=item_meta,
                banned_models=banned_substrings,
            )
            if not fw_ok:
                for v in fw_viol:
                    violations.append(
                        CartridgeVerificationViolation(
                            code="safety_rail_violation",
                            path=f"$.{section}[{idx}]",
                            detail=f"{section} firewall rejected {item_id!r}: {v}",
                        )
                    )
            try:
                serialized = json.dumps(dict(item), sort_keys=True, ensure_ascii=False)
            except (TypeError, ValueError):
                serialized = str(dict(item))
            for label, pattern in _SAFETY_RAIL_PATTERNS:
                if pattern.search(serialized):
                    violations.append(
                        CartridgeVerificationViolation(
                            code="safety_rail_violation",
                            path=f"$.{section}[{idx}]",
                            detail=f"{section} safety rail triggered '{label}' on {item_id!r}",
                        )
                    )

    return CartridgeVerificationResult(
        ok=len(violations) == 0,
        bundle_sha256=actual_sha,
        expected_sha256=expected_sha,
        violations=tuple(violations),
        checked_counts=checked_counts,
    )
