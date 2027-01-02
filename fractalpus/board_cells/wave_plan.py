"""Declarative wave-plan validation, label preflight, and application for gh_board."""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from typing import Any

from . import _common
from ._common import (
    STANDARD_LABELS as _DEFAULT_STANDARD_LABELS,
    VALID_STATUSES as _DEFAULT_VALID_STATUSES,
    _facade_attr,
    _parse_paginated_json_list as _default_parse_paginated_json_list,
    config_loader as _default_config_loader,
    graphql as _default_graphql,
    resolve_repo as _default_resolve_repo,
    run_gh as _default_run_gh,
)
from .glob_overlap import (
    _format_epic_glob_overlap_error as _default_format_epic_glob_overlap_error,
    find_epic_glob_overlaps as _default_find_epic_glob_overlaps,
    normalize_owned_glob as _default_normalize_owned_glob,
)
from .living_spec_rail_gate import (
    evaluate_living_spec_rail_gate,
    format_pre_mint_gate_errors,
)


def _normalize_plan_labels(raw_labels: Any) -> list[str]:
    if not raw_labels:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for lb in raw_labels:
        for part in str(lb).split(","):
            s = part.strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                out.append(s)
    return out


def collect_plan_labels(plan: dict[str, Any]) -> list[str]:
    """Collect every unique label referenced by a wave plan in deterministic sorted order."""
    dedup: dict[str, str] = {}

    def _add_entry(spec: Any) -> None:
        if not isinstance(spec, dict):
            return
        for lb in _normalize_plan_labels(spec.get("labels")):
            dedup.setdefault(lb.lower(), lb)
        status = str(spec.get("status") or "").strip()
        if status:
            st_lb = f"status:{status.removeprefix('status:')}"
            dedup.setdefault(st_lb.lower(), st_lb)

    for ep in plan.get("epics") or []:
        _add_entry(ep)
        if isinstance(ep, dict):
            for sub in ep.get("sub_issues") or []:
                _add_entry(sub)
    for it in plan.get("standalone_issues") or []:
        _add_entry(it)

    return sorted(dedup.values())


def ensure_plan_labels(
    repo: str,
    required_labels: list[str],
    *,
    auto_create: bool = True,
    runner=None,
) -> dict[str, Any]:
    """Verify (and optionally idempotently create) every label required by a wave plan."""
    if not isinstance(repo, str) or not repo.strip():
        raise ValueError("repo must be a non-empty string")
    run = runner or _facade_attr("run_gh", _default_run_gh)
    parse_pages = _facade_attr("_parse_paginated_json_list", _default_parse_paginated_json_list)
    std_labels = _facade_attr("STANDARD_LABELS", _DEFAULT_STANDARD_LABELS)
    req = _normalize_plan_labels(required_labels)
    raw = run(["label", "list", "-R", repo, "--limit", "500", "--json", "name"])
    existing_items = json.loads(raw or "[]")
    if not isinstance(existing_items, list):
        raise ValueError(f"Expected JSON list for existing labels in {repo}, got {type(existing_items).__name__}")
    if len(existing_items) >= 500:
        raw = run(["api", "--paginate", f"repos/{repo}/labels"])
        existing_items = parse_pages(raw)
        if not isinstance(existing_items, list):
            raise ValueError(
                f"Expected JSON list for paginated labels in {repo}, got {type(existing_items).__name__}"
            )
    existing_names: set[str] = set()
    for item in existing_items:
        if isinstance(item, dict) and item.get("name"):
            existing_names.add(str(item["name"]).strip())
    existing_lower = {name.lower() for name in existing_names}

    missing = [lb for lb in req if lb.lower() not in existing_lower]
    if missing and not auto_create:
        raise ValueError(
            f"Missing required label(s) in {repo}: {', '.join(missing)}. "
            "Create them (or run `gh_board.py bootstrap`) before applying the plan, or omit --no-auto-create-labels."
        )

    std_meta = {name.lower(): (color, desc) for name, color, desc in std_labels}
    created: list[str] = []
    for lb in missing:
        color, desc = std_meta.get(lb.lower(), ("5319E7", "Fractalpus wave-plan label"))
        run(["label", "create", lb, "-R", repo, "--color", color, "--description", desc, "--force"])
        created.append(lb)

    return {
        "required": req,
        "created": created,
        "existing_count": len(existing_names),
    }


def ensure_parent_epic_body(body: str, epic_number: int) -> str:
    """Ensure created sub-issue body declares `Parent Epic: #<N>` without duplicating existing refs."""
    if isinstance(epic_number, bool) or not isinstance(epic_number, int) or epic_number < 1:
        raise ValueError(f"epic_number must be a positive integer, got {epic_number!r}")
    text = body or ""
    if re.search(
        rf"(?i)(?:\b(?:epic|parent(?:\s+epic)?)\s*[:#-]?\s*#{epic_number}|\bpart\s+of\s+#{epic_number})\b",
        text,
    ):
        return text
    if not text.strip():
        return f"Parent Epic: #{epic_number}\n"
    return f"Parent Epic: #{epic_number}\n\n{text.lstrip()}"


def _emit_glob_overlap_receipt(
    overlaps: list[Any],
    *,
    dry_run: bool = False,
    ops_dir: str | pathlib.Path | None = None,
) -> None:
    emit_fn = getattr(_common, "emit_board_decision_receipt", None)
    if not callable(emit_fn):
        return
    emit_fn(
        producer_id="fractalpus.board_cells.glob_overlap",
        consumer_id="fractalpus.board_cells.wave_plan",
        activation_mechanism="fractalpus.board_cells.wave_plan:validate_wave_plan",
        provenance="dry_run" if dry_run else "live_execution",
        ops_dir=ops_dir,
        default_on=False,
        flag_gated=True,
        behavioral_delta={
            "changed": bool(overlaps),
            "before": {"plan_dispatchable": True},
            "after": {
                "plan_dispatchable": not bool(overlaps),
                "overlap_count": len(overlaps),
            },
            "receipt_id": f"wave-plan-overlap:{len(overlaps)}",
        },
    )


def verify_wave_plan_graph(plan: Any) -> dict[str, Any]:
    """Verify wave-plan DAG acyclicity, parent/dependency refs, and owned-glob disjointness."""
    from .wave_plan_disjoint_verifier import verify_wave_plan_disjointness

    return verify_wave_plan_disjointness(plan)


def validate_wave_plan(
    plan: Any,
    check_disjoint: bool = False,
    dry_run: bool = False,
    ops_dir: str | pathlib.Path | None = None,
    verify_graph: bool = False,
    check_living_spec_rails: bool = False,
) -> list[str]:
    """Validate declarative wave plan structure before executing any GitHub mutations."""
    valid_statuses = _facade_attr("VALID_STATUSES", _DEFAULT_VALID_STATUSES)
    norm_glob = _facade_attr("normalize_owned_glob", _default_normalize_owned_glob)
    errs: list[str] = []
    if not isinstance(plan, dict):
        return ["plan root must be a JSON object"]

    if "repo" in plan and plan["repo"] is not None:
        raw_repo = plan["repo"]
        if not isinstance(raw_repo, str):
            errs.append("'repo' must be a string")
        elif raw_repo.strip():
            repo_parts = raw_repo.strip().split("/")
            if len(repo_parts) != 2 or not repo_parts[0].strip() or not repo_parts[1].strip():
                errs.append(f"invalid 'repo' {raw_repo!r}: expected 'owner/name'")

    seen_keys: set[str] = set()
    seen_existing_issues: dict[int, str] = {}

    def _check_entry(item: Any, ctx: str) -> None:
        if not isinstance(item, dict):
            errs.append(f"{ctx}: must be a JSON object")
            return
        raw_key = item.get("key")
        if raw_key is not None and not isinstance(raw_key, str):
            errs.append(f"{ctx}: 'key' must be a string")
            key = ""
        else:
            key = (raw_key or "").strip()
        if not key:
            errs.append(f"{ctx}: missing non-empty 'key'")
        elif key in seen_keys:
            errs.append(f"{ctx}: duplicate key {key!r}")
        else:
            seen_keys.add(key)

        ex = item.get("existing_issue", 0)
        has_existing = False
        if isinstance(ex, bool):
            errs.append(f"{ctx} ({key or '?'}): invalid existing_issue {ex!r}")
        elif ex not in (None, 0, ""):
            if not isinstance(ex, int) or ex < 1:
                errs.append(f"{ctx} ({key or '?'}): invalid existing_issue {ex!r}")
            else:
                has_existing = True
                prev_key = seen_existing_issues.get(ex)
                if prev_key is not None:
                    errs.append(
                        f"{ctx} ({key or '?'}): duplicate existing_issue #{ex} (already used by {prev_key!r})"
                    )
                else:
                    seen_existing_issues[ex] = key or ctx

        raw_title = item.get("title")
        if raw_title is not None and not isinstance(raw_title, str):
            errs.append(f"{ctx} ({key or '?'}): 'title' must be a string")
        elif not has_existing and not (raw_title or "").strip():
            errs.append(f"{ctx} ({key or '?'}): missing non-empty 'title'")

        raw_body = item.get("body")
        if raw_body is not None and not isinstance(raw_body, str):
            errs.append(f"{ctx} ({key or '?'}): 'body' must be a string")

        raw_milestone = item.get("milestone")
        if raw_milestone is not None and not isinstance(raw_milestone, str):
            errs.append(f"{ctx} ({key or '?'}): 'milestone' must be a string")

        raw_status = item.get("status")
        if raw_status is not None and not isinstance(raw_status, str):
            errs.append(f"{ctx} ({key or '?'}): 'status' must be a string")
        else:
            status = (raw_status or "").strip()
            if status:
                norm_st = status.removeprefix("status:")
                if norm_st not in valid_statuses:
                    errs.append(f"{ctx} ({key or '?'}): invalid status {status!r}")

        labels = item.get("labels")
        if labels is not None and (not isinstance(labels, list) or not all(isinstance(x, str) for x in labels)):
            errs.append(f"{ctx} ({key or '?'}): 'labels' must be a list of strings")

        owned_globs = item.get("owned_globs")
        if owned_globs is not None:
            if not isinstance(owned_globs, list):
                errs.append(f"{ctx} ({key or '?'}): 'owned_globs' must be a list of non-empty strings")
            else:
                for gidx, gval in enumerate(owned_globs):
                    if not isinstance(gval, str) or not gval.strip():
                        errs.append(f"{ctx} ({key or '?'}): 'owned_globs[{gidx}]' must be a non-empty string")
                    else:
                        try:
                            norm_glob(gval)
                        except ValueError as exc:
                            errs.append(f"{ctx} ({key or '?'}): invalid owned_globs[{gidx}] ({exc})")

        if not has_existing:
            body_text = raw_body if isinstance(raw_body, str) else ""
            body_lower = body_text.lower()
            has_owned_section = "## owned globs" in body_lower
            has_ac_section = (
                "## behavioral acceptance criteria & adversarial falsification tests" in body_lower
            )
            valid_globs = (
                [g.strip() for g in owned_globs if isinstance(g, str) and g.strip()]
                if isinstance(owned_globs, list)
                else []
            )
            if check_living_spec_rails or valid_globs or has_owned_section or has_ac_section:
                receipt = evaluate_living_spec_rail_gate(
                    body_text,
                    owned_globs=valid_globs or None,
                )
                entry_ctx = f"{ctx} ({key or '?'})"
                errs.extend(
                    format_pre_mint_gate_errors(
                        entry_ctx,
                        receipt,
                        require_full_spec=check_living_spec_rails,
                    )
                )
                if not check_living_spec_rails and has_ac_section and not receipt.has_behavioral_delta:
                    errs.append(
                        f"{entry_ctx}: missing observable Before -> After behavioral delta in "
                        "'## Behavioral Acceptance Criteria & Adversarial Falsification Tests'"
                    )

    epics = plan.get("epics")
    if epics is not None:
        if not isinstance(epics, list):
            errs.append("'epics' must be a list")
        else:
            for idx, ep in enumerate(epics):
                _check_entry(ep, f"epics[{idx}]")
                if isinstance(ep, dict) and ep.get("sub_issues") is not None:
                    subs = ep.get("sub_issues")
                    if not isinstance(subs, list):
                        errs.append(f"epics[{idx}].sub_issues must be a list")
                    else:
                        for sidx, sub in enumerate(subs):
                            _check_entry(sub, f"epics[{idx}].sub_issues[{sidx}]")

    standalone = plan.get("standalone_issues")
    if standalone is not None:
        if not isinstance(standalone, list):
            errs.append("'standalone_issues' must be a list")
        else:
            for idx, it in enumerate(standalone):
                _check_entry(it, f"standalone_issues[{idx}]")

    if check_disjoint and not errs:
        overlaps = _facade_attr("find_epic_glob_overlaps", _default_find_epic_glob_overlaps)(plan)
        _emit_glob_overlap_receipt(overlaps, dry_run=dry_run, ops_dir=ops_dir)
        if overlaps:
            fmt_err = _facade_attr("_format_epic_glob_overlap_error", _default_format_epic_glob_overlap_error)
            errs.append(fmt_err(overlaps))

    if verify_graph:
        from .wave_plan_disjoint_verifier import (
            format_disjointness_verdict,
            verify_wave_plan_disjointness,
        )

        verdict = verify_wave_plan_disjointness(plan)
        if not verdict["ok"]:
            errs.append(format_disjointness_verdict(verdict))

    return errs


def apply_wave_plan(
    plan: dict[str, Any],
    *,
    repo: str,
    dry_run: bool = False,
    auto_create_labels: bool = True,
    preflight_labels: bool | None = None,
    check_disjoint: bool = False,
    check_living_spec_rails: bool = False,
    ops_dir: str | pathlib.Path | None = None,
    runner=None,
    gql=None,
) -> dict[str, Any]:
    """Declaratively create/reuse Epics, native Sub-Issues, labels & status transitions."""
    if not isinstance(repo, str) or not repo.strip():
        raise ValueError("repo must be a non-empty string")
    validate_fn = _facade_attr("validate_wave_plan", validate_wave_plan)
    if check_living_spec_rails:
        errs = validate_fn(plan, check_living_spec_rails=True)
    else:
        errs = validate_fn(plan)
    if errs:
        raise ValueError("Invalid wave plan: " + "; ".join(errs))

    if check_disjoint:
        overlaps = _facade_attr("find_epic_glob_overlaps", _default_find_epic_glob_overlaps)(plan)
        _emit_glob_overlap_receipt(overlaps, dry_run=dry_run, ops_dir=ops_dir)
        if overlaps:
            fmt_err = _facade_attr("_format_epic_glob_overlap_error", _default_format_epic_glob_overlap_error)
            raise ValueError(fmt_err(overlaps))

    from .lifecycle import compute_status_label_delta as _default_compute_status_label_delta
    from .subissues import link_subissue as _default_link_subissue

    run = runner or _facade_attr("run_gh", _default_run_gh)
    run_gql = gql or _facade_attr("graphql", _default_graphql)
    compute_delta = _facade_attr("compute_status_label_delta", _default_compute_status_label_delta)
    link_sub = _facade_attr("link_subissue", _default_link_subissue)
    epics_spec = plan.get("epics") or []
    standalone_spec = plan.get("standalone_issues") or []
    required_labels = collect_plan_labels(plan)

    id_map: dict[str, int | None] = {}
    planned_ops: list[dict[str, Any]] = []
    epics_out: list[dict[str, Any]] = []
    standalone_out: list[dict[str, Any]] = []

    def _get_node(num: int) -> dict[str, Any]:
        return json.loads(run(["issue", "view", str(num), "-R", repo, "--json", "id,number,title,labels,url"]))

    def _create_or_reuse(spec: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        ex = spec.get("existing_issue", 0)
        if not isinstance(ex, bool) and isinstance(ex, int) and ex > 0:
            info = _get_node(ex)
            return ex, info
        title = str(spec["title"]).strip()
        body = str(spec.get("body") or "")
        labels = _normalize_plan_labels(spec.get("labels"))
        milestone = str(spec.get("milestone") or "").strip()
        cmd = ["issue", "create", "-R", repo, "--title", title, "--body-file", "-"]
        if milestone:
            cmd.extend(["--milestone", milestone])
        for lb in labels:
            cmd.extend(["--label", lb])
        url = run(cmd, stdin_text=body)
        tail = str(url or "").strip().rstrip("/").split("/")[-1]
        if not tail.isdigit() or int(tail) < 1:
            raise ValueError(
                f"Could not parse positive issue number from created issue URL {url!r}"
            )
        num = int(tail)
        info = _get_node(num)
        return num, info

    def _maybe_transition(num: int, info: dict[str, Any], status_val: str) -> None:
        st = status_val.strip()
        if not st:
            return
        cur_labels = [lb["name"] for lb in info.get("labels", []) if isinstance(lb, dict) and "name" in lb]
        add_lb, rem_lbs = compute_delta(cur_labels, st)
        if add_lb in cur_labels and not rem_lbs:
            return
        edit_cmd = ["issue", "edit", str(num), "-R", repo, "--add-label", add_lb]
        for rlb in rem_lbs:
            edit_cmd.extend(["--remove-label", rlb])
        run(edit_cmd)

    if dry_run:
        for ep in epics_spec:
            ek = str(ep["key"]).strip()
            ex = ep.get("existing_issue", 0)
            id_map[ek] = ex if not isinstance(ex, bool) and isinstance(ex, int) and ex > 0 else None
            planned_ops.append({
                "op": "reuse_epic" if id_map[ek] else "create_epic",
                "key": ek,
                "existing_issue": id_map[ek],
                "title": str(ep.get("title") or ""),
                "labels": _normalize_plan_labels(ep.get("labels")),
                "status": str(ep.get("status") or "").strip() or None,
            })
            subs_out: list[dict[str, Any]] = []
            for sub in ep.get("sub_issues") or []:
                sk = str(sub["key"]).strip()
                sex = sub.get("existing_issue", 0)
                id_map[sk] = sex if not isinstance(sex, bool) and isinstance(sex, int) and sex > 0 else None
                planned_ops.append({
                    "op": "reuse_sub_issue" if id_map[sk] else "create_sub_issue",
                    "key": sk,
                    "epic_key": ek,
                    "existing_issue": id_map[sk],
                    "title": str(sub.get("title") or ""),
                    "labels": _normalize_plan_labels(sub.get("labels")),
                    "status": str(sub.get("status") or "").strip() or None,
                })
                planned_ops.append({"op": "link_sub_issue", "epic_key": ek, "issue_key": sk})
                subs_out.append({"key": sk, "number": id_map[sk], "linked": False})
            epics_out.append({"key": ek, "number": id_map[ek], "sub_issues": subs_out})
        for it in standalone_spec:
            ik = str(it["key"]).strip()
            iex = it.get("existing_issue", 0)
            id_map[ik] = iex if not isinstance(iex, bool) and isinstance(iex, int) and iex > 0 else None
            planned_ops.append({
                "op": "reuse_issue" if id_map[ik] else "create_issue",
                "key": ik,
                "existing_issue": id_map[ik],
                "title": str(it.get("title") or ""),
                "labels": _normalize_plan_labels(it.get("labels")),
                "status": str(it.get("status") or "").strip() or None,
            })
            standalone_out.append({"key": ik, "number": id_map[ik]})
        return {
            "repo": repo,
            "dry_run": True,
            "required_labels": required_labels,
            "id_map": id_map,
            "planned_ops": planned_ops,
            "epics": epics_out,
            "standalone_issues": standalone_out,
        }

    do_preflight = (runner is None) if preflight_labels is None else bool(preflight_labels)
    if do_preflight:
        label_preflight = _facade_attr("ensure_plan_labels", ensure_plan_labels)(
            repo,
            required_labels,
            auto_create=auto_create_labels,
            runner=run,
        )
    else:
        label_preflight = {
            "required": required_labels,
            "created": [],
            "existing_count": None,
            "skipped": True,
        }

    for ep in epics_spec:
        ek = str(ep["key"]).strip()
        ep_num, ep_info = _create_or_reuse(ep)
        _maybe_transition(ep_num, ep_info, str(ep.get("status") or ""))
        id_map[ek] = ep_num
        subs_out = []
        for sub in ep.get("sub_issues") or []:
            sk = str(sub["key"]).strip()
            sub_spec = dict(sub)
            sub_ex = sub_spec.get("existing_issue", 0)
            if not (not isinstance(sub_ex, bool) and isinstance(sub_ex, int) and sub_ex > 0):
                sub_spec["body"] = ensure_parent_epic_body(str(sub_spec.get("body") or ""), ep_num)
            s_num, s_info = _create_or_reuse(sub_spec)
            link_res = link_sub(
                ep_info["id"],
                s_info["id"],
                epic_number=ep_num,
                child_number=s_num,
                replace_parent=False,
                gql=run_gql,
            )
            _maybe_transition(s_num, s_info, str(sub.get("status") or ""))
            id_map[sk] = s_num
            sub_entry: dict[str, Any] = {"key": sk, "number": s_num, "linked": True}
            if link_res.get("already_linked"):
                sub_entry["already_linked"] = True
            subs_out.append(sub_entry)
        epics_out.append({"key": ek, "number": ep_num, "sub_issues": subs_out})

    for it in standalone_spec:
        ik = str(it["key"]).strip()
        i_num, i_info = _create_or_reuse(it)
        _maybe_transition(i_num, i_info, str(it.get("status") or ""))
        id_map[ik] = i_num
        standalone_out.append({"key": ik, "number": i_num})

    return {
        "repo": repo,
        "dry_run": False,
        "preflight_labels": label_preflight,
        "id_map": id_map,
        "epics": epics_out,
        "standalone_issues": standalone_out,
    }


def cmd_apply_plan(args: argparse.Namespace) -> int:
    if args.file == "-":
        if hasattr(sys.stdin, "reconfigure"):
            try:
                sys.stdin.reconfigure(encoding="utf-8-sig")
            except Exception:
                pass
        raw = sys.stdin.read().lstrip("\ufeff")
    else:
        raw = pathlib.Path(args.file).read_text(encoding="utf-8-sig")
    plan = json.loads(raw)
    if not isinstance(plan, dict):
        raise ValueError("Wave plan root must be a JSON object.")

    check_disjoint = bool(getattr(args, "check_disjoint", False))
    if check_disjoint:
        errs = _facade_attr("validate_wave_plan", validate_wave_plan)(plan)
        if errs:
            raise ValueError("Invalid wave plan: " + "; ".join(errs))
        overlaps = _facade_attr("find_epic_glob_overlaps", _default_find_epic_glob_overlaps)(plan)
        _emit_glob_overlap_receipt(overlaps, dry_run=bool(args.dry_run))
        if overlaps:
            fmt_err = _facade_attr("_format_epic_glob_overlap_error", _default_format_epic_glob_overlap_error)
            print(fmt_err(overlaps), file=sys.stderr)
            return 1

    explicit_repo = str(args.repo or plan.get("repo") or "").strip()
    if args.dry_run:
        cfg_loader = _facade_attr("config_loader", _default_config_loader)
        repo = cfg_loader.resolve_github_repo(explicit=explicit_repo) or explicit_repo or "<unspecified>"
    else:
        repo = _facade_attr("resolve_repo", _default_resolve_repo)(explicit_repo)

    try:
        result = _facade_attr("apply_wave_plan", apply_wave_plan)(
            plan,
            repo=repo,
            dry_run=bool(args.dry_run),
            auto_create_labels=not bool(getattr(args, "no_auto_create_labels", False)),
            preflight_labels=True,
            check_disjoint=False,
        )
    except ValueError as exc:
        if check_disjoint and str(exc).startswith("Owned glob overlap detected"):
            print(str(exc), file=sys.stderr)
            return 1
        raise
    print(json.dumps(result, indent=2))
    return 0
