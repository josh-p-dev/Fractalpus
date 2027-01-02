"""Anti-monkey-paw behavioral tests for WIRE-4 (#9849) private-repo cloud CI shield."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus import incremental_ci
from fractalpus.commands import discover_commands
from fractalpus.commands.ci_local_runner_cmd import cmd_ci, register_parser
from fractalpus.doctor_cells import build_check_registry
from fractalpus.doctor_cells.private_ci_shield import (
    CHECK_ID,
    PRIVATE_CLOUD_CI_BILLING_RISK,
    _extract_workflow_triggers,
    build_pre_push_hook_block,
    check_private_cloud_ci_billing,
    scan_private_cloud_ci_billing_risk,
    setup_local_runner,
)


def _write_repo_file(repo: Path, rel: str, content: str) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _make_private_config(repo: Path) -> None:
    _write_repo_file(
        repo,
        ".ops/fractalpus.json",
        json.dumps({"github": {"visibility": "private"}}),
    )


def _make_public_config(repo: Path) -> None:
    _write_repo_file(
        repo,
        ".ops/fractalpus.json",
        json.dumps({"github": {"visibility": "public"}}),
    )


class TestPrivateCloudCiBillingDetector:
    def test_private_repo_ubuntu_on_push_and_pr_triggers_risk(self, tmp_path: Path) -> None:
        _make_private_config(tmp_path)
        _write_repo_file(
            tmp_path,
            ".github/workflows/ci.yml",
            (
                "name: CI\n"
                "on:\n"
                "  push:\n"
                "    branches: [main]\n"
                "  pull_request:\n"
                "jobs:\n"
                "  test:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: pytest\n"
            ),
        )

        result = scan_private_cloud_ci_billing_risk(tmp_path, env={})
        assert result["ok"] is False
        assert result["code"] == PRIVATE_CLOUD_CI_BILLING_RISK
        assert result["visibility"] == "private"
        assert result["workflows_scanned"] == 1
        assert len(result["findings"]) == 1
        finding = result["findings"][0]
        assert finding["workflow"] == ".github/workflows/ci.yml"
        assert finding["job"] == "test"
        assert finding["billable_runners"] == ["ubuntu-latest"]
        assert finding["triggers"] == ["push", "pull_request"]
        assert result["remediation"].startswith("Switch private-repo CI to $0 local execution:")

        # Doctor cell surface must agree and auto-register
        registry = build_check_registry()
        assert CHECK_ID in registry
        check = check_private_cloud_ci_billing(tmp_path)
        assert check["id"] == CHECK_ID
        assert check["severity"] == "WARN"
        assert check["status"] == "warn"
        assert check["fixable"] is True
        assert PRIVATE_CLOUD_CI_BILLING_RISK in check["symptom"]

    def test_private_repo_matrix_hosted_runners_triggers_risk(self, tmp_path: Path) -> None:
        _make_private_config(tmp_path)
        _write_repo_file(
            tmp_path,
            ".github/workflows/matrix.yaml",
            (
                "name: Matrix\n"
                "on: [push, pull_request]\n"
                "jobs:\n"
                "  build:\n"
                "    strategy:\n"
                "      matrix:\n"
                "        os: [ubuntu-latest, windows-latest]\n"
                "    runs-on: ${{ matrix.os }}\n"
                "    steps:\n"
                "      - run: echo hi\n"
            ),
        )

        result = incremental_ci.check_private_repo_ci_billing(tmp_path, env={})
        assert result["ok"] is False
        assert result["code"] == PRIVATE_CLOUD_CI_BILLING_RISK
        assert result["findings"][0]["billable_runners"] == [
            "ubuntu-latest",
            "windows-latest",
        ]

    def test_public_repo_with_hosted_runner_passes_cleanly(self, tmp_path: Path) -> None:
        _make_public_config(tmp_path)
        _write_repo_file(
            tmp_path,
            ".github/workflows/ci.yml",
            (
                "name: CI\n"
                "on: [push, pull_request]\n"
                "jobs:\n"
                "  test:\n"
                "    runs-on: macos-latest\n"
                "    steps:\n"
                "      - run: pytest\n"
            ),
        )

        result = scan_private_cloud_ci_billing_risk(tmp_path, env={})
        assert result["ok"] is True
        assert result["code"] is None
        assert result["visibility"] == "public"
        assert result["findings"] == []

        check = check_private_cloud_ci_billing(tmp_path)
        assert check["status"] == "ok"

    def test_private_repo_self_hosted_and_label_list_pass_cleanly(self, tmp_path: Path) -> None:
        _make_private_config(tmp_path)
        _write_repo_file(
            tmp_path,
            ".github/workflows/ci.yml",
            (
                "name: CI\n"
                "on: [push, pull_request]\n"
                "jobs:\n"
                "  direct:\n"
                "    runs-on: self-hosted\n"
                "    steps:\n"
                "      - run: pytest\n"
                "  labeled:\n"
                "    runs-on: [self-hosted, linux, x64]\n"
                "    steps:\n"
                "      - run: pytest\n"
            ),
        )

        result = scan_private_cloud_ci_billing_risk(tmp_path, env={})
        assert result["ok"] is True
        assert result["findings"] == []
        assert check_private_cloud_ci_billing(tmp_path)["status"] == "ok"

    def test_private_repo_workflow_dispatch_only_passes_cleanly(self, tmp_path: Path) -> None:
        _make_private_config(tmp_path)
        _write_repo_file(
            tmp_path,
            ".github/workflows/manual.yml",
            (
                "name: Manual\n"
                "on:\n"
                "  workflow_dispatch:\n"
                "jobs:\n"
                "  test:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: pytest\n"
            ),
        )

        result = scan_private_cloud_ci_billing_risk(tmp_path, env={})
        assert result["ok"] is True
        assert result["findings"] == []

    def test_env_and_explicit_visibility_override(self, tmp_path: Path) -> None:
        _write_repo_file(
            tmp_path,
            ".github/workflows/ci.yml",
            (
                "name: CI\n"
                "on: push\n"
                "jobs:\n"
                "  test:\n"
                "    runs-on: windows-2022\n"
            ),
        )
        # Unknown visibility passes cleanly offline
        assert scan_private_cloud_ci_billing_risk(tmp_path, env={})["ok"] is True
        # Env variable activates private detection
        env_res = scan_private_cloud_ci_billing_risk(
            tmp_path, env={"FRACTALPUS_REPO_VISIBILITY": "private"}
        )
        assert env_res["ok"] is False
        assert env_res["code"] == PRIVATE_CLOUD_CI_BILLING_RISK
        # Explicit public overrides env
        pub_res = scan_private_cloud_ci_billing_risk(
            tmp_path,
            visibility="public",
            env={"FRACTALPUS_REPO_VISIBILITY": "private"},
        )
        assert pub_res["ok"] is True


class TestSetupLocalRunnerGenerator:
    def test_workflow_dispatch_mode_is_idempotent_and_clears_risk(self, tmp_path: Path) -> None:
        _make_private_config(tmp_path)
        wf_path = _write_repo_file(
            tmp_path,
            ".github/workflows/ci.yml",
            (
                "name: CI\n"
                "on:\n"
                "  push:\n"
                "    branches: [main]\n"
                "  pull_request:\n"
                "jobs:\n"
                "  test:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: pytest\n"
            ),
        )
        hook_path = _write_repo_file(
            tmp_path,
            ".githooks/pre-push",
            "#!/usr/bin/env sh\necho existing-hook\n",
        )

        first = setup_local_runner(tmp_path, mode="workflow-dispatch", env={})
        assert first["ok"] is True
        assert first["skipped"] is False
        assert first["modified_workflows"] == [".github/workflows/ci.yml"]
        wf_after_first = wf_path.read_text(encoding="utf-8")
        hook_after_first = hook_path.read_text(encoding="utf-8")
        setup_md = (tmp_path / ".ops" / "ci-local-runner" / "SETUP.md").read_text(
            encoding="utf-8"
        )

        parsed_triggers = _extract_workflow_triggers(wf_after_first.splitlines())
        assert parsed_triggers == ["workflow_dispatch"]
        assert hook_after_first.splitlines()[1] == "echo existing-hook"
        assert hook_after_first.count(build_pre_push_hook_block()) == 1
        assert setup_md.startswith("# $0 Private-Repo CI Setup")

        # Risk is now cleared
        assert scan_private_cloud_ci_billing_risk(tmp_path, env={})["ok"] is True

        # Second run is byte-identical & idempotent
        second = incremental_ci.setup_local_ci_runner(
            tmp_path, mode="workflow-dispatch", env={}
        )
        assert second["modified_workflows"] == []
        assert second["unchanged_workflows"] == [".github/workflows/ci.yml"]
        assert wf_path.read_text(encoding="utf-8") == wf_after_first
        assert hook_path.read_text(encoding="utf-8") == hook_after_first

    def test_self_hosted_mode_converts_matrix_and_clears_risk(self, tmp_path: Path) -> None:
        _make_private_config(tmp_path)
        wf_path = _write_repo_file(
            tmp_path,
            ".github/workflows/ci.yml",
            (
                "name: CI\n"
                "on: [push, pull_request]\n"
                "jobs:\n"
                "  test:\n"
                "    strategy:\n"
                "      matrix:\n"
                "        os: [ubuntu-latest, windows-latest]\n"
                "    runs-on: ${{ matrix.os }}\n"
                "  block:\n"
                "    runs-on:\n"
                "      - ubuntu-24.04\n"
            ),
        )

        first = setup_local_runner(tmp_path, mode="self-hosted", env={})
        assert first["modified_workflows"] == [".github/workflows/ci.yml"]
        wf_after_first = wf_path.read_text(encoding="utf-8")
        assert wf_after_first.count("runs-on: self-hosted") == 2
        assert scan_private_cloud_ci_billing_risk(tmp_path, env={})["ok"] is True

        second = setup_local_runner(tmp_path, mode="self-hosted", env={})
        assert second["modified_workflows"] == []
        assert wf_path.read_text(encoding="utf-8") == wf_after_first

    def test_dry_run_makes_zero_writes(self, tmp_path: Path) -> None:
        _make_private_config(tmp_path)
        original = "name: CI\non: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
        wf_path = _write_repo_file(tmp_path, ".github/workflows/ci.yml", original)

        res = setup_local_runner(tmp_path, mode="self-hosted", dry_run=True, env={})
        assert res["dry_run"] is True
        assert res["modified_workflows"] == [".github/workflows/ci.yml"]
        assert wf_path.read_text(encoding="utf-8") == original
        assert not (tmp_path / ".githooks" / "pre-push").exists()
        assert not (tmp_path / ".ops" / "ci-local-runner" / "SETUP.md").exists()

    def test_public_repo_protected_unless_forced(self, tmp_path: Path) -> None:
        _make_public_config(tmp_path)
        original = "name: CI\non: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
        wf_path = _write_repo_file(tmp_path, ".github/workflows/ci.yml", original)

        skipped = setup_local_runner(tmp_path, mode="workflow-dispatch", env={})
        assert skipped["skipped"] is True
        assert skipped["reason"] == "public_repo_protected"
        assert wf_path.read_text(encoding="utf-8") == original

        forced = setup_local_runner(
            tmp_path, mode="workflow-dispatch", force=True, env={}
        )
        assert forced["skipped"] is False
        assert _extract_workflow_triggers(wf_path.read_text(encoding="utf-8").splitlines()) == [
            "workflow_dispatch"
        ]

    def test_invalid_mode_raises_value_error(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="Unsupported mode"):
            setup_local_runner(tmp_path, mode="bogus")


class TestCiCommandCellWiring:
    def test_ci_command_auto_registers_and_runs_subcommands(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        registry = discover_commands()
        ci_spec = registry.get("ci")
        assert ci_spec is not None
        assert ci_spec.group == "ship"

        _make_private_config(tmp_path)
        _write_repo_file(
            tmp_path,
            ".github/workflows/ci.yml",
            "name: CI\non: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n",
        )

        parser = argparse.ArgumentParser(prog="fractalpus")
        subs = parser.add_subparsers(dest="command")
        ci_parser = register_parser(subs)

        # Preserve existing `fractalpus ci` subcommands alongside new ones
        ci_choices: set[str] = set()
        for action in ci_parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                ci_choices.update(action.choices.keys())
        assert {"affected", "local", "graph", "setup-local-runner", "billing-check"} <= ci_choices

        # billing-check --strict returns 1 when risk exists
        args_risk = parser.parse_args(
            ["ci", "billing-check", "--repo", str(tmp_path), "--strict", "--json"]
        )
        assert cmd_ci(args_risk) == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["code"] == PRIVATE_CLOUD_CI_BILLING_RISK

        # setup-local-runner clears the risk
        args_setup = parser.parse_args(
            [
                "ci",
                "setup-local-runner",
                "--repo",
                str(tmp_path),
                "--mode",
                "workflow-dispatch",
                "--json",
            ]
        )
        assert cmd_ci(args_setup) == 0
        setup_payload = json.loads(capsys.readouterr().out)
        assert setup_payload["modified_workflows"] == [".github/workflows/ci.yml"]

        # billing-check --strict now returns 0
        args_clean = parser.parse_args(
            ["ci", "billing-check", "--repo", str(tmp_path), "--strict", "--json"]
        )
        assert cmd_ci(args_clean) == 0
        clean_payload = json.loads(capsys.readouterr().out)
        assert clean_payload["ok"] is True
