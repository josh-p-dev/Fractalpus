# Atomic Bottom-Up Tree Retirement (`#1298`)

- `scripts/org_bus_supervisor.py` (`retire_conversation_tree`): Retires discovered descendant conversations **before** retiring `root_cid` (bottom-up order) when `recursive=True`, keeping `descendant_errors` and `descendants_skipped_404` reporting intact.
- `scripts/org_bus.py` (`cmd_retire`): `--all-completed` now defaults to `recursive=True` unless `--no-recursive` is explicitly passed.
