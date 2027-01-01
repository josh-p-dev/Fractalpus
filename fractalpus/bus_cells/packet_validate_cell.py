"""Packet validation and best-effort GitHub lifecycle transition helpers."""
from __future__ import annotations

from ._shared import (
    Any,
    REQUIRED_DONE_KEYS,
    REQUIRED_HANDOFF_KEYS,
    STRICT_REQUIRED_DONE_KEYS,
    VALID_DONE_STATUSES,
    VALID_TRIGGER_LEVELS,
    config_loader,
    get_org_bus,
    json,
    os,
    pathlib,
    pcp_engine,
    record_degraded_organ,
)
from org_bus_supervisor import _read_json_dict_quiet
from .native_envelope_lint_bridge import (
    lint_directory_card as _s0_lint_directory_card,
    lint_envelope as _s0_lint_envelope,
)
from .native_lock_path_bridge import (
    lock_path_for as _s0_lock_path_for,
)


def lint_bus_envelope_s0(envelope: dict[str, Any]) -> dict[str, Any]:
    """Validate a bus message envelope via native S0 with pure-stdlib fallback."""
    return _s0_lint_envelope(envelope)


def lint_bus_card_s0(card: dict[str, Any]) -> dict[str, Any]:
    """Validate a bus directory card via native S0 with pure-stdlib fallback."""
    return _s0_lint_directory_card(card)


def lock_path_s0(path: str) -> str:
    """Canonicalize a lock path via native S0 with pure-stdlib fallback."""
    return _s0_lock_path_for(path)


def _is_l3_inherited_parent_ticket(
    card_data: dict[str, Any],
    data: dict[str, Any],
    bound_ticket: str,
    *,
    done_path: pathlib.Path | None = None,
) -> bool:
    """Return True when an L3 shift inherits its parent's GitHub ticket rather than owning its own."""
    if card_data.get("no_gh_issue") is True:
        return False
    lvl = str(card_data.get("level") or data.get("level") or "").strip().lower()
    if lvl != "l3":
        return False
    norm_ticket = str(bound_ticket or "").strip().lstrip("#").strip()
    if not norm_ticket:
        return False
    if card_data.get("inherited_parent_issue") is True or data.get("inherited_parent_issue") is True:
        return True
    for src in (card_data, data):
        pi = str(src.get("parent_issue") or "").strip().lstrip("#").strip()
        if pi and pi == norm_ticket:
            return True
    parent_cid = str(
        card_data.get("parent_conversation_id")
        or card_data.get("parent_cid")
        or data.get("parent_conversation_id")
        or ""
    ).strip()
    safe_parent_cid = (
        parent_cid
        if parent_cid and pathlib.Path(parent_cid).name == parent_cid and parent_cid not in (".", "..")
        else ""
    )
    self_card = (done_path.parent / "pcp_card.json") if done_path is not None else None
    seen_paths: set[str] = set()
    ob = get_org_bus()

    def _matches_parent_card(cand_path: pathlib.Path) -> bool:
        try:
            key = os.path.normcase(str(cand_path.resolve()))
        except OSError:
            key = os.path.normcase(str(cand_path))
        if key in seen_paths:
            return False
        seen_paths.add(key)
        if self_card is not None:
            try:
                if cand_path.resolve() == self_card.resolve():
                    return False
            except OSError:
                pass
        if not cand_path.is_file():
            return False
        pcard = _read_json_dict_quiet(cand_path)
        if not pcard:
            return False
        if parent_cid:
            if str(pcard.get("conversation_id") or "").strip() != parent_cid:
                return False
        else:
            plvl = str(pcard.get("level") or "").strip().lower()
            if plvl not in ("l0", "l1", "l2"):
                return False
        p_ticket = str(pcard.get("ticket_issue") or "").strip().lstrip("#").strip()
        return bool(p_ticket and p_ticket == norm_ticket)

    if done_path is not None and _matches_parent_card(done_path.parent.parent / "pcp_card.json"):
        return True

    if safe_parent_cid:
        shift_candidates: list[pathlib.Path] = []
        ws_root_str = str(card_data.get("workspace_root") or "").strip()
        ws_root_path: pathlib.Path | None = pathlib.Path(ws_root_str) if ws_root_str else None
        if done_path is not None:
            try:
                for anc in done_path.resolve().parents:
                    shift_candidates.append(anc / ".ops" / "shifts" / f"{safe_parent_cid}.json")
            except OSError:
                pass
        if ws_root_path is not None:
            shift_candidates.append(ws_root_path / ".ops" / "shifts" / f"{safe_parent_cid}.json")
        for cand in shift_candidates:
            if _matches_parent_card(cand):
                return True
        extra_candidates: list[pathlib.Path] = []
        if ws_root_path is not None:
            try:
                sdir = ob._resolve_shifts_dir_for_manifest({}, repo_root=ws_root_str)
                if sdir is not None:
                    extra_candidates.append(sdir / f"{safe_parent_cid}.json")
            except Exception as exc:
                record_degraded_organ(
                    "packet_validate",
                    exc,
                    context="_resolve_shifts_dir_for_manifest",
                    emit_stderr=False,
                )
            try:
                primary_root = ob._resolve_primary_repo_root(ws_root_path)
                if primary_root is not None:
                    extra_candidates.append(primary_root / ".ops" / "shifts" / f"{safe_parent_cid}.json")
            except Exception as exc:
                record_degraded_organ(
                    "packet_validate",
                    exc,
                    context="_resolve_primary_repo_root",
                    emit_stderr=False,
                )
        try:
            central_sdir = pcp_engine.resolve_shifts_dir(ws_root=ws_root_path)
            if central_sdir is not None:
                extra_candidates.append(central_sdir / f"{safe_parent_cid}.json")
        except Exception as exc:
            record_degraded_organ(
                "packet_validate",
                exc,
                context="resolve_shifts_dir",
                emit_stderr=False,
            )
        for cand in extra_candidates:
            if _matches_parent_card(cand):
                return True
    return False


def validate_json_packet(
    path: pathlib.Path,
    kind: str,
    *,
    expected_cid: str = "",
    expected_slot: str = "",
    strict: bool = False,
    tolerate_non_strict_sentinel: bool = False,
) -> list[str]:
    ob = get_org_bus()
    errs: list[str] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return [f"invalid_json: {exc}"]
    if not isinstance(data, dict):
        return ["root must be a JSON object"]
    enforce_strict = kind != "handoff" and (
        strict or ob._is_strict_done_schema_version(data.get("schema_version"))
    )
    tolerate_sentinel = kind != "handoff" and not enforce_strict and tolerate_non_strict_sentinel
    sibling_deliv = path.parent / "deliverable.md"
    has_sibling_deliv = tolerate_sentinel and sibling_deliv.is_file() and sibling_deliv.stat().st_size > 0
    sibling_card = path.parent / "pcp_card.json"
    card_data: dict[str, Any] = {}
    bound_ticket = ""
    inherited_l3_parent_ticket = False
    if kind != "handoff" and sibling_card.is_file():
        try:
            loaded_card = json.loads(sibling_card.read_text(encoding="utf-8-sig"))
            card_data = loaded_card if isinstance(loaded_card, dict) else {}
        except Exception as exc:
            record_degraded_organ(
                "packet_validate",
                exc,
                context=f"read_sibling_card:{sibling_card.name}",
            )
            card_data = {}
        if card_data.get("no_gh_issue") is True:
            bound_ticket = ""
        else:
            bound_ticket = str(card_data.get("ticket_issue") or card_data.get("epic_issue") or "").strip()
        inherited_l3_parent_ticket = ob._is_l3_inherited_parent_ticket(
            card_data,
            data,
            bound_ticket,
            done_path=path,
        )
    if kind == "handoff":
        req = REQUIRED_HANDOFF_KEYS
    else:
        req = STRICT_REQUIRED_DONE_KEYS if enforce_strict else REQUIRED_DONE_KEYS
    for k in req:
        if k not in data:
            if tolerate_sentinel and k == "completed_utc":
                continue
            if tolerate_sentinel and k == "deliverable_path" and has_sibling_deliv:
                continue
            if kind != "handoff" and k == "gh_issue_updated" and inherited_l3_parent_ticket:
                continue
            errs.append(f"missing_required_key:{k}")
    if kind == "handoff":
        for k in ("schema_version", "shift_id", "role_level", "conversation_id", "original_intent_verbatim"):
            if not ob._is_nonempty_str(data.get(k)):
                errs.append(f"invalid_or_empty_string:{k}")
        if not ob._is_valid_iso_utc(data.get("handoff_utc")):
            errs.append("invalid_handoff_utc")
        if str(data.get("trigger_level") or "") not in VALID_TRIGGER_LEVELS:
            errs.append(f"invalid_trigger_level:{data.get('trigger_level')!r}")
        if not isinstance(data.get("trigger_reasons"), list) or not all(ob._is_nonempty_str(x) for x in data.get("trigger_reasons", [])) or len(data.get("trigger_reasons", [])) < 1:
            errs.append("trigger_reasons must be a non-empty list of strings")
        if not isinstance(data.get("unresolved_tensions"), list):
            errs.append("unresolved_tensions must be a list")
        moves = data.get("first_three_moves")
        if not isinstance(moves, list) or len(moves) < 3 or not all(ob._is_nonempty_str(m) for m in moves):
            errs.append("first_three_moves must be a list of at least 3 non-empty moves")
    else:
        str_keys = (
            ("slot", "role", "level", "model", "conversation_id", "deliverable_path")
            if enforce_strict
            else ("slot", "conversation_id", "deliverable_path")
        )
        for k in str_keys:
            if k == "deliverable_path" and has_sibling_deliv and k not in data:
                continue
            if not ob._is_nonempty_str(data.get(k)):
                errs.append(f"invalid_or_empty_string:{k}")
        if enforce_strict:
            if inherited_l3_parent_ticket:
                if "gh_issue_updated" in data and not isinstance(data.get("gh_issue_updated"), bool):
                    errs.append("invalid_or_non_bool:gh_issue_updated")
            elif not isinstance(data.get("gh_issue_updated"), bool):
                errs.append("invalid_or_non_bool:gh_issue_updated")
        elif inherited_l3_parent_ticket and "gh_issue_updated" in data and not isinstance(data.get("gh_issue_updated"), bool):
            errs.append("invalid_or_non_bool:gh_issue_updated")
        if str(data.get("status") or "").strip().lower() not in VALID_DONE_STATUSES:
            errs.append(f"invalid_done_status:{data.get('status')!r}")
        if not (tolerate_sentinel and "completed_utc" not in data):
            if not ob._is_valid_iso_utc(data.get("completed_utc")):
                errs.append("invalid_completed_utc")
        if expected_cid and str(data.get("conversation_id") or "") != expected_cid:
            errs.append(f"conversation_id_mismatch:got={data.get('conversation_id')!r},expected={expected_cid!r}")
        if expected_slot and str(data.get("slot") or "") != expected_slot:
            errs.append(f"slot_mismatch:got={data.get('slot')!r},expected={expected_slot!r}")
        deliv = data.get("deliverable_path")
        if ob._is_nonempty_str(deliv):
            dp = pathlib.Path(str(deliv))
            if not dp.is_file() or dp.stat().st_size == 0:
                errs.append(f"deliverable_missing_or_empty:{deliv}")
        errs.extend(ob._validate_honesty_fields(data))
        errs.extend(ob._validate_l3_telemetry_fields(data))
        # Mechanical GitHub Board closeout gate & card identity guard when sibling pcp_card.json exists
        if sibling_card.is_file():
            card_cid = str(card_data.get("conversation_id") or "").strip()
            if card_cid and not expected_cid and str(data.get("conversation_id") or "") != card_cid:
                errs.append(
                    f"conversation_id_mismatch:got={data.get('conversation_id')!r},expected={card_cid!r},source=pcp_card"
                )
            card_slot = str(card_data.get("slot") or "").strip()
            if card_slot and not expected_slot and str(data.get("slot") or "") != card_slot:
                errs.append(
                    f"slot_mismatch:got={data.get('slot')!r},expected={card_slot!r},source=pcp_card"
                )
            if bound_ticket and not inherited_l3_parent_ticket and data.get("gh_issue_updated") is not True:
                errs.append(
                    f"missing_gh_issue_sync:run `fractalpus board transition --issue {bound_ticket} ...` "
                    "and set `\"gh_issue_updated\": true` in DONE.json"
                )
            pr_opened = any(
                ob._is_nonempty_str(str(data.get(k) or "")) if data.get(k) is not None else False
                for k in ("pr_url", "pr_number", "pr")
            )
            has_sha_citation = any(
                ob._is_nonempty_str(str(data.get(k) or "")) if data.get(k) is not None else False
                for k in ("commit_sha", "head_sha", "merge_sha", "sha", "pr_sha", "gh_comment_url")
            )
            if bound_ticket and pr_opened and not has_sha_citation:
                errs.append(
                    f"missing_pr_sha_citation:include `commit_sha`/`head_sha`/`merge_sha`/`sha` "
                    f"(or `gh_comment_url`) when a PR is opened for bound issue #{bound_ticket}"
                )
            if (
                enforce_strict
                and bound_ticket
                and not inherited_l3_parent_ticket
                and card_data.get("no_gh_issue") is not True
            ):
                from fractalpus.bus.finish import validate_living_memory

                lm = data.get("living_memory")
                if lm is None:
                    errs.append(
                        f"missing_living_memory:bound issue #{bound_ticket} requires structured `living_memory` in DONE.json"
                    )
                else:
                    for lm_err in validate_living_memory(lm):
                        errs.append(f"invalid_living_memory:{lm_err}")
        # F-16: Deliverable-aware validation
        exp_delivs: list[str] = []
        raw_exp_done = data.get("expected_deliverables")
        if isinstance(raw_exp_done, list):
            exp_delivs.extend(str(x).strip() for x in raw_exp_done if str(x).strip())
        if sibling_card.is_file():
            try:
                _sc = json.loads(sibling_card.read_text(encoding="utf-8-sig"))
                if isinstance(_sc, dict) and isinstance(_sc.get("expected_deliverables"), list):
                    for x in _sc["expected_deliverables"]:
                        sx = str(x).strip()
                        if sx and sx not in exp_delivs:
                            exp_delivs.append(sx)
            except Exception as exc:
                record_degraded_organ(
                    "packet_validate",
                    exc,
                    context=f"expected_deliverables:{sibling_card.name}",
                )
        if exp_delivs:
            if data.get("no_change_justified") is True:
                if not ob._is_nonempty_str(data.get("no_change_rationale")):
                    errs.append("missing_no_change_rationale:no_change_justified=true requires non-empty no_change_rationale")
            else:
                for exp_p in exp_delivs:
                    p_obj = pathlib.Path(exp_p)
                    if not p_obj.exists() and not (path.parent / p_obj).exists():
                        errs.append(f"missing_expected_deliverable:{exp_p}")
    return errs


def _best_effort_gh_lifecycle_transition(
    ws_root: pathlib.Path | None,
    ticket_issue: str,
    target_label: str,
    *,
    no_gh_issue: bool = False,
    pr_url: str = "",
    commit_sha: str = "",
) -> str | None:
    """Best-effort idempotent GitHub issue label transition (fail-soft with warning)."""
    issue = str(ticket_issue or "").strip().lstrip("#")
    if no_gh_issue or not issue:
        return None
    try:
        import subprocess
        from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
        root = ws_root if ws_root is not None else pathlib.Path.cwd()
        cfg = config_loader.load_config(root)
        gh_repo = str((cfg.get("github") or {}).get("repo") or "").strip()
        if not gh_repo:
            return None
        cmd = [
            "gh", "issue", "edit", issue,
            "--repo", gh_repo,
            "--add-label", target_label,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10, **windows_silent_subprocess_kwargs())
        if res.returncode != 0:
            err_msg = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            return f"WARNING: gh lifecycle transition ({target_label}) failed for #{issue}: {err_msg}"
    except Exception as exc:
        return f"WARNING: gh lifecycle transition ({target_label}) failed for #{issue}: {exc}"
    return None
