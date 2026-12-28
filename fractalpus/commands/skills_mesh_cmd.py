"""Self-registering cellular CLI command: ``fractalpus skills-mesh``.

Subcommands:
- ``fractalpus skills-mesh list [--hook <name>] [--rebuild] [--repo-root <path>] [--json]``
- ``fractalpus skills-mesh route --query <text> [--hook <name>] [--top-k <n>] [--repo-root <path>] [--json]``
- ``fractalpus skills-mesh graph [--format json|mermaid|text] [--repo-root <path>] [--json]``
- ``fractalpus skills-mesh verify [--strict] [--repo-root <path>] [--json]``
- ``fractalpus skills-mesh doctor [--repo-root <path>] [--json]``

Integrates lazily with sibling ``fractalpus.skills_mesh.*`` modules when present
and degrades gracefully to ``.ops/skills_mesh_index.json`` or direct scanning of
``skills/*/SKILL.md`` and ``.ops/skills/*/SKILL.md`` so the CLI works standalone.
"""

from __future__ import annotations

import argparse
import importlib
import json
import re
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

SKILLS_MESH_INDEX_REL = Path(".ops") / "skills_mesh_index.json"
SIBLING_MODULES: tuple[str, ...] = (
    "manifest_indexer",
    "autonomic_dispatcher",
    "reflex_arbitrator",
    "skill_router",
    "artifact_handoff",
    "recover_intent_bridge",
    "skill_portals",
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-]{1,}")
_FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_\-]*):\s*(.*)$")


def _try_import_sibling(module_name: str) -> Any | None:
    """Lazily import ``fractalpus.skills_mesh.<module_name>`` via explicit imports."""
    try:
        if module_name == "manifest_indexer":
            from fractalpus.skills_mesh import manifest_indexer

            return manifest_indexer
        if module_name == "autonomic_dispatcher":
            from fractalpus.skills_mesh import autonomic_dispatcher

            return autonomic_dispatcher
        if module_name == "reflex_arbitrator":
            from fractalpus.skills_mesh import reflex_arbitrator

            return reflex_arbitrator
        if module_name == "skill_router":
            from fractalpus.skills_mesh import skill_router

            return skill_router
        if module_name == "artifact_handoff":
            from fractalpus.skills_mesh import artifact_handoff

            return artifact_handoff
        if module_name == "recover_intent_bridge":
            from fractalpus.skills_mesh import recover_intent_bridge

            return recover_intent_bridge
        if module_name == "skill_portals":
            from fractalpus.skills_mesh import skill_portals

            return skill_portals
        return importlib.import_module(f"fractalpus.skills_mesh.{module_name}")
    except (ImportError, ModuleNotFoundError):
        return None
    except Exception:
        return None


def _strip_quotes(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        return text[1:-1].strip()
    return text


def _parse_inline_list(raw: str) -> list[str]:
    inner = raw.strip()
    if inner.startswith("[") and inner.endswith("]"):
        inner = inner[1:-1].strip()
        if not inner:
            return []
        return [_strip_quotes(part) for part in inner.split(",") if _strip_quotes(part)]
    return []


def _parse_skill_frontmatter(text: str) -> dict[str, Any]:
    """Parse minimal YAML frontmatter from a ``SKILL.md`` file using pure stdlib."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}

    fm_lines = lines[1:end_idx]
    data: dict[str, Any] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        match = _FRONTMATTER_KEY_RE.match(line)
        if not match:
            i += 1
            continue
        key = match.group(1).strip()
        rest = match.group(2).strip()
        if rest in (">-", ">", "|-", "|"):
            fold = rest.startswith(">")
            block_lines: list[str] = []
            i += 1
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if nxt.startswith((" ", "\t")):
                    block_lines.append(nxt.strip())
                    i += 1
                elif not nxt.strip():
                    block_lines.append("")
                    i += 1
                else:
                    break
            joined = " ".join(p for p in block_lines if p) if fold else "\n".join(block_lines).strip()
            data[key] = joined.strip()
            continue
        if rest.startswith("[") and rest.endswith("]"):
            data[key] = _parse_inline_list(rest)
            i += 1
            continue
        if not rest:
            items: list[str] = []
            i += 1
            while i < len(fm_lines):
                nxt = fm_lines[i]
                nxt_stripped = nxt.strip()
                if not nxt_stripped:
                    i += 1
                    continue
                if nxt.startswith((" ", "\t")) and nxt_stripped.startswith("- "):
                    items.append(_strip_quotes(nxt_stripped[2:]))
                    i += 1
                    continue
                if nxt_stripped.startswith("- ") and not _FRONTMATTER_KEY_RE.match(nxt):
                    items.append(_strip_quotes(nxt_stripped[2:]))
                    i += 1
                    continue
                break
            data[key] = items if items else ""
            continue
        data[key] = _strip_quotes(rest)
        i += 1
    return data


def _coerce_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        val = value.strip()
        if not val:
            return []
        if val.startswith("[") and val.endswith("]"):
            return _parse_inline_list(val)
        return [val]
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            text = str(item).strip()
            if text:
                out.append(text)
        return out
    return []


def _to_repo_rel_posix(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _normalize_skill_entry(raw: dict[str, Any], *, fallback_name: str = "") -> dict[str, Any]:
    name = str(raw.get("name") or raw.get("skill_id") or raw.get("id") or fallback_name).strip()
    description = str(raw.get("description") or raw.get("summary") or "").strip()
    return {
        "name": name,
        "description": description,
        "path": str(raw.get("path") or raw.get("source_path") or raw.get("skill_md") or "").strip(),
        "autonomic_hooks": _coerce_str_list(raw.get("autonomic_hooks") or raw.get("hooks")),
        "produces": _coerce_str_list(raw.get("produces")),
        "consumes": _coerce_str_list(raw.get("consumes")),
        "triggers": _coerce_str_list(raw.get("triggers")),
        "depends_on": _coerce_str_list(raw.get("depends_on")),
        "cli_verb": str(raw.get("cli_verb") or "").strip() or None,
        "mcp_tool": str(raw.get("mcp_tool") or "").strip() or None,
        "jev_gate_pack": str(raw.get("jev_gate_pack") or "").strip() or None,
    }


def _derive_edges(skills: list[dict[str, Any]]) -> list[dict[str, str]]:
    producers: dict[str, list[str]] = {}
    known_names = {s["name"] for s in skills if s.get("name")}
    for skill in skills:
        sname = skill.get("name", "")
        if not sname:
            continue
        for env in skill.get("produces", []):
            producers.setdefault(env, []).append(sname)

    seen: set[tuple[str, str, str, str]] = set()
    edges: list[dict[str, str]] = []
    for skill in skills:
        target = skill.get("name", "")
        if not target:
            continue
        for env in skill.get("consumes", []):
            for source in producers.get(env, []):
                if source == target:
                    continue
                key = (source, target, "envelope", env)
                if key not in seen:
                    seen.add(key)
                    edges.append({"from": source, "to": target, "kind": "envelope", "envelope": env})
        for dep in skill.get("depends_on", []):
            if dep in known_names and dep != target:
                key = (dep, target, "depends_on", "")
                if key not in seen:
                    seen.add(key)
                    edges.append({"from": dep, "to": target, "kind": "depends_on", "envelope": ""})
    edges.sort(key=lambda e: (e["from"], e["to"], e["kind"], e["envelope"]))
    return edges


def _detect_cycles(skills: list[dict[str, Any]], edges: list[dict[str, str]]) -> list[list[str]]:
    adj: dict[str, list[str]] = {s["name"]: [] for s in skills if s.get("name")}
    for edge in edges:
        src = edge.get("from", "")
        dst = edge.get("to", "")
        if src in adj and dst in adj and dst not in adj[src]:
            adj[src].append(dst)
    for node in adj:
        adj[node].sort()

    cycles: list[list[str]] = []
    seen_sigs: set[tuple[str, ...]] = set()
    state: dict[str, int] = {}
    stack: list[str] = []

    def _dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in adj.get(node, []):
            nxt_state = state.get(nxt, 0)
            if nxt_state == 0:
                _dfs(nxt)
            elif nxt_state == 1 and nxt in stack:
                idx = stack.index(nxt)
                cycle = stack[idx:] + [nxt]
                core = cycle[:-1]
                if core:
                    min_idx = min(range(len(core)), key=lambda j: core[j])
                    sig = tuple(core[min_idx:] + core[:min_idx])
                    if sig not in seen_sigs:
                        seen_sigs.add(sig)
                        cycles.append(cycle)
        stack.pop()
        state[node] = 2

    for node in sorted(adj):
        if state.get(node, 0) == 0:
            _dfs(node)
    return cycles


def _scan_skill_dirs(repo_root: Path) -> list[dict[str, Any]]:
    root = repo_root.resolve()
    candidates: list[Path] = []
    for base in (root / "skills", root / ".ops" / "skills"):
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if child.is_dir():
                skill_md = child / "SKILL.md"
                if skill_md.is_file():
                    candidates.append(skill_md)

    skills: list[dict[str, Any]] = []
    for skill_md in candidates:
        try:
            text = skill_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta = _parse_skill_frontmatter(text)
        fallback_name = skill_md.parent.name
        entry = _normalize_skill_entry(meta, fallback_name=fallback_name)
        if not entry["path"]:
            entry["path"] = _to_repo_rel_posix(skill_md, root)
        skills.append(entry)
    skills.sort(key=lambda s: (s["name"], s["path"]))
    return skills


def _extract_skills_list_from_payload(payload: Any) -> list[dict[str, Any]]:
    raw_skills: Any = None
    if isinstance(payload, dict):
        if isinstance(payload.get("skills"), list):
            raw_skills = payload["skills"]
        elif isinstance(payload.get("skills"), dict):
            raw_skills = [
                {"name": k, **v} if isinstance(v, dict) else {"name": k}
                for k, v in payload["skills"].items()
            ]
        elif isinstance(payload.get("nodes"), list):
            raw_skills = payload["nodes"]
        elif isinstance(payload.get("capabilities"), list):
            raw_skills = payload["capabilities"]
    elif isinstance(payload, list):
        raw_skills = payload

    if not isinstance(raw_skills, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_skills:
        if isinstance(item, dict):
            out.append(_normalize_skill_entry(item))
    out.sort(key=lambda s: (s["name"], s["path"]))
    return out


def _normalize_edges_from_payload(
    raw_edges: Any,
    skills: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Normalize either ``{from, to, kind, envelope}`` or ``{from_capability, to_capability, artifact_type}`` edges."""
    if not isinstance(raw_edges, list):
        return _derive_edges(skills)
    normalized: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for edge in raw_edges:
        if not isinstance(edge, dict):
            continue
        src = str(edge.get("from") or edge.get("from_capability") or "").strip()
        dst = str(edge.get("to") or edge.get("to_capability") or "").strip()
        if not src or not dst:
            continue
        env = str(edge.get("envelope") or edge.get("artifact_type") or "").strip()
        kind = str(edge.get("kind") or ("envelope" if env else "depends_on")).strip()
        key = (src, dst, kind, env)
        if key not in seen:
            seen.add(key)
            normalized.append({"from": src, "to": dst, "kind": kind, "envelope": env})
    for dep_edge in _derive_edges(skills):
        key = (dep_edge["from"], dep_edge["to"], dep_edge["kind"], dep_edge["envelope"])
        if key not in seen:
            seen.add(key)
            normalized.append(dep_edge)
    normalized.sort(key=lambda e: (e["from"], e["to"], e["kind"], e["envelope"]))
    return normalized


def _try_load_via_manifest_indexer(
    repo_root: Path,
    *,
    index_path: Path | None = None,
    rebuild: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], str] | None:
    mod = _try_import_sibling("manifest_indexer")
    if mod is None:
        return None

    # Support legacy/test-injected load_skills_index hooks first when present.
    legacy_fn_names = (
        ("build_skills_index", "build_index", "index_skills")
        if rebuild
        else ("load_skills_index", "load_index", "read_skills_index", "build_skills_index", "index_skills")
    )
    for fn_name in legacy_fn_names:
        fn = getattr(mod, fn_name, None)
        if not callable(fn):
            continue
        payload: Any = None
        for call_args, call_kwargs in (
            ((), {"repo_root": repo_root, "index_path": index_path}),
            ((), {"repo_root": repo_root}),
            ((repo_root,), {}),
            ((), {}),
        ):
            try:
                payload = fn(*call_args, **call_kwargs)
                break
            except TypeError:
                continue
            except Exception:
                payload = None
                break
        if payload is None:
            continue
        skills = _extract_skills_list_from_payload(payload)
        raw_edges = payload.get("edges") if isinstance(payload, dict) else None
        edges = _normalize_edges_from_payload(raw_edges, skills)
        return skills, edges, f"manifest_indexer.{fn_name}"

    # Native manifest_indexer API: load_skills_mesh_index / build_skills_mesh_index.
    if not rebuild:
        load_fn = getattr(mod, "load_skills_mesh_index", None)
        if callable(load_fn):
            try:
                payload = load_fn(repo_root, index_path=index_path)
            except Exception:
                payload = None
            if isinstance(payload, dict):
                skills = _extract_skills_list_from_payload(payload)
                edges = _normalize_edges_from_payload(payload.get("edges"), skills)
                return skills, edges, "index_file"

    build_fn = getattr(mod, "build_skills_mesh_index", None)
    if callable(build_fn):
        try:
            payload = build_fn(repo_root)
        except Exception:
            payload = None
        if isinstance(payload, dict):
            skills = _extract_skills_list_from_payload(payload)
            if skills or rebuild:
                edges = _normalize_edges_from_payload(payload.get("edges"), skills)
                return skills, edges, "manifest_indexer.build_skills_mesh_index"
    return None


def _load_mesh(
    repo_root: Path,
    *,
    index_path: Path | None = None,
    rebuild: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], str, list[str]]:
    root = repo_root.resolve()
    load_errors: list[str] = []

    sibling_res = _try_load_via_manifest_indexer(root, index_path=index_path, rebuild=rebuild)
    if sibling_res is not None:
        skills, edges, source = sibling_res
        return skills, edges, source, load_errors

    resolved_index = index_path.resolve() if index_path is not None else (root / SKILLS_MESH_INDEX_REL)
    if not rebuild and resolved_index.is_file():
        try:
            payload = json.loads(resolved_index.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                skills = _extract_skills_list_from_payload(payload)
                raw_edges = payload.get("edges")
                edges = raw_edges if isinstance(raw_edges, list) else _derive_edges(skills)
                return skills, edges, "index_file", load_errors
            load_errors.append(f"Index file '{_to_repo_rel_posix(resolved_index, root)}' is not a JSON object.")
        except (OSError, json.JSONDecodeError) as exc:
            load_errors.append(f"Failed to read index file '{_to_repo_rel_posix(resolved_index, root)}': {exc}")

    skills = _scan_skill_dirs(root)
    edges = _derive_edges(skills)
    return skills, edges, "fallback_scan", load_errors


def _tokenize(text: str) -> set[str]:
    return {tok.lower() for tok in _TOKEN_RE.findall(text or "")}


def _try_route_via_sibling(
    repo_root: Path,
    *,
    query: str,
    hook: str,
    top_k: int,
    skills: list[dict[str, Any]],
) -> dict[str, Any] | None:
    mod = _try_import_sibling("skill_router")
    if mod is None:
        return None
    for fn_name in ("route_skill", "route_intent", "select_next_skill", "route"):
        fn = getattr(mod, fn_name, None)
        if not callable(fn):
            continue
        for call_args, call_kwargs in (
            ((), {"query": query, "hook": hook, "top_k": top_k, "skills": skills, "repo_root": repo_root}),
            ((), {"query": query, "skills": skills, "top_k": top_k}),
            ((query,), {"top_k": top_k}),
            ((query,), {}),
        ):
            try:
                res = fn(*call_args, **call_kwargs)
                if isinstance(res, dict):
                    return {"source": f"skill_router.{fn_name}", "result": res}
            except TypeError:
                continue
            except Exception:
                return None

    route_next_fn = getattr(mod, "route_next_skill", None)
    if callable(route_next_fn):
        try:
            q_tokens = sorted(_tokenize(query))
            graph_nodes = [
                {
                    "name": s["name"],
                    "description": s.get("description", ""),
                    "produces": s.get("produces", []),
                    "consumes": s.get("consumes", []),
                    "autonomic_hooks": s.get("autonomic_hooks", []),
                    "signals": sorted(
                        set(s.get("triggers", []))
                        | _tokenize(s["name"])
                        | _tokenize(" ".join(s.get("triggers", [])))
                        | _tokenize(s.get("description", ""))
                    ),
                }
                for s in skills
                if s.get("name")
            ]
            receipt = route_next_fn(
                graph={"nodes": graph_nodes, "edges": []},
                repo_root=repo_root,
                hook_event=hook or None,
                repo_signals=q_tokens,
                enable_jev=False,
                emit_receipt=False,
            )
            raw_cands = getattr(receipt, "candidates", []) or []
            candidates = [
                {
                    "name": str(c.get("skill") or ""),
                    "score": round(float(c.get("final_score", c.get("s0_score", 0.0))), 4),
                    "reasons": [str(c.get("reason") or "skill_router_s0")],
                }
                for c in raw_cands[:top_k]
                if isinstance(c, dict) and c.get("skill")
            ]
            selected = getattr(receipt, "selected_skill", None)
            if selected or candidates:
                return {
                    "source": "skill_router.route_next_skill",
                    "result": {
                        "selected": selected,
                        "candidates": candidates,
                        "tie_breaker_source": getattr(receipt, "tie_breaker_source", None),
                    },
                }
        except Exception:
            return None
    return None


def run_list(
    repo_root: Path,
    *,
    hook: str = "",
    index_path: Path | None = None,
    rebuild: bool = False,
) -> dict[str, Any]:
    """List dynamically discovered skills in the mesh."""
    root = Path(repo_root).resolve()
    skills, _edges, source, load_errors = _load_mesh(root, index_path=index_path, rebuild=rebuild)
    hook_filter = hook.strip()
    if hook_filter:
        skills = [s for s in skills if hook_filter in s.get("autonomic_hooks", [])]
    return {
        "schema_version": "SkillsMeshListV1",
        "repo_root": str(root),
        "source": source,
        "hook_filter": hook_filter or None,
        "count": len(skills),
        "skills": skills,
        "warnings": load_errors,
    }


def run_route(
    repo_root: Path,
    *,
    query: str,
    hook: str = "",
    top_k: int = 5,
    index_path: Path | None = None,
) -> dict[str, Any]:
    """Route a natural-language query or lifecycle hook to candidate skills."""
    root = Path(repo_root).resolve()
    cleaned_query = (query or "").strip()
    if not cleaned_query:
        raise ValueError("Routing query must be non-empty.")
    if top_k < 1:
        raise ValueError("'top_k' must be >= 1.")

    skills, _edges, mesh_source, load_errors = _load_mesh(root, index_path=index_path)
    hook_filter = hook.strip()
    pool = [s for s in skills if hook_filter in s.get("autonomic_hooks", [])] if hook_filter else skills

    sibling_route = _try_route_via_sibling(
        root,
        query=cleaned_query,
        hook=hook_filter,
        top_k=top_k,
        skills=pool,
    )
    if sibling_route is not None:
        raw_res = sibling_route["result"]
        candidates = raw_res.get("candidates") if isinstance(raw_res.get("candidates"), list) else []
        selected = raw_res.get("selected") or (candidates[0]["name"] if candidates and isinstance(candidates[0], dict) else None)
        return {
            "schema_version": "SkillsMeshRouteV1",
            "repo_root": str(root),
            "source": sibling_route["source"],
            "mesh_source": mesh_source,
            "query": cleaned_query,
            "hook": hook_filter or None,
            "selected": selected,
            "candidates": candidates[:top_k],
            "warnings": load_errors,
        }

    q_tokens = _tokenize(cleaned_query)
    q_lower = cleaned_query.lower()
    scored: list[dict[str, Any]] = []
    for skill in pool:
        name = skill.get("name", "")
        name_tokens = _tokenize(name)
        desc_tokens = _tokenize(skill.get("description", ""))
        trig_tokens = _tokenize(" ".join(skill.get("triggers", [])))
        hook_tokens = _tokenize(" ".join(skill.get("autonomic_hooks", [])))
        env_tokens = _tokenize(" ".join(skill.get("produces", []) + skill.get("consumes", [])))

        score = 0.0
        reasons: list[str] = []
        matched: set[str] = set()

        if name and name.lower() in q_lower:
            score += 4.0
            reasons.append(f"name_match:{name}")
        name_overlap = q_tokens & name_tokens
        if name_overlap:
            score += 2.5 * len(name_overlap)
            matched.update(name_overlap)
            reasons.append("name_tokens")
        trig_overlap = q_tokens & trig_tokens
        if trig_overlap:
            score += 2.0 * len(trig_overlap)
            matched.update(trig_overlap)
            reasons.append("trigger_tokens")
        env_overlap = q_tokens & env_tokens
        if env_overlap:
            score += 1.5 * len(env_overlap)
            matched.update(env_overlap)
            reasons.append("envelope_tokens")
        desc_overlap = q_tokens & desc_tokens
        if desc_overlap:
            score += 1.0 * len(desc_overlap)
            matched.update(desc_overlap)
            reasons.append("description_tokens")
        hook_overlap = q_tokens & hook_tokens
        if hook_overlap:
            score += 1.2 * len(hook_overlap)
            matched.update(hook_overlap)
            reasons.append("hook_tokens")

        if score > 0:
            scored.append(
                {
                    "name": name,
                    "path": skill.get("path", ""),
                    "score": round(score, 4),
                    "matched_tokens": sorted(matched),
                    "reasons": reasons,
                }
            )

    scored.sort(key=lambda item: (-item["score"], item["name"]))
    top = scored[:top_k]
    return {
        "schema_version": "SkillsMeshRouteV1",
        "repo_root": str(root),
        "source": "fallback_lexical_router",
        "mesh_source": mesh_source,
        "query": cleaned_query,
        "hook": hook_filter or None,
        "selected": top[0]["name"] if top else None,
        "candidates": top,
        "warnings": load_errors,
    }


def _render_graph_mermaid(nodes: list[dict[str, Any]], edges: list[dict[str, str]]) -> str:
    lines = ["flowchart LR"]
    for node in nodes:
        nid = re.sub(r"[^A-Za-z0-9_]", "_", node["name"])
        lines.append(f'    {nid}["{node["name"]}"]')
    for edge in edges:
        src = re.sub(r"[^A-Za-z0-9_]", "_", edge["from"])
        dst = re.sub(r"[^A-Za-z0-9_]", "_", edge["to"])
        label = edge.get("envelope") or edge.get("kind") or ""
        if label:
            lines.append(f'    {src} -->|"{label}"| {dst}')
        else:
            lines.append(f"    {src} --> {dst}")
    return "\n".join(lines)


def run_graph(
    repo_root: Path,
    *,
    index_path: Path | None = None,
    format_name: str = "json",
) -> dict[str, Any]:
    """Build the produces/consumes and depends_on capability graph."""
    root = Path(repo_root).resolve()
    skills, edges, source, load_errors = _load_mesh(root, index_path=index_path)
    cycles = _detect_cycles(skills, edges)
    nodes = [
        {
            "name": s["name"],
            "autonomic_hooks": s.get("autonomic_hooks", []),
            "produces": s.get("produces", []),
            "consumes": s.get("consumes", []),
            "depends_on": s.get("depends_on", []),
        }
        for s in skills
        if s.get("name")
    ]
    connected = {e["from"] for e in edges} | {e["to"] for e in edges}
    portals_data: list[dict[str, Any]] = []
    portal_edges: list[dict[str, Any]] = []
    portal_mod = _try_import_sibling("skill_portals")
    if portal_mod is not None:
        proj_fn = getattr(portal_mod, "project_capability_portals", None)
        edge_fn = getattr(portal_mod, "discover_skill_portal_edges", None)
        if callable(proj_fn):
            try:
                portals = proj_fn(repo_root=root, index_path=index_path)
                portals_data = [
                    p.to_dict() if hasattr(p, "to_dict") else dict(p)
                    for p in portals
                ]
                if callable(edge_fn):
                    portal_edges = edge_fn(portals)
            except Exception as exc:
                load_errors.append(f"skill_portals projection error: {exc}")

    payload: dict[str, Any] = {
        "schema_version": "SkillsMeshGraphV1",
        "repo_root": str(root),
        "source": source,
        "format": format_name,
        "node_count": len(nodes),
        "edge_count": len(edges),
        "isolated_count": sum(1 for n in nodes if n["name"] not in connected),
        "nodes": nodes,
        "edges": edges,
        "cycles": cycles,
        "portal_count": len(portals_data),
        "portals": portals_data,
        "portal_edges": portal_edges,
        "warnings": load_errors,
    }
    if format_name == "mermaid":
        payload["mermaid"] = _render_graph_mermaid(nodes, edges)
    return payload


def run_verify(
    repo_root: Path,
    *,
    index_path: Path | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Validate skill mesh structure, duplicate names, metadata, and cycles."""
    root = Path(repo_root).resolve()
    skills, edges, source, load_errors = _load_mesh(root, index_path=index_path)
    errors: list[str] = []
    warnings: list[str] = list(load_errors)

    seen_names: dict[str, int] = {}
    all_produced: set[str] = set()
    all_consumed: set[str] = set()

    # Check declared lifecycle hooks, CLI verbs, MCP tools, and indexer diagnostics.
    known_boundaries: set[str] = set()
    disp_mod = _try_import_sibling("autonomic_dispatcher")
    if disp_mod is not None:
        raw_boundaries = getattr(disp_mod, "LIFECYCLE_BOUNDARIES", None)
        if raw_boundaries is not None:
            known_boundaries = {str(b).casefold() for b in raw_boundaries}

    idx_mod = _try_import_sibling("manifest_indexer")
    if idx_mod is not None and callable(getattr(idx_mod, "build_skills_mesh_index", None)):
        try:
            idx_payload = idx_mod.build_skills_mesh_index(root)
            for diag in (idx_payload.get("diagnostics") or []) if isinstance(idx_payload, dict) else []:
                if isinstance(diag, dict) and diag.get("error"):
                    msg = f"Manifest diagnostic ({diag.get('source_path') or '<unknown>'}): {diag['error']}"
                    if strict:
                        errors.append(msg)
                    else:
                        warnings.append(msg)
        except Exception as exc:
            warnings.append(f"Failed to inspect manifest diagnostics: {exc}")

    known_mcp_tools: set[str] | None = None
    try:
        from fractalpus.mcp_server.tools import list_tools as _list_mcp_tools

        known_mcp_tools = {str(t.get("name") or "") for t in _list_mcp_tools()}
    except Exception:
        known_mcp_tools = None

    get_cmd_spec: Any | None = None
    try:
        from fractalpus.commands import get_command_spec as _get_cmd_spec

        get_cmd_spec = _get_cmd_spec
    except Exception:
        get_cmd_spec = None

    for skill in skills:
        name = skill.get("name", "").strip()
        if not name:
            errors.append(f"Skill entry missing required 'name': {skill.get('path') or '<unknown>'}")
            continue
        seen_names[name] = seen_names.get(name, 0) + 1
        if not skill.get("description"):
            warnings.append(f"Skill '{name}' has empty description.")
        if known_boundaries:
            for hook in skill.get("autonomic_hooks", []):
                if str(hook).casefold() not in known_boundaries:
                    msg = f"Skill '{name}' declares unknown autonomic_hook '{hook}'."
                    if strict:
                        errors.append(msg)
                    else:
                        warnings.append(msg)
        cli_verb = skill.get("cli_verb")
        if cli_verb and callable(get_cmd_spec):
            parts = str(cli_verb).strip().split()
            cmd_name = parts[1] if len(parts) >= 2 and parts[0] == "fractalpus" else parts[0]
            if get_cmd_spec(cmd_name) is None:
                msg = f"Skill '{name}' declares missing cli_verb command '{cmd_name}'."
                if strict:
                    errors.append(msg)
                else:
                    warnings.append(msg)
        mcp_tool = skill.get("mcp_tool")
        if mcp_tool and known_mcp_tools is not None and mcp_tool not in known_mcp_tools:
            msg = f"Skill '{name}' declares unregistered mcp_tool '{mcp_tool}'."
            if strict:
                errors.append(msg)
            else:
                warnings.append(msg)
        all_produced.update(skill.get("produces", []))
        all_consumed.update(skill.get("consumes", []))

    for name, count in sorted(seen_names.items()):
        if count > 1:
            errors.append(f"Duplicate skill name '{name}' appears {count} times.")

    unproduced = sorted(all_consumed - all_produced)
    for env in unproduced:
        warnings.append(f"Envelope '{env}' is consumed but not produced by any discovered skill.")

    cycles = _detect_cycles(skills, edges)
    for cycle in cycles:
        msg = f"Cycle detected: {' -> '.join(cycle)}"
        if strict:
            errors.append(msg)
        else:
            warnings.append(msg)

    sibling_checks: dict[str, dict[str, Any]] = {}
    for mod_name in ("manifest_indexer", "artifact_handoff", "reflex_arbitrator", "autonomic_dispatcher"):
        mod = _try_import_sibling(mod_name)
        info: dict[str, Any] = {"available": mod is not None}
        if mod is not None and mod_name == "artifact_handoff":
            list_schemas = getattr(mod, "list_envelope_schemas", None)
            if callable(list_schemas):
                try:
                    info["registered_schemas"] = len(list_schemas())
                except Exception as exc:
                    info["error"] = str(exc)
        if mod is not None and mod_name == "reflex_arbitrator":
            arb_cls = getattr(mod, "ReflexArbitrator", None)
            cand_cls = getattr(mod, "ReflexCandidate", None)
            if callable(arb_cls) and callable(cand_cls):
                try:
                    arb = arb_cls()
                    candidates = [
                        cand_cls(
                            root="verify",
                            capability_name=s["name"],
                            envelope_id=f"verify:{s['name']}",
                            event_surface="verify",
                            payload={"name": s["name"]},
                        )
                        for s in skills
                        if s.get("name")
                    ]
                    res = arb.arbitrate(candidates)
                    info["accepted_count"] = len(res.accepted)
                    info["suppressed_count"] = len(res.suppressed)
                except Exception as exc:
                    info["error"] = str(exc)
        if mod is not None and mod_name == "autonomic_dispatcher":
            boundaries = getattr(mod, "LIFECYCLE_BOUNDARIES", None)
            if boundaries is not None:
                info["boundary_count"] = len(boundaries)
        sibling_checks[mod_name] = info

    if strict and warnings:
        ok = len(errors) == 0 and len(warnings) == 0
    else:
        ok = len(errors) == 0

    return {
        "schema_version": "SkillsMeshVerifyV1",
        "repo_root": str(root),
        "source": source,
        "strict": strict,
        "ok": ok,
        "skill_count": len(skills),
        "edge_count": len(edges),
        "errors": errors,
        "warnings": warnings,
        "cycles": cycles,
        "sibling_checks": sibling_checks,
    }


def run_doctor(
    repo_root: Path,
    *,
    index_path: Path | None = None,
) -> dict[str, Any]:
    """Report health of the skills mesh index, directories, and sibling modules."""
    root = Path(repo_root).resolve()
    resolved_index = index_path.resolve() if index_path is not None else (root / SKILLS_MESH_INDEX_REL)
    index_exists = resolved_index.is_file()
    index_valid = False
    index_error: str | None = None
    if index_exists:
        try:
            parsed = json.loads(resolved_index.read_text(encoding="utf-8"))
            index_valid = isinstance(parsed, dict)
            if not index_valid:
                index_error = "Index JSON root is not an object."
        except (OSError, json.JSONDecodeError) as exc:
            index_error = str(exc)

    skills_dirs = [
        _to_repo_rel_posix(d, root)
        for d in (root / "skills", root / ".ops" / "skills")
        if d.is_dir()
    ]
    sibling_modules: dict[str, bool] = {
        name: (_try_import_sibling(name) is not None) for name in SIBLING_MODULES
    }
    skills, edges, source, load_errors = _load_mesh(root, index_path=index_path)

    repo_signals_summary: dict[str, Any] | None = None
    bridge_mod = _try_import_sibling("recover_intent_bridge")
    if bridge_mod is not None:
        detect_fn = getattr(bridge_mod, "detect_repo_signals", None)
        if callable(detect_fn):
            try:
                sig_report = detect_fn(root, probe_git=False)
                repo_signals_summary = (
                    sig_report.to_dict() if hasattr(sig_report, "to_dict") else {"repo_kind": getattr(sig_report, "repo_kind", None)}
                )
            except Exception as exc:
                load_errors.append(f"recover_intent_bridge signal probe error: {exc}")

    portal_count = 0
    portal_mod = _try_import_sibling("skill_portals")
    if portal_mod is not None:
        proj_fn = getattr(portal_mod, "project_capability_portals", None)
        if callable(proj_fn):
            try:
                portal_count = len(proj_fn(repo_root=root, index_path=index_path))
            except Exception as exc:
                load_errors.append(f"skill_portals projection error: {exc}")

    missing_siblings = [name for name, ok in sibling_modules.items() if not ok]
    recommendations: list[str] = []
    if not index_exists:
        recommendations.append("Build .ops/skills_mesh_index.json via manifest_indexer once #3493 lands.")
    if missing_siblings:
        recommendations.append(
            f"Operating with fallback mode; sibling modules not yet importable: {', '.join(missing_siblings)}."
        )
    if not skills_dirs and not index_valid:
        recommendations.append("No skills/ directory or valid index file found under repo_root.")

    if not skills and not index_valid:
        status = "error"
    elif not missing_siblings and index_valid:
        status = "healthy"
    else:
        status = "degraded"

    return {
        "schema_version": "SkillsMeshDoctorV1",
        "repo_root": str(root),
        "status": status,
        "source": source,
        "index_file": {
            "path": _to_repo_rel_posix(resolved_index, root),
            "exists": index_exists,
            "valid": index_valid,
            "error": index_error,
        },
        "skills_dirs": skills_dirs,
        "skill_count": len(skills),
        "edge_count": len(edges),
        "portal_count": portal_count,
        "repo_signals": repo_signals_summary,
        "sibling_modules": sibling_modules,
        "warnings": load_errors,
        "recommendations": recommendations,
    }


def _emit(payload: dict[str, Any], *, as_json: bool, text_lines: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for line in text_lines:
            print(line)


def _resolve_optional_index_path(args: argparse.Namespace) -> Path | None:
    raw = getattr(args, "index_path", None)
    return Path(raw).resolve() if raw else None


def _cmd_list(args: argparse.Namespace) -> int:
    root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    payload = run_list(
        root,
        hook=str(getattr(args, "hook", "") or ""),
        index_path=_resolve_optional_index_path(args),
        rebuild=bool(getattr(args, "rebuild", False)),
    )
    lines = [f"Skills mesh ({payload['count']} skills, source={payload['source']})"]
    for s in payload["skills"]:
        hooks = ",".join(s.get("autonomic_hooks", [])) or "-"
        lines.append(f"  {s['name']:24s} hooks={hooks} path={s.get('path', '')}")
    _emit(payload, as_json=bool(args.json), text_lines=lines)
    return 0


def _cmd_route(args: argparse.Namespace) -> int:
    root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    query = str(getattr(args, "query", "") or "").strip()
    if not query:
        err = {"status": "error", "error": "Routing query must be non-empty."}
        _emit(err, as_json=bool(args.json), text_lines=["ERROR: Routing query must be non-empty."])
        return 2
    payload = run_route(
        root,
        query=query,
        hook=str(getattr(args, "hook", "") or ""),
        top_k=int(getattr(args, "top_k", 5)),
        index_path=_resolve_optional_index_path(args),
    )
    lines = [
        f"Route query='{payload['query']}' -> selected={payload['selected']} (source={payload['source']})"
    ]
    for cand in payload["candidates"]:
        lines.append(f"  {cand['name']:24s} score={cand['score']} reasons={','.join(cand.get('reasons', []))}")
    _emit(payload, as_json=bool(args.json), text_lines=lines)
    return 0


def _cmd_graph(args: argparse.Namespace) -> int:
    root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    fmt = str(getattr(args, "format", "json") or "json")
    payload = run_graph(root, index_path=_resolve_optional_index_path(args), format_name=fmt)
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif fmt == "mermaid":
        print(payload.get("mermaid", ""))
    else:
        lines = [
            f"Skills mesh graph: {payload['node_count']} nodes, {payload['edge_count']} edges, "
            f"{len(payload['cycles'])} cycles (source={payload['source']})"
        ]
        for edge in payload["edges"]:
            env = f" [{edge['envelope']}]" if edge.get("envelope") else ""
            lines.append(f"  {edge['from']} -> {edge['to']} ({edge['kind']}{env})")
        for line in lines:
            print(line)
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    payload = run_verify(
        root,
        index_path=_resolve_optional_index_path(args),
        strict=bool(getattr(args, "strict", False)),
    )
    status = "OK" if payload["ok"] else "FAILED"
    lines = [
        f"Skills mesh verify: {status} ({payload['skill_count']} skills, "
        f"{len(payload['errors'])} errors, {len(payload['warnings'])} warnings)"
    ]
    for err in payload["errors"]:
        lines.append(f"  ERROR: {err}")
    for warn in payload["warnings"]:
        lines.append(f"  WARN: {warn}")
    _emit(payload, as_json=bool(args.json), text_lines=lines)
    return 0 if payload["ok"] else 2


def _cmd_doctor(args: argparse.Namespace) -> int:
    root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    payload = run_doctor(root, index_path=_resolve_optional_index_path(args))
    lines = [
        f"Skills mesh doctor: status={payload['status']} skills={payload['skill_count']} "
        f"edges={payload['edge_count']} source={payload['source']}"
    ]
    for mod, avail in sorted(payload["sibling_modules"].items()):
        lines.append(f"  sibling.{mod}: {'available' if avail else 'absent (fallback)'}")
    for rec in payload["recommendations"]:
        lines.append(f"  NOTE: {rec}")
    _emit(payload, as_json=bool(args.json), text_lines=lines)
    return 0 if payload["status"] != "error" else 2


def cmd_skills_mesh(args: argparse.Namespace) -> int:
    handler = getattr(args, "skills_mesh_handler", None)
    if callable(handler):
        return int(handler(args))
    return 1


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo-root", default=None, help="Repository root path.")
    parser.add_argument("--index-path", default=None, help="Optional override path for skills_mesh_index.json.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_mesh = subparsers.add_parser(
        "skills-mesh",
        help="Unified autonomic Skills Reflex Mesh: list, route, graph, verify, doctor.",
    )
    sub = p_mesh.add_subparsers(dest="skills_mesh_subcommand", required=True)

    p_list = sub.add_parser("list", help="List dynamically discovered skills in the mesh.")
    p_list.add_argument("--hook", default="", help="Optional autonomic_hooks filter.")
    p_list.add_argument("--rebuild", action="store_true", help="Rebuild index via manifest_indexer or scan.")
    _add_common_flags(p_list)
    p_list.set_defaults(skills_mesh_handler=_cmd_list, func=cmd_skills_mesh)

    p_route = sub.add_parser("route", help="Route a query or hook to candidate skills.")
    p_route.add_argument("--query", required=True, help="Natural-language routing query.")
    p_route.add_argument("--hook", default="", help="Optional autonomic_hooks filter.")
    p_route.add_argument("--top-k", type=int, default=5, help="Maximum candidates to return.")
    _add_common_flags(p_route)
    p_route.set_defaults(skills_mesh_handler=_cmd_route, func=cmd_skills_mesh)

    p_graph = sub.add_parser("graph", help="Render capability produces/consumes dependency graph.")
    p_graph.add_argument(
        "--format",
        choices=("json", "mermaid", "text"),
        default="json",
        help="Output graph format.",
    )
    _add_common_flags(p_graph)
    p_graph.set_defaults(skills_mesh_handler=_cmd_graph, func=cmd_skills_mesh)

    p_verify = sub.add_parser("verify", help="Validate skill mesh metadata, duplicates, and cycles.")
    p_verify.add_argument("--strict", action="store_true", help="Treat warnings and cycles as errors.")
    _add_common_flags(p_verify)
    p_verify.set_defaults(skills_mesh_handler=_cmd_verify, func=cmd_skills_mesh)

    p_doctor = sub.add_parser("doctor", help="Diagnose skills mesh index and sibling module status.")
    _add_common_flags(p_doctor)
    p_doctor.set_defaults(skills_mesh_handler=_cmd_doctor, func=cmd_skills_mesh)

    p_mesh.set_defaults(func=cmd_skills_mesh)
    return p_mesh


COMMAND_SPEC = CommandSpec(
    name="skills-mesh",
    help="Unified autonomic Skills Reflex Mesh (list | route | graph | verify | doctor).",
    register_parser=register_parser,
    handler=cmd_skills_mesh,
    group="skills_mesh",
)

__all__ = [
    "COMMAND_SPEC",
    "SIBLING_MODULES",
    "SKILLS_MESH_INDEX_REL",
    "cmd_skills_mesh",
    "register_parser",
    "run_doctor",
    "run_graph",
    "run_list",
    "run_route",
    "run_verify",
]
