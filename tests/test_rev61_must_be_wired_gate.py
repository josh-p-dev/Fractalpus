"""Behavioral tests for Rev 61 + Rev 62 Must-Be-Wired CI gate, census, and CI wiring."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus import ci_local
from fractalpus.octopus_ledger.census import run_organ_census
from fractalpus.octopus_ledger.emitter import read_ledger_events

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "scripts" / "check_organ_wiring.py"
ANTI_THEATER_SCRIPT = REPO_ROOT / "scripts" / "anti_theater_guard.py"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(repo: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr or proc.stdout}"


def _init_mini_repo(repo: Path) -> None:
    _write(
        repo / "hooks.json",
        json.dumps(
            {
                "session": {
                    "enabled": True,
                    "SessionStart": [
                        {"type": "command", "command": "python ./hooks/session_start.py"}
                    ],
                }
            }
        ),
    )
    _write(repo / "hooks" / "session_start.py", "def main() -> int:\n    return 0\n")
    _write(repo / "fractalpus" / "__init__.py", "")
    # Pre-existing unwired organ on main must NOT falsely fail diff-scoped PR gates.
    _write(repo / "fractalpus" / "legacy_unwired.py", "LEGACY = True\n")
    _write(repo / ".ops" / ".keep", "")
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")


def _run_gate(repo: Path, *extra: str) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, "-B", str(GATE_SCRIPT), "--repo-root", str(repo), "--json", *extra],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.stdout.strip(), f"empty stdout; stderr={proc.stderr}"
    return proc.returncode, json.loads(proc.stdout)


def test_rule1_unwired_organ_blocks_pr_and_classifies_as_integration_gap(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_mini_repo(repo)

    # Clean diff passes even with legacy_unwired.py on main.
    rc_clean, rep_clean = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_clean == 0
    assert rep_clean["passed"] is True
    assert rep_clean["findings"] == []

    # Add a new unwired organ -> fails closed with Pillar 4 INTEGRATION_GAP (never compost/delete).
    _write(repo / "fractalpus" / "shelf_organ.py", "def run() -> int:\n    return 7\n")
    rc_fail, rep_fail = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_fail == 1
    assert any(f["rule"] == "unwired_organ" and f["file"] == "fractalpus/shelf_organ.py" for f in rep_fail["findings"])
    row = next(o for o in rep_fail["organs"] if o["organ_id"] == "fractalpus.shelf_organ")
    assert row["classification"] == "INTEGRATION_GAP"
    assert row["compost_eligible"] is False
    serialized = json.dumps(rep_fail).lower()
    assert "wire_or_prune" not in serialized
    assert "verify_invocation_or_prune" not in serialized

    # Verify live ledger receipt with canonical string provenance was emitted.
    events = read_ledger_events(ops_dir=repo / ".ops")
    gate_events = [e for e in events if e.get("organ_id") == "organ:must_be_wired_gate"]
    assert gate_events
    assert all(e.get("provenance") == "live_execution" for e in gate_events)


def test_pillar6_rejects_static_import_theater_and_accepts_real_consumption(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_mini_repo(repo)

    # Case A: unused import theater -> rejected.
    _write(repo / "fractalpus" / "alpha_organ.py", "def compute(x: int) -> int:\n    return x + 1\n")
    _write(repo / "hooks" / "session_start.py", "import fractalpus.alpha_organ\n")
    _write(
        repo / "tests" / "test_alpha_live.py",
        "from hooks import session_start\ndef test_ok():\n    assert session_start.main(1) == 4\n",
    )
    rc_a, rep_a = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_a == 1
    assert any(f["rule"] == "static_import_theater" for f in rep_a["findings"])

    # Case A2: unused dynamic import_module theater -> rejected (Astra P1 #5).
    _write(
        repo / "hooks" / "session_start.py",
        "import importlib\n"
        "def main(seed: int = 1) -> int:\n"
        "    _unused = importlib.import_module('fractalpus.alpha_organ')\n"
        "    return seed\n",
    )
    rc_a2, rep_a2 = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_a2 == 1
    assert any(f["rule"] == "static_import_theater" for f in rep_a2["findings"])

    # Case B: TYPE_CHECKING-only import -> rejected as unwired.
    _write(
        repo / "hooks" / "session_start.py",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from fractalpus.alpha_organ import compute\n",
    )
    rc_b, rep_b = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_b == 1
    assert any(f["rule"] == "unwired_organ" for f in rep_b["findings"])

    # Case C: discarded bare call swallowed in try/except pass -> rejected as theater.
    _write(
        repo / "hooks" / "session_start.py",
        "from fractalpus.alpha_organ import compute\n"
        "def main():\n"
        "    try:\n"
        "        compute(1)\n"
        "    except Exception:\n"
        "        pass\n",
    )
    rc_c, rep_c = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_c == 1
    assert any(f["rule"] == "static_import_theater" for f in rep_c["findings"])

    # Case D: real downstream consumption (return value used) + live entrypoint behavioral test -> passes.
    _write(
        repo / "hooks" / "session_start.py",
        "from fractalpus.alpha_organ import compute\n"
        "def main(seed: int = 1) -> int:\n"
        "    out = compute(seed)\n"
        "    return out * 2\n",
    )
    rc_d, rep_d = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_d == 0, rep_d["findings"]
    assert rep_d["passed"] is True


def test_rule2_sys_modules_only_dead_wiring_blocked_and_fallback_allowed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_mini_repo(repo)

    _write(
        repo / "hooks" / "session_start.py",
        "import sys\n"
        "def run_brain():\n"
        "    brain = sys.modules.get('fractalpus.octopus_brain')\n"
        "    return brain.compress() if brain else 0\n",
    )
    rc_bad, rep_bad = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_bad == 1
    assert any(f["rule"] == "sys_modules_dead_wiring" for f in rep_bad["findings"])

    # Unrelated importlib.import_module('json') must NOT suppress Rule 2 (Astra P2 #6).
    _write(
        repo / "hooks" / "session_start.py",
        "import importlib\nimport sys\n"
        "def run_brain():\n"
        "    _ = importlib.import_module('json')\n"
        "    brain = sys.modules.get('fractalpus.octopus_brain')\n"
        "    return brain.compress() if brain else 0\n",
    )
    rc_json, rep_json = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_json == 1
    assert any(f["rule"] == "sys_modules_dead_wiring" for f in rep_json["findings"])

    # Real import fallback cures Rule 2.
    _write(
        repo / "hooks" / "session_start.py",
        "import importlib\nimport sys\n"
        "def run_brain():\n"
        "    brain = sys.modules.get('fractalpus.octopus_brain') or importlib.import_module('fractalpus.octopus_brain')\n"
        "    return brain\n",
    )
    rc_ok, rep_ok = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_ok == 0, rep_ok["findings"]


def test_rule3_new_organ_requires_live_entrypoint_test_not_isolated_import(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_mini_repo(repo)

    _write(repo / "fractalpus" / "gamma_organ.py", "def score(v: int) -> int:\n    return v + 5\n")
    _write(
        repo / "hooks" / "session_start.py",
        "from fractalpus.gamma_organ import score\n"
        "def main(v: int) -> int:\n"
        "    return score(v)\n",
    )
    # Test importing ONLY the isolated module fails Rule 3.
    _write(
        repo / "tests" / "test_gamma_isolated.py",
        "from fractalpus.gamma_organ import score\n"
        "def test_isolated():\n"
        "    assert score(1) == 6\n",
    )
    rc_fail, rep_fail = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_fail == 1
    assert any(f["rule"] == "missing_live_entrypoint_test" for f in rep_fail["findings"])

    # Comment-only mention + `assert True` must NOT satisfy Rule 3 (Astra P1 #3).
    _write(
        repo / "tests" / "test_gamma_isolated.py",
        "# hooks.session_start\n"
        "def test_comment_only():\n"
        "    assert True\n",
    )
    rc_comment, rep_comment = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_comment == 1
    assert any(f["rule"] == "missing_live_entrypoint_test" for f in rep_comment["findings"])

    # Adding a test that invokes the live entrypoint passes Rule 3.
    _write(
        repo / "tests" / "test_gamma_isolated.py",
        "from hooks import session_start\n"
        "def test_live_entrypoint():\n"
        "    assert session_start.main(1) == 6\n",
    )
    rc_ok, rep_ok = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_ok == 0, rep_ok["findings"]


def test_rule4_ledger_provenance_blocks_dict_and_noncanonical_strings(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_mini_repo(repo)

    _write(
        repo / "hooks" / "session_start.py",
        "import json\n"
        "def emit(meta):\n"
        "    path = 'capability_ledger.jsonl'\n"
        "    rec = {'organ_id': 'x', 'provenance': dict(meta)}\n"
        "    return json.dumps(rec), path\n",
    )
    rc_dict, rep_dict = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_dict == 1
    assert any(f["rule"] == "invalid_ledger_provenance" for f in rep_dict["findings"])

    _write(
        repo / "hooks" / "session_start.py",
        "from fractalpus.octopus_ledger.emitter import record_organ_activation\n"
        "def emit():\n"
        "    return record_organ_activation('x', provenance='pre_tool_use')\n",
    )
    rc_str, rep_str = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_str == 1
    assert any(f["rule"] == "invalid_ledger_provenance" for f in rep_str["findings"])

    for bad_expr in ("None", "42", "False", "[]"):
        _write(
            repo / "hooks" / "session_start.py",
            f"def emit():\n    rec = {{'organ_id': 'x', 'provenance': {bad_expr}}}\n    return rec, 'capability_ledger.jsonl'\n",
        )
        rc_val, rep_val = _run_gate(repo, "--diff-base", "main", "--strict")
        assert rc_val == 1, bad_expr
        assert any(f["rule"] == "invalid_ledger_provenance" for f in rep_val["findings"])

    _write(
        repo / "hooks" / "session_start.py",
        "def emit():\n"
        "    rec = {'organ_id': 'x', 'provenance': 'live_execution'}\n"
        "    return rec, 'capability_ledger.jsonl'\n",
    )
    rc_ok, rep_ok = _run_gate(repo, "--diff-base", "main", "--strict")
    assert rc_ok == 0, rep_ok["findings"]


def test_exemptions_and_expired_wiring_exemption_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_mini_repo(repo)

    for rel in (
        "fractalpus/_helpers.py",
        "fractalpus/types.py",
        "fractalpus/models.py",
        "fractalpus/schema.py",
        "fractalpus/constants.py",
    ):
        _write(repo / rel, "X = 1\n")
    _write(
        repo / "fractalpus" / "temp_organ.py",
        "# wiring-exempt: reason=wave2-staged-cutover expiry=2027-01-15\nVAL = 1\n",
    )

    rc_valid, rep_valid = _run_gate(repo, "--diff-base", "main", "--strict", "--today", "2026-12-26")
    assert rc_valid == 0, rep_valid["findings"]
    assert any(e["file"] == "fractalpus/temp_organ.py" for e in rep_valid["exemptions"])

    rc_expired, rep_expired = _run_gate(repo, "--diff-base", "main", "--strict", "--today", "2027-02-01")
    assert rc_expired == 1
    assert any(f["rule"] == "expired_wiring_exemption" for f in rep_expired["findings"])


def test_blood_native_crate_wiring_consumption_and_tests(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_mini_repo(repo)

    _write(
        repo / "fractalpus-native" / "workspace.blood",
        'Workspace { members: ["cli"], toolchain: "0.0.23" }\n',
    )
    _write(
        repo / "fractalpus-native" / "cli" / "package.blood",
        'Package {\n  name: "fractalpus_cli"\n  version: "0.1.0"\n  deps: []\n}\n',
    )
    _write(repo / "fractalpus-native" / "cli" / "main.blood", "pub fn main() -> u8 { 0 }\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add blood base")

    # 1) Unwired new Blood crate -> fails unwired_blood_crate.
    _write(
        repo / "fractalpus-native" / "sensor" / "package.blood",
        'Package {\n  name: "sensor"\n  version: "0.1.0"\n}\n',
    )
    rc1, rep1 = _run_gate(repo, "--diff-base", "HEAD", "--strict")
    assert rc1 == 1
    assert any(f["rule"] == "unwired_blood_crate" for f in rep1["findings"])

    # 2) Wired in workspace + cli/package.blood without call in cli/main.blood -> fails static_import_theater.
    _write(
        repo / "fractalpus-native" / "workspace.blood",
        'Workspace { members: ["cli", "sensor"], toolchain: "0.0.23" }\n',
    )
    _write(
        repo / "fractalpus-native" / "cli" / "package.blood",
        'Package {\n  name: "fractalpus_cli"\n  version: "0.1.0"\n  deps: [\n'
        '    Dep { name: "sensor", source: .Path { path: "../sensor" } }\n  ]\n}\n',
    )
    rc2, rep2 = _run_gate(repo, "--diff-base", "HEAD", "--strict")
    assert rc2 == 1
    assert any(f["rule"] == "static_import_theater" for f in rep2["findings"])

    # 2b) Bare `use sensor` without a callsite in cli/main.blood -> still fails static_import_theater (Astra P1 #5).
    _write(
        repo / "fractalpus-native" / "cli" / "main.blood",
        "use sensor\npub fn main() -> u8 { 0 }\n",
    )
    rc2b, rep2b = _run_gate(repo, "--diff-base", "HEAD", "--strict")
    assert rc2b == 1
    assert any(f["rule"] == "static_import_theater" for f in rep2b["findings"])

    # 2c) Called in cli/main.blood, but unrelated `fn test_ok() -> bool { true }` in crate dir -> fails Rule 3 (Astra P1 #3).
    _write(
        repo / "fractalpus-native" / "cli" / "main.blood",
        "pub fn main() -> u8 { sensor.run_cli_args([]) }\n",
    )
    _write(
        repo / "fractalpus-native" / "sensor" / "sensor_tests.blood",
        "@test\nfn test_unrelated() -> bool { true }\n",
    )
    rc2c, rep2c = _run_gate(repo, "--diff-base", "HEAD", "--strict")
    assert rc2c == 1
    assert any(f["rule"] == "missing_live_entrypoint_test" for f in rep2c["findings"])

    # 3) Invoked in cli/main.blood + tested in cli_tests.blood -> passes.
    _write(
        repo / "fractalpus-native" / "cli" / "cli_tests.blood",
        "@test\nfn test_sensor_dispatch() -> bool { sensor.run_cli_args([]) == 0u8 }\n",
    )
    rc3, rep3 = _run_gate(repo, "--diff-base", "HEAD", "--strict")
    assert rc3 == 0, rep3["findings"]

    # 4) Reverse unwiring regression: commit wired sensor, then remove from cli/package.blood -> fails closed (Astra P1 #2).
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "wire sensor")
    _write(
        repo / "fractalpus-native" / "cli" / "package.blood",
        'Package {\n  name: "fractalpus_cli"\n  version: "0.1.0"\n  deps: []\n}\n',
    )
    rc4, rep4 = _run_gate(repo, "--diff-base", "HEAD", "--strict")
    assert rc4 == 1
    assert any(f["rule"] == "unwired_blood_crate" and f["organ_id"] == "native.sensor" for f in rep4["findings"])


def test_anti_theater_guard_invokes_must_be_wired_gate_under_isolated_env(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_mini_repo(repo)
    _write(repo / "fractalpus" / "rogue_unwired.py", "def noop():\n    return 1\n")

    env = {**os.environ, "PYTHONPATH": ""}
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(ANTI_THEATER_SCRIPT),
            "--repo-root",
            str(repo),
            "--strict",
            "--format",
            "json",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["organ_wiring_gate"]["passed"] is False
    assert any(f["rule"] == "unwired_organ" for f in payload["findings"])


def test_ci_local_includes_wiring_gate_and_emits_live_ledger_receipts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _init_mini_repo(repo)
    _write(repo / "scripts" / "ci_router.py", "")
    _write(repo / "scripts" / "ci_router.py", "")
    _write(repo / "tests" / "test_dummy.py", "def test_ok():\n    assert True\n")

    pre_pr_steps = ci_local.build_pre_pr_parity_steps(repo, ["tests/test_dummy.py"], base_ref="main")
    step_names = [s["name"] for s in pre_pr_steps]
    assert "organ_wiring_gate" in step_names
    assert step_names.index("organ_wiring_gate") < step_names.index("pytest")

    fast_steps = ci_local.build_fast_gate_steps(repo, ["tests/test_dummy.py"], base_ref="main")
    assert any(s["name"] == "organ_wiring_gate" for s in fast_steps)

    def _fake_run(cmd, *args, **kwargs):
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(ci_local, "resolve_base_ref", lambda _root, _req: "main")
    monkeypatch.setattr(ci_local, "collect_changed_files", lambda _root, _base: [])
    monkeypatch.setattr(ci_local.subprocess, "run", _fake_run)

    receipt = ci_local.run_fast_gate(repo, base_ref="main", pre_pr_parity=True, write_pre_pr_receipt_flag=False)
    assert receipt["passed"] is True

    events = read_ledger_events(ops_dir=repo / ".ops")
    by_organ = {e.get("organ_id"): e for e in events}
    assert "organ:ci_local" in by_organ
    assert "organ:must_be_wired_gate" in by_organ
    assert by_organ["organ:ci_local"]["provenance"] == "live_execution"
    assert by_organ["organ:must_be_wired_gate"]["provenance"] == "live_execution"


def test_census_discovers_blood_crates_parses_hooks_json_and_pillar4(tmp_path: Path) -> None:
    # 1) Real repo census sees >= 16 Blood package.blood crates & obeys Rev 62 Pillar 4.
    real_report = run_organ_census(REPO_ROOT, emit_receipt=False)
    assert real_report["counts"]["native_crates"] >= 16
    by_id = {row["organ_id"]: row for row in real_report["organs"]}
    assert "native.fractalpus_cli" in by_id
    assert "native.fractalpus_hooks" in by_id
    assert "native.bus_comms" in by_id
    assert "native.fractalpus_octopus_brain" in by_id
    assert by_id["native.fractalpus_cli"]["wired"] is True

    for item in real_report["integration_gaps"]:
        assert item["classification"] in {"INTEGRATION_GAP", "UNREALIZED_POTENTIAL"}
        assert item["compost_eligible"] is False
        assert "prune" not in item["recommended_action"]
        assert "delete" not in item["recommended_action"]
        assert "compost" not in item["recommended_action"]

    # 2) Controlled repo with hooks.json: orphaned hook is NOT treated as active entrypoint.
    repo = tmp_path / "census_repo"
    _write(
        repo / "hooks.json",
        json.dumps(
            {
                "active": {
                    "enabled": True,
                    "SessionStart": [{"type": "command", "command": "python ./hooks/active_hook.py"}],
                }
            }
        ),
    )
    _write(repo / "hooks" / "active_hook.py", "import fractalpus.live_mod\n")
    _write(repo / "hooks" / "orphaned_hook.py", "import fractalpus.orphan_mod\n")
    _write(repo / "fractalpus" / "live_mod.py", "X = 1\n")
    _write(repo / "fractalpus" / "orphan_mod.py", "Y = 2\n")
    _write(
        repo / "fractalpus-native" / "sample_blood" / "package.blood",
        'Package {\n  name: "sample_blood"\n  version: "0.1.0"\n}\n',
    )
    (repo / ".ops").mkdir(parents=True, exist_ok=True)

    # Read-only default (Astra P1 #4): must NOT write capability_ledger.jsonl when emit_receipt=False.
    rep_ro = run_organ_census(repo)
    assert not (repo / ".ops" / "capability_ledger.jsonl").exists()
    rows = {row["organ_id"]: row for row in rep_ro["organs"]}
    assert rows["fractalpus.live_mod"]["wired"] is True
    assert rows["fractalpus.live_mod"]["inactivity_classification"] == "UNREALIZED_POTENTIAL"
    assert rows["fractalpus.orphan_mod"]["wired"] is False
    assert rows["fractalpus.orphan_mod"]["inactivity_classification"] == "INTEGRATION_GAP"
    assert "native.sample_blood" in rows
    # Workspace membership alone without executable callsite must NOT mark Blood crate wired (Astra P2 #10).
    assert rows["native.sample_blood"]["wired"] is False

    # Opt-in emit_receipt=True writes canonical live_execution receipt.
    run_organ_census(repo, emit_receipt=True)
    events = read_ledger_events(ops_dir=repo / ".ops")
    census_ev = [e for e in events if e.get("organ_id") == "fractalpus.octopus_ledger.census"]
    assert census_ev
    assert all(e.get("provenance") == "live_execution" for e in census_ev)


def test_reverse_unwiring_python_and_syntax_error_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_mini_repo(repo)
    _write(repo / "fractalpus" / "wired_mod.py", "def calc(x: int) -> int:\n    return x + 10\n")
    _write(
        repo / "hooks" / "session_start.py",
        "from fractalpus.wired_mod import calc\ndef main(x: int = 1) -> int:\n    return calc(x)\n",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "wire python organ")

    # Removing import from consumer disconnects wired_mod -> fails closed (Astra P1 #2).
    _write(repo / "hooks" / "session_start.py", "def main(x: int = 1) -> int:\n    return x\n")
    rc_unwired, rep_unwired = _run_gate(repo, "--diff-base", "HEAD", "--strict")
    assert rc_unwired == 1
    assert any(f["rule"] == "unwired_organ" and f["organ_id"] == "fractalpus.wired_mod" for f in rep_unwired["findings"])

    # Restore wiring and add a syntactically invalid script -> fails closed with parse_errors (Astra P2 #7).
    _write(
        repo / "hooks" / "session_start.py",
        "from fractalpus.wired_mod import calc\ndef main(x: int = 1) -> int:\n    return calc(x)\n",
    )
    _write(repo / "scripts" / "broken_runner.py", "def broken(:\n")
    rc_parse, rep_parse = _run_gate(repo, "--diff-base", "HEAD", "--strict")
    assert rc_parse == 1
    assert any(e["file"] == "scripts/broken_runner.py" for e in rep_parse["parse_errors"])


def test_anti_theater_guard_fails_closed_when_git_base_missing_in_git_repo(tmp_path: Path) -> None:
    repo = tmp_path / "empty_git"
    _write(repo / "fractalpus" / "__init__.py", "")
    _git(repo, "init", "-b", "orphan_branch")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init without main")

    def _run_anti_theater(*extra_args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(ANTI_THEATER_SCRIPT),
                "--repo-root",
                str(repo),
                "--strict",
                "--format",
                "json",
                *extra_args,
            ],
            env={**os.environ, "PYTHONPATH": ""},
            capture_output=True,
            text=True,
            check=False,
        )

    # Single-commit root repo without --diff-base falls back to HEAD.
    proc_single = _run_anti_theater()
    assert proc_single.returncode == 0, proc_single.stdout

    # Explicit --diff-base missing_ref fails closed even on a single-commit repo.
    proc_missing_explicit = _run_anti_theater("--diff-base", "missing_ref")
    assert proc_missing_explicit.returncode == 1
    payload_explicit = json.loads(proc_missing_explicit.stdout)
    assert any(
        f["rule"] == "organ_wiring_diff_base_unavailable"
        for f in payload_explicit["findings"]
    )

    # Multi-commit git repo with no main/origin/main ref must fail closed under --strict (Astra P1 #1).
    _write(repo / "fractalpus" / "second.py", "VALUE = 2\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "second commit without main")

    proc_multi = _run_anti_theater()
    assert proc_multi.returncode == 1
    payload_multi = json.loads(proc_multi.stdout)
    assert any(
        f["rule"] == "organ_wiring_diff_base_unavailable"
        for f in payload_multi["findings"]
    )
