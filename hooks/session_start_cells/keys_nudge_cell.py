"""Pure-stdlib one-time API key onboarding nudge for SessionStart hooks.

Implements Rev 52 hook isolation: 100% Python 3.10+ standard library at import
time with zero ``fractalpus.*`` dependencies. Never returns, logs, or leaks any
secret bytes.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

NUDGE_STATE_KEY = "keys_onboarding_nudge_state"
NUDGE_STATE_OFFERED = "offered"
NUDGE_STATE_DECLINED = "declined"

_SILENCED_STATES = frozenset({NUDGE_STATE_OFFERED, NUDGE_STATE_DECLINED})
_RESET_STATES = frozenset({"", "pending"})
_VALID_SET_STATES = _SILENCED_STATES | _RESET_STATES

_GLOBAL_CONFIG_ENV = "FRACTALPUS_GLOBAL_CONFIG"

_SETUP_COMMAND = (
    "fractalpus keys set --both --prompt --whitelist-recommended --verify-live"
)
_DISMISS_COMMAND = "fractalpus playbook dismiss-keys-nudge"


def default_global_config_path() -> Path:
    """Return the global Fractalpus config path (overrideable via env var)."""
    override = os.environ.get(_GLOBAL_CONFIG_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".fractalpus" / "config.json"


def default_secrets_path() -> Path:
    """Return the global Fractalpus secrets store path."""
    return Path.home() / ".fractalpus" / "secrets.json"


def _has_nonempty_str(value: Any) -> bool:
    """Return True if value is a non-empty string after stripping whitespace."""
    return isinstance(value, str) and bool(value.strip())


def _file_has_nonempty_secret(
    path_value: str | Path,
    *,
    base_dir: Path | None = None,
) -> bool:
    """Return True if path_value points to a readable file with non-empty text."""
    try:
        raw = str(path_value).strip()
        if not raw:
            return False
        candidate = Path(raw).expanduser()
        candidates = [candidate]
        if not candidate.is_absolute() and base_dir is not None:
            candidates.insert(0, base_dir / candidate)
        for path in candidates:
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    return True
    except OSError:
        return False
    return False


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from path, returning None on missing/unreadable/invalid."""
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _check_json_store_keys(
    data: dict[str, Any] | None,
    *,
    found: dict[str, bool],
    base_dir: Path | None = None,
) -> None:
    """Update ``found`` in place from a JSON mapping containing key/key_file fields."""
    if not data:
        return
    if not found["openrouter"]:
        if _has_nonempty_str(data.get("openrouter_api_key")):
            found["openrouter"] = True
        elif _has_nonempty_str(data.get("openrouter_key_file")) and _file_has_nonempty_secret(
            data["openrouter_key_file"],
            base_dir=base_dir,
        ):
            found["openrouter"] = True
    if not found["jev"]:
        if _has_nonempty_str(data.get("jev_api_key")):
            found["jev"] = True
        elif _has_nonempty_str(data.get("jev_key_file")) and _file_has_nonempty_secret(
            data["jev_key_file"],
            base_dir=base_dir,
        ):
            found["jev"] = True


def _check_windows_registry_keys(found: dict[str, bool]) -> None:
    """Check Windows HKCU\\Environment for API key variables (fail-open)."""
    if sys.platform != "win32":
        return
    try:
        import winreg  # noqa: PLC0415

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as reg_key:
            def _reg_str(name: str) -> str:
                try:
                    val, _ = winreg.QueryValueEx(reg_key, name)
                except OSError:
                    return ""
                return val.strip() if isinstance(val, str) else ""

            if not found["openrouter"]:
                if _reg_str("OPENROUTER_API_KEY"):
                    found["openrouter"] = True
                else:
                    key_file = _reg_str("OPENROUTER_API_KEY_FILE")
                    if key_file and _file_has_nonempty_secret(key_file):
                        found["openrouter"] = True

            if not found["jev"]:
                if _reg_str("JEV_API_KEY"):
                    found["jev"] = True
                else:
                    key_file = _reg_str("JEV_API_KEY_FILE")
                    if key_file and _file_has_nonempty_secret(key_file):
                        found["jev"] = True
    except Exception:  # noqa: BLE001
        return


def detect_configured_keys(
    *,
    repo_root: str | Path | None = None,
    secrets_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    allow_windows_registry: bool = True,
) -> dict[str, bool]:
    """Detect whether OPENROUTER_API_KEY and JEV_API_KEY are configured.

    Checks in order without ever returning, logging, or leaking secret values:
      1. Process environment (``OPENROUTER_API_KEY[_FILE]``, ``JEV_API_KEY[_FILE]``)
      2. Repo-local ``.ops/fractalpus.local.json`` and untracked ``.ops/*.key`` files
      3. Global secrets store (``~/.fractalpus/secrets.json``)
      4. Windows HKCU ``Environment`` registry (when on Windows and enabled)
    """
    found = {"openrouter": False, "jev": False}
    env_map: Mapping[str, str] = os.environ if env is None else env
    repo_path = Path(repo_root) if repo_root is not None else None

    # 1. Process environment
    if _has_nonempty_str(env_map.get("OPENROUTER_API_KEY")):
        found["openrouter"] = True
    elif _has_nonempty_str(env_map.get("OPENROUTER_API_KEY_FILE")):
        found["openrouter"] = _file_has_nonempty_secret(
            env_map["OPENROUTER_API_KEY_FILE"],
            base_dir=repo_path,
        )

    if _has_nonempty_str(env_map.get("JEV_API_KEY")):
        found["jev"] = True
    elif _has_nonempty_str(env_map.get("JEV_API_KEY_FILE")):
        found["jev"] = _file_has_nonempty_secret(
            env_map["JEV_API_KEY_FILE"],
            base_dir=repo_path,
        )

    if found["openrouter"] and found["jev"]:
        return found

    # 2. Repo-local config & untracked key files
    if repo_path is not None:
        ops_dir = repo_path / ".ops"
        local_cfg = _read_json_dict(ops_dir / "fractalpus.local.json")
        _check_json_store_keys(local_cfg, found=found, base_dir=repo_path)

        if not found["openrouter"]:
            for rel_name in (".openrouter.key", "openrouter.key"):
                if _file_has_nonempty_secret(ops_dir / rel_name):
                    found["openrouter"] = True
                    break

        if not found["jev"]:
            for rel_name in (".jev.key", "jev.key"):
                if _file_has_nonempty_secret(ops_dir / rel_name):
                    found["jev"] = True
                    break

    if found["openrouter"] and found["jev"]:
        return found

    # 3. Global secrets store
    resolved_secrets = (
        Path(secrets_path).expanduser()
        if secrets_path is not None
        else default_secrets_path()
    )
    global_secrets = _read_json_dict(resolved_secrets)
    _check_json_store_keys(
        global_secrets,
        found=found,
        base_dir=resolved_secrets.parent,
    )

    if found["openrouter"] and found["jev"]:
        return found

    # 4. Windows HKCU Environment registry
    if allow_windows_registry:
        _check_windows_registry_keys(found)

    return found


def _resolve_config_path(config_path: str | Path | None) -> Path:
    if config_path is not None:
        return Path(config_path).expanduser()
    return default_global_config_path()


def get_keys_nudge_state(*, config_path: str | Path | None = None) -> str | None:
    """Read ``keys_onboarding_nudge_state`` from the global config (fail-open)."""
    target = _resolve_config_path(config_path)
    data = _read_json_dict(target)
    if not data:
        return None
    raw = data.get(NUDGE_STATE_KEY)
    if not isinstance(raw, str):
        return None
    normalized = raw.strip().lower()
    return normalized or None


def set_keys_nudge_state(
    state: str | None,
    *,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Atomically update ``keys_onboarding_nudge_state`` preserving all other keys.

    ``state`` may be ``"offered"``, ``"declined"``, or ``None``/``"pending"``
    to clear the state. Fails open if the config file is unwritable or corrupt.
    """
    normalized: str | None
    if state is None:
        normalized = None
    else:
        cleaned = str(state).strip().lower()
        if cleaned not in _VALID_SET_STATES:
            raise ValueError(
                f"Invalid keys nudge state {state!r}; expected 'offered', 'declined', 'pending', or None"
            )
        normalized = None if cleaned in _RESET_STATES else cleaned

    target = _resolve_config_path(config_path)
    existing: dict[str, Any] = {}
    if target.exists():
        loaded = _read_json_dict(target)
        if loaded is None:
            return {
                "ok": False,
                "state": normalized,
                "error": "corrupt_or_unreadable_config",
            }
        existing = dict(loaded)

    if normalized is None:
        existing.pop(NUDGE_STATE_KEY, None)
    else:
        existing[NUDGE_STATE_KEY] = normalized

    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(existing, indent=2, sort_keys=True) + "\n"
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return {
            "ok": False,
            "state": normalized,
            "error": type(exc).__name__,
        }

    return {
        "ok": True,
        "state": normalized,
    }


def _format_nudge(missing: list[str]) -> str:
    """Build the crisp 2-line [HIGHLY RECOMMENDED] nudge with zero secrets/paths."""
    missing_label = " & ".join(missing)
    line1 = (
        f"[HIGHLY RECOMMENDED] Missing {missing_label} — configure now: "
        f"{_SETUP_COMMAND}"
    )
    line2 = (
        f"Shown once; to permanently silence without configuring, run: "
        f"{_DISMISS_COMMAND}"
    )
    return f"{line1}\n{line2}"


def evaluate_keys_nudge(
    *,
    repo_root: str | Path | None = None,
    config_path: str | Path | None = None,
    secrets_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    allow_windows_registry: bool = True,
    persist_offered: bool = True,
) -> dict[str, Any]:
    """Evaluate whether to show the one-time API keys onboarding nudge."""
    configured = detect_configured_keys(
        repo_root=repo_root,
        secrets_path=secrets_path,
        env=env,
        allow_windows_registry=allow_windows_registry,
    )
    missing: list[str] = []
    if not configured["openrouter"]:
        missing.append("OPENROUTER_API_KEY")
    if not configured["jev"]:
        missing.append("JEV_API_KEY")

    state = get_keys_nudge_state(config_path=config_path)

    if not missing:
        return {
            "should_nudge": False,
            "nudge": "",
            "configured": configured,
            "missing": missing,
            "state": state,
            "persisted": False,
            "reason": "all_keys_configured",
        }

    if state in _SILENCED_STATES:
        return {
            "should_nudge": False,
            "nudge": "",
            "configured": configured,
            "missing": missing,
            "state": state,
            "persisted": False,
            "reason": f"silenced_{state}",
        }

    nudge = _format_nudge(missing)
    persisted = False
    new_state = state
    if persist_offered:
        write_result = set_keys_nudge_state(
            NUDGE_STATE_OFFERED,
            config_path=config_path,
        )
        persisted = bool(write_result.get("ok"))
        if persisted:
            new_state = NUDGE_STATE_OFFERED

    return {
        "should_nudge": True,
        "nudge": nudge,
        "configured": configured,
        "missing": missing,
        "state": new_state,
        "persisted": persisted,
        "reason": "missing_keys",
    }


def build_keys_setup_nudge(
    *,
    repo_root: str | Path | None = None,
    config_path: str | Path | None = None,
    secrets_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    allow_windows_registry: bool = True,
    persist_offered: bool = True,
) -> str:
    """Return the crisp 2-line onboarding nudge string, or empty string if silenced."""
    result = evaluate_keys_nudge(
        repo_root=repo_root,
        config_path=config_path,
        secrets_path=secrets_path,
        env=env,
        allow_windows_registry=allow_windows_registry,
        persist_offered=persist_offered,
    )
    return str(result["nudge"])
