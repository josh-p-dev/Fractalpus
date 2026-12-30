"""Load, resolve, and atomically save Fractalpus Living Doctrine registries."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .capture import run_doctrine_capture
from .gate import evaluate_plan_or_diff_against_doctrine
from .renderer import render_doctrine_markdown
from .schema import DoctrineRegistryV1, DoctrineValidationError

DEFAULT_DOCTRINE_JSON_RELPATH = Path("docs/DOCTRINE.json")
DEFAULT_DOCTRINE_MD_RELPATH = Path("docs/DOCTRINE.md")


def resolve_doctrine_json_path(repo_or_path: str | Path) -> Path:
    """Resolve a repository root or explicit JSON file path to DOCTRINE.json."""
    candidate = Path(repo_or_path)
    if candidate.suffix.lower() == ".json" or candidate.is_file():
        return candidate
    return candidate / DEFAULT_DOCTRINE_JSON_RELPATH


def load_doctrine_registry(repo_or_path: str | Path) -> DoctrineRegistryV1:
    """Load and validate a ``DoctrineRegistryV1`` from disk."""
    json_path = resolve_doctrine_json_path(repo_or_path)
    try:
        raw_text = json_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DoctrineValidationError(
            f"Unable to read doctrine registry at {json_path}: {exc}"
        ) from exc

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise DoctrineValidationError(
            f"Invalid JSON in doctrine registry {json_path}: {exc}"
        ) from exc

    return DoctrineRegistryV1.from_dict(payload)


def save_doctrine_registry(registry: DoctrineRegistryV1, path: str | Path) -> Path:
    """Validate and atomically write a ``DoctrineRegistryV1`` to ``path``."""
    validated = DoctrineRegistryV1.from_dict(registry.to_dict())
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    serialized = json.dumps(validated.to_dict(), indent=2, ensure_ascii=False) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return target


def render_doctrine_registry_markdown(repo_or_path: str | Path) -> str:
    """Load a doctrine registry from disk and render it to canonical Markdown."""
    registry = load_doctrine_registry(repo_or_path)
    return render_doctrine_markdown(registry)


def capture_doctrine_candidates(
    repo_root: str | Path,
    *,
    sources: str = "auto",
    extra_roots: Mapping[str, str] | None = None,
    dry_run: bool = False,
    s1_client: Any = None,
    s2_client: Any = None,
    harvester: Any = None,
    max_context_files: int = 8,
) -> dict[str, Any]:
    """Run incremental 3-gear doctrine candidate capture and return its receipt."""
    return run_doctrine_capture(
        repo_root,
        sources=sources,
        extra_roots=extra_roots,
        dry_run=dry_run,
        s1_client=s1_client,
        s2_client=s2_client,
        harvester=harvester,
        max_context_files=max_context_files,
    )


def evaluate_doctrine_subject(
    subject_text: str,
    *,
    repo_root: str | Path = ".",
    doctrine_path: str | Path | None = None,
    live: bool = True,
    subject_kind: str = "plan",
    jev_client: Any = None,
    s2_client: Any = None,
    explorer: Any = None,
    max_exploration_turns: int = 8,
) -> dict[str, Any]:
    """Evaluate a plan, diff, or repo snapshot against active doctrine principles."""
    return evaluate_plan_or_diff_against_doctrine(
        subject_text,
        repo_root=repo_root,
        doctrine_path=doctrine_path,
        live=live,
        subject_kind=subject_kind,
        jev_client=jev_client,
        s2_client=s2_client,
        explorer=explorer,
        max_exploration_turns=max_exploration_turns,
    )


__all__ = [
    "DEFAULT_DOCTRINE_JSON_RELPATH",
    "DEFAULT_DOCTRINE_MD_RELPATH",
    "capture_doctrine_candidates",
    "evaluate_doctrine_subject",
    "load_doctrine_registry",
    "render_doctrine_registry_markdown",
    "resolve_doctrine_json_path",
    "save_doctrine_registry",
]
