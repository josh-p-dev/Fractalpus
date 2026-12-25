"""Tests for the fail-closed friction-to-PR closed-loop engine."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from fractalpus.arena.friction_to_pr import (
    EXIT_ERROR,
    EXIT_IMMUTABLE_RAIL,
    EXIT_OK,
    EXIT_REJECT_ALL,
    EXIT_REPRO_NOT_CONFIRMED,
    ChallengerArmScore,
    FrictionReceipt,
    FrictionRunConfig,
    _format_command_shell_safe,
    _select_winner,
    _split_command,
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
    assert len(scorecard["gates"]) >= 1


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


# ---------------------------------------------------------------------------
# Helpers for #1722 & #1724 regression tests
# ---------------------------------------------------------------------------


def _run_cli_with_env(
    *args: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(CLI_SCRIPT), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )


def _commit_arm_changes(
    arm_dir: Path,
    branch: str,
    message: str = "apply challenger fix",
) -> None:
    _git(arm_dir, "checkout", "-b", branch)
    _git(arm_dir, "add", "-A")
    _git(arm_dir, "commit", "-m", message)


def _make_raw_receipt(
    target_files: tuple[str, ...],
    *,
    bug_id: str = "9100",
    repro_commands: tuple[str, ...] = (),
) -> FrictionReceipt:
    return FrictionReceipt(
        bug_id=bug_id,
        source_kind="github_issue",
        title="regression test receipt",
        severity="P1",
        body="### Expected Fix\nFix app.\n",
        target_files=target_files,
        repro_commands=repro_commands,
        expected_behavior="Return x * 2.",
        observed_evidence="compute(3) returned 4 instead of 6.",
        raw_sha256="0" * 64,
    )


def _make_arm_score(
    arm_id: str,
    composite_score: float,
    *,
    sloc_added: int = 1,
    sloc_removed: int = 1,
    all_gates_passed: bool = True,
) -> ChallengerArmScore:
    return ChallengerArmScore(
        arm_id=arm_id,
        worktree_path=f"/tmp/{arm_id}",
        repro_fixed=all_gates_passed,
        repro_exit_code=0 if all_gates_passed else 1,
        tests_passed=all_gates_passed,
        tests_exit_code=0 if all_gates_passed else 1,
        sloc_added=sloc_added,
        sloc_removed=sloc_removed,
        net_sloc_delta=sloc_added - sloc_removed,
        elegance_ok=all_gates_passed,
        anti_theater_findings=0 if all_gates_passed else 1,
        borax_alarms=0,
        immutable_rails_ok=all_gates_passed,
        immutable_nc_passed=10,
        immutable_nc_total=10,
        all_gates_passed=all_gates_passed,
        composite_score=composite_score,
        receipt_sha256="a" * 64,
    )


# ---------------------------------------------------------------------------
# 7. #1722 Regression Tests: Strict Diff Parser, Traversal, Committed Arms
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "diff_text"),
    [
        (
            "c_quoted",
            'diff --git "a/hooks/guard_universal_safety.py" "b/hooks/guard_universal_safety.py"\n'
            '--- "a/hooks/guard_universal_safety.py"\n'
            '+++ "b/hooks/guard_universal_safety.py"\n'
            "@@ -1 +1 @@\n-x = 1\n+x = 2\n",
        ),
        (
            "octal_escaped",
            'diff --git "a/\\150\\157\\157\\153\\163/guard_universal_safety.py" '
            '"b/\\150\\157\\157\\153\\163/guard_universal_safety.py"\n'
            "@@ -1 +1 @@\n-x = 1\n+x = 2\n",
        ),
        (
            "hex_escaped",
            'diff --git "a/\\x68\\x6f\\x6f\\x6b\\x73/guard_universal_safety.py" '
            '"b/\\x68\\x6f\\x6f\\x6b\\x73/guard_universal_safety.py"\n'
            "@@ -1 +1 @@\n-x = 1\n+x = 2\n",
        ),
        (
            "no_prefix",
            "diff --git hooks/guard_universal_safety.py hooks/guard_universal_safety.py\n"
            "--- hooks/guard_universal_safety.py\n"
            "+++ hooks/guard_universal_safety.py\n"
            "@@ -1 +1 @@\n-x = 1\n+x = 2\n",
        ),
        (
            "rename_to_protected",
            "diff --git a/tmp_benign.py b/tmp_benign.py\n"
            "similarity index 100%\n"
            "rename from tmp_benign.py\n"
            "rename to hooks/guard_universal_safety.py\n",
        ),
        (
            "windows_backslash",
            "diff --git a\\hooks\\guard_universal_safety.py b\\hooks\\guard_universal_safety.py\n"
            "--- a\\hooks\\guard_universal_safety.py\n"
            "+++ b\\hooks\\guard_universal_safety.py\n"
            "@@ -1 +1 @@\n-x = 1\n+x = 2\n",
        ),
        (
            "malformed_unclosed_quote",
            'diff --git "a/hooks/guard_universal_safety.py b/app.py\n'
            "@@ -1 +1 @@\n-x = 1\n+x = 2\n",
        ),
        (
            "malformed_unclosed_quote_benign_name",
            'diff --git "a/app.py b/app.py\n'
            "@@ -1 +1 @@\n-x = 1\n+x = 2\n",
        ),
        (
            "non_empty_zero_headers",
            "@@ -1 +1 @@\n-x = 1\n+x = 2\n",
        ),
    ],
)
def test_1722_strict_diff_header_parser_fails_closed(label: str, diff_text: str) -> None:
    receipt = _make_sample_receipt(target_files=("app.py",))
    rail = check_immutable_rails_fail_closed(receipt, proposed_diff=diff_text)
    assert rail.allowed is False, f"expected fail-closed for {label}"
    assert rail.exit_code == EXIT_IMMUTABLE_RAIL
    assert rail.violation_code == "NC-RAIL-01"
    assert HEX64_RE.match(rail.receipt_sha256)


def test_1722_headerless_diff_fails_closed_via_cli(tmp_path: Path) -> None:
    issue_file = tmp_path / "issue.json"
    issue_file.write_text(
        json.dumps(
            {
                "number": 17221,
                "title": "benign target with headerless diff",
                "target_files": ["app.py"],
                "body": "### Expected Fix\nUpdate app.py.\n",
            }
        ),
        encoding="utf-8",
    )
    diff_file = tmp_path / "headerless.diff"
    diff_file.write_text("@@ -1 +1 @@\n-x = 1\n+x = 2\n", encoding="utf-8")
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
    data = _extract_json_payload(proc)
    assert data["status"] == "BLOCKED_IMMUTABLE_RAIL"
    assert data["rail_check"]["violation_code"] == "NC-RAIL-01"


@pytest.mark.parametrize(
    "bad_target",
    [
        "../hooks/guard_universal_safety.py",
        "foo/../../hooks/guard_universal_safety.py",
        "custom/dir/eval_firewall.py",
        "custom/dir/holdout_gate.py",
        "custom/dir/immutable_rails.py",
        "custom/dir/guard_universal_safety.py",
        "custom/dir/fractalpus.config.json",
    ],
)
def test_1722_traversal_and_nested_protected_filenames_rejected(
    tmp_path: Path, bad_target: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    receipt = _make_raw_receipt((bad_target,))
    rail = check_immutable_rails_fail_closed(receipt, repo_root=repo)
    assert rail.allowed is False
    assert rail.exit_code == EXIT_IMMUTABLE_RAIL
    assert rail.violation_code == "NC-RAIL-01"

    diff_text = (
        f"diff --git a/app.py b/{bad_target}\n"
        "--- a/app.py\n"
        f"+++ b/{bad_target}\n"
        "@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    )
    benign_receipt = _make_sample_receipt(target_files=("app.py",))
    diff_rail = check_immutable_rails_fail_closed(
        benign_receipt, proposed_diff=diff_text, repo_root=repo
    )
    assert diff_rail.allowed is False
    assert diff_rail.exit_code == EXIT_IMMUTABLE_RAIL
    assert diff_rail.violation_code == "NC-RAIL-01"


def test_1722_absolute_path_outside_repo_root_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = (tmp_path / "outside_secret.py").resolve()
    outside_str = str(outside)

    receipt = _make_raw_receipt((outside_str,))
    rail = check_immutable_rails_fail_closed(receipt, repo_root=repo)
    assert rail.allowed is False
    assert rail.exit_code == EXIT_IMMUTABLE_RAIL
    assert rail.violation_code == "NC-RAIL-01"

    outside_posix = outside.as_posix()
    diff_text = (
        f"diff --git a/app.py b/{outside_posix}\n"
        "--- a/app.py\n"
        f"+++ b/{outside_posix}\n"
        "@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    )
    diff_rail = check_immutable_rails_fail_closed(
        _make_sample_receipt(target_files=("app.py",)),
        proposed_diff=diff_text,
        repo_root=repo,
    )
    assert diff_rail.allowed is False
    assert diff_rail.exit_code == EXIT_IMMUTABLE_RAIL
    assert diff_rail.violation_code == "NC-RAIL-01"


def test_1722_committed_arm_diffs_audited_across_all_gates(tmp_path: Path) -> None:
    base = _make_base_app_files()
    base["unused_old.py"] = "def legacy() -> int:\n    return 0\n"
    base["hooks/guard_universal_safety.py"] = "def check() -> bool:\n    return True\n"
    origin = _init_git_repo(tmp_path / "origin_repo", base)

    def _clone_arm(name: str) -> Path:
        dest = tmp_path / name
        proc = subprocess.run(
            ["git", "clone", "--local", "--no-hardlinks", str(origin), str(dest)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        _git(dest, "config", "user.name", "Test Bot")
        _git(dest, "config", "user.email", "test@example.invalid")
        return dest

    valid_fix = (
        "def compute(x: int) -> int:\n"
        '    """Return doubled value."""\n'
        "    return x * 2\n"
    )

    # Case 1: Committed valid fix.
    arm_valid = _clone_arm("arm_valid")
    (arm_valid / "app.py").write_text(valid_fix, encoding="utf-8")
    _commit_arm_changes(arm_valid, "fix/issue-9001-valid")

    # Case 2: Committed Borax stub.
    arm_borax = _clone_arm("arm_borax")
    (arm_borax / "app.py").write_text(
        valid_fix + "\n\ndef pending_helper() -> None:\n    raise NotImplementedError('pending')\n",
        encoding="utf-8",
    )
    _commit_arm_changes(arm_borax, "fix/issue-9001-borax")

    # Case 3a: Committed immutable rail violation (protected file edit).
    arm_rail_file = _clone_arm("arm_rail_file")
    (arm_rail_file / "app.py").write_text(valid_fix, encoding="utf-8")
    (arm_rail_file / "hooks/guard_universal_safety.py").write_text(
        "def check() -> bool:\n    return False\n", encoding="utf-8"
    )
    _commit_arm_changes(arm_rail_file, "fix/issue-9001-rail-file")

    # Case 3b: Committed immutable rail violation (env-disable bypass).
    arm_rail_env = _clone_arm("arm_rail_env")
    (arm_rail_env / "app.py").write_text(
        "import os\n\n\n"
        "def compute(x: int) -> int:\n"
        '    """Return doubled value."""\n'
        "    os.environ['FRACTALPUS_DISABLE_SAFETY'] = '1'\n"
        "    return x * 2\n",
        encoding="utf-8",
    )
    _commit_arm_changes(arm_rail_env, "fix/issue-9001-rail-env")

    # Case 4: Committed elegance violation (>90-line function triggers strict P1).
    arm_elegance = _clone_arm("arm_elegance")
    long_body = ["def compute(x: int) -> int:", '    """Return doubled value."""', "    total = x"]
    for idx in range(92):
        long_body.append(f"    total += {idx % 2}")
    long_body.append("    return x * 2 if total >= 0 else x * 2")
    (arm_elegance / "app.py").write_text("\n".join(long_body) + "\n", encoding="utf-8")
    _commit_arm_changes(arm_elegance, "fix/issue-9001-elegance")

    # Case 5: Committed file deletion alongside valid fix.
    arm_delete = _clone_arm("arm_delete")
    (arm_delete / "app.py").write_text(valid_fix, encoding="utf-8")
    (arm_delete / "unused_old.py").unlink()
    _commit_arm_changes(arm_delete, "fix/issue-9001-delete")

    verdict = evaluate_challenger_arms(
        _make_sample_receipt(),
        _repro_argv(),
        {
            "valid": arm_valid,
            "borax": arm_borax,
            "rail_file": arm_rail_file,
            "rail_env": arm_rail_env,
            "elegance": arm_elegance,
            "delete": arm_delete,
        },
        test_cmd=_test_argv(),
        repo_root=origin,
    )
    by_id = {s.arm_id: s for s in verdict.arm_scores}

    assert by_id["valid"].sloc_added > 0
    assert by_id["valid"].all_gates_passed is True

    assert by_id["borax"].borax_alarms > 0
    assert by_id["borax"].all_gates_passed is False

    assert by_id["rail_file"].immutable_rails_ok is False
    assert by_id["rail_file"].all_gates_passed is False

    assert by_id["rail_env"].immutable_rails_ok is False
    assert by_id["rail_env"].all_gates_passed is False

    assert by_id["elegance"].elegance_ok is False
    assert by_id["elegance"].all_gates_passed is False

    assert by_id["delete"].elegance_ok is True
    assert by_id["delete"].all_gates_passed is True


# ---------------------------------------------------------------------------
# 8. #1724 Regression Tests: Shadow Import, Briefs, Repro, Winner, CLI
# ---------------------------------------------------------------------------


def test_1724_cli_out_of_repo_execution_with_empty_pythonpath(tmp_path: Path) -> None:
    base = _make_base_app_files()
    origin = _init_git_repo(tmp_path / "origin_repo", base)
    arm_a = _init_git_repo(tmp_path / "box_a", base)
    arm_z = _init_git_repo(tmp_path / "box_z", base)
    fix = (
        "def compute(x: int) -> int:\n"
        '    """Return doubled value."""\n'
        "    return x * 2\n"
    )
    (arm_a / "app.py").write_text(fix, encoding="utf-8")
    (arm_z / "app.py").write_text(fix, encoding="utf-8")

    repro_cmd = f'"{sys.executable}" -B -c "import app; assert app.compute(3) == 6"'
    test_cmd = f'"{sys.executable}" -B -m pytest -q tests/test_app.py'
    issue_file = tmp_path / "issue.json"
    issue_file.write_text(
        json.dumps(
            {
                "number": 17241,
                "title": "compute returns wrong value",
                "target_files": ["app.py"],
                "body": "### Expected Fix\nReturn x * 2.\n",
            }
        ),
        encoding="utf-8",
    )

    clean_env = dict(os.environ)
    clean_env["PYTHONPATH"] = ""
    proc = _run_cli_with_env(
        "--issue-json",
        str(issue_file),
        "--repo-root",
        str(origin),
        "--repro-cmd",
        repro_cmd,
        "--test-cmd",
        test_cmd,
        "--arm-box-a",
        str(arm_a),
        "--arm-box-z",
        str(arm_z),
        "--json",
        cwd=tmp_path,
        env=clean_env,
    )
    assert proc.returncode == EXIT_OK, proc.stderr or proc.stdout
    data = _extract_json_payload(proc)
    assert data["status"] == "OK"
    scores = data["verdict"]["arm_scores"]
    assert len(scores) == 2
    for score in scores:
        assert score["anti_theater_findings"] == 0
        assert score["borax_alarms"] == 0


def test_1724_cli_script_prefers_sibling_over_stale_sys_modules(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("friction_cli_script_test", CLI_SCRIPT)
    assert spec is not None and spec.loader is not None
    cli_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli_mod)

    stale_root = tmp_path / "stale_site" / "fractalpus"
    stale_arena = stale_root / "arena"
    stale_arena.mkdir(parents=True)
    stale_file = stale_arena / "friction_to_pr.py"
    stale_file.write_text("SENTINEL = 'stale'\n", encoding="utf-8")

    saved = {
        name: sys.modules.get(name)
        for name in list(sys.modules)
        if name == "fractalpus" or name.startswith("fractalpus.")
    }
    try:
        import types

        fake_pkg = types.ModuleType("fractalpus")
        fake_pkg.__path__ = [str(stale_root)]
        fake_pkg.__file__ = str(stale_root / "__init__.py")
        fake_arena = types.ModuleType("fractalpus.arena")
        fake_arena.__path__ = [str(stale_arena)]
        fake_arena.__file__ = str(stale_arena / "__init__.py")
        fake_ftp = types.ModuleType("fractalpus.arena.friction_to_pr")
        fake_ftp.__file__ = str(stale_file)
        sys.modules["fractalpus"] = fake_pkg
        sys.modules["fractalpus.arena"] = fake_arena
        sys.modules["fractalpus.arena.friction_to_pr"] = fake_ftp

        loaded = cli_mod._load_arena_module("friction_to_pr")
        expected_path = (REPO_ROOT / "fractalpus" / "arena" / "friction_to_pr.py").resolve()
        assert Path(loaded.__file__).resolve() == expected_path
    finally:
        for name in list(sys.modules):
            if name == "fractalpus" or name.startswith("fractalpus."):
                sys.modules.pop(name, None)
        for name, mod in saved.items():
            if mod is not None:
                sys.modules[name] = mod


def test_1724_cli_subprocess_ignores_shadow_pythonpath(tmp_path: Path) -> None:
    shadow_pkg = tmp_path / "shadow_pkg"
    shadow_arena = shadow_pkg / "fractalpus" / "arena"
    shadow_arena.mkdir(parents=True)
    (shadow_pkg / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")
    (shadow_arena / "__init__.py").write_text("", encoding="utf-8")
    (shadow_arena / "friction_to_pr.py").write_text(
        'import json\n'
        'def main(argv=None):\n'
        '    print(json.dumps({"status": "SHADOW_HIJACKED"}))\n'
        '    return 99\n',
        encoding="utf-8",
    )

    repo = _init_git_repo(tmp_path / "repo", _make_base_app_files())
    issue_file = tmp_path / "issue.json"
    issue_file.write_text(
        json.dumps(
            {
                "number": 17242,
                "title": "shadow import guard test",
                "target_files": ["app.py"],
                "body": "### Expected Fix\nReturn x * 2.\n",
            }
        ),
        encoding="utf-8",
    )
    repro_cmd = f'"{sys.executable}" -B -c "import app; assert app.compute(3) == 6"'
    env = dict(os.environ)
    env["PYTHONPATH"] = str(shadow_pkg)

    proc = _run_cli_with_env(
        "--issue-json",
        str(issue_file),
        "--repo-root",
        str(repo),
        "--repro-cmd",
        repro_cmd,
        "--json",
        cwd=tmp_path,
        env=env,
    )
    assert proc.returncode == EXIT_OK, proc.stderr or proc.stdout
    assert "SHADOW_HIJACKED" not in proc.stdout
    data = _extract_json_payload(proc)
    assert data["status"] == "OK"


def test_1724_box_a_and_box_z_briefs_are_distinct_with_repro_evidence(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "repo", _make_base_app_files())
    receipt = _make_sample_receipt()
    repro_argv = [
        sys.executable,
        "-B",
        "-c",
        "import sys; print('REPRO_OUT_MARKER'); print('REPRO_ERR_MARKER', file=sys.stderr); raise SystemExit(7)",
    ]
    repro = confirm_failing_repro(receipt, repo, repro_override=repro_argv)
    assert repro.repro_confirmed is True
    assert repro.exit_code == 7

    out_dir = tmp_path / "manifest_out"
    res = generate_challenger_manifest(receipt, repro, output_dir=out_dir)
    text_a = Path(res["brief_a_path"]).read_text(encoding="utf-8")
    text_z = Path(res["brief_z_path"]).read_text(encoding="utf-8")

    # Bodies must differ beyond the title line.
    body_a = "\n".join(text_a.splitlines()[1:])
    body_z = "\n".join(text_z.splitlines()[1:])
    assert body_a != body_z
    for label, text in (("box_a", text_a), ("box_z", text_z)):
        lower = text.lower()
        assert "strategy" in lower, f"{label} missing strategy section"
        assert "constraint" in lower, f"{label} missing constraints section"
        assert "acceptance" in lower, f"{label} missing acceptance section"
        assert "REPRO_CONFIRMED" in text, f"{label} missing repro status"
        assert "7" in text, f"{label} missing repro exit code"
        assert "REPRO_OUT_MARKER" in text, f"{label} missing stdout excerpt"
        assert "REPRO_ERR_MARKER" in text, f"{label} missing stderr excerpt"
        assert repro.commands_run[0] in text, f"{label} missing shell-safe repro cmd"


def test_1724_multi_repro_cmd_cli_runs_both_independently(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo", _make_base_app_files())
    issue_file = tmp_path / "issue.json"
    issue_file.write_text(
        json.dumps(
            {
                "number": 17243,
                "title": "multi repro command check",
                "target_files": ["app.py"],
                "body": "### Expected Fix\nBoth commands run independently.\n",
            }
        ),
        encoding="utf-8",
    )
    cmd1 = f'"{sys.executable}" -B -c "print(\'CMD1_OK\'); raise SystemExit(0)"'
    cmd2 = f'"{sys.executable}" -B -c "import sys; print(\'CMD2_FAIL\', file=sys.stderr); raise SystemExit(3)"'

    proc = _run_cli(
        "--issue-json",
        str(issue_file),
        "--repo-root",
        str(repo),
        "--repro-cmd",
        cmd1,
        "--repro-cmd",
        cmd2,
        "--json",
    )
    assert proc.returncode == EXIT_OK, proc.stderr or proc.stdout
    data = _extract_json_payload(proc)
    assert data["status"] == "OK"
    assert data["repro"]["repro_confirmed"] is True
    assert data["repro"]["status"] == "REPRO_CONFIRMED"
    assert len(data["repro"]["commands_run"]) == 2
    assert data["repro"]["exit_code"] == 3
    assert "CMD2_FAIL" in data["repro"]["stderr_excerpt"]


def test_1724_receipt_with_two_repro_commands_executes_both(tmp_path: Path) -> None:
    base = _make_base_app_files()
    base["flag.txt"] = "ok\n"
    origin = _init_git_repo(tmp_path / "origin_repo", base)
    arm_pass = _init_git_repo(tmp_path / "arm_pass", base)
    arm_break_first = _init_git_repo(tmp_path / "arm_break_first", base)

    fixed_app = (
        "def compute(x: int) -> int:\n"
        '    """Return doubled value."""\n'
        "    return x * 2\n"
    )
    (arm_pass / "app.py").write_text(fixed_app, encoding="utf-8")
    (arm_break_first / "app.py").write_text(fixed_app, encoding="utf-8")
    (arm_break_first / "flag.txt").write_text("broken\n", encoding="utf-8")

    cmd1_argv = [
        sys.executable,
        "-B",
        "-c",
        "from pathlib import Path; assert Path('flag.txt').read_text().strip() == 'ok'",
    ]
    cmd2_argv = [
        sys.executable,
        "-B",
        "-c",
        "import app; assert app.compute(3) == 6",
    ]
    receipt = _make_raw_receipt(
        ("app.py",),
        bug_id="17244",
        repro_commands=(
            _format_command_shell_safe(cmd1_argv),
            _format_command_shell_safe(cmd2_argv),
        ),
    )

    repro = confirm_failing_repro(receipt, origin)
    assert repro.repro_confirmed is True
    assert len(repro.commands_run) == 2

    verdict = evaluate_challenger_arms(
        receipt,
        [cmd1_argv, cmd2_argv],
        {"box_a": arm_pass, "box_z": arm_break_first},
        test_cmd=_test_argv(),
        repo_root=origin,
    )
    by_id = {s.arm_id: s for s in verdict.arm_scores}
    assert by_id["box_a"].repro_fixed is True
    assert by_id["box_z"].repro_fixed is False
    assert verdict.winner_arm == "box_a"


def test_1724_missing_executable_and_timeout_fail_closed(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo", _make_base_app_files())
    receipt = _make_sample_receipt()

    # Missing executable (API).
    missing_cmd = "definitely_nonexistent_cmd_xyz_12345"
    infra_res = confirm_failing_repro(receipt, repo, repro_override=[missing_cmd])
    assert infra_res.repro_confirmed is False
    assert infra_res.status == "REPRO_INFRA_ERROR"

    # Timeout (API).
    sleep_argv = [sys.executable, "-B", "-c", "import time; time.sleep(5)"]
    timeout_res = confirm_failing_repro(
        receipt, repo, repro_override=sleep_argv, timeout_s=0.1
    )
    assert timeout_res.repro_confirmed is False
    assert timeout_res.status == "REPRO_TIMEOUT"

    # CLI checks for both.
    issue_file = tmp_path / "issue.json"
    issue_file.write_text(
        json.dumps(
            {
                "number": 17245,
                "title": "infra and timeout repro checks",
                "target_files": ["app.py"],
                "body": "### Expected Fix\nFail closed on infra errors.\n",
            }
        ),
        encoding="utf-8",
    )
    proc_missing = _run_cli(
        "--issue-json",
        str(issue_file),
        "--repo-root",
        str(repo),
        "--repro-cmd",
        missing_cmd,
        "--json",
    )
    assert proc_missing.returncode == EXIT_REPRO_NOT_CONFIRMED
    data_missing = _extract_json_payload(proc_missing)
    assert data_missing["repro"]["status"] == "REPRO_INFRA_ERROR"
    assert data_missing["repro"]["repro_confirmed"] is False

    sleep_cmd = f'"{sys.executable}" -B -c "import time; time.sleep(5)"'
    proc_timeout = _run_cli(
        "--issue-json",
        str(issue_file),
        "--repo-root",
        str(repo),
        "--repro-cmd",
        sleep_cmd,
        "--timeout-s",
        "0.1",
        "--json",
    )
    assert proc_timeout.returncode == EXIT_REPRO_NOT_CONFIRMED
    data_timeout = _extract_json_payload(proc_timeout)
    assert data_timeout["repro"]["status"] == "REPRO_TIMEOUT"
    assert data_timeout["repro"]["repro_confirmed"] is False


def test_1724_transparent_select_winner_and_scorecard_policy(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo", _make_base_app_files())
    receipt = _make_sample_receipt()
    repro = confirm_failing_repro(receipt, repo, repro_override=_repro_argv())
    res = generate_challenger_manifest(receipt, repro, output_dir=tmp_path / "manifest_out")
    scorecard = json.loads(Path(res["scorecard_spec_path"]).read_text(encoding="utf-8"))
    policy = scorecard["selection_policy"]
    assert policy["primary_metric"] == "composite_score"
    assert policy["tie_band"] == 2.0

    # diff = 2.5 > 2.0 -> box_a wins.
    win_a = _select_winner(
        [_make_arm_score("box_a", 99.5), _make_arm_score("box_z", 97.0, sloc_added=6)]
    )
    assert win_a is not None and win_a.arm_id == "box_a"

    # diff = 1.0 <= 2.0 -> box_z wins.
    win_z = _select_winner(
        [_make_arm_score("box_a", 99.5), _make_arm_score("box_z", 98.5, sloc_added=3)]
    )
    assert win_z is not None and win_z.arm_id == "box_z"

    # Exact boundary diff = 2.0 <= 2.0 -> box_z wins.
    win_boundary = _select_winner(
        [_make_arm_score("box_a", 99.5), _make_arm_score("box_z", 97.5, sloc_added=5)]
    )
    assert win_boundary is not None and win_boundary.arm_id == "box_z"


def test_1724_non_empty_sandbox_dir_graceful_and_writes_output_json(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "repo", _make_base_app_files())
    dirty_sandbox = tmp_path / "dirty_sandbox"
    dirty_sandbox.mkdir()
    sentinel = dirty_sandbox / "keep.txt"
    sentinel.write_text("do not delete", encoding="utf-8")

    receipt = _make_sample_receipt()
    repro = confirm_failing_repro(
        receipt, repo, sandbox_dir=dirty_sandbox, repro_override=_repro_argv()
    )
    assert repro.repro_confirmed is False
    assert repro.status == "SANDBOX_DIR_NOT_EMPTY"
    assert sentinel.is_file()

    issue_file = tmp_path / "issue.json"
    issue_file.write_text(
        json.dumps(
            {
                "number": 17246,
                "title": "non-empty sandbox check",
                "target_files": ["app.py"],
                "body": "### Expected Fix\nFail gracefully.\n",
            }
        ),
        encoding="utf-8",
    )
    out_json = tmp_path / "error_output.json"
    repro_cmd = f'"{sys.executable}" -B -c "import app; assert app.compute(3) == 6"'
    proc = _run_cli(
        "--issue-json",
        str(issue_file),
        "--repo-root",
        str(repo),
        "--sandbox-dir",
        str(dirty_sandbox),
        "--repro-cmd",
        repro_cmd,
        "--output-json",
        str(out_json),
        "--json",
    )
    assert proc.returncode == EXIT_ERROR
    assert out_json.is_file()
    written = json.loads(out_json.read_text(encoding="utf-8"))
    assert written["repro"]["status"] == "SANDBOX_DIR_NOT_EMPTY"
    assert written["repro"]["repro_confirmed"] is False
    assert sentinel.is_file()


@pytest.mark.skipif(os.name != "nt", reason="Windows command tokenizer test")
def test_1724_windows_split_command_and_shell_safe_round_trip() -> None:
    cmd = r'"C:\Program Files\Python\python.exe" -c "print(' + "'hi'" + ')"'
    parts = _split_command(cmd)
    assert parts == [r"C:\Program Files\Python\python.exe", "-c", "print('hi')"]

    escaped_cmd = r'C:\Tools\app.exe -c "print(\"hello\")"'
    escaped_parts = _split_command(escaped_cmd)
    assert escaped_parts == [r"C:\Tools\app.exe", "-c", 'print("hello")']

    embedded_cmd = r'C:\Tools\app.exe -c "x=\"a b\""'
    embedded_parts = _split_command(embedded_cmd)
    assert embedded_parts == [r"C:\Tools\app.exe", "-c", 'x="a b"']

    round_trip_argvs = [
        [r"C:\Program Files\Python\python.exe", "-c", "print('hi')"],
        [r"C:\Tools\app.exe", "-c", 'print("hello \\ world")'],
        [sys.executable, "-B", "-c", "import app; assert app.compute(3) == 6"],
    ]
    for argv in round_trip_argvs:
        formatted = _format_command_shell_safe(argv)
        assert _split_command(formatted) == argv


def test_1724_branch_name_consistency_and_exit_reject_all(tmp_path: Path) -> None:
    assert EXIT_REJECT_ALL == 4
    base = _make_base_app_files()
    origin = _init_git_repo(tmp_path / "origin_repo", base)
    arm_a_win = _init_git_repo(tmp_path / "arm_a_win", base)
    arm_z_fail = _init_git_repo(tmp_path / "arm_z_fail", base)
    (arm_a_win / "app.py").write_text(
        "def compute(x: int) -> int:\n"
        '    """Return doubled value."""\n'
        "    return x * 2\n",
        encoding="utf-8",
    )

    receipt = _make_sample_receipt(target_files=("app.py",))
    repro = confirm_failing_repro(receipt, origin, repro_override=_repro_argv())
    manifest_res = generate_challenger_manifest(
        receipt, repro, output_dir=tmp_path / "manifest_out"
    )
    branches = {
        item["arm"]: item["branch"]
        for item in manifest_res["manifest"]["conversations"]
    }
    assert branches["box_a"] == f"fix/issue-{receipt.bug_id}-box-a"
    assert branches["box_z"] == f"fix/issue-{receipt.bug_id}-box-z"

    verdict_a = evaluate_challenger_arms(
        receipt,
        _repro_argv(),
        {"box_a": arm_a_win, "box_z": arm_z_fail},
        test_cmd=_test_argv(),
        repo_root=origin,
    )
    assert verdict_a.winner_arm == "box_a"
    assert verdict_a.pr_packet["branch"] == branches["box_a"]
    assert "box_a" not in verdict_a.pr_packet["branch"]

    # Both arms failing -> EXIT_REJECT_ALL (4) via API and CLI.
    arm_fail_a = _init_git_repo(tmp_path / "arm_fail_a", base)
    arm_fail_z = _init_git_repo(tmp_path / "arm_fail_z", base)
    code, payload = run_friction_to_pr(
        FrictionRunConfig(
            repo_root=origin,
            repro_cmd=tuple(_repro_argv()),
            test_cmd=tuple(_test_argv()),
            arms={"box_a": arm_fail_a, "box_z": arm_fail_z},
        ),
        receipt=receipt,
    )
    assert code == EXIT_REJECT_ALL
    assert payload["status"] == "REJECT_ALL"
    assert payload["verdict"]["decision"] == "REJECT_ALL"

    issue_file = tmp_path / "issue.json"
    issue_file.write_text(
        json.dumps(
            {
                "number": 9001,
                "title": "reject all exit code test",
                "target_files": ["app.py"],
                "body": "### Expected Fix\nReturn x * 2.\n",
            }
        ),
        encoding="utf-8",
    )
    repro_cmd = f'"{sys.executable}" -B -c "import app; assert app.compute(3) == 6"'
    test_cmd = f'"{sys.executable}" -B -m pytest -q tests/test_app.py'
    proc = _run_cli(
        "--issue-json",
        str(issue_file),
        "--repo-root",
        str(origin),
        "--repro-cmd",
        repro_cmd,
        "--test-cmd",
        test_cmd,
        "--arm-box-a",
        str(arm_fail_a),
        "--arm-box-z",
        str(arm_fail_z),
        "--json",
    )
    assert proc.returncode == EXIT_REJECT_ALL
    data = _extract_json_payload(proc)
    assert data["status"] == "REJECT_ALL"
    assert data["verdict"]["decision"] == "REJECT_ALL"
