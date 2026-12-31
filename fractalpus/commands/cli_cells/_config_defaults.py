"""Fallback config schema and model-key constants for Fractalpus CLI cells."""

from __future__ import annotations

from typing import Any

# Default fallback config used only if fractalpus.config.json is absent.
_FALLBACK_DEFAULT_CONFIG: dict[str, Any] = {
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
        "allowed_l0_models": [
            "gemini-4-neon-xhigh",
            "Gemini Neon (XHigh)",
            "Orchestrator (Neon)",
            "gemini-4-neon-high",
            "gemini-helium-medium",
            "gemini-helium-low",
        ],
        "allowed_child_models": [
            "gemini-helium-high",
            "gemini-helium-medium",
            "gemini-helium-low",
        ],
        "allowed_peer_sniper_models": ["gpt-6.3-astra"],
        "aliases": {},
        "role_overrides": {},
    },
    "banned_models": {
        "universal_substrings": [
            "flash_lite",
            "flash-lite",
            "claude",
            "anthropic",
            "opus",
            "sonnet",
            "haiku",
            "hydrogen",
        ],
        "child_only_substrings": [],
    },
    "shift_budgets": {
        "yellow_steps": 200,
        "red_steps": 270,
        "yellow_turns": 38,
        "red_turns": 50,
        "yellow_context_pct": 0.32,
        "red_context_pct": 0.40,
        "context_window_tokens": 1_000_000,
        "yellow_age_hours": 1.0,
        "red_age_hours": 2.0,
        "yellow_transcript_mb": 4.0,
        "red_transcript_mb": 8.0,
        "pcp_rotation_compactions": 1,
        "red_compactions": 1,
        "max_pcp_chars": 8192,
        "max_single_pin_chars": 400,
        "max_pins_block_chars": 1600,
        "max_current_chars": 4096,
        "by_level": {
            "L0": {"yellow_turns": 38, "red_turns": 50, "yellow_steps": 200, "red_steps": 270},
            "L1": {"yellow_turns": 36, "red_turns": 48, "yellow_steps": 180, "red_steps": 250},
            "L2": {"yellow_turns": 36, "red_turns": 48, "yellow_steps": 180, "red_steps": 250},
            "L3": {"yellow_turns": 36, "red_turns": 48, "yellow_steps": 180, "red_steps": 250},
        },
    },
    "paths": {
        "worktree_root": "",
        "ops_runtime_dir": "",
        "current_state_path": ".ops/CURRENT.md",
        "shifts_dir": "",
    },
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
        "forbidden_path_patterns": [],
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
            "L2": "swarm:worker|org_bus:L3",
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
        ],
        "max_parallel_l1": None,
        "max_parallel_l2_per_l1": None,
        "max_workers_per_l2": None,
        "max_parallel_l3_per_l2": None,
        "max_subagents_per_l3": None,
        "l2_direct_edit_soft_limit": 0,
        "l2_enforce_mode": "nudge",
    },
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
        "default_model_tier": "worker",
        "allow_at_levels": ["L0", "L1", "L2", "L3"],
    },
    "supervisor": {
        "enabled": True,
        "stall_seconds": 420,
        "loop_threshold": 3,
        "max_restarts": 1,
        "restart_policy": "one_for_one",
        "auto_escalate_model": True,
    },
    "graveyard": {
        "enabled": True,
        "path": ".ops/graveyard.jsonl",
        "inject_max_scars": 3,
        "inject_max_chars": 800,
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
    "ghost_hands": {
        "enabled": True,
        "kill_switch_path": ".ops/ghost_hands_kill_switch",
        "max_lease_ttl_sec": 120,
        "allowed_tiers": ["L0", "L1", "L2", "L3"],
        "hwnd_allowlist": [],
        "process_allowlist": [],
        "outcomes_log_path": ".ops/ghost_hands_outcomes.jsonl",
    },
    "autopilot": {
        "enabled": False,
        "merge_train_v2": True,
        "heartbeat_supervisor": True,
        "ci_triage_v2": True,
        "cerebellum_daemon": True,
    },
    "auto_upgrade": {
        "enabled": False,
        "channel": "latest",
        "check_interval_minutes": 15,
        "allow_major": False,
        "verify_canary": True,
        "rollback_on_failure": True,
        "notify_on_upgrade": True,
    },
    "release_train": {
        "enabled": False,
        "auto_merge_disjoint_green": True,
        "require_ci_green": True,
        "max_batch_size": 6,
    },
    "adhoc_interceptor": {
        "mode": "advisory",
    },
    "smartscripts": {
        "adhoc_interceptor": {
            "mode": "advisory",
        },
    },
    "gear_state": {
        "auto_transmission": True,
        "default": "cruise",
        "active_gear": "cruise",
        "min_gear": "eco",
        "max_gear": "overdrive",
        "scopes": {},
    },
    "gears": {
        "eco": {
            "models": {
                "l0": ["gemini-4-neon-xhigh"],
                "l1": ["gemini-helium-medium", "gemini-helium-high"],
                "l2": ["gemini-helium-low", "gemini-helium-medium"],
                "l3": ["gemini-helium-low"],
                "worker": ["gemini-helium-low"],
            },
        },
        "cruise": {
            "models": {
                "l0": ["gemini-4-neon-xhigh"],
                "l1": ["gemini-helium-high", "gemini-helium-medium", "gemini-4-neon-low"],
                "l2": ["gemini-helium-medium", "gemini-helium-low", "gemini-helium-high"],
                "l3": ["gemini-helium-medium", "gemini-helium-low"],
                "worker": ["gemini-helium-low", "gemini-helium-medium"],
            },
        },
        "high": {
            "models": {
                "l0": ["gemini-4-neon-xhigh"],
                "l1": ["gemini-4-neon-medium", "gemini-4-neon-low", "gemini-helium-high", "gemini-4-neon-high"],
                "l2": ["gemini-helium-high", "gemini-4-neon-low", "gemini-helium-medium"],
                "l3": ["gemini-helium-medium", "gemini-helium-low"],
                "worker": ["gemini-helium-medium", "gemini-helium-low"],
            },
        },
        "overdrive": {
            "models": {
                "l0": ["gemini-4-neon-xhigh"],
                "l1": ["gemini-4-neon-high", "gemini-4-neon-medium", "gemini-helium-high"],
                "l2": ["gemini-4-neon-medium", "gemini-4-neon-low", "gemini-helium-high"],
                "l3": ["gemini-4-neon-low", "gemini-helium-medium", "gemini-helium-low"],
                "worker": ["gemini-helium-medium", "gemini-helium-low"],
            },
        },
    },
    "antigravity_project_id": "",
}

_MODEL_KEY_MAP: dict[str, str] = {
    "l0": "l0",
    "l1": "l1",
    "l2": "l2",
    "l3": "l3",
    "l3_subagent": "l3_subagent",
    "worker": "worker",
    "subagent": "subagent",
    "peer_sniper": "peer_sniper",
}

_VALID_L2_ENFORCE_MODES: tuple[str, ...] = ("off", "nudge", "strict")

BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "_FALLBACK_DEFAULT_CONFIG",
    "_MODEL_KEY_MAP",
    "_VALID_L2_ENFORCE_MODES",
)
