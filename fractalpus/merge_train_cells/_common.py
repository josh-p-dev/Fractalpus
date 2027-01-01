"""Shared constants, dataclasses, dynamic loaders, and pure helpers for merge_train cells."""
from __future__ import annotations

import importlib
import importlib.util as _importlib_util
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence


def _facade_attr(name: str, default: Any) -> Any:
    from . import get_facade_module
    mod = get_facade_module()
    return getattr(mod, name, default) if mod is not None else default


def _resolve_scripts_dir() -> Path:
    try:
        from fractalpus._paths import get_plugin_root
        candidate = get_plugin_root() / "scripts"
        if candidate.is_dir():
            return candidate
    except Exception:
        pass
    pkg_dir = Path(__file__).resolve().parents[1]
    bundled = pkg_dir / "_plugin_root" / "scripts"
    if bundled.is_dir():
        return bundled
    return Path(__file__).resolve().parents[2] / "scripts"


def _resolve_pkg_dir() -> Path:
    return Path(__file__).resolve().parents[1]


_SCRIPTS_DIR = _resolve_scripts_dir()


def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path` or adding non-stdlib imports."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    loader_path = _resolve_scripts_dir() / "_sibling_loader.py"
    spec = _importlib_util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
    mod = _importlib_util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


_load_sibling_module = _load_sibling_loader().load_sibling_module
_se_mod = _load_sibling_module("summary_emitter", base_dir=_resolve_scripts_dir())
_emit_summary = _se_mod.emit_summary


def _load_fractalpus_submodule(submodule: str) -> Any:
    """Lazily load a `fractalpus.<submodule>` module without violating stdlib-only top imports."""
    full_name = f"fractalpus.{submodule}"
    existing = sys.modules.get(full_name)
    if existing is not None:
        return existing
    pkg_dir = _resolve_pkg_dir()
    if (pkg_dir / f"{submodule}.py").is_file():
        pkg_mod = sys.modules.get("fractalpus")
        pkg_dir_str = str(pkg_dir)
        if pkg_mod is None:
            init_path = pkg_dir / "__init__.py"
            if init_path.is_file():
                spec = _importlib_util.spec_from_file_location(
                    "fractalpus",
                    init_path,
                    submodule_search_locations=[pkg_dir_str],
                )
                if spec is not None and spec.loader is not None:
                    pkg_mod = _importlib_util.module_from_spec(spec)
                    sys.modules["fractalpus"] = pkg_mod
                    try:
                        spec.loader.exec_module(pkg_mod)
                    except Exception:
                        sys.modules.pop("fractalpus", None)
                        raise
        else:
            pkg_file = getattr(pkg_mod, "__file__", None)
            try:
                same_pkg = bool(pkg_file) and Path(pkg_file).resolve().parent == pkg_dir.resolve()
            except OSError:
                same_pkg = False
            if not same_pkg:
                pkg_path = getattr(pkg_mod, "__path__", None)
                if pkg_path is not None and pkg_dir_str not in pkg_path:
                    if isinstance(pkg_path, list):
                        pkg_path.insert(0, pkg_dir_str)
                    else:
                        pkg_mod.__path__ = [pkg_dir_str, *pkg_path]
        return _load_sibling_module(
            submodule,
            base_dir=pkg_dir,
            cache_name=full_name,
        )
    try:
        return importlib.import_module(full_name)
    except ImportError:
        return _load_sibling_module(
            submodule,
            base_dir=pkg_dir,
            cache_name=full_name,
        )


def _load_train_autopilot():
    try:
        return importlib.import_module("fractalpus.train_autopilot")
    except ImportError:
        loader = _facade_attr("_load_fractalpus_submodule", _load_fractalpus_submodule)
        return loader("train_autopilot")


_AUTONOMOUS_RSI_BRANCH_PREFIXES: tuple[str, ...] = ("rsi/", "autopr/", "auto-rsi/")


def _is_autonomous_rsi_pr(
    branches: Sequence[str] = (),
    labels: Sequence[str] = (),
) -> bool:
    for branch in branches:
        norm = str(branch).strip().lower()
        if any(norm.startswith(prefix) for prefix in _AUTONOMOUS_RSI_BRANCH_PREFIXES):
            return True
    for label in labels:
        if str(label).strip().lower() == "autonomous-rsi":
            return True
    return False


def _load_immutable_rails() -> Any:
    full_name = "fractalpus.rsi.immutable_rails"
    if full_name in sys.modules:
        existing = sys.modules[full_name]
        if existing is None:
            raise ModuleNotFoundError(f"No module named '{full_name}'")
        return existing

    pkg_dir = _resolve_pkg_dir()
    rsi_dir = pkg_dir / "rsi"
    if (rsi_dir / "immutable_rails.py").is_file():
        pkg_dir_str = str(pkg_dir)
        pkg_mod = sys.modules.get("fractalpus")
        if pkg_mod is None:
            init_path = pkg_dir / "__init__.py"
            if init_path.is_file():
                spec = _importlib_util.spec_from_file_location(
                    "fractalpus",
                    init_path,
                    submodule_search_locations=[pkg_dir_str],
                )
                if spec is not None and spec.loader is not None:
                    pkg_mod = _importlib_util.module_from_spec(spec)
                    sys.modules["fractalpus"] = pkg_mod
                    try:
                        spec.loader.exec_module(pkg_mod)
                    except Exception:
                        sys.modules.pop("fractalpus", None)
                        raise
        else:
            pkg_path = getattr(pkg_mod, "__path__", None)
            if pkg_path is not None and pkg_dir_str not in pkg_path:
                if isinstance(pkg_path, list):
                    pkg_path.insert(0, pkg_dir_str)
                else:
                    pkg_mod.__path__ = [pkg_dir_str, *pkg_path]

        rsi_dir_str = str(rsi_dir)
        rsi_mod = sys.modules.get("fractalpus.rsi")
        if rsi_mod is None:
            rsi_init_path = rsi_dir / "__init__.py"
            if rsi_init_path.is_file():
                rsi_spec = _importlib_util.spec_from_file_location(
                    "fractalpus.rsi",
                    rsi_init_path,
                    submodule_search_locations=[rsi_dir_str],
                )
                if rsi_spec is not None and rsi_spec.loader is not None:
                    rsi_mod = _importlib_util.module_from_spec(rsi_spec)
                    sys.modules["fractalpus.rsi"] = rsi_mod
                    try:
                        rsi_spec.loader.exec_module(rsi_mod)
                    except Exception:
                        sys.modules.pop("fractalpus.rsi", None)
                        raise
        else:
            rsi_path = getattr(rsi_mod, "__path__", None)
            if rsi_path is not None and rsi_dir_str not in rsi_path:
                if isinstance(rsi_path, list):
                    rsi_path.insert(0, rsi_dir_str)
                else:
                    rsi_mod.__path__ = [rsi_dir_str, *rsi_path]

        return importlib.import_module(full_name)

    return importlib.import_module(full_name)


def _check_pr_immutable_rails(
    *,
    changed_files: Sequence[tuple[str, str]] = (),
    diff_text: str = "",
    branches: Sequence[str] = (),
    labels: Sequence[str] = (),
    enforce_immutable_rails: bool = False,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    load_rails = _facade_attr("_load_immutable_rails", _load_immutable_rails)
    is_rsi_pr = _facade_attr("_is_autonomous_rsi_pr", _is_autonomous_rsi_pr)
    try:
        ir = load_rails()
    except ImportError as exc:
        return (
            False,
            [
                {
                    "violation_code": "NC-RAIL-IMPORT",
                    "target": "fractalpus.rsi.immutable_rails",
                    "reason": f"immutable_rails import failed (fail-closed): {exc}",
                    "exit_code": 3,
                }
            ],
        )

    required_attrs = (
        "IMMUTABLE_RAIL_EXIT_CODE",
        "ImmutableRailViolation",
        "assert_mutation_allowed",
        "check_diff_immutable",
    )
    missing = [attr for attr in required_attrs if not hasattr(ir, attr)]
    if missing:
        return (
            False,
            [
                {
                    "violation_code": "NC-RAIL-IMPORT",
                    "target": "fractalpus.rsi.immutable_rails",
                    "reason": f"immutable_rails missing required attributes (fail-closed): {', '.join(missing)}",
                    "exit_code": 3,
                }
            ],
        )

    is_rsi = bool(enforce_immutable_rails) or is_rsi_pr(branches=branches, labels=labels)
    target_paths = [rel for status, rel in changed_files if not str(status).upper().startswith("D")]
    deleted_paths = [rel for status, rel in changed_files if str(status).upper().startswith("D")]

    try:
        if is_rsi:
            ir.assert_mutation_allowed(
                target_paths,
                diff_text=diff_text,
                deleted_paths=deleted_paths,
                repo_root=repo_root,
                ops_dir=ops_dir,
            )
        elif diff_text:
            ir.check_diff_immutable(
                "__pr_diff__",
                diff_text,
                repo_root=repo_root,
                ops_dir=ops_dir,
            )
    except ir.ImmutableRailViolation as exc:
        return (
            False,
            [
                {
                    "violation_code": exc.violation_code,
                    "target": exc.target,
                    "reason": exc.reason,
                    "exit_code": int(getattr(exc, "exit_code", ir.IMMUTABLE_RAIL_EXIT_CODE)),
                    "details": dict(getattr(exc, "details", {}) or {}),
                }
            ],
        )
    return True, []


# High-risk security and orchestration paths requiring adversarial review under --risk-gate.
HIGH_RISK_EXACT_FILES: frozenset[str] = frozenset({
    "scripts/fractalpus_cli.py",
    "scripts/org_bus.py",
    "scripts/config_loader.py",
    "scripts/pcp_engine.py",
    "scripts/invoke_astra_portable.py",
    "scripts/merge_train.py",
    "scripts/rsi_propose.py",
    "fractalpus/rsi/immutable_rails.py",
    "fractalpus/rsi/autopr.py",
    "fractalpus/rsi/cli.py",
    "fractalpus/rsi/loop.py",
    "fractalpus/rsi/daemon.py",
    "fractalpus/rsi/reflective_mutator.py",
    "fractalpus/rsi/ephemeral_promoter.py",
    "fractalpus/eval_firewall.py",
    "fractalpus/holdout_gate.py",
    "benchmarks/frontier_holdout_pack.json",
    "AGENTS.md",
    "fractalpus.config.json",
    ".ops/fractalpus.json",
    ".github/workflows/ci.yml",
    "contract.sha256",
    "pyproject.toml",
})
HIGH_RISK_PREFIXES: tuple[str, ...] = (
    "hooks/",
    "fractalpus/merge_train_cells/",
)

_DEFAULT_GEAR_RANKS: dict[str, int] = {
    "eco": 10,
    "cruise": 20,
    "high": 30,
    "overdrive": 40,
}
_AUTO_ON_GEARS: frozenset[str] = frozenset({"high", "overdrive", "full-effort"})
_DEFAULT_ASTRA_MODEL = "gpt-6.3-astra"
_DEFAULT_ASTRA_EFFORT = "xhigh"

_EXCLUDED_WALK_DIRS: frozenset[str] = frozenset({
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    ".tox",
    ".mypy_cache",
})

_TAIL_MAX_CHARS = 16_000
_MAX_REF_LIST = 10
_GIT_IDENTITY_ARGS: tuple[str, ...] = (
    "-c", "user.name=merge-train",
    "-c", "user.email=merge-train@local",
)


@dataclass(frozen=True)
class ParamInfo:
    name: str
    has_default: bool
    default_repr: str | None


@dataclass(frozen=True)
class FuncSignature:
    name: str
    is_async: bool
    posonlyargs: tuple[ParamInfo, ...]
    args: tuple[ParamInfo, ...]
    vararg: str | None
    kwonlyargs: tuple[ParamInfo, ...]
    kwarg: str | None

    def format_compact(self) -> str:
        parts: list[str] = []
        for p in self.posonlyargs:
            parts.append(f"{p.name}={p.default_repr}" if p.has_default else p.name)
        if self.posonlyargs:
            parts.append("/")
        for p in self.args:
            parts.append(f"{p.name}={p.default_repr}" if p.has_default else p.name)
        if self.vararg:
            parts.append(f"*{self.vararg}")
        elif self.kwonlyargs:
            parts.append("*")
        for p in self.kwonlyargs:
            parts.append(f"{p.name}={p.default_repr}" if p.has_default else p.name)
        if self.kwarg:
            parts.append(f"**{self.kwarg}")
        prefix = "async def" if self.is_async else "def"
        return f"{prefix} {self.name}({', '.join(parts)})"


@dataclass
class ClassInfo:
    name: str
    methods: dict[str, FuncSignature] = field(default_factory=dict)


@dataclass
class CliSurface:
    subcommands: set[str] = field(default_factory=set)
    flags: set[str] = field(default_factory=set)


@dataclass
class ModuleSurface:
    functions: dict[str, FuncSignature] = field(default_factory=dict)
    classes: dict[str, ClassInfo] = field(default_factory=dict)
    cli: CliSurface = field(default_factory=CliSurface)


@dataclass
class EvalResult:
    passed: bool
    failure_stage: str | None = None
    ast_findings: list[dict[str, Any]] = field(default_factory=list)
    risk_score: int = 0
    high_risk_files: list[str] = field(default_factory=list)
    risk_gate_result: dict[str, Any] = field(default_factory=dict)
    test_returncode: int | None = None
    test_stdout_tail: str = ""
    test_stderr_tail: str = ""
    conflict_files: list[str] = field(default_factory=list)
    error_summary: str = ""
    ref_name: str = ""
    worktree_path: str = ""
    crosscheck_result: dict[str, Any] = field(default_factory=dict)
    astra_audit_result: dict[str, Any] = field(default_factory=dict)
    jev_pr_risk_result: dict[str, Any] | None = None
    immutable_rail_violations: list[dict[str, Any]] = field(default_factory=list)
    semantic_resolutions: list[dict[str, Any]] = field(default_factory=list)
    semantic_merge_repair_packet: dict[str, Any] | None = None
    jev_drift_result: dict[str, Any] | None = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tail(text: str | None, max_chars: int = _TAIL_MAX_CHARS) -> str:
    if not text:
        return ""
    if len(text) <= max_chars:
        return text
    return text[-max_chars:]


def _norm_rel(path: str) -> str:
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _write_receipt_atomic(path: Path, receipt: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(receipt, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
