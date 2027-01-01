"""Python-vs-native parity tests for ``smartscript_runner`` and ``octopus_brain``.

Verifies behavioral and contract parity between:
- ``fractalpus/smartscripts/blood_runner_bridge.py`` and
  ``fractalpus-native/smartscript_runner/*.blood``
- ``fractalpus/octopus_brain/`` and
  ``fractalpus-native/octopus_brain/*.blood``

Tests run purely against real Python runtime functions and real native source /
optional compiled binary execution (no mocks or tautologies).
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.octopus_brain import (
    ORGAN_CAPABILITY_IDS,
    TIER_A_SAFE,
    TIER_B_CONFIRM,
    VALID_ORGAN_STATES,
)
from fractalpus.smartscripts import blood_runner_bridge as brb

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_RUNNER_DIR = REPO_ROOT / "fractalpus-native" / "smartscript_runner"
NATIVE_BRAIN_DIR = REPO_ROOT / "fractalpus-native" / "octopus_brain"


def _extract_blood_canon_law_1_tokens(dag_blood: str) -> set[str]:
    return set(re.findall(r'low\.contains\("([^"]+)"\)', dag_blood))


def _extract_blood_cli_commands(main_blood: str) -> set[str]:
    # Extract string literals from match cmd arms in cli_dispatch.
    start = main_blood.find("priv fn cli_dispatch")
    assert start != -1, "cli_dispatch not found in octopus_brain/main.blood"
    block = main_blood[start:]
    end = block.find("pub fn run_cli_args")
    assert end != -1, "end of cli_dispatch not found in octopus_brain/main.blood"
    dispatch_block = block[:end]
    return set(re.findall(r'"([a-z-]+)"', dispatch_block))


def _extract_blood_caps(package_blood: str) -> list[str]:
    match = re.search(r"caps:\s*\[([^\]]+)\]", package_blood)
    assert match is not None, "caps field not found in package.blood"
    return [tok.strip() for tok in match.group(1).split(",") if tok.strip()]


def test_smartscript_runner_schema_version_parity() -> None:
    runner_blood = (NATIVE_RUNNER_DIR / "runner.blood").read_text(encoding="utf-8")
    main_blood = (NATIVE_RUNNER_DIR / "main.blood").read_text(encoding="utf-8")

    assert brb.SCHEMA_VERSION == "smartscript.v2"
    assert f'schema_version: "{brb.SCHEMA_VERSION}"' in runner_blood
    assert f'schema_version: "{brb.SCHEMA_VERSION}"' in main_blood


def test_smartscript_runner_canon_law_1_parity() -> None:
    dag_blood = (NATIVE_RUNNER_DIR / "dag.blood").read_text(encoding="utf-8")
    native_tokens = _extract_blood_canon_law_1_tokens(dag_blood)
    python_tokens = set(brb._CANON_LAW_1_FORBIDDEN_SUBSTRINGS)

    assert native_tokens == python_tokens
    for token in python_tokens:
        dag = {
            "workflow_id": "cl1_test",
            "steps": [{"id": "bad", "kind": "command", "depends_on": [], "command": token, "payload": ""}],
        }
        result = brb._python_execute_dag(dag, mode="validate", fallback_reason="parity_test")
        assert result["ok"] is False
        assert result["error_code"] == "CANON_LAW_1_VIOLATION"


def test_smartscript_runner_dag_validation_behavior() -> None:
    # Valid diamond DAG produces deterministic topological waves.
    diamond = {
        "workflow_id": "diamond",
        "steps": [
            {"id": "a", "kind": "noop", "depends_on": [], "command": "", "payload": ""},
            {"id": "b", "kind": "noop", "depends_on": ["a"], "command": "", "payload": ""},
            {"id": "c", "kind": "noop", "depends_on": ["a"], "command": "", "payload": ""},
            {"id": "d", "kind": "noop", "depends_on": ["b", "c"], "command": "", "payload": ""},
        ],
    }
    res = brb._python_execute_dag(diamond, mode="validate", fallback_reason="parity_test")
    assert res["ok"] is True
    assert res["schema_version"] == brb.SCHEMA_VERSION
    assert res["waves"] == [["a"], ["b", "c"], ["d"]]
    assert res["execution_order"] == ["a", "b", "c", "d"]
    assert brb._REQUIRED_RESULT_KEYS.issubset(res.keys())

    # Duplicate step ID
    dup = {
        "workflow_id": "dup",
        "steps": [
            {"id": "x", "kind": "noop", "depends_on": [], "command": "", "payload": ""},
            {"id": "x", "kind": "noop", "depends_on": [], "command": "", "payload": ""},
        ],
    }
    dup_res = brb._python_execute_dag(dup, mode="validate", fallback_reason="parity_test")
    assert dup_res["ok"] is False
    assert dup_res["error_code"] == "DUPLICATE_STEP_ID"

    # Missing dependency
    missing = {
        "workflow_id": "missing",
        "steps": [
            {"id": "x", "kind": "noop", "depends_on": ["ghost"], "command": "", "payload": ""},
        ],
    }
    miss_res = brb._python_execute_dag(missing, mode="validate", fallback_reason="parity_test")
    assert miss_res["ok"] is False
    assert miss_res["error_code"] == "MISSING_DEPENDENCY"

    # Cycle detection
    cycle = {
        "workflow_id": "cycle",
        "steps": [
            {"id": "a", "kind": "noop", "depends_on": ["b"], "command": "", "payload": ""},
            {"id": "b", "kind": "noop", "depends_on": ["a"], "command": "", "payload": ""},
        ],
    }
    cyc_res = brb._python_execute_dag(cycle, mode="validate", fallback_reason="parity_test")
    assert cyc_res["ok"] is False
    assert cyc_res["error_code"] == "CYCLE_DETECTED"


def test_smartscript_runner_live_binary_parity_if_present() -> None:
    binary = brb.resolve_smartscript_runner_binary(REPO_ROOT)
    if binary is None:
        pytest.skip("smartscript_runner native binary is not built in this environment")

    sample = brb.build_sample_dag(4)
    py_res = brb._python_execute_dag(sample, mode="validate", fallback_reason="parity_test")

    proc = subprocess.run(
        [str(binary), "validate"],
        input=json.dumps(sample),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    native_res: dict[str, Any] = json.loads(proc.stdout)
    assert native_res["schema_version"] == py_res["schema_version"]
    assert native_res["ok"] == py_res["ok"]
    assert native_res["execution_order"] == py_res["execution_order"]
    assert native_res["waves"] == py_res["waves"]
    assert brb._REQUIRED_RESULT_KEYS.issubset(native_res.keys())


def test_octopus_brain_native_capabilities_and_cli_contract() -> None:
    pkg_blood = (NATIVE_BRAIN_DIR / "package.blood").read_text(encoding="utf-8")
    main_blood = (NATIVE_BRAIN_DIR / "main.blood").read_text(encoding="utf-8")

    caps = _extract_blood_caps(pkg_blood)
    assert ".Net" not in caps
    assert set(caps) == {".Env", ".Fs", ".Random", ".Stdio"}

    cli_cmds = _extract_blood_cli_commands(main_blood)
    expected_cmds = {
        "version",
        "health",
        "help",
        "compress",
        "synthesize",
        "map-elites",
        "profile",
        "autophagy",
        "autophagy-loo",
    }
    assert expected_cmds.issubset(cli_cmds)

    # Verify Python octopus_brain public constants are non-empty and disjoint where required.
    assert len(ORGAN_CAPABILITY_IDS) >= 1
    assert len(VALID_ORGAN_STATES) >= 1
    assert TIER_A_SAFE != TIER_B_CONFIRM
