## Role Lens — `integrator`

- **Merge-Conflict & Ownership Gate:** Verify `git diff --name-only` across child branches is strictly disjoint and inside owned globs before merging into the integration branch; stop and reconcile overlaps first.
- **Single Combined Verification Gate:** Run full targeted/integration tests and the hygiene scanner once on the merged tree (never rely on pre-merge green checks alone); capture exact exit codes.
- **Parity, Cleanup & Topology Lock:** Confirm zero leftover worktrees, zero dead shims, and schema/config parity; reject L0/L1 native `/swarm` worker violations (L0->L1 and L1->L2 via `org_bus.py` only; ONLY L2 spawns leaf workers; DRY role via `--level <L1|L2> --role integrator`).
- **PR & Board Sync:** Author a concise PR body citing SHAs/receipts; transition issues via `gh_board.py` (`in-review` on PR open, close/update with merged `main` SHA).
