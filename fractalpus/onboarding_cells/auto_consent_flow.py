"""Unified auto-consent onboarding & capability playbook sync cell.

Wires all 4 real user entry seams with zero nag loops and strict non-TTY safety:
1. Initial install (``fractalpus init``)
2. Manual upgrade (``fractalpus upgrade``)
3. Background auto-upgrade (``downstream_auto_upgrade``)
4. First live chat session (``hooks/session_start.py`` / ``hooks/session_start_consent_and_memory.py``)

Core invariants:
- Pure Python stdlib + existing ``consent_discovery`` / ``capability_playbook_generator`` / ``downstream_auto_upgrade``.
- Never blocks on stdin when ``sys.stdin.isatty()`` is False, in CI, or when ``--yes``/``--no-consent`` is set.
- Writes ``.ops/PENDING_CONSENT_ONBOARDING.json`` when headless/non-TTY so the first live chat session offers the switchboard once.
- Clears ``.ops/PENDING_CONSENT_ONBOARDING.json`` once decisions are recorded; never re-nags already-decided organs.
- Never prints or stores secret key values — only presence/non-emptiness.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.onboarding.consent_discovery import (
    ORGAN_IDS,
    OrganDiscoveryStatus,
    _config_file_lock,
    default_user_config_path,
    discover_organs,
    record_consent_decisions,
)
from fractalpus.onboarding_cells.capability_playbook_generator import (
    sync_capability_playbook,
)

SCHEMA_VERSION: str = "1.0"
PENDING_MARKER_REL: Path = Path(".ops") / "PENDING_CONSENT_ONBOARDING.json"
ONBOARDING_STATE_REL: Path = Path(".ops") / "onboarding_state.json"
DECIDED_STATES: frozenset[str] = frozenset({"granted", "declined", "deferred"})
_USER_CONFIG_SECTION: str = "consent_onboarding"
_REPO_SCOPED_LOCAL_ORGANS: frozenset[str] = frozenset(
    {"autopilot", "ghost_hands", "smartscripts", "release_train"}
)


def _parse_semver_core(raw: str) -> tuple[int, int, int] | None:
    text = str(raw or "").strip().lstrip("vV")
    if not text:
        return None
    core = text.split("-", 1)[0].split("+", 1)[0]
    parts = core.split(".")
    if len(parts) < 3:
        return None
    try:
        return (int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:
        return None


def _is_version_newer(installed: str, last_onboarded: str) -> bool:
    inst_t = _parse_semver_core(installed)
    if inst_t is None:
        return False
    last_t = _parse_semver_core(last_onboarded)
    if last_t is None:
        return True
    return inst_t > last_t


def _get_installed_version_safe() -> str:
    try:
        import fractalpus

        ver = str(getattr(fractalpus, "__version__", "") or "").strip().lstrip("vV")
        if ver:
            return ver
    except ImportError:
        ver = ""
    try:
        plugin_json = Path(__file__).resolve().parents[2] / "plugin.json"
        if plugin_json.is_file():
            data = json.loads(plugin_json.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                ver = str(data.get("version") or "").strip().lstrip("vV")
                if ver:
                    return ver
    except (OSError, ValueError, TypeError):
        return ""
    return ""


def read_repo_onboarding_state(repo_root: str | Path) -> dict[str, Any]:
    """Read per-repo onboarding watermark and decisions from gitignored ``.ops/onboarding_state.json``."""
    root = _resolve_repo_root(repo_root)
    return _read_json_dict(root / ONBOARDING_STATE_REL)


def stamp_repo_onboarding_version(
    repo_root: str | Path,
    version: str = "",
    *,
    repo_decisions: Mapping[str, str] | None = None,
    auto_enabled_capabilities: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Atomically stamp per-repo ``last_onboarded_version`` and optional decisions in ``.ops/onboarding_state.json``."""
    root = _resolve_repo_root(repo_root)
    state_path = root / ONBOARDING_STATE_REL
    eff_ver = str(version or _get_installed_version_safe()).strip().lstrip("vV")
    now_iso = _utc_now_iso()
    with _config_file_lock(state_path):
        state, _ = _read_json_dict_strict(state_path)
        state["schema_version"] = SCHEMA_VERSION
        if eff_ver:
            state["last_onboarded_version"] = eff_ver
        if repo_decisions is not None:
            if not isinstance(repo_decisions, Mapping):
                raise ValueError("repo_decisions must be a mapping of organ_id to consent state")
            existing_dec = state.get("repo_decisions")
            if "repo_decisions" in state and not isinstance(existing_dec, dict):
                raise ValueError(
                    f"Refusing to overwrite non-object 'repo_decisions' at {state_path}"
                )
            dec_map: dict[str, Any] = dict(existing_dec) if isinstance(existing_dec, dict) else {}
            for oid, st in repo_decisions.items():
                if not isinstance(oid, str) or not oid.strip():
                    raise ValueError(
                        f"Invalid organ_id {oid!r}; expected a non-empty string"
                    )
                if not isinstance(st, str):
                    raise ValueError(  # noqa: TRY004
                        f"Invalid consent state {st!r} for organ {oid!r}; expected one of {sorted(DECIDED_STATES)}"
                    )
                st_norm = st.strip().lower()
                if st_norm not in DECIDED_STATES:
                    raise ValueError(
                        f"Invalid consent state {st!r} for organ {oid!r}; expected one of {sorted(DECIDED_STATES)}"
                    )
                dec_map[oid.strip()] = {"state": st_norm, "decided_utc": now_iso}
            state["repo_decisions"] = dec_map
        if auto_enabled_capabilities:
            state["auto_enabled_notice"] = {
                "version": eff_ver,
                "capabilities": [str(c) for c in auto_enabled_capabilities],
                "shown": False,
            }
        state["updated_utc"] = now_iso
        _atomic_write_json(state_path, state)
    return state


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_json_dict_strict(path: Path) -> tuple[dict[str, Any], bool]:
    """Read a JSON object strictly, failing closed on I/O errors or corrupt JSON.

    Returns ``(data, existed)``. A missing file returns ``({}, False)``; all other
    ``OSError`` / ``PermissionError`` exceptions propagate. Malformed or non-object
    JSON raises ``ValueError`` so read-modify-write callers never clobber user data.
    """
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}, False
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Refusing to overwrite malformed JSON at {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Refusing to overwrite non-object JSON at {path}")  # noqa: TRY004
    return data, True


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _resolve_user_config_path(user_config_path: str | Path | None = None) -> Path:
    if user_config_path is not None:
        return Path(user_config_path).expanduser()
    return default_user_config_path()


def _resolve_repo_root(repo_root: str | Path) -> Path:
    if repo_root is None or not str(repo_root).strip():
        raise ValueError("repo_root must be a non-empty directory path")
    root = Path(repo_root).expanduser().resolve()
    if root.exists() and not root.is_dir():
        raise ValueError(f"repo_root must be a directory, got non-directory path: {root}")
    return root


def _is_ci_env(env: Mapping[str, str] | None = None) -> bool:
    eff_env = os.environ if env is None else env
    for key in ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "JENKINS_URL", "FRACTALPUS_NON_INTERACTIVE"):
        val = str(eff_env.get(key, "")).strip().lower()
        if val in {"1", "true", "yes", "on"}:
            return True
    return False


def is_interactive_tty(*, env: Mapping[str, str] | None = None) -> bool:
    """Return True only when stdin is a real TTY and not in a CI/non-interactive env."""
    if _is_ci_env(env):
        return False
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except Exception:  # noqa: BLE001
        return False


def detect_local_organ_signals(
    repo_root: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    user_config_path: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Detect presence of local keys and CLI tools without leaking secret values."""
    del user_config_path
    root = _resolve_repo_root(repo_root)
    eff_env = os.environ if env is None else env
    has_openrouter = bool(str(eff_env.get("OPENROUTER_API_KEY", "")).strip())
    has_jev = bool(str(eff_env.get("JEV_API_KEY", "")).strip())
    has_codex = shutil.which("codex") is not None
    has_blood = shutil.which("blood") is not None

    has_chat_logs = False
    for rel in ((".ops", "chat_logs"), (".ops", "transcripts"), (".codex", "sessions"), (".claude", "chats")):
        candidate = root.joinpath(*rel)
        try:
            if candidate.is_dir() and any(candidate.iterdir()):
                has_chat_logs = True
                break
        except OSError:
            continue

    repo_cfg = _read_json_dict(root / ".ops" / "fractalpus.json")
    ap_on = isinstance(repo_cfg.get("autopilot"), dict) and repo_cfg["autopilot"].get("enabled") is True
    gh_on = isinstance(repo_cfg.get("ghost_hands"), dict) and repo_cfg["ghost_hands"].get("enabled") is True
    ss_cfg = repo_cfg.get("smartscripts") if isinstance(repo_cfg.get("smartscripts"), dict) else {}
    ss_ws = ss_cfg.get("worktree_sharing") if isinstance(ss_cfg.get("worktree_sharing"), dict) else {}
    ss_on = bool(ss_cfg.get("enabled") is True or ss_ws.get("enabled") is True)
    rt_on = isinstance(repo_cfg.get("release_train"), dict) and repo_cfg["release_train"].get("enabled") is True

    return {
        "openrouter_s2_floor": {
            "detected": has_openrouter,
            "signal": "OPENROUTER_API_KEY detected" if has_openrouter else "no key detected",
        },
        "hosted_jev_s1": {
            "detected": has_jev,
            "signal": "JEV_API_KEY detected" if has_jev else "no key detected",
        },
        "peer_reviewer_codex": {
            "detected": has_codex,
            "signal": "codex CLI detected" if has_codex else "codex CLI not on PATH",
        },
        "native_blood_hooks": {
            "detected": has_blood,
            "signal": "blood CLI detected" if has_blood else "native fallback available",
        },
        "brownfield_intent_recovery": {
            "detected": has_chat_logs,
            "signal": "local chat logs detected" if has_chat_logs else "no local chat logs",
        },
        "cross_project_federation": {
            "detected": False,
            "signal": "$0 local-only sharing",
        },
        "autopilot": {
            "detected": ap_on,
            "signal": "enabled in .ops/fractalpus.json" if ap_on else "off in this repo ($0 local)",
        },
        "ghost_hands": {
            "detected": gh_on,
            "signal": "enabled in .ops/fractalpus.json" if gh_on else "off in this repo ($0 local)",
        },
        "smartscripts": {
            "detected": ss_on,
            "signal": "enabled in .ops/fractalpus.json" if ss_on else "off in this repo ($0 local)",
        },
        "release_train": {
            "detected": rt_on,
            "signal": "enabled in .ops/fractalpus.json" if rt_on else "off in this repo ($0 local)",
        },
    }


def _load_extended_decisions(user_config_path: str | Path | None = None) -> dict[str, str]:
    """Read persisted consent decision states (including ``deferred``) from user config."""
    cfg_path = _resolve_user_config_path(user_config_path)
    data = _read_json_dict(cfg_path)
    section = data.get(_USER_CONFIG_SECTION)
    if not isinstance(section, dict):
        return {}
    raw_decisions = section.get("decisions")
    if not isinstance(raw_decisions, dict):
        return {}
    result: dict[str, str] = {}
    for organ_id, rec in raw_decisions.items():
        if isinstance(organ_id, str) and isinstance(rec, dict):
            raw_state = rec.get("state")
            if isinstance(raw_state, str):
                state = raw_state.strip().lower()
                if state in DECIDED_STATES:
                    result[organ_id] = state
    return result


def get_auto_upgrade_status(
    repo_root: str | Path,
    *,
    user_config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Return whether ``auto_upgrade`` is enabled and whether the user has been asked."""
    root = _resolve_repo_root(repo_root)
    u_path = _resolve_user_config_path(user_config_path)
    u_data = _read_json_dict(u_path)
    r_data = _read_json_dict(root / ".ops" / "fractalpus.json")

    u_au = u_data.get("auto_upgrade") if isinstance(u_data.get("auto_upgrade"), dict) else {}
    r_au = r_data.get("auto_upgrade") if isinstance(r_data.get("auto_upgrade"), dict) else {}
    section = u_data.get(_USER_CONFIG_SECTION) if isinstance(u_data.get(_USER_CONFIG_SECTION), dict) else {}

    enabled = bool(r_au.get("enabled") is True or u_au.get("enabled") is True)
    decided = bool(
        enabled
        or section.get("auto_upgrade_decided") is True
        or r_au.get("decided") is True
        or u_au.get("decided") is True
    )
    return {
        "enabled": enabled,
        "decided": decided,
        "unasked": not decided,
    }


def record_auto_upgrade_decision(
    enabled: bool,
    repo_root: str | Path,
    *,
    user_config_path: str | Path | None = None,
    apply_to_repo: bool = True,
) -> dict[str, Any]:
    """Persist ``auto_upgrade`` choice and mark it decided so it is not re-asked."""
    root = _resolve_repo_root(repo_root)
    u_path = _resolve_user_config_path(user_config_path)
    now_iso = _utc_now_iso()

    if apply_to_repo:
        repo_cfg_path = root / ".ops" / "fractalpus.json"
        with _config_file_lock(repo_cfg_path):
            repo_data, _ = _read_json_dict_strict(repo_cfg_path)
            raw_r_au = repo_data.get("auto_upgrade")
            if "auto_upgrade" in repo_data and not isinstance(raw_r_au, dict):
                raise ValueError(f"Refusing to overwrite non-object 'auto_upgrade' at {repo_cfg_path}")
            r_au = dict(raw_r_au) if isinstance(raw_r_au, dict) else {}
            r_au["enabled"] = bool(enabled)
            r_au["decided"] = True
            r_au["decided_utc"] = now_iso
            repo_data["auto_upgrade"] = r_au
            _atomic_write_json(repo_cfg_path, repo_data)

    with _config_file_lock(u_path):
        u_data, _ = _read_json_dict_strict(u_path)
        raw_section = u_data.get(_USER_CONFIG_SECTION)
        if _USER_CONFIG_SECTION in u_data and not isinstance(raw_section, dict):
            raise ValueError(
                f"Refusing to overwrite non-object '{_USER_CONFIG_SECTION}' at {u_path}"
            )
        section = dict(raw_section) if isinstance(raw_section, dict) else {}
        section["auto_upgrade_decided"] = True
        section["auto_upgrade_enabled"] = bool(enabled)
        section["auto_upgrade_decided_utc"] = now_iso
        u_data[_USER_CONFIG_SECTION] = section
        _atomic_write_json(u_path, u_data)
    return {"enabled": bool(enabled), "decided": True, "decided_utc": now_iso}


def get_unasked_organs(
    repo_root: str | Path,
    *,
    harness: str = "antigravity",
    user_config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    installed_version: str = "",
) -> list[OrganDiscoveryStatus]:
    """Return all registered consent organs that are still ``unasked`` for this repo/version."""
    root = _resolve_repo_root(repo_root)
    cfg_path = _resolve_user_config_path(user_config_path)
    extended = _load_extended_decisions(cfg_path)
    repo_state = read_repo_onboarding_state(root)
    repo_cfg = _read_json_dict(root / ".ops" / "fractalpus.json")
    last_onboarded = str(
        repo_state.get("last_onboarded_version") or repo_cfg.get("last_onboarded_version") or ""
    ).strip()
    eff_installed = str(installed_version or _get_installed_version_safe()).strip()
    version_delta = _is_version_newer(eff_installed, last_onboarded) if eff_installed else False
    raw_repo_dec = repo_state.get("repo_decisions")
    repo_dec: dict[str, str] = {}
    if isinstance(raw_repo_dec, dict):
        for oid, rec in raw_repo_dec.items():
            if isinstance(oid, str) and isinstance(rec, dict):
                raw_st = rec.get("state")
                if isinstance(raw_st, str):
                    st = raw_st.strip().lower()
                    if st in DECIDED_STATES:
                        repo_dec[oid] = st

    statuses = discover_organs(
        root,
        harness=harness,
        user_config_path=cfg_path,
        env=env,
    )
    unasked: list[OrganDiscoveryStatus] = []
    for item in statuses:
        ext_state = extended.get(item.organ_id, "")
        r_state = repo_dec.get(item.organ_id, "")
        if r_state in DECIDED_STATES:
            continue
        if item.organ_id in _REPO_SCOPED_LOCAL_ORGANS:
            if item.configured:
                continue
            if ext_state == "declined" or item.consent_state == "declined":
                continue
            if version_delta or (ext_state not in DECIDED_STATES and item.consent_state not in DECIDED_STATES):
                unasked.append(item)
            continue
        if ext_state in DECIDED_STATES or item.consent_state in DECIDED_STATES:
            continue
        unasked.append(item)
    return unasked


def record_deferred_decisions(
    organ_ids: Sequence[str],
    *,
    user_config_path: str | Path | None = None,
    actor: str = "user",
    harness: str = "antigravity",
) -> None:
    """Persist ``deferred`` decisions so skipped organs do not trigger nag loops."""
    if not organ_ids:
        return
    cfg_path = _resolve_user_config_path(user_config_path)
    with _config_file_lock(cfg_path):
        data, _ = _read_json_dict_strict(cfg_path)
        raw_section = data.get(_USER_CONFIG_SECTION)
        if _USER_CONFIG_SECTION in data and not isinstance(raw_section, dict):
            raise ValueError(
                f"Refusing to overwrite non-object '{_USER_CONFIG_SECTION}' at {cfg_path}"
            )
        section = dict(raw_section) if isinstance(raw_section, dict) else {}
        raw_decisions = section.get("decisions")
        if "decisions" in section and not isinstance(raw_decisions, dict):
            raise ValueError(f"Refusing to overwrite non-object 'decisions' at {cfg_path}")
        decisions = dict(raw_decisions) if isinstance(raw_decisions, dict) else {}
        now_iso = _utc_now_iso()
        for oid in organ_ids:
            if oid in ORGAN_IDS:
                decisions[oid] = {
                    "state": "deferred",
                    "decided_utc": now_iso,
                    "actor": actor,
                    "harness": harness,
                }
        section["schema_version"] = SCHEMA_VERSION
        section["decisions"] = decisions
        data[_USER_CONFIG_SECTION] = section
        _atomic_write_json(cfg_path, data)


def sync_playbook_safe(
    repo_root: str | Path,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Fail-open wrapper around ``sync_capability_playbook``."""
    try:
        return sync_capability_playbook(repo_root, force=force, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "written": False, "changed": False, "error": str(exc)}


def read_pending_consent_marker(repo_root: str | Path) -> dict[str, Any]:
    marker_path = _resolve_repo_root(repo_root) / PENDING_MARKER_REL
    return _read_json_dict(marker_path)


def clear_pending_consent_marker(repo_root: str | Path) -> bool:
    marker_path = _resolve_repo_root(repo_root) / PENDING_MARKER_REL
    if marker_path.is_file():
        try:
            marker_path.unlink()
            return True
        except OSError:
            return False
    return False


def clear_marker_if_all_decided(
    repo_root: str | Path,
    *,
    user_config_path: str | Path | None = None,
    harness: str = "antigravity",
    env: Mapping[str, str] | None = None,
) -> bool:
    """Clear ``.ops/PENDING_CONSENT_ONBOARDING.json`` when no unasked organs remain."""
    unasked = get_unasked_organs(
        repo_root,
        harness=harness,
        user_config_path=user_config_path,
        env=env,
    )
    au = get_auto_upgrade_status(repo_root, user_config_path=user_config_path)
    if not unasked and not au["unasked"]:
        return clear_pending_consent_marker(repo_root)
    return False


def write_pending_consent_marker(
    repo_root: str | Path,
    *,
    reason: str = "init_non_interactive",
    installed_version: str = "",
    previous_version: str = "",
    harness: str = "antigravity",
    user_config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Write ``.ops/PENDING_CONSENT_ONBOARDING.json`` if any organs or ``auto_upgrade`` are unasked."""
    root = _resolve_repo_root(repo_root)
    unasked = get_unasked_organs(
        root,
        harness=harness,
        user_config_path=user_config_path,
        env=env,
    )
    au = get_auto_upgrade_status(root, user_config_path=user_config_path)
    if not unasked and not au["unasked"]:
        cleared = clear_pending_consent_marker(root)
        return {
            "written": False,
            "cleared": cleared,
            "unasked_count": 0,
            "auto_upgrade_unasked": False,
        }

    signals = detect_local_organ_signals(root, env=env, user_config_path=user_config_path)
    now_iso = _utc_now_iso()
    marker_path = root / PENDING_MARKER_REL
    existing = _read_json_dict(marker_path)
    created_utc = str(existing.get("created_utc") or now_iso)

    unasked_items: list[dict[str, Any]] = []
    for organ in unasked:
        sig = signals.get(organ.organ_id) or {}
        unasked_items.append(
            {
                "organ_id": organ.organ_id,
                "display_name": organ.display_name,
                "benefit": organ.benefit,
                "cost_summary": organ.cost_summary,
                "setup_hint": organ.setup_hint,
                "configured": bool(organ.configured),
                "eligible": bool(organ.eligible),
                "detected": bool(sig.get("detected", False)),
                "detected_signal": str(sig.get("signal") or ""),
            }
        )

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "reason": reason,
        "harness": harness,
        "installed_version": str(installed_version or ""),
        "previous_version": str(previous_version or ""),
        "created_utc": created_utc,
        "updated_utc": now_iso,
        "unasked_organs": unasked_items,
        "auto_upgrade_unasked": bool(au["unasked"]),
        "auto_upgrade_enabled": bool(au["enabled"]),
    }
    _atomic_write_json(marker_path, payload)
    return {
        "written": True,
        "path": str(marker_path),
        "unasked_count": len(unasked_items),
        "unasked_organs": unasked_items,
        "auto_upgrade_unasked": bool(au["unasked"]),
    }


def format_consent_switchboard_text(
    unasked: Sequence[OrganDiscoveryStatus],
    *,
    auto_upgrade_unasked: bool = False,
    signals: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    """Format a plain-English Consent Switchboard summary."""
    total = len(unasked) + (1 if auto_upgrade_unasked else 0)
    lines = [
        f"[CONSENT_ONBOARDING_DUE] {total} Fractalpus capability(ies) need your decision (one-time switchboard; decided items are never re-asked):"
    ]
    for idx, organ in enumerate(unasked, start=1):
        sig = (signals or {}).get(organ.organ_id) or {}
        det_label = str(sig.get("signal") or "").strip()
        det_suffix = f" | {det_label}" if det_label else ""
        lines.append(
            f"  {idx}. {organ.display_name} [{organ.organ_id}]{det_suffix}\n"
            f"     Cost: {organ.cost_summary}\n"
            f"     Why:  {organ.benefit}"
        )
    if auto_upgrade_unasked:
        lines.append(
            "  + Auto-Upgrade [auto_upgrade]: Keep Fractalpus and .ops/CAPABILITY_PLAYBOOK.md up to date automatically ($0 background check)."
        )
    lines.append(
        "Reply with: 'unlock all' (recommended), 'skip', or choose per organ (grant/decline/defer)."
    )
    return "\n".join(lines)


def run_interactive_consent_switchboard(
    repo_root: str | Path,
    *,
    reason: str = "init",
    installed_version: str = "",
    harness: str = "antigravity",
    user_config_path: str | Path | None = None,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], Any] = print,
    env: Mapping[str, str] | None = None,
    auto_upgrade_explicit: bool = False,
) -> dict[str, Any]:
    """Run the plain-English interactive Consent Switchboard for unasked organs only."""
    root = _resolve_repo_root(repo_root)
    cfg_path = _resolve_user_config_path(user_config_path)
    unasked = get_unasked_organs(root, harness=harness, user_config_path=cfg_path, env=env)
    au = get_auto_upgrade_status(root, user_config_path=cfg_path)
    offer_au = bool(au["unasked"] and not auto_upgrade_explicit)

    if not unasked and not offer_au:
        clear_pending_consent_marker(root)
        return {
            "prompted": False,
            "reason": reason,
            "decided_organs": {},
            "auto_upgrade_set": None,
            "marker_cleared": True,
        }

    signals = detect_local_organ_signals(root, env=env, user_config_path=cfg_path)
    print_fn(
        "\n"
        + format_consent_switchboard_text(
            unasked,
            auto_upgrade_unasked=offer_au,
            signals=signals,
        )
    )

    decided: dict[str, str] = {}
    deferred: list[str] = []
    auto_upgrade_choice: bool | None = None

    try:
        if unasked:
            choice = (
                input_fn("Unlock all recommended? [A]ll / [C]ustom / [N]o / [S]kip for now (default: S): ")
                .strip()
                .lower()
            )
            if choice in ("a", "all", "y", "yes", "unlock", "unlock all"):
                for organ in unasked:
                    decided[organ.organ_id] = "granted"
            elif choice in ("n", "no", "decline", "none"):
                for organ in unasked:
                    decided[organ.organ_id] = "declined"
            elif choice in ("c", "custom"):
                for organ in unasked:
                    ans = (
                        input_fn(f"  {organ.display_name} ({organ.cost_summary}) [g/n/d]: ")
                        .strip()
                        .lower()
                    )
                    if ans in ("g", "y", "yes", "grant", "enable"):
                        decided[organ.organ_id] = "granted"
                    elif ans in ("n", "no", "decline", "deny", "disable"):
                        decided[organ.organ_id] = "declined"
                    else:
                        deferred.append(organ.organ_id)
            else:
                deferred.extend(organ.organ_id for organ in unasked)

        if offer_au:
            au_ans = (
                input_fn("Enable automatic background Fractalpus upgrades? [y/N]: ")
                .strip()
                .lower()
            )
            if au_ans in ("y", "yes", "true", "1", "enable", "grant"):
                auto_upgrade_choice = True
            elif au_ans in ("n", "no", "false", "0", "decline", "deny", "disable"):
                auto_upgrade_choice = False
            else:
                auto_upgrade_choice = None
    except (EOFError, KeyboardInterrupt):
        marker = write_pending_consent_marker(
            root,
            reason=f"{reason}_interrupted",
            installed_version=installed_version,
            harness=harness,
            user_config_path=cfg_path,
            env=env,
        )
        return {
            "prompted": True,
            "interrupted": True,
            "decided_organs": {},
            "deferred_organs": [],
            "auto_upgrade_set": None,
            "marker": marker,
        }

    if decided:
        record_consent_decisions(
            decided,
            user_config_path=cfg_path,
            actor="user",
            harness=harness,
            repo_root=root,
        )
    if deferred:
        record_deferred_decisions(
            deferred,
            user_config_path=cfg_path,
            actor="user",
            harness=harness,
        )
    if auto_upgrade_choice is not None:
        record_auto_upgrade_decision(
            auto_upgrade_choice,
            root,
            user_config_path=cfg_path,
            apply_to_repo=True,
        )

    repo_dec_map: dict[str, str] = dict(decided)
    for oid in deferred:
        repo_dec_map[oid] = "deferred"
    stamp_repo_onboarding_version(
        root,
        version=installed_version,
        repo_decisions=repo_dec_map or None,
    )
    cleared = clear_pending_consent_marker(root)
    return {
        "prompted": True,
        "interrupted": False,
        "reason": reason,
        "decided_organs": decided,
        "deferred_organs": deferred,
        "auto_upgrade_set": auto_upgrade_choice,
        "marker_cleared": cleared,
    }


def unlock_all_organs(
    repo_root: str | Path,
    *,
    enable_auto_upgrade: bool | None = None,
    harness: str = "antigravity",
    user_config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    installed_version: str = "",
) -> dict[str, Any]:
    """One-shot helper to grant all currently unasked organs, activate safe $0 local organs in this repo, stamp version, and clear marker."""
    from fractalpus.onboarding_cells.profile_activation import (
        activate_profile_capabilities,
        has_explicit_user_opt_out,
    )

    root = _resolve_repo_root(repo_root)
    cfg_path = _resolve_user_config_path(user_config_path)
    unasked = get_unasked_organs(
        root,
        harness=harness,
        user_config_path=cfg_path,
        env=env,
        installed_version=installed_version,
    )
    to_grant = {organ.organ_id: "granted" for organ in unasked}
    if to_grant:
        record_consent_decisions(
            to_grant,
            user_config_path=cfg_path,
            actor="user",
            harness=harness,
            repo_root=root,
        )

    # Persist standing unlock_all_granted flag in user config
    with _config_file_lock(cfg_path):
        u_data, _ = _read_json_dict_strict(cfg_path)
        raw_section = u_data.get(_USER_CONFIG_SECTION)
        if _USER_CONFIG_SECTION in u_data and not isinstance(raw_section, dict):
            raise ValueError(
                f"Refusing to overwrite non-object '{_USER_CONFIG_SECTION}' at {cfg_path}"
            )
        section = dict(raw_section) if isinstance(raw_section, dict) else {}
        section["unlock_all_granted"] = True
        section["unlock_all_granted_utc"] = _utc_now_iso()
        u_data[_USER_CONFIG_SECTION] = section
        _atomic_write_json(cfg_path, u_data)

    if enable_auto_upgrade is None:
        au_status = get_auto_upgrade_status(root, user_config_path=cfg_path)
        if au_status["decided"]:
            au_res = {**au_status, "preserved": True}
        else:
            au_res = record_auto_upgrade_decision(
                True,
                root,
                user_config_path=cfg_path,
                apply_to_repo=True,
            )
    else:
        au_res = record_auto_upgrade_decision(
            bool(enable_auto_upgrade),
            root,
            user_config_path=cfg_path,
            apply_to_repo=True,
        )

    # Activate safe $0 local capabilities in this repo's .ops/fractalpus.json (respecting opt-outs)
    repo_cfg_path = root / ".ops" / "fractalpus.json"
    activated_local: list[str] = []
    with _config_file_lock(repo_cfg_path):
        repo_data, _ = _read_json_dict_strict(repo_cfg_path)
        safe_overrides: dict[str, Any] = {}
        for cap_key, opt_out_key in (
            ("autopilot", "autopilot"),
            ("ghost_hands", "ghost_hands"),
            ("smartscripts_worktree_sharing", "smartscripts_worktree_sharing"),
            ("native_hooks", "native_hooks"),
        ):
            if not has_explicit_user_opt_out(repo_data, opt_out_key, user_config_path=cfg_path):
                safe_overrides[cap_key] = True
        if safe_overrides:
            updated_repo, activations = activate_profile_capabilities(
                repo_data,
                user_config_path=cfg_path,
                explicit_overrides=safe_overrides,
            )
            if updated_repo != repo_data:
                _atomic_write_json(repo_cfg_path, updated_repo)
            activated_local = [str(a.get("capability") or "") for a in activations if a.get("capability")]

    eff_ver = str(installed_version or _get_installed_version_safe()).strip().lstrip("vV")
    stamp_repo_onboarding_version(
        root,
        version=eff_ver,
        repo_decisions=to_grant or None,
    )
    cleared = clear_pending_consent_marker(root)
    return {
        "ok": True,
        "granted": sorted(to_grant.keys()),
        "activated_local_organs": activated_local,
        "last_onboarded_version": eff_ver,
        "auto_upgrade": au_res,
        "marker_cleared": cleared,
    }


def run_auto_consent_seam(
    repo_root: str | Path,
    *,
    seam: str,
    non_interactive: bool = False,
    no_consent: bool = False,
    auto_upgrade_explicit: bool = False,
    previous_version: str = "",
    installed_version: str = "",
    harness: str = "antigravity",
    user_config_path: str | Path | None = None,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], Any] = print,
    env: Mapping[str, str] | None = None,
    force_playbook: bool = False,
    dry_run: bool = False,
    interactive_override: bool | None = None,
) -> dict[str, Any]:
    """Unified entry point called by init, upgrade, and background auto-upgrade seams."""
    root = _resolve_repo_root(repo_root)
    playbook_res = sync_playbook_safe(root, force=force_playbook, dry_run=dry_run)
    if dry_run:
        unasked = get_unasked_organs(root, harness=harness, user_config_path=user_config_path, env=env)
        au = get_auto_upgrade_status(root, user_config_path=user_config_path)
        return {
            "seam": seam,
            "dry_run": True,
            "playbook": playbook_res,
            "unasked_count": len(unasked),
            "auto_upgrade_unasked": bool(au["unasked"]),
        }

    is_tty = (
        bool(interactive_override)
        if interactive_override is not None
        else is_interactive_tty(env=env)
    )
    should_prompt = bool(is_tty and not non_interactive and not no_consent)
    if should_prompt:
        consent_res = run_interactive_consent_switchboard(
            root,
            reason=seam,
            installed_version=installed_version,
            harness=harness,
            user_config_path=user_config_path,
            input_fn=input_fn,
            print_fn=print_fn,
            env=env,
            auto_upgrade_explicit=auto_upgrade_explicit,
        )
        return {
            "seam": seam,
            "mode": "interactive",
            "playbook": playbook_res,
            "consent": consent_res,
        }

    marker_res = write_pending_consent_marker(
        root,
        reason=f"{seam}_non_interactive" if not seam.endswith("auto_upgrade") else seam,
        installed_version=installed_version,
        previous_version=previous_version,
        harness=harness,
        user_config_path=user_config_path,
        env=env,
    )
    return {
        "seam": seam,
        "mode": "deferred_marker",
        "playbook": playbook_res,
        "marker": marker_res,
    }


__all__ = [
    "DECIDED_STATES",
    "PENDING_MARKER_REL",
    "SCHEMA_VERSION",
    "clear_marker_if_all_decided",
    "clear_pending_consent_marker",
    "detect_local_organ_signals",
    "format_consent_switchboard_text",
    "get_auto_upgrade_status",
    "get_unasked_organs",
    "is_interactive_tty",
    "read_pending_consent_marker",
    "record_auto_upgrade_decision",
    "record_deferred_decisions",
    "run_auto_consent_seam",
    "run_interactive_consent_switchboard",
    "sync_playbook_safe",
    "unlock_all_organs",
    "write_pending_consent_marker",
]
