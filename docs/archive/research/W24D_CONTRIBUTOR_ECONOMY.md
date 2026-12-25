# Mode 2: Zero-Trust Contributor Swarm Economy (`#620` / `#673`)

> **Status:** W24-D Specification  
> **Scope:** Untrusted fork contributions, capability-scoped claim leases, civic reputation, and deterministic AI-slop mitigation gates.

---

## 1. Architecture Overview

Fractalpus Mode 2 enables external contributors and their local agent swarms to claim scoped issues, execute work in isolated branches, and submit pull requests without granting implicit repository trust. Every contribution passes through a **zero-trust, fail-closed pipeline** that binds:

1. **Ticket Discovery (`fractalpus/roadmap_sync.py`, `scripts/gh_board.py`)**  
   Issues labeled `good-first-swarm` are surfaced via `filter_claimable_tickets` and `list_claimable_tickets` with explicit, bounded file globs.
2. **Capability-Scoped Claim Leases (`fractalpus/team_coswarm.py`, `fractalpus/contributor_economy.py`)**  
   Contributors acquire a time-bounded, disjoint fencing lease (`LeaseRecord` + `ClaimPlan`) before editing. Overlapping claims are rejected.
3. **Fork Trust & Slop Gate (`fractalpus/oss_shield.py`, `fractalpus/contributor_economy.py`)**  
   `scan_fork_contribution` and `evaluate_pr_gate` inspect changed paths, diff content, `borax_stub_audit` findings, and execution receipts before a PR enters the maintainer review queue.
4. **Civic Reputation & Audit Ledger (`fractalpus/blackboard_g1.py`, `fractalpus/contributor_economy.py`)**  
   `ContributorLedger` tracks clean merges, strikes, auto-demotions, and appeals, synchronizing idempotent `CivicReputationEvent` records into `PeerReputationLedger` and `StigmergicBlackboard`.

```
  [good-first-swarm issue]
             |
             v
  fractalpus contribute claim <issue_id>
             |  (LeaseRecord + ClaimPlan: allowed_globs, TTL, branch)
             v
  [Contributor Fork / Local Swarm]
             |
             v
  fractalpus contribute gate / verify-pr
             |  +--> oss_shield.scan_fork_contribution()
             |  +--> borax_stub_audit (AI-slop check)
             |  +--> fail-closed glob & tier check
             v
     [GateVerdict: PASS / FAIL]
             |
             +--> PASS: Maintainer review queue -> clean merge -> +reputation
             +--> FAIL: StrikeRecord -> auto-demotion -> appealable audit trail
```

---

## 2. Tiered Security Model (`Tier 0 -> Tier 1 -> Tier 2`)

Contributors progress through three trust tiers enforced by `ContributorLedger.compute_tier()` and `evaluate_pr_gate()`.

| Tier | Label | Promotion Requirements | Default Scope & Privileges |
| :--- | :--- | :--- | :--- |
| **Tier 0** | `untrusted` (`tier_0_untrusted`) | Default for new/unknown handles | Fail-closed to `docs/**`, `tests/**`, and explicit `good-first-swarm` issue globs. |
| **Tier 1** | `verified` (`tier_1_verified`) | `clean_merged_prs >= 2`, `reputation >= 0.70`, `active_strikes == 0` | Expanded scoped source globs; still blocked from CI, hooks, bus, and packaging manifests. |
| **Tier 2** | `trusted` (`tier_2_trusted`) | `clean_merged_prs >= 5`, `reputation >= 0.90`, `total_strikes == 0` | Full contributor swarm privileges; eligible for maintainer sign-off fast-path. |

### Fail-Closed Sensitive Globs

Regardless of issue labels, Tier 0 (and unapproved fork PRs) **fail closed** on sensitive control-plane paths:

- `.github/workflows/**`
- `hooks/**`
- `scripts/org_bus*`
- `pyproject.toml`
- `plugin.json`
- `.ops/**`

Any diff touching these paths without required tier authorization produces a `GateVerdict(passed=False, ...)` with explicit `forbidden_paths` and `reasons`.

### Strike Penalties, Auto-Demotion & Appealable Audit Trail

- **Immediate Strike Penalty (`record_strike`)**: Security violations, forbidden-path mutations, or AI-slop rejections append a `StrikeRecord` (`strike_id`, `reason`, `penalty`, `timestamp`, `pr_id`, `appealable`, `appeal_status`) and reduce contributor reputation.
- **Auto-Demotion**: Any active strike immediately disqualifies `Tier 1` (`active_strikes == 0` required), and any historical strike disqualifies `Tier 2` (`total_strikes == 0` required), automatically demoting the contributor.
- **Appealable Audit Trail (`submit_appeal`)**: Contributors can contest a strike via `submit_appeal(handle, strike_id, reason=...)`, marking `appeal_pending=True` and recording an auditable state transition in `ContributorProfile.history` and `CivicReputationEvent` logs.

---

## 3. Prior-Art Pyramid

Mode 2 synthesizes four established security and distributed-systems foundations:

1. **GitHub Fork Trust Boundaries & SLSA Build Levels**  
   Untrusted forks must never mutate CI workflows, git hooks, org-bus scripts, or packaging manifests (`pull_request_target` hardening). Tier 0 enforces strict path allowlists before any automated execution.
2. **Capability-Based Security & Kleppmann Fencing Leases** *(Dennis & Van Horn, 1966; Kleppmann, 2016)*  
   Reuses `fractalpus/team_coswarm.py` (`LeaseRecord`, `globs_overlap`, `InMemoryLeaseStore`, `GitHubLeaseStore`) so every claim is a time-bounded, non-overlapping capability token rather than ambient authority.
3. **EigenTrust & Peer-Prediction Civic Reputation** *(Kamvar et al., 2003)*  
   Reuses `PeerReputationLedger` in `fractalpus/blackboard_g1.py` with bounded civic reputation (`[0.05, 2.0]` ledger range; normalized `[0.0, 1.0]` contributor score) and idempotent `CivicReputationEvent` attestation entries.
4. **Open-Source AI-Slop Mitigation Gates**  
   Combines deterministic `oss_shield` path/diff scanning, `borax_stub_audit` stub/slop detection, and execution receipt verification (`ExecutionReceipt`) prior to maintainer review.

---

## 4. UX Walkthrough & CLI Examples

All Mode 2 workflows are exposed through `fractalpus contribute`.

### Claim an Issue

```bash
# Standard subcommand
fractalpus contribute claim 620 --handle octocat --globs "docs/**,tests/**" --ttl 3600 --json

# First-class shortcut
fractalpus contribute --claim 620 --handle octocat
```

### Check Claim & Lease Status

```bash
fractalpus contribute status --issue 620 --handle octocat --json
```

### Run Pre-PR Gate (Shield + Borax + Tier Check)

```bash
fractalpus contribute gate --handle octocat --diff-files docs/guide.md tests/test_guide.py --json

# Skip Borax stub audit if running an isolated path-only check
fractalpus contribute gate --contributor octocat --diff-files docs/guide.md --no-borax
```

### Verify PR Submission

```bash
fractalpus contribute verify-pr --handle octocat --diff-files docs/guide.md --json
```

### Inspect Contributor Reputation & Tier

```bash
fractalpus contribute reputation --handle octocat --json
```

---

### Live CLI Dogfood Receipts

Verified end-to-end against `scripts/fractalpus_cli.py contribute`:

- `fractalpus contribute --help` -> exits `0`, exposes `claim`, `status`, `verify-pr`, `reputation`, `gate` and `--claim` shortcut.
- `fractalpus contribute claim 620 --handle octocat --globs "docs/**,tests/**" --ttl 3600 --json` -> `ok: true`, `tier: 0`, `branch: "swarm/octocat/issue-620"`, `fencing_token: 1`.
- `fractalpus contribute gate --handle octocat --diff-files docs/W24D_CONTRIBUTOR_ECONOMY.md --no-borax --json` -> `ok: true`, `passed: true`, `tier: 0`, `risk_verdict: "ALLOW"`.
- `fractalpus contribute gate --handle octocat --diff-files .github/workflows/ci.yml --no-borax --json` -> `ok: false`, `passed: false`, `forbidden_paths: [".github/workflows/ci.yml"]` (`REVIEW_REQUIRED`, `SP-001`).
- `fractalpus contribute reputation --handle octocat --json` -> `ok: true`, `tier: 0`, `reputation: 0.5`, `clean_merged_prs: 0`.

---

## 5. Public Hygiene Guarantee

This specification and all Mode 2 contributor-economy artifacts contain:

- **Zero local filesystem paths**
- **Zero machine-local usernames**
- **Zero secrets or credentials**

Verified against `scripts/check_public_hygiene.py`.
