# Strategic Continuity — Mega-Epic Cold-Start & Compaction Contract

This document defines the mechanical contract that keeps long-running Fractalpus campaigns anchored to open GitHub Mega-Epics across cold starts and context-window compactions.

## 1. Root Cause of Strategic Starvation

Multi-shift campaigns (`l0_shift7..l0_shift15`) naturally drift away from open Mega-Epics toward short-horizon tactical fixes. Three structural forces drive this drift:

- **Recency bias:** Each new shift inherits the latest handoff and tactical failures, pushing multi-week strategic goals out of working memory.
- **Board truncation:** `hooks/session_start.py` clamps `.ops/CURRENT.md` at `MAX_CURRENT_CHARS = 4096`. When tactical shift notes grow past 4,096 characters, trailing strategic context is silently dropped on cold start.
- **Compaction drift:** Context-window resets compress prior turns into checkpoints. Without a mechanical strategic anchor injected during compaction recovery, subsequent turns lose visibility into open Mega-Epics and whether they are actively advancing.

The fix is a small, cache-backed portfolio surface shared by `hooks/session_start.py` and `hooks/pcp_recovery_hook.py` that operates outside the `CURRENT.md` clamp and fails open on offline or missing-state conditions.

## 2. Shared Portfolio Cache Schema

Both hooks interoperate strictly through `<ws_root>/.ops/mega_epics_cache.json` using schema `mega_epic_portfolio.v1`:

```json
{
  "schema": "mega_epic_portfolio.v1",
  "fetched_at": "2026-12-20T07:45:00Z",
  "repo": "josh-p-dev/Fractalpus",
  "mega_epics": [
    {
      "number": 317,
      "title": "Mega-Epic D: Strategic Continuity & RSI",
      "updatedAt": "2026-12-20T07:36:00Z",
      "labels": ["type:mega-epic", "maturity:implemented"],
      "maturity": "IMPLEMENTED",
      "active_children": 1
    }
  ]
}
```

### Field & Normalization Rules

- **Timestamp parsing:** Tolerates ISO-8601 `fetched_at` timestamps with either trailing `Z` or explicit `+00:00` offset, as well as an optional numeric `fetched_at_epoch` field when present.
- **Maturity resolution:** Uses explicit `item["maturity"]` if it is a non-empty string (uppercased). Otherwise infers the stage from a `maturity:*` label (for example, `maturity:implemented` -> `IMPLEMENTED`), supporting either a list of strings or a list of label objects containing a `"name"` key (as returned by `gh issue list --json labels`). Defaults to `PROPOSED` when omitted.
- **Starvation semantics:** An open Mega-Epic is flagged as starved only when:
  - `active_children` is explicitly integer `0` (`type(active_children) is int and active_children == 0` — never `None` and never `False`), **or**
  - `"status:starved"` appears in its normalized labels.
  - Fresh `gh issue list` fetches do not include `active_children`; it is omitted or set to `None` so newly fetched Mega-Epics are not falsely flagged as starved.
- **Atomic writes:** Cache refreshes write JSON to a temporary file inside `.ops/` and swap it into place with `os.replace` onto `.ops/mega_epics_cache.json`. Readers therefore never observe a partially written file.

## 3. Cold-Start Hook (`hooks/session_start.py`)

On session start, `hooks/session_start.py` loads and optionally refreshes the portfolio cache under strict bounds:

1. **External cold Day-1 repo guard:** Resolves `github.repo` via `config_loader.resolve_github_repo(cfg=cfg)`. When empty (`""`) or unconfigured, all portfolio fetching and injection are silently skipped with zero false alarms.
2. **Bounded cache refresh:**
   - Reads `<ws_root>/.ops/mega_epics_cache.json` (tolerates missing or corrupt JSON).
   - If the cache is missing or `cache_age_sec > 1800` (30 minutes), attempts a bounded refresh (`timeout <= 2.5s`) via lazy `gh_board.run_gh(...)`:
     ```text
     gh issue list --repo <repo> --label type:mega-epic --state open --limit 200 --json number,title,updatedAt,labels
     ```
   - On exit code `0` with a valid JSON list, writes the normalized `mega_epic_portfolio.v1` payload atomically to `.ops/mega_epics_cache.json`, setting `"truncated": true` if `len(items) >= 200`.
   - On error, timeout, missing `gh`, or invalid JSON, fails open and falls back to the existing cached snapshot without crashing.
3. **Injection outside `MAX_CURRENT_CHARS = 4096`:**
   - Emits the `[STRATEGIC PORTFOLIO — OPEN MEGA-EPICS]` digest **outside** the `4096`-character `.ops/CURRENT.md` clamp so oversized or stale boards can never truncate strategic context.
   - Strictly caps the digest length at `<= 1200` characters, even with many open Mega-Epics or long titles.
   - For each open Mega-Epic, renders `#number`, concise title, maturity stage, and starvation status.
   - When open Mega-Epics exist, appends the 7-stage Maturity Ladder reminder:
     `PROPOSED -> IMPLEMENTED -> UNIT_VERIFIED -> INTEGRATION_VERIFIED -> LIVE_VERIFIED -> ADOPTED -> MEASURED_BENEFIT`
4. **Starvation alarms (`[STARVATION ALARM]`):**
   - Emitted when any open Mega-Epic has `active_children == 0` or `"status:starved"` in its labels.
   - Emitted when `cache_age_sec > 3600` (60 minutes), including the exact token `PORTFOLIO_CACHE_STALE`.

## 4. Compaction Recovery Hook (`hooks/pcp_recovery_hook.py`)

After a context-window `CHECKPOINT` event, `hooks/pcp_recovery_hook.py` keeps strategic intent pinned right next to the operational recovery state:

- Reads `<ws_root>/.ops/mega_epics_cache.json` (`mega_epic_portfolio.v1`), rejecting the cache if `cache["repo"]` is non-empty and does not match the workspace's configured `github.repo`.
- Normalizes `labels` entries whether stored as strings or GitHub JSON objects (`{"name": "..."}`) before evaluating maturity and `status:starved`.
- Injects a compact `[STRATEGIC PORTFOLIO ANCHOR]` block strictly capped at `<= 800` characters while preserving the `## Dynamic Mid-Shift Pins (Highest-Priority Breadcrumbs)` tail when trimming to fit `max_pcp_chars`.
- Fails open on missing, unreadable, or corrupt JSON so portfolio state issues never block compaction recovery.

## 5. 7-Stage Maturity Ladder

Mega-Epics advance strictly along the 7-stage honesty ladder:

```text
PROPOSED -> IMPLEMENTED -> UNIT_VERIFIED -> INTEGRATION_VERIFIED -> LIVE_VERIFIED -> ADOPTED -> MEASURED_BENEFIT
```

| Stage | Meaning |
| --- | --- |
| `PROPOSED` | Problem, scope, and acceptance criteria are recorded; implementation has not yet landed. |
| `IMPLEMENTED` | Code, hooks, or docs are written and committed on a branch or merged without full verification. |
| `UNIT_VERIFIED` | Targeted unit tests or `--self-test` checks pass with command receipts. |
| `INTEGRATION_VERIFIED` | Cross-module or hook-to-hook contracts (such as shared cache interoperability) pass end-to-end tests. |
| `LIVE_VERIFIED` | Verified in a real session/workflow runtime, not just synthetic fixtures or mocks. |
| `ADOPTED` | Actively used as the default path across shifts and operators. |
| `MEASURED_BENEFIT` | Quantitative evidence shows reduced drift, regressions, or operational cost over time. |

## 6. Verification & Interoperability

`hooks/session_start.py` and `hooks/pcp_recovery_hook.py` share no direct Python import coupling for portfolio state; they interoperate strictly through `.ops/mega_epics_cache.json` (`mega_epic_portfolio.v1`).

Verify `hooks/session_start.py` with:

```bash
python -m py_compile hooks/session_start.py
python hooks/session_start.py --self-test
```

The self-test suite exercises the external repo guard, fresh cache digest rendering, starvation alarms (`active_children == 0` and `status:starved`), stale cache alarms (`PORTFOLIO_CACHE_STALE`), corrupt JSON fail-open handling, and survival outside the `4096`-character `CURRENT.md` clamp with `subprocess.run` mocked for fast offline execution.
