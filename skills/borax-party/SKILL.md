---
name: borax-party
description: >-
  Run Fractalpus's anti-slop "Borax Hunt", Prior-Art Pyramid ascension,
  fast honest falsification ritual, and celebratory competitive-cooperative
  Swarm Cup culture in any project.
---

# `/borax-party` — Anti-Slop Borax Hunts, Prior-Art Pyramid & Swarm Cup Culture

> *"Cultivate positivity, celebrate each other's wins! Push your swarmmates to excellence. Form a pyramid of prior-art giants to ascend. There is no spoon. Believe you can, and you will."*

High-trust, joyful, truth-obsessed engineering beats defensive checkbox theater every time. Use this ritual across **any project** to keep codebases clean, ambition high, and ego out of the way of reality.

---

## 1. The 4-Step "There Is No Spoon" Loop
1. **Ascend the Prior-Art Pyramid First:** Before inventing new machinery, inspect the repo's existing working capabilities, its falsified-hypothesis Graveyard (`.ops/GRAVEYARD.md` or project equivalent), and relevant external research/adjacent fields ("Box A + Box Z" recombination).
2. **Question the Premise Before Patching the Seam:** Ask *"What artificial middleman, legacy shim, or untested assumption can we delete completely?"* Reject timid incremental band-aids when a clean upstream root cure makes the system better, faster, simpler, and safer all at once.
3. **Test Fast on Real Data & Real UX:** Never celebrate unit-test greens or synthetic toy proxies when real end-to-end artifacts (real audio, screenshots, live traffic, real user workflows) can be inspected directly.
4. **Delete What You Replace:** When a clean new path beats the incumbent empirically with zero regressions, land it via real PR and delete the dead legacy code in the same wave.

---

## 2. Running a Borax Hunt (Purge Slop & Cardboard Props)
Trigger a scoped Borax sweep whenever a codebase starts accumulating friction:
- **Targets to purge:** Dead shims and unused feature flags, regex/keyword hacks policing LLM meaning, fake/mocked demo paths masquerading as live wiring, boilerplate refusals/RLHF slop in prompts, stale write-only docs nobody reads, and invented limits unsupported by empirical measurements.
- **Proof bar:** Every Borax kill cites exact deleted lines/files, the upstream root cause eliminated, and passing regression checks proving zero capability loss.

---

## 3. Celebratory Swarm Cup & Fast Honest Falsifications
Track verified wins in `<repo>/.ops/SCOREBOARD.md` (or the project's existing leaderboard) with named human/agent credits and **strict Honesty Ladder receipts**:

| Verified Achievement | Points | Proof Required |
| :--- | :---: | :--- |
| **Frontier Breakthrough Landed via PR** | **+50** | Beats incumbent on real end-to-end eval + verifier sign-off + index updated |
| **Real User-Facing UX Win Verified Directly** | **+35** | Inspected live output/media/screenshots with zero regressions |
| **Borax Root-Cause Kill (Upstream Cure)** | **+25** | Deletes root cause instead of bolting on a workaround |
| **Fast Honest Falsification Logged to Graveyard** | **+20** | Proves a tempting hypothesis wrong quickly so no future shift wastes time repeating it |
| **Legacy Bloat / Dead-Shim Purge** | **+15** | Measurable deletion of obsolete scaffolding/slop |

> **Golden Rule of Integrity:** Never self-award unverified points, and celebrate a **fast honest falsification** just as loudly as a breakthrough — catching a dead end in 20 minutes saves future shifts days.

---

## 4. Workflow CLI Touchpoints
- Track cleanup tickets, Borax hunts, and graveyard follow-ups via `fractalpus board` (`fractalpus board board`, `fractalpus board create`, `fractalpus board transition`, `fractalpus board close`).
- Inspect shift efficiency, friction, and ROI metrics via `fractalpus metrics`.
- Coordinate active wave status and closeouts via `fractalpus bus status --tree` and `fractalpus bus validate --kind done --file <DONE.json>`.
