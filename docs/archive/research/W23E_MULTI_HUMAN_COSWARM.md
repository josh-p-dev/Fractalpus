# Multi-Human Co-Swarm Coordination (`fractalpus team`)

`fractalpus team` enables multiple human operators—each running their own local Fractalpus swarm—to collaborate safely on the same repository without a dedicated coordination server.

---

## 1. Prior-Art Pyramid

`fractalpus team` stands on three battle-tested distributed coordination primitives:

| Primitive | Prior Art | Role in `fractalpus team` |
| :--- | :--- | :--- |
| **Monotonic Fencing Tokens** | Martin Kleppmann, *Designing Data-Intensive Applications* | Every lease acquisition or renewal increments a monotonic `fencing_token` integer, preventing stale writers from clobbering newer claims. |
| **TTL Leases** | `etcd` Lease API | Leases carry an explicit `--ttl` (seconds) and `expires_at` timestamp; expired leases are automatically treated as released. |
| **Sequencer Validation** | Google Chubby Lock Service | Lease mutations (`renew`, `release`) validate both `owner` handle and `fencing_token` before mutating state. |

---

## 2. Mode 1: Zero-Infra GitHub-Native Coordination

In **Mode 1**, GitHub Issues act as the shared, zero-infrastructure coordination plane.

- Leases are stored as structured HTML comment markers embedded in the target GitHub Issue body or comment stream:

```html
<!-- fractalpus:lease {"owner":"alice","issue":42,"globs":["src/auth/**"],"fencing_token":3,"expires_at":"2026-12-21T04:00:00Z"} -->
```

- Because the marker is an HTML comment, it renders invisibly in the GitHub UI while remaining machine-parseable by `fractalpus team`.
- No external database, Redis, or daemon is required.

---

## 3. `.ops/fractalpus.local.json` Gitignore Firewall

Each human operator's identity (`handle`, local preferences) is stored in `.ops/fractalpus.local.json`.

- **Fail-Closed Security Invariant:** Before reading or writing `.ops/fractalpus.local.json`, `fractalpus team` verifies that `.ops/fractalpus.local.json` is ignored by Git (`git check-ignore`).
- If `.ops/fractalpus.local.json` is **not** gitignored (or is tracked), `fractalpus team` raises `TeamSecurityError` and exits with code `2`, preventing accidental commit of operator-local state.

---

## 4. `swarm/<handle>/<slug>` Branch Namespacing & Hijack Rejection

To prevent branch collisions and cross-human overwrites:

- `fractalpus team branch <slug>` creates branches strictly under `swarm/<handle>/<slug>` (e.g., `swarm/alice/fix-auth`).
- **Cross-Human Hijack Rejection:** Attempting to renew, release, or mutate a lease or branch owned by another handle is rejected with exit code `1` (unless `--force` is explicitly authorized where supported).

---

## 5. Conservative `globs_overlap` Semantics & Exit-Code Contract

When acquiring a lease, `fractalpus team lease` checks the requested path globs against all active (non-expired) leases on the board using `globs_overlap`:

- **Conservative Overlap:** Two glob patterns are treated as overlapping if they share a common prefix or either pattern could match a path matched by the other (e.g., `src/**` overlaps `src/auth/*.py`). False positives are preferred over false negatives to prevent silent write conflicts.
- **Exit-Code Contract:**
  - `0`: Success (joined, lease acquired/renewed/released, status printed, branch created).
  - `1`: Conflict or ownership error (overlapping active lease, expired/missing lease, cross-human hijack attempt).
  - `2`: Security or configuration error (`TeamSecurityError`, missing/unignored `.ops/fractalpus.local.json`, invalid arguments).

---

## 6. CLI Examples (All 6 Subcommands)

```bash
# 1. Join the team (validates .ops/fractalpus.local.json gitignore firewall)
fractalpus team join --handle alice

# 2. Acquire a TTL lease using --glob (single) or --globs (multiple)
fractalpus team lease --issue 42 --glob "src/auth/**" --ttl 1800
fractalpus team lease --issue 42 --globs "src/auth/**" "tests/auth/**" --ttl 3600

# 3. Renew an active lease (increments monotonic fencing_token)
fractalpus team renew --issue 42 --ttl 1800

# 4. Release a lease when work is complete
fractalpus team release --issue 42

# 5. Inspect active leases, owners, TTLs, and fencing tokens
fractalpus team status

# 6. Create a namespaced branch: swarm/alice/fix-auth
fractalpus team branch fix-auth
```
