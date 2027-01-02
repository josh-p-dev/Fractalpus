"""Behavioral tests for CI failure scar normalization and cement-free gate synthesis."""

from __future__ import annotations

import json

import pytest

from fractalpus.bridges.gh_actions_bridge import (
    WorkflowGenConfig,
    build_ci_failure_scar_records,
    generate_gh_actions_workflow,
    validate_workflow_yaml,
)
from fractalpus.epistemic.scar_to_gate_synthesizer import (
    FailureFamilySpec,
    GateProposal,
    ScarRecord,
    ScarToGateReport,
    detect_cement_test_antipatterns,
    normalize_scar,
    synthesize_ci_failure_gate_proposals,
    synthesize_scar_to_gate_proposals,
)


def _synthetic_win_host_path() -> str:
    return "C:" + "\\" + "Users" + "\\" + "example_user" + "\\" + "work" + "\\" + "repo" + "\\" + "app.py"


def _synthetic_posix_host_path() -> str:
    return "/" + "Users" + "/" + "example_user" + "/" + "dev" + "/" + "repo" + "/" + "runner.py"


def _synthetic_home_host_path() -> str:
    return "/" + "home" + "/" + "ci_bot" + "/" + "actions-runner" + "/" + "job.py"


def _synthetic_gh_token() -> str:
    return "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"


def _synthetic_api_key() -> str:
    return "sk" + "-" + "proj_abcdefghijklmnopqrstuvwxyz123456"


def test_build_ci_failure_scar_records_redacts_secrets_and_host_paths() -> None:
    win_path = _synthetic_win_host_path()
    posix_path = _synthetic_posix_host_path()
    home_path = _synthetic_home_host_path()
    gh_tok = _synthetic_gh_token()
    api_key = _synthetic_api_key()

    digest = {
        "failures": [
            {
                "job": "unit-tests",
                "step": "Run pytest",
                "message": f"Stale lock contention at {win_path} with token={gh_tok}",
                "target_path": win_path,
                "severity": "error",
            },
            {
                "job": "lint",
                "step": "Hygiene check",
                "message": f"BOM parse error reading {posix_path} and {home_path} Authorization: Bearer {api_key}",
                "target_path": "fractalpus/config.json",
                "severity": "critical",
            },
        ]
    }

    records = build_ci_failure_scar_records(digest)
    assert len(records) == 2

    serialized = json.dumps(records)
    for leaked in (win_path, posix_path, home_path, gh_tok, api_key):
        assert leaked not in serialized

    assert "<REDACTED_HOST_PATH>" in serialized
    assert "<REDACTED_SECRET>" in serialized

    by_target = {r["target_path"]: r for r in records}
    assert "" in by_target
    assert "fractalpus/config.json" in by_target
    assert by_target["fractalpus/config.json"]["severity"] == "critical"
    assert by_target[""]["severity"] == "high"

    for rec in records:
        scar = normalize_scar(rec)
        assert isinstance(scar, ScarRecord)
        assert scar.scar_id.startswith("ci-scar-")
        assert scar.hit_count >= 1


def test_build_ci_failure_scar_records_aggregates_and_sorts_deterministically() -> None:
    raw_a = [
        {"step": "check", "message": "BOM parse error in scripts/sync.py", "severity": "warning"},
        {"step": "lint", "message": "Stale lock timeout in fractalpus/bus/launcher.py", "severity": "low"},
        {"step": "check", "message": "BOM parse error in scripts/sync.py", "severity": "critical"},
    ]
    raw_b = list(reversed(raw_a))

    records_a = build_ci_failure_scar_records(raw_a)
    records_b = build_ci_failure_scar_records(raw_b)

    assert records_a == records_b
    assert len(records_a) == 2
    assert records_a[0]["hit_count"] == 2
    assert records_a[0]["severity"] == "critical"
    assert records_a[0]["target_path"] == "scripts/sync.py"
    assert records_a[1]["hit_count"] == 1
    assert records_a[1]["severity"] == "low"


def test_build_ci_failure_scar_records_parses_jobs_and_raw_logs() -> None:
    jobs_digest = {
        "jobs": [
            {
                "name": "build",
                "conclusion": "failure",
                "steps": [
                    {"name": "Checkout", "conclusion": "success"},
                    {
                        "name": "No-window check",
                        "conclusion": "failure",
                        "log": "Windows console-window flash in fractalpus/win_proc.py",
                    },
                ],
            },
            {
                "name": "skipped-job",
                "conclusion": "success",
            },
        ]
    }
    records = build_ci_failure_scar_records(jobs_digest)
    assert len(records) == 1
    assert "console-window flash" in records[0]["text"]
    assert records[0]["target_path"] == "fractalpus/win_proc.py"

    raw_log = (
        "# CI failure export\n"
        "Stale lock contention in fractalpus/bus/state.py\n"
        "Stale lock contention in fractalpus/bus/state.py\n"
    )
    log_records = build_ci_failure_scar_records(raw_log)
    assert len(log_records) == 1
    assert log_records[0]["hit_count"] == 2

    json_log_records = build_ci_failure_scar_records(json.dumps(jobs_digest))
    assert json_log_records == records


def test_build_ci_failure_scar_records_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="hit_count"):
        build_ci_failure_scar_records([{"message": "bad hit count", "hit_count": 0}])

    with pytest.raises(TypeError, match="Unsupported CI failure"):
        build_ci_failure_scar_records(12345)


def test_end_to_end_ci_digest_to_behavioral_gate_proposals() -> None:
    win_path = _synthetic_win_host_path()
    gh_tok = _synthetic_gh_token()
    digest = {
        "failures": [
            {
                "job": "windows-ci",
                "message": f"Windows console-window leak at {win_path} (token={gh_tok})",
                "hit_count": 3,
                "severity": "high",
            },
            {
                "job": "hygiene-ci",
                "message": "UTF-8 BOM parse error in scripts/sync.py",
                "target_path": "scripts/sync.py",
                "hit_count": 2,
                "severity": "high",
            },
        ]
    }

    report = synthesize_ci_failure_gate_proposals(digest, min_hits=2)
    assert isinstance(report, ScarToGateReport)
    assert report.total_scars_ingested == 2
    assert report.total_hits == 5
    assert report.s0_receipts["ci_bridge"]["scars_normalized"] == 2
    assert report.s0_receipts["ci_bridge"]["rejected_cement_count"] == 0

    by_family = {p.family_id: p for p in report.proposals}
    assert {"console_window_leak", "bom_parse_error"}.issubset(by_family.keys())

    for prop in report.proposals:
        assert isinstance(prop, GateProposal)
        assert detect_cement_test_antipatterns(prop.proposed_test_case) == ()
        assert detect_cement_test_antipatterns(prop.target_invariant) == ()

    serialized = json.dumps(report.to_dict())
    assert win_path not in serialized
    assert gh_tok not in serialized


def test_rejects_brittle_cement_test_antipatterns_in_proposals() -> None:
    line_pin_tpl = "def test_loc():\n    assert len(" + "lines" + ") == 250\n"
    py_pin_tpl = "def test_py():\n    assert '" + "3." + "11' in cfg\n"
    all_pin_tpl = "def test_all():\n    assert __" + "all" + "__ == ['a']\n"
    skill_pin_tpl = "def test_skills():\n    assert len(" + "skills" + ") == 42\n"

    assert "hardcoded_line_count_pin" in detect_cement_test_antipatterns(line_pin_tpl)
    assert "python_version_string_pin" in detect_cement_test_antipatterns(py_pin_tpl)
    assert "dunder_all_pin" in detect_cement_test_antipatterns(all_pin_tpl)
    assert "skill_or_registry_count_pin" in detect_cement_test_antipatterns(skill_pin_tpl)

    brittle_families = [
        FailureFamilySpec(
            family_id="brittle_line_pin",
            label="Brittle Line Count",
            patterns=(r"brittle_line_marker",),
            default_severity="high",
            prevention_leverage=1.1,
            target_invariant="Pin line count",
            proposed_gate_path="scripts/check_lines.py",
            test_template=line_pin_tpl,
        ),
        FailureFamilySpec(
            family_id="brittle_py_pin",
            label="Brittle Python Version",
            patterns=(r"brittle_py_marker",),
            default_severity="high",
            prevention_leverage=1.1,
            target_invariant="Pin runtime string",
            proposed_gate_path="scripts/check_py.py",
            test_template=py_pin_tpl,
        ),
        FailureFamilySpec(
            family_id="brittle_all_pin",
            label="Brittle Dunder All",
            patterns=(r"brittle_all_marker",),
            default_severity="high",
            prevention_leverage=1.1,
            target_invariant="Pin exports list",
            proposed_gate_path="scripts/check_all.py",
            test_template=all_pin_tpl,
        ),
        FailureFamilySpec(
            family_id="brittle_skill_pin",
            label="Brittle Skill Count",
            patterns=(r"brittle_skill_marker",),
            default_severity="high",
            prevention_leverage=1.1,
            target_invariant="Pin skill count",
            proposed_gate_path="scripts/check_skills.py",
            test_template=skill_pin_tpl,
        ),
    ]

    digest = [
        {"message": "brittle_line_marker failure"},
        {"message": "brittle_py_marker failure"},
        {"message": "brittle_all_marker failure"},
        {"message": "brittle_skill_marker failure"},
        {"message": "Stale lock contention blocked worker launch"},
    ]

    report = synthesize_ci_failure_gate_proposals(digest, extra_families=brittle_families)
    proposal_ids = [p.family_id for p in report.proposals]
    assert proposal_ids == ["stale_lock_contention"]

    rejected = report.s0_receipts["rejected_cement_proposals"]
    rejected_ids = {item["family_id"] for item in rejected}
    assert rejected_ids == {
        "brittle_all_pin",
        "brittle_line_pin",
        "brittle_py_pin",
        "brittle_skill_pin",
    }
    assert report.s0_receipts["ci_bridge"]["rejected_cement_count"] == 4

    # Existing default behavior on synthesize_scar_to_gate_proposals stays backwards compatible.
    legacy_report = synthesize_scar_to_gate_proposals(
        [{"message": "brittle_line_marker failure"}],
        extra_families=brittle_families,
    )
    assert [p.family_id for p in legacy_report.proposals] == ["brittle_line_pin"]


def test_workflow_generator_and_validator_backwards_compat() -> None:
    yaml_text = generate_gh_actions_workflow(WorkflowGenConfig(enable_self_heal=True))
    validation = validate_workflow_yaml(yaml_text)
    assert validation["valid"] is True
    assert validation["errors"] == []
