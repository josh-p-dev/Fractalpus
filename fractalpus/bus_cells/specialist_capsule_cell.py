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
    record_degraded_organ,
    render_capsule_injection as _FALLBACK_RENDER_CAPSULE_INJECTION,
    save_shift_capsule as _FALLBACK_SAVE_SHIFT_CAPSULE,
    verify_shift_capsule as _FALLBACK_VERIFY_SHIFT_CAPSULE,
)

try:
    from fractalpus.cartridges.composer import list_cartridges as _list_cartridges
    from fractalpus.cartridges.verifier import verify_cartridge as _verify_cartridge
except Exception as _exc:
    record_degraded_organ("cartridges", _exc, context="specialist_capsule_cell.import", emit_stderr=False)
    _list_cartridges = None  # type: ignore[assignment]
    _verify_cartridge = None  # type: ignore[assignment]

try:
    from fractalpus.squads.speciation_engine import resolve_squad_for_task as _resolve_squad_for_task
except Exception as _exc:
    record_degraded_organ("squads.speciation_engine", _exc, context="specialist_capsule_cell.import", emit_stderr=False)
    _resolve_squad_for_task = None  # type: ignore[assignment]

try:
    from fractalpus.specialization.squads import evolve_and_select_squad as _evolve_and_select_squad
except Exception as _exc:
    record_degraded_organ("specialization.squads", _exc, context="specialist_capsule_cell.import", emit_stderr=False)
    _evolve_and_select_squad = None  # type: ignore[assignment]

_DEFAULT_CARTRIDGE_SQUAD_MAX_CHARS = 1200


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


def _resolve_cartridge_and_squad_overlays(
    *,
    ops_dir: pathlib.Path | None,
    repo_root: pathlib.Path | None = None,
    role: str,
    task_title: str = "",
    task_family: str = "",
    owned_globs: list[str] | tuple[str, ...] = (),
    tags: list[str] | tuple[str, ...] = (),
    max_chars: int = _DEFAULT_CARTRIDGE_SQUAD_MAX_CHARS,
) -> dict[str, Any]:
    """Fail-open discovery of verified Domain Cartridges (<ops_dir>/cartridges/) and evolved squads."""
    result: dict[str, Any] = {
        "instructions": "",
        "cartridge_overlay": None,
        "squad_overlay": None,
        "overlay_id": "",
    }
    if ops_dir is None:
        return result
    ops_path = pathlib.Path(ops_dir)
    if not ops_path.is_dir():
        return result

    norm_role = _norm_role(role)
    core_role = _map_role_pcp(role)
    tf_norm = str(task_family or "").strip().lower()
    tag_set = {str(t).strip().lower() for t in (tags or ()) if str(t).strip()}
    query_tokens = tag_set | ({tf_norm} if tf_norm else set())
    parts: list[str] = []
    oid_parts: list[str] = []

    # 1. Verified Domain Cartridges under <ops_dir>/cartridges/
    cartridges_dir = ops_path / "cartridges"
    if cartridges_dir.is_dir() and _list_cartridges is not None and _verify_cartridge is not None:
        try:
            listing = _list_cartridges(search_dir=cartridges_dir)
            discovered = listing.get("discovered") if isinstance(listing, Mapping) else []
            for item in discovered or ():
                if not isinstance(item, Mapping):
                    continue
                cpath_str = str(item.get("path") or "").strip()
                if not cpath_str:
                    continue
                cpath = pathlib.Path(cpath_str)
                if not cpath.is_file():
                    continue
                ver = _verify_cartridge(cpath)
                if not getattr(ver, "ok", False):
                    continue
                raw_cart = json.loads(cpath.read_text(encoding="utf-8-sig"))
                if not isinstance(raw_cart, Mapping):
                    continue
                cart_tags = {str(t).strip().lower() for t in (raw_cart.get("domain_tags") or ()) if str(t).strip()}
                cart_overlays = raw_cart.get("overlays") or ()
                matched_insts: list[str] = []
                matched_oids: list[str] = []
                for ov in cart_overlays:
                    if not isinstance(ov, Mapping):
                        continue
                    inst = str(ov.get("instructions") or "").strip()
                    if not inst:
                        continue
                    ov_role_raw = str(ov.get("base_role_affinity") or ov.get("role") or "").strip()
                    if ov_role_raw:
                        ov_norm = _norm_role(ov_role_raw)
                        ov_core = _map_role_pcp(ov_role_raw)
                        if ov_norm != norm_role and ov_core != core_role:
                            continue
                    ov_tags = {
                        str(t).strip().lower()
                        for t in (ov.get("tags") or ov.get("applicability_task_families") or ())
                        if str(t).strip()
                    }
                    # Match if cartridge/overlay shares domain tags or has no restrictive tags
                    if query_tokens and (cart_tags or ov_tags) and not (query_tokens & (cart_tags | ov_tags)):
                        continue
                    matched_insts.append(inst)
                    ov_id = str(ov.get("overlay_id") or ov.get("id") or "").strip()
                    if ov_id:
                        matched_oids.append(ov_id)
                if matched_insts:
                    cart_id = str(raw_cart.get("cartridge_id") or cpath.stem)
                    combined_cart = "\n".join(matched_insts)[: max(200, max_chars // 2)]
                    parts.append(f"[Cartridge:{cart_id}]\n{combined_cart}")
                    oid_parts.append(f"cartridge:{cart_id}")
                    result["cartridge_overlay"] = {
                        "cartridge_id": cart_id,
                        "name": str(raw_cart.get("name") or cart_id),
                        "version": str(raw_cart.get("version") or "1.0.0"),
                        "bundle_sha256": str(raw_cart.get("bundle_sha256") or ""),
                        "overlay_ids": matched_oids,
                    }
                    break
        except Exception as exc:
            record_degraded_organ("cartridges", exc, context="_resolve_cartridge_and_squad_overlays", ops_dir=ops_path)

    # 2. Evolved Squads via resolve_squad_for_task / evolve_and_select_squad (read-only)
    eff_root = pathlib.Path(repo_root).resolve() if repo_root is not None else ops_path.parent
    squads_jsonl = ops_path / "specialization" / "squads.jsonl"
    if squads_jsonl.is_file():
        try:
            squad = None
            query_title = str(task_title or task_family or "").strip()
            if _resolve_squad_for_task is not None and (query_title or owned_globs):
                squad = _resolve_squad_for_task(
                    eff_root,
                    query_title or "general",
                    owned_globs=tuple(str(g) for g in (owned_globs or ())),
                    include_shadow=True,
                )
            if squad is None and _evolve_and_select_squad is not None and (query_title or owned_globs):
                evo = _evolve_and_select_squad(
                    task_title=query_title or "general",
                    brief_text="",
                    owned_globs=tuple(str(g) for g in (owned_globs or ())),
                    store_dir=ops_path / "specialization",
                    persist=False,
                    repo_root=eff_root,
                )
                if isinstance(evo, Mapping) and evo.get("action") != "birthed":
                    squad = evo.get("squad")
            if squad is not None:
                members = getattr(squad, "members", ()) or ()
                chosen_member = None
                for m in members:
                    m_role = str(getattr(m, "base_role", "") or "").strip()
                    if _norm_role(m_role) == norm_role or _map_role_pcp(m_role) == core_role:
                        chosen_member = m
                        break
                if chosen_member is None and members:
                    chosen_member = members[0]
                delta = str(getattr(chosen_member, "instructions_delta", "") or "").strip() if chosen_member else ""
                if delta:
                    sq_id = str(getattr(squad, "squad_id", "") or "squad")
                    parts.append(f"[Squad:{sq_id}]\n{delta[: max(200, max_chars // 2)]}")
                    oid_parts.append(f"squad:{sq_id}")
                    result["squad_overlay"] = {
                        "squad_id": sq_id,
                        "version": str(getattr(squad, "version", "") or "1.0"),
                        "state": str(getattr(squad, "state", "") or ""),
                        "topology_mode": str(getattr(squad, "topology_mode", "") or ""),
                        "member_slot": str(getattr(chosen_member, "slot_suffix", "") or ""),
                    }
        except Exception as exc:
            record_degraded_organ("squad_speciation", exc, context="_resolve_cartridge_and_squad_overlays", ops_dir=ops_path)

    if parts:
        combined = "\n\n".join(parts)
        if len(combined) > max_chars:
            combined = combined[: max_chars - 3].rstrip() + "..."
        result["instructions"] = combined
        result["overlay_id"] = "+".join(oid_parts)
    return result


def _resolve_auto_specialist_overlay(
    *,
    ops_dir: pathlib.Path | None,
    role: str,
    task_family: str = "",
    tags: list[str] | tuple[str, ...] = (),
    explicit_overlay: Any = None,
    spec_info: Mapping[str, Any] | None = None,
    disabled: bool = False,
    repo_root: pathlib.Path | None = None,
    task_title: str = "",
    owned_globs: list[str] | tuple[str, ...] = (),
) -> tuple[Any, str]:
    """Fail-open resolution of promoted ACTIVE specialist overlay + verified cartridges/squads for PCP injection."""
    if explicit_overlay is not None:
        oid = str(explicit_overlay.get("overlay_id", "")) if isinstance(explicit_overlay, dict) else ""
        return explicit_overlay, oid
    if disabled or os.environ.get("FRACTALPUS_DISABLE_AUTO_OVERLAY", "").strip() == "1":
        return None, ""
    try:
        base_overlay: dict[str, Any] | None = None
        base_oid = ""

        if isinstance(spec_info, Mapping):
            direct_ov = spec_info.get("overlay")
            if isinstance(direct_ov, Mapping):
                converted = _overlay_record_to_pcp_dict(direct_ov, role)
                if converted is not None:
                    base_overlay, base_oid = converted

        if base_overlay is None:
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

            if latest_by_id:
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

                if active_by_id:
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
                                    base_overlay, base_oid = converted
                                    break

                    if base_overlay is None:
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

                        if best_rec is not None:
                            converted = _overlay_record_to_pcp_dict(best_rec, role)
                            if converted is not None:
                                base_overlay, base_oid = converted

        # Auto-discover verified Domain Cartridges and evolved Squads alongside overlays.jsonl.
        cs_res = _resolve_cartridge_and_squad_overlays(
            ops_dir=ops_dir,
            repo_root=repo_root,
            role=role,
            task_title=task_title,
            task_family=task_family,
            owned_globs=owned_globs,
            tags=tags,
        )
        cs_inst = str(cs_res.get("instructions") or "").strip()
        cart_meta = cs_res.get("cartridge_overlay")
        squad_meta = cs_res.get("squad_overlay")

        if base_overlay is not None:
            merged_overlay = dict(base_overlay)
            if cs_inst:
                max_c = int(merged_overlay.get("max_chars") or 2400)
                combined_inst = f"{merged_overlay['instructions']}\n\n{cs_inst}"
                if len(combined_inst) > max_c:
                    combined_inst = combined_inst[: max_c - 3].rstrip() + "..."
                merged_overlay["instructions"] = combined_inst
            if cart_meta is not None:
                merged_overlay["cartridge_overlay"] = cart_meta
            if squad_meta is not None:
                merged_overlay["squad_overlay"] = squad_meta
            merged_oid = base_oid or str(cs_res.get("overlay_id") or "")
            return merged_overlay, merged_oid

        if cs_inst:
            cs_overlay: dict[str, Any] = {
                "role": _map_role_pcp(role),
                "instructions": cs_inst,
                "version": "1.0",
                "tags": [str(t).strip() for t in (tags or ()) if str(t).strip()],
                "max_chars": _DEFAULT_CARTRIDGE_SQUAD_MAX_CHARS,
            }
            if cart_meta is not None:
                cs_overlay["cartridge_overlay"] = cart_meta
            if squad_meta is not None:
                cs_overlay["squad_overlay"] = squad_meta
            return cs_overlay, str(cs_res.get("overlay_id") or "")

        return None, ""
    except Exception as exc:
        record_degraded_organ("specialist_overlay", exc, context=f"_resolve_auto_specialist_overlay:{role}", ops_dir=ops_dir)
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
