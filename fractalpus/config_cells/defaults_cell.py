"""Canonical default constants and fallback schema for Fractalpus configuration."""
from __future__ import annotations

import copy
from typing import Any

LOCAL_CONFIG_FILENAME: str = "fractalpus.local.json"
REPO_CONFIG_FILENAMES: tuple[str, ...] = (
    "ORG_CONFIG.json",
    "fractalpus.json",
    LOCAL_CONFIG_FILENAME,
)

MODEL_SLUG_ORCHESTRATOR_CARBON: str = "Orchestrator (Carbon)"
MODEL_SLUG_ORCHESTRATOR_NEON: str = "Orchestrator (Neon)"
MODEL_SLUG_GEMINI_4_CARBON_HIGH: str = "gemini-4-carbon-high"
MODEL_SLUG_GEMINI_4_NEON_XHIGH: str = "gemini-4-neon-xhigh"
MODEL_SLUG_GEMINI_4_NEON_HIGH: str = "gemini-4-neon-high"
MODEL_SLUG_GEMINI_HELIUM_LOW: str = "gemini-helium-low"
MODEL_SLUG_GEMINI_HELIUM_MEDIUM: str = "gemini-helium-medium"
MODEL_SLUG_GPT_6_3_ASTRA: str = "gpt-6.3-astra"
MODEL_SLUG_JEV_1_16_0: str = "jev-1.16.0"

CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS: tuple[str, ...] = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
)

BUILTIN_MODEL_ALIASES: dict[str, str] = {
    "orchestrator (carbon)": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator · carbon high": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator-carbon": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator-carbon-high": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator_carbon": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator_carbon_high": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator (neon)": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator · neon high": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator · neon xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator-neon": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator-neon-xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator_neon": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator_neon_xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "gemini neon (xhigh)": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "gemini neon xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "gemini-neon-xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
}

DEFAULT_OPERATIONAL_CAPS: dict[str, int] = {
    "stall_seconds": 300,
    "reservation_ttl_seconds": 120,
    "unbranched_cmd_steps_limit": 25,
    "default_tool_spool_threshold_bytes": 65536,
}

LOCKED_MODEL_TIER_KEYS: tuple[str, ...] = (
    "l0",
    "l1",
    "l2",
    "l3",
    "l3_subagent",
    "worker",
    "subagent",
    "peer_sniper",
    "peer_sniper_effort",
)
LOCKED_MODEL_ALLOWLIST_KEYS: tuple[str, ...] = ("allowed_l0_models", "allowed_child_models")
LOCKED_MODEL_EXTRA_KEYS: tuple[str, ...] = ("aliases",)

FALLBACK_DEFAULTS: dict[str, Any] = {
    "schema_version": "1.0",
    "org_name": "Fractalpus",
    "models": {
        "l0": "gemini-4-neon-xhigh",
        "l1": "gemini-helium-high",
        "l2": "gemini-helium-medium",
        "l3": "gemini-helium-medium",
        "l3_subagent": "gemini-helium-low",
        "worker": "gemini-helium-low",
        "subagent": "gemini-helium-low",
        "peer_sniper": "gpt-6.3-astra",
        "peer_sniper_effort": "high",
        "peer_sniper_enabled": False,
        "allowed_l0_models": [
            "gemini-4-neon-xhigh",
            "Gemini Neon (XHigh)",
            "Orchestrator (Neon)",
            "gemini-4-neon-high",
            "gemini-helium-medium",
        ],
        "allowed_child_models": [
            "gemini-4-neon-medium",
            "gemini-4-neon-low",
            "gemini-helium-high",
            "gemini-helium-medium",
            "gemini-helium-low",
        ],
        "allowed_peer_sniper_models": ["gpt-6.3-astra"],
        "aliases": {},
        "role_overrides": {},
    },
    "banned_models": {
        "mode": "merge",
        "universal_substrings": [],
        "child_only_substrings": [],
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": [],
    },
    "shift_budgets": {
        "yellow_steps": 450,
        "red_steps": 700,
        "yellow_turns": 180,
        "red_turns": 280,
        "yellow_context_pct": 0.55,
        "red_context_pct": 0.70,
        "context_window_tokens": 1_000_000,
        "context_first_when_tokens_present": False,
        "yellow_age_hours": 1.5,
        "red_age_hours": 2.5,
        "yellow_transcript_mb": 1.2,
        "red_transcript_mb": 2.0,
        "pcp_rotation_compactions": 1,
        "red_compactions": 1,
        "max_pcp_chars": 32768,
        "max_single_pin_chars": 1600,
        "max_pins_block_chars": 6400,
        "max_current_chars": 16384,
    },
    "operational_caps": copy.deepcopy(DEFAULT_OPERATIONAL_CAPS),
    "paths": {
        "worktree_root": "",
        "ops_runtime_dir": "",
        "current_state_path": ".ops/CURRENT.md",
        "shifts_dir": "",
    },
    "privacy": {"airgap_mode": False},
    "federated_tablets": {"export_enabled": False},
    "interactive_defaults": {"level": "l0", "role": "coordinator"},
    "github": {
        "repo": "",
        "enforce_issue_binding": True,
        "require_sub_issues_per_wave": True,
        "labels": {
            "status": ["status:ready", "status:in-progress", "status:in-review", "status:blocked"],
            "level": ["level:l0", "level:l1", "level:l2", "level:l3"],
            "priority": ["priority:p0", "priority:p1", "priority:p2"],
            "type": ["type:epic", "type:feature", "type:bug", "type:hygiene"],
        },
        "peer_swarms": [],
    },
    "safety_rails": {
        "forbidden_path_patterns": [
            r"(?:^|[\\/])\.env(?:\.|$)",
            r"""(?:^|[\\/\s'"=])(?:id_rsa|id_ed25519|id_ecdsa|id_dsa)(?=$|[\s'";|&(){}])""",
            r"""(?:^|[\\/\s'"=(])(?!\$)[^\\/\s'"=()$]+\.(?:pem|key|p12|pfx)(?=$|[\s'";|&(){}])""",
            r"""(?:^|[\\/\s'"=])\.aws[\\/]credentials(?=$|[\s'";|&(){}])""",
            r"""(?:^|[\\/\s'"=])(?:application_default_credentials|credentials)\.json(?=$|[\s'";|&(){}])""",
        ],
        "max_staged_blob_mb": 50,
        "block_force_push": True,
        "block_no_verify": True,
        "block_direct_main_push": True,
        "block_rm_rf_worktree": True,
        "block_kill_by_name": True,
    },
    "topology": {
        "fanout_law": {
            "L0": "org_bus:L1",
            "L1": "org_bus:L2",
            "L2": "org_bus:L3",
            "L3": "swarm:subagent",
        },
        "enforce_topology_hook": True,
        "forbid_direct_code_edits_at": ["L0", "L1"],
        "allowed_coordinator_edit_globs": [
            ".ops/**",
            "**/SHIFT_HANDOFF.*",
            "**/deliverable.md",
            "**/DONE.json",
            "**/*_brief.md",
            "**/briefs/**",
            "**/implementation_plan.md",
            "**/walkthrough.md",
            "**/.gemini/antigravity/brain/**",
        ],
        "sniper_max_files": None,
        "max_parallel_l1": None,
        "max_parallel_l2_per_l1": None,
        "max_workers_per_l2": None,
        "max_parallel_l3_per_l2": None,
        "max_subagents_per_l3": None,
        "l2_direct_edit_soft_limit": 0,
        "l2_enforce_mode": "strict",
    },
    "adaptive_topology": {"direct_l1_cos_ops": True},
    "antigravity_project_id": "",
    "planning": {
        "enabled": True,
        "auto_research_before_plan": True,
        "require_issue_plan": False,
        "default_max_l2_per_l1": None,
    },
    "routing": {"mode": "balanced", "allow_fallback": True, "respect_role_overrides": True},
    "chief_of_staff": {
        "enabled": True,
        "role": "chief_of_staff",
        "default_model_tier": "l1",
        "allow_at_levels": ["L0", "L1", "L2", "L3"],
    },
    "supervisor": {
        "enabled": True,
        "stall_seconds": 420,
        "loop_threshold": 3,
        "max_restarts": 10,
        "restart_policy": "one_for_one",
        "auto_escalate_model": True,
    },
    "graveyard": {
        "enabled": True,
        "path": ".ops/graveyard.jsonl",
        "inject_max_scars": 32,
        "inject_max_chars": 16384,
        "require_receipt_verified": True,
    },
    "contract_lock": {"enabled": True, "lockfile": ".ops/contract.sha256"},
    "merge_train": {
        "enabled": True,
        "ast_interface_check": True,
        "default_test_cmd": "python -B -m pytest -q",
    },
    "adaptive_routing": {
        "mode": "active",
        "ledger_path": ".ops/routing_ledger.jsonl",
        "high_risk_threshold": 0.7,
        "min_samples_for_rec": 5,
    },
    "gears": {
        "eco": {"rank": 10},
        "cruise": {"rank": 20},
        "high": {"rank": 30},
        "overdrive": {"rank": 40},
    },
    "gear_state": {
        "auto_transmission": True,
        "default": "cruise",
        "active_gear": "cruise",
        "min_gear": "eco",
        "max_gear": "overdrive",
        "scopes": {},
    },
    "jev": {
        "enabled": True,
        "model": "jev-1.16.0",
        "spool_threshold_bytes": 4096,
        "live_hooks": {
            "tool_output_filter": False,
            "post_tool_use_filter": False,
            "done_audit": False,
            "merge_train_pr_gate": False,
            "pr_risk": False,
            "watch": False,
            "watch_ingest": False,
            "routing_bandit": False,
        },
        "budget": {
            "max_tiles_per_call": 16,
            "max_input_bytes": 131072,
            "timeout_s": 4.0,
            "max_retries": 1,
            "verify_order": True,
        },
        "fail_open": True,
        "allow_shared_cache": False,
    },
    "peer_reviewers": {
        "max_passes_per_pr": 1,
        "auto_leverage_when_enabled": True,
        "codex": {
            "enabled": False,
            "cli": "codex",
            "default_model": "gpt-5.3-codex",
            "effort": "auto",
        },
        "claude_code": {
            "enabled": False,
            "cli": "claude",
            "default_model": "claude-opus-4-6",
            "effort": "auto",
        },
    },
}
