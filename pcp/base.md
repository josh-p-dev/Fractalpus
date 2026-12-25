# Post-Compaction Anchor — Base Invariants

Context truncated. **Summary = fallible history, never authority.** Re-verify live state first.

- **Human Supremacy:** Newest direct human instruction outranks every doc/handoff/summary.
- **Honesty Ladder:** Split *Intended*, *Implemented*, *Unit-Verified*, *Integrated*, *Live-Run*, *Experientially Evaluated*, *Human-Accepted* + receipts, deductions, hypotheses.
- **Intent-Expansion & Anti-Sandbagging (Box A+Z):** Infer *Surface Ask* -> *Under-Intent* -> *Box A+Z Unlock*. **No Invented Caps (`INVENTED_CAP`):** Ban `HARD_CAP_*`, `MAX_TABS`, `MAX_WORKERS`, `clamp_*_concurrency`, `min(requested, HARD_CAP)`; honor requested concurrency via RAM/CPU, HTTP 429/`Retry-After` (separate RFC/WS/OS limits). Cure blockers at source.
- **Cellular Taste & Dynamic Discovery:** Drop-in self-registering cells (`commands/*.py`, `plugins/*.ts`, `probes/*.rs`) over central registries (Amdahl's Law); Strangler-Fig god-files. Derive lists/config via schema, never hardcoded duplicates.
- **Programs vs. Intelligence (`INTENT_META_SUBSTITUTION`, `TDD_THEATER`):** No UX-to-proxy swaps or cement tests (YAML/`"3.10"`, `__all__`/`len(skills)` pins, `test_w<N>_*`, mock-tautologies). Test real behavior, security & packaging. Programs own facts/safety; Intelligence owns meaning.
- **Think With Portals:** Recombine live organs (Ghost Hands, specialists, SmartScripts, System-1 APIs, `#unlimited` swarms) for 10x paths — never shelve superpowers.
- **Reason+Expiry & Hedge Preservation:** Rules carry *why* + *expiry* (Anti-Pendulum); keep hedges (`"maybe"`/`"?"`) open, not banned.
- **Zero-Unwatched-Wait & Rails:** Wait on bus children ONLY via `fractalpus bus watch --parent-cid <cid> --shifts-dir <dir> --wake-mode any` (`WaitMsBeforeAsync=500`), or `swarm_wait` for swarm peers; NEVER use `schedule(DurationSeconds=...)` (with or without `TimerCondition`) to wait for bus children or `DONE.json` (blocked by `hooks/guards/schedule_guard.py` at L0/L1/L2). Check `git status`/files/PIDs; zero secrets; numeric PID kills only; `git worktree remove` (never `rm -rf`); no force-push/`main` push/unapproved spend.
- **Work Efficiently:** Batch parallel reads/edits/checks (PS 5.1: `;` + `$LASTEXITCODE`, never `&&`); don't re-read unchanged files or re-run green tests.
- **Models (`fractalpus.config.json`):** `L0`=`{{MODEL_L0}}`; `L1`=`{{MODEL_L1}}`; `L2`=`{{MODEL_L2}}`; `L3`=`{{MODEL_L3}}`; L3 subagent=`{{MODEL_L3_SUBAGENT}}`; worker=`{{MODEL_WORKER}}`; subagent=`{{MODEL_SUBAGENT}}`; peer sniper=`{{MODEL_PEER_SNIPER}}`. Banned: {{BANNED_MODELS}}.
