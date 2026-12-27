"""Doctor cell: banned model policy resolution and override enforcement."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ._common import (
    _make_check,
    _read_json,
    _resolve_attr,
    _resolve_ops_dir,
    _resolve_primary_repo_root,
)

_DEFAULT_BANNED_MODELS = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
    "neon-xhigh",
)
_DEFAULT_UNIVERSAL_BANNED_MODELS: tuple[str, ...] = tuple(
    s for s in _DEFAULT_BANNED_MODELS if s != "neon-xhigh"
)
_DEFAULT_CHILD_ONLY_BANNED_MODELS: tuple[str, ...] = ("carbon", "neon-xhigh")
_NON_MODEL_CONFIG_KEYS: frozenset[str] = frozenset(
    {"peer_sniper_effort", "peer_sniper_enabled", "aliases", "role_overrides"}
)
_KNOWN_CLI_MODEL_TIERS: frozenset[str] = frozenset(
    {"l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper"}
)
_DEFAULT_TIER_REPLACEMENTS: dict[str, str] = {
    "l0": "gemini-4-neon-high",
    "l1": "gemini-4-neon-high",
    "l2": "gemini-4-neon-high",
    "l3": "gemini-helium-high",
    "l3_subagent": "gemini-helium-high",
    "worker": "gemini-helium-high",
    "subagent": "gemini-helium-high",
    "peer_sniper": "gpt-6.3-astra",
}
_FALLBACK_ALLOWED_MODELS: tuple[str, ...] = (
    "gemini-4-neon-high",
    "gemini-helium-high",
    "gemini-helium-medium",
    "gemini-helium-low",
    "gpt-6.3-astra",
)


def _extract_bm_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str):
            cleaned = item.strip().lower()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def _union_bm_str_list(base: list[str], extra: list[str]) -> list[str]:
    merged: list[str] = []
    for src in (base, extra):
        for item in src:
            cleaned = item.strip().lower()
            if cleaned and cleaned not in merged:
                merged.append(cleaned)
    return merged


def _normalize_allow_overrides(raw: Any) -> list[str] | dict[str, list[str]]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return _extract_bm_str_list(raw)
    if isinstance(raw, dict):
        out: dict[str, list[str]] = {}
        for k, v in raw.items():
            key = str(k).strip().lower()
            if not key:
                continue
            out[key] = _extract_bm_str_list(v)
        return out
    return []


def _normalize_banned_models_layer(raw: Any) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "mode": "merge",
        "universal_substrings": [],
        "child_only_substrings": [],
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": [],
    }
    if raw is None:
        return empty
    if isinstance(raw, (list, tuple)):
        return {
            "mode": "merge",
            "universal_substrings": _extract_bm_str_list(raw),
            "child_only_substrings": [],
            "unban_substrings": [],
            "child_only_unban_substrings": [],
            "allow_overrides": [],
        }
    if not isinstance(raw, dict):
        return empty
    raw_mode = raw.get("mode", "merge")
    if isinstance(raw_mode, str):
        mode = raw_mode.strip().lower() or "merge"
    else:
        mode = "merge"
    if mode not in ("merge", "replace"):
        mode = "merge"
    return {
        "mode": mode,
        "universal_substrings": _extract_bm_str_list(raw.get("universal_substrings")),
        "child_only_substrings": _extract_bm_str_list(raw.get("child_only_substrings")),
        "unban_substrings": _extract_bm_str_list(raw.get("unban_substrings")),
        "child_only_unban_substrings": _extract_bm_str_list(raw.get("child_only_unban_substrings")),
        "allow_overrides": _normalize_allow_overrides(raw.get("allow_overrides")),
    }


def _apply_banned_models_layer(base_raw: Any, override_raw: Any) -> dict[str, Any]:
    norm_base = _normalize_banned_models_layer(base_raw)
    norm_ov = _normalize_banned_models_layer(override_raw)
    if norm_ov["mode"] == "replace":
        univ = list(norm_ov["universal_substrings"])
        child = list(norm_ov["child_only_substrings"])
        base_ov_allow = norm_ov["allow_overrides"]
        if isinstance(base_ov_allow, dict):
            allow: list[str] | dict[str, list[str]] = {k: list(v) for k, v in base_ov_allow.items()}
        else:
            allow = list(base_ov_allow)
    else:
        univ = _union_bm_str_list(norm_base["universal_substrings"], norm_ov["universal_substrings"])
        child = _union_bm_str_list(norm_base["child_only_substrings"], norm_ov["child_only_substrings"])
        base_allow = norm_base["allow_overrides"]
        ov_allow = norm_ov["allow_overrides"]
        if isinstance(base_allow, dict) and isinstance(ov_allow, dict):
            allow_dict: dict[str, list[str]] = {k: list(v) for k, v in base_allow.items()}
            for k, v in ov_allow.items():
                allow_dict[k] = _union_bm_str_list(allow_dict.get(k, []), v)
            allow = allow_dict
        elif isinstance(base_allow, dict) and isinstance(ov_allow, list):
            allow_dict = {k: list(v) for k, v in base_allow.items()}
            if ov_allow:
                allow_dict["*"] = _union_bm_str_list(allow_dict.get("*", []), ov_allow)
            allow = allow_dict
        elif isinstance(base_allow, list) and isinstance(ov_allow, dict):
            allow_dict = {k: list(v) for k, v in ov_allow.items()}
            if base_allow:
                allow_dict["*"] = _union_bm_str_list(allow_dict.get("*", []), base_allow)
            allow = allow_dict
        else:
            allow = _union_bm_str_list(base_allow, ov_allow)
    unban_all = set(norm_ov["unban_substrings"])
    if unban_all:
        univ = [s for s in univ if s not in unban_all]
        child = [s for s in child if s not in unban_all]
    unban_child = set(norm_ov["child_only_unban_substrings"])
    if unban_child:
        child = [s for s in child if s not in unban_child]
    return {
        "mode": norm_ov["mode"],
        "universal_substrings": univ,
        "child_only_substrings": child,
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": allow,
    }


def _is_model_banned_by_policy(model: str, tier: str, policy: dict[str, Any]) -> tuple[bool, str | None]:
    raw = str(model or "").strip()
    if not raw:
        return False, None
    model_low = raw.lower()
    tier_low = str(tier or "").strip().lower()
    allow_l0 = tier_low == "l0"

    allow_ov = policy.get("allow_overrides")
    allow_set: set[str] = set()
    if isinstance(allow_ov, list):
        allow_set.update(s.strip().lower() for s in allow_ov if isinstance(s, str) and s.strip())
    elif isinstance(allow_ov, dict):
        for key in ("*", tier_low):
            entries = allow_ov.get(key)
            if isinstance(entries, list):
                allow_set.update(s.strip().lower() for s in entries if isinstance(s, str) and s.strip())
    if model_low in allow_set:
        return False, None

    subs: list[str] = list(policy.get("universal_substrings") or [])
    if not allow_l0:
        subs.extend(policy.get("child_only_substrings") or [])
    for sub in dict.fromkeys(subs):
        if sub and sub in model_low:
            return True, sub
    return False, None


def _pick_allowed_replacement_model(
    tier: str,
    policy: dict[str, Any],
    effective_models: dict[str, Any],
) -> str:
    tier_low = str(tier or "").strip().lower()
    preferred = _DEFAULT_TIER_REPLACEMENTS.get(tier_low, "gemini-helium-high")

    if tier_low == "l0":
        allowlist_key = "allowed_l0_models"
    elif tier_low == "peer_sniper":
        allowlist_key = "allowed_peer_sniper_models"
    else:
        allowlist_key = "allowed_child_models"

    raw_allowlist = effective_models.get(allowlist_key)
    allowlist: list[str] = []
    if isinstance(raw_allowlist, list):
        for item in raw_allowlist:
            if isinstance(item, str) and item.strip():
                allowlist.append(item.strip())

    if allowlist:
        unbanned_allow = [m for m in allowlist if not _is_model_banned_by_policy(m, tier_low, policy)[0]]
        if preferred in unbanned_allow:
            return preferred
        if unbanned_allow:
            return unbanned_allow[0]

    if not _is_model_banned_by_policy(preferred, tier_low, policy)[0]:
        return preferred

    for cand in _FALLBACK_ALLOWED_MODELS:
        if not _is_model_banned_by_policy(cand, tier_low, policy)[0]:
            return cand
    return preferred


def _check_config_banned_models(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "config.banned_models"
    policy: dict[str, Any] = {
        "mode": "merge",
        "universal_substrings": list(_DEFAULT_UNIVERSAL_BANNED_MODELS),
        "child_only_substrings": list(_DEFAULT_CHILD_ONLY_BANNED_MODELS),
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": [],
    }
    effective_models: dict[str, Any] = {}
    override_layers: list[tuple[str, dict[str, Any]]] = []

    candidates: list[tuple[str, Path]] = [
        ("fractalpus.config.json", repo_root / "fractalpus.config.json"),
    ]
    primary_root = _resolve_attr("_resolve_primary_repo_root", _resolve_primary_repo_root)(repo_root)
    ops_dir_fn = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)
    for fname in ("fractalpus.json", "fractalpus.local.json"):
        rel = f".ops/{fname}"
        resolved_path = ops_dir_fn(repo_root, filename=fname) / fname
        if primary_root is not None:
            primary_path = primary_root / ".ops" / fname
            if primary_path.is_file():
                try:
                    same = primary_path.resolve() == resolved_path.resolve()
                except OSError:
                    same = primary_path == resolved_path
                if not same:
                    candidates.append((rel, primary_path))
        candidates.append((rel, resolved_path))

    for rel, path in candidates:
        if not path.is_file():
            continue
        data, err = _read_json(path)
        if err or not isinstance(data, dict):
            continue
        if "banned_models" in data and data["banned_models"] is not None:
            policy = _apply_banned_models_layer(policy, data["banned_models"])
        models = data.get("models")
        if isinstance(models, dict):
            for k, v in models.items():
                if v is not None:
                    effective_models[k] = v
        if rel != "fractalpus.config.json":
            override_layers.append((rel, data))

    violations: list[dict[str, str]] = []
    flagged_tiers: list[str] = []
    has_non_tier_violation = False

    for rel, data in override_layers:
        if "banned_models" in data and data["banned_models"] is None:
            violations.append({"file": rel, "field": "banned_models", "value": "null"})
            has_non_tier_violation = True
        models = data.get("models")
        if isinstance(models, dict):
            for tier, val in models.items():
                tier_low = str(tier).strip().lower()
                if val is None:
                    violations.append({"file": rel, "field": f"models.{tier}", "value": "null"})
                    if tier_low in _KNOWN_CLI_MODEL_TIERS:
                        if tier_low not in flagged_tiers:
                            flagged_tiers.append(tier_low)
                    else:
                        has_non_tier_violation = True
                elif isinstance(val, str):
                    if tier_low in _NON_MODEL_CONFIG_KEYS or tier_low.startswith("allowed_"):
                        continue
                    if not val.strip():
                        continue
                    banned, matched = _is_model_banned_by_policy(val, tier_low, policy)
                    if banned:
                        entry = {"file": rel, "field": f"models.{tier}", "value": val}
                        if matched:
                            entry["matched"] = matched
                        violations.append(entry)
                        if tier_low in _KNOWN_CLI_MODEL_TIERS:
                            if tier_low not in flagged_tiers:
                                flagged_tiers.append(tier_low)
                        else:
                            has_non_tier_violation = True

    if violations:
        remediation_parts: list[str] = []
        for tier_low in flagged_tiers:
            flag = f"--{tier_low.replace('_', '-')}"
            replacement = _pick_allowed_replacement_model(tier_low, policy, effective_models)
            remediation_parts.append(f"fractalpus models set {flag} {replacement}")
        if has_non_tier_violation or not remediation_parts:
            remediation_parts.append("Remove banned model or null overrides from .ops/fractalpus*.json.")
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            fixable=False,
            symptom=f"Found {len(violations)} banned model or null override(s).",
            root_cause="Config overrides reference a banned model or set banned_models/tier to null.",
            evidence={"violations": violations},
            remediation="; ".join(remediation_parts),
        )

    return _make_check(cid, severity="ERROR", status="ok", symptom="No banned model or null overrides detected.")


CELL_CHECKS = {
    "config.banned_models": _check_config_banned_models,
}
