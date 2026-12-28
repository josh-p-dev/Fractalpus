"""Disjoint Action-Plan & Execution Wave Compiler for ``/recover-intent``.

Consumes verified ``HOLLOWED_OUT`` / ``DROPPED`` / ``REPEATED_FRICTION`` audit
items, integrates directly with ``fractalpus.architect`` (``compile_parallel_wave``
and AST conflict cones + fail-closed disjointness verification), enforces
:func:`assert_public_plan_airgap` fail-closed before writing any public-safe
blueprint, and emits:

- ``.ops/intent_archaeology/ACTION_PLAN.json`` (sanitized, public/issue-safe)
- ``.ops/intent_archaeology/MANIFEST_EXECUTION_WAVE.json`` (executable via ``fractalpus bus launch --manifest``)
- Updated ``.ops/intent_archaeology/INTENT_GAP_REPORT.md`` with exact wave plan.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import posixpath
import re
from typing import Any
import uuid

from fractalpus.architect.wave_compiler import (
    BUS_MANIFEST_SCHEMA_VERSION,
    compile_parallel_wave,
)
from fractalpus.architect.wave_partitioner import (
    _compile_disjoint_globs,
    _make_slug,
    _verify_all_lanes_disjoint,
)
from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.intent_archaeology.airgap import (
    assert_public_plan_airgap,
    ensure_airgap_exclude,
    resolve_airgap_dir,
)
from fractalpus.intent_archaeology.audit_pipeline import (
    ACTIONABLE_VERDICTS,
    AUDIT_REPORT_JSON_FILENAME,
    INTENT_GAP_REPORT_FILENAME,
    RecoveredRequirementV1,
    VerdictState,
    _atomic_write_json,
    _atomic_write_text,
    chunk_prompts_lossless,
    load_prompts_corpus,
    render_intent_gap_report,
)

ACTION_PLAN_FILENAME = "ACTION_PLAN.json"
EXECUTION_WAVE_MANIFEST_FILENAME = "MANIFEST_EXECUTION_WAVE.json"
DEFAULT_SNIPER_MAX_FILES = 20

_SUBSYSTEM_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _load_sniper_max_files(repo_root: Path) -> int:
    try:
        from scripts import config_loader

        cfg = config_loader.load_config(repo_root)
        topo = cfg.get("topology") if isinstance(cfg, Mapping) else None
        if isinstance(topo, Mapping) and topo.get("sniper_max_files") is not None:
            val = int(topo["sniper_max_files"])
            if val >= 1:
                return val
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_SNIPER_MAX_FILES


def _subsystem_bucket(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/").lstrip("./")
    parts = [p for p in norm.split("/") if p]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}" if parts[0] in ("fractalpus", "src", "packages", "apps") else parts[0]
    return parts[0] if parts else "root"


def _default_organs_for_requirement(req: RecoveredRequirementV1) -> list[str]:
    organs = list(req.recommended_organs)
    baseline = [
        "architect.wave_compile",
        "epistemic.arrival_tablets",
        f"jev.{HOSTED_JEV_MODEL_ID}",
        "deliverable_qa_gate",
    ]
    if req.verdict == VerdictState.REPEATED_FRICTION:
        baseline.insert(0, "auto_composer.smartscript_v2")
    if req.verdict == VerdictState.HOLLOWED_OUT:
        baseline.insert(0, "role.skeptic_e_plus_a_minus")
    for item in baseline:
        if item not in organs:
            organs.append(item)
    return organs


def _render_execution_lane_brief(
    *,
    slot: str,
    title: str,
    stage: int,
    role: str,
    owned_globs: Sequence[str],
    depends_on: Sequence[str],
    requirements: Sequence[RecoveredRequirementV1],
    rejected_paths: Sequence[str],
    topology_mode: str,
) -> str:
    lines = [
        f"# Execution Lane `{slot}` — {title}",
        "",
        f"- **Topology:** `{topology_mode}` | **Stage:** `{stage}` | **Role:** `{role}`",
        f"- **Owned Globs (Disjoint):** {', '.join(f'`{g}`' for g in owned_globs)}",
        f"- **Depends On:** {', '.join(f'`{d}`' for d in depends_on) if depends_on else 'none'}",
        "",
        "## Recovered Gaps Assigned To This Lane",
    ]
    for req in requirements:
        lines.append(
            f"- **`{req.req_id}` (`{req.verdict.value}`, `{req.priority}`, repeats={req.repeat_count}):** "
            f"{req.title} — {req.summary}"
        )
        if req.receipts:
            refs = ", ".join(f"`{r.format_ref()}`" for r in req.receipts)
            lines.append(f"  - Evidence: {refs}")
        if req.hollowing_risks:
            lines.append(f"  - Hollowing Guardrails: {'; '.join(req.hollowing_risks)}")

    if rejected_paths:
        lines.extend(["", "## Rejected Paths (NEVER Re-Propose)"])
        for rp in rejected_paths:
            lines.append(f"- {rp}")

    lines.extend([
        "",
        "## Fractalpus Living-Organism Execution Contract",
        "1. Run C5 Arrival Tablets (`fractalpus epistemic tablets`) before editing to load cone invariants.",
        "2. For `REPEATED_FRICTION` items, graduate a permanent `smartscript.v2` portal (`fractalpus compose portal --graduate`).",
        f"3. Use hosted `{HOSTED_JEV_MODEL_ID}` 3-outcome gates for semantic checks; never substitute mock-tautologies or regex proxies.",
        "4. Verify live behavior (including Ghost Hands live UI/CLI verification where applicable) and seal with `fractalpus deliverable-qa verify`.",
        "",
    ])
    return "\n".join(lines)


def _normalize_target_file(raw: str) -> str:
    cleaned = str(raw or "").replace("\\", "/").strip().lstrip("./")
    if not cleaned or cleaned.startswith("/") or ".." in Path(cleaned).parts:
        return ""
    return cleaned


def compile_intent_action_plan(
    repo_root: str | Path,
    *,
    audit_payload: Mapping[str, Any] | None = None,
    audit_json_path: str | Path | None = None,
    raw_prompts: Sequence[Any] | None = None,
    parent_cid: str = "",
    epic_issue: int | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Compile verified actionable gaps into sanitized ``ACTION_PLAN.json`` & ``MANIFEST_EXECUTION_WAVE.json``."""
    root = Path(repo_root).resolve()
    lock_receipt = ensure_airgap_exclude(root, create_dir=not dry_run)
    airgap_dir = resolve_airgap_dir(root)

    # Load raw prompts for coverage receipt + fail-closed public airgap leak verification.
    corpus_prompts = list(raw_prompts) if raw_prompts is not None else load_prompts_corpus(root)
    if corpus_prompts and isinstance(corpus_prompts[0], Mapping):
        from fractalpus.intent_archaeology.harvesters import HarvestedPromptV1

        typed_prompts = [HarvestedPromptV1.from_dict(p) for p in corpus_prompts]
    elif corpus_prompts and not hasattr(corpus_prompts[0], "source_harness"):
        from fractalpus.intent_archaeology.harvesters import HarvestedPromptV1

        typed_prompts = [
            HarvestedPromptV1(
                prompt_id=f"raw:{idx}",
                source_harness="unknown",
                session_id="raw",
                timestamp_utc="1970-01-01T00:00:00Z",
                text=str(p),
                char_len=len(str(p)),
            )
            for idx, p in enumerate(corpus_prompts)
        ]
    else:
        typed_prompts = list(corpus_prompts)

    _chunks, corpus_coverage = chunk_prompts_lossless(typed_prompts)

    # Load audit payload from argument or disk
    resolved_audit: Mapping[str, Any]
    if audit_payload is not None:
        resolved_audit = audit_payload
    else:
        src_path = Path(audit_json_path) if audit_json_path is not None else (airgap_dir / AUDIT_REPORT_JSON_FILENAME)
        if not src_path.is_file():
            raise FileNotFoundError(
                f"Audit report not found at {src_path}. Run `fractalpus recover-intent audit` first."
            )
        resolved_audit = json.loads(src_path.read_text(encoding="utf-8-sig"))

    all_reqs: list[RecoveredRequirementV1] = []
    for item in resolved_audit.get("requirements") or ():
        if isinstance(item, RecoveredRequirementV1):
            all_reqs.append(item)
        elif isinstance(item, Mapping):
            all_reqs.append(RecoveredRequirementV1.from_dict(item))

    actionable_reqs = [r for r in all_reqs if r.verdict in ACTIONABLE_VERDICTS]
    realized_reqs = [r for r in all_reqs if r.verdict == VerdictState.REALIZED_LIVE]

    # Collect rejected paths globally
    rejected_paths: list[str] = []
    for rp in resolved_audit.get("rejected_paths") or ():
        s = str(rp).strip()
        if s and s not in rejected_paths:
            rejected_paths.append(s)
    for req in all_reqs:
        for rp in req.rejected_paths:
            if rp not in rejected_paths:
                rejected_paths.append(rp)

    # Gather target files per requirement (split existing vs net-new files)
    existing_targets: list[str] = []
    net_new_targets: list[str] = []
    file_to_reqs: dict[str, list[RecoveredRequirementV1]] = {}
    fileless_reqs: list[RecoveredRequirementV1] = []

    for req in actionable_reqs:
        valid_files: list[str] = []
        for raw_f in req.target_files:
            norm_f = _normalize_target_file(raw_f)
            if not norm_f:
                continue
            valid_files.append(norm_f)
            file_to_reqs.setdefault(norm_f, []).append(req)
            disk_path = (root / norm_f).resolve()
            if disk_path.is_relative_to(root) and disk_path.is_file():
                if norm_f not in existing_targets:
                    existing_targets.append(norm_f)
            else:
                if norm_f not in net_new_targets:
                    net_new_targets.append(norm_f)
        if not valid_files:
            fileless_reqs.append(req)

    # Assign deterministic placeholder module path for fileless DROPPED/REPEATED_FRICTION items
    for req in fileless_reqs:
        slug = _SUBSYSTEM_SLUG_RE.sub("_", req.req_id.lower()).strip("_") or "gap"
        synth_path = f"recovered_gaps/{slug}.py"
        file_to_reqs.setdefault(synth_path, []).append(req)
        if synth_path not in net_new_targets:
            net_new_targets.append(synth_path)

    all_target_files = sorted(set(existing_targets) | set(net_new_targets))
    subsystems = sorted({_subsystem_bucket(f) for f in all_target_files})
    sniper_max_files = _load_sniper_max_files(root)
    topology_mode = (
        "sniper"
        if (0 < len(all_target_files) <= sniper_max_files and len(subsystems) <= 1)
        else "four_tier_swarm"
    )

    # Reuse fractalpus.architect.wave_compiler for existing repo files (AST conflict cones + Stage-0 strangler)
    architect_wave: dict[str, Any] | None = None
    compiled_lanes_raw: list[dict[str, Any]] = []
    cone_audit: dict[str, Any] = {
        "safe_for_parallel_dispatch": True,
        "cone_count": 0,
        "overall_risk_band": "low",
        "high_risk_pairs": [],
    }

    if existing_targets:
        architect_wave = compile_parallel_wave(
            root,
            epic_description="Recover-Intent Actionable Gap Execution Wave",
            target_files=existing_targets,
            epic_issue=epic_issue,
            parent_cid=parent_cid,
            granularity="micro",
            dry_run=True,
            include_tests=True,
            emit_ledger=False,
            prefer_native=False,
        )
        cone_audit = dict(architect_wave.get("stage2_cone_audit") or cone_audit)
        for ln in [
            *(architect_wave.get("stage0_strangler_lanes") or ()),
            *(architect_wave.get("micro_lanes") or ()),
        ]:
            compiled_lanes_raw.append({
                "slot": f"recover-{ln['slot']}",
                "stage": int(ln.get("stage", 3)),
                "is_stage0_strangler_lane": bool(ln.get("is_stage0_strangler_lane", False)),
                "role": str((ln.get("squad_binding") or {}).get("role") or "builder"),
                "files": sorted(set(ln.get("files") or ())),
                "depends_on": [f"recover-{d}" for d in (ln.get("depends_on") or ())],
            })

    # Add disjoint lanes for net-new files (grouped by subsystem so zero overlap with existing files)
    assigned_files = {f for ln in compiled_lanes_raw for f in ln["files"]}
    remaining_new = sorted(f for f in net_new_targets if f not in assigned_files)
    new_groups: dict[str, list[str]] = {}
    for f in remaining_new:
        new_groups.setdefault(_subsystem_bucket(f), []).append(f)

    for idx, (subsys, grp_files) in enumerate(sorted(new_groups.items()), start=1):
        slug = _make_slug(posixpath.basename(subsys) or subsys)
        compiled_lanes_raw.append({
            "slot": f"recover-new-{idx:02d}-{slug}",
            "stage": 3,
            "is_stage0_strangler_lane": False,
            "role": "builder",
            "files": sorted(grp_files),
            "depends_on": [],
        })

    # Compile strictly disjoint globs & verify 0 overlaps fail-closed using fractalpus.architect!
    lane_file_groups = [ln["files"] for ln in compiled_lanes_raw]
    compiled_globs = _compile_disjoint_globs(lane_file_groups) if lane_file_groups else []
    named_globs = [
        (compiled_lanes_raw[i]["slot"], list(compiled_globs[i]))
        for i in range(len(compiled_lanes_raw))
    ]
    if named_globs:
        _verify_all_lanes_disjoint(named_globs)

    run_id = f"recover-intent-wave-{uuid.uuid4().hex[:10]}"
    briefs_dir = airgap_dir / "lane_briefs"
    lane_level = "L2" if topology_mode == "four_tier_swarm" else "L3"

    public_lanes: list[dict[str, Any]] = []
    bus_conversations: list[dict[str, Any]] = []

    for i, ln in enumerate(compiled_lanes_raw):
        globs = list(compiled_globs[i])
        lane_reqs: list[RecoveredRequirementV1] = []
        seen_rids: set[str] = set()
        for f in ln["files"]:
            for r in file_to_reqs.get(f, ()):
                if r.req_id not in seen_rids:
                    seen_rids.add(r.req_id)
                    lane_reqs.append(r)

        req_titles = "; ".join(r.title for r in lane_reqs[:3]) or ", ".join(ln["files"][:2])
        title = f"Recover Intent ({ln['slot']}): {req_titles}"
        brief_md = _render_execution_lane_brief(
            slot=ln["slot"],
            title=title,
            stage=ln["stage"],
            role=ln["role"],
            owned_globs=globs,
            depends_on=ln["depends_on"],
            requirements=lane_reqs,
            rejected_paths=rejected_paths,
            topology_mode=topology_mode,
        )
        brief_file = briefs_dir / f"{ln['slot']}.md"
        worker_out = airgap_dir / "runs" / run_id / ln["slot"]

        # Public-safe lane summary (relative paths only — zero machine-local home paths!)
        public_lanes.append({
            "slot": ln["slot"],
            "title": title,
            "stage": ln["stage"],
            "level": lane_level,
            "role": ln["role"],
            "is_stage0_strangler_lane": ln["is_stage0_strangler_lane"],
            "files": ln["files"],
            "owned_globs": globs,
            "depends_on": ln["depends_on"],
            "requirement_ids": [r.req_id for r in lane_reqs],
            "recommended_organs": sorted({
                o for r in lane_reqs for o in _default_organs_for_requirement(r)
            }),
        })

        conv: dict[str, Any] = {
            "slot": ln["slot"],
            "title": title,
            "level": lane_level,
            "role": ln["role"],
            "stage": ln["stage"],
            "is_stage0_strangler_lane": ln["is_stage0_strangler_lane"],
            "depends_on": ln["depends_on"],
            "owned_globs": globs,
            "files": ln["files"],
            "brief_file": brief_file.as_posix(),
            "output_dir": worker_out.as_posix(),
            "brief_markdown": brief_md,
            "requirement_ids": [r.req_id for r in lane_reqs],
        }
        if parent_cid:
            conv["parent_conversation_id"] = parent_cid
        if epic_issue is not None and str(epic_issue).strip().lstrip("#").isdigit():
            conv["epic_issue"] = int(str(epic_issue).strip().lstrip("#"))
        bus_conversations.append(conv)

    # Build sanitized public-safe ACTION_PLAN.json (safe for GitHub issues / PR blueprints!)
    coverage_dict = (
        dict(resolved_audit["coverage"])
        if isinstance(resolved_audit.get("coverage"), Mapping)
        else corpus_coverage.to_dict()
    )
    action_plan: dict[str, Any] = {
        "schema_version": "RecoverIntentActionPlanV1",
        "run_id": run_id,
        "topology_mode": topology_mode,
        "sniper_max_files": sniper_max_files,
        "disjoint_verified": True,
        "overlap_count": 0,
        "coverage": coverage_dict,
        "summary": {
            "total_requirements": len(all_reqs),
            "actionable_gaps": len(actionable_reqs),
            "realized_live": len(realized_reqs),
            "target_file_count": len(all_target_files),
            "subsystem_count": len(subsystems),
            "lane_count": len(public_lanes),
        },
        "actionable_requirements": [
            {
                "req_id": r.req_id,
                "title": r.title,
                "summary": r.summary,
                "verdict": r.verdict.value,
                "repeat_count": r.repeat_count,
                "priority": r.priority,
                "target_files": list(r.target_files),
                "hollowing_risks": list(r.hollowing_risks),
                "receipts": [rc.to_dict() for rc in r.receipts],
                "recommended_organs": _default_organs_for_requirement(r),
            }
            for r in actionable_reqs
        ],
        "rejected_paths": rejected_paths,
        "architect_cone_audit": cone_audit,
        "lanes": public_lanes,
    }

    # FAIL-CLOSED PUBLIC AIRGAP GATE before emitting ACTION_PLAN.json or MANIFEST_EXECUTION_WAVE.json!
    airgap_verdict = assert_public_plan_airgap(action_plan, typed_prompts)
    # Also verify lane briefs themselves carry no secret/prompt leaks (excluding local brief_file paths)
    assert_public_plan_airgap(
        [c["brief_markdown"] for c in bus_conversations],
        typed_prompts,
    )

    execution_manifest: dict[str, Any] = {
        "schema_version": BUS_MANIFEST_SCHEMA_VERSION,
        "run_id": run_id,
        "auto_role_layer": lane_level,
        "parent_conversation_id": parent_cid,
        "repo_root": root.as_posix(),
        "metadata": {
            "pipeline": "recover_intent_execution_wave",
            "topology_mode": topology_mode,
            "sniper_max_files": sniper_max_files,
            "parallelism_mode": "unlimited",
            "disjoint_verified": True,
            "overlap_count": 0,
            "public_airgap_verified": True,
            "coverage": coverage_dict,
        },
        "tags": ["recover-intent", "execution-wave", topology_mode],
        "conversations": bus_conversations,
    }
    if epic_issue is not None and str(epic_issue).strip().lstrip("#").isdigit():
        execution_manifest["epic_issue"] = int(str(epic_issue).strip().lstrip("#"))

    action_plan_path = airgap_dir / ACTION_PLAN_FILENAME
    manifest_path = airgap_dir / EXECUTION_WAVE_MANIFEST_FILENAME
    report_md_path = airgap_dir / INTENT_GAP_REPORT_FILENAME

    written: dict[str, Any] = {"briefs": []}
    if not dry_run:
        for conv in bus_conversations:
            bp = Path(conv["brief_file"])
            written["briefs"].append(_atomic_write_text(bp, conv["brief_markdown"]))
        written["action_plan"] = _atomic_write_json(action_plan_path, action_plan)
        written["manifest"] = _atomic_write_json(manifest_path, execution_manifest)

        # Re-render INTENT_GAP_REPORT.md with exact wave launch plan
        plan_view = {
            "topology_mode": topology_mode,
            "manifest_path": manifest_path.as_posix(),
            "lanes": public_lanes,
        }
        updated_md = render_intent_gap_report(resolved_audit, plan_payload=plan_view)
        written["report_md"] = _atomic_write_text(report_md_path, updated_md)

    return {
        "ok": True,
        "dry_run": dry_run,
        "run_id": run_id,
        "topology_mode": topology_mode,
        "sniper_max_files": sniper_max_files,
        "disjoint_verified": True,
        "overlap_count": 0,
        "lane_count": len(public_lanes),
        "coverage": coverage_dict,
        "airgap_lock": lock_receipt.to_dict(),
        "public_airgap_verdict": airgap_verdict.to_dict(),
        "action_plan_path": action_plan_path.as_posix(),
        "manifest_path": manifest_path.as_posix(),
        "report_md_path": report_md_path.as_posix(),
        "action_plan": action_plan,
        "execution_manifest": execution_manifest,
        "written_artifacts": written,
    }


__all__ = [
    "ACTION_PLAN_FILENAME",
    "DEFAULT_SNIPER_MAX_FILES",
    "EXECUTION_WAVE_MANIFEST_FILENAME",
    "compile_intent_action_plan",
]
