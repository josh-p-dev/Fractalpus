# Wave 26A: `fractalpus bus` DX Improvements

This document summarizes the four developer-experience (DX) improvements introduced in Wave 26A for `fractalpus bus`.

---

## 1. Fail-Closed `bus launch --manifest` Schema Validation

`fractalpus bus launch --manifest <path>` now validates manifest files strictly before launching any conversations:

- **Allowlisted top-level keys:** Unknown top-level keys are rejected fail-closed.
- **`slots` -> `conversations` hint:** If a manifest uses the legacy/mistaken `slots` key, validation fails with an explicit hint to use `conversations`.
- **Non-empty `conversations`:** Manifests with missing or empty `conversations` are rejected.
- **Non-zero launched/skipped check:** After processing, `bus launch` verifies that at least one conversation was launched or skipped (avoiding silent no-ops).
- **Inline help snippet:** `fractalpus bus launch --help` includes a minimal valid manifest JSON snippet.

### Minimal Manifest JSON Snippet

```json
{
  "shifts_dir": ".ops/shifts",
  "conversations": [
    {
      "slot": "l1-core",
      "level": "L1",
      "title": "W26A L1 Core",
      "brief_file": ".ops/briefs/l1-core.md"
    }
  ]
}
```

### Example

```bash
fractalpus bus launch --help
fractalpus bus launch --manifest .ops/wave_manifest.json
```

---

## 2. Multi-Dir Shift Card Discovery & `bus retire --all-completed`

Shift card discovery now merges cards across both `<repo_root>/.ops/shifts/` and the configured `shifts_dir`, matching both:

- `<cid>.json`
- `<slot>/pcp_card.json`

`fractalpus bus retire --all-completed` uses this merged discovery to retire all completed shifts in one pass, with `--dry-run` support to preview targets before mutating state.

### Examples

```bash
# Preview completed shifts that would be retired
fractalpus bus retire --all-completed --dry-run

# Retire all completed shifts
fractalpus bus retire --all-completed
```

---

## 3. First-Class `bus retire --slot <name>` Alias

`fractalpus bus retire --slot <name>` provides a direct slot-based alias for retiring a shift without manually looking up its conversation ID (CID):

- Resolves the target CID from the merged shift cards and manifest.
- **Fails closed** if `0` or `>1` unretired matches are found for `<name>`.

### Example

```bash
fractalpus bus retire --slot l1-core
```

---

## 4. Built-In Auto-Archive on L0 Shift Rotation

L0 shift rotation now supports atomic, non-recursive retirement and archiving of the previous L0 conversation:

- `fractalpus bus launch-one --level L0 --retire-old-cid <cid>`:
  - Performs a non-recursive retire/archive of `<cid>` when launching the new L0 shift.
  - Emits a fail-safe `retired_previous_l0` receipt in the launch output.
- `fractalpus bus rotate-shift --shift-id <shift-id> --conversation-id <previous-cid> --auto-archive`:
  - Non-recursively retires and archives the outgoing `--conversation-id` after rotation succeeds (skipped on `--dry-run`).

### Examples

```bash
# Launch a new L0 shift and non-recursively retire/archive the previous L0 CID
fractalpus bus launch-one --level L0 --retire-old-cid <previous-l0-cid> --slot l0_next --title "W26A L0" --brief-file .ops/briefs/l0_next.md

# Rotate shift with automatic non-recursive archiving of the outgoing conversation ID
fractalpus bus rotate-shift --shift-id <shift-id> --conversation-id <previous-cid> --auto-archive
```
