"""Tests for DZ-3 role-evolution <-> Smartscript-Depot selective-context round-trip crucible."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

from fractalpus.crucibles.role_evolution_depot_roundtrip_crucible import (
    DEPOT_URI,
    adapt_routed_context_to_depot_output,
    build_depot_context_bundle,
    run_role_evolution_depot_roundtrip_crucible,
    validate_depot_input_schema,
    validate_depot_output_schema,
)
from fractalpus.roles.registry import RoleSpecV1


def test_dz3_roundtrip_crucible_end_to_end(tmp_path: Path) -> None:
    receipt_path = tmp_path / "dz3_receipt.json"
    work_dir = tmp_path / "work"
    result = run_role_evolution_depot_roundtrip_crucible(
        work_dir=work_dir,
        receipt_path=receipt_path,
        max_chars=600,
    )

    assert result.passed is True
    assert result.depot_uri == DEPOT_URI
    assert result.roles_synced >= 1
    assert result.routed_chars <= 600
    assert result.firewall_enforced is True
    assert result.immutable_kernel_guard_ok is True
    assert result.bucket_a_clean is True
    assert result.local_override_preserved is True
    assert result.depot_input_schema_ok is True
    assert result.depot_output_schema_ok is True
    assert result.idempotent_reimport_ok is True
    assert result.violations == ()

    assert receipt_path.is_file()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted == result.to_dict()


def test_dz3_depot_schema_parity_sections_and_json() -> None:
    role = RoleSpecV1(
        role_id="dz3-parity-role",
        version="1.0",
        origin="repo_ops",
        base_role="builder",
        domain_globs=("fractalpus/crucibles/**/*.py",),
        stack_signals=("python",),
        trigger_signals=("dz3",),
        state="ACTIVE",
        reason="Parity test role.",
        expiry_utc="2099-01-01T00:00:00Z",
        body="Keep context concise and verifiable.",
    )
    bundle = build_depot_context_bundle(
        [role],
        role_id="dz3-parity-role",
        task_family="roundtrip_crucible",
        bundle_id="dz3-parity-bundle",
        role_bundle_manifest_path="manifest.json",
        touched_globs=("fractalpus/crucibles/**/*.py",),
        char_budget=600,
        output_format="sections",
    )
    in_ok, in_violations = validate_depot_input_schema(bundle["input_payload"])
    assert in_ok is True
    assert in_violations == []

    for fmt in ("sections", "json"):
        output = adapt_routed_context_to_depot_output(
            bundle["input_payload"],
            output_format=fmt,
        )
        out_ok, out_violations = validate_depot_output_schema(output)
        assert out_ok is True
        assert out_violations == []
        assert output["char_count"] <= 600
        assert output["gear_used"] == "s0_deterministic"
        assert output["s1_status"] == "skipped_no_key"
        assert output["s2_status"] == "skipped_no_key"
        if fmt == "json":
            parsed = json.loads(output["routed_text"])
            assert "included_item_ids" in parsed


def test_dz3_cli_entrypoint(tmp_path: Path) -> None:
    receipt_path = tmp_path / "cli_receipt.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.crucibles.role_evolution_depot_roundtrip_crucible",
            "--receipt-path",
            str(receipt_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["passed"] is True
    assert payload["roles_synced"] >= 1
    assert payload["routed_chars"] <= 600
    assert receipt_path.is_file()


def test_dz3_no_top_level_smartscript_depot_import() -> None:
    crucible_path = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "crucibles"
        / "role_evolution_depot_roundtrip_crucible.py"
    )
    tree = ast.parse(crucible_path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "smartscript_depot"
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "") != "smartscript_depot"


def test_dz3_downstream_role_sync_cli_entrypoint(tmp_path: Path, capsys) -> None:
    from fractalpus.roles import downstream_role_sync

    work_dir = tmp_path / "sync_work"
    receipt_path = tmp_path / "sync_cli_receipt.json"
    rc = downstream_role_sync.main(
        [
            "depot-crucible",
            "--work-dir",
            str(work_dir),
            "--receipt-path",
            str(receipt_path),
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["passed"] is True
    assert payload["roles_synced"] >= 1
    assert payload["routed_chars"] <= 600
    assert receipt_path.is_file()
