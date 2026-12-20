# Fractalpus Architecture

Fractalpus is a local-first organizational operating system for multi-agent engineering. It separates durable repo-level governance from runtime harnesses so teams can scale from a single focused shift to a coordinated swarm with deterministic gates, mutable model gearing, and replayable computer-use automation.

For the motivation and design principles behind this model, see [ORIGIN_AND_PHILOSOPHY.md](ORIGIN_AND_PHILOSOPHY.md).

![Fractalpus Topology](../assets/fractal-topology-animated.svg)

---

## 1. Strict 4-Tier Org Topology & Mutable Gearing

Fractalpus enforces a strict four-tier command hierarchy with atomic execution leaves:

```text
L0 (Portfolio Strategy)
  -> L1 (Domain Lead)
    -> L2 (Feature Coordinator)
      -> L3 (Scoped Shift Executor)
        -> Atomic Subagents (Disjoint File Authors / Verifiers)
```

- **Disjoint ownership:** Parallel authors never share a file; each slice owns a non-overlapping path set and lands through small, reviewed PRs.
- **Shift-relay continuity:** Long-running work rotates across bounded shifts rather than drifting inside a single bloated context window.

![Shift Relay](../assets/shift-relay-animated.svg)

### Mutable Model Gearing

Model routing is decoupled from role definitions and stored in user-level config (`~/.config/fractalpus/config.json`) with optional repo-level overrides. Teams shift tiers dynamically across four gears—`eco`, `cruise`, `high`, and `overdrive`—matching model cost and reasoning depth to the task at hand without rewriting prompts or org topology.

![Model Gearing Engine](../assets/model-gearing-engine-animated.svg)

- **Gear switching & policy:** [GEAR_SHIFTING.md](GEAR_SHIFTING.md)
- **CLI surface & inspection:** [wave11_cli.md](wave11_cli.md)

---

## 2. Cross-Harness Triad

Fractalpus coordinates up to three complementary runtimes inside one governed workflow:

1. **Gemini 4 Swarm (Primary Orchestration & Execution):** Runs the `L0 -> L1 -> L2 -> L3` hierarchy, parallel disjoint workers, and board-based coordination.
2. **GPT-6.3 Astra `xhigh` Peer Sniper (Optional):** Isolated challenger invoked for forensic audits, diff reviews, and adversarial cross-checks against proposed changes.
3. **Jev-1.16.0 System-1 Hot-Loop (Optional):** Low-latency local/sidecar gatekeeper for fast classification, guardrails, and watch loops before expensive reasoning tiers engage.

![Cross-Harness Triad](../assets/cross-harness-triad-animated.svg)

- **Hot-loop architecture:** [JEV_HOT_LOOP.md](JEV_HOT_LOOP.md)
- **System-1 gates:** [JEV_SYSTEM1_GATES.md](JEV_SYSTEM1_GATES.md)
- **Watch loop operations:** [jev_watch.md](jev_watch.md)
- **Behavioral cross-checks:** [behavioral_crosscheck.md](behavioral_crosscheck.md)

---

## 3. Rust `fractalpus-cul` Computer Use Layer & `O v1` NDJSON Replay Lab

For GUI and desktop automation, Fractalpus provides `fractalpus-cul`, a Rust-based Computer Use Layer built around deterministic observation and replay.

- **Structured action & observation stream:** Sessions record and consume `O v1` NDJSON event logs so runs can be inspected, diffed, and replayed deterministically offline.
- **Replay Lab:** Separates policy evaluation from live OS side effects, allowing regressions in perception, action selection, or timing to be caught before touching production environments.

![fractalpus-cul Computer Use Layer](../assets/fractalpus-cul-animated.svg)

- **Crate & usage guide:** [cul/README.md](cul/README.md)

---

## 4. Self-Hosting RSI Flywheel & Held-Out Verification

Fractalpus improves its own operating procedures through a closed-loop Recursive Self-Improvement (RSI) flywheel:

1. **Observe:** Capture execution friction, gate failures, and shift handoff artifacts.
2. **Diagnose:** Separate structural workflow defects from model capability gaps.
3. **Patch:** Propose targeted, reversible changes with explicit rationale and expiry.
4. **Verify (Held-Out):** Validate patches against held-out checks and mutation gates rather than trusting self-reported success.

![RSI Flywheel](../assets/rsi-flywheel-animated.svg)

- **Mutation gate:** [MUTATION_GATE.md](MUTATION_GATE.md)
- **Transfer & verification results:** [RSI_WAVE11_TRANSFER.md](RSI_WAVE11_TRANSFER.md)
