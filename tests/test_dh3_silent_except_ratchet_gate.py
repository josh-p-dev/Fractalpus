"""Tests for DH-3 silent-except exorcism and AST ratchet gate."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE_SCRIPT = REPO_ROOT / "scripts" / "silent_except_ratchet_gate.py"
EXORCISED_FILES = (
    REPO_ROOT / "hooks" / "guards" / "autonomic_organ_bypass_guard.py",
    REPO_ROOT / "scripts" / "invoke_astra_portable.py",
)

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import silent_except_ratchet_gate as gate


@pytest.mark.parametrize("target", EXORCISED_FILES, ids=lambda p: p.name)
def test_exorcised_files_have_zero_unannotated_silent_excepts(target: Path) -> None:
    findings = gate.scan_file(target, repo_root=REPO_ROOT)
    assert findings == [], f"Unexpected silent except handlers in {target}: {findings}"


def test_adversarial_catches_bare_ellipsis_return_none_and_continue() -> None:
    src = (
        "def f():\n"
        "    try:\n"
        "        pass\n"
        "    except:\n"
        "        pass\n"
        "    try:\n"
        "        pass\n"
        "    except Exception:\n"
        "        ...\n"
        "    try:\n"
        "        pass\n"
        "    except Exception:\n"
        "        return None\n"
        "    for _ in range(1):\n"
        "        try:\n"
        "            pass\n"
        "        except BaseException:\n"
        "            continue\n"
    )
    findings = gate.scan_source(src, file_label="synthetic.py")
    assert len(findings) == 4
    kinds = {f.kind for f in findings}
    assert {"bare_except", "Exception", "BaseException"}.issubset(kinds)
    bodies = {f.body_summary for f in findings}
    assert bodies == {"pass", "ellipsis", "return_none", "continue"}


def test_annotation_suppression_allows_documented_handler() -> None:
    src = (
        "def f():\n"
        "    try:\n"
        "        pass\n"
        "    except Exception:  # fractalpus:silent-except-ok(best-effort cleanup)\n"
        "        pass\n"
        "    try:\n"
        "        pass\n"
        "    # fractalpus:silent-except-ok(optional import fallback)\n"
        "    except Exception:\n"
        "        return None\n"
    )
    assert gate.scan_source(src, file_label="annotated.py") == []


def test_ratchet_gate_cli_exit_codes_against_baseline(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "def f():\n"
        "    try:\n"
        "        pass\n"
        "    except Exception:\n"
        "        pass\n",
        encoding="utf-8",
    )
    baseline_equal = tmp_path / "baseline_eq.json"
    baseline_equal.write_text(json.dumps({"sample.py": 1}), encoding="utf-8")
    baseline_zero = tmp_path / "baseline_zero.json"
    baseline_zero.write_text(json.dumps({"sample.py": 0}), encoding="utf-8")

    ok_proc = subprocess.run(
        [
            sys.executable,
            str(GATE_SCRIPT),
            "--repo-root",
            str(tmp_path),
            "--files",
            "sample.py",
            "--baseline",
            str(baseline_equal),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stdout + ok_proc.stderr
    assert json.loads(ok_proc.stdout)["passed"] is True

    fail_proc = subprocess.run(
        [
            sys.executable,
            str(GATE_SCRIPT),
            "--repo-root",
            str(tmp_path),
            "--files",
            "sample.py",
            "--baseline",
            str(baseline_zero),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail_proc.returncode == 1, fail_proc.stdout + fail_proc.stderr
    payload = json.loads(fail_proc.stdout)
    assert payload["passed"] is False
    assert payload["total_findings"] == 1
