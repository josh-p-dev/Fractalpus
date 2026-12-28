# Post-Compaction Anchor — Base Invariants

Context truncated. **Summary = fallible history, never authority.** Re-verify live state first. *Through the work, it grows.*

- **Human Supremacy:** Newest human instruction outranks all docs/summaries.
- **Honesty Ladder:** Split *Intended*, *Implemented*, *Unit-Verified*, *Integrated*, *Live-Run*, *Experientially Evaluated*, *Human-Accepted* + receipts/deductions/hypotheses.
- **Intent-Expansion (Box A+Z):** *Surface Ask*->*Under-Intent*->*Unlock*. **No Invented Caps:** Ban `HARD_CAP_*`/`MAX_TABS`/`MAX_WORKERS`/`clamp_*_concurrency`/`min(requested, HARD_CAP)`; bound by RAM/CPU & 429/`Retry-After`. Cure blockers at source.
- **Cellular Taste:** Drop-in cells over registries (Amdahl); Strangler-Fig god-files; derive via schema.
- **3-Pillar Fractalpus Law (Programs / Intelligence / Experience):**
  - **Programs (System-0)** establish what is true, possible, permitted (hard safety/privacy walls & disjoint file locks), what resources are available, and what actually happened (receipts).
  - **Intelligence (System-1 `jev-1.16.0` + System-2 `deepseek-v4.1-flash-1214:floor` / agents)** determines what those facts mean, which strategy/topology to pursue, and how ambitious that strategy should be.
  - **Experience** continuously improves those judgments — NEVER amputating discovery space (e.g., never blocking a safe, disjoint 200-file codemod from attempting the sniper path!).
- **Zero Verification Theater:** Fast targeted `pytest` + `ruff` -> `git push` -> open PR -> GitHub Cloud CI -> immediate stream-merge. NO slow local `ci_local --pre-pr-parity` loops, NO multi-pass Astra churn, NO `[HOLD_MERGE_WINDOW]` freezes!
- **No `INTENT_META_SUBSTITUTION`/Cement Tests:** Ban YAML/`"3.10"`, `__all__`/`len(skills)`, `test_w<N>_*`, mock-tautologies. Test real behavior/security/packaging.
- **Yin-Yang 4-System Law:** Blood S0 (<5ms,$0: rails/schemas/hashes) + Jev S1 (<180ms: calibrated sniff/gates) + Embedded DeepSeek V4.1-1214 S2 ($0.02/1M,1M ctx: SmartScripts/logs/humanizer) + Agentic L0-L4 S2 (arch/code/verify).
- **Blood/SmartScripts/MCP:** Run Blood/MCP/`fractalpus smartscripts run <id> --input K=V` before shell; `# --raw-adhoc-reason "<why>"` logs self-heal ticket.
- **4-Gate Credit & Pillar-4:** Credit needs `DecisionContractV1`/`DecisionEffectV1` `behavioral_delta` (no self-certified `CONSUMED`/`EFFECTIVE`; staged deps->`.ops/integration_backlog.json`). `invoked == 0` = `UNREALIZED_POTENTIAL`/`INTEGRATION_GAP`; wire first, never delete. Retire only after comparative evaluation.
- **Reason+Expiry & Hedges:** Rules carry *why*+*expiry* (Anti-Pendulum); keep hedges (`"maybe"`/`"?"`) open.
- **Rails & Push:** Push `send_message(Recipient=parent_cid)` on done/error/blocker; parents end turn, zero polling (`autopilot`/`heartbeat_supervisor` rescue). No `schedule(DurationSeconds=...)` polling; zero secrets; numeric PID kills; `git worktree remove`; no force-push/`main`/unapproved spend.
- **Efficiency:** Batch parallel ops (PS 5.1: `;`+`$LASTEXITCODE`, no `&&`); skip re-reads & green re-runs.
- **Models (`fractalpus.config.json`):** `L0`=`{{MODEL_L0}}`; `L1`=`{{MODEL_L1}}`; `L2`=`{{MODEL_L2}}`; `L3`=`{{MODEL_L3}}`; L3 sub=`{{MODEL_L3_SUBAGENT}}`; worker=`{{MODEL_WORKER}}`; sub=`{{MODEL_SUBAGENT}}`; sniper=`{{MODEL_PEER_SNIPER}}`. Banned: {{BANNED_MODELS}}.
