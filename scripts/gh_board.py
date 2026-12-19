"""Portable Jira-grade GitHub Issues, Native Sub-Issues (Epics) & Projects v2 CLI for Fractalpus.

Zero hardcoded repository or project names! Resolves repository in order:
  1. `--repo owner/name`
  2. `config_loader` (`.ops/fractalpus.json` -> `github.repo`, or legacy `.ops/ORG_CONFIG.json`)
  3. `gh repo view --json nameWithOwner`

Capabilities:
  - `bootstrap` (alias: `bootstrap-labels`): Idempotently stamp standard Fractalpus Jira labels
    (`type:*`, `priority:*`, `level:*`, `status:*`, `harness:*`, plus configured `github.labels`
    and optional `github.area_labels`).
  - `create`: Create an Epic or Ticket, optionally attach native GitHub `issueType`, link to parent
    `--epic <num>` via GraphQL `addSubIssue`, and add to GitHub Project v2 if configured.
  - `link`: Wire existing child ticket `#M` as a native GitHub sub-issue of Epic `#N`.
  - `transition`: Atomically swap `status:*` labels (`ready` | `in-progress` | `in-review` |
    `blocked` | `blocked-decision` | `blocked-compute`), optionally post shift note.
  - `comment`: Post a receipt or status comment on an issue (`--body` or `--body-file`).
  - `close`: Strip stale `status:*` labels, post merged PR/SHA receipt comment, and close a finished issue.
  - `board`: Render a high-SNR JSON or Markdown roll-up of active Epics, child tickets, and Board gates.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import config_loader  # noqa: E402

STANDARD_LABELS: tuple[tuple[str, str, str], ...] = (
    ("type:epic", "5319E7", "L1-owned multi-ticket Epic with native GitHub sub-issues"),
    ("type:decision", "FBCA04", "Board / Founder architectural or spend decision gate"),
    ("type:bug", "D73A4A", "Verified defect or broken seam with file:line receipt"),
    ("type:feature", "0E8A16", "New capability or architectural wiring"),
    ("type:hygiene", "BFD4F2", "Dead-code deletion, doc sync, or worktree/CI cleanup"),
    ("type:spike", "C5DEF5", "Time-boxed empirical investigation or A/B experiment"),
    ("priority:P0", "B60205", "Critical blocker"),
    ("priority:P1", "D93F0B", "High-leverage velocity or quality work"),
    ("priority:P2", "FBCA04", "Follow-up work after P0/P1 clear"),
    ("level:L0", "000000", "L0 Executive Coordinator / Board scope"),
    ("level:L1", "1D76DB", "L1 Mission Coordinator conversation (/swarm)"),
    ("level:L2", "0052CC", "L2 Scoped Execution / Investigation conversation (/swarm)"),
    ("level:L3", "0E8A16", "L3 Scoped Execution Conversation (Mode A)"),
    ("harness:gemini", "4285F4", "Executed or verified by Antigravity Gemini"),
    ("harness:astra", "10A37F", "Executed or red-teamed by OpenAI Codex GPT-6.3 Astra"),
    ("status:ready", "0E8A16", "Unblocked, scoped, and ready for swarm pickup"),
    ("status:in-progress", "1D76DB", "Actively claimed by a live shift"),
    ("status:in-review", "5319E7", "PR open and undergoing @skeptic / Astra audit"),
    ("status:blocked", "D93F0B", "Blocked on external dependency or decision"),
    ("status:blocked-decision", "E99695", "Awaiting explicit Founder / Board decision"),
    ("status:blocked-compute", "F9D0C4", "Awaiting external compute / GPU allocation"),
)

VALID_STATUSES = frozenset({
    "ready",
    "in-progress",
    "in-review",
    "blocked",
    "blocked-decision",
    "blocked-compute",
    "blocked-gpu",
})


def _load_org_config(cwd: pathlib.Path | None = None) -> dict[str, Any]:
    return config_loader.load_config(cwd)


def run_gh(args: list[str], stdin_text: str | None = None) -> str:
    proc = subprocess.run(
        ["gh", *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout.strip()


def graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = json.dumps({"query": query, "variables": variables or {}})
    out = run_gh(["api", "graphql", "--input", "-"], stdin_text=payload)
    data = json.loads(out)
    if "errors" in data:
        msgs = "; ".join(str(e.get("message", "")) for e in data["errors"])
        if "already has a parent" in msgs.lower() or "duplicate sub-issues" in msgs.lower():
            return data
        raise RuntimeError(f"GraphQL error: {msgs}")
    return data


def resolve_repo(explicit: str = "", cwd: pathlib.Path | None = None) -> str:
    resolved = config_loader.resolve_github_repo(explicit=explicit, cwd=cwd)
    if resolved:
        return resolved
    data = json.loads(run_gh(["repo", "view", "--json", "nameWithOwner"]))
    return str(data["nameWithOwner"])


def compute_status_label_delta(existing_labels: list[str], target_status: str) -> tuple[str, list[str]]:
    norm = target_status.strip().removeprefix("status:")
    if norm not in VALID_STATUSES:
        raise ValueError(f"Invalid status {target_status!r}; expected one of {sorted(VALID_STATUSES)}")
    add_label = f"status:{norm}"
    remove_labels = [lb for lb in existing_labels if lb.startswith("status:") and lb != add_label]
    return add_label, remove_labels


def compute_close_label_removals(existing_labels: list[str]) -> list[str]:
    return [lb for lb in existing_labels if lb.startswith("status:")]


def build_add_subissue_mutation(parent_node_id: str, child_node_id: str) -> dict[str, Any]:
    return {
        "query": (
            "mutation($parentId: ID!, $childId: ID!) {"
            " addSubIssue(input: {issueId: $parentId, subIssueId: $childId, replaceParent: true}) {"
            " issue { number } subIssue { number } } }"
        ),
        "variables": {"parentId": parent_node_id, "childId": child_node_id},
    }


def cmd_bootstrap(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    gh_cfg = config_loader.resolve_github(cfg=_load_org_config())
    labels = list(STANDARD_LABELS)
    seen = {name.lower() for name, _, _ in labels}
    group_colors = {
        "status": "1D76DB",
        "level": "0052CC",
        "priority": "D93F0B",
        "type": "0E8A16",
    }
    for grp, items in (gh_cfg.get("labels") or {}).items():
        if not isinstance(items, list):
            continue
        color = group_colors.get(str(grp).lower(), "EDEDED")
        for item in items:
            name = str(item).strip()
            if name and name.lower() not in seen:
                labels.append((name, color, f"Configured {grp} label"))
                seen.add(name.lower())
    for item in gh_cfg.get("area_labels") or []:
        if isinstance(item, dict) and item.get("name"):
            name = str(item["name"]).strip()
            if name and name.lower() not in seen:
                labels.append((name, str(item.get("color") or "EDEDED"), str(item.get("description") or "")))
                seen.add(name.lower())
    for name, color, desc in labels:
        run_gh(["label", "create", name, "-R", repo, "--color", color, "--description", desc, "--force"])
    print(json.dumps({"repo": repo, "synced_labels": len(labels)}))
    return 0


def _get_issue_node(repo: str, num: int) -> dict[str, Any]:
    return json.loads(run_gh(["issue", "view", str(num), "-R", repo, "--json", "id,number,title,labels,url"]))


def cmd_link(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    parent = _get_issue_node(repo, args.epic)
    child = _get_issue_node(repo, args.issue)
    mut = build_add_subissue_mutation(parent["id"], child["id"])
    graphql(mut["query"], mut["variables"])
    print(json.dumps({"repo": repo, "epic": args.epic, "sub_issue": args.issue, "linked": True}))
    return 0


def cmd_create(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    body = pathlib.Path(args.body_file).read_text(encoding="utf-8") if args.body_file else (args.body or "")
    cmd = ["issue", "create", "-R", repo, "--title", args.title, "--body-file", "-"]
    if args.milestone:
        cmd.extend(["--milestone", args.milestone])
    for lb in args.label or []:
        for part in lb.split(","):
            if part.strip():
                cmd.extend(["--label", part.strip()])
    url = run_gh(cmd, stdin_text=body)
    num = int(url.rstrip("/").split("/")[-1])
    info = _get_issue_node(repo, num)
    if args.epic:
        parent = _get_issue_node(repo, args.epic)
        mut = build_add_subissue_mutation(parent["id"], info["id"])
        graphql(mut["query"], mut["variables"])
    print(json.dumps({"repo": repo, "number": num, "url": info["url"], "epic": args.epic or None}))
    return 0


def cmd_transition(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    info = _get_issue_node(repo, args.issue)
    cur_labels = [lb["name"] for lb in info.get("labels", []) if isinstance(lb, dict) and "name" in lb]
    add_lb, rem_lbs = compute_status_label_delta(cur_labels, args.status)
    edit_cmd = ["issue", "edit", str(args.issue), "-R", repo, "--add-label", add_lb]
    for rlb in rem_lbs:
        edit_cmd.extend(["--remove-label", rlb])
    run_gh(edit_cmd)
    if args.comment:
        run_gh(["issue", "comment", str(args.issue), "-R", repo, "--body-file", "-"], stdin_text=args.comment)
    print(json.dumps({"repo": repo, "issue": args.issue, "added": add_lb, "removed": rem_lbs}))
    return 0


def cmd_comment(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    body = pathlib.Path(args.body_file).read_text(encoding="utf-8") if args.body_file else (args.body or "")
    if not body.strip():
        raise ValueError("Comment body cannot be empty; pass --body or --body-file.")
    run_gh(["issue", "comment", str(args.issue), "-R", repo, "--body-file", "-"], stdin_text=body)
    print(json.dumps({"repo": repo, "issue": args.issue, "commented": True}))
    return 0


def cmd_close(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    info = _get_issue_node(repo, args.issue)
    cur_labels = [lb["name"] for lb in info.get("labels", []) if isinstance(lb, dict) and "name" in lb]
    rem_lbs = compute_close_label_removals(cur_labels)
    if rem_lbs:
        edit_cmd = ["issue", "edit", str(args.issue), "-R", repo]
        for rlb in rem_lbs:
            edit_cmd.extend(["--remove-label", rlb])
        run_gh(edit_cmd)
    if args.comment:
        run_gh(["issue", "comment", str(args.issue), "-R", repo, "--body-file", "-"], stdin_text=args.comment)
    run_gh(["issue", "close", str(args.issue), "-R", repo])
    print(json.dumps({"repo": repo, "issue": args.issue, "closed": True, "removed": rem_lbs}))
    return 0


def is_first_class_feature_ticket(label_names: set[str]) -> bool:
    """Reject hygiene/docs/chore grunt work when counting peer-swarm feature lanes."""
    lowered = {lb.lower() for lb in label_names}
    if lowered & {"type:hygiene", "documentation", "chore", "good first issue"}:
        return False
    return bool(lowered & {"feature", "type:feature", "design", "enhancement"})


def evaluate_peer_swarm_lanes(
    issues: list[dict[str, Any]],
    peer_swarms: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    reports: list[dict[str, Any]] = []
    for peer in peer_swarms:
        if not isinstance(peer, dict) or not str(peer.get("owner_label") or "").strip():
            continue
        owner_lb = str(peer["owner_label"]).strip()
        min_req = int(peer.get("min_ready_feature_tickets") or 2)
        matched_lines: list[str] = []
        feature_count = 0
        for it in issues:
            lbs = {lb["name"] for lb in it.get("labels", []) if isinstance(lb, dict) and "name" in lb}
            if owner_lb not in lbs or "type:epic" in lbs:
                continue
            is_feat = is_first_class_feature_ticket(lbs)
            if is_feat:
                feature_count += 1
            tag = "feature" if is_feat else "non-feature"
            matched_lines.append(f"- #{it['number']} {it['title']} [`{tag}`]")
        reports.append({
            "name": str(peer.get("name") or owner_lb),
            "roles": list(peer.get("roles") or []),
            "owner_label": owner_lb,
            "relay_issue": peer.get("relay_issue"),
            "min_ready_feature_tickets": min_req,
            "feature_count": feature_count,
            "healthy": feature_count >= min_req,
            "lines": matched_lines,
        })
    return reports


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
    run = runner or run_gh
    req = _normalize_plan_labels(required_labels)
    raw = run(["label", "list", "-R", repo, "--limit", "500", "--json", "name"])
    existing_items = json.loads(raw) if raw else []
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

    std_meta = {name.lower(): (color, desc) for name, color, desc in STANDARD_LABELS}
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


def validate_wave_plan(plan: Any) -> list[str]:
    """Validate declarative wave plan structure before executing any GitHub mutations."""
    errs: list[str] = []
    if not isinstance(plan, dict):
        return ["plan root must be a JSON object"]

    seen_keys: set[str] = set()

    def _check_entry(item: Any, ctx: str) -> None:
        if not isinstance(item, dict):
            errs.append(f"{ctx}: must be a JSON object")
            return
        key = str(item.get("key") or "").strip()
        if not key:
            errs.append(f"{ctx}: missing non-empty 'key'")
        elif key in seen_keys:
            errs.append(f"{ctx}: duplicate key {key!r}")
        else:
            seen_keys.add(key)

        ex = item.get("existing_issue", 0)
        has_existing = False
        if ex not in (None, 0, ""):
            if isinstance(ex, bool) or not isinstance(ex, int) or ex < 1:
                errs.append(f"{ctx} ({key or '?'}): invalid existing_issue {ex!r}")
            else:
                has_existing = True
        if not has_existing and not str(item.get("title") or "").strip():
            errs.append(f"{ctx} ({key or '?'}): missing non-empty 'title'")

        status = str(item.get("status") or "").strip()
        if status:
            norm_st = status.removeprefix("status:")
            if norm_st not in VALID_STATUSES:
                errs.append(f"{ctx} ({key or '?'}): invalid status {status!r}")

        labels = item.get("labels")
        if labels is not None and (not isinstance(labels, list) or not all(isinstance(x, str) for x in labels)):
            errs.append(f"{ctx} ({key or '?'}): 'labels' must be a list of strings")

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

    return errs


def apply_wave_plan(
    plan: dict[str, Any],
    *,
    repo: str,
    dry_run: bool = False,
    auto_create_labels: bool = True,
    preflight_labels: bool | None = None,
    runner=None,
    gql=None,
) -> dict[str, Any]:
    """Declaratively create/reuse Epics, native Sub-Issues, labels & status transitions."""
    errs = validate_wave_plan(plan)
    if errs:
        raise ValueError("Invalid wave plan: " + "; ".join(errs))

    run = runner or run_gh
    run_gql = gql or graphql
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
        if isinstance(ex, int) and ex > 0:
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
        num = int(url.rstrip("/").split("/")[-1])
        info = _get_node(num)
        return num, info

    def _maybe_transition(num: int, info: dict[str, Any], status_val: str) -> None:
        st = status_val.strip()
        if not st:
            return
        cur_labels = [lb["name"] for lb in info.get("labels", []) if isinstance(lb, dict) and "name" in lb]
        add_lb, rem_lbs = compute_status_label_delta(cur_labels, st)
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
            id_map[ek] = ex if isinstance(ex, int) and ex > 0 else None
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
                id_map[sk] = sex if isinstance(sex, int) and sex > 0 else None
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
            id_map[ik] = iex if isinstance(iex, int) and iex > 0 else None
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
        label_preflight = ensure_plan_labels(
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
            s_num, s_info = _create_or_reuse(sub)
            mut = build_add_subissue_mutation(ep_info["id"], s_info["id"])
            run_gql(mut["query"], mut["variables"])
            _maybe_transition(s_num, s_info, str(sub.get("status") or ""))
            id_map[sk] = s_num
            subs_out.append({"key": sk, "number": s_num, "linked": True})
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

    explicit_repo = str(args.repo or plan.get("repo") or "").strip()
    if args.dry_run:
        repo = config_loader.resolve_github_repo(explicit=explicit_repo) or explicit_repo or "<unspecified>"
    else:
        repo = resolve_repo(explicit_repo)

    result = apply_wave_plan(
        plan,
        repo=repo,
        dry_run=bool(args.dry_run),
        auto_create_labels=not bool(getattr(args, "no_auto_create_labels", False)),
        preflight_labels=True,
    )
    print(json.dumps(result, indent=2))
    return 0


def cmd_board(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    peer_cfg = config_loader.resolve_peer_swarms(cfg=_load_org_config())
    issues = json.loads(
        run_gh([
            "issue", "list", "-R", repo, "--state", "open", "--limit", "100",
            "--json", "number,title,labels,milestone,url",
        ])
    )
    peer_reports = evaluate_peer_swarm_lanes(issues, peer_cfg)
    if args.format == "json":
        print(json.dumps({"repo": repo, "open_count": len(issues), "peer_swarms": peer_reports, "issues": issues}, indent=2))
        return 0
    epics, decisions, ready, active, blocked = [], [], [], [], []
    for it in issues:
        lbs = {lb["name"] for lb in it.get("labels", [])}
        ms = (it.get("milestone") or {}).get("title", "")
        owners = sorted(lb for lb in lbs if lb.startswith("owner:"))
        owner_badge = f" [{', '.join(owners)}]" if owners else ""
        line = f"- #{it['number']} {it['title']}{owner_badge}" + (f" (`{ms}`)" if ms else "")
        if "type:epic" in lbs:
            epics.append(line)
        elif "type:decision" in lbs or "status:blocked-decision" in lbs:
            decisions.append(line)
        elif "status:in-progress" in lbs or "status:in-review" in lbs:
            active.append(line)
        elif "status:blocked" in lbs or "status:blocked-compute" in lbs or "status:blocked-gpu" in lbs:
            blocked.append(line)
        else:
            ready.append(line)
    sections = [
        f"# GitHub Swarm Board — `{repo}` (`{len(issues)}` Open)",
    ]
    for pr in peer_reports:
        roles_str = ", ".join(pr["roles"]) if pr["roles"] else pr["owner_label"]
        hdr = (
            f"## Peer Swarm Lanes — {pr['name']} (`{roles_str}` · `{pr['owner_label']}` · "
            f"`{pr['feature_count']}/{pr['min_ready_feature_tickets']}` First-Class Feature Tickets)"
        )
        body_lines = list(pr["lines"]) or ["- *(none assigned — hogging risk!)*"]
        if not pr["healthy"]:
            relay_hint = f" and post menu on Relay Issue #{pr['relay_issue']}" if pr.get("relay_issue") else ""
            body_lines.insert(
                0,
                f"- **[ANTI-HOGGING GATE FAILED]** `{pr['name']}` has only `{pr['feature_count']}/{pr['min_ready_feature_tickets']}` "
                f"first-class feature tickets (`feature`/`type:feature`, zero hygiene/docs grunt work!). "
                f"Curate & label `{pr['owner_label']}` feature lanes{relay_hint} BEFORE spawning new local shifts!",
            )
        sections.append(hdr + "\n" + "\n".join(body_lines))
    sections.extend([
        f"## Active Epics (`{len(epics)}`)\n" + ("\n".join(epics) or "- *(none)*"),
        f"## Board / Founder Decision Gates (`{len(decisions)}`)\n" + ("\n".join(decisions) or "- *(none)*"),
        f"## In Progress / In Review (`{len(active)}`)\n" + ("\n".join(active) or "- *(none)*"),
        f"## Ready Queue (`{len(ready)}`)\n" + ("\n".join(ready) or "- *(none)*"),
        f"## Blocked on GPU / Compute (`{len(blocked)}`)\n" + ("\n".join(blocked) or "- *(none)*"),
    ])
    print("\n\n".join(sections))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Fractalpus Jira-Grade GitHub Epic & Ticket CLI")
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p_boot = sub.add_parser(
        "bootstrap",
        aliases=["bootstrap-labels"],
        help="Idempotently stamp Jira-style labels on GitHub repo",
    )
    p_boot.add_argument("--repo", default="")
    p_boot.set_defaults(func=cmd_bootstrap)

    p_create = sub.add_parser("create", help="Create Epic or Ticket and optionally link as native sub-issue")
    p_create.add_argument("--repo", default="")
    p_create.add_argument("--title", required=True)
    p_create.add_argument("--body", default="")
    p_create.add_argument("--body-file", default="")
    p_create.add_argument("--milestone", default="")
    p_create.add_argument("--label", action="append", default=[])
    p_create.add_argument("--epic", type=int, default=0, help="Parent Epic issue number to link via addSubIssue")
    p_create.set_defaults(func=cmd_create)

    p_link = sub.add_parser("link", help="Link existing issue as native sub-issue of an Epic")
    p_link.add_argument("--repo", default="")
    p_link.add_argument("--epic", type=int, required=True)
    p_link.add_argument("--issue", type=int, required=True)
    p_link.set_defaults(func=cmd_link)

    p_tr = sub.add_parser("transition", help="Atomically transition status:* label and optional shift comment")
    p_tr.add_argument("--repo", default="")
    p_tr.add_argument("--issue", type=int, required=True)
    p_tr.add_argument("--status", required=True)
    p_tr.add_argument("--comment", default="")
    p_tr.set_defaults(func=cmd_transition)

    p_cm = sub.add_parser("comment", help="Post a receipt or status comment on a GitHub issue")
    p_cm.add_argument("--repo", default="")
    p_cm.add_argument("--issue", type=int, required=True)
    p_cm.add_argument("--body", default="")
    p_cm.add_argument("--body-file", default="")
    p_cm.set_defaults(func=cmd_comment)

    p_cl = sub.add_parser("close", help="Strip status:* labels, post merged SHA receipt comment, and close issue")
    p_cl.add_argument("--repo", default="")
    p_cl.add_argument("--issue", type=int, required=True)
    p_cl.add_argument("--comment", required=True)
    p_cl.set_defaults(func=cmd_close)

    p_bd = sub.add_parser("board", help="Render high-SNR Epic/Decision/Queue summary")
    p_bd.add_argument("--repo", default="")
    p_bd.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p_bd.set_defaults(func=cmd_board)

    p_ap = sub.add_parser("apply-plan", help="Declaratively batch-create Epics, native Sub-Issues, labels, and status transitions")
    p_ap.add_argument("--file", required=True, help="Path to wave plan JSON file, or '-' for stdin (UTF-8-sig / BOM safe)")
    p_ap.add_argument("--repo", default="", help="Override GitHub repo (owner/name)")
    p_ap.add_argument("--dry-run", action="store_true", help="Validate plan and print planned ops + placeholder id_map with zero gh mutations")
    p_ap.add_argument(
        "--no-auto-create-labels",
        action="store_true",
        help="Fail before creating any issue if any required plan label is missing instead of auto-creating it",
    )
    p_ap.set_defaults(func=cmd_apply_plan)
    return ap


def _run_self_test() -> int:
    assert len(STANDARD_LABELS) >= 20
    std_by_name = {name: (color, desc) for name, color, desc in STANDARD_LABELS}
    assert "level:L3" in std_by_name, "Missing level:L3 in STANDARD_LABELS"
    assert std_by_name["level:L3"][0] == "0E8A16" and std_by_name["level:L3"][1].strip()
    add_lb, rem_lbs = compute_status_label_delta(["type:bug", "status:ready", "status:blocked-decision"], "in-progress")
    assert add_lb == "status:in-progress" and sorted(rem_lbs) == ["status:blocked-decision", "status:ready"]
    blk_lb, blk_rem = compute_status_label_delta(["status:in-progress"], "blocked")
    assert blk_lb == "status:blocked" and blk_rem == ["status:in-progress"]
    try:
        compute_status_label_delta([], "bogus-state")
        raise AssertionError("Expected ValueError on invalid status")
    except ValueError:
        pass
    mut = build_add_subissue_mutation("I_parent123", "I_child456")
    assert "addSubIssue" in mut["query"] and mut["variables"]["parentId"] == "I_parent123"
    assert compute_close_label_removals(["feature", "status:in-review", "level:L2"]) == ["status:in-review"]
    assert compute_close_label_removals(["feature", "status:in-review", "level:L3"]) == ["status:in-review"]
    sample_issues = [
        {"number": 11, "title": "API Pagination", "labels": [{"name": "owner:partner-swarm"}, {"name": "feature"}]},
        {"number": 99, "title": "Typo cleanup", "labels": [{"name": "owner:partner-swarm"}, {"name": "type:hygiene"}, {"name": "feature"}]},
    ]
    rep = evaluate_peer_swarm_lanes(sample_issues, [{"name": "Partner Swarm", "owner_label": "owner:partner-swarm", "min_ready_feature_tickets": 2}])
    assert rep[0]["feature_count"] == 1 and rep[0]["healthy"] is False, rep
    sample_issues.append({"number": 42, "title": "Webhook Retries", "labels": [{"name": "owner:partner-swarm"}, {"name": "type:feature"}]})
    rep2 = evaluate_peer_swarm_lanes(sample_issues, [{"name": "Partner Swarm", "owner_label": "owner:partner-swarm", "min_ready_feature_tickets": 2}])
    assert rep2[0]["feature_count"] == 2 and rep2[0]["healthy"] is True, rep2
    parser = _build_parser()
    assert parser.parse_args(["bootstrap-labels"]).func is cmd_bootstrap
    cm_args = parser.parse_args(["comment", "--issue", "12", "--body", "receipt"])
    assert cm_args.func is cmd_comment and cm_args.issue == 12 and cm_args.body == "receipt"
    ap_args = parser.parse_args(["apply-plan", "--file", "plan.json", "--no-auto-create-labels"])
    assert ap_args.func is cmd_apply_plan and ap_args.no_auto_create_labels is True
    sample_plan = {
        "epics": [
            {
                "key": "ep1",
                "title": "Epic",
                "labels": ["type:epic", "priority:P1"],
                "status": "in-progress",
                "sub_issues": [{"key": "s1", "title": "Sub", "labels": ["type:research"], "status": "ready"}],
            }
        ],
        "standalone_issues": [{"key": "i1", "title": "One", "labels": ["type:bug,level:L2,level:L3"]}],
    }
    req_lbs = collect_plan_labels(sample_plan)
    assert req_lbs == ["level:L2", "level:L3", "priority:P1", "status:in-progress", "status:ready", "type:bug", "type:epic", "type:research"], req_lbs
    created_calls: list[list[str]] = []

    def _mock_preflight(args: list[str], stdin_text: str | None = None) -> str:
        if args[:2] == ["label", "list"]:
            return json.dumps([{"name": "type:epic"}, {"name": "status:ready"}])
        if args[:2] == ["label", "create"]:
            created_calls.append(args)
            return ""
        raise AssertionError(f"Unexpected call: {args}")

    pf = ensure_plan_labels("acme/demo", req_lbs, auto_create=True, runner=_mock_preflight)
    assert pf["existing_count"] == 2 and "type:research" in pf["created"] and "type:epic" not in pf["created"]
    assert any("--color" in c and "5319E7" in c for c in created_calls if c[2] == "type:research")
    try:
        ensure_plan_labels("acme/demo", req_lbs, auto_create=False, runner=_mock_preflight)
        raise AssertionError("Expected ValueError on missing labels with auto_create=False")
    except ValueError as exc:
        assert "type:research" in str(exc)
    print("PASS: portable gh_board self-test verified (Jira label taxonomy including level:L3, bootstrap-labels alias, comment, atomic status transitions including blocked, close cleanup, native addSubIssue mutation, peer-swarm anti-hogging gate, apply-plan label pre-flight).")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)
    if args.self_test:
        return _run_self_test()
    if not getattr(args, "func", None):
        ap.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
