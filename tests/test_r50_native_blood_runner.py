"""Behavioral tests with real files, the public CLI and the pinned compiler when installed."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from fractalpus.native_blood_runner import (
    audit_crate,
    discover_crates,
    resolve_blood_binary,
    run_blood_bench,
)

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "fractalpus-native"


def _source(root: Path, name: str, text: str) -> Path:
    path = root / "fractalpus-native" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("BLOOD_BIN", raising=False)
    monkeypatch.delenv("FRACTALPUS_BLOOD_BIN", raising=False)
    monkeypatch.delenv("FRACTALPUS_BLOOD_DB_ROOT", raising=False)
    monkeypatch.setenv("FRACTALPUS_OPS_ROOT", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    return tmp_path


def test_discovers_and_audits_all_real_sibling_packages():
    expected = {
        path
        for path in NATIVE.iterdir()
        if path.is_dir()
        and not (path / "bootstrap_blood.py").exists()
        and ((path / "blood.toml").is_file() or list(path.rglob("*.blood")))
    }
    assert expected
    assert discover_crates(ROOT) == sorted(expected)
    for crate in expected:
        audit = audit_crate(crate)
        assert audit["files_scanned"] == len(list(crate.rglob("*.blood")))
        assert not audit["unsafe_violations"], (crate, audit)


def test_discovery_picks_up_new_sources_manifests_and_entry_points(tmp_path):
    assert discover_crates(tmp_path) == []
    _source(tmp_path, "new_library/src/types.blood", "namespace types")
    _source(tmp_path, "new_app/main.blood", "namespace app")
    _source(tmp_path, "third/blood.toml", "")
    _source(tmp_path, "third/sub/package.blood", "")
    _source(tmp_path, "notes/readme.md", "")
    assert [p.name for p in discover_crates(tmp_path)] == ["new_app", "new_library", "third"]
    _source(tmp_path, "fourth/lib.blood", "")
    assert discover_crates(tmp_path)[0].name == "fourth"


def test_audit_counts_code_and_blocks_injected_nested_unsafe(offline):
    main = _source(
        offline,
        "sample/main.blood",
        (
            "// std.Unsafe and std.SecureMap\n"
            'let doc = "https://host/std.Unsafe" // std.SecureMap\n'
            "let m = std.SecureMap.new() let n = std.SecureMap.new()\n"
        ),
    )
    _source(offline, "sample/neg_compile_test/package.blood", "Package {}")
    _source(offline, "sample/neg_compile_test/main.blood", "provide { std.Unsafe } {}")
    audit = audit_crate(main.parent)
    assert audit["secure_map_hits"] == 2
    assert audit["unsafe_violations"] == []
    assert audit["negative_fixture_hits"] == [{"file": "neg_compile_test/main.blood", "line": 1}]
    _source(offline, "sample/lib/bad.blood", '// comment\nlet url = "https://a"; std.Unsafe.ptr()')
    result = run_blood_bench(offline, verify=True, record_ledger=True)
    assert result["status"] == "failed" and not result["ok"]
    (row,) = result["crates"]
    assert row["audit"]["unsafe_violations"] == [{"file": "lib/bad.blood", "line": 2}]
    assert row["status"] == "unsafe" and not row["steps"]
    assert [e["state"] for e in _ledger(offline)] == [
        "available",
        "enabled",
        "invoked",
        "terminal_run",
    ]


def _ledger(root: Path) -> list[dict]:
    path = root / ".ops" / "capability_ledger.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_public_cli_static_verification_and_real_ledger(offline):
    _source(offline, "probe/lib.blood", "namespace probe")
    cli = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus",
            "blood-bench",
            "--verify",
            "--record-ledger",
            "--json",
            "--repo-root",
            str(offline),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert cli.returncode == 0, (cli.stdout, cli.stderr)
    report = json.loads(cli.stdout)
    assert report["status"] == "blood_unavailable"
    assert report["blood_bin"] is report["python_cli_startup"] is None
    (row,) = report["crates"]
    assert row["steps"] == {}
    assert row["db"] == str(offline / ".ops" / "blood_db" / "probe")
    events = _ledger(offline)
    assert [e["state"] for e in events] == ["available", "enabled", "invoked", "effective"]
    assert len({e["event_id"] for e in events}) == len(events)
    assert events[0]["execution_id"]
    parent = None
    for event in events:
        assert event["schema_version"] == "1.0"
        assert datetime.fromisoformat(event["timestamp_utc"].replace("Z", "+00:00")).tzinfo
        assert event["execution_id"] == events[0]["execution_id"]
        assert event["parent_event_id"] == parent
        assert event["provenance"] == "live_execution"
        assert event["kind"] == "cli" and event["capability_id"] == "blood-bench"
        assert event["detail"]["crate_count"] == 1
        assert event["detail"]["checked_count"] == 0
        assert event["detail"]["scope"] == "static_audit"
        assert event["detail"]["status"] == "blood_unavailable"
        assert event["detail"]["latency_ms"] == report["latency_ms"] > 0
        parent = event["event_id"]
    failed = run_blood_bench(offline, compile=True, record_ledger=True)
    assert not failed["ok"]
    assert _ledger(offline)[: len(events)] == events
    assert _ledger(offline)[-1]["state"] == "terminal_run"


def test_no_crates_and_db_override_precedence(offline, monkeypatch):
    assert run_blood_bench(offline, verify=True)["status"] == "no_crates"
    for name in ("a", "b"):
        _source(offline, f"{name}/main.blood", "")
    monkeypatch.setenv("FRACTALPUS_BLOOD_DB_ROOT", str(offline / "env"))
    for override, expected in [(None, "env"), (offline / "flag", "flag")]:
        report = run_blood_bench(offline, db_root=override)
        assert [Path(r["db"]) for r in report["crates"]] == [
            offline / expected / "a",
            offline / expected / "b",
        ]
    assert not (offline / ".ops").exists()


def test_wrong_toolchain_cannot_pass_as_static_verification(offline, monkeypatch):
    _source(offline, "probe/main.blood", "namespace probe")
    _source(offline, "toolchain/BLOOD_VERSION", "0.0.1")
    monkeypatch.setenv("BLOOD_BIN", sys.executable)
    report = run_blood_bench(offline, verify=True)
    assert not report["ok"] and report["status"] == "failed"
    assert "0.0.1" in report["errors"][0]
    assert report["crates"][0]["steps"] == {}


def _canonical_workspace_crates(workspace_blood: Path) -> set[str]:
    """Derive canonical crate names dynamically from fractalpus-native/workspace.blood."""
    text = workspace_blood.read_text(encoding="utf-8")
    match = re.search(r"members\s*:\s*\[(.*?)\]", text, re.DOTALL)
    assert match is not None, f"members block not found in {workspace_blood}"
    raw_members = set(re.findall(r'"([^"]+)"', match.group(1)))
    canonical: set[str] = set()
    for member in raw_members:
        if member == ".":
            continue
        if "/" in member and member.split("/", 1)[0] in raw_members:
            continue
        canonical.add(member.replace("/", "_"))
    return canonical


def test_workspace_blood_test_deduplication(tmp_path, monkeypatch):
    """When workspace.blood exists, blood test runs once at workspace root and is shared."""
    for name in ("alpha", "beta", "gamma", "standalone"):
        _source(tmp_path, f"{name}/package.blood", f'Package {{ name: "{name}" }}')
        _source(tmp_path, f"{name}/lib.blood", f"namespace {name}")
    ws_file = _source(
        tmp_path,
        "workspace.blood",
        'Workspace { members: [".", "alpha", "beta", "gamma"], toolchain: "0.0.23" }',
    )
    _source(tmp_path, "toolchain/BLOOD_VERSION", "0.0.23")

    log_path = tmp_path / "fake_blood.log"
    script_body = (
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('blood 0.0.23')\n"
        "    sys.exit(0)\n"
        "with open(os.environ['FAKE_BLOOD_LOG'], 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd()}) + '\\n')\n"
        "print('ok')\n"
    )
    if os.name == "nt":
        script_py = tmp_path / "fake_blood.py"
        script_py.write_text(script_body, encoding="utf-8")
        fake_blood = tmp_path / "fake_blood.cmd"
        fake_blood.write_text(f'@echo off\r\n"{sys.executable}" "{script_py}" %*\r\n', encoding="utf-8", newline="")
    else:
        fake_blood = tmp_path / "fake_blood"
        fake_blood.write_text(script_body, encoding="utf-8")
        fake_blood.chmod(0o755)
    resolved_fake_blood = fake_blood.resolve()

    def _read_calls() -> list[tuple[list[str], Path]]:
        if not log_path.exists():
            return []
        entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line]
        return [(entry["argv"], Path(entry["cwd"]).resolve()) for entry in entries]

    monkeypatch.delenv("FRACTALPUS_BLOOD_BIN", raising=False)
    monkeypatch.setenv("FRACTALPUS_OPS_ROOT", str(tmp_path))
    monkeypatch.setenv("BLOOD_BIN", str(fake_blood))
    monkeypatch.setenv("FAKE_BLOOD_LOG", str(log_path))

    db = (tmp_path / "db").resolve()
    report = run_blood_bench(tmp_path, verify=True, db_root=db, prune_cache=True)
    assert report["status"] == "ok"
    test_calls = [(argv, cwd) for argv, cwd in _read_calls() if argv and argv[-1] == "test"]
    # 1 shared workspace test (for alpha/beta/gamma) + 1 independent test (for non-member standalone)
    assert len(test_calls) == 2
    assert test_calls[0][0] == ["--db", str(db / "_workspace"), "test"]
    assert test_calls[0][1] == (tmp_path / "fractalpus-native").resolve()
    assert test_calls[1][0] == ["--db", str(db / "standalone"), "test"]
    assert test_calls[1][1] == (tmp_path / "fractalpus-native" / "standalone").resolve()
    for row in report["crates"]:
        test_step = row["steps"]["test"]
        assert Path(test_step["argv"][0]).resolve() == resolved_fake_blood
        if row["name"] == "standalone":
            assert "workspace_shared" not in test_step
            assert test_step["argv"][1:] == ["--db", str(db / "standalone"), "test"]
        else:
            assert test_step["workspace_shared"] is True
            assert test_step["argv"][1:] == ["--db", str(db / "_workspace"), "test"]
        check_step = row["steps"]["check"]
        assert Path(check_step["argv"][0]).resolve() == resolved_fake_blood
        assert check_step["argv"][1:] == ["--db", str(db / row["name"]), "check"]

    # Without workspace.blood, blood test runs per crate without workspace_shared.
    ws_file.unlink()
    log_path.write_text("", encoding="utf-8")
    report_no_ws = run_blood_bench(tmp_path, verify=True, db_root=db)
    assert report_no_ws["status"] == "ok"
    test_calls_no_ws = [(argv, cwd) for argv, cwd in _read_calls() if argv and argv[-1] == "test"]
    assert len(test_calls_no_ws) == 4
    for row in report_no_ws["crates"]:
        test_step = row["steps"]["test"]
        assert "workspace_shared" not in test_step
        assert Path(test_step["argv"][0]).resolve() == resolved_fake_blood
        assert test_step["argv"][1:] == ["--db", str(db / row["name"]), "test"]


def test_live_check_build_and_startup(tmp_path, monkeypatch):
    blood = resolve_blood_binary(ROOT)
    if blood is None:
        pytest.skip("Blood compiler unavailable")
    monkeypatch.setenv("BLOOD_BIN", str(blood))
    expected_crates = discover_crates(ROOT)
    assert expected_crates
    assert "cli" in [p.name for p in expected_crates]
    native = tmp_path / "fractalpus-native"
    shutil.copytree(
        NATIVE,
        native,
        ignore=shutil.ignore_patterns(".blood-db", "__pycache__", "target"),
    )
    db = tmp_path / "db"
    report = run_blood_bench(
        tmp_path, compile=True, verify=True, db_root=db, record_ledger=True, prune_cache=True
    )
    assert report["status"] == "ok", report
    assert report["crate_count"] == len(expected_crates)
    assert [r["name"] for r in report["crates"]] == [p.name for p in expected_crates]
    assert report["python_cli_startup"]["latency_ms"] > 0
    step_commands = (
        ("check", ["check"]),
        ("test", ["test"]),
        ("prune", ["cache", "prune"]),
    )
    for row in report["crates"]:
        cache = db / row["name"]
        assert cache.is_dir()
        for step, _command in step_commands:
            receipt = row["steps"][step]
            assert receipt["returncode"] == 0 and receipt["latency_ms"] > 0, (
                row["name"],
                step,
                receipt,
            )
        subpackages = row.get("subpackages")
        if subpackages:
            for sub_name, sub_row in subpackages.items():
                sub_cache = cache / sub_name
                assert Path(sub_row["db"]) == sub_cache
                assert sub_cache.is_dir()
                for step, command in step_commands:
                    sub_receipt = sub_row["steps"][step]
                    if step == "test" and sub_receipt.get("workspace_shared"):
                        assert sub_receipt["argv"] == [
                            str(blood),
                            "--db",
                            str(db / "_workspace"),
                            "test",
                        ]
                        assert sub_receipt["workspace_shared"] is True
                    else:
                        assert sub_receipt["argv"] == [str(blood), "--db", str(sub_cache), *command]
                    assert sub_receipt["returncode"] == 0 and sub_receipt["latency_ms"] > 0, (
                        row["name"],
                        sub_name,
                        step,
                        sub_receipt,
                    )
        else:
            for step, command in step_commands:
                receipt = row["steps"][step]
                if step == "test" and receipt.get("workspace_shared"):
                    assert receipt["argv"] == [
                        str(blood),
                        "--db",
                        str(db / "_workspace"),
                        "test",
                    ]
                    assert receipt["workspace_shared"] is True
                else:
                    assert receipt["argv"] == [str(blood), "--db", str(cache), *command]
    cli_row = next(r for r in report["crates"] if r["name"] == "cli")
    artifact = tmp_path / ".ops" / "native_bin" / ("cli.exe" if os.name == "nt" else "cli")
    assert Path(cli_row["steps"]["build"]["artifact"]) == artifact
    assert artifact.stat().st_size > 0
    assert cli_row["steps"]["execute"]["returncode"] == 0
    assert cli_row["steps"]["execute"]["latency_ms"] > 0
    assert cli_row["steps"]["execute"]["fraction_of_python_startup"] > 0
    self_test = cli_row["steps"]["self_test"]
    assert self_test["returncode"] == 0 and self_test["ok"] is True
    parsed = json.loads(self_test["stdout"])
    assert parsed["ok"] is True
    expected_canonical_crates = _canonical_workspace_crates(NATIVE / "workspace.blood")
    assert len(expected_canonical_crates) >= 19
    assert parsed["passed"] == parsed["total"] == len(expected_canonical_crates)
    assert isinstance(parsed["crates"], list) and len(parsed["crates"]) == len(
        expected_canonical_crates
    )
    assert set(parsed["crates"]) == expected_canonical_crates
    event = _ledger(tmp_path)[-1]
    assert event["state"] == "effective"
    assert event["detail"]["scope"] == "native"
    assert event["detail"]["checked_count"] == event["detail"]["crate_count"] == len(expected_crates)
