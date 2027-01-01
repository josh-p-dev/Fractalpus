"""Tests for ZO-3 media privacy rail auditor and checks_hygiene integration."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fractalpus.vitals.checks_hygiene import check_media_privacy_rail
from fractalpus.vitals.media_privacy_rail_auditor import audit_media_privacy_rail

_MARKER = "ghost-hands" + "-capture"
_CAP_DIR = ".ops" + "/" + "captures"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(repo: Path, gitignore: str | None = None) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "test@example.invalid")
    if gitignore is not None:
        (repo / ".gitignore").write_text(gitignore, encoding="utf-8")
        _git(repo, "add", ".gitignore")
    (repo / "README.md").write_text("# sample\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")


_BASE_GITIGNORE = "\n".join(
    [
        ".ops/",
        "browser-profile/",
        "*.mp4",
        "*.png",
        "*.jpg",
        "*.wav",
        "*" + _MARKER + "*",
        "!assets/sample-hero.jpg",
    ]
) + "\n"


def test_clean_repo_with_gitignored_local_recordings(tmp_path: Path) -> None:
    repo = tmp_path / "clean_repo"
    _init_repo(repo, _BASE_GITIGNORE)
    cap_dir = repo / ".ops" / "captures"
    cap_dir.mkdir(parents=True)
    (cap_dir / ("session" + ".mp4")).write_bytes(b"mp4")
    (cap_dir / ("frame" + ".png")).write_bytes(b"png")
    (cap_dir / ("clip" + ".wav")).write_bytes(b"wav")
    (cap_dir / ("trace-" + _MARKER + ".bin")).write_bytes(b"bin")

    result = audit_media_privacy_rail(repo)
    assert result["ok"] is True
    assert result["violations"] == []
    assert result["ignored_local_count"] >= 4
    assert result["gitignore_rules_loaded"] is True
    assert result["exempted_pattern_count"] == 1
    assert json.dumps(result)


def test_approved_tracked_asset_exempted_by_negation(tmp_path: Path) -> None:
    repo = tmp_path / "exempt_repo"
    _init_repo(repo, _BASE_GITIGNORE)
    asset = repo / "assets" / "sample-hero.jpg"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"jpg")
    _git(repo, "add", "-f", "assets/sample-hero.jpg")
    _git(repo, "commit", "-m", "add approved asset")

    result = audit_media_privacy_rail(repo)
    assert result["ok"] is True
    assert result["tracked_media_count"] == 0
    assert result["violations"] == []


def test_tracked_local_media_flagged(tmp_path: Path) -> None:
    repo = tmp_path / "tracked_leak"
    _init_repo(repo, _BASE_GITIGNORE)
    leak_video = repo / ("leak" + ".mp4")
    leak_audio = repo / ("leak" + ".wav")
    leak_marker = repo / ("note-" + _MARKER + ".txt")
    leak_video.write_bytes(b"v")
    leak_audio.write_bytes(b"a")
    leak_marker.write_text("m\n", encoding="utf-8")
    _git(repo, "add", "-f", leak_video.name, leak_audio.name, leak_marker.name)
    _git(repo, "commit", "-m", "leak")

    result = audit_media_privacy_rail(repo)
    assert result["ok"] is False
    assert result["tracked_media_count"] >= 3
    for item in result["violations"]:
        assert {"code", "kind", "path", "detail", "severity"} <= set(item.keys())
        assert item["severity"] == "alarm"
    assert json.dumps(result)


def test_staged_media_artifact_flagged(tmp_path: Path) -> None:
    repo = tmp_path / "staged_media"
    _init_repo(repo, _BASE_GITIGNORE)
    staged_file = repo / ("shot" + ".png")
    staged_file.write_bytes(b"png")
    _git(repo, "add", "-f", staged_file.name)

    result = audit_media_privacy_rail(repo)
    assert result["ok"] is False
    assert result["staged_violation_count"] >= 1
    assert any(v["code"] == "MEDIA_PRIVACY_STAGED_ARTIFACT" for v in result["violations"])


def test_staged_diff_referencing_capture_flagged(tmp_path: Path) -> None:
    repo = tmp_path / "staged_ref"
    _init_repo(repo, _BASE_GITIGNORE)
    doc = repo / "notes.md"
    ref_path = _CAP_DIR + "/" + "run-" + _MARKER + ".mp4"
    doc.write_text("See " + ref_path + "\n", encoding="utf-8")
    _git(repo, "add", "notes.md")

    result = audit_media_privacy_rail(repo)
    assert result["ok"] is False
    assert result["staged_violation_count"] >= 1
    assert any(v["code"] == "MEDIA_PRIVACY_STAGED_REFERENCE" for v in result["violations"])


def test_outbound_payload_violations_and_clean(tmp_path: Path) -> None:
    repo = tmp_path / "outbound_repo"
    _init_repo(repo, _BASE_GITIGNORE)
    bad_ref = _CAP_DIR + "/" + "clip" + ".mp4"
    nested = {
        "summary": "all good",
        "items": ["clean text", {"evidence": "attach " + bad_ref}],
    }
    bad_result = audit_media_privacy_rail(repo, outbound_payloads=nested)
    assert bad_result["ok"] is False
    assert bad_result["outbound_violation_count"] >= 1
    assert any(v["code"] == "MEDIA_PRIVACY_OUTBOUND_REFERENCE" for v in bad_result["violations"])

    clean_payload = {
        "summary": "published",
        "items": ["banner assets/sample-hero.jpg"],
    }
    clean_result = audit_media_privacy_rail(repo, outbound_payloads=clean_payload)
    assert clean_result["ok"] is True
    assert clean_result["outbound_violation_count"] == 0


def test_non_git_directory_fails_closed(tmp_path: Path) -> None:
    non_git = tmp_path / "not_a_repo"
    non_git.mkdir()

    result = audit_media_privacy_rail(non_git)
    assert result["ok"] is False
    assert len(result["audit_errors"]) >= 1
    assert any(v["kind"] == "audit_error" for v in result["violations"])
    assert json.dumps(result)


def test_check_media_privacy_rail_and_telemetry(tmp_path: Path) -> None:
    repo = tmp_path / "hygiene_repo"
    _init_repo(repo, _BASE_GITIGNORE)
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    clean = check_media_privacy_rail(repo)
    assert clean["status"] == "ok"
    assert clean["ok"] is True
    assert clean["alarms"] == []
    assert any(ops_dir.rglob("*.jsonl"))

    leak = repo / ("demo-" + _MARKER + ".mp4")
    leak.write_bytes(b"mp4")
    _git(repo, "add", "-f", leak.name)

    alarm_res = check_media_privacy_rail(repo)
    assert alarm_res["status"] == "alarm"
    assert alarm_res["ok"] is False
    assert len(alarm_res["alarms"]) >= 1
    assert {"code", "severity", "detail"} <= set(alarm_res["alarms"][0].keys())
