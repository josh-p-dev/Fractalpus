#!/usr/bin/env python3
"""Cryptographic 3-way live self-host activation verifier.

Compares raw-byte SHA-256 digests of every target file across:
  (A) Target git commit (`git show <commit_sha>:<path>`)
  (B) Live Python runtime root (`runtime_root / <path>`)
  (C) Live plugin directory (`plugin_dir / <path>`)

Then runs a read-only canary command against the live runtime and atomically
writes a uniform JSON receipt (`ACTIVATION_RECEIPT.json` by default).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import site
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
TAIL_CHARS = 2000

RELEVANT_PREFIXES = (
    "fractalpus/",
    "scripts/",
    "hooks/",
    "pcp/",
    "rules/",
    "skills/",
)

RELEVANT_EXACT_NAMES = frozenset(
    {
        "fractalpus.config.json",
        "fractalpus.config.schema.json",
        "hooks.json",
        "plugin.json",
    }
)

_SECRET_KEY_SUBSTRINGS = (
    "secret",
    "token",
    "password",
    "api_key",
    "jev_api_key",
    "credential",
)

_USER_CONFIG_OBJECT_SECTIONS = frozenset(
    {
        "models",
        "github",
        "safety_rails",
        "shift_budgets",
        "banned_models",
        "topology",
        "mcp",
        "hooks",
    }
)

DEFAULT_CANARY_CODE = (
    "import importlib, json, os; "
    "tok = os.environ['FRACTALPUS_CANARY_TOKEN']; "
    "fp = importlib.import_module('fractalpus'); "
    "cli = importlib.import_module('fractalpus.cli'); "
    "main_fn = getattr(cli, 'main', None); "
    "assert callable(main_fn), 'fractalpus.cli:main is not callable'; "
    "print(json.dumps({"
    "'canary_token': tok, "
    "'fractalpus_file': str(fp.__file__) if getattr(fp, '__file__', None) else None, "
    "'fractalpus_cli_file': str(cli.__file__) if getattr(cli, '__file__', None) else None, "
    "'entrypoint': 'fractalpus.cli:main', "
    "'ok': True"
    "}))"
)

_RUNTIME_TRACE_PROBE_CODE = """\
import importlib, importlib.util, json, sys
repo_root = sys.argv[1]
sp_override = sys.argv[2] if len(sys.argv) > 2 else ""
norm_repo = repo_root.replace("\\\\", "/").rstrip("/").lower()
sys.path = [p for p in sys.path if p != "" and p.replace("\\\\", "/").rstrip("/").lower() != norm_repo]
if sp_override:
    sys.path = [sp_override, *sys.path]
out = {
    "fractalpus_file": None,
    "fractalpus_path": [],
    "fractalpus_spec_origin": None,
    "fractalpus_spec_submodule_locations": [],
    "fractalpus_cli_file": None,
    "loaded_scripts_origins": {},
    "is_namespace_path": False,
    "import_error": None,
}
try:
    spec = importlib.util.find_spec("fractalpus")
    if spec is not None:
        out["fractalpus_spec_origin"] = spec.origin
        out["fractalpus_spec_submodule_locations"] = [str(p) for p in (spec.submodule_search_locations or [])]
    fp = importlib.import_module("fractalpus")
    out["fractalpus_file"] = str(fp.__file__) if getattr(fp, "__file__", None) else None
    fp_path = getattr(fp, "__path__", None)
    if fp_path is not None:
        out["fractalpus_path"] = [str(p) for p in fp_path]
        out["is_namespace_path"] = type(fp_path).__name__ == "_NamespacePath"
    try:
        cli = importlib.import_module("fractalpus.cli")
        out["fractalpus_cli_file"] = str(cli.__file__) if getattr(cli, "__file__", None) else None
    except Exception as exc:
        out["cli_import_error"] = str(exc)
    for name, mod in list(sys.modules.items()):
        if name == "fractalpus_cli" or name == "scripts" or name.startswith("scripts.") or name.endswith(".cli"):
            mf = getattr(mod, "__file__", None)
            if mf:
                out["loaded_scripts_origins"][name] = str(mf)
except Exception as exc:
    out["import_error"] = str(exc)
print(json.dumps(out))
"""


def sha256_bytes(data: bytes) -> str:
    """Return the lowercase hex SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_rel_path(raw: str) -> str:
    """Normalize a repo-relative path to POSIX slashes without leading './'."""
    p = raw.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/") if p.startswith("/") else p


def _infer_repo_root(cwd: Path | None = None) -> Path:
    """Infer the git repository root from cwd via `git rev-parse --show-toplevel`."""
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return (cwd or Path.cwd()).resolve()
    return Path(proc.stdout.strip()).resolve()


def resolve_commit(repo_root: Path, ref: str) -> str:
    """Resolve a git ref/commit to a full commit SHA, or raise ValueError."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or "unknown git error"
        raise ValueError(f"invalid_git_ref:{ref}:{err}")
    sha = proc.stdout.strip()
    if not sha:
        raise ValueError(f"invalid_git_ref:{ref}:empty_sha")
    return sha


def is_relevant_path(rel_path: str) -> bool:
    """Return True if a repo-relative POSIX path is a runtime/plugin artifact."""
    norm = _normalize_rel_path(rel_path)
    if not norm:
        return False
    if norm in RELEVANT_EXACT_NAMES:
        return True
    if any(norm.startswith(prefix) for prefix in RELEVANT_PREFIXES):
        return True
    if norm.startswith("tests/") or "/tests/" in norm:
        return False
    if norm.endswith(".py") or norm.endswith(".schema.json"):
        return True
    return False


def _parse_explicit_files(raw_files: list[str] | None) -> list[str]:
    """Expand repeatable and comma-separated --files tokens, preserving verbatim paths."""
    if not raw_files:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for entry in raw_files:
        for token in entry.split(","):
            norm = _normalize_rel_path(token)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            result.append(norm)
    return result


def discover_files_with_status(
    repo_root: Path,
    commit_sha: str,
    base_ref: str | None = None,
    explicit_files: list[str] | None = None,
) -> tuple[list[str], set[str]]:
    """Discover target repo-relative POSIX paths and deleted paths for verification.

    If `explicit_files` is provided, returns those normalized paths verbatim
    (without relevance filtering) and an empty deleted set. Otherwise diffs git
    history with `--name-status --no-renames` (including deletions `D`) and
    filters with `is_relevant_path`.
    """
    explicit = _parse_explicit_files(explicit_files)
    if explicit:
        return explicit, set()

    raw_paths: list[str] = []
    deleted_paths: set[str] = set()

    def _parse_name_status(output: str) -> None:
        for line in output.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t", 1)
            if len(parts) == 2:
                status_code, rel = parts[0].strip(), parts[1].strip()
                norm = _normalize_rel_path(rel)
                if not is_relevant_path(norm):
                    continue
                raw_paths.append(norm)
                if status_code.startswith("D"):
                    deleted_paths.add(norm)
            else:
                norm = _normalize_rel_path(line)
                if is_relevant_path(norm):
                    raw_paths.append(norm)

    if base_ref:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "diff",
                "--name-status",
                "--no-renames",
                f"{base_ref}..{commit_sha}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.strip() or proc.stdout.strip() or "git diff failed"
            raise ValueError(f"git_diff_failed:{base_ref}..{commit_sha}:{err}")
        _parse_name_status(proc.stdout)
    else:
        parent_check = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", f"{commit_sha}~1^{{commit}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if parent_check.returncode == 0:
            proc = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo_root),
                    "diff",
                    "--name-status",
                    "--no-renames",
                    f"{commit_sha}~1..{commit_sha}",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                err = proc.stderr.strip() or proc.stdout.strip() or "git diff failed"
                raise ValueError(f"git_diff_failed:{commit_sha}~1..{commit_sha}:{err}")
            _parse_name_status(proc.stdout)
        else:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "ls-tree", "-r", "--name-only", commit_sha],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                err = proc.stderr.strip() or proc.stdout.strip() or "git ls-tree failed"
                raise ValueError(f"git_ls_tree_failed:{commit_sha}:{err}")
            raw_paths = [_normalize_rel_path(line) for line in proc.stdout.splitlines() if line.strip() and is_relevant_path(line)]

    filtered = sorted(set(raw_paths))
    return filtered, deleted_paths


def discover_files(
    repo_root: Path,
    commit_sha: str,
    base_ref: str | None = None,
    explicit_files: list[str] | None = None,
) -> list[str]:
    """Discover target repo-relative POSIX paths for verification."""
    paths, _deleted = discover_files_with_status(
        repo_root,
        commit_sha,
        base_ref=base_ref,
        explicit_files=explicit_files,
    )
    return paths


def detect_runtime_root() -> Path:
    """Auto-detect the live fractalpus runtime root from the active interpreter."""
    try:
        import fractalpus  # type: ignore[import-not-found]
    except Exception as exc:  # pragma: no cover - environment-dependent
        raise RuntimeError(f"runtime_unimportable:fractalpus:{exc}") from exc
    fp_file = getattr(fractalpus, "__file__", None)
    if not fp_file:
        raise RuntimeError("runtime_unimportable:fractalpus:__file__ is None")
    return Path(fp_file).resolve().parent.parent


def _read_git_blob(repo_root: Path, commit_sha: str, rel_posix_path: str) -> bytes | None:
    """Read raw bytes of a file at `<commit_sha>:<rel_posix_path>`, or None if absent."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{commit_sha}:{rel_posix_path}"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def _read_disk_bytes(path: Path) -> bytes | None:
    """Read raw bytes from disk if the file exists, else return None."""
    try:
        if not path.is_file():
            return None
        return path.read_bytes()
    except OSError:
        return None


def _path_is_within(candidate: Path, root: Path) -> bool:
    """Return True if candidate resolves inside (or equal to) root."""
    try:
        cand_res = candidate.resolve()
        root_res = root.resolve()
    except OSError:
        return False
    return cand_res == root_res or root_res in cand_res.parents


def _infer_runtime_root_from_file(file_path: str | None) -> Path | None:
    """Infer a project runtime root from a loaded fractalpus module file path."""
    if not file_path:
        return None
    p = Path(file_path).resolve()
    if p.parent.name in ("fractalpus", "scripts"):
        return p.parent.parent
    return p.parent


def _discover_site_packages_dirs(site_packages_override: Path | None = None) -> list[Path]:
    """Return candidate site-packages directories to inspect (isolated when overridden)."""
    if site_packages_override is not None:
        return [site_packages_override.resolve()]
    dirs: list[Path] = []
    seen: set[str] = set()
    candidates: list[str] = []
    try:
        candidates.extend(site.getsitepackages())
    except Exception:
        pass
    try:
        user_sp = site.getusersitepackages()
        if user_sp:
            candidates.append(user_sp)
    except Exception:
        pass
    for raw in candidates:
        p = Path(raw).resolve()
        key = str(p).lower()
        if key not in seen and p.is_dir():
            seen.add(key)
            dirs.append(p)
    return dirs


def collect_runtime_trace(
    repo_root: Path,
    expected_runtime_root: Path | None,
    plugin_dir: Path,
    site_packages_override: Path | None = None,
) -> dict[str, Any]:
    """Run a read-only isolated runtime probe and inspect site-packages/hook surfaces."""
    sp_dirs = _discover_site_packages_dirs(site_packages_override)
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)

    cmd = [sys.executable]
    if site_packages_override is not None:
        cmd.append("-S")
    cmd.extend([
        "-c",
        _RUNTIME_TRACE_PROBE_CODE,
        str(repo_root.resolve()),
    ])
    if site_packages_override is not None:
        cmd.append(str(site_packages_override.resolve()))

    probe: dict[str, Any] = {
        "fractalpus_file": None,
        "fractalpus_path": [],
        "fractalpus_spec_origin": None,
        "fractalpus_spec_submodule_locations": [],
        "fractalpus_cli_file": None,
        "loaded_scripts_origins": {},
        "is_namespace_path": False,
        "import_error": None,
    }
    try:
        proc = subprocess.run(
            cmd,
            cwd=tempfile.gettempdir(),
            env=env,
            timeout=15,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = json.loads(proc.stdout.strip().splitlines()[-1])
            if isinstance(parsed, dict):
                probe.update(parsed)
        else:
            probe["import_error"] = (proc.stderr or proc.stdout or f"probe exited {proc.returncode}").strip()[-TAIL_CHARS:]
    except Exception as exc:
        probe["import_error"] = f"probe_exception:{exc}"

    orphan_namespace_dirs: list[str] = []
    editable_finders: list[dict[str, str]] = []
    for sp in sp_dirs:
        if not sp.is_dir():
            continue
        fp_dir = sp / "fractalpus"
        if fp_dir.is_dir() and not (fp_dir / "__init__.py").is_file():
            orphan_namespace_dirs.append(str(fp_dir))
        for pattern in ("__editable__*fractalpus*_finder.py", "__editable__.fractalpus*.pth"):
            for found in sorted(sp.glob(pattern)):
                if not found.is_file():
                    continue
                excerpt = ""
                try:
                    excerpt = found.read_text(encoding="utf-8", errors="replace")[:500]
                except OSError:
                    excerpt = ""
                editable_finders.append({"path": str(found), "excerpt": excerpt})

    namespace_shadow_detected = bool(
        orphan_namespace_dirs
        or (
            probe.get("fractalpus_file") is None
            and (
                probe.get("is_namespace_path")
                or bool(probe.get("fractalpus_spec_submodule_locations"))
            )
        )
    )

    inferred_root = _infer_runtime_root_from_file(probe.get("fractalpus_cli_file")) or _infer_runtime_root_from_file(
        probe.get("fractalpus_file")
    )
    root_matches_expected: bool | None = None
    if inferred_root is not None and expected_runtime_root is not None:
        root_matches_expected = inferred_root.resolve() == expected_runtime_root.resolve()

    hooks_dir = plugin_dir / "hooks"
    hooks_json_path = plugin_dir / "hooks.json"
    if not hooks_json_path.is_file():
        nested = hooks_dir / "hooks.json"
        if nested.is_file():
            hooks_json_path = nested

    return {
        "fractalpus_file": probe.get("fractalpus_file"),
        "fractalpus_path": probe.get("fractalpus_path", []),
        "fractalpus_spec_origin": probe.get("fractalpus_spec_origin"),
        "fractalpus_spec_submodule_locations": probe.get("fractalpus_spec_submodule_locations", []),
        "fractalpus_cli_file": probe.get("fractalpus_cli_file"),
        "loaded_scripts_origins": probe.get("loaded_scripts_origins", {}),
        "import_error": probe.get("import_error"),
        "site_packages_dirs": [str(d) for d in sp_dirs],
        "editable_finders": editable_finders,
        "orphan_namespace_dirs": orphan_namespace_dirs,
        "namespace_shadow_detected": namespace_shadow_detected,
        "hook_surface": {
            "plugin_dir": str(plugin_dir),
            "hooks_dir_exists": hooks_dir.is_dir(),
            "hooks_json_exists": hooks_json_path.is_file(),
            "hooks_json_path": str(hooks_json_path) if hooks_json_path.is_file() else None,
        },
        "imported_runtime_root": str(inferred_root) if inferred_root is not None else None,
        "root_matches_expected": root_matches_expected,
    }


def _empty_canary(reason: str, expected_token: str | None = None) -> dict[str, Any]:
    return {
        "cmd": None,
        "exit_code": None,
        "passed": False,
        "duration_ms": 0,
        "stdout_tail": "",
        "stderr_tail": reason[-TAIL_CHARS:],
        "expected_token": expected_token,
        "observed_token": None,
        "observed_fractalpus_file": None,
        "observed_fractalpus_cli_file": None,
        "binding_verified": False,
    }


def run_canary(
    canary_cmd: str | None = None,
    timeout: int = 30,
    canary_token: str | None = None,
    expected_runtime_root: Path | None = None,
    repo_root: Path | None = None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Run a read-only canary against the live runtime and verify binding.

    Returns `(canary_dict, failure_reasons, failure_categories)`.
    """
    token = canary_token if canary_token is not None else secrets.token_hex(16)
    env = dict(os.environ)
    env["FRACTALPUS_CANARY_TOKEN"] = token

    is_default = not (canary_cmd is not None and canary_cmd.strip())
    if not is_default:
        cmd: str | list[str] = canary_cmd.strip()  # type: ignore[union-attr]
        use_shell = True
        cmd_display = cmd
        run_cwd = None
    else:
        cmd = [sys.executable, "-c", DEFAULT_CANARY_CODE]
        use_shell = False
        cmd_display = " ".join(cmd)
        run_cwd = tempfile.gettempdir()
        env.pop("PYTHONPATH", None)

    start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            shell=use_shell,
            cwd=run_cwd,
            env=env,
            timeout=timeout,
            capture_output=True,
            text=True,
            check=False,
        )
        duration_ms = int((time.monotonic() - start) * 1000)
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        exit_code: int | None = proc.returncode
    except subprocess.TimeoutExpired as exc:
        duration_ms = int((time.monotonic() - start) * 1000)
        stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        if not stderr:
            stderr = f"canary timed out after {timeout}s"
        exit_code = None
    except OSError as exc:
        duration_ms = int((time.monotonic() - start) * 1000)
        stdout = ""
        stderr = f"canary os error: {exc}"
        exit_code = None

    observed_token: str | None = None
    observed_fp_file: str | None = None
    observed_cli_file: str | None = None

    for line in reversed([ln.strip() for ln in stdout.splitlines() if ln.strip()]):
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            if isinstance(parsed.get("canary_token"), str):
                observed_token = parsed["canary_token"]
            if isinstance(parsed.get("fractalpus_file"), str):
                observed_fp_file = parsed["fractalpus_file"]
            if isinstance(parsed.get("fractalpus_cli_file"), str):
                observed_cli_file = parsed["fractalpus_cli_file"]
            break

    reasons: list[str] = []
    categories: list[str] = []
    binding_verified = True

    if exit_code != 0:
        reasons.append("canary_failed")
        binding_verified = False

    if observed_token is None:
        reasons.append("canary_token_not_echoed")
        binding_verified = False
    elif observed_token != token:
        reasons.append("canary_binding_mismatch")
        binding_verified = False

    if expected_runtime_root is not None:
        for obs_path in (observed_fp_file, observed_cli_file):
            if obs_path and not _path_is_within(Path(obs_path), expected_runtime_root):
                if "wrong_verifier_root" not in categories:
                    categories.append("wrong_verifier_root")
                if "canary_binding_mismatch" not in reasons:
                    reasons.append("canary_binding_mismatch")
                binding_verified = False

    passed = (exit_code == 0) and binding_verified and not reasons
    return (
        {
            "cmd": cmd_display,
            "exit_code": exit_code,
            "passed": passed,
            "duration_ms": duration_ms,
            "stdout_tail": stdout[-TAIL_CHARS:],
            "stderr_tail": stderr[-TAIL_CHARS:],
            "expected_token": token,
            "observed_token": observed_token,
            "observed_fractalpus_file": observed_fp_file,
            "observed_fractalpus_cli_file": observed_cli_file,
            "binding_verified": binding_verified,
        },
        reasons,
        categories,
    )


def _is_plugin_asset_path(rel_posix_path: str) -> bool:
    return (
        rel_posix_path in RELEVANT_EXACT_NAMES
        or rel_posix_path.startswith(("hooks/", "skills/", "pcp/", "rules/", "scripts/"))
    )


def _evaluate_file(
    repo_root: Path,
    commit_sha: str,
    runtime_root: Path,
    plugin_dir: Path,
    rel_posix_path: str,
    deleted_paths: set[str] | None = None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Compute 3-way SHA-256 digests and classify status for one file."""
    repo_bytes = _read_git_blob(repo_root, commit_sha, rel_posix_path)
    runtime_path = runtime_root / rel_posix_path
    if not runtime_path.exists() and _is_plugin_asset_path(rel_posix_path):
        fallback_path = runtime_root / "fractalpus" / "_plugin_root" / rel_posix_path
        if fallback_path.exists():
            runtime_path = fallback_path
    plugin_path = plugin_dir / rel_posix_path
    runtime_bytes = _read_disk_bytes(runtime_path)
    plugin_bytes = _read_disk_bytes(plugin_path)

    repo_sha = sha256_bytes(repo_bytes) if repo_bytes is not None else None
    runtime_sha = sha256_bytes(runtime_bytes) if runtime_bytes is not None else None
    plugin_sha = sha256_bytes(plugin_bytes) if plugin_bytes is not None else None

    details: list[str] = []
    reasons: list[str] = []
    categories: list[str] = []

    if repo_sha is None:
        if deleted_paths and rel_posix_path in deleted_paths:
            rt_present = runtime_path.exists()
            pl_present = plugin_path.exists()
            if rt_present or pl_present:
                if rt_present:
                    details.append("present_in_runtime")
                    categories.append("stale_editable_runtime")
                if pl_present:
                    details.append("present_in_plugin")
                    categories.append("stale_plugin_hooks")
                reasons.append(f"stale_deleted_file:{rel_posix_path}")
                return (
                    {
                        "path": rel_posix_path,
                        "repo_sha256": None,
                        "runtime_sha256": runtime_sha,
                        "plugin_sha256": plugin_sha,
                        "status": "stale_deleted_file",
                        "details": details,
                    },
                    reasons,
                    categories,
                )
            return (
                {
                    "path": rel_posix_path,
                    "repo_sha256": None,
                    "runtime_sha256": None,
                    "plugin_sha256": None,
                    "status": "deleted_absent",
                    "details": ["deleted_in_repo_absent_live"],
                },
                [],
                [],
            )

        details.append("missing_in_repo_commit")
        reasons.append(f"missing_in_repo_commit:{rel_posix_path}")
        if runtime_sha is None:
            details.append("missing_runtime")
            categories.append("stale_editable_runtime")
        if plugin_sha is None:
            details.append("missing_plugin")
            categories.append("stale_plugin_hooks")
        primary = (
            "missing_runtime"
            if runtime_sha is None
            else ("missing_plugin" if plugin_sha is None else "stale_runtime")
        )
        return (
            {
                "path": rel_posix_path,
                "repo_sha256": repo_sha,
                "runtime_sha256": runtime_sha,
                "plugin_sha256": plugin_sha,
                "status": primary,
                "details": details,
            },
            reasons,
            categories,
        )

    runtime_issue: str | None = None
    if runtime_sha is None:
        runtime_issue = "missing_runtime"
        details.append("missing_runtime")
        reasons.append(f"missing_runtime:{rel_posix_path}")
        categories.append("stale_editable_runtime")
    elif runtime_sha != repo_sha:
        runtime_issue = "stale_runtime"
        details.append("stale_runtime")
        reasons.append(f"stale_runtime:{rel_posix_path}")
        categories.append("stale_editable_runtime")

    plugin_issue: str | None = None
    if plugin_sha is None:
        plugin_issue = "missing_plugin"
        details.append("missing_plugin")
        reasons.append(f"missing_plugin:{rel_posix_path}")
        categories.append("stale_plugin_hooks")
    elif plugin_sha != repo_sha:
        plugin_issue = "stale_plugin"
        details.append("stale_plugin")
        reasons.append(f"stale_plugin:{rel_posix_path}")
        categories.append("stale_plugin_hooks")

    # Deterministic priority: missing_runtime > missing_plugin > stale_runtime > stale_plugin
    issues = {i for i in (runtime_issue, plugin_issue) if i is not None}
    if not issues:
        status = "matched"
    elif "missing_runtime" in issues:
        status = "missing_runtime"
    elif "missing_plugin" in issues:
        status = "missing_plugin"
    elif "stale_runtime" in issues:
        status = "stale_runtime"
    else:
        status = "stale_plugin"

    return (
        {
            "path": rel_posix_path,
            "repo_sha256": repo_sha,
            "runtime_sha256": runtime_sha,
            "plugin_sha256": plugin_sha,
            "status": status,
            "details": details,
        },
        reasons,
        categories,
    )


def _is_secret_key(key: str) -> bool:
    low = key.lower()
    return any(sub in low for sub in _SECRET_KEY_SUBSTRINGS)


def inspect_user_config(user_config_path: Path | None = None) -> tuple[dict[str, Any], list[str]]:
    """Inspect active user config surface without exposing any secret values.

    Returns `(user_config_metadata, failure_reasons)`.
    """
    explicit = user_config_path is not None
    if explicit:
        probed = [user_config_path.resolve()]
    else:
        home = Path.home()
        probed = [
            home / ".config" / "fractalpus" / "config.json",
            home / ".fractalpus" / "config.json",
        ]

    all_existing = [str(candidate) for candidate in probed if candidate.is_file()]
    active: Path | None = Path(all_existing[0]) if all_existing else None

    base: dict[str, Any] = {
        "paths_probed": [str(p) for p in probed],
        "all_existing_paths": all_existing,
        "active_path": str(active) if active is not None else None,
        "exists": active is not None,
        "sha256": None,
        "json_valid": None,
        "schema_status": "absent",
        "non_secret_top_level_keys": [],
    }

    if active is None:
        reasons = ["user_config_missing"] if explicit else []
        return base, reasons

    raw = _read_disk_bytes(active)
    if raw is None:
        base["exists"] = False
        reasons = ["user_config_missing"] if explicit else []
        return base, reasons

    base["sha256"] = sha256_bytes(raw)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        base["json_valid"] = False
        base["schema_status"] = "invalid_json"
        return base, ["user_config_invalid_json"]

    base["json_valid"] = True
    if not isinstance(parsed, dict):
        base["schema_status"] = "schema_error"
        return base, ["user_config_schema_error"]

    non_secret_keys = sorted(
        str(k) for k in parsed.keys() if isinstance(k, str) and not _is_secret_key(k)
    )
    base["non_secret_top_level_keys"] = non_secret_keys

    if "schema_version" in parsed and not isinstance(parsed["schema_version"], str):
        base["schema_status"] = "schema_error"
        return base, ["user_config_schema_error"]

    for section in _USER_CONFIG_OBJECT_SECTIONS:
        if section in parsed and not isinstance(parsed[section], dict):
            base["schema_status"] = "schema_error"
            return base, ["user_config_schema_error"]

    base["schema_status"] = "valid"
    return base, []


def _build_loaded_module_sha256(
    runtime_root: Path | None,
    file_records: list[dict[str, Any]],
) -> dict[str, str | None]:
    """Build deterministic mapping of key runtime module paths to raw-byte SHA-256."""
    keys = [
        "fractalpus/__init__.py",
        "fractalpus/cli.py",
        "scripts/fractalpus_cli.py",
    ]
    result: dict[str, str | None] = {}
    record_map = {rec["path"]: rec.get("runtime_sha256") for rec in file_records}
    for rel in keys:
        if rel in record_map:
            result[rel] = record_map[rel]
        elif runtime_root is not None:
            raw = _read_disk_bytes(runtime_root / rel)
            result[rel] = sha256_bytes(raw) if raw is not None else None
        else:
            result[rel] = None
    for rec in file_records:
        rel = rec["path"]
        if rel not in result:
            result[rel] = rec.get("runtime_sha256")
    return result


def verify_activation(
    ref: str = "origin/main",
    base_ref: str | None = None,
    repo_root: Path | None = None,
    files: list[str] | None = None,
    runtime_root: Path | None = None,
    plugin_dir: Path | None = None,
    user_config: Path | None = None,
    canary_cmd: str | None = None,
    timeout: int = 30,
    site_packages: Path | None = None,
    worker_generation: str | None = None,
    canary_token: str | None = None,
) -> dict[str, Any]:
    """Run the full 3-way cryptographic live activation verification and return the receipt dict."""
    resolved_repo_root = (repo_root.resolve() if repo_root is not None else _infer_repo_root())
    resolved_plugin_dir = (
        plugin_dir.resolve()
        if plugin_dir is not None
        else (Path.home() / ".gemini" / "config" / "plugins" / "fractalpus")
    )
    resolved_worker_generation = (
        worker_generation
        if worker_generation is not None and str(worker_generation).strip()
        else (os.environ.get("FRACTALPUS_WORKER_GENERATION") or "unspecified")
    )
    resolved_canary_token = canary_token if canary_token is not None else secrets.token_hex(16)
    user_config_meta, user_config_reasons = inspect_user_config(user_config)

    def _fail_receipt(
        reason: str,
        commit_sha: str | None = None,
        rt_root: Path | None = None,
        rt_trace: dict[str, Any] | None = None,
        categories: list[str] | None = None,
    ) -> dict[str, Any]:
        reasons = [reason] + list(user_config_reasons)
        fail_cats = sorted(set(categories or []))
        if rt_trace is None:
            rt_trace = collect_runtime_trace(
                resolved_repo_root,
                rt_root,
                resolved_plugin_dir,
                site_packages_override=site_packages,
            )
        if rt_trace.get("namespace_shadow_detected") and "namespace_shadow_detected" not in fail_cats:
            fail_cats.append("namespace_shadow_detected")
            fail_cats.sort()
            if "namespace_shadow_detected" not in reasons:
                reasons.append("namespace_shadow_detected")
        return {
            "schema_version": SCHEMA_VERSION,
            "timestamp_utc": _utc_now_iso(),
            "commit_sha": commit_sha,
            "ref": ref,
            "repo_root": str(resolved_repo_root),
            "runtime_root": str(rt_root) if rt_root is not None else None,
            "plugin_dir": str(resolved_plugin_dir),
            "user_config": user_config_meta,
            "runtime_trace": rt_trace,
            "binding": {
                "commit_sha": commit_sha,
                "loaded_module_sha256": _build_loaded_module_sha256(rt_root, []),
                "user_config_sha256": user_config_meta.get("sha256"),
                "worker_generation": resolved_worker_generation,
                "canary_token": resolved_canary_token,
            },
            "checked_files": 0,
            "matched_files": 0,
            "files": [],
            "canary": _empty_canary(reason, expected_token=resolved_canary_token),
            "activated_live": False,
            "failure_reasons": reasons,
            "failure_categories": fail_cats,
        }

    try:
        commit_sha = resolve_commit(resolved_repo_root, ref)
    except ValueError as exc:
        return _fail_receipt(
            str(exc),
            commit_sha=None,
            rt_root=runtime_root.resolve() if runtime_root else None,
        )

    if runtime_root is not None:
        resolved_runtime_root = runtime_root.resolve()
    else:
        try:
            resolved_runtime_root = detect_runtime_root()
        except RuntimeError as exc:
            return _fail_receipt(str(exc), commit_sha=commit_sha, rt_root=None)

    runtime_trace = collect_runtime_trace(
        resolved_repo_root,
        resolved_runtime_root,
        resolved_plugin_dir,
        site_packages_override=site_packages,
    )

    try:
        target_files, deleted_paths = discover_files_with_status(
            resolved_repo_root,
            commit_sha,
            base_ref=base_ref,
            explicit_files=files,
        )
    except ValueError as exc:
        return _fail_receipt(
            str(exc),
            commit_sha=commit_sha,
            rt_root=resolved_runtime_root,
            rt_trace=runtime_trace,
        )

    if not target_files:
        return _fail_receipt(
            "empty_file_set",
            commit_sha=commit_sha,
            rt_root=resolved_runtime_root,
            rt_trace=runtime_trace,
        )

    file_records: list[dict[str, Any]] = []
    failure_reasons: list[str] = list(user_config_reasons)
    failure_categories_set: set[str] = set()

    if runtime_trace.get("namespace_shadow_detected"):
        failure_categories_set.add("namespace_shadow_detected")
        failure_reasons.append("namespace_shadow_detected")

    if runtime_trace.get("root_matches_expected") is False:
        failure_categories_set.add("wrong_verifier_root")
        failure_reasons.append("wrong_verifier_root")

    hook_surface = {
        "hooks_dir_exists": (resolved_plugin_dir / "hooks").is_dir(),
        "hooks_json_exists": (resolved_plugin_dir / "hooks.json").is_file(),
    }
    if not hook_surface["hooks_dir_exists"] or not hook_surface["hooks_json_exists"]:
        failure_categories_set.add("stale_plugin_hooks")
        failure_reasons.append("missing_hook_surface")

    for rel_path in target_files:
        record, reasons, cats = _evaluate_file(
            resolved_repo_root,
            commit_sha,
            resolved_runtime_root,
            resolved_plugin_dir,
            rel_path,
            deleted_paths=deleted_paths,
        )
        file_records.append(record)
        failure_reasons.extend(reasons)
        failure_categories_set.update(cats)

    canary, canary_reasons, canary_cats = run_canary(
        canary_cmd=canary_cmd,
        timeout=timeout,
        canary_token=resolved_canary_token,
        expected_runtime_root=resolved_runtime_root,
        repo_root=resolved_repo_root,
    )
    failure_reasons.extend(canary_reasons)
    failure_categories_set.update(canary_cats)

    checked_files = len(file_records)
    matched_files = sum(1 for rec in file_records if rec["status"] in ("matched", "deleted_absent"))
    activated_live = (
        checked_files > 0
        and matched_files == checked_files
        and bool(canary["passed"])
        and not failure_reasons
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": _utc_now_iso(),
        "commit_sha": commit_sha,
        "ref": ref,
        "repo_root": str(resolved_repo_root),
        "runtime_root": str(resolved_runtime_root),
        "plugin_dir": str(resolved_plugin_dir),
        "user_config": user_config_meta,
        "runtime_trace": runtime_trace,
        "binding": {
            "commit_sha": commit_sha,
            "loaded_module_sha256": _build_loaded_module_sha256(resolved_runtime_root, file_records),
            "user_config_sha256": user_config_meta.get("sha256"),
            "worker_generation": resolved_worker_generation,
            "canary_token": resolved_canary_token,
        },
        "checked_files": checked_files,
        "matched_files": matched_files,
        "hook_surface": hook_surface,
        "files": file_records,
        "canary": canary,
        "activated_live": activated_live,
        "failure_reasons": failure_reasons,
        "failure_categories": sorted(failure_categories_set),
    }


def write_receipt_atomic(out_path: Path, receipt: dict[str, Any]) -> None:
    """Atomically write the receipt JSON to `out_path` using temp file + os.replace."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(receipt, indent=2, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(out_path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, out_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Cryptographic 3-way live self-host activation verifier."
    )
    parser.add_argument(
        "--ref",
        default="origin/main",
        help="Target git ref or commit (default: origin/main).",
    )
    parser.add_argument(
        "--base-ref",
        default=None,
        help="Optional base git ref to diff <base-ref>..<commit_sha> for changed files.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Optional git repo root (default: inferred from cwd via git rev-parse --show-toplevel).",
    )
    parser.add_argument(
        "--files",
        action="append",
        default=None,
        help="Repo-relative path(s) to check verbatim (repeatable and comma-separated).",
    )
    parser.add_argument(
        "--runtime-root",
        default=None,
        help="Optional live runtime root (default: auto-detected from imported fractalpus).",
    )
    parser.add_argument(
        "--plugin-dir",
        default=None,
        help="Optional live plugin directory (default: ~/.gemini/config/plugins/fractalpus).",
    )
    parser.add_argument(
        "--user-config",
        default=None,
        help="Optional active user config path to inspect without exposing secret values.",
    )
    parser.add_argument(
        "--canary-cmd",
        default=None,
        help="Optional canary shell command (default: read-only Python check of fractalpus.cli:main).",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Output receipt JSON path (default: ACTIVATION_RECEIPT.json unless --json is set).",
    )
    parser.add_argument(
        "--site-packages",
        default=None,
        help="Optional site-packages directory override for isolated runtime_trace checks.",
    )
    parser.add_argument(
        "--worker-generation",
        default=None,
        help="Optional worker generation identifier (env: FRACTALPUS_WORKER_GENERATION).",
    )
    parser.add_argument(
        "--canary-token",
        default=None,
        help="Optional canary binding token override (default: random 32-hex token).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print receipt JSON to stdout.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Print a compact single-line summary JSON to stdout (pass/fail/skip counts and failing checks only).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=30,
        help="Canary timeout in seconds (default: 30).",
    )
    return parser


def _format_compact_summary(receipt: dict[str, Any]) -> dict[str, Any]:
    """Build a compact token-saving summary dict from a full activation receipt."""
    checks = receipt.get("files")
    if checks is None:
        checks = receipt.get("file_checks") or []
    pass_count = 0
    fail_count = 0
    skip_count = 0
    for check in checks:
        status = check.get("status")
        if status in ("matched", "deleted_absent"):
            pass_count += 1
        elif status == "skipped":
            skip_count += 1
        else:
            fail_count += 1
    canary = receipt.get("canary") or {}
    canary_passed = bool(canary.get("passed")) if isinstance(canary, dict) else False
    return {
        "activated_live": bool(receipt.get("activated_live")),
        "pass_count": pass_count,
        "fail_count": fail_count,
        "skip_count": skip_count,
        "canary_passed": canary_passed,
        "failing_checks": list(receipt.get("failure_reasons") or []),
    }


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    receipt = verify_activation(
        ref=args.ref,
        base_ref=args.base_ref,
        repo_root=Path(args.repo_root) if args.repo_root else None,
        files=args.files,
        runtime_root=Path(args.runtime_root) if args.runtime_root else None,
        plugin_dir=Path(args.plugin_dir) if args.plugin_dir else None,
        user_config=Path(args.user_config) if args.user_config else None,
        canary_cmd=args.canary_cmd,
        timeout=args.timeout,
        site_packages=Path(args.site_packages) if args.site_packages else None,
        worker_generation=args.worker_generation,
        canary_token=args.canary_token,
    )

    if args.out is not None:
        write_receipt_atomic(Path(args.out), receipt)
    elif not args.json and not args.summary:
        write_receipt_atomic(Path("ACTIVATION_RECEIPT.json"), receipt)

    if args.json:
        sys.stdout.write(json.dumps(receipt, indent=2) + "\n")
    elif args.summary:
        sys.stdout.write(json.dumps(_format_compact_summary(receipt), separators=(",", ":")) + "\n")

    return 0 if receipt["activated_live"] is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
