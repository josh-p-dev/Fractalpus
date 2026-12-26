"""Source containment shared by wave discovery and its analysis passes."""

from pathlib import Path


def _path_within_root(root: Path, path: Path) -> bool:
    """Check a candidate against the resolved repository root, following links."""
    try:
        return path.resolve().is_relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False
