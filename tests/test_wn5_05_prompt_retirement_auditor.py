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
                "import re",
                "_FORCE_PUSH_RE = re.compile(r'git push --force')",
                "_NO_VERIFY_RE = re.compile(r'git (?:push|commit).*--no-verify')",
                "def enforce(cmd: str) -> bool:",
                "    return bool(_FORCE_PUSH_RE.search(cmd) or _NO_VERIFY_RE.search(cmd))",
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
                "def check_topology(topo: dict, tier: str) -> bool:",
                '    forbidden = topo.get("forbid_direct_code_edits_at") or ()',
                "    return tier in forbidden",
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
    assert r1.effect_gate_evaluation["effective_state"] == "INVOKED"
    assert r1.effect_gate_evaluation["operational_credit"] == 0.0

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


# ---------------------------------------------------------------------------
# Regression tests for all 14 gpt-6.3-astra review findings
# ---------------------------------------------------------------------------


def _by_organ_id(audit: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        item["organ_id"]: item
        for item in audit.get("classifications", [])
        if isinstance(item, dict) and "organ_id" in item
    }


def _write_ledger(ops_dir: Path, rows: list[dict[str, Any]]) -> Path:
    ops_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = ops_dir / "capability_ledger.jsonl"
    ledger_path.write_text(
        "\n".join(json.dumps(r) for r in rows) + ("\n" if rows else ""),
        encoding="utf-8",
    )
    return ledger_path


# Finding #1: Provenance-less legacy ledger records do NOT upgrade to live_execution.
def test_regression_01_legacy_provenance_less_ledger_cannot_retire_or_inflate(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    rows = []
    for wave in ("w1", "w2", "w3"):
        legacy = {
            "schema_version": "1.0",
            "organ_id": "legacy_organ",
            "capability_id": "legacy_organ",
            "kind": "organ",
            "event_type": "invoked",
            "state": "invoked",
            "stage": "invoked",
            "execution_id": f"exec-legacy-{wave}",
            "ts_utc": "2026-12-27T00:00:00Z",
            "detail": {"wave_id": wave, "comparative_eval": {"marginal_utility": -1.0}},
        }
        rows.append(legacy)
    # Mix 1 live invoked row with provenance-less rows for a second organ.
    mixed_legacy = {
        "schema_version": "1.0",
        "organ_id": "mixed_organ",
        "capability_id": "mixed_organ",
        "kind": "organ",
        "event_type": "invoked",
        "state": "invoked",
        "stage": "invoked",
        "execution_id": "exec-mixed-legacy-w2",
        "ts_utc": "2026-12-27T00:00:00Z",
        "detail": {"wave_id": "w2", "comparative_eval": {"marginal_utility": -1.0}},
    }
    rows.extend(
        [
            _ledger_record(
                "mixed_organ",
                state="invoked",
                wave_id="w1",
                detail={"comparative_eval": {"marginal_utility": -1.0}},
            ),
            mixed_legacy,
            mixed_legacy,
        ]
    )
    _write_ledger(ops_dir, rows)

    audit = pra.audit_ledger_organs_pillar4(
        tmp_path,
        ops_dir=ops_dir,
        min_live_waves=2,
        min_fair_eval_invocations=2,
    )
    by_id = _by_organ_id(audit)
    assert by_id["legacy_organ"]["eligible_for_deletion"] is False
    assert by_id["legacy_organ"]["provenance"] != "live_execution"
    assert by_id["legacy_organ"]["invoked"] == 0
    assert by_id["legacy_organ"]["live_waves"] == 0

    assert by_id["mixed_organ"]["eligible_for_deletion"] is False
    assert by_id["mixed_organ"]["invoked"] == 1
    assert by_id["mixed_organ"]["live_waves"] == 1


# Finding #2: Public classifier protects known prevention guards even without path.
def test_regression_02_public_classifier_protects_prevention_guard_without_path() -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="guard_universal_safety",
        invoked=0,
        effective=0,
        live_waves=5,
        provenance="synthetic_test",
        ablation_marginal_utility=-9.0,
        exact_duplicate_of="rules/other.md",
    )
    assert res.status == pra.STATUS_PROTECTED_IMMUTABLE_RAIL
    assert res.immutable_protected is True
    assert res.eligible_for_deletion is False
    assert res.recommended_action == "keep_protected_guard"
    assert "guard_universal_safety" in res.reason


# Finding #3: Ledger immutable artifact path checking (organ_id and detail.path).
def test_regression_03_ledger_protects_immutable_organ_id_and_detail_paths(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    rows = [
        _ledger_record(
            "AGENTS.md",
            state="invoked",
            wave_id="w1",
            detail={"comparative_eval": {"marginal_utility": -1.0}},
        ),
        _ledger_record("AGENTS.md", state="invoked", wave_id="w2"),
        _ledger_record("AGENTS.md", state="invoked", wave_id="w2"),
        _ledger_record(
            "disguised_rail_organ",
            state="invoked",
            wave_id="w1",
            detail={
                "path": "hooks/guard_universal_safety.py",
                "comparative_eval": {"marginal_utility": -1.0},
            },
        ),
        _ledger_record(
            "disguised_rail_organ",
            state="invoked",
            wave_id="w2",
            detail={"path": "hooks/guard_universal_safety.py"},
        ),
        _ledger_record(
            "disguised_rail_organ",
            state="invoked",
            wave_id="w2",
            detail={"path": "hooks/guard_universal_safety.py"},
        ),
    ]
    _write_ledger(ops_dir, rows)

    audit = pra.audit_ledger_organs_pillar4(
        tmp_path,
        ops_dir=ops_dir,
        min_live_waves=2,
        min_fair_eval_invocations=2,
    )
    by_id = _by_organ_id(audit)
    assert by_id["AGENTS.md"]["status"] == pra.STATUS_PROTECTED_IMMUTABLE_RAIL
    assert by_id["AGENTS.md"]["immutable_protected"] is True
    assert by_id["AGENTS.md"]["eligible_for_deletion"] is False

    assert by_id["disguised_rail_organ"]["status"] == pra.STATUS_PROTECTED_IMMUTABLE_RAIL
    assert by_id["disguised_rail_organ"]["immutable_protected"] is True
    assert by_id["disguised_rail_organ"]["eligible_for_deletion"] is False
    assert by_id["disguised_rail_organ"]["path"] == "hooks/guard_universal_safety.py"


# Finding #4: Only invoked live waves count toward fair integration.
def test_regression_04_only_live_invoked_waves_count_toward_fair_integration(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    rows = [
        _ledger_record(
            "one_invoked_two_available",
            state="invoked",
            wave_id="w1",
            detail={"comparative_eval": {"marginal_utility": -0.8}},
        ),
        _ledger_record("one_invoked_two_available", state="invoked", wave_id="w1"),
        _ledger_record("one_invoked_two_available", state="invoked", wave_id="w1"),
        _ledger_record("one_invoked_two_available", state="available", wave_id="w2"),
        _ledger_record("one_invoked_two_available", state="available", wave_id="w3"),
    ]
    _write_ledger(ops_dir, rows)

    audit = pra.audit_ledger_organs_pillar4(
        tmp_path,
        ops_dir=ops_dir,
        min_live_waves=2,
        min_fair_eval_invocations=3,
    )
    entry = _by_organ_id(audit)["one_invoked_two_available"]
    assert entry["live_waves"] == 1
    assert entry["eligible_for_deletion"] is False


# Finding #5: Explicit detail.fair_integration_wired=False veto blocks retirement.
def test_regression_05_ledger_fair_integration_unwired_veto_blocks_retirement(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    rows = [
        _ledger_record(
            "unwired_ledger_organ",
            state="invoked",
            wave_id="w1",
            detail={
                "fair_integration_wired": False,
                "comparative_eval": {"marginal_utility": -1.0},
            },
        ),
        _ledger_record("unwired_ledger_organ", state="invoked", wave_id="w1"),
        _ledger_record("unwired_ledger_organ", state="invoked", wave_id="w2"),
        _ledger_record("unwired_ledger_organ", state="invoked", wave_id="w2"),
    ]
    _write_ledger(ops_dir, rows)

    audit = pra.audit_ledger_organs_pillar4(
        tmp_path,
        ops_dir=ops_dir,
        min_live_waves=2,
        min_fair_eval_invocations=3,
    )
    entry = _by_organ_id(audit)["unwired_ledger_organ"]
    assert entry["eligible_for_deletion"] is False
    assert "unwired" in entry["reason"].lower() or "not_wired" in entry["reason"].lower()


# Finding #6: Unevaluated or synthetic standalone comparative_evidence is rejected.
@pytest.mark.parametrize(
    "bad_comp",
    [
        {"evaluated": False, "negative_marginal_utility": True, "marginal_utility": -1.0},
        {"comparative_evaluated": False, "redundant": True, "marginal_utility": -0.5},
        {"provenance": "synthetic_test", "comparative_evaluated": True, "harmful": True},
        {"provenance": "dry_run", "comparative_evaluated": True, "redundant": True},
        {"synthetic_test": True, "comparative_evaluated": True, "harmful": True},
        {"comparative_eval": {"evaluated": False, "marginal_utility": -2.0}},
    ],
)
def test_regression_06_rejects_unevaluated_or_synthetic_comparative_evidence(
    bad_comp: dict[str, Any],
) -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="bad_comp_organ",
        invoked=6,
        effective=0,
        live_waves=3,
        provenance="live_execution",
        comparative_evidence=bad_comp,
    )
    assert res.eligible_for_deletion is False
    assert res.status != pra.STATUS_RETIREMENT_CANDIDATE


# Finding #7: Self-referencing duplicate proof comparing normalized paths/identities.
@pytest.mark.parametrize(
    "self_dup",
    [
        "rules/abc.md",
        "./rules/abc.md",
        "rules\\abc.md",
        "RULES//abc.md",
    ],
)
def test_regression_07_rejects_self_referencing_duplicate_proof(self_dup: str) -> None:
    res = pra.classify_pillar4_retirement(
        organ_id="dup_self_organ",
        path="rules/abc.md",
        invoked=6,
        effective=0,
        live_waves=3,
        exact_duplicate_of=self_dup,
    )
    assert res.exact_duplicate_proof is False
    assert res.eligible_for_deletion is False


# Finding #8: No self-certification on audit_prompt_retirement / audit_session_start_budget.
def test_regression_08_requires_live_consumer_decision_delta_for_effective(
    tmp_path: Path,
) -> None:
    repo = _build_minimal_prompt_repo(tmp_path)
    _add_real_style_guard_files(repo)

    # Default scan without delta must stay INVOKED / 0.0.
    default_report = pra.audit_prompt_retirement(repo, emit_telemetry=False)
    assert default_report.findings
    assert default_report.effect_gate_evaluation["effective_state"] == "INVOKED"
    assert default_report.effect_gate_evaluation["operational_credit"] == 0.0

    # Synthetic / self-certified / no-op deltas remain non-effective.
    for bad_delta in (
        {"before": {"k": 1}, "after": {"k": 1}, "consumer_id": "downstream.consumer"},
        {"before": {"k": 0}, "after": {"k": 1}, "provenance": "synthetic_test"},
        {"before": {"k": 0}, "after": {"k": 1}, "self_certified": True},
        {"before": {"k": 0}, "after": {"k": 1}, "consumer_id": pra.PRODUCER_ID},
    ):
        bad_report = pra.audit_prompt_retirement(
            repo,
            emit_telemetry=False,
            consumer_decision_delta=bad_delta,
        )
        assert bad_report.effect_gate_evaluation["effective_state"] == "INVOKED"
        assert bad_report.effect_gate_evaluation["operational_credit"] == 0.0

    # Valid non-self-certified live delta with before != after earns EFFECTIVE / 1.0.
    good_delta = {
        "consumer_id": "downstream.pruner_planner",
        "provenance": "live_execution",
        "before": {"queued_prs": 0},
        "after": {"queued_prs": 1},
    }
    eff_report = pra.audit_prompt_retirement(
        repo,
        emit_telemetry=False,
        consumer_decision_delta=good_delta,
    )
    assert eff_report.effect_gate_evaluation["effective_state"] == "EFFECTIVE"
    assert eff_report.effect_gate_evaluation["operational_credit"] == 1.0

    # Session-start budget mirrors the same contract.
    _write_text(repo / "AGENTS.md", "# root\n")
    budget_default = pra.audit_session_start_budget(repo, emit_telemetry=False)
    assert budget_default.decision_effect["claimed_state"] == "INVOKED"
    assert budget_default.decision_effect["behavioral_delta"]["changed"] is False

    budget_eff = pra.audit_session_start_budget(
        repo,
        emit_telemetry=False,
        consumer_decision_delta=good_delta,
    )
    assert budget_eff.decision_effect["claimed_state"] == "EFFECTIVE"
    assert budget_eff.decision_effect["behavioral_delta"]["changed"] is True


# Finding #9: Empty-repo / 0-findings telemetry writes invoked, NEVER effective.
def test_regression_09_empty_repo_telemetry_never_emits_effective(
    tmp_path: Path,
) -> None:
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    ops_dir = empty_repo / ".ops"

    report = pra.audit_prompt_retirement(
        empty_repo,
        emit_telemetry=True,
        ops_dir=ops_dir,
        execution_id="exec-empty-prompt",
    )
    assert report.findings == []
    assert report.effect_gate_evaluation["effective_state"] == "INVOKED"

    budget = pra.audit_session_start_budget(
        empty_repo,
        emit_telemetry=True,
        ops_dir=ops_dir,
        execution_id="exec-empty-budget",
    )
    assert budget.opportunities == []
    assert budget.decision_effect["claimed_state"] == "INVOKED"

    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    rows = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows
    states = {r.get("state") for r in rows}
    assert "invoked" in states
    assert "effective" not in states


# Finding #10: Scalar string/bytes wave_ids raises TypeError.
@pytest.mark.parametrize("bad_waves", ["w1", b"w1", bytearray(b"w1")])
def test_regression_10_scalar_wave_ids_raises_type_error(bad_waves: Any) -> None:
    with pytest.raises(TypeError, match="wave_ids"):
        pra.classify_pillar4_retirement(
            organ_id="scalar_wave_organ",
            invoked=5,
            effective=0,
            wave_ids=bad_waves,
            ablation_marginal_utility=-1.0,
        )


# Finding #11: Reconcile retirement_candidates with ledger_summary.keep_organs.
def test_regression_11_reconciles_retirement_candidates_and_keep_organs(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    rows = [
        _ledger_record(
            "dual_signal_organ",
            state="invoked",
            wave_id="w1",
            detail={"comparative_eval": {"marginal_utility": -0.5, "redundant": True}},
        ),
        _ledger_record("dual_signal_organ", state="effective", wave_id="w1"),
        _ledger_record("dual_signal_organ", state="invoked", wave_id="w2"),
        _ledger_record(
            "dual_signal_organ",
            state="invoked",
            wave_id="w2",
            detail={"comparative_eval": {"marginal_utility": -0.5, "redundant": True}},
        ),
        _ledger_record("dual_signal_organ", state="effective", wave_id="w2"),
    ]
    _write_ledger(ops_dir, rows)

    audit = pra.audit_ledger_organs_pillar4(
        tmp_path,
        ops_dir=ops_dir,
        min_live_waves=2,
        min_fair_eval_invocations=3,
    )
    retire_set = set(audit["retirement_candidates"])
    keep_set = set(audit["ledger_summary"]["keep_organs"])
    assert retire_set.isdisjoint(keep_set)
    assert "dual_signal_organ" in retire_set
    assert "dual_signal_organ" not in keep_set


# Finding #12: AST-based guard verification rejects non-enforcing mentions.
def test_regression_12_ast_guard_verification_rejects_decoys_and_accepts_real(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "ast_repo"
    _write_text(
        repo / "rules" / "security.md",
        "\n".join(
            [
                "Never commit API keys or secrets to the repository.",
                "L1 and L2 coordinators must not directly edit source files.",
                "",
            ]
        ),
    )
    # Decoys: substring _KV_SECRET_RE, comment, string literal, dead unused assignment,
    # config key only in a tuple constant (never .get/subscripted).
    _write_text(
        repo / "hooks" / "decoy_guards.py",
        "\n".join(
            [
                "import re",
                "# _SECRET_RE and forbid_direct_code_edits_at in comment",
                '_KV_SECRET_RE = re.compile(r"key=val")',
                '_SECRET_RE = re.compile(r"unused_dead_assignment")',
                'MENTIONS = ("_SECRET_RE", "forbid_direct_code_edits_at")',
                "def redact(s: str) -> str:",
                '    return _KV_SECRET_RE.sub("***", s)',
                "",
            ]
        ),
    )
    assert pra.scan_gate_backed_prose_reminders(repo) == []

    # SyntaxError file is skipped fail-closed without crashing.
    _write_text(repo / "hooks" / "broken_guard.py", "def broken(:\n")
    assert pra.scan_gate_backed_prose_reminders(repo) == []

    # Real enforcing guard with used _SECRET_RE and .get("forbid_direct_code_edits_at").
    _write_text(
        repo / "hooks" / "real_guard.py",
        "\n".join(
            [
                "import re",
                '_SECRET_RE = re.compile(r"sk-[a-z0-9]+")',
                "def scan(text: str, topo: dict) -> bool:",
                '    return bool(_SECRET_RE.search(text)) or bool(topo.get("forbid_direct_code_edits_at"))',
                "",
            ]
        ),
    )
    findings = pra.scan_gate_backed_prose_reminders(repo)
    matched_markers = {f.metadata.get("guard_marker") for f in findings}
    assert "_SECRET_RE" in matched_markers
    assert "forbid_direct_code_edits_at" in matched_markers
    assert all(f.related_paths == ["hooks/real_guard.py"] for f in findings)


# Finding #13: Overlapping savings deduplication by unique (path, line_no).
def test_regression_13_deduplicates_overlapping_line_savings(tmp_path: Path) -> None:
    repo = tmp_path / "overlap_repo"
    _write_text(repo / "pyproject.toml", '[project]\nname = "demo"\nversion = "5.0.0"\n')
    _write_text(
        repo / "rules" / "overlap.md",
        "Never pass --no-verify and never force-push to shared branches.\n",
    )
    _write_text(
        repo / "hooks" / "guard_universal_safety.py",
        "\n".join(
            [
                "import re",
                "_NO_VERIFY_RE = re.compile(r'--no-verify')",
                "_FORCE_PUSH_RE = re.compile(r'--force')",
                "def check(cmd: str) -> bool:",
                "    return bool(_NO_VERIFY_RE.search(cmd) or _FORCE_PUSH_RE.search(cmd))",
                "",
            ]
        ),
    )
    report = pra.audit_prompt_retirement(repo, emit_telemetry=False)
    assert report.gate_backed_prose_count == 2
    assert len(report.findings) == 2
    assert report.total_estimated_lines_saved == 1
    raw_tokens = sum(f.estimated_tokens_saved for f in report.findings)
    raw_chars = sum(f.estimated_chars for f in report.findings)
    assert report.total_estimated_tokens_saved < raw_tokens
    assert report.total_estimated_chars_saved < raw_chars


# Finding #14: Non-product version filtering happens BEFORE suppression check.
def test_regression_14_non_product_version_does_not_suppress_stale_product_version(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "ver_repo"
    _write_text(repo / "pyproject.toml", '[project]\nname = "demo"\nversion = "5.0.0"\n')
    _write_text(
        repo / "rules" / "versions.md",
        "\n".join(
            [
                "Use Fractalpus v4.0 with Node v20.0.",
                "Use Fractalpus v4.0 on Node v5.0.0.",
                "Current release is v5.0.0 (older docs said v4.0).",
                "",
            ]
        ),
    )
    findings = pra.scan_stale_version_references(repo)
    lines_flagged = [f.line_start for f in findings]
    assert lines_flagged == [1, 2]
    assert all(f.metadata.get("detected_version") == "v4.0" for f in findings)
