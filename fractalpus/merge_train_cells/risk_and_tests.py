"""Risk assessment, high-risk glob matching, and impacted test command resolution."""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ._common import (
    HIGH_RISK_EXACT_FILES,
    HIGH_RISK_PREFIXES,
    _facade_attr,
    _load_sibling_module,
    _norm_rel,
    _resolve_scripts_dir,
)
from .git_exec import _cmd_from_argv


def _glob_match_path(path: str, pattern: str) -> bool:
    """Pure stdlib path glob matcher supporting *, ?, **, **/, and /**."""
    norm_rel = _facade_attr("_norm_rel", _norm_rel)
    norm_path = norm_rel(path)
    norm_pat = norm_rel(pattern)
    if not norm_pat or not norm_path:
        return False
    parts: list[str] = ["^"]
    i = 0
    n = len(norm_pat)
    while i < n:
        if norm_pat.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif norm_pat.startswith("/**", i):
            parts.append("(?:/.*)?")
            i += 3
        elif norm_pat.startswith("**", i):
            parts.append(".*")
            i += 2
        elif norm_pat[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif norm_pat[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(norm_pat[i]))
            i += 1
    parts.append("$")
    rx = "".join(parts)
    if "/" not in norm_pat:
        basename = norm_path.rsplit("/", 1)[-1]
        return bool(re.match(rx, norm_path) or re.match(rx, basename))
    return bool(re.match(rx, norm_path))


def _resolve_repo_default_test_cmd_raw(repo_root: Path) -> str | None:
    """Resolve merge_train.default_test_cmd from repo-local configs, distinguishing unset (None) from explicit ''."""
    from .policy_config import _load_raw_json_config

    load_raw_json = _facade_attr("_load_raw_json_config", _load_raw_json_config)
    for cfg_path in (
        repo_root / ".ops" / "fractalpus.local.json",
        repo_root / ".ops" / "fractalpus.json",
    ):
        data = load_raw_json(cfg_path)
        mt = data.get("merge_train")
        if isinstance(mt, dict) and "default_test_cmd" in mt:
            val = mt["default_test_cmd"]
            if isinstance(val, str):
                return val.strip()
            return ""
    return None


def _resolve_repo_default_test_cmd(repo_root: Path) -> str:
    """Resolve merge_train.default_test_cmd from repo-local configs only.

    Precedence: .ops/fractalpus.local.json > .ops/fractalpus.json.
    Does not fall back to plugin-global defaults so unconfigured bare repos skip tests.
    """
    raw = _facade_attr("_resolve_repo_default_test_cmd_raw", _resolve_repo_default_test_cmd_raw)(repo_root)
    return raw if raw is not None else ""


_SHELL_META_TOKENS: tuple[str, ...] = ("&&", "||", ";", "|", ">", "<", "`", "$(", "\n", "\r")
_PYTEST_QUIET_FLAGS: frozenset[str] = frozenset({"-q", "--quiet"})
_PYTHON_BASENAME_RE = re.compile(r"^python3\.\d+(?:\.exe)?$")
_PYTEST_SCAN_PRUNE_DIRS: frozenset[str] = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "target",
    "__pycache__",
})


def _is_standalone_default_pytest_cmd(cmd: str) -> bool:
    """Return True only if cmd is a plain default pytest invocation with optional -q/--quiet."""
    if not cmd or not cmd.strip():
        return False
    if any(tok in cmd for tok in _SHELL_META_TOKENS):
        return False
    try:
        tokens = shlex.split(cmd, posix=(os.name != "nt"))
    except ValueError:
        return False
    if os.name == "nt":
        stripped: list[str] = []
        for tok in tokens:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                tok = tok[1:-1]
            stripped.append(tok)
        tokens = stripped
    if not tokens:
        return False
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
        return False

    exe_name = Path(tokens[0]).name.lower()
    if exe_name in ("pytest", "pytest.exe"):
        return all(tok in _PYTEST_QUIET_FLAGS for tok in tokens[1:])

    is_python = exe_name in ("python", "python.exe", "python3", "python3.exe") or bool(
        _PYTHON_BASENAME_RE.match(exe_name)
    )
    if not is_python:
        try:
            is_python = Path(tokens[0]).resolve() == Path(sys.executable).resolve()
        except OSError:
            is_python = False
    if not is_python:
        return False

    idx = 1
    if idx < len(tokens) and tokens[idx] == "-B":
        idx += 1
    if idx + 1 >= len(tokens):
        return False
    if tokens[idx] != "-m" or tokens[idx + 1] != "pytest":
        return False
    return all(tok in _PYTEST_QUIET_FLAGS for tok in tokens[idx + 2 :])


def _dir_has_python_tests(d: Path) -> bool:
    """Return True if directory d contains at least one test_*.py or *_test.py file."""
    if not d.is_dir():
        return False
    for _root, dirs, files in os.walk(d):
        dirs[:] = [name for name in dirs if name not in _PYTEST_SCAN_PRUNE_DIRS]
        for fn in files:
            if fn.endswith(".py") and (fn.startswith("test_") or fn.endswith("_test.py")):
                return True
    return False


def _repo_has_pytest_config(wt_path: Path) -> bool:
    """Return True if wt_path declares pytest configuration or conftest files."""
    for rel in ("pytest.ini", "conftest.py", "tests/conftest.py"):
        if (wt_path / rel).is_file():
            return True
    markers = (
        ("pyproject.toml", "[tool.pytest"),
        ("setup.cfg", "[tool:pytest]"),
        ("tox.ini", "[pytest]"),
    )
    for rel, needle in markers:
        cfg_path = wt_path / rel
        if not cfg_path.is_file():
            continue
        try:
            text = cfg_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if needle in text.lower():
            return True
    return False


def _resolve_impacted_test_cmd(
    wt_path: Path,
    repo_root: Path,
    touched_files: Sequence[str],
    default_test_cmd: str | None,
) -> str:
    """Resolve an impacted pytest command via ci_router when --test-cmd is omitted."""
    if default_test_cmd == "":
        return ""
    if default_test_cmd and not _is_standalone_default_pytest_cmd(default_test_cmd):
        return default_test_cmd
    if (
        not default_test_cmd
        and not (repo_root / ".ops" / "fractalpus.json").is_file()
        and not _repo_has_pytest_config(wt_path)
        and not _dir_has_python_tests(wt_path / "tests")
    ):
        return ""
    cmd_from_argv = _facade_attr("_cmd_from_argv", _cmd_from_argv)
    try:
        load_sibling = _facade_attr("_load_sibling_module", _load_sibling_module)
        scripts_dir = _facade_attr("_resolve_scripts_dir", _resolve_scripts_dir)()
        ci_router = load_sibling("ci_router", base_dir=scripts_dir)
        result = ci_router.select_impacted_tests(wt_path, list(touched_files))
        if isinstance(result, dict) and not result.get("full_matrix_required"):
            raw_targets = result.get("pytest_targets") or []
            valid_targets: list[str] = []
            for target in raw_targets:
                if not isinstance(target, str) or not target.strip():
                    continue
                if default_test_cmd and target.strip() == "tests":
                    continue
                target_path = wt_path / target
                if not target_path.exists():
                    continue
                if not default_test_cmd:
                    if target_path.is_file():
                        if not target_path.name.endswith(".py"):
                            continue
                    elif target_path.is_dir():
                        if not (_dir_has_python_tests(target_path) or _repo_has_pytest_config(wt_path)):
                            continue
                    else:
                        continue
                valid_targets.append(target)
            if valid_targets:
                return cmd_from_argv([sys.executable, "-B", "-m", "pytest", "-q", *valid_targets])
    except (OSError, ImportError, ModuleNotFoundError, AttributeError, TypeError, ValueError):
        pass
    if default_test_cmd:
        return default_test_cmd
    if _dir_has_python_tests(wt_path / "tests") or _repo_has_pytest_config(wt_path):
        return cmd_from_argv([sys.executable, "-B", "-m", "pytest", "-q"])
    return ""


def _resolve_configured_high_risk_globs(repo_root: Path) -> list[str] | None:
    """Resolve merge_train.high_risk_globs from config_loader or local JSON configs."""
    try:
        load_sibling = _facade_attr("_load_sibling_module", _load_sibling_module)
        scripts_dir = _facade_attr("_resolve_scripts_dir", _resolve_scripts_dir)()
        config_loader = load_sibling("config_loader", base_dir=scripts_dir)
        cfg = config_loader.load_config(cwd=repo_root) if hasattr(config_loader, "load_config") else None
        if isinstance(cfg, dict):
            mt = cfg.get("merge_train")
            if isinstance(mt, dict) and "high_risk_globs" in mt:
                raw_globs = mt["high_risk_globs"]
                if isinstance(raw_globs, (list, tuple)):
                    return [g for g in raw_globs if isinstance(g, str) and g.strip()]
            return None
    except (OSError, ImportError, ModuleNotFoundError, AttributeError, TypeError, ValueError, json.JSONDecodeError):
        pass

    from .policy_config import _load_raw_json_config

    load_raw_json = _facade_attr("_load_raw_json_config", _load_raw_json_config)
    for cfg_path in (
        repo_root / ".ops" / "fractalpus.local.json",
        repo_root / ".ops" / "fractalpus.json",
        repo_root / "fractalpus.config.json",
    ):
        data = load_raw_json(cfg_path)
        mt = data.get("merge_train")
        if isinstance(mt, dict) and "high_risk_globs" in mt:
            raw_globs = mt["high_risk_globs"]
            if isinstance(raw_globs, (list, tuple)):
                return [g for g in raw_globs if isinstance(g, str) and g.strip()]
    return None


def assess_risk(
    touched_files: Sequence[str],
    *,
    high_risk_globs: Sequence[str] | None = None,
    repo_root: Path | None = None,
) -> tuple[int, list[str]]:
    """Score touched files against configured high-risk globs or legacy Fractalpus paths."""
    norm_rel = _facade_attr("_norm_rel", _norm_rel)
    effective_globs: list[str] | None = None
    if high_risk_globs is not None:
        effective_globs = [g for g in high_risk_globs if isinstance(g, str) and g.strip()]
    elif repo_root is not None:
        effective_globs = _facade_attr("_resolve_configured_high_risk_globs", _resolve_configured_high_risk_globs)(
            repo_root
        )

    if effective_globs is not None:
        if not effective_globs:
            return 0, []
        high_risk = {
            norm
            for raw in touched_files
            if (norm := norm_rel(raw)) and any(_glob_match_path(norm, g) for g in effective_globs)
        }
        ordered = sorted(high_risk)
        return len(ordered), ordered

    exact_files = _facade_attr("HIGH_RISK_EXACT_FILES", HIGH_RISK_EXACT_FILES)
    prefixes = _facade_attr("HIGH_RISK_PREFIXES", HIGH_RISK_PREFIXES)
    if repo_root is not None and not (
        any((repo_root / p).exists() for p in exact_files if p.startswith("scripts/"))
        or any((repo_root / p.rstrip("/")).is_dir() for p in prefixes)
    ):
        return 0, []

    high_risk_legacy: set[str] = set()
    for raw in touched_files:
        norm = norm_rel(raw)
        if norm and (norm in exact_files or any(norm.startswith(p) for p in prefixes)):
            high_risk_legacy.add(norm)
    ordered = sorted(high_risk_legacy)
    return len(ordered), ordered


def execute_merge_train_batch(
    *,
    branches: Sequence[str],
    base: str = "main",
    test_cmd: str | None = None,
    dry_run: bool = False,
    risk_gate: bool = False,
    astra_cmd: str = "",
    risk_threshold: int = 1,
    worktree_root: Path | None = None,
    repo_root: Path | None = None,
    timeout: int = 300,
    crosscheck: bool | None = None,
    crosscheck_policy: str | None = None,
    crosscheck_cmd: str | None = None,
    astra_audit: bool = False,
    astra_policy: str | None = None,
    enforce_immutable_rails: bool = False,
    labels: Sequence[str] = (),
    semantic_conflict_resolution: bool = True,
    ast_merge_driver: str = "auto",
    jev_drift_policy: str = "advisory",
) -> dict[str, Any]:
    """Execute a merge train batch and return receipt plus compact and human summaries."""
    from .formatting import _format_compact_summary, _format_human_summary
    from .train_runner import run_merge_train

    receipt = run_merge_train(
        branches=branches,
        base=base,
        test_cmd=test_cmd,
        dry_run=dry_run,
        risk_gate=risk_gate,
        astra_cmd=astra_cmd,
        risk_threshold=risk_threshold,
        worktree_root=worktree_root,
        repo_root=repo_root,
        timeout=timeout,
        crosscheck=crosscheck,
        crosscheck_policy=crosscheck_policy,
        crosscheck_cmd=crosscheck_cmd,
        astra_audit=astra_audit,
        astra_policy=astra_policy,
        enforce_immutable_rails=enforce_immutable_rails,
        labels=labels,
        semantic_conflict_resolution=semantic_conflict_resolution,
        ast_merge_driver=ast_merge_driver,
        jev_drift_policy=jev_drift_policy,
    )
    compact_summary = _format_compact_summary(receipt)
    human_summary = _format_human_summary(receipt)
    return {
        "status": receipt.get("status"),
        "receipt": receipt,
        "compact_summary": compact_summary,
        "human_summary": human_summary,
    }


def dispatch_merge_train_cli(argv: Sequence[str] | None = None) -> int:
    """Dispatch merge train CLI arguments through cli.build_parser and cli.main."""
    from .cli import build_parser, main

    parser = build_parser()
    raw_argv = list(argv) if argv is not None else None
    if raw_argv is not None and (not raw_argv or raw_argv[0] in ("-h", "--help")):
        parser.parse_args(raw_argv)
    return int(main(raw_argv))


__all__ = [
    "_PYTEST_QUIET_FLAGS",
    "_PYTEST_SCAN_PRUNE_DIRS",
    "_PYTHON_BASENAME_RE",
    "_SHELL_META_TOKENS",
    "_dir_has_python_tests",
    "_glob_match_path",
    "_is_standalone_default_pytest_cmd",
    "_repo_has_pytest_config",
    "_resolve_configured_high_risk_globs",
    "_resolve_impacted_test_cmd",
    "_resolve_repo_default_test_cmd",
    "_resolve_repo_default_test_cmd_raw",
    "assess_risk",
    "dispatch_merge_train_cli",
    "execute_merge_train_batch",
]
