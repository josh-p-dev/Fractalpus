"""Load, resolve, and atomically save Fractalpus Living Doctrine registries."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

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


__all__ = [
    "DEFAULT_DOCTRINE_JSON_RELPATH",
    "DEFAULT_DOCTRINE_MD_RELPATH",
    "load_doctrine_registry",
    "resolve_doctrine_json_path",
    "save_doctrine_registry",
]
