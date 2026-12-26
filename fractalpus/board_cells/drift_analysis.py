"""Pure offline board drift analysis across open issues, PRs, and shift cards."""
from __future__ import annotations

import datetime as _dt
from typing import Any

from .drift_helpers import (
    ALL_FINDING_KINDS,
    SEVERITY_ORDER,
    _CYCLE_RELATION_KINDS,
    _DORMANT_MATURITY_STAGES,
    _MEGA_EPIC_LEAF_LEVELS,
    _MEGA_EPIC_NON_CONTAINER_TYPES,
    _MEGA_EPIC_OBJECTIVE_RE,
    _MEGA_EPIC_OUTCOME_RE,
    _collect_issue_relations,
    _find_relation_cycles,
    _issue_has_parent_epic,
    _label_names,
    _parse_iso_dt,
    _parse_positive_int,
    _pr_closing_refs,
    _pr_mentions_issue,
    parse_maturity_stage,
)
from .lifecycle import is_container_issue
from .subissues import _extract_issue_parent_number, _extract_issue_subissues


def analyze_board_drift(
    issues: list[dict[str, Any]],
    *,
    open_prs: list[dict[str, Any]] | None = None,
    merged_prs: list[dict[str, Any]] | None = None,
    shift_cards: list[dict[str, Any]] | None = None,
    ops_dir_provided: bool = False,
    stale_hours: float = 24.0,
    now: _dt.datetime | None = None,
    repo: str = "",
    strict: bool = False,
) -> dict[str, Any]:
    """Pure offline drift analysis across open issues, PRs, and optional ops shift cards."""
    if stale_hours < 0:
        raise ValueError(f"stale_hours must be >= 0, got {stale_hours!r}")
    ref_now = _parse_iso_dt(now) or _dt.datetime.now(_dt.timezone.utc)
    open_pr_list = [p for p in (open_prs or []) if isinstance(p, dict)]
    merged_pr_list = [p for p in (merged_prs or []) if isinstance(p, dict)]
    card_list = [c for c in (shift_cards or []) if isinstance(c, dict)]

    # Index merged PRs by closing issue references.
    merged_by_issue: dict[int, list[int]] = {}
    for pr in merged_pr_list:
        pr_num = _parse_positive_int(pr.get("number"))
        if pr_num is None:
            continue
        for ref_num in _pr_closing_refs(pr):
            merged_by_issue.setdefault(ref_num, [])
            if pr_num not in merged_by_issue[ref_num]:
                merged_by_issue[ref_num].append(pr_num)

    # Index shift cards by ticket_issue.
    cards_by_issue: dict[int, list[dict[str, Any]]] = {}
    for card in card_list:
        t_num = _parse_positive_int(card.get("ticket_issue"))
        if t_num is not None:
            cards_by_issue.setdefault(t_num, []).append(card)

    repo_flag = f" -R {repo}" if repo else ""
    findings: list[dict[str, Any]] = []
    open_issues_checked = 0

    # Pre-index all issues (open and closed) for mega-epic & relation cycle checks.
    issue_by_num: dict[int, dict[str, Any]] = {}
    state_by_num: dict[int, str] = {}
    open_issue_nums: set[int] = set()
    mega_epic_nums: set[int] = set()
    open_mega_epic_nums: set[int] = set()
    mega_children: dict[int, dict[int, str]] = {}
    relation_edges: dict[int, list[int]] = {}

    for issue in issues:
        if not isinstance(issue, dict):
            continue
        num = _parse_positive_int(issue.get("number"))
        if num is None:
            continue
        state = str(issue.get("state") or "OPEN").strip().upper()
        issue_by_num[num] = issue
        state_by_num[num] = state
        lower_set = {lb.lower() for lb in _label_names(issue)}
        if state == "OPEN":
            open_issue_nums.add(num)
        if "type:mega-epic" in lower_set:
            mega_epic_nums.add(num)
            if state == "OPEN":
                open_mega_epic_nums.add(num)
            mega_children.setdefault(num, {})

    for num, issue in issue_by_num.items():
        rels = _collect_issue_relations(issue)
        for rel in rels:
            if rel["kind"] in _CYCLE_RELATION_KINDS:
                # Unified waits-on / depends-on edge direction:
                # A depends_on B -> A -> B; A blocks B -> B -> A; A portfolio_child B -> A -> B
                if rel["kind"] == "blocks":
                    src, dst = rel["target"], num
                else:
                    src, dst = num, rel["target"]
                targets = relation_edges.setdefault(src, [])
                if dst not in targets:
                    targets.append(dst)
            if num in mega_epic_nums and rel["kind"] == "portfolio_child":
                child_num = rel["target"]
                mega_children[num].setdefault(child_num, state_by_num.get(child_num, ""))
        if num in mega_epic_nums:
            for sub in _extract_issue_subissues(issue):
                child_num = sub["number"]
                child_state = sub["state"] or state_by_num.get(child_num, "")
                mega_children[num][child_num] = child_state
        parent_num = _extract_issue_parent_number(issue)
        if parent_num is not None and parent_num in mega_epic_nums:
            mega_children[parent_num][num] = state_by_num.get(num, "")

    children_of_any_mega: set[int] = set()
    for ch_map in mega_children.values():
        children_of_any_mega.update(ch_map.keys())

    for issue in issues:
        if not isinstance(issue, dict):
            continue
        state = str(issue.get("state") or "OPEN").strip().upper()
        if state != "OPEN":
            continue
        num = _parse_positive_int(issue.get("number"))
        if num is None:
            continue
        open_issues_checked += 1
        title = str(issue.get("title") or "").strip()
        labels = _label_names(issue)
        lower_labels = [lb.lower() for lb in labels]
        lower_set = set(lower_labels)
        is_epic = is_container_issue(lower_labels)
        is_mega_epic = "type:mega-epic" in lower_set
        is_regular_epic = "type:epic" in lower_set and not is_mega_epic

        # 1. status_conflict (P0)
        status_labels = sorted({lb for lb in lower_labels if lb.startswith("status:")})
        if len(status_labels) > 1:
            joined = ", ".join(status_labels)
            target = status_labels[0].removeprefix("status:")
            findings.append({
                "severity": "P0",
                "kind": "status_conflict",
                "issue_number": num,
                "title": title,
                "reason": f"Issue carries multiple status labels simultaneously: {joined}.",
                "remediation": f"fractalpus board transition{repo_flag} --issue {num} --status {target}",
            })

        # 2. merged_pr_unclosed_issue (P0)
        merged_refs = sorted(merged_by_issue.get(num, []))
        if merged_refs:
            pr_list_str = ", ".join(f"#{p}" for p in merged_refs)
            findings.append({
                "severity": "P0",
                "kind": "merged_pr_unclosed_issue",
                "issue_number": num,
                "title": title,
                "reason": f"Issue remained open after merged PR closing ref(s): {pr_list_str}.",
                "remediation": f'gh issue close {num}{repo_flag} --comment "Closed by merged PR {pr_list_str}"',
            })

        # 3. stale_in_progress (P0 if linked shift card(s) retired/completed; else P1)
        if "status:in-progress" in lower_set:
            has_open_pr = any(_pr_mentions_issue(pr, num) for pr in open_pr_list)
            ts = _parse_iso_dt(issue.get("updatedAt")) or _parse_iso_dt(issue.get("createdAt"))
            age_hours = (ref_now - ts).total_seconds() / 3600.0 if ts is not None else None
            if ops_dir_provided:
                linked = cards_by_issue.get(num, [])
                if linked and all(bool(c.get("is_terminal")) for c in linked):
                    statuses = sorted({str(c.get("status") or "retired") for c in linked})
                    findings.append({
                        "severity": "P0",
                        "kind": "stale_in_progress",
                        "issue_number": num,
                        "title": title,
                        "reason": (
                            f"Issue is status:in-progress but linked shift card(s) are already "
                            f"terminal ({', '.join(statuses)})."
                        ),
                        "remediation": f"fractalpus board transition{repo_flag} --issue {num} --status {'in-review' if has_open_pr else 'ready'}",
                    })
                elif not linked:
                    findings.append({
                        "severity": "P1",
                        "kind": "stale_in_progress",
                        "issue_number": num,
                        "title": title,
                        "reason": "Issue is status:in-progress with no linked shift card found in --ops-dir.",
                        "remediation": f"fractalpus board transition{repo_flag} --issue {num} --status {'in-review' if has_open_pr else 'ready'}",
                    })
                elif not has_open_pr and age_hours is not None and age_hours > stale_hours:
                    findings.append({
                        "severity": "P1",
                        "kind": "stale_in_progress",
                        "issue_number": num,
                        "title": title,
                        "reason": (
                            f"Issue is status:in-progress with no open PR and last updated "
                            f"{age_hours:.1f}h ago (> {stale_hours:g}h threshold)."
                        ),
                        "remediation": f"fractalpus board transition{repo_flag} --issue {num} --status ready",
                    })
            elif not has_open_pr and age_hours is not None and age_hours > stale_hours:
                findings.append({
                    "severity": "P1",
                    "kind": "stale_in_progress",
                    "issue_number": num,
                    "title": title,
                    "reason": (
                        f"Issue is status:in-progress with no open PR and last updated "
                        f"{age_hours:.1f}h ago (> {stale_hours:g}h threshold)."
                    ),
                    "remediation": f"fractalpus board transition{repo_flag} --issue {num} --status ready",
                })

        # 4. orphan_sub_issue (P1)
        if "level:l2" in lower_set and not is_epic and not _issue_has_parent_epic(issue):
            findings.append({
                "severity": "P1",
                "kind": "orphan_sub_issue",
                "issue_number": num,
                "title": title,
                "reason": "Issue is labeled level:L2 with no parent Epic metadata or Epic #N reference.",
                "remediation": f"fractalpus board link{repo_flag} --epic <EPIC_NUM> --issue {num}",
            })

        # 5. missing_level_label (P2)
        has_level = any(lb.startswith("level:l") for lb in lower_labels)
        if not is_epic and not has_level:
            findings.append({
                "severity": "P2",
                "kind": "missing_level_label",
                "issue_number": num,
                "title": title,
                "reason": "Open non-epic issue is missing a level:L* label.",
                "remediation": f"gh issue edit {num}{repo_flag} --add-label level:L2",
            })

        # 6. mega_epic_orphan / mega_epic_close_readiness / mega_epic_starvation (P1)
        updated_ts = _parse_iso_dt(issue.get("updatedAt"))
        updated_age_hours = (ref_now - updated_ts).total_seconds() / 3600.0 if updated_ts is not None else None
        if is_mega_epic:
            child_map = mega_children.get(num, {})
            if not child_map:
                findings.append({
                    "severity": "P1",
                    "kind": "mega_epic_orphan",
                    "issue_number": num,
                    "title": title,
                    "reason": "Open type:mega-epic has zero linked children (no subIssues, portfolio_child relation, or child parent link).",
                    "remediation": f"fractalpus board relate{repo_flag} --from {num} --to <EPIC_NUM> --kind portfolio_child --link",
                })
            else:
                child_states = [st or state_by_num.get(cnum, "") for cnum, st in child_map.items()]
                all_closed = bool(child_states) and all(st == "CLOSED" for st in child_states)
                if all_closed:
                    findings.append({
                        "severity": "P1",
                        "kind": "mega_epic_close_readiness",
                        "issue_number": num,
                        "title": title,
                        "reason": (
                            f"All {len(child_map)} linked child issue(s) are CLOSED; "
                            "Mega-Epic is ready to close with a portfolio rollup receipt."
                        ),
                        "remediation": f'fractalpus board close{repo_flag} --issue {num} --comment "Verified all {len(child_map)} child issues closed"',
                    })
                elif "status:in-review" in lower_set and any(st == "OPEN" for st in child_states):
                    open_children = sorted(cnum for cnum, st in child_map.items() if (st or state_by_num.get(cnum, "")) == "OPEN")
                    open_str = ", ".join(f"#{c}" for c in open_children)
                    findings.append({
                        "severity": "P1",
                        "kind": "mega_epic_close_readiness",
                        "issue_number": num,
                        "title": title,
                        "reason": f"Mega-Epic is labeled status:in-review while linked child issue(s) remain OPEN: {open_str}.",
                        "remediation": f"fractalpus board transition{repo_flag} --issue {num} --status in-progress",
                    })
                if not all_closed and updated_age_hours is not None and updated_age_hours > stale_hours:
                    has_active_child = False
                    for cnum in child_map:
                        child_obj = issue_by_num.get(cnum)
                        if not child_obj:
                            continue
                        child_lbs = {lb.lower() for lb in _label_names(child_obj)}
                        if "status:in-progress" in child_lbs or "status:in-review" in child_lbs:
                            has_active_child = True
                            break
                    if not has_active_child:
                        findings.append({
                            "severity": "P1",
                            "kind": "mega_epic_starvation",
                            "issue_number": num,
                            "title": title,
                            "reason": (
                                f"Open type:mega-epic has {len(child_map)} linked child(ren) with none "
                                f"status:in-progress/status:in-review and was last updated "
                                f"{updated_age_hours:.1f}h ago (> {stale_hours:g}h threshold)."
                            ),
                            "remediation": f"fractalpus board transition{repo_flag} --issue <CHILD_NUM> --status in-progress",
                        })

            body_text = str(issue.get("body") or "")
            missing_secs: list[str] = []
            if not _MEGA_EPIC_OBJECTIVE_RE.search(body_text):
                missing_secs.append("Strategic Objective / North Star")
            if not _MEGA_EPIC_OUTCOME_RE.search(body_text):
                missing_secs.append("Adoption / Outcome / Success criteria")
            if missing_secs:
                findings.append({
                    "severity": "P1",
                    "kind": "mega_epic_missing_sections",
                    "issue_number": num,
                    "title": title,
                    "reason": f"Open type:mega-epic is missing required North Star section(s): {', '.join(missing_secs)}.",
                    "remediation": f"gh issue edit {num}{repo_flag} --body-file <updated_body.md>",
                })

        # 6b. mega_epic_dormant_capability (P1)
        if (is_mega_epic or is_regular_epic) and updated_age_hours is not None and updated_age_hours > stale_hours:
            stage = parse_maturity_stage(str(issue.get("body") or ""))
            if stage in _DORMANT_MATURITY_STAGES:
                findings.append({
                    "severity": "P1",
                    "kind": "mega_epic_dormant_capability",
                    "issue_number": num,
                    "title": title,
                    "reason": (
                        f"Issue declares maturity stage {stage} (not yet ADOPTED/MEASURED_BENEFIT) "
                        f"and was last updated {updated_age_hours:.1f}h ago (> {stale_hours:g}h threshold)."
                    ),
                    "remediation": f"Update adoption plan or advance Maturity stage on #{num}.",
                })

        # 7. mega_epic_unlinked_epic (P1)
        if is_regular_epic and open_mega_epic_nums:
            parent_num = _extract_issue_parent_number(issue)
            has_mega_parent = (parent_num is not None and parent_num in mega_epic_nums) or (num in children_of_any_mega)
            if not has_mega_parent:
                findings.append({
                    "severity": "P1",
                    "kind": "mega_epic_unlinked_epic",
                    "issue_number": num,
                    "title": title,
                    "reason": "Open type:epic is not linked to any parent type:mega-epic.",
                    "remediation": f"fractalpus board relate{repo_flag} --from <MEGA_EPIC_NUM> --to {num} --kind portfolio_child --link",
                })

        # 8. mega_epic_label_mismatch (P1)
        if is_mega_epic:
            bad_labels: list[str] = []
            if "type:epic" in lower_set:
                bad_labels.append("type:epic")
            bad_labels.extend(sorted(lower_set & _MEGA_EPIC_NON_CONTAINER_TYPES))
            bad_labels.extend(sorted(lower_set & _MEGA_EPIC_LEAF_LEVELS))
            if bad_labels:
                rem_flags = " ".join(f"--remove-label {lb}" for lb in bad_labels)
                findings.append({
                    "severity": "P1",
                    "kind": "mega_epic_label_mismatch",
                    "issue_number": num,
                    "title": title,
                    "reason": f"Open type:mega-epic carries conflicting label(s): {', '.join(bad_labels)}.",
                    "remediation": f"gh issue edit {num}{repo_flag} {rem_flags}",
                })

    # 9. mega_epic_relation_cycle (P0) — one finding per cycle anchored on min(cycle_nodes).
    for anchor, cycle_path in _find_relation_cycles(relation_edges, open_issue_nums):
        cycle_str = " -> ".join(f"#{n}" for n in cycle_path)
        anchor_title = str((issue_by_num.get(anchor) or {}).get("title") or "").strip()
        findings.append({
            "severity": "P0",
            "kind": "mega_epic_relation_cycle",
            "issue_number": anchor,
            "title": anchor_title,
            "reason": f"Directed relation cycle detected: {cycle_str}.",
            "remediation": f"Remove cyclic relation marker/link on #{anchor} ({cycle_str}).",
        })

    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 99), f["kind"], f["issue_number"]))

    by_severity = {"P0": 0, "P1": 0, "P2": 0}
    by_kind = {kind: 0 for kind in ALL_FINDING_KINDS}
    for f in findings:
        sev = f["severity"]
        by_severity[sev] = by_severity.get(sev, 0) + 1
        by_kind[f["kind"]] = by_kind.get(f["kind"], 0) + 1

    strict_failed = bool(strict and by_severity["P0"] > 0)
    return {
        "repo": repo,
        "checked_utc": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stale_hours": float(stale_hours),
        "ops_dir_provided": bool(ops_dir_provided),
        "summary": {
            "open_issues_checked": open_issues_checked,
            "open_prs_checked": len(open_pr_list),
            "merged_prs_checked": len(merged_pr_list),
            "shift_cards_checked": len(card_list),
            "total_findings": len(findings),
            "by_severity": by_severity,
            "by_kind": by_kind,
        },
        "findings": findings,
        "strict_failed": strict_failed,
    }
