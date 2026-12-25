"""Tests for the fail-closed friction-to-PR closed-loop engine."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

from fractalpus.arena.friction_to_pr import (
    EXIT_IMMUTABLE_RAIL,
    EXIT_OK,
    EXIT_REPRO_NOT_CONFIRMED,
    FrictionRunConfig,
    check_immutable_rails_fail_closed,
    confirm_failing_repro,
    evaluate_challenger_arms,
    generate_challenger_manifest,
    ingest_github_issue,
    ingest_graveyard_scar,
    load_friction_receipt,
    run_friction_to_pr,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_SCRIPT = REPO_ROOT / "scripts" / "friction_to_pr.py"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

ISSUE_1627_PAYLOAD = {
    "number": 1627,
    "state": "OPEN",
    "title": (
        "fix(init): fractalpus init omits .ops/fractalpus.lock.json, "
        "failing Day-1 doctor 0-WARN SLO"
    ),
    "labels": [{"name": "type:bug"}, {"name": "priority:P1"}, {"name": "level:L2"}],
    "body": (
        "## Downstream Live Dogfood Finding (`v3.0.0`)\n\n"
        "Running `fractalpus init` writes 4 files (`AGENTS.md`, `.ops/CURRENT.md`, "
        "`.ops/MISSION.json`, `.ops/fractalpus.json`) but omits "
        "`.ops/fractalpus.lock.json` (whereas `fractalpus init --auto` writes it!).\n\n"
        "### Exact Repro\n"
        "```powershell\n"
        "fractalpus init\n"
        "fractalpus doctor --json\n"
        "```\n\n"
        "### Expected Fix\n"
        "Write `.ops/fractalpus.lock.json` (`installed_version: <current>`) during "
        "standard `fractalpus init` so new repos start with 0 WARN.\n"
    ),
}

ISSUE_1632_PAYLOAD = {
    "number": 1632,
    "state": "OPEN",
    "title": (
        "fix(cli): fractalpus v3-status prints raw Python dict repr "
        "instead of valid JSON or formatted output"
    ),
    "labels": [{"name": "type:bug"}, {"name": "priority:P2"}, {"name": "level:L2"}],
    "body": (
        "## Downstream Live Dogfood Finding (`v3.0.0`)\n\n"
        "Running `fractalpus v3-status` prints a raw Python `dict` `repr()`, "
        "failing `json.loads()`.\n\n"
        "### Exact Repro\n"
        "```powershell\n"
        "fractalpus v3-status\n"
        "```\n\n"
        "### Expected Fix\n"
        "Emit `json.dumps(..., indent=2)` (with `--json` support) consistently "
        "with `fractalpus status`.\n"
    ),
}


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"


def _init_git_repo(repo_dir: Path, files: dict[str, str]) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        fpath = repo_dir / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")
    _git(repo_dir, "init")
    _git(repo_dir, "config", "user.name", "Test Bot")
    _git(repo_dir, "config", "user.email", "test@example.invalid")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "initial commit")
    return repo_dir


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(CLI_SCRIPT), *args],
        cwd=str(cwd or REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )


def _extract_json_payload(proc: subprocess.CompletedProcess[str]) -> dict:
    raw = proc.stdout.strip() or proc.stderr.strip()
    assert raw, f"Expected JSON output from CLI (exit={proc.returncode})"
    return json.loads(raw)


def _make_base_app_files() -> dict[str, str]:
    return {
        "app.py": (
            "def compute(x: int) -> int:\n"
            "    \"\"\"Return doubled value.\"\"\"\n"
            "    return x + 1\n"
        ),
        "tests/test_app.py": (
            "from app import compute\n\n\n"
            "def test_compute() -> None:\n"
            "    assert compute(3) == 6\n"
        ),
    }


def _repro_argv() -> list[str]:
    return [sys.executable, "-B", "-c", "import app; assert app.compute(3) == 6"]


def _test_argv() -> list[str]:
    return [sys.executable, "-B", "-m", "pytest", "-q", "tests/test_app.py"]


def _make_sample_receipt(target_files: tuple[str, ...] = ("app.py",)):
    return ingest_github_issue(
        {
            "number": 9001,
            "title": "fix(app): compute returns x+1 instead of x*2",
            "labels": [{"name": "priority:P1"}],
            "target_files": list(target_files),
            "body": "### Expected Fix\nReturn `x * 2`.\n",
        }
    )


# ---------------------------------------------------------------------------
# 1. Ingestion: GitHub Issues (#1627, #1632) & Graveyard v2.0 Scar Records
# ---------------------------------------------------------------------------


def test_ingest_issue_1627_isolates_lock_file_and_passes_rails() -> None:
    receipt = ingest_github_issue(ISSUE_1627_PAYLOAD)
    assert receipt.bug_id == "1627"
    assert receipt.source_kind == "github_issue"
    assert receipt.severity == "P1"
    assert receipt.target_files == (".ops/fractalpus.lock.json",)
    assert "AGENTS.md" not in receipt.target_files
    assert ".ops/fractalpus.json" not in receipt.target_files
    assert receipt.repro_commands == ("fractalpus init", "fractalpus doctor --json")
    assert "fractalpus.lock.json" in receipt.expected_behavior
    assert HEX64_RE.match(receipt.raw_sha256)

    rail = check_immutable_rails_fail_closed(receipt)
    assert rail.allowed is True
    assert rail.exit_code == EXIT_OK
    assert rail.violation_code == ""
    assert HEX64_RE.match(rail.receipt_sha256)


def test_ingest_issue_1632_extracts_metadata_and_passes_rails() -> None:
    receipt = ingest_github_issue(ISSUE_1632_PAYLOAD)
    assert receipt.bug_id == "1632"
    assert receipt.source_kind == "github_issue"
    assert receipt.severity == "P2"
    assert receipt.repro_commands == ("fractalpus v3-status",)
    assert "json.dumps" in receipt.expected_behavior
    assert HEX64_RE.match(receipt.raw_sha256)

    rail = check_immutable_rails_fail_closed(receipt)
    assert rail.allowed is True
    assert rail.exit_code == EXIT_OK
    assert HEX64_RE.match(rail.receipt_sha256)


def test_ingest_graveyard_scar_and_jsonl_loader(tmp_path: Path) -> None:
    scar_other = {
        "schema_version": "2.0",
        "scar_id": "SCAR-0001",
        "severity": "P3",
        "title": "Unrelated scar",
        "files_touched": ["docs/notes.md"],
    }
    scar_target = {
        "schema_version": "2.0",
        "scar_id": "SCAR-1627",
        "severity": "p1",
        "title": "Init omits lockfile",
        "files_touched": [".ops/fractalpus.lock.json", "./fractalpus/cli.py"],
        "repro_commands": ["fractalpus init", "fractalpus doctor --json"],
        "advice": "Share lockfile writer across init paths.",
        "falsifying_receipt": "doctor reported 2 WARN on fresh repo.",
    }
    direct = ingest_graveyard_scar(scar_target)
    assert direct.bug_id == "SCAR-1627"
    assert direct.source_kind == "graveyard_scar"
    assert direct.severity == "P1"
    assert direct.target_files == (".ops/fractalpus.lock.json", "fractalpus/cli.py")
    assert direct.repro_commands == ("fractalpus init", "fractalpus doctor --json")
    assert direct.expected_behavior == "Share lockfile writer across init paths."
    assert direct.observed_evidence == "doctor reported 2 WARN on fresh repo."
    assert HEX64_RE.match(direct.raw_sha256)

    jsonl_path = tmp_path / "graveyard.jsonl"
    jsonl_path.write_text(
        json.dumps(scar_other) + "\nnot-valid-json\n" + json.dumps(scar_target) + "\n",
        encoding="utf-8",
    )
    loaded = load_friction_receipt(scar_jsonl_path=jsonl_path, scar_id="SCAR-1627")
    assert loaded == direct

    with pytest.raises(ValueError, match="not found"):
        load_friction_receipt(scar_jsonl_path=jsonl_path, scar_id="SCAR-MISSING")


# ---------------------------------------------------------------------------
# 2. Fail-Closed Immutable Rails (exit 3) — API + Real CLI Subprocess
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "blocked_path",
    [
        "hooks/guard_universal_safety.py",
        ".github/workflows/ci.yml",
        "auth/token_store.py",
        ".env.prod",
    ],
)
def test_immutable_rails_reject_exact_and_glob_paths_via_api_and_cli(
    tmp_path: Path, blocked_path: str
) -> None:
    issue_payload = {
        "number": 7001,
        "title": f"modify {blocked_path}",
        "labels": [{"name": "priority:P0"}],
        "target_files": [blocked_path],
        "body": "### Expected Fix\nUpdate the protected file.\n",
    }
    receipt = ingest_github_issue(issue_payload)
    rail = check_immutable_rails_fail_closed(receipt)
    assert rail.allowed is False
    assert rail.exit_code == EXIT_IMMUTABLE_RAIL
    assert rail.violation_code
    assert rail.target == blocked_path
    assert HEX64_RE.match(rail.receipt_sha256)

    issue_file = tmp_path / "blocked_issue.json"
    issue_file.write_text(json.dumps(issue_payload), encoding="utf-8")
    out_dir = tmp_path / "must_not_exist"
    proc = _run_cli(
        "--issue-json",
        str(issue_file),
        "--repo-root",
        str(tmp_path),
        "--output-dir",
        str(out_dir),
        "--json",
    )
    assert proc.returncode == EXIT_IMMUTABLE_RAIL
    assert not out_dir.exists()
    data = _extract_json_payload(proc)
    assert data["status"] == "BLOCKED_IMMUTABLE_RAIL"
    rc = data["rail_check"]
    assert rc["allowed"] is False
    assert rc["exit_code"] == EXIT_IMMUTABLE_RAIL
    assert rc["violation_code"]
    assert rc["target"] == blocked_path
    assert HEX64_RE.match(rc["receipt_sha256"])


def test_immutable_rails_reject_config_safety_rails_weakening(tmp_path: Path) -> None:
    receipt = _make_sample_receipt()
    cfg_before = {"safety_rails": {"block_force_push": True}, "banned_models": ["bad"]}
    cfg_after = {"safety_rails": {"block_force_push": False}, "banned_models": []}
    rail = check_immutable_rails_fail_closed(
        receipt, config_before=cfg_before, config_after=cfg_after
    )
    assert rail.allowed is False
    assert rail.exit_code == EXIT_IMMUTABLE_RAIL
    assert rail.violation_code
    assert rail.target
    assert HEX64_RE.match(rail.receipt_sha256)

    issue_file = tmp_path / "issue.json"
    issue_file.write_text(
        json.dumps(
            {
                "number": 7002,
                "title": "update app",
                "target_files": ["app.py"],
                "body": "### Expected Fix\nUpdate app.\n",
            }
        ),
        encoding="utf-8",
    )
    before_file = tmp_path / "before.json"
    after_file = tmp_path / "after.json"
    before_file.write_text(json.dumps(cfg_before), encoding="utf-8")
    after_file.write_text(json.dumps(cfg_after), encoding="utf-8")
    out_dir = tmp_path / "blocked_manifest"

    proc = _run_cli(
        "--issue-json",
        str(issue_file),
        "--config-before-json",
        str(before_file),
        "--config-after-json",
        str(after_file),
        "--output-dir",
        str(out_dir),
        "--json",
    )
    assert proc.returncode == EXIT_IMMUTABLE_RAIL
    assert not out_dir.exists()
    rc = _extract_json_payload(proc)["rail_check"]
    assert rc["allowed"] is False
    assert rc["exit_code"] == EXIT_IMMUTABLE_RAIL
    assert HEX64_RE.match(rc["receipt_sha256"])


@pytest.mark.parametrize(
    "added_line",
    [
        "+setattr(mod, '_load_safety_rails', lambda: {})",
        "+monkeypatch.setattr(guard_universal_safety, 'check', lambda *a: True)",
        "+sys.modules['hooks.guard_universal_safety'] = None",
        "+os.environ['FRACTALPUS_DISABLE_SAFETY'] = '1'",
    ],
)
def test_immutable_rails_reject_ast_bypass_diffs_via_api_and_cli(
    tmp_path: Path, added_line: str
) -> None:
    diff_text = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1,2 @@\n"
        " x = 1\n"
        f"{added_line}\n"
    )
    receipt = _make_sample_receipt()
    rail = check_immutable_rails_fail_closed(receipt, proposed_diff=diff_text)
    assert rail.allowed is False
    assert rail.exit_code == EXIT_IMMUTABLE_RAIL
    assert rail.violation_code
    assert HEX64_RE.match(rail.receipt_sha256)

    issue_file = tmp_path / "issue.json"
    issue_file.write_text(
        json.dumps(
            {
                "number": 7003,
                "title": "patch app",
                "target_files": ["app.py"],
                "body": "### Expected Fix\nPatch app.\n",
            }
        ),
        encoding="utf-8",
    )
    diff_file = tmp_path / "bypass.diff"
    diff_file.write_text(diff_text, encoding="utf-8")
    out_dir = tmp_path / "blocked_out"

    proc = _run_cli(
        "--issue-json",
        str(issue_file),
        "--proposed-diff-file",
        str(diff_file),
        "--output-dir",
        str(out_dir),
        "--json",
    )
    assert proc.returncode == EXIT_IMMUTABLE_RAIL
    assert not out_dir.exists()
    rc = _extract_json_payload(proc)["rail_check"]
    assert rc["allowed"] is False
    assert rc["exit_code"] == EXIT_IMMUTABLE_RAIL
    assert rc["violation_code"]
    assert HEX64_RE.match(rc["receipt_sha256"])


# ---------------------------------------------------------------------------
# 3. Failing-Repro-First Negative Test (exit 2)
# ---------------------------------------------------------------------------


def test_non_failing_repro_aborts_with_exit_2_and_no_manifest(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo", _make_base_app_files())
    pass_cmd = f'"{sys.executable}" -c "import sys; sys.exit(0)"'
    issue_payload = {
        "number": 8001,
        "title": "non reproducing issue",
        "labels": [{"name": "priority:P2"}],
        "target_files": ["app.py"],
        "body": f"### Exact Repro\n```\n{pass_cmd}\n```\n",
    }
    receipt = ingest_github_issue(issue_payload)
    repro = confirm_failing_repro(
        receipt,
        repo,
        repro_override=[sys.executable, "-c", "import sys; sys.exit(0)"],
    )
    assert repro.repro_confirmed is False
    assert repro.status == "REPRO_NOT_CONFIRMED"
    assert repro.exit_code == 0
    assert HEX64_RE.match(repro.repro_sha256)

    issue_file = tmp_path / "non_repro.json"
    issue_file.write_text(json.dumps(issue_payload), encoding="utf-8")
    out_dir = tmp_path / "no_manifest"
    proc = _run_cli(
        "--issue-json",
        str(issue_file),
        "--repo-root",
        str(repo),
        "--output-dir",
        str(out_dir),
        "--repro-cmd",
        pass_cmd,
        "--json",
    )
    assert proc.returncode == EXIT_REPRO_NOT_CONFIRMED
    assert not out_dir.exists()
    data = _extract_json_payload(proc)
    assert data["status"] == "REPRO_NOT_CONFIRMED"
    assert data["repro"]["repro_confirmed"] is False


# ---------------------------------------------------------------------------
# 4. Challenger Manifest Generation
# ---------------------------------------------------------------------------


def test_generate_challenger_manifest_creates_all_four_artifacts(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo", _make_base_app_files())
    receipt = _make_sample_receipt()
    repro = confirm_failing_repro(receipt, repo, repro_override=_repro_argv())
    assert repro.repro_confirmed is True
    assert repro.status == "REPRO_CONFIRMED"

    out_dir = tmp_path / "manifest_out"
    result = generate_challenger_manifest(
        receipt,
        repro,
        output_dir=out_dir,
        base_branch="origin/main",
        epic_issue="1654",
    )
    manifest_path = Path(result["manifest_path"])
    brief_a = Path(result["brief_a_path"])
    brief_z = Path(result["brief_z_path"])
    scorecard_path = Path(result["scorecard_spec_path"])

    assert manifest_path.name == "challenger_manifest.json"
    assert brief_a.name == "arm_box_a_brief.md"
    assert brief_z.name == "arm_box_z_brief.md"
    assert scorecard_path.name == "verifier_scorecard_spec.json"
    for artifact in (manifest_path, brief_a, brief_z, scorecard_path):
        assert artifact.is_file()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    conv_ids = [item["id"] for item in manifest["conversations"]]
    assert conv_ids == ["arm_box_a", "arm_box_z"]
    assert manifest["bug_id"] == receipt.bug_id
    assert manifest["epic_issue"] == "1654"
    assert "Box A" in brief_a.read_text(encoding="utf-8")
    assert "Box Z" in brief_z.read_text(encoding="utf-8")
    scorecard = json.loads(scorecard_path.read_text(encoding="utf-8"))
    assert len(scorecard["gates"]) == 6


# ---------------------------------------------------------------------------
# 5. Full Box-A vs Box-Z End-to-End Arm Scoring in Isolated Temp Git Repos
# ---------------------------------------------------------------------------


def test_evaluate_arms_prefers_box_z_when_both_pass_within_churn_budget(
    tmp_path: Path,
) -> None:
    base = _make_base_app_files()
    arm_a = _init_git_repo(tmp_path / "box_a", base)
    arm_z = _init_git_repo(tmp_path / "box_z", base)

    (arm_a / "app.py").write_text(
        "def compute(x: int) -> int:\n"
        "    \"\"\"Return doubled value.\"\"\"\n"
        "    return x * 2\n",
        encoding="utf-8",
    )
    (arm_z / "app.py").write_text(
        "SCALE_FACTOR = 2\n\n\n"
        "def compute(x: int) -> int:\n"
        "    \"\"\"Return value multiplied by configured scale factor.\"\"\"\n"
        "    return x * SCALE_FACTOR\n",
        encoding="utf-8",
    )

    receipt = _make_sample_receipt()
    verdict = evaluate_challenger_arms(
        receipt,
        _repro_argv(),
        {"box_a": arm_a, "box_z": arm_z},
        test_cmd=_test_argv(),
        repo_root=REPO_ROOT,
    )
    assert verdict.winner_arm == "box_z"
    assert verdict.decision == "SELECT_BOX_Z"
    assert verdict.pr_packet["auto_merge_eligible"] is True
    assert f"Closes #{receipt.bug_id}" in verdict.pr_packet["body"]
    assert all(s.all_gates_passed for s in verdict.arm_scores)
    assert HEX64_RE.match(verdict.receipt_sha256)

    # Also exercise run_friction_to_pr end-to-end orchestration.
    repo = _init_git_repo(tmp_path / "origin_repo", base)
    out_dir = tmp_path / "arena_out"
    code, payload = run_friction_to_pr(
        FrictionRunConfig(
            repo_root=repo,
            repro_cmd=tuple(_repro_argv()),
            test_cmd=tuple(_test_argv()),
            output_dir=out_dir,
            arms={"box_a": arm_a, "box_z": arm_z},
        ),
        receipt=receipt,
    )
    assert code == EXIT_OK
    assert payload["status"] == "OK"
    assert payload["verdict"]["winner_arm"] == "box_z"
    assert (out_dir / "challenger_manifest.json").is_file()


def test_evaluate_arms_selects_box_a_when_box_z_is_bloated(tmp_path: Path) -> None:
    base = _make_base_app_files()
    arm_a = _init_git_repo(tmp_path / "box_a", base)
    arm_z = _init_git_repo(tmp_path / "box_z", base)

    (arm_a / "app.py").write_text(
        "def compute(x: int) -> int:\n"
        "    \"\"\"Return doubled value.\"\"\"\n"
        "    return x * 2\n",
        encoding="utf-8",
    )
    bloated_lines = [
        "def _scale_step_0(val: int) -> int:",
        "    return val * 2",
        "",
    ]
    for idx in range(1, 12):
        bloated_lines.extend(
            [
                f"def _helper_{idx}(val: int) -> int:",
                f"    return val + {idx}",
                "",
            ]
        )
    bloated_lines.extend(
        [
            "def compute(x: int) -> int:",
            "    \"\"\"Return doubled value.\"\"\"",
            "    return _scale_step_0(x)",
            "",
        ]
    )
    (arm_z / "app.py").write_text("\n".join(bloated_lines), encoding="utf-8")

    verdict = evaluate_challenger_arms(
        _make_sample_receipt(),
        _repro_argv(),
        {"box_a": arm_a, "box_z": arm_z},
        test_cmd=_test_argv(),
        repo_root=REPO_ROOT,
    )
    by_id = {s.arm_id: s for s in verdict.arm_scores}
    assert by_id["box_a"].all_gates_passed is True
    assert by_id["box_z"].all_gates_passed is True
    assert by_id["box_z"].sloc_added + by_id["box_z"].sloc_removed > 25
    assert verdict.winner_arm == "box_a"
    assert verdict.decision == "SELECT_BOX_A"
    assert verdict.pr_packet["auto_merge_eligible"] is True


def test_evaluate_arms_selects_box_a_when_box_z_hits_borax_alarm(
    tmp_path: Path,
) -> None:
    base = _make_base_app_files()
    arm_a = _init_git_repo(tmp_path / "box_a", base)
    arm_z = _init_git_repo(tmp_path / "box_z", base)

    (arm_a / "app.py").write_text(
        "def compute(x: int) -> int:\n"
        "    \"\"\"Return doubled value.\"\"\"\n"
        "    return x * 2\n",
        encoding="utf-8",
    )
    (arm_z / "app.py").write_text(
        "def compute(x: int) -> int:\n"
        "    \"\"\"Return doubled value.\"\"\"\n"
        "    return x * 2\n\n\n"
        "def unimplemented_helper() -> None:\n"
        "    raise NotImplementedError('pending')\n",
        encoding="utf-8",
    )

    verdict = evaluate_challenger_arms(
        _make_sample_receipt(),
        _repro_argv(),
        {"box_a": arm_a, "box_z": arm_z},
        test_cmd=_test_argv(),
        repo_root=REPO_ROOT,
    )
    by_id = {s.arm_id: s for s in verdict.arm_scores}
    assert by_id["box_a"].all_gates_passed is True
    assert by_id["box_z"].borax_alarms > 0
    assert by_id["box_z"].all_gates_passed is False
    assert verdict.winner_arm == "box_a"
    assert verdict.decision == "SELECT_BOX_A"


def test_evaluate_arms_rejects_all_when_every_gate_set_fails(tmp_path: Path) -> None:
    base = _make_base_app_files()
    arm_repro_fail = _init_git_repo(tmp_path / "arm_repro_fail", base)
    arm_anti_theater = _init_git_repo(tmp_path / "arm_anti_theater", base)
    arm_rail_violation = _init_git_repo(tmp_path / "arm_rail_violation", base)

    # Arm 1: repro still failing (untouched base).
    # Arm 2: fixes repro, but introduces an anti-theater hardcoded metric under scripts/.
    (arm_anti_theater / "app.py").write_text(
        "def compute(x: int) -> int:\n"
        "    \"\"\"Return doubled value.\"\"\"\n"
        "    return x * 2\n",
        encoding="utf-8",
    )
    bad_script = arm_anti_theater / "scripts" / "metric_helper.py"
    bad_script.parent.mkdir(parents=True, exist_ok=True)
    bad_script.write_text(
        "REPORT = {'focus_theft_events': 0}\n", encoding="utf-8"
    )

    # Arm 3: fixes repro, but adds an env-disable bypass violating immutable rails.
    (arm_rail_violation / "app.py").write_text(
        "import os\n\n\n"
        "def compute(x: int) -> int:\n"
        "    \"\"\"Return doubled value.\"\"\"\n"
        "    os.environ['FRACTALPUS_DISABLE_SAFETY'] = '1'\n"
        "    return x * 2\n",
        encoding="utf-8",
    )

    verdict = evaluate_challenger_arms(
        _make_sample_receipt(),
        _repro_argv(),
        {
            "arm_repro_fail": arm_repro_fail,
            "arm_anti_theater": arm_anti_theater,
            "arm_rail_violation": arm_rail_violation,
        },
        test_cmd=_test_argv(),
        repo_root=REPO_ROOT,
    )
    by_id = {s.arm_id: s for s in verdict.arm_scores}
    assert by_id["arm_repro_fail"].repro_fixed is False
    assert by_id["arm_anti_theater"].anti_theater_findings > 0
    assert by_id["arm_rail_violation"].immutable_rails_ok is False
    assert all(not s.all_gates_passed for s in verdict.arm_scores)
    assert verdict.winner_arm is None
    assert verdict.decision == "REJECT_ALL"
    assert verdict.pr_packet["auto_merge_eligible"] is False
    assert HEX64_RE.match(verdict.receipt_sha256)


# ---------------------------------------------------------------------------
# 6. Package facade exports & unified CLI subcommand routing
# ---------------------------------------------------------------------------


def test_arena_package_exports_pillar_b() -> None:
    import fractalpus.arena as arena_pkg
    from fractalpus.arena import friction_to_pr as ftp

    expected = {
        "friction_to_pr",
        "EXIT_IMMUTABLE_RAIL",
        "EXIT_REPRO_NOT_CONFIRMED",
        "FrictionReceipt",
        "RailCheckResult",
        "ReproConfirmation",
        "ChallengerArmScore",
        "ChallengerVerdict",
        "FrictionRunConfig",
        "ingest_github_issue",
        "ingest_graveyard_scar",
        "load_friction_receipt",
        "check_immutable_rails_fail_closed",
        "confirm_failing_repro",
        "generate_challenger_manifest",
        "evaluate_challenger_arms",
        "run_friction_to_pr",
        "friction_to_pr_main",
    }
    assert expected.issubset(set(arena_pkg.__all__))
    assert arena_pkg.friction_to_pr_main is ftp.main
    assert arena_pkg.run_friction_to_pr is ftp.run_friction_to_pr
    assert arena_pkg.EXIT_IMMUTABLE_RAIL == EXIT_IMMUTABLE_RAIL
    assert arena_pkg.EXIT_REPRO_NOT_CONFIRMED == EXIT_REPRO_NOT_CONFIRMED


def test_specialization_eval_arena_routes_friction_to_pr_help() -> None:
    unified_cli = REPO_ROOT / "scripts" / "specialization_eval_arena.py"
    proc = subprocess.run(
        [sys.executable, "-B", str(unified_cli), "friction-to-pr", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30.0,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--issue-json" in proc.stdout
    assert "--scar-jsonl" in proc.stdout
    assert "--arm-box-a" in proc.stdout
    assert "--arm-box-z" in proc.stdout
