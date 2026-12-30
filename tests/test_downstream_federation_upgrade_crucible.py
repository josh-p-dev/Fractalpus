"""End-to-end tests for the live downstream federation & upgrade crucible (#4704)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.federation import (
    CompoundingCrucibleReceipt,
    run_compounding_crucible,
)


def test_compounding_crucible_passes_end_to_end_under_60s(tmp_path: Path) -> None:
    receipt = run_compounding_crucible(budget_seconds=60.0, work_dir=tmp_path)
    assert isinstance(receipt, CompoundingCrucibleReceipt)
    assert receipt.passed is True, json.dumps(receipt.to_dict(), indent=2)
    assert receipt.elapsed_seconds < 60.0
    assert receipt.error is None

    # Clean-room Python, TypeScript, and Rust git repositories exist with markers.
    languages = {r.language for r in receipt.repos}
    assert languages == {"python", "typescript", "rust"}
    for spec in receipt.repos:
        repo_dir = Path(spec.path)
        assert (repo_dir / ".git").is_dir()
        assert (repo_dir / spec.marker_file).is_file()

    # Consent gating + Bucket-A airlock fail-closed rejections.
    airlock = receipt.airlock_proof
    assert airlock.passed is True
    assert airlock.consent_blocked_before_grant is True
    assert airlock.secret_rejected is True
    assert airlock.local_path_rejected is True
    assert airlock.private_repo_rejected is True
    assert len(airlock.secret_codes) >= 1
    assert len(airlock.local_path_codes) >= 1
    assert len(airlock.private_repo_codes) >= 1
    assert airlock.clean_scar_published is True
    assert airlock.clean_smartscript_published is True

    # Peer repos imported scar + SmartScript and executed SmartScript cleanly.
    transfer = receipt.federation_transfer
    assert transfer.passed is True
    assert len(transfer.target_repos) == 2
    for target in transfer.target_repos:
        assert transfer.imported_scar_counts[target] >= 1
        assert transfer.imported_smartscript_counts[target] >= 1
        exec_info = transfer.smartscript_executions[target]
        assert exec_info["ok"] is True
        assert exec_info["returncode"] == 0
        assert "SMARTSCRIPT_CRUCIBLE_OK:" in exec_info["stdout"]

    # SHA-256 tamper rejection, clean atomic upgrade, and byte-identical canary rollback.
    upgrade = receipt.upgrade_rollback
    assert upgrade.passed is True
    assert upgrade.tampered_sha256_rejected is True
    assert upgrade.clean_sha256_verified is True
    assert upgrade.clean_upgrade_status == "upgraded"
    assert upgrade.clean_upgrade_version == "1.1.0"
    assert upgrade.injected_failure_rolled_back is True
    assert upgrade.rollback_status == "rolled_back"
    assert upgrade.bytes_identical_after_rollback is True
    assert upgrade.pre_upgrade_digest == upgrade.post_rollback_digest


def test_compounding_crucible_cli_emits_valid_json_receipt() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.federation.compounding_crucible"],
        check=False,
        capture_output=True,
        text=True,
        timeout=60.0,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["passed"] is True
    assert payload["elapsed_seconds"] < 60.0
    assert payload["airlock_proof"]["passed"] is True
    assert payload["federation_transfer"]["passed"] is True
    assert payload["upgrade_rollback"]["bytes_identical_after_rollback"] is True
