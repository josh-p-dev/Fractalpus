"""Real behavioral tests for SmartScripts Media & Humanizer Briefing Packs (media/*)."""

from __future__ import annotations

import importlib
import json
import subprocess
from pathlib import Path

import pytest

from fractalpus.smartscripts.library.media_packs import (
    PACK_HANDLERS,
    is_spoken_clean,
    main,
    run_media_architecture_tour,
    run_media_incident_postmortem,
    run_media_pr_explainer,
    run_media_release_announcement,
    run_media_voice_memo,
    run_media_weekly_digest,
    run_pack,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MEDIA_PACKS_DIR = REPO_ROOT / "smartscripts" / "packs" / "media"

EXPECTED_PACK_IDS = (
    "media-voice-memo",
    "media-weekly-digest",
    "media-pr-explainer",
    "media-architecture-tour",
    "media-incident-postmortem",
    "media-release-announcement",
)

REQUIRED_ENVELOPE_KEYS = {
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


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


def _init_temp_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Sample Dev")

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "sample-app"\nversion = "1.4.2"\n\n'
        '[project.scripts]\nsample-cli = "sample_app.cli:main"\n',
        encoding="utf-8",
    )
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## v1.4.2\n- Added faster deterministic briefings\n- Fixed retry jitter under load\n",
        encoding="utf-8",
    )
    pkg = repo / "sample_app"
    (pkg / "commands").mkdir(parents=True)
    (pkg / "cli.py").write_text("def main():\n    return 0\n", encoding="utf-8")
    (pkg / "commands" / "status.py").write_text("def run():\n    return 'ok'\n", encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial project scaffold and CLI entrypoint")
    _git(repo, "tag", "v1.4.2")

    (pkg / "cli.py").write_text("def main():\n    print('ready')\n    return 0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(
        repo,
        "commit",
        "-m",
        "Harden retry loop for 1a2b3c4d https://example.com/pr/42 --strict-mode src/retry/core.py",
    )
    return repo


def _assert_envelope(result: dict, expected_pack_id: str) -> None:
    assert set(result.keys()) == REQUIRED_ENVELOPE_KEYS
    assert result["ok"] is True
    assert result["pack_id"] == expected_pack_id
    assert result["category"] == "media"
    assert result["cost_tier"] == "s0_deterministic"
    assert isinstance(result["elapsed_ms"], float)
    assert result["elapsed_ms"] >= 0.0
    # Must be strictly JSON-serializable
    json.dumps(result)


# ---------------------------------------------------------------------------
# 1. Manifests validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pack_id", EXPECTED_PACK_IDS)
def test_manifest_schema_and_entrypoint_resolution(pack_id: str) -> None:
    manifest_path = MEDIA_PACKS_DIR / f"{pack_id}.smartscript.json"
    assert manifest_path.is_file(), f"Missing manifest: {manifest_path}"

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert data["schema_version"] == "smartscript.v2"
    assert data["id"] == pack_id
    assert data["category"] == "media"
    assert data["cost_tier"] == "s0_deterministic"
    assert isinstance(data["name"], str) and data["name"].strip()
    assert isinstance(data["description"], str) and data["description"].strip()
    assert isinstance(data["tags"], list) and len(data["tags"]) >= 3

    schema = data["input_schema"]
    assert schema["type"] == "object"
    assert isinstance(schema["properties"], dict)
    assert isinstance(schema["required"], list)

    stages = data["stages"]
    assert isinstance(stages, list) and len(stages) >= 2
    for stage in stages:
        assert {"id", "kind", "description"}.issubset(stage.keys())

    mod_name, fn_name = data["entrypoint"].split(":", 1)
    mod = importlib.import_module(mod_name)
    resolved = getattr(mod, fn_name)
    assert resolved is PACK_HANDLERS[pack_id]


# ---------------------------------------------------------------------------
# 2. Handler behavioral tests on real temporary git repos
# ---------------------------------------------------------------------------


def test_voice_memo_spoken_clean_and_metrics(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    res = run_media_voice_memo(repo, topic="Reliability sprint", commit_limit=10, target_wpm=150)
    _assert_envelope(res, "media-voice-memo")

    metrics = res["metrics"]
    for key in (
        "word_count",
        "estimated_duration_seconds",
        "estimated_duration_minutes",
        "target_wpm",
        "commit_count",
        "spoken_clean_verified",
        "podcast_available",
    ):
        assert key in metrics

    assert metrics["commit_count"] == 2
    assert metrics["spoken_clean_verified"] is True
    assert metrics["word_count"] >= 150
    assert isinstance(metrics["podcast_available"], bool)

    spoken_body = res["markdown"].split("## Spoken Script", 1)[1].strip()
    assert is_spoken_clean(spoken_body)
    assert "1a2b3c4d" not in spoken_body
    assert "https://example.com" not in spoken_body
    assert "--strict-mode" not in spoken_body
    assert "src/retry/core.py" not in spoken_body


def test_weekly_digest_and_dialogue_seed(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    res = run_media_weekly_digest(repo, days=7)
    _assert_envelope(res, "media-weekly-digest")

    metrics = res["metrics"]
    assert metrics["days"] == 7
    assert metrics["commit_count"] >= 2
    assert metrics["tag_count"] >= 1
    assert metrics["dialogue_turns"] >= 4

    assert "Maya" in res["markdown"]
    assert "Leo" in res["markdown"]
    assert "v1.4.2" in res["markdown"]


def test_pr_explainer_git_fallback_and_explicit_diff(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    # origin/main does not exist in temp repo -> must gracefully fall back to HEAD~1..HEAD
    res = run_media_pr_explainer(repo, base_ref="origin/main", head_ref="HEAD")
    _assert_envelope(res, "media-pr-explainer")

    assert res["metrics"]["files_changed"] == 1
    assert res["metrics"]["insertions"] >= 1
    assert res["metrics"]["subsystem_count"] == 1
    assert res["metrics"]["risk_level"] in {"low", "medium", "high"}
    for heading in ("## What changed", "## Affected subsystems", "## Risk & blast radius", "## Verification checklist"):
        assert heading in res["markdown"]

    # Explicit diff_text mode
    sample_diff = (
        "diff --git a/api/router.py b/api/router.py\n"
        "--- a/api/router.py\n"
        "+++ b/api/router.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+def health():\n"
        "+    return True\n"
    )
    res2 = run_media_pr_explainer(repo, diff_text=sample_diff)
    _assert_envelope(res2, "media-pr-explainer")
    assert res2["metrics"]["files_changed"] == 1
    assert res2["metrics"]["insertions"] == 2


def test_architecture_tour_inspects_layout_and_entrypoints(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    res = run_media_architecture_tour(repo, max_depth=2)
    _assert_envelope(res, "media-architecture-tour")

    metrics = res["metrics"]
    assert metrics["top_level_dirs"] >= 1
    assert metrics["entrypoint_count"] >= 1
    assert metrics["config_files_found"] >= 1
    assert metrics["command_files_found"] >= 2
    assert "sample-cli" in res["markdown"]
    assert "pyproject.toml" in res["markdown"]


def test_incident_postmortem_honesty_ladder_and_secret_scrubbing(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    fake_sk = "sk-" + "proj-secret1234567890abcd"
    fake_gh = "ghp_" + "1234567890abcdefghij"
    fake_win_path = "C:\\Users\\" + "alice\\secret\\creds.env"
    fake_unix_path = "/Users/" + "bob/project/key.pem"
    leaky_logs = (
        f"2026-12-29T10:00:01Z ERROR Auth failed using {fake_sk}\n"
        f"2026-12-29T10:00:02Z CRITICAL Token {fake_gh} rejected\n"
        f"2026-12-29T10:00:03Z ERROR Failed reading {fake_win_path} and {fake_unix_path}"
    )
    res = run_media_incident_postmortem(
        repo,
        log_text=leaky_logs,
        incident_title="Auth Gateway Outage",
        commit_limit=5,
    )
    _assert_envelope(res, "media-incident-postmortem")

    serialized = json.dumps(res)
    assert fake_sk not in serialized
    assert fake_gh not in serialized
    assert "alice\\secret" not in serialized
    assert ("/Users/" + "bob") not in serialized

    for section in (
        "## Timeline",
        "## Confirmed facts vs hypotheses",
        "### Confirmed facts (directly observed)",
        "### Hypotheses (require verification)",
        "## Root cause",
        "## Blast radius",
        "## Concrete prevention gates",
    ):
        assert section in res["markdown"]


def test_release_announcement_reads_changelog_and_scrubs_secrets(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    res = run_media_release_announcement(repo)
    _assert_envelope(res, "media-release-announcement")
    assert res["metrics"]["version"] == "1.4.2"
    assert "Added faster deterministic briefings" in res["markdown"]

    fake_sk = "sk-" + "live-9999888877776666"
    fake_unix_path = "/Users/" + "bob/project"
    res_explicit = run_media_release_announcement(
        repo,
        version="2.0.0",
        notes=f"- Shipped L0 workflow with {fake_sk} at {fake_unix_path}",
    )
    serialized = json.dumps(res_explicit)
    assert fake_sk not in serialized
    assert fake_unix_path not in serialized
    assert "2.0.0" in res_explicit["markdown"]


# ---------------------------------------------------------------------------
# 3. Dispatcher & CLI tests
# ---------------------------------------------------------------------------


def test_run_pack_unknown_raises_key_error() -> None:
    with pytest.raises(KeyError):
        run_pack("media-does-not-exist")


def test_cli_list_and_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _init_temp_git_repo(tmp_path)

    rc_list = main(["--list"])
    assert rc_list == 0
    out_list = capsys.readouterr().out
    for pack_id in EXPECTED_PACK_IDS:
        assert pack_id in out_list

    rc_run = main(["run", "media-voice-memo", "--repo-root", str(repo), "--topic", "CLI check", "--json"])
    assert rc_run == 0
    payload = json.loads(capsys.readouterr().out)
    _assert_envelope(payload, "media-voice-memo")
