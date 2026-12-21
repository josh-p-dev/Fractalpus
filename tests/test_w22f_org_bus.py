"""Unit tests for Wave 22F Field DX deliverables (Deliverables 1, 2, and 3)."""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import sys
import time
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import config_loader  # noqa: E402
import org_bus  # noqa: E402
import org_bus_supervisor  # noqa: E402


# ---------------------------------------------------------------------------
# Deliverable 3: .env regex precision in fractalpus.config.json & config_loader.py
# ---------------------------------------------------------------------------


def test_env_regex_precision_in_config_and_fallback() -> None:
    cfg_path = REPO_ROOT / "fractalpus.config.json"
    cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg_patterns = cfg_data["safety_rails"]["forbidden_path_patterns"]
    fallback_patterns = config_loader._FALLBACK_DEFAULTS["safety_rails"]["forbidden_path_patterns"]

    expected_pattern = r"(?:^|[\\/])\.env(?:\.|$)"
    assert expected_pattern in cfg_patterns
    assert expected_pattern in fallback_patterns
    assert ".env" not in cfg_patterns
    assert ".env" not in fallback_patterns

    regex = re.compile(expected_pattern)

    # Should block actual .env files
    for blocked in (".env", ".env.local", "foo/.env", r"foo\.env.prod", "sub/dir/.env.staging"):
        assert regex.search(blocked), f"Expected {blocked!r} to be blocked"

    # Should NOT false-positive on PowerShell $env:FOO or Python os.environ
    for allowed in (
        "$env:FOO",
        "$env:FRACTALPUS_STATE_DIR",
        "os.environ",
        "os.environ.get('FOO')",
        "src/environment.py",
    ):
        assert not regex.search(allowed), f"Expected {allowed!r} NOT to match"


# ---------------------------------------------------------------------------
# Deliverable 1: Child-writable default DONE.json / output_dir in org_bus.py
# ---------------------------------------------------------------------------


def test_is_parent_brain_scratch_path() -> None:
    assert org_bus._is_parent_brain_scratch_path("C:/Users" + "/x/.gemini/antigravity/brain/cid-1/scratch/DONE.json")
    assert org_bus._is_parent_brain_scratch_path(r"brain\cid-1\scratch\out")
    assert not org_bus._is_parent_brain_scratch_path(".ops/shifts/slot-1/DONE.json")
    assert not org_bus._is_parent_brain_scratch_path("runs/slot-1")


def test_resolve_default_output_dir_never_uses_brain_scratch(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_loader, "resolve_paths", lambda _base: {})
    out = org_bus._resolve_default_output_dir("slot-a", repo_root=tmp_path)
    assert out == (tmp_path / ".ops" / "shifts" / "slot-a").resolve()
    assert not org_bus._is_parent_brain_scratch_path(out)

    # Also test ops_runtime_dir override
    rt_dir = tmp_path / "rt"
    monkeypatch.setattr(config_loader, "resolve_paths", lambda _base: {"ops_runtime_dir": str(rt_dir)})
    out_rt = org_bus._resolve_default_output_dir("slot-b", repo_root=tmp_path)
    assert out_rt == (rt_dir / "runs" / "slot-b").resolve()
    assert not org_bus._is_parent_brain_scratch_path(out_rt)


def test_validate_and_resolve_output_dir_rejects_brain_scratch(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_loader, "resolve_paths", lambda _base: {})
    out_dir, done_sentinel = org_bus._validate_and_resolve_output_dir("", slot="slot-c", repo_root=tmp_path)
    assert out_dir == (tmp_path / ".ops" / "shifts" / "slot-c").resolve()
    assert done_sentinel == str(out_dir / "DONE.json")

    with pytest.raises(ValueError, match="parent-sandboxed brain/<cid>/scratch/"):
        org_bus._validate_and_resolve_output_dir(
            "C:/Users" + "/x/.gemini/antigravity/brain/parent-cid/scratch/slot-c",
            slot="slot-c",
            repo_root=tmp_path,
        )

    with pytest.raises(ValueError, match="parent-sandboxed brain/<cid>/scratch/"):
        org_bus._validate_and_resolve_output_dir(
            str(tmp_path / "ok"),
            slot="slot-c",
            repo_root=tmp_path,
            raw_done_sentinel="brain/parent-cid/scratch/DONE.json",
        )


# ---------------------------------------------------------------------------
# Deliverable 2: Multi-manifest, --all-active, CLI aliases, --standalone-issue,
#                --registry-out, --heartbeat-sec, and deduplicated STALL_IDLE
# ---------------------------------------------------------------------------


def test_cli_flag_aliases_and_new_flags() -> None:
    # Verify org_bus_supervisor.add_watch_cli_args
    watch_parser = argparse.ArgumentParser()
    org_bus_supervisor.add_watch_cli_args(watch_parser)
    ns_watch = watch_parser.parse_args(
        [
            "--manifest",
            "a.json",
            "--manifest",
            "b.json",
            "--all-active",
            "--heartbeat-sec",
            "360",
        ]
    )
    assert ns_watch.manifest == ["a.json", "b.json"]
    assert ns_watch.all_active is True
    assert ns_watch.heartbeat_sec == 360.0

    ns_reg = watch_parser.parse_args(["--registry-json", "b.json"])
    assert ns_reg.registry_json == "b.json"

    # Verify org_bus.py subcommand --help exposes all new flags and aliases
    for subcmd, expected_flags in (
        ("launch-one", ["--parent-id", "--parent-cid", "--epic", "--issue", "--standalone-issue", "--output-dir"]),
        ("launch-sniper", ["--parent-id", "--parent-cid", "--epic", "--issue", "--standalone-issue", "--output-dir"]),
        ("launch", ["--manifest", "--registry-json", "--registry-out"]),
        ("watch", ["--manifest", "--registry-json", "--all-active", "--heartbeat-sec"]),
    ):
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "org_bus.py"), subcmd, "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        for flag in expected_flags:
            assert flag in proc.stdout, f"Missing {flag!r} in `org_bus.py {subcmd} --help`"


def test_load_watch_entries_multi_manifest_and_all_active(tmp_path: pathlib.Path) -> None:
    m1 = tmp_path / "m1.json"
    m2 = tmp_path / "m2.json"
    m1.write_text(
        json.dumps({"conversations": [{"slot": "s1", "conversation_id": "cid-1"}]}),
        encoding="utf-8",
    )
    m2.write_text(
        json.dumps(
            {
                "conversations": [
                    {"slot": "s1", "conversation_id": "cid-1"},  # duplicate should be deduplicated
                    {"slot": "s2", "conversation_id": "cid-2"},
                ]
            }
        ),
        encoding="utf-8",
    )

    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "s3.json").write_text(
        json.dumps({"slot": "s3", "conversation_id": "cid-3", "status": "active", "retired": False}),
        encoding="utf-8",
    )

    entries, _meta, _skipped = org_bus_supervisor.load_watch_entries(
        manifest_path=[str(m1), str(m2)],
        all_active=True,
        shifts_dir=shifts_dir,
    )
    cids = [e["conversation_id"] for e in entries]
    assert cids == ["cid-1", "cid-2", "cid-3"]


def test_cmd_watch_heartbeat_and_deduplicated_stall_idle(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "manifest.json"
    done_path = tmp_path / "DONE.json"
    manifest.write_text(
        json.dumps(
            {
                "conversations": [
                    {
                        "slot": "s1",
                        "conversation_id": "cid-1",
                        "done_sentinel": str(done_path),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    parser = argparse.ArgumentParser()
    org_bus_supervisor.add_watch_cli_args(parser)
    args = parser.parse_args(
        [
            "--manifest",
            str(manifest),
            "--interval",
            "0.01",
            "--max-wait",
            "0.05",
            "--stall-seconds",
            "0.01",
            "--heartbeat-sec",
            "0.01",
            "--only-done",
        ]
    )

    # Simulate monotonic clock advancing so heartbeat & stall_seconds trigger across polls
    fake_time = [1000.0]

    def _fake_monotonic() -> float:
        fake_time[0] += 0.02
        return fake_time[0]

    monkeypatch.setattr(time, "monotonic", _fake_monotonic)

    rc = org_bus_supervisor.cmd_watch(
        args,
        get_conv_state_fn=lambda _cid: "IDLE",
        has_recent_activity_fn=lambda *_a, **_kw: False,
        active_children_fn=lambda *_a, **_kw: [],
        check_done_fn=lambda *_a, **_kw: (False, ""),
        sleep_fn=lambda _s: None,
    )
    assert rc == 2  # max-wait reached
    out = capsys.readouterr().out
    assert "[HEARTBEAT]" in out
    # STALL_IDLE should be deduplicated to a single emission for this idle episode
    assert out.count("STALL_IDLE") == 1
