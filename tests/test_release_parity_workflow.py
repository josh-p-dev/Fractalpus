"""Stdlib-only behavioral tests for scripts/check_release_parity.py."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_release_parity.py"


def _load_parity_module() -> ModuleType:
    module_name = "_check_release_parity_under_test"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return mod


def _write_synthetic_release_repo(
    root: Path,
    *,
    pyproject_version: str = "1.2.3",
    plugin_version: str = "1.2.3",
    badge_version: str = "1.2.3",
    wheel_tag_version: str = "1.2.3",
    wheel_file_version: str = "1.2.3",
    llms_version: str = "1.2.3",
    agent_setup_version: str = "1.2.3",
    changelog_version: str = "1.2.3",
) -> Path:
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "fractalpus"\nversion = "{pyproject_version}"\n',
        encoding="utf-8",
    )
    (root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": plugin_version}) + "\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text(
        f'<img alt="Version: {badge_version}" />\n'
        f"https://example.invalid/releases/download/v{wheel_tag_version}/"
        f"fractalpus-{wheel_file_version}-py3-none-any.whl\n",
        encoding="utf-8",
    )
    (root / "llms.txt").write_text(
        f"# Fractalpus (`{llms_version}`)\n",
        encoding="utf-8",
    )
    (root / "docs" / "AGENT-SETUP.md").write_text(
        f"# Fractalpus (`v{agent_setup_version}`)\n",
        encoding="utf-8",
    )
    (root / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [Unreleased]\n\n## [{changelog_version}]\n",
        encoding="utf-8",
    )
    return root


def test_repo_release_parity_is_clean() -> None:
    mod = _load_parity_module()
    result = mod.check_release_parity(REPO_ROOT)
    assert result["status"] == "ok"
    assert result["exit_code"] == 0
    assert result["mismatches"] == []
    assert isinstance(result["expected_version"], str)
    assert re.fullmatch(r"\d+\.\d+\.\d+", result["expected_version"])
    assert result["summary"]["matches"] >= 1


def test_synthetic_clean_tempdir_passes(tmp_path: Path) -> None:
    mod = _load_parity_module()
    repo = _write_synthetic_release_repo(tmp_path / "clean")
    result = mod.check_release_parity(repo)
    assert result["status"] == "ok"
    assert result["exit_code"] == 0
    assert result["expected_version"] == "1.2.3"
    assert result["mismatches"] == []
    assert result["missing_files"] == []


def test_synthetic_version_mismatch_fails(tmp_path: Path) -> None:
    mod = _load_parity_module()
    repo = _write_synthetic_release_repo(
        tmp_path / "mismatch",
        pyproject_version="2.0.0",
        plugin_version="1.9.0",
        badge_version="2.0.0",
        wheel_tag_version="2.0.0",
        wheel_file_version="1.9.5",
        llms_version="2.0.0",
        agent_setup_version="1.8.0",
        changelog_version="2.0.0",
    )
    result = mod.check_release_parity(repo)
    assert result["status"] == "mismatch"
    assert result["exit_code"] == 1
    assert result["expected_version"] == "2.0.0"

    mismatched_files = {item["file"] for item in result["mismatches"]}
    assert {"plugin.json", "README.md", "docs/AGENT-SETUP.md"} <= mismatched_files
    assert all(item["expected"] == "2.0.0" for item in result["mismatches"])
    assert all(item.get("hint") for item in result["mismatches"])


def test_strict_exit_warns_on_missing_optional_files(tmp_path: Path) -> None:
    mod = _load_parity_module()
    repo = tmp_path / "partial"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "1.2.3"\n',
        encoding="utf-8",
    )

    relaxed = mod.check_release_parity(repo, strict_exit=False)
    assert relaxed["status"] == "ok"
    assert relaxed["exit_code"] == 0
    assert relaxed["missing_files"]

    strict = mod.check_release_parity(repo, strict_exit=True)
    assert strict["status"] == "warning"
    assert strict["exit_code"] == 2
    assert strict["missing_files"] == relaxed["missing_files"]


def test_cli_dry_run_json_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_parity_module()
    exit_code = mod.main(["--repo-root", str(REPO_ROOT), "--dry-run", "--json"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["exit_code"] == 0
    assert payload["mismatches"] == []


def _write_synthetic_living_docs_repo(
    root: Path,
    *,
    live_cli_count: int = 3,
    doc_cli_count: int = 2,
) -> Path:
    """Create a real synthetic repo with a living-docs manifest and real CLI parser."""
    _write_synthetic_release_repo(root)
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    sub_lines = "\n".join(
        f'    sub.add_parser("cmd_{i}", help="Command {i}")'
        for i in range(1, live_cli_count + 1)
    )
    (root / "scripts" / "fractalpus_cli.py").write_text(
        "import argparse\n\n"
        "def build_parser() -> argparse.ArgumentParser:\n"
        "    parser = argparse.ArgumentParser()\n"
        '    sub = parser.add_subparsers(dest="command")\n'
        f"{sub_lines}\n"
        "    return parser\n",
        encoding="utf-8",
    )
    manifest = {
        "schema_version": "1.0",
        "generator": "scripts/sync_living_docs.py",
        "remediation_command": "python -B scripts/sync_living_docs.py --write",
        "version_source": "pyproject.toml",
        "truth_invariants": {"forbidden_phrases": []},
        "docs": [
            {
                "path": "README.md",
                "required": True,
                "version_replacements": [],
                "autogen_blocks": [
                    {
                        "id": "readme_live_metrics",
                        "start_marker": "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->",
                        "end_marker": "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->",
                        "generator": "readme_live_metrics",
                    }
                ],
                "forbidden_stale_live_headings": [],
            },
            {
                "path": "docs/AGENT-SETUP.md",
                "required": True,
                "version_replacements": [
                    {
                        "id": "native_cli_heading",
                        "pattern": r"(?m)^## 4\. Native CLI Reference \(All \d+ Top-Level Commands — v\d+\.\d+\.\d+\)$",
                        "replacement": "## 4. Native CLI Reference (All {cli_count} Top-Level Commands — v{version})",
                        "required": True,
                    }
                ],
                "autogen_blocks": [],
                "forbidden_stale_live_headings": [],
            },
        ],
    }
    (root / "docs" / "LIVING_DOCS_MANIFEST.json").write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )
    readme_text = (root / "README.md").read_text(encoding="utf-8")
    (root / "README.md").write_text(
        readme_text
        + "\n<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->\n"
        + "<!-- placeholder -->\n"
        + "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->\n",
        encoding="utf-8",
    )
    agent_text = (root / "docs" / "AGENT-SETUP.md").read_text(encoding="utf-8")
    (root / "docs" / "AGENT-SETUP.md").write_text(
        agent_text
        + f"\n## 4. Native CLI Reference (All {live_cli_count} Top-Level Commands — v1.2.3)\n",
        encoding="utf-8",
    )
    # Sync README.md autogen block to canonical live values, then rewrite live_cli_count -> doc_cli_count.
    sync_spec = importlib.util.spec_from_file_location(
        "_sync_living_docs_helper",
        REPO_ROOT / "scripts" / "sync_living_docs.py",
    )
    assert sync_spec is not None and sync_spec.loader is not None
    sync_mod = importlib.util.module_from_spec(sync_spec)
    sync_spec.loader.exec_module(sync_mod)
    sync_mod.sync_living_docs(root, write=True)

    if doc_cli_count != live_cli_count:
        synced_readme = (root / "README.md").read_text(encoding="utf-8")
        (root / "README.md").write_text(
            synced_readme.replace(
                f"| `{live_cli_count}` |",
                f"| `{doc_cli_count}` |",
            ),
            encoding="utf-8",
        )
        synced_agent = (root / "docs" / "AGENT-SETUP.md").read_text(encoding="utf-8")
        (root / "docs" / "AGENT-SETUP.md").write_text(
            synced_agent.replace(
                f"All {live_cli_count} Top-Level Commands",
                f"All {doc_cli_count} Top-Level Commands",
            ),
            encoding="utf-8",
        )
    return root


def test_feature_pr_additive_count_drift_is_non_blocking_advisory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("FRACTALPUS_STRICT_DOC_PARITY", raising=False)
    monkeypatch.delenv("GITHUB_REF_TYPE", raising=False)
    mod = _load_parity_module()
    # Live discovered count is 3 while docs still say 2 (additive feature PR).
    repo = _write_synthetic_living_docs_repo(tmp_path / "additive", live_cli_count=3, doc_cli_count=2)

    exit_code = mod.main(["--repo-root", str(repo), "--dry-run", "--json"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["strict"] is False
    assert payload["mismatches"] == []
    assert payload["advisories"]
    assert all(item["code"] == "ADVISORY_SYNC_PENDING" for item in payload["advisories"])
    assert payload["summary"]["advisories"] == len(payload["advisories"])


def test_strict_flag_and_tag_release_fail_closed_on_additive_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("FRACTALPUS_STRICT_DOC_PARITY", raising=False)
    monkeypatch.delenv("GITHUB_REF_TYPE", raising=False)
    mod = _load_parity_module()
    repo = _write_synthetic_living_docs_repo(tmp_path / "strict_additive", live_cli_count=3, doc_cli_count=2)

    # Explicit --strict flag fails closed.
    exit_code = mod.main(["--repo-root", str(repo), "--strict", "--json"])
    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "mismatch"
    assert payload["strict"] is True
    assert payload["mismatches"]
    assert payload["advisories"] == []

    # Automated tag release (GITHUB_REF_TYPE=tag) permits bounded additive count drift
    # (<= MAX_ADDITIVE_COUNT_DELTA) as ADVISORY_SYNC_PENDING so concurrent swarm merges
    # do not brick release.yml.
    monkeypatch.setenv("GITHUB_REF_TYPE", "tag")
    tag_result = mod.check_release_parity(repo)
    assert tag_result["strict"] is False
    assert tag_result["exit_code"] == 0
    assert tag_result["status"] == "ok"
    assert tag_result["mismatches"] == []
    assert tag_result["advisories"]
    assert all(item["code"] == "ADVISORY_SYNC_PENDING" for item in tag_result["advisories"])

    # FRACTALPUS_STRICT_DOC_PARITY=1 still enforces exact parity and fails closed.
    monkeypatch.setenv("FRACTALPUS_STRICT_DOC_PARITY", "1")
    env_strict_result = mod.check_release_parity(repo)
    assert env_strict_result["strict"] is True
    assert env_strict_result["exit_code"] == 1
    assert env_strict_result["status"] == "mismatch"
    assert env_strict_result["mismatches"]
    assert env_strict_result["advisories"] == []


def test_feature_pr_count_regression_and_version_mismatch_still_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_STRICT_DOC_PARITY", raising=False)
    monkeypatch.delenv("GITHUB_REF_TYPE", raising=False)
    mod = _load_parity_module()

    # Count regression: docs say 4, live discovered is 3 -> MUST fail closed.
    reg_repo = _write_synthetic_living_docs_repo(tmp_path / "regression", live_cli_count=3, doc_cli_count=4)
    reg_result = mod.check_release_parity(reg_repo)
    assert reg_result["strict"] is False
    assert reg_result["exit_code"] == 1
    assert reg_result["status"] == "mismatch"
    assert reg_result["mismatches"]
    assert reg_result["advisories"] == []

    # Version mismatch inside living doc -> MUST fail closed even in non-strict mode.
    ver_repo = _write_synthetic_living_docs_repo(tmp_path / "ver_drift", live_cli_count=3, doc_cli_count=2)
    agent_path = ver_repo / "docs" / "AGENT-SETUP.md"
    agent_path.write_text(
        agent_path.read_text(encoding="utf-8").replace("v1.2.3", "v1.2.2"),
        encoding="utf-8",
    )
    ver_result = mod.check_release_parity(ver_repo)
    assert ver_result["exit_code"] == 1
    assert ver_result["status"] == "mismatch"
    assert any(item["file"] == "docs/AGENT-SETUP.md" for item in ver_result["mismatches"])


def _job_script_flags(job: dict, script_path: str) -> set[str]:
    """Extract CLI flags passed to ``script_path`` across all parsed steps of a workflow job."""
    import shlex

    flags: set[str] = set()
    for step in job.get("steps") or []:
        if not isinstance(step, dict):
            continue
        run_cmd = step.get("run") or ""
        for raw_line in run_cmd.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or script_path not in line:
                continue
            try:
                tokens = shlex.split(line)
            except ValueError:
                tokens = line.split()
            if script_path not in tokens:
                continue
            idx = tokens.index(script_path)
            for tok in tokens[idx + 1 :]:
                if tok.startswith("--"):
                    flags.add(tok)
    return flags


def test_release_workflow_blocks_on_windows_live_gate_and_selftests() -> None:
    yaml = pytest.importorskip("yaml")
    workflow_path = REPO_ROOT / ".github" / "workflows" / "release.yml"
    parsed = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    jobs = parsed.get("jobs") or {}

    win_job = jobs.get("verify-windows-live-install-upgrade")
    assert isinstance(win_job, dict), "Missing verify-windows-live-install-upgrade job"
    assert win_job.get("runs-on") == "windows-latest"

    release_job = jobs.get("release")
    assert isinstance(release_job, dict), "Missing release job"
    release_needs = release_job.get("needs") or []
    if isinstance(release_needs, str):
        release_needs = [release_needs]
    assert {"verify-windows-live-install-upgrade"}.issubset(release_needs)

    for job_name, job in (("verify-windows-live-install-upgrade", win_job), ("release", release_job)):
        for script in ("scripts/gh_board.py", "hooks/guard_universal_safety.py"):
            flags = _job_script_flags(job, script)
            assert {"--self-test"}.issubset(flags), (
                f"{job_name} must run {script} --self-test (got flags={sorted(flags)})"
            )

    gate_steps = [
        step
        for step in (win_job.get("steps") or [])
        if isinstance(step, dict) and "install" in (step.get("name") or "").lower() and "swap" in (step.get("name") or "").lower()
    ]
    assert len(gate_steps) == 1, f"Expected 1 Windows live install/swap gate step, got {len(gate_steps)}"
    gate_env = gate_steps[0].get("env") or {}
    assert {"VERSION"}.issubset(gate_env)
    gate_run = gate_steps[0].get("run") or ""
    assert all(
        sym in gate_run
        for sym in ("empty_cwd", "FRACTALPUS_ROOT", "PLUGIN_ROOT", "PYTHONPATH", "_robocopy_mirror", "activate_staged_plugin")
    )
