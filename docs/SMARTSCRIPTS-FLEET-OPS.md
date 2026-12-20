# Fleet-Ops SmartScripts

Deterministic, SHA-256-sealed, zero-token (`tokens_used == 0`) workflows for Fractalpus fleet operations.

Fleet-Ops SmartScripts compile common multi-step operator workflows into immutable, versioned manifests (`v<N>.manifest.json`) and Python/shell scripts stored in `.ops/smartscripts/`. They execute through `SmartScriptRuntime` with strict input validation, preconditions, postconditions, self-healing (`v1 -> heal -> v2 -> rollback`), and append-only JSONL execution receipts.

---

## 1. Fleet-Ops SmartScript Catalog

All 6 compiled Fleet-Ops SmartScripts are defined in `fractalpus.smartscripts.fleet_ops` (`FLEET_SKILL_IDS`):

| Skill ID | Category | Mutating | Steps | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `merge-closeout` | `git_pr` | Yes | 3 | Validate CI green, squash-merge PR, ff-pull base, comment sub-issues, remove worktree, and retire bus lane. |
| `ci-unblock` | `ci` | Yes | 2 | Inspect failed GH Actions run/check, classify deterministic vs flaky failure, and emit unblock/rerun receipt. |
| `seed-epic-tree` | `board` | Yes | 2 | Create Epic + native Sub-Issues + labels and assert `0` P0 via `fractalpus board audit --json`. |
| `retire-and-prune` | `bus` | Yes | 2 | Verify valid `DONE.json`, recursively retire+archive bus lane, and confirm worktree cleanup. |
| `pre-pr-verify` | `verification` | No | 1 | Run `borax_stub_audit`, `check_public_hygiene`, `org_vitals`, targeted `pytest`, and `git diff --stat` at `$0` tokens. |
| `shift-rotate` | `shift` | Yes | 2 | Validate `SHIFT_HANDOFF.md` & `SHIFT_HANDOFF.json`, rebind active children, confirm new shift card, and retire predecessor. |

### Inputs, Preconditions & Postconditions

Every Fleet-Ops SmartScript requires `repo_root` (`str`, non-empty) as its primary precondition (`repo_root_non_empty`: `inputs.repo_root` is `non_empty`) and supports `dry_run` (`bool`, default `false`).

#### 1. `merge-closeout`
- **Inputs**:
  - `repo_root` (`str`, required)
  - `pr_number` (`int`, default `0`)
  - `base_branch` (`str`, default `"main"`)
  - `worktree_path` (`str`, default `""`)
  - `lane_id` (`str`, default `""`)
  - `sub_issues` (`list`, default `[]`)
  - `ci_status_file` (`str`, default `""`)
  - `dry_run` (`bool`, default `false`)
- **Preconditions**: `inputs.repo_root` non-empty.
- **Postconditions**: `outputs.exit_code == 0` (`merge_exit_zero`).
- **Default Flag Hints**: `--squash-merge -> --squash`, `--ff -> --ff-only`.

#### 2. `ci-unblock`
- **Inputs**:
  - `repo_root` (`str`, required)
  - `run_id` (`str`, default `""`)
  - `log_path` (`str`, default `""`)
  - `dry_run` (`bool`, default `false`)
- **Preconditions**: `inputs.repo_root` non-empty.
- **Postconditions**: `outputs.exit_code == 0` (`ci_unblock_exit_zero`).
- **Default Flag Hints**: `--logs-failed -> --log-failed`.

#### 3. `seed-epic-tree`
- **Inputs**:
  - `repo_root` (`str`, required)
  - `epic_title` (`str`, default `""`)
  - `sub_issue_titles` (`list`, default `[]`)
  - `labels` (`list`, default `[]`)
  - `audit_json_path` (`str`, default `""`)
  - `dry_run` (`bool`, default `false`)
- **Preconditions**: `inputs.repo_root` non-empty.
- **Postconditions**: `outputs.p0_count == 0` (`board_p0_zero`).
- **Default Flag Hints**: `--labels -> --label`.

#### 4. `retire-and-prune`
- **Inputs**:
  - `repo_root` (`str`, required)
  - `lane_id` (`str`, default `""`)
  - `done_json_path` (`str`, default `""`)
  - `worktree_path` (`str`, default `""`)
  - `dry_run` (`bool`, default `false`)
- **Preconditions**: `inputs.repo_root` non-empty.
- **Postconditions**: `outputs.exit_code == 0` (`retire_exit_zero`).
- **Default Flag Hints**: `--arch -> --archive`.

#### 5. `pre-pr-verify`
- **Inputs**:
  - `repo_root` (`str`, required)
  - `skip_pytest` (`bool`, default `false`)
  - `pytest_targets` (`list`, default `[]`)
  - `dry_run` (`bool`, default `false`)
- **Preconditions**: `inputs.repo_root` non-empty.
- **Postconditions**: `outputs.checks_passed == true` (`checks_passed`).
- **Default Flag Hints**: `--fail-p0 -> --fail-on-p0`.

#### 6. `shift-rotate`
- **Inputs**:
  - `repo_root` (`str`, required)
  - `old_shift_id` (`str`, default `""`)
  - `new_shift_id` (`str`, default `""`)
  - `handoff_md_path` (`str`, default `"SHIFT_HANDOFF.md"`)
  - `handoff_json_path` (`str`, default `"SHIFT_HANDOFF.json"`)
  - `dry_run` (`bool`, default `false`)
- **Preconditions**: `inputs.repo_root` non-empty.
- **Postconditions**: `outputs.exit_code == 0` (`shift_rotate_exit_zero`).
- **Default Flag Hints**: `--non-recursive -> --no-recursive`.

---

## 2. CLI Usage

Fleet-Ops SmartScripts can be invoked through either the top-level `fractalpus script` CLI or the `fractalpus.smartscripts fleet` subcommand.

### Top-Level `fractalpus script` CLI

```bash
# List available SmartScripts in .ops/smartscripts
python -I -m fractalpus script list

# Inspect a SmartScript manifest or steps
python -I -m fractalpus script inspect pre-pr-verify

# Run a compiled SmartScript
python -I -m fractalpus script run pre-pr-verify --input repo_root=. --dry-run

# Heal a broken SmartScript selector/step (mints vN+1)
python -I -m fractalpus script heal merge-closeout --flag-hint --squash-merge=--squash

# Rollback a SmartScript to a prior version
python -I -m fractalpus script rollback merge-closeout --version 1

# View execution statistics
python -I -m fractalpus script stats
```

### `fractalpus.smartscripts fleet` CLI

```bash
# List all 6 fleet SmartScripts
python -m fractalpus.smartscripts fleet list --json

# Inspect a specific fleet SmartScript manifest
python -m fractalpus.smartscripts fleet inspect merge-closeout --json

# Materialize all 6 fleet SmartScripts into a store directory
python -m fractalpus.smartscripts fleet materialize --store-dir .ops/smartscripts --json

# Run a fleet SmartScript
python -m fractalpus.smartscripts fleet run pre-pr-verify \
  --input repo_root=. \
  --dry-run \
  --json
```

---

## 3. `--dry-run` and `--sandbox`

- **`--dry-run`**: Passes `dry_run=True` into the SmartScript execution inputs. All mutating `fleet.*` callables (`git`, `gh`, bus retirement, worktree removal, board mutations) record the exact planned actions and return `exit_code: 0` without modifying repository state, branches, or external services.
- **`--sandbox <path>`**: Overrides `repo_root` to point at an isolated sandbox repository or temporary worktree path. This lets you run and verify SmartScripts against a disposable clone or fixture directory without risking the primary workspace.

```bash
python -m fractalpus.smartscripts fleet run merge-closeout \
  --sandbox /path/to/sandbox-repo \
  --dry-run \
  --input pr_number=42 \
  --json
```

---

## 4. System-2 Self-Healing Lifecycle (`v1 -> heal -> v2 -> rollback`)

`SmartScriptRuntime` and `SelfHealingEngine` (`fractalpus.smartscripts.healer`) provide deterministic, zero-token self-healing while preserving immutable SHA-256 seals on every version:

1. **`v1` Execution**: `SmartScriptRuntime` loads `v1.manifest.json`, verifies its SHA-256 integrity, checks preconditions, and executes steps in order.
2. **Failure & `heal`**: If a step fails (e.g., a deprecated CLI flag, transient timeout, or retryable error) and `--auto-heal` (or `SelfHealingEngine`) is enabled:
   - `SelfHealingEngine` evaluates deterministic `RepairStrategy` rules (such as `default_flag_hints`, `--flag-hint OLD=NEW`, or bounded retry/timeout adjustments).
   - It validates the patched step with `validate_step_safety`, re-executes the tail of the workflow, and verifies all postconditions.
3. **`v2` Minting**: Upon successful repair, `mint_patched_version` writes an immutable `v2.manifest.json` (and updated script) without mutating `v1`. Sidecar `health.json` tracks per-version health status.
4. **`rollback`**: If `v2` is later found to be undesirable, `SmartScriptStore.rollback(...)` (or `fractalpus script rollback <skill_id> --version 1`) atomically restores `v1` as the active version.

---

## 5. Zero-Token Replay Receipts (`tokens_used == 0`)

Every execution through `SmartScriptRuntime` appends a `SmartScriptExecutionReceipt` to the JSONL receipt ledger (e.g., `.ops/smartscripts/receipts.jsonl`).

- **System-1 Replay**: Deterministic execution of a compiled SmartScript consumes **0 LLM tokens** (`tokens_used == 0`).
- **Deterministic Self-Healing**: Built-in `RepairStrategy` rules (flag hints, timeout/retry tuning) also execute at **0 LLM tokens** (`repair_tokens_used == 0`).
- **Receipt Fields**: Each receipt records `skill_id`, `version`, `status`, `tokens_used` (`0` for System-1 hits), `step_outputs`, `postcondition_results`, and timestamps, providing an auditable, verifiable `$0`-token execution trail.
