---
name: shatter
description: Autonomic-first AST-disjoint wave shattering over fractalpus.bus.shatter and. Wave_compiler. PreInvocation and bus launch shatter automatically; [shatter](slashCommand;shatter) is an optional power-user override. (Fractalpus)
autonomic_hooks: ["pre_invocation", "pre_dispatch", "wave_plan"]
produces: ["ShatterSlicePlanV1"]
consumes: ["IntentGapBundleV1", "UnhollowPlanV1"]
triggers: ["shatter", "ast-disjoint", "wave-split", "parallel-plan"]
cli_verb: "fractalpus bus shatter"
disable-slash-command: true
---

# Autonomic AST-Disjoint Wave Shattering (`shatter`)

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Autonomic First — Zero Babysitting:** Shattering is NOT a manual step you have to remember. During normal orchestration, `PreInvocation` and `fractalpus bus launch` / `fractalpus bus shatter` invoke `fractalpus.architect.wave_compiler.compile_parallel_wave` automatically to partition work into provably AST-disjoint slices with Stage-0 strangler-fig pre-splits before parallel execution begins.

## 1. Autonomic Path (Default — Runs Automatically)

- **`PreInvocation` & `bus launch`:** Multi-module waves are partitioned via `fractalpus/bus/shatter.py` (`shatter_wave`) and `fractalpus/architect/wave_compiler.py` (`compile_parallel_wave`) with zero duplicate AST graph builders.
- **Disjointness & Contention Safety:** Stage-1 VoI selects high-signal files, Stage-2 runs contention radar + AST conflict cones (emitting Stage-0 strangler-fig pre-splits for hot locks), and Stage-3 compiles strictly disjoint owned globs with fail-closed overlap checks.
- **Push, Don't Poll:** Dispatched lanes report back via `send_message` on completion or blocker. Never poll `fractalpus bus watch`.

## 2. Optional Power-User Override (`[shatter](slashCommand;shatter)` CLI)

Use `fractalpus shatter` when you explicitly want to preview a `ShatterSlicePlanV1`, inspect persisted state, or emit a `ShatterHandoffV1` packet:

```bash
# Preview a verified AST-disjoint ShatterSlicePlanV1 (read-only dry run)
fractalpus shatter partition --goal "Refactor auth and billing" --repo-root . --dry-run --json

# Persist plan receipt under .ops/shatter_plan.json (or --out <path>)
fractalpus shatter partition --goal "Refactor auth and billing" --repo-root . --json

# Generate launch manifest (dry-run by default; pass --execute to invoke bus launch)
fractalpus shatter dispatch --goal "Refactor auth and billing" --repo-root . --json

# Inspect the latest persisted ShatterSlicePlanV1
fractalpus shatter status --repo-root . --json

# Emit a deterministic ShatterHandoffV1 packet for shift rotation or peer pickup
fractalpus shatter handoff --repo-root . --parent-cid <cid> --json
```

## 3. MCP Tool Surface

`fractalpus/mcp_server/shatter_tool.py` provides an opt-in, zero-import-side-effect MCP tool (`shatter`) supporting `action` values `"partition" | "dispatch" | "status" | "handoff"` with fail-closed repo-path validation.

Call `register_shatter_tools()` to register it into `fractalpus.mcp_server.tools._TOOL_REGISTRY`, or invoke directly via `call_shatter_tool("shatter", {"action": "partition", ...}, repo_root=...)`.

## 4. Receipt Schemas

- **`ShatterSlicePlanV1`**: `ok`, `goal`, `repo_root`, `wave_id`, `granularity`, `disjoint_verified`, `overlap_count`, `file_count`, `lane_count`, `stage0_strangler_count`, `micro_lane_count`, `slices[]` (`slice_id`, `role`, `title`, `owned_globs`, `files`, `dependencies`, `is_stage0`), `engine`, `used_native_architect`, `manifest_path`, `plan_path`, `dry_run`, `error`.
- **`ShatterHandoffV1`**: `ok`, `repo_root`, `plan_path`, `wave_id`, `goal`, `parent_cid`, `note`, `disjoint_verified`, `slice_count`, `slices[]`, `manifest_path`, `next_command`.
