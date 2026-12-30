"""Behavioral parity tests for v7.14.0 P0 CLI fast-path & bus stdout fixes.

Covers:
1. `bus status --tree`, `--tree --json`, `--json`, `--format table`, `--summary`
   always emitting non-empty stdout and valid JSON where applicable (`rc == 0`).
2. `bus rebind` failing closed (`rc == 2`, actionable JSON on stderr) when
   target CID is missing, accepting `--cid` / `--new-cid` / `--role-key`
   aliases, and emitting a non-empty JSON receipt on stdout when valid.
3. `cli_native_portal._route_hotpath` excluding unsupported `bus directory list`,
   `bus directory rebind`, and `bus status --manifest/--tree/--format/...`
   while routing supported `bus directory load`, `bus directory resolve`, and
   plain `bus status --json`.
4. `cli_native_portal.try_native_cli_hotpath` falling back cleanly (`None`) on
   non-zero native exit (1 or 2) and on `rc == 0` with empty stdout, plus
   non-negative `saved_ms` clamping in `record_native_portal_receipt` and
   `dispatcher.emit_native_dispatch_ledger`.
5. `bus/native_dispatch.py` (`dispatch_status`, `dispatch_directory`) falling
   back cleanly to Python when native is disabled or missing with schema-valid
   results.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus import cli_native_portal
from fractalpus.bus import native_dispatch
from fractalpus.bus.rebind import register_rebind_commands
from fractalpus.bus.status import register_status_commands
from fractalpus.native_cutover import dispatcher


def _make_bus_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="org_bus", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    register_status_commands(sub)
    register_rebind_commands(sub)
    return parser


def _write_shift_fixture(
    tmp_path: Path,
) -> tuple[Path, Path, Path, str, str]:
    """Create a real temp repo layout with manifest + active shift card."""
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    parent_cid = str(uuid.uuid4())
    child_cid = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    card = {
        "conversation_id": child_cid,
        "parent_cid": parent_cid,
        "parent_conversation_id": parent_cid,
        "slot": "l1-parity",
        "level": "L1",
        "role": "lead",
        "title": "Parity Test Lead",
        "status": "RUNNING",
        "steps": 4,
        "created_utc": now_iso,
        "updated_utc": now_iso,
    }
    (shifts_dir / f"{child_cid}.json").write_text(
        json.dumps(card, indent=2), encoding="utf-8"
    )

    manifest = {
        "parent_conversation_id": parent_cid,
        "conversations": [
            {
                "conversation_id": child_cid,
                "parent_cid": parent_cid,
                "slot": "l1-parity",
                "level": "L1",
                "role": "lead",
                "title": "Parity Test Lead",
                "status": "RUNNING",
                "updated_utc": now_iso,
            }
        ],
    }
    manifest_path = ops_dir / "parity_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return ops_dir, shifts_dir, manifest_path, parent_cid, child_cid


# ---------------------------------------------------------------------------
# 1. bus status stdout parity (--tree, --tree --json, --json, table, summary)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra_flags", "expect_json"),
    [
        (["--tree"], False),
        (["--tree", "--json"], True),
        (["--json"], True),
        (["--format", "table"], False),
        (["--summary"], True),
    ],
)
def test_bus_status_always_emits_nonempty_stdout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra_flags: list[str],
    expect_json: bool,
) -> None:
    _, shifts_dir, manifest_path, _, _ = _write_shift_fixture(tmp_path)
    parser = _make_bus_parser()
    args = parser.parse_args(
        [
            "status",
            "--manifest",
            str(manifest_path),
            "--shifts-dir",
            str(shifts_dir),
            "--repo-root",
            str(tmp_path),
            *extra_flags,
        ]
    )

    rc = args.func(args)
    captured = capsys.readouterr()

    assert rc == 0
    assert captured.out.strip(), f"Expected non-empty stdout for {extra_flags}"
    if expect_json:
        parsed = json.loads(captured.out)
        assert isinstance(parsed, (dict, list))


def test_bus_status_empty_shifts_never_emits_zero_bytes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    empty_manifest = tmp_path / ".ops" / "empty_manifest.json"
    empty_manifest.write_text(json.dumps({"conversations": []}), encoding="utf-8")
    parser = _make_bus_parser()

    for flags in (["--tree"], ["--tree", "--json"], ["--json"], ["--format", "table"]):
        args = parser.parse_args(
            [
                "status",
                "--manifest",
                str(empty_manifest),
                "--shifts-dir",
                str(shifts_dir),
                "--repo-root",
                str(tmp_path),
                *flags,
            ]
        )
        rc = args.func(args)
        captured = capsys.readouterr()
        assert rc == 0
        assert captured.out.strip(), f"Empty shifts_dir produced 0-byte stdout for {flags}"
        if "--json" in flags:
            json.loads(captured.out)


# ---------------------------------------------------------------------------
# 2. bus rebind fail-closed, flag aliases, and non-empty JSON receipt
# ---------------------------------------------------------------------------


def test_bus_rebind_fails_closed_when_target_cid_missing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, shifts_dir, _, _, _ = _write_shift_fixture(tmp_path)
    parser = _make_bus_parser()
    args = parser.parse_args(
        [
            "rebind",
            "--shifts-dir",
            str(shifts_dir),
            "--repo-root",
            str(tmp_path),
            "--dry-run",
        ]
    )

    rc = args.func(args)
    captured = capsys.readouterr()

    assert rc == 2
    assert captured.err.strip(), "Expected actionable error on stderr when target CID is missing"
    err_payload = json.loads(captured.err)
    assert err_payload.get("ok") is False
    assert err_payload.get("error")


@pytest.mark.parametrize("cid_flag", ["--cid", "--new-cid", "--to-parent"])
def test_bus_rebind_accepts_aliases_and_emits_json_receipt(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    cid_flag: str,
) -> None:
    _, shifts_dir, _, parent_cid, _ = _write_shift_fixture(tmp_path)
    new_parent_cid = str(uuid.uuid4())
    parser = _make_bus_parser()
    args = parser.parse_args(
        [
            "rebind",
            cid_flag,
            new_parent_cid,
            "--from-parent",
            parent_cid,
            "--role-key",
            "@l0",
            "--shifts-dir",
            str(shifts_dir),
            "--repo-root",
            str(tmp_path),
            "--dry-run",
            "--no-notify",
        ]
    )

    assert args.to_parent == new_parent_cid
    assert args.logical_role == "@l0"

    rc = args.func(args)
    captured = capsys.readouterr()

    assert rc == 0
    assert captured.out.strip(), f"Expected non-empty JSON receipt on stdout for {cid_flag}"
    receipt = json.loads(captured.out)
    assert isinstance(receipt, dict)
    assert receipt.get("ok") is True


# ---------------------------------------------------------------------------
# 3. cli_native_portal._route_hotpath routing exclusions & allowlist
# ---------------------------------------------------------------------------


def _clear_bus_monkeypatch_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for mod_name in cli_native_portal._BUS_MONKEYPATCH_MODULES:
        monkeypatch.delitem(sys.modules, mod_name, raising=False)


@pytest.mark.parametrize(
    "rest",
    [
        ["directory", "list"],
        ["directory", "list", "--json"],
        ["directory", "rebind", "--role-key", "@l0", "--new-cid", "abc"],
        ["status", "--manifest", "m.json", "--tree"],
        ["status", "--manifest=m.json", "--json"],
        ["status", "--registry-json", "m.json"],
        ["status", "--tree"],
        ["status", "--tree", "--json"],
        ["status", "--ascii"],
        ["status", "--summary"],
        ["status", "--format", "table"],
        ["status", "--format=table"],
        ["status", "--include-retired"],
        ["status", "--all-active"],
        ["status", "--all"],
        ["status", "--only-active"],
        ["status", "--max-age-hours", "12"],
        ["status", "--max-age-hours=12"],
    ],
)
def test_route_hotpath_does_not_intercept_unsupported_bus_subcommands(
    monkeypatch: pytest.MonkeyPatch,
    rest: list[str],
) -> None:
    _clear_bus_monkeypatch_modules(monkeypatch)
    routed = cli_native_portal._route_hotpath(
        "bus", rest, explicit_native=True, native_first=True
    )
    assert routed is None, f"Should not intercept bus {rest!r}, got {routed!r}"


@pytest.mark.parametrize(
    "rest",
    [
        ["directory", "load"],
        ["directory", "load", "--json"],
        ["directory", "resolve", "--address", "@l0"],
        ["status", "--json"],
    ],
)
def test_route_hotpath_routes_supported_bus_commands(
    monkeypatch: pytest.MonkeyPatch,
    rest: list[str],
) -> None:
    _clear_bus_monkeypatch_modules(monkeypatch)
    routed = cli_native_portal._route_hotpath(
        "bus", rest, explicit_native=False, native_first=True
    )
    assert routed == ("bus", ["bus", *rest])


# ---------------------------------------------------------------------------
# 4. try_native_cli_hotpath fallback + non-negative saved_ms clamping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "argv"),
    [
        (1, "", "native error 1", ["bus", "status", "--json"]),
        (2, "", "native error 2", ["bus", "status", "--json"]),
        (0, "", "", ["bus", "status", "--json"]),
        (0, "   \n", "", ["bus", "status", "--json"]),
        (0, "not-valid-json", "", ["bus", "status", "--json"]),
    ],
)
def test_try_native_cli_hotpath_falls_back_on_nonzero_empty_or_bad_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    stdout: str,
    stderr: str,
    argv: list[str],
) -> None:
    _clear_bus_monkeypatch_modules(monkeypatch)
    fake_exe = tmp_path / "fractalpus-native.exe"
    fake_exe.write_bytes(b"fake")
    ledger_path = tmp_path / "capability_ledger.jsonl"

    monkeypatch.setattr(cli_native_portal, "is_native_disabled", lambda: False)
    monkeypatch.setattr(cli_native_portal, "is_native_first_enabled", lambda: True)
    monkeypatch.setattr(
        cli_native_portal,
        "resolve_native_binary",
        lambda repo_root=None: (fake_exe, "a" * 64, "verified_sha256sums"),
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=a[0], returncode=returncode, stdout=stdout, stderr=stderr
        ),
    )

    rc = cli_native_portal.try_native_cli_hotpath(
        argv, repo_root=tmp_path, ledger_path=ledger_path
    )
    assert rc is None
    assert ledger_path.is_file()
    events = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(evt.get("state") == "degraded" for evt in events)


def test_try_native_cli_hotpath_succeeds_and_flushes_valid_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_bus_monkeypatch_modules(monkeypatch)
    fake_exe = tmp_path / "fractalpus-native.exe"
    fake_exe.write_bytes(b"fake")
    ledger_path = tmp_path / "capability_ledger.jsonl"
    payload = json.dumps({"ok": True, "lanes": []}) + "\n"

    monkeypatch.setattr(cli_native_portal, "is_native_disabled", lambda: False)
    monkeypatch.setattr(cli_native_portal, "is_native_first_enabled", lambda: True)
    monkeypatch.setattr(
        cli_native_portal,
        "resolve_native_binary",
        lambda repo_root=None: (fake_exe, "b" * 64, "verified_sha256sums"),
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=a[0], returncode=0, stdout=payload, stderr=""
        ),
    )

    rc = cli_native_portal.try_native_cli_hotpath(
        ["bus", "status", "--json"], repo_root=tmp_path, ledger_path=ledger_path
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert json.loads(captured.out) == {"ok": True, "lanes": []}


def test_saved_ms_never_negative_in_portal_and_dispatcher_ledgers(
    tmp_path: Path,
) -> None:
    portal_ledger = tmp_path / "portal_ledger.jsonl"
    slow_portal = cli_native_portal.record_native_portal_receipt(
        portal_ledger,
        domain="bus",
        used_native=True,
        elapsed_ms=145.5,
        python_baseline_ms=60.0,
    )
    fast_portal = cli_native_portal.record_native_portal_receipt(
        portal_ledger,
        domain="bus",
        used_native=True,
        elapsed_ms=12.5,
        python_baseline_ms=60.0,
    )
    assert slow_portal["saved_ms"] == 0.0
    assert fast_portal["saved_ms"] == pytest.approx(47.5)
    assert fast_portal["saved_ms"] > 0.0

    disp_ledger = tmp_path / "dispatcher_ledger.jsonl"
    slow_disp = dispatcher.emit_native_dispatch_ledger(
        disp_ledger,
        domain="bus-comms",
        used_native=True,
        elapsed_ms=145.5,
        python_baseline_ms=60.0,
    )
    fast_disp = dispatcher.emit_native_dispatch_ledger(
        disp_ledger,
        domain="bus-comms",
        used_native=True,
        elapsed_ms=12.5,
        python_baseline_ms=60.0,
    )
    assert slow_disp["events"][1]["detail"]["saved_ms"] == 0.0
    assert fast_disp["events"][1]["detail"]["saved_ms"] == pytest.approx(47.5)
    assert fast_disp["events"][1]["detail"]["saved_ms"] > 0.0


# ---------------------------------------------------------------------------
# 5. bus/native_dispatch.py Python fallback with schema-valid results
# ---------------------------------------------------------------------------


def test_native_dispatch_falls_back_cleanly_when_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir, shifts_dir, _, _, _ = _write_shift_fixture(tmp_path)
    monkeypatch.setenv(native_dispatch.ENV_DISABLE_NATIVE, "1")

    status_res = native_dispatch.dispatch_status(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        shifts_dir=shifts_dir,
        include_telemetry=False,
    )
    assert status_res.backend == native_dispatch.BACKEND_PYTHON_FALLBACK
    assert (status_res.fallback_reason or "").startswith("disabled_by_env:")
    assert native_dispatch._validate_status_schema(status_res.data) is None

    dir_load_res = native_dispatch.dispatch_directory(
        action="load", ops_dir=ops_dir, shifts_dirs=[shifts_dir]
    )
    assert dir_load_res.backend == native_dispatch.BACKEND_PYTHON_FALLBACK
    assert (dir_load_res.fallback_reason or "").startswith("disabled_by_env:")
    assert native_dispatch._validate_directory_load_schema(dir_load_res.data) is None

    dir_resolve_res = native_dispatch.dispatch_directory(
        action="resolve",
        address="@l0",
        ops_dir=ops_dir,
        shifts_dirs=[shifts_dir],
    )
    assert dir_resolve_res.backend == native_dispatch.BACKEND_PYTHON_FALLBACK
    assert (dir_resolve_res.fallback_reason or "").startswith("disabled_by_env:")
    assert native_dispatch._validate_directory_resolve_schema(dir_resolve_res.data) is None


def test_native_dispatch_falls_back_cleanly_when_binary_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir, shifts_dir, _, _, _ = _write_shift_fixture(tmp_path)
    missing_bin = tmp_path / "does-not-exist" / "fractalpus-native.exe"
    monkeypatch.setenv(native_dispatch.ENV_DISABLE_NATIVE, "0")
    monkeypatch.setenv(native_dispatch.ENV_NATIVE_BIN, str(missing_bin))

    status_res = native_dispatch.dispatch_status(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        shifts_dir=shifts_dir,
        include_telemetry=False,
    )
    assert status_res.backend == native_dispatch.BACKEND_PYTHON_FALLBACK
    assert (status_res.fallback_reason or "").startswith("binary_not_found:")
    assert native_dispatch._validate_status_schema(status_res.data) is None

    dir_load_res = native_dispatch.dispatch_directory(
        action="load", ops_dir=ops_dir, shifts_dirs=[shifts_dir]
    )
    assert dir_load_res.backend == native_dispatch.BACKEND_PYTHON_FALLBACK
    assert (dir_load_res.fallback_reason or "").startswith("binary_not_found:")
    assert native_dispatch._validate_directory_load_schema(dir_load_res.data) is None
