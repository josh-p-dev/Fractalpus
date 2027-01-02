"""Pure, stateless helper cells extracted from ``fractalpus.capability_discovery``.

HYP-8A #9617 (Epic #9615) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.capability_discovery`` at load time.
- Uses ``datetime.timezone.utc`` (never ``datetime.UTC``).
- Python 3.10+ stdlib only.
- Zero invented concurrency caps.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BRIDGE_START = "<!-- FRACTALPUS:BRIDGE:START -->"
BRIDGE_END = "<!-- FRACTALPUS:BRIDGE:END -->"

HARNESS_BRIDGE_ALIASES: dict[str, str] = {
    "codex": "codex",
    "claude": "claude",
    "claude-code": "claude",
    "cursor": "cursor",
    "generic": "generic",
    "agents": "generic",
}

MANAGED_BRIDGE_BODY = """\
### Fractalpus Cross-Harness Bridge

- **Source of truth:** Read `AGENTS.md` (repo rules) and `.ops/fractalpus.json` (model tiers & topology) before dispatching work.
- **Live state:** Inspect `.ops/CURRENT.md` and `.ops/MISSION.json` (`status == "active"`, matching `scope_repo`, `superseded_by == null`).
- **Topology & Safety:** Use disjoint file ownership, feature branches -> PR -> merge (no force-push, no `--no-verify`, no direct `main` push), and zero secrets or machine-local paths in commits.
- **Verification:** Separate receipts from deductions (`unit_verified` != `live_verified`). Run deterministic tests before marking work done.
- **CLI Entry Points:** `fractalpus doctor`, `fractalpus discover`, `fractalpus models show`, `fractalpus oss-shield`.
"""

PY_SCAN_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".worktrees",
    ".ops",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "target",
    "dist",
    "build",
    ".tox",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
})

PYTHON_MARKER_FILENAMES: tuple[str, ...] = (
    "pyproject.toml",
    "requirements.txt",
    "setup.cfg",
    "setup.py",
)
PYTHON_MARKERS: frozenset[str] = frozenset(PYTHON_MARKER_FILENAMES)
NODE_MARKERS: frozenset[str] = frozenset({
    "package.json",
    "tsconfig.json",
})
NODE_EXTS: tuple[str, ...] = (".ts", ".tsx", ".js", ".mjs")

OPS_GITIGNORE_PATTERNS: frozenset[str] = frozenset({
    ".ops",
    ".ops/",
    "/.ops",
    "/.ops/",
    ".ops/*",
    "/.ops/*",
})

CAPABILITY_CONTEXT_PACKET_MAX_CHARS = 800
UNHEALTHY_CAP_STATUSES: frozenset[str] = frozenset({
    "degraded",
    "disabled",
    "quarantined",
    "retired",
    "unavailable",
    "error",
    "cooling",
    "rollback_disabled",
})

# ---------------------------------------------------------------------------
# General dict / gitignore / cache-key / ledger tail helpers
# ---------------------------------------------------------------------------


def deep_merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` onto a shallow copy of ``base``."""
    merged = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge_dicts(merged[key], val)
        else:
            merged[key] = val
    return merged


def is_ops_gitignored(
    repo_root: Path,
    *,
    read_text_fn: Callable[..., str],
) -> bool:
    """Fast stdlib check (no subprocesses) for whether ``.ops`` is gitignored."""
    gitignore_path = repo_root / ".gitignore"
    try:
        text = read_text_fn(gitignore_path)
    except OSError:
        return False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line in OPS_GITIGNORE_PATTERNS:
            return True
    return False


def action_index_cache_key(
    root: Path,
    task_context: str | dict[str, Any] | None,
    max_hints: int,
    *,
    is_sync_docs: bool,
) -> str:
    """Build a deterministic JSON cache key for ``build_action_time_capability_index``."""
    if isinstance(task_context, dict):
        ctx_key = json.dumps(task_context, sort_keys=True, default=str, separators=(",", ":"))
    elif task_context is None:
        ctx_key = ""
    else:
        ctx_key = str(task_context)
    return json.dumps(
        (
            root.as_posix(),
            ctx_key,
            int(max_hints),
            bool(is_sync_docs),
            os.environ.get("FRACTALPUS_CONFIG", ""),
            os.environ.get("FRACTALPUS_USER_CONFIG", ""),
            os.environ.get("GIT_DIR", ""),
        ),
        separators=(",", ":"),
    )


def parse_ledger_summary_tail(
    ledger_path: Path,
    tail_bytes: int,
    *,
    states: Sequence[str],
    normalize_record_fn: Callable[[Mapping[str, Any]], dict[str, Any]],
) -> dict[str, int]:
    """Count capability ledger states from the trailing ``tail_bytes`` of a JSONL file."""
    summary: dict[str, int] = {state: 0 for state in states}
    file_size = ledger_path.stat().st_size
    with ledger_path.open("rb") as fh:
        if file_size > tail_bytes:
            fh.seek(file_size - tail_bytes)
            fh.readline()  # discard partial first line
        raw_bytes = fh.read()
    for line in raw_bytes.decode("utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        norm = normalize_record_fn(rec)
        state = norm.get("state") or norm.get("stage") or norm.get("status")
        if isinstance(state, str) and state in summary:
            summary[state] += 1
    return summary


# ---------------------------------------------------------------------------
# Environment & repo language scanning helpers
# ---------------------------------------------------------------------------


def scan_repo_languages(
    repo_root: Path,
    *,
    max_depth: int = 3,
    max_entries: int = 2000,
) -> dict[str, bool]:
    """Detect Python, Rust, Node/TS, and Go across bounded nested directories."""
    found = {
        "python": False,
        "rust": False,
        "node_ts": False,
        "go": False,
    }
    queue: deque[tuple[Path, int]] = deque([(repo_root, 0)])
    visited = 0
    while queue and visited < max_entries:
        current, depth = queue.popleft()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    visited += 1
                    if visited > max_entries:
                        return found
                    name = entry.name
                    try:
                        if entry.is_file(follow_symlinks=False):
                            if not found["python"] and (
                                name in PYTHON_MARKERS or name.endswith(".py")
                            ):
                                found["python"] = True
                            if not found["rust"] and (
                                name == "Cargo.toml" or name.endswith(".rs")
                            ):
                                found["rust"] = True
                            if not found["node_ts"] and (
                                name in NODE_MARKERS or name.endswith(NODE_EXTS)
                            ):
                                found["node_ts"] = True
                            if not found["go"] and (
                                name == "go.mod" or name.endswith(".go")
                            ):
                                found["go"] = True
                            if all(found.values()):
                                return found
                        elif (
                            depth < max_depth
                            and name not in PY_SCAN_SKIP_DIRS
                            and entry.is_dir(follow_symlinks=False)
                        ):
                            queue.append((Path(entry.path), depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def workflow_text_blob(
    repo_root: Path,
    workflow_files: list[str],
    *,
    read_text_fn: Callable[..., str],
) -> str:
    """Concatenate lowercase contents of ``.github/workflows/<fname>`` files."""
    parts: list[str] = []
    workflows_dir = repo_root / ".github" / "workflows"
    for fname in workflow_files:
        try:
            parts.append(read_text_fn(workflows_dir / fname))
        except OSError:
            continue
    return "\n".join(parts).lower()


# ---------------------------------------------------------------------------
# Cross-harness managed bridge helpers
# ---------------------------------------------------------------------------


def render_managed_block() -> str:
    """Render the managed cross-harness bridge markdown block."""
    return f"{BRIDGE_START}\n{MANAGED_BRIDGE_BODY.rstrip()}\n{BRIDGE_END}"


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via same-directory temp file, fsync, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def merge_managed_block(existing: str, *, header: str = "") -> str:
    """Insert or replace the managed bridge block while preserving user content."""
    block = render_managed_block()
    if BRIDGE_START in existing and BRIDGE_END in existing:
        start_idx = existing.index(BRIDGE_START)
        end_marker_idx = existing.index(BRIDGE_END)
        if end_marker_idx < start_idx:
            raise ValueError(
                "Inverted bridge markers detected (BRIDGE_END before BRIDGE_START); "
                "refusing to splice file."
            )
        end_idx = end_marker_idx + len(BRIDGE_END)
        updated = existing[:start_idx] + block + existing[end_idx:]
        return updated if updated.endswith("\n") else updated + "\n"
    if existing.strip():
        sep = "\n\n" if not existing.endswith("\n\n") else ""
        return f"{existing.rstrip()}{sep}{block}\n"
    if header:
        return f"{header.rstrip()}\n\n{block}\n"
    return f"{block}\n"


def bridge_target(repo_root: Path, harness: str) -> tuple[Path, str]:
    """Return ``(target_path, file_header)`` for a supported bridge harness."""
    if harness == "codex":
        return repo_root / ".codex" / "instructions.md", "# Codex Instructions (Fractalpus Bridge)"
    if harness == "claude":
        return repo_root / "CLAUDE.md", "# CLAUDE.md (Fractalpus Bridge)"
    if harness == "cursor":
        header = (
            "---\n"
            "description: Fractalpus cross-harness org invariants\n"
            "alwaysApply: true\n"
            "---"
        )
        return repo_root / ".cursor" / "rules" / "fractalpus.mdc", header
    raise ValueError(f"Unsupported bridge harness: {harness}")


def resolve_requested_harnesses(
    repo_root: Path,
    harnesses: list[str] | None,
    *,
    probe_fn: Callable[[Path], dict[str, Any]],
) -> list[str]:
    """Normalize explicit harness list or auto-detect via ``probe_fn``."""
    if harnesses is not None:
        resolved: list[str] = []
        for raw in harnesses:
            key = HARNESS_BRIDGE_ALIASES.get(raw.strip().lower())
            if key and key not in resolved:
                resolved.append(key)
        return resolved or ["generic"]
    probe = probe_fn(repo_root)
    detected = probe.get("detected_harnesses") or []
    auto: list[str] = []
    for name in detected:
        mapped = HARNESS_BRIDGE_ALIASES.get(name)
        if mapped and mapped not in auto:
            auto.append(mapped)
    if "generic" not in auto:
        auto.append("generic")
    if len(auto) == 1:
        return ["codex", "claude", "cursor", "generic"]
    return auto


# ---------------------------------------------------------------------------
# CapabilityContextPacket.v1 assembly
# ---------------------------------------------------------------------------


def assemble_capability_context_packet(
    *,
    smartscripts: Sequence[Mapping[str, Any]],
    capabilities: Mapping[str, bool],
    ranked_capabilities: Sequence[Mapping[str, Any]],
    active_peer_reviewers: Sequence[str],
    has_task_context: bool,
    decision_boundary: str = "",
    radar_pings: Sequence[Mapping[str, Any]] | None = None,
    max_items: int = 6,
    max_chars: int = CAPABILITY_CONTEXT_PACKET_MAX_CHARS,
) -> dict[str, Any]:
    """Emit a compact <=800-char packet of only healthy, applicable capabilities."""
    cap_chars = min(max(1, int(max_chars)), CAPABILITY_CONTEXT_PACKET_MAX_CHARS)
    items: list[dict[str, str]] = []
    excluded_unhealthy = 0
    seen_ids: set[str] = set()

    def _add(cid: str, kind: str, hint: str) -> None:
        key = f"{kind}:{cid}"
        if key in seen_ids or len(items) >= max_items:
            return
        seen_ids.add(key)
        items.append({"id": cid, "kind": kind, "hint": hint})

    for provider in active_peer_reviewers:
        _add(str(provider), "peer", f"peer:{provider}")

    for ping in radar_pings or ():
        st = str(ping.get("status") or "healthy").strip().lower()
        if st in UNHEALTHY_CAP_STATUSES:
            excluded_unhealthy += 1
            continue
        cid = str(ping.get("capability_id") or "").strip()
        cmd = str(ping.get("runnable_command") or "").strip()
        if cid:
            _add(cid, "radar", cmd or cid)

    if has_task_context:
        for rc in ranked_capabilities:
            st = str(rc.get("status") or "").strip().lower()
            if st in UNHEALTHY_CAP_STATUSES:
                excluded_unhealthy += 1
                continue
            if not rc.get("match_reasons"):
                continue
            cid = str(rc.get("capability_id") or "").strip()
            kind = str(rc.get("kind") or "capability").strip()
            if cid:
                _add(cid, kind, f"{kind}:{cid}")
    else:
        for s in smartscripts:
            st = str(s.get("status") or "").strip().lower()
            hs = str(s.get("health_state") or "").strip().lower()
            if (
                s.get("degraded")
                or s.get("rollback_disabled")
                or not s.get("enabled", True)
                or st in UNHEALTHY_CAP_STATUSES
                or hs in UNHEALTHY_CAP_STATUSES
            ):
                excluded_unhealthy += 1
                continue
            sid = str(s.get("skill_id") or "").strip()
            if sid:
                _add(sid, "smartscript", f"smartscript:{sid}")
        for cap_name in sorted(capabilities):
            if not capabilities[cap_name]:
                excluded_unhealthy += 1
                continue
            _add(str(cap_name), "tool", str(cap_name))

    if not items:
        return {
            "schema": "CapabilityContextPacket.v1",
            "decision_boundary": str(decision_boundary or ""),
            "items": [],
            "excluded_unhealthy": excluded_unhealthy,
            "text": "",
            "chars": 0,
        }

    header = f"[CapCtx:{decision_boundary}]" if decision_boundary else "[CapCtx]"
    lines = [header]
    for it in items:
        line = f"- {it['kind']}:{it['id']} -> {it['hint']}"
        if len("\n".join((*lines, line))) > cap_chars:
            break
        lines.append(line)
    text = "\n".join(lines)[:cap_chars]
    return {
        "schema": "CapabilityContextPacket.v1",
        "decision_boundary": str(decision_boundary or ""),
        "items": items[: max(0, len(lines) - 1)],
        "excluded_unhealthy": excluded_unhealthy,
        "text": text,
        "chars": len(text),
    }


# ---------------------------------------------------------------------------
# Surface catalog discovery helpers
# ---------------------------------------------------------------------------


def discover_skills(
    repo_root: Path,
    plugin_root: Path,
    *,
    read_text_fn: Callable[..., str],
    parse_frontmatter_fn: Callable[[str], dict[str, str]],
) -> list[dict[str, str]]:
    """Dynamically discover SKILL.md entries from plugin and repo roots, deduped by name."""
    roots: list[Path] = [plugin_root / "skills"]
    repo_skills = repo_root / "skills"
    try:
        if repo_skills.resolve() != (plugin_root / "skills").resolve():
            roots.append(repo_skills)
    except OSError:
        if repo_skills != plugin_root / "skills":
            roots.append(repo_skills)

    seen_names: set[str] = set()
    skills: list[dict[str, str]] = []
    for skills_dir in roots:
        if not skills_dir.is_dir():
            continue
        try:
            children = sorted(skills_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in children:
            if not child.is_dir():
                continue
            skill_md = child / "SKILL.md"
            if not skill_md.is_file():
                continue
            try:
                content = read_text_fn(skill_md, max_bytes=16384)
            except OSError:
                continue
            meta = parse_frontmatter_fn(content)
            name = (meta.get("name") or child.name).strip()
            if not name or name in seen_names:
                continue
            seen_names.add(name)
            entry: dict[str, str] = {"name": name}
            desc = meta.get("description", "").strip()
            if desc:
                entry["description"] = desc
            skills.append(entry)
    return skills


def discover_smartscripts(ops_dir: Path, plugin_root: Path) -> list[str]:
    """Discover SmartScript pack IDs (basename/stem only, no absolute paths)."""
    candidate_dirs: list[Path] = [ops_dir / "smartscripts", plugin_root / "smartscripts"]
    seen: set[str] = set()
    packs: list[str] = []
    for sdir in candidate_dirs:
        if not sdir.is_dir():
            continue
        try:
            entries = sorted(sdir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name.startswith(".") or name == "__pycache__":
                continue
            pack_id = entry.stem if entry.is_file() else name
            if not pack_id or pack_id in seen:
                continue
            seen.add(pack_id)
            packs.append(pack_id)
    return packs


def extract_prompt_description(
    path: Path,
    *,
    read_text_fn: Callable[..., str],
    parse_frontmatter_fn: Callable[[str], dict[str, str]],
) -> str:
    """Extract a short optional description from a prompt preset file without leaking paths."""
    try:
        raw = read_text_fn(path, max_bytes=4096)
    except OSError:
        return ""
    if path.suffix.lower() == ".json":
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return ""
        if isinstance(data, Mapping):
            desc = data.get("description") or data.get("summary") or ""
            return " ".join(str(desc).split())[:160]
        return ""
    meta = parse_frontmatter_fn(raw)
    if meta.get("description"):
        return meta["description"][:160]
    for line in raw.splitlines():
        s = line.strip()
        if not s or s == "---" or s.startswith("#"):
            continue
        return " ".join(s.split())[:160]
    return ""


def discover_cli_commands(plugin_root: Path, package_dir: Path) -> list[str]:
    """Dynamically discover CLI command names from ``fractalpus/commands/*_cmd.py``."""
    candidates = (
        plugin_root / "fractalpus" / "commands",
        package_dir / "commands",
    )
    seen: set[Path] = set()
    for cmd_dir in candidates:
        try:
            resolved = cmd_dir.resolve()
        except OSError:
            resolved = cmd_dir
        if resolved in seen:
            continue
        seen.add(resolved)
        if not cmd_dir.is_dir():
            continue
        try:
            entries = sorted(cmd_dir.glob("*_cmd.py"), key=lambda p: p.name.lower())
        except OSError:
            continue
        commands: list[str] = []
        for fpath in entries:
            if not fpath.is_file():
                continue
            stem = fpath.stem
            if stem.endswith("_cmd"):
                cmd_name = stem[:-4].replace("_", "-")
                if cmd_name:
                    commands.append(cmd_name)
        if commands:
            return commands
    return []


def summarize_capability_ledger_files(
    ops_json: Path,
    ops_jsonl: Path,
    *,
    read_json_fn: Callable[[Path], dict[str, Any]],
    read_text_fn: Callable[..., str],
) -> dict[str, Any]:
    """Summarize ``capability_ledger.json`` or ``capability_ledger.jsonl`` if present."""
    counts: dict[str, int] = {}
    total_events = 0

    def _record(cap_name: str, inc: int = 1) -> None:
        nonlocal total_events
        key = cap_name.strip()
        if not key:
            return
        counts[key] = counts.get(key, 0) + inc
        total_events += inc

    if ops_json.is_file():
        data = read_json_fn(ops_json)
        if isinstance(data.get("invocations"), Mapping):
            for k, v in data["invocations"].items():
                try:
                    _record(str(k), max(0, int(v)))
                except (TypeError, ValueError):
                    _record(str(k), 1)
        elif isinstance(data.get("capabilities"), Mapping):
            for k, v in data["capabilities"].items():
                try:
                    _record(str(k), max(0, int(v)))
                except (TypeError, ValueError):
                    _record(str(k), 1)
        elif isinstance(data.get("events"), Sequence) and not isinstance(data.get("events"), (str, bytes)):
            for ev in data["events"]:
                if isinstance(ev, Mapping):
                    cap = ev.get("capability") or ev.get("capability_id") or ev.get("id") or ev.get("name")
                    if cap:
                        _record(str(cap), 1)
        elif isinstance(data.get("invoked"), Sequence) and not isinstance(data.get("invoked"), (str, bytes)):
            for cap in data["invoked"]:
                if isinstance(cap, str) and cap.strip():
                    _record(cap, 1)
    elif ops_jsonl.is_file():
        try:
            text = read_text_fn(ops_jsonl, max_bytes=262144)
        except OSError:
            text = ""
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(ev, Mapping):
                cap = ev.get("capability") or ev.get("capability_id") or ev.get("id") or ev.get("name")
                if cap:
                    _record(str(cap), 1)

    return {
        "present": ops_json.is_file() or ops_jsonl.is_file(),
        "total_events": total_events,
        "invoked": sorted(counts.keys()),
        "counts": counts,
    }


# ---------------------------------------------------------------------------
# Token estimation & Dynamic Capability Compass rendering
# ---------------------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    """Conservative token estimate: ``max(len(text.split()), (len(text) + 3) // 4)``."""
    return max(len(text.split()), (len(text) + 3) // 4)


def render_capability_compass_from_catalog(
    catalog: Mapping[str, Any],
    *,
    max_tokens: int = 240,
) -> str:
    """Render a compact Dynamic Capability Compass guaranteed to be strictly <250 tokens."""
    effective_max = min(max(32, int(max_tokens)), 249)
    skills = catalog.get("skills") or []
    presets = catalog.get("prompt_presets") or []
    smartscripts = catalog.get("smartscripts") or []
    cli_commands = catalog.get("cli_commands") or []
    untapped = catalog.get("recommended_untapped") or []
    repo_ctx = catalog.get("repo_context") or {}
    languages = ", ".join(repo_ctx.get("languages") or []) or "general"

    lines: list[str] = [
        f"[CAPABILITY COMPASS] ({languages})",
        "Start here: [guide](slashCommand;guide) | [status](slashCommand;status) | [brainstorm](slashCommand;brainstorm) | [mega-plan](slashCommand;mega-plan) | [megaswarm](slashCommand;megaswarm) | [ship](slashCommand;ship)",
        f"Available: {len(skills)} skills, {len(presets)} presets, {len(smartscripts)} smartscripts, {len(cli_commands)} CLI commands.",
    ]

    if untapped:
        top_untapped = " | ".join(
            str(u["launch_command"]) for u in untapped[:4] if isinstance(u, Mapping) and u.get("launch_command")
        )
        if top_untapped:
            lines.append(f"Try next: {top_untapped}")
    if skills:
        top_skills = ", ".join(str(s["name"]) for s in skills[:6] if isinstance(s, Mapping) and s.get("name"))
        if top_skills:
            lines.append(f"Skills: {top_skills}" + (f" (+{len(skills) - 6} more)" if len(skills) > 6 else ""))
    if presets:
        top_presets = ", ".join(str(p["name"]) for p in presets[:5] if isinstance(p, Mapping) and p.get("name"))
        if top_presets:
            lines.append(f"Presets: {top_presets}" + (f" (+{len(presets) - 5} more)" if len(presets) > 5 else ""))

    out_lines: list[str] = []
    for line in lines:
        candidate = "\n".join((*out_lines, line))
        if estimate_tokens(candidate) <= effective_max:
            out_lines.append(line)
        else:
            break

    result = "\n".join(out_lines) if out_lines else lines[0]
    while result and estimate_tokens(result) > effective_max:
        words = result.split()
        if len(words) <= 1:
            result = result[: max(1, effective_max * 3)]
            break
        result = " ".join(words[:-1])
    return result
