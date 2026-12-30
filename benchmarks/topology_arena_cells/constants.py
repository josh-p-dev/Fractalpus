"""Constants, schemas, routing tables, and sandbox safety pools for Topology Arena."""

from __future__ import annotations

SCHEMA_VERSION = "1.0"


TOPOLOGIES: tuple[str, ...] = (
    "fractalpus_4tier",
    "flat_peer_guild",
    "debate_crossover",
    "strong_single_agent",
    "matched_budget_best_of_n",
)


ARM_IDS: tuple[str, ...] = (
    "fractalpus_4tier",
    "flat_peer_guild",
    "debate_crossover:same_family",
    "debate_crossover:cross_family",
    "strong_single_agent",
    "matched_budget_best_of_n",
)


MULTI_AGENT_ARMS: tuple[str, ...] = (
    "fractalpus_4tier",
    "flat_peer_guild",
    "debate_crossover:same_family",
    "debate_crossover:cross_family",
)


BASELINE_ARM_ID = "matched_budget_best_of_n"


REGIMES: tuple[str, ...] = ("R1", "R2", "R3")


REGIME_LABELS: dict[str, str] = {
    "R1": "embarrassingly_parallel",
    "R2": "tightly_coupled_sequential",
    "R3": "adversarial_ambiguous",
}


REGIME_ROUTING_TABLE: dict[str, dict[str, str]] = {
    "R1": {
        "regime_label": "embarrassingly_parallel",
        "selector": "fractalpus_4tier",
        "arm_id": "fractalpus_4tier",
        "fallback_arm_id": "flat_peer_guild",
    },
    "R2": {
        "regime_label": "tightly_coupled_sequential",
        "selector": "strong_single_agent",
        "arm_id": "strong_single_agent",
        "fallback_arm_id": "matched_budget_best_of_n",
    },
    "R3": {
        "regime_label": "adversarial_ambiguous",
        "selector": "cross_family_oracle_anchored",
        "arm_id": "debate_crossover:cross_family",
        "fallback_arm_id": "matched_budget_best_of_n",
    },
}


_EDGE_CASE_POOL: tuple[str, ...] = (
    "null_vs_zero_coercion",
    "empty_payload_short_circuit",
    "tie_break_stability",
    "unicode_normalization_drift",
    "boundary_inclusive_exclusive",
    "stale_cache_invalidation",
    "duplicate_id_idempotency",
    "partial_failure_rollback",
)


L3_SCHEMA_VERSION = "3.0"


CALIBRATION_BAND_LOW = 0.25


CALIBRATION_BAND_HIGH = 0.65


MIN_CALIBRATION_TASKS_PER_REGIME = 8


L3_LIVE_TOPOLOGIES: tuple[str, ...] = (
    "strong_single_agent",
    "matched_budget_best_of_n",
    "fractalpus_4tier",
    "debate_crossover",
    "flat_peer_guild",
)


_L3_R1_DOMAIN_MODULES: tuple[str, ...] = (
    "rle",
    "intervals",
    "stream",
    "ratelimit",
    "schema",
    "depgraph",
    "rules",
)


_L3_R2_BUG_POOL: tuple[str, ...] = (
    "models_snapshot_shallow",
    "ledger_debit_sign",
    "validator_limit_off_by_one",
    "validator_ignores_reserved",
    "cache_ignores_version",
    "engine_batch_no_rollback",
)


_L3_R3_EDGE_CASES: tuple[str, ...] = (
    "null_vs_zero_coercion",
    "tie_break_stability",
    "boundary_inclusive_exclusive",
    "stale_cache_invalidation",
    "duplicate_id_idempotency",
    "partial_failure_rollback",
)


_L3_FORBIDDEN_MODULES: frozenset[str] = frozenset({
    "subprocess",
    "importlib",
    "ctypes",
    "socket",
    "shutil",
    "urllib",
    "http",
    "multiprocessing",
    "signal",
    "builtins",
    "pty",
    "commands",
    "resource",
    "posix",
    "nt",
})


_L3_FORBIDDEN_OS_ATTRS: frozenset[str] = frozenset({
    "system",
    "popen",
    "execv",
    "execve",
    "execl",
    "execle",
    "execlp",
    "execlpe",
    "execvp",
    "execvpe",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnlpe",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
    "fork",
    "kill",
    "remove",
    "unlink",
    "rmdir",
    "startfile",
})


_L3_FORBIDDEN_CALL_NAMES: frozenset[str] = frozenset({
    "eval",
    "exec",
    "compile",
    "__import__",
})


_L3_REQUIRED_EVAL_KEYS: tuple[str, ...] = (
    "passed",
    "score",
    "tests_passed",
    "tests_total",
    "ast_ok",
    "failure_reason",
    "submission_sha256",
)
