"""Board roll-up CLI helper, drift constants, parsing helpers, and markdown renderer."""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import pathlib
import re
from typing import Any

from . import _common
from ._common import _facade_attr


def cmd_board(args: argparse.Namespace) -> int:
    from .lifecycle import is_container_issue as _is_container_issue
    from .relations_and_leases import (
        evaluate_peer_swarm_lanes as _evaluate_peer_swarm_lanes,
    )

    resolve_repo = _facade_attr("resolve_repo", _common.resolve_repo)
    cl = _facade_attr("config_loader", _common.config_loader)
    load_org_config = _facade_attr("_load_org_config", _common._load_org_config)
    run_gh = _facade_attr("run_gh", _common.run_gh)
    parse_paginated = _facade_attr("_parse_paginated_json_list", _common._parse_paginated_json_list)
    eval_peer_lanes = _facade_attr("evaluate_peer_swarm_lanes", _evaluate_peer_swarm_lanes)
    is_container = _facade_attr("is_container_issue", _is_container_issue)

    repo = resolve_repo(args.repo)
    peer_cfg = cl.resolve_peer_swarms(cfg=load_org_config())
    issues = [
        it
        for it in parse_paginated(
            run_gh(["api", "--paginate", f"repos/{repo}/issues?state=open&per_page=100"])
        )
        if "pull_request" not in it
    ]
    peer_reports = eval_peer_lanes(issues, peer_cfg)
    epics, decisions, ready, active, blocked = [], [], [], [], []
    for it in issues:
        lbs = {lb["name"] for lb in it.get("labels", [])}
        ms = (it.get("milestone") or {}).get("title", "")
        owners = sorted(lb for lb in lbs if lb.startswith("owner:"))
        owner_badge = f" [{', '.join(owners)}]" if owners else ""
        line = f"- #{it['number']} {it['title']}{owner_badge}" + (f" (`{ms}`)" if ms else "")
        if is_container(lbs):
            epics.append(line)
        elif "type:decision" in lbs or "status:blocked-decision" in lbs:
            decisions.append(line)
        elif "status:in-progress" in lbs or "status:in-review" in lbs:
            active.append(line)
        elif "status:blocked" in lbs or "status:blocked-compute" in lbs or "status:blocked-gpu" in lbs:
            blocked.append(line)
        else:
            ready.append(line)
    if getattr(args, "summary", False):
        summary_payload = {
            "repo": repo,
            "open": len(issues),
            "epics": len(epics),
            "decisions": len(decisions),
            "active": len(active),
            "ready": len(ready),
            "blocked": len(blocked),
        }
        if args.format == "json":
            print(json.dumps(summary_payload, separators=(",", ":"), sort_keys=True))
            return 0
        print(
            f"[gh_board] repo={repo} open={len(issues)} epics={len(epics)} "
            f"decisions={len(decisions)} active={len(active)} ready={len(ready)} blocked={len(blocked)}"
        )
        return 0
    if args.format == "json":
        print(json.dumps({"repo": repo, "open_count": len(issues), "peer_swarms": peer_reports, "issues": issues}, indent=2))
        return 0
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
        f"## Board / Human Decision Gates (`{len(decisions)}`)\n" + ("\n".join(decisions) or "- *(none)*"),
        f"## In Progress / In Review (`{len(active)}`)\n" + ("\n".join(active) or "- *(none)*"),
        f"## Ready Queue (`{len(ready)}`)\n" + ("\n".join(ready) or "- *(none)*"),
        f"## Blocked on GPU / Compute (`{len(blocked)}`)\n" + ("\n".join(blocked) or "- *(none)*"),
    ])
    print("\n\n".join(sections))
    return 0


SEVERITY_ORDER: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2}
FINDING_KINDS: tuple[str, ...] = (
    "merged_pr_unclosed_issue",
    "status_conflict",
    "stale_in_progress",
    "orphan_sub_issue",
    "missing_level_label",
)
MEGA_EPIC_FINDING_KINDS: tuple[str, ...] = (
    "mega_epic_orphan",
    "mega_epic_unlinked_epic",
    "mega_epic_starvation",
    "mega_epic_dormant_capability",
    "mega_epic_missing_sections",
    "mega_epic_label_mismatch",
    "mega_epic_relation_cycle",
    "mega_epic_close_readiness",
)
QUALITY_FINDING_KINDS: tuple[str, ...] = (
    "issue_hollow_spec",
    "living_memory_missing",
)
ALL_FINDING_KINDS: tuple[str, ...] = FINDING_KINDS + MEGA_EPIC_FINDING_KINDS
CAPABILITY_MATURITY_STAGES: tuple[str, ...] = (
    "PROPOSED",
    "IMPLEMENTED",
    "UNIT_VERIFIED",
    "INTEGRATION_VERIFIED",
    "LIVE_VERIFIED",
    "ADOPTED",
    "MEASURED_BENEFIT",
)
_DORMANT_MATURITY_STAGES: frozenset[str] = frozenset({
    "IMPLEMENTED",
    "UNIT_VERIFIED",
    "INTEGRATION_VERIFIED",
    "LIVE_VERIFIED",
})
_MATURITY_MARKER_RE = re.compile(
    r"<!--\s*fractalpus:maturity\s+stage=([A-Za-z_]+)\s*-->",
    re.IGNORECASE,
)
_MATURITY_TEXT_RE = re.compile(
    r"\bmaturity(?:\*\*)?\s*:\s*(?:\*\*)?`?([A-Za-z_]+)`?\b",
    re.IGNORECASE,
)
_MEGA_EPIC_OBJECTIVE_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,6}\s*|[-*]\s*)?(?:\*\*)?(?:strategic\s+objective|north\s+star)\b"
    r"|<!--\s*fractalpus:(?:strategic[-_]objective|north[-_]star)\b",
    re.IGNORECASE,
)
_MEGA_EPIC_OUTCOME_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,6}\s*|[-*]\s*)?(?:\*\*)?(?:adoption|outcome|success)(?:\s+criteria)?\b"
    r"|<!--\s*fractalpus:(?:adoption|outcome|success)\b",
    re.IGNORECASE,
)


def parse_maturity_stage(text: str) -> str | None:
    """Parse Maturity: <STAGE> or <!-- fractalpus:maturity stage=<STAGE> --> (case-insensitive)."""
    if not text:
        return None
    for regex in (_MATURITY_MARKER_RE, _MATURITY_TEXT_RE):
        for match in regex.finditer(text):
            stage = match.group(1).strip().upper()
            if stage in CAPABILITY_MATURITY_STAGES:
                return stage
    return None


_MEGA_EPIC_NON_CONTAINER_TYPES: frozenset[str] = frozenset({
    "type:feature",
    "type:bug",
    "type:hygiene",
    "type:spike",
})
_MEGA_EPIC_LEAF_LEVELS: frozenset[str] = frozenset({
    "level:l2",
    "level:l3",
})
_CYCLE_RELATION_KINDS: frozenset[str] = frozenset({
    "depends_on",
    "blocks",
    "portfolio_child",
})
_TERMINAL_CARD_STATUSES: frozenset[str] = frozenset({
    "retired",
    "completed",
    "done",
    "closed",
    "failed",
})
_CLOSING_CLAUSE_RE = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+"
    r"((?:(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#\d+)"
    r"(?:\s*(?:,|;|/|&|\band\b)\s*(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#\d+)*)"
)
_ISSUE_REF_NUM_RE = re.compile(r"#(\d+)\b")
_PARENT_EPIC_REF_RE = re.compile(
    r"(?i)(?:\b(?:epic|parent(?:\s+epic)?)\s*[:#-]?\s*#(\d+)|\bpart\s+of\s+#(\d+))\b"
)


def _label_names(issue: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for lb in issue.get("labels") or []:
        if isinstance(lb, dict) and lb.get("name"):
            val = str(lb["name"]).strip()
            if val:
                names.append(val)
        elif isinstance(lb, str) and lb.strip():
            names.append(lb.strip())
    return names


def _parse_positive_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    text = str(raw).strip().lstrip("#")
    if text.isdigit():
        val = int(text)
        return val if val > 0 else None
    return None


def _parse_iso_dt(raw: Any) -> _dt.datetime | None:
    if raw is None:
        return None
    if isinstance(raw, _dt.datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=_dt.timezone.utc)
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=_dt.timezone.utc)


def extract_closing_issue_refs(text: str) -> set[int]:
    """Extract issue numbers from closing keywords (Closes/Fixes/Resolves #N, multi-ref safe)."""
    if not text:
        return set()
    refs: set[int] = set()
    for match in _CLOSING_CLAUSE_RE.finditer(text):
        clause = match.group(1)
        for num_match in _ISSUE_REF_NUM_RE.finditer(clause):
            num = int(num_match.group(1))
            if num > 0:
                refs.add(num)
    return refs


def _pr_closing_refs(pr: dict[str, Any]) -> set[int]:
    refs = extract_closing_issue_refs(f"{pr.get('title') or ''}\n{pr.get('body') or ''}")
    for item in pr.get("closingIssuesReferences") or []:
        if isinstance(item, dict):
            num = _parse_positive_int(item.get("number"))
        else:
            num = _parse_positive_int(item)
        if num is not None:
            refs.add(num)
    return refs


def _pr_mentions_issue(pr: dict[str, Any], issue_num: int) -> bool:
    if issue_num in _pr_closing_refs(pr):
        return True
    title = str(pr.get("title") or "")
    return bool(re.search(rf"(?<!\w)#{issue_num}\b", title))


def _issue_has_parent_epic(issue: dict[str, Any]) -> bool:
    for key in ("parent_issue", "parent", "parentIssue"):
        val = issue.get(key)
        if isinstance(val, dict):
            if _parse_positive_int(val.get("number")) is not None:
                return True
        elif _parse_positive_int(val) is not None:
            return True
    combined = f"{issue.get('title') or ''}\n{issue.get('body') or ''}"
    return bool(_PARENT_EPIC_REF_RE.search(combined))


def load_ops_shift_cards(ops_dir: str | pathlib.Path) -> list[dict[str, Any]]:
    """Walk an ops directory for pcp_card.json shift cards, tolerating malformed or missing files."""
    root = pathlib.Path(ops_dir)
    if not root.exists() or not root.is_dir():
        return []
    cards: list[dict[str, Any]] = []
    for card_path in sorted(root.rglob("pcp_card.json")):
        try:
            raw = json.loads(card_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(raw, dict):
            continue
        retired_utc = str(raw.get("retired_utc") or "").strip()
        status = str(raw.get("status") or "").strip().lower()
        done_path = card_path.parent / "DONE.json"
        done_present = False
        done_status = ""
        done_malformed = False
        if done_path.is_file():
            done_present = True
            try:
                done_raw = json.loads(done_path.read_text(encoding="utf-8-sig"))
                if isinstance(done_raw, dict):
                    done_status = str(done_raw.get("status") or "").strip().lower()
                else:
                    done_malformed = True
            except (OSError, ValueError, TypeError):
                done_malformed = True
        if retired_utc and not status:
            status = "retired"
        elif not status and done_status:
            status = done_status
        elif not status and done_present and not done_malformed:
            status = "completed"
        elif not status:
            status = "active"
        is_terminal = (
            bool(retired_utc)
            or (done_present and not done_malformed)
            or status in _TERMINAL_CARD_STATUSES
        )
        cards.append({
            "path": str(card_path),
            "conversation_id": str(raw.get("conversation_id") or "").strip(),
            "slot": str(raw.get("slot") or "").strip(),
            "ticket_issue": _parse_positive_int(raw.get("ticket_issue")),
            "epic_issue": _parse_positive_int(raw.get("epic_issue")),
            "status": status,
            "retired_utc": retired_utc,
            "done_present": done_present,
            "done_malformed": done_malformed,
            "is_terminal": is_terminal,
        })
    return cards


def _collect_issue_relations(issue: dict[str, Any]) -> list[dict[str, Any]]:
    from .relations_and_leases import VALID_RELATION_KINDS, parse_issue_relations

    rels: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for item in parse_issue_relations(str(issue.get("body") or "")):
        key = (item["kind"], item["target"])
        if key not in seen:
            seen.add(key)
            rels.append(item)
    raw_comments = issue.get("comments")
    if isinstance(raw_comments, dict):
        comment_items = raw_comments.get("nodes") or []
    elif isinstance(raw_comments, list):
        comment_items = raw_comments
    else:
        comment_items = []
    for entry in comment_items:
        if isinstance(entry, dict):
            comment_text = str(entry.get("body") or "")
        elif isinstance(entry, str):
            comment_text = entry
        else:
            continue
        for item in parse_issue_relations(comment_text):
            key = (item["kind"], item["target"])
            if key not in seen:
                seen.add(key)
                rels.append(item)
    raw_rels = issue.get("relations")
    if isinstance(raw_rels, list):
        for item in raw_rels:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "").strip().lower()
            target = _parse_positive_int(item.get("target") if "target" in item else item.get("to"))
            if kind in VALID_RELATION_KINDS and target is not None:
                key = (kind, target)
                if key not in seen:
                    seen.add(key)
                    rels.append({"kind": kind, "target": target})
    return rels


def _find_relation_cycles(
    edges: dict[int, list[int]],
    open_issue_nums: set[int],
) -> list[tuple[int, list[int]]]:
    """Find unique directed elementary cycles involving at least one open issue on the board."""
    canonical_cycles: dict[tuple[int, ...], list[int]] = {}
    all_nodes = sorted(set(edges.keys()) | {t for targets in edges.values() for t in targets})

    for start in all_nodes:
        stack: list[tuple[int, list[int], set[int]]] = [(start, [start], {start})]
        while stack:
            node, path, on_path = stack.pop()
            for nxt in sorted(edges.get(node, [])):
                if nxt < start:
                    continue
                if nxt == start:
                    if any(n in open_issue_nums for n in path):
                        canon = tuple(path)
                        if canon not in canonical_cycles:
                            canonical_cycles[canon] = [*path, start]
                elif nxt not in on_path:
                    stack.append((nxt, [*path, nxt], on_path | {nxt}))

    result = [(canon[0], full_path) for canon, full_path in sorted(canonical_cycles.items())]
    return result


def render_board_audit_markdown(report: dict[str, Any]) -> str:
    """Render a crisp Markdown drift-audit action report grouped by severity."""
    repo = str(report.get("repo") or "<unspecified>")
    summary = report.get("summary") or {}
    by_sev = summary.get("by_severity") or {}
    findings = list(report.get("findings") or [])
    lines = [
        f"# Board Drift Audit — `{repo}`",
        "",
        (
            f"Checked `{summary.get('open_issues_checked', 0)}` open issues, "
            f"`{summary.get('open_prs_checked', 0)}` open PRs, "
            f"`{summary.get('merged_prs_checked', 0)}` merged PRs, "
            f"`{summary.get('shift_cards_checked', 0)}` shift cards | "
            f"Findings: **{summary.get('total_findings', len(findings))}** "
            f"(P0: `{by_sev.get('P0', 0)}`, P1: `{by_sev.get('P1', 0)}`, P2: `{by_sev.get('P2', 0)}`)"
        ),
    ]
    if not findings:
        lines.extend(["", "No board drift detected."])
        return "\n".join(lines)

    for sev in ("P0", "P1", "P2"):
        group = [f for f in findings if f.get("severity") == sev]
        if not group:
            continue
        lines.extend(["", f"## {sev} ({len(group)})"])
        for f in group:
            lines.append(
                f"- **#{f['issue_number']} {f['title']}** (`{f['kind']}`): {f['reason']}\n"
                f"  - Fix: `{f['remediation']}`"
            )
    if report.get("strict_failed"):
        lines.extend(["", "**STRICT GATE FAILED:** One or more P0 findings require remediation."])
    return "\n".join(lines)
