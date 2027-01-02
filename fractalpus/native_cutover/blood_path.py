"""Cross-OS <5ms stripped-PATH auto-locator for Blood and fractalpus-native.

Pure Python 3.10+ stdlib only. Safe under ``python -I`` and ``python -B``.
Performs zero subprocess calls during discovery (pure filesystem stat).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_PKG_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_REPO_ROOT = _PKG_ROOT.parent


def _is_windows(platform_name: str | None) -> bool:
    name = (platform_name if platform_name is not None else platform.system()).strip().lower()
    return name.startswith("win")


def _home_dir(env: Mapping[str, str], is_win: bool) -> Path | None:
    if is_win:
        raw = env.get("USERPROFILE") or env.get("HOME")
        if not raw and env.get("HOMEDRIVE") and env.get("HOMEPATH"):
            raw = f"{env['HOMEDRIVE']}{env['HOMEPATH']}"
    else:
        raw = env.get("HOME") or env.get("USERPROFILE")
    if raw:
        return Path(raw)
    try:
        return Path.home()
    except RuntimeError:
        return None


def _is_existing_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _resolve_repo_root(repo_root: Path | str | None) -> Path:
    if repo_root is not None:
        return Path(repo_root)
    return _DEFAULT_REPO_ROOT


def _scan_path_dirs(
    env: Mapping[str, str],
    exe_name: str,
    is_win: bool,
) -> list[Path]:
    raw_path = env.get("PATH") or env.get("Path") or ""
    if not raw_path:
        return []
    sep = ";" if is_win else ":"
    candidates: list[Path] = []
    seen: set[str] = set()
    for entry in raw_path.split(sep):
        cleaned = entry.strip().strip('"')
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        candidates.append(Path(cleaned) / exe_name)
    return candidates


def _blood_standard_candidates(
    env: Mapping[str, str],
    root: Path,
    is_win: bool,
) -> list[Path]:
    exe = "blood.exe" if is_win else "blood"
    home = _home_dir(env, is_win)
    candidates: list[Path] = []
    if is_win:
        local_appdata = env.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            lad = Path(local_appdata)
            candidates.extend(
                [
                    lad / "Programs" / "Blood" / "bin" / exe,
                    lad / "Programs" / "Blood" / exe,
                    lad / "blood" / "bin" / exe,
                ]
            )
        if home is not None:
            candidates.extend(
                [
                    home / ".blood" / "bin" / exe,
                    home / ".local" / "bin" / exe,
                    home / ".cargo" / "bin" / exe,
                ]
            )
        program_files = env.get("ProgramFiles") or env.get("PROGRAMFILES") or ""
        if program_files.strip():
            candidates.append(Path(program_files.strip()) / "Blood" / "bin" / exe)
        candidates.append(root / "fractalpus-native" / "toolchain" / "bin" / exe)
    else:
        if home is not None:
            candidates.extend(
                [
                    home / ".local" / "bin" / exe,
                    home / ".blood" / "bin" / exe,
                    home / ".cargo" / "bin" / exe,
                ]
            )
        candidates.extend(
            [
                Path("/opt/homebrew/bin") / exe,
                Path("/usr/local/bin") / exe,
                Path("/usr/bin") / exe,
                root / "fractalpus-native" / "toolchain" / "bin" / exe,
            ]
        )
    return candidates


def _native_repo_candidates(root: Path, is_win: bool) -> list[Path]:
    exe = "fractalpus-native.exe" if is_win else "fractalpus-native"
    return [
        root / "fractalpus-native" / "target" / "release" / exe,
        root / "fractalpus-native" / "bin" / exe,
        root / ".ops" / "bin" / exe,
    ]


def _native_install_candidates(env: Mapping[str, str], is_win: bool) -> list[Path]:
    exe = "fractalpus-native.exe" if is_win else "fractalpus-native"
    home = _home_dir(env, is_win)
    candidates: list[Path] = [_PKG_ROOT / "native_cutover" / "bin" / exe]
    if home is not None:
        candidates.extend(
            [
                home / ".gemini" / "config" / "plugins" / "fractalpus" / "bin" / exe,
                home / ".fractalpus" / "bin" / exe,
            ]
        )
    if is_win:
        local_appdata = env.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            candidates.append(Path(local_appdata) / "fractalpus" / "bin" / exe)
    if home is not None:
        candidates.extend(
            [
                home / ".local" / "bin" / exe,
                home / ".cargo" / "bin" / exe,
            ]
        )
    return candidates


def _locate_blood_detailed(
    env: Mapping[str, str] | None = None,
    repo_root: Path | str | None = None,
    platform_name: str | None = None,
) -> tuple[Path | None, str | None, list[str]]:
    effective_env: Mapping[str, str] = os.environ if env is None else env
    is_win = _is_windows(platform_name)
    root = _resolve_repo_root(repo_root)
    exe = "blood.exe" if is_win else "blood"
    checked: list[str] = []

    for env_key in ("FRACTALPUS_BLOOD_BIN", "BLOOD_BIN"):
        override = effective_env.get(env_key, "").strip()
        if override:
            p = Path(override)
            checked.append(str(p))
            if _is_existing_file(p):
                return p, f"env:{env_key}", checked

    for p in _scan_path_dirs(effective_env, exe, is_win):
        checked.append(str(p))
        if _is_existing_file(p):
            return p, "path", checked

    for p in _blood_standard_candidates(effective_env, root, is_win):
        checked.append(str(p))
        if _is_existing_file(p):
            return p, "standard_dir", checked

    return None, None, checked


_POINTER_FILENAME = "fractalpus-native.current"
_STAMP_REL_PATH = Path(".ops") / "native_stamp.json"


def pointer_file_path(
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
) -> Path | None:
    """Return the atomic pointer file path (``~/.local/bin/fractalpus-native.current``)."""
    effective_env: Mapping[str, str] = os.environ if env is None else env
    is_win = _is_windows(platform_name)
    home = _home_dir(effective_env, is_win)
    if home is None:
        return None
    return home / ".local" / "bin" / _POINTER_FILENAME


def _resolve_pointer_target(pointer: Path) -> Path | None:
    """Read an atomic pointer file and return the target path if it exists on disk."""
    try:
        raw = pointer.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    target = Path(raw)
    if not target.is_absolute():
        target = pointer.parent / target
    if _is_existing_file(target):
        return target
    return None


def _locate_native_detailed(
    env: Mapping[str, str] | None = None,
    repo_root: Path | str | None = None,
    platform_name: str | None = None,
) -> tuple[Path | None, str | None, list[str]]:
    effective_env: Mapping[str, str] = os.environ if env is None else env
    is_win = _is_windows(platform_name)
    root = _resolve_repo_root(repo_root)
    exe = "fractalpus-native.exe" if is_win else "fractalpus-native"
    checked: list[str] = []

    override = effective_env.get("FRACTALPUS_NATIVE_BIN", "").strip()
    if override:
        p = Path(override)
        checked.append(str(p))
        if _is_existing_file(p):
            return p, "env:FRACTALPUS_NATIVE_BIN", checked

    for p in _scan_path_dirs(effective_env, exe, is_win):
        checked.append(str(p))
        if _is_existing_file(p):
            return p, "path", checked

    pointer = pointer_file_path(env=effective_env, platform_name=platform_name)
    if pointer is not None:
        checked.append(str(pointer))
        target = _resolve_pointer_target(pointer)
        if target is not None:
            return target, "pointer_file", checked

    for p in _native_repo_candidates(root, is_win):
        checked.append(str(p))
        if _is_existing_file(p):
            return p, "repo_dir", checked

    for p in _native_install_candidates(effective_env, is_win):
        checked.append(str(p))
        if _is_existing_file(p):
            return p, "install_dir", checked

    return None, None, checked


def load_native_stamp(
    repo_root: Path | str | None = None,
    *,
    stamp_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Load ``.ops/native_stamp.json`` (or ``stamp_path``), returning ``None`` if absent/invalid."""
    path = Path(stamp_path) if stamp_path is not None else (_resolve_repo_root(repo_root) / _STAMP_REL_PATH)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def evaluate_native_stamp_drift(
    expected_stamp: Mapping[str, Any] | None,
    actual_version: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Pure, zero-subprocess comparison of expected stamp vs. actual version receipt."""
    expected_out = dict(expected_stamp) if isinstance(expected_stamp, Mapping) else None
    actual_out = dict(actual_version) if isinstance(actual_version, Mapping) else None
    reasons: list[str] = []

    if not expected_out:
        reasons.append("missing_expected_stamp")
    if not actual_out:
        reasons.append("missing_actual_version")

    if expected_out and actual_out:
        for field in ("git_sha", "verb_digest"):
            exp_val = str(expected_out.get(field) or "").strip()
            act_val = str(actual_out.get(field) or "").strip()
            if not exp_val:
                reasons.append(f"missing_expected_{field}")
            elif not act_val:
                reasons.append(f"missing_actual_{field}")
            elif exp_val != act_val:
                reasons.append(f"{field}_mismatch:expected={exp_val}:actual={act_val}")

        if "crate_count" in expected_out and "crate_count" in actual_out:
            exp_cc = expected_out.get("crate_count")
            act_cc = actual_out.get("crate_count")
            if exp_cc != act_cc:
                reasons.append(f"crate_count_mismatch:expected={exp_cc}:actual={act_cc}")

    drifted = bool(reasons)
    return {
        "ok": not drifted,
        "drifted": drifted,
        "reasons": reasons,
        "expected": expected_out,
        "actual": actual_out,
    }


def check_native_stamp_drift(
    repo_root: Path | str | None = None,
    *,
    actual_version: Mapping[str, Any] | None = None,
    stamp_path: Path | str | None = None,
    binary_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Opt-in doctor diagnostics helper for SHA + ``verb_digest`` drift.

    Never called automatically by ``locate_blood``, ``locate_fractalpus_native``,
    or ``locate_all``.
    """
    expected = load_native_stamp(repo_root=repo_root, stamp_path=stamp_path)
    if expected is None:
        return {
            "ok": False,
            "drifted": True,
            "reasons": ["missing_stamp_file"],
            "expected": None,
            "actual": dict(actual_version) if isinstance(actual_version, Mapping) else None,
        }

    if actual_version is not None:
        return evaluate_native_stamp_drift(expected, actual_version)

    target_bin = (
        Path(binary_path)
        if binary_path is not None
        else locate_fractalpus_native(env=env, repo_root=repo_root, platform_name=platform_name)
    )
    if target_bin is None:
        return {
            "ok": False,
            "drifted": True,
            "reasons": ["binary_not_found"],
            "expected": expected,
            "actual": None,
        }

    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
    }
    if _is_windows(platform_name):
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if creationflags:
            run_kwargs["creationflags"] = creationflags

    try:
        proc = subprocess.run([str(target_bin), "version", "--json"], check=False, **run_kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "ok": False,
            "drifted": True,
            "reasons": [f"version_probe_failed:{type(exc).__name__}"],
            "expected": expected,
            "actual": None,
        }

    if proc.returncode != 0:
        return {
            "ok": False,
            "drifted": True,
            "reasons": [f"version_probe_nonzero_exit:{proc.returncode}"],
            "expected": expected,
            "actual": None,
        }

    try:
        parsed_actual = json.loads(proc.stdout.strip())
    except json.JSONDecodeError:
        return {
            "ok": False,
            "drifted": True,
            "reasons": ["version_probe_invalid_json"],
            "expected": expected,
            "actual": None,
        }
    if not isinstance(parsed_actual, dict):
        return {
            "ok": False,
            "drifted": True,
            "reasons": ["version_probe_invalid_payload"],
            "expected": expected,
            "actual": None,
        }
    return evaluate_native_stamp_drift(expected, parsed_actual)


def locate_blood(
    env: Mapping[str, str] | None = None,
    repo_root: Path | str | None = None,
    platform_name: str | None = None,
) -> Path | None:
    """Locate the ``blood`` compiler binary without spawning subprocesses."""
    path, _, _ = _locate_blood_detailed(env=env, repo_root=repo_root, platform_name=platform_name)
    return path


def locate_fractalpus_native(
    env: Mapping[str, str] | None = None,
    repo_root: Path | str | None = None,
    platform_name: str | None = None,
) -> Path | None:
    """Locate the ``fractalpus-native`` binary without spawning subprocesses."""
    path, _, _ = _locate_native_detailed(env=env, repo_root=repo_root, platform_name=platform_name)
    return path


def locate_all(
    env: Mapping[str, str] | None = None,
    repo_root: Path | str | None = None,
    platform_name: str | None = None,
) -> dict[str, Any]:
    """Locate both ``blood`` and ``fractalpus-native`` with tier and timing metadata."""
    t0 = time.perf_counter()
    blood_path, blood_tier, blood_candidates = _locate_blood_detailed(
        env=env, repo_root=repo_root, platform_name=platform_name
    )
    native_path, native_tier, native_candidates = _locate_native_detailed(
        env=env, repo_root=repo_root, platform_name=platform_name
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "blood": str(blood_path) if blood_path is not None else None,
        "blood_source": blood_tier,
        "blood_candidates": blood_candidates,
        "native": str(native_path) if native_path is not None else None,
        "native_source": native_tier,
        "native_candidates": native_candidates,
        "elapsed_ms": elapsed_ms,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="blood_path",
        description="Locate blood and fractalpus-native binaries in <5ms without subprocesses.",
    )
    parser.add_argument(
        "--tool",
        choices=("blood", "native", "all"),
        default="all",
        help="Which tool to locate (default: all).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    args = parser.parse_args(argv)

    result = locate_all()
    if args.as_json:
        if args.tool == "blood":
            payload = {
                "blood": result["blood"],
                "source": result["blood_source"],
                "elapsed_ms": result["elapsed_ms"],
                "candidates": result["blood_candidates"],
            }
        elif args.tool == "native":
            payload = {
                "native": result["native"],
                "source": result["native_source"],
                "elapsed_ms": result["elapsed_ms"],
                "candidates": result["native_candidates"],
            }
        else:
            payload = result
        print(json.dumps(payload))
        if args.tool == "blood":
            return 0 if result["blood"] else 1
        if args.tool == "native":
            return 0 if result["native"] else 1
        return 0 if (result["blood"] or result["native"]) else 1

    if args.tool == "blood":
        if result["blood"]:
            print(result["blood"])
            return 0
        return 1
    if args.tool == "native":
        if result["native"]:
            print(result["native"])
            return 0
        return 1

    print(f"blood={result['blood'] or ''}")
    print(f"native={result['native'] or ''}")
    return 0 if (result["blood"] or result["native"]) else 1


if __name__ == "__main__":
    sys.exit(main())
