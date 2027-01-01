"""Pre-dispatch context binding for specialist overlays, capsules, cones, and Ghost Hands."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import sys
from collections.abc import Callable
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf
from fractalpus.slash_command_format import parse_leading_slash_command

_EPHEMERAL_SMARTSCRIPT_NAMES = frozenset({
    "active_do.pin",
    "canary_queue",
    "composable_registry",
    "crystallizer_cursor",
    "pending_pre_invocation_notices",
    "registry",
})
_EPHEMERAL_SMARTSCRIPT_SUBSTRINGS = (
    "-worktrees-",
    "-wt-",
    "-d-wt_",
    "fractalpus-worktrees",
)
_EPHEMERAL_SMARTSCRIPT_SUFFIXES = (".pin", ".smartscript", ".portal")
_EPHEMERAL_HEX_SUFFIX_RE = re.compile(r"-[0-9a-f]{8,}$")


def is_ephemeral_smartscript_name(name: str) -> bool:
    """Return True for ephemeral, hashed, worktree-scoped, or internal-state SmartScript names."""
    low = str(name or "").strip().lower()
    if not low:
        return True
    if low in _EPHEMERAL_SMARTSCRIPT_NAMES:
        return True
    if low.endswith(_EPHEMERAL_SMARTSCRIPT_SUFFIXES):
        return True
    if any(slug in low for slug in _EPHEMERAL_SMARTSCRIPT_SUBSTRINGS):
        return True
    return bool(_EPHEMERAL_HEX_SUFFIX_RE.search(low))


def compact_capability_hints_header(header: str, *, max_smartscripts: int = 12) -> str:
    """Filter ephemeral/hashed SmartScripts from capability hints header lines."""
    if not header:
        return header
    out_lines: list[str] = []
    for line in header.splitlines():
        stripped = line.strip()
        is_sm_line = (
            stripped.startswith(("- SmartScripts active", "SmartScripts active"))
            or "SmartScripts active (" in stripped
        )
        if is_sm_line and ":" in line:
            _, after_colon = line.split(":", 1)
            clean_names: list[str] = []
            seen: set[str] = set()
            for raw_item in after_colon.split(","):
                item = raw_item.strip()
                if not item or is_ephemeral_smartscript_name(item):
                    continue
                key = item.lower()
                if key in seen:
                    continue
                seen.add(key)
                clean_names.append(item)
            if not clean_names or max_smartscripts <= 0:
                continue
            total = len(clean_names)
            if total <= max_smartscripts:
                out_lines.append(
                    f"- SmartScripts active ({total} core): {', '.join(clean_names)}"
                )
            else:
                shown = clean_names[:max_smartscripts]
                more = total - max_smartscripts
                out_lines.append(
                    f"- SmartScripts active ({total} core): {', '.join(shown)} (+{more} more)"
                )
        else:
            out_lines.append(line)
    return "\n".join(out_lines)


def _build_smartscripts_cheat_card(
    resolved_cwd: pathlib.Path | None,
    ops_dir: pathlib.Path | None,
    *,
    max_skills: int = 12,
) -> tuple[str, list[str]]:
    """Build a compact 1-line cheat-card of healthy compiled 3-Gear SmartScripts (fail-open)."""
    try:
        if max_skills <= 0:
            return "", []
        if ops_dir is not None:
            sm_root = pathlib.Path(ops_dir) / "smartscripts"
        elif resolved_cwd is not None:
            sm_root = pathlib.Path(resolved_cwd) / ".ops" / "smartscripts"
        else:
            return "", []

        cap_path = sm_root / "capability_index.json"
        if not cap_path.is_file():
            return "", []
        cap_data = json.loads(cap_path.read_text(encoding="utf-8"))
        if not isinstance(cap_data, dict):
            return "", []

        raw_entries = (
            cap_data.get("skills")
            if isinstance(cap_data.get("skills"), list)
            else cap_data.get("scripts")
        )
        if not isinstance(raw_entries, list):
            return "", []

        seen_ids: set[str] = set()
        items: list[str] = []
        skill_ids: list[str] = []

        for entry in raw_entries:
            if len(skill_ids) >= max_skills:
                break
            if not isinstance(entry, dict):
                continue
            skill_id = str(
                entry.get("skill_id") or entry.get("id") or entry.get("name") or ""
            ).strip()
            if not skill_id or skill_id in seen_ids or is_ephemeral_smartscript_name(skill_id):
                continue

            health_val = entry.get("health_state")
            if health_val is None:
                health_val = entry.get("health")
            if health_val is not None and str(health_val).strip().lower() not in ("healthy", "ok"):
                continue

            try:
                active_path = sm_root / skill_id / "active.json"
                if not active_path.is_file():
                    continue
                active_data = json.loads(active_path.read_text(encoding="utf-8"))
                if not isinstance(active_data, dict) or active_data.get("degraded") is True:
                    continue
                active_ver = active_data.get("active_version")
                if active_ver is None or isinstance(active_ver, bool):
                    continue

                manifest_path = sm_root / skill_id / f"v{active_ver}.manifest.json"
                if not manifest_path.is_file():
                    continue
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(manifest, dict):
                    continue
                if (
                    manifest.get("enabled") is not True
                    or manifest.get("degraded") is True
                    or manifest.get("rollback_disabled") is True
                ):
                    continue
            except (OSError, ValueError, TypeError, KeyError):
                continue

            required_params: list[str] = []
            optional_params: list[str] = []
            raw_schema = manifest.get("input_schema")
            if isinstance(raw_schema, list):
                for param in raw_schema:
                    if not isinstance(param, dict):
                        continue
                    pname = str(param.get("name") or "").strip()
                    if not pname:
                        continue
                    if param.get("required") is True:
                        required_params.append(pname)
                    else:
                        optional_params.append(pname)
            elif isinstance(raw_schema, dict):
                props = raw_schema.get("properties")
                raw_req = raw_schema.get("required")
                req_set = set(raw_req) if isinstance(raw_req, list) else set()
                if isinstance(props, dict):
                    for pname in props:
                        pname_s = str(pname).strip()
                        if not pname_s:
                            continue
                        if pname_s in req_set:
                            required_params.append(pname_s)
                        else:
                            optional_params.append(pname_s)

            if len(required_params) >= 4:
                selected_params = required_params
            else:
                selected_params = required_params + optional_params[: 4 - len(required_params)]

            if selected_params:
                params_str = ", ".join(f"{p}=..." for p in selected_params)
                items.append(f"{skill_id}(--input {params_str})")
            else:
                items.append(f"{skill_id}()")
            seen_ids.add(skill_id)
            skill_ids.append(skill_id)

        if not items:
            return "", []
        return (
            f"3-Gear SmartScripts (S0 Blood + S1 Jev + S2 DeepSeek): {' | '.join(items)} | "
            "depot: depot://library/ci-failure-triage, "
            "depot://hunter/three_gear_review_seal, "
            "depot://hunter/three_gear_shift_pulse, "
            "depot://meta/smartscript-composer, "
            "depot://org/blind-council, "
            "depot://meta/do"
        ), skill_ids
    except (OSError, ValueError, TypeError, KeyError):
        return "", []


def _bind_pre_dispatch_context(
    ob: Any,
    *,
    prompt_text: str,
    slot: str,
    level: str,
    role: str,
    norm_bus_lvl: str,
    task_family: str,
    tags: list[str],
    title: str,
    owned_globs: list[str],
    resolved_cwd: pathlib.Path | None,
    ops_dir: pathlib.Path | None,
    explicit_overlay: Any = None,
    no_auto_overlay: bool = False,
    architect_cones_summary: dict[str, Any] | None = None,
    bridge_result: Any = None,
    specialist_memory_projection: str = "",
    selected_overlay_ids: list[str] | tuple[str, ...] = (),
    squad_id: str = "",
    hat_ids: list[str] | tuple[str, ...] = (),
    specialist_id: str = "",
) -> tuple[str, dict[str, Any], Any, str]:
    """Bind specialist overlay, AST cones, ShiftCapsuleV1, memory cone digest & bridge BEFORE RPC send.

    Preserves leading ``/goal `` at char index 0 for L0 shifts (and ``/swarm`` for child levels).
    Returns ``(bound_prompt, binding_meta, effective_overlay, auto_overlay_id)``.
    """
    sections: list[str] = []
    meta: dict[str, Any] = {}
    effective_overlay: Any = None
    auto_overlay_id = ""
    _is_coord = _lf()._is_coordinator_lane(norm_bus_lvl, role)

    # 1, 3, 4: Run independent pre-dispatch read stages concurrently with fail-open timeout
    resolve_ov = getattr(ob, "_resolve_auto_specialist_overlay", None)
    load_cap = getattr(ob, "_load_verified_capsule_injection", None)
    parallel_stages: dict[str, Callable[[], Any]] = {}

    if callable(resolve_ov) and (not _is_coord or explicit_overlay is not None):
        def _stage_overlay() -> tuple[Any, str]:
            return resolve_ov(
                ops_dir=ops_dir,
                role=role,
                task_family=task_family,
                tags=tags,
                explicit_overlay=explicit_overlay,
                disabled=no_auto_overlay,
                repo_root=resolved_cwd,
                task_title=title,
                owned_globs=owned_globs,
            )
        parallel_stages["overlay"] = _stage_overlay
    elif _is_coord and explicit_overlay is None:
        meta["overlay_suppressed_for_coordinator"] = True
        sections.append(
            "### Coordinator CLI Instinct Card\n"
            "- Launch L1/sniper: `fractalpus bus launch-one --level L1 --role <role> --slot <s> --title \"<t>\" --epic <E> --issue <I> --brief-file <f>` | `fractalpus bus launch-sniper --slot <s> --title \"<t>\" --issue <I> --sniper-file <p> --brief-file <f>`\n"
            "- Retire/tidy/rebind: `fractalpus bus retire --conversation-id <cid> --archive --no-recursive --no-reap-orphans --no-worktree-cleanup` | `fractalpus bus tidy` | `fractalpus bus rebind` | `fractalpus bus directory rebind`\n"
            "- Board verbs: `fractalpus board create|link|transition|close|audit` (e.g. `board transition --issue <I> --status in-review --comment \"PR #<N> (<sha>)\"`)\n"
            "- Daemon ops: `fractalpus autopilot status|start|stop`"
        )

    if callable(load_cap) and ops_dir is not None:
        def _stage_capsule() -> str:
            return str(
                load_cap(
                    ops_dir=ops_dir,
                    repo_root=resolved_cwd or pathlib.Path.cwd(),
                    scope_id=slot,
                )
                or ""
            ).strip()
        parallel_stages["capsule"] = _stage_capsule

    if resolved_cwd is not None and resolved_cwd.exists() and (owned_globs or prompt_text.strip()):
        def _stage_memory_cone() -> str:
            from fractalpus.memory_cone_injector import inject_cone_memory

            cone_res = inject_cone_memory(
                resolved_cwd,
                owned_globs=owned_globs,
                task_context=prompt_text[:500],
                ops_dir=ops_dir,
                record_ledger=False,
            )
            return str(getattr(cone_res, "block", "") or "").strip()
        parallel_stages["memory_cone"] = _stage_memory_cone

    if resolved_cwd is not None and resolved_cwd.exists() and owned_globs:
        def _stage_cone_context() -> dict[str, Any] | None:
            return None
        parallel_stages["cone_context"] = _stage_cone_context

    def _stage_smartscripts_cheat_card() -> tuple[str, list[str]]:
        return _build_smartscripts_cheat_card(resolved_cwd, ops_dir)

    parallel_stages["smartscripts_cheat_card"] = _stage_smartscripts_cheat_card

    stage_results, _stage_tel = _lf()._run_pre_dispatch_stages_parallel(parallel_stages)

    # 1. Resolved specialization overlay (fail-closed RoleBoundaryFirewall validation)
    ov_res = stage_results.get("overlay")
    if isinstance(ov_res, tuple) and len(ov_res) == 2:
        effective_overlay, auto_overlay_id = ov_res
    else:
        effective_overlay, auto_overlay_id = None, ""
    if effective_overlay is not None:
        try:
            pcp_mod = getattr(ob, "pcp_engine", None)
            load_sib = getattr(pcp_mod, "_load_sibling", None)
            role_overlay_mod = load_sib("role_overlay") if callable(load_sib) else None
            if role_overlay_mod is None:
                import role_overlay as role_overlay_mod  # type: ignore[no-redef]
            if isinstance(effective_overlay, dict):
                raw_tags = effective_overlay.get("tags", ())
                tags_val: Any = tuple(raw_tags) if isinstance(raw_tags, list) else raw_tags
                ov_obj = role_overlay_mod.RoleOverlay(
                    role=effective_overlay.get("role", ""),
                    instructions=effective_overlay.get("instructions", ""),
                    max_chars=effective_overlay.get("max_chars", role_overlay_mod.DEFAULT_MAX_OVERLAY_CHARS),
                    version=effective_overlay.get("version", "1.0"),
                    tags=tags_val,
                )
            else:
                ov_obj = effective_overlay
            if not isinstance(ov_obj, role_overlay_mod.RoleOverlay):
                raise role_overlay_mod.OverlayValidationError("overlay must be a RoleOverlay instance or dict")
            if isinstance(ov_obj.max_chars, bool) or not isinstance(ov_obj.max_chars, int) or ov_obj.max_chars <= 0:
                raise role_overlay_mod.OverlayValidationError("overlay.max_chars must be a positive int")
            if ov_obj.max_chars > role_overlay_mod.HARD_MAX_OVERLAY_CHARS:
                raise role_overlay_mod.OverlayValidationError("overlay.max_chars exceeds hard limit")
            eff_max = min(ov_obj.max_chars, role_overlay_mod.HARD_MAX_OVERLAY_CHARS)
            if not isinstance(ov_obj.instructions, str) or len(ov_obj.instructions) > eff_max:
                raise role_overlay_mod.OverlayValidationError("overlay.instructions exceeds max_chars")
            if not isinstance(ov_obj.role, str) or not role_overlay_mod._ROLE_ID_RE.fullmatch(ov_obj.role):
                raise role_overlay_mod.OverlayValidationError("overlay.role must be a valid identifier")
            dynamic_roles = _lf()._discover_dynamic_roles(resolved_cwd)
            core_roles = set(getattr(role_overlay_mod, "_CORE_ROLES_SET", ())) | set(dynamic_roles)
            if core_roles and ov_obj.role.lower() not in core_roles:
                raise role_overlay_mod.OverlayValidationError(f"overlay.role not allowed: {ov_obj.role!r}")
            fw_rcpt = role_overlay_mod.RoleBoundaryFirewall().enforce(ov_obj)
            composed_ov, _ = role_overlay_mod.compose_overlay("", ov_obj)
            if composed_ov.strip():
                header = f"### Specialist Overlay ({auto_overlay_id})" if auto_overlay_id else "### Specialist Overlay"
                sections.append(f"{header}\n{composed_ov.strip()}")
                meta["overlay_id"] = auto_overlay_id or "explicit"
                meta["overlay_sha256"] = hashlib.sha256(composed_ov.encode("utf-8")).hexdigest()[:16]
                meta["overlay_firewall_sha256"] = str(getattr(fw_rcpt, "receipt_sha256", "") or "")
        except Exception as fw_exc:
            meta["overlay_firewall_rejected"] = str(fw_exc)
            print(
                f"[pre-dispatch] warn: specialist overlay rejected by RoleBoundaryFirewall ({fw_exc})",
                file=sys.stderr,
                flush=True,
            )
            effective_overlay = None
            auto_overlay_id = ""

    # 2. AST conflict cones summary
    if isinstance(architect_cones_summary, dict) and architect_cones_summary:
        band = str(architect_cones_summary.get("overall_risk_band") or "low")
        safe = bool(architect_cones_summary.get("safe_for_parallel_dispatch", True))
        max_risk = architect_cones_summary.get("max_risk_score", 0.0)
        edge_cnt = int(architect_cones_summary.get("cross_lane_symbol_edges_count") or 0)
        overlaps = list(architect_cones_summary.get("direct_glob_overlaps") or ())
        sections.append(
            f"### AST Conflict Cones\n- safe_for_parallel_dispatch={safe}, risk_band={band}, "
            f"max_risk={max_risk}, cross_lane_symbol_edges={edge_cnt}, overlaps={len(overlaps)}"
        )
        meta["cones_risk_band"] = band
        meta["cones_safe_parallel"] = safe
        meta["cones_edge_count"] = edge_cnt

    # 3. Verified ShiftCapsuleV1 (deduplicated if already injected in cmd_launch_one)
    cap_inj = str(stage_results.get("capsule") or "").strip()
    if cap_inj:
        meta["capsule_injected"] = True
        meta["capsule_sha256"] = hashlib.sha256(cap_inj.encode("utf-8")).hexdigest()[:16]
        if cap_inj not in prompt_text:
            sections.append(cap_inj)

    # 4. Memory cone digest (<10ms fail-open) — deduplicate scars already present in prompt_text
    cone_block = str(stage_results.get("memory_cone") or "").strip()
    if cone_block:
        existing_scars = set(re.findall(r"\bscar-[a-z0-9_.-]+", prompt_text, re.IGNORECASE))
        if existing_scars:
            deduped_lines: list[str] = []
            for _line in cone_block.splitlines():
                _line_scars = set(re.findall(r"\bscar-[a-z0-9_.-]+", _line, re.IGNORECASE))
                if _line_scars and _line_scars.issubset(existing_scars):
                    continue
                deduped_lines.append(_line)
            cone_block = "\n".join(deduped_lines).strip()
        if cone_block:
            digest = hashlib.sha256(cone_block.encode("utf-8")).hexdigest()[:16]
            sections.append(f"{cone_block}\n(memory_cone_digest={digest})")
            meta["memory_cone_digest"] = digest

    # 4b. Bounded Merkle-fresh cone context (<1 KB, S0 local_only, fail-open)
    cc_res = stage_results.get("cone_context")
    if isinstance(cc_res, dict):
        cc_status = str(cc_res.get("status") or "").strip()
        cc_text = str(cc_res.get("rendered_text") or "").strip()
        cc_merkle = str(cc_res.get("merkle_root") or "").strip()
        if cc_status in ("ready", "partial") and cc_text:
            cc_bytes_raw = cc_text.encode("utf-8")
            if len(cc_bytes_raw) > 1024:
                cc_text = cc_bytes_raw[:1024].decode("utf-8", errors="ignore").rstrip()
            cc_byte_len = len(cc_text.encode("utf-8"))
            meta["cone_context_status"] = cc_status
            meta["cone_context_bytes"] = cc_byte_len
            if cc_merkle:
                meta["cone_context_merkle_root"] = cc_merkle[:16]
            if cc_text and cc_text not in prompt_text and "### Cone Context (Merkle-Fresh)" not in prompt_text:
                sections.append(f"### Cone Context (Merkle-Fresh)\n{cc_text}")

    # 5. Stigmergic bus bridge pre-launch route & claim return value
    bridge_summary = _lf()._extract_bridge_route_summary(bridge_result)
    if bridge_summary:
        parts = [f"{k}={v}" for k, v in bridge_summary.items()]
        sections.append(f"### Stigmergic Pre-Dispatch Route\n- {', '.join(parts)}")
        meta["bridge_route"] = bridge_summary
        if bridge_summary.get("claim_key"):
            meta["bridge_claim_key"] = str(bridge_summary["claim_key"])
        if bridge_summary.get("topology"):
            meta["bridge_topology"] = str(bridge_summary["topology"])
        if bridge_summary.get("fsm_bypassed"):
            meta["bridge_fsm_bypassed"] = True

    # 6. Persistent WHY/HOW specialist memory projection (selected BEFORE prompt binding)
    if selected_overlay_ids:
        meta["selected_overlay_ids"] = [str(x) for x in selected_overlay_ids if str(x).strip()]
    mem_proj = str(specialist_memory_projection or "").strip()
    if mem_proj and (not _is_coord or explicit_overlay is not None):
        sections.append(f"### Specialist Memory (WHY/HOW)\n{mem_proj}")
        meta["specialist_memory_injected"] = True

    # 6b. Squad personality chemistry overlay (Makino-Sakai E+ A- C+ N- O+; fail-open)
    explicit_squad_id = str(squad_id or "").strip()
    accepted_squad_id = ""
    if isinstance(effective_overlay, dict):
        accepted_sq_meta = effective_overlay.get("squad_overlay")
        if isinstance(accepted_sq_meta, dict):
            accepted_squad_id = str(accepted_sq_meta.get("squad_id") or "").strip()
    auto_overlay_disabled = bool(no_auto_overlay) or (
        os.environ.get("FRACTALPUS_DISABLE_AUTO_OVERLAY", "").strip() == "1"
    )
    eff_squad_id = explicit_squad_id or ("" if auto_overlay_disabled else accepted_squad_id)
    if eff_squad_id:
        meta["squad_id"] = eff_squad_id
    should_resolve_chemistry = (
        bool(explicit_squad_id)
        if _is_coord
        else (bool(eff_squad_id) or (not auto_overlay_disabled and bool(selected_overlay_ids)))
    )
    if should_resolve_chemistry:
        meta["squad_chemistry_skipped"] = "specialization_pruned"
    elif auto_overlay_disabled and (accepted_squad_id or selected_overlay_ids):
        meta["squad_chemistry_suppressed"] = True

    # 7. Ghost Hands auto-route & isolated per-lane lease (fail-open)
    gh_section, gh_meta = _lf().enrich_lane_with_ghost_hands_context(
        prompt_text=prompt_text,
        title=title,
        tags=tags,
        slot=slot,
    )
    if gh_section:
        sections.append(gh_section)
    if gh_meta:
        meta.update(gh_meta)

    # 7b. Compiled 3-Gear SmartScripts cheat-card (1-line, fail-open)
    sm_res = stage_results.get("smartscripts_cheat_card")
    if isinstance(sm_res, tuple) and len(sm_res) == 2:
        sm_card, sm_skill_ids = sm_res
        if isinstance(sm_card, str) and sm_card.strip() and "3-Gear SmartScripts" not in prompt_text:
            sections.append(sm_card.strip())
            if isinstance(sm_skill_ids, list):
                meta["smartscripts_cheat_card_count"] = len(sm_skill_ids)
                meta["smartscripts_cheat_card_skills"] = sm_skill_ids

    bound_prompt = prompt_text
    if sections:
        deduped_sections: list[str] = []
        seen_blocks: set[str] = set()
        for sec in sections:
            norm_sec = sec.strip()
            if not norm_sec or norm_sec in seen_blocks:
                continue
            seen_blocks.add(norm_sec)
            deduped_sections.append(norm_sec)
        sections = deduped_sections
    if sections:
        raw_sections_text = "\n\n".join(sections)
        membrane_input = raw_sections_text
        if (
            not _is_coord
            and len(membrane_input) > 1600
            and os.environ.get("FRACTALPUS_SKIP_S2_BRIEFING", "").strip() != "1"
        ):
            try:
                from fractalpus.intel.hook_accelerators import synthesize_lane_briefing

                _synth_budget = min(2.0, _lf()._get_pre_dispatch_timeout_s())
                try:
                    synth = synthesize_lane_briefing(
                        membrane_input, ops_dir=ops_dir, timeout_seconds=_synth_budget
                    )
                except TypeError:
                    synth = synthesize_lane_briefing(membrane_input, ops_dir=ops_dir)
                meta["triad_briefing_engine"] = str(synth.get("engine") or "s0_compact")
                if (
                    synth.get("compressed")
                    and synth.get("engine") == "embedded_s2_deepseek_v4_1_1214"
                    and isinstance(synth.get("briefing"), str)
                    and synth["briefing"].strip()
                ):
                    meta["triad_briefing_words"] = int(synth.get("word_count") or 0)
                    sections.insert(0, f"### Synthesized Lane Briefing\n{synth['briefing'].strip()}")
            except Exception:
                meta.setdefault("triad_briefing_engine", "s0_compact")
        else:
            meta["triad_briefing_engine"] = "s0_compact"
        block = "## Pre-Dispatch Binding\n\n" + "\n\n".join(sections)
        bound_prompt = _lf().prepend_preserving_leading_slash_command(block, bound_prompt)
        bound_prompt = _lf().preserve_leading_slash_command_across(prompt_text, bound_prompt)
    else:
        meta["triad_briefing_engine"] = "s0_compact"

    meta["prompt_sha256_pre_dispatch"] = hashlib.sha256(bound_prompt.encode("utf-8")).hexdigest()
    first_line = bound_prompt.splitlines()[0] if bound_prompt else ""
    leading_cmd, _ = parse_leading_slash_command(first_line)
    meta["goal_at_char_zero"] = (
        bool(first_line) and not first_line[0].isspace() and leading_cmd == "goal"
        if norm_bus_lvl == "l0"
        else False
    )
    return bound_prompt, meta, effective_overlay, auto_overlay_id
