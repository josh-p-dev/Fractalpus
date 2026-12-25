# Scoped Single-Box Ops Lease (`scripts/ops_lease.py`)

`scripts/ops_lease.py` provides a minimal helper for creating, validating, and
revoking short-lived single-box ops leases stored at `.ops/leases/<lease_id>.json`.

## Schema

```json
{
  "lease_id": "lease-a1b2c3d4e5f6",
  "role": "executor",
  "lease_shell": true,
  "target_box": "box-01",
  "owner_cid": "cid-123",
  "created_at": "2026-12-21T16:00:00Z",
  "expires_at": "2026-12-21T16:30:00Z",
  "status": "active"
}
```

## CLI Usage

```bash
# Create a 30-minute shell lease for an executor
python scripts/ops_lease.py create --role executor --lease-shell --ttl 30m --target-box box-01 --owner-cid <cid>

# Check if a lease is active and non-expired (exit code 0 if valid, 1 otherwise)
python scripts/ops_lease.py check --lease-id <lease_id>

# Revoke a lease cleanly
python scripts/ops_lease.py revoke --lease-id <lease_id> --reason "done"
```
