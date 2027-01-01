"""Pure offline board drift analysis across open issues, PRs, and shift cards."""
from __future__ import annotations

import datetime as _dt
import os
import pathlib
import subprocess
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from fractalpus.board_cells import _common as _board_common  # noqa: F401
from fractalpus.board_cells.drift_helpers import (
    _CYCLE_RELATION_KINDS,
    _DORMANT_MATURITY_STAGES,
    _MEGA_EPIC_LEAF_LEVELS,
    _MEGA_EPIC_NON_CONTAINER_TYPES,
    _MEGA_EPIC_OBJECTIVE_RE,
    _MEGA_EPIC_OUTCOME_RE,
    ALL_FINDING_KINDS,
    QUALITY_FINDING_KINDS,
    SEVERITY_ORDER,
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
from fractalpus.board_cells.glob_overlap import globs_may_overlap, normalize_owned_glob
from fractalpus.board_cells.lifecycle import is_container_issue
from fractalpus.board_cells.subissues import (
    _extract_issue_parent_number,
    _extract_issue_subissues,
)

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:  # pragma: no cover - defensive fallback
    def windows_silent_subprocess_kwargs() -> dict[str, Any]:
        return {}

try:
    from fractalpus.board_cells.spec_quality_guard import (
        evaluate_living_memory_s0,
        evaluate_spec_quality_jev,
        evaluate_spec_quality_s0,
    )
    _HAS_BT1_SPEC_QUALITY = True
except ImportError:  # pragma: no cover - parallel BT-1 compatibility fallback
    _HAS_BT1_SPEC_QUALITY = False

    def evaluate_spec_quality_s0(
        title: str,
        body: str,
        labels: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Lightweight S0 hollow-spec fallback when BT-1 spec_quality_guard is absent."""
        text = str(body or "").strip()
        lower_text = text.lower()
        lower_labels = {str(lb).lower() for lb in (labels or ())}
        reasons: list[str] = []
        if "needs:post-incident-enrichment" in lower_labels:
            reasons.append("labeled needs:post-incident-enrichment")
        has_heading = any(
            line.lstrip().startswith("##")
            for line in text.splitlines()
        )
        has_context = any(
            kw in lower_text
            for kw in ("context", "why", "problem", "objective", "background", "goal")
        )
        has_acceptance = any(
            kw in lower_text
            for kw in ("acceptance", "criteria", "verification", "done when", "test plan")
        )
        non_empty_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        is_thin_stub = (
            len(text) < 120
            or (not has_heading and len(non_empty_lines) <= 6)
            or (not has_context and not has_acceptance)
        )
        if is_thin_stub and not reasons:
            reasons.append("thin stub missing structured sections/context/acceptance criteria")
        is_hollow = bool(reasons)
        return {
            "ok": not is_hollow,
            "is_hollow": is_hollow,
            "reasons": reasons,
            "gear_used": "S0_fallback",
        }

    def evaluate_spec_quality_jev(
        items: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]] | None:
        """No-op S1 Jev fallback when BT-1 spec_quality_guard is absent."""
        return None

    def evaluate_living_memory_s0(
        comments: Sequence[Any],
    ) -> dict[str, Any]:
        """Lightweight S0 living-memory fallback checking closed issue comments."""
        combined_parts: list[str] = []
        for entry in comments or ():
            if isinstance(entry, dict):
                combined_parts.append(str(entry.get("body") or ""))
            elif isinstance(entry, str):
                combined_parts.append(entry)
        combined = "\n".join(combined_parts)
        lower_combined = combined.lower()
        missing: list[str] = []
        if "## living memory update" not in lower_combined:
            missing.append("## Living Memory Update header")
        else:
            for marker, label in (
                ("decision", "decisions"),
                ("surprise", "surprises/scars"),
                ("verification", "behavioral verification"),
                ("drift", "drift check"),
            ):
                if marker not in lower_combined:
                    if marker == "surprise" and "scar" in lower_combined:
                        continue
                    missing.append(label)
        return {
            "ok": len(missing) == 0,
            "missing": missing,
            "gear_used": "S0_fallback",
        }


def analyze_board_drift(
    issues: list[dict[str, Any]],
    *,
    open_prs: list[dict[str, Any]] | None = None,
    merged_prs: list[dict[str, Any]] | None = None,
    closed_issues: list[dict[str, Any]] | None = None,
    shift_cards: list[dict[str, Any]] | None = None,
    ops_dir_provided: bool = False,
    stale_hours: float = 24.0,
    now: _dt.datetime | None = None,
    repo: str = "",
    strict: bool = False,
    semantic: bool = False,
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

    # 10. Quality findings (issue_hollow_spec, living_memory_missing).
    gear_used = "S0" if _HAS_BT1_SPEC_QUALITY else "S0_fallback"
    semantic_candidates: list[dict[str, Any]] = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        state = str(issue.get("state") or "OPEN").strip().upper()
        if state != "OPEN":
            continue
        num = _parse_positive_int(issue.get("number"))
        if num is None:
            continue
        title = str(issue.get("title") or "").strip()
        body = str(issue.get("body") or "")
        labels = _label_names(issue)
        s0_res = evaluate_spec_quality_s0(title, body, labels=labels)
        if s0_res.get("is_hollow") or not s0_res.get("passed", s0_res.get("ok", True)):
            reasons = list(s0_res.get("reasons") or ["hollow specification"])
            findings.append({
                "severity": "P1",
                "kind": "issue_hollow_spec",
                "issue_number": num,
                "title": title,
                "reason": f"Open issue spec is hollow: {'; '.join(str(r) for r in reasons)}.",
                "remediation": f"fractalpus board enrich{repo_flag} --issue {num}",
            })
        elif semantic:
            semantic_candidates.append({
                "number": num,
                "title": title,
                "body": body,
                "labels": labels,
            })

    if semantic and semantic_candidates:
        if _HAS_BT1_SPEC_QUALITY:
            for cand in semantic_candidates:
                jres = evaluate_spec_quality_jev(
                    cand["title"],
                    cand["body"],
                    labels=cand["labels"],
                )
                if isinstance(jres, Mapping) and jres.get("s1_status") == "evaluated":
                    if "S1_jev" not in gear_used:
                        gear_used = f"{gear_used}+S1_jev"
                    if not jres.get("passed", jres.get("ok", True)) or jres.get("is_hollow"):
                        reasons = list(jres.get("reasons") or ["S1 Jev flagged hollow spec"])
                        findings.append({
                            "severity": "P1",
                            "kind": "issue_hollow_spec",
                            "issue_number": cand["number"],
                            "title": cand["title"],
                            "reason": f"Open issue spec flagged by S1 Jev: {'; '.join(str(r) for r in reasons)}.",
                            "remediation": f"fractalpus board enrich{repo_flag} --issue {cand['number']}",
                        })
        else:
            jev_results = evaluate_spec_quality_jev(semantic_candidates)
            if jev_results:
                gear_used = f"{gear_used}+S1_jev"
                for cand, jres in zip(semantic_candidates, jev_results, strict=False):
                    if isinstance(jres, Mapping) and (jres.get("is_hollow") or not jres.get("ok", True)):
                        reasons = list(jres.get("reasons") or ["S1 Jev flagged hollow spec"])
                        findings.append({
                            "severity": "P1",
                            "kind": "issue_hollow_spec",
                            "issue_number": cand["number"],
                            "title": cand["title"],
                            "reason": f"Open issue spec flagged by S1 Jev: {'; '.join(str(r) for r in reasons)}.",
                            "remediation": f"fractalpus board enrich{repo_flag} --issue {cand['number']}",
                        })

    closed_to_check: list[dict[str, Any]] = []
    seen_closed: set[int] = set()
    for src_list in (closed_issues or [], issues):
        for issue in src_list:
            if not isinstance(issue, dict):
                continue
            state = str(issue.get("state") or "OPEN").strip().upper()
            if state != "CLOSED":
                continue
            num = _parse_positive_int(issue.get("number"))
            if num is None or num in seen_closed:
                continue
            seen_closed.add(num)
            closed_to_check.append(issue)

    for issue in closed_to_check:
        num = _parse_positive_int(issue.get("number"))
        if num is None:
            continue
        title = str(issue.get("title") or "").strip()
        raw_comments = issue.get("comments")
        if isinstance(raw_comments, dict):
            comment_items = list(raw_comments.get("nodes") or [])
        elif isinstance(raw_comments, list):
            comment_items = list(raw_comments)
        else:
            comment_items = []
        comment_texts = [
            str(c.get("body") or "") if isinstance(c, dict) else str(c or "")
            for c in comment_items
        ]
        lm_res = evaluate_living_memory_s0(comment_texts)
        if not lm_res.get("passed", lm_res.get("ok", True)):
            missing = list(
                lm_res.get("missing_fields")
                or lm_res.get("missing")
                or ["## Living Memory Update"]
            )
            findings.append({
                "severity": "P1",
                "kind": "living_memory_missing",
                "issue_number": num,
                "title": title,
                "reason": (
                    "Closed issue is missing structured living memory update "
                    f"({', '.join(str(m) for m in missing)})."
                ),
                "remediation": f"fractalpus board enrich{repo_flag} --issue {num}",
            })

    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 99), f["kind"], f["issue_number"]))

    by_severity = {"P0": 0, "P1": 0, "P2": 0}
    by_kind = {kind: 0 for kind in (*ALL_FINDING_KINDS, *QUALITY_FINDING_KINDS)}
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
        "gear_used": gear_used,
        "summary": {
            "open_issues_checked": open_issues_checked,
            "closed_issues_checked": len(closed_to_check),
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


def _normalize_posix_path(raw: str) -> str:
    """Normalize a repo-relative path or glob to POSIX form."""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return normalize_owned_glob(text)
    except ValueError:
        posix = text.replace("\\", "/")
        while posix.startswith("./"):
            posix = posix[2:]
        return posix.strip("/")


def _has_wildcard(path: str) -> bool:
    return any(ch in path for ch in "*?[")


def list_ref_files(
    repo_root: str | pathlib.Path,
    *,
    ref: str = "origin/main",
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> tuple[frozenset[str], str | None]:
    """List tracked repository files at ``ref`` via ``git ls-tree``."""
    argv = ["git", "-C", str(repo_root), "ls-tree", "-r", "--name-only", ref]
    try:
        if runner is not None:
            proc = runner(argv)
        else:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                check=False,
                shell=False,
                **windows_silent_subprocess_kwargs(),
            )
    except OSError as exc:
        return frozenset(), str(exc)

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"git ls-tree exited with code {proc.returncode}").strip()
        return frozenset(), err

    normalized = frozenset(
        norm
        for line in (proc.stdout or "").splitlines()
        if (norm := _normalize_posix_path(line))
    )
    return normalized, None


def _collect_string_paths(raw: Any) -> list[str]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str):
            norm = _normalize_posix_path(item)
            if norm:
                out.append(norm)
    return out


def analyze_epic_code_drift(
    sub_issues: Sequence[Mapping[str, Any]],
    *,
    repo_root: str | pathlib.Path | None = None,
    ref: str = "origin/main",
    existing_files: Sequence[str] | frozenset[str] | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Detect Epic-to-code drift between planned sub-issue file paths/globs and a git ref."""
    if existing_files is not None:
        existing_set = frozenset(
            norm
            for item in existing_files
            if isinstance(item, str) and (norm := _normalize_posix_path(item))
        )
        ref_error: str | None = None
    else:
        existing_set, ref_error = list_ref_files(repo_root or ".", ref=ref, runner=runner)

    findings: list[dict[str, Any]] = []
    files_checked = 0

    if ref_error is not None:
        return {
            "ok": False,
            "has_drift": False,
            "ref": ref,
            "ref_error": ref_error,
            "files_checked": 0,
            "drifted_count": 0,
            "findings": findings,
        }

    existing_lower = frozenset(p.lower() for p in existing_set)
    is_windows = os.name == "nt"

    for idx, sub in enumerate(sub_issues):
        if not isinstance(sub, Mapping):
            continue
        if sub.get("allow_new_files"):
            continue

        skip_paths = {
            p.lower()
            for p in (
                _collect_string_paths(sub.get("new_files"))
                + _collect_string_paths(sub.get("create_files"))
            )
        }
        title = str(sub.get("title") or "").strip()

        seen_targets: set[str] = set()
        candidates = (
            _collect_string_paths(sub.get("disjoint_files"))
            + _collect_string_paths(sub.get("owned_globs"))
        )
        for norm_path in candidates:
            key = norm_path.lower()
            if key in skip_paths or key in seen_targets:
                continue
            seen_targets.add(key)
            files_checked += 1

            if _has_wildcard(norm_path):
                matched = any(globs_may_overlap(norm_path, fpath) for fpath in existing_set)
                if not matched:
                    findings.append({
                        "severity": "P1",
                        "kind": "stale_glob_pattern",
                        "sub_issue_index": idx,
                        "sub_issue_title": title,
                        "path": norm_path,
                        "ref": ref,
                        "reason": f"Glob pattern {norm_path!r} matched 0 files at ref {ref!r}.",
                    })
            else:
                exists = norm_path in existing_set or (is_windows and key in existing_lower)
                if not exists:
                    findings.append({
                        "severity": "P1",
                        "kind": "missing_target_file",
                        "sub_issue_index": idx,
                        "sub_issue_title": title,
                        "path": norm_path,
                        "ref": ref,
                        "reason": f"Target file {norm_path!r} does not exist at ref {ref!r}.",
                    })

    return {
        "ok": len(findings) == 0 and ref_error is None,
        "has_drift": len(findings) > 0,
        "ref": ref,
        "ref_error": ref_error,
        "files_checked": files_checked,
        "drifted_count": len(findings),
        "findings": findings,
    }


def reconcile_board_roadmap_claims(
    issues: Sequence[Mapping[str, Any]],
    *,
    open_prs: Sequence[Mapping[str, Any]] | None = None,
    merged_prs: Sequence[Mapping[str, Any]] | None = None,
    leases: Sequence[Mapping[str, Any]] | None = None,
    stale_hours: float = 24.0,
    now: _dt.datetime | str | None = None,
) -> dict[str, Any]:
    """Delegate cross-wave roadmap claim reconciliation to ``roadmap_claim_reconciler``."""
    from fractalpus.board_cells.roadmap_claim_reconciler import (
        reconcile_roadmap_claims as _reconcile_roadmap_claims,
    )

    report = _reconcile_roadmap_claims(
        issues,
        open_prs=open_prs,
        merged_prs=merged_prs,
        leases=leases,
        stale_hours=stale_hours,
        now=now,
    )
    return report.to_dict()
