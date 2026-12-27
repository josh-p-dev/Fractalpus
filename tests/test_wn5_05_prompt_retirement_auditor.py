"""Behavioral tests for Pillar-4-safe prompt-retirement auditing and CLI."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.autophagy import prompt_retirement_auditor as pra
from fractalpus.commands import get_command_spec
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    STATUS_INTEGRATION_GAP,
    STATUS_UNREALIZED_POTENTIAL,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_text(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _build_minimal_prompt_repo(tmp_path: Path, *, version: str = "5.0.0") -> Path:
    _write_text(
        tmp_path / "pyproject.toml",
        f'[project]\nname = "demo"\nversion = "{version}"\n',
    )
    shared_rule = (
        "Always verify disjoint file ownership before dispatching parallel leaf workers."
    )
    norm_rule = (
        "Run targeted pytest checks on modified files before requesting peer review."
    )
    _write_text(
        tmp_path / "pcp" / "base.md",
        "\n".join(
            [
                "# Base PCP",
                f"- {shared_rule}",
                "Refer to legacy release v3.5.0 notes for historical context.",
                "Compatible with Python 3.10, HTTP/1.1, and IPv4 endpoints.",
                "",
            ]
        ),
    )
    _write_text(
        tmp_path / "rules" / "core.md",
        "\n".join(
            [
                "# Core Rules",
                f"- {shared_rule}",
                f"- **{norm_rule}**",
                "- Repeated only inside this single rule file for local emphasis check.",
                "- Repeated only inside this single rule file for local emphasis check.",
                f"Current release is v{version}.",
                "Older release notes mentioned v3.7 and v4.0 migration steps.",
                "Hosted classifier Jev 1.16 remains documented separately.",
                "",
            ]
        ),
    )
    _write_text(
        tmp_path / "skills" / "demo" / "SKILL.md",
        "\n".join(
            [
                "# Demo Skill",
                f"-   {norm_rule.upper()}  ",
                "Never pass --no-verify when committing changes to a branch.",
                "Never force-push to shared branches or rewrite team history.",
                "Do not use schedule() timers to poll background bus children.",
                "L1 and L2 coordinators must not directly edit source files.",
                "",
            ]
        ),
    )
    return tmp_path


def _add_real_style_guard_files(repo: Path) -> None:
    _write_text(
        repo / "hooks" / "guard_universal_safety.py",
        "\n".join(
            [
                '"""Safety guard."""',
                "_FORCE_PUSH_RE = r'git push --force'",
                "_NO_VERIFY_RE = r'git (?:push|commit).*--no-verify'",
                "block_force_push = True",
                "# Blocks --no-verify and git push --force",
                'DENY_FORCE = "never force-push"',
                'DENY_NO_VERIFY = "--no-verify"',
                "",
            ]
        ),
    )
    _write_text(
        repo / "hooks" / "guards" / "schedule_guard.py",
        "\n".join(
            [
                '"""PreToolUse guard blocking coordinator schedule-polling loops."""',
                "def check_bus_child_wait_schedule(ctx):",
                '    return "schedule polling" if ctx else None',
                "",
            ]
        ),
    )
    _write_text(
        repo / "hooks" / "fractal_topology_guard.py",
        "\n".join(
            [
                '"""Prevents direct source edits by L1/L2 coordinators."""',
                'forbid_direct_code_edits_at = ("l1", "l2")',
                '_DIRECT_EDIT_TOOLS_LOWER = {"edit_file", "write_file"}',
                'l2_delegation = True',
                "",
            ]
        ),
    )


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        cwd=str(cwd or REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _ledger_record(
    organ_id: str,
    *,
    state: str,
    wave_id: str,
    provenance: str = "live_execution",
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "organ_id": organ_id,
        "capability_id": organ_id,
        "kind": "organ",
        "event_type": state,
        "state": state,
        "stage": state,
        "provenance": provenance,
        "execution_id": f"exec-{organ_id}-{wave_id}-{state}",
        "ts_utc": "2026-12-27T00:00:00Z",
        "detail": {"wave_id": wave_id, **(detail or {})},
    }


def test_estimate_tokens_and_sha256_canonical_behavior() -> None:
    assert pra.estimate_tokens("") == 0
    assert pra.estimate_tokens("   \n\t  ") == 0
    assert pra.estimate_tokens("a") == 1
    assert pra.estimate_tokens("x" * 40) == 10
    assert pra.estimate_tokens("x" * 41) == 11

    digest_a = pra.sha256_canonical({"b": 2, "a": [1, {"y": True, "x": False}]})
    digest_b = pra.sha256_canonical({"a": [1, {"x": False, "y": True}], "b": 2})
    digest_c = pra.sha256_canonical({"a": [1, {"x": True, "y": True}], "b": 2})
    assert re.fullmatch(r"[0-9a-f]{64}", digest_a)
    assert digest_a == digest_b
    assert digest_a != digest_c


def test_zero_invocations_never_retirement_candidate() -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="unused_organ",
        invoked=0,
        effective=0,
        live_waves=5,
        ablation_marginal_utility=-2.0,
        ablation_proof=True,
        exact_duplicate_of="rules/primary.md",
    )
    assert res.status == STATUS_UNREALIZED_POTENTIAL
    assert res.gap_type == STATUS_INTEGRATION_GAP
    assert res.eligible_for_deletion is False
    assert res.immutable_protected is False
    assert isinstance(res.diagnostic_checks, list)
    assert res.diagnostic_checks
    payload = res.to_dict()
    assert payload["organ_id"] == "unused_organ"
    assert payload["eligible_for_deletion"] is False


def test_single_wave_blocks_retirement() -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="single_wave_organ",
        invoked=5,
        effective=0,
        live_waves=1,
        ablation_marginal_utility=-0.8,
    )
    assert res.eligible_for_deletion is False
    assert res.live_waves == 1


@pytest.mark.parametrize("bad_provenance", ["synthetic_test", "dry_run"])
def test_non_live_provenance_blocks_retirement(bad_provenance: str) -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="non_live_organ",
        invoked=5,
        effective=0,
        live_waves=3,
        provenance=bad_provenance,
        ablation_marginal_utility=-1.0,
    )
    assert res.eligible_for_deletion is False
    assert res.provenance == bad_provenance


def test_unwired_fair_integration_blocks_retirement() -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="unwired_organ",
        invoked=5,
        effective=0,
        live_waves=2,
        fair_integration_wired=False,
        ablation_marginal_utility=-0.5,
    )
    assert res.eligible_for_deletion is False


def test_missing_ablation_and_duplicate_proof_blocks_retirement() -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="no_proof_organ",
        invoked=5,
        effective=0,
        live_waves=2,
    )
    assert res.eligible_for_deletion is False
    assert res.ablation_proof is False
    assert res.exact_duplicate_proof is False


def test_ablation_evaluated_false_cannot_be_overridden_by_ablation_proof() -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="unevaluated_ablation_organ",
        invoked=5,
        effective=0,
        live_waves=2,
        ablation_evaluated=False,
        ablation_proof=True,
        ablation_marginal_utility=-0.8,
    )
    assert res.eligible_for_deletion is False
    assert res.ablation_proof is False


def test_positive_marginal_utility_blocks_retirement() -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="helpful_organ",
        invoked=5,
        effective=2,
        live_waves=2,
        ablation_marginal_utility=1.25,
    )
    assert res.eligible_for_deletion is False
    assert res.status != pra.STATUS_RETIREMENT_CANDIDATE


def test_negative_ablation_marginal_utility_allows_retirement_candidate() -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="net_negative_organ",
        invoked=5,
        effective=0,
        live_waves=2,
        ablation_marginal_utility=-0.4,
    )
    assert res.status == pra.STATUS_RETIREMENT_CANDIDATE
    assert res.eligible_for_deletion is True
    assert res.ablation_proof is True


def test_zero_ablation_marginal_utility_across_two_waves_allows_retirement_candidate() -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="zero_utility_organ",
        invoked=5,
        effective=0,
        wave_ids=["w1", "w2"],
        ablation_marginal_utility=0.0,
    )
    assert res.status == pra.STATUS_RETIREMENT_CANDIDATE
    assert res.eligible_for_deletion is True
    assert res.live_waves == 2


def test_exact_duplicate_proof_allows_retirement_candidate() -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="duplicate_rule_organ",
        invoked=4,
        effective=0,
        live_waves=2,
        exact_duplicate_of="rules/primary.md",
    )
    assert res.status == pra.STATUS_RETIREMENT_CANDIDATE
    assert res.eligible_for_deletion is True
    assert res.exact_duplicate_proof is True


@pytest.mark.parametrize(
    "rail_path",
    [
        "hooks/guard_universal_safety.py",
        "AGENTS.md",
        ".github/workflows/ci.yml",
    ],
)
def test_immutable_rail_paths_always_protected(rail_path: str) -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="rail_organ",
        path=rail_path,
        repo_root=REPO_ROOT,
        invoked=20,
        effective=0,
        live_waves=5,
        ablation_marginal_utility=-5.0,
        exact_duplicate_of="rules/other.md",
    )
    assert res.status == pra.STATUS_PROTECTED_IMMUTABLE_RAIL
    assert res.immutable_protected is True
    assert res.eligible_for_deletion is False


def test_low_invocation_count_below_floor_blocks_retirement() -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="sparse_organ",
        invoked=1,
        effective=0,
        live_waves=2,
        min_fair_eval_invocations=3,
        ablation_marginal_utility=-0.9,
    )
    assert res.eligible_for_deletion is False


def test_duplicate_wave_ids_deduplicate_to_single_wave() -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="same_wave_organ",
        invoked=5,
        effective=0,
        wave_ids=["w1", "w1", "w1"],
        ablation_marginal_utility=-0.9,
    )
    assert res.live_waves == 1
    assert res.eligible_for_deletion is False


def test_audit_ledger_organs_pillar4_reads_ledger_without_mutation(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ledger_path = ops_dir / "capability_ledger.jsonl"

    rows = [
        _ledger_record(
            "organ_retire_ready",
            state="invoked",
            wave_id="w1",
            detail={"comparative_eval": {"marginal_utility": -0.5}},
        ),
        _ledger_record(
            "organ_retire_ready",
            state="invoked",
            wave_id="w1",
        ),
        _ledger_record(
            "organ_retire_ready",
            state="invoked",
            wave_id="w2",
            detail={"comparative_eval": {"marginal_utility": -0.5}},
        ),
        _ledger_record(
            "organ_retire_ready",
            state="invoked",
            wave_id="w2",
        ),
        _ledger_record(
            "organ_synthetic_only",
            state="invoked",
            wave_id="w1",
            provenance="synthetic_test",
            detail={"comparative_eval": {"marginal_utility": -1.0}},
        ),
        _ledger_record(
            "organ_synthetic_only",
            state="invoked",
            wave_id="w2",
            provenance="synthetic_test",
            detail={"comparative_eval": {"marginal_utility": -1.0}},
        ),
        _ledger_record(
            "organ_single_wave",
            state="invoked",
            wave_id="w1",
            detail={"comparative_eval": {"marginal_utility": -1.0}},
        ),
        _ledger_record(
            "organ_single_wave",
            state="invoked",
            wave_id="w1",
        ),
        _ledger_record(
            "organ_single_wave",
            state="invoked",
            wave_id="w1",
        ),
    ]
    raw_before = "\n".join(json.dumps(r) for r in rows) + "\n"
    ledger_path.write_text(raw_before, encoding="utf-8")

    audit = pra.audit_ledger_organs_pillar4(
        tmp_path,
        ops_dir=ops_dir,
        min_live_waves=2,
        min_fair_eval_invocations=3,
    )
    assert ledger_path.read_text(encoding="utf-8") == raw_before

    raw_json = json.dumps(audit)
    assert "organ_retire_ready" in raw_json
    assert "RETIREMENT_CANDIDATE" in raw_json

    by_id: dict[str, dict[str, Any]] = {}
    for value in audit.values():
        if isinstance(value, dict):
            for k, v in value.items():
                if isinstance(v, dict) and "eligible_for_deletion" in v:
                    by_id[k] = v
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict) and "organ_id" in item and "eligible_for_deletion" in item:
                    by_id[item["organ_id"]] = item

    assert by_id["organ_retire_ready"]["status"] == pra.STATUS_RETIREMENT_CANDIDATE
    assert by_id["organ_retire_ready"]["eligible_for_deletion"] is True
    assert by_id["organ_single_wave"]["eligible_for_deletion"] is False
    if "organ_synthetic_only" in by_id:
        assert by_id["organ_synthetic_only"]["eligible_for_deletion"] is False


def test_duplicate_prose_rules_detects_exact_and_normalized_cross_file_only(
    tmp_path: Path,
) -> None:
    repo = _build_minimal_prompt_repo(tmp_path)
    findings = pra.scan_duplicate_prose_rules(repo)

    assert len(findings) == 2
    match_types = {f.metadata.get("match_type") for f in findings}
    assert match_types == {"exact", "normalized"}

    for finding in findings:
        assert finding.category == "duplicate_prose_rule"
        assert finding.eligible_for_deletion is False
        assert finding.estimated_tokens_saved > 0
        assert finding.related_paths
        all_text = " ".join([finding.summary, finding.evidence, *finding.related_paths])
        assert "repeated only inside this single rule file" not in all_text.lower()

    # Canonical keeper prefers rules/ over pcp/ and skills/.
    for finding in findings:
        assert "rules/core.md" in finding.related_paths
        assert finding.path != "rules/core.md"


def test_stale_version_references_flags_old_product_versions_only(
    tmp_path: Path,
) -> None:
    repo = _build_minimal_prompt_repo(tmp_path, version="5.0.0")
    assert pra.detect_canonical_version(repo) == "5.0.0"

    findings = pra.scan_stale_version_references(repo)
    detected = {f.metadata.get("detected_version") for f in findings}
    assert any(v and "3.5" in v for v in detected)
    assert any(v and "3.7" in v for v in detected)
    assert any(v and "4.0" in v for v in detected)

    evidence_blob = " ".join(f"{f.evidence} {f.summary}".lower() for f in findings)
    assert "python 3.10" not in evidence_blob
    assert "http/1.1" not in evidence_blob
    assert "ipv4" not in evidence_blob
    assert "jev 1.16" not in evidence_blob
    assert "v5.0.0" not in {str(v).lower() for v in detected}

    for finding in findings:
        assert finding.category == "stale_version_reference"
        assert finding.eligible_for_deletion is False
        assert finding.metadata.get("canonical_version") == "5.0.0"


def test_gate_backed_prose_requires_matching_hook_markers(tmp_path: Path) -> None:
    repo = _build_minimal_prompt_repo(tmp_path)
    # Without hook/guard files present, no prose may be flagged as gate-backed.
    assert pra.scan_gate_backed_prose_reminders(repo) == []

    _add_real_style_guard_files(repo)
    findings = pra.scan_gate_backed_prose_reminders(repo)
    assert len(findings) >= 3
    joined = " ".join(f"{f.summary} {f.evidence}".lower() for f in findings)
    assert "--no-verify" in joined
    assert "force-push" in joined or "force push" in joined
    assert "schedule" in joined
    for finding in findings:
        assert finding.category == "prose_duplicates_deterministic_gate"
        assert finding.eligible_for_deletion is False
        assert finding.related_paths


def test_session_start_budget_expands_cells_detects_dups_and_preserves_files(
    tmp_path: Path,
) -> None:
    shared_line = "# Shared session-start invariant line repeated across surfaces cleanly."
    files = {
        "hooks/session_start.py": f"{shared_line}\nprint('start')\n",
        "hooks/session_start_cells/alpha_cell.py": f"{shared_line}\ndef run(): return 1\n",
        "hooks/session_start_cells/beta_cell.py": "# beta cell\ndef run(): return 2\n",
        "hooks/session_start_cells/__pycache__/ignored.py": "# should never be scanned\n" * 20,
        "pcp/base.md": f"{shared_line}\n- Recover context.\n",
        "rules/AGENTS.md": "- Rules summary.\n",
        "AGENTS.md": "- Root instructions.\n",
    }
    snapshots: dict[str, str] = {}
    for rel, content in files.items():
        _write_text(tmp_path / rel, content)
        snapshots[rel] = content

    report_a = pra.audit_session_start_budget(tmp_path, emit_telemetry=False)
    report_b = pra.audit_session_start_budget(tmp_path, emit_telemetry=False)

    surface_paths = [s.path for s in report_a.surfaces]
    assert "hooks/session_start_cells/alpha_cell.py" in surface_paths
    assert "hooks/session_start_cells/beta_cell.py" in surface_paths
    assert all("__pycache__" not in p for p in surface_paths)
    assert report_a.total_chars > 0
    assert report_a.total_lines > 0
    assert report_a.total_estimated_tokens > 0
    assert report_a.estimated_dedup_tokens_saved > 0
    assert report_a.opportunities
    assert report_a.decision_contract["schema_version"] == DECISION_CONTRACT_SCHEMA
    assert report_a.decision_effect["schema_version"] == DECISION_EFFECT_SCHEMA
    assert report_a.receipt_sha256 == report_b.receipt_sha256
    assert report_a.to_dict()["total_estimated_tokens"] == report_a.total_estimated_tokens

    # Read-only guarantee: files untouched.
    for rel, before in snapshots.items():
        assert (tmp_path / rel).read_text(encoding="utf-8") == before


def test_audit_prompt_retirement_contracts_determinism_and_bad_roots(
    tmp_path: Path,
) -> None:
    repo = _build_minimal_prompt_repo(tmp_path)
    _add_real_style_guard_files(repo)

    r1 = pra.audit_prompt_retirement(repo, emit_telemetry=False)
    r2 = pra.audit_prompt_retirement(repo, emit_telemetry=False)

    assert r1.schema_version == pra.SCHEMA_VERSION
    assert r1.canonical_version == "5.0.0"
    assert r1.files_scanned == 3
    assert r1.duplicate_count == 2
    assert r1.stale_version_count >= 3
    assert r1.gate_backed_prose_count >= 3
    assert r1.total_estimated_tokens_saved > 0
    assert r1.total_estimated_lines_saved > 0
    assert r1.total_estimated_chars_saved > 0
    assert r1.receipt_sha256 == r2.receipt_sha256

    assert r1.decision_contract["schema_version"] == DECISION_CONTRACT_SCHEMA
    assert r1.decision_effect["schema_version"] == DECISION_EFFECT_SCHEMA
    assert isinstance(r1.effect_gate_evaluation["gates"], dict)
    assert all(r1.effect_gate_evaluation["gates"].values())
    assert r1.effect_gate_evaluation["effective_state"] == "EFFECTIVE"

    # Mutating a prompt file changes the deterministic receipt.
    _write_text(repo / "pcp" / "extra.md", "- Additional unique prompt rule text here.\n")
    r3 = pra.audit_prompt_retirement(repo, emit_telemetry=False)
    assert r3.receipt_sha256 != r1.receipt_sha256

    missing = tmp_path / "does-not-exist"
    with pytest.raises(FileNotFoundError):
        pra.audit_prompt_retirement(missing)
    with pytest.raises(FileNotFoundError):
        pra.audit_session_start_budget(missing)

    regular_file = _write_text(tmp_path / "not_a_dir.txt", "hi")
    with pytest.raises(NotADirectoryError):
        pra.audit_prompt_retirement(regular_file)
    with pytest.raises(NotADirectoryError):
        pra.audit_session_start_budget(regular_file)


def test_emit_telemetry_writes_ops_ledger_only_when_enabled(tmp_path: Path) -> None:
    repo = _build_minimal_prompt_repo(tmp_path)
    ops_dir = repo / ".ops"

    pra.audit_prompt_retirement(repo, emit_telemetry=False, ops_dir=ops_dir)
    assert not ops_dir.exists()

    pra.audit_prompt_retirement(
        repo,
        emit_telemetry=True,
        ops_dir=ops_dir,
        execution_id="test-exec-prompt-audit",
    )
    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    lines = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines
    assert any(r.get("organ_id") == pra.PRODUCER_ID for r in lines)
    assert any(pra.DEFAULT_CONSUMER_ID in json.dumps(r) for r in lines)


def test_command_spec_discovery_and_missing_subcommand_exit_code() -> None:
    spec = get_command_spec("prompt-audit")
    assert spec is not None
    assert spec.name == "prompt-audit"
    assert spec.group == "consolidation"
    assert callable(spec.register_parser)
    assert callable(spec.handler)

    proc = _run_cli("prompt-audit")
    assert proc.returncode == 2
    assert "usage" in proc.stderr.lower() or "prompt-audit" in proc.stderr.lower()


def test_cli_scan_duplicates_and_budget_json_and_text_modes(tmp_path: Path) -> None:
    repo = _build_minimal_prompt_repo(tmp_path)
    _add_real_style_guard_files(repo)
    _write_text(repo / "hooks" / "session_start.py", "# shared header line across files here\n")
    _write_text(repo / "AGENTS.md", "# shared header line across files here\n")

    # scan --json (run twice to verify deterministic receipt)
    s1 = _run_cli("prompt-audit", "scan", "--repo", str(repo), "--json")
    s2 = _run_cli("prompt-audit", "scan", "--repo", str(repo), "--json")
    assert s1.returncode == 0, s1.stderr
    assert s2.returncode == 0, s2.stderr
    scan_data_1 = json.loads(s1.stdout)
    scan_data_2 = json.loads(s2.stdout)
    assert scan_data_1["duplicate_count"] == 2
    assert scan_data_1["receipt_sha256"] == scan_data_2["receipt_sha256"]
    assert all(f["eligible_for_deletion"] is False for f in scan_data_1["findings"])

    # scan text
    s_txt = _run_cli("prompt-audit", "scan", "--repo", str(repo))
    assert s_txt.returncode == 0, s_txt.stderr
    assert "prompt-audit scan:" in s_txt.stdout
    assert scan_data_1["receipt_sha256"][:12] in s_txt.stdout

    # duplicates --json and text
    d_json = _run_cli("prompt-audit", "duplicates", "--repo", str(repo), "--json")
    assert d_json.returncode == 0, d_json.stderr
    dup_data = json.loads(d_json.stdout)
    assert dup_data["duplicate_count"] == 2
    assert dup_data["total_estimated_tokens_saved"] > 0
    assert re.fullmatch(r"[0-9a-f]{64}", dup_data["receipt_sha256"])

    d_txt = _run_cli("prompt-audit", "duplicates", "--repo", str(repo))
    assert d_txt.returncode == 0, d_txt.stderr
    assert "prompt-audit duplicates:" in d_txt.stdout

    # session-start-budget --json and text
    b_json = _run_cli("prompt-audit", "session-start-budget", "--repo", str(repo), "--json")
    assert b_json.returncode == 0, b_json.stderr
    budget_data = json.loads(b_json.stdout)
    assert budget_data["total_estimated_tokens"] > 0
    assert re.fullmatch(r"[0-9a-f]{64}", budget_data["receipt_sha256"])

    b_txt = _run_cli("prompt-audit", "session-start-budget", "--repo", str(repo))
    assert b_txt.returncode == 0, b_txt.stderr
    assert "prompt-audit session-start-budget:" in b_txt.stdout


def test_cli_missing_or_file_repo_returns_error_exit_code(tmp_path: Path) -> None:
    missing = tmp_path / "missing_repo"
    regular_file = _write_text(tmp_path / "plain_file.txt", "content")

    for subcmd in ("scan", "duplicates", "session-start-budget"):
        r_missing = _run_cli("prompt-audit", subcmd, "--repo", str(missing), "--json")
        assert r_missing.returncode == 2
        assert "error" in r_missing.stderr.lower()

        r_file = _run_cli("prompt-audit", subcmd, "--repo", str(regular_file), "--json")
        assert r_file.returncode == 2
        assert "error" in r_file.stderr.lower()


def test_live_repository_read_only_scans_succeed_and_never_mark_deletable() -> None:
    expected_version = pra.detect_canonical_version(REPO_ROOT)
    assert expected_version

    report = pra.audit_prompt_retirement(REPO_ROOT, emit_telemetry=False)
    assert report.canonical_version == expected_version
    assert report.files_scanned > 0
    assert re.fullmatch(r"[0-9a-f]{64}", report.receipt_sha256)
    assert all(f.eligible_for_deletion is False for f in report.findings)
    assert report.decision_contract["schema_version"] == DECISION_CONTRACT_SCHEMA
    assert report.decision_effect["schema_version"] == DECISION_EFFECT_SCHEMA

    duplicates = pra.scan_duplicate_prose_rules(REPO_ROOT)
    assert all(f.category == "duplicate_prose_rule" for f in duplicates)
    assert all(f.eligible_for_deletion is False for f in duplicates)

    budget = pra.audit_session_start_budget(REPO_ROOT, emit_telemetry=False)
    assert budget.total_estimated_tokens > 0
    assert budget.total_lines > 0
    assert len(budget.surfaces) > 0
    assert re.fullmatch(r"[0-9a-f]{64}", budget.receipt_sha256)
