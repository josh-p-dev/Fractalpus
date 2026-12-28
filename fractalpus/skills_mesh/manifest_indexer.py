"""Dynamic SKILL.md YAML frontmatter manifest indexer for the skills reflex mesh.

Scans ``<repo_root>/skills/*/SKILL.md`` and ``<repo_root>/.ops/skills/*/SKILL.md``,
parses frontmatter metadata safely without hardcoded skill registries, derives
directed producer->consumer handoff edges, and writes ``.ops/skills_mesh_index.json``
atomically.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - stdlib fallback tested explicitly
    yaml = None

SCHEMA_VERSION = "skills_mesh_index.v1"
DEFAULT_INDEX_RELPATH = Path(".ops") / "skills_mesh_index.json"

_FRONTMATTER_RE = re.compile(
    r"\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|\Z)",
    re.DOTALL,
)

_SKILL_SCAN_SPECS: tuple[tuple[Path, str], ...] = (
    (Path("skills"), "repo"),
    (Path(".ops") / "skills", "local_ops"),
)


def _strip_inline_comment(value: str) -> str:
    """Remove trailing unquoted YAML comments."""
    in_single = False
    in_double = False
    for idx, ch in enumerate(value):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            if idx == 0 or value[idx - 1] != "\\":
                in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or value[idx - 1].isspace():
                return value[:idx].rstrip()
    return value.rstrip()


def _parse_scalar_stdlib(raw: str) -> Any:
    """Parse a single YAML scalar or inline list using only stdlib."""
    text = _strip_inline_comment(raw.strip())
    if not text or text in {"null", "Null", "NULL", "~"}:
        return None
    if text in {"true", "True", "TRUE"}:
        return True
    if text in {"false", "False", "FALSE"}:
        return False
    if text.startswith("["):
        if not text.endswith("]"):
            raise ValueError(f"unclosed flow sequence: {text!r}")
        inner = text[1:-1].strip()
        if not inner:
            return []
        items: list[Any] = []
        buf: list[str] = []
        in_single = False
        in_double = False
        for idx, ch in enumerate(inner):
            if ch == "'" and not in_double:
                in_single = not in_single
                buf.append(ch)
            elif ch == '"' and not in_single:
                if idx == 0 or inner[idx - 1] != "\\":
                    in_double = not in_double
                buf.append(ch)
            elif ch == "," and not in_single and not in_double:
                items.append(_parse_scalar_stdlib("".join(buf)))
                buf = []
            else:
                buf.append(ch)
        if buf:
            items.append(_parse_scalar_stdlib("".join(buf)))
        return items
    if text.startswith("{") and not text.endswith("}"):
        raise ValueError(f"unclosed flow mapping: {text!r}")
    if text.startswith('"'):
        if len(text) < 2 or not text.endswith('"'):
            raise ValueError(f"unclosed double-quoted string: {text!r}")
        return text[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if text.startswith("'"):
        if len(text) < 2 or not text.endswith("'"):
            raise ValueError(f"unclosed single-quoted string: {text!r}")
        return text[1:-1].replace("''", "'")
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text


def _parse_yaml_frontmatter_stdlib(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    """Minimal stdlib YAML mapping parser for SKILL.md frontmatter."""
    data: dict[str, Any] = {}
    lines = raw.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        if line[0].isspace():
            return None, f"unexpected indentation at frontmatter line {idx + 1}"
        if ":" not in line:
            return None, f"expected key: value at frontmatter line {idx + 1}"
        key, rest = line.split(":", 1)
        key = key.strip()
        if not key:
            return None, f"empty key at frontmatter line {idx + 1}"
        rest_stripped = _strip_inline_comment(rest.strip())
        if rest_stripped in {"|", ">", "|-", ">-", "|+", ">+"}:
            block_lines: list[str] = []
            idx += 1
            while idx < len(lines):
                next_line = lines[idx]
                if not next_line.strip():
                    block_lines.append("")
                    idx += 1
                    continue
                if not next_line[0].isspace():
                    break
                block_lines.append(next_line.lstrip())
                idx += 1
            joiner = "\n" if rest_stripped.startswith("|") else " "
            data[key] = joiner.join(block_lines).strip()
            continue
        if rest_stripped == "":
            idx += 1
            list_items: list[Any] = []
            nested_dict: dict[str, Any] = {}
            saw_list = False
            saw_dict = False
            while idx < len(lines):
                next_line = lines[idx]
                next_stripped = next_line.strip()
                if not next_stripped or next_stripped.startswith("#"):
                    idx += 1
                    continue
                if not next_line[0].isspace():
                    break
                if next_stripped.startswith("- "):
                    if saw_dict:
                        return None, f"mixed list and mapping under key {key!r}"
                    saw_list = True
                    try:
                        list_items.append(_parse_scalar_stdlib(next_stripped[2:]))
                    except ValueError as exc:
                        return None, f"malformed YAML at frontmatter line {idx + 1}: {exc}"
                elif next_stripped == "-":
                    if saw_dict:
                        return None, f"mixed list and mapping under key {key!r}"
                    saw_list = True
                    list_items.append(None)
                elif ":" in next_stripped:
                    if saw_list:
                        return None, f"mixed list and mapping under key {key!r}"
                    saw_dict = True
                    sub_key, sub_val = next_stripped.split(":", 1)
                    try:
                        nested_dict[sub_key.strip()] = _parse_scalar_stdlib(sub_val)
                    except ValueError as exc:
                        return None, f"malformed YAML at frontmatter line {idx + 1}: {exc}"
                else:
                    return None, f"invalid nested frontmatter line {idx + 1}"
                idx += 1
            if saw_list:
                data[key] = list_items
            elif saw_dict:
                data[key] = nested_dict
            else:
                data[key] = None
            continue
        try:
            data[key] = _parse_scalar_stdlib(rest_stripped)
        except ValueError as exc:
            return None, f"malformed YAML at frontmatter line {idx + 1}: {exc}"
        idx += 1
    return data, None


def parse_skill_frontmatter(text: str) -> tuple[dict[str, Any] | None, str | None]:
    """Parse YAML frontmatter from a SKILL.md document.

    Returns ``(mapping, None)`` on success or ``(None, error_message)`` when
    frontmatter is missing, malformed, or not a YAML mapping.
    """
    match = _FRONTMATTER_RE.match(text)
    if not match:
        if text.lstrip("\ufeff").startswith("---"):
            return None, "unterminated YAML frontmatter block"
        return None, "missing YAML frontmatter block"
    raw = match.group(1)
    if yaml is not None:
        try:
            loaded = yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            return None, f"invalid YAML frontmatter: {exc}"
        if loaded is None:
            return {}, None
        if not isinstance(loaded, dict):
            return None, f"YAML frontmatter must be a mapping, got {type(loaded).__name__}"
        return loaded, None
    return _parse_yaml_frontmatter_stdlib(raw)


def _normalize_str_list(value: Any) -> list[str]:
    """Normalize a string or sequence of values into a deduplicated string list."""
    if value is None:
        return []
    raw_items: list[Any]
    if isinstance(value, str):
        raw_items = [value]
    elif isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _normalize_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def discover_skill_files(repo_root: Path) -> list[tuple[Path, str]]:
    """Discover ``SKILL.md`` files under ``skills/*/`` and ``.ops/skills/*/``.

    Returns deterministically sorted ``(path, scope)`` tuples. Missing scan
    directories are ignored gracefully.
    """
    root = Path(repo_root)
    discovered: list[tuple[Path, str]] = []
    for rel_dir, scope in _SKILL_SCAN_SPECS:
        base_dir = root / rel_dir
        if not base_dir.is_dir():
            continue
        for candidate in sorted(base_dir.glob("*/SKILL.md"), key=lambda p: p.as_posix()):
            if candidate.is_file():
                discovered.append((candidate, scope))
    discovered.sort(key=lambda item: (item[1], item[0].relative_to(root).as_posix()))
    return discovered


def derive_handoff_edges(nodes: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Derive directed handoff edges wherever ``A.produces`` intersects ``B.consumes``."""
    consumers_by_artifact: dict[str, list[str]] = {}
    for node in nodes:
        cap_name = node["name"]
        for artifact in node.get("consumes", ()):
            consumers_by_artifact.setdefault(artifact, []).append(cap_name)

    edge_set: set[tuple[str, str, str]] = set()
    for node in nodes:
        producer_name = node["name"]
        for artifact in node.get("produces", ()):
            for consumer_name in consumers_by_artifact.get(artifact, ()):
                if producer_name == consumer_name:
                    continue
                edge_set.add((producer_name, consumer_name, artifact))

    return [
        {
            "from_capability": src,
            "to_capability": dst,
            "artifact_type": artifact,
        }
        for src, dst, artifact in sorted(edge_set)
    ]


def _build_inverted_index(nodes: list[dict[str, Any]], field: str) -> dict[str, list[str]]:
    mapping: dict[str, set[str]] = {}
    for node in nodes:
        name = node["name"]
        for key in node.get(field, ()):
            mapping.setdefault(key, set()).add(name)
    return {key: sorted(names) for key, names in sorted(mapping.items())}


def _compute_content_sha256(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_skills_mesh_index(repo_root: Path) -> dict[str, Any]:
    """Build the complete skills mesh index dictionary from ``repo_root``."""
    root = Path(repo_root)
    nodes: list[dict[str, Any]] = []
    diagnostics: list[dict[str, str]] = []

    for skill_path, scope in discover_skill_files(root):
        rel_path = skill_path.relative_to(root).as_posix()
        try:
            raw_bytes = skill_path.read_bytes()
            text = raw_bytes.decode("utf-8")
        except OSError as exc:
            diagnostics.append({"source_path": rel_path, "scope": scope, "error": f"read error: {exc}"})
            continue
        except UnicodeDecodeError as exc:
            diagnostics.append({"source_path": rel_path, "scope": scope, "error": f"decode error: {exc}"})
            continue

        frontmatter, error = parse_skill_frontmatter(text)
        if error is not None or frontmatter is None:
            diagnostics.append({"source_path": rel_path, "scope": scope, "error": error or "invalid frontmatter"})
            continue

        name = _normalize_optional_str(frontmatter.get("name")) or skill_path.parent.name
        description = _normalize_optional_str(frontmatter.get("description")) or ""
        node: dict[str, Any] = {
            "name": name,
            "description": description,
            "autonomic_hooks": _normalize_str_list(frontmatter.get("autonomic_hooks")),
            "produces": _normalize_str_list(frontmatter.get("produces")),
            "consumes": _normalize_str_list(frontmatter.get("consumes")),
            "triggers": _normalize_str_list(frontmatter.get("triggers")),
            "cli_verb": _normalize_optional_str(frontmatter.get("cli_verb")),
            "mcp_tool": _normalize_optional_str(frontmatter.get("mcp_tool")),
            "jev_gate_pack": _normalize_optional_str(frontmatter.get("jev_gate_pack")),
            "source_path": rel_path,
            "scope": scope,
            "content_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        }
        for opt_key in (
            "requires_jev",
            "offline_fallback",
            "jev_instructions",
            "priority",
            "event_types",
            "patterns",
            "conditions",
        ):
            if opt_key in frontmatter and frontmatter[opt_key] is not None:
                node[opt_key] = frontmatter[opt_key]
        nodes.append(node)

    nodes.sort(key=lambda item: (item["name"], item["scope"], item["source_path"]))
    diagnostics.sort(key=lambda item: (item["scope"], item["source_path"], item["error"]))
    edges = derive_handoff_edges(nodes)
    hooks_index = _build_inverted_index(nodes, "autonomic_hooks")
    triggers_index = _build_inverted_index(nodes, "triggers")

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "node_count": len(nodes),
        "edge_count": len(edges),
        "nodes": nodes,
        "edges": edges,
        "hooks_index": hooks_index,
        "triggers_index": triggers_index,
        "diagnostics": diagnostics,
    }
    payload["content_sha256"] = _compute_content_sha256(payload)
    return payload


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_skills_mesh_index(
    repo_root: Path,
    output_path: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Build and atomically write ``.ops/skills_mesh_index.json``."""
    root = Path(repo_root)
    target = Path(output_path) if output_path is not None else root / DEFAULT_INDEX_RELPATH
    index_data = build_skills_mesh_index(root)
    _atomic_write_json(target, index_data)
    return target, index_data


def load_skills_mesh_index(
    repo_root: Path,
    index_path: Path | None = None,
) -> dict[str, Any] | None:
    """Load an existing skills mesh index JSON file if present and valid."""
    root = Path(repo_root)
    target = Path(index_path) if index_path is not None else root / DEFAULT_INDEX_RELPATH
    if not target.is_file():
        return None
    try:
        loaded = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(loaded, dict):
        return None
    return loaded
