"""Resolve caller-controlled reflex paths before using them for I/O."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from pathlib import Path, PureWindowsPath
import re


def repo_path(repo_root: str | Path, target: str | Path) -> Path:
    """Return a canonical path beneath an already resolved repository root."""
    root = Path(repo_root)
    if not root.is_absolute():
        root = root.resolve()
    raw = str(target).replace("\\", "/")
    candidate = Path(raw)
    if (
        not raw.strip() or "\x00" in raw or raw.startswith("//")
        or ".." in candidate.parts or ":" in raw[len(candidate.drive):]
        or (PureWindowsPath(raw).drive and not candidate.is_absolute())
    ):
        raise ValueError(f"Invalid repository path: {target!r}")
    try:
        resolved = (root / candidate).resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Cannot resolve repository path: {target!r}") from exc
    if not resolved.is_relative_to(root):
        raise ValueError(f"Path escapes repository root: {target!r}")
    return resolved


_DIFF_TARGET = re.compile(r"^(?:\+\+\+ (?:b/)?|diff --git .+? b/)([^\t\r\n]+)", re.MULTILINE)


def diff_paths(diff_text: str) -> list[str]:
    """Extract unified diff destinations without stripping absolute path prefixes."""
    return list(dict.fromkeys(
        name for match in _DIFF_TARGET.finditer(diff_text)
        if (name := match[1].strip()) and name != "/dev/null"
    ))


def evidence_paths(artifacts: Mapping[str, object] | None) -> Iterator[str]:
    """Enumerate explicit file references. Never probe inline strings as filenames."""
    for key, value in (artifacts or {}).items():
        if isinstance(value, str):
            # Reject legacy escape attempts instead of silently hashing a path as evidence.
            if "\n" not in value and (PureWindowsPath(value).anchor or ".." in PureWindowsPath(value).parts):
                raise ValueError("Use a repository path object for file evidence.")
        elif isinstance(value, Mapping) and "path" in value:
            if set(value) != {"path"} or not isinstance(value["path"], str):
                raise ValueError("File evidence must contain a single path string.")
            yield value["path"]
        if key == "evaluator_manifest" and isinstance(value, Mapping):
            from fractalpus.eval_firewall import EvaluatorManifest

            try:
                manifest = EvaluatorManifest.from_dict(value)
            except (ValueError, TypeError):
                # The firewall reports malformed manifests without reading any pins.
                continue
            targets = [manifest.allowed_root] if manifest.allowed_root is not None else []
            for group in (manifest.evaluator_digests, manifest.oracle_digests, manifest.marker_digests):
                targets.extend(path for path, digest in group)
            for name in targets:
                # pin_evaluator_manifest emits absolute paths. Relative names would
                # be interpreted against the process cwd by the verifier.
                if not Path(name).is_absolute():
                    raise ValueError("Evaluator pins require absolute repository paths.")
                yield name
