import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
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


def test_bus_and_ledger(tmp_path, capsys, monkeypatch):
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
