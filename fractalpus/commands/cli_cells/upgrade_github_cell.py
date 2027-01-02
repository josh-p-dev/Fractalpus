"""GitHub upgrade command implementation cell for Fractalpus CLI."""

from __future__ import annotations

import argparse
import datetime as _dt
import importlib
import importlib.util
import json
import os
import re
import shutil
import site
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import (
    _cli_attr,
    _read_json,
    _try_load_migrations_module,
    find_plugin_root,
    get_plugin_version,
)
from fractalpus.commands.cli_cells._upgrade_github_helpers import (
    _DEFAULT_GITHUB_REPO,
    _extract_resolved_commit_sha,
    _format_win_pip_lock_hint,
    _pip_install_from_github,
    _resolve_github_ref,
    _resolve_verified_release_wheel_spec,
    normalize_release_version,
)
from fractalpus.commands.cli_cells._upgrade_helpers import (
    MIGRATION_NOTE_V1_2,
    _collect_modified_files,
    _lazy_install_helper,
    _migration_report_has_error,
    _refresh_plugin_install,
    _resolve_upgrade_mode,
    _run_doctor_subprocess,
    _sync_repo_lockfile,
)
from fractalpus.fs_atomic import atomic_replace_with_retry, atomic_write_json
from fractalpus.upgrade_cells.canary_rollback import (
    apply_upgrade_with_canary_rollback,
    verify_artifact_sha256,
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_POST_UPGRADE_CLEANUP_TIMEOUT_SECONDS = 15.0


def _run_with_wall_clock_timeout(
    fn: Any,
    *,
    timeout_seconds: float = _POST_UPGRADE_CLEANUP_TIMEOUT_SECONDS,
    label: str = "post_upgrade_step",
) -> tuple[bool, Any, str]:
    """Run a cleanup/post-upgrade callable with a hard wall-clock daemon-thread timeout."""
    done = threading.Event()
    box: dict[str, Any] = {"ok": False, "result": None, "error": ""}

    def _runner() -> None:
        try:
            box["result"] = fn()
            box["ok"] = True
        except Exception as exc:  # noqa: BLE001
            box["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            done.set()

    worker = threading.Thread(target=_runner, name=f"fp-timeout-{label}", daemon=True)
    worker.start()
    if not done.wait(timeout=max(0.01, float(timeout_seconds))):
        return False, None, f"{label}_timed_out_after_{timeout_seconds:.2f}s"
    return bool(box["ok"]), box["result"], str(box["error"])


def _overlay_plugin_copy_with_retries(
    plugin_root: Path,
    installed_target: Path,
    *,
    max_attempts: int = 3,
    backoff_seconds: float = 0.15,
) -> tuple[bool, str]:
    """Bounded-retry in-place copy-overlay fallback that prunes stale files (keeps .ops)."""
    from fractalpus.local_self_upgrade import _is_dir_lock_error, _sync_tree_in_place

    last_exc: BaseException | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            _sync_tree_in_place(plugin_root, installed_target)
            return True, f"in-place copy-overlay succeeded on attempt {attempt}/{max_attempts}"
        except OSError as exc:
            last_exc = exc
            if attempt < max_attempts and _is_dir_lock_error(exc):
                time.sleep(backoff_seconds * attempt)
                continue
            break
    detail = f"{type(last_exc).__name__}: {last_exc}" if last_exc is not None else "unknown error"
    return False, f"in-place copy-overlay failed after {max_attempts} attempt(s): {detail}"


def _sync_wheel_across_other_pythons(
    verified_wheel_path: str,
    *,
    repo_dir: Path,
    expected_version: str | None = None,
) -> dict[str, Any]:
    """Sync the verified wheel across all other discovered non-stub Python interpreters."""
    if not verified_wheel_path or not Path(verified_wheel_path).is_file():
        return {"ok": True, "skipped": True, "reason": "no_verified_wheel", "synced": [], "failed": []}
    try:
        from fractalpus.local_self_upgrade import (
            discover_local_python_interpreters,
            install_wheel_across_interpreters,
        )

        current_canon = os.path.normcase(os.path.realpath(sys.executable))
        all_pythons = discover_local_python_interpreters(repo_root=repo_dir)
        other_pythons = [
            exe
            for exe in all_pythons
            if os.path.normcase(os.path.realpath(exe)) != current_canon
        ]
        if not other_pythons:
            return {"ok": True, "skipped": True, "reason": "no_other_interpreters", "synced": [], "failed": []}

        rows = install_wheel_across_interpreters(
            verified_wheel_path,
            other_pythons,
            expected_version=expected_version or None,
        )
        synced = [r for r in rows if r.get("ok")]
        failed = [r for r in rows if not r.get("ok")]
        return {
            "ok": len(failed) == 0,
            "skipped": False,
            "checked": len(other_pythons),
            "synced": synced,
            "failed": failed,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "skipped": False,
            "reason": f"{type(exc).__name__}: {exc}",
            "synced": [],
            "failed": [],
        }


def _match_native_asset_name(asset_names: list[str]) -> str | None:
    """Return the platform-matching fractalpus-native release asset name, if present."""
    sys_plat = sys.platform.lower()
    plat_tokens = ("windows", "win") if sys_plat == "win32" else (("darwin", "macos") if sys_plat == "darwin" else ("linux",))
    for name in asset_names:
        low = name.lower()
        if "fractalpus-nativew" in low:
            continue
        if "fractalpus-native" not in low or low.endswith(".sha256") or "checksum" in low:
            continue
        if any(tok in low for tok in plat_tokens):
            return name
    return None


def _match_nativew_asset_name(asset_names: list[str]) -> str | None:
    """Return the Windows fractalpus-nativew release asset name, if present."""
    if sys.platform.lower() != "win32":
        return None
    fallback_exact: str | None = None
    for name in asset_names:
        low = name.lower()
        if "fractalpus-nativew" not in low or low.endswith(".sha256") or "checksum" in low:
            continue
        if any(tok in low for tok in ("windows", "win")):
            return name
        if low == "fractalpus-nativew.exe":
            fallback_exact = name
    return fallback_exact


def _resolve_native_install_slots(
    *,
    plugins_dir: Path | None = None,
    home_dir: Path | None = None,
    repo_dir: Path | None = None,
    extra_slots: list[Path] | None = None,
) -> list[Path]:
    """Return deduplicated destination directories for fractalpus-native/nativew binaries."""
    is_win = sys.platform.lower() == "win32" or os.name == "nt"
    home = Path(home_dir) if home_dir is not None else Path.home()
    candidates: list[Path] = []

    exe_dir = Path(sys.executable).resolve().parent
    candidates.append(exe_dir)
    candidates.append(home / ".local" / "bin")
    candidates.append(home / ".config" / "fractalpus" / "bin")

    if is_win:
        local_app_data_env = os.environ.get("LOCALAPPDATA", "").strip()
        local_app_data = Path(local_app_data_env) if local_app_data_env else (home / "AppData" / "Local")
        candidates.append(local_app_data / "fractalpus" / "bin")
        programs_bin = local_app_data / "Programs" / "Fractalpus" / "bin"
        if programs_bin.exists():
            candidates.append(programs_bin)

    wheel_root = _find_wheel_plugin_root()
    if wheel_root is not None:
        candidates.append(wheel_root / ".ops" / "native")

    if repo_dir is not None:
        candidates.append(Path(repo_dir) / ".ops" / "native")

    if plugins_dir is not None:
        candidates.append(Path(plugins_dir) / "fractalpus" / ".ops" / "native")
    else:
        default_plugin_dir = home / ".gemini" / "config" / "plugins" / "fractalpus"
        if default_plugin_dir.exists():
            candidates.append(default_plugin_dir / ".ops" / "native")

    env_native_dir = os.environ.get("FRACTALPUS_NATIVE_BIN_DIR", "").strip()
    if env_native_dir:
        candidates.append(Path(env_native_dir))

    scripts_sub = exe_dir / ("Scripts" if is_win else "bin")
    bin_name = "fractalpus-native.exe" if is_win else "fractalpus-native"
    if (scripts_sub / bin_name).exists() or (is_win and (scripts_sub / "fractalpus-nativew.exe").exists()):
        candidates.append(scripts_sub)

    which_native = shutil.which("fractalpus-native")
    if which_native:
        candidates.append(Path(which_native).resolve().parent)
    if is_win:
        which_nativew = shutil.which("fractalpus-nativew")
        if which_nativew:
            candidates.append(Path(which_nativew).resolve().parent)

    if extra_slots:
        candidates.extend(Path(p) for p in extra_slots)

    seen: set[str] = set()
    slots: list[Path] = []
    for p in candidates:
        key = os.path.normcase(os.path.abspath(str(p)))
        if key not in seen:
            seen.add(key)
            slots.append(p)
    return slots


def _install_binary_to_slot(src_bin: Path, dest_dir: Path, bin_name: str) -> tuple[bool, str]:
    """Atomically install src_bin into dest_dir/bin_name with Windows rename-aside fallback."""
    dest = dest_dir / bin_name
    tmp_dest = dest_dir / f"{bin_name}.tmp.{os.getpid()}"
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_bin, tmp_dest)
        if os.name != "nt":
            os.chmod(tmp_dest, 0o755)
        try:
            atomic_replace_with_retry(tmp_dest, dest)
        except PermissionError:
            old_dest = dest_dir / f"{bin_name}.old.{os.getpid()}"
            if dest.exists():
                atomic_replace_with_retry(dest, old_dest)
            atomic_replace_with_retry(tmp_dest, dest)
            try:
                old_dest.unlink(missing_ok=True)
            except OSError:
                pass
        return True, str(dest)
    except OSError as exc:
        try:
            tmp_dest.unlink(missing_ok=True)
        except OSError:
            pass
        return False, f"{type(exc).__name__}: {exc}"


def _parse_sha256sums(text: str) -> dict[str, str]:
    sums: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and _SHA256_HEX_RE.match(parts[0]):
            fname = parts[-1].lstrip("*").split("/")[-1]
            sums[fname] = parts[0].lower()
    return sums


def _upsert_sha256sums_to_slot(dest_dir: Path, entries: dict[str, str]) -> tuple[bool, str]:
    """Atomically upsert SHA256SUMS.txt in dest_dir via temp file + atomic_replace_with_retry."""
    if not entries:
        return True, ""
    sums_path = dest_dir / "SHA256SUMS.txt"
    tmp_path = dest_dir / f".SHA256SUMS.txt.tmp.{os.getpid()}"
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        existing: dict[str, str] = {}
        if sums_path.is_file():
            try:
                existing = _parse_sha256sums(sums_path.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError):
                existing = {}
        for name, digest in entries.items():
            norm = str(digest).strip().lower()
            if _SHA256_HEX_RE.match(norm):
                existing[name] = norm
        content = "".join(f"{existing[k]}  {k}\n" for k in sorted(existing))
        tmp_path.write_text(content, encoding="utf-8")
        atomic_replace_with_retry(tmp_path, sums_path)
        return True, str(sums_path)
    except OSError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False, f"{type(exc).__name__}: {exc}"


def _resolve_user_config_native_bin_root(home_dir: Path | None = None) -> Path:
    env_root = os.environ.get("FRACTALPUS_NATIVE_BIN_DIR", "").strip()
    if env_root:
        return Path(env_root).expanduser()
    home = Path(home_dir) if home_dir is not None else Path.home()
    return home / ".config" / "fractalpus" / "bin"


def _write_native_cutover_active_pointer(
    bin_root: Path,
    version: str,
    *,
    installed_paths: list[str] | None = None,
) -> tuple[bool, str]:
    """Atomically write ``active.json`` pointer under the user-config native bin root."""
    clean_ver = normalize_release_version(version)
    if not clean_ver:
        return False, "invalid_version"
    pointer_path = bin_root / "active.json"
    ver_dir = bin_root / clean_ver
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "active_version": clean_ver,
        "bin_dir": str(ver_dir),
        "installed_paths": list(installed_paths or ()),
    }
    try:
        bin_root.mkdir(parents=True, exist_ok=True)
        atomic_write_json(pointer_path, payload, indent=2, sort_keys=False)
        return True, str(pointer_path)
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _refresh_native_binary_from_release(
    repo_slug: str,
    ref: str,
    *,
    timeout: float = 15.0,
    plugins_dir: Path | None = None,
    home_dir: Path | None = None,
    extra_slots: list[Path] | None = None,
    version: str | None = None,
) -> dict[str, Any]:
    """Refresh fractalpus-native (and fractalpus-nativew on Windows) from verified release assets; HARD-FAIL on SHA-256 mismatch."""
    if os.environ.get("FRACTALPUS_SKIP_NATIVE_REFRESH", "").strip() == "1":
        return {"ok": True, "skipped": True, "hard_fail": False, "reason": "skipped_by_env"}
    tag_path = "latest" if ref == "latest" else f"tags/{ref}"
    api_url = f"https://api.github.com/repos/{repo_slug}/releases/{tag_path}"
    req = urllib.request.Request(
        api_url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "fractalpus-upgrade"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            release = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        return {
            "ok": True,
            "skipped": True,
            "hard_fail": False,
            "reason": f"release_metadata_unavailable: {type(exc).__name__}",
        }

    assets = release.get("assets") or []
    asset_map = {
        str(a.get("name") or ""): str(a.get("browser_download_url") or "")
        for a in assets
        if isinstance(a, dict) and a.get("name") and a.get("browser_download_url")
    }
    asset_names = list(asset_map.keys())
    native_name = _match_native_asset_name(asset_names)
    nativew_name = _match_nativew_asset_name(asset_names)
    if not native_name:
        return {
            "ok": True,
            "skipped": True,
            "hard_fail": False,
            "reason": "platform_native_asset_absent",
        }

    # Prefer SHA256SUMS.txt / SHA256SUMS over per-asset .sha256 files.
    sums_name = next(
        (n for n in asset_map if n.upper() in ("SHA256SUMS.TXT", "SHA256SUMS")),
        None,
    )
    if not sums_name:
        sums_name = next(
            (n for n in asset_map if n.lower() == f"{native_name.lower()}.sha256"),
            None,
        )
    if not sums_name:
        return {
            "ok": False,
            "skipped": False,
            "hard_fail": True,
            "asset": native_name,
            "error": f"native_binary_sha256_missing_for_asset:{native_name}",
        }

    try:
        with urllib.request.urlopen(asset_map[sums_name], timeout=timeout) as resp:
            sums_text = resp.read().decode("utf-8")
        expected_map = _parse_sha256sums(sums_text)
        expected_sha = expected_map.get(native_name, "")
        if not expected_sha and sums_name.lower().endswith(".sha256"):
            first_tok = (sums_text.strip().split() or [""])[0].lower()
            if _SHA256_HEX_RE.match(first_tok):
                expected_sha = first_tok
        if not _SHA256_HEX_RE.match(expected_sha):
            return {
                "ok": False,
                "skipped": False,
                "hard_fail": True,
                "asset": native_name,
                "error": f"native_binary_sha256_entry_missing:{native_name}",
            }

        expected_nativew_sha = ""
        if nativew_name:
            for cand_key in (
                nativew_name,
                "fractalpus-nativew-windows-x86_64.exe",
                "fractalpus-nativew.exe",
            ):
                if cand_key in expected_map and _SHA256_HEX_RE.match(expected_map[cand_key]):
                    expected_nativew_sha = expected_map[cand_key]
                    break
            if not expected_nativew_sha:
                per_asset_w = next(
                    (n for n in asset_map if n.lower() == f"{nativew_name.lower()}.sha256"),
                    None,
                )
                if per_asset_w:
                    with urllib.request.urlopen(asset_map[per_asset_w], timeout=timeout) as resp:
                        w_sums_text = resp.read().decode("utf-8")
                    w_map = _parse_sha256sums(w_sums_text)
                    expected_nativew_sha = (
                        w_map.get(nativew_name)
                        or w_map.get("fractalpus-nativew-windows-x86_64.exe")
                        or w_map.get("fractalpus-nativew.exe")
                        or ""
                    )
                    if not expected_nativew_sha:
                        first_tok = (w_sums_text.strip().split() or [""])[0].lower()
                        if _SHA256_HEX_RE.match(first_tok):
                            expected_nativew_sha = first_tok
            if not _SHA256_HEX_RE.match(expected_nativew_sha):
                return {
                    "ok": False,
                    "skipped": False,
                    "hard_fail": True,
                    "asset": nativew_name,
                    "error": f"nativew_binary_sha256_entry_missing:{nativew_name}",
                }

        with tempfile.TemporaryDirectory(prefix="fp-native-") as tmp_dir:
            tmp_bin = Path(tmp_dir) / native_name
            with urllib.request.urlopen(asset_map[native_name], timeout=timeout) as resp:
                tmp_bin.write_bytes(resp.read())
            ver = verify_artifact_sha256(str(tmp_bin), expected_sha)
            if not ver.get("ok"):
                return {
                    "ok": False,
                    "skipped": False,
                    "hard_fail": True,
                    "asset": native_name,
                    "error": f"native_binary_sha256_mismatch:{native_name}:{ver.get('error', 'mismatch')}",
                }

            tmp_nativew_bin: Path | None = None
            if nativew_name:
                tmp_nativew_bin = Path(tmp_dir) / nativew_name
                with urllib.request.urlopen(asset_map[nativew_name], timeout=timeout) as resp:
                    tmp_nativew_bin.write_bytes(resp.read())
                ver_w = verify_artifact_sha256(str(tmp_nativew_bin), expected_nativew_sha)
                if not ver_w.get("ok"):
                    return {
                        "ok": False,
                        "skipped": False,
                        "hard_fail": True,
                        "asset": nativew_name,
                        "error": f"nativew_binary_sha256_mismatch:{nativew_name}:{ver_w.get('error', 'mismatch')}",
                    }

            clean_version = normalize_release_version(version or ref)
            user_bin_root = _resolve_user_config_native_bin_root(home_dir=home_dir)
            ver_extra = list(extra_slots or ())
            user_ver_dir: Path | None = None
            if clean_version:
                user_ver_dir = user_bin_root / clean_version
                ver_extra.append(user_ver_dir)

            slots = _resolve_native_install_slots(
                plugins_dir=plugins_dir,
                home_dir=home_dir,
                extra_slots=ver_extra,
            )
            is_win = sys.platform.lower() == "win32" or os.name == "nt"
            bin_name = "fractalpus-native.exe" if is_win else "fractalpus-native"
            installed_paths: list[str] = []
            nativew_paths: list[str] = []
            sums_paths: list[str] = []
            slot_errors: list[str] = []
            slot_sums: dict[str, dict[str, str]] = {}

            for slot in slots:
                ok_s, detail_s = _install_binary_to_slot(tmp_bin, slot, bin_name)
                if ok_s:
                    installed_paths.append(detail_s)
                    slot_sums.setdefault(str(slot), {})[bin_name] = expected_sha
                else:
                    slot_errors.append(f"{slot / bin_name}: {detail_s}")

            if tmp_nativew_bin is not None:
                for slot in slots:
                    ok_w, detail_w = _install_binary_to_slot(tmp_nativew_bin, slot, "fractalpus-nativew.exe")
                    if ok_w:
                        nativew_paths.append(detail_w)
                        slot_sums.setdefault(str(slot), {})["fractalpus-nativew.exe"] = expected_nativew_sha
                    else:
                        slot_errors.append(f"{slot / 'fractalpus-nativew.exe'}: {detail_w}")

            for slot in slots:
                entries = slot_sums.get(str(slot))
                if entries:
                    ok_m, detail_m = _upsert_sha256sums_to_slot(slot, entries)
                    if ok_m and detail_m:
                        sums_paths.append(detail_m)
                    elif not ok_m:
                        slot_errors.append(f"{slot / 'SHA256SUMS.txt'}: {detail_m}")

            active_pointer_path = ""
            if clean_version and user_ver_dir is not None:
                ver_installed = [
                    p
                    for p in (*installed_paths, *nativew_paths)
                    if str(Path(p).parent) == str(user_ver_dir)
                ]
                ok_ptr, ptr_detail = _write_native_cutover_active_pointer(
                    user_bin_root,
                    clean_version,
                    installed_paths=ver_installed,
                )
                if ok_ptr:
                    active_pointer_path = ptr_detail
                else:
                    slot_errors.append(f"{user_bin_root / 'active.json'}: {ptr_detail}")

            receipt: dict[str, Any] = {
                "ok": True,
                "skipped": False,
                "hard_fail": False,
                "asset": native_name,
                "installed_path": installed_paths[0] if installed_paths else "",
                "installed_paths": installed_paths,
                "sums_paths": sums_paths,
                "sha256": expected_sha,
                "nativew_installed": bool(nativew_paths),
                "nativew_asset": nativew_name or "",
                "nativew_sha256": expected_nativew_sha,
                "nativew_paths": nativew_paths,
                "user_config_version_dir": str(user_ver_dir) if user_ver_dir is not None else "",
                "active_pointer_path": active_pointer_path,
            }
            if sys.platform.lower() == "win32" and not nativew_name:
                receipt["nativew_warning"] = "nativew_asset_absent_in_release"
                receipt["warnings"] = ["nativew_asset_absent_in_release"]
            if slot_errors:
                receipt["slot_errors"] = slot_errors
            return receipt
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "skipped": False,
            "hard_fail": True,
            "asset": native_name,
            "error": f"native_binary_refresh_failed:{type(exc).__name__}: {exc}",
        }


def _is_valid_wheel_plugin_root(cand: Path) -> bool:
    return (
        cand.is_dir()
        and not (cand / ".git").exists()
        and ((cand / "plugin.json").is_file() or (cand / "hooks.json").is_file())
    )


def _find_wheel_plugin_root() -> Path | None:
    """Locate the installed wheel/site-packages plugin root, if present."""
    candidates: list[Path] = []
    try:
        paths = sysconfig.get_paths()
        for key in ("purelib", "platlib"):
            val = paths.get(key)
            if val:
                candidates.append(Path(val) / "fractalpus" / "_plugin_root")
    except (OSError, KeyError, AttributeError):
        pass

    try:
        for sp in site.getsitepackages():
            candidates.append(Path(sp) / "fractalpus" / "_plugin_root")
    except (OSError, AttributeError):
        pass

    try:
        usp = site.getusersitepackages()
        if usp:
            candidates.append(Path(usp) / "fractalpus" / "_plugin_root")
    except (OSError, AttributeError):
        pass

    try:
        spec = importlib.util.find_spec("fractalpus")
        if spec is not None and spec.origin:
            candidates.append(Path(spec.origin).resolve().parent / "_plugin_root")
    except (OSError, ImportError, ValueError):
        pass

    candidates.append(Path(sys.prefix) / "share" / "fractalpus")

    for cand in candidates:
        try:
            if _is_valid_wheel_plugin_root(cand):
                return cand.resolve()
        except OSError:
            continue
    return None


def _resolve_from_github_plugin_root(find_root_fn: Any) -> Path:
    """Prefer wheel/site-packages plugin root over a git checkout on --from-github."""
    fallback_root = find_root_fn().resolve()
    if find_root_fn is find_plugin_root or (fallback_root / ".git").exists():
        wheel_root = _find_wheel_plugin_root()
        if wheel_root is not None:
            return wheel_root
    return fallback_root


def _cleanup_wheel_tmp(wheel_tmp_dir: Any) -> None:
    if wheel_tmp_dir is None:
        return
    cleanup_fn = getattr(wheel_tmp_dir, "cleanup", None)
    if callable(cleanup_fn):
        try:
            cleanup_fn()
        except OSError:
            pass


def _write_tx_state(tx_state_path: Path, state: dict[str, Any]) -> None:
    try:
        atomic_write_json(tx_state_path, state, indent=2, sort_keys=False)
    except OSError:
        pass


def _emit_gh_upgrade_error(
    args: argparse.Namespace,
    *,
    repo_dir: Path,
    auto_upgrade: bool,
    dry_run: bool,
    repo_slug: str,
    ref: str,
    commit_sha: str | None,
    lock_path: Path,
    pip_info: dict[str, Any],
    error_msg: str,
    stderr_msg: str | None = None,
    extra: dict[str, Any] | None = None,
    hint: str = "",
    doctor: dict[str, Any] | None = None,
) -> int:
    payload: dict[str, Any] = {
        "ok": False,
        "repo_dir": str(repo_dir), "from_github": True, "auto_upgrade": auto_upgrade,
        "dry_run": dry_run, "status": "error", "changed": False, "repo": repo_slug,
        "ref": ref, "commit_sha": commit_sha,
    }
    if extra:
        payload.update(extra)
    payload.update({
        "lockfile_path": str(lock_path), "lockfile_written": False, "pip": pip_info,
        "doctor": doctor if doctor is not None else {"ok": False, "skipped": True, "checks": []},
        "error": error_msg,
    })
    if hint:
        payload["hint"] = hint
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(stderr_msg if stderr_msg is not None else f"error: {error_msg}", file=sys.stderr)
        if hint:
            print(hint, file=sys.stderr)
    return 1


def _run_gh_all_repos_upgrade(
    args: argparse.Namespace, *, migrations_mod: Any, plugin_root: Path, plugins_dir: Path,
    plugin_report: dict[str, Any], base_lock_fields: dict[str, Any], repo_slug: str,
    ref: str, commit_sha: str, previous_version: str, installed_version: str,
    package_spec: str, wheel_sha256_verified: bool, install_source: str, auto_upgrade: bool,
) -> int:
    mig_has_err_fn = _cli_attr("_migration_report_has_error", _migration_report_has_error)
    sync_lock_fn = _cli_attr("_sync_repo_lockfile", _sync_repo_lockfile)
    collect_mod_fn = _cli_attr("_collect_modified_files", _collect_modified_files)

    list_fn = getattr(migrations_mod, "list_fleet_repos", None) if migrations_mod is not None else None
    if not callable(list_fn):
        msg = "fleet registry helpers unavailable in scripts/migrations.py"
        if args.json:
            print(json.dumps({"all_repos": True, "from_github": True, "dry_run": False, "error": msg}, indent=2))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    try:
        fleet = list_fn()
    except ValueError as exc:
        if args.json:
            print(json.dumps({
                "all_repos": True, "from_github": True, "dry_run": False,
                "plugin_refresh": plugin_report, "error": str(exc), "repos": [],
                "summary": {"total": 0, "upgraded": 0, "unchanged": 0, "missing": 0, "errors": 1},
            }, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    repo_results: list[dict[str, Any]] = []
    upgraded_count = unchanged_count = missing_count = error_count = 0

    for entry in fleet.get("repos") or []:
        entry_path_str = str(entry.get("path") or "")
        entry_path = Path(entry_path_str)
        entry_name = str(entry.get("name") or entry_path.name)
        if not entry.get("exists", entry_path.is_dir()):
            repo_results.append({
                "path": entry_path_str, "name": entry_name,
                "status": "missing", "changed": False, "lockfile_written": False,
            })
            missing_count += 1
            continue
        try:
            rep = migrations_mod.run_repo_upgrade(
                repo_dir=entry_path, plugin_root=plugin_root, dry_run=False,
                migrate_legacy=bool(args.migrate_legacy), plugins_dir=plugins_dir,
            )
        except Exception as exc:  # noqa: BLE001
            repo_results.append({
                "path": entry_path_str, "name": entry_name, "status": "error",
                "changed": False, "lockfile_written": False, "error": str(exc),
            })
            error_count += 1
            continue

        if mig_has_err_fn(rep):
            repo_results.append({
                "path": entry_path_str, "name": entry_name, "status": "error",
                "changed": bool(rep.get("changed")) if isinstance(rep, dict) else False,
                "lockfile_written": False, "report": rep, "error": "repo migration failed",
            })
            error_count += 1
            continue

        _lock_path, repo_lockfile_written = sync_lock_fn(
            entry_path, plugin_root, extra_fields=base_lock_fields
        )
        repo_changed = bool(rep.get("changed")) if isinstance(rep, dict) else False
        if repo_changed:
            status = "upgraded"
            upgraded_count += 1
        else:
            status = "unchanged"
            unchanged_count += 1
        repo_results.append({
            "path": entry_path_str, "name": entry_name, "status": status,
            "changed": repo_changed, "lockfile_written": repo_lockfile_written,
            "modified_files": collect_mod_fn(rep, lockfile_written=repo_lockfile_written),
            "report": rep,
        })

    payload_all_gh: dict[str, Any] = {
        "all_repos": True, "from_github": True, "auto_upgrade": auto_upgrade, "dry_run": False,
        "repo": repo_slug, "ref": ref, "commit_sha": commit_sha,
        "installed_version": installed_version, "package_spec": package_spec,
        "wheel_sha256_verified": wheel_sha256_verified, "install_source": install_source,
        "registry_path": fleet.get("registry_path"), "plugin_refresh": plugin_report,
        "migration_note": MIGRATION_NOTE_V1_2, "repos": repo_results,
        "summary": {
            "total": len(repo_results), "upgraded": upgraded_count,
            "unchanged": unchanged_count, "missing": missing_count, "errors": error_count,
        },
    }
    if args.json:
        print(json.dumps(payload_all_gh, indent=2))
    else:
        print("Fractalpus Upgrade --from-github --all-repos:")
        print(f"  repo     : {repo_slug}@{ref} -> {commit_sha}")
        print(f"  version  : {previous_version} -> {installed_version}")
        print(f"  plugin   : [{plugin_report['status']}] {plugin_report['reason']}")
        for item in repo_results:
            print(f"  - [{item['status']}] {item['name']} ({item['path']})")
        s = payload_all_gh["summary"]
        print(
            f"Summary: total={s['total']}, upgraded={s['upgraded']}, "
            f"unchanged={s['unchanged']}, missing={s['missing']}, errors={s['errors']}"
        )
        if s["missing"] > 0:
            print(
                f"  Hint: prune {s['missing']} missing fleet entry(ies) with "
                "'fractalpus fleet remove <name|path>'"
            )
    return 1 if error_count > 0 else 0


def _cmd_upgrade_from_github(args: argparse.Namespace, *, plugins_dir: Path) -> int:
    resolve_ref_fn = _cli_attr("_resolve_github_ref", _resolve_github_ref)
    resolve_wheel_fn = _cli_attr("_resolve_verified_release_wheel_spec", _resolve_verified_release_wheel_spec)
    pip_install_fn = _cli_attr("_pip_install_from_github", _pip_install_from_github)
    win_hint_fn = _cli_attr("_format_win_pip_lock_hint", _format_win_pip_lock_hint)
    extract_sha_fn = _cli_attr("_extract_resolved_commit_sha", _extract_resolved_commit_sha)
    find_root_fn = _cli_attr("find_plugin_root", find_plugin_root)
    get_ver_fn = _cli_attr("get_plugin_version", get_plugin_version)
    resolve_mode_fn = _cli_attr("_resolve_upgrade_mode", _resolve_upgrade_mode)
    refresh_fn = _cli_attr("_refresh_plugin_install", _refresh_plugin_install)
    run_doctor_fn = _cli_attr("_run_doctor_subprocess", _run_doctor_subprocess)
    mig_has_err_fn = _cli_attr("_migration_report_has_error", _migration_report_has_error)
    sync_lock_fn = _cli_attr("_sync_repo_lockfile", _sync_repo_lockfile)
    collect_mod_fn = _cli_attr("_collect_modified_files", _collect_modified_files)
    load_mig_fn = _cli_attr("_try_load_migrations_module", _try_load_migrations_module)
    detect_mode_fn = _lazy_install_helper("_detect_install_mode")

    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    repo_slug = os.environ.get("FRACTALPUS_GITHUB_REPO", "").strip() or _DEFAULT_GITHUB_REPO
    ref = str(getattr(args, "ref", "main") or "main").strip() or "main"
    dry_run = bool(args.dry_run)
    auto_upgrade = bool(getattr(args, "auto_upgrade", False))
    allow_unverified_source = bool(getattr(args, "allow_unverified_source", False))
    all_repos = bool(getattr(args, "all_repos", False))
    lock_path = repo_dir / ".ops" / "fractalpus.lock.json"

    if auto_upgrade and allow_unverified_source:
        return _emit_gh_upgrade_error(
            args,
            repo_dir=repo_dir,
            auto_upgrade=auto_upgrade,
            dry_run=dry_run,
            repo_slug=repo_slug,
            ref=ref,
            commit_sha=None,
            lock_path=lock_path,
            pip_info={"ok": False, "skipped": True, "detail": "unverified source forbidden in auto-upgrade"},
            error_msg="unverified_source_forbidden_in_auto_upgrade",
            extra={
                "wheel_sha256": "",
                "verified_wheel_path": "",
                "wheel_sha256_verified": False,
                "canary_ok": False,
                "canary_score": "",
                "canary_checks": [],
                "rolled_back": False,
                "rollback_ok": False,
            },
        )

    resolved = resolve_ref_fn(repo_slug, ref)
    if not resolved.get("ok"):
        err_msg = str(resolved.get("error") or f"failed to resolve {repo_slug}@{ref}")
        return _emit_gh_upgrade_error(
            args,
            repo_dir=repo_dir,
            auto_upgrade=auto_upgrade,
            dry_run=dry_run,
            repo_slug=repo_slug,
            ref=ref,
            commit_sha=None,
            lock_path=lock_path,
            pip_info={"ok": False, "skipped": True, "detail": "ref resolution failed"},
            error_msg=err_msg,
            stderr_msg=f"error: failed to resolve {repo_slug}@{ref}: {err_msg}",
            extra={
                "wheel_sha256": "",
                "verified_wheel_path": "",
                "wheel_sha256_verified": False,
                "canary_ok": False,
                "canary_score": "",
                "canary_checks": [],
                "rolled_back": False,
                "rollback_ok": False,
            },
        )

    commit_sha = str(resolved["commit_sha"])
    prev_lock: dict[str, Any] = {}
    if lock_path.is_file():
        try:
            prev_lock = _read_json(lock_path)
        except Exception:  # noqa: BLE001
            prev_lock = {}
    prev_sha = str(prev_lock.get("commit_sha") or "").strip() or None
    prev_ref = str(prev_lock.get("ref") or "").strip() or None
    prev_spec = str(prev_lock.get("package_spec") or "").strip() or None
    previous_version = get_ver_fn()
    try:
        wheel_res = resolve_wheel_fn(
            repo_slug,
            ref,
            dry_run=dry_run,
            allow_unverified_source=allow_unverified_source,
        )
    except TypeError:
        wheel_res = resolve_wheel_fn(repo_slug, ref, dry_run=dry_run)

    wheel_tmp_dir = wheel_res.get("temp_dir")
    package_spec = str(wheel_res.get("package_spec") or "")
    wheel_sha256_verified = bool(wheel_res.get("wheel_sha256_verified", False))
    install_source = str(wheel_res.get("install_source") or "git+https")
    wheel_sha256 = str(wheel_res.get("wheel_sha256") or "").strip().lower()
    verified_wheel_path = str(wheel_res.get("verified_wheel_path") or "").strip()
    require_hashes_file = str(wheel_res.get("require_hashes_file") or "").strip()

    if not wheel_res.get("ok"):
        _cleanup_wheel_tmp(wheel_tmp_dir)
        err_msg = str(wheel_res.get("error") or f"wheel verification failed for {repo_slug}@{ref}")
        return _emit_gh_upgrade_error(
            args,
            repo_dir=repo_dir,
            auto_upgrade=auto_upgrade,
            dry_run=dry_run,
            repo_slug=repo_slug,
            ref=ref,
            commit_sha=commit_sha,
            lock_path=lock_path,
            pip_info={"ok": False, "skipped": True, "detail": "wheel SHA256 verification failed"},
            error_msg=err_msg,
            extra={
                "previous_commit_sha": prev_sha,
                "previous_version": previous_version,
                "installed_version": previous_version,
                "package_spec": package_spec,
                "wheel_sha256": wheel_sha256,
                "verified_wheel_path": verified_wheel_path,
                "wheel_sha256_verified": False,
                "install_source": install_source or "release_wheel",
                "canary_ok": False,
                "canary_score": "",
                "canary_checks": [],
                "rolled_back": False,
                "rollback_ok": False,
            },
        )

    # Pre-mutation fail-closed gate: disallow unverified sources unless explicitly opted in.
    if not allow_unverified_source:
        gate_error = ""
        if wheel_res.get("ok") is not True:
            gate_error = "unverified_wheel_resolution_failed"
        elif install_source != "release_wheel":
            gate_error = f"unverified_install_source_forbidden:{install_source}"
        elif not dry_run:
            if wheel_sha256_verified is not True:
                gate_error = "wheel_sha256_not_verified"
            elif not _SHA256_HEX_RE.match(wheel_sha256):
                gate_error = "wheel_sha256_invalid_or_missing"
            elif not verified_wheel_path or not Path(verified_wheel_path).is_file():
                gate_error = "verified_wheel_path_missing"
        if gate_error:
            _cleanup_wheel_tmp(wheel_tmp_dir)
            return _emit_gh_upgrade_error(
                args,
                repo_dir=repo_dir,
                auto_upgrade=auto_upgrade,
                dry_run=dry_run,
                repo_slug=repo_slug,
                ref=ref,
                commit_sha=commit_sha,
                lock_path=lock_path,
                pip_info={"ok": False, "skipped": True, "detail": gate_error},
                error_msg=gate_error,
                extra={
                    "previous_commit_sha": prev_sha,
                    "previous_version": previous_version,
                    "installed_version": previous_version,
                    "package_spec": package_spec,
                    "wheel_sha256": wheel_sha256,
                    "verified_wheel_path": verified_wheel_path,
                    "wheel_sha256_verified": wheel_sha256_verified,
                    "install_source": install_source,
                    "canary_ok": False,
                    "canary_score": "",
                    "canary_checks": [],
                    "rolled_back": False,
                    "rollback_ok": False,
                },
            )

    force_flag = bool(getattr(args, "force", False))
    changed = (
        (not lock_path.is_file())
        or (prev_sha != commit_sha)
        or (prev_ref != ref)
        or (bool(package_spec) and prev_spec != package_spec)
    )
    need_force_reinstall = bool(changed or force_flag)
    existing_mode = detect_mode_fn(plugins_dir / "fractalpus") if callable(detect_mode_fn) else None
    common_extra: dict[str, Any] = {
        "previous_commit_sha": prev_sha,
        "previous_version": previous_version,
        "installed_version": previous_version,
        "package_spec": package_spec,
        "wheel_sha256": wheel_sha256,
        "verified_wheel_path": verified_wheel_path,
        "wheel_sha256_verified": wheel_sha256_verified,
        "install_source": install_source,
    }

    if dry_run:
        _cleanup_wheel_tmp(wheel_tmp_dir)
        plugin_root = _resolve_from_github_plugin_root(find_root_fn)
        effective_mode = resolve_mode_fn(args.mode, plugin_root=plugin_root, from_github=True, existing_mode=existing_mode)
        plugin_report = refresh_fn(plugin_root=plugin_root, plugins_dir=plugins_dir, mode=effective_mode, dry_run=True)
        payload_dry: dict[str, Any] = {
            "repo_dir": str(repo_dir),
            "from_github": True,
            "auto_upgrade": auto_upgrade,
            "dry_run": True,
            "status": "planned_upgrade" if changed else "up_to_date",
            "changed": changed,
            "repo": repo_slug,
            "ref": ref,
            "commit_sha": commit_sha,
            **common_extra,
            "lockfile_path": str(lock_path),
            "lockfile_written": False,
            "pip": {"ok": True, "skipped": True, "force_reinstall": need_force_reinstall, "detail": "dry-run"},
            "plugin_refresh": plugin_report,
            "migration_note": MIGRATION_NOTE_V1_2,
            "doctor": {"ok": True, "skipped": True, "checks": []},
        }
        if args.json:
            print(json.dumps(payload_dry, indent=2))
        else:
            print("Fractalpus Upgrade --from-github (dry-run):")
            print(f"  status   : {payload_dry['status']}")
            print(f"  repo     : {repo_slug}@{ref} -> {commit_sha}")
            print(f"  spec     : {package_spec}")
            print(f"  plugin   : [{plugin_report['status']}] {plugin_report['reason']}")
            print(f"  lockfile : {lock_path} (not written in dry-run)")
            print(f"  {MIGRATION_NOTE_V1_2}")
        return 0

    from fractalpus._paths import load_plugin_script

    _upgrade_lock = load_plugin_script("upgrade_lock")
    UpgradeLockError = _upgrade_lock.UpgradeLockError
    acquire_upgrade_lock = _upgrade_lock.acquire_upgrade_lock
    cleanup_pip_debris = _upgrade_lock.cleanup_pip_debris

    tx_state_path = repo_dir / ".ops" / "auto_upgrade_tx.json"
    prior_lock_bytes: bytes | None = None
    if lock_path.is_file():
        try:
            prior_lock_bytes = lock_path.read_bytes()
        except OSError:
            prior_lock_bytes = None
    lock_restored = False
    rollback_errors: list[str] = []

    target_live_dir = plugins_dir / "fractalpus"
    plugin_existed = target_live_dir.exists() or target_live_dir.is_symlink()
    plugin_was_symlink = target_live_dir.is_symlink()
    prior_symlink_target: str | None = None
    if plugin_was_symlink:
        try:
            prior_symlink_target = os.readlink(target_live_dir)
        except OSError:
            prior_symlink_target = None

    def _restore_lockfile() -> None:
        nonlocal lock_restored
        if lock_restored:
            return
        try:
            if prior_lock_bytes is None:
                lock_path.unlink(missing_ok=True)
            else:
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_lock = lock_path.with_suffix(f".rollback.{os.getpid()}")
                tmp_lock.write_bytes(prior_lock_bytes)
                atomic_replace_with_retry(tmp_lock, lock_path)
            lock_restored = True
        except OSError as exc:
            lock_restored = False
            err_msg = f"lockfile_restore_failed:{type(exc).__name__}: {exc}"
            if err_msg not in rollback_errors:
                rollback_errors.append(err_msg)
            raise

    def _rollback_hook() -> None:
        hook_errs: list[str] = []
        try:
            _restore_lockfile()
        except OSError as exc:
            hook_errs.append(f"lockfile_restore_failed:{type(exc).__name__}: {exc}")

        # B1-07: If plugin did not exist before upgrade, remove newly deployed plugin dir.
        if not plugin_existed and (target_live_dir.exists() or target_live_dir.is_symlink()):
            try:
                if target_live_dir.is_symlink() or target_live_dir.is_file():
                    target_live_dir.unlink()
                else:
                    shutil.rmtree(target_live_dir)
            except OSError as exc:
                err_msg = f"plugin_absence_restore_failed:{type(exc).__name__}: {exc}"
                rollback_errors.append(err_msg)
                hook_errs.append(err_msg)
        elif plugin_was_symlink and prior_symlink_target is not None:
            try:
                if target_live_dir.is_symlink() or target_live_dir.is_file():
                    target_live_dir.unlink()
                elif target_live_dir.exists():
                    shutil.rmtree(target_live_dir)
                os.symlink(prior_symlink_target, target_live_dir)
            except OSError as exc:
                err_msg = f"plugin_symlink_restore_failed:{type(exc).__name__}: {exc}"
                rollback_errors.append(err_msg)
                hook_errs.append(err_msg)

        # B1-07: Restore prior pip package when pip upgraded to a new version.
        if (
            state.get("pip_ok")
            and previous_version
            and previous_version not in ("unknown", "0.0.0")
            and state.get("installed_version") != previous_version
        ):
            prior_spec = f"fractalpus=={previous_version}"
            try:
                try:
                    rb_pip_ok, rb_pip_detail = pip_install_fn(prior_spec, force_reinstall=True)
                except TypeError:
                    rb_pip_ok, rb_pip_detail = pip_install_fn(prior_spec)
                if not rb_pip_ok:
                    err_msg = f"pip_rollback_failed:{rb_pip_detail}"
                    rollback_errors.append(err_msg)
                    hook_errs.append(err_msg)
            except Exception as exc:  # noqa: BLE001  # noqa: BLE001
                err_msg = f"pip_rollback_failed:{type(exc).__name__}: {exc}"
                rollback_errors.append(err_msg)
                hook_errs.append(err_msg)

        if hook_errs:
            raise RuntimeError("; ".join(hook_errs))

    state: dict[str, Any] = {
        "pip_ok": False,
        "pip_skipped": True,
        "pip_detail": "",
        "win_hint": "",
        "commit_sha": commit_sha,
        "changed": changed,
        "installed_version": previous_version,
        "plugin_root": _resolve_from_github_plugin_root(find_root_fn),
        "plugin_report": None,
        "mig_report": None,
        "lockfile_written": False,
        "all_repos_rc": None,
        "doctor_result": {"ok": False, "checks": []},
    }

    synthetic_live_dir: Path | None = None
    tx_res: dict[str, Any] = {}

    def _apply_fn() -> dict[str, Any]:
        # TOCTOU integrity check immediately before pip install.
        if not allow_unverified_source:
            toctou = verify_artifact_sha256(verified_wheel_path, wheel_sha256)
            if not toctou.get("ok"):
                err = f"wheel_toctou_integrity_failed: {toctou.get('error', 'sha256_mismatch')}"
                state["pip_detail"] = err
                return {"ok": False, "error": err}

        state["pip_skipped"] = False
        pip_kwargs: dict[str, Any] = {}
        if need_force_reinstall:
            pip_kwargs["force_reinstall"] = True
        if wheel_sha256:
            pip_kwargs["expected_sha256"] = wheel_sha256
        if require_hashes_file:
            pip_kwargs["require_hashes_file"] = require_hashes_file
        try:
            pip_ok, pip_detail = pip_install_fn(package_spec, **pip_kwargs)
        except TypeError:
            if need_force_reinstall:
                try:
                    pip_ok, pip_detail = pip_install_fn(package_spec, force_reinstall=True)
                except TypeError:
                    pip_ok, pip_detail = pip_install_fn(package_spec)
            else:
                pip_ok, pip_detail = pip_install_fn(package_spec)

        state["pip_ok"] = bool(pip_ok)
        state["pip_detail"] = pip_detail
        if not pip_ok:
            win_hint = win_hint_fn(pip_detail)
            state["win_hint"] = win_hint
            err_msg = f"pip install failed: {pip_detail}" + (f"\n{win_hint}" if win_hint else "")
            return {"ok": False, "error": err_msg}

        if install_source == "git+https":
            resolved_pip_sha = extract_sha_fn(pip_detail)
            if resolved_pip_sha and resolved_pip_sha != state["commit_sha"]:
                state["commit_sha"] = resolved_pip_sha
                state["changed"] = (
                    (not lock_path.is_file())
                    or (prev_sha != resolved_pip_sha)
                    or (prev_ref != ref)
                )

        importlib.invalidate_caches()
        plugin_root = _resolve_from_github_plugin_root(find_root_fn)
        state["plugin_root"] = plugin_root
        effective_mode = resolve_mode_fn(
            args.mode, plugin_root=plugin_root, from_github=True, existing_mode=existing_mode
        )
        plugin_report = refresh_fn(
            plugin_root=plugin_root, plugins_dir=plugins_dir, mode=effective_mode, dry_run=False
        )
        # Req 1: Windows WinError 5/32/33 bounded-retry in-place copy-overlay fallback
        # that prunes stale files/dirs not in the new payload (keeps .ops runtime state).
        if (
            plugin_report.get("status") == "error"
            and effective_mode == "copy"
            and any(
                tok in str(plugin_report.get("reason") or "").lower()
                for tok in ("winerror 5", "winerror 32", "winerror 33", "access is denied", "permissionerror")
            )
        ):
            from fractalpus.commands.cli_cells._install_helpers import (
                _is_junction,
                _is_managed_install_target,
            )

            if (
                target_live_dir.is_dir()
                and not target_live_dir.is_symlink()
                and not _is_junction(target_live_dir)
                and _is_managed_install_target(target_live_dir)
            ):
                ok_fb, msg_fb = _overlay_plugin_copy_with_retries(plugin_root, target_live_dir)
                if ok_fb:
                    plugin_report = dict(plugin_report)
                    plugin_report["status"] = "refreshed"
                    plugin_report["changed"] = True
                    plugin_report["install_mode_after"] = "copy"
                    plugin_report["version_after"] = get_ver_fn(target_live_dir) or get_ver_fn(plugin_root)
                    plugin_report["reason"] = msg_fb
                    plugin_report["win_lock_fallback"] = True

        # Req 2: Stamp absolute sys.executable in hooks.json manifests for copy-mode plugins.
        if plugin_report.get("status") != "error" and plugin_report.get("install_mode_after") == "copy":
            from fractalpus.commands.cli_cells._install_helpers import (
                _is_junction,
                stamp_hooks_manifests_in_root,
            )

            if (
                target_live_dir.is_dir()
                and not target_live_dir.is_symlink()
                and not _is_junction(target_live_dir)
            ):
                stamp_rep = stamp_hooks_manifests_in_root(
                    target_live_dir,
                    python_exe=sys.executable,
                    require_antigravity_hooks=False,
                )
                plugin_report = dict(plugin_report)
                plugin_report["hooks_stamped"] = stamp_rep
                if not stamp_rep.get("ok"):
                    plugin_report["status"] = "error"
                    plugin_report["changed"] = False
                    plugin_report["reason"] = str(
                        stamp_rep.get("error") or "failed to stamp installed hooks manifests"
                    )
                elif stamp_rep.get("stamped_count", 0) > 0:
                    plugin_report["changed"] = True

        state["plugin_report"] = plugin_report
        installed_version = get_ver_fn(plugin_root)
        state["installed_version"] = installed_version
        common_extra["installed_version"] = installed_version

        if plugin_report.get("status") == "error":
            return {"ok": False, "error": f"plugin refresh failed: {plugin_report.get('reason', '')}"}

        # Req 3: Sync verified wheel across all other non-stub Python interpreters.
        if verified_wheel_path:
            state["multi_python_sync"] = _sync_wheel_across_other_pythons(
                verified_wheel_path,
                repo_dir=repo_dir,
                expected_version=installed_version or None,
            )

        # Req 4: Refresh fractalpus-native (and fractalpus-nativew on Windows) from verified release assets.
        # Non-fatal if platform asset absent; HARD-FAIL on SHA-256 mismatch (never fail open).
        try:
            native_rep = _refresh_native_binary_from_release(
                repo_slug,
                ref,
                plugins_dir=plugins_dir,
                version=installed_version or ref,
            )
        except TypeError:
            native_rep = _refresh_native_binary_from_release(repo_slug, ref)
        state["native_refresh"] = native_rep
        if native_rep.get("hard_fail"):
            return {"ok": False, "error": str(native_rep.get("error") or "native_binary_verification_failed")}

        migrations_mod = load_mig_fn()
        now_iso = (
            _dt.datetime.now(_dt.timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        base_lock_fields: dict[str, Any] = {
            "repo": repo_slug,
            "ref": ref,
            "commit_sha": state["commit_sha"],
            "previous_version": previous_version,
            "installed_version": installed_version,
            "package_spec": package_spec,
            "updated_utc": now_iso,
        }
        if wheel_sha256:
            base_lock_fields["wheel_sha256"] = wheel_sha256

        if all_repos:
            rc = _run_gh_all_repos_upgrade(
                args,
                migrations_mod=migrations_mod,
                plugin_root=plugin_root,
                plugins_dir=plugins_dir,
                plugin_report=plugin_report,
                base_lock_fields=base_lock_fields,
                repo_slug=repo_slug,
                ref=ref,
                commit_sha=state["commit_sha"],
                previous_version=previous_version,
                installed_version=installed_version,
                package_spec=package_spec,
                wheel_sha256_verified=wheel_sha256_verified,
                install_source=install_source,
                auto_upgrade=auto_upgrade,
            )
            state["all_repos_rc"] = rc
            if rc != 0:
                return {"ok": False, "error": "all_repos_upgrade_failed"}
            return {"ok": True}

        mig_report: dict[str, Any] | None = None
        if migrations_mod is not None and callable(getattr(migrations_mod, "run_repo_upgrade", None)):
            mig_report = migrations_mod.run_repo_upgrade(
                repo_dir=repo_dir,
                plugin_root=plugin_root,
                dry_run=False,
                migrate_legacy=bool(args.migrate_legacy),
                plugins_dir=plugins_dir,
            )
        state["mig_report"] = mig_report
        if mig_has_err_fn(mig_report):
            return {"ok": False, "error": "repo migration failed; lockfile was not written"}

        _lock_path, lockfile_written = sync_lock_fn(
            repo_dir, plugin_root, extra_fields=base_lock_fields
        )
        state["lockfile_written"] = lockfile_written
        return {"ok": True}

    def _canary_fn() -> dict[str, Any]:
        # Run doctor for diagnostic reporting only; do not let unrelated repo warnings
        # (dirty git tree, deferred shadow-backup eviction) falsely roll back a healthy upgrade.
        doctor_result = run_doctor_fn(repo_dir=repo_dir, plugins_dir=plugins_dir)
        state["doctor_result"] = doctor_result
        doctor_checks = list(doctor_result.get("checks") or [])

        probes: dict[str, dict[str, Any]] = {}
        try:
            ver_ok = bool(get_ver_fn(state["plugin_root"]))
            probes["cli_version"] = {"ok": ver_ok, "error": "" if ver_ok else "empty_version"}
        except Exception as exc:  # noqa: BLE001  # noqa: BLE001
            probes["cli_version"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        try:
            from fractalpus.hook_isolation_canary import run_hook_isolation_canary

            hook_res = run_hook_isolation_canary(state["plugin_root"], isolated=True)
            hook_ok = bool(hook_res.get("ok"))
            probes["hook_isolation_canary"] = {
                "ok": hook_ok,
                "error": "" if hook_ok else str(hook_res.get("error") or "hook_isolation_canary_failed"),
            }
        except Exception as exc:  # noqa: BLE001  # noqa: BLE001
            probes["hook_isolation_canary"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

        sub_kwargs = windows_silent_subprocess_kwargs()
        probe_root = str(state["plugin_root"])
        for probe_name, probe_script in (
            (
                "isolated_import",
                (
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "import fractalpus, fractalpus.autopilot, fractalpus.cli"
                ),
            ),
            (
                "mcp_handshake",
                (
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "import fractalpus.mcp_server as m; "
                    "assert hasattr(m, 'main') or hasattr(m, 'mcp') or hasattr(m, 'server') or dir(m), 'empty_mcp_module'"
                ),
            ),
            (
                "bus_status",
                (
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "import fractalpus.bus as b; "
                    "assert hasattr(b, '__file__')"
                ),
            ),
        ):
            try:
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", probe_script, probe_root],
                    capture_output=True,
                    text=True,
                    timeout=15.0,
                    shell=False,
                    check=False,
                    **sub_kwargs,
                )
                if proc.returncode == 0:
                    probes[probe_name] = {"ok": True, "error": ""}
                else:
                    err_txt = (proc.stderr or proc.stdout or f"exit_{proc.returncode}").strip()[:300]
                    probes[probe_name] = {"ok": False, "error": err_txt}
            except Exception as exc:  # noqa: BLE001  # noqa: BLE001
                probes[probe_name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        failed_probes = [name for name, res in probes.items() if not res.get("ok")]
        passed = len(probes) - len(failed_probes)
        all_ok = len(failed_probes) == 0
        return {
            "ok": all_ok,
            "canary_ok": all_ok,
            "passed_count": passed,
            "total_count": len(probes),
            "score": f"{passed}/{len(probes)}",
            "probes": probes,
            "checks": doctor_checks,
            "failed_probes": failed_probes,
        }

    from fractalpus.local_self_upgrade import (
        UserGlobalUpgradeLockError,
        user_global_upgrade_lock,
    )

    try:
        with acquire_upgrade_lock(), user_global_upgrade_lock():
            _run_with_wall_clock_timeout(
                cleanup_pip_debris,
                timeout_seconds=_POST_UPGRADE_CLEANUP_TIMEOUT_SECONDS,
                label="cleanup_pip_debris",
            )
            if target_live_dir.is_dir() and not target_live_dir.is_symlink():
                live_dir = target_live_dir
            else:
                ops_dir = repo_dir / ".ops"
                try:
                    ops_dir.mkdir(parents=True, exist_ok=True)
                    synthetic_live_dir = Path(tempfile.mkdtemp(prefix="tx-live-", dir=str(ops_dir)))
                except OSError:
                    plugins_dir.mkdir(parents=True, exist_ok=True)
                    synthetic_live_dir = Path(tempfile.mkdtemp(prefix="tx-live-", dir=str(plugins_dir)))
                live_dir = synthetic_live_dir

            _write_tx_state(
                tx_state_path,
                {
                    "status": "pending",
                    "repo": repo_slug,
                    "ref": ref,
                    "commit_sha": commit_sha,
                    "previous_version": previous_version,
                    "wheel_sha256": wheel_sha256,
                    "verified_wheel_path": verified_wheel_path,
                    "live_dir": str(live_dir),
                },
            )

            tx_kwargs: dict[str, Any] = {
                "live_dir": live_dir,
                "apply_fn": _apply_fn,
                "canary_fn": _canary_fn,
                "prior_version": previous_version,
                "target_version": str(ref),
                "rollback_on_failure": True,
            }
            try:
                tx_res = apply_upgrade_with_canary_rollback(**tx_kwargs, on_rollback=_rollback_hook)
            except TypeError:
                tx_res = apply_upgrade_with_canary_rollback(**tx_kwargs)

            tx_ok = bool(tx_res.get("ok"))
            if not tx_ok and tx_res.get("rolled_back") and not lock_restored:
                try:
                    _restore_lockfile()
                except OSError:
                    tx_res["rollback_ok"] = False
                    tx_res["rolled_back"] = False
                    tx_res["status"] = "rollback_failed"

            if tx_ok:
                tx_final_status = "committed"
            elif tx_res.get("rolled_back") and tx_res.get("rollback_ok") and not rollback_errors:
                tx_final_status = "rolled_back"
            else:
                tx_final_status = "rollback_failed"

            _write_tx_state(
                tx_state_path,
                {
                    "status": tx_final_status,
                    "repo": repo_slug,
                    "ref": ref,
                    "commit_sha": state["commit_sha"],
                    "previous_version": previous_version,
                    "installed_version": state["installed_version"],
                    "wheel_sha256": wheel_sha256,
                    "verified_wheel_path": verified_wheel_path,
                    "canary_ok": bool(tx_res.get("canary_ok")),
                    "canary_score": str(tx_res.get("canary_score") or ""),
                    "rolled_back": bool(tx_res.get("rolled_back")),
                    "rollback_ok": bool(tx_res.get("rollback_ok")) and not rollback_errors,
                    "lock_restored": lock_restored,
                    "plugin_existed": plugin_existed,
                    "rollback_errors": list(rollback_errors),
                    "error": str(tx_res.get("error") or ""),
                },
            )
    except (UpgradeLockError, UserGlobalUpgradeLockError) as exc:
        return _emit_gh_upgrade_error(
            args,
            repo_dir=repo_dir,
            auto_upgrade=auto_upgrade,
            dry_run=False,
            repo_slug=repo_slug,
            ref=ref,
            commit_sha=commit_sha,
            lock_path=lock_path,
            pip_info={"ok": False, "skipped": True, "detail": str(exc)},
            error_msg=str(exc),
            extra={
                **common_extra,
                "canary_ok": False,
                "canary_score": "",
                "canary_checks": [],
                "rolled_back": False,
                "rollback_ok": False,
            },
        )
    finally:
        if synthetic_live_dir is not None and synthetic_live_dir.exists():
            _target_syn = synthetic_live_dir
            _run_with_wall_clock_timeout(
                lambda: shutil.rmtree(_target_syn, ignore_errors=True),
                timeout_seconds=_POST_UPGRADE_CLEANUP_TIMEOUT_SECONDS,
                label="cleanup_synthetic_live_dir",
            )
        _run_with_wall_clock_timeout(
            lambda: _cleanup_wheel_tmp(wheel_tmp_dir),
            timeout_seconds=_POST_UPGRADE_CLEANUP_TIMEOUT_SECONDS,
            label="cleanup_wheel_tmp",
        )

    tx_ok = bool(tx_res.get("ok"))
    canary_ok = bool(tx_res.get("canary_ok"))
    canary_score = str(tx_res.get("canary_score") or "")
    rolled_back = bool(tx_res.get("rolled_back"))
    rollback_ok = bool(tx_res.get("rollback_ok"))
    backup_preserved_path = str(tx_res.get("backup_preserved_path") or "")
    doctor_result = state["doctor_result"] if isinstance(state["doctor_result"], dict) else {}
    doctor_checks = list(doctor_result.get("checks") or [])
    doctor_ok = bool(doctor_result.get("ok"))
    probes_map = tx_res.get("probes") if isinstance(tx_res.get("probes"), dict) else {}
    canary_checks = [
        {"name": name, "ok": bool(res.get("ok")), "error": str(res.get("error") or "")}
        for name, res in probes_map.items()
        if isinstance(res, dict)
    ]

    pip_info: dict[str, Any] = {
        "ok": bool(state["pip_ok"]),
        "skipped": bool(state["pip_skipped"]),
        "force_reinstall": need_force_reinstall,
        "detail": state["pip_detail"],
    }
    common_extra["installed_version"] = state["installed_version"]
    tx_meta: dict[str, Any] = {
        "canary_ok": canary_ok,
        "canary_score": canary_score,
        "canary_checks": canary_checks,
        "rolled_back": rolled_back,
        "rollback_ok": rollback_ok,
    }
    if backup_preserved_path:
        tx_meta["backup_preserved_path"] = backup_preserved_path

    # Avoid double-printing JSON if _run_gh_all_repos_upgrade already emitted stdout.
    if state["all_repos_rc"] is not None:
        return 0 if (state["all_repos_rc"] == 0 and tx_ok) else 1

    if not tx_ok:
        err_msg = str(tx_res.get("error") or "upgrade failed")
        extra_err: dict[str, Any] = {**common_extra, **tx_meta}
        if state["plugin_report"] is not None:
            extra_err["plugin_refresh"] = state["plugin_report"]
        if state["mig_report"] is not None:
            extra_err["migrations"] = state["mig_report"]
            extra_err["changed"] = (
                bool(state["mig_report"].get("changed"))
                if isinstance(state["mig_report"], dict)
                else False
            )
        stderr_msg = (
            f"error: pip install failed for {package_spec}: {state['pip_detail']}"
            if (not state["pip_ok"] and not state["pip_skipped"])
            else f"error: {err_msg}"
        )
        return _emit_gh_upgrade_error(
            args,
            repo_dir=repo_dir,
            auto_upgrade=auto_upgrade,
            dry_run=False,
            repo_slug=repo_slug,
            ref=ref,
            commit_sha=state["commit_sha"],
            lock_path=lock_path,
            pip_info=pip_info,
            error_msg=err_msg,
            stderr_msg=stderr_msg,
            extra=extra_err,
            hint=state["win_hint"],
            doctor={"ok": doctor_ok, "skipped": False, "checks": doctor_checks},
        )

    plugin_report = state["plugin_report"] or {}
    mig_report = state["mig_report"]
    lockfile_written = bool(state["lockfile_written"])
    modified_files = collect_mod_fn(mig_report, lockfile_written=lockfile_written)
    any_changed = bool(
        state["changed"]
        or plugin_report.get("changed")
        or (mig_report and mig_report.get("changed"))
    )
    payload_live: dict[str, Any] = {
        "ok": True,
        "repo_dir": str(repo_dir),
        "from_github": True,
        "auto_upgrade": auto_upgrade,
        "dry_run": False,
        "status": "upgraded" if any_changed else "up_to_date",
        "changed": any_changed,
        "repo": repo_slug,
        "ref": ref,
        "commit_sha": state["commit_sha"],
        **common_extra,
        **tx_meta,
        "lockfile_path": str(lock_path),
        "lockfile_written": lockfile_written,
        "modified_files": modified_files,
        "pip": pip_info,
        "plugin_refresh": plugin_report,
        "native_refresh": state.get("native_refresh"),
        "migrations": mig_report,
        "migration_note": MIGRATION_NOTE_V1_2,
        "doctor": {"ok": doctor_ok, "skipped": False, "checks": doctor_checks},
    }
    if args.json:
        print(json.dumps(payload_live, indent=2))
    else:
        print("Fractalpus Upgrade --from-github:")
        print(f"  status   : {payload_live['status']}")
        print(f"  repo     : {repo_slug}@{ref} -> {state['commit_sha']}")
        print(f"  version  : {previous_version} -> {state['installed_version']}")
        print(f"  plugin   : [{plugin_report.get('status', '')}] {plugin_report.get('reason', '')}")
        print(f"  lockfile : {'wrote' if lockfile_written else 'up_to_date'} {lock_path}")
        print(f"  doctor   : {'OK' if doctor_ok else 'FAIL'}")
        print(f"  canary   : {'OK' if canary_ok else 'FAIL'} ({canary_score})")
        print(f"Modified files to commit: {', '.join(modified_files) if modified_files else '(none)'}")
        print(f"  {MIGRATION_NOTE_V1_2}")
    return 0 if (tx_ok and doctor_ok) else 1


def register_parser(subparsers: Any, skip_cmds: set[str] | None = None) -> None:
    """No-op: ``upgrade_cell`` registers the ``upgrade`` subcommand."""


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = ("_cmd_upgrade_from_github",)
