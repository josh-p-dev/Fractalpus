from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.native_executor_bridge import (
    FALLBACK_BACKEND,
    NATIVE_BACKEND,
    SCHEMA_VERSION,
    execute_smartscript_v2_dag,
    execute_smartscript_v2_python_reference,
    verify_dag_differential_parity,
)

WORKTREE_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = WORKTREE_ROOT / "native" / "smartscripts_runtime"
ISOLATED_BLOOD_DB = WORKTREE_ROOT / ".blood_db"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _locate_blood_cli() -> Path | None:
    on_path = shutil.which("blood")
    if on_path:
        return Path(on_path)

    candidates: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(
            Path(local_app_data) / "Programs" / "Blood" / "bin" / "blood.exe"
        )
    home = Path.home()
    candidates.extend(
        [
            home / ".blood" / "bin" / "blood",
            home / ".blood" / "bin" / "blood.exe",
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _locate_release_binary() -> Path | None:
    for base in (RUNTIME_DIR / "target" / "release", RUNTIME_DIR):
        for name in ("smartscripts_runtime.exe", "smartscripts_runtime"):
            candidate = base / name
            if candidate.is_file():
                return candidate
    return None


@pytest.fixture(scope="module")
def native_runtime_bin() -> Path:
    blood_cli = _locate_blood_cli()
    binary = _locate_release_binary()
    if binary is None:
        if blood_cli is None:
            pytest.skip("Blood CLI not found and native release binary is absent")
        if not RUNTIME_DIR.is_dir():
            pytest.skip(f"Blood runtime crate not found at {RUNTIME_DIR}")
        subprocess.run(
            [str(blood_cli), "--db", str(ISOLATED_BLOOD_DB), "build", "--release"],
            cwd=RUNTIME_DIR,
            check=True,
            capture_output=True,
            text=True,
        )
        binary = _locate_release_binary()
        if binary is None:
            pytest.fail("blood build --release succeeded but release binary not found")

    try:
        yield binary
    finally:
        if blood_cli is not None and ISOLATED_BLOOD_DB.exists():
            subprocess.run(
                [str(blood_cli), "--db", str(ISOLATED_BLOOD_DB), "cache", "prune"],
                cwd=WORKTREE_ROOT,
                check=False,
                capture_output=True,
                text=True,
            )


def _diamond_workflow() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "diamond-parity-test",
        "input_schema": [
            {
                "name": "target",
                "param_type": "str",
                "required": True,
                "default": "",
                "allowed_values": [],
            },
            {
                "name": "count",
                "param_type": "int",
                "required": False,
                "default": "3",
                "allowed_values": [],
            },
            {
                "name": "ratio",
                "param_type": "float",
                "required": False,
                "default": "1.5",
                "allowed_values": [],
            },
            {
                "name": "enabled",
                "param_type": "bool",
                "required": False,
                "default": "true",
                "allowed_values": [],
            },
            {
                "name": "out_path",
                "param_type": "path",
                "required": False,
                "default": "reports/out.txt",
                "allowed_values": [],
            },
            {
                "name": "meta",
                "param_type": "json",
                "required": False,
                "default": '{"ok":true}',
                "allowed_values": [],
            },
            {
                "name": "tags",
                "param_type": "list",
                "required": False,
                "default": "alpha,beta",
                "allowed_values": [],
            },
        ],
        "steps": [
            {
                "id": "root",
                "kind": "pure_transform",
                "depends_on": [],
                "template": "init:${target}:{{count}}",
                "argv": [],
                "path": "",
            },
            {
                "id": "left",
                "kind": "pure_transform",
                "depends_on": ["root"],
                "template": "L[${steps.root.output},ratio={{ratio}}]",
                "argv": [],
                "path": "",
            },
            {
                "id": "right",
                "kind": "pure_transform",
                "depends_on": ["root"],
                "template": "R[{{steps.root.output}},enabled=${enabled},tags=${tags}]",
                "argv": [],
                "path": "",
            },
            {
                "id": "join",
                "kind": "pure_transform",
                "depends_on": ["left", "right"],
                "template": (
                    "${steps.left.output} + {{steps.right.output}} to ${out_path}"
                ),
                "argv": [],
                "path": "",
            },
        ],
    }


def _assert_honest_native_receipt(result: dict[str, Any]) -> None:
    assert result["schema_version"] == SCHEMA_VERSION
    assert result["used_native"] is True
    assert result["backend"] == NATIVE_BACKEND
    assert result["fallback_reason"] is None
    assert isinstance(result["binary_sha256"], str)
    assert HEX64_RE.match(result["binary_sha256"])
    assert isinstance(result["native_elapsed_ms"], (int, float))
    assert result["native_elapsed_ms"] >= 0.0


def _assert_parity_fields_equal(native: dict[str, Any], ref: dict[str, Any]) -> None:
    for key in (
        "schema_version",
        "ok",
        "workflow_id",
        "dry_run",
        "error_code",
        "execution_order",
        "coerced_inputs",
        "steps",
    ):
        assert native[key] == ref[key], f"Mismatch on field {key!r}"


def test_diamond_dag_differential_parity(native_runtime_bin: Path) -> None:
    workflow = _diamond_workflow()
    inputs = {"target": "world"}

    native = execute_smartscript_v2_dag(
        workflow,
        inputs,
        dry_run=True,
        prefer_native=True,
        native_bin=native_runtime_bin,
    )
    ref = execute_smartscript_v2_python_reference(workflow, inputs, dry_run=True)

    _assert_honest_native_receipt(native)
    assert native["ok"] is True
    assert native["execution_order"] == ["root", "left", "right", "join"]
    _assert_parity_fields_equal(native, ref)

    parity = verify_dag_differential_parity(
        workflow, inputs, dry_run=True, native_bin=native_runtime_bin
    )
    assert parity["parity_ok"] is True


def test_variable_binding_both_syntaxes(native_runtime_bin: Path) -> None:
    workflow = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "binding-syntax-test",
        "input_schema": [
            {
                "name": "name",
                "param_type": "str",
                "required": True,
                "default": "",
                "allowed_values": [],
            },
            {
                "name": "role",
                "param_type": "str",
                "required": True,
                "default": "",
                "allowed_values": ["lead", "worker"],
            },
        ],
        "steps": [
            {
                "id": "a",
                "kind": "pure_transform",
                "depends_on": [],
                "template": "${name}={{role}}",
                "argv": [],
                "path": "",
            },
            {
                "id": "b",
                "kind": "pure_transform",
                "depends_on": ["a"],
                "template": "1:${steps.a.output} 2:{{steps.a.output}}",
                "argv": [],
                "path": "",
            },
        ],
    }
    inputs = {"name": "ada", "role": "lead"}
    native = execute_smartscript_v2_dag(
        workflow, inputs, dry_run=True, native_bin=native_runtime_bin
    )
    ref = execute_smartscript_v2_python_reference(workflow, inputs, dry_run=True)

    _assert_honest_native_receipt(native)
    assert native["ok"] is True
    assert native["steps"][1]["output"] == "1:ada=lead 2:ada=lead"
    _assert_parity_fields_equal(native, ref)


@pytest.mark.parametrize(
    ("inputs", "schema_override"),
    [
        # Missing required input
        ({}, None),
        # Unknown input key
        ({"target": "world", "extra_unknown": "x"}, None),
        # Invalid int
        ({"target": "world", "count": "not_an_int"}, None),
        # Invalid float
        ({"target": "world", "ratio": "not_a_float"}, None),
        # Invalid bool
        ({"target": "world", "enabled": "maybe"}, None),
        # Disallowed value
        (
            {"target": "world"},
            [
                {
                    "name": "target",
                    "param_type": "str",
                    "required": True,
                    "default": "",
                    "allowed_values": ["alpha", "beta"],
                }
            ],
        ),
    ],
)
def test_invalid_inputs_rejected_with_parity(
    native_runtime_bin: Path,
    inputs: dict[str, Any],
    schema_override: list[dict[str, Any]] | None,
) -> None:
    workflow = _diamond_workflow()
    if schema_override is not None:
        workflow["input_schema"] = schema_override

    native = execute_smartscript_v2_dag(
        workflow, inputs, dry_run=True, native_bin=native_runtime_bin
    )
    ref = execute_smartscript_v2_python_reference(workflow, inputs, dry_run=True)

    _assert_honest_native_receipt(native)
    assert native["ok"] is False
    assert native["error_code"] == "INVALID_INPUT"
    assert ref["ok"] is False
    assert ref["error_code"] == "INVALID_INPUT"


def test_cycle_rejected_with_parity(native_runtime_bin: Path) -> None:
    workflow = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "cycle-test",
        "input_schema": [],
        "steps": [
            {
                "id": "a",
                "kind": "pure_transform",
                "depends_on": ["b"],
                "template": "a",
                "argv": [],
                "path": "",
            },
            {
                "id": "b",
                "kind": "pure_transform",
                "depends_on": ["a"],
                "template": "b",
                "argv": [],
                "path": "",
            },
        ],
    }
    native = execute_smartscript_v2_dag(
        workflow, {}, dry_run=True, native_bin=native_runtime_bin
    )
    ref = execute_smartscript_v2_python_reference(workflow, {}, dry_run=True)

    _assert_honest_native_receipt(native)
    assert native["ok"] is False
    assert native["error_code"] == "CYCLE_DETECTED"
    assert ref["ok"] is False
    assert ref["error_code"] == "CYCLE_DETECTED"


def test_missing_dependency_rejected_with_parity(native_runtime_bin: Path) -> None:
    workflow = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "missing-dep-test",
        "input_schema": [],
        "steps": [
            {
                "id": "a",
                "kind": "pure_transform",
                "depends_on": ["does_not_exist"],
                "template": "a",
                "argv": [],
                "path": "",
            },
        ],
    }
    native = execute_smartscript_v2_dag(
        workflow, {}, dry_run=True, native_bin=native_runtime_bin
    )
    ref = execute_smartscript_v2_python_reference(workflow, {}, dry_run=True)

    _assert_honest_native_receipt(native)
    assert native["ok"] is False
    assert native["error_code"] == "MISSING_DEPENDENCY"
    assert ref["ok"] is False
    assert ref["error_code"] == "MISSING_DEPENDENCY"


@pytest.mark.parametrize(
    ("step_override"),
    [
        {"argv": ["echo", "hi && whoami"], "path": ""},
        {"argv": ["echo", "hi; id"], "path": ""},
        {"argv": ["bash", "-c", "echo hi"], "path": ""},
        {"argv": ["powershell.exe", "-Command", "Get-Date"], "path": ""},
        {"argv": [], "path": "../secret"},
        {"argv": [], "path": "config/.env"},
        {"argv": [], "path": "keys/id_rsa"},
    ],
)
def test_bucket_a_safety_blocked_with_parity(
    native_runtime_bin: Path, step_override: dict[str, Any]
) -> None:
    workflow = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "bucket-a-test",
        "input_schema": [],
        "steps": [
            {
                "id": "bad_step",
                "kind": "command",
                "depends_on": [],
                "template": "",
                "argv": step_override["argv"],
                "path": step_override["path"],
            }
        ],
    }
    native = execute_smartscript_v2_dag(
        workflow, {}, dry_run=True, native_bin=native_runtime_bin
    )
    ref = execute_smartscript_v2_python_reference(workflow, {}, dry_run=True)

    _assert_honest_native_receipt(native)
    assert native["ok"] is False
    assert native["error_code"] == "BUCKET_A_BLOCKED"
    assert ref["ok"] is False
    assert ref["error_code"] == "BUCKET_A_BLOCKED"


def test_native_dispatch_p95_latency_under_5ms(native_runtime_bin: Path) -> None:
    workflow = _diamond_workflow()
    inputs = {"target": "bench"}
    samples: list[float] = []

    for _ in range(20):
        res = execute_smartscript_v2_dag(
            workflow,
            inputs,
            dry_run=True,
            prefer_native=True,
            native_bin=native_runtime_bin,
        )
        _assert_honest_native_receipt(res)
        assert res["ok"] is True
        samples.append(float(res["native_elapsed_ms"]))

    samples.sort()
    p95_index = max(0, math.ceil(0.95 * len(samples)) - 1)
    p95_ms = samples[p95_index]
    assert p95_ms < 5.0, f"Expected p95 native_elapsed_ms < 5.0, got {p95_ms:.4f}"


def test_fallback_when_prefer_native_false() -> None:
    workflow = _diamond_workflow()
    inputs = {"target": "fallback"}
    res = execute_smartscript_v2_dag(
        workflow, inputs, dry_run=True, prefer_native=False
    )
    ref = execute_smartscript_v2_python_reference(workflow, inputs, dry_run=True)

    assert res["used_native"] is False
    assert res["backend"] == FALLBACK_BACKEND
    assert res["native_elapsed_ms"] is None
    _assert_parity_fields_equal(res, ref)


def test_fallback_when_native_bin_missing(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist_smartscripts_runtime.exe"
    workflow = _diamond_workflow()
    inputs = {"target": "missing"}
    res = execute_smartscript_v2_dag(
        workflow,
        inputs,
        dry_run=True,
        prefer_native=True,
        native_bin=missing,
    )
    ref = execute_smartscript_v2_python_reference(workflow, inputs, dry_run=True)

    assert res["used_native"] is False
    assert res["backend"] == FALLBACK_BACKEND
    assert res["fallback_reason"] == "native_binary_unavailable"
    assert res["native_elapsed_ms"] is None
    _assert_parity_fields_equal(res, ref)


def test_fallback_when_native_bin_corrupt(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt_smartscripts_runtime.exe"
    corrupt.write_bytes(b"not-a-valid-executable-payload")
    workflow = _diamond_workflow()
    inputs = {"target": "corrupt"}
    res = execute_smartscript_v2_dag(
        workflow,
        inputs,
        dry_run=True,
        prefer_native=True,
        native_bin=corrupt,
    )
    ref = execute_smartscript_v2_python_reference(workflow, inputs, dry_run=True)

    assert res["used_native"] is False
    assert res["backend"] == FALLBACK_BACKEND
    assert isinstance(res["fallback_reason"], str) and res["fallback_reason"]
    assert res["native_elapsed_ms"] is None
    _assert_parity_fields_equal(res, ref)
