"""PR closing-keyword formatting and board drift audit commands for gh_board."""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import re
import tempfile
from collections.abc import Mapping, Sequence
from typing import Any

from ._common import (
    _facade_attr,
    _parse_paginated_json_list,
    emit_board_decision_receipt,
    resolve_repo,
    run_gh,
)
from .lifecycle import (
    _invalidate_living_cache_after_mutation,
    invalidate_living_cache_for_issue,  # noqa: F401 - re-exported for callers/tests
)
from .portfolio_rollup_certifier import (
    certify_mega_epic_rollup,
    rollup_epic_status,
)
from .wave_disjointness_verifier import (
    DisjointnessAuditReport,
    WaveGlobClaim,
    claim_from_issue_dict,
    verify_wave_disjointness,
)

try:
    from fractalpus.board_cells.spec_quality_guard import enrich_issue_spec_s2
    _HAS_BT1_ENRICHER = True
except ImportError:  # pragma: no cover - parallel BT-1 compatibility fallback
    _HAS_BT1_ENRICHER = False

    def enrich_issue_spec_s2(
        title: str,
        body: str,
        *,
        labels: list[str] | tuple[str, ...] = (),
        issue_number: int = 0,
    ) -> dict[str, Any]:
        """Fallback living-spec template synthesizer when BT-1 S2 enricher is absent."""
        clean_title = str(title or "").strip() or f"Issue #{issue_number}"
        clean_body = str(body or "").strip() or "(no existing body provided)"
        label_str = ", ".join(str(lb) for lb in labels) if labels else "none"
        enriched_body = (
            f"## Context & Problem Statement\n"
            f"Enriched living specification for **{clean_title}** (`#{issue_number}`, labels: `{label_str}`).\n\n"
            f"### Original Body\n"
            f"{clean_body}\n\n"
            f"## Acceptance Criteria\n"
            f"- [ ] Root cause addressed within scoped, disjoint files.\n"
            f"- [ ] Behavioral tests verify both happy path and failure modes.\n"
            f"- [ ] Public hygiene and CI checks pass with 0 violations.\n\n"
            f"## Living Memory Update\n"
            f"- **Decisions Made:** Document key architectural and trade-off decisions.\n"
            f"- **Surprises / Scars:** Record unexpected behavior or failure modes.\n"
            f"- **Behavioral Verification:** Attach real command output / test receipts.\n"
            f"- **Drift Check:** Confirm code, docs, and issue links remain aligned.\n"
        )
        return {
            "ok": True,
            "enriched_body": enriched_body,
            "gear_used": "S2_fallback",
        }

try:
    from fractalpus.security.github_airlock_gate import (
        AirlockBlockedError,
        check_github_egress_airlock,
    )
except ImportError:  # pragma: no cover - parallel BT-1 compatibility fallback
    class AirlockBlockedError(ValueError):
        """Raised when outgoing GitHub content fails Bucket-A airlock checks."""

        def __init__(self, message: str, violations: list[str] | None = None) -> None:
            super().__init__(message)
            self.violations = list(violations or [])

    _AIRLOCK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
        ("secret_token_prefix", re.compile(r"\b(?:gh" + r"p_|sk" + r"-|AIza)[A-Za-z0-9_-]{12,}\b")),
        ("win_local_home", re.compile(r"[A-Za-z]:\\" + r"Users\\[^\\\s]+", re.IGNORECASE)),
        ("posix_local_home", re.compile(r"/(?:Users|home)/" + r"[A-Za-z0-9_.-]+/")),
    )

    def check_github_egress_airlock(
        *,
        title: str = "",
        body: str = "",
        action: str = "enrich",
        block_on_violation: bool = True,
    ) -> dict[str, Any]:
        """Lightweight Bucket-A airlock fallback when BT-1 github_airlock_gate is absent."""
        combined = f"{title}\n{body}"
        violations = [
            name for name, pat in _AIRLOCK_PATTERNS if pat.search(combined)
        ]
        if violations and block_on_violation:
            raise AirlockBlockedError(
                f"GitHub egress airlock blocked {action}: {', '.join(violations)}",
                violations=violations,
            )
        return {"ok": len(violations) == 0, "violations": violations, "gear_used": "S0_fallback"}

VALID_CLOSING_KEYWORDS: tuple[str, ...] = ("Closes", "Fixes", "Resolves")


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


def _parse_json_dict_list(raw: str, *, label: str) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(raw or "[]")
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON for {label}: {exc}") from exc
    if not isinstance(parsed, list):
        raise TypeError(f"{label} must be a JSON list, got {type(parsed).__name__}")
    for idx, item in enumerate(parsed):
        if not isinstance(item, dict):
            raise TypeError(
                f"{label}[{idx}] must be a dict, got {type(item).__name__}"
            )
    return parsed


def format_pr_closes_lines(
    root_issue: int,
    sub_issues: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
    *,
    include_closed: bool = False,
    keyword: str = "Closes",
    fmt: str = "text",
    repo: str = "",
) -> dict[str, Any]:
    """Format PR closing-keyword references for a root issue and its sub-issues."""
    if isinstance(root_issue, bool) or not isinstance(root_issue, int) or root_issue <= 0:
        raise ValueError(f"root_issue must be a positive integer, got {root_issue!r}")
    if not isinstance(repo, str):
        raise TypeError(f"repo must be a str, got {type(repo).__name__}")
    if sub_issues is not None and not isinstance(sub_issues, (list, tuple)):
        raise ValueError(
            f"sub_issues must be a list, tuple, or None, got {type(sub_issues).__name__}"
        )
    keyword_map = {kw.lower(): kw for kw in VALID_CLOSING_KEYWORDS}
    canonical_keyword = keyword_map.get(str(keyword or "").strip().lower())
    if canonical_keyword is None:
        raise ValueError(
            f"Invalid closing keyword {keyword!r}; expected one of {VALID_CLOSING_KEYWORDS}"
        )
    norm_fmt = str(fmt or "").strip().lower()
    if norm_fmt not in {"text", "markdown", "lines", "json"}:
        raise ValueError(
            f"Invalid format {fmt!r}; expected one of ('text', 'markdown', 'lines', 'json')"
        )

    root_num = int(root_issue)
    open_sub_issues: list[int] = []
    closed_sub_issues: list[int] = []
    seen: set[int] = {root_num}
    for entry in sub_issues or ():
        if not isinstance(entry, dict):
            continue
        num = _parse_positive_int(entry.get("number"))
        if num is None or num in seen:
            continue
        seen.add(num)
        state = str(entry.get("state") or "").strip().upper()
        if state == "CLOSED":
            closed_sub_issues.append(num)
        else:
            open_sub_issues.append(num)

    open_sub_issues.sort()
    closed_sub_issues.sort()
    if include_closed:
        included_children = sorted(open_sub_issues + closed_sub_issues)
        closed_sub_issues_skipped: list[int] = []
    else:
        included_children = list(open_sub_issues)
        closed_sub_issues_skipped = list(closed_sub_issues)

    all_issues = [root_num, *included_children]
    lines = [f"{canonical_keyword} #{n}" for n in all_issues]
    footer = ", ".join(lines)
    payload: dict[str, Any] = {
        "repo": repo,
        "issue": root_num,
        "issues": all_issues,
        "open_sub_issues": open_sub_issues,
        "closed_sub_issues_skipped": closed_sub_issues_skipped,
        "footer": footer,
        "lines": lines,
    }
    if norm_fmt == "text":
        rendered = footer
    elif norm_fmt in ("markdown", "lines"):
        rendered = "\n".join(lines)
    else:
        rendered = json.dumps(payload)

    return {
        **payload,
        "keyword": canonical_keyword,
        "format": norm_fmt,
        "rendered": rendered,
    }


def cmd_pr_closes(args: argparse.Namespace) -> int:
    from .graphql_fetch import fetch_issue_subissues

    _resolve_repo = _facade_attr("resolve_repo", resolve_repo)
    _fetch_issue_subissues = _facade_attr("fetch_issue_subissues", fetch_issue_subissues)
    _format_pr_closes_lines = _facade_attr("format_pr_closes_lines", format_pr_closes_lines)

    repo = _resolve_repo(args.repo)
    fmt = "json" if getattr(args, "json", False) else getattr(args, "format", "text")
    tree = _fetch_issue_subissues(
        repo,
        args.issue,
        recursive=bool(getattr(args, "recursive", True)),
    )
    result = _format_pr_closes_lines(
        args.issue,
        tree["sub_issues"],
        include_closed=bool(getattr(args, "include_closed", False)),
        keyword=getattr(args, "keyword", "Closes"),
        fmt=fmt,
        repo=repo,
    )
    emit_board_decision_receipt(
        producer_id="fractalpus.board_cells.graphql_fetch",
        consumer_id="fractalpus.board_cells.audit_and_pr",
        activation_mechanism="fractalpus.board_cells.audit_and_pr:cmd_pr_closes",
        provenance="live_execution",
        behavioral_delta={
            "changed": len(result.get("issues") or []) > 1,
            "before": {"issue_count": 1},
            "after": {"issue_count": len(result.get("issues") or [])},
            "receipt_id": f"pr-closes:{repo}:{args.issue}",
        },
    )
    print(result["rendered"])
    return 0


def _fetch_audit_data(
    repo: str,
    *,
    merged_limit: int = 100,
    use_cursor_pagination: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    if isinstance(merged_limit, bool) or not isinstance(merged_limit, int) or merged_limit <= 0:
        raise ValueError(f"merged_limit must be a positive integer, got {merged_limit!r}")

    from .graphql_fetch import fetch_paginated_issues
    from .subissues import _enrich_native_parent_links

    _run_gh = _facade_attr("run_gh", run_gh)
    _fetch_paginated_issues = _facade_attr("fetch_paginated_issues", fetch_paginated_issues)
    _enrich_links = _facade_attr("_enrich_native_parent_links", _enrich_native_parent_links)
    _parse_paginated = _facade_attr("_parse_paginated_json_list", _parse_paginated_json_list)

    def _list_issues() -> list[dict[str, Any]]:
        return _parse_json_dict_list(
            _run_gh([
                "issue", "list", "-R", repo, "--state", "open", "--limit", "200",
                "--json", "number,title,body,labels,state,createdAt,updatedAt,url",
            ]),
            label="issues",
        )

    if use_cursor_pagination:
        try:
            issues = _fetch_paginated_issues(repo)
        except Exception:  # noqa: BLE001 - fallback to REST list + link enrichment
            issues = _enrich_links(repo, _list_issues())
    else:
        issues = _list_issues()
        if len(issues) >= 200:
            try:
                issues = _fetch_paginated_issues(repo)
            except Exception:  # noqa: BLE001 - fallback to already fetched REST issues
                issues = _enrich_links(repo, issues)
        else:
            issues = _enrich_links(repo, issues)
    open_prs = _parse_json_dict_list(
        _run_gh([
            "pr", "list", "-R", repo, "--state", "open", "--limit", "100",
            "--json", "number,title,body,headRefName,url,closingIssuesReferences",
        ]),
        label="open_prs",
    )
    if len(open_prs) >= 100:
        open_prs = _parse_paginated(
            _run_gh(["api", "--paginate", f"repos/{repo}/pulls?state=open&per_page=100"])
        )
    merged_prs = _parse_json_dict_list(
        _run_gh([
            "pr", "list", "-R", repo, "--state", "merged", "--limit", str(merged_limit),
            "--json", "number,title,body,mergedAt,url,closingIssuesReferences",
        ]),
        label="merged_prs",
    )
    return issues, open_prs, merged_prs


def audit_wave_disjointness(
    issues: Sequence[WaveGlobClaim | Mapping[str, Any]],
    *,
    wave_id: str = "",
    epic_id: str = "",
    fail_closed_on_invalid: bool = True,
) -> DisjointnessAuditReport:
    """Verify pairwise owned-glob disjointness across wave issues."""
    claims = [
        item
        if isinstance(item, WaveGlobClaim)
        else claim_from_issue_dict(item, wave_id=wave_id, epic_id=epic_id)
        for item in issues
    ]
    return verify_wave_disjointness(
        claims,
        fail_closed_on_invalid=fail_closed_on_invalid,
    )


def _compute_portfolio_rollup_summary(
    issues: Sequence[Mapping[str, Any]],
    *,
    disjointness_report: Any = None,
) -> dict[str, Any]:
    """Group linked issues by parent epic and certify the portfolio rollup."""
    epic_meta: dict[str, dict[str, Any]] = {}
    grouped_subs: dict[str, list[dict[str, Any]]] = {}

    for raw_issue in issues:
        if not isinstance(raw_issue, Mapping):
            continue
        parent_val = (
            raw_issue.get("parent_issue")
            or raw_issue.get("parent")
            or raw_issue.get("epic")
        )
        parent_num = _parse_positive_int(
            parent_val.get("number") if isinstance(parent_val, Mapping) else parent_val
        )
        issue_num = _parse_positive_int(raw_issue.get("number"))
        if issue_num is not None:
            epic_meta.setdefault(str(issue_num), dict(raw_issue))
        if parent_num is not None:
            grouped_subs.setdefault(str(parent_num), []).append(dict(raw_issue))

    rolled_epics = []
    for epic_id in sorted(grouped_subs, key=lambda key: (int(key) if key.isdigit() else 0, key)):
        meta = epic_meta.get(epic_id, {})
        rolled_epics.append(
            rollup_epic_status(
                {
                    "epic_id": epic_id,
                    "title": str(meta.get("title") or ""),
                    "state": str(meta.get("state") or "open"),
                    "sub_issues": grouped_subs[epic_id],
                }
            )
        )

    receipt = certify_mega_epic_rollup(
        "portfolio",
        rolled_epics,
        disjointness_report=disjointness_report,
    )
    return receipt.to_dict()


def cmd_audit(args: argparse.Namespace) -> int:
    from .drift_analysis import analyze_board_drift
    from .drift_helpers import load_ops_shift_cards, render_board_audit_markdown

    stale_hours = args.stale_hours
    if (
        isinstance(stale_hours, bool)
        or not isinstance(stale_hours, (int, float))
        or not math.isfinite(stale_hours)
        or stale_hours < 0
    ):
        raise ValueError(
            f"--stale-hours must be a finite non-negative number, got {stale_hours!r}"
        )

    _resolve_repo = _facade_attr("resolve_repo", resolve_repo)
    _fetch_data = _facade_attr("_fetch_audit_data", _fetch_audit_data)
    _load_shift_cards = _facade_attr("load_ops_shift_cards", load_ops_shift_cards)
    _analyze_drift = _facade_attr("analyze_board_drift", analyze_board_drift)
    _render_markdown = _facade_attr("render_board_audit_markdown", render_board_audit_markdown)

    repo = _resolve_repo(args.repo)
    issues, open_prs, merged_prs = _fetch_data(repo)
    ops_dir = str(args.ops_dir or "").strip()
    ops_dir_provided = bool(ops_dir)
    shift_cards = _load_shift_cards(ops_dir) if ops_dir_provided else []
    report = _analyze_drift(
        issues,
        open_prs=open_prs,
        merged_prs=merged_prs,
        shift_cards=shift_cards,
        ops_dir_provided=ops_dir_provided,
        stale_hours=float(args.stale_hours),
        repo=repo,
        strict=bool(args.strict),
        semantic=bool(getattr(args, "semantic", False)),
    )
    disjoint_report: DisjointnessAuditReport | None = None
    if getattr(args, "check_disjoint", False):
        disjoint_report = audit_wave_disjointness(issues)
        report["wave_disjointness"] = disjoint_report.to_dict()
        if not disjoint_report.disjoint and bool(args.strict):
            report["strict_failed"] = True
    report["portfolio_rollup"] = _compute_portfolio_rollup_summary(
        issues,
        disjointness_report=disjoint_report,
    )
    summary_data = report.get("summary") or {}
    by_sev_data = summary_data.get("by_severity") or {}
    total_findings = int(summary_data.get("total_findings", 0) or 0)
    p0_count = int(by_sev_data.get("P0", 0) or 0)
    strict_failed = bool(report.get("strict_failed", False))
    emit_board_decision_receipt(
        producer_id="fractalpus.board_cells.drift_analysis",
        consumer_id="fractalpus.board_cells.audit_and_pr",
        activation_mechanism="fractalpus.board_cells.audit_and_pr:cmd_audit",
        provenance="live_execution",
        ops_dir=ops_dir or None,
        behavioral_delta={
            "changed": bool(total_findings > 0 or strict_failed),
            "before": {"audit_verdict": "clean", "exit_code": 0},
            "after": {
                "audit_verdict": (
                    "strict_failed"
                    if strict_failed
                    else ("findings" if total_findings > 0 else "clean")
                ),
                "exit_code": 1 if strict_failed else 0,
                "total_findings": total_findings,
                "p0_findings": p0_count,
            },
            "receipt_id": f"board-audit:{repo}:{total_findings}:{p0_count}",
        },
        crashed=False,
    )
    if getattr(args, "summary", False):
        summary = report.get("summary") or {}
        by_sev = summary.get("by_severity") or {}
        summary_payload = {
            "repo": repo,
            "total": summary.get("total_findings", 0),
            "P0": by_sev.get("P0", 0),
            "P1": by_sev.get("P1", 0),
            "P2": by_sev.get("P2", 0),
            "strict_failed": bool(report.get("strict_failed", False)),
        }
        if args.json:
            print(json.dumps(summary_payload, separators=(",", ":"), sort_keys=True))
        else:
            print(
                f"[gh_board audit] repo={repo} total={summary_payload['total']} "
                f"P0={summary_payload['P0']} P1={summary_payload['P1']} P2={summary_payload['P2']} "
                f"strict_failed={summary_payload['strict_failed']}"
            )
        return 1 if report["strict_failed"] else 0
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_render_markdown(report))
    return 1 if report["strict_failed"] else 0


def cmd_enrich(args: argparse.Namespace) -> int:
    """Enrich a hollow or under-specified GitHub issue via S2 + Bucket-A airlock."""
    _resolve_repo = _facade_attr("resolve_repo", resolve_repo)
    _run_gh = _facade_attr("run_gh", run_gh)
    repo = _resolve_repo(getattr(args, "repo", ""))
    issue_num = int(args.issue)
    dry_run = bool(getattr(args, "dry_run", False))
    apply_edit = bool(getattr(args, "apply", False)) and not dry_run

    raw_issue = _run_gh([
        "issue", "view", str(issue_num), "-R", repo,
        "--json", "number,title,body,labels,state",
    ])
    issue_data = json.loads(raw_issue or "{}")
    title = str(issue_data.get("title") or "")
    body = str(issue_data.get("body") or "")
    labels = [
        str(lb.get("name") or lb) if isinstance(lb, dict) else str(lb)
        for lb in (issue_data.get("labels") or [])
    ]

    try:
        enriched = enrich_issue_spec_s2(
            title,
            body,
            labels=labels,
        )
        enriched_body = str(enriched.get("enriched_body") or enriched.get("body") or "")
        gear_used = str(enriched.get("gear_used") or ("S2" if _HAS_BT1_ENRICHER else "S2_fallback"))

        check_github_egress_airlock(
            enriched_body,
            field_name="body",
            repo_visibility="unknown",
            fail_closed=True,
        )
    except AirlockBlockedError as exc:
        receipt = getattr(exc, "receipt", None)
        violations = list(getattr(exc, "violations", None) or [])
        if not violations and isinstance(receipt, dict):
            violations = [
                f"{h.get('category', 'unknown')}:{h.get('rule_id', 'unknown')}"
                for h in (receipt.get("hits") or [])
                if isinstance(h, dict)
            ]
        print(json.dumps({
            "ok": False,
            "blocked_by": "github_airlock",
            "issue": issue_num,
            "violations": violations,
            "error": str(exc),
        }, indent=2, sort_keys=True))
        return 2

    if not apply_edit:
        print(json.dumps({
            "ok": True,
            "dry_run": True,
            "applied": False,
            "repo": repo,
            "issue": issue_num,
            "gear_used": gear_used,
            "enriched_body": enriched_body,
        }, indent=2, sort_keys=True))
        return 0

    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        suffix=".md",
        delete=False,
    ) as tmp:
        tmp.write(enriched_body)
        tmp_path = pathlib.Path(tmp.name)
    try:
        _run_gh(["issue", "edit", str(issue_num), "-R", repo, "--body-file", str(tmp_path)])
    finally:
        tmp_path.unlink(missing_ok=True)

    _invalidate_living_cache_after_mutation(issue_num)

    print(json.dumps({
        "ok": True,
        "dry_run": False,
        "applied": True,
        "repo": repo,
        "issue": issue_num,
        "gear_used": gear_used,
    }, indent=2, sort_keys=True))
    return 0
