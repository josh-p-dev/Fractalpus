# Prior-Art & Graveyard Auto-Consult (`scripts/prior_art_consult.py`)

A deterministic, stdlib-only, zero-network-required helper (issue #1242) that scans local `.ops/graveyard.jsonl` scars and optionally queries GitHub issues and PRs via the `gh` CLI. Missing files, corrupt JSONL lines, and `gh` failures degrade gracefully with entries in `warnings`.

## CLI Flags

| Flag | Default | Description |
| --- | --- | --- |
| `--keywords` | `[]` | Keyword(s) to search for (case-insensitive; comma-separated or repeatable). |
| `--repo-root` | `.` | Repository root directory. |
| `--graveyard-path` | `<repo-root>/.ops/graveyard.jsonl` | Override path to `graveyard.jsonl`. |
| `--include-gh` | `false` | Also query GitHub issues and PRs via the `gh` CLI. |
| `--limit` | `50` | Maximum items fetched per GitHub list call. |
| `--max-matches` | `20` | Maximum matches returned per source (`graveyard`, `issues`, `prs`). |
| `--json` | `true` | Emit sorted, indented JSON output to stdout (enabled by default). |

## Usage Examples

Local graveyard-only scan (no network):

```bash
python scripts/prior_art_consult.py --keywords "worktree,lock" --repo-root .
```

Scan including GitHub issues and PRs:

```bash
python scripts/prior_art_consult.py --keywords "prior-art" --keywords "graveyard" --include-gh --limit 30 --max-matches 10
```

## JSON Output Shape

```json
{
  "keywords": ["graveyard", "prior-art"],
  "matches": {
    "graveyard": [
      {
        "line": 12,
        "matched_keywords": ["graveyard"],
        "id": "scar-012",
        "signature": "...",
        "hypothesis": "...",
        "hypothesis_tested": "...",
        "falsified_by": "...",
        "do_instead": "...",
        "trust_tier": "...",
        "files_touched": ["..."],
        "tags": ["..."]
      }
    ],
    "issues": [
      {
        "number": 1242,
        "title": "...",
        "state": "OPEN",
        "url": "https://github.com/...",
        "matched_keywords": ["prior-art"],
        "labels": ["..."]
      }
    ],
    "prs": [
      {
        "number": 1243,
        "title": "...",
        "state": "OPEN",
        "url": "https://github.com/...",
        "matched_keywords": ["prior-art"]
      }
    ]
  },
  "warnings": []
}
```

- `keywords`: normalized, lowercased, deduplicated, sorted list.
- `matches.graveyard`: sorted by descending match count, then line number (optional scar fields are omitted when empty).
- `matches.issues` / `matches.prs`: sorted by descending match count, then item number (`labels` is included on issues when non-empty).
- `warnings`: non-fatal issues such as corrupt JSONL lines, unreadable files, or `gh` CLI errors.

## Python API

For programmatic use and zero-network unit tests, import `consult_prior_art` and inject a custom `gh_runner(args, *, timeout=..., cwd=...) -> tuple[int, str, str]`:

```python
from scripts.prior_art_consult import consult_prior_art

def fake_gh(args, *, timeout=30, cwd=None):
    return (0, "[]", "")

report = consult_prior_art(
    ["prior-art", "graveyard"],
    repo_root=".",
    graveyard_path=".ops/graveyard.jsonl",
    include_gh=True,
    limit=50,
    max_matches=20,
    gh_runner=fake_gh,
)
```

Passing a non-`None` `gh_runner` runs the GitHub search path against that callable even if `include_gh=False`.
