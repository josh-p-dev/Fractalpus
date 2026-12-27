import argparse
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from fractalpus.bus import milestones
from fractalpus.comms.directory import list_inbox


@pytest.fixture
def command(tmp_path):
    parser = argparse.ArgumentParser()
    milestones.register_subcommands(parser.add_subparsers())
    ops = tmp_path / ".ops"

    def run(action, *options, ops_dir=ops):
        args = parser.parse_args(
            ["milestone", action, "release", "--ops-dir", str(ops_dir), *options]
        )
        return milestones._run(args)

    return run


def arrival(tmp_path, lane, sha="a" * 40, ok=True):
    receipt = tmp_path / f"{lane}-{sha}.json"
    receipt.write_text(json.dumps(dict(lane=lane, sha=sha, ok=ok)))
    return ("--lane", lane, "--sha", sha, "--receipt", str(receipt))


def test_real_fan_in(command, tmp_path):
    ops = tmp_path / ".ops"
    command("create", "--required", "a,b", "--subscribe", "@qa", "@cos", "@l0")
    first = arrival(tmp_path, "a")
    assert command("arrive", *first)["pending"] == ["b"]
    assert not command("arrive", *first)["complete"]
    assert not list_inbox(["@qa", "@cos", "@l0"], ops_dir=ops)
    assert not (ops / "capability_ledger.jsonl").exists()
    last = arrival(tmp_path, "b")
    result = command("arrive", *last)
    assert result["complete"]
    assert command("status") == command("arrive", *last) == result
    for target in ["@qa", "@cos", "@l0"]:
        (item,) = list_inbox(target, ops_dir=ops)
        envelope = item["envelope"]
        assert envelope["kind"] == "HANDOFF"
        assert envelope["payload"]["arrivals"] == result["arrivals"]
    (line,) = [
        raw
        for raw in (ops / "capability_ledger.jsonl").read_text().splitlines()
        if json.loads(raw).get("capability_id") == "bus.milestone"
    ]
    effect = json.loads(line)["detail"]["decision_effect"]
    assert effect["schema"] == "DecisionEffectV1"
    assert effect["wake_envelopes"] == result["deliveries"]


def test_invalid_evidence_and_conflicts(command, tmp_path):
    command("create", "--required", "a,b")
    good = arrival(tmp_path, "a")
    for args in [
        arrival(tmp_path, "x"),
        arrival(tmp_path, "a", "bad"),
        arrival(tmp_path, "b", ok=False),
        ("--lane", "b", *good[2:]),
        (*good[:3], "b" * 40, *good[4:]),
    ]:
        with pytest.raises(ValueError):
            command("arrive", *args)
    assert command("status")["arrivals"] == {}
    command("arrive", *good)
    with pytest.raises(ValueError):
        command("arrive", *arrival(tmp_path, "a", "c" * 40))
    with pytest.raises(ValueError):
        command("create", "--required", "x")
    assert command("status")["pending"] == ["b"]


def test_concurrent_replays(command, tmp_path, monkeypatch):
    calls = []

    def send(envelope, *, ops_dir):
        calls.append(envelope.to)
        return dict(ok=True, envelope_id=envelope.envelope_id)

    monkeypatch.setattr(milestones, "route_envelope", send)
    command("create", "--required", "a,b")
    inputs = [arrival(tmp_path, lane) for lane in "ab"] * 4
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda args: command("arrive", *args), inputs))
    assert calls == ["@cos", "@l0"]
    assert command("status")["complete"]


def test_resume_partial_delivery(command, tmp_path, monkeypatch):
    calls = []

    def send(envelope, *, ops_dir):
        calls.append(envelope.idempotency_key)
        return dict(ok=len(calls) != 2, envelope_id=envelope.envelope_id)

    monkeypatch.setattr(milestones, "route_envelope", send)
    command("create", "--required", "a")
    args = arrival(tmp_path, "a")
    with pytest.raises(ValueError, match="Wake failed"):
        command("arrive", *args)
    assert not command("status")["complete"]
    assert command("arrive", *args)["complete"]
    assert len(calls) == 3 and calls[1] == calls[2]


def test_connected_lane_push(command, tmp_path, monkeypatch):
    from functools import partial
    from fractalpus.comms.directory import register_entry

    ops = tmp_path / ".ops"
    register_entry("@qa", "qa-session", ops_dir=ops)
    pushed = []

    def transport(cid, text, envelope):
        pushed.append((cid, envelope.priority.value))
        return {"ok": True}

    monkeypatch.setattr(
        milestones,
        "route_envelope",
        partial(milestones.route_envelope, transport=transport),
    )
    command("create", "--required", "a", "--subscribe", "@qa")
    command("arrive", *arrival(tmp_path, "a"))
    assert pushed == [("qa-session", "URGENT")]
    assert not list_inbox("@qa", ops_dir=ops)


def test_replay_after_router_acceptance(command, tmp_path, monkeypatch):
    from functools import partial

    from fractalpus.comms.directory import register_entry

    ops = tmp_path / ".ops"
    register_entry("@qa", "qa-session", ops_dir=ops)
    delivered = []

    def transport(cid, text, envelope):
        delivered.append(envelope.envelope_id)
        return {"ok": True}

    monkeypatch.setattr(
        milestones,
        "route_envelope",
        partial(milestones.route_envelope, transport=transport),
    )
    command("create", "--required", "a", "--subscribe", "@qa")
    args = arrival(tmp_path, "a")
    save = milestones._save

    def interrupt(db, state):
        save(db, state)
        if state["deliveries"]:
            raise RuntimeError("checkpoint interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(milestones, "_save", interrupt)
        with pytest.raises(RuntimeError, match="checkpoint interrupted"):
            command("arrive", *args)

    (wake_id,) = delivered
    pending = command("status")
    assert pending["deliveries"] == {}
    assert pending["wake_ids"]["@qa"] == wake_id
    assert command("arrive", *args)["complete"]
    assert delivered == [wake_id]
    (line,) = [
        raw
        for raw in (ops / "capability_ledger.jsonl").read_text().splitlines()
        if json.loads(raw).get("capability_id") == "bus.milestone"
    ]
    wakes = json.loads(line)["detail"]["decision_effect"]["wake_envelopes"]
    assert wakes == command("status")["deliveries"] == {"@qa": wake_id}


def test_custom_ops_dir_isolated(command, tmp_path):
    ops = tmp_path / "custom"
    command("create", "--required", "a", "--subscribe", "@qa", ops_dir=ops)
    command("arrive", *arrival(tmp_path, "a"), ops_dir=ops)
    assert (ops / "milestones.sqlite3").is_file()
    state = command("status", ops_dir=ops)
    (item,) = list_inbox("@qa", ops_dir=ops)
    assert item["envelope"]["envelope_id"] == state["deliveries"]["@qa"]
    (line,) = [
        raw
        for raw in (ops / "capability_ledger.jsonl").read_text().splitlines()
        if json.loads(raw).get("capability_id") == "bus.milestone"
    ]
    assert json.loads(line)["event_id"] == state["ledger_event"]
    assert not (tmp_path / ".ops").exists()
