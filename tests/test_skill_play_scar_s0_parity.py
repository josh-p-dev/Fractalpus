"""Cross-crate S0 parity tests for skill_lint_s0, skill_route_s0, play_lint_s0, and scar_dedup_s0."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.native_play_lint_bridge import (
    _lint_playbook_python,
    lint_playbook,
    resolve_play_lint_s0_binary,
)
from fractalpus.rsi.scar_dedup_bridge import (
    detect_pendulum,
    evaluate_scar_batch,
    fingerprint_scar,
    resolve_scar_dedup_s0_binary,
)
from fractalpus.skills_mesh.native_lint_bridge import (
    lint_skill_files,
    resolve_skill_lint_s0_binary,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"

FOUR_CRATES = (
    "skill_lint_s0",
    "skill_route_s0",
    "play_lint_s0",
    "scar_dedup_s0",
)


def _find_prebuilt_binary(crate: str) -> Path | None:
    candidates = [
        NATIVE_ROOT / "target" / "release" / f"{crate}.exe",
        NATIVE_ROOT / "target" / "release" / crate,
        NATIVE_ROOT / crate / "target" / "release" / f"{crate}.exe",
        NATIVE_ROOT / crate / "target" / "release" / crate,
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _run_blood_json(binary: Path, payload: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.run(
        [str(binary)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"{binary.name} failed: rc={proc.returncode} stderr={proc.stderr!r}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("crate", FOUR_CRATES)
def test_crate_layout_and_blood_test_syntax(crate: str) -> None:
    crate_dir = NATIVE_ROOT / crate
    assert (crate_dir / "package.blood").is_file(), f"missing package.blood in {crate}"
    assert (crate_dir / "src" / "main.blood").is_file(), f"missing src/main.blood in {crate}"

    blood_files = sorted(crate_dir.rglob("*.blood"))
    assert blood_files, f"no .blood sources found in {crate}"
    for bf in blood_files:
        text = bf.read_text(encoding="utf-8")
        assert "#[test]" not in text, f"Rust #[test] syntax found in {bf}"


def test_skill_lint_s0_valid_and_violation_contracts(tmp_path: Path) -> None:
    valid_skill = tmp_path / "skills" / "ship" / "SKILL.md"
    valid_skill.parent.mkdir(parents=True, exist_ok=True)
    valid_content = (
        "---\n"
        "name: ship\n"
        "description: Ship verified code cleanly. Use [ship](slashCommand;ship). (Fractalpus)\n"
        "---\n"
        "Use [ship](slashCommand;ship) and https://example.com/ship.\n"
    )
    valid_skill.write_text(valid_content, encoding="utf-8")

    bad_skill = tmp_path / "skills" / "bad" / "SKILL.md"
    bad_skill.parent.mkdir(parents=True, exist_ok=True)
    bad_content = (
        "---\n"
        "name: bad\n"
        "description: Fractalpus orchestrates a very long workflow description that definitely "
        "exceeds eighty characters in the very first sentence.\n"
        "---\n"
        "Body with /bare slash.\n"
    )
    bad_skill.write_text(bad_content, encoding="utf-8")

    res_ok = lint_skill_files([valid_skill])
    assert res_ok["ok"] is True
    assert res_ok["violations"] == []

    res_bad = lint_skill_files([bad_skill])
    assert res_bad["ok"] is False
    rules = {v["rule"] for v in res_bad["violations"]}
    assert "DESCRIPTION_LEADING_BRAND" in rules
    assert "DESCRIPTION_FIRST_SENTENCE_TOO_LONG" in rules
    assert "DESCRIPTION_MISSING_END_TAG" in rules

    binary = resolve_skill_lint_s0_binary() or _find_prebuilt_binary("skill_lint_s0")
    if binary is None or not binary.is_file():
        pytest.skip("skill_lint_s0 binary not built in Python-only CI")

    native_ok = _run_blood_json(
        binary,
        {"op": "lint_one", "path": "skills/ship/SKILL.md", "content": valid_content},
    )
    assert native_ok["ok"] is True
    assert native_ok["violations"] == []

    native_bad = _run_blood_json(
        binary,
        {"op": "lint_one", "path": "skills/bad/SKILL.md", "content": bad_content},
    )
    assert native_bad["ok"] is False
    native_rules = {v["rule"] for v in native_bad["violations"]}
    assert "DESCRIPTION_LEADING_BRAND" in native_rules


def test_skill_route_s0_live_binary_parity() -> None:
    binary = _find_prebuilt_binary("skill_route_s0")
    if binary is None or not binary.is_file():
        pytest.skip("skill_route_s0 binary not built in Python-only CI")

    res = _run_blood_json(
        binary,
        {
            "op": "parse_nl",
            "skill": "podcast",
            "prompt": "Make a 3-host 20-30 min skeptical deep-dive using local kokoro",
        },
    )
    assert res["ok"] is True
    assert res["skill"] == "podcast"
    assert res["host_count"] == 3


def test_play_lint_s0_valid_and_cycle_parity() -> None:
    valid_pb = {
        "name": "nightly_heal",
        "version": "1.0",
        "repos": ["org/repo-a"],
        "steps": [
            {
                "id": "triage",
                "playbook": "pr_triage",
                "repo": "org/repo-a",
                "branch": "main",
                "gate": "ci_green",
                "depends_on": [],
            },
            {
                "id": "recover",
                "playbook": "ci_recovery",
                "repo": "org/repo-a",
                "branch": "main",
                "gate": "tests_pass",
                "depends_on": ["triage"],
            },
        ],
    }
    cycle_pb = {
        "name": "cycle_heal",
        "version": "1.0",
        "repos": ["org/repo-a"],
        "steps": [
            {
                "id": "a",
                "playbook": "pr_triage",
                "repo": "org/repo-a",
                "branch": "main",
                "gate": "ok",
                "depends_on": ["b"],
            },
            {
                "id": "b",
                "playbook": "ci_recovery",
                "repo": "org/repo-a",
                "branch": "main",
                "gate": "ok",
                "depends_on": ["a"],
            },
        ],
    }

    py_valid = _lint_playbook_python(valid_pb)
    assert py_valid["ok"] is True
    assert py_valid["valid"] is True
    assert py_valid["step_count"] == 2

    py_cycle = _lint_playbook_python(cycle_pb)
    assert py_cycle["ok"] is True
    assert py_cycle["valid"] is False

    bridged_valid = lint_playbook(valid_pb)
    assert bridged_valid["valid"] is True

    binary = resolve_play_lint_s0_binary() or _find_prebuilt_binary("play_lint_s0")
    if binary is None or not binary.is_file():
        pytest.skip("play_lint_s0 binary not built in Python-only CI")

    native_valid = _run_blood_json(binary, {"op": "lint", "playbook": valid_pb})
    assert native_valid["valid"] == py_valid["valid"]
    assert native_valid["step_count"] == py_valid["step_count"]

    native_cycle = _run_blood_json(binary, {"op": "lint", "playbook": cycle_pb})
    assert native_cycle["valid"] == py_cycle["valid"]


def test_scar_dedup_s0_fingerprint_dedup_and_pendulum_parity() -> None:
    scar_a = {
        "file": "\ufeff  Src\\Core\\Engine.PY  ",
        "symbol": "  Run_Loop\t",
        "error_signature": "  ValueError:\t\tbad\r\n   token  ",
        "mast_category": "  FM-2.3 ",
    }
    scar_b = {
        "file": "src/core/engine.py",
        "symbol": "run_loop",
        "error_signature": "valueerror: bad token",
        "mast_category": "fm-2.3",
    }

    py_fp_a = fingerprint_scar(scar_a, force_python=True)
    py_fp_b = fingerprint_scar(scar_b, force_python=True)
    assert py_fp_a["ok"] is True
    assert py_fp_a["fingerprint"] == py_fp_b["fingerprint"]
    assert py_fp_a["canonical"] == py_fp_b["canonical"]
    assert len(py_fp_a["fingerprint"]) == 32

    batch = evaluate_scar_batch(
        [scar_a, scar_b],
        resolved_scars=[],
        seen_fingerprints=[],
        history=[],
        force_python=True,
    )
    assert batch["ok"] is True
    assert batch["novel_count"] == 1
    assert batch["duplicate_count"] == 1

    pend = detect_pendulum(["a", "b"], candidate="A", force_python=True)
    assert pend["pendulum_detected"] is True
    assert pend["cycle_length"] == 2

    binary = resolve_scar_dedup_s0_binary() or _find_prebuilt_binary("scar_dedup_s0")
    if binary is None or not binary.is_file():
        pytest.skip("scar_dedup_s0 binary not built in Python-only CI")

    native_fp = _run_blood_json(binary, {"op": "fingerprint", "scar": scar_a})
    assert native_fp["fingerprint"] == py_fp_a["fingerprint"]
    assert native_fp["canonical"] == py_fp_a["canonical"]
