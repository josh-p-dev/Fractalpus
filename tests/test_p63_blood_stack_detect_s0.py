"""Tests for P63-1 Pure-Blood S0 stack detection bridge and Python fallback."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.stack_profiler.adapters import (
    BLOOD_S0_POLYGLOT_STACK_IDS,
    detect_registered_stacks,
    resolve_stack_detect_s0_binary,
    run_blood_stack_detect_s0,
)
from fractalpus.stack_profiler.detector import build_repo_snapshot, profile_repo


def _write_file(root: Path, rel_path: str, content: str = "") -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _make_polyglot_repo(tmp_path: Path) -> Path:
    _write_file(
        tmp_path,
        "pyproject.toml",
        '[project]\nname = "demo"\n[tool.ruff]\nline-length = 100\n[tool.mypy]\nstrict = true\n',
    )
    _write_file(tmp_path, "app/main.py", "def run() -> int:\n    return 1\n")
    _write_file(
        tmp_path,
        "package.json",
        json.dumps(
            {
                "name": "demo-web",
                "devDependencies": {"typescript": "^5.5.0"},
                "scripts": {"build": "tsc", "test": "vitest", "lint": "eslint ."},
            }
        ),
    )
    _write_file(tmp_path, "tsconfig.json", '{"compilerOptions": {"strict": true}}\n')
    _write_file(tmp_path, "src/index.ts", "export const ok = true;\n")
    _write_file(tmp_path, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\n')
    _write_file(tmp_path, "src/lib.rs", "pub fn ok() -> bool { true }\n")
    _write_file(tmp_path, "go.mod", "module example.com/demo\n\ngo 1.22\n")
    _write_file(tmp_path, "cmd/main.go", "package main\nfunc main() {}\n")
    _write_file(tmp_path, "workspace.blood", 'Workspace { name: "demo" }\n')
    _write_file(tmp_path, "fractalpus-native/demo/src/main.blood", "fn main() {}\n")
    return tmp_path


@pytest.mark.parametrize(
    ("stack_id", "files", "expected_build", "expected_test", "expected_lint"),
    [
        (
            "python",
            {
                "pyproject.toml": '[project]\nname = "py-only"\n[tool.ruff]\n',
                "pkg/mod.py": "x = 1\n",
            },
            "python -m pip install -e .",
            "pytest -q",
            "ruff check .",
        ),
        (
            "rust",
            {
                "Cargo.toml": '[package]\nname = "rs-only"\nversion = "0.1.0"\n',
                "src/main.rs": "fn main() {}\n",
            },
            "cargo build",
            "cargo test",
            "cargo clippy --all-targets",
        ),
        (
            "typescript",
            {
                "package.json": json.dumps(
                    {
                        "name": "ts-only",
                        "devDependencies": {"typescript": "^5.5.0"},
                        "scripts": {"build": "tsc", "test": "vitest", "lint": "eslint ."},
                    }
                ),
                "tsconfig.json": "{}\n",
                "src/app.ts": "export const x = 1;\n",
            },
            "npm run build",
            "npm run test",
            "npm run lint",
        ),
        (
            "go",
            {
                "go.mod": "module example.com/goonly\n\ngo 1.22\n",
                "main.go": "package main\nfunc main() {}\n",
            },
            "go build ./...",
            "go test ./...",
            "go vet ./...",
        ),
        (
            "blood",
            {
                "workspace.blood": 'Workspace { name: "blood-only" }\n',
                "src/main.blood": "fn main() {}\n",
            },
            "blood check",
            "blood test",
            "blood lint",
        ),
    ],
)
def test_single_stack_detection_and_adapter_commands(
    tmp_path: Path,
    stack_id: str,
    files: dict[str, str],
    expected_build: str,
    expected_test: str,
    expected_lint: str,
) -> None:
    for rel_path, content in files.items():
        _write_file(tmp_path, rel_path, content)

    snapshot, _ = build_repo_snapshot(tmp_path)
    receipt: dict[str, object] = {}
    detections = detect_registered_stacks(snapshot, receipt_out=receipt)
    by_id = {det.stack_id: det for det in detections}

    assert stack_id in by_id
    det = by_id[stack_id]
    assert expected_build in det.build_commands
    assert expected_test in det.test_commands
    assert expected_lint in det.lint_commands
    assert det.verify_commands
    assert stack_id in receipt.get("detected_stacks", [])
    assert receipt.get("backend") in {"blood_s0", "python_fallback"}


def test_polyglot_detection_and_python_fallback_parity(tmp_path: Path) -> None:
    repo = _make_polyglot_repo(tmp_path)
    snapshot, _ = build_repo_snapshot(repo)

    py_receipt: dict[str, object] = {}
    py_detections = detect_registered_stacks(
        snapshot,
        receipt_out=py_receipt,
        allow_blood_s0=False,
    )
    py_by_id = {det.stack_id: det for det in py_detections}
    assert BLOOD_S0_POLYGLOT_STACK_IDS.issubset(py_by_id.keys())
    assert py_receipt["backend"] == "python_fallback"
    assert py_receipt["fallback_reason"] == "disabled"
    assert BLOOD_S0_POLYGLOT_STACK_IDS.issubset(set(py_receipt["detected_stacks"]))

    auto_receipt: dict[str, object] = {}
    auto_detections = detect_registered_stacks(
        snapshot,
        receipt_out=auto_receipt,
        allow_blood_s0=True,
    )
    auto_by_id = {det.stack_id: det for det in auto_detections}
    assert BLOOD_S0_POLYGLOT_STACK_IDS.issubset(auto_by_id.keys())

    for sid in BLOOD_S0_POLYGLOT_STACK_IDS:
        assert auto_by_id[sid].stack_id == py_by_id[sid].stack_id
        assert auto_by_id[sid].build_commands == py_by_id[sid].build_commands
        assert auto_by_id[sid].test_commands == py_by_id[sid].test_commands
        assert auto_by_id[sid].lint_commands == py_by_id[sid].lint_commands
        assert auto_by_id[sid].verify_commands == py_by_id[sid].verify_commands

    if resolve_stack_detect_s0_binary(repo) is not None:
        assert auto_receipt["backend"] == "blood_s0"
        assert auto_receipt["fallback_reason"] is None
        assert BLOOD_S0_POLYGLOT_STACK_IDS.issubset(set(auto_receipt["s0_stacks"]))


def test_blood_s0_graceful_fallback_on_missing_or_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_file(tmp_path, "Cargo.toml", '[package]\nname = "fallback-demo"\n')
    snapshot, _ = build_repo_snapshot(tmp_path)

    res_disabled, receipt_disabled = run_blood_stack_detect_s0(
        snapshot,
        allow_blood_s0=False,
    )
    assert res_disabled is None
    assert receipt_disabled["backend"] == "python_fallback"
    assert receipt_disabled["fallback_reason"] == "disabled"

    monkeypatch.setenv("FRACTALPUS_STACK_DETECT_S0_BIN", str(tmp_path / "nonexistent_bin"))
    resolved = resolve_stack_detect_s0_binary(tmp_path)
    # Non-existent env path must not be returned as a valid binary
    if resolved is not None:
        assert resolved.is_file()


def test_profile_repo_includes_detection_receipt_in_dict_and_overlay(tmp_path: Path) -> None:
    repo = _make_polyglot_repo(tmp_path)
    report = profile_repo(repo, emit_ledger=False)

    assert isinstance(report.detection_receipt, dict)
    assert report.detection_receipt.get("backend") in {"blood_s0", "python_fallback"}
    assert BLOOD_S0_POLYGLOT_STACK_IDS.issubset(
        set(report.detection_receipt.get("detected_stacks", []))
    )

    as_dict = report.to_dict()
    assert "detection_receipt" in as_dict
    assert as_dict["detection_receipt"]["backend"] == report.detection_receipt["backend"]

    overlay = report.to_init_overlay()
    assert "stack_profile" in overlay
    assert "detection_receipt" in overlay["stack_profile"]
    assert (
        overlay["stack_profile"]["detection_receipt"]["detected_stacks"]
        == report.detection_receipt["detected_stacks"]
    )
