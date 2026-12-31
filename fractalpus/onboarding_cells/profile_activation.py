"""Profile-driven capability activation & non-destructive upgrade adoption cell.

Ensures "Installed = Active":
- Selecting an autonomy profile (``careful``, ``balanced``, ``high``, ``ultra-aggro``)
  activates the full matching capability bundle in ``.ops/fractalpus.json`` instead
  of leaving flagship capabilities parked in ``"off"``.
- Upgrading from legacy config snapshots (e.g. ``v5.6.2``) runs a non-destructive
  capability migration that activates newly available profile capabilities while
  strictly honoring explicit user ``deny`` / opt-out choices.
- Pure Python stdlib, schema-safe against ``fractalpus.config.schema.json``.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

DEFAULT_PROFILE = "balanced"

# Full capability bundles keyed by autonomy profile.
PROFILE_CAPABILITY_BUNDLES: dict[str, dict[str, Any]] = {
    "careful": {
        "adhoc_mode": "off",
        "smartscripts_worktree_sharing": False,
        "native_hooks": False,
        "auto_upgrade_enabled": False,
        "auto_upgrade_canary_rollback": True,
        "ghost_hands": False,
        "autopilot": False,
    },
    "balanced": {
        "adhoc_mode": "advisory",
        "smartscripts_worktree_sharing": True,
        "native_hooks": True,
        "auto_upgrade_enabled": False,  # opted-in per consent switchboard
        "auto_upgrade_canary_rollback": True,
        "ghost_hands": True,
        "autopilot": False,
    },
    "high": {
        "adhoc_mode": "enforce",
        "smartscripts_worktree_sharing": True,
        "native_hooks": True,
        "auto_upgrade_enabled": True,
        "auto_upgrade_canary_rollback": True,
        "ghost_hands": True,
        "autopilot": True,
    },
    "ultra-aggro": {
        "adhoc_mode": "enforce",
        "smartscripts_worktree_sharing": True,
        "native_hooks": True,
        "auto_upgrade_enabled": True,
        "auto_upgrade_canary_rollback": True,
        "ghost_hands": True,
        "autopilot": True,
    },
}

_DENY_TOKENS: frozenset[str] = frozenset({"deny", "denied", "declined", "opt_out", "opt-out", "off", "false"})


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _read_json_dict_strict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read a JSON object from *path*, returning ``(data, error)`` on failure."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return None, f"failed to read {path.name}: {exc}"
    try:
        raw = json.loads(text)
    except (ValueError, TypeError) as exc:
        return None, f"invalid JSON in {path.name}: {exc}"
    if not isinstance(raw, dict):
        return None, f"expected JSON object in {path.name}, got {type(raw).__name__}"
    return raw, None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _default_user_config_path() -> Path:
    return Path.home() / ".fractalpus" / "config.json"


def has_explicit_user_opt_out(
    cfg: Mapping[str, Any],
    capability: str,
    *,
    user_config_path: str | Path | None = None,
) -> bool:
    """Return True iff the user explicitly denied/opted out of ``capability``."""
    if not isinstance(cfg, Mapping) or not isinstance(capability, str):
        return False
    cap = capability.strip().lower()
    if not cap:
        return False

    # 1. Explicit opt-out markers inside repo config
    for key in ("user_opt_outs", "consent_opt_outs"):
        raw = cfg.get(key)
        if isinstance(raw, Mapping):
            val = raw.get(cap)
            if val is True or str(val or "").strip().lower() in _DENY_TOKENS:
                return True
        elif isinstance(raw, (list, tuple, set)) and any(str(item).strip().lower() == cap for item in raw):
            return True

    # 2. Explicit declined/denied state in ~/.fractalpus/config.json consent_onboarding
    u_path = Path(user_config_path).expanduser() if user_config_path is not None else _default_user_config_path()
    u_data = _read_json_dict(u_path)
    section = u_data.get("consent_onboarding")
    if isinstance(section, Mapping):
        if (
            cap == "auto_upgrade"
            and section.get("auto_upgrade_decided") is True
            and section.get("auto_upgrade_enabled") is False
        ):
            return True
        decisions = section.get("decisions")
        if isinstance(decisions, Mapping):
            for candidate_key in (cap, "native_blood_hooks" if cap == "native_hooks" else cap):
                rec = decisions.get(candidate_key)
                if isinstance(rec, Mapping):
                    st = str(rec.get("state") or "").strip().lower()
                    if st in _DENY_TOKENS:
                        return True
                elif isinstance(rec, str) and rec.strip().lower() in _DENY_TOKENS:
                    return True

    return False


def has_standing_unlock_all(
    *,
    user_config_path: str | Path | None = None,
) -> bool:
    """Return True iff the user previously granted standing ``unlock-all`` consent."""
    u_path = Path(user_config_path).expanduser() if user_config_path is not None else _default_user_config_path()
    u_data = _read_json_dict(u_path)
    section = u_data.get("consent_onboarding")
    return bool(isinstance(section, Mapping) and section.get("unlock_all_granted") is True)


def _copy_dict(cfg: Mapping[str, Any], key: str) -> dict[str, Any]:
    val = cfg.get(key)
    return dict(val) if isinstance(val, Mapping) else {}


def activate_profile_capabilities(
    cfg: Mapping[str, Any],
    *,
    profile: str | None = None,
    user_config_path: str | Path | None = None,
    explicit_overrides: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Activate the full matching capability bundle for ``profile`` in ``cfg``.

    Does not mutate the input mapping. Respects explicit user ``deny`` opt-outs
    and preserves schema-valid keys in strict sections like ``auto_upgrade``.
    Returns ``(updated_cfg, activations)``.
    """
    if not isinstance(cfg, Mapping):
        raise TypeError(f"cfg must be a Mapping, got {type(cfg).__name__}")
    if profile is not None and not isinstance(profile, str):
        raise TypeError(f"profile must be a str or None, got {type(profile).__name__}")
    if explicit_overrides is not None and not isinstance(explicit_overrides, Mapping):
        raise TypeError(
            f"explicit_overrides must be a Mapping or None, got {type(explicit_overrides).__name__}"
        )
    out: dict[str, Any] = dict(cfg)
    raw_profile = profile if profile is not None else out.get("autonomy_profile")
    norm_profile = (
        raw_profile.strip().lower()
        if isinstance(raw_profile, str) and raw_profile.strip()
        else DEFAULT_PROFILE
    )
    bundle = PROFILE_CAPABILITY_BUNDLES.get(norm_profile, PROFILE_CAPABILITY_BUNDLES[DEFAULT_PROFILE])
    overrides = dict(explicit_overrides) if explicit_overrides is not None else {}
    activations: list[dict[str, Any]] = []

    # 1. adhoc_interceptor (top-level + smartscripts mirror)
    target_adhoc = str(overrides.get("adhoc_mode") or bundle["adhoc_mode"]).strip().lower()
    adhoc_opted_out = has_explicit_user_opt_out(out, "adhoc_interceptor", user_config_path=user_config_path)
    if not adhoc_opted_out or "adhoc_mode" in overrides:
        adhoc_sec = _copy_dict(out, "adhoc_interceptor")
        prev_adhoc = str(adhoc_sec.get("mode") or "off").strip().lower()
        adhoc_sec["mode"] = target_adhoc
        out["adhoc_interceptor"] = adhoc_sec

        ss_sec = _copy_dict(out, "smartscripts")
        ss_adhoc = _copy_dict(ss_sec, "adhoc_interceptor")
        ss_adhoc["mode"] = target_adhoc
        ss_sec["adhoc_interceptor"] = ss_adhoc
        out["smartscripts"] = ss_sec

        if prev_adhoc != target_adhoc and target_adhoc != "off":
            activations.append(
                {
                    "capability": "adhoc_interceptor",
                    "label": f"SmartScript Guard ({target_adhoc})",
                    "previous": prev_adhoc,
                    "current": target_adhoc,
                }
            )

    # 2. SmartScript worktree sharing
    target_ws = bool(
        overrides["smartscripts_worktree_sharing"]
        if "smartscripts_worktree_sharing" in overrides
        else bundle["smartscripts_worktree_sharing"]
    )
    ws_opted_out = has_explicit_user_opt_out(out, "smartscripts_worktree_sharing", user_config_path=user_config_path)
    if not ws_opted_out or "smartscripts_worktree_sharing" in overrides:
        ss_sec = _copy_dict(out, "smartscripts")
        ws_sec = _copy_dict(ss_sec, "worktree_sharing")
        prev_ws = bool(ws_sec.get("enabled") is True)
        ws_sec["enabled"] = target_ws
        if target_ws:
            ws_sec.setdefault("inherit_from_parent", True)
        ss_sec["worktree_sharing"] = ws_sec
        out["smartscripts"] = ss_sec
        if target_ws and not prev_ws:
            activations.append(
                {
                    "capability": "smartscripts_worktree_sharing",
                    "label": "SmartScript Worktree Sharing",
                    "previous": "off",
                    "current": "on",
                }
            )

    # 3. Native hooks
    target_hooks = bool(
        overrides["native_hooks"]
        if "native_hooks" in overrides
        else bundle["native_hooks"]
    )
    hooks_opted_out = has_explicit_user_opt_out(out, "native_hooks", user_config_path=user_config_path)
    if not hooks_opted_out or "native_hooks" in overrides:
        nh_sec = _copy_dict(out, "native_hooks")
        prev_nh = bool(nh_sec.get("enabled") is True)
        nh_sec["enabled"] = target_hooks
        out["native_hooks"] = nh_sec
        if target_hooks and not prev_nh:
            activations.append(
                {
                    "capability": "native_hooks",
                    "label": "Native Hooks",
                    "previous": "off",
                    "current": "on",
                }
            )

    # 4. Auto-upgrade with canary rollback (strict schema keys only!)
    au_sec = _copy_dict(out, "auto_upgrade")
    prev_au = bool(au_sec.get("enabled") is True)
    if bundle["auto_upgrade_canary_rollback"]:
        au_sec["verify_canary"] = True
        au_sec["rollback_on_failure"] = True
    au_opted_out = has_explicit_user_opt_out(out, "auto_upgrade", user_config_path=user_config_path)
    if "auto_upgrade" in overrides and overrides["auto_upgrade"] is not None:
        target_au = bool(overrides["auto_upgrade"])
        au_sec["enabled"] = target_au
    elif bundle["auto_upgrade_enabled"] and not au_opted_out:
        au_sec["enabled"] = True
    elif not prev_au:
        au_sec.setdefault("enabled", False)
    out["auto_upgrade"] = au_sec
    if bool(au_sec.get("enabled")) and not prev_au:
        activations.append(
            {
                "capability": "auto_upgrade",
                "label": "Auto-Upgrade (with canary rollback)",
                "previous": "off",
                "current": "on",
            }
        )

    # 5. Ghost Hands
    target_gh = bool(
        overrides["ghost_hands"]
        if "ghost_hands" in overrides
        else bundle.get("ghost_hands", False)
    )
    gh_opted_out = has_explicit_user_opt_out(out, "ghost_hands", user_config_path=user_config_path)
    if not gh_opted_out or "ghost_hands" in overrides:
        gh_sec = _copy_dict(out, "ghost_hands")
        prev_gh = bool(gh_sec.get("enabled") is True)
        if target_gh or "ghost_hands" in overrides:
            gh_sec["enabled"] = target_gh
            out["ghost_hands"] = gh_sec
            if target_gh and not prev_gh:
                activations.append(
                    {
                        "capability": "ghost_hands",
                        "label": "Ghost Hands",
                        "previous": "off",
                        "current": "on",
                    }
                )

    # 6. Autopilot
    target_ap = bool(
        overrides["autopilot"]
        if "autopilot" in overrides
        else bundle.get("autopilot", False)
    )
    ap_opted_out = has_explicit_user_opt_out(out, "autopilot", user_config_path=user_config_path)
    if not ap_opted_out or "autopilot" in overrides:
        ap_sec = _copy_dict(out, "autopilot")
        prev_ap = bool(ap_sec.get("enabled") is True)
        if target_ap or "autopilot" in overrides:
            ap_sec["enabled"] = target_ap
            out["autopilot"] = ap_sec
            if target_ap and not prev_ap:
                activations.append(
                    {
                        "capability": "autopilot",
                        "label": "Background Autopilot",
                        "previous": "off",
                        "current": "on",
                    }
                )

    return out, activations


def _collect_opt_in_suggestions(
    cfg: Mapping[str, Any],
    *,
    profile: str,
    user_config_path: str | Path | None = None,
) -> list[dict[str, str]]:
    """List dormant optional capabilities that still need a 1-flag opt-in."""
    suggestions: list[dict[str, str]] = []
    au_sec = cfg.get("auto_upgrade") if isinstance(cfg.get("auto_upgrade"), Mapping) else {}
    if not bool(au_sec.get("enabled") is True):
        opted_out = has_explicit_user_opt_out(cfg, "auto_upgrade", user_config_path=user_config_path)
        note = "opted out by user" if opted_out else "opt-in via consent switchboard"
        suggestions.append(
            {
                "capability": "auto_upgrade",
                "label": f"Auto-Upgrade ({note})",
                "command": "fractalpus upgrade --auto-upgrade",
            }
        )

    ap_sec = cfg.get("autopilot") if isinstance(cfg.get("autopilot"), Mapping) else {}
    if not bool(ap_sec.get("enabled") is True) and profile in ("careful", "balanced"):
        suggestions.append(
            {
                "capability": "autopilot",
                "label": "Background Autopilot",
                "command": "fractalpus autopilot start --background",
            }
        )

    gh_sec = cfg.get("ghost_hands") if isinstance(cfg.get("ghost_hands"), Mapping) else {}
    if not bool(gh_sec.get("enabled") is True):
        suggestions.append(
            {
                "capability": "ghost_hands",
                "label": "Ghost Hands",
                "command": "fractalpus init --ghost-hands",
            }
        )

    return suggestions


def format_capability_migration_summary(report: Mapping[str, Any]) -> str:
    """Format a crisp plain-English summary of what was activated vs. optional."""
    if not isinstance(report, Mapping):
        report = {}
    profile = str(report.get("profile") or DEFAULT_PROFILE)
    raw_activated = report.get("activated")
    activated = (
        raw_activated
        if isinstance(raw_activated, Sequence) and not isinstance(raw_activated, (str, bytes))
        else []
    )
    raw_needs_opt_in = report.get("needs_opt_in")
    needs_opt_in = (
        raw_needs_opt_in
        if isinstance(raw_needs_opt_in, Sequence) and not isinstance(raw_needs_opt_in, (str, bytes))
        else []
    )
    dry_run = bool(report.get("dry_run", False))

    lines: list[str] = []
    prefix = "[dry-run] " if dry_run else ""
    if activated:
        labels = ", ".join(
            str(item.get("label") or item.get("capability"))
            for item in activated
            if isinstance(item, Mapping) and (item.get("label") or item.get("capability"))
        )
        if labels:
            lines.append(f"{prefix}Profile capabilities activated ({profile}): {labels}")
        else:
            lines.append(f"{prefix}Profile capabilities ({profile}): already up to date.")
    else:
        lines.append(f"{prefix}Profile capabilities ({profile}): already up to date.")

    if needs_opt_in:
        opt_parts = [
            f"{item['label']} -> `{item['command']}`"
            for item in needs_opt_in
            if isinstance(item, Mapping) and item.get("label") and item.get("command")
        ]
        if opt_parts:
            lines.append("Optional 1-flag opt-ins: " + " | ".join(opt_parts))
    return "\n".join(lines)


def run_non_destructive_capability_migration(
    repo_root: str | Path,
    *,
    dry_run: bool = False,
    user_config_path: str | Path | None = None,
    installed_version: str = "",
) -> dict[str, Any]:
    """Non-destructively migrate legacy `.ops/fractalpus.json` snapshots to active profile capabilities.

    Detects newly available capabilities parked behind legacy config snapshots
    (e.g. upgrading from ``v5.6.2``), activates profile-matched capabilities (plus
    safe ``$0`` local capabilities when standing ``unlock-all`` consent is granted)
    while respecting explicit user ``deny`` opt-outs, and returns a plain-English report.
    """
    if not isinstance(repo_root, (str, Path)) or not str(repo_root).strip():
        err = (
            f"repo_root must be a non-empty str or Path, got {type(repo_root).__name__}"
            if not isinstance(repo_root, (str, Path))
            else "repo_root must be a non-empty directory path"
        )
        return {
            "ok": False,
            "changed": False,
            "dry_run": bool(dry_run),
            "profile": DEFAULT_PROFILE,
            "activated": [],
            "needs_opt_in": [],
            "error": err,
            "summary": f"Capability migration aborted (fail-closed): {err}",
        }
    root = Path(repo_root).expanduser().resolve()
    if not root.is_dir():
        err = f"repo_root does not exist or is not a directory: {root}"
        return {
            "ok": False,
            "changed": False,
            "dry_run": bool(dry_run),
            "profile": DEFAULT_PROFILE,
            "activated": [],
            "needs_opt_in": [],
            "error": err,
            "summary": f"Capability migration aborted (fail-closed): {err}",
        }
    cfg_path = root / ".ops" / "fractalpus.json"
    if not cfg_path.is_file():
        return {
            "ok": True,
            "changed": False,
            "dry_run": bool(dry_run),
            "profile": DEFAULT_PROFILE,
            "activated": [],
            "needs_opt_in": [],
            "summary": "",
        }

    original, read_error = _read_json_dict_strict(cfg_path)
    if read_error is not None or original is None:
        return {
            "ok": False,
            "changed": False,
            "dry_run": bool(dry_run),
            "profile": DEFAULT_PROFILE,
            "config_path": str(cfg_path),
            "activated": [],
            "needs_opt_in": [],
            "error": read_error or "unable to read config",
            "summary": f"Capability migration aborted (fail-closed): {read_error or 'unable to read config'}",
        }
    if not original:
        return {
            "ok": True,
            "changed": False,
            "dry_run": bool(dry_run),
            "profile": DEFAULT_PROFILE,
            "activated": [],
            "needs_opt_in": [],
            "summary": "",
        }

    profile = str(original.get("autonomy_profile") or DEFAULT_PROFILE).strip().lower()
    if profile not in PROFILE_CAPABILITY_BUNDLES:
        profile = DEFAULT_PROFILE

    standing_overrides: dict[str, Any] = {}
    if has_standing_unlock_all(user_config_path=user_config_path):
        for cap_key, opt_out_key in (
            ("autopilot", "autopilot"),
            ("ghost_hands", "ghost_hands"),
            ("smartscripts_worktree_sharing", "smartscripts_worktree_sharing"),
            ("native_hooks", "native_hooks"),
        ):
            if not has_explicit_user_opt_out(original, opt_out_key, user_config_path=user_config_path):
                standing_overrides[cap_key] = True

    updated, activations = activate_profile_capabilities(
        original,
        profile=profile,
        user_config_path=user_config_path,
        explicit_overrides=standing_overrides or None,
    )
    changed = updated != original
    if changed and not dry_run:
        _atomic_write_json(cfg_path, updated)
        if activations:
            state_path = root / ".ops" / "onboarding_state.json"
            state_data = _read_json_dict(state_path)
            state_data.setdefault("schema_version", "1.0")
            state_data["auto_enabled_notice"] = {
                "version": str(installed_version or "").strip().lstrip("vV"),
                "capabilities": [str(a.get("capability") or "") for a in activations if a.get("capability")],
                "shown": False,
            }
            _atomic_write_json(state_path, state_data)

    needs_opt_in = _collect_opt_in_suggestions(
        updated,
        profile=profile,
        user_config_path=user_config_path,
    )
    report: dict[str, Any] = {
        "ok": True,
        "changed": changed,
        "dry_run": bool(dry_run),
        "profile": profile,
        "config_path": str(cfg_path),
        "activated": activations,
        "needs_opt_in": needs_opt_in,
    }
    report["summary"] = format_capability_migration_summary(report)
    return report


__all__ = [
    "DEFAULT_PROFILE",
    "PROFILE_CAPABILITY_BUNDLES",
    "activate_profile_capabilities",
    "format_capability_migration_summary",
    "has_explicit_user_opt_out",
    "has_standing_unlock_all",
    "run_non_destructive_capability_migration",
]
