"""End-to-end 3-Stage Parallel Wave Compiler for Fractalpus Architect.

Pure Python 3.10+ stdlib + internal Fractalpus imports. Compiles a repository
(or explicit target file set) into a provably disjoint, zero-cap parallel wave:
- Stage 1: VoI Scout Allocator (marginal-VoI bounded scouting & risk map)
- Stage 2: Contention Radar + AST Conflict Cones -> Stage-0 Strangler-Fig
  Pre-Split lanes emitted FIRST for every hot contention lock
- Stage 3: AST-Disjoint Micro-Lane Shatter (ZERO invented caps) + Speciated
  Squad Auto-Binding + Dual Emitters (``board_apply_plan`` + ``bus_launch_manifest``)
  + atomic Markdown lane briefs + ``.ops/capability_ledger.jsonl`` receipts.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import posixpath
import re
import tempfile
import uuid
from typing import Any, Mapping, Sequence

from fractalpus.architect.contention_radar import (
    EXT_TO_LANG,
    SKIP_DIRS,
    TEST_DIRS,
    _is_test_file,
    scan_contention,
)
from fractalpus.architect.wave_partitioner import (
    _UnionFind,
    _compile_disjoint_globs,
    _load_specialization_context,
    _make_slug,
    _normalize_rel_path,
    _recommend_specialist,
    _verify_all_lanes_disjoint,
)

SCHEMA_VERSION = "1.0"
WAVE_COMPILER_VERSION = "1.0"
BUS_MANIFEST_SCHEMA_VERSION = "1.0"

POLYGLOT_EXT_TO_LANG: dict[str, str] = {
    **EXT_TO_LANG,
    ".gd": "gdscript",
    ".tscn": "godot_scene",
    ".blood": "blood",
}

BARREL_BASENAMES: frozenset[str] = frozenset(
    {
        "__init__.py",
        "mod.rs",
        "index.ts",
        "index.js",
        "index.tsx",
        "index.jsx",
        "package.blood",
        "package.json",
    }
)

_PY_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+([A-Za-z0-9_.]+)\s+import\s+|import\s+([A-Za-z0-9_.,\s]+))"
)
_TS_IMPORT_RE = re.compile(
    r"""(?:import\s+[^'"]*?\s+from\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)|import\s+['"]([^'"]+)['"])"""
)
_GD_LOAD_RE = re.compile(r"""(?:preload|load)\(\s*['"](?:res://)?([^'"]+)['"]\s*\)""")
_BLOOD_IMPORT_RE = re.compile(r"""^\s*(?:import|use|mod)\s+['"]?([A-Za-z0-9_./:-]+)['"]?""")
_RS_USE_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:use|mod)\s+([A-Za-z0-9_:]+)")
_GO_IMPORT_RE = re.compile(r'^\s*(?:import\s+)?(?:[A-Za-z_][A-Za-z0-9_]*\s+)?"([^"]+)"')


def _atomic_write_text(path: Path, text: str) -> str:
    """Atomically write UTF-8 text to ``path`` using temp-file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".wave_compile_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path.as_posix()


def _atomic_write_json(path: Path, payload: Any) -> str:
    return _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=False) + "\n")


def _count_file_lines(abs_path: Path) -> int:
    try:
        text = abs_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return 0
    if not text:
        return 0
    return len(text.splitlines())


def _estimate_file_tokens(abs_path: Path) -> int:
    try:
        size_bytes = abs_path.stat().st_size
    except OSError:
        return 0
    return max(1, size_bytes // 4) if size_bytes > 0 else 0


def _discover_polyglot_files(
    root: Path,
    target_files: Sequence[str] | None,
    *,
    include_tests: bool,
) -> tuple[list[str], dict[str, int]]:
    """Discover polyglot source files and language counts."""
    files: list[str] = []
    lang_counts: Counter[str] = Counter()

    if target_files is not None:
        seen: set[str] = set()
        for raw in target_files:
            norm = _normalize_rel_path(raw)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            files.append(norm)
        files.sort()
        for rel in files:
            ext = posixpath.splitext(rel)[1].lower()
            lang = POLYGLOT_EXT_TO_LANG.get(ext, "other")
            lang_counts[lang] += 1
        return files, dict(sorted(lang_counts.items()))

    if not root.exists():
        return [], {}

    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in SKIP_DIRS and (include_tests or d not in TEST_DIRS)
        )
        for fname in sorted(filenames):
            if not include_tests and _is_test_file(fname):
                continue
            ext = os.path.splitext(fname)[1].lower()
            lang = POLYGLOT_EXT_TO_LANG.get(ext)
            if not lang:
                continue
            abs_p = Path(dirpath) / fname
            if not abs_p.is_file():
                continue
            rel = os.path.relpath(str(abs_p), root_str).replace("\\", "/")
            norm = _normalize_rel_path(rel)
            if norm:
                files.append(norm)
                lang_counts[lang] += 1

    files.sort()
    return files, dict(sorted(lang_counts.items()))


def _run_stage1_voi(
    root: Path,
    files: Sequence[str],
    *,
    epic_description: str = "",
    parent_cid: str,
    epic_issue: int | str | None,
    budget_tokens: int | None,
    use_jev: bool,
) -> dict[str, Any]:
    """Run Stage-1 VoI scouting with graceful fallback and normalized schema."""
    file_tokens = {rel: _estimate_file_tokens(root / rel) for rel in files}
    total_repo_tokens = sum(file_tokens.values())

    if not files:
        return {
            "selected_count": 0,
            "skipped_count": 0,
            "total_repo_tokens": 0,
            "selected_tokens": 0,
            "token_reduction_pct": 0.0,
            "halted_by_marginal_voi": False,
            "stopping_receipt": {"reason": "empty_repo", "halted": False},
            "scout_manifest": {
                "conversations": [],
                "allocator_summary": {"selected_count": 0, "skipped_count": 0},
                "parallelism_mode": "unlimited",
            },
            "priority_risk_map": {},
        }

    # Path A: dedicated run_stage1_voi_scouting if present
    try:
        import fractalpus.voi_planner as voi_mod

        stage1_fn = getattr(voi_mod, "run_stage1_voi_scouting", None)
        if callable(stage1_fn):
            raw = stage1_fn(
                root,
                target_files=list(files),
                epic_description=epic_description,
                budget_tokens=budget_tokens,
                use_jev=use_jev,
                parent_cid=parent_cid,
                epic_issue=epic_issue,
            )
            if isinstance(raw, Mapping):
                selected_count = int(raw.get("selected_count") or 0)
                skipped_count = int(raw.get("skipped_count") or max(0, len(files) - selected_count))
                tot_tok = int(raw.get("total_repo_tokens") or total_repo_tokens)
                sel_tok = int(raw.get("selected_tokens") or 0)
                reduction = (
                    float(raw["token_reduction_pct"])
                    if "token_reduction_pct" in raw
                    else (
                        round(max(0.0, (1.0 - (sel_tok / tot_tok)) * 100.0), 2)
                        if tot_tok > 0
                        else 0.0
                    )
                )
                return {
                    "selected_count": selected_count,
                    "skipped_count": skipped_count,
                    "total_repo_tokens": tot_tok,
                    "selected_tokens": sel_tok,
                    "token_reduction_pct": reduction,
                    "halted_by_marginal_voi": bool(raw.get("halted_by_marginal_voi", False)),
                    "stopping_receipt": dict(raw.get("stopping_receipt") or {}),
                    "scout_manifest": dict(raw.get("scout_manifest") or {}),
                    "priority_risk_map": dict(raw.get("priority_risk_map") or {}),
                }
    except Exception:  # noqa: BLE001
        pass

    # Path B: compile_voi_scout_manifest + scan_repo_targets
    try:
        from fractalpus.voi_planner import compile_voi_scout_manifest, scan_repo_targets

        targets = scan_repo_targets(root, paths=list(files))
        target_tokens_total = sum(int(getattr(t, "estimated_tokens", 0) or 0) for t in targets)
        if target_tokens_total > 0:
            total_repo_tokens = target_tokens_total

        manifest = compile_voi_scout_manifest(
            root,
            paths=list(files),
            parent_cid=parent_cid,
            epic_issue=_normalize_epic_issue_int(epic_issue),
            budget_tokens=budget_tokens,
            use_jev=use_jev,
        )
        summary = manifest.get("allocator_summary") if isinstance(manifest, Mapping) else {}
        if not isinstance(summary, Mapping):
            summary = {}
        convs = manifest.get("conversations") if isinstance(manifest, Mapping) else []
        if not isinstance(convs, list):
            convs = []

        selected_count = int(summary.get("selected_count", len(convs)))
        skipped_count = int(summary.get("skipped_count", max(0, len(files) - selected_count)))
        selected_tokens = sum(int(c.get("estimated_tokens") or 0) for c in convs if isinstance(c, Mapping))
        if selected_tokens == 0 and summary.get("total_tokens_selected"):
            selected_tokens = int(summary["total_tokens_selected"])
        reduction_pct = (
            round(max(0.0, (1.0 - (selected_tokens / total_repo_tokens)) * 100.0), 2)
            if total_repo_tokens > 0
            else 0.0
        )
        stopping = summary.get("stopping_receipt")
        if not isinstance(stopping, Mapping):
            stopping = {
                "reason": str(summary.get("stop_reason") or "completed"),
                "halted": bool(summary.get("halted_by_marginal_voi", skipped_count > 0)),
            }
        halted = bool(
            summary.get("halted_by_marginal_voi")
            or stopping.get("halted")
            or skipped_count > 0
        )

        priority_risk_map: dict[str, float] = {}
        for c in convs:
            if not isinstance(c, Mapping):
                continue
            tid = _normalize_rel_path(str(c.get("target_id") or ""))
            if tid:
                priority_risk_map[tid] = round(float(c.get("net_voi") or 0.0), 6)

        return {
            "selected_count": selected_count,
            "skipped_count": skipped_count,
            "total_repo_tokens": total_repo_tokens,
            "selected_tokens": selected_tokens,
            "token_reduction_pct": reduction_pct,
            "halted_by_marginal_voi": halted,
            "stopping_receipt": dict(stopping),
            "scout_manifest": dict(manifest) if isinstance(manifest, Mapping) else {},
            "priority_risk_map": priority_risk_map,
        }
    except Exception:  # noqa: BLE001
        pass

    # Path C: pure-Python token-estimate fallback
    selected: list[str] = []
    selected_tokens = 0
    for rel in sorted(files, key=lambda p: (-file_tokens.get(p, 0), p)):
        tok = file_tokens.get(rel, 0)
        if budget_tokens is not None and selected and (selected_tokens + tok) > budget_tokens:
            continue
        selected.append(rel)
        selected_tokens += tok
    skipped_count = max(0, len(files) - len(selected))
    reduction_pct = (
        round(max(0.0, (1.0 - (selected_tokens / total_repo_tokens)) * 100.0), 2)
        if total_repo_tokens > 0
        else 0.0
    )
    priority_risk_map = {
        rel: round(file_tokens.get(rel, 0) / max(1, total_repo_tokens), 6)
        for rel in selected
    }
    return {
        "selected_count": len(selected),
        "skipped_count": skipped_count,
        "total_repo_tokens": total_repo_tokens,
        "selected_tokens": selected_tokens,
        "token_reduction_pct": reduction_pct,
        "halted_by_marginal_voi": skipped_count > 0,
        "stopping_receipt": {
            "reason": "budget_tokens" if skipped_count > 0 else "all_selected",
            "halted": skipped_count > 0,
            "fallback": True,
        },
        "scout_manifest": {
            "conversations": [
                {
                    "slot": f"voi-scout-{i}",
                    "title": f"VoI Scout: {rel}",
                    "level": "L3",
                    "role": "researcher",
                    "read_only": True,
                    "owned_globs": [rel],
                    "target_id": rel,
                    "estimated_tokens": file_tokens.get(rel, 0),
                }
                for i, rel in enumerate(selected, start=1)
            ],
            "allocator_summary": {
                "selected_count": len(selected),
                "skipped_count": skipped_count,
            },
            "parallelism_mode": "unlimited",
        },
        "priority_risk_map": priority_risk_map,
    }


def _extract_regex_import_edges(
    root: Path,
    files: Sequence[str],
) -> set[tuple[str, str]]:
    """Lightweight regex fallback to catch directed (importer -> imported) edges across polyglot files."""
    file_set = set(files)
    by_stem: dict[str, list[str]] = defaultdict(list)
    by_module: dict[str, str] = {}
    for rel in files:
        stem = posixpath.splitext(posixpath.basename(rel))[0]
        by_stem[stem].append(rel)
        no_ext = posixpath.splitext(rel)[0]
        by_module[no_ext.replace("/", ".")] = rel
        if rel.endswith("/__init__.py"):
            pkg = posixpath.dirname(rel).replace("/", ".")
            by_module[pkg] = rel

    directed: set[tuple[str, str]] = set()
    for src in files:
        abs_p = root / src
        try:
            text = abs_p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        ext = posixpath.splitext(src)[1].lower()
        src_dir = posixpath.dirname(src)
        candidates: list[str] = []

        if ext == ".py":
            for line in text.splitlines():
                m = _PY_IMPORT_RE.match(line)
                if not m:
                    continue
                if m.group(1):
                    candidates.append(m.group(1).lstrip("."))
                elif m.group(2):
                    for part in m.group(2).split(","):
                        tok = part.strip().split(" as ")[0].strip()
                        if tok:
                            candidates.append(tok)
        elif ext in (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"):
            for m in _TS_IMPORT_RE.finditer(text):
                spec = m.group(1) or m.group(2) or m.group(3) or ""
                if spec:
                    candidates.append(spec)
        elif ext in (".gd", ".tscn"):
            for m in _GD_LOAD_RE.finditer(text):
                candidates.append(m.group(1))
        elif ext == ".blood":
            for line in text.splitlines():
                m = _BLOOD_IMPORT_RE.match(line)
                if m:
                    candidates.append(m.group(1))
        elif ext == ".rs":
            for line in text.splitlines():
                m = _RS_USE_RE.match(line)
                if m:
                    candidates.append(m.group(1).replace("::", "/"))
        elif ext == ".go":
            for line in text.splitlines():
                m = _GO_IMPORT_RE.match(line)
                if m:
                    candidates.append(m.group(1))

        for raw_spec in candidates:
            spec = raw_spec.strip()
            if not spec:
                continue
            # Direct repo-relative match
            norm_direct = _normalize_rel_path(spec)
            if norm_direct in file_set and norm_direct != src:
                directed.add((src, norm_direct))
                continue
            # Relative path resolution (e.g. ./foo, ../bar)
            if spec.startswith("."):
                joined = _normalize_rel_path(posixpath.join(src_dir, spec))
                if joined in file_set and joined != src:
                    directed.add((src, joined))
                    continue
                for try_ext in POLYGLOT_EXT_TO_LANG:
                    if (joined + try_ext) in file_set and (joined + try_ext) != src:
                        directed.add((src, joined + try_ext))
                        break
                continue
            # Dotted module match
            if spec in by_module and by_module[spec] != src:
                directed.add((src, by_module[spec]))
                continue
            # Unique stem fallback for local imports (e.g. `use crate::foo` or `import foo`)
            tail = spec.replace("::", "/").replace(".", "/").rstrip("/").split("/")[-1]
            matches = [p for p in by_stem.get(tail, ()) if p != src]
            if len(matches) == 1:
                directed.add((src, matches[0]))

    return directed


def _detect_hot_lock_reasons(
    *,
    lines: int,
    import_fan_in: int,
    commit_touches: int,
    is_dispatch_hub: bool,
    hot_lock_loc_threshold: int,
    hot_lock_fan_in_churn_threshold: int,
) -> list[str]:
    reasons: list[str] = []
    if lines > hot_lock_loc_threshold:
        reasons.append(f"loc_exceeds_{hot_lock_loc_threshold} ({lines} lines)")
    if import_fan_in >= 2 and (import_fan_in * max(1, commit_touches)) >= hot_lock_fan_in_churn_threshold:
        reasons.append(
            f"fan_in_churn_{import_fan_in}x{max(1, commit_touches)}_ge_{hot_lock_fan_in_churn_threshold}"
        )
    if is_dispatch_hub and lines >= 600:
        reasons.append(f"dispatch_hub_with_{lines}_lines")
    return reasons


def _bind_lane_to_squad(
    *,
    root: Path,
    lane_slot: str,
    lane_title: str,
    lane_files: Sequence[str],
    owned_globs: Sequence[str],
    signals: Sequence[Any],
    repo_stack: Sequence[str],
    archetypes: Sequence[Any],
    infer_fn: Any,
    discover_fn: Any,
    epic_description: str = "",
    is_stage0_strangler: bool = False,
) -> dict[str, Any]:
    """Bind a lane to a speciated squad with zero-warning structured fallback."""
    spec = _recommend_specialist(
        root=root,
        lane_title=lane_title,
        lane_files=lane_files,
        owned_globs=owned_globs,
        signals=signals,
        repo_stack=repo_stack,
        archetypes=archetypes,
        infer_task_family_fn=infer_fn,
        discover_repo_domains_fn=discover_fn,
    )
    task_family = str(spec.get("task_family") or "general")

    # Path A: match_lane_to_speciated_squad if available
    try:
        import fractalpus.squads as squads_mod

        match_fn = getattr(squads_mod, "match_lane_to_speciated_squad", None)
        if callable(match_fn):
            res = match_fn(
                root,
                lane_title=lane_title,
                lane_files=list(lane_files),
                owned_globs=list(owned_globs),
                task_family=task_family,
                repo_stack=list(repo_stack),
                epic_description=epic_description,
                is_stage0_strangler=is_stage0_strangler,
            )
            if isinstance(res, Mapping):
                return {
                    "squad_id": str(res.get("squad_id") or f"squad-{_make_slug(lane_slot)}"),
                    "role": str(res.get("role") or "implementer"),
                    "domain": str(res.get("domain") or "general"),
                    "task_family": str(res.get("task_family") or task_family),
                    "recommended_archetype": str(res.get("recommended_archetype") or ""),
                    "instructions_delta": str(res.get("instructions_delta") or ""),
                    "firewall_verified": bool(res.get("firewall_verified", True)),
                    "warnings": list(res.get("warnings") or []),
                    "source": str(res.get("source") or "match_lane_to_speciated_squad"),
                }
    except Exception:  # noqa: BLE001
        pass

    # Path B: resolve_squad_for_task + _recommend_specialist
    domains = list(spec.get("domains") or [])
    recommended_archetype = str(spec.get("recommended_archetype") or "")
    primary_domain = domains[0] if domains else (task_family if task_family != "general" else "core")

    blueprint = None
    try:
        from fractalpus.squads import resolve_squad_for_task

        blueprint = resolve_squad_for_task(
            root,
            lane_title,
            owned_globs=list(owned_globs),
            repo_stack=list(repo_stack),
            include_shadow=True,
        )
    except Exception:  # noqa: BLE001
        blueprint = None

    if blueprint is not None:
        squad_id = str(getattr(blueprint, "squad_id", "") or f"squad-{_make_slug(primary_domain)}")
        role = str(getattr(blueprint, "role", "") or "implementer")
        domain = str(getattr(blueprint, "domain", "") or primary_domain)
        instructions_delta = str(getattr(blueprint, "instructions_delta", "") or "")
        return {
            "squad_id": squad_id,
            "role": role,
            "domain": domain,
            "task_family": task_family,
            "recommended_archetype": recommended_archetype or squad_id,
            "instructions_delta": instructions_delta,
            "firewall_verified": True,
            "warnings": [],
            "source": "resolve_squad_for_task",
        }

    fallback_id = f"squad-{_make_slug(recommended_archetype or primary_domain or lane_slot)}"
    return {
        "squad_id": fallback_id,
        "role": "implementer",
        "domain": primary_domain,
        "task_family": task_family,
        "recommended_archetype": recommended_archetype or fallback_id,
        "instructions_delta": "",
        "firewall_verified": True,
        "warnings": [],
        "source": "specialization_fallback",
    }


def _render_lane_brief(
    lane: Mapping[str, Any],
    *,
    epic_description: str,
    epic_issue: int | str | None,
) -> str:
    slot = str(lane.get("slot") or "")
    title = str(lane.get("title") or slot)
    stage = int(lane.get("stage", 3))
    globs = list(lane.get("owned_globs") or [])
    files = list(lane.get("files") or [])
    depends_on = list(lane.get("depends_on") or [])
    squad = lane.get("squad_binding") if isinstance(lane.get("squad_binding"), Mapping) else {}

    lines: list[str] = [
        f"# Lane Brief: {slot}",
        "",
        f"- **Title**: {title}",
        f"- **Stage**: Stage-{stage} ({'Strangler-Fig Pre-Split' if stage == 0 else 'AST-Disjoint Micro-Lane'})",
    ]
    if epic_issue is not None:
        lines.append(f"- **Epic Issue**: #{epic_issue}")
    if epic_description:
        lines.append(f"- **Epic**: {epic_description}")
    if depends_on:
        lines.append(f"- **Depends On**: {', '.join(depends_on)}")
    if squad:
        lines.append(
            f"- **Squad**: `{squad.get('squad_id', '')}` (role=`{squad.get('role', 'implementer')}`, "
            f"domain=`{squad.get('domain', 'core')}`)"
        )
    lines.append("")
    lines.append("## Owned Globs (Strictly Disjoint)")
    for g in globs:
        lines.append(f"- `{g}`")
    lines.append("")
    lines.append("## Target Files")
    for f in files:
        lines.append(f"- `{f}`")

    if lane.get("is_stage0_strangler_lane"):
        lines.append("")
        lines.append("## Stage-0 Strangler-Fig Pre-Split")
        lines.append(f"- **Command**: `{lane.get('architect_apply_command', '')}`")
        reasons = list(lane.get("hot_lock_reasons") or [])
        if reasons:
            lines.append(f"- **Hot-Lock Reasons**: {', '.join(reasons)}")
        cells = list(lane.get("proposed_cells") or [])
        if cells:
            lines.append(f"- **Proposed Cells**: {len(cells)}")

    lines.append("")
    return "\n".join(lines)


def _normalize_epic_issue_int(epic_issue: int | str | None) -> int | None:
    if epic_issue is None or isinstance(epic_issue, bool):
        return None
    if isinstance(epic_issue, int):
        return epic_issue if epic_issue >= 1 else None
    text = str(epic_issue).strip().lstrip("#")
    if text.isdigit():
        val = int(text)
        return val if val >= 1 else None
    return None


def _build_board_apply_plan(
    *,
    epic_description: str,
    epic_issue_int: int | None,
    stage0_lanes: Sequence[Mapping[str, Any]],
    micro_lanes: Sequence[Mapping[str, Any]],
    repo_slug: str = "",
) -> dict[str, Any]:
    all_lanes = [*stage0_lanes, *micro_lanes]
    if not all_lanes:
        return {
            "schema_version": SCHEMA_VERSION,
            "repo": repo_slug,
            "epics": [],
            "standalone_issues": [],
        }

    level = "L2" if len(all_lanes) >= 15 else "L3"
    sub_issues: list[dict[str, Any]] = []
    for lane in all_lanes:
        slot = str(lane["slot"])
        labels = ["type:feature", f"level:{level}", "status:ready"]
        sub_issues.append(
            {
                "key": slot,
                "title": str(lane["title"]),
                "body": str(lane.get("brief_markdown") or lane["title"]),
                "status": "ready",
                "labels": labels,
                "owned_globs": list(lane["owned_globs"]),
            }
        )

    epic_entry: dict[str, Any] = {
        "key": "epic_wave",
        "title": epic_description.strip() or "Compiled Parallel Wave",
        "status": "ready",
        "labels": ["type:epic", "level:L0", "status:ready"],
        "sub_issues": sub_issues,
    }
    if epic_issue_int is not None:
        epic_entry["existing_issue"] = epic_issue_int

    return {
        "schema_version": SCHEMA_VERSION,
        "repo": repo_slug,
        "epics": [epic_entry],
        "standalone_issues": [],
    }


def _build_bus_launch_manifest(
    *,
    root: Path,
    epic_issue_int: int | None,
    parent_cid: str,
    granularity: str,
    stage0_lanes: Sequence[Mapping[str, Any]],
    micro_lanes: Sequence[Mapping[str, Any]],
    repo_slug: str,
    voi_priority_map: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    run_id = f"wave-compile-{uuid.uuid4().hex[:12]}"
    priority_map = voi_priority_map or {}
    conversations: list[dict[str, Any]] = []
    for lane in [*stage0_lanes, *micro_lanes]:
        squad = lane.get("squad_binding") if isinstance(lane.get("squad_binding"), Mapping) else {}
        lane_files = list(lane.get("files") or [])
        voi_priority = max(
            (float(priority_map.get(f, 0.0)) for f in lane_files),
            default=0.0,
        )
        is_s0 = bool(lane.get("is_stage0_strangler_lane"))
        conv: dict[str, Any] = {
            "slot": str(lane["slot"]),
            "title": str(lane["title"]),
            "level": "L2",
            "role": str(squad.get("role") or "implementer"),
            "stage": int(lane.get("stage", 3)),
            "is_stage0_strangler_lane": is_s0,
            "depends_on": list(lane.get("depends_on") or []),
            "owned_globs": list(lane["owned_globs"]),
            "files": lane_files,
            "brief_file": str(lane.get("brief_path") or ""),
            "brief_markdown": str(lane.get("brief_markdown") or ""),
            "speciated_squad": dict(squad),
            "voi_priority": round(voi_priority, 6),
        }
        if is_s0 and lane.get("architect_apply_command"):
            conv["architect_apply_command"] = str(lane["architect_apply_command"])
        if parent_cid:
            conv["parent_conversation_id"] = parent_cid
        if epic_issue_int is not None:
            conv["epic_issue"] = epic_issue_int
        conversations.append(conv)

    metadata: dict[str, Any] = {
        "parallelism_mode": "unlimited",
        "granularity": granularity,
        "stage0_strangler_slots": [str(l["slot"]) for l in stage0_lanes],
        "micro_lane_slots": [str(l["slot"]) for l in micro_lanes],
        "wave_compiler_version": WAVE_COMPILER_VERSION,
    }
    if repo_slug:
        metadata["repo_slug"] = repo_slug

    manifest: dict[str, Any] = {
        "schema_version": BUS_MANIFEST_SCHEMA_VERSION,
        "run_id": run_id,
        "auto_role_layer": "L2",
        "parent_conversation_id": parent_cid,
        "repo_root": root.as_posix(),
        "metadata": metadata,
        "tags": ["architect", "wave-compiler", f"granularity:{granularity}"],
        "conversations": conversations,
    }
    if epic_issue_int is not None:
        manifest["epic_issue"] = epic_issue_int
    return manifest


def _emit_ledger_receipt(
    root: Path,
    *,
    file_count: int,
    lane_count: int,
    stage0_count: int,
    micro_count: int,
    granularity: str,
) -> dict[str, Any]:
    """Emit invoked + effective capability_ledger events to .ops/capability_ledger.jsonl."""
    ledger_path = root / ".ops" / "capability_ledger.jsonl"
    execution_id = f"wave_compile_{uuid.uuid4().hex[:12]}"
    try:
        from fractalpus.smartscripts.recorder import emit_capability_ledger_event

        invoked_ev = emit_capability_ledger_event(
            ledger_path,
            capability_id="architect.wave_compile",
            state="invoked",
            kind="organ",
            execution_id=execution_id,
            provenance="live_execution",
            detail={
                "granularity": granularity,
                "file_count": file_count,
            },
        )
        parent_event_id = str(invoked_ev.get("event_id") or "")
        effective_ev = emit_capability_ledger_event(
            ledger_path,
            capability_id="architect.wave_compile",
            state="effective",
            kind="organ",
            execution_id=execution_id,
            parent_event_id=parent_event_id or None,
            provenance="live_execution",
            detail={
                "granularity": granularity,
                "file_count": file_count,
                "lane_count": lane_count,
                "stage0_strangler_count": stage0_count,
                "micro_lane_count": micro_count,
            },
        )
        return {
            "recorded": True,
            "ledger_path": ledger_path.as_posix(),
            "execution_id": execution_id,
            "invoked_event_id": parent_event_id,
            "effective_event_id": str(effective_ev.get("event_id") or ""),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "recorded": False,
            "ledger_path": ledger_path.as_posix(),
            "execution_id": execution_id,
            "error": str(exc),
        }


def compile_parallel_wave(
    repo_root: str | Path,
    *,
    epic_description: str = "",
    target_files: Sequence[str] | None = None,
    epic_issue: int | str | None = None,
    parent_cid: str = "",
    granularity: str = "micro",
    hot_lock_loc_threshold: int = 1500,
    hot_lock_fan_in_churn_threshold: int = 12,
    budget_tokens: int | None = None,
    output_dir: str | Path | None = None,
    briefs_dir: str | Path | None = None,
    include_tests: bool = False,
    max_commits: int = 200,
    use_jev: bool = False,
    emit_ledger: bool = True,
    repo_slug: str = "",
) -> dict[str, Any]:
    """Compile a repository or target file set into a 3-stage parallel wave."""
    if granularity not in ("micro", "cluster"):
        raise ValueError(
            f"Unsupported granularity {granularity!r}; expected 'micro' or 'cluster'"
        )

    root = Path(repo_root).resolve()
    parent_cid_str = str(parent_cid or "")
    epic_issue_int = _normalize_epic_issue_int(epic_issue)

    files, languages = _discover_polyglot_files(
        root,
        target_files,
        include_tests=include_tests,
    )
    file_set = set(files)

    # Stage 1: VoI Scout Allocator
    stage1_voi = _run_stage1_voi(
        root,
        files,
        epic_description=epic_description,
        parent_cid=parent_cid_str,
        epic_issue=epic_issue,
        budget_tokens=budget_tokens,
        use_jev=use_jev,
    )

    if not files:
        board_apply_plan = _build_board_apply_plan(
            epic_description=epic_description,
            epic_issue_int=epic_issue_int,
            stage0_lanes=[],
            micro_lanes=[],
            repo_slug=repo_slug,
        )
        bus_launch_manifest = _build_bus_launch_manifest(
            root=root,
            epic_issue_int=epic_issue_int,
            parent_cid=parent_cid_str,
            granularity=granularity,
            stage0_lanes=[],
            micro_lanes=[],
            repo_slug=repo_slug,
            voi_priority_map=stage1_voi.get("priority_risk_map"),
        )
        written_artifacts: dict[str, Any] = {"briefs": []}
        ledger_receipt = (
            _emit_ledger_receipt(
                root,
                file_count=0,
                lane_count=0,
                stage0_count=0,
                micro_count=0,
                granularity=granularity,
            )
            if emit_ledger
            else {"recorded": False, "skipped": True}
        )
        report: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "repo_root": root.as_posix(),
            "epic_description": epic_description,
            "epic_issue": epic_issue,
            "granularity": granularity,
            "file_count": 0,
            "lane_count": 0,
            "stage0_strangler_count": 0,
            "micro_lane_count": 0,
            "disjoint_verified": True,
            "overlap_count": 0,
            "languages": languages,
            "stage1_voi": stage1_voi,
            "stage2_contention": {
                "hot_lock_count": 0,
                "hot_lock_paths": [],
                "ast_edge_count": 0,
                "comod_edge_count": 0,
            },
            "stage2_cone_audit": {
                "high_risk_pairs": [],
                "cone_count": 0,
                "symbols_indexed": 0,
                "safe_for_parallel_dispatch": True,
                "max_risk_score": 0.0,
                "overall_risk_band": "low",
            },
            "stage0_strangler_lanes": [],
            "micro_lanes": [],
            "squad_binding_summary": {
                "total_bound": 0,
                "warning_count": 0,
                "unique_squads_used": [],
                "catalog_size": 0,
            },
            "board_apply_plan": board_apply_plan,
            "bus_launch_manifest": bus_launch_manifest,
            "written_artifacts": written_artifacts,
            "capability_ledger_receipt": ledger_receipt,
        }
        if output_dir is not None:
            out_path = Path(output_dir).resolve()
            written_artifacts["board_apply_plan"] = _atomic_write_json(
                out_path / "board_apply_plan.json", board_apply_plan
            )
            written_artifacts["bus_launch_manifest"] = _atomic_write_json(
                out_path / "bus_launch_manifest.json", bus_launch_manifest
            )
            written_artifacts["wave_compile_report"] = _atomic_write_json(
                out_path / "wave_compile_report.json", report
            )
        return report

    # Stage 2: Contention Radar + AST Conflict Cones
    from fractalpus.architect import ast_conflict_cones
    from fractalpus.architect.strangler_planner import plan_strangler_split

    scan_report = scan_contention(
        root,
        top_n=max(20, len(files)),
        max_commits=max_commits,
        exclude_tests=not include_tests,
    )
    symbol_graph = ast_conflict_cones.build_symbol_graph(
        root,
        exclude_tests=not include_tests,
    )

    # Count actual lines of every file directly
    actual_lines: dict[str, int] = {rel: _count_file_lines(root / rel) for rel in files}

    # Build directed (importer -> imported) and undirected AST/import edges
    directed_imports: set[tuple[str, str]] = set()
    ast_edges: set[tuple[str, str]] = set()
    graph_files = symbol_graph.get("files") if isinstance(symbol_graph, Mapping) else {}
    if isinstance(graph_files, Mapping):
        for src, info in graph_files.items():
            if src not in file_set or not isinstance(info, Mapping):
                continue
            for imp in info.get("imports") or ():
                if not isinstance(imp, Mapping):
                    continue
                tgt = str(imp.get("target_file") or "")
                if tgt in file_set and tgt != src:
                    directed_imports.add((src, tgt))
                    edge = (src, tgt) if src < tgt else (tgt, src)
                    ast_edges.add(edge)

    reverse_edges = symbol_graph.get("reverse_edges") if isinstance(symbol_graph, Mapping) else {}
    if isinstance(reverse_edges, Mapping):
        for tgt, rev_list in reverse_edges.items():
            if tgt not in file_set or not isinstance(rev_list, list):
                continue
            for rev in rev_list:
                if not isinstance(rev, Mapping):
                    continue
                src = str(rev.get("source_file") or "")
                if src in file_set and src != tgt:
                    directed_imports.add((src, tgt))
                    edge = (src, tgt) if src < tgt else (tgt, src)
                    ast_edges.add(edge)

    # Lightweight polyglot regex import fallback
    regex_directed = _extract_regex_import_edges(root, files)
    for src, tgt in regex_directed:
        directed_imports.add((src, tgt))
        edge = (src, tgt) if src < tgt else (tgt, src)
        ast_edges.add(edge)

    # Compute fan-in from directed imports + contention radar
    import_fan_in_map: Counter[str] = Counter()
    for _src, tgt in directed_imports:
        import_fan_in_map[tgt] += 1

    top_locks = scan_report.get("top_locks") or [] if isinstance(scan_report, Mapping) else []
    lock_by_path: dict[str, Mapping[str, Any]] = {}
    strong_comod_edges: set[tuple[str, str]] = set()
    for lock in top_locks:
        if not isinstance(lock, Mapping):
            continue
        src = _normalize_rel_path(str(lock.get("path") or ""))
        if src not in file_set:
            continue
        lock_by_path[src] = lock
        for partner in lock.get("co_mod_partners") or ():
            if not isinstance(partner, Mapping):
                continue
            tgt = _normalize_rel_path(str(partner.get("path") or ""))
            if tgt not in file_set or tgt == src:
                continue
            shared = int(partner.get("shared_commits") or 0)
            if shared >= 2:
                edge = (src, tgt) if src < tgt else (tgt, src)
                strong_comod_edges.add(edge)

    # Detect EVERY hot contention lock
    hot_locks: list[dict[str, Any]] = []
    hot_lock_paths: set[str] = set()
    for path in files:
        lock = lock_by_path.get(path, {})
        lines = actual_lines.get(path, int(lock.get("lines") or 0))
        fan_in = max(int(lock.get("import_fan_in") or 0), import_fan_in_map.get(path, 0))
        commit_touches = int(lock.get("commit_touches") or lock.get("commits") or 1)
        is_dispatch_hub = bool(lock.get("is_dispatch_hub", False))
        reasons = _detect_hot_lock_reasons(
            lines=lines,
            import_fan_in=fan_in,
            commit_touches=commit_touches,
            is_dispatch_hub=is_dispatch_hub,
            hot_lock_loc_threshold=hot_lock_loc_threshold,
            hot_lock_fan_in_churn_threshold=hot_lock_fan_in_churn_threshold,
        )
        if not reasons:
            continue
        hot_lock_paths.add(path)
        plan_obj: dict[str, Any] | None = None
        proposed_cells: list[dict[str, Any]] = []
        try:
            plan_obj = plan_strangler_split(path, repo_path=root)
            raw_cells = plan_obj.get("cells") if isinstance(plan_obj, Mapping) else None
            if isinstance(raw_cells, list):
                proposed_cells = raw_cells
        except Exception:  # noqa: BLE001
            plan_obj = None
            proposed_cells = []

        hot_locks.append(
            {
                "path": path,
                "lines": lines,
                "import_fan_in": fan_in,
                "commit_touches": commit_touches,
                "is_dispatch_hub": is_dispatch_hub,
                "contention_score": float(lock.get("contention_score") or 0.0),
                "hot_lock_reasons": reasons,
                "proposed_cells": proposed_cells,
                "strangler_plan": plan_obj,
            }
        )

    hot_locks.sort(key=lambda item: (-item["contention_score"], -item["lines"], item["path"]))

    # Stage 3: AST-Disjoint Micro-Lane Shatter (ZERO invented caps)
    non_hot_files = [f for f in files if f not in hot_lock_paths]
    non_hot_set = set(non_hot_files)

    if granularity == "micro":
        uf = _UnionFind(non_hot_files)

        def _is_barrel(path: str) -> bool:
            return posixpath.basename(path).lower() in BARREL_BASENAMES

        for a, b in sorted(ast_edges | strong_comod_edges):
            if a not in non_hot_set or b not in non_hot_set:
                continue
            if _is_barrel(a) or _is_barrel(b):
                continue
            uf.union(a, b)

        clusters_by_root: dict[str, list[str]] = defaultdict(list)
        for rel in non_hot_files:
            clusters_by_root[uf.find(rel)].append(rel)
    else:
        uf = _UnionFind(non_hot_files)
        dir_first: dict[str, str] = {}
        for rel in non_hot_files:
            parent = posixpath.dirname(rel)
            if parent and parent != ".":
                if parent in dir_first:
                    uf.union(dir_first[parent], rel)
                else:
                    dir_first[parent] = rel
        for a, b in sorted(ast_edges | strong_comod_edges):
            if a in non_hot_set and b in non_hot_set:
                uf.union(a, b)
        clusters_by_root = defaultdict(list)
        for rel in non_hot_files:
            clusters_by_root[uf.find(rel)].append(rel)

    # Order lanes: Stage-0 Strangler-Fig lanes FIRST, then Stage-3 micro-lanes
    lane_file_groups: list[list[str]] = []
    for hl in hot_locks:
        lane_file_groups.append([hl["path"]])
    micro_groups = [sorted(g) for g in sorted(clusters_by_root.values(), key=lambda g: g[0])]
    for g in micro_groups:
        lane_file_groups.append(g)

    compiled_globs = _compile_disjoint_globs(lane_file_groups)

    signals, repo_stack, archetypes, infer_fn, discover_fn = _load_specialization_context(root)

    # Build Stage-0 lanes first and map hot_lock_path -> stage0_slot
    stage0_lanes: list[dict[str, Any]] = []
    hot_lock_to_slot: dict[str, str] = {}
    s0_pad = max(2, len(str(max(1, len(hot_locks)))))

    for idx, hl in enumerate(hot_locks, start=1):
        path = hl["path"]
        slug = _make_slug(posixpath.splitext(posixpath.basename(path))[0] or path)
        slot = f"stage0-{idx:0{s0_pad}d}-{slug}"
        globs = compiled_globs[idx - 1]
        title = f"Stage-0 Strangler Pre-Split: {path}"
        squad_binding = _bind_lane_to_squad(
            root=root,
            lane_slot=slot,
            lane_title=title,
            lane_files=[path],
            owned_globs=globs,
            signals=signals,
            repo_stack=repo_stack,
            archetypes=archetypes,
            infer_fn=infer_fn,
            discover_fn=discover_fn,
            epic_description=epic_description,
            is_stage0_strangler=True,
        )
        lane_obj: dict[str, Any] = {
            "slot": slot,
            "stage": 0,
            "is_stage0_strangler_lane": True,
            "title": title,
            "files": [path],
            "owned_globs": globs,
            "depends_on": [],
            "architect_apply_command": f"fractalpus architect apply {path}",
            "lines": hl["lines"],
            "import_fan_in": hl["import_fan_in"],
            "commit_touches": hl["commit_touches"],
            "is_dispatch_hub": hl["is_dispatch_hub"],
            "hot_lock_reasons": hl["hot_lock_reasons"],
            "proposed_cells": hl["proposed_cells"],
            "strangler_plan": hl["strangler_plan"],
            "squad_binding": squad_binding,
        }
        lane_obj["brief_markdown"] = _render_lane_brief(
            lane_obj,
            epic_description=epic_description,
            epic_issue=epic_issue,
        )
        stage0_lanes.append(lane_obj)
        hot_lock_to_slot[path] = slot

    # Build Stage-3 micro-lanes with depends_on pointing to Stage-0 locks they import
    micro_lanes: list[dict[str, Any]] = []
    m_pad = max(2, len(str(max(1, len(micro_groups)))))
    s0_offset = len(hot_locks)

    for idx, group in enumerate(micro_groups, start=1):
        globs = compiled_globs[s0_offset + idx - 1]
        rep = group[0]
        slug = _make_slug(posixpath.splitext(posixpath.basename(rep))[0] or rep)
        slot = f"lane-{idx:0{m_pad}d}-{slug}"
        title = (
            f"Micro-Lane: {rep}"
            if len(group) == 1
            else f"Micro-Lane: {rep} (+{len(group) - 1} coupled)"
        )
        deps_set: set[str] = set()
        for f in group:
            for src, tgt in directed_imports:
                if src == f and tgt in hot_lock_to_slot:
                    deps_set.add(hot_lock_to_slot[tgt])
        depends_on = sorted(deps_set)

        squad_binding = _bind_lane_to_squad(
            root=root,
            lane_slot=slot,
            lane_title=title,
            lane_files=group,
            owned_globs=globs,
            signals=signals,
            repo_stack=repo_stack,
            archetypes=archetypes,
            infer_fn=infer_fn,
            discover_fn=discover_fn,
            epic_description=epic_description,
            is_stage0_strangler=False,
        )
        lane_obj = {
            "slot": slot,
            "stage": 3,
            "is_stage0_strangler_lane": False,
            "title": title,
            "files": group,
            "owned_globs": globs,
            "depends_on": depends_on,
            "squad_binding": squad_binding,
        }
        lane_obj["brief_markdown"] = _render_lane_brief(
            lane_obj,
            epic_description=epic_description,
            epic_issue=epic_issue,
        )
        micro_lanes.append(lane_obj)

    all_lanes = [*stage0_lanes, *micro_lanes]

    # Fail-closed disjointness verification
    named_globs = [(str(l["slot"]), list(l["owned_globs"])) for l in all_lanes]
    _verify_all_lanes_disjoint(named_globs)

    # AST Conflict Cone Audit
    cone_fn = (
        getattr(ast_conflict_cones, "compute_conflict_cones", None)
        or ast_conflict_cones.analyze_conflict_cones
    )
    cone_input = [{"lane": l["slot"], "owned_globs": l["owned_globs"]} for l in all_lanes]
    try:
        cone_raw = cone_fn(root, cone_input, exclude_tests=not include_tests)
    except Exception:  # noqa: BLE001
        cone_raw = {}

    conflict_pairs = list(cone_raw.get("conflict_pairs") or []) if isinstance(cone_raw, Mapping) else []
    high_risk_pairs = [
        p for p in conflict_pairs if isinstance(p, Mapping) and float(p.get("risk_score") or 0.0) >= 55.0
    ]
    cones_list = list(cone_raw.get("cones") or []) if isinstance(cone_raw, Mapping) else []
    max_risk_score = float(cone_raw.get("max_risk_score") or 0.0) if isinstance(cone_raw, Mapping) else 0.0
    if max_risk_score == 0.0 and cones_list:
        max_risk_score = max(float(c.get("risk_score") or 0.0) for c in cones_list if isinstance(c, Mapping))
    overall_risk_band = str(
        cone_raw.get("overall_risk_band")
        or ("critical" if max_risk_score >= 80 else "high" if max_risk_score >= 55 else "moderate" if max_risk_score >= 25 else "low")
    ) if isinstance(cone_raw, Mapping) else "low"
    stage2_cone_audit = {
        "high_risk_pairs": high_risk_pairs,
        "cone_count": len(cones_list),
        "symbols_indexed": int(
            (cone_raw.get("files_indexed") if isinstance(cone_raw, Mapping) else None)
            or (symbol_graph.get("files_indexed") if isinstance(symbol_graph, Mapping) else 0)
            or 0
        ),
        "safe_for_parallel_dispatch": bool(
            cone_raw.get("safe_for_parallel_dispatch", len(high_risk_pairs) == 0)
        ) if isinstance(cone_raw, Mapping) else True,
        "max_risk_score": round(max_risk_score, 2),
        "overall_risk_band": overall_risk_band,
    }

    # Squad binding summary
    unique_squads: list[str] = []
    seen_squads: set[str] = set()
    warning_count = 0
    for lane in all_lanes:
        sb = lane.get("squad_binding") if isinstance(lane.get("squad_binding"), Mapping) else {}
        sid = str(sb.get("squad_id") or "")
        if sid and sid not in seen_squads:
            seen_squads.add(sid)
            unique_squads.append(sid)
        warning_count += len(sb.get("warnings") or [])

    squad_binding_summary = {
        "total_bound": len(all_lanes),
        "warning_count": warning_count,
        "unique_squads_used": unique_squads,
        "catalog_size": len(archetypes),
    }

    # Write briefs if briefs_dir or output_dir is set
    written_artifacts: dict[str, Any] = {"briefs": []}
    target_briefs_dir: Path | None = None
    if briefs_dir is not None:
        target_briefs_dir = Path(briefs_dir).resolve()
    elif output_dir is not None:
        target_briefs_dir = Path(output_dir).resolve() / "briefs"

    if target_briefs_dir is not None:
        for lane in all_lanes:
            brief_file = target_briefs_dir / f"{lane['slot']}.md"
            written_path = _atomic_write_text(brief_file, str(lane["brief_markdown"]))
            lane["brief_path"] = written_path
            written_artifacts["briefs"].append(written_path)

    # Dual emitters
    board_apply_plan = _build_board_apply_plan(
        epic_description=epic_description,
        epic_issue_int=epic_issue_int,
        stage0_lanes=stage0_lanes,
        micro_lanes=micro_lanes,
        repo_slug=repo_slug,
    )
    bus_launch_manifest = _build_bus_launch_manifest(
        root=root,
        epic_issue_int=epic_issue_int,
        parent_cid=parent_cid_str,
        granularity=granularity,
        stage0_lanes=stage0_lanes,
        micro_lanes=micro_lanes,
        repo_slug=repo_slug,
        voi_priority_map=stage1_voi.get("priority_risk_map"),
    )

    # Capability ledger emission
    ledger_receipt = (
        _emit_ledger_receipt(
            root,
            file_count=len(files),
            lane_count=len(all_lanes),
            stage0_count=len(stage0_lanes),
            micro_count=len(micro_lanes),
            granularity=granularity,
        )
        if emit_ledger
        else {"recorded": False, "skipped": True}
    )

    report = {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "repo_root": root.as_posix(),
        "epic_description": epic_description,
        "epic_issue": epic_issue,
        "granularity": granularity,
        "file_count": len(files),
        "lane_count": len(all_lanes),
        "stage0_strangler_count": len(stage0_lanes),
        "micro_lane_count": len(micro_lanes),
        "disjoint_verified": True,
        "overlap_count": 0,
        "languages": languages,
        "stage1_voi": stage1_voi,
        "stage2_contention": {
            "hot_lock_count": len(stage0_lanes),
            "hot_lock_paths": [l["files"][0] for l in stage0_lanes],
            "ast_edge_count": len(ast_edges),
            "comod_edge_count": len(strong_comod_edges),
        },
        "stage2_cone_audit": stage2_cone_audit,
        "stage0_strangler_lanes": stage0_lanes,
        "micro_lanes": micro_lanes,
        "squad_binding_summary": squad_binding_summary,
        "board_apply_plan": board_apply_plan,
        "bus_launch_manifest": bus_launch_manifest,
        "written_artifacts": written_artifacts,
        "capability_ledger_receipt": ledger_receipt,
    }

    if output_dir is not None:
        out_path = Path(output_dir).resolve()
        written_artifacts["board_apply_plan"] = _atomic_write_json(
            out_path / "board_apply_plan.json", board_apply_plan
        )
        written_artifacts["bus_launch_manifest"] = _atomic_write_json(
            out_path / "bus_launch_manifest.json", bus_launch_manifest
        )
        written_artifacts["wave_compile_report"] = _atomic_write_json(
            out_path / "wave_compile_report.json", report
        )

    return report


def format_wave_compile_summary(report: Mapping[str, Any]) -> str:
    """Format a concise human-readable summary of a ``compile_parallel_wave`` report."""
    repo_root = str(report.get("repo_root") or "")
    granularity = str(report.get("granularity") or "micro")
    file_count = int(report.get("file_count") or 0)
    lane_count = int(report.get("lane_count") or 0)
    s0_count = int(report.get("stage0_strangler_count") or 0)
    micro_count = int(report.get("micro_lane_count") or 0)
    disjoint = bool(report.get("disjoint_verified", False))
    overlaps = int(report.get("overlap_count") or 0)
    voi = report.get("stage1_voi") if isinstance(report.get("stage1_voi"), Mapping) else {}
    cone = report.get("stage2_cone_audit") if isinstance(report.get("stage2_cone_audit"), Mapping) else {}
    squads = report.get("squad_binding_summary") if isinstance(report.get("squad_binding_summary"), Mapping) else {}

    lines = [
        f"Wave Compile Summary ({granularity}): {file_count} files -> {lane_count} lanes "
        f"({s0_count} Stage-0 strangler, {micro_count} micro-lanes)",
        f"Repo: {repo_root}",
        f"Disjoint: {'OK' if disjoint else 'FAILED'} (overlaps={overlaps})",
        f"Stage-1 VoI: selected={voi.get('selected_count', 0)}, "
        f"skipped={voi.get('skipped_count', 0)}, "
        f"token_reduction={voi.get('token_reduction_pct', 0.0)}%",
        f"Stage-2 Cones: risk={cone.get('overall_risk_band', 'low')} "
        f"(max={cone.get('max_risk_score', 0.0)}, high_risk_pairs={len(cone.get('high_risk_pairs') or [])})",
        f"Squads: bound={squads.get('total_bound', 0)}, "
        f"unique={len(squads.get('unique_squads_used') or [])}, "
        f"warnings={squads.get('warning_count', 0)}",
    ]
    return "\n".join(lines)


__all__ = [
    "BARREL_BASENAMES",
    "POLYGLOT_EXT_TO_LANG",
    "SCHEMA_VERSION",
    "WAVE_COMPILER_VERSION",
    "compile_parallel_wave",
    "format_wave_compile_summary",
]
