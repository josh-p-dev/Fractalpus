"""Cellular PreInvocation extension point.

Pure Python 3.10+ stdlib only, zero PYTHONPATH required.
Auto-discovers drop-in ``*.py`` cells in this directory (excluding ``_*.py``),
executes each cell's ``run_cell(payload, repo_root)`` contract fail-open, and
returns aggregated ``injectSteps``, ``systemMessage``, and ``additionalContext``.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

_DEFAULT_CELLS_DIR = Path(__file__).resolve().parent
_CELL_MODULE_CACHE: dict[tuple[str, int], Any] = {}


def _log_cell_error(cell_name: str, exc: BaseException) -> None:
    try:
        detail = " ".join(f"{type(exc).__name__}: {exc}".splitlines()).strip()[:220]
        sys.stderr.write(f"[pre_invocation_cells] {cell_name} degraded: {detail}\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001, S110
        pass


def _load_cell_module(cell_path: Path, *, use_cache: bool) -> Any:
    resolved = cell_path.resolve()
    try:
        mtime_ns = resolved.stat().st_mtime_ns
    except OSError:
        mtime_ns = -1
    cache_key = (str(resolved), mtime_ns)
    if use_cache and cache_key in _CELL_MODULE_CACHE:
        return _CELL_MODULE_CACHE[cache_key]

    module_name = f"_pre_invocation_cell_{cell_path.stem}_{abs(hash(str(resolved)))}"
    existing = sys.modules.get(module_name)
    if use_cache and existing is not None and getattr(existing, "__file__", None):
        try:
            if Path(existing.__file__).resolve() == resolved:
                _CELL_MODULE_CACHE[cache_key] = existing
                return existing
        except OSError:
            pass
    spec = importlib.util.spec_from_file_location(module_name, str(resolved))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load pre-invocation cell from {resolved}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise

    if use_cache:
        _CELL_MODULE_CACHE[cache_key] = module
    return module


def _append_unique_str(target: list[str], value: Any) -> None:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned and cleaned not in target:
            target.append(cleaned)


def _append_step_text(inject_steps: list[dict[str, Any]], text: str) -> None:
    cleaned = text.strip()
    if not cleaned:
        return
    step: dict[str, Any] = {"systemMessage": {"systemMessage": cleaned}}
    if step not in inject_steps:
        inject_steps.append(step)


def _collect_cell_result(
    result: Any,
    inject_steps: list[dict[str, Any]],
    system_messages: list[str],
    additional_contexts: list[str],
) -> None:
    if result is None:
        return
    if isinstance(result, str):
        _append_step_text(inject_steps, result)
        return
    if isinstance(result, list):
        for item in result:
            if isinstance(item, str):
                _append_step_text(inject_steps, item)
        return
    if not isinstance(result, dict):
        return

    steps = result.get("injectSteps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, str):
                _append_step_text(inject_steps, step)
            elif step and step not in inject_steps:
                inject_steps.append(step)

    sm = result.get("systemMessage")
    if isinstance(sm, list):
        for item in sm:
            _append_unique_str(system_messages, item)
    else:
        _append_unique_str(system_messages, sm)

    ac = result.get("additionalContext")
    if isinstance(ac, list):
        for item in ac:
            _append_unique_str(additional_contexts, item)
    else:
        _append_unique_str(additional_contexts, ac)


def discover_and_run_cells(
    payload: dict[str, Any],
    repo_root: Path | None = None,
    *,
    cells_dir: Path | None = None,
) -> dict[str, Any]:
    """Discover and execute drop-in PreInvocation cells fail-open.

    Each ``*.py`` file (excluding ``_*.py``) may expose:
        ``run_cell(payload: dict[str, Any], repo_root: Path) -> dict | list[str] | str | None``

    Returns a normalized dict with keys:
        - ``injectSteps``: list of Antigravity step dicts
        - ``systemMessage``: list of system message strings
        - ``additionalContext``: list of additional context strings
    """
    inject_steps: list[dict[str, Any]] = []
    system_messages: list[str] = []
    additional_contexts: list[str] = []

    target_dir = Path(cells_dir) if cells_dir is not None else _DEFAULT_CELLS_DIR
    use_cache = cells_dir is None
    if not target_dir.is_dir():
        return {
            "injectSteps": inject_steps,
            "systemMessage": system_messages,
            "additionalContext": additional_contexts,
        }

    resolved_root = Path(repo_root) if repo_root is not None else Path.cwd()

    try:
        cell_files = sorted(
            (p for p in target_dir.glob("*.py") if p.is_file() and not p.name.startswith("_")),
            key=lambda p: p.name,
        )
    except OSError as exc:
        _log_cell_error("discovery", exc)
        return {
            "injectSteps": inject_steps,
            "systemMessage": system_messages,
            "additionalContext": additional_contexts,
        }

    for cell_path in cell_files:
        try:
            module = _load_cell_module(cell_path, use_cache=use_cache)
            runner = getattr(module, "run_cell", None)
            if not callable(runner):
                continue
            result = runner(payload, resolved_root)
            _collect_cell_result(result, inject_steps, system_messages, additional_contexts)
        except Exception as exc:  # noqa: BLE001
            _log_cell_error(cell_path.stem, exc)

    return {
        "injectSteps": inject_steps,
        "systemMessage": system_messages,
        "additionalContext": additional_contexts,
    }
