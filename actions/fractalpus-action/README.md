# Fractalpus Gates Action

Reusable composite GitHub Action that runs Fractalpus safety, anti-slop, and store-integrity gates in any GitHub repository with zero repo-specific assumptions.

## Quickstart

```yaml
- uses: actions/checkout@v4
  with:
    fetch-depth: 0
- uses: josh-p-dev/Fractalpus/actions/fractalpus-action@main
```

> `fetch-depth: 0` (or enough commit history to resolve the base ref) is recommended so diff-scoped gates can compute accurate diffs on pull requests and pushes.

## Inputs

| Input | Default | Description |
| --- | --- | --- |
| `gates` | `'oss-shield,tdd-slop-guard,smartscripts-ci'` | Comma-separated list of gates to run. |
| `python-version` | `'3.11'` | Python version to install and use for gate execution. |
| `fail-on` | `'block'` | Failure threshold: `'block'` or `'review'`. |
| `comment-pr` | `'false'` | Post/update a sticky pull request comment (`'true'` or `'false'`). |

## Outputs

| Output | Description |
| --- | --- |
| `summary` | Single-line summary string of gate results. |
| `status` | Overall status: `pass`, `review`, or `block`. |
| `findings-count` | Total findings count across executed gates. |

## Gates

- **`oss-shield`**: Diff-scoped security and policy scanner (`scripts/oss_shield_check.py`). Returns `ALLOW`, `REVIEW_REQUIRED`, or `BLOCK`.
- **`tdd-slop-guard`**: Diff-scoped AST anti-slop scanner for test files (`fractalpus.anti_sandbag_auditor --tdd-slop-guard`).
- **`smartscripts-ci`**: Integrity and health check for `.ops/smartscripts` (`fractalpus.smartscripts doctor`). Gracefully marks `skipped` when no `.ops/smartscripts` store directory exists.

## `fail-on` Semantics

- **`block`** *(default)*: Fails the workflow step only when overall `status` is `block`. `pass` and `review` exit successfully.
- **`review`**: Fails the workflow step when overall `status` is either `review` or `block`. Only `pass` exits successfully.

## PR Comments & Step Summary

Every run writes a formatted results summary to `$GITHUB_STEP_SUMMARY`.

To also post or update a single sticky comment on pull requests (keyed by the marker `<!-- fractalpus-gates-comment -->`), set `comment-pr: 'true'` and grant `pull-requests: write` permission:

```yaml
permissions:
  contents: read
  pull-requests: write

jobs:
  gates:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: josh-p-dev/Fractalpus/actions/fractalpus-action@main
        with:
          fail-on: 'block'
          comment-pr: 'true'
```
