"""Specialist overlay resolution, PCP hashing, and shift capsule cell."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import json
import os
import pathlib
from typing import Any

from ._shared import (
    MAX_CAPSULE_CHARS as _FALLBACK_MAX_CAPSULE_CHARS,
    _ob_attr,
    _safe_dict,
    build_shift_capsule as _FALLBACK_BUILD_SHIFT_CAPSULE,
    load_shift_capsule as _FALLBACK_LOAD_SHIFT_CAPSULE,
    pcp_engine as _FALLBACK_PCP_ENGINE,
    render_capsule_injection as _FALLBACK_RENDER_CAPSULE_INJECTION,
    save_shift_capsule as _FALLBACK_SAVE_SHIFT_CAPSULE,
    verify_shift_capsule as _FALLBACK_VERIFY_SHIFT_CAPSULE,
)


def _norm_role(role: str) -> str:
    fn = _ob_attr("normalize_composable_role")
    if callable(fn):
        return fn(role)
    return str(role or "").strip().lower()


def _map_role_pcp(role: str) -> str:
    fn = _ob_attr("_map_role_for_pcp_engine")
    if callable(fn):
        return fn(role)
    return _norm_role(role)


def _is_overlay_record_expired(rec: Mapping[str, Any], now_utc: datetime) -> bool:
    raw_exp = rec.get("expiry_utc")
    if not isinstance(raw_exp, str) or not raw_exp.strip():
        return False
    exp_text = raw_exp.strip()
    if exp_text.endswith("Z"):
        exp_text = exp_text[:-1] + "+00:00"
    try:
        exp_dt = datetime.fromisoformat(exp_text)
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        return exp_dt <= now_utc
    except ValueError:
        return True


def _overlay_record_to_pcp_dict(
    rec: Mapping[str, Any],
    fallback_role: str,
) -> tuple[dict[str, Any], str] | None:
    instructions = rec.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        return None
    raw_affinity = str(rec.get("base_role_affinity") or rec.get("role") or fallback_role or "").strip()
    core_role = _map_role_pcp(raw_affinity or fallback_role)
    raw_tags = rec.get("tags") or rec.get("applicability_task_families") or ()
    if isinstance(raw_tags, str):
        tag_list = [raw_tags.strip()] if raw_tags.strip() else []
    elif isinstance(raw_tags, (list, tuple, set, frozenset)):
        tag_list = [str(t).strip() for t in raw_tags if str(t).strip()]
    else:
        tag_list = []
    overlay_dict: dict[str, Any] = {
        "role": core_role,
        "instructions": str(instructions),
        "version": str(rec.get("version") or "1.0"),
        "tags": tag_list,
    }
    mc = rec.get("max_chars")
    if isinstance(mc, int) and not isinstance(mc, bool) and mc > 0:
        overlay_dict["max_chars"] = mc
    oid = str(rec.get("overlay_id") or "").strip()
    return overlay_dict, oid


def _resolve_auto_specialist_overlay(
    *,
    ops_dir: pathlib.Path | None,
    role: str,
    task_family: str = "",
    tags: list[str] | tuple[str, ...] = (),
    explicit_overlay: Any = None,
    spec_info: Mapping[str, Any] | None = None,
    disabled: bool = False,
) -> tuple[Any, str]:
    """Fail-open resolution of promoted ACTIVE specialist overlay for PCP injection."""
    if explicit_overlay is not None:
        oid = str(explicit_overlay.get("overlay_id", "")) if isinstance(explicit_overlay, dict) else ""
        return explicit_overlay, oid
    if disabled or os.environ.get("FRACTALPUS_DISABLE_AUTO_OVERLAY", "").strip() == "1":
        return None, ""
    try:
        if isinstance(spec_info, Mapping):
            direct_ov = spec_info.get("overlay")
            if isinstance(direct_ov, Mapping):
                converted = _overlay_record_to_pcp_dict(direct_ov, role)
                if converted is not None:
                    return converted

        latest_by_id: dict[str, tuple[int, dict[str, Any]]] = {}
        if ops_dir is not None:
            overlays_path = pathlib.Path(ops_dir) / "specialization" / "overlays.jsonl"
            if overlays_path.is_file():
                with overlays_path.open("r", encoding="utf-8", errors="replace") as fh:
                    for idx, raw_line in enumerate(fh):
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        rec_oid = str(rec.get("overlay_id") or "").strip()
                        key = rec_oid if rec_oid else f"__anon_{idx}"
                        latest_by_id[key] = (idx, rec)

        if not latest_by_id:
            return None, ""

        now_utc = datetime.now(timezone.utc)
        active_by_id: dict[str, tuple[int, dict[str, Any]]] = {}
        for key, (idx, rec) in latest_by_id.items():
            if str(rec.get("state", "")).strip().upper() != "ACTIVE":
                continue
            if _is_overlay_record_expired(rec, now_utc):
                continue
            instructions = rec.get("instructions")
            if not isinstance(instructions, str) or not instructions.strip():
                continue
            active_by_id[key] = (idx, rec)

        if not active_by_id:
            return None, ""

        if isinstance(spec_info, Mapping):
            chosen_candidates: list[str] = []
            single_chosen = str(spec_info.get("chosen_overlay_id") or "").strip()
            if single_chosen:
                chosen_candidates.append(single_chosen)
            raw_chosen_ids = spec_info.get("chosen_overlay_ids")
            if isinstance(raw_chosen_ids, (list, tuple)):
                for item in raw_chosen_ids:
                    cid_s = str(item or "").strip()
                    if cid_s and cid_s not in chosen_candidates:
                        chosen_candidates.append(cid_s)
            for chosen_id in chosen_candidates:
                matched = active_by_id.get(chosen_id)
                if matched is not None:
                    converted = _overlay_record_to_pcp_dict(matched[1], role)
                    if converted is not None:
                        return converted

        norm_role = _norm_role(role)
        core_target_role = _map_role_pcp(role)
        tf_norm = str(task_family or "").strip().lower()
        tag_set = {str(t).strip().lower() for t in (tags or ()) if str(t).strip()}

        best_score: tuple[int, int, int] | None = None
        best_rec: dict[str, Any] | None = None
        for idx, rec in active_by_id.values():
            rec_role_raw = str(rec.get("base_role_affinity") or rec.get("role") or "").strip()
            if not rec_role_raw:
                continue
            rec_norm = _norm_role(rec_role_raw)
            rec_core = _map_role_pcp(rec_role_raw)
            if rec_norm != norm_role and rec_core != core_target_role:
                continue
            raw_fams = rec.get("applicability_task_families") or ()
            if isinstance(raw_fams, str):
                raw_fams = (raw_fams,)
            fam_set = (
                {str(f).strip().lower() for f in raw_fams if str(f).strip()}
                if isinstance(raw_fams, (list, tuple, set, frozenset))
                else set()
            )
            family_match = bool(tf_norm and tf_norm in fam_set)
            tag_match = bool(tag_set and (fam_set & tag_set))
            match_tier = 2 if family_match else (1 if tag_match else 0)
            exact_role_bonus = 1 if rec_norm == norm_role else 0
            score = (match_tier, exact_role_bonus, idx)
            if best_score is None or score > best_score:
                best_score = score
                best_rec = rec

        if best_rec is None:
            return None, ""
        converted = _overlay_record_to_pcp_dict(best_rec, role)
        return converted if converted is not None else (None, "")
    except Exception:
        return None, ""


def _render_launch_pcp_hashes(
    *,
    card: dict[str, Any],
    workspace_root: pathlib.Path | None = None,
    overlay: Any = None,
) -> dict[str, str]:
    """Fail-open compute delivered prompt_sha256 & optional overlay_receipt_sha256 via pcp_engine.render_pcp."""
    pcp_mod = _ob_attr("pcp_engine", _FALLBACK_PCP_ENGINE)
    render_fn = getattr(pcp_mod, "render_pcp", None)
    if not callable(render_fn):
        return {}
    rendered: Any = None
    try:
        rendered = render_fn(
            card=card,
            card_source="launch",
            workspace_root=workspace_root,
            overlay=overlay,
        )
    except Exception:
        if overlay is not None:
            try:
                rendered = render_fn(
                    card=card,
                    card_source="launch",
                    workspace_root=workspace_root,
                    overlay=None,
                )
            except Exception:
                return {}
        else:
            return {}
    if not isinstance(rendered, dict):
        return {}
    out: dict[str, str] = {}
    psha = str(rendered.get("prompt_sha256") or "").strip()
    if psha:
        out["prompt_sha256"] = psha
    osha = str(rendered.get("overlay_receipt_sha256") or "").strip()
    if osha:
        out["overlay_receipt_sha256"] = osha
    return out


def _build_and_save_shift_capsule(
    *,
    ops_dir: pathlib.Path | None,
    repo_root: pathlib.Path | None,
    scope_id: str,
    wave_id: str = "",
    covered_files: list[str] | tuple[str, ...] = (),
    invariants: list[dict[str, Any]] | None = None,
    verified_receipts: list[dict[str, Any]] | None = None,
    blackboard_pointers: list[str] | None = None,
    memory_query: str = "",
) -> dict[str, Any]:
    """Fail-open build, verify, persist, and render a bounded ShiftCapsuleV1 (<= MAX_CAPSULE_CHARS)."""
    build_fn = _ob_attr("build_shift_capsule", _FALLBACK_BUILD_SHIFT_CAPSULE)
    save_fn = _ob_attr("save_shift_capsule", _FALLBACK_SAVE_SHIFT_CAPSULE)
    verify_fn = _ob_attr("verify_shift_capsule", _FALLBACK_VERIFY_SHIFT_CAPSULE)
    render_fn = _ob_attr("render_capsule_injection", _FALLBACK_RENDER_CAPSULE_INJECTION)
    max_chars = int(_ob_attr("MAX_CAPSULE_CHARS", _FALLBACK_MAX_CAPSULE_CHARS))
    if build_fn is None or save_fn is None or verify_fn is None:
        return {}
    if ops_dir is None:
        return {}
    try:
        base_dir = repo_root if repo_root is not None else pathlib.Path.cwd()
        existing_covered: list[str] = []
        for raw in covered_files or ():
            p = pathlib.Path(str(raw))
            cand = p if p.is_absolute() else (base_dir / p)
            if cand.is_file():
                existing_covered.append(str(raw))
        inv_list = list(invariants or [])
        if memory_query:
            recall_fn = _ob_attr("recall_shift_memory")
            recalled = (
                recall_fn(scope_id, memory_query, max_chars=700, limit=5, base_dir=ops_dir / "memory_rollups")
                if callable(recall_fn)
                else ()
            )
            for item in recalled:
                summary = str(item.get("summary") or item.get("text") or "").strip()
                if summary:
                    inv_list.append({"text": summary[:220], "depends_on": []})
        cap = build_fn(
            scope_id=str(scope_id or "shift"),
            wave_id=str(wave_id or "wave"),
            git_head_sha="HEAD",
            covered_files=existing_covered,
            base_dir=base_dir,
            verified_receipts=list(verified_receipts or ()),
            invariants=inv_list,
            blackboard_pointers=list(blackboard_pointers or ()),
            max_chars=max_chars,
        )
        verified = verify_fn(cap, base_dir=base_dir)
        cap_dir = ops_dir / "capsules"
        cap_dir.mkdir(parents=True, exist_ok=True)
        sanitize_fn = _ob_attr("_sanitize_rollup_scope_id")
        safe_scope = sanitize_fn(scope_id) if callable(sanitize_fn) else str(scope_id or "shift")
        cap_path = cap_dir / f"{safe_scope}.json"
        save_fn(cap_path, verified)
        injection = ""
        if render_fn is not None:
            injection = render_fn(verified, max_chars=max_chars)
        return {
            "capsule_path": str(cap_path),
            "capsule_id": verified.capsule_id,
            "freshness_status": verified.freshness_status,
            "injection": injection,
        }
    except Exception:
        return {}


def _load_verified_capsule_injection(
    *,
    ops_dir: pathlib.Path | None,
    repo_root: pathlib.Path | None,
    scope_id: str,
) -> str:
    """Fail-open load, verify, and render a persisted ShiftCapsuleV1 injection string."""
    load_fn = _ob_attr("load_shift_capsule", _FALLBACK_LOAD_SHIFT_CAPSULE)
    verify_fn = _ob_attr("verify_shift_capsule", _FALLBACK_VERIFY_SHIFT_CAPSULE)
    render_fn = _ob_attr("render_capsule_injection", _FALLBACK_RENDER_CAPSULE_INJECTION)
    max_chars = int(_ob_attr("MAX_CAPSULE_CHARS", _FALLBACK_MAX_CAPSULE_CHARS))
    if load_fn is None or verify_fn is None or render_fn is None:
        return ""
    if ops_dir is None or not ops_dir.exists() or not scope_id:
        return ""
    try:
        sanitize_fn = _ob_attr("_sanitize_rollup_scope_id")
        safe_scope = sanitize_fn(scope_id) if callable(sanitize_fn) else str(scope_id or "shift")
        cap_path = ops_dir / "capsules" / f"{safe_scope}.json"
        if not cap_path.is_file():
            return ""
        loaded = load_fn(cap_path)
        verified = verify_fn(loaded, base_dir=repo_root or pathlib.Path.cwd())
        if verified.freshness_status == "tampered":
            return ""
        return render_fn(verified, max_chars=max_chars)
    except Exception:
        return ""


def _resolve_retire_card_metadata(
    cid: str,
    *,
    shifts_dir: pathlib.Path | None = None,
    repo_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Best-effort shift card lookup for retire settlement/telemetry hooks."""
    if not cid:
        return {}
    try:
        load_cards_fn = _ob_attr("_load_shift_cards_map")
        if not callable(load_cards_fn):
            return {}
        cards = load_cards_fn(shifts_dir, repo_root=repo_root)
        return _safe_dict(cards.get(cid))
    except Exception:
        return {}
