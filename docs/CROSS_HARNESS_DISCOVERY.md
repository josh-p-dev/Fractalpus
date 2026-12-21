# Autonomous Capability Discovery & Cross-Harness Portability

**Introduced in:** `fractalpus v2.1.0` (Issue `#719`)

Fractalpus can automatically inspect the local developer environment, detect which Fractalpus primitives are missing or unconfigured in a repository, and export idempotent cross-harness bridge files so teams using different coding agents share the same org rules and guardrails.

---

## 1. CLI Usage

### Discover environment and primitive gaps

```bash
fractalpus discover [--repo <path>] [--json]
```

Probes installed agent harnesses, toolchains, and repository signals, then prints prioritized primitive recommendations. Pass `--json` for machine-readable output.

### Export or verify cross-harness bridges

```bash
fractalpus discover --export-bridges \
  [--harnesses codex,claude,cursor,generic] \
  [--dry-run] \
  [--check] \
  [--repo <path>] \
  [--json]
```

| Flag | Description |
|------|-------------|
| `--harnesses` | Comma-separated list of target harnesses (`codex`, `claude`, `cursor`, `generic`). Defaults to all supported targets. |
| `--dry-run` | Preview planned bridge writes without modifying files on disk. |
| `--check` | Verify that existing bridge files are present and match the generated managed block without modifying files. |
| `--repo <path>` | Target repository root (defaults to current working directory). |
| `--json` | Emit structured JSON output. |

### Exit Codes

| Code | Meaning |
|------|---------|
| `0` | Success — discovery completed, bridges exported, or all bridges are up to date under `--check`. |
| `2` | Drift or missing bridge file detected under `--check`. |

---

## 2. Environment Probing (`probe_environment`)

`probe_environment` performs read-only discovery across three categories:

- **Agent harnesses:** `antigravity`, `codex`, `claude-code`, `cursor`, `gemini-cli`, `opencode`
- **Toolchains:** `git`, `gh`, `python`, `pytest`, `cargo`, `node`, `npm`, `uv`, `docker`, `rustc`
- **Repository-type signals:** language manifests, test suites, CI workflows, and Fractalpus configuration markers (e.g., `.ops/fractalpus.json`, `AGENTS.md`)

### Security Guarantees

- Never reads `.env` files, credentials, or auth tokens.
- Never emits usernames or absolute home directory paths in output or JSON payloads.
- Performs only safe local presence/version checks without network calls.

---

## 3. Primitive Gap Analysis (`analyze_primitive_gaps`)

`analyze_primitive_gaps` evaluates the probe results and repository state against Fractalpus primitives:

- `oss_shield`
- `symbol_guard`
- `worktree_gc`
- `merge_train`
- `eval_firewall`
- `budget_ledger`
- `polyglot_onboard`
- `cul_visual_qa`
- `cross_harness_bridges`

### Recommendation Schema

Each recommendation object contains:

| Field | Type | Description |
|-------|------|-------------|
| `priority` | `string` | Urgency/ordering tier for adopting the primitive. |
| `primitive` | `string` | Identifier of the Fractalpus primitive. |
| `status` | `string` | Current adoption state in the target repository. |
| `rationale` | `string` | Why this primitive is recommended given the probe signals. |
| `evidence` | `array \| object` | Observed repository or environment signals supporting the recommendation. |
| `recommended_command` | `string` | Next CLI command to enable or verify the primitive. |

---

## 4. Cross-Harness Bridges & Managed-Block Contract

Generated bridge files use an explicit managed-block delimiter pair so Fractalpus can update its own guidance idempotently without overwriting user-authored rules:

```markdown
<!-- FRACTALPUS:BRIDGE:START -->
...generated Fractalpus instructions...
<!-- FRACTALPUS:BRIDGE:END -->
```

### Supported Targets

| Target | File Path | Behavior |
|--------|-----------|----------|
| `codex` | `.codex/instructions.md` | Writes or updates the managed block for Codex. |
| `claude` | `CLAUDE.md` | Updates only the managed block; **preserves all user-written content outside the delimiters**. |
| `cursor` | `.cursor/rules/fractalpus.mdc` | Emits YAML frontmatter followed by the managed block for Cursor rules. |
| `generic` | `AGENTS.md` | Verifies cross-harness `AGENTS.md` portability. |

---

## 5. Public Python API

Import the discovery and bridge functions directly from `fractalpus.public_api`:

```python
from fractalpus.public_api import (
    probe_environment,
    analyze_primitive_gaps,
    export_harness_bridges,
)
```

- `probe_environment(repo_path)` — inspect harnesses, toolchains, and repo-type signals.
- `analyze_primitive_gaps(env_report)` — compute prioritized primitive gap recommendations.
- `export_harness_bridges(repo_path, harnesses=..., dry_run=False, check=False)` — generate, preview, or drift-check cross-harness bridge files.

---

## 6. CI Drift Check Recipe

Add a non-mutating check to CI so bridge files stay synchronized with the repository's Fractalpus configuration:

```yaml
- name: Check Fractalpus cross-harness bridges
  run: fractalpus discover --export-bridges --check
```

The step exits `0` when all configured bridge files are present and up to date, and exits `2` on any drift or missing bridge.
