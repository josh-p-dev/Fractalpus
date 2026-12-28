"""Dynamic projection of Skills Reflex Mesh capabilities into Auto-Composer portals.

Pure Python 3.10+ stdlib module with zero circular imports and zero hardcoded
capability name lists. Reads ``.ops/skills_mesh_index.json`` when present and
valid, and otherwise falls back to dynamically scanning ``skills/*/SKILL.md``
and ``.ops/skills/*/SKILL.md`` YAML frontmatter.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import re
from typing import Any

DEFAULT_INDEX_RELPATH = Path(".ops") / "skills_mesh_index.json"
_SKILL_DIRS: tuple[Path, ...] = (
    Path("skills"),
    Path(".ops") / "skills",
)
_FRONTMATTER_RE = re.compile(r"\A(?:\ufeff)?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


def _strip_quotes(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _strip_inline_comment(value: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(value):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or value[idx - 1].isspace():
                return value[:idx].rstrip()
    return value.rstrip()


def _parse_inline_list(raw: str) -> list[str]:
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return []
    items: list[str] = []
    current: list[str] = []
    in_single = False
    in_double = False
    for ch in inner:
        if ch == "'" and not in_double:
            in_single = not in_single
            current.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            current.append(ch)
        elif ch == "," and not in_single and not in_double:
            token = _strip_quotes("".join(current))
            if token:
                items.append(token)
            current = []
        else:
            current.append(ch)
    tail = _strip_quotes("".join(current))
    if tail:
        items.append(tail)
    return items


def _parse_yaml_frontmatter(markdown_text: str) -> dict[str, Any]:
    """Parse YAML frontmatter using stdlib only (no third-party PyYAML required)."""
    match = _FRONTMATTER_RE.match(markdown_text)
    if not match:
        return {}

    lines = match.group(1).splitlines()
    data: dict[str, Any] = {}
    i = 0
    total = len(lines)

    while i < total:
        raw_line = lines[i]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue

        if raw_line.startswith((" ", "\t")) or ":" not in raw_line:
            i += 1
            continue

        key, raw_rest = raw_line.split(":", 1)
        key = key.strip()
        if not key:
            i += 1
            continue

        rest = _strip_inline_comment(raw_rest).strip()
        if rest in (">", ">-", "|", "|-"):
            fold = rest.startswith(">")
            block_lines: list[str] = []
            i += 1
            while i < total:
                next_line = lines[i]
                if next_line.strip() == "":
                    block_lines.append("")
                    i += 1
                    continue
                if next_line.startswith((" ", "\t")):
                    block_lines.append(next_line.strip())
                    i += 1
                    continue
                break
            joiner = " " if fold else "\n"
            data[key] = joiner.join(part for part in block_lines if part or not fold).strip()
            continue

        if rest.startswith("[") and rest.endswith("]"):
            data[key] = _parse_inline_list(rest)
            i += 1
            continue

        if rest == "":
            items: list[str] = []
            i += 1
            while i < total:
                next_line = lines[i]
                next_stripped = next_line.strip()
                if not next_stripped or next_stripped.startswith("#"):
                    i += 1
                    continue
                if next_line.startswith((" ", "\t")) and next_stripped.startswith("-"):
                    item_text = _strip_inline_comment(next_stripped[1:]).strip()
                    item_text = _strip_quotes(item_text)
                    if item_text:
                        items.append(item_text)
                    i += 1
                    continue
                if next_line.startswith((" ", "\t")):
                    # Nested mapping/scalar value under this key; skip without crashing.
                    i += 1
                    continue
                break
            data[key] = items if items else ""
            continue

        data[key] = _strip_quotes(rest)
        i += 1

    return data


def _as_str_tuple(raw: Any) -> tuple[str, ...]:
    if raw is None or raw == "":
        return ()
    if isinstance(raw, str):
        val = raw.strip()
        return (val,) if val else ()
    if isinstance(raw, Mapping):
        keys = [str(k).strip() for k in raw.keys() if str(k).strip()]
        return tuple(dict.fromkeys(keys))
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        out: list[str] = []
        for item in raw:
            if isinstance(item, Mapping):
                label = str(item.get("name") or item.get("type") or item.get("id") or "").strip()
            else:
                label = str(item).strip()
            if label:
                out.append(label)
        return tuple(dict.fromkeys(out))
    text = str(raw).strip()
    return (text,) if text else ()


def _as_str(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        return " ".join(str(x).strip() for x in raw if str(x).strip())
    return str(raw).strip()


def _extract_entries_from_index(
    payload: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Extract normalized raw capability entry dicts from a skills mesh index payload."""
    raw_items: list[Any] = []
    if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, bytearray)):
        raw_items = list(payload)
    elif isinstance(payload, Mapping):
        for container_key in ("capabilities", "skills", "nodes", "entries"):
            candidate = payload.get(container_key)
            if isinstance(candidate, Mapping):
                for key, val in candidate.items():
                    if isinstance(val, Mapping):
                        merged = dict(val)
                        merged.setdefault("name", key)
                        raw_items.append(merged)
                break
            if isinstance(candidate, Sequence) and not isinstance(candidate, (str, bytes, bytearray)):
                raw_items = list(candidate)
                break

    entries: list[dict[str, Any]] = []
    for item in raw_items:
        if isinstance(item, Mapping):
            entries.append(dict(item))
    return entries


def _scan_skill_frontmatter(repo_root: Path) -> list[dict[str, Any]]:
    """Dynamically scan ``skills/*/SKILL.md`` and ``.ops/skills/*/SKILL.md``."""
    by_name: dict[str, dict[str, Any]] = {}
    for rel_dir in _SKILL_DIRS:
        skills_dir = repo_root / rel_dir
        if not skills_dir.is_dir():
            continue
        for child in sorted(skills_dir.iterdir(), key=lambda p: p.name):
            if not child.is_dir():
                continue
            skill_md = child / "SKILL.md"
            if not skill_md.is_file():
                continue
            try:
                text = skill_md.read_text(encoding="utf-8")
            except OSError:
                continue
            meta = _parse_yaml_frontmatter(text)
            name = _as_str(meta.get("name")) or child.name
            if not name:
                continue
            entry = dict(meta)
            entry["name"] = name
            entry.setdefault("source_path", str(skill_md))
            by_name[name] = entry
    return [by_name[k] for k in sorted(by_name.keys())]


def _load_index_file(index_path: Path) -> dict[str, Any] | list[Any] | None:
    if not index_path.is_file():
        return None
    try:
        loaded = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if isinstance(loaded, (dict, list)):
        return loaded
    return None


def _resolve_portal_kind(
    *,
    cli_verb: str,
    mcp_tool: str,
    autonomic_hooks: tuple[str, ...],
    jev_gate_pack: str,
    valid_kinds: frozenset[str],
) -> str:
    """Map capability metadata onto an existing valid ``PORTAL_CATALOG_KINDS`` value."""
    if cli_verb and "cli" in valid_kinds:
        return "cli"
    if jev_gate_pack and not mcp_tool and not autonomic_hooks and "jev_s1" in valid_kinds:
        return "jev_s1"
    if "smartscript" in valid_kinds:
        return "smartscript"
    return sorted(valid_kinds)[0]


def _normalize_portal_id(raw_name: str) -> str:
    cleaned = raw_name.strip()
    if cleaned.startswith("skill:"):
        return cleaned
    return f"skill:{cleaned}"


def _entry_to_portal_kwargs(
    entry: Mapping[str, Any],
    *,
    valid_kinds: frozenset[str],
) -> dict[str, Any] | None:
    raw_name = _as_str(
        entry.get("name")
        or entry.get("capability_name")
        or entry.get("skill")
        or entry.get("id")
    )
    if not raw_name:
        return None

    portal_id = _normalize_portal_id(raw_name)
    consumes = _as_str_tuple(entry.get("consumes") if "consumes" in entry else entry.get("inputs"))
    produces = _as_str_tuple(entry.get("produces") if "produces" in entry else entry.get("outputs"))
    outputs = produces if produces else ("result",)

    cli_verb = _as_str(entry.get("cli_verb"))
    mcp_tool = _as_str(entry.get("mcp_tool"))
    autonomic_hooks = _as_str_tuple(entry.get("autonomic_hooks"))
    jev_gate_pack = _as_str(entry.get("jev_gate_pack"))

    kind = _resolve_portal_kind(
        cli_verb=cli_verb,
        mcp_tool=mcp_tool,
        autonomic_hooks=autonomic_hooks,
        jev_gate_pack=jev_gate_pack,
        valid_kinds=valid_kinds,
    )

    command = _as_str(entry.get("command"))
    if not command:
        if cli_verb:
            command = cli_verb
        elif mcp_tool:
            command = f"mcp:{mcp_tool}"

    description = _as_str(entry.get("description") or entry.get("summary"))
    if not description:
        description = f"Skill capability: {raw_name}"

    tag_list: list[str] = ["skill", "skills_mesh"]
    tag_list.extend(_as_str_tuple(entry.get("tags")))
    if mcp_tool:
        tag_list.append("mcp")
    if autonomic_hooks:
        tag_list.append("autonomic")
    if jev_gate_pack:
        tag_list.append("jev_gate")
    tags = tuple(dict.fromkeys(tag_list))

    healthy = bool(entry.get("healthy", True))

    return {
        "id": portal_id,
        "kind": kind,
        "inputs": consumes,
        "outputs": outputs,
        "description": description,
        "healthy": healthy,
        "command": command,
        "tags": tags,
    }


def _resolve_raw_entries(
    repo_root: str | Path | None = None,
    *,
    index_path: str | Path | None = None,
    index_data: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if index_data is not None:
        return _extract_entries_from_index(index_data)

    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    candidate_index = Path(index_path).resolve() if index_path is not None else root / DEFAULT_INDEX_RELPATH
    loaded = _load_index_file(candidate_index)
    if loaded is not None:
        return _extract_entries_from_index(loaded)

    return _scan_skill_frontmatter(root)


def project_capability_portals(
    repo_root: str | Path | None = None,
    *,
    index_path: str | Path | None = None,
    index_data: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
) -> list[Any]:
    """Project indexed or scanned skill capabilities into ``PortalNode`` descriptors.

    Imports ``PortalNode`` and ``PORTAL_CATALOG_KINDS`` lazily from
    ``fractalpus.smartscripts.auto_composer`` to avoid circular imports.
    """
    from fractalpus.smartscripts.auto_composer import PORTAL_CATALOG_KINDS, PortalNode

    entries = _resolve_raw_entries(
        repo_root=repo_root,
        index_path=index_path,
        index_data=index_data,
    )

    by_id: dict[str, PortalNode] = {}
    for entry in entries:
        kwargs = _entry_to_portal_kwargs(entry, valid_kinds=PORTAL_CATALOG_KINDS)
        if kwargs is None:
            continue
        node = PortalNode(**kwargs)
        by_id[node.id] = node

    return sorted(by_id.values(), key=lambda node: (node.kind, node.id))


def project_portal_dicts(
    repo_root: str | Path | None = None,
    *,
    index_path: str | Path | None = None,
    index_data: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return JSON-serializable dict representations of projected ``PortalNode`` descriptors."""
    return [
        node.to_dict()
        for node in project_capability_portals(
            repo_root=repo_root,
            index_path=index_path,
            index_data=index_data,
        )
    ]


def _extract_portal_ports(portal: Any) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    if isinstance(portal, Mapping):
        pid = str(portal.get("id") or portal.get("name") or "").strip()
        inputs = _as_str_tuple(portal.get("inputs") if "inputs" in portal else portal.get("consumes"))
        outputs = _as_str_tuple(portal.get("outputs") if "outputs" in portal else portal.get("produces"))
        return pid, inputs, outputs

    pid = str(getattr(portal, "id", "") or getattr(portal, "name", "")).strip()
    inputs = _as_str_tuple(getattr(portal, "inputs", None) or getattr(portal, "consumes", ()))
    outputs = _as_str_tuple(getattr(portal, "outputs", None) or getattr(portal, "produces", ()))
    return pid, inputs, outputs


def discover_skill_portal_edges(portals: Sequence[Any]) -> list[dict[str, Any]]:
    """Discover directed typed edges where ``A.outputs`` intersects ``B.inputs``."""
    extracted = [_extract_portal_ports(p) for p in portals]
    edges: list[dict[str, Any]] = []

    for src_id, _src_in, src_out in extracted:
        if not src_id or not src_out:
            continue
        for dst_id, dst_in, _dst_out in extracted:
            if not dst_id or dst_id == src_id or not dst_in:
                continue
            dst_in_set = set(dst_in)
            shared = tuple(dict.fromkeys(port for port in src_out if port in dst_in_set))
            if shared:
                edges.append(
                    {
                        "source": src_id,
                        "target": dst_id,
                        "port_types": list(shared),
                    }
                )

    edges.sort(key=lambda edge: (edge["source"], edge["target"]))
    return edges


__all__ = [
    "DEFAULT_INDEX_RELPATH",
    "discover_skill_portal_edges",
    "project_capability_portals",
    "project_portal_dicts",
]
