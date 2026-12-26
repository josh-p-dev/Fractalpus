"""Exercise real lease validation at a specified age without touching live claims."""

from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory


def main(age_seconds: int) -> int:
    root = Path(__file__).resolve().parents[2]
    registry = (root / "fractalpus/autopilot/pr_lease_registry.py").resolve(strict=True)
    registry.relative_to(root)
    # Isolated Python has no project import path. Load only the fixed stdlib-only module.
    lease_registry = runpy.run_path(str(registry))["PRLeaseRegistry"]
    now = 1_700_000_000
    with TemporaryDirectory(dir=root) as directory:
        leases = lease_registry(directory, clock=lambda: now)
        claim = leases.claim_pr(1, "probe", ttl_sec=60)
        if not claim.acquired:
            raise RuntimeError(claim.reason)
        now += age_seconds
        result = leases.validate_lease(1, "probe", lease_token=claim.lease_token)
        print(result.reason)
        return 0 if result.acquired else 1


if __name__ == "__main__":
    raise SystemExit(main(int(sys.argv[1])))
