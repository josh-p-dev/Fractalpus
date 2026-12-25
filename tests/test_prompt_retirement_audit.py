"""Unit and integration tests for benchmarks/prompt_retirement_audit.py."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "benchmarks" / "prompt_retirement_audit.py"

EXPECTED_SUMMARY_KEYS = {
    "total_rules_scanned",
    "retirement_candidates_count",
    "estimated_total_tokens_saved",
    "per_file_breakdown",
}

EXPECTED_CANDIDATE_KEYS = {
    "prompt_file",
    "line_number",
    "rule_text",
    "evidence_path",
    "evidence_line",
    "evidence_type",
    "confidence",
    "reason",
    "estimated_tokens_saved",
}


def _load_module():
    spec = importlib.util.spec_from_file_location("prompt_retirement_audit", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


audit_mod = _load_module()


def _create_synthetic_repo(root: Path) -> dict[str, Path]:
    """Create a synthetic repo with prompt files and all three evidence types."""
    (root / "pcp" / "roles").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "skills" / "demo").mkdir(parents=True)

    agents_md = root / "AGENTS.md"
    agents_md.write_text(
        "# Project Rules\n"
        "\n"
        "- Never mutate `sys.path` in tests; verify with `tests/test_sample.py`.\n"
        "- Keep this unrelated prose rule completely unbacked by any evidence.\n"
        "```markdown\n"
        "- Ignored rule inside fenced code block referencing `check_hook_guard`.\n"
        "```\n",
        encoding="utf-8",
    )

    base_md = root / "pcp" / "base.md"
    base_md.write_text(
        "# Base Invariants\n"
        "\n"
        "1. Enforce `pre_invocation_guard` hook before every tool call.\n",
        encoding="utf-8",
    )

    builder_md = root / "pcp" / "roles" / "builder.md"
    builder_md.write_text(
        "# Builder Role\n"
        "\n"
        "* Register `demo_skill_manifest` capability inside `plugin.json`.\n"
        "> Follow `skills/demo/SKILL.md` workflow when running demo tasks.\n",
        encoding="utf-8",
    )

    test_sample = root / "tests" / "test_sample.py"
    test_sample.write_text(
        "def test_no_sys_path_mutations():\n"
        '    assert "sys.path" in "never mutate sys.path in tests/test_sample.py"\n',
        encoding="utf-8",
    )

    hooks_json = root / "hooks.json"
    hooks_json.write_text(
        json.dumps({"hooks": [{"name": "pre_invocation_guard", "event": "PreInvocation"}]}),
        encoding="utf-8",
    )

    plugin_json = root / "plugin.json"
    plugin_json.write_text(
        json.dumps({"name": "demo_skill_manifest", "manifest": "plugin.json"}),
        encoding="utf-8",
    )

    skill_md = root / "skills" / "demo" / "SKILL.md"
    skill_md.write_text(
        "# Demo Skill\n"
        "Defines skills/demo/SKILL.md workflow for demo tasks.\n",
        encoding="utf-8",
    )

    return {
        "AGENTS.md": agents_md,
        "pcp/base.md": base_md,
        "pcp/roles/builder.md": builder_md,
    }


def _snapshot_files(files: dict[str, Path]) -> dict[str, tuple[str, int]]:
    return {
        rel: (path.read_text(encoding="utf-8"), path.stat().st_mtime_ns)
        for rel, path in files.items()
    }


def test_synthetic_repo_audit_schema_and_read_only(tmp_path: Path):
    prompt_files = _create_synthetic_repo(tmp_path)
    before = _snapshot_files(prompt_files)

    report = audit_mod.audit_repo(tmp_path)

    after = _snapshot_files(prompt_files)
    assert after == before, "Audit must be strictly read-only on prompt files"

    summary = report["summary"]
    assert set(summary.keys()) == EXPECTED_SUMMARY_KEYS
    assert summary["total_rules_scanned"] == 5
    assert summary["retirement_candidates_count"] == len(report["candidates"])
    assert summary["retirement_candidates_count"] >= 3
    assert summary["estimated_total_tokens_saved"] == sum(
        c["estimated_tokens_saved"] for c in report["candidates"]
    )
    assert set(summary["per_file_breakdown"].keys()) == {
        "AGENTS.md",
        "pcp/base.md",
        "pcp/roles/builder.md",
    }

    evidence_types_seen = set()
    for cand in report["candidates"]:
        assert set(cand.keys()) == EXPECTED_CANDIDATE_KEYS
        assert cand["evidence_type"] in {"test", "manifest", "hook"}
        assert cand["confidence"] in {"high", "medium"}
        assert cand["estimated_tokens_saved"] == max(
            1, (len(cand["rule_text"]) + 3) // 4
        )
        assert isinstance(cand["line_number"], int) and cand["line_number"] >= 1
        assert isinstance(cand["evidence_line"], int) and cand["evidence_line"] >= 1
        evidence_types_seen.add(cand["evidence_type"])

    assert evidence_types_seen == {"test", "hook", "manifest"}


@pytest.mark.parametrize("fmt", ["json", "markdown", "both"])
def test_cli_formats(tmp_path: Path, fmt: str):
    _create_synthetic_repo(tmp_path)
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(tmp_path),
            "--format",
            fmt,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    stdout = proc.stdout

    if fmt == "json":
        payload = json.loads(stdout)
        assert set(payload.keys()) == {"summary", "candidates"}
        assert set(payload["summary"].keys()) == EXPECTED_SUMMARY_KEYS
    elif fmt == "markdown":
        assert "# Prompt-Rule Retirement Audit" in stdout
        assert "## Summary" in stdout
        assert "| Prompt File |" in stdout
        assert "```json" not in stdout
    else:
        assert "# Prompt-Rule Retirement Audit" in stdout
        assert "| Prompt File |" in stdout
        assert "```json" in stdout
        json_block = stdout.split("```json\n", 1)[1].rsplit("\n```", 1)[0]
        payload = json.loads(json_block)
        assert set(payload.keys()) == {"summary", "candidates"}


def test_cli_output_file(tmp_path: Path):
    _create_synthetic_repo(tmp_path)
    out_file = tmp_path / "reports" / "audit.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(tmp_path),
            "--format",
            "json",
            "--output",
            str(out_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert out_file.is_file()
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["summary"]["total_rules_scanned"] == 5


def test_empty_repo_edge_case(tmp_path: Path):
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(tmp_path),
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["summary"]["total_rules_scanned"] == 0
    assert payload["summary"]["retirement_candidates_count"] == 0
    assert payload["summary"]["estimated_total_tokens_saved"] == 0
    assert payload["summary"]["per_file_breakdown"] == {}
    assert payload["candidates"] == []


def test_real_repo_smoke():
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(REPO_ROOT),
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert set(payload["summary"].keys()) == EXPECTED_SUMMARY_KEYS
    assert payload["summary"]["total_rules_scanned"] > 0
    assert "rules/AGENTS.md" in payload["summary"]["per_file_breakdown"]


def test_excludes_test_comments_and_docstrings(tmp_path: Path):
    (tmp_path / "tests").mkdir(parents=True)
    (tmp_path / "AGENTS.md").write_text(
        "- Always invoke `scripts/prose_only_guard.py` before release.\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_prose.py").write_text(
        '"""Module docstring mentioning scripts/prose_only_guard.py only."""\n'
        "def test_nothing():\n"
        '    """Docstring mentioning scripts/prose_only_guard.py."""\n'
        "    # Comment mentioning scripts/prose_only_guard.py\n"
        "    assert True\n",
        encoding="utf-8",
    )
    report = audit_mod.audit_repo(tmp_path)
    assert report["summary"]["total_rules_scanned"] == 1
    assert report["candidates"] == []


def test_lone_filename_does_not_earn_high_confidence(tmp_path: Path):
    (tmp_path / "tests").mkdir(parents=True)
    (tmp_path / "AGENTS.md").write_text(
        "- Check `scripts/ci_router.py`.\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_router.py").write_text(
        "def test_router():\n"
        '    target = "scripts/ci_router.py"\n'
        "    assert target\n",
        encoding="utf-8",
    )
    report = audit_mod.audit_repo(tmp_path)
    assert len(report["candidates"]) == 1
    assert report["candidates"][0]["confidence"] == "medium"


def test_output_refuses_to_overwrite_prompt_file(tmp_path: Path):
    prompt = tmp_path / "AGENTS.md"
    original = "- Never overwrite audited prompt files.\n"
    prompt.write_text(original, encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(tmp_path),
            "--format",
            "markdown",
            "--output",
            str(prompt),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert prompt.read_text(encoding="utf-8") == original


def test_emit_patches_json_flag_detects_expired_rules_without_mutation(tmp_path: Path):
    repo_root = tmp_path / "repo"
    ops_dir = tmp_path / "custom_ops"
    repo_root.mkdir(parents=True)
    prompt = repo_root / "AGENTS.md"
    original = (
        "# Rules\n"
        "- Temporary workaround for parser bug. Expiry: 2020-01-01\n"
        "- Active rule with future expiry. Expiry: 2099-12-31\n"
        "```markdown\n"
        "- Ignored fenced expired rule. Expiry: 2019-01-01\n"
        "```\n"
    )
    prompt.write_text(original, encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(repo_root),
            "--ops-dir",
            str(ops_dir),
            "--emit-patches",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["expired_count"] >= 1
    assert payload["expired_count"] == 1
    assert payload["patches_emitted"]
    expected_dir = (ops_dir / "rsi" / "retire_patches").resolve()
    for patch_file in payload["patches_emitted"]:
        patch_path = Path(patch_file).resolve()
        assert patch_path.is_file()
        assert patch_path.parent == expected_dir
        assert "2020-01-01" in patch_path.read_text(encoding="utf-8")

    assert prompt.read_text(encoding="utf-8") == original

