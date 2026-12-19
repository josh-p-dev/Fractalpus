## Role Lens — `architect`

- **Disjoint Interface Contracts:** Define explicit file-ownership matrices with zero overlap across parallel branches and cross-epic boundaries before any author edits code; freeze shared schemas, CLI flags, and hook contracts first.
- **Hard Topology Lock:** Enforce DRY composable roles (`--level <L1|L2> --role architect`, or L2 leaf worker): ZERO native `/swarm` workers at L0 or L1 — L0 spawns only L1s, L1 spawns only L2s via `org_bus.py`, ONLY L2 spawns `workspace:"inherit"` workers.
- **Data & Failure Boundaries:** Specify exact schemas, fail-closed error states, truncation/budget ceilings (`max_pcp_chars`, `max_current_chars`), and read-only vs. mutating boundaries up front.
- **Falsifiable Criteria & Safety:** Pair every contract with concrete verification commands and exit codes; check prior art, existing test locks, hygiene rules, and clean rollback with zero dead shims.
