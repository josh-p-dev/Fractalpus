"""Deterministic tests for Wave 7 autonomic pre-PR parity gate & Friction Radar.

Loads modules from ``scripts/`` and ``hooks/`` via ``importlib.util`` without
mutating ``sys.path`` or using bare ``scripts`` imports so tests pass under
``PYTHONPATH=""``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus import ci_local, incremental_ci, train_autopilot, train_state
from fractalpus.smartscripts import fleet_ops

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, path: Path) -> Any:
    """Load a Python module from *path* with ``sys.modules`` caching and no sys.path edit."""
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None, f"Cannot load {name} from {path}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


_GIT_COMMIT_OPTS = ["-c", "user.name=TestUser", "-c", "user.email=test@example.invalid"]


def _init_git_repo(repo: Path, initial_files: dict[str, str] | None = None) -> str:
    """Initialize a minimal git repo on branch ``main`` and return its 40-char HEAD SHA."""
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], capture_output=True, check=True)
    files = initial_files if initial_files is not None else {"README.md": "# Test repo\n"}
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repo), *_GIT_COMMIT_OPTS, "commit", "-q", "-m", "init"],
        capture_output=True,
        check=True,
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    sha = proc.stdout.strip().lower()
    assert len(sha) == 40
    return sha


def _commit_change(repo: Path, rel_path: str, content: str, msg: str = "update") -> str:
    """Write a file, commit it, and return the new 40-char HEAD SHA."""
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", rel_path], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repo), *_GIT_COMMIT_OPTS, "commit", "-q", "-m", msg],
        capture_output=True,
        check=True,
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip().lower()


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _load_org_vitals() -> Any:
    return _load_module("org_vitals", REPO_ROOT / "scripts" / "org_vitals.py")


def _load_triage() -> Any:
    return _load_module("ci_failure_triage", REPO_ROOT / "scripts" / "ci_failure_triage.py")


def _load_guard() -> Any:
    return _load_module("guard_universal_safety", REPO_ROOT / "hooks" / "guard_universal_safety.py")


# ---------------------------------------------------------------------------
# 1. Zero-Blind-PR Local CI Parity Gate (fleet_ops, ci_local, incremental_ci)
# ---------------------------------------------------------------------------


def test_pre_pr_verify_pass_runs_parity_checks_and_writes_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_git_repo(
        tmp_path,
        initial_files={
            "tests/test_no_sys_path_mutations.py": "import sample_mod\n",
            "tests/test_no_bare_scripts_import.py": "import sample_mod\n",
            "tests/test_packaging_and_hygiene.py": "import sample_mod\n",
            "tests/test_feature.py": "import sample_mod\n",
            "sample_mod.py": "VALUE = 1\n",
        },
    )
    subprocess.run(["git", "-C", str(tmp_path), "checkout", "-q", "-b", "feat/test"], capture_output=True, check=True)
    head_sha = _commit_change(tmp_path, "sample_mod.py", "VALUE = 2\n", msg="edit mod")

    calls: list[list[str]] = []

    def fake_run_cmd(argv: list[str], *, cwd: Path, timeout_s: float = 60.0) -> tuple[int, str, str]:
        assert cwd == tmp_path
        calls.append(list(argv))
        return 0, "ok", ""

    monkeypatch.setattr(fleet_ops, "_run_cmd", fake_run_cmd)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    res = fleet_ops._fleet_pre_pr_checks(repo_root=str(tmp_path), base_ref="main")

    assert res["exit_code"] == 0
    assert res["checks_passed"] is True
    assert res["all_passed"] is True
    assert res["head_sha"] == head_sha

    joined_cmds = [" ".join(cmd) for cmd in calls]
    for expected in (
        "oss_shield_check.py",
        "check_public_hygiene.py",
        "borax_stub_audit.py",
        "anti_theater_guard.py",
        "fractalpus.rsi.immutable_rails",
    ):
        assert any(expected in c for c in joined_cmds), f"Missing check {expected} in {joined_cmds}"

    borax_cmd = next(cmd for cmd in calls if any("borax_stub_audit.py" in tok for tok in cmd))
    assert "--strict" in borax_cmd
    anti_cmd = next(cmd for cmd in calls if any("anti_theater_guard.py" in tok for tok in cmd))
    assert "--strict" in anti_cmd
    rail_cmd = next(cmd for cmd in calls if "fractalpus.rsi.immutable_rails" in cmd)
    assert "--self-check" in rail_cmd

    pytest_cmd = next(cmd for cmd in calls if "pytest" in cmd)
    for target in (
        "tests/test_no_sys_path_mutations.py",
        "tests/test_no_bare_scripts_import.py",
        "tests/test_packaging_and_hygiene.py",
        "tests/test_feature.py",
    ):
        assert target in pytest_cmd, f"Expected {target} in {pytest_cmd}"

    receipt_path = tmp_path / ".ops" / "pre_pr_receipts" / f"{head_sha}.json"
    assert receipt_path.is_file()
    assert Path(res["receipt_path"]) == receipt_path
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["head_sha"] == head_sha
    assert receipt["all_passed"] is True
    assert isinstance(receipt["timestamp_utc"], str) and receipt["timestamp_utc"].strip()

    verified = ci_local.verify_pre_pr_receipt(tmp_path, head_sha)
    assert verified["valid"] is True
    assert verified["reason"] == "ok"


def test_pre_pr_verify_failure_does_not_write_passing_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head_sha = _init_git_repo(tmp_path)

    def fake_run_cmd(argv: list[str], *, cwd: Path, timeout_s: float = 60.0) -> tuple[int, str, str]:
        if any("oss_shield_check.py" in tok for tok in argv):
            return 1, "", "PI-001 violation detected"
        return 0, "ok", ""

    monkeypatch.setattr(fleet_ops, "_run_cmd", fake_run_cmd)
    res = fleet_ops._fleet_pre_pr_checks(repo_root=str(tmp_path))

    assert res["exit_code"] == 1
    assert res["checks_passed"] is False
    assert res["all_passed"] is False
    receipt_path = tmp_path / ".ops" / "pre_pr_receipts" / f"{head_sha}.json"
    assert not receipt_path.exists()
    assert ci_local.verify_pre_pr_receipt(tmp_path, head_sha)["valid"] is False


def test_ci_local_parity_and_fast_gate_step_contracts(tmp_path: Path) -> None:
    for rel in (
        "tests/test_no_sys_path_mutations.py",
        "tests/test_no_bare_scripts_import.py",
        "tests/test_packaging_and_hygiene.py",
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("def test_ok(): pass\n", encoding="utf-8")

    parity_steps = ci_local.build_pre_pr_parity_steps(tmp_path, ["tests/test_no_sys_path_mutations.py"])
    parity_names = [s["name"] for s in parity_steps]
    assert parity_names == [
        "oss_shield",
        "public_hygiene",
        "borax_stub_audit",
        "anti_theater_guard",
        "immutable_rails",
        "guard_universal_safety_self_test",
        "pytest",
    ]
    anti_step = next(s for s in parity_steps if s["name"] == "anti_theater_guard")
    assert anti_step.get("env", {}).get("PYTHONPATH") == ""
    assert "--strict" in anti_step["command"]

    fast_steps = ci_local.build_fast_gate_steps(tmp_path, ["tests/test_no_sys_path_mutations.py"])
    assert [s["name"] for s in fast_steps] == [
        "public_hygiene",
        "org_bus_self_test",
        "gh_board_self_test",
        "guard_universal_safety_self_test",
        "borax_stub_audit",
        "pytest",
    ]


def test_incremental_ci_select_pre_pr_impacted_tests_clean_and_diff(tmp_path: Path) -> None:
    _init_git_repo(
        tmp_path,
        initial_files={
            "tests/test_no_sys_path_mutations.py": "def test_a(): pass\n",
            "tests/test_no_bare_scripts_import.py": "def test_b(): pass\n",
            "tests/test_packaging_and_hygiene.py": "def test_c(): pass\n",
            "tests/test_widget.py": "import widget\ndef test_w(): assert widget.X == 1\n",
            "tests/test_unrelated.py": "def test_u(): pass\n",
            "widget.py": "X = 1\n",
        },
    )

    clean_sel = incremental_ci.select_pre_pr_impacted_tests(tmp_path, base_ref="main")
    assert clean_sel["fallback_full_suite"] is False
    assert clean_sel["changed_files"] == []
    assert clean_sel["selected_tests"] == [
        "tests/test_no_sys_path_mutations.py",
        "tests/test_no_bare_scripts_import.py",
        "tests/test_packaging_and_hygiene.py",
    ]

    subprocess.run(["git", "-C", str(tmp_path), "checkout", "-q", "-b", "feat/test"], capture_output=True, check=True)
    _commit_change(tmp_path, "widget.py", "X = 2\n", msg="modify widget")
    diff_sel = incremental_ci.select_pre_pr_impacted_tests(tmp_path, base_ref="main")
    assert diff_sel["fallback_full_suite"] is False
    assert "tests/test_widget.py" in diff_sel["selected_tests"]
    assert "tests/test_no_sys_path_mutations.py" in diff_sel["selected_tests"]
    assert "tests/test_no_bare_scripts_import.py" in diff_sel["selected_tests"]
    assert "tests/test_packaging_and_hygiene.py" in diff_sel["selected_tests"]
    assert "tests/test_unrelated.py" not in diff_sel["selected_tests"]


# ---------------------------------------------------------------------------
# 2. Pre-PR Guard in hooks/guard_universal_safety.py
# ---------------------------------------------------------------------------


def test_pre_pr_guard_enforces_receipt_and_bypasses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard = _load_guard()
    monkeypatch.delenv("FRACTALPUS_SKIP_PRE_PR_GATE", raising=False)

    head_sha = _init_git_repo(tmp_path)
    cwd = str(tmp_path)

    # 1. No receipt -> deny with actionable hint
    r_missing = guard.evaluate_command('gh pr create --title "x"', cwd=cwd)
    assert r_missing["decision"] == "deny"
    assert head_sha[:8] in r_missing["reason"]
    assert "pre-pr-verify" in r_missing["reason"] or "ci_local" in r_missing["reason"]

    # 2. Non-create & echo allowed without receipt
    assert guard.evaluate_command('echo "gh pr create"', cwd=cwd)["decision"] == "allow"
    assert guard.evaluate_command("gh pr view 123", cwd=cwd)["decision"] == "allow"

    # 3. Receipt with all_passed=False -> deny
    ci_local.write_pre_pr_receipt(tmp_path, head_sha, all_passed=False, source="pre-pr-verify")
    assert guard.evaluate_command('gh pr create --title "x"', cwd=cwd)["decision"] == "deny"

    # 4. Valid receipt written by ci_local -> allow end-to-end
    ci_local.write_pre_pr_receipt(tmp_path, head_sha, all_passed=True, source="pre-pr-verify")
    assert guard.evaluate_command('gh pr create --title "x"', cwd=cwd)["decision"] == "allow"

    # 5. New commit invalidates old receipt SHA -> deny
    new_sha = _commit_change(tmp_path, "README.md", "# Updated\n", msg="bump")
    assert new_sha != head_sha
    assert guard.evaluate_command('gh pr create --title "x"', cwd=cwd)["decision"] == "deny"

    # 6. Emergency bypasses allow without receipt for new_sha
    assert (
        guard.evaluate_command('gh pr create --title "x" --bypass-pre-pr-receipt', cwd=cwd)["decision"]
        == "allow"
    )
    assert (
        guard.evaluate_command('FRACTALPUS_SKIP_PRE_PR_GATE=1 gh pr create --title "x"', cwd=cwd)["decision"]
        == "allow"
    )

    # 7. Config override in .ops/fractalpus.json disables the guard
    _write_json(
        tmp_path / ".ops" / "fractalpus.json",
        {"safety_rails": {"block_unverified_pr_create": False}},
    )
    assert guard.evaluate_command('gh pr create --title "x"', cwd=cwd)["decision"] == "allow"


def test_guard_universal_safety_self_test_isolated() -> None:
    guard_path = REPO_ROOT / "hooks" / "guard_universal_safety.py"
    env = {**os.environ, "PYTHONPATH": ""}
    proc = subprocess.run(
        [sys.executable, "-I", str(guard_path), "--self-test"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"self-test failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def test_guard_robocopy_junction_safety(tmp_path: Path) -> None:
    guard = _load_guard()
    expected_reason = (
        "Blocked: Windows `robocopy` with `/MIR` or `/PURGE` MUST include `/XJ` (or `/XJD`) "
        "to prevent recursive deletion across NTFS junctions/symlinks."
    )

    deny_cases = [
        r"robocopy C:\src C:\dst /MIR",
        r"robocopy.exe C:\src C:\dst /mir /r:1 /w:1",
        r"robocopy C:\src C:\dst /PURGE",
        r"robocopy C:\src C:\dst -MIR",
        r"robocopy C:\src C:\dst -PURGE",
        r'cmd /c "robocopy C:\src C:\dst /MIR"',
        r'powershell -Command "robocopy C:\src C:\dst /PURGE"',
    ]
    for cmd in deny_cases:
        res = guard.evaluate_command(cmd, cwd=str(tmp_path))
        assert res["decision"] == "deny", f"Expected deny for {cmd!r}, got {res}"
        assert res["reason"] == expected_reason

    malformed = guard.evaluate_command(r'robocopy "C:\src C:\dst /MIR', cwd=str(tmp_path))
    assert malformed["decision"] == "deny"

    allow_cases = [
        r"robocopy C:\src C:\dst /MIR /XJ",
        r"robocopy C:\src C:\dst /MIR /XJD",
        r"robocopy C:\src C:\dst /PURGE /xj",
        r"robocopy C:\src C:\dst -MIR -XJ",
        r"robocopy C:\src C:\dst -PURGE -XJD",
        r"robocopy C:\src C:\dst /E",
        r'echo "robocopy C:\src C:\dst /MIR"',
    ]
    for cmd in allow_cases:
        res = guard.evaluate_command(cmd, cwd=str(tmp_path))
        assert res["decision"] == "allow", f"Expected allow for {cmd!r}, got {res}"

    # Per-repo config toggle in .ops/fractalpus.json disables the robocopy rail.
    _write_json(
        tmp_path / ".ops" / "fractalpus.json",
        {"safety_rails": {"block_unsafe_robocopy_mirror": False}},
    )
    toggled = guard.evaluate_command(r"robocopy C:\src C:\dst /MIR", cwd=str(tmp_path))
    assert toggled["decision"] == "allow"


# ---------------------------------------------------------------------------
# 3. Always-On Friction Radar & Meta-RSI Cure Synthesizer
# ---------------------------------------------------------------------------


def _seed_mission_and_shifts(repo: Path, now_ts: float) -> dict[str, Path]:
    ops_dir = repo / ".ops"
    shifts_dir = ops_dir / "shifts"
    inbox_dir = ops_dir / "bus_inbox"
    _write_json(
        ops_dir / "MISSION.json",
        {"active_wave": {"l0_coordinator": "cid-l0"}},
    )
    _write_json(
        shifts_dir / "merge_train.json",
        {
            "conversation_id": "cid-train",
            "slot": "merge-train",
            "title": "Standing Merge Train",
            "level": "L1",
            "status": "active",
            "updated_utc": _iso_utc(now_ts - 30.0),
        },
    )
    _write_json(
        shifts_dir / "l2_owner.json",
        {
            "conversation_id": "cid-l2-owner",
            "parent_conversation_id": "cid-l0",
            "slot": "l2_oss_fix",
            "title": "Fix oss shield",
            "level": "L2",
            "pr_number": 1746,
            "status": "active",
            "updated_utc": _iso_utc(now_ts - 30.0),
        },
    )
    return {"ops_dir": ops_dir, "shifts_dir": shifts_dir, "inbox_dir": inbox_dir}


def _read_inbox_messages(inbox_dir: Path) -> list[dict[str, Any]]:
    if not inbox_dir.is_dir():
        return []
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(inbox_dir.glob("*.json"))]


def test_friction_radar_emit_alerts_false_has_zero_disk_side_effects(tmp_path: Path) -> None:
    ov = _load_org_vitals()
    now_ts = 1_800_000_000.0
    dirs = _seed_mission_and_shifts(tmp_path, now_ts)

    # Stalled lane + repeated family in existing seed (Wait: don't pre-write families to verify Class 1 doesn't write it).
    stale_card = _write_json(
        dirs["shifts_dir"] / "stale_sniper.json",
        {
            "conversation_id": "cid-stale",
            "parent_conversation_id": "cid-l0",
            "slot": "sniper_stale",
            "level": "L3",
            "status": "active",
            "updated_utc": _iso_utc(now_ts - 600.0),
        },
    )
    os.utime(stale_card, (now_ts - 600.0, now_ts - 600.0))

    prs = [
        {
            "number": 1746,
            "headRefName": "feat/oss-fix",
            "headRefOid": "a" * 40,
            "isDraft": False,
            "updatedAt": _iso_utc(now_ts - 300.0),
            "statusCheckRollup": [
                {"name": "OSS Shield", "status": "COMPLETED", "conclusion": "FAILURE", "completedAt": _iso_utc(now_ts - 300.0)}
            ],
        },
        {
            "number": 1750,
            "headRefName": "feat/green-starved",
            "headRefOid": "b" * 40,
            "isDraft": False,
            "mergeStateStatus": "CLEAN",
            "updatedAt": _iso_utc(now_ts - 500.0),
            "statusCheckRollup": [
                {"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": _iso_utc(now_ts - 500.0)}
            ],
        },
    ]

    report = ov.run_friction_radar(
        repo_root=tmp_path,
        ops_dir=dirs["ops_dir"],
        shifts_dir=dirs["shifts_dir"],
        inbox_dir=dirs["inbox_dir"],
        prs=prs,
        pr_logs={1746: "scripts/foo.py:42 PI-001 OSS Shield failed"},
        emit_alerts=False,
        now_ts=now_ts,
    )

    assert report["counts"]["red_pr_stalled"] == 1
    assert report["counts"]["green_pr_starved"] == 1
    assert report["counts"]["stalled_lanes"] == 1
    assert report["counts"]["emitted_alerts"] == 0
    assert not (dirs["ops_dir"] / "friction_radar_alerts.jsonl").exists()
    assert not (dirs["ops_dir"] / "friction_families.jsonl").exists()
    assert not dirs["inbox_dir"].exists()


def test_friction_radar_class1_red_pr_stalled_and_fresh_failure_ignored(tmp_path: Path) -> None:
    ov = _load_org_vitals()
    now_ts = 1_800_000_000.0
    dirs = _seed_mission_and_shifts(tmp_path, now_ts)

    prs = [
        {
            "number": 1746,
            "headRefName": "feat/oss-fix",
            "headRefOid": "a" * 40,
            "isDraft": False,
            "updatedAt": _iso_utc(now_ts - 240.0),
            "statusCheckRollup": [
                {"name": "OSS Shield", "status": "COMPLETED", "conclusion": "FAILURE", "completedAt": _iso_utc(now_ts - 240.0)}
            ],
        },
        {
            "number": 1747,
            "headRefName": "feat/fresh-red",
            "headRefOid": "c" * 40,
            "isDraft": False,
            "updatedAt": _iso_utc(now_ts - 60.0),
            "statusCheckRollup": [
                {"name": "OSS Shield", "status": "COMPLETED", "conclusion": "FAILURE", "completedAt": _iso_utc(now_ts - 60.0)}
            ],
        },
    ]

    report = ov.run_friction_radar(
        repo_root=tmp_path,
        ops_dir=dirs["ops_dir"],
        shifts_dir=dirs["shifts_dir"],
        inbox_dir=dirs["inbox_dir"],
        prs=prs,
        pr_logs={1746: "OSS Shield violation PI-001 at scripts/leak.py:19"},
        emit_alerts=True,
        now_ts=now_ts,
        red_pr_threshold_s=120.0,
    )

    assert report["counts"]["red_pr_stalled"] == 1
    entry = report["red_pr_stalled"][0]
    assert entry["pr_number"] == 1746
    assert entry["owner_cid"] == "cid-l2-owner"
    assert entry["triage"]["primary_check"] == "OSS Shield"
    assert entry["triage"]["family_id"] == "oss_shield_hit"
    assert "scripts/leak.py:19" in entry["triage"]["anchors"]

    inbox_msgs = _read_inbox_messages(dirs["inbox_dir"])
    assert len(inbox_msgs) == 1
    assert inbox_msgs[0]["conversation_id"] == "cid-l2-owner"
    assert "RED_PR_STALLED" in inbox_msgs[0]["message"]
    assert inbox_msgs[0]["transport"] == "durable_inbox"

    alerts_lines = (dirs["ops_dir"] / "friction_radar_alerts.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(alerts_lines) == 1
    assert json.loads(alerts_lines[0])["friction_class"] == "RED_PR_STALLED"

    fam_lines = (dirs["ops_dir"] / "friction_families.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(fam_lines) == 1
    fam_rec = json.loads(fam_lines[0])
    assert fam_rec["family_id"] == "oss_shield_hit"
    assert fam_rec["pr_number"] == 1746


def test_friction_radar_class2_green_pr_starved_notifies_train_and_l0(tmp_path: Path) -> None:
    ov = _load_org_vitals()
    now_ts = 1_800_000_000.0
    dirs = _seed_mission_and_shifts(tmp_path, now_ts)
    _write_json(dirs["ops_dir"] / "release_hold.json", {"active": True, "status": "holding"})

    prs = [
        {
            "number": 1755,
            "headRefName": "feat/ready-to-land",
            "headRefOid": "d" * 40,
            "isDraft": False,
            "mergeStateStatus": "CLEAN",
            "updatedAt": _iso_utc(now_ts - 450.0),
            "statusCheckRollup": [
                {"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": _iso_utc(now_ts - 450.0)}
            ],
        },
    ]

    report = ov.run_friction_radar(
        repo_root=tmp_path,
        ops_dir=dirs["ops_dir"],
        shifts_dir=dirs["shifts_dir"],
        inbox_dir=dirs["inbox_dir"],
        prs=prs,
        emit_alerts=True,
        now_ts=now_ts,
        green_pr_threshold_s=300.0,
    )

    assert report["counts"]["green_pr_starved"] == 1
    starved = report["green_pr_starved"][0]
    assert starved["pr_number"] == 1755
    assert starved["blocker"] == "release_hold"
    assert "MERGE_STARVATION" in starved["detail"]

    inbox_msgs = _read_inbox_messages(dirs["inbox_dir"])
    recipients = {m["conversation_id"] for m in inbox_msgs}
    assert recipients == {"cid-train", "cid-l0"}
    assert all("MERGE_STARVATION" in m["message"] for m in inbox_msgs)


def test_friction_radar_starvation_blocker_uses_train_state_blocker_type(tmp_path: Path) -> None:
    ov = _load_org_vitals()
    now_ts = 1_800_000_000.0
    dirs = _seed_mission_and_shifts(tmp_path, now_ts)
    # Only release_train_state.json is recognized by train_state.detect_merge_starvation_blocker
    # (NOT by the local fallback in org_vitals.py), proving blocker_type flows through directly.
    _write_json(dirs["ops_dir"] / "release_train_state.json", {"state": "BUILDING", "in_progress": True})

    assert ov._detect_starvation_blocker_local(dirs["ops_dir"], now_ts=now_ts) == "release_hold"

    prs = [
        {
            "number": 1756,
            "headRefName": "feat/starved-via-train-state",
            "headRefOid": "e" * 40,
            "isDraft": False,
            "mergeStateStatus": "CLEAN",
            "updatedAt": _iso_utc(now_ts - 450.0),
            "statusCheckRollup": [
                {"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": _iso_utc(now_ts - 450.0)}
            ],
        }
    ]
    report = ov.run_friction_radar(
        repo_root=tmp_path,
        ops_dir=dirs["ops_dir"],
        shifts_dir=dirs["shifts_dir"],
        inbox_dir=dirs["inbox_dir"],
        prs=prs,
        emit_alerts=False,
        now_ts=now_ts,
        green_pr_threshold_s=300.0,
    )
    assert report["counts"]["green_pr_starved"] == 1
    assert report["green_pr_starved"][0]["blocker"] == "release_hold"


def test_friction_radar_class3_stalled_lane_skips_done_and_active_parent(tmp_path: Path) -> None:
    ov = _load_org_vitals()
    now_ts = 1_800_000_000.0
    dirs = _seed_mission_and_shifts(tmp_path, now_ts)

    # Stalled leaf lane -> should alert parent cid-l0
    stalled_path = _write_json(
        dirs["shifts_dir"] / "sniper_stuck.json",
        {
            "conversation_id": "cid-stuck",
            "parent_conversation_id": "cid-l0",
            "slot": "sniper_stuck",
            "level": "L3",
            "status": "active",
            "updated_utc": _iso_utc(now_ts - 500.0),
        },
    )
    os.utime(stalled_path, (now_ts - 500.0, now_ts - 500.0))

    # Completed lane with DONE.json sentinel -> must NOT alert
    done_file = _write_json(dirs["shifts_dir"] / "sniper_done" / "DONE.json", {"status": "completed"})
    done_card = _write_json(
        dirs["shifts_dir"] / "sniper_done" / "card.json",
        {
            "conversation_id": "cid-done",
            "parent_conversation_id": "cid-l0",
            "slot": "sniper_done",
            "level": "L3",
            "status": "active",
            "done_sentinel": str(done_file),
            "updated_utc": _iso_utc(now_ts - 900.0),
        },
    )
    os.utime(done_card, (now_ts - 900.0, now_ts - 900.0))

    # Completed lane via sibling DONE.json (no done_sentinel) -> must NOT alert
    sib_dir = dirs["shifts_dir"] / "sniper_sibling_done"
    _write_json(sib_dir / "DONE.json", {"status": "completed"})
    sib_card = _write_json(
        sib_dir / "card.json",
        {
            "conversation_id": "cid-sib-done",
            "parent_conversation_id": "cid-l0",
            "slot": "sniper_sib_done",
            "level": "L3",
            "status": "active",
            "updated_utc": _iso_utc(now_ts - 900.0),
        },
    )
    os.utime(sib_card, (now_ts - 900.0, now_ts - 900.0))

    # Completed lane via output_dir/DONE.json (no done_sentinel) -> must NOT alert
    out_dir = tmp_path / "artifacts" / "sniper_out_done"
    _write_json(out_dir / "DONE.json", {"status": "completed"})
    out_card = _write_json(
        dirs["shifts_dir"] / "sniper_out_done.json",
        {
            "conversation_id": "cid-out-done",
            "parent_conversation_id": "cid-l0",
            "slot": "sniper_out_done",
            "level": "L3",
            "status": "active",
            "output_dir": str(out_dir.relative_to(tmp_path)),
            "updated_utc": _iso_utc(now_ts - 900.0),
        },
    )
    os.utime(out_card, (now_ts - 900.0, now_ts - 900.0))

    # Parent lane with an active child -> must NOT alert
    parent_card = _write_json(
        dirs["shifts_dir"] / "l1_parent.json",
        {
            "conversation_id": "cid-l1-parent",
            "parent_conversation_id": "cid-l0",
            "slot": "l1_parent",
            "level": "L1",
            "status": "active",
            "updated_utc": _iso_utc(now_ts - 900.0),
        },
    )
    os.utime(parent_card, (now_ts - 900.0, now_ts - 900.0))
    _write_json(
        dirs["shifts_dir"] / "l2_child_active.json",
        {
            "conversation_id": "cid-l2-child",
            "parent_conversation_id": "cid-l1-parent",
            "slot": "l2_child",
            "level": "L2",
            "status": "active",
            "updated_utc": _iso_utc(now_ts - 20.0),
        },
    )

    report = ov.run_friction_radar(
        repo_root=tmp_path,
        ops_dir=dirs["ops_dir"],
        shifts_dir=dirs["shifts_dir"],
        inbox_dir=dirs["inbox_dir"],
        prs=[],
        emit_alerts=True,
        now_ts=now_ts,
        lane_stall_threshold_s=300.0,
    )

    assert report["counts"]["stalled_lanes"] == 1
    assert report["stalled_lanes"][0]["conversation_id"] == "cid-stuck"

    inbox_msgs = _read_inbox_messages(dirs["inbox_dir"])
    assert len(inbox_msgs) == 1
    assert inbox_msgs[0]["conversation_id"] == "cid-l0"
    assert "cid-stuck" in inbox_msgs[0]["message"]


def test_friction_radar_class4_repeated_failure_family_dedup_and_cure(tmp_path: Path) -> None:
    ov = _load_org_vitals()
    triage = _load_triage()
    now_ts = 1_800_000_000.0
    dirs = _seed_mission_and_shifts(tmp_path, now_ts)
    obs_iso = _iso_utc(now_ts - 180.0)

    # Same (family, pr, sha) scanned twice -> deduplicated, NOT >= 2
    r1 = triage.record_friction_family_occurrence(
        tmp_path,
        {
            "family_id": "oss_shield_hit",
            "pr_number": 1746,
            "head_sha": "1" * 40,
            "branch": "feat/one",
            "check_name": "OSS Shield",
            "anchors": ["scripts/one.py:10"],
            "observed_utc": obs_iso,
        },
    )
    r2 = triage.record_friction_family_occurrence(
        tmp_path,
        {
            "family_id": "oss_shield_hit",
            "pr_number": 1746,
            "head_sha": "1" * 40,
            "branch": "feat/one",
            "check_name": "OSS Shield",
            "anchors": ["scripts/one.py:10"],
            "observed_utc": obs_iso,
        },
    )
    assert r1["recorded"] is True and r1["deduplicated"] is False
    assert r2["recorded"] is False and r2["deduplicated"] is True
    assert triage.synthesize_systemic_cure_proposals(tmp_path, min_occurrences=2, now_ts=now_ts) == []

    # Second distinct PR triggers systemic cure proposal and L0 alert
    r3 = triage.record_friction_family_occurrence(
        tmp_path,
        {
            "family_id": "oss_shield_hit",
            "pr_number": 1760,
            "head_sha": "2" * 40,
            "branch": "feat/two",
            "check_name": "OSS Shield",
            "anchors": ["scripts/two.py:25"],
            "observed_utc": obs_iso,
        },
    )
    assert r3["recorded"] is True

    proposals = triage.synthesize_systemic_cure_proposals(tmp_path, min_occurrences=2, now_ts=now_ts)
    assert len(proposals) == 1
    prop = proposals[0]
    assert prop["family_id"] == "oss_shield_hit"
    assert prop["systemic_cure_needed"] is True
    assert prop["occurrence_count"] == 2
    assert prop["affected_prs"] == [1746, 1760]
    assert prop["offending_gap"]
    assert prop["recommended_permanent_fix"]
    assert prop["target_files"]

    report = ov.run_friction_radar(
        repo_root=tmp_path,
        ops_dir=dirs["ops_dir"],
        shifts_dir=dirs["shifts_dir"],
        inbox_dir=dirs["inbox_dir"],
        prs=[],
        emit_alerts=True,
        now_ts=now_ts,
        family_threshold=2,
    )
    assert report["counts"]["repeated_failure_families"] == 1
    assert report["repeated_failure_families"][0]["systemic_cure_needed"] is True

    inbox_msgs = _read_inbox_messages(dirs["inbox_dir"])
    assert len(inbox_msgs) == 1
    assert inbox_msgs[0]["conversation_id"] == "cid-l0"
    assert "REPEATED_FAILURE_FAMILY" in inbox_msgs[0]["message"]


def test_train_state_starvation_blockers_and_alert_cooldown(tmp_path: Path) -> None:
    now_ts = 1_800_000_000.0

    # 1. idle_train
    ops_idle = tmp_path / "idle"
    ops_idle.mkdir()
    assert train_state.detect_merge_starvation_blocker(ops_idle, now=now_ts)["blocker_type"] == "idle_train"

    # 2. release_hold
    ops_hold = tmp_path / "hold"
    _write_json(ops_hold / "release_hold.json", {"active": True, "status": "holding"})
    assert train_state.detect_merge_starvation_blocker(ops_hold, now=now_ts)["blocker_type"] == "release_hold"

    # 3. train_lock_held
    ops_held = tmp_path / "held"
    lease = train_state.acquire_train_lock(ops_held, scope="default", run_id="run-1", pid=os.getpid(), now=now_ts)
    try:
        assert train_state.detect_merge_starvation_blocker(ops_held, now=now_ts)["blocker_type"] == "train_lock_held"
    finally:
        lease.release()

    # 4. train_lock_stale
    ops_stale = tmp_path / "stale"
    train_state.acquire_train_lock(
        ops_stale,
        scope="default",
        run_id="run-stale",
        pid=os.getpid(),
        ttl_seconds=60,
        now=now_ts - 500.0,
    )
    assert train_state.detect_merge_starvation_blocker(ops_stale, now=now_ts)["blocker_type"] == "train_lock_stale"

    # Alert cooldown suppression
    ops_cd = tmp_path / "cooldown"
    key = "RED_PR_STALLED:1746:abc"
    assert train_state.should_emit_friction_alert(ops_cd, key, cooldown_seconds=300.0, now=now_ts) is True
    first = train_state.append_friction_alert(
        ops_cd,
        {"friction_class": "RED_PR_STALLED", "pr_number": 1746},
        dedup_key=key,
        cooldown_seconds=300.0,
        now=now_ts,
    )
    assert first["written"] is True and first["suppressed_by_cooldown"] is False
    assert train_state.should_emit_friction_alert(ops_cd, key, cooldown_seconds=300.0, now=now_ts + 100.0) is False
    second = train_state.append_friction_alert(
        ops_cd,
        {"friction_class": "RED_PR_STALLED", "pr_number": 1746},
        dedup_key=key,
        cooldown_seconds=300.0,
        now=now_ts + 100.0,
    )
    assert second["written"] is False and second["suppressed_by_cooldown"] is True
    assert train_state.should_emit_friction_alert(ops_cd, key, cooldown_seconds=300.0, now=now_ts + 301.0) is True
    train_state.mark_friction_alert_emitted(ops_cd, key, now=now_ts + 301.0)
    assert train_state.should_emit_friction_alert(ops_cd, key, cooldown_seconds=300.0, now=now_ts + 350.0) is False


def test_train_autopilot_friction_signals_engine_and_stall_monitor(tmp_path: Path) -> None:
    now_ts = time.time()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    prs = [
        {
            "number": 2001,
            "headRefOid": "e" * 40,
            "headRefName": "feat/red",
            "isDraft": False,
            "state": "OPEN",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "BLOCKED",
            "updatedAt": _iso_utc(now_ts - 300.0),
            "files": [{"path": "a.py"}],
            "body": "",
            "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"}],
        },
        {
            "number": 2002,
            "headRefOid": "f" * 40,
            "headRefName": "feat/green",
            "isDraft": False,
            "state": "OPEN",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "updatedAt": _iso_utc(now_ts - 600.0),
            "files": [{"path": "b.py"}],
            "body": "",
            "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        },
    ]

    signals = train_autopilot.evaluate_pr_friction_signals(
        prs,
        now_ts=now_ts,
        red_pr_threshold_s=120.0,
        green_pr_threshold_s=300.0,
        ops_dir=ops_dir,
    )
    assert signals["counts"] == {"red_pr_stalled": 1, "green_pr_starved": 1}
    assert signals["green_pr_starved"][0]["blocker"]["blocker_type"] == "idle_train"

    def fake_gh(cmd: list[str], _cwd: str | None) -> Any:
        if cmd[:3] == ["gh", "pr", "list"]:
            return train_autopilot.CommandResult(0, json.dumps(prs), "")
        return train_autopilot.CommandResult(1, "", f"unexpected: {cmd}")

    engine = train_autopilot.AutopilotEngine(
        dry_run=True,
        friction_radar=True,
        ops_dir=ops_dir,
        gh_runner=fake_gh,
    )
    events = engine.run_cycle()
    event_types = {e["event"] for e in events}
    assert "FRICTION_RED_PR_STALLED" in event_types
    assert "FRICTION_GREEN_PR_STARVED" in event_types

    mon = train_autopilot.HeartbeatStallMonitor(stall_seconds=90.0, now_fn=lambda: 1000.0)
    stalls = mon.check_stalls(
        [
            {
                "name": "sniper_1",
                "status": "ACTIVE",
                "last_activity_ts": 800.0,
                "parent_conversation_id": "cid-parent",
                "level": "L3",
                "slot": "sniper_1",
            }
        ]
    )
    assert len(stalls) == 1
    assert stalls[0]["type"] == "STALL_HEARTBEAT"
    assert stalls[0]["friction_class"] == "STALLED_LANE_OR_SNIPER"
    assert stalls[0]["parent_conversation_id"] == "cid-parent"
    assert stalls[0]["slot"] == "sniper_1"


def test_merge_train_friction_radar_cli_end_to_end(tmp_path: Path) -> None:
    now_ts = time.time()
    prs_file = tmp_path / "prs.json"
    prs_file.write_text(
        json.dumps(
            [
                {
                    "number": 3001,
                    "headRefOid": "9" * 40,
                    "headRefName": "feat/starved",
                    "isDraft": False,
                    "mergeStateStatus": "CLEAN",
                    "updatedAt": _iso_utc(now_ts - 600.0),
                    "statusCheckRollup": [
                        {"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    script_path = REPO_ROOT / "scripts" / "merge_train.py"
    env = {**os.environ, "PYTHONPATH": ""}
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(script_path),
            "friction-radar",
            "--repo-root",
            str(tmp_path),
            "--ops-dir",
            str(ops_dir),
            "--prs-json",
            str(prs_file),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    data = json.loads(proc.stdout)
    assert data["counts"]["green_pr_starved"] == 1
    assert data["green_pr_starved"][0]["pr_number"] == 3001
    assert not (ops_dir / "friction_radar_alerts.jsonl").exists()
