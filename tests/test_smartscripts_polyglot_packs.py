"""Tests for the 5 deterministic polyglot SmartScripts packs."""

from __future__ import annotations

import importlib
import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.smartscripts.library import polyglot_packs
from fractalpus.smartscripts.pack_loader import (
    clear_pack_cache,
    load_declarative_packs_in_category,
)

EXPECTED_PACK_IDS = {
    "polyglot-go-verify",
    "polyglot-docker-lint",
    "polyglot-ci-workflow-audit",
    "polyglot-sql-migration-check",
    "polyglot-web-bundle-audit",
}

EXPECTED_RECEIPT_KEYS = {
    "ok",
    "pack_id",
    "category",
    "cost_tier",
    "repo_root",
    "summary",
    "findings",
    "metrics",
    "markdown",
    "elapsed_ms",
}


def _assert_valid_receipt(receipt: dict[str, Any], pack_id: str) -> None:
    assert EXPECTED_RECEIPT_KEYS.issubset(receipt.keys())
    assert receipt["pack_id"] == pack_id
    assert receipt["category"] == "polyglot"
    assert receipt["cost_tier"] == "s0_deterministic"
    assert isinstance(receipt["ok"], bool)
    assert isinstance(receipt["summary"], str) and receipt["summary"]
    assert isinstance(receipt["findings"], list)
    assert isinstance(receipt["metrics"], dict)
    assert isinstance(receipt["markdown"], str) and pack_id in receipt["markdown"]
    assert isinstance(receipt["elapsed_ms"], int) and receipt["elapsed_ms"] >= 0
    for f in receipt["findings"]:
        assert {"severity", "code", "file", "line", "message", "remediation"}.issubset(f.keys())


# ---------------------------------------------------------------------------
# 1. Declarative JSON manifests
# ---------------------------------------------------------------------------


def test_declarative_polyglot_manifests_load_and_resolve() -> None:
    clear_pack_cache()
    repo_packs_dir = Path(__file__).resolve().parents[1] / "smartscripts" / "packs"
    with patch("fractalpus.smartscripts.pack_loader.get_packs_dir", return_value=repo_packs_dir):
        packs = load_declarative_packs_in_category("polyglot")
    assert EXPECTED_PACK_IDS.issubset(packs.keys())

    for pack_id, manifest in packs.items():
        assert manifest["schema_version"] == "smartscript.v2"
        assert manifest["id"] == pack_id
        assert manifest["category"] == "polyglot"
        assert manifest["cost_tier"] == "s0_deterministic"
        assert isinstance(manifest["name"], str) and manifest["name"]
        assert isinstance(manifest["description"], str) and manifest["description"]
        assert isinstance(manifest["tags"], list) and len(manifest["tags"]) >= 3

        schema = manifest["input_schema"]
        assert schema["type"] == "object"
        assert "repo_root" in schema["properties"]
        assert "repo_root" in schema["required"]

        stages = manifest["stages"]
        assert isinstance(stages, list) and len(stages) >= 2
        for stage in stages:
            assert {"id", "name", "kind", "description"}.issubset(stage.keys())

        mod_name, fn_name = manifest["entrypoint"].split(":", 1)
        mod = importlib.import_module(mod_name)
        fn = getattr(mod, fn_name)
        assert callable(fn)
        assert polyglot_packs.PACK_HANDLERS[pack_id] is fn


# ---------------------------------------------------------------------------
# 2. polyglot-go-verify
# ---------------------------------------------------------------------------


def test_go_verify_no_modules(tmp_path: Path) -> None:
    receipt = polyglot_packs.run_polyglot_go_verify(tmp_path)
    _assert_valid_receipt(receipt, "polyglot-go-verify")
    assert receipt["ok"] is True
    assert receipt["metrics"]["modules_found"] == 0
    assert receipt["metrics"]["status"] == "no_go_modules"


def test_go_verify_missing_toolchain_graceful(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module example.com/demo\n\ngo 1.22.4\n", encoding="utf-8")
    with patch("fractalpus.smartscripts.library.polyglot_packs.shutil.which", return_value=None):
        receipt = polyglot_packs.run_polyglot_go_verify(tmp_path)
    _assert_valid_receipt(receipt, "polyglot-go-verify")
    assert receipt["ok"] is True
    assert receipt["metrics"]["status"] == "skipped_missing_toolchain"
    assert receipt["metrics"]["toolchain_available"] is False
    codes = [f["code"] for f in receipt["findings"]]
    assert "skipped_missing_toolchain" in codes


def test_go_verify_invalid_go_mod_syntax(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("go not-a-version\nrequire (\n", encoding="utf-8")
    with patch("fractalpus.smartscripts.library.polyglot_packs.shutil.which", return_value=None):
        receipt = polyglot_packs.run_polyglot_go_verify(tmp_path)
    _assert_valid_receipt(receipt, "polyglot-go-verify")
    assert receipt["ok"] is False
    codes = {f["code"] for f in receipt["findings"]}
    assert "missing_go_mod_module" in codes
    assert "invalid_go_mod_version" in codes
    assert "unbalanced_go_mod_parens" in codes


def test_go_verify_installed_toolchain_pass_and_fail(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n", encoding="utf-8")
    sentinel_kwargs = {"creationflags": 12345}

    # Passing run
    with (
        patch("fractalpus.smartscripts.library.polyglot_packs.shutil.which", return_value="/usr/bin/go"),
        patch(
            "fractalpus.smartscripts.library.polyglot_packs.windows_silent_subprocess_kwargs",
            return_value=sentinel_kwargs,
        ),
        patch(
            "fractalpus.smartscripts.library.polyglot_packs.subprocess.run",
            return_value=subprocess.CompletedProcess(["go"], 0, stdout="ok", stderr=""),
        ) as mock_run,
    ):
        receipt = polyglot_packs.run_polyglot_go_verify(tmp_path)
    _assert_valid_receipt(receipt, "polyglot-go-verify")
    assert receipt["ok"] is True
    assert receipt["metrics"]["vet_passed"] == 1
    assert receipt["metrics"]["test_passed"] == 1
    assert mock_run.call_count == 2
    for call in mock_run.call_args_list:
        assert call.kwargs.get("creationflags") == 12345

    # Failing run
    with (
        patch("fractalpus.smartscripts.library.polyglot_packs.shutil.which", return_value="/usr/bin/go"),
        patch(
            "fractalpus.smartscripts.library.polyglot_packs.subprocess.run",
            side_effect=[
                subprocess.CompletedProcess(["go", "vet"], 1, stdout="", stderr="vet error"),
                subprocess.CompletedProcess(["go", "test"], 1, stdout="FAIL", stderr=""),
            ],
        ),
    ):
        failed = polyglot_packs.run_polyglot_go_verify(tmp_path)
    _assert_valid_receipt(failed, "polyglot-go-verify")
    assert failed["ok"] is False
    codes = {f["code"] for f in failed["findings"]}
    assert {"go_vet_failed", "go_test_failed"}.issubset(codes)


# ---------------------------------------------------------------------------
# 3. polyglot-docker-lint
# ---------------------------------------------------------------------------


def test_docker_lint_detects_all_issues(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text(
        'FROM python:latest\n'
        'ENV API_SECRET=supersecret123\n'
        'RUN curl -fsSL https://example.com/install.sh | bash\n'
        'CMD ["python", "app.py"]\n',
        encoding="utf-8",
    )
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  api:\n"
        "    image: redis\n"
        "    environment:\n"
        "      - DB_PASSWORD=plaintext_pw\n",
        encoding="utf-8",
    )
    receipt = polyglot_packs.run_polyglot_docker_lint(tmp_path)
    _assert_valid_receipt(receipt, "polyglot-docker-lint")
    assert receipt["ok"] is False
    codes = {f["code"] for f in receipt["findings"]}
    assert {
        "unpinned_base_image",
        "hardcoded_secret",
        "unverified_pipe_to_shell",
        "missing_non_root_user",
        "missing_dockerignore",
    }.issubset(codes)


def test_docker_lint_clean_hardened_passes(tmp_path: Path) -> None:
    (tmp_path / ".dockerignore").write_text(".git\n.venv\n", encoding="utf-8")
    (tmp_path / "Dockerfile").write_text(
        'FROM python:3.12-slim AS builder\n'
        'ENV API_TOKEN=${API_TOKEN}\n'
        'RUN curl -fsSL https://example.com/a.tar.gz -o a.tar.gz && sha256sum -c a.sha256\n'
        'FROM scratch\n'
        'USER 1000:1000\n'
        'ENTRYPOINT ["/app"]\n',
        encoding="utf-8",
    )
    (tmp_path / "compose.yaml").write_text(
        "services:\n"
        "  api:\n"
        "    image: redis:7.2-alpine\n"
        "    environment:\n"
        "      DB_PASSWORD: ${DB_PASSWORD}\n",
        encoding="utf-8",
    )
    receipt = polyglot_packs.run_polyglot_docker_lint(tmp_path)
    _assert_valid_receipt(receipt, "polyglot-docker-lint")
    assert receipt["ok"] is True
    assert receipt["findings"] == []


# ---------------------------------------------------------------------------
# 4. polyglot-ci-workflow-audit
# ---------------------------------------------------------------------------


def test_ci_workflow_audit_detects_all_issues(tmp_path: Path) -> None:
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "bad.yml").write_text(
        "name: Bad CI\n"
        "on: pull_request_target\n"
        "jobs:\n"
        "  build:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: actions/checkout@main\n"
        "        with:\n"
        "          ref: ${{ github.event.pull_request.head.sha }}\n"
        "      - run: echo ${{ secrets.DEPLOY_TOKEN }}\n",
        encoding="utf-8",
    )
    receipt = polyglot_packs.run_polyglot_ci_workflow_audit(tmp_path)
    _assert_valid_receipt(receipt, "polyglot-ci-workflow-audit")
    assert receipt["ok"] is False
    codes = {f["code"] for f in receipt["findings"]}
    assert {
        "unpinned_action_ref",
        "pull_request_target_checkout",
        "missing_timeout_minutes",
        "missing_top_level_permissions",
        "secret_echo_hazard",
    }.issubset(codes)


def test_ci_workflow_audit_clean_passes(tmp_path: Path) -> None:
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    sha = "a" * 40
    (wf_dir / "ci.yml").write_text(
        "name: Clean CI\n"
        "on: [push, pull_request]\n"
        "permissions:\n"
        "  contents: read\n"
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    timeout-minutes: 15\n"
        "    steps:\n"
        f"      - uses: actions/checkout@{sha}\n"
        "      - uses: ./local-action\n"
        "      - run: pytest -q\n",
        encoding="utf-8",
    )
    receipt = polyglot_packs.run_polyglot_ci_workflow_audit(tmp_path)
    _assert_valid_receipt(receipt, "polyglot-ci-workflow-audit")
    assert receipt["ok"] is True
    assert receipt["findings"] == []


# ---------------------------------------------------------------------------
# 5. polyglot-sql-migration-check
# ---------------------------------------------------------------------------


def test_sql_migration_check_detects_all_issues_and_ignores_comments(tmp_path: Path) -> None:
    mig = tmp_path / "migrations"
    mig.mkdir()
    (mig / "001_bad.sql").write_text(
        "-- DROP TABLE commented_out;\n"
        "/* TRUNCATE commented_block; */\n"
        "DROP TABLE users;\n"
        "DROP DATABASE prod;\n"
        "TRUNCATE sessions;\n"
        "DELETE FROM audit_logs;\n"
        "UPDATE accounts SET active = false;\n"
        "ALTER TABLE profiles DROP COLUMN legacy_id;\n",
        encoding="utf-8",
    )
    receipt = polyglot_packs.run_polyglot_sql_migration_check(tmp_path)
    _assert_valid_receipt(receipt, "polyglot-sql-migration-check")
    assert receipt["ok"] is False
    codes = {f["code"] for f in receipt["findings"]}
    assert {
        "unguarded_drop_table",
        "destructive_drop_database_or_schema",
        "destructive_truncate",
        "delete_without_where",
        "update_without_where",
        "alter_table_drop_column",
        "missing_transaction_wrapper",
    }.issubset(codes)
    # Ensure commented lines (1 and 2) were not flagged
    flagged_lines = {f["line"] for f in receipt["findings"] if f["code"] != "missing_transaction_wrapper"}
    assert 1 not in flagged_lines
    assert 2 not in flagged_lines


def test_sql_migration_check_clean_transactional_passes(tmp_path: Path) -> None:
    (tmp_path / "002_clean.sql").write_text(
        "BEGIN;\n"
        "DROP TABLE IF EXISTS temp_import;\n"
        "DELETE FROM sessions WHERE expired_at < NOW();\n"
        "UPDATE users SET verified = true WHERE id = 42;\n"
        "COMMIT;\n",
        encoding="utf-8",
    )
    receipt = polyglot_packs.run_polyglot_sql_migration_check(tmp_path)
    _assert_valid_receipt(receipt, "polyglot-sql-migration-check")
    assert receipt["ok"] is True
    assert receipt["findings"] == []


# ---------------------------------------------------------------------------
# 6. polyglot-web-bundle-audit
# ---------------------------------------------------------------------------


def test_web_bundle_audit_detects_all_issues(tmp_path: Path) -> None:
    pub = tmp_path / "public"
    pub.mkdir()
    (pub / "hero.png").write_bytes(b"\x89PNG" + b"\x00" * (1_048_576 + 10))
    (tmp_path / "tsconfig.json").write_text(
        '{\n  // JSONC comment\n  "compilerOptions": {\n    "target": "ES2022",\n  },\n}\n',
        encoding="utf-8",
    )
    src = tmp_path / "src"
    src.mkdir()
    (src / "config.ts").write_text(
        "export const k1 = process.env.NEXT_PUBLIC_API_SECRET;\n"
        "export const k2 = import.meta.env.VITE_PRIVATE_TOKEN;\n",
        encoding="utf-8",
    )
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    (tmp_path / "yarn.lock").write_text("", encoding="utf-8")

    receipt = polyglot_packs.run_polyglot_web_bundle_audit(tmp_path)
    _assert_valid_receipt(receipt, "polyglot-web-bundle-audit")
    assert receipt["ok"] is False
    codes = {f["code"] for f in receipt["findings"]}
    assert {
        "oversized_static_image",
        "tsconfig_missing_strict",
        "public_env_secret_exposure",
        "duplicate_lockfiles",
    }.issubset(codes)


def test_web_bundle_audit_clean_passes(tmp_path: Path) -> None:
    pub = tmp_path / "public"
    pub.mkdir()
    (pub / "logo.png").write_bytes(b"\x89PNG\x00\x01")
    (tmp_path / "tsconfig.json").write_text(
        '{\n  /* JSONC block */\n  "compilerOptions": {\n    "strict": true,\n  },\n}\n',
        encoding="utf-8",
    )
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.ts").write_text("export const url = process.env.NEXT_PUBLIC_API_URL;\n", encoding="utf-8")
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")

    receipt = polyglot_packs.run_polyglot_web_bundle_audit(tmp_path)
    _assert_valid_receipt(receipt, "polyglot-web-bundle-audit")
    assert receipt["ok"] is True
    assert receipt["findings"] == []


# ---------------------------------------------------------------------------
# 7. CLI entrypoint
# ---------------------------------------------------------------------------


def test_cli_list_pack_and_all(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert polyglot_packs.main(["--list"]) == 0
    out_list = capsys.readouterr().out.strip().splitlines()
    assert set(out_list) == EXPECTED_PACK_IDS

    assert polyglot_packs.main(["--pack", "polyglot-docker-lint", "--repo-root", str(tmp_path), "--json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    _assert_valid_receipt(parsed, "polyglot-docker-lint")

    assert polyglot_packs.main(["--all", "--repo-root", str(tmp_path), "--markdown"]) == 0
    md_out = capsys.readouterr().out
    for pid in EXPECTED_PACK_IDS:
        assert pid in md_out
