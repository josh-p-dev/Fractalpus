"""Tests for cellular taste physics diff auditing in fractalpus.anti_sandbag_auditor."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from fractalpus.anti_sandbag_auditor import (
    DETECTOR_CELLULAR_TASTE_BLOAT,
    audit_cellular_taste_diff,
    audit_repo,
    extract_tdd_slop_guard_evidence,
    judge_anti_fossilization_diff,
)

WORKTREE_ROOT = Path(__file__).resolve().parents[1]


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo_with_main(tmp_path: Path, files: dict[str, str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run_git(repo, "init", "-b", "main")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "Test User")
    for rel_path, content in files.items():
        file_path = repo / rel_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "base commit on main")
    return repo


def _make_godfile_source(line_count: int = 720) -> str:
    lines = ['"""Large legacy module."""', ""]
    for idx in range(line_count):
        lines.append(f"def helper_{idx}(x: int) -> int:")
        lines.append(f"    return x + {idx}")
        lines.append("")
    return "\n".join(lines[:line_count]) + "\n"


def _create_feature_commit(repo: Path, updates: dict[str, str], branch: str = "feat/change") -> None:
    _run_git(repo, "checkout", "-b", branch)
    for rel_path, content in updates.items():
        file_path = repo / rel_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "feature branch change")


def test_bloat_godfile_triggers_advisory_p2(tmp_path: Path) -> None:
    base_src = _make_godfile_source(720)
    repo = _init_repo_with_main(tmp_path, {"pkg/monolith.py": base_src})

    extra_lines = [f"VALUE_{idx} = {idx} * 2" for idx in range(95)]
    _create_feature_commit(repo, {"pkg/monolith.py": base_src + "\n" + "\n".join(extra_lines) + "\n"})

    result = audit_cellular_taste_diff(repo, diff_base="main")

    assert result["checked"] is True
    assert result["passed"] is True
    assert result["exit_code"] == 0
    findings = result["findings"]
    assert len(findings) >= 1
    finding = findings[0]
    assert finding["detector"] == DETECTOR_CELLULAR_TASTE_BLOAT
    assert finding["severity"] == "P2"
    assert finding["base_loc"] > 600
    assert finding["added_loc"] > 80
    remediation = finding["remediation"]
    assert isinstance(remediation, str) and remediation.strip() != ""
    assert "strangler" in remediation.lower()


def test_new_handler_in_godfile_triggers_even_under_80_loc(tmp_path: Path) -> None:
    base_src = _make_godfile_source(720)
    repo = _init_repo_with_main(tmp_path, {"pkg/cli.py": base_src})

    addition = (
        "\n"
        "def cmd_status(args):\n"
        "    return {'ok': True}\n"
        "\n"
        "def register_status(subparsers):\n"
        '    subparsers.add_parser("status")\n'
    )
    _create_feature_commit(repo, {"pkg/cli.py": base_src + addition})

    result = audit_cellular_taste_diff(repo, diff_base="main")

    assert result["checked"] is True
    assert result["passed"] is True
    assert result["exit_code"] == 0
    findings = result["findings"]
    assert len(findings) >= 1
    finding = findings[0]
    assert finding["detector"] == DETECTOR_CELLULAR_TASTE_BLOAT
    assert finding["severity"] == "P2"
    assert len(finding["new_handlers"]) >= 1


def test_new_atomic_cell_file_passes_clean(tmp_path: Path) -> None:
    base_src = _make_godfile_source(720)
    repo = _init_repo_with_main(tmp_path, {"pkg/monolith.py": base_src})

    new_cell_lines = ["def cmd_new() -> dict[str, bool]:", "    return {'ok': True}", ""]
    for idx in range(110):
        new_cell_lines.append(f"CELL_CONST_{idx} = {idx}")
    _create_feature_commit(repo, {"commands/new_cell.py": "\n".join(new_cell_lines) + "\n"})

    result = audit_cellular_taste_diff(repo, diff_base="main")

    assert result["checked"] is True
    assert result["passed"] is True
    assert result["exit_code"] == 0
    assert result["findings"] == []


def test_small_surgical_bugfix_in_godfile_passes_clean(tmp_path: Path) -> None:
    base_src = _make_godfile_source(720)
    repo = _init_repo_with_main(tmp_path, {"pkg/monolith.py": base_src})

    bugfix_addition = "\n# Surgical bugfix\ndef _clamp_positive(n: int) -> int:\n    return n if n > 0 else 0\n"
    _create_feature_commit(repo, {"pkg/monolith.py": base_src + bugfix_addition})

    result = audit_cellular_taste_diff(repo, diff_base="main")

    assert result["checked"] is True
    assert result["passed"] is True
    assert result["exit_code"] == 0
    assert result["findings"] == []


def test_invalid_diff_base_returns_structured_error(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path, {"pkg/app.py": "x = 1\n"})

    result = audit_cellular_taste_diff(repo, diff_base="nonexistent-ref-xyz-12345")

    assert result["checked"] is False
    assert result["passed"] is False
    assert result["exit_code"] == 2
    assert isinstance(result["error"], str) and result["error"].strip() != ""
    assert result["findings"] == []


def test_audit_repo_includes_cellular_taste_skipped_when_no_diff_base(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path, {"pkg/app.py": "x = 1\n"})

    report = audit_repo(repo)

    assert "cellular_taste" in report
    ct = report["cellular_taste"]
    assert ct["checked"] is False
    assert ct["passed"] is True
    assert "skipped_reason" in ct
    assert ct["findings"] == []


def test_cli_e2e_repo_and_diff_base(tmp_path: Path) -> None:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{WORKTREE_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(WORKTREE_ROOT)
    )

    repo_proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.anti_sandbag_auditor", "--repo", str(WORKTREE_ROOT), "--json"],
        cwd=WORKTREE_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert repo_proc.returncode == 0, repo_proc.stderr
    repo_payload = json.loads(repo_proc.stdout)
    assert "cellular_taste" in repo_payload

    base_src = _make_godfile_source(720)
    bloat_repo = _init_repo_with_main(tmp_path, {"pkg/monolith.py": base_src})
    extra_lines = [f"BLOAT_{idx} = {idx}" for idx in range(95)]
    _create_feature_commit(bloat_repo, {"pkg/monolith.py": base_src + "\n" + "\n".join(extra_lines) + "\n"})

    diff_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.anti_sandbag_auditor",
            "--repo",
            str(bloat_repo),
            "--diff-base",
            "main",
            "--json",
        ],
        cwd=WORKTREE_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert diff_proc.returncode == 0, diff_proc.stderr
    diff_payload = json.loads(diff_proc.stdout)
    assert diff_payload["detector"] == DETECTOR_CELLULAR_TASTE_BLOAT
    findings = diff_payload["findings"]
    assert len(findings) >= 1
    assert all(f["severity"] == "P2" for f in findings)


def test_cement_workflow_yaml_string_grep_bad_and_clean() -> None:
    bad_src = r'''
from pathlib import Path

def test_ci_has_python_310() -> None:
    ci_yml = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert '"3.10"' in ci_yml
'''
    bad_findings = extract_tdd_slop_guard_evidence(bad_src, path="tests/test_sample_ci.py")
    assert any(
        f.get("rule") == "CEMENT_TEST_SLOP" and f.get("kind") == "workflow_yaml_string_grep"
        for f in bad_findings
    )

    clean_src = r'''
from pathlib import Path
import yaml

def test_ci_jobs_structure() -> None:
    ci_yml = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    parsed = yaml.safe_load(ci_yml)
    assert isinstance(parsed, dict)
    assert "jobs" in parsed
'''
    clean_findings = extract_tdd_slop_guard_evidence(clean_src, path="tests/test_sample_ci.py")
    assert not any(f.get("kind") == "workflow_yaml_string_grep" for f in clean_findings)


def test_cement_exact_registry_equality_bad_and_clean() -> None:
    bad_src = r'''
def test_exact_exports(mod, reg, skills) -> None:
    assert set(mod.__all__) == {"a", "b"}
    assert reg.keys() == EXPECTED_KEYS
    assert len(skills) == 4
'''
    bad_findings = extract_tdd_slop_guard_evidence(bad_src, path="tests/test_sample_registry.py")
    assert any(
        f.get("rule") == "CEMENT_TEST_SLOP" and f.get("kind") == "exact_registry_equality"
        for f in bad_findings
    )

    waived_src = r'''
def test_exact_exports_waived(mod) -> None:
    # tdd-slop-guard: allow-next-line[CEMENT_TEST_SLOP] reason=fixture expires=2099-12-31
    assert set(mod.__all__) == {"a", "b"}
'''
    waived_findings = extract_tdd_slop_guard_evidence(waived_src, path="tests/test_sample_registry.py")
    assert not any(
        f.get("rule") == "CEMENT_TEST_SLOP" and f.get("kind") == "exact_registry_equality"
        for f in waived_findings
    )

    clean_src = r'''
def test_membership_exports(mod, skills) -> None:
    assert "a" in mod.__all__
    assert len(skills) >= 1
'''
    clean_findings = extract_tdd_slop_guard_evidence(clean_src, path="tests/test_sample_registry.py")
    assert not any(f.get("kind") == "exact_registry_equality" for f in clean_findings)


def test_cement_wave_snapshot_filename_bad_and_clean() -> None:
    minimal_src = "def test_ok():\n    assert True\n"

    bad_w8 = extract_tdd_slop_guard_evidence(minimal_src, path="tests/test_w8_feature.py")
    assert any(
        f.get("rule") == "CEMENT_TEST_SLOP" and f.get("kind") == "wave_snapshot_filename"
        for f in bad_w8
    )

    bad_wave12 = extract_tdd_slop_guard_evidence(minimal_src, path="tests/test_wave12_ci.py")
    assert any(
        f.get("rule") == "CEMENT_TEST_SLOP" and f.get("kind") == "wave_snapshot_filename"
        for f in bad_wave12
    )

    clean_findings = extract_tdd_slop_guard_evidence(
        minimal_src, path="tests/test_cellular_taste_physics.py"
    )
    assert not any(f.get("kind") == "wave_snapshot_filename" for f in clean_findings)


def test_hosted_jev_anti_fossilization_judge_and_graveyard_append(tmp_path: Path) -> None:
    base_src = _make_godfile_source(720)
    repo = _init_repo_with_main(tmp_path, {"pkg/monolith.py": base_src})

    extra_lines = [f"VALUE_{idx} = {idx} * 2" for idx in range(95)]
    _create_feature_commit(repo, {"pkg/monolith.py": base_src + "\n" + "\n".join(extra_lines) + "\n"})

    def fake_transport(payload: dict[str, object]) -> dict[str, object]:
        return {
            "model": "jev-1.16.0",
            "scores": {
                "hardcoded_or_duplicated_ssot": 0.88,
                "brittle_cement_tests": 0.82,
                "central_switchboard_monolith": 0.25,
            },
        }

    graveyard_path = tmp_path / "graveyard.jsonl"
    result = audit_cellular_taste_diff(
        repo,
        diff_base="main",
        live_jev=True,
        jev_transport=fake_transport,
        graveyard_path=graveyard_path,
        record_graveyard=True,
    )

    judge = result["anti_fossilization_judge"]
    assert judge["evaluation_source"] == "hosted_jev"
    assert judge["jev_invoked"] is True
    assert judge["jev_status"] == "ok"
    assert "hardcoded_or_duplicated_ssot" in judge["flagged_axes"]
    assert "brittle_cement_tests" in judge["flagged_axes"]
    assert "central_switchboard_monolith" not in judge["flagged_axes"]
    assert result["graveyard_recorded"] is True
    assert graveyard_path.exists()
    lines = [line for line in graveyard_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) >= 1
    entry = json.loads(lines[-1])
    assert entry["record_type"] == "anti_fossilization_antibody"
    assert entry["flagged_axes"] == judge["flagged_axes"]


def test_hosted_jev_offline_fallback_without_key_and_on_transport_error(monkeypatch) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    diff_text = "diff --git a/foo.py b/foo.py\n+x = 1\n"

    no_key_result = judge_anti_fossilization_diff(diff_text, live_jev=True)
    assert no_key_result["evaluation_source"] == "deterministic_offline_fallback"
    assert no_key_result["jev_invoked"] is False
    assert no_key_result["jev_status"] == "unavailable"

    def boom_transport(payload: dict[str, object]) -> dict[str, object]:
        raise RuntimeError("network down")

    err_result = judge_anti_fossilization_diff(diff_text, live_jev=True, jev_transport=boom_transport)
    assert err_result["evaluation_source"] == "deterministic_offline_fallback"
    assert err_result["jev_status"] == "error"
    assert "network down" in err_result["fallback_reason"]


def test_strict_mode_blocks_only_flagged_hosted_jev(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path, {"pkg/app.py": "x = 1\n"})
    _create_feature_commit(repo, {"pkg/app.py": "x = 1\ny = 2\n"})

    def flagged_transport(payload: dict[str, object]) -> dict[str, object]:
        return {
            "model": "jev-1.16.0",
            "scores": {
                "hardcoded_or_duplicated_ssot": 0.91,
                "brittle_cement_tests": 0.15,
                "central_switchboard_monolith": 0.10,
            },
        }

    advisory = audit_cellular_taste_diff(
        repo,
        diff_base="main",
        live_jev=True,
        jev_transport=flagged_transport,
        strict=False,
    )
    assert advisory["anti_fossilization_judge"]["evaluation_source"] == "hosted_jev"
    assert advisory["anti_fossilization_judge"]["flagged"] is True
    assert advisory["passed"] is True
    assert advisory["exit_code"] == 0

    blocked = audit_cellular_taste_diff(
        repo,
        diff_base="main",
        live_jev=True,
        jev_transport=flagged_transport,
        strict=True,
    )
    assert blocked["anti_fossilization_judge"]["evaluation_source"] == "hosted_jev"
    assert blocked["anti_fossilization_judge"]["flagged"] is True
    assert blocked["passed"] is False
    assert blocked["exit_code"] == 1
