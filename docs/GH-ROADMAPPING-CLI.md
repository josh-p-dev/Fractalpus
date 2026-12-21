# GitHub Roadmapping CLI Reference (`fractalpus board`)

This reference covers the `fractalpus board` roadmapping subcommands for managing GitHub milestones, syncing GitHub Projects v2, exporting deterministic Markdown/Mermaid roadmaps, and creating issues safely from Windows PowerShell 5.1.

All examples below use **Windows PowerShell 5.1** syntax:
- Use single-quoted strings (`'...'`) for literals containing `$` tokens (for example `'$0.00'` or `'$F$-gate'`).
- Use `;` instead of `&&` when chaining commands.
- Use `--title-file` and `--body-file` for multiline content or complex text containing `$` or quotes.

---

## 1. `milestone list`

List milestones for a repository.

```text
fractalpus board milestone list [--repo owner/name] [--state open|closed|all] [--json]
```

**PowerShell 5.1 example:**

```powershell
fractalpus board milestone list --repo owner/name --state open
fractalpus board milestone list --repo owner/name --state all --json
```

---

## 2. `milestone create`

Create a new milestone with an inline title or a file-backed title/description.

```text
fractalpus board milestone create [--repo owner/name] (--title TITLE | --title-file PATH) [--description DESC | --body-file PATH] [--due-on ISO8601] [--json]
```

**PowerShell 5.1 examples:**

```powershell
# Single-quoted inline values preserve literal '$' tokens
fractalpus board milestone create --repo owner/name --title 'Phase 1: $0.00 Budget Gate' --description 'Track $F$-gate deliverables' --due-on '2026-12-31T23:59:59Z'

# File-backed values for multiline descriptions or complex text
Set-Content -Path '.\title.txt' -Value 'Phase 2: $F$-gate Rollout' -Encoding utf8
Set-Content -Path '.\body.md' -Value 'Acceptance target: $0.00 regressions.' -Encoding utf8
fractalpus board milestone create --repo owner/name --title-file '.\title.txt' --body-file '.\body.md' --json
```

---

## 3. `milestone close`

Close an existing milestone by number or exact title.

```text
fractalpus board milestone close [--repo owner/name] (--number N | --title TITLE) [--json]
```

**PowerShell 5.1 examples:**

```powershell
fractalpus board milestone close --repo owner/name --number 4
fractalpus board milestone close --repo owner/name --title 'Phase 1: $0.00 Budget Gate' --json
```

---

## 4. `milestone assign`

Assign an issue to a milestone by milestone number or exact title.

```text
fractalpus board milestone assign [--repo owner/name] --issue M (--number N | --title TITLE) [--json]
```

**PowerShell 5.1 examples:**

```powershell
fractalpus board milestone assign --repo owner/name --issue 42 --number 4
fractalpus board milestone assign --repo owner/name --issue 42 --title 'Phase 1: $0.00 Budget Gate' --json
```

---

## 5. `project-sync`

Synchronize repository issues and milestones with a GitHub Projects v2 board.

```text
fractalpus board project-sync [--repo owner/name] --project-number N [--owner OWNER] [--dry-run] [--json]
```

- **`--dry-run` preview behavior:** Computes and prints the planned additions, field updates, and status changes without mutating the remote GitHub Project. Always run `--dry-run` first when targeting a new project or after changing milestone labels.
- **Required OAuth scope:** Reading and updating GitHub Projects v2 requires the `project` OAuth scope on your `gh` session. If the scope is missing, refresh authentication before retrying:

```powershell
gh auth refresh -s project; fractalpus board project-sync --repo owner/name --project-number 7 --owner owner --dry-run
```

**PowerShell 5.1 example:**

```powershell
# Preview first, then apply if clean
fractalpus board project-sync --repo owner/name --project-number 7 --owner owner --dry-run --json
fractalpus board project-sync --repo owner/name --project-number 7 --owner owner --json
```

---

## 6. `roadmap-export`

Export a deterministic roadmap document containing a Mermaid `flowchart LR` dependency/timeline diagram and a milestone progress table.

```text
fractalpus board roadmap-export [--repo owner/name] [--out docs/ROADMAP.md] [--check] [--json]
```

- **Deterministic output:** Generates stable Markdown with a Mermaid `flowchart LR` block and a milestone progress table sorted deterministically so repeated runs on unchanged board state produce byte-identical output.
- **CI drift-gating (`--check`):** Compares the freshly rendered roadmap against the file at `--out` (default: `docs/ROADMAP.md`) without modifying it. If the committed file has drifted from live board state, the command exits non-zero so CI can block stale roadmaps.

**PowerShell 5.1 examples:**

```powershell
# Write or update the roadmap file
fractalpus board roadmap-export --repo owner/name --out 'docs/ROADMAP.md'

# CI drift check (non-zero exit code on mismatch)
fractalpus board roadmap-export --repo owner/name --out 'docs/ROADMAP.md' --check --json
```

---

## 7. `fractalpus board create` (`--title-file` / `--body-file`)

`fractalpus board create` accepts `--title-file` and `--body-file` to read the issue title and body directly from UTF-8 files, preserving literal `$` tokens and multiline Markdown formatting without shell escaping issues.

**PowerShell 5.1 example:**

```powershell
Set-Content -Path '.\issue-title.txt' -Value 'Enforce $0.00 cost cap on $F$-gate' -Encoding utf8
@'
## Summary
Keep baseline spend at `$0.00` while verifying the `$F$-gate` checks.

## Verification
- Run the roadmap drift check with `--check`.
'@ | Set-Content -Path '.\issue-body.md' -Encoding utf8

fractalpus board create --repo owner/name --title-file '.\issue-title.txt' --body-file '.\issue-body.md'
```

---

## Quick Troubleshooting / PowerShell 5.1 Safety

In **Windows PowerShell 5.1**, double-quoted strings (`"..."`) perform variable interpolation on any `$name` token. Undefined variables silently expand to an empty string:

- `"$F$-gate"` silently becomes `"$-gate"` or `"-gate"`.
- `"$0.00"` can be corrupted or trigger unintended expansion depending on surrounding syntax.
- `&&` is a syntax error in PowerShell 5.1; use `;` (and inspect `$LASTEXITCODE` when gating subsequent steps).

**Safe practices:**
1. Wrap inline arguments containing `$` in **single quotes** (`'...'`), which disable variable expansion.
2. For multiline bodies or titles with mixed quotes and `$` tokens, write UTF-8 files and pass **`--title-file`** / **`--body-file`**.
3. If `project-sync` fails with a missing scope error, run `gh auth refresh -s project` and retry with `--dry-run`.
4. If `roadmap-export --check` fails in CI, re-run `fractalpus board roadmap-export --repo owner/name --out 'docs/ROADMAP.md'` and commit the updated file.
