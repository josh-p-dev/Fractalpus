"""Behavioral tests for PowerShell 5.1 quote-proof CLI JSON parsing."""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path

import pytest

from fractalpus.cli_json_arg import (
    coerce_cli_value,
    load_json_arg,
    parse_kv_pairs,
    parse_ps51_json,
)
from fractalpus.commands import skill_config_cmd, smartscript_native_cmd
from fractalpus.smartscripts import __main__ as ss_main


def test_parse_ps51_json_standard_and_quote_stripped() -> None:
    standard = parse_ps51_json('{"mode": "auto", "onboarded": true, "gear": "cruise", "n": 3}')
    assert standard == {"mode": "auto", "onboarded": True, "gear": "cruise", "n": 3}

    stripped = parse_ps51_json("{mode:auto,onboarded:true,gear:cruise,retries:3,ratio:1.5,empty:null}")
    assert stripped == {
        "mode": "auto",
        "onboarded": True,
        "gear": "cruise",
        "retries": 3,
        "ratio": 1.5,
        "empty": None,
    }


def test_parse_ps51_json_nested_lists_and_special_chars() -> None:
    raw = (
        "{profile:{name:fast-lane_v2,enabled:false},"
        "tags:[alpha,beta-1,2,true,null],"
        "endpoint:https://example.org:8443/api/v1/run}"
    )
    parsed = parse_ps51_json(raw)
    assert parsed == {
        "profile": {"name": "fast-lane_v2", "enabled": False},
        "tags": ["alpha", "beta-1", 2, True, None],
        "endpoint": "https://example.org:8443/api/v1/run",
    }


def test_parse_ps51_json_rejects_malformed_loudly() -> None:
    for bad in ("", "   ", "not-json", "{mode:auto", "{mode:auto,broken}", "{:val}", "[1,2"):
        with pytest.raises(ValueError):
            parse_ps51_json(bad)


def test_parse_kv_pairs_dot_paths_and_autotyping() -> None:
    parsed = parse_kv_pairs(
        [
            "mode=auto",
            "a.b.c=true",
            "a.b.count=42",
            "a.b.ratio=0.25",
            "a.b.empty=null",
            "nested={x:1,y:[foo,bar]}",
        ]
    )
    assert parsed == {
        "mode": "auto",
        "a": {"b": {"c": True, "count": 42, "ratio": 0.25, "empty": None}},
        "nested": {"x": 1, "y": ["foo", "bar"]},
    }
    assert coerce_cli_value("false") is False
    assert coerce_cli_value("plain-text") == "plain-text"


def test_load_json_arg_precedence_file_b64_raw_and_set(tmp_path: Path) -> None:
    json_path = tmp_path / "patch.json"
    json_path.write_text(
        json.dumps({"a": 1, "nested": {"from_file": True, "winner": "file"}}),
        encoding="utf-8-sig",
    )
    b64_payload = base64.b64encode(
        json.dumps({"b": 2, "nested": {"winner": "b64"}}).encode("utf-8")
    ).decode("ascii")

    merged = load_json_arg(
        raw="{c:3,nested:{winner:raw}}",
        json_file=str(json_path),
        json_b64=b64_payload,
        set_pairs=["nested.winner=set", "nested.flag=true"],
    )
    assert merged == {
        "a": 1,
        "b": 2,
        "c": 3,
        "nested": {"from_file": True, "winner": "set", "flag": True},
    }


def test_load_json_arg_invalid_b64_and_non_object_fail() -> None:
    with pytest.raises(ValueError, match="json-b64"):
        load_json_arg(json_b64="!!!not-base64!!!")

    with pytest.raises(ValueError, match="object"):
        load_json_arg(raw="[1, 2, 3]")


def test_skill_config_set_accepts_ps51_json_patch_b64_and_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    skill_config_cmd.register_parser(sub)

    b64_payload = base64.b64encode(b'{"gear":"cruise"}').decode("ascii")
    args = parser.parse_args(
        [
            "skill-config",
            "set",
            "plan",
            "--repo-root",
            str(tmp_path),
            "--json-patch",
            "{mode:auto,onboarded:true}",
            "--json-b64",
            b64_payload,
            "--set",
            "nested.enabled=true",
            "--json",
        ]
    )
    rc = skill_config_cmd.cmd_skill_config(args)
    assert rc == 0
    emitted = json.loads(capsys.readouterr().out)
    cfg = emitted.get("effective_config", emitted.get("config", emitted))
    assert cfg["mode"] == "auto"
    assert cfg["gear"] == "cruise"
    assert cfg["onboarded"] is True
    assert cfg["nested"] == {"enabled": True}


def test_smartscript_input_and_native_loader_accept_ps51_json() -> None:
    parsed_kv = ss_main._parse_inputs(
        ["payload={mode:auto,onboarded:true}", "count=3"],
        schema_types={"payload": "dict", "count": "int"},
    )
    assert parsed_kv == {"payload": {"mode": "auto", "onboarded": True}, "count": 3}

    parsed_obj = ss_main._parse_inputs(["{mode:auto,retries:2}"])
    assert parsed_obj == {"mode": "auto", "retries": 2}

    dag_from_inline = smartscript_native_cmd._load_dag_or_sample("{workflow_id:wf_1,steps:[]}")
    assert dag_from_inline == {"workflow_id": "wf_1", "steps": []}

    b64_dag = base64.b64encode(b'{"workflow_id":"wf_2","steps":[]}').decode("ascii")
    dag_from_b64 = smartscript_native_cmd._load_dag_or_sample(None, json_b64=b64_dag)
    assert dag_from_b64 == {"workflow_id": "wf_2", "steps": []}
