"""Blood compiler discovery and isolated native target compilation cell."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from fractalpus.native_cutover.oracle_cells.common import (
    _BLOOD_EXE_NAME,
    _EXE_SUFFIX,
    _TARGET_BUILD_SPECS,
    NATIVE_TARGETS,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _candidate_blood_paths(base_dir: Path) -> list[Path]:
    candidates = [base_dir / _BLOOD_EXE_NAME]
    if _EXE_SUFFIX:
        candidates.append(base_dir / "blood")
    return candidates


def _first_existing_file(candidates: Sequence[Path]) -> Path | None:
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _ops_config_candidates(repo_root: Path) -> list[Path]:
    configs: list[Path] = [repo_root / ".ops" / "fractalpus.json"]
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common_raw = Path(proc.stdout.strip())
            common_dir = (
                common_raw if common_raw.is_absolute() else (repo_root / common_raw)
            ).resolve()
            common_cfg = common_dir.parent / ".ops" / "fractalpus.json"
            if common_cfg not in configs:
                configs.append(common_cfg)
    except (OSError, subprocess.SubprocessError):
        pass
    return configs


def discover_blood_compiler(repo_root: Path | None = None) -> Path | None:
    """Dynamically locate the Blood compiler binary without hardcoded host paths."""
    for env_key in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            cand = Path(raw).expanduser()
            if cand.is_file():
                return cand

    which_hit = shutil.which("blood")
    if which_hit:
        cand = Path(which_hit)
        if cand.is_file():
            return cand

    home = Path.home()
    home_dirs: list[Path] = [
        home / ".blood" / "bin",
        home / ".local" / "blood",
    ]
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        home_dirs.append(Path(local_app_data) / "Programs" / "Blood" / "bin")
    for directory in home_dirs:
        found = _first_existing_file(_candidate_blood_paths(directory))
        if found is not None:
            return found

    root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[3]
    )
    for cfg_path in _ops_config_candidates(root):
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        paths_cfg = data.get("paths")
        if not isinstance(paths_cfg, dict):
            continue
        runtime_raw = paths_cfg.get("ops_runtime_dir")
        if not isinstance(runtime_raw, str) or not runtime_raw.strip():
            continue
        bin_dir = (
            Path(runtime_raw.strip()).expanduser()
            / "research"
            / "blood"
            / "l2_b"
            / "bin"
            / "bin"
        )
        found = _first_existing_file(_candidate_blood_paths(bin_dir))
        if found is not None:
            return found

    return None


def _prune_and_remove_db(
    blood_bin: Path, tmp_db: Path, cwd: Path | None = None
) -> None:
    """Best-effort ``blood cache prune --db <tmp_db>`` and temp SQLite cleanup."""
    try:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(tmp_db)],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        pass
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(f"{tmp_db}{suffix}")
        try:
            if p.is_file():
                p.unlink()
            elif p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def compile_native_target(
    target: str,
    repo_root: Path,
    out_dir: Path,
    *,
    blood_bin: Path | None = None,
    release: bool = True,
    timeout_s: float = 240.0,
) -> Path:
    """Compile one Blood-native M3 target using an isolated temp cache DB."""
    if target not in _TARGET_BUILD_SPECS:
        raise ValueError(
            f"Unknown native target {target!r}; expected one of {NATIVE_TARGETS}"
        )
    root = Path(repo_root).resolve()
    dest_dir = Path(out_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    compiler = blood_bin or discover_blood_compiler(root)
    if compiler is None or not Path(compiler).is_file():
        raise FileNotFoundError(
            "Blood compiler binary not found (set BLOOD_BIN or FRACTALPUS_BLOOD_BIN)."
        )
    compiler_path = Path(compiler)

    spec = _TARGET_BUILD_SPECS[target]
    pkg_dir = root.joinpath(*spec["pkg_rel"])
    if not (pkg_dir / "package.blood").is_file():
        raise FileNotFoundError(
            f"Missing Blood package manifest for {target!r}: {pkg_dir / 'package.blood'}"
        )

    out_exe = dest_dir / f"{spec['exe_stem']}{_EXE_SUFFIX}"
    tmp_db = dest_dir / f".blood_cache_{target}_{os.getpid()}.db"

    cmd: list[str] = [str(compiler_path), "build"]
    if spec["entry"]:
        cmd.append(str(spec["entry"]))
    if release and spec["supports_release"]:
        cmd.append("--release")
    cmd.extend(["--db", str(tmp_db), "-o", str(out_exe)])

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Blood build failed for {target!r} (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        if not out_exe.is_file():
            raise FileNotFoundError(
                f"Blood build succeeded for {target!r} but output binary is missing: {out_exe}"
            )
        return out_exe
    finally:
        _prune_and_remove_db(compiler_path, tmp_db, cwd=pkg_dir)
