"""Dynamic self-registering polyglot stack adapter cell registry.

Drop-in stack cells live under ``fractalpus/onboarding_cells/adapters/`` (or any
external directory passed to :func:`discover_stack_adapters`) and are discovered
dynamically via :mod:`pkgutil` / :mod:`importlib` with zero hardcoded stack
switchboards.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import importlib
import importlib.util
import os
from pathlib import Path
import pkgutil
import sys
from typing import Any, Callable, Protocol, runtime_checkable

DEFAULT_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "env",
        "target",
        "dist",
        "build",
        "__pycache__",
        ".next",
        ".nuxt",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".ops",
        ".godot",
        "Library",
        "Temp",
        "Logs",
        "obj",
    }
)

_MAX_INDEX_FILES = 10_000


@dataclass(frozen=True)
class RepoFileIndex:
    """Single-pass, read-only index of a repository for zero-rewalk cell inspection."""

    repo_root: Path
    rel_files: tuple[str, ...]
    ext_counts: dict[str, int] = field(default_factory=dict)
    _by_basename: dict[str, tuple[str, ...]] = field(default_factory=dict, repr=False)
    _text_cache: dict[str, str] = field(default_factory=dict, repr=False)

    def find_files_named(self, filename: str) -> list[str]:
        """Return relative POSIX paths whose basename matches *filename* (case-insensitive)."""
        return list(self._by_basename.get(filename.lower(), ()))

    def files_with_ext(self, ext: str, *, limit: int = 5) -> list[str]:
        """Return up to *limit* relative POSIX paths ending with *ext* (case-insensitive)."""
        norm = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        hits: list[str] = []
        for rel in self.rel_files:
            if rel.lower().endswith(norm):
                hits.append(rel)
                if len(hits) >= limit:
                    break
        return hits

    def ext_count(self, ext: str) -> int:
        norm = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        return int(self.ext_counts.get(norm, 0))

    def read_text_safe(self, rel_path: str, *, max_bytes: int = 65_536) -> str:
        """Read UTF-8 text from *rel_path* without raising on missing/unreadable files."""
        normalized = rel_path.replace("\\", "/").lstrip("./")
        if normalized in self._text_cache:
            return self._text_cache[normalized]
        full = self.repo_root / normalized
        text = ""
        try:
            if full.is_file():
                with full.open("rb") as fh:
                    raw = fh.read(max_bytes)
                text = raw.decode("utf-8-sig", errors="replace")
        except OSError:
            text = ""
        self._text_cache[normalized] = text
        return text


def build_repo_file_index(
    repo_root: Path | str,
    *,
    skip_dirs: frozenset[str] = DEFAULT_SKIP_DIRS,
    max_files: int = _MAX_INDEX_FILES,
) -> RepoFileIndex:
    """Build a bounded single-pass :class:`RepoFileIndex` for *repo_root*."""
    root = Path(repo_root).expanduser().resolve()
    rel_files: list[str] = []
    ext_counts: dict[str, int] = {}
    by_name_lists: dict[str, list[str]] = {}

    if root.is_dir():
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in skip_dirs and not d.endswith(".egg-info")
            )
            rel_dir = os.path.relpath(dirpath, root)
            prefix = "" if rel_dir == "." else rel_dir.replace("\\", "/") + "/"
            for fname in sorted(filenames):
                rel = f"{prefix}{fname}"
                rel_files.append(rel)
                by_name_lists.setdefault(fname.lower(), []).append(rel)
                _, ext = os.path.splitext(fname)
                if ext:
                    el = ext.lower()
                    ext_counts[el] = ext_counts.get(el, 0) + 1
                if len(rel_files) >= max_files:
                    break
            if len(rel_files) >= max_files:
                break

    by_basename = {k: tuple(v) for k, v in by_name_lists.items()}
    return RepoFileIndex(
        repo_root=root,
        rel_files=tuple(rel_files),
        ext_counts=ext_counts,
        _by_basename=by_basename,
    )


@dataclass(frozen=True)
class PolyglotStackDetection:
    """Structured stack metadata emitted by a single onboarding adapter cell."""

    stack_id: str
    display_name: str
    confidence: float
    detected_tools: list[str] = field(default_factory=list)
    test_commands: list[str] = field(default_factory=list)
    lint_commands: list[str] = field(default_factory=list)
    build_commands: list[str] = field(default_factory=list)
    marker_evidence: list[str] = field(default_factory=list)
    source: str = "onboarding_cell"

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        # Provide evidence_files alias for seamless compatibility with day0 / stack_profiler
        payload["evidence_files"] = list(self.marker_evidence)
        return payload


@runtime_checkable
class StackAdapterCell(Protocol):
    """Protocol implemented by every drop-in polyglot onboarding adapter cell."""

    stack_id: str
    display_name: str
    priority: int

    def detect(self, index: RepoFileIndex) -> PolyglotStackDetection | None: ...


@dataclass(frozen=True)
class _FunctionAdapterCell:
    """Lightweight adapter wrapper created by :func:`register_stack_adapter_cell`."""

    stack_id: str
    display_name: str
    detector_fn: Callable[[RepoFileIndex], PolyglotStackDetection | None]
    priority: int = 100

    def detect(self, index: RepoFileIndex) -> PolyglotStackDetection | None:
        return self.detector_fn(index)


_CELL_REGISTRY: dict[str, StackAdapterCell] = {}
_DISCOVERED_BUILTIN: bool = False


def register_stack_adapter_cell(
    stack_id: str,
    *,
    display_name: str = "",
    priority: int = 100,
) -> Callable[
    [Callable[[RepoFileIndex], PolyglotStackDetection | None]],
    Callable[[RepoFileIndex], PolyglotStackDetection | None],
]:
    """Decorator to self-register a drop-in polyglot stack adapter cell."""

    def _decorator(
        fn: Callable[[RepoFileIndex], PolyglotStackDetection | None],
    ) -> Callable[[RepoFileIndex], PolyglotStackDetection | None]:
        cell = _FunctionAdapterCell(
            stack_id=stack_id.strip().lower(),
            display_name=display_name or stack_id,
            detector_fn=fn,
            priority=priority,
        )
        _CELL_REGISTRY[cell.stack_id] = cell
        setattr(fn, "__onboarding_stack_cell__", cell)
        return fn

    return _decorator


def register_adapter_instance(cell: StackAdapterCell) -> StackAdapterCell:
    """Register an explicit :class:`StackAdapterCell` instance."""
    _CELL_REGISTRY[cell.stack_id.strip().lower()] = cell
    return cell


def unregister_stack_adapter_cell(stack_id: str) -> bool:
    """Remove a registered stack adapter cell by ``stack_id``."""
    return _CELL_REGISTRY.pop(stack_id.strip().lower(), None) is not None


def _load_external_cell_dir(directory: Path) -> list[StackAdapterCell]:
    """Dynamically load drop-in ``*.py`` adapter cells from an external directory."""
    loaded: list[StackAdapterCell] = []
    if not directory.is_dir():
        return loaded

    for py_file in sorted(directory.glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        mod_name = f"fractalpus_ext_onboarding_cell_{py_file.stem}_{abs(hash(str(py_file.resolve())))}"
        before_keys = set(_CELL_REGISTRY.keys())
        existing_mod = sys.modules.get(mod_name)
        if existing_mod is not None:
            module = existing_mod
        else:
            try:
                spec = importlib.util.spec_from_file_location(mod_name, py_file)
                if spec is None or spec.loader is None:
                    continue
                module = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = module
                spec.loader.exec_module(module)
            except Exception:
                sys.modules.pop(mod_name, None)
                continue

        # Collect any cells self-registered via @register_stack_adapter_cell
        for key in sorted(set(_CELL_REGISTRY.keys()) - before_keys):
            loaded.append(_CELL_REGISTRY[key])

        # Also support module-level ADAPTER or create_adapter() convention
        candidate = getattr(module, "ADAPTER", None)
        if candidate is None and callable(getattr(module, "create_adapter", None)):
            try:
                candidate = module.create_adapter()
            except Exception:
                candidate = None
        if isinstance(candidate, StackAdapterCell) and candidate not in loaded:
            loaded.append(candidate)

    return loaded


def discover_stack_adapters(
    *,
    extra_dirs: tuple[Path | str, ...] = (),
    force_rescan: bool = False,
) -> list[StackAdapterCell]:
    """Dynamically discover all built-in and optional external stack adapter cells.

    Built-in cells are discovered via :func:`pkgutil.iter_modules` over this
    package's ``__path__`` — adding a new ``*_cell.py`` file automatically
    activates it with zero central registry edits.
    """
    global _DISCOVERED_BUILTIN

    if not _DISCOVERED_BUILTIN or force_rescan:
        # Static baseline wiring for the built-in onboarding cells (consumed below)
        # while pkgutil.iter_modules dynamically discovers any drop-in *_cell.py files.
        from . import blood_cell, go_cell, node_ts_cell, python_cell, rust_cell

        discovered_mods: list[Any] = [
            python_cell,
            rust_cell,
            node_ts_cell,
            go_cell,
            blood_cell,
        ]
        seen_mod_names: set[str] = {m.__name__ for m in discovered_mods}

        pkg_path = list(__path__)
        prefix = f"{__name__}."
        for module_info in sorted(
            pkgutil.iter_modules(pkg_path, prefix=prefix),
            key=lambda m: m.name,
        ):
            leaf = module_info.name.rsplit(".", 1)[-1]
            if leaf.startswith("_") or module_info.name in seen_mod_names:
                continue
            try:
                mod = importlib.import_module(module_info.name)
            except Exception:
                continue
            discovered_mods.append(mod)
            seen_mod_names.add(module_info.name)

        for mod in discovered_mods:
            candidate = getattr(mod, "ADAPTER", None)
            if isinstance(candidate, StackAdapterCell):
                _CELL_REGISTRY.setdefault(candidate.stack_id.strip().lower(), candidate)
        _DISCOVERED_BUILTIN = True

    cells_by_id: dict[str, StackAdapterCell] = dict(_CELL_REGISTRY)
    for raw_dir in extra_dirs:
        for ext_cell in _load_external_cell_dir(Path(raw_dir)):
            cells_by_id[ext_cell.stack_id.strip().lower()] = ext_cell

    return sorted(cells_by_id.values(), key=lambda c: (c.priority, c.stack_id))


def get_registered_stack_adapters() -> list[StackAdapterCell]:
    """Return all currently discovered & registered stack adapter cells."""
    return discover_stack_adapters()


def detect_polyglot_stacks(
    repo_root: Path | str,
    *,
    index: RepoFileIndex | None = None,
    extra_dirs: tuple[Path | str, ...] = (),
    skip_dirs: frozenset[str] = DEFAULT_SKIP_DIRS,
) -> list[PolyglotStackDetection]:
    """Run all dynamically discovered stack adapter cells against *repo_root*.

    Supports multi-language monorepos: every matching cell emits its own
    structured :class:`PolyglotStackDetection` without colliding.
    """
    file_index = (
        index
        if index is not None
        else build_repo_file_index(repo_root, skip_dirs=skip_dirs)
    )
    adapters = discover_stack_adapters(extra_dirs=extra_dirs)
    detections_by_id: dict[str, PolyglotStackDetection] = {}

    for adapter in adapters:
        try:
            det = adapter.detect(file_index)
        except Exception:
            continue
        if det is None:
            continue
        sid = det.stack_id.strip().lower()
        existing = detections_by_id.get(sid)
        if existing is None or det.confidence > existing.confidence:
            detections_by_id[sid] = det

    return sorted(
        detections_by_id.values(),
        key=lambda d: (-float(d.confidence), d.stack_id),
    )


__all__ = [
    "DEFAULT_SKIP_DIRS",
    "PolyglotStackDetection",
    "RepoFileIndex",
    "StackAdapterCell",
    "build_repo_file_index",
    "detect_polyglot_stacks",
    "discover_stack_adapters",
    "get_registered_stack_adapters",
    "register_adapter_instance",
    "register_stack_adapter_cell",
    "unregister_stack_adapter_cell",
]
