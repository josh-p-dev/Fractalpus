# cli-only-intentional: reason=p0-zero-flash-touched-legacy expiry=2027-06-30
"""Core runner for the Fractalpus downstream transfer crucible."""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import platform as _platform
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from fractalpus.bus.merkle_s0 import verify_lanes_disjoint_s0
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.canary_rollback import (
    apply_upgrade_with_canary_rollback,
    verify_release_artifacts,
)

from .receipts import (
    DownstreamTransferCrucibleReceiptV1,
    StackCrucibleResult,
    StageResult,
    redact_host_paths,
    scan_directory_for_host_leaks,
    scan_for_host_leaks,
)
from .starters import (
    GIT_ENV_STRIP_KEYS,
    SUPPORTED_STACKS,
    create_starter_repo,
    normalize_stack_name,
    sanitize_git_env,
    stage_change_for_stack,
    verify_git_toplevel_inside,
)

_ENV_STRIP_KEYS: tuple[str, ...] = (
    "FRACTALPUS_REPO_ROOT",
    "FRACTALPUS_OPS_DIR",
)

_FORBIDDEN_SECRET_SUFFIXES: tuple[str, ...] = (".pem", ".key")
_PYPROJECT_VERSION_RE = re.compile(r'^\s*version\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)


def _resolve_candidate_repo_root(candidate_root: Path | None = None) -> Path:
    """Resolve the candidate Fractalpus repository root being verified."""
    if candidate_root is not None:
        return Path(candidate_root).resolve()
    return Path(__file__).resolve().parents[3]


def _read_candidate_version(candidate_root: Path) -> str:
    """Read the declared package version from pyproject.toml or plugin.json."""
    pyproject = candidate_root / "pyproject.toml"
    if pyproject.is_file():
        raw = pyproject.read_text(encoding="utf-8", errors="replace")
        try:
            import tomllib  # type: ignore[import-not-found]

            data = tomllib.loads(raw)
            ver = str(data.get("project", {}).get("version", "") or "").strip()
            if ver:
                return ver
        except Exception:  # noqa: BLE001
            section_match = re.search(r"(?ms)^\[project\]\s*(.*?)(?=^\[|\Z)", raw)
            if section_match:
                ver_match = _PYPROJECT_VERSION_RE.search(section_match.group(1))
                if ver_match:
                    return ver_match.group(1).strip()
    plugin_json = candidate_root / "plugin.json"
    if plugin_json.is_file():
        try:
            data = json.loads(plugin_json.read_text(encoding="utf-8", errors="replace"))
            ver = str(data.get("version", "") or "").strip()
            if ver:
                return ver
        except (OSError, json.JSONDecodeError):
            return ""
    return ""


def _clean_subprocess_env(
    *,
    fleet_registry_path: Path | None = None,
    config_dir: Path | None = None,
    candidate_root: Path | None = None,
) -> dict[str, str]:
    """Return a clean environment isolated from host-repo, git, and fleet overrides."""
    env = dict(os.environ)
    for key in _ENV_STRIP_KEYS:
        env.pop(key, None)
    for key in GIT_ENV_STRIP_KEYS:
        env.pop(key, None)
    env = sanitize_git_env(env)

    cand_root = _resolve_candidate_repo_root(candidate_root)
    cand_str = str(cand_root)
    existing_py_path = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py_path.split(os.pathsep) if p] if existing_py_path else []
    if not parts or parts[0] != cand_str:
        parts = [cand_str] + [p for p in parts if p != cand_str]
    env["PYTHONPATH"] = os.pathsep.join(parts)

    if config_dir is not None:
        env["XDG_CONFIG_HOME"] = str(config_dir / "xdg")
        if fleet_registry_path is None:
            env["FRACTALPUS_FLEET_REGISTRY"] = str(config_dir / "repos.json")
    if fleet_registry_path is not None:
        env["FRACTALPUS_FLEET_REGISTRY"] = str(fleet_registry_path)
    elif config_dir is None:
        env["FRACTALPUS_FLEET_REGISTRY"] = str(
            Path(tempfile.gettempdir()) / f"fractalpus-crucible-repos-{os.getpid()}.json"
        )

    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    return env


def _make_writable_and_retry(path: str) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def _remove_tree(path: Path) -> None:
    """Remove a directory tree cleanly, including read-only .git objects on Windows."""
    if not path.exists():
        return
    if sys.version_info >= (3, 12):

        def _onexc(func: Any, target: str, _exc: BaseException) -> None:
            _make_writable_and_retry(target)
            func(target)

        shutil.rmtree(path, onexc=_onexc)
    else:

        def _onerror(func: Any, target: str, _exc_info: Any) -> None:
            _make_writable_and_retry(target)
            func(target)

        shutil.rmtree(path, onerror=_onerror)


def _snapshot_directory(root: Path) -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for file_path in sorted(root.rglob("*")):
        if file_path.is_file():
            rel = file_path.relative_to(root).as_posix()
            snapshot[rel] = file_path.read_bytes()
    return snapshot


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_unsafe_zip_member(member_name: str) -> str | None:
    """Return a reason string if a zip member path is unsafe (zip-slip), else None."""
    if not member_name or "\x00" in member_name:
        return "empty or null-byte path"

    if member_name.startswith(("/", "\\")):
        return f"absolute leading slash in {member_name!r}"

    drive, _ = ntpath.splitdrive(member_name)
    if drive:
        return f"drive prefix in {member_name!r}"

    if (
        os.path.isabs(member_name)
        or posixpath.isabs(member_name)
        or PureWindowsPath(member_name).is_absolute()
        or PurePosixPath(member_name).is_absolute()
    ):
        return f"absolute path {member_name!r}"

    normalized = member_name.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if ".." in parts:
        return f"parent traversal segment in {member_name!r}"

    return None


def _run_cmd(
    args: Sequence[str],
    *,
    cwd: Path,
    timeout_seconds: int,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args),
        cwd=str(cwd),
        env=env if env is not None else _clean_subprocess_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_seconds,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def _elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000.0, 2)


def _is_forbidden_secret_filename(rel_path: str) -> bool:
    name = PurePosixPath(rel_path.replace("\\", "/")).name.lower()
    if name == ".env" or name.startswith(".env."):
        return True
    return any(name.endswith(suffix) for suffix in _FORBIDDEN_SECRET_SUFFIXES)


def _redact_stage(
    stage: StageResult,
    replacements: Sequence[tuple[str, str]],
) -> StageResult:
    return StageResult(
        stage=stage.stage,
        ok=stage.ok,
        exit_code=stage.exit_code,
        duration_ms=stage.duration_ms,
        detail=redact_host_paths(stage.detail, replacements=replacements),
        leaks=redact_host_paths(list(stage.leaks), replacements=replacements),
        evidence=redact_host_paths(dict(stage.evidence), replacements=replacements),
    )


def run_auto_upgrade_canary_rollback_drill(
    *,
    work_dir: Path | None = None,
    tamper_checksum: bool = False,
    inject_zip_slip: bool = False,
) -> StageResult:
    """Run an offline deterministic canary upgrade, checksum/zip-slip guard, and rollback drill."""
    stage_name = "auto_upgrade_canary_rollback"
    start = time.perf_counter()
    if work_dir is not None:
        Path(work_dir).mkdir(parents=True, exist_ok=True)
    drill_root = Path(
        tempfile.mkdtemp(
            prefix="fractalpus-canary-drill-",
            dir=str(work_dir) if work_dir is not None else None,
        )
    )
    swapped = False
    target_dir = drill_root / "target"
    backup_dir = drill_root / "backup"
    staging_dir = drill_root / "staging"
    try:
        # 1. Baseline installation (v1.0.0)
        target_dir.mkdir(parents=True, exist_ok=True)
        baseline_manifest = {"version": "1.0.0", "channel": "stable"}
        (target_dir / "manifest.json").write_text(
            json.dumps(baseline_manifest, indent=2) + "\n",
            encoding="utf-8",
        )
        (target_dir / "app.txt").write_text("crucible app baseline v1.0.0\n", encoding="utf-8")
        baseline_snapshot = _snapshot_directory(target_dir)

        # 2. Build canary release archive (v1.0.1)
        zip_path = drill_root / "canary-v1.0.1.zip"
        canary_manifest = {"version": "1.0.1", "channel": "canary"}
        with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(canary_manifest, indent=2) + "\n")
            zf.writestr("app.txt", "crucible app canary v1.0.1\n")
            if inject_zip_slip:
                zf.writestr("../escape.txt", "should never be extracted\n")

        # 3. Generate SHA256SUMS.txt (optionally tampered)
        actual_sha256 = _sha256_file(zip_path)
        expected_sha256 = (
            ("0" if actual_sha256[0] != "0" else "1") + actual_sha256[1:]
            if tamper_checksum
            else actual_sha256
        )
        sums_path = drill_root / "SHA256SUMS.txt"
        sums_path.write_text(f"{expected_sha256}  {zip_path.name}\n", encoding="utf-8")

        # 4. Validate SHA-256 FIRST via production verifier (fail-closed)
        sums_text = sums_path.read_text(encoding="utf-8")
        verify_res = verify_release_artifacts([zip_path], sums_text)
        if not verify_res.get("ok"):
            unchanged = _snapshot_directory(target_dir) == baseline_snapshot
            return StageResult(
                stage=stage_name,
                ok=False,
                exit_code=1,
                duration_ms=_elapsed_ms(start),
                detail=f"checksum mismatch detected before extraction: {verify_res.get('error')}",
                evidence={
                    "expected_sha256": expected_sha256,
                    "actual_sha256": actual_sha256,
                    "used_production_verifier": True,
                    "baseline_unchanged": unchanged,
                    "tamper_checksum": tamper_checksum,
                },
            )

        # 5. Validate EVERY zip member for zip-slip BEFORE extracting any file
        staging_resolved = staging_dir.resolve()
        with zipfile.ZipFile(zip_path, mode="r") as zf:
            members = zf.namelist()
            for member in members:
                unsafe_reason = _is_unsafe_zip_member(member)
                if unsafe_reason is not None:
                    unchanged = _snapshot_directory(target_dir) == baseline_snapshot
                    return StageResult(
                        stage=stage_name,
                        ok=False,
                        exit_code=1,
                        duration_ms=_elapsed_ms(start),
                        detail=f"unsafe zip-slip archive entry rejected: {unsafe_reason}",
                        evidence={
                            "rejected_entry": member,
                            "used_production_verifier": True,
                            "baseline_unchanged": unchanged,
                            "inject_zip_slip": inject_zip_slip,
                        },
                    )
                dest = (staging_dir / member).resolve()
                if not dest.is_relative_to(staging_resolved):
                    unchanged = _snapshot_directory(target_dir) == baseline_snapshot
                    return StageResult(
                        stage=stage_name,
                        ok=False,
                        exit_code=1,
                        duration_ms=_elapsed_ms(start),
                        detail=f"unsafe zip-slip archive entry escapes staging dir: {member!r}",
                        evidence={
                            "rejected_entry": member,
                            "used_production_verifier": True,
                            "baseline_unchanged": unchanged,
                            "inject_zip_slip": inject_zip_slip,
                        },
                    )

        # 6-10. Execute apply + failing canary + auto-rollback via production helper
        seen_canary_version: str | None = None

        def _apply_fn() -> dict[str, Any]:
            if staging_dir.exists():
                _remove_tree(staging_dir)
            staging_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zip_path, mode="r") as zf:
                zf.extractall(staging_dir)
            for item in list(target_dir.iterdir()):
                if item.is_dir():
                    _remove_tree(item)
                else:
                    item.unlink()
            for item in list(staging_dir.iterdir()):
                shutil.move(str(item), str(target_dir / item.name))
            return {"ok": True}

        def _canary_probe_and_rollback() -> dict[str, Any]:
            nonlocal seen_canary_version
            canary_data = json.loads((target_dir / "manifest.json").read_text(encoding="utf-8"))
            seen_canary_version = canary_data.get("version")
            if seen_canary_version != "1.0.1":
                raise RuntimeError(
                    f"canary health probe failed: expected 1.0.1, got {seen_canary_version!r}"
                )
            return {
                "ok": False,
                "passed_count": 4,
                "total_count": 5,
                "score": "4/5",
                "failed_probes": ["drill_rollback_trigger"],
            }

        rb_result = apply_upgrade_with_canary_rollback(
            live_dir=target_dir,
            backup_dir=backup_dir,
            apply_fn=_apply_fn,
            canary_fn=_canary_probe_and_rollback,
            prior_version="1.0.0",
            target_version="1.0.1",
            rollback_on_failure=True,
        )

        # Verify automatic rollback status and byte-exact baseline restoration
        restored_snapshot = _snapshot_directory(target_dir)
        restored_manifest = json.loads((target_dir / "manifest.json").read_text(encoding="utf-8"))
        rollback_contract_ok = (
            rb_result.get("rolled_back") is True
            and rb_result.get("rollback_ok") is True
            and rb_result.get("status") == "rolled_back"
            and seen_canary_version == "1.0.1"
        )
        byte_exact = (
            restored_snapshot == baseline_snapshot and restored_manifest.get("version") == "1.0.0"
        )
        if not rollback_contract_ok or not byte_exact:
            return StageResult(
                stage=stage_name,
                ok=False,
                exit_code=1,
                duration_ms=_elapsed_ms(start),
                detail="rollback failed production contract or byte-exact baseline restoration check",
                evidence={
                    "used_production_verifier": True,
                    "used_production_rollback": True,
                    "rollback_status": rb_result.get("status"),
                    "rolled_back": rb_result.get("rolled_back"),
                    "rollback_ok": rb_result.get("rollback_ok"),
                    "canary_version": seen_canary_version,
                    "restored_version": restored_manifest.get("version"),
                    "baseline_files": sorted(baseline_snapshot.keys()),
                    "restored_files": sorted(restored_snapshot.keys()),
                },
            )

        return StageResult(
            stage=stage_name,
            ok=True,
            exit_code=0,
            duration_ms=_elapsed_ms(start),
            detail="sha256 verified, zip-slip checked, canary v1.0.1 probed, baseline v1.0.0 restored byte-exact",
            evidence={
                "sha256": actual_sha256,
                "members_checked": len(members),
                "canary_version": seen_canary_version,
                "restored_version": restored_manifest.get("version"),
                "baseline_files": sorted(baseline_snapshot.keys()),
                "byte_exact_rollback": True,
                "used_production_verifier": True,
                "used_production_rollback": True,
                "rollback_status": rb_result.get("status"),
                "rolled_back": rb_result.get("rolled_back"),
                "rollback_ok": rb_result.get("rollback_ok"),
            },
        )
    except Exception as exc:  # noqa: BLE001  # pragma: no cover - defensive cleanup path
        if swapped and backup_dir.exists():
            try:
                if target_dir.exists():
                    target_dir.replace(drill_root / "canary_error_retired")
                backup_dir.replace(target_dir)
            except OSError:
                pass
        return StageResult(
            stage=stage_name,
            ok=False,
            exit_code=1,
            duration_ms=_elapsed_ms(start),
            detail=f"auto-upgrade drill error: {exc}",
        )
    finally:
        _remove_tree(drill_root)


def _stage_import_and_cli_smoke(
    starter_root: Path,
    *,
    timeout_seconds: int,
    env: dict[str, str],
    candidate_root: Path | None = None,
) -> StageResult:
    stage_name = "import_and_cli_smoke"
    start = time.perf_counter()
    cand_root = _resolve_candidate_repo_root(candidate_root)
    expected_pkg_root = (cand_root / "fractalpus").resolve()
    expected_version = _read_candidate_version(cand_root)
    try:
        ver = _run_cmd(
            [sys.executable, "-m", "fractalpus", "--version"],
            cwd=starter_root,
            timeout_seconds=timeout_seconds,
            env=env,
        )
        hlp = _run_cmd(
            [sys.executable, "-m", "fractalpus", "--help"],
            cwd=starter_root,
            timeout_seconds=timeout_seconds,
            env=env,
        )
        origin_probe = _run_cmd(
            [
                sys.executable,
                "-c",
                "import json, fractalpus; print(json.dumps({'file': getattr(fractalpus, '__file__', ''), 'version': getattr(fractalpus, '__version__', '')}))",
            ],
            cwd=starter_root,
            timeout_seconds=timeout_seconds,
            env=env,
        )
    except Exception as exc:  # noqa: BLE001
        return StageResult(
            stage=stage_name,
            ok=False,
            exit_code=1,
            duration_ms=_elapsed_ms(start),
            detail=f"CLI smoke invocation failed: {exc}",
        )

    imported_file_raw = ""
    imported_version = ""
    origin_matches = False
    if origin_probe.returncode == 0:
        try:
            probe_data = json.loads(origin_probe.stdout.strip())
            if isinstance(probe_data, dict):
                imported_file_raw = str(probe_data.get("file", "") or "")
                imported_version = str(probe_data.get("version", "") or "").strip()
        except json.JSONDecodeError:
            pass

    imported_file_label = ""
    if imported_file_raw:
        try:
            imported_path = Path(imported_file_raw).resolve()
            origin_matches = imported_path.is_relative_to(expected_pkg_root)
            if origin_matches:
                imported_file_label = f"<candidate_root>/{imported_path.relative_to(cand_root).as_posix()}"
            else:
                imported_file_label = redact_host_paths(
                    str(imported_path),
                    replacements=((str(cand_root), "<candidate_root>"),),
                )
        except Exception:  # noqa: BLE001
            origin_matches = False
            imported_file_label = "<unresolved-origin>"

    ver_stdout = ver.stdout.strip()
    ver_tokens = ver_stdout.split()
    ver_last_token = ver_tokens[-1] if ver_tokens else ""
    if expected_version:
        version_matches = (
            imported_version == expected_version
            and (ver_last_token == expected_version or expected_version in ver_stdout)
        )
    else:
        version_matches = True

    combined = f"{ver.stdout}\n{ver.stderr}\n{hlp.stdout}\n{hlp.stderr}\n{origin_probe.stderr}"
    leaks = scan_for_host_leaks(combined, allow_paths=())
    ok = (
        ver.returncode == 0
        and hlp.returncode == 0
        and origin_probe.returncode == 0
        and origin_matches
        and version_matches
        and not leaks
    )
    if ver.returncode != 0:
        exit_code = ver.returncode
    elif hlp.returncode != 0:
        exit_code = hlp.returncode
    elif origin_probe.returncode != 0:
        exit_code = origin_probe.returncode
    else:
        exit_code = 0 if ok else 1

    detail_parts = [
        f"--version rc={ver.returncode} ({ver_stdout or 'empty'})",
        f"--help rc={hlp.returncode}",
        f"origin_matches={origin_matches}",
        f"version_matches={version_matches}",
    ]
    if not origin_matches:
        detail_parts.append("imported fractalpus outside candidate checkout")
    if not version_matches:
        detail_parts.append(
            f"version mismatch: expected={expected_version}, imported={imported_version or 'empty'}"
        )
    if leaks:
        detail_parts.append(f"host leaks={len(leaks)}")

    return StageResult(
        stage=stage_name,
        ok=ok,
        exit_code=exit_code,
        duration_ms=_elapsed_ms(start),
        detail=", ".join(detail_parts),
        leaks=leaks,
        evidence={
            "version_rc": ver.returncode,
            "version_stdout": ver_stdout,
            "help_rc": hlp.returncode,
            "origin_probe_rc": origin_probe.returncode,
            "candidate_root": "<candidate_root>",
            "expected_version": expected_version,
            "imported_file": imported_file_label,
            "imported_version": imported_version,
            "origin_matches_candidate": origin_matches,
            "version_matches_candidate": version_matches,
        },
    )


def _stage_init_onboarding(
    starter_root: Path,
    *,
    timeout_seconds: int,
    env: dict[str, str],
) -> StageResult:
    stage_name = "init_onboarding"
    start = time.perf_counter()
    if not (starter_root / ".git").is_dir():
        return StageResult(
            stage=stage_name,
            ok=False,
            exit_code=1,
            duration_ms=_elapsed_ms(start),
            detail="broken starter repository: missing .git directory before init onboarding",
            evidence={"git_dir_exists": False},
        )

    try:
        proc = _run_cmd(
            [sys.executable, "-m", "fractalpus", "init", str(starter_root), "-y"],
            cwd=starter_root,
            timeout_seconds=timeout_seconds,
            env=env,
        )
    except Exception as exc:  # noqa: BLE001
        return StageResult(
            stage=stage_name,
            ok=False,
            exit_code=1,
            duration_ms=_elapsed_ms(start),
            detail=f"init invocation failed: {exc}",
        )

    agents_ok = (starter_root / "AGENTS.md").is_file()
    ops_dir_ok = (starter_root / ".ops").is_dir()
    ops_cfg_ok = (starter_root / ".ops" / "fractalpus.json").is_file()

    dir_leaks = scan_directory_for_host_leaks(starter_root, allow_paths=(starter_root,))
    out_leaks = scan_for_host_leaks(
        f"{proc.stdout}\n{proc.stderr}",
        allow_paths=(starter_root, Path.home()),
    )
    leaks = sorted(set(dir_leaks + out_leaks))

    missing: list[str] = []
    if not agents_ok:
        missing.append("AGENTS.md")
    if not ops_dir_ok:
        missing.append(".ops/")
    if not ops_cfg_ok:
        missing.append(".ops/fractalpus.json")

    ok = proc.returncode == 0 and not missing and not leaks
    detail_parts = [f"init rc={proc.returncode}"]
    if missing:
        detail_parts.append(f"missing artifacts: {', '.join(missing)}")
    if leaks:
        detail_parts.append(f"host leaks={len(leaks)}")
    if ok:
        detail_parts.append("onboarded cleanly with AGENTS.md and .ops/fractalpus.json")

    return StageResult(
        stage=stage_name,
        ok=ok,
        exit_code=proc.returncode if proc.returncode != 0 else (0 if ok else 1),
        duration_ms=_elapsed_ms(start),
        detail="; ".join(detail_parts),
        leaks=leaks,
        evidence={
            "init_rc": proc.returncode,
            "agents_md_exists": agents_ok,
            "ops_dir_exists": ops_dir_ok,
            "ops_config_exists": ops_cfg_ok,
            "missing_artifacts": missing,
            "dir_leaks_count": len(dir_leaks),
            "out_leaks_count": len(out_leaks),
        },
    )


def _stage_doctor_health(
    starter_root: Path,
    *,
    timeout_seconds: int,
    env: dict[str, str],
) -> StageResult:
    stage_name = "doctor_health"
    start = time.perf_counter()
    try:
        proc = _run_cmd(
            [sys.executable, "-m", "fractalpus", "doctor", "--repo", str(starter_root), "--json"],
            cwd=starter_root,
            timeout_seconds=timeout_seconds,
            env=env,
        )
    except Exception as exc:  # noqa: BLE001
        return StageResult(
            stage=stage_name,
            ok=False,
            exit_code=1,
            duration_ms=_elapsed_ms(start),
            detail=f"doctor invocation failed: {exc}",
        )

    combined = f"{proc.stdout}\n{proc.stderr}"
    has_traceback = "Traceback (most recent call last):" in combined
    leaks = scan_for_host_leaks(combined, allow_paths=(starter_root, Path.home()))

    parsed: Any = None
    parse_error: str | None = None
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        parse_error = str(exc)

    valid_shape = isinstance(parsed, dict) and isinstance(parsed.get("checks"), list)
    checks_list = parsed.get("checks", []) if valid_shape else []

    warn_checks: list[str] = []
    fail_checks: list[str] = []
    for item in checks_list:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "")).upper()
        name = str(item.get("name", item.get("id", "unknown")))
        if status == "WARN":
            warn_checks.append(name)
        elif status in ("FAIL", "ERROR"):
            fail_checks.append(name)

    doctor_ok = bool(parsed.get("ok")) if isinstance(parsed, dict) and "ok" in parsed else None
    checks_nonempty = len(checks_list) > 0
    all_checks_dicts = all(isinstance(item, dict) for item in checks_list)
    ok = (
        proc.returncode == 0
        and valid_shape
        and checks_nonempty
        and all_checks_dicts
        and doctor_ok is True
        and not fail_checks
        and not has_traceback
        and not leaks
    )

    detail_parts = [f"doctor rc={proc.returncode}", f"checks={len(checks_list)}"]
    if parse_error:
        detail_parts.append(f"invalid JSON: {parse_error}")
    elif not valid_shape:
        detail_parts.append("JSON missing checks list")
    if valid_shape and not checks_nonempty:
        detail_parts.append("empty checks list")
    if valid_shape and not all_checks_dicts:
        detail_parts.append("non-dict check entry detected")
    if doctor_ok is not True:
        detail_parts.append(f"doctor_ok={doctor_ok!r}")
    if has_traceback:
        detail_parts.append("unhandled traceback detected")
    if warn_checks:
        detail_parts.append(f"warn={','.join(warn_checks)}")
    if fail_checks:
        detail_parts.append(f"fail={','.join(fail_checks)}")
    if leaks:
        detail_parts.append(f"host leaks={len(leaks)}")

    return StageResult(
        stage=stage_name,
        ok=ok,
        exit_code=proc.returncode if proc.returncode != 0 else (0 if ok else 1),
        duration_ms=_elapsed_ms(start),
        detail="; ".join(detail_parts),
        leaks=leaks,
        evidence={
            "doctor_exit_code": proc.returncode,
            "doctor_ok": doctor_ok,
            "checks_count": len(checks_list),
            "warn_checks": warn_checks,
            "fail_checks": fail_checks,
            "has_traceback": has_traceback,
            "valid_json_shape": valid_shape,
        },
    )


def _stage_swarm_plan_and_pr_hygiene(
    starter_root: Path,
    stack: str,
    *,
    timeout_seconds: int,
    env: dict[str, str],
) -> StageResult:
    stage_name = "swarm_plan_and_pr_hygiene"
    start = time.perf_counter()
    if not (starter_root / ".git").is_dir():
        return StageResult(
            stage=stage_name,
            ok=False,
            exit_code=1,
            duration_ms=_elapsed_ms(start),
            detail="broken starter repository: missing .git directory for PR hygiene check",
            evidence={"git_dir_exists": False},
        )

    branch_name = "feat/crucible-smoke"
    try:
        try:
            verify_git_toplevel_inside(starter_root, starter_root, env=env)
        except (RuntimeError, subprocess.CalledProcessError) as exc:
            return StageResult(
                stage=stage_name,
                ok=False,
                exit_code=1,
                duration_ms=_elapsed_ms(start),
                detail=f"git toplevel isolation check failed: {exc}",
            )

        co = _run_cmd(
            ["git", "checkout", "-b", branch_name],
            cwd=starter_root,
            timeout_seconds=timeout_seconds,
            env=env,
        )
        if co.returncode != 0:
            return StageResult(
                stage=stage_name,
                ok=False,
                exit_code=co.returncode,
                duration_ms=_elapsed_ms(start),
                detail=f"git checkout -b {branch_name} failed: {co.stderr.strip()}",
            )

        rel_path, disjoint_cones = stage_change_for_stack(starter_root, stack)

        cone_valid = len(disjoint_cones) == 2 and all(
            isinstance(cone, list) and len(cone) > 0 for cone in disjoint_cones
        )
        cone_a = {p.replace("\\", "/") for p in disjoint_cones[0]} if cone_valid else set()
        cone_b = {p.replace("\\", "/") for p in disjoint_cones[1]} if cone_valid else set()
        overlap = sorted(cone_a & cone_b)

        lanes = [
            {"slot": f"crucible-{stack}-lane-{idx}", "owned_globs": list(cone)}
            for idx, cone in enumerate(disjoint_cones, start=1)
        ]
        s0_result = verify_lanes_disjoint_s0(lanes)
        s0_disjoint_ok = bool(
            s0_result.get("ok") is True
            and s0_result.get("disjoint_verified") is True
            and s0_result.get("overlap_count", 1) == 0
        )

        add = _run_cmd(
            ["git", "add", "--", rel_path],
            cwd=starter_root,
            timeout_seconds=timeout_seconds,
            env=env,
        )
        diff_check = _run_cmd(
            ["git", "diff", "--cached", "--check"],
            cwd=starter_root,
            timeout_seconds=timeout_seconds,
            env=env,
        )
        status_proc = _run_cmd(
            ["git", "status", "--porcelain"],
            cwd=starter_root,
            timeout_seconds=timeout_seconds,
            env=env,
        )
        diff_proc = _run_cmd(
            ["git", "diff", "--cached"],
            cwd=starter_root,
            timeout_seconds=timeout_seconds,
            env=env,
        )
        branch_proc = _run_cmd(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=starter_root,
            timeout_seconds=timeout_seconds,
            env=env,
        )
    except Exception as exc:  # noqa: BLE001
        return StageResult(
            stage=stage_name,
            ok=False,
            exit_code=1,
            duration_ms=_elapsed_ms(start),
            detail=f"PR hygiene check error: {exc}",
        )

    staged_files: list[str] = []
    for line in status_proc.stdout.splitlines():
        if len(line) >= 4 and line[0] not in (" ", "?"):
            raw_path = line[3:].strip()
            if " -> " in raw_path:
                raw_path = raw_path.split(" -> ", 1)[1].strip()
            staged_files.append(raw_path.strip('"').replace("\\", "/"))

    secret_files = [f for f in staged_files if _is_forbidden_secret_filename(f)]

    probe_text = ""
    probe_file = starter_root / rel_path
    if probe_file.is_file():
        probe_text = probe_file.read_text(encoding="utf-8", errors="replace")

    leaks = sorted(
        set(
            scan_for_host_leaks(diff_proc.stdout, allow_paths=(starter_root,))
            + scan_for_host_leaks(probe_text, allow_paths=(starter_root,))
        )
    )

    current_branch = branch_proc.stdout.strip()
    branch_ok = bool(current_branch) and current_branch != "main"

    commit_rc = -1
    commit_err = ""
    if (
        add.returncode == 0
        and diff_check.returncode == 0
        and cone_valid
        and not overlap
        and s0_disjoint_ok
        and not secret_files
        and not leaks
        and branch_ok
    ):
        commit_proc = _run_cmd(
            ["git", "commit", "-m", f"feat(crucible): {stack} smoke probe"],
            cwd=starter_root,
            timeout_seconds=timeout_seconds,
            env=env,
        )
        commit_rc = commit_proc.returncode
        commit_err = commit_proc.stderr.strip()

    ok = (
        add.returncode == 0
        and diff_check.returncode == 0
        and cone_valid
        and not overlap
        and s0_disjoint_ok
        and not secret_files
        and not leaks
        and branch_ok
        and commit_rc == 0
    )

    detail_parts = [f"branch={current_branch}", f"staged={len(staged_files)}"]
    if not cone_valid:
        detail_parts.append("invalid disjoint cones")
    if overlap:
        detail_parts.append(f"cone overlap={','.join(overlap)}")
    if not s0_disjoint_ok:
        detail_parts.append("s0 disjoint verification failed")
    if diff_check.returncode != 0:
        detail_parts.append("git diff --cached --check failed")
    if secret_files:
        detail_parts.append(f"forbidden secret files={','.join(secret_files)}")
    if leaks:
        detail_parts.append(f"host leaks={len(leaks)}")
    if not branch_ok:
        detail_parts.append("branch must not be main")
    if commit_rc not in (0, -1):
        detail_parts.append(f"git commit rc={commit_rc}: {commit_err}")

    return StageResult(
        stage=stage_name,
        ok=ok,
        exit_code=0 if ok else 1,
        duration_ms=_elapsed_ms(start),
        detail="; ".join(detail_parts),
        leaks=leaks,
        evidence={
            "branch": current_branch,
            "staged_probe": rel_path,
            "disjoint_cones": disjoint_cones,
            "cone_overlap": overlap,
            "disjoint_validator": "fractalpus.bus.merkle_s0.verify_lanes_disjoint_s0",
            "s0_validation": s0_result,
            "staged_count": len(staged_files),
            "diff_check_rc": diff_check.returncode,
            "secret_files": secret_files,
            "commit_rc": commit_rc,
        },
    )


def run_stack_crucible(
    stack: str,
    *,
    base_dir: str | Path | None = None,
    keep_temp: bool = False,
    broken_starter: bool = False,
    inject_leak: bool = False,
    tamper_checksum: bool = False,
    timeout_seconds: int = 120,
    candidate_root: Path | None = None,
) -> StackCrucibleResult:
    """Run all 5 crucible stages against a fresh isolated starter repository."""
    norm = normalize_stack_name(stack)
    starter_label = f"crucible-{norm}-isolated"
    if base_dir is not None:
        Path(base_dir).mkdir(parents=True, exist_ok=True)
    config_dir: Path | None = Path(
        tempfile.mkdtemp(
            prefix="fractalpus-crucible-cfg-",
            dir=str(base_dir) if base_dir is not None else None,
        )
    )
    env = _clean_subprocess_env(config_dir=config_dir, candidate_root=candidate_root)
    starter_root: Path | None = None
    stages: list[StageResult] = []
    all_leaks: set[str] = set()
    error: str | None = None
    kept_temp_dir: str | None = None

    try:
        starter_root = create_starter_repo(norm, base_dir=base_dir)
        replacements: list[tuple[str, str]] = [
            (str(starter_root), f"<{starter_label}>"),
            (str(starter_root.resolve()), f"<{starter_label}>"),
            (str(config_dir), "<crucible-config-isolated>"),
            (str(config_dir.resolve()), "<crucible-config-isolated>"),
        ]

        if broken_starter:
            _remove_tree(starter_root / ".git")

        if inject_leak:
            (starter_root / "leak_probe.txt").write_text(
                "D:\\Fractalpus\\secret.py\n",
                encoding="utf-8",
            )

        stage_runners = [
            lambda: _stage_import_and_cli_smoke(
                starter_root,
                timeout_seconds=timeout_seconds,
                env=env,
                candidate_root=candidate_root,
            ),
            lambda: _stage_init_onboarding(
                starter_root,
                timeout_seconds=timeout_seconds,
                env=env,
            ),
            lambda: _stage_doctor_health(
                starter_root,
                timeout_seconds=timeout_seconds,
                env=env,
            ),
            lambda: _stage_swarm_plan_and_pr_hygiene(
                starter_root,
                norm,
                timeout_seconds=timeout_seconds,
                env=env,
            ),
            lambda: run_auto_upgrade_canary_rollback_drill(
                tamper_checksum=tamper_checksum,
            ),
        ]

        for runner in stage_runners:
            raw_stage = runner()
            redacted = _redact_stage(raw_stage, replacements)
            stages.append(redacted)
            all_leaks.update(redacted.leaks)

        if keep_temp:
            kept_temp_dir = str(starter_root)
    except Exception as exc:  # noqa: BLE001
        replacements = []
        if starter_root is not None:
            replacements.append((str(starter_root), f"<{starter_label}>"))
            replacements.append((str(starter_root.resolve()), f"<{starter_label}>"))
            if keep_temp:
                kept_temp_dir = str(starter_root)
        if config_dir is not None:
            replacements.append((str(config_dir), "<crucible-config-isolated>"))
            replacements.append((str(config_dir.resolve()), "<crucible-config-isolated>"))
        error = redact_host_paths(str(exc), replacements=replacements)
    finally:
        if starter_root is not None and not keep_temp:
            _remove_tree(starter_root)
        if config_dir is not None and not keep_temp:
            _remove_tree(config_dir)

    final_replacements: list[tuple[str, str]] = []
    if starter_root is not None:
        final_replacements.append((str(starter_root), f"<{starter_label}>"))
        final_replacements.append((str(starter_root.resolve()), f"<{starter_label}>"))
    if config_dir is not None:
        final_replacements.append((str(config_dir), "<crucible-config-isolated>"))
        final_replacements.append((str(config_dir.resolve()), "<crucible-config-isolated>"))

    redacted_leaks = sorted(
        redact_host_paths(
            list(all_leaks),
            replacements=final_replacements,
        )
    )
    ok = error is None and bool(stages) and all(stage.ok for stage in stages) and not redacted_leaks
    return StackCrucibleResult(
        stack=norm,
        ok=ok,
        stages=stages,
        leaks=redacted_leaks,
        starter_label=starter_label,
        kept_temp_dir=kept_temp_dir,
        error=error,
    )


def run_downstream_transfer_crucible(
    *,
    stacks: Sequence[str] = SUPPORTED_STACKS,
    base_dir: str | Path | None = None,
    keep_temp: bool = False,
    broken_starter: bool = False,
    inject_leak: bool = False,
    tamper_checksum: bool = False,
    timeout_seconds: int = 120,
    candidate_root: Path | None = None,
) -> DownstreamTransferCrucibleReceiptV1:
    """Run the full downstream transfer crucible across the requested stacks."""
    overall_start = time.perf_counter()
    normalized_stacks = [normalize_stack_name(s) for s in stacks]
    results: list[StackCrucibleResult] = []

    for norm_stack in normalized_stacks:
        results.append(
            run_stack_crucible(
                norm_stack,
                base_dir=base_dir,
                keep_temp=keep_temp,
                broken_starter=broken_starter,
                inject_leak=inject_leak,
                tamper_checksum=tamper_checksum,
                timeout_seconds=timeout_seconds,
                candidate_root=candidate_root,
            )
        )

    stacks_passed = sum(1 for r in results if r.ok)
    stacks_failed = len(results) - stacks_passed
    total_stages = sum(len(r.stages) for r in results)
    stages_passed = sum(1 for r in results for s in r.stages if s.ok)
    stages_failed = total_stages - stages_passed

    receipt = DownstreamTransferCrucibleReceiptV1(
        ok=bool(results) and stacks_failed == 0,
        generated_at=datetime.now(timezone.utc).isoformat(),
        stacks=normalized_stacks,
        results=results,
        total_duration_ms=_elapsed_ms(overall_start),
        python_version=sys.version.split()[0],
        platform=_platform.platform(),
        leaks=[],
        summary={
            "stacks_total": len(results),
            "stacks_passed": stacks_passed,
            "stacks_failed": stacks_failed,
            "stages_total": total_stages,
            "stages_passed": stages_passed,
            "stages_failed": stages_failed,
        },
    )

    if not keep_temp:
        receipt_leaks = sorted(
            set(
                scan_for_host_leaks(receipt.to_json(), allow_paths=())
                + scan_for_host_leaks(receipt.to_markdown(), allow_paths=())
            )
        )
        if receipt_leaks:
            receipt.leaks.extend(receipt_leaks)
            receipt.ok = False

    return receipt
