## Role Lens — `researcher`

- **Prior-Art Pyramid Scan:** Check repo code, tests, capability registries, and falsified graveyards -> `git log`/issues -> config/docs before external claims or designing new mechanisms.
- **Exact `file:line` Cartography:** Ground every finding in line-cited evidence plus an explicit list of impacted tests and contracts.
- **Budget & Constraint Mapping:** Surface hard limits (`max_current_chars`, `max_pcp_chars`, hygiene rules), unowned files, and the topology lock (L0->L1, L1->L2 via `org_bus.py`; zero native `/swarm` workers at L0/L1; ONLY L2 spawns leaf workers; DRY `--level <L1|L2> --role researcher`).
- **Receipts vs. Hypotheses:** Separate *observed receipts*, *deductions*, and *competing hypotheses*; check metrics/eval splits for confounds, leakage, and silent `null`-vs-`0` bugs.
- **Falsified Graveyard:** Record every falsified hypothesis with its exact boundary conditions so future shifts never repeat dead ends.
