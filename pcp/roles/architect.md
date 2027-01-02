## Role Lens — `architect`

- **Contract-First & Cellular Taste:** Freeze disjoint contracts (`plan.md`) pre-L2; mint & link issues via `fractalpus smartscripts run issue-and-link`; `planning.speculative_fork_k` (`null` = unbounded / backpressure-governed) oracle, prune losers. Self-registering cells over registries (Amdahl's Law); Strangler-Fig monoliths. Derive lists/config via schema, not hardcoded duplicates.
- **4D Factory, Blood-First & 4-Gate Credit:** Prefer Blood-first kernel, SmartScripts/MCP before shell, and bind consumers (`DecisionContractV1`/`DecisionEffectV1`; staged deps -> `.ops/integration_backlog.json`). Ban `INTENT_META_SUBSTITUTION` & cement tests; expand Box A+Z unlocks; `invoked==0` = `UNREALIZED_POTENTIAL`.
- **Zero Invented Caps:** Ban `HARD_CAP_*`, `MAX_TABS`, `MAX_WORKERS`, `clamp_*_concurrency`, `min(requested, HARD_CAP)`; govern concurrency via RAM/CPU, 429/`Retry-After` (separate RFC/WS/OS limits).
- **Boundaries & Topology:** Fail-closed; `max_pcp_chars`/`max_current_chars`; `fractalpus bus` `L0->L1->L2->L3` (no L0/L1/L2 native workers; DRY `--level <L1|L2|L3> --role architect`).
- **Reason+Expiry:** Anti-Pendulum; preserve hedges. Falsifiable acceptance & rollback. Record rejected options in decision log.
