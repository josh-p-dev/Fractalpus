"""Constants, regex patterns, and canonical workflow specs for the reflex harvester."""

from __future__ import annotations

import re
from typing import Any

SCHEMA_VERSION = "1.0"
DEFAULT_SCAR_TTL_DAYS = 14
DEFAULT_SCAR_TTL_WAVES = 3
PROVENANCE_LIVE = "live_execution"
PROVENANCE_DRY_RUN_PREVIEW = "dry_run_preview"
PROVENANCE_SHADOW_DRY_RUN = "shadow_dry_run"

_GRAVEYARD_SCHEMA_VERSION = "2.0"
_MAX_ACTIVE_SCARS = 200
_MAX_ADVICE_CHARS = 1600
_SESSION_GAP_SECONDS = 120
_MIN_MOTIF_LEN = 2
_MAX_MOTIF_LEN = 5
_SHADOW_TIMEOUT_S = 10

_VALID_SOURCES: frozenset[str] = frozenset(
    {"tool_failure", "ci_failure", "astra_catch", "deopt_bailout", "manual"}
)
_VALID_SEVERITIES: frozenset[str] = frozenset({"P0", "P1", "P2"})
_INACTIVE_SCAR_STATES: frozenset[str] = frozenset(
    {"expired", "superseded", "retired", "inactive", "archived", "quarantined"}
)
_UNHEALTHY_SCRIPT_STATES: frozenset[str] = frozenset(
    {"degraded", "quarantined", "retired", "disabled", "inactive", "broken", "failed"}
)
_BUILTIN_FLEET_SKILL_IDS: frozenset[str] = frozenset(
    {
        "merge-closeout",
        "ci-unblock",
        "seed-epic-tree",
        "retire-and-prune",
        "pre-pr-verify",
        "shift-rotate",
    }
)
_TRIVIAL_NOOP_COMMANDS: frozenset[str] = frozenset({"echo", "true", "pass", ":", "nop"})
_FORBIDDEN_AST_CALLS: frozenset[str] = frozenset({"eval", "exec", "compile", "__import__"})
_FORBIDDEN_AST_IMPORTS: frozenset[str] = frozenset(
    {"ctypes", "pickle", "marshal", "pty", "socket"}
)

_SHA256_HEX_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")
_INLINE_SHA256_RE = re.compile(r"\bsha256:([0-9a-fA-F]{64})\b", re.IGNORECASE)
_INLINE_SHA256_ANY_RE = re.compile(r"\bsha256:([0-9a-zA-Z._-]+)", re.IGNORECASE)
_FILE_LINE_RE = re.compile(r"(?<![A-Za-z0-9_:])([\w./\\-]+\.[A-Za-z][A-Za-z0-9]{0,7}:\d+)(?!\d)")
_EXIT_CODE_TEXT_RE = re.compile(r"\b(?:exit(?:[_\s-]?code)?|rc)\s*[=:]\s*(-?\d+)\b", re.IGNORECASE)
_CMD_TEXT_RE = re.compile(r"(?:^|\n)\s*(?:command|cmd)\s*[:=]\s*(.+)", re.IGNORECASE)
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9._-]+")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_NON_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "not",
        "was",
        "are",
        "has",
        "have",
        "had",
        "but",
        "all",
        "any",
        "can",
        "use",
        "run",
        "when",
        "after",
        "before",
        "into",
        "over",
        "under",
        "via",
        "new",
        "old",
        "true",
        "false",
        "none",
        "null",
    }
)
_FORBIDDEN_STEP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secret_or_credential",
        re.compile(
            r"(?:\b(?:api[_-]?key|secret|password|passwd|credential|bearer|private[_-]?key|"
            r"aws[_-]?secret|access[_-]?token|auth[_-]?token)\b|gh[pousr]_[A-Za-z0-9]{8,}|"
            r"\bsk-[A-Za-z0-9_-]{8,})",
            re.IGNORECASE,
        ),
    ),
    ("dotenv_access", re.compile(r"(?:^|[\s/\\])\.env(?:\b|[._-])", re.IGNORECASE)),
    (
        "force_push",
        re.compile(r"\bgit\s+push\b.*(?:\s--force(?:-with-lease)?\b|\s-f\b)", re.IGNORECASE),
    ),
    ("destructive_rm", re.compile(r"\brm\s+-(?:[a-z]*r[a-z]*f|[a-z]*f[a-z]*r)\b", re.IGNORECASE)),
    ("hard_reset", re.compile(r"\breset\s+--hard\b", re.IGNORECASE)),
    (
        "billable_cloud_deploy",
        re.compile(
            r"(?:\bterraform\s+(?:apply|destroy)\b|"
            r"\baws\s+(?:s3|ec2|ecs|eks|lambda|cloudformation|deploy|rds|iam)\b|"
            r"\bgcloud\s+|\baz\s+(?:webapp|deployment|vm|group)\b|"
            r"\bkubectl\s+(?:apply|delete|deploy)\b)",
            re.IGNORECASE,
        ),
    ),
    ("dynamic_eval_exec", re.compile(r"\b(?:eval|exec)\s*\(", re.IGNORECASE)),
    ("command_substitution", re.compile(r"(?:\$\(|`)")),
    (
        "destructive_pipe",
        re.compile(
            r"\|\s*(?:sh|bash|zsh|dash|cmd(?:\.exe)?|powershell(?:\.exe)?|pwsh(?:\.exe)?|"
            r"iex|invoke-expression|python[0-9.]*\s+-c)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "dangerous_shell_chaining",
        re.compile(
            r"(?:&&|\|\||;)\s*(?:rm\s+-[a-z]*r|del\s+/[sqf]|remove-item\b.*-recurse|"
            r"curl\b.*\|\s*(?:sh|bash|iex)|wget\b.*\|\s*(?:sh|bash|iex)|"
            r"git\s+push\b.*(?:-f|--force)|git\s+reset\s+--hard|iex\b|"
            r"invoke-expression\b|chmod\s+777|sudo\b)",
            re.IGNORECASE,
        ),
    ),
)

_CANONICAL_WORKFLOWS: tuple[dict[str, Any], ...] = (
    {
        "skill_id": "hygiene-preflight",
        "workflow_name": "Hygiene Preflight",
        "description": "Deterministic read-only hygiene preflight distilled from recurring trace motifs.",
        "match_groups": (
            frozenset(
                {
                    "git_status",
                    "git_diff",
                    "read_file",
                    "search",
                    "lint",
                    "run_command:git",
                    "run_command:select-string",
                }
            ),
            frozenset(
                {
                    "pytest",
                    "python",
                    "run_command:python",
                    "run_command:pytest",
                    "run_command:git",
                    "read_file",
                }
            ),
        ),
        "skeleton_groups": (
            (
                "check_public_hygiene",
                "anti_theater_guard",
                "borax_stub_audit",
                "git status",
                "git diff",
                "pytest",
                "unittest",
            ),
            (
                "check_public_hygiene",
                "anti_theater_guard",
                "borax_stub_audit",
                "git status",
                "git diff",
                "pytest",
                "unittest",
            ),
        ),
        "exclude_skeleton_substrings": (
            "fractalpus bus",
            "bus launch",
            "bus watch",
            "bus retire",
            "bus status",
            "org_bus.py",
        ),
        "keywords": (
            "hygiene",
            "anti_theater",
            "borax_stub",
            "lint",
            "pytest",
            "unittest",
            "git_status",
            "git_diff",
        ),
        "steps": (
            ("hygiene.inspect_status", "python_callable", {"check": "git_status"}),
            ("hygiene.verify_rules", "python_callable", {"check": "repo_hygiene"}),
        ),
    },
    {
        "skill_id": "worktree-cleanup",
        "workflow_name": "Worktree Cleanup",
        "description": "Deterministic dry-run worktree inspection and cleanup planning workflow.",
        "match_groups": (
            frozenset({"worktree", "git_worktree"}),
            frozenset(
                {
                    "branch",
                    "prune",
                    "remove",
                    "git_branch",
                    "git_prune",
                    "git_status",
                    "run_command:git",
                }
            ),
        ),
        "skeleton_groups": (
            ("git worktree",),
            (
                "git branch",
                "git prune",
                "git status",
                "git worktree remove",
                "git worktree prune",
            ),
        ),
        "exclude_skeleton_substrings": (
            "write-host",
            "echo ",
            "print(",
            "select-string",
        ),
        "keywords": ("worktree", "prune", "branch"),
        "steps": (
            ("worktree.list_registered", "python_callable", {"mode": "inspect"}),
            ("worktree.plan_cleanup", "python_callable", {"mode": "plan_dry_run"}),
        ),
    },
    {
        "skill_id": "delta-gate-check",
        "workflow_name": "Delta Gate Check",
        "description": "Deterministic changed-scope test and diff verification gate.",
        "match_groups": (
            frozenset({"git_diff", "edit_file", "write_file", "run_command:git", "read_file"}),
            frozenset({"pytest", "python", "run_command:python", "run_command:pytest"}),
        ),
        "skeleton_groups": (
            ("git diff", "diff --", "edit_file", "write_file"),
            ("pytest", "unittest", "delta_gate", "delta-gate"),
        ),
        "keywords": ("pytest", "python", "diff", "edit_file", "write_file"),
        "steps": (
            ("delta_gate.collect_changes", "python_callable", {"scope": "changed_files"}),
            ("delta_gate.evaluate_checks", "python_callable", {"scope": "targeted_tests"}),
        ),
    },
    {
        "skill_id": "board-close-tree",
        "workflow_name": "Board Close Tree",
        "description": "Deterministic GitHub board and PR closeout verification sequence.",
        "match_groups": (
            frozenset({"gh", "run_command:gh", "run_command:fractalpus"}),
            frozenset({"gh", "run_command:gh", "run_command:git", "run_command:fractalpus"}),
        ),
        "skeleton_groups": (
            (
                "fractalpus board",
                "gh issue close",
                "gh issue edit",
                "gh pr merge",
                "gh pr close",
            ),
            (
                "fractalpus board",
                "gh issue close",
                "gh issue edit",
                "gh pr merge",
                "gh pr close",
            ),
        ),
        "exclude_skeleton_substrings": (
            "gh pr view",
            "gh pr checks",
            "gh pr list",
            "gh pr diff",
            "gh issue view",
            "gh issue list",
        ),
        "keywords": ("gh_issue", "gh_pr", "fractalpus_board", "board"),
        "steps": (
            ("board.audit_open_items", "python_callable", {"state": "open"}),
            ("board.prepare_close_plan", "python_callable", {"mode": "dry_run"}),
        ),
    },
    {
        "skill_id": "svg-visual-qa",
        "workflow_name": "SVG Visual QA",
        "description": "Deterministic SVG inspection and visual QA preflight workflow.",
        "match_groups": (
            frozenset({"svg", "read_file", "run_command:python"}),
            frozenset({"qa", "visual", "render", "svg", "read_file", "run_command:python"}),
        ),
        "skeleton_groups": (
            (".svg", "svg"),
            ("visual", "render", "screenshot", "playwright", "qa"),
        ),
        "keywords": ("svg", "render", "visual", "screenshot"),
        "steps": (
            ("svg_qa.validate_xml", "python_callable", {"format": "svg"}),
            ("svg_qa.check_bounds", "python_callable", {"check": "viewport_and_text"}),
        ),
    },
)
