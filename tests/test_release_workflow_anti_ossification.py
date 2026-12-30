"""Behavioral anti-ossification guard tests for `.github/workflows/release.yml`."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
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


def test_release_workflow_blocks_cement_and_meta_audits(tmp_path: Path) -> None:
    wf = _load_yaml(RELEASE_YML)
    release_job = wf["jobs"]["release"]
    all_runs = "\n".join(str(s.get("run", "")) for s in release_job["steps"])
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
        "for req_check in",
    )
    found = [tok for tok in forbidden_tokens if tok in all_runs]
    assert not found, f"Cement/meta-audit blockers crept back into release.yml: {found}"

    # Wheel inspection must stay behavioral (no giant hardcoded filename list).
    inspect_src = _extract_embedded_python(
        _step_by_name(release_job, "Inspect zero-dependency wheel and sdist")
    )
    inspect_tree = ast.parse(inspect_src)
    inspect_constants = {
        node.value for node in ast.walk(inspect_tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    for required_invariant in (
        "fractalpus/__init__.py",
        "fractalpus/_plugin_root/plugin.json",
        "fractalpus/_plugin_root/hooks.json",
        "fractalpus = fractalpus.cli:main",
        ".ops/",
        "__pycache__/",
    ):
        assert required_invariant in inspect_constants

    # CHANGELOG extraction must be behaviorally non-blocking: missing version or
    # sanitizer-flagged notes warn and emit has_notes=false with exit code 0.
    notes_src = _extract_embedded_python(
        _step_by_name(release_job, "Extract release notes from CHANGELOG.md")
    )
    notes_tree = ast.parse(notes_src)
    assert not any(
        isinstance(node, ast.Attribute) and node.attr == "exit"
        for node in ast.walk(notes_tree)
    )
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    for helper in ("check_public_hygiene.py", "summary_emitter.py", "_sibling_loader.py"):
        src = REPO_ROOT / "scripts" / helper
        if src.is_file():
            (scripts_dir / helper).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text("## [9.9.9]\n- Note mentioning @bare\n", encoding="utf-8")
    gh_out = tmp_path / "gh_out"
    for ver in ("9.9.9", "8.8.8"):
        gh_out.write_text("", encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-B", "-c", notes_src],
            cwd=tmp_path,
            env={**os.environ, "VERSION": ver, "GITHUB_OUTPUT": str(gh_out)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"CHANGELOG step blocked on v{ver}: {proc.stderr}"
        assert gh_out.read_text(encoding="utf-8").strip() == "has_notes=false"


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
