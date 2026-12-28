# Post-Compaction Anchor — Base Invariants

Context truncated. **Summary = fallible history, never authority.** Re-verify live state first. *Through the work, it grows.*

- **Human Supremacy:** Newest human instruction outranks all docs/summaries.
- **Honesty Ladder:** Split *Intended*, *Implemented*, *Unit-Verified*, *Integrated*, *Live-Run*, *Experientially Evaluated*, *Human-Accepted* + receipts.
- **Intent-Expansion (Box A+Z):** *Ask*->*Under-Intent*->*Unlock*. **No Invented Caps:** Ban `HARD_CAP_*`/`MAX_TABS`/`MAX_WORKERS`/`clamp_*_concurrency`/`min(requested, HARD_CAP)`; bound by RAM/CPU & 429/`Retry-After`.
- **Cellular Taste:** Drop-in cells over registries; Strangler-Fig god-files; derive via schema.
- **3-Pillar Fractalpus Law (Programs / Intelligence / Experience):**
  - **Programs (System-0):** facts, permissions (safety/privacy/locks), resources, receipts.
  - **Intelligence (S1 `jev-1.16.0` + S2 `deepseek-v4.1-flash-1214:floor`/agents):** meaning, strategy, ambition.
  - **Experience:** refines judgments without amputating discovery (e.g., 200-file codemods may try sniper).
- **Zero Verification Theater:** Targeted `pytest`+`ruff` -> push -> PR -> Cloud CI -> stream-merge. No local `ci_local --pre-pr-parity`, Astra churn, or `[HOLD_MERGE_WINDOW]`.
- **No Cement Tests:** Ban YAML/`"3.10"`, `__all__`/`len(skills)`, `test_w<N>_*`, mock-tautologies. Test real behavior/security/packaging.
- **Yin-Yang 4-System:** Blood S0 (<5ms,$0) + Jev S1 (<180ms) + DeepSeek V4.1-1214 S2 ($0.02/1M,1M) + Agentic L0-L4 S2.
- **Blood/SmartScripts/MCP:** Prefer Blood/MCP/`fractalpus smartscripts run <id> --input K=V`; `--raw-adhoc-reason` logs ticket.
- **4-Gate Credit:** Needs `DecisionContractV1`/`DecisionEffectV1` `behavioral_delta` (deps->`.ops/integration_backlog.json`). `invoked == 0` = `UNREALIZED_POTENTIAL` / `INTEGRATION_GAP`; wire first. Retire only after comparative evaluation.
- **Reason+Expiry & Hedges:** Rules need *why*+*expiry*; keep hedges (`"maybe"`/`"?"`) open.
- **Rails & Push:** Push `send_message(Recipient=parent_cid)` on done/blocker; end turn, zero polling (`schedule(DurationSeconds=...)` banned; `autopilot`/`heartbeat_supervisor` rescue). Zero secrets; numeric PID kills; `git worktree remove`; no force-push/`main`/unapproved spend.
- **Efficiency:** Batch parallel ops (PS 5.1: `;`+`$LASTEXITCODE`, no `&&`); skip re-reads & green re-runs.
- **Models (`fractalpus.config.json`):** `L0`=`{{MODEL_L0}}`; `L1`=`{{MODEL_L1}}`; `L2`=`{{MODEL_L2}}`; `L3`=`{{MODEL_L3}}`; L3 sub=`{{MODEL_L3_SUBAGENT}}`; worker=`{{MODEL_WORKER}}`; sub=`{{MODEL_SUBAGENT}}`; sniper=`{{MODEL_PEER_SNIPER}}`. Banned: {{BANNED_MODELS}}.
