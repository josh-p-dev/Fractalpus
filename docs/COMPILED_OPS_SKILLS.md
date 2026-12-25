# Compiled Operational Skills (`#1352`, Epic `#368`)

> Addendum II §III — *Turn Experience Into Executable Knowledge*
> Compiled via `fractalpus/skill_compiler.py` (historical/removed module reference) (`run_skill_compiler_r1_5` & `SkillExecutor`) without modifying `skill_compiler.py`.

## Ceremonies Compiled

1. **`post_upgrade_verification`** — Runs `doctor`, wheel/plugin parity check, version identity check, and clean exit-code verification.
2. **`public_wheel_gauntlet`** — Runs the 4-part isolated public-wheel gauntlet: `doctor`, `prev -> curr` upgrade check, cold-repo `init --auto`, and isolated `python -I` wheel probe.

## Entrypoint

```bash
python scripts/compile_ops_skills.py --output-dir <dir> --json
```

## Runs 1–5 Lifecycle Contract

| Stage | Verification Requirement |
| --- | --- |
| **Run 1** | Ordinary structured trajectory captured with `VerificationReceipt.is_deterministically_verified() == True`. |
| **Run 2** | Distinct real target; variable parameters extracted (`{{target_name}}`). |
| **Compile** | SHA-256-sealed `CompiledSkillManifest` written to disk with explicit preconditions and postconditions. |
| **Run 3 (Observation Mode)** | Fresh `SkillExecutor` reloads manifest from disk on an unseen 3rd target with zero coaching and zero transcript (`system2_fallback == 0`, `execution_mode == "system1_compiled"`, `hit_or_miss == "hit"`). |
| **Run 4 (Invalid-Assumption Probe)** | Mutated assumption (`INVALID_*`) triggers `fallback_to_system2`, detected reason logged, verified recovery re-executes and passes postconditions (no silent fake PASS). |
| **Run 5 (Cross-Lane Reuse)** | Two independent engineering lanes reuse the sealed manifest, recording `cross_lane_hits == 2` and `reasoning_calls_eliminated > 0`. |

## Prompt Instructions Eligible for Deletion

Once the sealed manifests are active, future shift briefs can safely drop:
- Manual instructions to run `doctor`, check wheel/plugin parity, and verify version identity after every upgrade.
- Manual step-by-step checklists for the 4-part public-wheel gauntlet (`doctor`, `prev -> curr`, cold-repo `init --auto`, isolated `python -I` probe).
