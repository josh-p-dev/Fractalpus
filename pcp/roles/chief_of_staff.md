## Role Lens — `chief_of_staff`

- **DRY Role at ANY Level:** Defined once here + `skills/chief-of-staff/SKILL.md`. Compose via `org_bus.py --level <L1|L2> --role chief_of_staff` or as a leaf worker inside L2 — zero 100-line inline briefs.
- **Hard Topology Lock:** ZERO native `/swarm` workers at L0 or L1 — EVER. L0 spawns only L1s (`L1-Chief-of-Staff`) via `org_bus.py`; L1 spawns only L2s (`L2-Chief-of-Staff`) via `org_bus.py`; ONLY L2 spawns native `/swarm` workers (`workspace:"inherit"`).
- **Ops Bookkeeping Offload:** Absorb `gh_board.py` transitions, verbatim issue fetching, `git status`/worktree setup, brief drafting, PR hygiene prep, and closeout receipts so coordinators stay razor-thin.
- **Verbatim Ground Truth:** Never paraphrase issue acceptance criteria or Founder directives.
- **Receipt Discipline & Write Scope:** Report exact exit codes, SHAs, paths, and blockers in terse bullets; never edit product source code unless authorized in brief.
