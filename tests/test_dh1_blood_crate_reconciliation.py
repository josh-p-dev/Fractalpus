"""Verification tests for DH-1 (#8498) Blood crate reconciliation.

Covers:
1. Live ``fractalpus-native/workspace.blood`` parity audit receipt.
2. Adversarial falsification: unlinked non-test crate fails closed.
3. Adversarial falsification: negative compile-test crates produce zero false positives.
4. Adversarial falsification: duplicate crate stems, duplicate package names, and
   duplicate workspace members all fail closed.
5. CLI mode ``--audit-workspace-crates`` exits 0 with valid JSON receipt output.
6. ``mojo_kernel_bridge.py`` triage honesty metadata and probe reporting.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.sovereign import blood_subtractive_parity_gate as gate
from fractalpus.sovereign import mojo_kernel_bridge

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"

PREVIOUSLY_UNLINKED_S0_CRATES = (
    "backoff_window_s0",
    "bus_compact_s0",
    "conflict_cone_s0",
    "contract_verify_s0",
    "diff_scope_s0",
    "disk_reap_s0",
    "doctrine_gate_s0",
    "hook_policy_s0",
    "inject_filter_s0",
    "lease_broker_s0",
    "pr_queue_rank_s0",
    "prompt_scan_s0",
    "receipt_digest_s0",
    "receipt_hmac_s0",
    "scar_dedup_s0",
    "shift_card_scan_s0",
    "skill_lint_s0",
    "skill_route_s0",
    "smartscript_match_s0",
    "smartscript_verify_s0",
    "squad_spec_s0",
    "stack_detect_s0",
)


def _write_workspace(root: Path, members: list[str]) -> None:
    lines = [
        "Workspace {",
        "  members: [",
        *[f'    "{member}",' for member in members],
        "  ],",
        '  toolchain: "0.0.23",',
        "}",
        "",
    ]
    (root / "workspace.blood").write_text("\n".join(lines), encoding="utf-8")


def _write_package(root: Path, rel_dir: str, name: str) -> None:
    pkg_dir = root / rel_dir
    pkg_dir.mkdir(parents=True, exist_ok=True)
    content = f'Package {{\n  name: "{name}",\n  version: "0.1.0",\n}}\n'
    (pkg_dir / "package.blood").write_text(content, encoding="utf-8")


def _parse_workspace_members(workspace_path: Path) -> list[str]:
    text = workspace_path.read_text(encoding="utf-8")
    block_match = re.search(r"members\s*:\s*\[(?P<body>.*?)\]", text, re.DOTALL)
    assert block_match is not None, "members block not found in workspace.blood"
    return re.findall(r'"([^"]+)"', block_match.group("body"))


def test_live_workspace_crate_parity_passes() -> None:
    receipt = gate.audit_workspace_crate_parity(NATIVE_ROOT)

    assert receipt.passed is True
    assert receipt.verdict == "PASS"
    assert len(receipt.unlinked_non_test_crates) == 0
    assert len(receipt.duplicate_crate_stems) == 0
    members = set(_parse_workspace_members(NATIVE_ROOT / "workspace.blood"))
    assert receipt.excluded_negative_test_crates
    assert all(
        gate.is_negative_compile_test_crate(path) for path in receipt.excluded_negative_test_crates
    )
    assert not any(path in members for path in receipt.excluded_negative_test_crates)
    missing = [crate for crate in PREVIOUSLY_UNLINKED_S0_CRATES if crate not in members]
    assert missing == [], f"Previously unlinked S0 crates missing from workspace.blood: {missing}"


def test_unlinked_non_test_crate_fails_closed(tmp_path: Path) -> None:
    _write_workspace(tmp_path, ["."])
    _write_package(tmp_path, ".", "root_pkg")
    _write_package(tmp_path, "foo_s0", "foo_s0")

    receipt = gate.audit_workspace_crate_parity(tmp_path)

    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    assert any("foo_s0" in item for item in receipt.unlinked_non_test_crates)
    assert any("foo_s0" in str(v) for v in receipt.violations)


def test_negative_compile_test_crates_are_excluded_without_false_positives(tmp_path: Path) -> None:
    _write_workspace(tmp_path, ["."])
    _write_package(tmp_path, ".", "root_pkg")
    _write_package(tmp_path, "hooks/neg_compile_test/neg_fs", "neg_fs")
    _write_package(tmp_path, "mcp/negative_compile/forged_token", "forged_token")
    _write_package(tmp_path, "smartscripts/neg_compile_test", "neg_compile_test")

    receipt = gate.audit_workspace_crate_parity(tmp_path)

    assert receipt.passed is True
    assert receipt.verdict == "PASS"
    assert receipt.unlinked_non_test_crates == ()
    assert len(receipt.excluded_negative_test_crates) == 3


def test_duplicate_crate_stems_fail_closed(tmp_path: Path) -> None:
    _write_workspace(tmp_path, [".", "tile_cohere_s0", "tile_coherence_s0"])
    _write_package(tmp_path, ".", "root_pkg")
    _write_package(tmp_path, "tile_cohere_s0", "tile_cohere_s0")
    _write_package(tmp_path, "tile_coherence_s0", "tile_coherence_s0")

    receipt = gate.audit_workspace_crate_parity(tmp_path, allowed_distinct_pairs=frozenset())

    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    combined_stems = " ".join(str(item) for item in receipt.duplicate_crate_stems)
    combined_violations = " ".join(str(v) for v in receipt.violations)
    assert "tile_cohere_s0" in combined_stems or "tile_cohere_s0" in combined_violations
    assert "tile_coherence_s0" in combined_stems or "tile_coherence_s0" in combined_violations


def test_duplicate_crate_name_fails_closed(tmp_path: Path) -> None:
    _write_workspace(tmp_path, [".", "first_dir", "second_dir"])
    _write_package(tmp_path, ".", "root_pkg")
    _write_package(tmp_path, "first_dir", "dup_s0")
    _write_package(tmp_path, "second_dir", "dup_s0")

    receipt = gate.audit_workspace_crate_parity(tmp_path)

    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    assert any("DUPLICATE_CRATE_NAME" in str(v) and "dup_s0" in str(v) for v in receipt.violations)


def test_duplicate_workspace_member_fails_closed(tmp_path: Path) -> None:
    _write_workspace(tmp_path, [".", "alpha_s0", "alpha_s0"])
    _write_package(tmp_path, ".", "root_pkg")
    _write_package(tmp_path, "alpha_s0", "alpha_s0")

    receipt = gate.audit_workspace_crate_parity(tmp_path)

    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    assert any(
        "DUPLICATE_WORKSPACE_MEMBER" in str(v) and "alpha_s0" in str(v)
        for v in receipt.violations
    )


def test_cli_audit_workspace_crates_emits_valid_json(capsys) -> None:
    exit_code = gate.main(
        ["--audit-workspace-crates", "--native-root", str(NATIVE_ROOT)]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = json.loads(captured.out)
    assert isinstance(payload, dict)
    assert payload.get("passed") is True
    assert payload.get("verdict") == "PASS"


def test_mojo_kernel_bridge_triage_honesty() -> None:
    assert mojo_kernel_bridge.EXORCISE_TRIAGE_STATUS["owner_issue"] == "#8498"

    probe = mojo_kernel_bridge.SovereignKernelBridge().probe_environment(emit_telemetry=False)

    if isinstance(probe, dict):
        assert probe["hardware_accelerated"] is False
    else:
        assert probe.hardware_accelerated is False
