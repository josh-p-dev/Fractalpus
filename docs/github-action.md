# Fractalpus GitHub Action (`josh-p-dev/Fractalpus@v6`)

The **Fractalpus PR Bot** GitHub Action lets maintainers trigger `@fractalpus review`, `@fractalpus triage`, and `@fractalpus fix` workflows directly from pull request comments or run automated dry-run reviews on `pull_request` events.

It is packaged as a **composite action** using **pure Python 3.10+ standard library** modules — zero extra `pip` dependencies are required.

---

## Quick Start

### 1. Interactive `issue_comment` trigger

Responds to `@fractalpus review | triage | fix` comments on pull requests. All untrusted event fields are passed through `env:` variables — **never** interpolate `${{ github.event.comment.body }}` directly inside a `run:` shell script.

```yaml
name: Fractalpus PR Bot

on:
  issue_comment:
    types: [created]

permissions:
  contents: read
  pull-requests: write

jobs:
  fractalpus-bot:
    if: github.event.issue.pull_request && contains(github.event.comment.body, '@fractalpus')
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - name: Run Fractalpus PR Bot
        id: bot
        uses: josh-p-dev/Fractalpus@v6
        env:
          COMMENT_BODY: ${{ github.event.comment.body }}
          COMMENT_AUTHOR: ${{ github.event.comment.user.login }}
          AUTHOR_ASSOCIATION: ${{ github.event.comment.author_association }}
          PR_NUMBER: ${{ github.event.issue.number }}
        with:
          comment-body: ${{ env.COMMENT_BODY }}
          author: ${{ env.COMMENT_AUTHOR }}
          author-association: ${{ env.AUTHOR_ASSOCIATION }}
          pr-number: ${{ env.PR_NUMBER }}
          allowed-associations: "OWNER,MEMBER,COLLABORATOR"
          dry-run: "true"
          post-comment: "false"
          github-token: ${{ secrets.GITHUB_TOKEN }}
```

To enable posting the formatted Markdown response back to the PR comment thread, explicitly set `dry-run: "false"` and `post-comment: "true"`.

### 2. Automated `pull_request` trigger (dry-run review)

Runs a non-posting review check on pull request updates without relying on comment text.

```yaml
name: Fractalpus Automated PR Review

on:
  pull_request:
    types: [opened, synchronize, reopened]

permissions:
  contents: read

jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - name: Run Fractalpus Review (Dry Run)
        id: bot
        uses: josh-p-dev/Fractalpus@v6
        env:
          PR_AUTHOR: ${{ github.event.pull_request.user.login }}
          PR_AUTHOR_ASSOC: ${{ github.event.pull_request.author_association }}
          PR_NUMBER: ${{ github.event.pull_request.number }}
        with:
          command: "@fractalpus review --dry-run"
          author: ${{ env.PR_AUTHOR }}
          author-association: ${{ env.PR_AUTHOR_ASSOC }}
          pr-number: ${{ env.PR_NUMBER }}
          dry-run: "true"
          post-comment: "false"

      - name: Inspect Outputs
        env:
          BOT_STATUS: ${{ steps.bot.outputs.status }}
          BOT_HYGIENE: ${{ steps.bot.outputs.hygiene-passed }}
        run: |
          echo "status=$BOT_STATUS"
          echo "hygiene-passed=$BOT_HYGIENE"
```

---

## Inputs

All inputs match `action.yml`:

| Input | Default | Description |
| :--- | :--- | :--- |
| `command` | `""` | Explicit command override (e.g., `@fractalpus review`). When set, takes precedence over parsing `comment-body`. |
| `comment-body` | `""` | Raw GitHub comment text to parse for an `@fractalpus` directive. |
| `author` | `""` | GitHub login of the comment or PR author (used for allowlist and anti-bot checks). |
| `author-association` | `""` | GitHub `author_association` value (e.g., `OWNER`, `MEMBER`, `COLLABORATOR`, `NONE`). |
| `pr-number` | `""` | Pull request number associated with the event. |
| `allowed-associations` | `"OWNER,MEMBER,COLLABORATOR"` | Comma-separated allowlist of authorized GitHub author associations. |
| `dry-run` | `"true"` | When `"true"`, skips any external side effects or comment posting. |
| `post-comment` | `"false"` | Explicit opt-in to post/update a PR comment using `github-token` (requires `dry-run: "false"`, `authorized: true`, and `hygiene-passed: true`). |
| `github-token` | `""` | GitHub token passed to the action via environment only (never echoed or logged). |
| `python-version` | `"3.12"` | Python version installed by `actions/setup-python@v5` (3.10+ supported). |
| `working-directory` | `"."` | Repository working directory passed to `fractalpus.github_bot`. |

---

## Outputs

All outputs are mapped from `${{ steps.bot.outputs.<name> }}` and written safely to `GITHUB_OUTPUT` using a unique heredoc delimiter for multiline values:

| Output | Description |
| :--- | :--- |
| `triggered` | `"true"` if a valid `@fractalpus` directive was parsed outside code blocks and without a self-loop marker; otherwise `"false"`. |
| `command` | Parsed command name (`review`, `triage`, or `fix`), or empty if not triggered. |
| `authorized` | `"true"` if the author passed permission and anti-bot checks; otherwise `"false"`. |
| `status` | Outcome status: `ok`, `ignored`, `denied`, `blocked`, `error`, or `posted`. |
| `hygiene-passed` | `"true"` if input comment, scope arguments, and generated output passed Bucket-A hygiene scanning; otherwise `"false"`. |
| `response-markdown` | Deterministic GitHub-Flavored Markdown response ending with the `<!-- fractalpus-bot:v1 -->` marker. |
| `response-json` | Structured JSON representation of the bot result. |

---

## Supported Commands & Flags

Commands are triggered with `@fractalpus <command>` (**case-insensitive**).

| Command | Purpose |
| :--- | :--- |
| `review` | Structured PR review summary and checklist. |
| `triage` | Issue/PR triage summary and classification. |
| `fix` | Scoped fix plan (**privileged command** — strictly gated by association allowlist). |

### Optional Flags

| Flag | Example | Description |
| :--- | :--- | :--- |
| `--scope <path>` / `--scope=<path>` | `@fractalpus review --scope docs/` | Restricts the directive scope to a specific path (also scanned by hygiene checks). |
| `--dry-run` | `@fractalpus fix --dry-run` | Requests dry-run behavior with no comment posting or mutations. |

### Parsing Behavior

- **Case-insensitive:** `@Fractalpus REVIEW`, `@FRACTALPUS Triage`, and `@fractalpus fix` are all recognized.
- **Multi-line friendly:** Prose before and after the directive is allowed; the parser selects the first valid `@fractalpus` directive outside code.
- **Code ignored:** Mentions inside fenced code blocks (`` ```...``` `` or `~~~...~~~`) and inline code (`` `...` ``) are stripped before scanning so quoted examples never accidentally trigger the bot.
- **Self-loop marker ignored:** Any comment containing `<!-- fractalpus-bot:v1 -->` immediately returns `triggered=false` with reason `self_loop_marker`.

---

## Permission Model & Anti-Loop Protection

- **Default allowlist:** `OWNER`, `MEMBER`, and `COLLABORATOR`.
- **Untrusted associations denied:** `NONE`, `FIRST_TIME_CONTRIBUTOR`, `FIRST_TIMER`, and `CONTRIBUTOR` are denied for privileged commands (such as `fix`) and any association not present in `allowed-associations`.
- **Optional actor allowlist:** When `FRACTALPUS_ALLOWED_ACTORS` is configured (non-empty), the author login (case-insensitive) must also match an entry in that list.
- **Bot & self-loop blocking:** Authors marked as `is_bot=True`, logins ending in `[bot]`, `fractalpus-bot`, `github-actions`, and `github-actions[bot]` are blocked automatically. Every formatted bot comment ends with `<!-- fractalpus-bot:v1 -->` to prevent self-triggering loops.
- **Safe denial reasons:** Denial messages return structured explanations without echoing tokens, credentials, or secrets.

---

## Security & Bucket-A Hygiene Guarantees

- **Zero shell interpolation:** In `action.yml`, all inputs are mapped through `env:` (`FRACTALPUS_*` and `GITHUB_TOKEN`) and executed via `python -m fractalpus.github_bot`. Untrusted comment text is never interpolated into shell scripts.
- **Secret & token redaction:** Scans inputs, `--scope` arguments, and generated Markdown outputs for credential patterns (OpenAI, GitHub, fine-grained GitHub PAT, GitLab, Google, Hugging Face, AWS access keys, Slack tokens, and PEM private key headers). Detected values are redacted as `[REDACTED:<rule>]` in sanitized output and never echoed verbatim in findings or denial reasons.
- **Machine-local path blocking:** Flags hardcoded Windows, macOS, and Linux user home paths (while allowing documented placeholders such as `user`, `username`, `runner`, `runneradmin`, and `<...>`).
- **RFC1918 private network detection:** Detects RFC1918 private IPv4 ranges (`10/8`, `172.16/12`, `192.168/16`).
- **Fail-closed hygiene gate:** Any blocking Bucket-A violation sets `hygiene-passed=false`, `status=blocked`, redacts the offending content before emitting outputs, and refuses to post a PR comment.
- **Safe defaults:** `dry-run` defaults to `"true"`, `post-comment` defaults to `"false"`, and `github-token` is never echoed.

---

## Local CLI Usage

Run the handler locally using Python 3.10+ with environment variables (mirrors how `action.yml` invokes the module):

```bash
FRACTALPUS_COMMENT_BODY="@fractalpus review --scope docs/ --dry-run" \
FRACTALPUS_AUTHOR="maintainer" \
FRACTALPUS_AUTHOR_ASSOCIATION="OWNER" \
FRACTALPUS_DRY_RUN="true" \
FRACTALPUS_POST_COMMENT="false" \
python -m fractalpus.github_bot
```

Supported environment variables:

- `GITHUB_EVENT_PATH`
- `FRACTALPUS_COMMENT_BODY`
- `FRACTALPUS_AUTHOR`
- `FRACTALPUS_AUTHOR_ASSOCIATION`
- `FRACTALPUS_PR_NUMBER`
- `GITHUB_REPOSITORY` / `FRACTALPUS_REPO`
- `FRACTALPUS_COMMAND`
- `FRACTALPUS_ALLOWED_ASSOCIATIONS`
- `FRACTALPUS_ALLOWED_ACTORS`
- `FRACTALPUS_DRY_RUN`
- `FRACTALPUS_POST_COMMENT`
- `FRACTALPUS_WORKING_DIRECTORY`
- `GITHUB_OUTPUT` (when set, writes all 7 action outputs using unique heredoc delimiters)

The CLI prints `response-json` to stdout and exits `0` for valid handled outcomes (`ok`, `ignored`, `denied`, `blocked`, `posted`), reserving non-zero exit codes for unexpected runtime errors.
