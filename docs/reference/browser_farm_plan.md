# Browser Farm Slot Planner (`#1269`)

`scripts/browser_farm_plan.py` is a deterministic, zero-network Python (stdlib-only) helper that allocates isolated virtual-desktop and profile-directory slots for concurrent browser research/diff tasks with explicit capacity caps and cleanup receipts.

## CLI Usage

Allocate slots and emit a JSON plan:

```bash
python scripts/browser_farm_plan.py plan \
  --tasks task-a task-b task-c \
  --run-id w103a-demo \
  --max-slots 2 \
  --max-per-desktop 1 \
  --base-profile-dir .browser-farm/profiles \
  --kind research \
  --json > plan.json
```

Emit a cleanup receipt from a saved plan JSON:

```bash
python scripts/browser_farm_plan.py cleanup --plan-file plan.json --json
```

## Capacity Cap Semantics

- `max_slots` (`>= 1`) bounds total allocated slots for a run. Overflow tasks beyond `max_slots` are placed in `rejected` and are never silently dropped.
- `max_per_desktop` (`>= 1`) bounds how many slots are packed onto each virtual desktop (`desktop-0`, `desktop-1`, ...).
- Empty/whitespace-only or duplicate task IDs raise `ValueError`.
- `run_id` and `task_id` are sanitized to safe lowercase slugs, and every `profile_dir` is verified to remain inside `base_profile_dir`.

## Cleanup Receipt Contract

`CleanupReceipt` records:

- `run_id`: run identifier
- `desktop_ids`: sorted unique desktop IDs allocated in the plan
- `profile_dirs`: ordered list of isolated profile directories
- `released_slot_ids`: slot IDs transitioned to `state == "released"` via `release_slot`
- `command_hint`: deterministic CLI hint to inspect the cleanup manifest
- `verified`: boolean (defaults to `False` until an external runner verifies cleanup)

## Non-Goals

- Zero network access.
- Does not launch, control, or terminate browser processes or virtual desktops.
