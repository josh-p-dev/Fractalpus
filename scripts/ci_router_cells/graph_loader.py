"""Worktree-first dynamic loaders and caches for RepoGraph and incremental_ci."""

from __future__ import annotations

import atexit
import hashlib
import importlib.util
import os
import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ci_router_cells.rules_and_discovery import _normalize_repo_path

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent

_REPO_GRAPH_IGNORED_DIRS = frozenset(
    {".git", ".ops", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache"}
)

_INCREMENTAL_CI_FILE_CACHE: dict[Path, tuple[int, int, Any]] = {}
_REPO_GRAPH_FILE_CACHE: dict[Path, tuple[int, int, Any]] = {}
_REPO_GRAPH_TEMP_DIRS: dict[str, Path] = {}
_REPO_GRAPH_INSTANCE_CACHE: dict[str, tuple[Any, tuple[tuple[str, int, int], ...], Any]] = {}
_REPO_GRAPH_QUERY_CACHE: dict[
    tuple[str, tuple[tuple[str, int, int], ...], tuple[str, ...]],
    tuple[list[str], list[str]],
] = {}


def _cleanup_repo_graph_resources() -> None:
    for _rg_mod, _fp, graph in list(_REPO_GRAPH_INSTANCE_CACHE.values()):
        try:
            graph.close()
        except Exception:  # noqa: BLE001, S110 - best-effort cleanup at interpreter exit
            pass
    _REPO_GRAPH_INSTANCE_CACHE.clear()
    for tmp_dir in list(_REPO_GRAPH_TEMP_DIRS.values()):
        shutil.rmtree(tmp_dir, ignore_errors=True)
    _REPO_GRAPH_TEMP_DIRS.clear()


atexit.register(_cleanup_repo_graph_resources)


def _load_repo_graph_from_file(rg_path: Path) -> Any:
    """Load ``repo_graph.py`` directly from disk with stat-validated caching."""
    resolved = rg_path.resolve()
    st = resolved.stat()
    mod_name = f"_fractalpus_repo_graph_{hashlib.sha256(str(resolved).encode('utf-8')).hexdigest()[:12]}"

    cached = _REPO_GRAPH_FILE_CACHE.get(resolved)
    if cached is not None:
        cached_mtime_ns, cached_size, cached_mod = cached
        cached_file = getattr(cached_mod, "__file__", None)
        if (
            cached_mtime_ns == st.st_mtime_ns
            and cached_size == st.st_size
            and sys.modules.get(mod_name) is cached_mod
            and cached_file is not None
            and Path(cached_file).resolve() == resolved
        ):
            return cached_mod

    spec = importlib.util.spec_from_file_location(mod_name, resolved)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load repo_graph from {resolved}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(mod_name, None)
        _REPO_GRAPH_FILE_CACHE.pop(resolved, None)
        raise
    _REPO_GRAPH_FILE_CACHE[resolved] = (st.st_mtime_ns, st.st_size, mod)
    return mod


def _load_repo_graph(repo_root: Path) -> Any:
    """Load ``scripts/repo_graph.py`` with strict worktree-first precedence."""
    wt_path = Path(repo_root).resolve() / "scripts" / "repo_graph.py"
    if wt_path.is_file():
        return _load_repo_graph_from_file(wt_path)

    sibling_path = _SCRIPTS_DIR / "repo_graph.py"
    if sibling_path.is_file():
        return _load_repo_graph_from_file(sibling_path)

    import repo_graph as mod  # type: ignore[import-not-found]
    return mod


def _repo_py_fingerprint(repo_root: Path) -> tuple[tuple[str, int, int], ...]:
    """Return sorted ``(rel_path, mtime_ns, size)`` fingerprint for Python files under ``repo_root``."""
    entries: list[tuple[str, int, int]] = []
    if not repo_root.is_dir():
        return ()
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _REPO_GRAPH_IGNORED_DIRS)
        base = Path(dirpath)
        for fname in filenames:
            if not fname.endswith(".py"):
                continue
            full = base / fname
            try:
                st = full.stat()
                rel = full.relative_to(repo_root).as_posix()
            except (OSError, ValueError):
                continue
            entries.append((rel, st.st_mtime_ns, st.st_size))
    entries.sort()
    return tuple(entries)


def _is_repo_graph_test_file(repo_root: Path, rel_path: str) -> bool:
    norm = _normalize_repo_path(rel_path)
    if not norm.startswith("tests/") or not norm.endswith(".py"):
        return False
    if norm.startswith("tests/fixtures/"):
        return False
    basename = norm.rsplit("/", 1)[-1]
    if not (basename.startswith("test_") or basename.endswith("_test.py")):
        return False
    return (repo_root / norm).is_file()


def _extract_impact_tests_result(rg_res: Any) -> tuple[set[str], list[str]]:
    """Normalize ``RepoGraph.impact_tests(...)`` return value into ``(raw_tests, parse_errors)``."""
    raw_tests: set[str] = set()
    parse_errors: list[str] = []
    if isinstance(rg_res, dict):
        raw_errors = rg_res.get("parse_errors")
        if isinstance(raw_errors, dict):
            parse_errors.extend(str(k) for k in sorted(raw_errors.keys()))
        elif isinstance(raw_errors, (list, tuple, set)):
            parse_errors.extend(str(e) for e in raw_errors)
        for key in ("impacted_tests", "tests", "impact_tests", "selected_tests", "files"):
            if key in rg_res:
                for item in rg_res.get(key) or ():
                    raw_tests.add(str(item))
                break
    else:
        for item in rg_res or ():
            raw_tests.add(str(item))
    return raw_tests, parse_errors


# incremental_ci already handles transitive Python imports; RepoGraph at max_depth=1
# adds direct AST call-site & dynamic-loader precision without exploding through hub CLI modules.
_REPO_GRAPH_IMPACT_MAX_DEPTH = 1


def _run_graph_impact_query(graph: Any, changed_py: list[str]) -> tuple[set[str], list[str]]:
    if hasattr(graph, "impact_tests"):
        return _extract_impact_tests_result(
            graph.impact_tests(changed_py, max_depth=_REPO_GRAPH_IMPACT_MAX_DEPTH)
        )
    raw_tests = {
        str(item)
        for item in (graph.impact(changed_py, max_depth=_REPO_GRAPH_IMPACT_MAX_DEPTH) or ())
    }
    return raw_tests, []


def _query_repo_graph_tests(
    repo_root: Path,
    changed_py: list[str],
    *,
    loader: Callable[[Path], Any] | None = None,
) -> tuple[list[str], list[str]]:
    """Query ``RepoGraph`` for impacted test files using an in-process fingerprint cache.

    Returns ``(sorted_test_files, parse_errors)``. Raises on graph/loader errors so callers fail closed.
    """
    resolved_root = repo_root.resolve()
    root_key = str(resolved_root)
    # Always resolve the loader first so tests monkeypatching _load_repo_graph trigger fail-closed.
    rg_loader = loader if loader is not None else _load_repo_graph
    rg_mod = rg_loader(resolved_root)
    rg_cls = rg_mod.RepoGraph
    fingerprint = _repo_py_fingerprint(resolved_root)
    query_key = (root_key, fingerprint, tuple(sorted(set(changed_py))))

    cached = _REPO_GRAPH_QUERY_CACHE.get(query_key)
    if cached is not None:
        return list(cached[0]), list(cached[1])

    persist = (resolved_root / ".ops" / "cache").is_dir()

    if hasattr(rg_cls, "fast_impact_tests"):
        raw_tests, parse_errors = _extract_impact_tests_result(
            rg_cls.fast_impact_tests(
                resolved_root,
                changed_py,
                max_depth=_REPO_GRAPH_IMPACT_MAX_DEPTH,
            )
        )
    elif hasattr(rg_cls, "open_for_impact"):
        if persist:
            with rg_cls.open_for_impact(resolved_root, persist=True) as graph:
                raw_tests, parse_errors = _run_graph_impact_query(graph, changed_py)
        else:
            cached_entry = _REPO_GRAPH_INSTANCE_CACHE.get(root_key)
            graph: Any = None
            if cached_entry is not None and cached_entry[0] is rg_mod:
                _prev_mod, prev_fp, prev_graph = cached_entry
                graph = prev_graph
                if prev_fp != fingerprint:
                    prev_map = {rel: (mtime, sz) for rel, mtime, sz in prev_fp}
                    cur_map = {rel: (mtime, sz) for rel, mtime, sz in fingerprint}
                    delta = [
                        rel
                        for rel in (set(prev_map) | set(cur_map))
                        if prev_map.get(rel) != cur_map.get(rel)
                    ]
                    if len(delta) > 50:
                        graph.build(resolved_root)
                    elif delta:
                        graph.update_incremental(delta, repo_root=resolved_root)
                    _REPO_GRAPH_INSTANCE_CACHE[root_key] = (rg_mod, fingerprint, graph)
            else:
                if cached_entry is not None:
                    try:
                        cached_entry[2].close()
                    except Exception:  # noqa: BLE001, S110 - best-effort close before replacing cache entry
                        pass
                graph = rg_cls.open_for_impact(resolved_root, persist=False)
                _REPO_GRAPH_INSTANCE_CACHE[root_key] = (rg_mod, fingerprint, graph)
            raw_tests, parse_errors = _run_graph_impact_query(graph, changed_py)
    else:
        if persist:
            graph = rg_cls.for_repo(resolved_root)
        else:
            tmp_dir = _REPO_GRAPH_TEMP_DIRS.get(root_key)
            if tmp_dir is None or not tmp_dir.is_dir():
                tmp_dir = Path(tempfile.mkdtemp(prefix="fractalpus_rg_"))
                _REPO_GRAPH_TEMP_DIRS[root_key] = tmp_dir
            graph = rg_cls(db_path=tmp_dir / "code_graph.db", repo_root=resolved_root)
        with graph:
            if not graph.is_build_complete():
                graph.build(resolved_root)
            else:
                disk_mtimes: dict[str, int] = {
                    str(row[0]): int(row[1])
                    for row in graph._conn.execute("SELECT rel_path, mtime_ns FROM files").fetchall()
                }
                cur_mtimes: dict[str, int] = {rel: mtime for rel, mtime, _sz in fingerprint}
                delta = [
                    rel
                    for rel in (set(disk_mtimes) | set(cur_mtimes))
                    if disk_mtimes.get(rel) != cur_mtimes.get(rel)
                ]
                if delta:
                    if len(delta) > 50:
                        graph.build(resolved_root)
                    else:
                        graph.update_incremental(delta, repo_root=resolved_root)
            raw_tests = {
                str(item)
                for item in (graph.impact(changed_py, max_depth=_REPO_GRAPH_IMPACT_MAX_DEPTH) or ())
            }
            parse_errors = []

    filtered_tests = sorted(
        {_normalize_repo_path(t) for t in raw_tests if _is_repo_graph_test_file(resolved_root, t)}
    )
    if not parse_errors:
        _REPO_GRAPH_QUERY_CACHE[query_key] = (list(filtered_tests), [])
    return filtered_tests, parse_errors


def _load_incremental_ci_from_file(inc_path: Path) -> Any:
    """Load ``incremental_ci.py`` directly from disk with stat-validated caching."""
    resolved = inc_path.resolve()
    st = resolved.stat()
    mod_name = f"_fractalpus_inc_ci_{hashlib.sha256(str(resolved).encode('utf-8')).hexdigest()[:12]}"

    cached = _INCREMENTAL_CI_FILE_CACHE.get(resolved)
    if cached is not None:
        cached_mtime_ns, cached_size, cached_mod = cached
        cached_file = getattr(cached_mod, "__file__", None)
        if (
            cached_mtime_ns == st.st_mtime_ns
            and cached_size == st.st_size
            and sys.modules.get(mod_name) is cached_mod
            and cached_file is not None
            and Path(cached_file).resolve() == resolved
        ):
            return cached_mod

    spec = importlib.util.spec_from_file_location(mod_name, resolved)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load incremental_ci from {resolved}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(mod_name, None)
        _INCREMENTAL_CI_FILE_CACHE.pop(resolved, None)
        raise
    _INCREMENTAL_CI_FILE_CACHE[resolved] = (st.st_mtime_ns, st.st_size, mod)
    return mod


def _load_incremental_ci(repo_root: Path) -> Any:
    """Load ``fractalpus.incremental_ci`` with strict worktree-first precedence."""
    wt_path = Path(repo_root).resolve() / "fractalpus" / "incremental_ci.py"
    if wt_path.is_file():
        return _load_incremental_ci_from_file(wt_path)

    sibling_path = _REPO_ROOT / "fractalpus" / "incremental_ci.py"
    if sibling_path.is_file():
        return _load_incremental_ci_from_file(sibling_path)

    from fractalpus import incremental_ci as mod  # type: ignore[import-not-found]
    return mod
