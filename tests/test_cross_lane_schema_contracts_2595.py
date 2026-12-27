"""Issue 2595 — independent declarations and real filesystem/ledger behavior."""

import argparse
import hashlib
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, make_dataclass
from pathlib import Path
from threading import Barrier

import pytest

from fractalpus.bus import get_bus_command_registry
from fractalpus.contracts import (
    ContractMismatch,
    freeze_contract,
    publish_contract,
    validate_contract,
)
from fractalpus.effective_work import evaluate_decision_effect_gates


def test_bus_contract_pin(capsys):
    parser = argparse.ArgumentParser()
    get_bus_command_registry()["contract"].register(parser.add_subparsers())
    argv = ["contract", "reply", "--producer", "api", "--schema"]
    args = parser.parse_args([*argv, '{"type":"object"}'])
    assert args.func(args) == 0
    assert capsys.readouterr().out.strip() == freeze_contract(
        "reply", "api", "json", {"type": "object"}
    )
    invalid = parser.parse_args([*argv, "{}"])
    with pytest.raises(SystemExit) as exc:
        invalid.func(invalid)
    assert exc.value.code == 2


@dataclass
class Reply:
    ids: list[int]


@dataclass
class ClientReply:
    ids: list[int]


@dataclass
class WrongReply:
    ids: list[str]


@dataclass
class OptionalReply:
    ids: list[int] = None


def check(root, kind, schema, pin):
    return validate_contract(
        root, "reply.v1", "api", "ui", kind, schema, expected_sha256=pin
    )


@pytest.mark.parametrize(
    "kind,schema,matching,drift",
    [
        (
            "json",
            {"properties": {"id": {"type": "string"}}, "required": ["id"]},
            {"required": ["id"], "properties": {"id": {"type": "string"}}},
            {"properties": {"id": {"type": "string"}}},
        ),
        (
            "abi",
            {"args": ["u8", "u64"]},
            {"args": ["u8", "u64"]},
            {"args": ["u64", "u8"]},
        ),
        ("abi", "struct A { x: u32 }", "struct A { x: u32 }", "struct A { x: i32 }"),
        ("dataclass", Reply, ClientReply, WrongReply),
        ("dataclass", Reply, ClientReply, OptionalReply),
    ],
)
def test_preflight(tmp_path, kind, schema, matching, drift):
    args = ("reply.v1", "api", kind)
    pin = publish_contract(tmp_path, *args, schema)
    snapshot = tmp_path / ".ops/contracts/reply.v1.json"
    assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == pin
    assert publish_contract(tmp_path, *args, matching) == pin
    assert check(tmp_path, kind, matching, pin) == pin
    ledger = tmp_path / ".ops/capability_ledger.jsonl"
    assert not ledger.exists()
    with pytest.raises(ContractMismatch, match="consumer schema drift") as caught:
        check(tmp_path, kind, drift, pin)
    event = json.loads(ledger.read_text())
    assert event == caught.value.receipt
    detail = event["detail"]
    assert detail["expected_sha256"] == pin
    assert detail["actual_sha256"] == freeze_contract(*args, drift) != pin
    assert detail["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert detail["decision_effect"]["consumer_id"] == "ui"
    assert evaluate_decision_effect_gates(event)["operational_credit"] == 1


def test_union_pin_is_independent_of_typing_cache_order():
    def pin_after_warmup(members):
        script = f"""
from typing import List, Union
List[Union[{members}]]

from dataclasses import dataclass
from fractalpus.contracts import freeze_contract

@dataclass
class Payload:
    values: List[Union[str, int]]

print(freeze_contract("reply.v1", "api", "dataclass", Payload))
"""
        return subprocess.check_output(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parents[1],
            text=True,
        ).strip()

    assert pin_after_warmup("str, int") == pin_after_warmup("int, str")


def test_only_union_members_are_unordered():
    def pin(*fields):
        schema = make_dataclass("Payload", fields)
        return freeze_contract("reply.v1", "api", "dataclass", schema)

    pair = ("pair", tuple[str, int])
    values = ("values", list[str | int] | bytes)
    expected = pin(pair, values)
    assert pin(pair, ("values", bytes | list[int | str])) == expected
    assert pin(("pair", tuple[int, str]), values) != expected
    assert pin(values, pair) != expected


def test_independent_pin(tmp_path):
    schema = {"x": "int"}
    pin = freeze_contract("reply.v1", "api", "json", schema)
    with pytest.raises(ContractMismatch, match="missing snapshot"):
        check(tmp_path, "json", schema, pin)
    schema["x"] = "float"
    other = publish_contract(tmp_path, "reply.v1", "api", "json", schema)
    with pytest.raises(ContractMismatch, match="snapshot pin mismatch"):
        check(tmp_path, "json", schema, pin)
    (tmp_path / ".ops/contracts/reply.v1.json").write_bytes(b"{")
    with pytest.raises(ContractMismatch, match="snapshot pin mismatch"):
        check(tmp_path, "json", schema, other)
    assert (
        len((tmp_path / ".ops/capability_ledger.jsonl").read_text().splitlines()) == 3
    )


def test_racing_writers(tmp_path):
    ready = Barrier(2)

    def publish(t):
        ready.wait(timeout=10)
        try:
            return publish_contract(tmp_path, "reply.v1", "api", "json", {"x": t})
        except ContractMismatch as exc:
            return exc.receipt["detail"]

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(publish, ["int", "str"]))
    (pin,) = [r for r in results if isinstance(r, str)]
    (conflict,) = [r for r in results if isinstance(r, dict)]
    assert conflict["expected_sha256"] == pin != conflict["actual_sha256"]
    (path,) = (tmp_path / ".ops/contracts").iterdir()
    assert check(tmp_path, "json", json.loads(path.read_bytes())["schema"], pin) == pin


@pytest.mark.parametrize(
    "kind,schema",
    [
        ("json", {1: "int"}),
        ("json", {"x": float("nan")}),
        ("json", {"x": (1,)}),
        ("abi", " "),
        ("dataclass", Reply([])),
        ("unknown", {"x": "int"}),
    ],
)
def test_invalid_declaration(tmp_path, kind, schema):
    with pytest.raises(ValueError):
        publish_contract(tmp_path, "reply", "api", kind, schema)
    assert not list(tmp_path.iterdir())


def test_identity_bound_to_pin(tmp_path):
    schema = {"x": "str"}
    args = ("reply.v1", "api", "json", schema)
    pin = publish_contract(tmp_path, *args)
    assert pin != freeze_contract("reply.v2", "api", "json", schema)
    assert pin != freeze_contract("reply.v1", "api", "abi", schema)
    assert pin != freeze_contract("reply.v1", "other", "json", schema)
    with pytest.raises(ValueError, match="name"):
        publish_contract(tmp_path, "../reply", "api", "json", schema)
    with pytest.raises(ValueError, match="distinct"):
        validate_contract(
            tmp_path, "reply.v1", "api", "api", "json", schema, expected_sha256=pin
        )
    with pytest.raises(ValueError, match="pin"):
        check(tmp_path, "json", schema, "")
