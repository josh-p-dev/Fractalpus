"""Arena/friction/scar gap collection and next-wave plan generation."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
import hashlib

from ._common import (
    _facade,
    SCHEMA_VERSION,
    _CLOSED_STATUSES,
    _DEFAULT_CORE_ROLES,
    _DOMAIN_DEFAULT_GLOBS,
    _FRICTION_KEYWORD_GLOBS,
    _INACTIVE_SCAR_STATES,
    _PRIORITY_RANK,
    _REPO_PATH_RE,
    _ROLE_ID_RE,
    _SEVERITY_RANK,
    _iter_jsonl_safe,
    _normalize_priority,
    _read_json_safe,
    _sha256_canonical,
    _slugify,
    _utc_now_iso,
)
from .evolution_steps import _resolve_friction_candidates_path
from .glob_lanes import (
    _has_glob_meta,
    normalize_glob,
    partition_disjoint_lanes,
    verify_lanes_disjoint,
)

def _glob_matches_repo(pattern: str, repo_path: Path) -> bool:
    """Return True iff at least one real file or directory in ``repo_path`` matches ``pattern``."""
    norm = _facade("normalize_glob", normalize_glob)(pattern)
    if not norm or not repo_path.is_dir():
        return False
    if norm.startswith("/") or any(seg == ".." for seg in norm.split("/")):
        return False
    if norm == "**":
        try:
            next(repo_path.iterdir())
            return True
        except (StopIteration, OSError):
            return False
    if not _facade("_has_glob_meta", _has_glob_meta)(norm):
        return (repo_path / norm).exists()
    if norm.endswith("/**") and not _facade("_has_glob_meta", _has_glob_meta)(norm[:-3]):
        base_dir = repo_path / norm[:-3]
        if not base_dir.is_dir():
            return False
        try:
            next(base_dir.iterdir())
            return True
        except (StopIteration, OSError):
            return False
    try:
        for _ in repo_path.glob(norm):
            return True
    except (OSError, ValueError):
        return False
    return False


def _ground_extracted_paths(
    paths: Sequence[str],
    repo_path: Path | None,
) -> list[str]:
    """Keep extracted repo paths; when ``repo_path`` is set, ground to existing paths or parent dirs."""
    grounded: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        norm = _facade("normalize_glob", normalize_glob)(raw)
        if not norm:
            continue
        if repo_path is None:
            if norm not in seen:
                seen.add(norm)
                grounded.append(norm)
            continue
        if _facade("_glob_matches_repo", _glob_matches_repo)(norm, repo_path):
            if norm not in seen:
                seen.add(norm)
                grounded.append(norm)
            continue
        parts = norm.split("/")
        if len(parts) >= 2 and not _facade("_has_glob_meta", _has_glob_meta)(norm):
            parent_glob = f"{'/'.join(parts[:-1])}/**"
            if _facade("_glob_matches_repo", _glob_matches_repo)(parent_glob, repo_path) and parent_glob not in seen:
                seen.add(parent_glob)
                grounded.append(parent_glob)
    return grounded


def _extract_repo_paths(text: str) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _facade("_REPO_PATH_RE", _REPO_PATH_RE).finditer(text.replace("\\", "/")):
        norm = _facade("normalize_glob", normalize_glob)(match.group(1))
        if norm and norm not in seen:
            seen.add(norm)
            found.append(norm)
    return found


def _collect_arena_gaps(
    ops_path: Path,
    *,
    repo_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Inspect arena trajectory/receipt files under ``ops_dir`` for open failures."""
    candidate_files: list[Path] = []
    arena_dir = ops_path / "arena"
    if arena_dir.is_dir():
        candidate_files.extend(sorted(arena_dir.glob("*.jsonl")))
        candidate_files.extend(sorted(arena_dir.glob("*.json")))
    for extra_name in ("arena_trajectory.jsonl", "singularity_arena_trajectory.jsonl"):
        extra = ops_path / extra_name
        if extra.is_file():
            candidate_files.append(extra)

    gaps: list[dict[str, Any]] = []
    seen_gap_ids: set[str] = set()

    def _add_gap(
        *,
        gap_id: str,
        source_path: str,
        domain: int | None,
        task_id: str,
        reason: str,
        severity: str,
        owned_globs: Sequence[str],
    ) -> None:
        if gap_id in seen_gap_ids:
            return
        seen_gap_ids.add(gap_id)
        norm_globs = [_facade("normalize_glob", normalize_glob)(g) for g in owned_globs if _facade("normalize_glob", normalize_glob)(g)]
        if repo_path is not None:
            norm_globs = _facade("_ground_extracted_paths", _ground_extracted_paths)(norm_globs, repo_path)
        if not norm_globs:
            defaults = list(_facade("_DOMAIN_DEFAULT_GLOBS", _DOMAIN_DEFAULT_GLOBS).get(domain or 2, ("fractalpus/arena/**",)))
            norm_globs = (
                [g for g in defaults if _facade("_glob_matches_repo", _glob_matches_repo)(g, repo_path)]
                if repo_path is not None
                else defaults
            )
        gaps.append(
            {
                "gap_id": gap_id,
                "source_path": source_path,
                "domain": domain,
                "task_id": task_id,
                "reason": reason[:240],
                "severity": _facade("_normalize_priority", _normalize_priority)(severity, default="P1"),
                "owned_globs": sorted(set(norm_globs)),
            }
        )

    for file_path in candidate_files:
        records: list[dict[str, Any]]
        if file_path.suffix == ".jsonl":
            records = list(_facade("_iter_jsonl_safe", _iter_jsonl_safe)(file_path))
        else:
            parsed = _facade("_read_json_safe", _read_json_safe)(file_path)
            records = [parsed] if isinstance(parsed, dict) else []

        for row in records:
            if row.get("regressed") is True:
                crit = row.get("critical_regressions") or []
                if isinstance(crit, list) and crit:
                    for item in crit:
                        reason = str(item)
                        gap_id = f"arena-reg-{_facade("_slugify", _slugify)(reason, 24)}"
                        _add_gap(
                            gap_id=gap_id,
                            source_path=str(file_path),
                            domain=None,
                            task_id=str(item),
                            reason=f"Critical arena regression: {reason}",
                            severity="P0",
                            owned_globs=_facade("_extract_repo_paths", _extract_repo_paths)(reason) or ("fractalpus/arena/**",),
                        )
                else:
                    cand_ref = str(row.get("candidate_ref") or row.get("ref") or "candidate")
                    gap_id = f"arena-reg-{_facade("_slugify", _slugify)(cand_ref, 24)}"
                    _add_gap(
                        gap_id=gap_id,
                        source_path=str(file_path),
                        domain=None,
                        task_id=cand_ref,
                        reason=f"Arena regression recorded for {cand_ref}",
                        severity="P0",
                        owned_globs=("fractalpus/arena/**",),
                    )

            domains = row.get("domains")
            if isinstance(domains, list):
                for dom_obj in domains:
                    if not isinstance(dom_obj, Mapping):
                        continue
                    dom_num = dom_obj.get("domain")
                    dom_int = dom_num if isinstance(dom_num, int) and not isinstance(dom_num, bool) else None
                    tasks = dom_obj.get("tasks")
                    if isinstance(tasks, list):
                        for task in tasks:
                            if not isinstance(task, Mapping):
                                continue
                            if task.get("passed") is False:
                                task_id = str(task.get("task_id") or f"domain-{dom_int}")
                                err_text = str(task.get("reason") or task.get("error") or task_id)
                                _add_gap(
                                    gap_id=f"arena-gap-{_facade("_slugify", _slugify)(task_id, 24)}",
                                    source_path=str(file_path),
                                    domain=dom_int,
                                    task_id=task_id,
                                    reason=f"Arena task failed: {err_text}",
                                    severity="P1",
                                    owned_globs=(
                                        _facade("_extract_repo_paths", _extract_repo_paths)(err_text)
                                        or _facade("_DOMAIN_DEFAULT_GLOBS", _DOMAIN_DEFAULT_GLOBS).get(dom_int or 2, ("fractalpus/arena/**",))
                                    ),
                                )
                    elif (
                        isinstance(dom_obj.get("pass_rate"), (int, float))
                        and not isinstance(dom_obj.get("pass_rate"), bool)
                        and float(dom_obj["pass_rate"]) < 1.0
                    ):
                        gap_id = f"arena-domain-{dom_int or 'unknown'}"
                        _add_gap(
                            gap_id=gap_id,
                            source_path=str(file_path),
                            domain=dom_int,
                            task_id=gap_id,
                            reason=f"Domain {dom_int} pass_rate={float(dom_obj['pass_rate']):.3f}<1.0",
                            severity="P1",
                            owned_globs=_facade("_DOMAIN_DEFAULT_GLOBS", _DOMAIN_DEFAULT_GLOBS).get(dom_int or 2, ("fractalpus/arena/**",)),
                        )

    gaps.sort(key=lambda g: (_facade("_PRIORITY_RANK", _PRIORITY_RANK).get(g["severity"], 99), g["gap_id"]))
    return gaps[:20]


def _infer_friction_globs(
    signature: str,
    skeleton: str,
    fingerprint: str,
    *,
    repo_path: Path | None = None,
) -> list[str]:
    del fingerprint  # Never fabricate non-existent ops/friction/* paths from fingerprints.
    extracted = _facade("_extract_repo_paths", _extract_repo_paths)(f"{signature} {skeleton}")
    grounded = _facade("_ground_extracted_paths", _ground_extracted_paths)(extracted, repo_path)
    if grounded:
        return grounded
    combined = f"{signature} {skeleton}".lower()
    for keywords, candidate in _facade("_FRICTION_KEYWORD_GLOBS", _FRICTION_KEYWORD_GLOBS):
        if any(kw in combined for kw in keywords):
            if repo_path is not None and _facade("_glob_matches_repo", _glob_matches_repo)(candidate, repo_path):
                return [candidate]
    return []


def _collect_open_friction_specs(
    ops_path: Path,
    *,
    repo_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Collect open friction candidates and Friction-to-PR specs from ``ops_dir/runtime``."""
    specs: list[dict[str, Any]] = []
    runtime_dir = ops_path / "runtime"

    # 1. Explicit spec files under .ops/runtime/friction_specs/*.json
    specs_dir = runtime_dir / "friction_specs"
    if specs_dir.is_dir():
        for spec_path in sorted(specs_dir.glob("*.json")):
            data = _facade("_read_json_safe", _read_json_safe)(spec_path)
            if not isinstance(data, Mapping):
                continue
            status = str(data.get("status") or "open").strip().lower()
            if status in _facade("_CLOSED_STATUSES", _CLOSED_STATUSES):
                continue
            spec_id = str(data.get("spec_id") or data.get("id") or spec_path.stem)
            target_files = data.get("target_files") or data.get("owned_globs") or []
            if isinstance(target_files, str):
                target_files = [target_files]
            globs = [_facade("normalize_glob", normalize_glob)(str(p)) for p in target_files if _facade("normalize_glob", normalize_glob)(str(p))]
            if repo_path is not None and globs:
                globs = _facade("_ground_extracted_paths", _ground_extracted_paths)(globs, repo_path)
            if not globs:
                extracted = _facade("_extract_repo_paths", _extract_repo_paths)(
                    f"{data.get('title') or ''} {data.get('summary') or ''}"
                )
                globs = _facade("_ground_extracted_paths", _ground_extracted_paths)(extracted, repo_path)
            specs.append(
                {
                    "spec_id": spec_id,
                    "fingerprint": str(data.get("fingerprint") or _facade("_slugify", _slugify)(spec_id, 16)),
                    "signature": str(data.get("signature") or data.get("title") or spec_id),
                    "command_skeleton": str(data.get("command_skeleton") or "")[:160],
                    "occurrences": int(data.get("occurrences") or 1),
                    "severity": _facade("_normalize_priority", _normalize_priority)(data.get("severity") or data.get("priority"), "P1"),
                    "status": status,
                    "target_globs": sorted(set(globs)),
                }
            )

    # 2. Deduplicated candidates from unified friction_candidates.jsonl path
    cand_path = _facade("_resolve_friction_candidates_path", _resolve_friction_candidates_path)(ops_path)
    if cand_path.is_file():
        counts: Counter[str] = Counter()
        latest: dict[str, dict[str, Any]] = {}
        for row in _facade("_iter_jsonl_safe", _iter_jsonl_safe)(cand_path):
            status = str(row.get("status") or "").strip().lower()
            if status in _facade("_CLOSED_STATUSES", _CLOSED_STATUSES):
                continue
            sig = str(row.get("signature") or row.get("tool_name") or "unknown").strip()
            skel = str(row.get("command_skeleton") or row.get("command") or "").strip()
            fp = str(
                row.get("fingerprint")
                or hashlib.sha256(f"{sig}|{skel}".encode("utf-8")).hexdigest()[:16]
            )
            counts[fp] += 1
            latest[fp] = row

        for fp, count in counts.most_common(20):
            row = latest[fp]
            sig = str(row.get("signature") or row.get("tool_name") or "unknown").strip()
            skel = str(row.get("command_skeleton") or row.get("command") or "").strip()
            sev = "P1" if count >= 3 else "P2"
            globs = _facade("_infer_friction_globs", _infer_friction_globs)(sig, skel, fp, repo_path=repo_path)
            specs.append(
                {
                    "spec_id": f"friction-{_facade("_slugify", _slugify)(fp, 16)}",
                    "fingerprint": fp,
                    "signature": sig,
                    "command_skeleton": skel[:160],
                    "occurrences": count,
                    "severity": sev,
                    "status": "open",
                    "target_globs": sorted(set(globs)),
                }
            )

    specs.sort(
        key=lambda s: (
            _facade("_PRIORITY_RANK", _PRIORITY_RANK).get(str(s["severity"]), 99),
            -int(s["occurrences"]),
            str(s["spec_id"]),
        )
    )
    return specs[:20]


def _collect_top_scars(
    ops_path: Path,
    graveyard_report: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Collect highest-impact active graveyard scars from report and index."""
    by_key: dict[str, dict[str, Any]] = {}

    def _ingest_scar(raw: Mapping[str, Any]) -> None:
        state = str(raw.get("state") or raw.get("status") or "active").strip().lower()
        if raw.get("active") is False or state in _facade("_INACTIVE_SCAR_STATES", _INACTIVE_SCAR_STATES):
            return
        scar_id = str(raw.get("scar_id") or raw.get("id") or raw.get("fingerprint") or "").strip()
        if not scar_id:
            return
        raw_globs = raw.get("owned_globs") or raw.get("globs") or []
        if isinstance(raw_globs, str):
            raw_globs = [raw_globs]
        globs = [_facade("normalize_glob", normalize_glob)(str(g)) for g in raw_globs if _facade("normalize_glob", normalize_glob)(str(g))]
        if not globs:
            globs = _facade("_extract_repo_paths", _extract_repo_paths)(str(raw.get("file_line") or "").split(":")[0])
        hits = int(raw.get("hit_count") or 0) + int(raw.get("firing_count") or 0)
        entry = {
            "scar_id": scar_id,
            "severity": _facade("_normalize_priority", _normalize_priority)(raw.get("severity"), default="P2"),
            "title": str(raw.get("title") or raw.get("symptom") or scar_id)[:160],
            "antibody_advice": str(raw.get("antibody_advice") or raw.get("do_instead") or "")[:200],
            "hit_count": int(raw.get("hit_count") or 0),
            "firing_count": int(raw.get("firing_count") or 0),
            "impact_score": hits,
            "owned_globs": sorted(set(globs)),
        }
        prev = by_key.get(scar_id)
        if prev is None or entry["impact_score"] >= prev["impact_score"]:
            by_key[scar_id] = entry

    if isinstance(graveyard_report, Mapping):
        for scar in graveyard_report.get("promoted_scars") or []:
            if isinstance(scar, Mapping):
                _ingest_scar(scar)

    index_data = _facade("_read_json_safe", _read_json_safe)(ops_path / "graveyard_scars_index.json")
    if isinstance(index_data, Mapping):
        scars_obj = index_data.get("scars")
        if isinstance(scars_obj, Mapping):
            for scar in scars_obj.values():
                if isinstance(scar, Mapping):
                    _ingest_scar(scar)
        elif isinstance(scars_obj, list):
            for scar in scars_obj:
                if isinstance(scar, Mapping):
                    _ingest_scar(scar)

    ranked = sorted(
        by_key.values(),
        key=lambda s: (
            _facade("_SEVERITY_RANK", _SEVERITY_RANK).get(s["severity"], 99),
            -s["impact_score"],
            s["scar_id"],
        ),
    )
    return ranked[:10]


def _collect_underperforming_slices(
    overlay_report: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    if not isinstance(overlay_report, Mapping):
        return []
    raw_slices = overlay_report.get("slices_mined") or []
    slices: list[dict[str, Any]] = []
    for item in raw_slices:
        if not isinstance(item, Mapping):
            continue
        role_id = str(item.get("role_id") or "").strip()
        task_family = str(item.get("task_family") or "").strip()
        if not role_id or not task_family:
            continue
        slices.append(
            {
                "role_id": role_id,
                "task_family": task_family,
                "n_attempts": int(item.get("n_attempts") or 0),
                "severity_score": float(item.get("severity_score") or 0.0),
                "reasons": list(item.get("reasons") or []),
            }
        )
    slices.sort(key=lambda s: (-s["severity_score"], s["role_id"], s["task_family"]))
    return slices[:10]


def _safe_recommended_role(candidate: str, default: str = "builder") -> str:
    return candidate if candidate in _facade("_DEFAULT_CORE_ROLES", _DEFAULT_CORE_ROLES) else default


def generate_next_wave_plan(
    ops_dir: Path | str,
    *,
    graveyard_report: Mapping[str, Any] | None = None,
    overlay_report: Mapping[str, Any] | None = None,
    shift_report: Mapping[str, Any] | None = None,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    max_lanes: int | None = None,
) -> dict[str, Any]:
    """Synthesize a strictly disjoint, repo-grounded, SHA-256-sealed ``next_wave_plan.json``."""
    del shift_report  # Reserved for caller parity.
    ops_path = Path(ops_dir)
    repo_path_raw = Path(repo_root) if repo_root is not None else None
    repo_path = repo_path_raw if (repo_path_raw is not None and repo_path_raw.is_dir()) else None

    arena_gaps = _facade("_collect_arena_gaps", _collect_arena_gaps)(ops_path, repo_path=repo_path)
    open_friction_specs = _facade("_collect_open_friction_specs", _collect_open_friction_specs)(ops_path, repo_path=repo_path)
    top_scars = _facade("_collect_top_scars", _collect_top_scars)(ops_path, graveyard_report)
    underperforming_slices = _facade("_collect_underperforming_slices", _collect_underperforming_slices)(overlay_report)

    candidate_lanes: list[dict[str, Any]] = []

    for gap in arena_gaps:
        dom = gap.get("domain")
        role = "verifier" if dom == 2 else "builder"
        candidate_lanes.append(
            {
                "lane_id": f"lane-{_facade("_slugify", _slugify)(str(gap['gap_id']), 28)}",
                "title": f"Close arena gap: {gap['task_id']}"[:120],
                "source_kind": "arena_gap",
                "priority": _facade("_normalize_priority", _normalize_priority)(gap.get("severity"), "P1"),
                "owned_globs": list(gap.get("owned_globs") or []),
                "rationale": str(gap.get("reason") or "Arena gap detected."),
                "recommended_role": role,
            }
        )

    for spec in open_friction_specs:
        candidate_lanes.append(
            {
                "lane_id": f"lane-{_facade("_slugify", _slugify)(str(spec['spec_id']), 28)}",
                "title": f"Resolve friction: {spec['signature']}"[:120],
                "source_kind": "friction_spec",
                "priority": _facade("_normalize_priority", _normalize_priority)(spec.get("severity"), "P2"),
                "owned_globs": list(spec.get("target_globs") or []),
                "rationale": (
                    f"{spec['occurrences']} occurrence(s) of {spec['signature']}"
                    + (f" ({spec['command_skeleton']})" if spec.get("command_skeleton") else "")
                ),
                "recommended_role": "builder",
            }
        )

    for scar in top_scars:
        globs = list(scar.get("owned_globs") or [])
        if repo_path is not None and globs:
            globs = _facade("_ground_extracted_paths", _ground_extracted_paths)(globs, repo_path)
        candidate_lanes.append(
            {
                "lane_id": f"lane-scar-{_facade("_slugify", _slugify)(str(scar['scar_id']), 24)}",
                "title": f"Harden graveyard scar: {scar['title']}"[:120],
                "source_kind": "graveyard_scar",
                "priority": _facade("_normalize_priority", _normalize_priority)(scar.get("severity"), "P2"),
                "owned_globs": globs,
                "rationale": str(scar.get("antibody_advice") or scar.get("title") or ""),
                "recommended_role": "verifier",
            }
        )

    for sl in underperforming_slices:
        role_id = str(sl["role_id"])
        task_family = str(sl["task_family"])
        slug = f"{_facade("_slugify", _slugify)(role_id, 12)}-{_facade("_slugify", _slugify)(task_family, 14)}"
        role_globs: list[str] = []
        if _facade("_ROLE_ID_RE", _ROLE_ID_RE).fullmatch(role_id):
            role_glob = f"pcp/roles/{role_id}.md"
            if repo_path is None or _facade("_glob_matches_repo", _glob_matches_repo)(role_glob, repo_path):
                role_globs = [role_glob]
        candidate_lanes.append(
            {
                "lane_id": f"lane-slice-{slug}",
                "title": f"Improve {role_id}/{task_family} slice"[:120],
                "source_kind": "role_slice",
                "priority": "P1" if float(sl["severity_score"]) >= 1.0 else "P2",
                "owned_globs": role_globs,
                "rationale": "; ".join(sl.get("reasons") or ["Underperforming telemetry slice."]),
                "recommended_role": _facade("_safe_recommended_role", _safe_recommended_role)(role_id, default="researcher"),
            }
        )

    ungrounded_candidates: list[dict[str, Any]] = []
    if repo_path is not None:
        grounded_candidates: list[dict[str, Any]] = []
        for lane in candidate_lanes:
            norm_globs = [
                _facade("normalize_glob", normalize_glob)(str(g))
                for g in (lane.get("owned_globs") or [])
                if _facade("normalize_glob", normalize_glob)(str(g))
            ]
            ungrounded_globs = [g for g in norm_globs if not _facade("_glob_matches_repo", _glob_matches_repo)(g, repo_path)]
            is_grounded = bool(norm_globs) and len(ungrounded_globs) == 0
            annotated = dict(lane)
            annotated["owned_globs"] = norm_globs
            annotated["globs_grounded"] = is_grounded
            annotated["ungrounded_globs"] = ungrounded_globs
            if is_grounded:
                grounded_candidates.append(annotated)
            else:
                ungrounded_candidates.append(annotated)
        proposed_lanes = _facade("partition_disjoint_lanes", partition_disjoint_lanes)(grounded_candidates, max_lanes=max_lanes)
        disjoint_ok, conflicts = _facade("verify_lanes_disjoint", verify_lanes_disjoint)(proposed_lanes)
        if not disjoint_ok:
            raise RuntimeError(
                f"Generated next_wave_plan failed disjointness check: {conflicts}"
            )
        any_proposed_ungrounded = any(
            not bool(lane.get("globs_grounded", False)) for lane in proposed_lanes
        )
        ungrounded_lane_count = len(ungrounded_candidates)
        if any_proposed_ungrounded:
            globs_grounded: bool | None = False
            disjoint_verified = False
        elif not proposed_lanes and ungrounded_lane_count > 0:
            globs_grounded = False
            disjoint_verified = True
        else:
            globs_grounded = True
            disjoint_verified = True
    else:
        proposed_lanes = _facade("partition_disjoint_lanes", partition_disjoint_lanes)(candidate_lanes, max_lanes=max_lanes)
        disjoint_ok, conflicts = _facade("verify_lanes_disjoint", verify_lanes_disjoint)(proposed_lanes)
        if not disjoint_ok:
            raise RuntimeError(
                f"Generated next_wave_plan failed disjointness check: {conflicts}"
            )
        globs_grounded = None
        ungrounded_lane_count = 0
        disjoint_verified = True

    plan: dict[str, Any] = {
        "schema_version": _facade("SCHEMA_VERSION", SCHEMA_VERSION),
        "generated_utc": _facade("_utc_now_iso", _utc_now_iso)(),
        "dry_run": bool(dry_run),
        "arena_gaps": arena_gaps,
        "open_friction_specs": open_friction_specs,
        "top_scars": top_scars,
        "underperforming_role_slices": underperforming_slices,
        "proposed_lanes": proposed_lanes,
        "globs_grounded": globs_grounded,
        "ungrounded_lane_count": ungrounded_lane_count,
        "ungrounded_candidates": ungrounded_candidates,
        "disjoint_verified": disjoint_verified,
    }
    plan["plan_sha256"] = _facade("_sha256_canonical", _sha256_canonical)(plan)
    return plan
