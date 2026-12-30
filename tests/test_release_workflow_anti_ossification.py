"""Behavioral anti-ossification guard tests for `.github/workflows/release.yml`."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release.yml"
NIGHTLY_AUDITS_YML = REPO_ROOT / ".github" / "workflows" / "nightly-audits.yml"


def _load_yaml(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"Expected YAML mapping in {path}"
    return data


def _step_by_name(job: dict[str, Any], name: str) -> dict[str, Any]:
    for step in job.get("steps", []):
        if step.get("name") == name:
            return step
    raise AssertionError(f"Missing step {name!r}")


def _extract_embedded_python(step: dict[str, Any]) -> str:
    script = str(step.get("run", ""))
    match = re.search(r"<<'PY'\n(.*?)\nPY\s*$", script, re.DOTALL)
    assert match is not None, f"Expected embedded Python heredoc in step {step.get('name')!r}"
    return match.group(1)


def _extract_provenance_receipts(step: dict[str, Any]) -> dict[str, str]:
    tree = ast.parse(_extract_embedded_python(step))
    receipts: dict[str, str] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "manifest" for t in node.targets)
            and isinstance(node.value, ast.Dict)
        ):
            for k, v in zip(node.value.keys, node.value.values):
                if isinstance(k, ast.Constant) and k.value == "predicate" and isinstance(v, ast.Dict):
                    for pk, pv in zip(v.keys, v.values):
                        if isinstance(pk, ast.Constant) and pk.value == "runDetails" and isinstance(pv, ast.Dict):
                            for rk, rv in zip(pv.keys, pv.values):
                                if (
                                    isinstance(rk, ast.Constant)
                                    and rk.value == "verificationReceipts"
                                    and isinstance(rv, ast.Dict)
                                ):
                                    for wk, wv in zip(rv.keys, rv.values):
                                        if (
                                            isinstance(wk, ast.Constant)
                                            and isinstance(wv, ast.Constant)
                                        ):
                                            receipts[str(wk.value)] = str(wv.value)
    return receipts


def test_release_workflow_keeps_real_user_protecting_pillars() -> None:
    wf = _load_yaml(RELEASE_YML)
    jobs = wf["jobs"]

    assert "build-ghost-hands-windows" in jobs
    assert "build-native-blood" in jobs
    release_job = jobs["release"]
    assert release_job["needs"] == ["build-ghost-hands-windows", "build-native-blood"]

    step_names = [str(s.get("name", "")) for s in release_job["steps"]]
    required_order = [
        "Verify tag matches pyproject.toml, plugin.json, and SemVer",
        "Fast security & leak scan",
        "Build sdist and wheel",
        "Inspect zero-dependency wheel and sdist",
        "Live isolated-venv wheel install & doctor gate",
        "Download prebuilt Windows Ghost Hands binaries",
        "Download prebuilt unified native Blood CLI binaries",
        "Generate and verify SHA256SUMS and SLSA provenance manifest",
        "Extract release notes from CHANGELOG.md",
        "Publish GitHub Release",
    ]
    indices = [step_names.index(name) for name in required_order]
    assert indices == sorted(indices), f"Release pillars out of order: {step_names}"

    # Verify embedded Python blocks in the release job parse cleanly.
    for step in release_job["steps"]:
        if "<<'PY'" in str(step.get("run", "")):
            ast.parse(_extract_embedded_python(step))

    # Provenance receipts must only claim gates that actually ran.
    prov_step = _step_by_name(
        release_job, "Generate and verify SHA256SUMS and SLSA provenance manifest"
    )
    receipts = _extract_provenance_receipts(prov_step)
    assert set(receipts) == {
        "fastSecurityLeakScan",
        "isolatedVenvDoctorGate",
        "unifiedNativeBloodBinaries",
        "windowsGhostHandsBinaries",
        "zeroDependencyWheelAndSdist",
    }
    assert all(val == "PASS" for val in receipts.values())


def test_release_workflow_blocks_cement_and_meta_audits() -> None:
    raw = RELEASE_YML.read_text(encoding="utf-8")
    forbidden_tokens = (
        "clean_room_acceptance",
        "downstream_transfer_gate",
        "organ_activation_audit",
        "check_release_parity",
        "hook_isolation_canary",
        "expected_data",
        "expected_code",
        "expected_pkg",
        "doc_missing_cli_command",
        "cleanRoomAcceptanceGate",
        "downstreamTransferGate",
        'for req_check in',
    )
    found = [tok for tok in forbidden_tokens if tok in raw]
    assert not found, f"Cement/meta-audit blockers crept back into release.yml: {found}"

    # Wheel inspection must stay behavioral (no giant hardcoded filename list).
    wf = _load_yaml(RELEASE_YML)
    release_job = wf["jobs"]["release"]
    inspect_src = _extract_embedded_python(
        _step_by_name(release_job, "Inspect zero-dependency wheel and sdist")
    )
    assert "fractalpus/__init__.py" in inspect_src
    assert "fractalpus/_plugin_root/plugin.json" in inspect_src
    assert "fractalpus/_plugin_root/hooks.json" in inspect_src
    assert "fractalpus = fractalpus.cli:main" in inspect_src
    assert ".ops/" in inspect_src
    assert "__pycache__/" in inspect_src

    # CHANGELOG extraction must be non-blocking (never sys.exit(1) on prose).
    notes_src = _extract_embedded_python(
        _step_by_name(release_job, "Extract release notes from CHANGELOG.md")
    )
    assert "sys.exit" not in notes_src
    assert "has_notes=" in notes_src


def test_nightly_audits_workflow_hosts_heavy_audits_outside_release_path() -> None:
    wf = _load_yaml(NIGHTLY_AUDITS_YML)
    on_block = wf.get("on") if "on" in wf else wf.get(True)
    assert isinstance(on_block, dict)
    assert "schedule" in on_block
    assert "workflow_dispatch" in on_block
    assert "push" not in on_block

    raw = NIGHTLY_AUDITS_YML.read_text(encoding="utf-8")
    for moved in (
        "scripts/check_public_hygiene.py",
        "scripts/check_release_parity.py --dry-run",
        "fractalpus.organ_activation_audit --strict-wiring --json",
        "fractalpus.organ_activation_audit --verify-dogfood-smoke --json",
        "fractalpus.hook_isolation_canary --plugin-root . --strict --json",
        "scripts/clean_room_acceptance.py",
        "fractalpus.downstream_transfer_gate --json",
    ):
        assert moved in raw, f"Expected audit {moved!r} in nightly-audits.yml"
