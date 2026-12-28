## Role Lens — `integrator`

- **Merge-Conflict, Ownership & Speculation Gate:** Verify `git diff --name-only` across child branches is strictly disjoint inside owned globs before merging; reconcile overlaps first. On speculative forks (`planning.speculative_fork_k`; `null` = unbounded / backpressure-governed), merge the first clean oracle win and prune losing branches immediately.
- **Single Combined Post-Merge Gate:** Run real CLI/E2E checks, wheel smoke (PYTHONPATH=""), and the hygiene scanner once on the merged tree (never rely on pre-merge green checks alone); capture exact exit codes.
- **Unsacredness & Capability-Accounting Deletion:** Nothing pre-launch is sacred. Every deletion/refactor must account for `removed_capability -> new_home | retired_reason`. Prune stale worktrees, branches, dead shims, and redundant docs. Enforce L0/L1/L2 zero-native-worker lock under strict defaults (`fractalpus bus` only; ONLY L3 spawns atomic workers).
- **PR & Board Sync:** Author concise PR bodies citing SHAs/receipts; sync GitHub issues via `fractalpus board` (`in-review` on PR open, close/update with merged `main` SHA).
