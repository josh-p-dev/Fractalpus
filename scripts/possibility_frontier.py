#!/usr/bin/env python3
"""Read-only "What Just Became Possible?" frontier scanner (Issue #1398).

Scans recent git commits and GitHub issues (or a local issues JSON file) to
surface previously blocked/expensive issues that newly landed Fractalpus
primitives may have unlocked. Zero writes to repo or GitHub (stdout only).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

PRIMITIVE_RULES: list[dict[str, Any]] = [
    {
        "id": "ci_triage",
        "label": "CI Triage",
        "keywords": ["ci triage", "triage", "ci-triage", "workflow failure", "flake"],
        "issue_keywords": ["ci", "flake", "flaky", "failure", "triage", "workflow", "timeout"],
        "cost_before": "hours of manual log scraping per red build",
        "cost_after": "minutes with automated failure clustering",
        "falsification_template": "Run CI triage on the last 5 failures for #{number} and verify it names the root cause.",
    },
    {
        "id": "graveyard_recall",
        "label": "Graveyard Recall",
        "keywords": ["graveyard", "recall", "dead end", "prior attempt"],
        "issue_keywords": ["graveyard", "recall", "prior", "history", "regression", "dead end", "repeat"],
        "cost_before": "repeating previously failed approaches across shifts",
        "cost_after": "instant lookup of past failures before planning",
        "falsification_template": "Query graveyard recall for #{number} keywords and confirm at least one relevant precedent or clean miss.",
    },
    {
        "id": "holdout_gate",
        "label": "Holdout Gate",
        "keywords": ["holdout", "holdout gate", "sealed eval", "eval gate"],
        "issue_keywords": ["holdout", "overfit", "eval", "benchmark", "gate", "verification", "verify"],
        "cost_before": "manual review to catch benchmark overfitting",
        "cost_after": "automated sealed-set verification before merge",
        "falsification_template": "Execute the holdout gate against a candidate fix for #{number} and confirm exit code matches expectation.",
    },
    {
        "id": "rotation_handoff",
        "label": "Rotation Handoff",
        "keywords": ["rotation", "handoff", "shift handoff", "shift_handoff"],
        "issue_keywords": ["handoff", "rotation", "shift", "compaction", "context", "continuity"],
        "cost_before": "lossy manual summaries when rotating long shifts",
        "cost_after": "structured Shift N -> Shift N+1 state transfer",
        "falsification_template": "Dry-run a shift handoff bundle referencing #{number} and verify all required fields serialize cleanly.",
    },
    {
        "id": "cul_regression",
        "label": "CUL Regression",
        "keywords": ["cul", "cul regression", "cul_regression", "regression guard"],
        "issue_keywords": ["cul", "regression", "drift", "baseline", "compat", "rollback"],
        "cost_before": "discovering regressions only after release",
        "cost_after": "automated pre-merge regression check against baseline",
        "falsification_template": "Run CUL regression suite on #{number}'s target path and check for zero unexpected deltas.",
    },
    {
        "id": "scar_bench",
        "label": "Scar Bench",
        "keywords": ["scar", "scar bench", "scar_bench", "scar-bench"],
        "issue_keywords": ["scar", "bench", "benchmark", "score", "replay", "fixture"],
        "cost_before": "ad-hoc manual replay of historical bugs",
        "cost_after": "repeatable scored replay via scar bench",
        "falsification_template": "Run scar bench for #{number}'s fixture and verify deterministic score output.",
    },
    {
        "id": "release_train",
        "label": "Release Train",
        "keywords": ["release train", "release_train", "release-train", "cut release"],
        "issue_keywords": ["release", "changelog", "version", "tag", "bump", "train"],
        "cost_before": "manual cherry-picks and tag coordination",
        "cost_after": "predictable automated release train cadence",
        "falsification_template": "Dry-run the release train check covering #{number} and confirm clean version/tag state.",
    },
    {
        "id": "prompt_audit",
        "label": "Prompt Audit",
        "keywords": ["prompt audit", "prompt_audit", "prompt-audit", "pcp"],
        "issue_keywords": ["prompt", "pcp", "instruction", "token", "audit", "bloat"],
        "cost_before": "silent prompt drift and unmeasured token bloat",
        "cost_after": "deterministic audit of prompt layers and size",
        "falsification_template": "Run prompt audit on the layer touched by #{number} and verify no rule violations.",
    },
    {
        "id": "zero_trust_policy",
        "label": "Zero Trust Policy",
        "keywords": ["zero trust", "zero_trust", "policy", "secret scan", "allowlist"],
        "issue_keywords": ["security", "secret", "policy", "permission", "trust", "guard", "sandbox"],
        "cost_before": "manual security spot-checks during PR review",
        "cost_after": "automated policy enforcement on every diff",
        "falsification_template": "Run the zero-trust policy check against #{number}'s scope and confirm pass/fail behavior.",
    },
    {
        "id": "autonomous_scientist",
        "label": "Autonomous Scientist",
        "keywords": ["autonomous scientist", "scientist", "hypothesis", "experiment loop"],
        "issue_keywords": ["experiment", "hypothesis", "ablation", "search", "loop", "scientific"],
        "cost_before": "human-driven experiment queuing and result logging",
        "cost_after": "automated hypothesis-test-record loop",
        "falsification_template": "Queue one bounded hypothesis from #{number} and verify structured result capture.",
    },
    {
        "id": "skill_compiler",
        "label": "Skill Compiler",
        "keywords": ["skill compiler", "skill_compiler", "compile skill", "skill.md"],
        "issue_keywords": ["skill", "compiler", "compile", "template", "bundle", "manifest"],
        "cost_before": "hand-editing duplicate skill instructions across repos",
        "cost_after": "single-source compiled skill artifacts",
        "falsification_template": "Compile the skill referenced by #{number} and diff against the committed output.",
    },
    {
        "id": "jev_watch",
        "label": "JEV Watch",
        "keywords": ["jev", "jev watch", "jev_watch", "jev-watch"],
        "issue_keywords": ["jev", "watch", "monitor", "alert", "health", "signal"],
        "cost_before": "reactive discovery of stalled runs or drift",
        "cost_after": "automated watch signal surfacing anomalies early",
        "falsification_template": "Check JEV watch output for #{number}'s signal and confirm clean telemetry.",
    },
    {
        "id": "astra_hook",
        "label": "Astra Hook",
        "keywords": ["astra", "astra hook", "astra_hook", "sniper"],
        "issue_keywords": ["astra", "hook", "audit", "challenger", "review", "forensic"],
        "cost_before": "inconsistent ad-hoc forensic reviews",
        "cost_after": "hooked scoped challenger checks on demand",
        "falsification_template": "Trigger the astra hook dry-run on #{number} and inspect the findings list.",
    },
    {
        "id": "eval_pack",
        "label": "Eval Pack",
        "keywords": ["eval pack", "eval_pack", "eval-pack", "harness"],
        "issue_keywords": ["eval", "pack", "harness", "metric", "score", "rubric"],
        "cost_before": "one-off evaluation scripts per task",
        "cost_after": "reusable versioned eval pack execution",
        "falsification_template": "Run the eval pack targeting #{number} and verify reproducible metrics.",
    },
    {
        "id": "std_import_guard",
        "label": "Stdlib Import Guard",
        "keywords": ["std import", "stdlib", "import guard", "std_import_guard", "zero dep"],
        "issue_keywords": ["stdlib", "import", "dependency", "dep", "lightweight", "packaging"],
        "cost_before": "accidental third-party imports breaking clean envs",
        "cost_after": "automated guard enforcing stdlib-only scripts",
        "falsification_template": "Run the stdlib import guard on #{number}'s target script and confirm zero external imports.",
    },
]

_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "when", "then",
        "have", "has", "had", "not", "but", "are", "was", "were", "will", "would",
        "should", "could", "can", "may", "might", "feat", "fix", "chore", "docs",
        "test", "tests", "refactor", "perf", "style", "build", "add", "update",
        "remove", "use", "using", "via", "new", "all", "any", "more", "some", "only",
        "over", "under", "after", "before", "make", "made", "need", "needs", "issue",
        "pr", "pull", "request", "file", "files", "script", "scripts", "code", "run",
    }
)

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_-]{2,}")


def _tokenize(text: str) -> set[str]:
    lower = text.lower()
    tokens = {m.group(0) for m in _TOKEN_RE.finditer(lower)}
    return {t for t in tokens if t not in _STOPWORDS and not t.isdigit()}


def parse_git_log_output(raw: str) -> list[dict[str, str]]:
    """Parse `git log --pretty=format:%H%x1f%h%x1f%s%x1e` output into commit dicts."""
    commits: list[dict[str, str]] = []
    if not raw:
        return commits
    for record in raw.split("\x1e"):
        record = record.strip("\r\n ")
        if not record:
            continue
        parts = record.split("\x1f", 2)
        if len(parts) != 3:
            continue
        full_sha, short_sha, subject = (p.strip() for p in parts)
        if not full_sha and not short_sha:
            continue
        commits.append(
            {
                "sha": full_sha,
                "short_sha": short_sha,
                "subject": subject,
            }
        )
    return commits


def load_issues_from_json(path: str | Path) -> list[dict[str, Any]]:
    """Load issues list from a JSON file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and "issues" in data and isinstance(data["issues"], list):
        data = data["issues"]
    if not isinstance(data, list):
        raise ValueError(f"Expected JSON array of issues in {path}")
    return [item for item in data if isinstance(item, dict)]


def _normalize_explicit_caps(explicit_caps: list[str] | None) -> list[str]:
    if not explicit_caps:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for raw in explicit_caps:
        cap = raw.strip().lower()
        if cap and cap not in seen:
            seen.add(cap)
            out.append(cap)
    return out


def extract_capabilities(
    commits: list[dict[str, str]],
    explicit_caps: list[str] | None = None,
) -> dict[str, Any]:
    """Extract matched primitive rules, tokens, and commit attribution."""
    explicit = _normalize_explicit_caps(explicit_caps)
    matched_primitives: dict[str, list[dict[str, str]]] = {}
    all_tokens: set[str] = set()
    commit_tokens: dict[str, set[str]] = {}

    for commit in commits:
        subject = commit.get("subject", "")
        short_sha = commit.get("short_sha", "") or commit.get("sha", "")[:7]
        lower_subj = subject.lower()
        tokens = _tokenize(subject)
        commit_tokens[short_sha] = tokens
        all_tokens.update(tokens)

        for rule in PRIMITIVE_RULES:
            rule_id = rule["id"]
            if any(kw.lower() in lower_subj for kw in rule["keywords"]):
                matched_primitives.setdefault(rule_id, []).append(
                    {"sha": short_sha, "subject": subject}
                )

    for cap in explicit:
        all_tokens.update(_tokenize(cap))
        for rule in PRIMITIVE_RULES:
            rule_id = rule["id"]
            if cap == rule_id or cap == rule["label"].lower() or any(
                cap in kw.lower() or kw.lower() in cap for kw in rule["keywords"]
            ):
                matched_primitives.setdefault(rule_id, [])

    return {
        "explicit_capabilities": explicit,
        "matched_primitives": sorted(matched_primitives.keys()),
        "primitive_commits": {
            k: v for k, v in sorted(matched_primitives.items())
        },
        "tokens": sorted(all_tokens),
        "commit_tokens": commit_tokens,
    }


def _issue_text(issue: dict[str, Any]) -> str:
    title = str(issue.get("title") or "")
    body = str(issue.get("body") or "")
    labels_raw = issue.get("labels") or []
    label_names: list[str] = []
    if isinstance(labels_raw, list):
        for lbl in labels_raw:
            if isinstance(lbl, dict):
                name = lbl.get("name")
                if name:
                    label_names.append(str(name))
            elif isinstance(lbl, str):
                label_names.append(lbl)
    return f"{title}\n{' '.join(label_names)}\n{body}"


def _confidence_for_score(score: float) -> str:
    if score >= 0.7:
        return "high"
    if score >= 0.35:
        return "medium"
    return "low"


def load_feedback_from_json(path: str | Path) -> dict[str, Any]:
    """Load verified capability/cost/failure feedback JSON (from #1396/#1397)."""
    raw = Path(path).read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}, got {type(data).__name__}")
    return data


def _extract_feedback_caps(feedback: dict[str, Any] | None) -> list[str]:
    if not feedback:
        return []
    caps: list[str] = []
    for key in ("capabilities", "verified_capabilities", "experimental_capabilities"):
        val = feedback.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    caps.append(item.strip())
    return _normalize_explicit_caps(caps)


def _feedback_score_adjustment(
    issue_number: int,
    matched_prims: list[str],
    feedback: dict[str, Any] | None,
) -> float:
    if not feedback:
        return 0.0
    pid_key = f"issue-{issue_number}"
    num_key = str(issue_number)
    delta = 0.0

    cost_deltas = feedback.get("cost_deltas")
    if isinstance(cost_deltas, dict):
        if num_key in cost_deltas:
            delta += float(cost_deltas[num_key])
        elif pid_key in cost_deltas:
            delta += float(cost_deltas[pid_key])
        for prim in matched_prims:
            if prim in cost_deltas:
                delta += float(cost_deltas[prim])

    failure_deltas = feedback.get("failure_deltas")
    if isinstance(failure_deltas, dict):
        if num_key in failure_deltas:
            delta -= abs(float(failure_deltas[num_key]))
        elif pid_key in failure_deltas:
            delta -= abs(float(failure_deltas[pid_key]))

    penalized = feedback.get("penalized_issues")
    if isinstance(penalized, list):
        pen_set = {str(x) for x in penalized}
        if num_key in pen_set or pid_key in pen_set:
            delta -= 0.25

    return round(delta, 4)


def _score_issues(
    commits: list[dict[str, str]],
    issues: list[dict[str, Any]],
    explicit_caps: list[str] | None = None,
    experimental_caps: list[str] | None = None,
    feedback: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    combined_caps = list(explicit_caps or []) + list(experimental_caps or [])
    caps = extract_capabilities(commits, explicit_caps=combined_caps)
    active_primitive_ids = set(caps["matched_primitives"])
    primitive_commits: dict[str, list[dict[str, str]]] = caps["primitive_commits"]
    cap_tokens = set(caps["tokens"])
    commit_tokens: dict[str, set[str]] = caps["commit_tokens"]
    commit_lookup = {
        (c.get("short_sha") or c.get("sha", "")[:7]): c.get("subject", "")
        for c in commits
    }
    rules_by_id = {r["id"]: r for r in PRIMITIVE_RULES}
    exp_caps_norm = _normalize_explicit_caps(experimental_caps or [])

    hypotheses: list[dict[str, Any]] = []

    for issue in issues:
        issue_number = int(issue.get("number") or 0)
        issue_title = str(issue.get("title") or "")
        issue_url = str(issue.get("url") or "")
        issue_state = str(issue.get("state") or "")
        text = _issue_text(issue)
        lower_text = text.lower()
        issue_tokens = _tokenize(text)

        matched_prims: set[str] = set()
        unlock_commits_map: dict[str, str] = {}

        for pid in active_primitive_ids:
            rule = rules_by_id[pid]
            if any(kw.lower() in lower_text for kw in rule["issue_keywords"]):
                matched_prims.add(pid)
                for c in primitive_commits.get(pid, []):
                    sha = c["sha"]
                    if sha and sha not in unlock_commits_map:
                        unlock_commits_map[sha] = c["subject"]

        matched_tokens = sorted(cap_tokens & issue_tokens)

        for sha, c_toks in commit_tokens.items():
            overlap = c_toks & issue_tokens
            if len(overlap) >= 2 and sha not in unlock_commits_map:
                unlock_commits_map[sha] = commit_lookup.get(sha, "")

        # Deterministic score in [0.0, 1.0+] rounded to 3 decimals.
        prim_score = min(len(matched_prims), 3) * 0.3
        token_score = min(len(matched_tokens), 6) * 0.05
        explicit_bonus = 0.0
        for cap in caps["explicit_capabilities"]:
            if cap in lower_text:
                explicit_bonus = min(explicit_bonus + 0.15, 0.3)

        sorted_prims = sorted(matched_prims)
        fb_adj = _feedback_score_adjustment(issue_number, sorted_prims, feedback)
        score = round(prim_score + token_score + explicit_bonus + fb_adj, 4)
        if score <= 0:
            continue

        unlock_commits = [
            {"sha": sha, "subject": unlock_commits_map[sha]}
            for sha in sorted(unlock_commits_map.keys())
        ]

        if sorted_prims:
            primary_rule = rules_by_id[sorted_prims[0]]
            cost_before = primary_rule["cost_before"]
            cost_after = primary_rule["cost_after"]
            falsification_check = primary_rule["falsification_template"].format(
                number=issue_number
            )
        else:
            cost_before = "manual investigation without matching primitive baseline"
            cost_after = "lower effort via shared context from recent commits"
            falsification_check = (
                f"Verify whether matched tokens ({', '.join(matched_tokens[:4])}) "
                f"actually unblock #{issue_number}."
            )

        cost_reduction_pct = int(
            round(min(0.85, 0.2 * max(len(sorted_prims), 1) + 0.05 * min(len(matched_tokens), 5)) * 100)
        )
        speedup_ratio = round(1.0 + 0.35 * len(sorted_prims) + 0.05 * min(len(matched_tokens), 6), 2)

        hypotheses.append(
            {
                "problem_id": f"issue-{issue_number}",
                "issue_number": issue_number,
                "issue_title": issue_title,
                "issue_url": issue_url,
                "issue_state": issue_state,
                "unlock_commits": unlock_commits,
                "matched_primitives": sorted_prims,
                "matched_tokens": matched_tokens,
                "score": score,
                "confidence": _confidence_for_score(score),
                "estimated_cost_before": cost_before,
                "estimated_cost_after": cost_after,
                "old_blocker": cost_before,
                "candidate_change": cost_after,
                "cheapest_falsifying_experiment": falsification_check,
                "predicted_cost_delta": f"-{cost_reduction_pct}%",
                "predicted_speedup_ratio": speedup_ratio,
                "falsification_check": falsification_check,
                "experimental_capabilities": list(exp_caps_norm),
            }
        )

    hypotheses.sort(key=lambda h: (-h["score"], h["issue_number"]))
    return hypotheses


def rank_hypotheses(
    commits: list[dict[str, str]],
    issues: list[dict[str, Any]],
    explicit_caps: list[str] | None = None,
    top_n: int = 5,
    feedback: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Rank candidate unlocked issues deterministically by (-score, issue_number)."""
    baseline = _score_issues(commits, issues, explicit_caps=explicit_caps)
    baseline_rank = {h["issue_number"]: idx for idx, h in enumerate(baseline, start=1)}
    baseline_score = {h["issue_number"]: h["score"] for h in baseline}

    if feedback is None:
        results = baseline
        for h in results:
            h["rank_delta"] = 0
            h["score_delta"] = 0.0
    else:
        exp_caps = _extract_feedback_caps(feedback)
        results = _score_issues(
            commits,
            issues,
            explicit_caps=explicit_caps,
            experimental_caps=exp_caps,
            feedback=feedback,
        )
        for new_rank, h in enumerate(results, start=1):
            num = h["issue_number"]
            old_rank = baseline_rank.get(num, len(baseline) + 1)
            old_score = baseline_score.get(num, 0.0)
            h["rank_delta"] = old_rank - new_rank
            h["score_delta"] = round(h["score"] - old_score, 4)

    if top_n < 0:
        top_n = 0
    return results[:top_n]


def render_markdown(report: dict[str, Any]) -> str:
    """Render the frontier report as concise markdown."""
    lines: list[str] = [
        "# Possibility Frontier Report",
        "",
        f"- **Repo:** `{report.get('repo', '')}`",
        f"- **Range:** `{report.get('rev_range', '')}`",
        f"- **Commits scanned:** {report.get('commits_scanned', 0)}",
        f"- **Issues scanned:** {report.get('issues_scanned', 0)}",
    ]
    explicit = report.get("explicit_capabilities") or []
    if explicit:
        lines.append(f"- **Explicit capabilities:** {', '.join(f'`{c}`' for c in explicit)}")
    lines.append("")

    hypotheses = report.get("hypotheses") or []
    if not hypotheses:
        lines.append("No candidate unlocked issues found for this range.")
        return "\n".join(lines) + "\n"

    lines.append("## Top Ranked Hypotheses")
    lines.append("")
    for idx, h in enumerate(hypotheses, start=1):
        title = h.get("issue_title", "")
        num = h.get("issue_number", 0)
        url = h.get("issue_url", "")
        heading = f"### {idx}. [#{num}]({url}) — {title}" if url else f"### {idx}. #{num} — {title}"
        lines.append(heading)
        lines.append(
            f"- **Score:** `{h.get('score', 0)}` ({h.get('confidence', 'low')}) | "
            f"**State:** `{h.get('issue_state', '')}`"
        )
        prims = h.get("matched_primitives") or []
        if prims:
            lines.append(f"- **Primitives:** {', '.join(f'`{p}`' for p in prims)}")
        tokens = h.get("matched_tokens") or []
        if tokens:
            lines.append(f"- **Matched tokens:** {', '.join(f'`{t}`' for t in tokens[:10])}")
        unlock = h.get("unlock_commits") or []
        if unlock:
            commit_str = ", ".join(f"`{c['sha']}` ({c['subject']})" for c in unlock[:3])
            lines.append(f"- **Unlock commits:** {commit_str}")
        lines.append(f"- **Cost shift:** {h.get('estimated_cost_before', '')} -> {h.get('estimated_cost_after', '')}")
        lines.append(f"- **Falsification check:** {h.get('falsification_check', '')}")
        lines.append("")

    return "\n".join(lines)


def _run_git_log(rev_range: str) -> list[dict[str, str]]:
    cmd = ["git", "log", rev_range, "--pretty=format:%H%x1f%h%x1f%s%x1e"]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git log failed ({proc.returncode}): {proc.stderr.strip()}")
    return parse_git_log_output(proc.stdout)


def _fetch_gh_issues(repo: str) -> list[dict[str, Any]]:
    cmd = [
        "gh",
        "issue",
        "list",
        "--repo",
        repo,
        "--state",
        "all",
        "--limit",
        "200",
        "--json",
        "number,title,state,labels,body,url",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"gh issue list failed ({proc.returncode}): {proc.stderr.strip()}")
    data = json.loads(proc.stdout)
    if not isinstance(data, list):
        raise RuntimeError("Unexpected response from gh issue list (expected JSON array)")
    return [item for item in data if isinstance(item, dict)]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Read-only "What Just Became Possible?" frontier scanner (Issue #1398).'
    )
    parser.add_argument("--since", default="v2.12.0", help="Starting git tag or ref (default: v2.12.0)")
    parser.add_argument("--range", dest="rev_range", default=None, help="Explicit git range A..B (overrides --since..HEAD)")
    parser.add_argument("--capabilities", default="", help="Optional comma-separated explicit capabilities")
    parser.add_argument("--issues-json", default=None, help="Optional path to JSON file of issues")
    parser.add_argument("--feedback-json", default=None, help="Optional path to verified capability/cost/failure feedback JSON")
    parser.add_argument("--repo", default="josh-p-dev/Fractalpus", help="GitHub owner/repo (default: josh-p-dev/Fractalpus)")
    parser.add_argument("--top", type=int, default=5, help="Maximum number of hypotheses to emit (default: 5)")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown", help="Output format (default: markdown)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    rev_range = args.rev_range if args.rev_range else f"{args.since}..HEAD"
    explicit_caps = [c.strip() for c in args.capabilities.split(",") if c.strip()]

    try:
        commits = _run_git_log(rev_range)
        if args.issues_json:
            issues = load_issues_from_json(args.issues_json)
        else:
            issues = _fetch_gh_issues(args.repo)
        feedback = load_feedback_from_json(args.feedback_json) if args.feedback_json else None
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    exp_caps = _extract_feedback_caps(feedback)
    hypotheses = rank_hypotheses(
        commits=commits,
        issues=issues,
        explicit_caps=explicit_caps,
        top_n=args.top,
        feedback=feedback,
    )

    report: dict[str, Any] = {
        "schema_version": "1.0",
        "repo": args.repo,
        "rev_range": rev_range,
        "explicit_capabilities": _normalize_explicit_caps(explicit_caps),
        "experimental_capabilities": exp_caps,
        "feedback_applied": feedback is not None,
        "commits_scanned": len(commits),
        "issues_scanned": len(issues),
        "hypotheses": hypotheses,
    }

    if args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=False))
    else:
        print(render_markdown(report), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
