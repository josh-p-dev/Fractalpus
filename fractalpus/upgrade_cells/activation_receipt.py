"""Out-of-CWD Python site-packages probing and atomic live-release activation receipts.

Zero hardcoded usernames or machine-local paths. Passes ``CREATE_NO_WINDOW`` on every
Windows subprocess call. All interpreter probes run with ``-I`` from the system temp
directory so working-directory imports can never mask a stale or editable install.
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.local_self_upgrade import discover_local_python_interpreters
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.canary_ring_controller import (
    evaluate_activation_receipt_dict,
)
from fractalpus.upgrade_cells.provenance_verifier import (
    ProvenanceVerificationError,
    verify_release_bundle,
)

SCHEMA_VERSION: str = "1.0"
REPO_RECEIPT_REL_PATH: Path = Path(".ops") / "live_release_activation_receipt.json"
PLUGIN_RECEIPT_NAME: str = ".activation_receipt.json"
STAGE_TIMING_KEYS: tuple[str, ...] = (
    "download_ms",
    "wheel_install_ms",
    "plugin_sync_ms",
    "canary_ms",
    "total_ms",
)
_PLUGIN_JSON_CANDIDATES: tuple[Path, ...] = (
    Path("plugin.json"),
    Path(".claude-plugin") / "plugin.json",
    Path(".codex-plugin") / "plugin.json",
)

_PROBE_SNIPPET: str = (
    "import importlib.metadata, importlib.util, json, os, site, sysconfig\n"
    "def _norm(p):\n"
    "    return os.path.normcase(os.path.realpath(p)).replace('\\\\', '/').rstrip('/').lower()\n"
    "version = ''\n"
    "pkg_loc = ''\n"
    "errors = []\n"
    "try:\n"
    "    version = str(importlib.metadata.version('fractalpus') or '').strip()\n"
    "except Exception as exc:\n"
    "    errors.append(f'metadata: {type(exc).__name__}: {exc}')\n"
    "try:\n"
    "    spec = importlib.util.find_spec('fractalpus')\n"
    "    if spec is not None:\n"
    "        origin = getattr(spec, 'origin', None)\n"
    "        if origin and origin not in ('built-in', 'frozen'):\n"
    "            pkg_loc = str(origin)\n"
    "        else:\n"
    "            locs = list(getattr(spec, 'submodule_search_locations', None) or [])\n"
    "            if locs:\n"
    "                pkg_loc = str(locs[0])\n"
    "except Exception as exc:\n"
    "    errors.append(f'find_spec: {type(exc).__name__}: {exc}')\n"
    "site_roots = set()\n"
    "try:\n"
    "    for p in site.getsitepackages():\n"
    "        if p:\n"
    "            site_roots.add(_norm(p))\n"
    "except Exception:\n"
    "    pass\n"
    "for key in ('purelib', 'platlib'):\n"
    "    try:\n"
    "        p = sysconfig.get_path(key)\n"
    "        if p:\n"
    "            site_roots.add(_norm(p))\n"
    "    except Exception:\n"
    "        pass\n"
    "is_site = False\n"
    "if pkg_loc:\n"
    "    loc_norm = _norm(pkg_loc)\n"
    "    parts = [part for part in loc_norm.split('/') if part]\n"
    "    if 'site-packages' in parts or 'dist-packages' in parts:\n"
    "        is_site = True\n"
    "    else:\n"
    "        for root in site_roots:\n"
    "            if root and (loc_norm == root or loc_norm.startswith(root + '/')):\n"
    "                is_site = True\n"
    "                break\n"
    "print(json.dumps({\n"
    "    'version': version,\n"
    "    'package_location': pkg_loc,\n"
    "    'is_site_packages': is_site,\n"
    "    'error': '; '.join(errors),\n"
    "}))\n"
)


_TRANSIENT_WINERRORS: tuple[int, ...] = (5, 32, 33)
_TRANSIENT_ERRNOS: tuple[int, ...] = tuple(
    code
    for code in (
        getattr(errno, "EACCES", None),
        getattr(errno, "EPERM", None),
        getattr(errno, "EBUSY", None),
        getattr(errno, "ETXTBSY", None),
    )
    if code is not None
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC-aware ``datetime``, or ``None``."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_transient_lock_error(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        winerror = getattr(exc, "winerror", None)
        if winerror in _TRANSIENT_WINERRORS:
            return True
        if exc.errno in _TRANSIENT_ERRNOS:
            return True
    return False


def _is_windows_apps_path(candidate: str | Path) -> bool:
    parts = [p.lower() for p in Path(str(candidate)).parts]
    return "windowsapps" in parts


def _default_plugins_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins"


def _validate_retry_params(max_attempts: int, retry_delay_s: float) -> tuple[int, float]:
    """Fail-closed validation for retry count and delay parameters."""
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError(f"max_attempts must be a positive int, got {max_attempts!r}")
    if isinstance(retry_delay_s, bool) or not isinstance(retry_delay_s, (int, float)):
        raise TypeError(f"retry_delay_s must be a finite non-negative number, got {retry_delay_s!r}")
    delay = float(retry_delay_s)
    if not math.isfinite(delay) or delay < 0.0:
        raise ValueError(f"retry_delay_s must be a finite non-negative number, got {retry_delay_s!r}")
    return max_attempts, delay


def _atomic_write_bytes(
    dest: Path,
    data: bytes,
    *,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
) -> None:
    attempts, delay_s = _validate_retry_params(max_attempts, retry_delay_s)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dest.parent),
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(data)
            tf.flush()
            os.fsync(tf.fileno())
        for attempt in range(1, attempts + 1):
            try:
                os.replace(tmp_path, dest)
                tmp_path = None
                return
            except OSError as exc:
                if _is_transient_lock_error(exc) and attempt < attempts:
                    if delay_s > 0:
                        time.sleep(delay_s * attempt)
                    continue
                raise
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def probe_python_site_packages_version(
    python_exe: str | Path,
    *,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Probe an interpreter under ``-I`` outside repo CWD for installed ``fractalpus``.

    Verifies both ``importlib.metadata.version("fractalpus")`` and the resolved
    ``importlib.util.find_spec("fractalpus")`` location so editable installs pointing
    at a repo checkout are reported as ``is_site_packages=False`` and ``ok=False``.
    """
    interpreter = str(python_exe)
    result: dict[str, Any] = {
        "interpreter": interpreter,
        "ok": False,
        "version": "",
        "package_location": "",
        "is_site_packages": False,
        "error": "",
    }
    if not interpreter.strip():
        result["error"] = "empty interpreter path"
        return result
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        result["error"] = f"invalid timeout: {timeout!r}"
        return result
    timeout_val = float(timeout)
    if not math.isfinite(timeout_val) or timeout_val <= 0.0:
        result["error"] = f"timeout must be finite and > 0, got {timeout!r}"
        return result

    try:
        proc = subprocess.run(
            [interpreter, "-I", "-c", _PROBE_SNIPPET],
            cwd=tempfile.gettempdir(),
            capture_output=True,
            text=True,
            timeout=timeout_val,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        result["error"] = f"probe timed out after {timeout}s"
        return result
    except (OSError, ValueError) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-400:]
        result["error"] = (
            f"probe exited with rc={proc.returncode}: {detail}"
            if detail
            else f"probe exited with rc={proc.returncode}"
        )
        return result

    raw_lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not raw_lines:
        result["error"] = "probe produced empty stdout"
        return result

    try:
        payload = json.loads(raw_lines[-1])
    except (json.JSONDecodeError, ValueError) as exc:
        result["error"] = f"invalid JSON from probe: {exc}"
        return result

    if not isinstance(payload, dict):
        result["error"] = "probe JSON payload was not an object"
        return result

    version = str(payload.get("version") or "").strip()
    package_location = str(payload.get("package_location") or "").strip()
    is_site_packages = bool(payload.get("is_site_packages"))
    snippet_error = str(payload.get("error") or "").strip()

    ok = bool(version) and is_site_packages
    error = snippet_error
    if not ok and not error:
        if not version:
            error = "fractalpus package version not found"
        elif not is_site_packages:
            error = (
                f"package location is outside site-packages/dist-packages: "
                f"{package_location or '<missing>'}"
            )
    elif not ok and not is_site_packages and "site-packages" not in error:
        error = (
            f"{error}; package location is outside site-packages/dist-packages: "
            f"{package_location or '<missing>'}"
        )

    result["ok"] = ok
    result["version"] = version
    result["package_location"] = package_location
    result["is_site_packages"] = is_site_packages
    result["error"] = "" if ok else error
    return result


def probe_all_local_pythons(
    *,
    repo_root: Path | None = None,
    extra_interpreters: list[str] | None = None,
    probe_where: bool = True,
    prober: Callable[[str | Path], dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Discover local Python interpreters and probe each for ``fractalpus``."""
    interpreters = discover_local_python_interpreters(
        repo_root=repo_root,
        extra_interpreters=extra_interpreters,
        probe_where=probe_where,
    )

    seen_normcase: set[str] = set()
    ordered: list[str] = []
    for interp in interpreters:
        norm = os.path.normcase(interp)
        if norm in seen_normcase:
            continue
        seen_normcase.add(norm)
        seen_normcase.add(os.path.normcase(os.path.realpath(interp)))
        ordered.append(interp)

    if prober is not None and extra_interpreters:
        for raw_item in extra_interpreters:
            cleaned = str(raw_item).strip()
            if not cleaned or _is_windows_apps_path(cleaned):
                continue
            norm = os.path.normcase(cleaned)
            norm_real = os.path.normcase(os.path.realpath(cleaned))
            if norm in seen_normcase or norm_real in seen_normcase:
                continue
            seen_normcase.add(norm)
            seen_normcase.add(norm_real)
            ordered.append(cleaned)

    probe_fn = prober if prober is not None else probe_python_site_packages_version
    return {interp: probe_fn(interp) for interp in ordered}


def compute_file_sha256(path: Path | str | None) -> str:
    """Return lowercase hex SHA-256 of ``path``, or ``''`` if missing or unreadable."""
    if path is None:
        return ""
    raw = str(path).strip()
    if not raw:
        return ""
    target = Path(raw)
    try:
        if not target.is_file():
            return ""
        hasher = hashlib.sha256()
        with target.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                hasher.update(chunk)
        return hasher.hexdigest().lower()
    except OSError:
        return ""


def read_plugin_json_version(plugin_dir: Path) -> str:
    """Read and return stripped ``version`` from the first valid plugin manifest."""
    base = Path(plugin_dir)
    for rel_path in _PLUGIN_JSON_CANDIDATES:
        manifest = base / rel_path
        try:
            if not manifest.is_file():
                continue
            data = json.loads(manifest.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
            continue
        if isinstance(data, dict):
            ver = str(data.get("version") or "").strip()
            if ver:
                return ver
    return ""


def normalize_stage_timings(
    timings: dict[str, Any] | None = None,
) -> dict[str, float]:
    """Normalize upgrade stage timings into non-negative floats rounded to 2 decimals.

    When ``total_ms`` is omitted or ``None``, it is computed as the sum of the
    four stage keys (``download_ms``, ``wheel_install_ms``, ``plugin_sync_ms``,
    ``canary_ms``).
    """
    raw = timings if isinstance(timings, dict) else {}

    def _clean_ms(value: Any) -> float:
        if value is None or isinstance(value, bool):
            return 0.0
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(parsed) or parsed < 0.0:
            return 0.0
        return round(parsed, 2)

    normalized: dict[str, float] = {
        key: _clean_ms(raw.get(key)) for key in STAGE_TIMING_KEYS if key != "total_ms"
    }
    raw_total = raw.get("total_ms")
    if raw_total is None:
        normalized["total_ms"] = round(sum(normalized.values()), 2)
    else:
        normalized["total_ms"] = _clean_ms(raw_total)
    return normalized


def build_activation_receipt(
    *,
    activated_version: str,
    activated_commit_sha: str,
    python_site_packages: dict[str, dict[str, Any]],
    plugin_json_version: str,
    native_binary_sha256: str,
    recycled_mcp_pids: list[int],
    activated_utc: str | None = None,
    source: str = "upgrade",
    stage_timings: dict[str, Any] | None = None,
    generation_state: str | None = None,
    serving_pid: int | None = None,
    loaded_generation: str | int | None = None,
    target_generation: str | int | None = None,
    prior_generation_digest: str | None = None,
    tier1_canary_ok: bool | None = None,
    provenance_result: dict[str, Any] | None = None,
    release_artifact_path: Path | str | None = None,
    expected_artifact_sha256: str | None = None,
    sbom_path: Path | str | None = None,
    expected_sbom_sha256: str | None = None,
    sigstore_bundle_path: Path | str | None = None,
    expected_repo: str = "josh-p-dev/Fractalpus",
    require_verification_cli: bool = False,
    rollout_ring: str | None = None,
    rollout_fleet_size: int | None = None,
    rollout_state_path: Path | str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a normalized live-release activation receipt dictionary."""
    resolved_provenance: dict[str, Any] | None = None
    if provenance_result is not None:
        if not isinstance(provenance_result, dict) or not provenance_result.get("ok"):
            raise ProvenanceVerificationError(
                provenance_result
                if isinstance(provenance_result, dict)
                else {"reason": "rejected", "errors": ["provenance_result must be a dict"]}
            )
        resolved_provenance = dict(provenance_result)
    elif release_artifact_path is not None:
        checked = verify_release_bundle(
            release_artifact_path,
            expected_sha256=expected_artifact_sha256,
            sbom_path=sbom_path,
            expected_sbom_sha256=expected_sbom_sha256,
            sigstore_bundle_path=sigstore_bundle_path,
            expected_repo=expected_repo,
            require_cli=require_verification_cli,
        )
        if not checked.get("ok"):
            raise ProvenanceVerificationError(checked)
        resolved_provenance = checked

    clean_utc = (
        str(activated_utc).strip()
        if activated_utc is not None and str(activated_utc).strip()
        else _utc_now_iso()
    )
    clean_pids: list[int] = []
    for pid in recycled_mcp_pids:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise ValueError(f"recycled_mcp_pids must contain positive ints, got {pid!r}")
        clean_pids.append(pid)

    normalized_timings = normalize_stage_timings(stage_timings)
    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "activated_version": str(activated_version or "").strip(),
        "activated_commit_sha": str(activated_commit_sha or "").strip(),
        "3x_python_site_packages": dict(python_site_packages),
        "plugin_json_version": str(plugin_json_version or "").strip(),
        "native_binary_sha256": str(native_binary_sha256 or "").strip().lower(),
        "recycled_mcp_pids": clean_pids,
        "activated_utc": clean_utc,
        "source": str(source or "upgrade").strip() or "upgrade",
        "stage_timings": normalized_timings,
        "download_ms": normalized_timings["download_ms"],
        "wheel_install_ms": normalized_timings["wheel_install_ms"],
        "plugin_sync_ms": normalized_timings["plugin_sync_ms"],
        "canary_ms": normalized_timings["canary_ms"],
        "total_ms": normalized_timings["total_ms"],
    }
    if generation_state is not None:
        receipt["generation_state"] = str(generation_state).strip()
    if serving_pid is not None:
        if isinstance(serving_pid, bool) or not isinstance(serving_pid, int) or serving_pid <= 0:
            raise ValueError(f"serving_pid must be a positive int, got {serving_pid!r}")
        receipt["serving_pid"] = serving_pid
    if loaded_generation is not None and not isinstance(loaded_generation, bool):
        receipt["loaded_generation"] = loaded_generation
    if target_generation is not None and not isinstance(target_generation, bool):
        receipt["target_generation"] = target_generation
    if prior_generation_digest is not None:
        receipt["prior_generation_digest"] = str(prior_generation_digest).strip()
    if tier1_canary_ok is not None:
        receipt["tier1_canary_ok"] = bool(tier1_canary_ok)
    if resolved_provenance is not None:
        receipt["verification_tier"] = str(resolved_provenance.get("verification_tier") or "").strip()
        receipt["sbom_sha256"] = str(resolved_provenance.get("sbom_sha256") or "").strip().lower()
        receipt["artifact_sha256"] = (
            str(resolved_provenance.get("artifact_sha256") or "").strip().lower()
        )
        receipt["provenance_ok"] = bool(resolved_provenance.get("ok"))
        receipt["provenance_cli_used"] = str(resolved_provenance.get("cli_used") or "none").strip()
        receipt["provenance_subject_identity"] = str(
            resolved_provenance.get("subject_identity") or ""
        ).strip()
    if extra:
        for key, value in extra.items():
            if key not in receipt:
                receipt[key] = value
    if rollout_state_path is not None:
        receipt["canary_ring_status"] = evaluate_activation_receipt_dict(
            receipt,
            ring=rollout_ring or "canary",
            fleet_size=rollout_fleet_size,
            state_path=rollout_state_path,
        )
    receipt["receipt_sha256"] = compute_receipt_digest(receipt)
    return receipt


def compute_receipt_digest(receipt: dict[str, Any]) -> str:
    """Return canonical SHA-256 hex digest of *receipt*, excluding ``receipt_sha256``."""
    canonical_obj = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
    canonical = json.dumps(
        canonical_obj,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest().lower()


def verify_activation_receipt(receipt: dict[str, Any] | None) -> dict[str, Any]:
    """Verify structural completeness and optional SHA-256 integrity of a receipt."""
    errors: list[str] = []
    if not isinstance(receipt, dict):
        return {"ok": False, "errors": ["receipt must be a dict"], "digest": ""}

    for field in ("schema_version", "activated_version", "activated_commit_sha", "activated_utc"):
        val = receipt.get(field)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"missing or empty required field: {field}")

    expected_digest = compute_receipt_digest(receipt)
    recorded_digest = receipt.get("receipt_sha256")
    if recorded_digest is not None and (
        not isinstance(recorded_digest, str) or recorded_digest.strip().lower() != expected_digest
    ):
        errors.append("receipt_sha256 mismatch (tampered or stale receipt)")

    verification_tier = str(receipt.get("verification_tier") or "").strip()
    cli_used = receipt.get("provenance_cli_used")
    if verification_tier in ("sigstore_verified", "gh_attestation_verified") and (
        cli_used is None or str(cli_used).strip().lower() in ("", "none")
    ):
        errors.append(
            f"honesty violation: verification_tier={verification_tier!r} "
            f"cannot be claimed when provenance_cli_used={cli_used!r}"
        )

    return {"ok": len(errors) == 0, "errors": errors, "digest": expected_digest}


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token}")


def _load_receipt_dict(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        data = json.loads(
            path.read_text(encoding="utf-8-sig"),
            parse_constant=_reject_json_constant,
        )
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    schema_ver = data.get("schema_version")
    if schema_ver is not None and (not isinstance(schema_ver, str) or not schema_ver.strip()):
        return None
    return data


def write_activation_receipts(
    receipt: dict[str, Any],
    *,
    repo_root: Path | None = None,
    plugins_dir: Path | None = None,
    release_bundle: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically write activation receipt JSON to repo and/or plugin locations.

    Defaults both locations only when both arguments are ``None``. When only one
    argument is provided, writes strictly that location. Catches
    ``PermissionError``/``OSError`` independently per target so a locked file
    never prevents writing the other receipt.

    When ``release_bundle`` is provided, runs ``verify_release_bundle`` BEFORE
    writing any file to disk and raises ``ProvenanceVerificationError``
    fail-closed if verification fails.
    """
    if release_bundle is not None:
        checked = verify_release_bundle(**release_bundle)
        if not checked.get("ok"):
            raise ProvenanceVerificationError(checked)

    if repo_root is None and plugins_dir is None:
        repo_root = Path.cwd()
        plugins_dir = _default_plugins_dir()

    payload = (json.dumps(receipt, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    written: dict[str, Any] = {}
    write_errors: dict[str, str] = {}

    if repo_root is not None:
        repo_path = (Path(repo_root).expanduser() / REPO_RECEIPT_REL_PATH).resolve()
        try:
            _atomic_write_bytes(repo_path, payload)
            written["repo_receipt"] = str(repo_path)
        except (PermissionError, OSError) as exc:
            write_errors["repo_receipt"] = str(exc)

    if plugins_dir is not None:
        plugin_path = (
            Path(plugins_dir).expanduser() / "fractalpus" / PLUGIN_RECEIPT_NAME
        ).resolve()
        try:
            _atomic_write_bytes(plugin_path, payload)
            written["plugin_receipt"] = str(plugin_path)
        except (PermissionError, OSError) as exc:
            write_errors["plugin_receipt"] = str(exc)

    if write_errors:
        written["write_errors"] = write_errors

    return written


def read_activation_receipt(
    *,
    repo_root: Path | None = None,
    plugins_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Read the freshest valid JSON-object activation receipt across repo and plugin.

    Defaults both locations only when both arguments are ``None``. When both
    receipts exist and are valid dicts, compares ``activated_utc`` timestamps and
    prefers the plugin (live host) receipt on ties or unparseable repo timestamps.
    """
    if repo_root is None and plugins_dir is None:
        repo_root = Path.cwd()
        plugins_dir = _default_plugins_dir()

    repo_data: dict[str, Any] | None = None
    plugin_data: dict[str, Any] | None = None

    if repo_root is not None:
        repo_data = _load_receipt_dict(
            Path(repo_root).expanduser() / REPO_RECEIPT_REL_PATH
        )
    if plugins_dir is not None:
        plugin_data = _load_receipt_dict(
            Path(plugins_dir).expanduser() / "fractalpus" / PLUGIN_RECEIPT_NAME
        )

    if repo_data is not None and plugin_data is None:
        return repo_data
    if plugin_data is not None and repo_data is None:
        return plugin_data
    if repo_data is None and plugin_data is None:
        return None

    assert repo_data is not None and plugin_data is not None
    plugin_ts = _parse_utc_timestamp(plugin_data.get("activated_utc"))
    repo_ts = _parse_utc_timestamp(repo_data.get("activated_utc"))
    if plugin_ts is not None and repo_ts is not None:
        return plugin_data if plugin_ts >= repo_ts else repo_data
    if repo_ts is None:
        return plugin_data
    return repo_data
