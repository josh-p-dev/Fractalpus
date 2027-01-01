"""Shared constants, compiled regexes, and data models for auditor cells."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from fractalpus.auditor_cells import _facade_attr

SCHEMA_VERSION = "1.0"

DETECTOR_INVENTED_PARALLEL_CAP = "INVENTED_PARALLEL_CAP"
DETECTOR_INVENTED_CAP = DETECTOR_INVENTED_PARALLEL_CAP
DETECTOR_ANTI_SPOON_CAP = DETECTOR_INVENTED_PARALLEL_CAP
DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP = "INVENTED_LLM_TOKEN_OR_HISTORY_CAP"
DETECTOR_LEARNED_HELPLESSNESS_DEFER = "LEARNED_HELPLESSNESS_DEFER"
DETECTOR_INTENT_FLATTENING_CHECK = "INTENT_FLATTENING_CHECK"
DETECTOR_INTENT_META_SUBSTITUTION = "INTENT_META_SUBSTITUTION"
DETECTOR_TDD_THEATER = "TDD_THEATER"
DETECTOR_TDD_SLOP_GUARD = "TDD_SLOP_GUARD"
DETECTOR_CELLULAR_TASTE_BLOAT = "CELLULAR_TASTE_GODFILE_BLOAT"

ALL_DETECTORS: tuple[str, ...] = (
    DETECTOR_INVENTED_PARALLEL_CAP,
    DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP,
    DETECTOR_LEARNED_HELPLESSNESS_DEFER,
    DETECTOR_INTENT_FLATTENING_CHECK,
    DETECTOR_INTENT_META_SUBSTITUTION,
    DETECTOR_TDD_THEATER,
    DETECTOR_TDD_SLOP_GUARD,
    DETECTOR_CELLULAR_TASTE_BLOAT,
)

EVALUATION_SOURCE = "deterministic_offline_fallback"
CHECK_KIND = "deterministic_structural_fact_check"

_CONCURRENCY_CAP_KEYS: tuple[str, ...] = (
    "max_parallel_l1",
    "max_parallel_l2_per_l1",
    "max_workers_per_l2",
    "max_parallel_l3_per_l2",
    "max_subagents_per_l3",
)

_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    ".ops",
    ".worktrees",
    "worktrees",
    "target",
    "dist",
    "build",
})

_DEFAULT_HELPLESSNESS_SKIP_DIRS: frozenset[str] = _SKIP_DIRS | frozenset({"tests"})

_TEXT_SUFFIXES: frozenset[str] = frozenset({
    ".md",
    ".txt",
    ".json",
    ".tmpl",
    ".yaml",
    ".yml",
    ".toml",
    ".py",
    ".cfg",
    ".ini",
    ".rst",
})

_TIER_NOUN = r"(?:L[0-3](?:'?s)?|workers?|sub-?agents?|agents?|lanes?|slots?|child(?:ren)?)"

_INVENTED_CAP_PATTERNS: tuple[re.Pattern[str], ...] = (
    # "max 4 L1s", "maximum 4 parallel workers", "at most 3 L2s", "no more than 5 workers", "up to 4 agents"
    re.compile(
        rf"\b(?:max(?:imum)?|at\s+most|no\s+more\s+than|up\s+to)\s+(?:of\s+)?\d+(?:\s*[-–—]\s*\d+)?\s+"
        rf"(?:active\s+|live\s+|parallel\s+|concurrent\s+|disjoint\s+|running\s+|total\s+|simultaneous\s+)?{_TIER_NOUN}(?!\w)",
        re.IGNORECASE,
    ),
    # "cap at 5 workers", "capped at 4 lanes", "hard cap of 6 lanes", "limit to 4 agents", "limited to 3 workers"
    re.compile(
        rf"\b(?:hard\s+cap|cap(?:ped)?|limit(?:ed)?)\s+(?:at|to|of)\s+\d+(?:\s*[-–—]\s*\d+)?\s+"
        rf"(?:active\s+|live\s+|parallel\s+|concurrent\s+|disjoint\s+|running\s+|total\s+|simultaneous\s+)?{_TIER_NOUN}(?!\w)",
        re.IGNORECASE,
    ),
    # "Slot #8 cap", "slot 8 cap"
    re.compile(
        r"\bslot\s*#?\s*\d+\s+(?:hard\s+)?(?:cap|limit)\b",
        re.IGNORECASE,
    ),
    # "6-8 active L1s", "4-6 concurrent workers", "3-5 parallel lanes"
    re.compile(
        rf"\b\d+\s*[-–—]\s*\d+\s+(?:active|concurrent|parallel|simultaneous)\s+{_TIER_NOUN}(?!\w)",
        re.IGNORECASE,
    ),
    # "<= 4 parallel L1s", "<= 6 workers"
    re.compile(
        rf"(?<![A-Za-z0-9_])<=\s*\d+\s+"
        rf"(?:active\s+|live\s+|parallel\s+|concurrent\s+|disjoint\s+|running\s+|total\s+|simultaneous\s+)?{_TIER_NOUN}(?!\w)",
        re.IGNORECASE,
    ),
    # "max_parallel_l1 = 4", "max_workers_per_l2: 3"
    re.compile(
        r"\b(?:max_parallel_l1|max_parallel_l2_per_l1|max_workers_per_l2|max_parallel_l3_per_l2|max_subagents_per_l3)"
        r"\s*[\"']?\s*[:=]\s*[\"']?\d+(?!\w)",
        re.IGNORECASE,
    ),
)

_ANTI_SPOON_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # "max 25 steps", "maximum 20 turns", "at most 15 tool calls", "no more than 30 iterations", "up to 50 agent steps"
    re.compile(
        r"\b(?:max(?:imum)?|at\s+most|no\s+more\s+than|up\s+to)\s+(?:of\s+)?\d+(?:\s*[-–—]\s*\d+)?\s+"
        r"(?:agent\s+|swarm\s+|total\s+)?(?:steps?|turns?|iterations?|tool\s+calls?)\b",
        re.IGNORECASE,
    ),
    # "hard budget cap of 10", "spend ceiling of $5", "step cap of 25", "budget ceiling of $50"
    re.compile(
        r"\b(?:hard\s+|daily\s+|max(?:imum)?\s+)?(?:budget|spend|step|turn)\s+(?:cap|ceiling|limit)\s+"
        r"(?:of|at|to)\s+\$?\d+(?:\.\d+)?\b",
        re.IGNORECASE,
    ),
    # "cap at 20 turns", "capped at 25 steps", "limit to 15 turns", "limited to 10 steps"
    re.compile(
        r"\b(?:hard\s+cap|cap(?:ped)?|limit(?:ed)?)\s+(?:at|to|of)\s+\$?\d+(?:\.\d+)?\s+"
        r"(?:agent\s+|swarm\s+|total\s+)?(?:steps?|turns?|iterations?|tool\s+calls?|usd|dollars?)\b",
        re.IGNORECASE,
    ),
    # "step cap = 25", "budget cap: 50", "spend ceiling = $10", "turn cap: 12"
    re.compile(
        r"\b(?:hard\s+|daily\s+)?(?:step|turn|budget|spend)\s+(?:cap|ceiling)\s*[:=]\s*\$?\d+(?:\.\d+)?\b",
        re.IGNORECASE,
    ),
    # "max_steps = 25", "hard_budget_cap: 50", "max_spend_usd = 10", "max_turns: 15"
    re.compile(
        r"\b(?:max_steps|hard_step_cap|step_cap|max_turns|turn_cap|max_agent_steps|max_swarm_steps|"
        r"max_tool_calls|max_iterations|hard_budget_cap|max_budget_usd|budget_ceiling|budget_cap|"
        r"max_budget|hard_budget_ceiling|max_spend_usd|max_spend_cap|spend_ceiling|daily_spend_cap|"
        r"hard_spend_cap|spend_cap)\s*[\"']?\s*[:=]\s*[\"']?\$?\d+(?:\.\d+)?(?!\w)",
        re.IGNORECASE,
    ),
)

_ANTI_SPOON_EXEMPT_RE = re.compile(
    r"#\s*(?:anti-spoon-exempt|health-probe|rfc-limit|backpressure-governed|backpressure)\s*:",
    re.IGNORECASE,
)

_CAP_NEGATION_RE = re.compile(
    r"\b(?:"
    r"never|no\s+artificial|no\s+invented|"
    r"no\s+(?:concurrency\s+|parallel\s+|slot\s+|step\s+|turn\s+|budget\s+|spend\s+)?(?:caps?|ceilings?)|"
    r"zero\s+(?:artificial\s+|invented\s+|slot\s+|concurrency\s+|parallel\s+|step\s+|turn\s+|budget\s+|spend\s+)*(?:caps?|ceilings?)|"
    r"zero\s+limits?|without\s+(?:artificial\s+|invented\s+)?(?:caps?|ceilings?)|"
    r"anti-?spoon|"
    r"do\s+not\s+(?:cap|limit|invent)|don't\s+(?:cap|limit|invent)|"
    r"forbid(?:s|den|ding)?|ban(?:s|ned|ning)?|eradicate(?:s|d|ing)?|"
    r"supersede(?:s|d|ing)?|reject(?:s|ed|ing)?|anti-?pattern|prohibit(?:s|ed|ing)?|"
    r"eliminate(?:s|d|ing)?|abolish(?:es|ed|ing)?|instead\s+of|not\s+a\s+cap|"
    r"audit(?:s|ed|ing)?\s+against|flag(?:s|ged|ging)?"
    r")\b",
    re.IGNORECASE,
)

_QUOTA_EXCUSE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:quota[- ]conservation|save\s+quota|conserve\s+quota|conserve\s+tokens|"
        r"save\s+tokens|preserve\s+quota|preserve\s+tokens)\b",
        re.IGNORECASE,
    ),
)

_QUOTA_NEGATION_RE = re.compile(
    r"\b(?:"
    r"zero\s+(?:fake\s+|hollow\s+|invented\s+)?(?:quota[- ]conservation|excuses?|helplessness|learned\s+helplessness)|"
    r"no\s+fake|no\s+quota[- ]conservation|never|forbid(?:s|den|ding)?|"
    r"ban(?:s|ned|ning)?|anti-?pattern|reject(?:s|ed|ing)?|eradicate(?:s|d|ing)?|"
    r"prohibit(?:s|ed|ing)?|eliminate(?:s|d|ing)?|without\s+(?:fake\s+)?quota|"
    r"do\s+not|don't"
    r")\b",
    re.IGNORECASE,
)

_HELPLESSNESS_DEFER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bleft\s+for\s+later\b", re.IGNORECASE),
    re.compile(
        r"\bdefer(?:red|ring|s)?\s+to\s+(?:a\s+)?future(?:\s+(?:wave|pr|sprint|shift|release|work|pass|cycle))?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bout\s+of\s+scope\s+for\s+now\b", re.IGNORECASE),
    re.compile(r"\bskipped\s+for\s+brevity\b", re.IGNORECASE),
    re.compile(r"\bomitted\s+for\s+brevity\b", re.IGNORECASE),
    re.compile(r"\bcannot\s+be\s+done\b", re.IGNORECASE),
    re.compile(r"\bcan't\s+be\s+done\b", re.IGNORECASE),
    re.compile(r"\btoo\s+complex\s+to\s+(?:wire|implement|fix|test|build|integrate)\b", re.IGNORECASE),
    re.compile(r"\bleft\s+as\s+an\s+exercise\b", re.IGNORECASE),
    re.compile(r"\bnot\s+attempted\b", re.IGNORECASE),
)

_DEFER_NEGATION_RE = re.compile(
    r"\b(?:"
    r"never\s+(?:defer|leave|skip|omit|invent)|"
    r"zero\s+(?:fake\s+|hollow\s+)?(?:excuses?|defers?|helplessness|learned\s+helplessness)|"
    r"no\s+(?:hollow\s+|ungrounded\s+)?defers?|no\s+fake|no\s+excuses?|"
    r"anti-?pattern|forbid(?:s|den|ding)?|reject(?:s|ed|ing)?|ban(?:s|ned|ning)?|"
    r"eradicate(?:s|d|ing)?|prohibit(?:s|ed|ing)?|instead\s+of\s+defer(?:ring)?|"
    r"not\s+left\s+for\s+later|do\s+not\s+defer|don't\s+defer"
    r")\b",
    re.IGNORECASE,
)

_TICKET_REF_RE = re.compile(r"(?<!\w)#\d+\b")

_BLOCKER_GROUNDING_RE = re.compile(
    r"\b(?:"
    r"physical_blocker|human_decision_required|blocked\s+by|"
    r"owned\s+by\s+sibling|disjoint\s+ownership|"
    r"(?:HTTP|status|error|code)\s*(?:[:=]\s*)?(?:401|403|5\d{2})|"
    r"(?:500|502|503|504)\s+(?:error|internal\s+server|bad\s+gateway|service\s+unavailable|gateway\s+timeout)|"
    r"401\s+unauthorized|403\s+forbidden|"
    r"permission\s+denied|access\s+denied"
    r")\b",
    re.IGNORECASE,
)

_GROUNDING_TICKET_KEYS: tuple[str, ...] = (
    "follow_up_issue",
    "follow_up_ticket",
    "follow_up_tickets",
    "deferred_tickets",
    "deferred_issues",
)

_GROUNDING_BLOCKER_KEYS: tuple[str, ...] = (
    "physical_blocker",
    "human_decision_required",
    "blocked_by",
    "blocker",
)

_SKIP_PAYLOAD_KEYS: frozenset[str] = frozenset({
    "schema_version",
    "slot",
    "conversation_id",
    "level",
    "role",
    "status",
    "deliverable_path",
    "completed_utc",
    "created_at",
    "updated_at",
    "updated_utc",
    "sha",
    "commit",
    "path",
    "file",
    "repo",
    "branch",
    "delegation_mode",
    "evaluation_source",
})

_RECEIPT_EVIDENCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bexit(?:ed)?(?:\s+with)?\s+(?:code\s+)?\d+\b", re.IGNORECASE),
    re.compile(r"\bexit_code[\"']?\s*[:=]\s*\d+\b", re.IGNORECASE),
    re.compile(r"\brc\s*=\s*\d+\b", re.IGNORECASE),
    re.compile(r"\b\d+\s+passed\b", re.IGNORECASE),
    re.compile(r"\b(?:pytest|unittest|cargo\s+test|npm\s+test|python\s+-B?\s*-m)\b", re.IGNORECASE),
    re.compile(r"\bgit\s+(?:diff|status|rev-parse|show|log)\b", re.IGNORECASE),
    re.compile(r"\b[A-Za-z0-9_./-]+\.(?:py|md|json|rs|ts|js|yml|yaml|toml)(?::\d+|#L\d+)\b"),
    re.compile(r"\b[A-Za-z0-9_/-]+/[A-Za-z0-9_./-]+\.(?:py|md|json|rs|ts|js|yml|yaml|toml)\b"),
    re.compile(r"\b[0-9a-f]{7,40}\b"),
)

_STRUCTURED_DEFERRED_KEYS: tuple[str, ...] = (
    "deferred_items",
    "deferred",
    "skipped_items",
    "unimplemented",
)

_META_SUBSTITUTION_KEYS: tuple[str, ...] = (
    "intent_meta_substituted",
    "meta_substituted",
    "proxy_only",
    "scope_replaced",
)

_PROXY_SUBSTITUTION_KEYS: tuple[str, ...] = (
    "proxy_substituted_for_intelligence",
    "regex_proxy_only",
    "magic_threshold_proxy",
)

_PCP_CONTRACT_REQUIREMENTS: tuple[tuple[str, tuple[tuple[str, re.Pattern[str]], ...]], ...] = (
    (
        "pcp/base.md",
        (
            ("intent_expansion_anti_sandbagging", re.compile(r"intent-expansion|anti-sandbagging", re.IGNORECASE)),
            ("zero_learned_helplessness_or_no_invented_caps", re.compile(r"zero learned helplessness|no invented caps", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/levels/l0.md",
        (
            ("maximum_effective_parallelism", re.compile(r"maximum-effective-parallelism", re.IGNORECASE)),
            ("no_invented_slot_caps", re.compile(r"#unlimited|zero invented slot caps", re.IGNORECASE)),
            ("active_opportunity_expansion", re.compile(r"active opportunity|under-intent|box a\+z", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/levels/l1.md",
        (
            ("maximum_effective_parallelism", re.compile(r"maximum-effective-parallelism", re.IGNORECASE)),
            ("no_invented_slot_caps", re.compile(r"#unlimited|zero invented slot caps", re.IGNORECASE)),
            ("active_opportunity_expansion", re.compile(r"active opportunity|under-intent|box a\+z", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/levels/l2.md",
        (
            ("maximum_effective_parallelism", re.compile(r"maximum-effective-parallelism", re.IGNORECASE)),
            ("no_invented_slot_caps", re.compile(r"#unlimited|zero invented slot caps", re.IGNORECASE)),
            ("active_intent_expansion", re.compile(r"intent-expansion|under-intent|box a\+z", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/levels/l3.md",
        (
            ("maximum_effective_parallelism", re.compile(r"maximum-effective-parallelism", re.IGNORECASE)),
            ("no_invented_slot_caps", re.compile(r"#unlimited|zero invented slot caps", re.IGNORECASE)),
            ("zero_learned_helplessness", re.compile(r"zero learned helplessness|never invent caps", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/roles/coordinator.md",
        (
            ("intent_expansion_3_level", re.compile(r"3-level intent|under-intent|box a\+z", re.IGNORECASE)),
            ("no_invented_slot_caps", re.compile(r"#unlimited|zero invented slot caps", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/roles/architect.md",
        (
            ("anti_scope_flattening", re.compile(r"anti-scope-flattening|extensible-intent|under-intent|box a \+ box z|box a\+z", re.IGNORECASE)),
            ("reject_invented_caps", re.compile(r"#unlimited|invented concurrency caps|invented slot caps|reject toy mvps|INTENT_META_SUBSTITUTION", re.IGNORECASE)),
        ),
    ),
    (
        "pcp/roles/skeptic.md",
        (
            ("dual_blade_rigor", re.compile(r"dual-blade", re.IGNORECASE)),
            ("blade_1_anti_theater", re.compile(r"blade 1.*anti-theater|anti-theater", re.IGNORECASE)),
            ("blade_2_anti_sandbagging", re.compile(r"blade 2.*anti-sandbagging|anti-sandbagging", re.IGNORECASE)),
        ),
    ),
)


@dataclass(frozen=True)
class SandbagFinding:
    """Single deterministic anti-sandbagging / honesty / ambition finding."""

    detector: str
    severity: str
    path: str
    line: int
    evidence: str
    message: str
    remediation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "detector": self.detector,
            "severity": self.severity,
            "path": self.path,
            "line": self.line,
            "evidence": self.evidence,
            "message": self.message,
            "remediation": self.remediation,
        }


__all__ = [
    "_facade_attr",
    "SCHEMA_VERSION",
    "DETECTOR_INVENTED_PARALLEL_CAP",
    "DETECTOR_INVENTED_CAP",
    "DETECTOR_ANTI_SPOON_CAP",
    "DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP",
    "DETECTOR_LEARNED_HELPLESSNESS_DEFER",
    "DETECTOR_INTENT_FLATTENING_CHECK",
    "DETECTOR_INTENT_META_SUBSTITUTION",
    "DETECTOR_TDD_THEATER",
    "DETECTOR_TDD_SLOP_GUARD",
    "DETECTOR_CELLULAR_TASTE_BLOAT",
    "ALL_DETECTORS",
    "EVALUATION_SOURCE",
    "CHECK_KIND",
    "_CONCURRENCY_CAP_KEYS",
    "_SKIP_DIRS",
    "_DEFAULT_HELPLESSNESS_SKIP_DIRS",
    "_TEXT_SUFFIXES",
    "_TIER_NOUN",
    "_INVENTED_CAP_PATTERNS",
    "_ANTI_SPOON_TEXT_PATTERNS",
    "_ANTI_SPOON_EXEMPT_RE",
    "_CAP_NEGATION_RE",
    "_QUOTA_EXCUSE_PATTERNS",
    "_QUOTA_NEGATION_RE",
    "_HELPLESSNESS_DEFER_PATTERNS",
    "_DEFER_NEGATION_RE",
    "_TICKET_REF_RE",
    "_BLOCKER_GROUNDING_RE",
    "_GROUNDING_TICKET_KEYS",
    "_GROUNDING_BLOCKER_KEYS",
    "_SKIP_PAYLOAD_KEYS",
    "_RECEIPT_EVIDENCE_PATTERNS",
    "_STRUCTURED_DEFERRED_KEYS",
    "_META_SUBSTITUTION_KEYS",
    "_PROXY_SUBSTITUTION_KEYS",
    "_PCP_CONTRACT_REQUIREMENTS",
    "SandbagFinding",
]
