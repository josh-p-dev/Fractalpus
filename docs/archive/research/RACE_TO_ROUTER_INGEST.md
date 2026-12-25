# Race-to-Router Ingest (Superseded)

> **Deprecated / Superseded:** `scripts/race_to_router_ingest.py` has been removed. Its target ledger and outcome-recording contract now live directly in [`fractalpus/topology_router.py`](../../../fractalpus/topology_router.py).

Use the consolidated CLI directly:

```bash
python -m fractalpus.topology_router record --ledger races.jsonl --task-id <id> --features-json '<json>' --outcomes-json '<json>' --json
```
