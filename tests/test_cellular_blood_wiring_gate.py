from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_organ_wiring.py"


def _write_minimal_repo(tmp_path: Path) -> None:
    (tmp_path / "fractalpus").mkdir(parents=True, exist_ok=True)
    (tmp_path / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "fractalpus" / "cli.py").write_text(
        "def main() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    (tmp_path / "fractalpus-native").mkdir(parents=True, exist_ok=True)
    (tmp_path / "fractalpus-native" / "workspace.blood").write_text(
        'Workspace {\n    members: ["cli"]\n}\n',
        encoding="utf-8",
    )
    (tmp_path / "fractalpus-native" / "cli").mkdir(parents=True, exist_ok=True)
    (tmp_path / "fractalpus-native" / "cli" / "package.blood").write_text(
        'Package {\n    name: "fractalpus_cli"\n    version: "0.1.0"\n}\n',
        encoding="utf-8",
    )
    (tmp_path / "fractalpus-native" / "cli" / "main.blood").write_text(
        "fn main() -> i32 { 0 }\n",
        encoding="utf-8",
    )


def _add_blood_crate(tmp_path: Path, rel_dir: str, crate_name: str) -> None:
    crate_dir = tmp_path / "fractalpus-native" / rel_dir
    crate_dir.mkdir(parents=True, exist_ok=True)
    (crate_dir / "package.blood").write_text(
        f'Package {{\n    name: "{crate_name}"\n    version: "0.1.0"\n}}\n',
        encoding="utf-8",
    )
    (crate_dir / "lib.blood").write_text(
        "pub fn run_cell() -> i32 { 42 }\n",
        encoding="utf-8",
    )


def _run_wiring_check(repo_root: Path) -> tuple[int, dict]:
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(repo_root),
            "--full-audit",
            "--strict",
            "--no-ledger",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    payload = json.loads(proc.stdout)
    return proc.returncode, payload


def test_cellular_python_wired_blood_crate_passes_gate(tmp_path: Path) -> None:
    _write_minimal_repo(tmp_path)
    _add_blood_crate(tmp_path, "my_cellular_s0", "my_cellular_s0")

    # Wire the drop-in Blood crate via a live Python module imported by fractalpus/cli.py
    (tmp_path / "fractalpus" / "cellular_bridge.py").write_text(
        'CRATE = "my_cellular_s0"\n\ndef invoke_cell() -> str:\n    return CRATE\n',
        encoding="utf-8",
    )
    (tmp_path / "fractalpus" / "cli.py").write_text(
        "from fractalpus.cellular_bridge import invoke_cell\n\n"
        "def main() -> int:\n"
        "    return 0 if invoke_cell() else 1\n",
        encoding="utf-8",
    )

    rc, payload = _run_wiring_check(tmp_path)
    assert rc == 0, payload
    unwired_blood = [
        f
        for f in payload["findings"]
        if f["rule"] == "unwired_blood_crate" and "my_cellular_s0" in f["file"]
    ]
    assert unwired_blood == []
    crate_entries = [
        o
        for o in payload["organs"]
        if o["layer"] == "blood_native" and "my_cellular_s0" in o["file"]
    ]
    assert len(crate_entries) == 1
    assert crate_entries[0]["wired"] is True
    assert crate_entries[0]["consumed"] is True
    assert crate_entries[0]["cellular_python_wired"] is True


def test_orphan_blood_crate_still_fails_unwired_blood_crate(tmp_path: Path) -> None:
    _write_minimal_repo(tmp_path)
    _add_blood_crate(tmp_path, "orphan_s0", "orphan_s0")

    rc, payload = _run_wiring_check(tmp_path)
    assert rc != 0
    unwired_blood = [
        f
        for f in payload["findings"]
        if f["rule"] == "unwired_blood_crate" and "orphan_s0" in f["file"]
    ]
    assert len(unwired_blood) == 1


def test_test_only_referenced_blood_crate_still_fails_unwired_blood_crate(
    tmp_path: Path,
) -> None:
    _write_minimal_repo(tmp_path)
    _add_blood_crate(tmp_path, "test_only_s0", "test_only_s0")
    (tmp_path / "tests").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tests" / "test_only_s0_ref.py").write_text(
        'TARGET = "test_only_s0"\n',
        encoding="utf-8",
    )

    rc, payload = _run_wiring_check(tmp_path)
    assert rc != 0
    unwired_blood = [
        f
        for f in payload["findings"]
        if f["rule"] == "unwired_blood_crate" and "test_only_s0" in f["file"]
    ]
    assert len(unwired_blood) == 1
