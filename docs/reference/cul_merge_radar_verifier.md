# Merge Radar Ghost Hands Verifier

`scripts/cul_merge_radar_verifier.py` is a pure Python stdlib post-upgrade verifier that checks rendered Merge Radar PR state against GitHub CLI truth data (`gh pr list --json number,title,state,isDraft,statusCheckRollup,headRefName,url`).

## Verification Contract

The verifier checks:
1. **PR number parity:** `missing_prs` (in truth, missing in rendered) and `extra_prs` (in rendered, missing in truth).
2. **State parity:** Normalized PR state (`OPEN`, `CLOSED`, `MERGED`, `DRAFT`, where `isDraft=true` on an open PR normalizes to `DRAFT`).
3. **CI parity:** Normalized CI status derived from `statusCheckRollup` (`SUCCESS`, `FAILURE`, `PENDING`, `NONE`) compared against rendered `ci` / `ci_status` / `statusCheckRollup`.
4. **Foreground interference:** `foreground_interference == 0`. Any non-zero value fails closed; missing value in `live` mode fails closed.

## Honesty Ladder Semantics

| `verification_level` | Condition |
| --- | --- |
| `unit_verified` | `--mode unit` using fixture JSON files (`--truth-json` + `--rendered-json`) with parity pass and no interference violation. Never claims `live_verified`. |
| `live_verified` | `--mode live` only when real `gh pr list` succeeds, `--rendered-json` is present, `foreground_interference == 0`, and parity passes. |
| `unverified` | Any parity failure, `foreground_interference != 0`, or blocked/missing backend channel (`gh` absent/failed, missing rendered JSON, or missing interference count in live mode). |

Exit codes: `0` pass, `1` parity or interference failure, `2` blocked/missing channel.

## CLI Usage

```bash
# Unit mode (fixtures)
python scripts/cul_merge_radar_verifier.py \
  --mode unit \
  --truth-json truth.json \
  --rendered-json rendered.json \
  --foreground-interference 0

# Live mode (real gh pr list)
python scripts/cul_merge_radar_verifier.py \
  --mode live \
  --repo owner/repo \
  --rendered-json rendered.json \
  --foreground-interference 0 \
  --out-json receipt.json
```

## Example JSON Receipt

```json
{
  "foreground_interference": 0,
  "mode": "unit",
  "parity": {
    "ci_mismatches": [],
    "extra_prs": [],
    "missing_prs": [],
    "parity_ok": true,
    "rendered_count": 2,
    "state_mismatches": [],
    "truth_count": 2
  },
  "reasons": [],
  "status": "passed",
  "verification_level": "unit_verified"
}
```
