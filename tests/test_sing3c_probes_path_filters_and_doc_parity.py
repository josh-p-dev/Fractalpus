"""Tests for SING-3C (#9731): path-filter-aware probes & advisory living-doc parity."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.autopilot.proprioception.probes import (
    _classify_pr_trigger,
    _extract_pr_workflow_jobs,
    _extract_pr_workflow_jobs_classified,
    _probe_ci_latency_gate,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_wf(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


class TestPathFilterAwareWorkflowExtraction:
    def test_scalar_on_pull_request_is_unconditional(self, tmp_path: Path) -> None:
        wf = _write_wf(
            tmp_path,
            "scalar.yml",
            "name: Scalar\non: pull_request\njobs:\n  gate:\n    runs-on: ubuntu-latest\n",
        )
        assert _classify_pr_trigger(wf.read_text(encoding="utf-8")) == (True, False)
        assert _extract_pr_workflow_jobs_classified(wf) == (["gate"], [])
        assert _extract_pr_workflow_jobs(wf) == ["gate"]

    def test_inline_list_with_pr_is_unconditional(self, tmp_path: Path) -> None:
        wf = _write_wf(
            tmp_path,
            "inline.yml",
            "name: Inline\non: [push, pull_request]\njobs:\n  fast:\n    runs-on: ubuntu-latest\n",
        )
        assert _extract_pr_workflow_jobs_classified(wf) == (["fast"], [])
        assert _extract_pr_workflow_jobs(wf) == ["fast"]

    def test_block_list_with_pr_is_unconditional(self, tmp_path: Path) -> None:
        wf = _write_wf(
            tmp_path,
            "list.yml",
            "name: List\non:\n  - push\n  - pull_request\njobs:\n  check:\n    runs-on: ubuntu-latest\n",
        )
        assert _extract_pr_workflow_jobs_classified(wf) == (["check"], [])
        assert _extract_pr_workflow_jobs(wf) == ["check"]

    def test_path_filtered_pr_workflow_is_separated(self, tmp_path: Path) -> None:
        wf = _write_wf(
            tmp_path,
            "blood.yml",
            (
                "name: Blood CI\n"
                "on:\n"
                "  pull_request:\n"
                "    paths:\n"
                "      - 'native/**'\n"
                "  push:\n"
                "    branches: [main]\n"
                "jobs:\n"
                "  native-pr:\n"
                "    runs-on: ubuntu-latest\n"
                "  native-lint:\n"
                "    runs-on: ubuntu-latest\n"
            ),
        )
        assert _classify_pr_trigger(wf.read_text(encoding="utf-8")) == (True, True)
        assert _extract_pr_workflow_jobs_classified(wf) == ([], ["native-pr", "native-lint"])
        assert _extract_pr_workflow_jobs(wf) == []
        assert _extract_pr_workflow_jobs(wf, include_path_filtered=True) == [
            "native-pr",
            "native-lint",
        ]

    def test_branches_without_paths_remains_unconditional(self, tmp_path: Path) -> None:
        wf = _write_wf(
            tmp_path,
            "branches.yml",
            (
                "name: Branches\n"
                "on:\n"
                "  pull_request:\n"
                "    branches:\n"
                "      - main\n"
                "jobs:\n"
                "  always:\n"
                "    runs-on: ubuntu-latest\n"
            ),
        )
        assert _extract_pr_workflow_jobs_classified(wf) == (["always"], [])

    def test_mixed_path_filtered_and_unconditional_pr_triggers(self, tmp_path: Path) -> None:
        wf = _write_wf(
            tmp_path,
            "mixed.yml",
            (
                "name: Mixed\n"
                "on:\n"
                "  pull_request:\n"
                "    paths:\n"
                "      - 'docs/**'\n"
                "  pull_request_target:\n"
                "    branches:\n"
                "      - main\n"
                "jobs:\n"
                "  label:\n"
                "    runs-on: ubuntu-latest\n"
            ),
        )
        assert _classify_pr_trigger(wf.read_text(encoding="utf-8")) == (True, False)
        assert _extract_pr_workflow_jobs_classified(wf) == (["label"], [])

    def test_push_only_workflow_is_ignored(self, tmp_path: Path) -> None:
        wf = _write_wf(
            tmp_path,
            "push_only.yml",
            "name: PushOnly\non:\n  push:\n    branches: [main]\njobs:\n  deploy:\n    runs-on: ubuntu-latest\n",
        )
        assert _classify_pr_trigger(wf.read_text(encoding="utf-8")) == (False, False)
        assert _extract_pr_workflow_jobs_classified(wf) == ([], [])

    def test_real_repo_workflows_unconditional_count_within_budget(self, tmp_path: Path) -> None:
        wf_dir = REPO_ROOT / ".github" / "workflows"
        assert wf_dir.is_dir()

        sig = _probe_ci_latency_gate(REPO_ROOT, tmp_path)
        assert sig.metrics["pr_job_count"] <= 2, f"Unexpected bloat: {sig.metrics}"
        assert sig.metrics["path_filtered_job_count"] > 0
        assert not any(b.startswith("pr_job_count=") for b in sig.metrics["breaches"])

        blood_ci = wf_dir / "blood-ci.yml"
        if blood_ci.is_file():
            assert _extract_pr_workflow_jobs(blood_ci) == []
            assert _extract_pr_workflow_jobs(blood_ci, include_path_filtered=True) != []


def _run_parity(repo_root: Path, *extra_args: str) -> tuple[int, dict]:
    script = REPO_ROOT / "scripts" / "check_release_parity.py"
    proc = subprocess.run(
        [sys.executable, "-B", str(script), "--repo-root", str(repo_root), "--json", *extra_args],
        capture_output=True,
        text=True,
        check=False,
    )
    payload = json.loads(proc.stdout)
    return proc.returncode, payload


def _seed_stale_parity_repo(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.2.3"\n',
        encoding="utf-8",
    )
    (tmp_path / "plugin.json").write_text(
        json.dumps({"name": "demo", "version": "1.2.3"}),
        encoding="utf-8",
    )
    (tmp_path / "README.md").write_text(
        '# Demo\n<img alt="Version: 1.2.3" src="https://example.com/badge.svg">\n',
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.2.3]\n- init\n",
        encoding="utf-8",
    )
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "AGENT-SETUP.md").write_text(
        (
            "# Fractalpus (`v1.2.3`)\n\n"
            "## 4. Native CLI Reference (All 10 Top-Level Commands)\n\n"
            "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:START -->\n"
            "### Complete Auto-Generated CLI Command Index (`10` Commands)\n"
            "`a` · `b`\n"
            "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:END -->\n"
        ),
        encoding="utf-8",
    )
    (tmp_path / "llms.txt").write_text(
        "# Fractalpus (`1.2.3`)\n\n## 20 Top-Level CLI Commands\n",
        encoding="utf-8",
    )
    return tmp_path


class TestCheckReleaseParityAdvisoryDocs:
    def test_advisory_docs_warns_without_failing_on_stale_counts(self, tmp_path: Path) -> None:
        _seed_stale_parity_repo(tmp_path)

        # Strict mode MUST fail on contradictory CLI counts.
        strict_rc, strict_data = _run_parity(tmp_path, "--strict")
        assert strict_rc == 1
        assert strict_data["status"] == "mismatch"
        assert any(
            m["label"] == "doc.drift.contradictory_cli_count" for m in strict_data["mismatches"]
        )

        # --strict takes precedence even if --advisory-docs is also passed.
        both_rc, _ = _run_parity(tmp_path, "--strict", "--advisory-docs")
        assert both_rc == 1

        # --advisory-docs downgrades stale doc counts to warnings with exit 0.
        adv_rc, adv_data = _run_parity(tmp_path, "--advisory-docs")
        assert adv_rc == 0
        assert adv_data["status"] == "ok"
        assert adv_data["mismatches"] == []
        assert any(
            a["label"] == "doc.drift.contradictory_cli_count"
            and a.get("code") == "ADVISORY_SYNC_PENDING"
            for a in adv_data["advisories"]
        )

    def test_advisory_docs_still_fails_on_version_mismatch(self, tmp_path: Path) -> None:
        _seed_stale_parity_repo(tmp_path)
        (tmp_path / "plugin.json").write_text(
            json.dumps({"name": "demo", "version": "9.9.9"}),
            encoding="utf-8",
        )
        rc, data = _run_parity(tmp_path, "--advisory-docs")
        assert rc == 1
        assert data["status"] == "mismatch"
        assert any(m["file"] == "plugin.json" for m in data["mismatches"])

    def test_live_repo_advisory_docs_exits_zero_and_owned_docs_synced(self) -> None:
        rc, data = _run_parity(REPO_ROOT, "--dry-run", "--advisory-docs")
        assert rc == 0, f"Expected exit 0 with --advisory-docs, got {data['mismatches']}"
        assert data["status"] == "ok"
        assert data["mismatches"] == []
        # Any concurrent-merge living-doc count drift in owned docs must be advisory only.
        owned_hard_mismatches = [
            item
            for item in data.get("mismatches", [])
            if item.get("file") in {"docs/AGENT-SETUP.md", "llms.txt"}
        ]
        assert owned_hard_mismatches == []
