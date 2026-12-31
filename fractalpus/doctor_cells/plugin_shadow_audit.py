"""Plugin shadow-backup hijack & multi-Python wheel parity audit cell.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
Auto-discovered by ``fractalpus.doctor_cells`` via ``CELL_CHECKS``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from ._common import _make_check, windows_silent_subprocess_kwargs

CheckFn = Callable[..., dict[str, Any]]

SHADOW_BACKUP_PREFIX = ".fractalpus.backup."
SHADOW_MANIFEST_RELPATHS: tuple[Path, ...] = (
    Path("plugin.json"),
    Path("hooks.json"),
    Path(".claude-plugin") / "plugin.json",
    Path(".codex-plugin") / "plugin.json",
)

_PROBE_SNIPPET = r"""
import importlib.metadata as _md
import json as _json
import sys as _sys

out = {
    "executable": _sys.executable,
    "status": "not_installed",
    "version": None,
    "commit_sha": None,
    "file": None,
}
try:
    import fractalpus as _fp
    out["status"] = "installed"
    out["file"] = getattr(_fp, "__file__", None)
    ver = getattr(_fp, "__version__", None)
    if not ver:
        try:
            ver = _md.version("fractalpus")
        except Exception:
            ver = None
    out["version"] = str(ver) if ver is not None else None
    sha = (
        getattr(_fp, "__commit_sha__", None)
        or getattr(_fp, "__commit__", None)
        or getattr(_fp, "__git_sha__", None)
    )
    if not sha:
        try:
            dist = _md.distribution("fractalpus")
            direct_url = dist.read_text("direct_url.json")
            if direct_url:
                parsed = _json.loads(direct_url)
                vcs = parsed.get("vcs_info") if isinstance(parsed, dict) else None
                if isinstance(vcs, dict) and vcs.get("commit_id"):
                    sha = str(vcs["commit_id"])
        except Exception:
            sha = None
    out["commit_sha"] = str(sha) if sha is not None else None
except ModuleNotFoundError:
    out["status"] = "not_installed"
except Exception as exc:
    out["status"] = "probe_error"
    out["error"] = f"{type(exc).__name__}: {exc}"

print(_json.dumps(out))
""".strip()


def _default_plugins_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins"


def audit_plugin_shadow_backups(plugins_dir: Path | str | None = None) -> dict[str, Any]:
    """Scan ``plugins_dir`` for stale ``.fractalpus.backup.*`` shadow manifests."""
    cid = "plugin.shadow_backups"
    base = Path(plugins_dir) if plugins_dir is not None else _default_plugins_dir()

    if not base.is_dir():
        return _make_check(
            cid,
            severity="INFO",
            status="ok",
            symptom=f"Plugins directory does not exist ({base}); no shadow backups present.",
            evidence={"plugins_dir": str(base), "shadow_dirs": [], "shadow_manifests": []},
        )

    shadow_dirs: list[dict[str, Any]] = []
    shadow_manifests: list[str] = []

    try:
        entries = sorted(base.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            symptom=f"Unable to scan plugins directory {base}: {exc}",
            root_cause="Filesystem error while enumerating plugins directory.",
            evidence={"plugins_dir": str(base), "error": str(exc)},
            remediation=f"Verify read permissions on {base} and re-run fractalpus doctor.",
        )

    for entry in entries:
        if not entry.is_dir():
            continue
        if not entry.name.startswith(SHADOW_BACKUP_PREFIX):
            continue
        found_manifests: list[str] = []
        for rel in SHADOW_MANIFEST_RELPATHS:
            candidate = entry / rel
            if candidate.is_file():
                found_manifests.append(str(candidate))
                shadow_manifests.append(str(candidate))
        if found_manifests:
            shadow_dirs.append(
                {
                    "path": str(entry),
                    "name": entry.name,
                    "manifests": found_manifests,
                }
            )

    if not shadow_dirs:
        return _make_check(
            cid,
            severity="INFO",
            status="ok",
            symptom="No stale .fractalpus.backup.* shadow plugin manifests detected.",
            evidence={"plugins_dir": str(base), "shadow_dirs": [], "shadow_manifests": []},
        )

    dir_names = ", ".join(item["name"] for item in shadow_dirs)
    return _make_check(
        cid,
        severity="ERROR",
        status="fail",
        fixable=False,
        symptom=(
            f"Detected {len(shadow_dirs)} stale shadow backup director"
            f"{'y' if len(shadow_dirs) == 1 else 'ies'} with active plugin/hook manifests "
            f"({len(shadow_manifests)} manifest file(s)): {dir_names}."
        ),
        root_cause=(
            "Stale .fractalpus.backup.* directories containing plugin.json or hooks.json "
            "can be auto-loaded by Antigravity and hijack active plugin hooks/commands."
        ),
        evidence={
            "plugins_dir": str(base),
            "shadow_dirs": shadow_dirs,
            "shadow_manifests": shadow_manifests,
        },
        remediation=(
            "Remove or archive the stale .fractalpus.backup.* directories outside "
            f"{base} (or delete their plugin.json/hooks.json manifests), then re-run "
            "fractalpus doctor."
        ),
    )


def _norm_exe_key(path: Path) -> str:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    text = str(resolved)
    return text.lower() if sys.platform == "win32" else text


def discover_python_interpreters(
    extra_interpreters: Iterable[str | Path] | None = None,
) -> list[Path]:
    """Discover unique host Python interpreter executables."""
    candidates: list[Path] = []
    if extra_interpreters is not None:
        for item in extra_interpreters:
            p = Path(item)
            if p.is_file():
                candidates.append(p)
    else:
        if sys.executable:
            candidates.append(Path(sys.executable))

        for name in ("python", "python3", "python3.10", "python3.11", "python3.12", "python3.13"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))

        if sys.platform == "win32":
            local_app = os.environ.get("LOCALAPPDATA", "")
            home = Path.home()
            search_globs: list[tuple[Path, str]] = []
            if local_app:
                search_globs.append((Path(local_app) / "Programs" / "Python", "Python3*/python.exe"))
                search_globs.append((Path(local_app), "miniconda3/python.exe"))
                search_globs.append((Path(local_app), "anaconda3/python.exe"))
            search_globs.append((home, "miniconda3/python.exe"))
            search_globs.append((home, "anaconda3/python.exe"))
            for base_dir, pattern in search_globs:
                if base_dir.is_dir():
                    for match in sorted(base_dir.glob(pattern)):
                        if match.is_file():
                            candidates.append(match)
        else:
            home = Path.home()
            unix_paths = [
                Path("/usr/bin/python3"),
                Path("/usr/local/bin/python3"),
                Path("/opt/homebrew/bin/python3"),
                home / "miniconda3" / "bin" / "python",
                home / "anaconda3" / "bin" / "python",
            ]
            for up in unix_paths:
                if up.is_file():
                    candidates.append(up)

    seen: set[str] = set()
    unique: list[Path] = []
    for cand in candidates:
        if not cand.is_file():
            continue
        key = _norm_exe_key(cand)
        if key not in seen:
            seen.add(key)
            unique.append(cand)
    return unique


def probe_python_interpreter(
    interpreter: Path | str,
    *,
    timeout_s: float = 30.0,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Probe a single Python interpreter for its installed ``fractalpus`` version & commit SHA."""
    exe = str(interpreter)
    if sys.platform == "win32" and exe.lower().endswith((".cmd", ".bat")):
        cmd = [os.environ.get("COMSPEC", "cmd.exe"), "/c", exe, "-"]
    else:
        cmd = [exe, "-"]
    try:
        proc = subprocess.run(
            cmd,
            input=_PROBE_SNIPPET,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env=env,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "executable": exe,
            "status": "probe_error",
            "version": None,
            "commit_sha": None,
            "file": None,
            "error": f"{type(exc).__name__}: {exc}",
        }

    stdout = (proc.stdout or "").strip()
    if proc.returncode != 0 or not stdout:
        err = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
        return {
            "executable": exe,
            "status": "probe_error",
            "version": None,
            "commit_sha": None,
            "file": None,
            "error": err,
        }

    last_line = stdout.splitlines()[-1]
    try:
        parsed = json.loads(last_line)
    except ValueError as exc:
        return {
            "executable": exe,
            "status": "probe_error",
            "version": None,
            "commit_sha": None,
            "file": None,
            "error": f"invalid probe JSON: {exc}",
        }
    if not isinstance(parsed, dict):
        return {
            "executable": exe,
            "status": "probe_error",
            "version": None,
            "commit_sha": None,
            "file": None,
            "error": "invalid probe JSON: probe output is not a JSON object",
        }

    return {
        "executable": exe,
        "status": str(parsed.get("status", "probe_error")),
        "version": parsed.get("version"),
        "commit_sha": parsed.get("commit_sha"),
        "file": parsed.get("file"),
        **({"error": parsed["error"]} if parsed.get("error") else {}),
    }


def audit_multi_python_wheel_parity(
    interpreters: Iterable[str | Path] | None = None,
    *,
    timeout_s: float = 30.0,
    probe_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Verify all Python interpreters with ``fractalpus`` installed share the same version & SHA."""
    cid = "parity.multi_python_wheel"
    discovered = discover_python_interpreters(extra_interpreters=interpreters)

    results = [
        probe_python_interpreter(exe, timeout_s=timeout_s, env=probe_env)
        for exe in discovered
    ]
    installed = [r for r in results if r.get("status") == "installed"]
    versions = sorted({str(r["version"]) for r in installed if r.get("version") is not None})
    commit_shas = sorted(
        {str(r["commit_sha"]) for r in installed if r.get("commit_sha") is not None}
    )

    version_skew = len(versions) > 1
    sha_skew = len(commit_shas) > 1

    evidence: dict[str, Any] = {
        "interpreters": results,
        "discovered_count": len(discovered),
        "installed_count": len(installed),
        "versions": versions,
        "commit_shas": commit_shas,
        "version_skew": version_skew,
        "commit_sha_skew": sha_skew,
    }

    if version_skew or sha_skew:
        reasons: list[str] = []
        if version_skew:
            reasons.append(f"versions={versions}")
        if sha_skew:
            reasons.append(f"commit_shas={commit_shas}")
        return _make_check(
            cid,
            severity="ERROR",
            status="fail",
            symptom=(
                f"Multi-Python wheel skew detected across {len(installed)} interpreter(s): "
                + ", ".join(reasons)
            ),
            root_cause=(
                "Multiple Python installations have different fractalpus wheel versions or "
                "commit SHAs in site-packages, causing split-brain CLI/hook behavior."
            ),
            evidence=evidence,
            remediation=(
                "Reinstall/upgrade fractalpus in every Python environment that has it installed "
                "(e.g. `fractalpus upgrade` or `python -m pip install --upgrade --force-reinstall "
                "fractalpus`) so all interpreters match."
            ),
        )

    return _make_check(
        cid,
        severity="INFO",
        status="ok",
        symptom=(
            f"Multi-Python wheel parity verified across {len(installed)} installed "
            f"interpreter(s) (probed {len(discovered)})."
        ),
        evidence=evidence,
    )


def _check_plugin_shadow_backups(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    return audit_plugin_shadow_backups(plugins_dir=ctx.get("plugins_dir"))


def _check_parity_multi_python_wheel(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    interpreters = ctx.get("python_interpreters")
    timeout_s = float(ctx.get("python_probe_timeout_s", 30.0))
    probe_env = ctx.get("python_probe_env")
    return audit_multi_python_wheel_parity(
        interpreters=interpreters,
        timeout_s=timeout_s,
        probe_env=probe_env,
    )


CELL_CHECKS: dict[str, CheckFn] = {
    "plugin.shadow_backups": _check_plugin_shadow_backups,
    "parity.multi_python_wheel": _check_parity_multi_python_wheel,
}

__all__ = [
    "CELL_CHECKS",
    "SHADOW_BACKUP_PREFIX",
    "SHADOW_MANIFEST_RELPATHS",
    "audit_multi_python_wheel_parity",
    "audit_plugin_shadow_backups",
    "discover_python_interpreters",
    "probe_python_interpreter",
]
