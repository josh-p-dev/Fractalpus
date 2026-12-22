# W23A Autonomous Release Train

## 1. Overview & Zero-Main-Mutex Release Train Architecture

The W23A Autonomous Release Train decouples release stabilization, artifact attestation, cold-environment verification, and publishing from active development on `main`.

Instead of acquiring a global freeze ("main mutex") across contributors while cutting a release, every release executes inside an isolated `release/vX.Y.Z` branch and dedicated Git worktree:

- **Zero `main` Freeze:** Feature merges continue uninterrupted on `main` while a release branch completes versioning, build, canary, and publication gates.
- **Deterministic State Machine:** Every transition is tracked through a finite state machine (FSM) that fails closed on any verification or integrity error.
- **Fail-Closed Provenance:** Release artifacts are hashed and attested before publication, and re-verified before GitHub Release upload proceeds.
- **Forensic Rollback Receipts:** Any gate failure transitions the release to `ROLLED_BACK` and emits a structured `release_rollback_receipt.json` capturing the exact failure stage and context.

---

## 2. Prior-Art Pyramid

The W23A release pipeline builds on five established supply-chain and release-engineering foundations:

1. **SLSA Provenance v1.0** — Emits an `in-toto` Statement v1 provenance manifest containing `buildDefinition` and `runDetails` so downstream consumers can audit how, where, and from which commit an artifact was produced.
2. **Chromium / ChromeOS Decoupled Release Branches** — Cuts dedicated `release/vX.Y.Z` branches to isolate stabilization and release gating from trunk development, eliminating `main` branch freezes.
3. **TUF / Sigstore-Style SHA-256 Artifact Manifests** — Generates a canonical `SHA256SUMS.txt` digest file covering every distributable artifact so integrity can be verified offline and in CI.
4. **Reproducible Builds** — Performs deterministic artifact hashing and re-hash verification immediately prior to publishing to catch unintended mutation or build drift.
5. **Cold Isolated-Venv Canary** — Installs the built wheel with `--no-deps` into a freshly created virtual environment from an empty working directory to prove zero hidden runtime dependencies or ambient-path assumptions.

---

## 3. FSM State Diagram

```mermaid
stateDiagram-v2
    [*] --> INIT
    INIT --> BRANCH_CUT : Validate version & repo state
    BRANCH_CUT --> VERSION_BUMP : Isolated release/vX.Y.Z worktree ready
    VERSION_BUMP --> BUILD_AND_ATTEST : Version metadata updated
    BUILD_AND_ATTEST --> COLD_CANARY : Wheel, sdist, SHA256SUMS & SLSA provenance generated
    COLD_CANARY --> TAG_AND_PUBLISH : --no-deps install & doctor gate passed
    TAG_AND_PUBLISH --> DONE : Re-hash verified, tag & GitHub Release published
    DONE --> [*]

    INIT --> ROLLED_BACK : Validation failure
    BRANCH_CUT --> ROLLED_BACK : Worktree / branch conflict
    VERSION_BUMP --> ROLLED_BACK : Version bump failure
    BUILD_AND_ATTEST --> ROLLED_BACK : Build or provenance error
    COLD_CANARY --> ROLLED_BACK : Canary or doctor gate failure
    TAG_AND_PUBLISH --> ROLLED_BACK : Re-hash mismatch or publish failure
    ROLLED_BACK --> [*] : Write release_rollback_receipt.json
```

---

## 4. CLI Usage Examples

All release train subcommands support `--dry-run` (default safe preview), `--execute` (perform side effects), and `--json` (machine-readable output). Use `--draft-notes` to generate draft release notes.

### Standalone Dry-Run Plan (Zero Git / GitHub Mutation)

```bash
# Emit a compact, deterministic JSON merge-order and gate plan without mutating state
python -m fractalpus.release_train --version 1.12.0 --dry-run --json
```

### Run the Full Autonomous Release Train

```bash
# Preview the full release pipeline without mutating branches or publishing
fractalpus train release --dry-run --json

# Execute the full release train with draft release notes
fractalpus train release --execute --draft-notes --json
```

### Individual Stage Commands

```bash
# Cut an isolated release/vX.Y.Z branch and worktree
fractalpus train release-cut --dry-run
fractalpus train release-cut --execute --json

# Build artifacts, generate SHA256SUMS + SLSA provenance, and run cold canary verification
fractalpus train release-verify --dry-run
fractalpus train release-verify --execute --json

# Re-verify digests and publish the GitHub Release
fractalpus train release-publish --dry-run --draft-notes
fractalpus train release-publish --execute --draft-notes --json
```

---

## 5. CI Integration (`.github/workflows/release.yml`)

The release workflow preserves existing packaging and runtime gates while adding deterministic manifest and provenance attestation:

- **Preserved Gates:**
  - `Inspect zero-dependency wheel and sdist` — Verifies packaging metadata and enforces zero unintended runtime dependencies.
  - `Live isolated-venv wheel install & doctor gate` — Performs the cold isolated-venv `--no-deps` installation check and executes the CLI doctor smoke gate.
- **Added Attestation Step:**
  - `Generate and verify SHA256SUMS and SLSA provenance manifest` — Generates:
    - `dist/SHA256SUMS.txt` (SHA-256 digests for all distributable artifacts)
    - `dist/fractalpus-${VERSION}-provenance.json` (SLSA Provenance v1.0 `in-toto` Statement v1 manifest)
  - Performs **fail-closed re-hash verification** against `dist/SHA256SUMS.txt` before allowing the `Publish GitHub Release` step to upload `dist/*`.

---

## 6. Fail-Closed Rollback Receipts (`release_rollback_receipt.json`)

Whenever any FSM state fails to satisfy its exit condition, the release train halts immediately, transitions to `ROLLED_BACK`, and writes `release_rollback_receipt.json`. No tag or partial release artifact is published.

### Rollback Triggers

- Dirty repository state or invalid semantic version target during `INIT`.
- Branch or worktree creation conflict during `BRANCH_CUT`.
- Version metadata mismatch or update error during `VERSION_BUMP`.
- Build failure, missing artifact, or provenance generation error during `BUILD_AND_ATTEST`.
- Cold isolated-venv `--no-deps` installation failure or doctor gate error during `COLD_CANARY`.
- SHA-256 re-hash mismatch, tagging failure, or upload error during `TAG_AND_PUBLISH`.

### Captured Fields for Forensics

| Field | Description |
| :--- | :--- |
| `version` | Target release version (e.g., `vX.Y.Z`). |
| `branch` | Isolated release branch name (`release/vX.Y.Z`). |
| `failed_state` | FSM state in which the failure occurred. |
| `reason` | Human-readable failure summary. |
| `timestamp_utc` | ISO-8601 UTC timestamp of the rollback event. |
| `commit_sha` | Commit SHA associated with the failed release attempt. |
| `artifacts_verified` | Boolean indicating whether artifact hashing succeeded prior to failure. |
| `canary_passed` | Boolean indicating whether the cold isolated-venv canary passed. |
| `remediation_hint` | Suggested next step for operator or automated recovery. |

---

## 7. Honesty Ladder Receipts Table

| Component | Honesty Ladder Status | Notes |
| :--- | :--- | :--- |
| Architecture Documentation (`docs/W23A_AUTONOMOUS_RELEASE_TRAIN.md`) | **Implemented & Verified** | Complete specification with Prior-Art Pyramid, FSM diagram, CLI usage, CI gates, and rollback receipt schema. |
| CI Workflow Attestation (`.github/workflows/release.yml`) | **Implemented & Verified** | Preserves existing packaging/canary gates and adds SHA-256 + SLSA provenance generation with fail-closed re-hash check (tracked in sibling lane). |
| Release Train Unit Tests | **Implemented & Verified** | Covers FSM transitions, `--dry-run` / `--execute` / `--json` contracts, and rollback receipt emission (tracked in sibling lane). |
| End-to-End L1 Integration (`L2-A` + `L2-B`) | **Pending Integration** | Waiting on final L1 merge combining `L2-A` and `L2-B` release train lanes. |
| Live Release Publication (`vX.Y.Z`) | **Pending Integration** | Not yet executed against a live tag until L1 integration merges and passes CI. |

---

## 8. Release Train Status CLI (`scripts/release_train.py`)

`scripts/release_train.py` is a pure-stdlib, read-only status and readiness inspector built alongside `fractalpus/release_train.py` without duplicating FSM logic.

### CLI Flags

| Flag | Description |
| :--- | :--- |
| `--json` | Emit machine-readable JSON output. |
| `--repo-root` | Path to the repository root to inspect. |
| `--base-ref` | Base Git ref to compare against for unreleased changes. |
| `--latest-tag` | Override the latest release tag used as the baseline. |
| `--target-version` | Target release version to evaluate and report across readiness and summary output. |
| `--wheel-dir` | Directory containing built wheel artifacts to hash for artifact identity checks. |
| `--public-wheel-sha256` | Expected public wheel SHA-256 digest to compare against wheels in `--wheel-dir`. |
| `--output` | Atomically write the JSON report to a file path (stdout still emits JSON when `--json` is set, or the text summary otherwise). |

### Output Sections

- `oldest_verified_fix_missing` — Identifies the oldest verified fix commit not yet included in the latest release tag.
- `unreleased_user_facing_age` — Reports the age of the oldest unreleased user-facing change relative to the baseline tag.
- `readiness_and_blockers` — Summarizes release readiness status (`verdict`: `ready` | `blocked`) and any active blockers preventing a cut.
- `artifact_identity` — Captures identifying metadata for the target release artifact and baseline commit, including `wheel` identity and digest matching when wheel flags are supplied.

### Example Command

```bash
python scripts/release_train.py --json
```
