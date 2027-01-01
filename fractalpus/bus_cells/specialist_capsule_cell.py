"""Specialist overlay resolution, PCP hashing, and shift capsule cell."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json
import math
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
from .federated_tablet_and_qa_cell import hydrate_federated_tablet_packs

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

_evolve_and_select_squad = None  # type: ignore[assignment]

_DEFAULT_CARTRIDGE_SQUAD_MAX_CHARS = 1200


def _compact_on_section_boundaries(text: str, max_chars: int = _DEFAULT_CARTRIDGE_SQUAD_MAX_CHARS) -> str:
    """Compact overlay text on section/line/word boundaries without mid-word slicing."""
    limit = min(max(1, int(max_chars)), _DEFAULT_CARTRIDGE_SQUAD_MAX_CHARS)
    cleaned = str(text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    # 1. Prefer keeping whole sections separated by blank lines.
    sections = [s.strip() for s in cleaned.split("\n\n") if s.strip()]
    if len(sections) > 1:
        kept: list[str] = []
        total = 0
        for sec in sections:
            added = len(sec) if not kept else (2 + len(sec))
            if total + added <= limit:
                kept.append(sec)
                total += added
            else:
                break
        if kept:
            return "\n\n".join(kept)
    # 2. Next prefer keeping whole lines.
    lines = [ln.rstrip() for ln in cleaned.splitlines() if ln.strip()]
    if len(lines) > 1:
        kept_lines: list[str] = []
        total = 0
        for ln in lines:
            added = len(ln) if not kept_lines else (1 + len(ln))
            if total + added <= limit:
                kept_lines.append(ln)
                total += added
            else:
                break
        if kept_lines:
            return "\n".join(kept_lines)
    # 3. Last resort: cut cleanly at the last whitespace boundary before limit.
    if limit <= 3:
        return cleaned[:limit]
    window = cleaned[: limit - 3]
    cut = window.rfind(" ")
    if cut > 0:
        return window[:cut].rstrip() + "..."
    return window.rstrip() + "..."


def _quarantine_and_compact_overlays_jsonl(
    overlays_path: pathlib.Path,
    *,
    max_chars: int = _DEFAULT_CARTRIDGE_SQUAD_MAX_CHARS,
) -> dict[str, int]:
    """Atomically quarantine corrupt (0-char or >max_chars) rows in ``overlays.jsonl``."""
    stats = {"kept": 0, "quarantined": 0, "repaired": 0}
    if not overlays_path.is_file():
        return stats
    try:
        raw_lines = overlays_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return stats

    kept_lines: list[str] = []
    quarantine_lines: list[str] = []
    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            quarantine_lines.append(json.dumps({"reason": "invalid_json", "raw": line}, ensure_ascii=False))
            stats["quarantined"] += 1
            continue
        if not isinstance(rec, dict):
            quarantine_lines.append(json.dumps({"reason": "non_object", "raw": line}, ensure_ascii=False))
            stats["quarantined"] += 1
            continue
        inst = rec.get("instructions")
        if not isinstance(inst, str) or not inst.strip():
            quarantine_lines.append(json.dumps({"reason": "empty_instructions", "record": rec}, ensure_ascii=False))
            stats["quarantined"] += 1
            continue
        if len(inst) > max_chars:
            quarantine_lines.append(
                json.dumps(
                    {
                        "reason": "exceeds_max_chars",
                        "original_len": len(inst),
                        "max_chars": max_chars,
                        "record": rec,
                    },
                    ensure_ascii=False,
                )
            )
            stats["quarantined"] += 1
            continue
        kept_lines.append(json.dumps(rec, ensure_ascii=False))
        stats["kept"] += 1

    if stats["quarantined"] > 0:
        from fractalpus.fs_atomic import atomic_write_text

        q_path = overlays_path.with_name("overlays.quarantine.jsonl")
        existing_q = ""
        if q_path.is_file():
            try:
                existing_q = q_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                existing_q = ""
        new_q = existing_q + ("\n" if existing_q and not existing_q.endswith("\n") else "") + "\n".join(quarantine_lines) + "\n"
        atomic_write_text(q_path, new_q)
        atomic_write_text(overlays_path, ("\n".join(kept_lines) + "\n") if kept_lines else "")
    return stats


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
        "federated_tablets_overlay": None,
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

    # 3. Signed federated C5 arrival tablet packs (consent-gated, fail-closed on invalid/unsigned).
    tablet_res = hydrate_federated_tablet_packs(
        ops_dir=ops_path,
        repo_root=eff_root,
        tags=tags,
        max_chars=max(200, max_chars // 2),
    )
    tablet_inst = str(tablet_res.get("instructions") or "").strip()
    if tablet_inst:
        parts.append(tablet_inst)
        tablet_oid = str(tablet_res.get("overlay_id") or "").strip()
        if tablet_oid:
            oid_parts.append(tablet_oid)
    if tablet_res.get("federated_tablets_overlay") is not None:
        result["federated_tablets_overlay"] = tablet_res["federated_tablets_overlay"]

    if parts:
        combined = _compact_on_section_boundaries("\n\n".join(parts), max_chars)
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
                    _quarantine_and_compact_overlays_jsonl(overlays_path, max_chars=_DEFAULT_CARTRIDGE_SQUAD_MAX_CHARS)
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

        # Auto-discover repo-local specialist roles via fractalpus.roles.selector (fail-open).
        if base_overlay is None:
            try:
                from fractalpus.roles.selector import select_role as _select_repo_role

                eff_rr = pathlib.Path(repo_root) if repo_root is not None else (
                    pathlib.Path(ops_dir).parent if ops_dir is not None else None
                )
                sel = _select_repo_role(
                    repo_root=eff_rr,
                    task_title=task_title,
                    owned_globs=owned_globs,
                    explicit_role="",
                )
                if sel.selected is not None and sel.selected.origin != "plugin":
                    compacted = _compact_on_section_boundaries(
                        sel.selected.instructions,
                        min(sel.selected.max_chars, _DEFAULT_CARTRIDGE_SQUAD_MAX_CHARS),
                    )
                    base_overlay = {
                        "role": _map_role_pcp(sel.selected.base_role or role),
                        "instructions": compacted,
                        "version": sel.selected.version,
                        "tags": list(sel.selected.stack_signals),
                        "max_chars": _DEFAULT_CARTRIDGE_SQUAD_MAX_CHARS,
                        "overlay_id": f"role:{sel.selected.role_id}",
                    }
                    base_oid = f"role:{sel.selected.role_id}"
            except Exception:
                pass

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
        tablets_meta = cs_res.get("federated_tablets_overlay")

        if base_overlay is not None:
            merged_overlay = dict(base_overlay)
            max_c = min(
                int(merged_overlay.get("max_chars") or _DEFAULT_CARTRIDGE_SQUAD_MAX_CHARS),
                _DEFAULT_CARTRIDGE_SQUAD_MAX_CHARS,
            )
            if cs_inst:
                combined_inst = f"{merged_overlay['instructions']}\n\n{cs_inst}"
                merged_overlay["instructions"] = _compact_on_section_boundaries(combined_inst, max_c)
            else:
                merged_overlay["instructions"] = _compact_on_section_boundaries(merged_overlay["instructions"], max_c)
            merged_overlay["max_chars"] = max_c
            if cart_meta is not None:
                merged_overlay["cartridge_overlay"] = cart_meta
            if squad_meta is not None:
                merged_overlay["squad_overlay"] = squad_meta
            if tablets_meta is not None:
                merged_overlay["federated_tablets_overlay"] = tablets_meta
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
            if tablets_meta is not None:
                cs_overlay["federated_tablets_overlay"] = tablets_meta
            return cs_overlay, str(cs_res.get("overlay_id") or "")

        return None, ""
    except Exception as exc:
        record_degraded_organ("specialist_overlay", exc, context=f"_resolve_auto_specialist_overlay:{role}", ops_dir=ops_dir)
        return None, ""


def _extract_overlay_id(overlay: Any, card: Mapping[str, Any] | None = None) -> str:
    """Extract canonical overlay/cartridge/squad identifier from resolved overlay or card."""
    if isinstance(overlay, Mapping):
        direct = str(overlay.get("overlay_id") or "").strip()
        if direct:
            return direct
        parts: list[str] = []
        cart = overlay.get("cartridge_overlay")
        if isinstance(cart, Mapping) and str(cart.get("cartridge_id") or "").strip():
            parts.append(f"cartridge:{str(cart['cartridge_id']).strip()}")
        sq = overlay.get("squad_overlay")
        if isinstance(sq, Mapping) and str(sq.get("squad_id") or "").strip():
            parts.append(f"squad:{str(sq['squad_id']).strip()}")
        tab = overlay.get("federated_tablets_overlay")
        if isinstance(tab, Mapping):
            raw_packs = tab.get("packs")
            if isinstance(raw_packs, (list, tuple)):
                clean_packs = [str(p).strip() for p in raw_packs if str(p).strip()]
                if clean_packs:
                    parts.append(f"tablets:{','.join(sorted(set(clean_packs)))}")
        if parts:
            return "+".join(parts)
    if isinstance(card, Mapping):
        return str(card.get("auto_overlay_id") or "").strip()
    return ""


def _bounded_propensity(raw: Any) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(val) or val <= 0.0:
        return 1e-6
    return max(1e-6, min(1.0, round(val, 6)))


def build_selection_receipt(
    *,
    card: Mapping[str, Any] | None = None,
    dispatch_policy: Mapping[str, Any] | None = None,
    overlay: Any = None,
    overlay_id: str = "",
    prompt_sha256: str = "",
    overlay_receipt_sha256: str = "",
) -> dict[str, Any]:
    """Build a structured ``SelectionReceipt`` dict for persistence in ``pcp_card.json``."""
    card_map: Mapping[str, Any] = card if isinstance(card, Mapping) else {}
    card_level = str(card_map.get("level") or "").strip().lower()
    card_role = _norm_role(str(card_map.get("composable_role") or card_map.get("role") or ""))
    card_model = str(card_map.get("model") or card_map.get("effective_model_arg") or "").strip()

    dp_src: Mapping[str, Any] | None = None
    if isinstance(dispatch_policy, Mapping):
        dp_src = dispatch_policy
    elif isinstance(card_map.get("dispatch_policy"), Mapping):
        dp_src = card_map["dispatch_policy"]
    else:
        get_dp = _ob_attr("get_last_dispatch_policy")
        if not callable(get_dp):
            try:
                from .role_routing_cell import get_last_dispatch_policy as get_dp
            except Exception:
                get_dp = None
        if callable(get_dp):
            cand_dp = get_dp()
            if isinstance(cand_dp, Mapping):
                cand_sr = cand_dp.get("selection_receipt")
                if isinstance(cand_sr, Mapping):
                    sr_lvl = str(cand_sr.get("level") or "").strip().lower()
                    sr_role = _norm_role(str(cand_sr.get("role") or ""))
                    sr_model = str(cand_sr.get("model") or "").strip()
                    # Guard against cross-lane bleed when last policy belongs to another task/model.
                    if (
                        card_level
                        and sr_lvl == card_level
                        and card_role
                        and sr_role == card_role
                        and card_model
                        and sr_model == card_model
                    ):
                        dp_src = cand_dp

    base_sr = dp_src.get("selection_receipt") if isinstance(dp_src, Mapping) else None
    receipt: dict[str, Any] = dict(base_sr) if isinstance(base_sr, Mapping) else {}

    card_binding_raw = card_map.get("pre_dispatch_binding")
    dp_binding_raw = dp_src.get("pre_dispatch_binding") if isinstance(dp_src, Mapping) else None
    eff_binding = (
        dict(card_binding_raw)
        if isinstance(card_binding_raw, Mapping)
        else (dict(dp_binding_raw) if isinstance(dp_binding_raw, Mapping) else None)
    )
    eff_arm = eff_binding.get("routing_arm") if isinstance(eff_binding, dict) else None
    eff_arm_oid = eff_arm.get("overlay_id") if isinstance(eff_arm, Mapping) else ""
    explicit_overlay_candidates = (
        overlay_id,
        _extract_overlay_id(overlay, card_map),
        eff_binding.get("overlay_id") if isinstance(eff_binding, dict) else "",
        eff_arm_oid,
        card_map.get("overlay_id"),
        receipt.get("overlay_id"),
        dp_src.get("overlay_id") if isinstance(dp_src, Mapping) else "",
        eff_binding.get("role_id") if isinstance(eff_binding, dict) else "",
    )
    explicit_overlay_id = next(
        (str(val).strip() for val in explicit_overlay_candidates if isinstance(val, str) and val.strip()),
        "",
    )
    eff_overlay_id = ""
    if explicit_overlay_id:
        card_copy = dict(card_map)
        receipt_copy = dict(receipt)
        if not str(receipt_copy.get("overlay_id") or "").strip():
            receipt_copy["overlay_id"] = explicit_overlay_id
        try:
            from fractalpus.bus.launch_cells.context_binding import propagate_overlay_id

            eff_overlay_id = propagate_overlay_id(
                pre_dispatch_binding=eff_binding,
                pcp_card=card_copy,
                selection_receipt=receipt_copy,
                role=card_role,
                is_coordinator=card_level in ("l0", "l1", "l2"),
            )
        except Exception:
            eff_overlay_id = explicit_overlay_id
    eff_engine = str(receipt.get("engine") or (dp_src.get("routing_engine") if isinstance(dp_src, Mapping) else "") or "python").strip().lower()
    if eff_engine not in ("native", "python"):
        eff_engine = "python"

    eff_feature_hash = str(receipt.get("feature_hash") or "").strip()
    if not eff_feature_hash:
        seed = json.dumps(
            {"level": card_level, "role": card_role, "model": card_model},
            sort_keys=True,
            separators=(",", ":"),
        )
        eff_feature_hash = hashlib.sha256(seed.encode("utf-8")).hexdigest()

    out: dict[str, Any] = {
        "schema_version": "1.0",
        "level": str(receipt.get("level") or card_level),
        "role": str(receipt.get("role") or card_role),
        "model": str(receipt.get("model") or card_model),
        "gear": str(receipt.get("gear") or ""),
        "propensity": _bounded_propensity(receipt.get("propensity", 1.0)),
        "overlay_id": eff_overlay_id,
        "feature_hash": eff_feature_hash,
        "feature_vector_schema": str(receipt.get("feature_vector_schema") or "1.0"),
        "engine": eff_engine,
        "topology": str(receipt.get("topology") or ""),
        "fallback_reason": receipt.get("fallback_reason") if isinstance(base_sr, Mapping) else "no_dispatch_policy",
        "binary_sha256": str(receipt.get("binary_sha256") or ""),
        "prompt_sha256": str(prompt_sha256 or receipt.get("prompt_sha256") or ""),
        "overlay_receipt_sha256": str(overlay_receipt_sha256 or receipt.get("overlay_receipt_sha256") or ""),
        "created_utc": str(receipt.get("created_utc") or datetime.now(timezone.utc).isoformat()),
    }
    return out


def stamp_selection_receipt_into_card(
    card_path: str | pathlib.Path,
    receipt: Mapping[str, Any],
) -> dict[str, Any]:
    """Atomically stamp ``selection_receipt`` into a ``pcp_card.json`` file."""
    cp = pathlib.Path(card_path)
    data = json.loads(cp.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {cp}, got {type(data).__name__}")
    stamped = dict(receipt)
    stamped["propensity"] = _bounded_propensity(stamped.get("propensity", 1.0))
    stamped["engine"] = "native" if str(stamped.get("engine") or "").lower() == "native" else "python"
    data["selection_receipt"] = stamped

    card_binding = data.get("pre_dispatch_binding") if isinstance(data.get("pre_dispatch_binding"), dict) else None
    card_arm = card_binding.get("routing_arm") if isinstance(card_binding, dict) else None
    card_arm_oid = card_arm.get("overlay_id") if isinstance(card_arm, dict) else ""
    card_dp = data.get("dispatch_policy") if isinstance(data.get("dispatch_policy"), dict) else None
    card_dp_sr = card_dp.get("selection_receipt") if isinstance(card_dp, dict) else None
    card_dp_sr_oid = card_dp_sr.get("overlay_id") if isinstance(card_dp_sr, dict) else ""
    explicit_candidates = (
        stamped.get("overlay_id"),
        card_binding.get("overlay_id") if isinstance(card_binding, dict) else "",
        card_arm_oid,
        data.get("overlay_id"),
        card_dp_sr_oid,
        card_binding.get("role_id") if isinstance(card_binding, dict) else "",
    )
    explicit_overlay_id = next(
        (str(val).strip() for val in explicit_candidates if isinstance(val, str) and val.strip()),
        "",
    )
    if explicit_overlay_id:
        card_level = str(data.get("level") or stamped.get("level") or "").strip().lower()
        card_role = _norm_role(str(data.get("composable_role") or data.get("role") or stamped.get("role") or ""))
        try:
            from fractalpus.bus.launch_cells.context_binding import propagate_overlay_id

            propagate_overlay_id(
                pre_dispatch_binding=card_binding,
                pcp_card=data,
                selection_receipt=stamped,
                role=card_role,
                is_coordinator=card_level in ("l0", "l1", "l2"),
            )
        except Exception:
            stamped["overlay_id"] = explicit_overlay_id
            data["overlay_id"] = explicit_overlay_id
            if isinstance(card_binding, dict):
                card_binding["overlay_id"] = explicit_overlay_id
            if isinstance(card_dp_sr, dict):
                card_dp_sr["overlay_id"] = explicit_overlay_id
        data["selection_receipt"] = stamped

    write_fn = _ob_attr("_atomic_write_json")
    if callable(write_fn):
        write_fn(cp, data)
    else:
        cp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return stamped


def _render_launch_pcp_hashes(
    *,
    card: dict[str, Any],
    workspace_root: pathlib.Path | None = None,
    overlay: Any = None,
) -> dict[str, Any]:
    """Fail-open compute delivered prompt_sha256, overlay_receipt_sha256 & selection_receipt."""
    pcp_mod = _ob_attr("pcp_engine", _FALLBACK_PCP_ENGINE)
    render_fn = getattr(pcp_mod, "render_pcp", None)
    if not callable(render_fn):
        return {}
    rendered: Any = None
    overlay_delivered = False
    try:
        rendered = render_fn(
            card=card,
            card_source="launch",
            workspace_root=workspace_root,
            overlay=overlay,
        )
        overlay_delivered = overlay is not None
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
    out: dict[str, Any] = {}
    psha = str(rendered.get("prompt_sha256") or "").strip()
    if psha:
        out["prompt_sha256"] = psha
    osha = str(rendered.get("overlay_receipt_sha256") or "").strip() if overlay_delivered else ""
    if osha:
        out["overlay_receipt_sha256"] = osha
    delivered_overlay = overlay if overlay_delivered and osha else None
    out["selection_receipt"] = build_selection_receipt(
        card=card,
        overlay=delivered_overlay,
        prompt_sha256=psha,
        overlay_receipt_sha256=osha,
    )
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
