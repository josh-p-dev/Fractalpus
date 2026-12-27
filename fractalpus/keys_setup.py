"""Unified downstream API key setup & model whitelist configuration.

Pure Python 3.10+ stdlib, zero hardcoded paths or secrets.

Manages local-only credentials for **OpenRouter** and **Jev System-1**
(`jev-1.16.0`) with strict zero-secret-leak guarantees:

Resolution precedence (identical for both providers):
1. Process environment variable (`OPENROUTER_API_KEY` / `JEV_API_KEY`)
2. Key-file environment variable (`OPENROUTER_API_KEY_FILE` / `JEV_API_KEY_FILE`)
3. Untracked repo-local `.ops/fractalpus.local.json`
4. Repo-local `.ops/` keyfiles (`.ops/.jev.key`, `.ops/jev.key`, `.ops/.openrouter.key`, `.ops/openrouter.key`)
5. Global machine store `~/.fractalpus/secrets.json` (POSIX `0o600`, atomic write)
6. Windows user environment registry (`HKCU\\Environment` via `winreg`)
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import stat
import sys
import tempfile
from typing import Any, Mapping, Sequence
import urllib.error
import urllib.request

__all__ = [
    "DEFAULT_JEV_BASE_URL",
    "DEFAULT_JEV_MODEL",
    "DEFAULT_OPENROUTER_BASE_URL",
    "DEFAULT_RECOMMENDED_MODEL",
    "DEFAULT_WHITELIST_MODELS",
    "clear_key",
    "configure_model_whitelist",
    "default_global_config_path",
    "default_secrets_path",
    "keys_status",
    "resolve_key",
    "set_key",
    "set_keys",
    "verify_live",
]


def _resolve_default_jev_model() -> str:
    """Resolve the canonical Jev model slug with safe standalone/wheel fallback."""
    try:
        from fractalpus.jev_cells.transport_retry import DEFAULT_MODEL as _jev_default_model

        if isinstance(_jev_default_model, str) and _jev_default_model.strip():
            return _jev_default_model.strip()
    except Exception:
        pass
    try:
        from scripts.config_loader import MODEL_SLUG_JEV_1_16_0 as _jev_slug  # type: ignore[import-not-found]

        if isinstance(_jev_slug, str) and _jev_slug.strip():
            return _jev_slug.strip()
    except Exception:
        pass
    return "jev-1.16.0"


DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_JEV_BASE_URL = "https://api.typesafe.ai"
DEFAULT_JEV_MODEL = _resolve_default_jev_model()
DEFAULT_RECOMMENDED_MODEL = "deepseek/deepseek-v4.1-flash-1214"
DEFAULT_WHITELIST_MODELS: tuple[str, ...] = (
    "deepseek/deepseek-v4.1-flash-1214",
    "deepseek/deepseek-v4.1-flash-1214:batch",
    "deepseek/deepseek-v4.1-flash-1214:tee",
    "deepseek/deepseek-v4.1-flash-1214:floor",
    "deepseek/deepseek-v4.1-flash-1214:nitro",
    "~deepseek/deepseek-flash-latest",
)

_PROVIDER_SPECS: dict[str, dict[str, str]] = {
    "openrouter": {
        "env_var": "OPENROUTER_API_KEY",
        "file_env_var": "OPENROUTER_API_KEY_FILE",
        "local_key_field": "openrouter_api_key",
        "local_file_field": "openrouter_key_file",
        "secret_key_field": "openrouter_api_key",
        "secret_file_field": "openrouter_key_file",
    },
    "jev": {
        "env_var": "JEV_API_KEY",
        "file_env_var": "JEV_API_KEY_FILE",
        "local_key_field": "jev_api_key",
        "local_file_field": "jev_key_file",
        "secret_key_field": "jev_api_key",
        "secret_file_field": "jev_key_file",
    },
}


_PROVIDER_LOCAL_KEYFILES: dict[str, tuple[str, ...]] = {
    "openrouter": (".openrouter.key", "openrouter.key"),
    "jev": (".jev.key", "jev.key"),
}


def default_secrets_path() -> Path:
    """Return the default global machine secrets store path."""
    return Path.home() / ".fractalpus" / "secrets.json"


def default_global_config_path() -> Path:
    """Return the default global machine Fractalpus config path."""
    return Path.home() / ".fractalpus" / "config.json"


def _normalize_provider(provider: str) -> str:
    norm = str(provider or "").strip().lower()
    if norm not in _PROVIDER_SPECS:
        raise ValueError(
            f"Unsupported provider {provider!r}; expected one of: {', '.join(sorted(_PROVIDER_SPECS))}"
        )
    return norm


def _has_disallowed_control_chars(value: str) -> bool:
    """Return True if *value* contains CR, LF, or NUL control characters."""
    return any(ch in value for ch in ("\r", "\n", "\x00"))


def _validate_secret_value(provider: str, raw_value: str | None) -> str:
    """Strip and validate a secret value without ever echoing it in errors."""
    cleaned = str(raw_value or "").strip()
    if not cleaned:
        raise ValueError(f"Refusing to store an empty API key for provider {provider!r}.")
    if _has_disallowed_control_chars(cleaned):
        raise ValueError("Invalid API key format: contains disallowed control characters")
    return cleaned


def _is_valid_noul_value(val: Any) -> bool:
    """Return True if *val* is a finite numeric probability in ``[0.0, 1.0]``."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    fval = float(val)
    return math.isfinite(fval) and 0.0 <= fval <= 1.0


def _read_text_secret_file(path_value: str | Path) -> str | None:
    try:
        path = Path(path_value).expanduser()
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    cleaned = raw.strip()
    if not cleaned or _has_disallowed_control_chars(cleaned):
        return None
    return cleaned


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _atomic_write_json(path: Path, payload: Mapping[str, Any], *, secret_mode: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
        if secret_mode and os.name != "nt":
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp_path, path)
        if secret_mode and os.name != "nt":
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_windows_hkcu_env(var_name: str) -> str | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ) as key:
            value, _reg_type = winreg.QueryValueEx(key, var_name)
    except OSError:
        return None
    cleaned = str(value or "").strip()
    return cleaned or None


def _write_windows_hkcu_env(var_name: str, value: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return False
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        "Environment",
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        winreg.SetValueEx(key, var_name, 0, winreg.REG_SZ, value)
    return True


def _delete_windows_hkcu_env(var_name: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return False
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            "Environment",
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.DeleteValue(key, var_name)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def resolve_key(
    provider: str,
    *,
    repo_root: Path | str | None = None,
    secrets_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    allow_windows_registry: bool = True,
) -> tuple[str | None, str | None]:
    """Resolve *(secret_value, source_label)* for *provider*.

    Internal callers may use the returned secret for outbound HTTPS auth
    headers; never print, log, or serialize the secret value.
    """
    prov = _normalize_provider(provider)
    spec = _PROVIDER_SPECS[prov]
    env_map: Mapping[str, str] = os.environ if env is None else env

    # 1. Direct environment variable
    direct_env = str(env_map.get(spec["env_var"], "") or "").strip()
    if direct_env:
        return direct_env, f"env:{spec['env_var']}"

    # 2. Key-file environment variable
    file_env = str(env_map.get(spec["file_env_var"], "") or "").strip()
    if file_env:
        from_env_file = _read_text_secret_file(file_env)
        if from_env_file:
            return from_env_file, f"env_file:{spec['file_env_var']}"

    # 3. Repo-local untracked .ops/fractalpus.local.json
    if repo_root is not None:
        ops_dir = Path(repo_root).expanduser() / ".ops"
        local_cfg_path = ops_dir / "fractalpus.local.json"
        local_cfg = _read_json_dict(local_cfg_path)
        local_file = str(local_cfg.get(spec["local_file_field"], "") or "").strip()
        if local_file:
            from_local_file = _read_text_secret_file(local_file)
            if from_local_file:
                return from_local_file, "local_json:key_file"
        local_val = str(local_cfg.get(spec["local_key_field"], "") or "").strip()
        if local_val:
            return local_val, "local_json:inline"

        # 3b. Repo-local .ops/ keyfiles (e.g. .ops/.jev.key, .ops/jev.key)
        for filename in _PROVIDER_LOCAL_KEYFILES.get(prov, ()):
            keyfile_val = _read_text_secret_file(ops_dir / filename)
            if keyfile_val:
                return keyfile_val, f"local_ops_keyfile:{filename}"

    # 4. Global machine store ~/.fractalpus/secrets.json
    store = Path(secrets_path).expanduser() if secrets_path is not None else default_secrets_path()
    store_data = _read_json_dict(store)
    store_val = str(store_data.get(spec["secret_key_field"], "") or "").strip()
    if store_val:
        return store_val, "global_secrets:inline"
    store_file = str(store_data.get(spec["secret_file_field"], "") or "").strip()
    if store_file:
        from_store_file = _read_text_secret_file(store_file)
        if from_store_file:
            return from_store_file, "global_secrets:key_file"

    # 5. Windows HKCU\Environment registry
    if allow_windows_registry:
        reg_val = _read_windows_hkcu_env(spec["env_var"])
        if reg_val:
            return reg_val, f"hkcu_env:{spec['env_var']}"

    return None, None


def keys_status(
    *,
    repo_root: Path | str | None = None,
    secrets_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    allow_windows_registry: bool = True,
) -> dict[str, Any]:
    """Return non-sensitive status for OpenRouter and Jev keys.

    Guarantees that NO key bytes or key substrings are ever included.
    """
    store = Path(secrets_path).expanduser() if secrets_path is not None else default_secrets_path()
    providers: dict[str, dict[str, Any]] = {}
    for prov in ("openrouter", "jev"):
        val, source = resolve_key(
            prov,
            repo_root=repo_root,
            secrets_path=store,
            env=env,
            allow_windows_registry=allow_windows_registry,
        )
        providers[prov] = {
            "configured": bool(val),
            "source": source,
            "env_var": _PROVIDER_SPECS[prov]["env_var"],
        }
    return {
        "store_path": str(store),
        "store_exists": store.is_file(),
        "providers": providers,
    }


def set_key(
    provider: str,
    value: str | None = None,
    *,
    from_file: Path | str | None = None,
    persist_user_env: bool = False,
    secrets_path: Path | str | None = None,
) -> dict[str, Any]:
    """Persist an API key for *provider* into ``~/.fractalpus/secrets.json``.

    On Windows with ``persist_user_env=True``, writes directly to
    ``HKCU\\Environment`` via ``winreg`` so the secret never enters a
    subprocess argv. Never returns key bytes.
    """
    prov = _normalize_provider(provider)
    spec = _PROVIDER_SPECS[prov]

    if from_file is not None:
        loaded = _read_text_secret_file(from_file)
        if not loaded:
            raise ValueError(f"Key file is empty or unreadable: {from_file}")
        secret_value = _validate_secret_value(prov, loaded)
    else:
        secret_value = _validate_secret_value(prov, value)

    store = Path(secrets_path).expanduser() if secrets_path is not None else default_secrets_path()
    data = _read_json_dict(store)
    data[spec["secret_key_field"]] = secret_value
    _atomic_write_json(store, data, secret_mode=True)

    persisted_user_env = False
    if persist_user_env:
        persisted_user_env = _write_windows_hkcu_env(spec["env_var"], secret_value)

    return {
        "ok": True,
        "provider": prov,
        "store_path": str(store),
        "persisted_user_env": persisted_user_env,
        "configured": True,
    }


def set_keys(
    values: Mapping[str, str],
    *,
    persist_user_env: bool = False,
    secrets_path: Path | str | None = None,
) -> dict[str, Any]:
    """Atomically persist multiple provider API keys in a single store write.

    Validates all providers and secret values before touching disk. On Windows
    with ``persist_user_env=True``, registry errors are captured per provider
    by exception class name without rolling back the atomic secrets file or
    leaking secret bytes.
    """
    if not values:
        raise ValueError("No API keys provided.")

    validated: dict[str, str] = {}
    for raw_provider, raw_value in values.items():
        prov = _normalize_provider(raw_provider)
        validated[prov] = _validate_secret_value(prov, raw_value)

    store = Path(secrets_path).expanduser() if secrets_path is not None else default_secrets_path()
    data = _read_json_dict(store)
    for prov, secret_value in validated.items():
        data[_PROVIDER_SPECS[prov]["secret_key_field"]] = secret_value
    _atomic_write_json(store, data, secret_mode=True)

    persisted_user_env: dict[str, bool] = {}
    registry_errors: dict[str, str] = {}
    if persist_user_env:
        for prov, secret_value in validated.items():
            try:
                persisted_user_env[prov] = bool(
                    _write_windows_hkcu_env(_PROVIDER_SPECS[prov]["env_var"], secret_value)
                )
            except Exception as exc:
                persisted_user_env[prov] = False
                registry_errors[prov] = type(exc).__name__

    results: dict[str, dict[str, Any]] = {}
    for prov in validated:
        entry: dict[str, Any] = {
            "ok": True,
            "provider": prov,
            "store_path": str(store),
            "persisted_user_env": bool(persisted_user_env.get(prov, False)),
            "configured": True,
        }
        if prov in registry_errors:
            entry["registry_error"] = registry_errors[prov]
        results[prov] = entry

    return {
        "ok": True,
        "providers": list(validated.keys()),
        "store_path": str(store),
        "persisted_user_env": any(persisted_user_env.values()),
        "registry_errors": registry_errors,
        "results": results,
    }


def clear_key(
    provider: str,
    *,
    clear_user_env: bool = True,
    secrets_path: Path | str | None = None,
) -> dict[str, Any]:
    """Remove stored credentials for *provider* (or ``'all'``)."""
    targets = ("openrouter", "jev") if str(provider).strip().lower() == "all" else (_normalize_provider(provider),)
    store = Path(secrets_path).expanduser() if secrets_path is not None else default_secrets_path()
    data = _read_json_dict(store)
    removed_from_store: list[str] = []
    removed_from_user_env: list[str] = []

    changed = False
    for prov in targets:
        spec = _PROVIDER_SPECS[prov]
        for field in (spec["secret_key_field"], spec["secret_file_field"]):
            if field in data:
                data.pop(field, None)
                changed = True
                if prov not in removed_from_store:
                    removed_from_store.append(prov)
        if clear_user_env and _delete_windows_hkcu_env(spec["env_var"]):
            removed_from_user_env.append(prov)

    if changed and store.is_file():
        _atomic_write_json(store, data, secret_mode=True)

    return {
        "ok": True,
        "providers": list(targets),
        "store_path": str(store),
        "removed_from_store": removed_from_store,
        "removed_from_user_env": removed_from_user_env,
    }


def _redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    candidates: set[str] = {secret}
    repr_val = repr(secret)
    if repr_val:
        candidates.add(repr_val)
    if len(repr_val) >= 2:
        inner = repr_val[1:-1]
        if inner:
            candidates.add(inner)
    stripped = secret.strip()
    if stripped:
        candidates.add(stripped)
    for line in secret.splitlines():
        line_s = line.strip()
        if len(line_s) >= 3:
            candidates.add(line_s)
    redacted = text
    for cand in sorted(candidates, key=len, reverse=True):
        if cand:
            redacted = redacted.replace(cand, "[REDACTED]")
    return redacted


def _get_json(
    url: str,
    api_key: str,
    *,
    timeout_s: float,
    extra_headers: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, Any] | None, str | None]:
    if _has_disallowed_control_chars(api_key):
        return 0, None, "Invalid API key format: contains disallowed control characters"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "fractalpus-keys-setup/1.0",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
                return status, parsed if isinstance(parsed, dict) else {"raw": parsed}, None
            except json.JSONDecodeError:
                return status, None, _redact_secret(raw, api_key)[:200]
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = _redact_secret(
                exc.read().decode("utf-8", errors="replace"),
                api_key,
            )[:200]
        except Exception:
            pass
        return int(exc.code), None, _redact_secret(f"HTTP {exc.code}: {err_body or exc.reason}", api_key)
    except Exception as exc:
        if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
            return 0, None, f"{type(exc).__name__}: {type(exc.reason).__name__}"
        return 0, None, f"{type(exc).__name__}"


def _parse_models_response(data: Mapping[str, Any] | None) -> list[str]:
    """Extract model IDs/names from ``{"models": [...]}`` or ``{"data": [...]}``."""
    if not isinstance(data, Mapping):
        return []
    raw_items: Any = None
    for key in ("models", "data"):
        candidate = data.get(key)
        if isinstance(candidate, list):
            raw_items = candidate
            break
    if not isinstance(raw_items, list):
        return []
    models: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        name: str | None = None
        if isinstance(item, str):
            name = item.strip()
        elif isinstance(item, Mapping):
            for field in ("id", "name"):
                val = item.get(field)
                if isinstance(val, str) and val.strip():
                    name = val.strip()
                    break
        if name and name not in seen:
            seen.add(name)
            models.append(name)
    return models


def _post_json(
    url: str,
    payload: Mapping[str, Any],
    api_key: str,
    *,
    timeout_s: float,
    extra_headers: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, Any] | None, str | None]:
    if _has_disallowed_control_chars(api_key):
        return 0, None, "Invalid API key format: contains disallowed control characters"
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "fractalpus-keys-setup/1.0",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
                return status, parsed if isinstance(parsed, dict) else {"raw": parsed}, None
            except json.JSONDecodeError:
                return status, None, _redact_secret(raw, api_key)[:200]
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = _redact_secret(
                exc.read().decode("utf-8", errors="replace"),
                api_key,
            )[:200]
        except Exception:
            pass
        return int(exc.code), None, _redact_secret(f"HTTP {exc.code}: {err_body or exc.reason}", api_key)
    except Exception as exc:
        if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
            return 0, None, f"{type(exc).__name__}: {type(exc.reason).__name__}"
        return 0, None, f"{type(exc).__name__}"


def _extract_chat_content(data: Mapping[str, Any] | None) -> str:
    if not isinstance(data, Mapping):
        return ""
    choices = data.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            msg = first.get("message")
            if isinstance(msg, Mapping):
                return str(msg.get("content") or "")
            return str(first.get("text") or "")
    return str(data.get("output") or data.get("content") or "")


def verify_live(
    provider: str = "all",
    *,
    repo_root: Path | str | None = None,
    secrets_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    openrouter_base_url: str | None = None,
    jev_base_url: str | None = None,
    timeout_s: float = 15.0,
    allow_windows_registry: bool = True,
    explicit_keys: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run minimal live API verification for OpenRouter and/or Jev.

    - OpenRouter: ``deepseek/deepseek-v4.1-flash-1214`` with
      ``reasoning={"effort": "none"}`` and safe ``content or ""``.
    - Jev: ``GET /v1/models`` plus minimal ``POST /v1/systemone`` 1-``noul``
      check on ``DEFAULT_JEV_MODEL``.

    When *explicit_keys* contains a provider, that exact submitted credential
    is verified (ignoring ambient env vars, store, and registry).
    Never returns or leaks API key bytes in any field or error message.
    """
    norm = str(provider or "all").strip().lower()
    targets = ("openrouter", "jev") if norm == "all" else (_normalize_provider(norm),)
    results: dict[str, dict[str, Any]] = {}

    for prov in targets:
        if explicit_keys is not None and prov in explicit_keys:
            raw_val = explicit_keys[prov]
            raw_str = "" if raw_val is None else str(raw_val)
            if _has_disallowed_control_chars(raw_str):
                results[prov] = {
                    "ok": False,
                    "configured": True,
                    "source": "submitted",
                    "status_code": 0,
                    "error": "Invalid API key format: contains disallowed control characters",
                }
                continue
            api_key = raw_str.strip()
            source: str | None = "submitted"
            if not api_key:
                results[prov] = {
                    "ok": False,
                    "configured": False,
                    "source": None,
                    "error": f"{_PROVIDER_SPECS[prov]['env_var']} is not configured",
                }
                continue
        else:
            api_key, source = resolve_key(
                prov,
                repo_root=repo_root,
                secrets_path=secrets_path,
                env=env,
                allow_windows_registry=allow_windows_registry,
            )
            if not api_key:
                results[prov] = {
                    "ok": False,
                    "configured": False,
                    "source": None,
                    "error": f"{_PROVIDER_SPECS[prov]['env_var']} is not configured",
                }
                continue
            if _has_disallowed_control_chars(api_key):
                results[prov] = {
                    "ok": False,
                    "configured": True,
                    "source": source,
                    "status_code": 0,
                    "error": "Invalid API key format: contains disallowed control characters",
                }
                continue

        if prov == "openrouter":
            base = (openrouter_base_url or DEFAULT_OPENROUTER_BASE_URL).rstrip("/")
            url = f"{base}/chat/completions"
            payload: dict[str, Any] = {
                "model": DEFAULT_RECOMMENDED_MODEL,
                "messages": [{"role": "user", "content": "Reply with OK."}],
                "max_tokens": 8,
                "reasoning": {"effort": "none"},
            }
            status, parsed, err = _post_json(url, payload, api_key, timeout_s=timeout_s)
            content = _redact_secret(_extract_chat_content(parsed), api_key)[:40]
            safe_err = _redact_secret(err, api_key) if err is not None else None
            is_mapping = isinstance(parsed, Mapping)
            has_no_error = is_mapping and "error" not in parsed
            choices = parsed.get("choices") if is_mapping else None
            has_valid_choice = isinstance(choices, list) and any(
                isinstance(entry, Mapping)
                and (isinstance(entry.get("message"), Mapping) or isinstance(entry.get("text"), str))
                for entry in choices
            )
            openrouter_ok = bool(
                200 <= status < 300
                and safe_err is None
                and has_no_error
                and has_valid_choice
            )
            if not openrouter_ok and safe_err is None:
                if not (200 <= status < 300):
                    safe_err = f"OpenRouter returned HTTP {status}"
                elif not is_mapping:
                    safe_err = "invalid OpenRouter response: expected JSON object"
                elif "error" in parsed:
                    safe_err = "OpenRouter returned error payload in HTTP 200 response"
                elif not has_valid_choice:
                    safe_err = "invalid OpenRouter response: missing valid choices entry"
            if safe_err is not None:
                safe_err = _redact_secret(safe_err, api_key)
            results[prov] = {
                "ok": openrouter_ok,
                "configured": True,
                "source": source,
                "status_code": status,
                "model": DEFAULT_RECOMMENDED_MODEL,
                "reply_preview": content,
                "error": safe_err,
            }
        else:
            base = (jev_base_url or DEFAULT_JEV_BASE_URL).rstrip("/")
            models_url = f"{base}/v1/models"
            m_status, m_parsed, m_err = _get_json(models_url, api_key, timeout_s=timeout_s)
            m_is_mapping = isinstance(m_parsed, Mapping)
            models_endpoint_ok = bool(
                200 <= m_status < 300
                and m_err is None
                and m_is_mapping
                and "error" not in m_parsed
            )
            available_models = [
                _redact_secret(m, api_key) for m in _parse_models_response(m_parsed)
            ]

            sys_url = f"{base}/v1/systemone"
            payload = {
                "model": DEFAULT_JEV_MODEL,
                "state": {"ping": "ok"},
                "questions": {
                    "health": {
                        "type": "noul",
                        "instructions": "Is this health-check ping present and valid?",
                    }
                },
            }
            if m_status == 0 and not models_endpoint_ok:
                s_status, s_parsed, s_err = 0, None, m_err
            else:
                s_status, s_parsed, s_err = _post_json(sys_url, payload, api_key, timeout_s=timeout_s)

            s_is_mapping = isinstance(s_parsed, Mapping)
            s_no_error = s_is_mapping and "error" not in s_parsed
            raw_model = s_parsed.get("model") if s_is_mapping else None
            model_field_ok = isinstance(raw_model, str) and bool(raw_model.strip())
            answers_map = s_parsed.get("answers") if s_is_mapping else None
            has_answers = isinstance(answers_map, Mapping)
            has_health = has_answers and "health" in answers_map
            health_ans = answers_map.get("health") if has_health and isinstance(answers_map, Mapping) else None
            noul_candidate = health_ans.get("noul") if isinstance(health_ans, Mapping) else health_ans
            health_noul_ok = has_health and _is_valid_noul_value(noul_candidate)
            systemone_ok = bool(
                200 <= s_status < 300
                and s_err is None
                and s_no_error
                and model_field_ok
                and has_answers
                and health_noul_ok
            )

            answered_model = _redact_secret(
                str(raw_model).strip()
                if isinstance(raw_model, str) and raw_model.strip()
                else DEFAULT_JEV_MODEL,
                api_key,
            )

            reply_preview = ""
            if has_answers and isinstance(answers_map, Mapping):
                if isinstance(health_ans, Mapping):
                    preview_raw = json.dumps(health_ans, separators=(",", ":"))
                elif health_ans is not None:
                    preview_raw = str(health_ans)
                else:
                    preview_raw = json.dumps(dict(answers_map), separators=(",", ":"))
                reply_preview = _redact_secret(preview_raw, api_key)[:40]

            error_parts: list[str] = []
            if not models_endpoint_ok:
                if m_err is not None:
                    error_parts.append(_redact_secret(m_err, api_key))
                elif not (200 <= m_status < 300):
                    error_parts.append(f"/v1/models returned HTTP {m_status}")
                elif not m_is_mapping:
                    error_parts.append("invalid /v1/models response: expected JSON object")
                elif "error" in m_parsed:
                    error_parts.append("/v1/models returned error payload in HTTP 200 response")
            if not systemone_ok:
                if s_err is not None:
                    if not (m_status == 0 and s_err == m_err):
                        error_parts.append(_redact_secret(s_err, api_key))
                elif not (200 <= s_status < 300):
                    error_parts.append(f"/v1/systemone returned HTTP {s_status}")
                elif not s_is_mapping:
                    error_parts.append("invalid /v1/systemone response: expected JSON object")
                elif "error" in s_parsed:
                    error_parts.append("/v1/systemone returned error payload in HTTP 200 response")
                elif not model_field_ok:
                    error_parts.append("invalid /v1/systemone response: missing or empty model string")
                elif not has_answers:
                    error_parts.append("invalid /v1/systemone response: missing answers object")
                elif not has_health:
                    error_parts.append("invalid /v1/systemone response: missing health answer")
                elif not health_noul_ok:
                    error_parts.append("invalid /v1/systemone response: invalid health noul value")

            safe_error = _redact_secret("; ".join(error_parts), api_key) if error_parts else None
            jev_ok = bool(models_endpoint_ok and systemone_ok)
            results[prov] = {
                "ok": jev_ok,
                "configured": True,
                "source": source,
                "status_code": s_status if s_status else m_status,
                "model": answered_model,
                "models_endpoint_ok": models_endpoint_ok,
                "systemone_ok": systemone_ok,
                "available_models": available_models,
                "reply_preview": reply_preview,
                "error": safe_error,
            }

    overall_ok = all(item["ok"] for item in results.values())
    return {
        "ok": overall_ok,
        "results": results,
    }


def _dedupe_str_list(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _apply_whitelist_to_config(
    existing: dict[str, Any],
    *,
    models: Sequence[str],
    default_model: str,
    default_routing_mode: str,
) -> dict[str, Any]:
    updated = dict(existing)

    # Preserve all existing banned_models fields and append allow_overrides
    banned = updated.get("banned_models")
    if isinstance(banned, dict):
        banned_copy = dict(banned)
        existing_overrides = banned_copy.get("allow_overrides")
        prev_list = list(existing_overrides) if isinstance(existing_overrides, list) else []
        banned_copy["allow_overrides"] = _dedupe_str_list([*prev_list, *models])
        updated["banned_models"] = banned_copy
    else:
        updated["banned_models"] = {
            "allow_overrides": _dedupe_str_list(list(models)),
        }

    # Preserve any existing embedded_llm fields and update whitelist/routing keys
    embedded = updated.get("embedded_llm")
    embedded_copy = dict(embedded) if isinstance(embedded, dict) else {}
    existing_wl = embedded_copy.get("whitelisted_models")
    prev_wl = list(existing_wl) if isinstance(existing_wl, list) else []
    embedded_copy["default_model"] = default_model
    embedded_copy["whitelisted_models"] = _dedupe_str_list([default_model, *prev_wl, *models])
    embedded_copy["auto_provider_routing"] = True
    embedded_copy["default_routing_mode"] = default_routing_mode
    updated["embedded_llm"] = embedded_copy

    return updated


def configure_model_whitelist(
    repo_root: Path | str | None = None,
    *,
    models: Sequence[str] | None = None,
    default_model: str = DEFAULT_RECOMMENDED_MODEL,
    default_routing_mode: str = "balanced",
    write_global: bool = True,
    global_config_path: Path | str | None = None,
) -> dict[str, Any]:
    """Whitelist recommended OpenRouter models in repo and/or global config.

    Cleanly updates ``.ops/fractalpus.json`` (when ``repo_root`` is provided)
    and ``~/.fractalpus/config.json`` (when ``write_global=True``), preserving
    all existing configuration keys.
    """
    model_list = _dedupe_str_list(
        list(models) if models is not None else list(DEFAULT_WHITELIST_MODELS)
    )
    if default_model and default_model not in model_list:
        model_list.insert(0, default_model)

    updated_paths: list[str] = []

    if repo_root is not None:
        repo_path = Path(repo_root).expanduser().resolve()
        ops_dir = repo_path / ".ops"
        if ops_dir.is_dir() or (ops_dir / "fractalpus.json").is_file():
            repo_cfg_path = ops_dir / "fractalpus.json"
            existing_repo = _read_json_dict(repo_cfg_path)
            merged_repo = _apply_whitelist_to_config(
                existing_repo,
                models=model_list,
                default_model=default_model,
                default_routing_mode=default_routing_mode,
            )
            _atomic_write_json(repo_cfg_path, merged_repo, secret_mode=False)
            updated_paths.append(str(repo_cfg_path))

    if write_global:
        g_path = (
            Path(global_config_path).expanduser()
            if global_config_path is not None
            else default_global_config_path()
        )
        existing_global = _read_json_dict(g_path)
        merged_global = _apply_whitelist_to_config(
            existing_global,
            models=model_list,
            default_model=default_model,
            default_routing_mode=default_routing_mode,
        )
        _atomic_write_json(g_path, merged_global, secret_mode=False)
        updated_paths.append(str(g_path))

    return {
        "ok": True,
        "default_model": default_model,
        "whitelisted_models": model_list,
        "auto_provider_routing": True,
        "default_routing_mode": default_routing_mode,
        "updated_paths": updated_paths,
    }
