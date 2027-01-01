"""Tests for XS-3 (#7481): mission-contract scope drift auditor."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fractalpus.intent_archaeology.audit_pipeline import run_audit_pipeline
from fractalpus.intent_archaeology.drift_auditor import (
    CLASS_FORBIDDEN,
    CLASS_IN_SCOPE,
    CLASS_OUT_OF_SCOPE,
    CLASS_UNGROUNDED,
    audit_mission_scope_drift,
    extract_paths_from_unified_diff,
    normalize_and_validate_path,
)


def _write_mission(repo_root: Path, payload: dict) -> Path:
    ops = repo_root / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    path = ops / "MISSION.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _init_git_repo(repo_root: Path) -> None:
    subprocess.run(["git", "init", str(repo_root)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_root), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_root), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )


def test_active_mission_in_scope_no_drift(tmp_path: Path) -> None:
    _write_mission(
        tmp_path,
        {
            "mission_id": "m-001",
            "status": "active",
            "superseded_by": None,
            "scope_repo": "org/repo",
            "allowed_globs": ["src/**/*.py", "tests/test_*.py"],
            "forbidden_globs": ["secrets/*"],
        },
    )
    report = audit_mission_scope_drift(
        tmp_path,
        changed_files=["src/app/main.py", "tests/test_main.py"],
        scope_repo="org/repo",
    )
    assert report.drift_detected is False
    assert report.severity == "none"
    assert report.mission_status == "active"
    assert report.mission_id == "m-001"
    assert set(report.in_scope_files) == {"src/app/main.py", "tests/test_main.py"}
    assert report.out_of_scope_files == ()
    assert report.forbidden_hits == ()
    assert report.classifications["src/app/main.py"] == CLASS_IN_SCOPE


def test_out_of_scope_and_forbidden_detection(tmp_path: Path) -> None:
    _write_mission(
        tmp_path,
        {
            "mission_id": "m-002",
            "status": "active",
            "superseded_by": None,
            "owned_globs": ["fractalpus/intent_archaeology/*.py"],
            "forbidden_globs": ["fractalpus-native/*"],
            "non_goals": ["deploy/*"],
        },
    )
    report = audit_mission_scope_drift(
        tmp_path,
        changed_files=[
            "fractalpus/intent_archaeology/drift_auditor.py",
            "docs/unrelated.md",
            "fractalpus-native/src/lib.rs",
            "deploy/prod.yml",
        ],
    )
    assert report.drift_detected is True
    assert report.severity == "critical"
    assert report.in_scope_files == ("fractalpus/intent_archaeology/drift_auditor.py",)
    assert report.out_of_scope_files == ("docs/unrelated.md",)
    assert set(report.forbidden_hits) == {"fractalpus-native/src/lib.rs", "deploy/prod.yml"}
    assert report.classifications["docs/unrelated.md"] == CLASS_OUT_OF_SCOPE
    assert report.classifications["fractalpus-native/src/lib.rs"] == CLASS_FORBIDDEN
    assert report.classifications["deploy/prod.yml"] == CLASS_FORBIDDEN


def test_missing_inactive_superseded_mismatch_malformed_no_false_positive(
    tmp_path: Path,
) -> None:
    # Missing
    missing = audit_mission_scope_drift(tmp_path, changed_files=["a/b.py"])
    assert missing.drift_detected is False
    assert missing.mission_status == "missing"
    assert missing.classifications["a/b.py"] == CLASS_UNGROUNDED

    # Inactive
    _write_mission(tmp_path, {"mission_id": "m-old", "status": "completed", "allowed_globs": ["x/*"]})
    inactive = audit_mission_scope_drift(tmp_path, changed_files=["a/b.py"])
    assert inactive.drift_detected is False
    assert inactive.mission_status == "inactive"

    # Superseded
    _write_mission(
        tmp_path,
        {"mission_id": "m-sup", "status": "active", "superseded_by": "m-next", "allowed_globs": ["x/*"]},
    )
    sup = audit_mission_scope_drift(tmp_path, changed_files=["a/b.py"])
    assert sup.drift_detected is False
    assert sup.mission_status == "superseded"

    # Mismatched scope_repo
    _write_mission(
        tmp_path,
        {"mission_id": "m-other", "status": "active", "scope_repo": "other/repo", "allowed_globs": ["x/*"]},
    )
    mismatch = audit_mission_scope_drift(tmp_path, changed_files=["a/b.py"], scope_repo="org/repo")
    assert mismatch.drift_detected is False
    assert mismatch.mission_status == "scope_mismatch"

    # Malformed JSON
    (tmp_path / ".ops" / "MISSION.json").write_text("{not valid json", encoding="utf-8")
    malformed = audit_mission_scope_drift(tmp_path, changed_files=["a/b.py"])
    assert malformed.drift_detected is False
    assert malformed.mission_status == "malformed"


def test_path_traversal_absolute_rejection_and_scrubbing(tmp_path: Path) -> None:
    _write_mission(
        tmp_path,
        {"mission_id": "m-sec", "status": "active", "allowed_globs": ["src/*"]},
    )
    assert normalize_and_validate_path("../etc/passwd") is None
    assert normalize_and_validate_path("/etc/passwd") is None
    assert normalize_and_validate_path("C:" + "\\Windows\\System32\\cmd.exe") is None
    assert normalize_and_validate_path("./src/ok.py") == "src/ok.py"

    synth_prefix = "sk" + "-or-v1-"
    home_leak = "C:" + "/Users/" + "alice/" + synth_prefix + "1234567890abcdef"
    report = audit_mission_scope_drift(
        tmp_path,
        changed_files=["../escape.py", "/abs/file.py", home_leak, "src/ok.py"],
    )
    assert report.in_scope_files == ("src/ok.py",)
    assert len(report.rejected_paths) == 3
    as_dict = report.to_dict()
    serialized = json.dumps(as_dict)
    assert "alice" not in serialized
    assert synth_prefix not in serialized


def test_extract_paths_from_unified_diff() -> None:
    diff = (
        "diff --git a/src/foo.py b/src/foo.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/foo.py\n"
        "+++ b/src/foo.py\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
        "diff --git a/src/new.py b/src/new.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/src/new.py\n"
    )
    paths = extract_paths_from_unified_diff(diff)
    assert paths == ["src/foo.py", "src/new.py"]


def test_s1_unconfigured_degrades_honestly_to_s0(tmp_path: Path) -> None:
    _write_mission(
        tmp_path,
        {"mission_id": "m-s1", "status": "active", "allowed_globs": ["src/*"]},
    )
    report = audit_mission_scope_drift(
        tmp_path,
        changed_files=["docs/x.md"],
        mode="s1_hosted_jev",
        jev_client=None,
    )
    assert report.mode == "s0_deterministic"
    assert report.s1_semantic_result is not None
    assert report.s1_semantic_result["ok"] is False
    assert report.s1_semantic_result["status"] == "unconfigured_degraded_to_s0"


def test_run_audit_pipeline_attaches_mission_drift(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    _write_mission(
        tmp_path,
        {"mission_id": "m-e2e", "status": "active", "allowed_globs": ["fractalpus/*"]},
    )
    payload = run_audit_pipeline(tmp_path, mode="dyad")
    assert payload["ok"] is True
    assert "drift_summary" in payload
    assert "mission_drift" in payload
    md = payload["mission_drift"]
    assert md["mission_status"] == "active"
    assert md["mission_id"] == "m-e2e"
    assert md["drift_detected"] is False
    assert md["mode"] == "s0_deterministic"
    report_path = Path(payload["audit_json_path"])
    saved = json.loads(report_path.read_text(encoding="utf-8"))
    assert "mission_drift" in saved
    assert "drift_summary" in saved
