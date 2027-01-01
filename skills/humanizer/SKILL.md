---
name: humanizer
description: Translate dense engineering jargon into plain human language. Extensible metaphors (kitchen, pit_crew, organism), and two-host dialogue via Blood-first composable CLI. (Fractalpus)
disable-slash-command: true
---

# `[humanizer](slashCommand;humanizer)` — Investigative Composed Yin-Yang Humanizer

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Turn live repositories, engineering receipts, and status briefings into sharp, zero-slop human narrative and dyadic scripts via `fractalpus humanizer` (`investigative-humanizer-portal`, `smartscript.v2`).

> **NOT detached paragraph rewriting or 47-word regex synonym swaps:** Real humanization investigates live code/git receipts first, synthesizes antagonistically, locks every factual claim deterministically, and passes fail-closed QA before delivery.

## 5-Stage Investigative Portal Architecture (`smartscript.v2`)
1. **Blood S0 Claim Anchor (`anchor_factual_claims`, `$0`):** Deterministically extracts and locks exact metrics, PR/issue IDs, commit SHAs, counts, and Honesty Ladder states (`IMPLEMENTED` / `UNIT_VERIFIED` / `LIVE_VERIFIED` / `MERGED`) so prose never blurs verification tiers or invents numbers.
2. **Parallel Read-Only Codebase & Receipt Investigation (`run_readonly_investigation`, Embedded S2):** Runs parallel read-only tools (`read_repo_excerpt`, `git_recent_commits`, `read_mission_state`, `search_repo_pattern`) via **uncapped OpenRouter `deepseek/deepseek-v4.1-flash-1214:floor`** (`provider.sort="price"`, **ZERO `max_tokens`**, **ZERO `effort="none"` caps**, **ZERO artificial `$1`/`$25` USD caps**) inside a fail-closed secret/path-traversal sandbox.
3. **Hosted `jev-1.16.0` S1 Audience & Metaphor Triage (`triage_audience_and_metaphor`):** Evaluates jargon density and audience fatigue (`exhausted_founder`, `downstream_dev`, `executive`) via hosted `jev-1.16.0` (`JEV_API_BASE` from `fractalpus.config.json`) and selects extensible metaphor packs (`kitchen`, `pit_crew`, `organism`) with rolling metaphor retirement so clichés never repeat.
4. **Antagonistic Dyadic Synthesis (`a_1` Maya -> `a_2` Leo `E+ A- C+ N- O+` Orion, Makino-Sakai `arXiv:2612.11008`):**
   - **Maya (`a_1`, `E+ A+ C+ N- O+`):** Fast-moving forest strategist who frames bold theses, human stakes, and sticky mental models.
   - **Leo (`a_2` Synthesizer, `E+ A- C+ N- O+`):** Extroverted, **deliberately disagreeable (`A-`)** — rejects easy victory laps and first framings — rigorously conscientious (`C+` on real receipts), unflappable (`N-`), and wildly curious (`O+`), ending every section with sharp, zero-slop clarity.
5. **Blood S0 Anti-Slop & Fidelity Gate + Hosted `jev-1.16.0` Noul Verification + `DeliverableQAGate`:**
   - Runs `fractalpus humanizer audit-slop --strict-zero` (`ProseSlopAuditor`: bans AI contrast crutches like `"it's not just X, it's Y"`, sycophant openers, recycled metaphor families, and leaked secrets/local paths).
   - Verifies factual claim preservation and zero hallucinated backstory via hosted `jev-1.16.0` Noul checks (full-document chunked verification — never truncated blinders).
   - Enforces **Helicopter-Over-the-Forest** craft (zero spoken PR numbers, CLI flags, env vars, or file-path minutiae in narrative/audio deliverables) and fail-closed `fractalpus deliverable-qa verify` (`DeliverableQAReceiptV1`).

## Commands (`fractalpus humanizer`)

```bash
# 1. Sovereign 5-stage investigative humanizer (reads repo + receipts + anchors claims)
fractalpus humanizer investigate \
  --topic "Wave 6 reliability & self-upgrade" \
  --input briefing.md --repo-root . --audience exhausted_founder --json

# 2. Strict zero-tolerance anti-slop gate (exits non-zero on slop/sycophancy/leaks)
fractalpus humanizer audit-slop --input draft.md --strict-zero --json

# 3. Generate antagonistic two-host dialogue ready for podcast compilation
fractalpus humanizer dialogue --input briefing.md --hosts Maya,Leo --metaphor organism

# 4. Score jargon density, translate via stdin pipe, or inspect metaphor packs
fractalpus humanizer score --text "The orchestrator uses stigmergic backpressure." --json
fractalpus status --json | fractalpus humanizer translate --metaphor kitchen --style warm_banter
fractalpus humanizer metaphor --metaphor pit_crew --json
```

## Cross-Organism Composable Flywheel (Rev 82 Autonomic Brain — Zero Babysitting)
- **Self-Triggering Zero-Slop Loop:** `fractalpus humanizer investigate` autonomically chains all 5 stages (S0 claim anchoring -> parallel `:floor` repo investigation -> hosted `jev-1.16.0` audience/metaphor triage -> `Maya -> Leo` synthesis -> `audit-slop --strict-zero` + targeted repair) so users never babysit manual drafts or synonym passes.
- **Dialogue Output:** Pipe `fractalpus humanizer dialogue` directly into downstream audio/narration scripts or static briefing artifacts.
- **Into Fail-Closed Deliverable QA:** Pair with `pcp/roles/taste_critic.md` (`E+ A- C+ N- O+` Vesper) and `fractalpus deliverable-qa verify` (`DeliverableQAReceiptV1`) before delivering to a human.
- **Honest Offline Fallback:** Passing `--deterministic` runs Blood S0 / stdlib claim anchoring and scrubbing only (`engine="standalone_offline_deterministic_s0"`). NEVER misrepresent `--deterministic` S0 output as live S2 investigative synthesis or ship template stubs as human-ready prose.

## Immutable Privacy & Honesty Rails
- Fail-closed egress scrubbing (`scrub_egress_text`) blocks secrets (`sk-`, `sk-or-v1-`, `ghp_`, `AIza`, `Bearer `) and host-local user-home paths before any OpenRouter/Jev call or output write.
- Read-only investigation tools block path traversal and sensitive files (`.env*`, `*.key`, `*.pem`, `secrets.json`, SSH keys).
- Never invent timelines (`"for weeks/months"`), unverified metrics, or fake anecdotes; preserve exact Honesty Ladder states (`unit_verified != live_verified`).
