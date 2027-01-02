"""Local self-upgrade apply, wheel install, native staging, and plugin swap helpers.

Extracted from ``fractalpus.local_self_upgrade`` via Strangler-Fig decomposition
(BH-18B #9588). Zero top-level imports of ``local_self_upgrade`` to avoid circular
imports; sibling lookups resolve lazily through ``_host()`` so existing monkeypatches
on ``fractalpus.local_self_upgrade.*`` remain 100% effective.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


def _host() -> Any:
    """Lazily resolve ``fractalpus.local_self_upgrade`` for monkeypatch-safe delegation."""
    from fractalpus import local_self_upgrade as host

    return host


def build_wheel_once(
    repo_root: Path | str,
    wheel_dir: Path | str,
    *,
    python_exe: str | None = None,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Build a single wheel once via ``pip wheel --no-deps --no-build-isolation``.

    Uses an isolated per-invocation temporary ``build-base`` and ``bdist-dir``
    via ``DIST_EXTRA_CONFIG`` so concurrent or interrupted builds on Windows
    never collide on ``build\\bdist.win-amd64\\wheel\\*.dist-info`` (WinError 183).
    """
    root = Path(repo_root).expanduser().resolve()
    out_dir = Path(wheel_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    exe = str(python_exe or sys.executable)

    before = {p.name for p in out_dir.glob("*.whl")}
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="fractalpus-wheel-build-") as build_tmp:
        build_base = Path(build_tmp) / "build"
        bdist_dir = Path(build_tmp) / "bdist"
        build_base.mkdir(parents=True, exist_ok=True)
        bdist_dir.mkdir(parents=True, exist_ok=True)
        extra_cfg = Path(build_tmp) / "dist_extra.cfg"
        extra_cfg.write_text(
            f"[build]\nbuild-base = {build_base}\n\n[bdist_wheel]\nbdist-dir = {bdist_dir}\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["DIST_EXTRA_CONFIG"] = str(extra_cfg)
        proc = subprocess.run(
            [
                exe,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--no-build-isolation",
                "--wheel-dir",
                str(out_dir),
                str(root),
            ],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
            **_host().windows_silent_subprocess_kwargs(),
        )
    elapsed_s = round(time.perf_counter() - t0, 3)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise RuntimeError(f"pip wheel failed (rc={proc.returncode}): {detail}")

    all_wheels = sorted(out_dir.glob("*.whl"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
    new_wheels = [p for p in all_wheels if p.name not in before]
    selected = new_wheels[0] if new_wheels else (all_wheels[0] if all_wheels else None)
    if selected is None or not selected.is_file():
        raise RuntimeError(f"pip wheel succeeded but produced no .whl in {out_dir}")

    return {
        "wheel_path": selected,
        "wheel_name": selected.name,
        "wheel_sha256": _host()._sha256_file(selected),
        "elapsed_s": elapsed_s,
    }


def ensure_native_binary_on_path(
    binary_path: Path | str | None,
    *,
    target_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Ensure ``fractalpus-native`` resolves cleanly on an active user ``PATH`` directory."""
    bin_name = _host()._native_binary_name()
    src = Path(binary_path).expanduser().resolve() if binary_path is not None else None
    src_sha = _host()._sha256_file(src) if (src is not None and src.is_file()) else ""
    existing_which = shutil.which("fractalpus-native")
    if existing_which:
        which_path = Path(existing_which)
        which_sha = _host()._sha256_file(which_path)
        if not src_sha or which_sha == src_sha:
            return {
                "ok": True,
                "already_on_path": True,
                "which_path": str(which_path),
                "sha256": which_sha,
            }

    if src is None or not src.is_file():
        return {
            "ok": bool(existing_which),
            "already_on_path": bool(existing_which),
            "which_path": existing_which,
            "error": None if existing_which else "native_binary_missing",
        }

    candidates: list[Path] = []
    if target_dir is not None:
        candidates.append(Path(target_dir).expanduser().resolve())
    else:
        path_env = os.environ.get("PATH", "")
        home_norm = os.path.normcase(str(Path.home()))
        for entry in path_env.split(os.pathsep):
            cleaned = entry.strip().strip('"')
            if not cleaned:
                continue
            cand_dir = Path(cleaned)
            if _host()._is_windows_apps_stub(cand_dir):
                continue
            if os.path.normcase(str(cand_dir)).startswith(home_norm) and cand_dir.is_dir():
                candidates.append(cand_dir)
        if os.name == "nt":
            local_app = os.environ.get("LOCALAPPDATA", "").strip()
            base = Path(local_app) if local_app else Path.home() / "AppData" / "Local"
            candidates.append(base / "fractalpus" / "bin")
        else:
            candidates.append(Path.home() / ".local" / "bin")

    seen: set[str] = set()
    for dest_dir in candidates:
        norm = os.path.normcase(str(dest_dir))
        if norm in seen:
            continue
        seen.add(norm)
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_bin = dest_dir / bin_name
            _host()._atomic_copy_file(src, dest_bin, make_executable=True)
            if src_sha:
                _host()._write_sha256sums_for_binary(dest_dir, bin_name, src_sha)
            resolved_which = shutil.which("fractalpus-native")
            return {
                "ok": True,
                "already_on_path": False,
                "linked_path": str(dest_bin),
                "which_path": resolved_which or str(dest_bin),
                "sha256": src_sha,
            }
        except OSError:
            continue

    return {
        "ok": False,
        "already_on_path": False,
        "which_path": existing_which,
        "error": "no_writable_user_path_dir",
    }


def _extract_wheel_verification_digests(whl: Path) -> dict[str, str]:
    """Return ``{rel_inside_fractalpus_pkg: sha256_hex}`` for key Python files inside ``whl``."""
    return _host()._extract_wheel_verification_digests_impl(
        whl, canonical_members=_host()._WHEEL_CANONICAL_VERIFY_MEMBERS
    )


def _probe_installed_wheel_meta(
    exe: str,
    tmp_cwd: str,
    clean_env: dict[str, str],
    *,
    timeout: float = 10.0,
) -> dict[str, Any] | None:
    """Read installed fractalpus ``_WHEEL_INSTALL_META_FILENAME`` inside ``exe`` if present."""
    snippet = (
        "import importlib.util, json, os, pathlib; "
        "spec = importlib.util.find_spec('fractalpus'); "
        "pkg_dir = pathlib.Path(spec.origin).resolve().parent if spec and spec.origin else None; "
        f"meta_p = pkg_dir / {_host()._WHEEL_INSTALL_META_FILENAME!r} if pkg_dir else None; "
        "data = json.loads(meta_p.read_text(encoding='utf-8-sig')) if meta_p and meta_p.is_file() else None; "
        "print(json.dumps({'pkg_dir': str(pkg_dir) if pkg_dir else '', 'meta': data}))"
    )
    try:
        proc = subprocess.run(
            [exe, "-I", "-B", "-c", snippet],
            cwd=tmp_cwd,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
            **_host().windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    raw_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if not raw_lines:
        return None
    try:
        parsed = json.loads(raw_lines[-1])
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _install_single_wheel_and_verify(
    exe: str,
    whl: Path,
    tmp_cwd: str,
    clean_env: dict[str, str],
    norm_expected: str,
    timeout: float,
    *,
    expected_commit_sha: str | None = None,
    expected_wheel_sha256: str = "",
    expected_digests: dict[str, str] | None = None,
    meta_probe: Callable[..., dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    digests_to_check = dict(expected_digests or {})
    check_files = sorted(digests_to_check.keys())
    row: dict[str, Any] = {
        "interpreter": exe,
        "ok": False,
        "skipped": False,
        "reason": "",
        "version": "",
        "is_site_packages": False,
        "package_location": "",
        "commit_sha": expected_commit_sha,
        "wheel_sha256": expected_wheel_sha256,
        "verified_files": [],
        "install_rc": None,
        "verify_rc": None,
        "error": None,
    }
    try:
        if expected_wheel_sha256:
            probe_fn = _host()._probe_installed_wheel_meta if meta_probe is None else meta_probe
            existing_info = probe_fn(exe, tmp_cwd, clean_env)
            meta = existing_info.get("meta") if isinstance(existing_info, dict) else None
            pkg_dir_existing = str(existing_info.get("pkg_dir") or "") if isinstance(existing_info, dict) else ""
            if isinstance(meta, dict):
                installed_sha = str(meta.get("wheel_sha256") or "").strip().lower()
                installed_ver = str(meta.get("version") or "").strip()
                ver_ok = (not norm_expected) or (installed_ver.lstrip("v") == norm_expected)
                if installed_sha and installed_sha == expected_wheel_sha256.lower() and ver_ok:
                    row["ok"] = True
                    row["skipped"] = True
                    row["reason"] = "wheel_sha256_match"
                    row["version"] = installed_ver
                    row["package_location"] = pkg_dir_existing
                    row["is_site_packages"] = True
                    row["verified_files"] = check_files
                    return row

        from fractalpus.upgrade_cells.upgrade_sentinel_lock import (
            upgrade_in_progress_lock,
        )

        _sentinel_ops = Path.cwd() / ".ops"
        with upgrade_in_progress_lock(_sentinel_ops if _sentinel_ops.is_dir() else None):
            inst = subprocess.run(
                [exe, "-m", "pip", "install", "--force-reinstall", "--no-deps", str(whl)],
                cwd=tmp_cwd,
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
                check=False,
                **_host().windows_silent_subprocess_kwargs(),
            )
        row["install_rc"] = inst.returncode
        if inst.returncode != 0:
            err_text = (inst.stderr or inst.stdout or "").strip()[-400:]
            row["error"] = err_text
            if _host()._is_pep668_pip_error(err_text):
                row["pep668_externally_managed"] = True
            return row

        ver_proc = subprocess.run(
            [exe, "-I", "-B", "-c", _host()._POST_INSTALL_VERIFY_SNIPPET, json.dumps(check_files)],
            cwd=tmp_cwd,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15.0,
            shell=False,
            check=False,
            **_host().windows_silent_subprocess_kwargs(),
        )
        row["verify_rc"] = ver_proc.returncode
        if ver_proc.returncode != 0:
            row["error"] = (ver_proc.stderr or ver_proc.stdout or "").strip()[-400:]
            return row
        raw_lines = [ln.strip() for ln in (ver_proc.stdout or "").splitlines() if ln.strip()]
        if not raw_lines:
            row["error"] = "empty post-install verification output"
            return row
        try:
            probe = json.loads(raw_lines[-1])
        except (json.JSONDecodeError, ValueError) as exc:
            row["error"] = f"invalid post-install verification JSON: {exc}"
            return row
        if not isinstance(probe, dict):
            row["error"] = "post-install verification output is not a JSON object"
            return row

        imported_ver = str(probe.get("version") or "").strip()
        pkg_loc = str(probe.get("package_location") or "").strip()
        pkg_dir = str(probe.get("package_dir") or "").strip()
        is_site_packages = bool(probe.get("is_site_packages"))
        actual_digests = probe.get("digests") if isinstance(probe.get("digests"), dict) else {}

        row["version"] = imported_ver
        row["package_location"] = pkg_loc
        row["is_site_packages"] = is_site_packages

        if not imported_ver:
            row["error"] = "empty imported fractalpus.__version__"
            return row
        if norm_expected and imported_ver.lstrip("v") != norm_expected:
            row["error"] = (
                f"imported version mismatch: got {imported_ver!r}, expected {norm_expected!r}"
            )
            return row
        if not is_site_packages:
            row["error"] = f"imported fractalpus is not from site-packages: {pkg_loc!r}"
            return row

        for rel, expected_sha in digests_to_check.items():
            actual_sha = actual_digests.get(rel)
            if actual_sha is None:
                row["error"] = f"installed site-packages missing expected wheel file: {rel}"
                return row
            if str(actual_sha).lower() != expected_sha:
                row["error"] = (
                    f"installed site-packages digest mismatch for {rel}: "
                    f"got {actual_sha}, expected {expected_sha}"
                )
                return row

        if pkg_dir and Path(pkg_dir).is_dir():
            meta_payload = {
                "schema_version": _host()._SCHEMA_VERSION,
                "commit_sha": expected_commit_sha,
                "version": imported_ver,
                "wheel_name": whl.name,
                "wheel_sha256": expected_wheel_sha256,
                "installed_utc": _host()._utc_now_iso(),
            }
            _host()._atomic_write_bytes(
                Path(pkg_dir) / _host()._WHEEL_INSTALL_META_FILENAME,
                (json.dumps(meta_payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            )

        row["verified_files"] = check_files
        row["ok"] = True
    except (OSError, subprocess.TimeoutExpired) as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"
    return row


def _default_wheel_install_timeout() -> float:
    """Resolve default wheel install timeout, honoring FRACTALPUS_WHEEL_INSTALL_TIMEOUT_SECONDS."""
    raw = os.environ.get("FRACTALPUS_WHEEL_INSTALL_TIMEOUT_SECONDS", "").strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = 0.0
        if parsed > 0.0:
            return parsed
    return 300.0 if os.name == "nt" else 120.0


def _is_timeout_install_row(row: dict[str, Any]) -> bool:
    """Return True when an interpreter wheel-install result failed due to timeout."""
    if row.get("ok"):
        return False
    err = str(row.get("error") or "")
    return "TimeoutExpired" in err or "timed out" in err.lower()


def install_wheel_across_interpreters(
    wheel_path: Path | str,
    interpreters: Sequence[str | Path],
    *,
    expected_version: str | None = None,
    expected_commit_sha: str | None = None,
    timeout: float | None = None,
    installer: Callable[..., dict[str, Any]] | None = None,
    cpu_count: int | None = None,
    ram_mb_probe: Callable[[], float | None] | None = None,
) -> list[dict[str, Any]]:
    """Force-reinstall wheel across all interpreters in parallel and verify import with ``PYTHONPATH=''``."""
    whl = Path(wheel_path).expanduser().resolve()
    if not whl.is_file():
        raise FileNotFoundError(f"Wheel not found: {whl}")
    norm_expected = str(expected_version or "").strip().lstrip("v") if expected_version is not None else ""
    expected_wheel_sha256 = _host()._sha256_file(whl)
    expected_digests = _host()._extract_wheel_verification_digests(whl)
    exe_list = [str(raw_exe) for raw_exe in interpreters]
    if not exe_list:
        return []
    effective_timeout = _host()._default_wheel_install_timeout() if timeout is None else float(timeout)

    clean_env = dict(os.environ)
    clean_env["PYTHONPATH"] = ""

    install_fn = _host()._install_single_wheel_and_verify if installer is None else installer
    with tempfile.TemporaryDirectory(prefix="fractalpus-whl-verify-") as tmp_cwd:
        if len(exe_list) == 1:
            return [
                install_fn(
                    exe_list[0],
                    whl,
                    tmp_cwd,
                    clean_env,
                    norm_expected,
                    effective_timeout,
                    expected_commit_sha=expected_commit_sha,
                    expected_wheel_sha256=expected_wheel_sha256,
                    expected_digests=expected_digests,
                )
            ]
        # Parallelize across interpreters sized dynamically from real OS CPU/RAM headroom.
        worker_count = _host()._compute_parallel_worker_count(
            len(exe_list),
            cpu_count=cpu_count,
            ram_mb_probe=ram_mb_probe,
        )
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [
                pool.submit(
                    install_fn,
                    exe,
                    whl,
                    tmp_cwd,
                    clean_env,
                    norm_expected,
                    effective_timeout,
                    expected_commit_sha=expected_commit_sha,
                    expected_wheel_sha256=expected_wheel_sha256,
                    expected_digests=expected_digests,
                )
                for exe in exe_list
            ]
            results = [fut.result() for fut in futures]

        for idx, row in enumerate(results):
            if _host()._is_timeout_install_row(row):
                initial_err = str(row.get("error") or "")
                retried = _host()._install_single_wheel_and_verify(
                    exe_list[idx],
                    whl,
                    tmp_cwd,
                    clean_env,
                    norm_expected,
                    effective_timeout,
                    expected_commit_sha=expected_commit_sha,
                    expected_wheel_sha256=expected_wheel_sha256,
                    expected_digests=expected_digests,
                )
                retried["retried_sequential_after_timeout"] = True
                retried["initial_timeout_error"] = initial_err
                results[idx] = retried

        return results


def _upsert_sha256sums_file(sums_path: Path, binary_name: str, digest_hex: str) -> Path:
    """Atomically upsert ``binary_name`` in ``sums_path``, preserving other entries."""
    digest_norm = digest_hex.strip().lower()
    entries: dict[str, str] = {}
    if sums_path.is_file():
        try:
            for line in sums_path.read_text(encoding="utf-8-sig").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                parts = stripped.split(None, 1)
                if len(parts) == 2 and _host()._HEX64_RE.match(parts[0]):
                    entries[parts[1].lstrip("*").strip()] = parts[0].lower()
        except (OSError, UnicodeDecodeError):
            entries = {}
    entries[binary_name] = digest_norm
    content = "".join(f"{entries[name]}  {name}\n" for name in sorted(entries))
    _host()._atomic_write_bytes(sums_path, content.encode("utf-8"))
    return sums_path


def _write_sha256sums_for_binary(dir_path: Path, binary_name: str, digest_hex: str) -> Path:
    sums_path = _host()._upsert_sha256sums_file(dir_path / "SHA256SUMS.txt", binary_name, digest_hex)
    prefixed_path = dir_path / "fractalpus-native-SHA256SUMS.txt"
    if prefixed_path.is_file():
        _host()._upsert_sha256sums_file(prefixed_path, binary_name, digest_hex)
    return sums_path


def _stage_binary_and_manifest_atomic(
    src_bin: Path,
    dest_dir: Path,
    binary_name: str,
    digest_hex: str,
) -> Path:
    """Atomically copy binary, verify its on-disk SHA-256, then sync SHA256SUMS manifests."""
    expected = digest_hex.strip().lower()
    dest_bin = dest_dir / binary_name
    _host()._atomic_copy_file(src_bin, dest_bin, make_executable=True)
    actual = _host()._sha256_file(dest_bin)
    if actual != expected:
        raise RuntimeError(
            f"Staged binary SHA-256 mismatch for {dest_bin}: expected {expected}, got {actual}"
        )
    _host()._write_sha256sums_for_binary(dest_dir, binary_name, expected)
    return dest_bin


def sync_native_binaries_and_sums_atomic(
    src_dir: Path | str,
    target_dirs: Sequence[Path | str],
    *,
    binary_names: Sequence[str] = ("fractalpus-native.exe", "fractalpus-nativew.exe"),
) -> dict[str, Any]:
    """Atomically sync native binaries and matching SHA256SUMS.txt across all target directories."""
    src_root = Path(src_dir).expanduser().resolve()
    present_bins: list[tuple[str, Path, str]] = []
    for name in binary_names:
        cand = src_root / name
        if cand.is_file():
            present_bins.append((name, cand, _host()._sha256_file(cand)))

    if not present_bins:
        return {"ok": False, "error": f"no_native_binaries_in:{src_root}", "synced_dirs": [], "errors": []}

    synced_dirs: list[str] = []
    installed_paths: list[str] = []
    sums_paths: list[str] = []
    errors: list[str] = []

    seen: set[str] = set()
    for raw_dir in target_dirs:
        dest_dir = Path(raw_dir).expanduser().resolve()
        key = os.path.normcase(os.path.abspath(str(dest_dir)))
        if key in seen:
            continue
        seen.add(key)
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            for name, src_bin, digest in present_bins:
                staged = _host()._stage_binary_and_manifest_atomic(src_bin, dest_dir, name, digest)
                installed_paths.append(str(staged))
            sums_paths.append(str(dest_dir / "SHA256SUMS.txt"))
            synced_dirs.append(str(dest_dir))
        except (OSError, RuntimeError) as exc:
            errors.append(f"{dest_dir}: {type(exc).__name__}: {exc}")

    return {
        "ok": len(errors) == 0 and bool(synced_dirs),
        "binaries": {name: digest for name, _, digest in present_bins},
        "synced_dirs": synced_dirs,
        "installed_paths": installed_paths,
        "sums_paths": sums_paths,
        "errors": errors,
    }


def build_and_stage_native_blood(
    repo_root: Path | str,
    *,
    stage_dirs: Sequence[Path | str] | None = None,
    blood_bin: str | Path | None = None,
    force_rebuild: bool = False,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Build unified ``fractalpus-native`` from ``fractalpus-native/cli``, self-test, and stage atomically."""
    root = Path(repo_root).expanduser().resolve()
    cli_dir = root / "fractalpus-native" / "cli"
    bin_name = _host()._native_binary_name()
    target_dirs = [Path(d).expanduser().resolve() for d in stage_dirs] if stage_dirs is not None else _host()._default_native_stage_dirs(root)
    primary_bin = target_dirs[0] / bin_name if target_dirs else (root / ".ops" / "native" / bin_name)

    should_build = force_rebuild or (not primary_bin.is_file()) or _host()._native_source_changed_since_last_receipt(root)
    if not should_build:
        existing_sha = _host()._sha256_file(primary_bin) if primary_bin.is_file() else None
        return {
            "ok": True,
            "rebuilt": False,
            "skipped_reason": "unchanged_since_last_receipt",
            "binary_path": str(primary_bin),
            "sha256": existing_sha,
            "staged_paths": [str(primary_bin)],
        }

    if not cli_dir.is_dir():
        return {
            "ok": False,
            "rebuilt": False,
            "error": f"Native CLI source directory not found: {cli_dir}",
            "binary_path": None,
            "sha256": None,
            "staged_paths": [],
        }

    compiler = Path(blood_bin).expanduser().resolve() if blood_bin is not None else _host().discover_local_blood_compiler()
    if compiler is None or not compiler.is_file():
        return {
            "ok": False,
            "rebuilt": False,
            "error": "Local Blood compiler not found (checked BLOOD_BIN, FRACTALPUS_BLOOD_BIN, LOCALAPPDATA, PATH, ~/.blood/bin).",
            "binary_path": None,
            "sha256": None,
            "staged_paths": [],
        }

    shared_db = _host()._default_shared_blood_db()
    shared_db.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="fractalpus-native-build-") as tmp_dir:
        tmp_out = Path(tmp_dir) / bin_name
        build_proc = subprocess.run(
            [str(compiler), "build", "--release", "-o", str(tmp_out), "--db", str(shared_db)],
            cwd=str(cli_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            creationflags=_host()._NO_WINDOW_FLAGS,
            check=False,
        )
        if build_proc.returncode != 0 or not tmp_out.is_file():
            detail = (build_proc.stderr or build_proc.stdout or "").strip()[-800:]
            return {
                "ok": False,
                "rebuilt": False,
                "error": f"blood build failed (rc={build_proc.returncode}): {detail}",
                "binary_path": None,
                "sha256": None,
                "staged_paths": [],
            }

        selftest_proc = subprocess.run(
            [str(tmp_out), "self-test", "--json"],
            cwd=tmp_dir,
            capture_output=True,
            text=True,
            timeout=15.0,
            shell=False,
            creationflags=_host()._NO_WINDOW_FLAGS,
            check=False,
        )
        if selftest_proc.returncode != 0:
            detail = (selftest_proc.stderr or selftest_proc.stdout or "").strip()[-400:]
            return {
                "ok": False,
                "rebuilt": False,
                "error": f"fractalpus-native self-test failed (rc={selftest_proc.returncode}): {detail}",
                "binary_path": None,
                "sha256": None,
                "staged_paths": [],
            }
        try:
            st_payload = json.loads(selftest_proc.stdout.strip())
        except (json.JSONDecodeError, ValueError) as exc:
            return {
                "ok": False,
                "rebuilt": False,
                "error": f"fractalpus-native self-test emitted invalid JSON: {exc}",
                "binary_path": None,
                "sha256": None,
                "staged_paths": [],
            }
        if not isinstance(st_payload, dict) or st_payload.get("ok") is not True:
            return {
                "ok": False,
                "rebuilt": False,
                "error": f"fractalpus-native self-test returned ok!=true: {st_payload!r}",
                "binary_path": None,
                "sha256": None,
                "staged_paths": [],
            }

        digest_hex = _host()._sha256_file(tmp_out)
        staged_paths: list[str] = []
        for sdir in target_dirs:
            dest_bin = _host()._stage_binary_and_manifest_atomic(tmp_out, sdir, bin_name, digest_hex)
            staged_paths.append(str(dest_bin))

    return {
        "ok": True,
        "rebuilt": True,
        "binary_path": staged_paths[0] if staged_paths else None,
        "sha256": digest_hex,
        "staged_paths": staged_paths,
        "compiler": str(compiler),
    }


def _copy_plugin_tree(
    source_root: Path,
    staged_dir: Path,
    *,
    commit_sha: str,
    version: str,
    python_exe: str | None = None,
    create_dir: bool = True,
) -> None:
    """Copy ONLY canonical plugin whitelist entries into ``staged_dir``.

    Never calls ``source_root.iterdir()`` so malformed untracked repo debris
    (temp test dirs with spaces, Unicode PUA colons, etc.) cannot trigger
    ``[WinError 3]`` during plugin staging.
    """
    if create_dir:
        staged_dir.mkdir(parents=True, exist_ok=False)

    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        for name in names:
            if name in _host()._PLUGIN_COPY_EXCLUDES or _host()._is_malformed_entry_name(name):
                ignored.add(name)
                continue
            if Path(name).suffix.lower() in _host()._PLUGIN_COPY_EXCLUDE_SUFFIXES:
                ignored.add(name)
        return ignored

    for dir_name in sorted(_host()._PLUGIN_COPY_WHITELIST_DIRS):
        entry = source_root / dir_name
        if not entry.is_dir() or _host().is_link(entry):
            continue
        shutil.copytree(
            entry,
            staged_dir / dir_name,
            ignore=_ignore,
            symlinks=False,
            copy_function=_host()._copy_file_durable,
        )

    for file_name in sorted(_host()._PLUGIN_COPY_WHITELIST_FILES):
        entry = source_root / file_name
        if not entry.is_file() or _host().is_link(entry):
            continue
        _host()._copy_file_durable(entry, staged_dir / file_name)

    for rel_doc in _host()._PLUGIN_COPY_CORE_DOCS:
        entry = source_root / rel_doc
        if not entry.is_file() or _host().is_link(entry):
            continue
        dest_doc = staged_dir / rel_doc
        dest_doc.parent.mkdir(parents=True, exist_ok=True)
        _host()._copy_file_durable(entry, dest_doc)

    staged_hooks_json = staged_dir / "hooks.json"
    if not staged_hooks_json.is_file():
        raise RuntimeError(
            f"Staged plugin is missing required hooks.json: {staged_hooks_json}"
        )
    stamp_res = _host().stamp_installed_hooks_json_python(
        staged_hooks_json,
        python_exe=python_exe or sys.executable,
    )
    if not stamp_res.get("ok"):
        raise RuntimeError(
            f"Failed to stamp absolute Python in staged hooks.json: {stamp_res.get('error')}"
        )
    try:
        from fractalpus.native_cutover.hooks_rewriter import (
            maybe_auto_cutover_hooks_json,
        )

        maybe_auto_cutover_hooks_json(
            staged_hooks_json,
            expected_version=version,
            python_exe=python_exe or sys.executable,
        )
    except (ImportError, OSError, ValueError, RuntimeError):
        pass

    marker_payload = {
        "managed": True,
        "install_mode": "copy",
        "source_repo": str(source_root),
        "commit_sha": commit_sha,
        "version": version,
        "installed_utc": _host()._utc_now_iso(),
    }
    _host()._atomic_write_bytes(
        staged_dir / _host()._INSTALL_MARKER_FILE,
        (json.dumps(marker_payload, indent=2) + "\n").encode("utf-8"),
    )


def _verify_plugin_slot(
    plugin_root: Path,
    interpreters: Sequence[str],
    *,
    native_bin: str | Path | None = None,
    native_sha256: str | None = None,
    nul_scan_timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Run NUL-byte canary, pure-stdlib AST audit, isolated 5/5 canary (all interpreters), and native deny-parity canary."""
    try:
        nul_corrupted_files = _host()._tree_has_nul_text_files(
            plugin_root, timeout_s=nul_scan_timeout_s
        )
    except TypeError:
        nul_corrupted_files = _host()._tree_has_nul_text_files(plugin_root)
    nul_clean_ok = not nul_corrupted_files
    violations = _host().audit_hooks_pure_stdlib(plugin_root / "hooks")
    def _run_iso_canary(exe: str) -> dict[str, Any]:
        res = _host().run_hook_isolation_canary(plugin_root, python_exe=exe, isolated=True)
        res["interpreter"] = exe
        return res

    iso_results: list[dict[str, Any]] = []
    if len(interpreters) <= 1:
        iso_results = [_run_iso_canary(exe) for exe in interpreters]
    else:
        worker_count = _host()._compute_parallel_worker_count(len(interpreters))
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            iso_results = list(pool.map(_run_iso_canary, interpreters))
    canary_5of5_ok = (not violations) and bool(iso_results) and all(r.get("ok") is True for r in iso_results)

    native_res = _host().run_native_deny_parity_canary(
        plugin_root,
        python_exe=interpreters[0] if interpreters else sys.executable,
        native_bin=native_bin,
        native_sha256=native_sha256,
    )
    native_ok = native_res.get("ok") is True

    from fractalpus.hook_isolation_canary import run_stripped_path_hook_canary

    stripped_res = run_stripped_path_hook_canary(plugin_root, min_timeout=20.0, timeout_retries=2)
    stripped_ok = stripped_res.get("ok") is True
    stripped_failure_kind = str(
        stripped_res.get("failure_classification") or ("ok" if stripped_ok else "genuine_breakage")
    )
    return {
        "ok": nul_clean_ok and canary_5of5_ok and native_ok and stripped_ok,
        "nul_clean_ok": nul_clean_ok,
        "nul_corrupted_files": nul_corrupted_files,
        "violations": violations,
        "canary_5of5_ok": canary_5of5_ok,
        "isolation_results": iso_results,
        "native_deny_parity_ok": native_ok,
        "native_canary": native_res,
        "stripped_path_canary_ok": stripped_ok,
        "stripped_path_failure_kind": stripped_failure_kind,
        "stripped_path_canary": stripped_res,
    }


def _default_list_mcp_processes() -> list[dict[str, Any]]:
    """Enumerate running ``fractalpus mcp serve`` processes via OS tooling."""
    procs: list[dict[str, Any]] = []
    if os.name == "nt":
        ps_script = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -match 'fractalpus' -and $_.CommandLine -match 'mcp' -and $_.CommandLine -match 'serve' } | "
            "Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                _host().build_powershell_command(ps_script, executable="powershell"),
                capture_output=True,
                text=True,
                timeout=5.0,
                shell=False,
                creationflags=_host()._NO_WINDOW_FLAGS,
                check=False,
            )
            raw = proc.stdout.strip()
            if proc.returncode == 0 and raw:
                parsed = json.loads(raw)
                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    pid = item.get("ProcessId")
                    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                        procs.append(
                            {
                                "pid": pid,
                                "ppid": item.get("ParentProcessId"),
                                "cmdline": str(item.get("CommandLine") or ""),
                            }
                        )
        except (OSError, json.JSONDecodeError, ValueError, subprocess.TimeoutExpired):
            return []
        return procs

    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,args="],
            capture_output=True,
            text=True,
            timeout=5.0,
            shell=False,
            creationflags=_host()._NO_WINDOW_FLAGS,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            for line in proc.stdout.splitlines():
                parts = line.strip().split(None, 2)
                if len(parts) < 3:
                    continue
                try:
                    pid = int(parts[0])
                    ppid = int(parts[1])
                except ValueError:
                    continue
                cmdline = parts[2]
                if _host()._is_exact_mcp_serve_cmdline(cmdline):
                    procs.append({"pid": pid, "ppid": ppid, "cmdline": cmdline})
    except (OSError, subprocess.TimeoutExpired):
        return []
    return procs


def _default_kill_pid(pid: int) -> bool:
    """Terminate an exact numeric PID (never by process name / ``taskkill /IM``)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if pid in (os.getpid(), os.getppid()):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        if os.name == "nt":
            try:
                proc = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/F"],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    shell=False,
                    creationflags=_host()._NO_WINDOW_FLAGS,
                    check=False,
                )
                return proc.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                return False
        return False


def recycle_stale_mcp_processes(
    target_version: str,
    *,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Terminate ONLY proven-older ``fractalpus mcp serve`` processes by exact numeric PID."""
    norm_target = str(target_version or "").strip()
    lister = process_lister if process_lister is not None else _host()._default_list_mcp_processes
    killer = process_killer if process_killer is not None else _host()._default_kill_pid
    self_pid = os.getpid()
    parent_pid = os.getppid()

    entries = lister() or []
    recycled_pids: list[int] = []
    kept_pids: list[int] = []
    errors: list[str] = []

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            continue
        cmdline = str(entry.get("cmdline") or "")
        if not _host()._is_exact_mcp_serve_cmdline(cmdline):
            continue
        if pid in (self_pid, parent_pid):
            kept_pids.append(pid)
            continue

        proc_ver = _host()._extract_version_from_proc(entry)
        if not _host()._is_proven_older_version(proc_ver, norm_target):
            kept_pids.append(pid)
            continue

        try:
            if killer(pid):
                recycled_pids.append(pid)
            else:
                errors.append(f"failed_to_terminate_pid:{pid}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"pid:{pid}:{type(exc).__name__}:{exc}")

    return {
        "target_version": norm_target,
        "inspected_count": len(entries),
        "recycled_pids": recycled_pids,
        "kept_pids": kept_pids,
        "errors": errors,
    }


def _rmtree_safe(path: Path) -> None:
    if path.exists() and not _host().is_link(path):
        shutil.rmtree(path, ignore_errors=True)


def _is_dir_lock_error(exc: BaseException) -> bool:
    """Return True for Windows sharing violations (WinError 32/5) or PermissionError on dir rename."""
    if isinstance(exc, PermissionError):
        return True
    return isinstance(exc, OSError) and getattr(exc, "winerror", None) in (5, 32)


def _ignore_top_level_runtime_dirs(root: Path) -> Callable[[str, list[str]], list[str]]:
    """Return a ``shutil.copytree`` ignore callback skipping top-level runtime state dirs."""
    resolved_root = root.resolve()

    def _ignore(dirpath: str, names: list[str]) -> list[str]:
        if Path(dirpath).resolve() == resolved_root:
            return [name for name in names if name in _host().RUNTIME_STATE_DIRS]
        return []

    return _ignore


def _sync_tree_in_place(src_dir: Path, dst_dir: Path) -> None:
    """Atomically overwrite files from ``src_dir`` into ``dst_dir`` and prune removed entries.

    Top-level runtime state directories (``RUNTIME_STATE_DIRS``, e.g. ``.ops``) are
    explicitly skipped in both copy and prune passes so live runtime state such as
    ``live_plugin/.ops/intel_cache/intel_cache.sqlite`` is never overwritten or deleted.
    Excluded build/VCS/cache directories (``PLUGIN_COPY_EXCLUDED_DIRS``) are skipped at
    all levels during copy and best-effort pruned at top-level if previously leaked.
    """
    dst_dir.mkdir(parents=True, exist_ok=True)
    src_files: set[Path] = set()
    src_dirs: set[Path] = set()
    excluded_dirs = _host().PLUGIN_COPY_EXCLUDED_DIRS | _host().RUNTIME_STATE_DIRS
    prunable_excluded_dirs = _host().PLUGIN_COPY_EXCLUDED_DIRS - _host().RUNTIME_STATE_DIRS

    for dirpath, dirnames, filenames in os.walk(src_dir, topdown=True, followlinks=False):
        rel_dir = Path(dirpath).relative_to(src_dir)
        dirnames[:] = [d for d in dirnames if d not in excluded_dirs and not d.startswith("~")]
        if rel_dir != Path("."):
            src_dirs.add(rel_dir)
            target_dir = dst_dir / rel_dir
            if target_dir.exists() and (_host().is_link(target_dir) or not target_dir.is_dir()):
                target_dir.unlink()
            target_dir.mkdir(parents=True, exist_ok=True)
        for dname in dirnames:
            sub_rel = rel_dir / dname if rel_dir != Path(".") else Path(dname)
            src_dirs.add(sub_rel)
            target_sub = dst_dir / sub_rel
            if target_sub.exists() and (_host().is_link(target_sub) or not target_sub.is_dir()):
                target_sub.unlink()
            target_sub.mkdir(parents=True, exist_ok=True)
        for fname in filenames:
            if fname.startswith("~"):
                continue
            file_rel = rel_dir / fname if rel_dir != Path(".") else Path(fname)
            src_files.add(file_rel)
            src_file = src_dir / file_rel
            dst_file = dst_dir / file_rel
            if dst_file.exists() and dst_file.is_dir() and not _host().is_link(dst_file):
                shutil.rmtree(dst_file)
            elif _host().is_link(dst_file):
                dst_file.unlink()
            _host()._atomic_copy_file(src_file, dst_file)

    for leaked_name in prunable_excluded_dirs:
        leaked_path = dst_dir / leaked_name
        try:
            if _host().is_link(leaked_path) or leaked_path.is_file():
                leaked_path.unlink()
            elif leaked_path.is_dir():
                shutil.rmtree(leaked_path, ignore_errors=True)
        except OSError:
            pass

    stale_dirs: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(dst_dir, topdown=True, followlinks=False):
        rel_dir = Path(dirpath).relative_to(dst_dir)
        dirnames[:] = [
            d
            for d in dirnames
            if d not in excluded_dirs
            and not (rel_dir.parts == (".ops",) and d == "worktrees")
        ]
        for fname in filenames:
            file_rel = rel_dir / fname if rel_dir != Path(".") else Path(fname)
            if file_rel not in src_files:
                try:
                    (dst_dir / file_rel).unlink()
                except OSError:
                    pass
        for dname in dirnames:
            sub_rel = rel_dir / dname if rel_dir != Path(".") else Path(dname)
            if sub_rel not in src_dirs:
                stale_dirs.append(sub_rel)

    for sub_rel in sorted(stale_dirs, key=lambda p: len(p.parts), reverse=True):
        sub_path = dst_dir / sub_rel
        if _host().is_link(sub_path):
            try:
                sub_path.unlink()
            except OSError:
                pass
        else:
            try:
                sub_path.rmdir()
            except OSError:
                pass


def _snapshot_dir_to_backup(live: Path, backup: Path) -> None:
    """Copy ``live`` into ``backup`` atomically, falling back to in-place sync if ``backup`` is locked."""
    state_dir = _host().plugin_state_dir(live.parent)
    state_dir.mkdir(parents=True, exist_ok=True)
    backup.parent.mkdir(parents=True, exist_ok=True)
    tmp_backup = state_dir / f"{live.name}.backup-tmp.{os.urandom(4).hex()}"
    retired: Path | None = None
    try:
        shutil.copytree(
            live,
            tmp_backup,
            symlinks=False,
            ignore=_host()._ignore_top_level_runtime_dirs(live),
            copy_function=_host()._copy_file_durable,
        )
        if backup.exists():
            retired = state_dir / f"{live.name}.backup-{time.time_ns()}"
            try:
                backup.rename(retired)
                tmp_backup.rename(backup)
            except OSError as exc:
                if not _host()._is_dir_lock_error(exc):
                    if retired.exists() and not backup.exists():
                        retired.rename(backup)
                    raise
                if retired.exists() and not backup.exists():
                    retired.rename(backup)
                retired = None
                _host()._sync_tree_in_place(tmp_backup, backup)
        else:
            tmp_backup.rename(backup)
    finally:
        if tmp_backup.exists():
            _host()._rmtree_safe(tmp_backup)
        if retired is not None and retired.exists():
            _host()._rmtree_safe(retired)


def recover_interrupted_staging_generations(live_plugin: Path) -> list[str]:
    """Remove interrupted staging/backup-tmp directories before serving or starting a new swap."""
    state_dir = _host().plugin_state_dir(live_plugin.parent)
    if not state_dir.is_dir():
        return []
    removed: list[str] = []
    prefix_staging = f"{live_plugin.name}.staging"
    prefix_backup_tmp = f"{live_plugin.name}.backup-tmp."
    for entry in state_dir.iterdir():
        name = entry.name
        if name.startswith((prefix_staging, prefix_backup_tmp)) or name.endswith(".gen-tmp"):
            try:
                if _host().is_link(entry) or entry.is_file():
                    entry.unlink(missing_ok=True)
                elif entry.is_dir():
                    _host()._rmtree_safe(entry)
                removed.append(str(entry))
            except OSError:
                pass
    return removed


def _stage_immutable_generation(
    staged: Path,
    live_plugin: Path,
    *,
    version: str,
    short_sha: str,
) -> dict[str, Any]:
    """Stage ``staged`` into an immutable versioned generation directory + atomic pointer manifest.

    Used when Windows sharing contention prevents atomic directory swap, avoiding any
    partial/torn in-place file overwrite of ``live_plugin``.
    """
    state_dir = _host().plugin_state_dir(live_plugin.parent)
    generations_dir = state_dir / "generations"
    generations_dir.mkdir(parents=True, exist_ok=True)
    gen_id = f"{version}-{short_sha}-{time.time_ns()}"
    gen_dir = generations_dir / gen_id
    try:
        staged.rename(gen_dir)
    except OSError:
        shutil.copytree(
            staged,
            gen_dir,
            symlinks=False,
            ignore=_host()._ignore_top_level_runtime_dirs(staged),
            copy_function=_host()._copy_file_durable,
        )
        _host()._rmtree_safe(staged)

    pointer_path = state_dir / "active_generation.json"
    pointer_payload = {
        "schema_version": "1.0",
        "pending_generation": gen_id,
        "pending_generation_path": str(gen_dir),
        "version": str(version),
        "short_sha": str(short_sha),
        "reload_required": True,
        "updated_utc": _host()._utc_now_iso(),
    }
    tmp_ptr = pointer_path.with_suffix(".json.tmp")
    raw = (json.dumps(pointer_payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_ptr.write_bytes(raw)
    _host().atomic_replace_with_retry(tmp_ptr, pointer_path)
    return {
        "generation_id": gen_id,
        "generation_path": str(gen_dir),
        "pointer_path": str(pointer_path),
    }


def _activate_staged_in_place_fallback(
    staged: Path,
    live: Path,
    verify: Callable[[Path], bool],
) -> str:
    """Windows WinError 32 fallback: backup live, atomically overwrite files from staged + prune, verify or roll back."""
    backup = _host().backup_path(live)
    if _host().is_link(live) or _host().is_link(backup) or (backup.exists() and not backup.is_dir()):
        raise OSError("refusing in-place activation on linked or invalid plugin copy slot")
    if not live.is_dir() or not staged.is_dir():
        raise OSError("in-place activation fallback requires existing staged and live directories")

    temp_quarantine: Path | None = None
    if verify(live):
        _host()._snapshot_dir_to_backup(live, backup)
        rollback_source = backup
    else:
        qdir = _host().plugin_state_dir(live.parent) / "quarantine"
        qdir.mkdir(parents=True, exist_ok=True)
        temp_quarantine = qdir / f"{live.name}.quarantined.{time.time_ns()}"
        shutil.copytree(
            live,
            temp_quarantine,
            symlinks=False,
            ignore=_host()._ignore_top_level_runtime_dirs(live),
            copy_function=_host()._copy_file_durable,
        )
        rollback_source = backup if (backup.is_dir() and verify(backup)) else temp_quarantine

    try:
        from fractalpus.plugin_recovery import mirror_tree_in_place

        strategy = mirror_tree_in_place(
            staged,
            live,
            exclude_dirs=tuple(sorted(_host().RUNTIME_STATE_DIRS)),
        )
        _host()._rmtree_safe(staged)
        if not verify(live):
            raise OSError("post-swap hook canary failed")
        return strategy
    except BaseException:
        _host()._sync_tree_in_place(rollback_source, live)
        raise
    else:
        if temp_quarantine is not None and temp_quarantine.exists():
            _host()._rmtree_safe(temp_quarantine)
