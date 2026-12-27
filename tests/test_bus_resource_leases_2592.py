import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from fractalpus.bus import resource_leases as leases
from fractalpus.bus.resource_leases import resource_lease


def test_concurrent_first_claim(tmp_path):
    barrier = Barrier(8)

    def claim(i):
        barrier.wait(timeout=10)
        return resource_lease(tmp_path, "acquire", "gpu-render", holder=str(i))

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(claim, range(8)))
    assert sum(r["ok"] for r in results) == 1
    assert len({r["holder"] for r in results}) == 1
    assert {r["fence"] for r in results} == {1}
    assert resource_lease(tmp_path, "acquire", "camera", holder="other")["ok"]


def test_crash_reclaim_and_fencing(tmp_path, monkeypatch):
    script = """
import os, sys
from fractalpus.bus.resource_leases import resource_lease
grant = resource_lease(sys.argv[1], "acquire", "gpu", holder="cid", ttl_seconds=1)
os._exit(17 if grant["ok"] else 1)
"""
    env = dict(os.environ, PYTHONPATH=os.getcwd())
    child = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)], env=env, timeout=30
    )
    assert child.returncode == 17

    def op(action, holder="cid", **kwargs):
        return resource_lease(tmp_path, action, "gpu", holder=holder, **kwargs)

    now = 0
    monkeypatch.setattr(leases, "time", SimpleNamespace(time_ns=lambda: now))
    now = op("status")["expires_ns"] - 1
    assert op("acquire")["outcome"] == "busy"
    assert not op("release", "other", fence=1)["ok"]
    now += 1
    assert op("status")["outcome"] == "available"
    assert not op("release", fence=1)["ok"]
    second = op("acquire", ttl_seconds=2)
    assert second["expires_ns"] == now + 2_000_000_000
    assert second["fence"] == 2
    assert not op("release", fence=1)["ok"]
    assert op("status")["holder"] == "cid"
    assert op("release", fence=2)["ok"]
    assert op("acquire", "other")["fence"] == 3


@pytest.mark.parametrize("ttl", [0, -1, True, 1.5, 2**63])
def test_invalid_ttl(tmp_path, ttl):
    with pytest.raises(ValueError):
        resource_lease(tmp_path, "acquire", "gpu", holder="a", ttl_seconds=ttl)
    assert resource_lease(tmp_path, "status", "gpu")["fence"] == 0


@pytest.mark.parametrize("successor", [None, "b", "a"])
def test_grant_delayed_by_telemetry(tmp_path, monkeypatch, successor):
    now = 0
    monkeypatch.setattr(leases, "time", SimpleNamespace(time_ns=lambda: now))
    grants = []

    def delayed_emit(*args, detail, **kwargs):
        nonlocal now
        if detail["fence"] == 1:
            now = detail["expires_ns"] + 1
            if successor:
                grants.append(
                    resource_lease(tmp_path, "acquire", "gpu", holder=successor)
                )

    monkeypatch.setattr(
        "fractalpus.smartscripts.recorder.emit_capability_ledger_event", delayed_emit
    )
    first = resource_lease(tmp_path, "acquire", "gpu", holder="a", ttl_seconds=1)
    assert first["acquired"] is False and first["ok"] is False
    assert first["outcome"] == ("superseded" if successor else "expired")
    assert first["holder"] is None and first["expires_ns"] is None
    assert first["fence"] == 1
    if successor:
        assert grants[0]["acquired"] and grants[0]["fence"] == 2
        assert resource_lease(tmp_path, "status", "gpu")["holder"] == successor


def test_observed_expiry_survives_clock_rollback(tmp_path, monkeypatch):
    now = 0
    monkeypatch.setattr(leases, "time", SimpleNamespace(time_ns=lambda: now))
    grant = resource_lease(tmp_path, "acquire", "gpu", holder="a")
    now = grant["expires_ns"]
    assert resource_lease(tmp_path, "status", "gpu")["outcome"] == "available"
    now -= 1
    assert resource_lease(tmp_path, "status", "gpu")["outcome"] == "available"
    assert not resource_lease(tmp_path, "release", "gpu", holder="a", fence=1)["ok"]
    second = resource_lease(tmp_path, "acquire", "gpu", holder="b")
    assert second["acquired"] and second["fence"] == 2


def test_cli_ops_precedence(tmp_path, monkeypatch, capsys):
    from argparse import ArgumentParser

    from hooks import _hook_envelope

    nested = tmp_path / "nested"
    nested.mkdir()
    (tmp_path / ".git").touch()
    monkeypatch.chdir(nested)
    monkeypatch.setattr(_hook_envelope, "__file__", str(nested / "hook.py"))
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    parser = ArgumentParser()
    leases.register_lease_command(parser.add_subparsers())

    def claim(expected, *extra):
        args = parser.parse_args(
            ["lease", "acquire", "--resource", "gpu", "--holder", "a", *extra]
        )
        assert args.func(args) == 0
        assert json.loads(capsys.readouterr().out)["acquired"]
        assert (expected / "resource_leases.sqlite3").is_file()

    claim(tmp_path / ".ops")
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path / "shared"))
    claim(tmp_path / "shared")
    claim(tmp_path / "explicit", "--ops-dir", str(tmp_path / "explicit"))
    assert not (nested / ".ops").exists()


def test_bus_and_ledger(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts import org_bus

    def run(action, *args):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "org_bus",
                "lease",
                action,
                "--ops-dir",
                str(tmp_path),
                "--resource",
                "gpu",
                *args,
            ],
        )
        return org_bus.main(), json.loads(capsys.readouterr().out)

    code, grant = run("acquire", "--holder", "a", "--ttl-seconds", "300")
    assert code == 0 and grant["outcome"] == "acquired"
    assert run("acquire", "--holder", "b")[0] == 1
    assert run("status")[1]["holder"] == "a"
    assert run("release", "--holder", "a", "--fence", str(grant["fence"]))[0] == 0
    events = [
        json.loads(line)
        for line in (tmp_path / "capability_ledger.jsonl").read_text().splitlines()
    ]
    assert [event["detail"]["outcome"] for event in events] == [
        "acquired",
        "busy",
        "held",
        "released",
    ]


def test_ledger_failure_preserves_grant(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("ledger unavailable")

    monkeypatch.setattr(
        "fractalpus.smartscripts.recorder.emit_capability_ledger_event", fail
    )
    grant = resource_lease(tmp_path, "acquire", "gpu", holder="a")
    assert grant["ok"] and grant["telemetry_error"]
    assert resource_lease(tmp_path, "status", "gpu")["holder"] == "a"
