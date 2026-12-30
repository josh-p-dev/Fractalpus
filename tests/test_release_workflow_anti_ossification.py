"""Behavioral anti-ossification guard tests for `.github/workflows/release.yml`."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release.yml"
NIGHTLY_AUDITS_YML = REPO_ROOT / ".github" / "workflows" / "nightly-audits.yml"


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _parse_workflow(path: Path) -> dict[str, Any]:
    """Pure-stdlib parser for GitHub Actions workflow top-level triggers, jobs, needs, and steps."""
    lines = path.read_text(encoding="utf-8").splitlines()
    triggers: list[str] = []
    jobs: dict[str, dict[str, Any]] = {}

    section: str | None = None
    section_indent = -1
    cur_job: str | None = None
    job_indent = -1
    in_steps = False
    steps_indent = -1
    item_indent = -1
    key_indent = -1
    cur_step: dict[str, str] | None = None
    i = 0

    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        indent = len(raw) - len(raw.lstrip(" "))

        if indent == 0 and stripped.endswith(":"):
            key = stripped[:-1].strip()
            if cur_step is not None and cur_job is not None:
                jobs[cur_job]["steps"].append(cur_step)
                cur_step = None
            section = key
            section_indent = indent
            cur_job = None
            in_steps = False
            i += 1
            continue

        if section == "on" and indent == 2 and ":" in stripped:
            triggers.append(stripped.split(":", 1)[0].strip())
            i += 1
            continue

        if section == "jobs":
            if indent <= section_indent:
                section = None
                continue
            if cur_job is None or indent <= job_indent:
                if stripped.endswith(":"):
                    if cur_step is not None and cur_job is not None:
                        jobs[cur_job]["steps"].append(cur_step)
                        cur_step = None
                    cur_job = stripped[:-1].strip()
                    job_indent = indent
                    jobs[cur_job] = {"needs": [], "steps": []}
                    in_steps = False
                    item_indent = -1
                i += 1
                continue

            if not in_steps:
                if stripped.startswith("needs:"):
                    rhs = stripped.split(":", 1)[1].strip()
                    if rhs.startswith("[") and rhs.endswith("]"):
                        jobs[cur_job]["needs"] = [
                            item.strip().strip("'\"")
                            for item in rhs[1:-1].split(",")
                            if item.strip()
                        ]
                    elif rhs:
                        jobs[cur_job]["needs"] = [rhs.strip("'\"")]
                elif stripped == "steps:":
                    in_steps = True
                    steps_indent = indent
                i += 1
                continue

            if indent <= steps_indent:
                if cur_step is not None:
                    jobs[cur_job]["steps"].append(cur_step)
                    cur_step = None
                in_steps = False
                i += 1
                continue

            if stripped.startswith("- ") and (item_indent == -1 or indent == item_indent):
                if cur_step is not None:
                    jobs[cur_job]["steps"].append(cur_step)
                cur_step = {}
                item_indent = indent
                key_indent = indent + 2
                item_content = stripped[2:].strip()
                if ":" in item_content:
                    k, v = item_content.split(":", 1)
                    k, v = k.strip(), v.strip()
                    if v in ("|", "|-", "|+", ">", ">-", ">+"):
                        block: list[str] = []
                        i += 1
                        while i < len(lines):
                            braw = lines[i]
                            bstripped = braw.strip()
                            bindent = len(braw) - len(braw.lstrip(" "))
                            if bstripped and bindent <= item_indent:
                                break
                            block.append(braw)
                            i += 1
                        if k in ("name", "run", "uses"):
                            cur_step[k] = textwrap.dedent("\n".join(block))
                        continue
                    if k in ("name", "run", "uses"):
                        cur_step[k] = _unquote(v)
                i += 1
                continue

            if cur_step is not None and indent == key_indent and ":" in stripped:
                k, v = stripped.split(":", 1)
                k, v = k.strip(), v.strip()
                if v in ("|", "|-", "|+", ">", ">-", ">+"):
                    block = []
                    i += 1
                    while i < len(lines):
                        braw = lines[i]
                        bstripped = braw.strip()
                        bindent = len(braw) - len(braw.lstrip(" "))
                        if bstripped and bindent <= indent:
                            break
                        block.append(braw)
                        i += 1
                    if k in ("name", "run", "uses"):
                        cur_step[k] = textwrap.dedent("\n".join(block))
                    continue
                if k in ("name", "run", "uses"):
                    cur_step[k] = _unquote(v)
        i += 1

    if cur_step is not None and cur_job is not None:
        jobs[cur_job]["steps"].append(cur_step)

    return {"on": triggers, "jobs": jobs}


def _load_yaml(path: Path) -> dict[str, Any]:
    return _parse_workflow(path)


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
    assert "build-ghost-hands-macos" in jobs
    assert "build-ghost-hands-linux" in jobs
    assert "build-native-blood" in jobs
    release_job = jobs["release"]
    assert release_job["needs"] == [
        "build-ghost-hands-windows",
        "build-ghost-hands-macos",
        "build-ghost-hands-linux",
        "build-native-blood",
    ]

    step_names = [str(s.get("name", "")) for s in release_job["steps"]]
    required_order = [
        "Verify tag matches pyproject.toml, plugin.json, and SemVer",
        "Fast security & leak scan",
        "Build sdist and wheel",
        "Inspect zero-dependency wheel and sdist",
        "Live isolated-venv wheel install & doctor gate",
        "Download prebuilt Windows Ghost Hands binaries",
        "Download prebuilt macOS Ghost Hands binaries",
        "Download prebuilt Linux Ghost Hands binaries",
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
        "linuxGhostHandsBinaries",
        "macosGhostHandsBinaries",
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
    triggers = set(wf["on"])
    assert "schedule" in triggers
    assert "workflow_dispatch" in triggers
    assert "push" not in triggers

    all_runs = "\n".join(str(s.get("run", "")) for s in wf["jobs"]["nightly-audits"]["steps"])
    for moved in (
        "scripts/check_public_hygiene.py",
        "scripts/check_release_parity.py --dry-run",
        "fractalpus.organ_activation_audit --strict-wiring --json",
        "fractalpus.organ_activation_audit --verify-dogfood-smoke --json",
        "fractalpus.hook_isolation_canary --plugin-root . --strict --json",
        "scripts/clean_room_acceptance.py",
        "fractalpus.downstream_transfer_gate --json",
    ):
        assert moved in all_runs, f"Expected audit {moved!r} in nightly-audits.yml"
