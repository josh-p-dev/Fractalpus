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

import json
import posixpath
import re
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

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
    AirgapViolationError,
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
    _normalize_repo_rel_path,
    chunk_prompts_lossless,
    load_prompts_corpus,
    render_intent_gap_report,
    verify_audit_receipts,
)

ACTION_PLAN_FILENAME = "ACTION_PLAN.json"
BOARD_APPLY_PLAN_FILENAME = "BOARD_APPLY_PLAN.json"
EXECUTION_WAVE_MANIFEST_FILENAME = "MANIFEST_EXECUTION_WAVE.json"

_SUBSYSTEM_SLUG_RE = re.compile(r"[^a-z0-9]+")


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


def _normalize_target_file(raw: str, repo_root: Path) -> str:
    if not isinstance(raw, str):
        raise TypeError(f"target_file entry must be a string, got {type(raw).__name__}: {raw!r}")
    cleaned = _normalize_repo_rel_path(raw)
    if not cleaned:
        raise ValueError(f"Empty target_file entry: {raw!r}")
    resolved = (repo_root / cleaned).resolve()
    if not resolved.is_relative_to(repo_root):
        raise ValueError(f"Target file escapes repo_root: {raw!r}")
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
        if not isinstance(audit_payload, Mapping):
            raise ValueError(
                f"audit_payload must be a Mapping, got {type(audit_payload).__name__}."
            )
        resolved_audit = audit_payload
    else:
        src_path = Path(audit_json_path) if audit_json_path is not None else (airgap_dir / AUDIT_REPORT_JSON_FILENAME)
        if not src_path.is_file():
            raise FileNotFoundError(
                f"Audit report not found at {src_path}. Run `fractalpus recover-intent audit` first."
            )
        loaded_audit = json.loads(src_path.read_text(encoding="utf-8-sig"))
        if not isinstance(loaded_audit, Mapping):
            raise ValueError(
                f"Audit report at {src_path} must be a JSON object, got {type(loaded_audit).__name__}."
            )
        resolved_audit = loaded_audit

    if resolved_audit.get("ok") is False:
        raise ValueError(
            f"Refusing to compile plan from failed audit: {resolved_audit.get('error') or 'ok=False'}"
        )

    audit_cov = resolved_audit.get("coverage") if isinstance(resolved_audit.get("coverage"), Mapping) else {}
    raw_claimed_total = audit_cov.get("total_records")
    if raw_claimed_total is None:
        claimed_total = 0
    elif isinstance(raw_claimed_total, bool):
        raise ValueError(
            f"audit coverage 'total_records' must be an integer, got bool ({raw_claimed_total!r})."
        )
    else:
        try:
            claimed_total = int(raw_claimed_total)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"audit coverage 'total_records' must be an integer, got {raw_claimed_total!r}."
            ) from exc
    if claimed_total < 0:
        raise ValueError(
            f"audit coverage 'total_records' must be >= 0, got {claimed_total!r}."
        )
    if claimed_total > 0 and not typed_prompts:
        raise AirgapViolationError(
            f"Refusing to compile plan without raw prompt corpus: audit claims {claimed_total} record(s) "
            "but local corpus is empty/missing, preventing public airgap leak verification."
        )
    if claimed_total > 0 and len(typed_prompts) < claimed_total:
        raise AirgapViolationError(
            f"Corpus mismatch: audit claims {claimed_total} record(s) but only {len(typed_prompts)} loaded."
        )

    raw_requirements = resolved_audit.get("requirements")
    if raw_requirements is not None and (
        not isinstance(raw_requirements, Sequence)
        or isinstance(raw_requirements, (str, bytes, bytearray))
    ):
        raise ValueError(
            f"audit 'requirements' must be a sequence, got {type(raw_requirements).__name__}."
        )

    all_reqs: list[RecoveredRequirementV1] = []
    for idx, item in enumerate(raw_requirements or ()):
        if isinstance(item, RecoveredRequirementV1):
            all_reqs.append(item)
        elif isinstance(item, Mapping):
            all_reqs.append(RecoveredRequirementV1.from_dict(item))
        else:
            raise ValueError(  # noqa: TRY004
                f"audit 'requirements[{idx}]' must be a mapping or RecoveredRequirementV1, "
                f"got {type(item).__name__}."
            )

    # Fail-closed evidence receipt verification before compiling any plan
    receipt_check = verify_audit_receipts(root, all_reqs)
    if not receipt_check["all_receipts_verified"]:
        raise ValueError(
            "Refusing to compile plan with unverified file:line receipts: "
            + json.dumps(receipt_check["unverified_details"][:3])
        )

    actionable_reqs = sorted(
        (r for r in all_reqs if r.verdict in ACTIONABLE_VERDICTS),
        key=lambda r: (str(r.priority), str(r.req_id)),
    )
    realized_reqs = [r for r in all_reqs if r.verdict == VerdictState.REALIZED_LIVE]

    # Collect rejected paths globally in deterministic order
    raw_rejected_paths = resolved_audit.get("rejected_paths")
    if raw_rejected_paths is not None and (
        not isinstance(raw_rejected_paths, Sequence)
        or isinstance(raw_rejected_paths, (str, bytes, bytearray))
    ):
        raise ValueError(
            f"audit 'rejected_paths' must be a sequence, got {type(raw_rejected_paths).__name__}."
        )
    rejected_set: set[str] = set()
    for rp in raw_rejected_paths or ():
        s = str(rp).strip()
        if s:
            rejected_set.add(s)
    for req in all_reqs:
        for rp in req.rejected_paths:
            if rp:
                rejected_set.add(rp)
    rejected_paths = sorted(rejected_set)

    # Gather target files per requirement (split existing vs net-new files; reject fileless/escapes)
    existing_targets: list[str] = []
    net_new_targets: list[str] = []
    file_to_reqs: dict[str, list[RecoveredRequirementV1]] = {}

    for req in actionable_reqs:
        if not req.target_files:
            raise ValueError(
                f"Actionable requirement '{req.req_id}' ({req.verdict.value}) is missing explicit target_files; "
                "refusing to invent synthetic module paths."
            )
        for raw_f in req.target_files:
            norm_f = _normalize_target_file(raw_f, root)
            file_to_reqs.setdefault(norm_f, []).append(req)
            disk_path = (root / norm_f).resolve()
            if disk_path.is_file():
                if norm_f not in existing_targets:
                    existing_targets.append(norm_f)
            else:
                if norm_f not in net_new_targets:
                    net_new_targets.append(norm_f)

    all_target_files = sorted(set(existing_targets) | set(net_new_targets))
    subsystems = sorted({_subsystem_bucket(f) for f in all_target_files})
    topology_mode = (
        "sniper"
        if (bool(all_target_files) and len(subsystems) <= 1)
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
        raw_cone = architect_wave.get("stage2_cone_audit")
        if not isinstance(raw_cone, Mapping) or raw_cone.get("safe_for_parallel_dispatch") is not True:
            raise ValueError(
                "Fail-closed AST conflict cone gate rejected parallel dispatch: "
                f"safe_for_parallel_dispatch={raw_cone.get('safe_for_parallel_dispatch') if isinstance(raw_cone, Mapping) else None!r}"
            )
        cone_audit = dict(raw_cone)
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

    public_lanes.sort(key=lambda item: (int(item["stage"]), str(item["slot"])))
    bus_conversations.sort(key=lambda item: (int(item["stage"]), str(item["slot"])))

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

    # Compute ordered dependency stages so dependent lanes never launch concurrently
    stage0_slots = [c["slot"] for c in bus_conversations if not c.get("depends_on")]
    dependent_slots = [c["slot"] for c in bus_conversations if c.get("depends_on")]
    execution_stages: list[dict[str, Any]] = []
    if stage0_slots:
        execution_stages.append({"stage": 0, "slots": stage0_slots})
    if dependent_slots:
        execution_stages.append({"stage": 1, "slots": dependent_slots, "depends_on_stage": 0})

    # Build board apply-plan schema compatible with `fractalpus board apply-plan --file`
    board_sub_issues: list[dict[str, Any]] = []
    for pl in public_lanes:
        board_sub_issues.append({
            "key": pl["slot"],
            "title": pl["title"],
            "body": (
                f"Recovered intent execution lane (`{pl['slot']}`)\n\n"
                f"- Owned globs: {', '.join(pl['owned_globs'])}\n"
                f"- Requirement IDs: {', '.join(pl['requirement_ids'])}\n"
            ),
            "status": "ready",
            "labels": ["type:feature", f"level:{pl['level']}", "status:ready"],
            "owned_globs": list(pl["owned_globs"]),
        })
    epic_obj: dict[str, Any] = {
        "key": f"recover_intent_{run_id}",
        "title": "Recover-Intent Execution Wave",
        "status": "ready",
        "labels": ["type:epic", "level:L0", "status:ready"],
        "sub_issues": board_sub_issues,
    }
    if epic_issue is not None and str(epic_issue).strip().lstrip("#").isdigit():
        epic_obj["existing_issue"] = int(str(epic_issue).strip().lstrip("#"))
    board_apply_plan: dict[str, Any] = {
        "schema_version": "1.0",
        "epics": [epic_obj] if board_sub_issues else [],
        "standalone_issues": [],
    }
    assert_public_plan_airgap(board_apply_plan, typed_prompts)

    execution_manifest: dict[str, Any] = {
        "schema_version": BUS_MANIFEST_SCHEMA_VERSION,
        "run_id": run_id,
        "auto_role_layer": lane_level,
        "parent_conversation_id": parent_cid,
        "repo_root": root.as_posix(),
        "metadata": {
            "pipeline": "recover_intent_execution_wave",
            "topology_mode": topology_mode,
            "parallelism_mode": "unlimited",
            "disjoint_verified": True,
            "overlap_count": 0,
            "public_airgap_verified": True,
            "coverage": coverage_dict,
            "execution_stages": execution_stages,
        },
        "tags": ["recover-intent", "execution-wave", topology_mode],
        "conversations": bus_conversations,
    }
    if epic_issue is not None and str(epic_issue).strip().lstrip("#").isdigit():
        execution_manifest["epic_issue"] = int(str(epic_issue).strip().lstrip("#"))

    action_plan_path = airgap_dir / ACTION_PLAN_FILENAME
    board_plan_path = airgap_dir / BOARD_APPLY_PLAN_FILENAME
    manifest_path = airgap_dir / EXECUTION_WAVE_MANIFEST_FILENAME
    report_md_path = airgap_dir / INTENT_GAP_REPORT_FILENAME

    written: dict[str, Any] = {"briefs": []}
    if not dry_run:
        for conv in bus_conversations:
            bp = Path(conv["brief_file"])
            written["briefs"].append(_atomic_write_text(bp, conv["brief_markdown"]))
        written["action_plan"] = _atomic_write_json(action_plan_path, action_plan)
        written["board_apply_plan"] = _atomic_write_json(board_plan_path, board_apply_plan)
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
        "disjoint_verified": True,
        "overlap_count": 0,
        "lane_count": len(public_lanes),
        "coverage": coverage_dict,
        "airgap_lock": lock_receipt.to_dict(),
        "public_airgap_verdict": airgap_verdict.to_dict(),
        "action_plan_path": action_plan_path.as_posix(),
        "board_apply_plan_path": board_plan_path.as_posix(),
        "manifest_path": manifest_path.as_posix(),
        "report_md_path": report_md_path.as_posix(),
        "action_plan": action_plan,
        "board_apply_plan": board_apply_plan,
        "execution_manifest": execution_manifest,
        "written_artifacts": written,
    }


__all__ = [
    "ACTION_PLAN_FILENAME",
    "EXECUTION_WAVE_MANIFEST_FILENAME",
    "compile_intent_action_plan",
]
