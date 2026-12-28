"""Behavioral tests for launch manifest optional keys and distill-mind UTF-8 BOM handling."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
from typing import Any

import pytest

from fractalpus.bus_cells.manifest_launch_cell import _validate_launch_manifest_schema
from fractalpus.commands.distill_mind_cmd import _read_json_input


def _base_manifest(**overrides: Any) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "conversations": [{"slot": "builder-1", "prompt": "run task"}],
    }
    manifest.update(overrides)
    return manifest


def test_launch_manifest_accepts_optional_work_id_and_plan_contract_path() -> None:
    assert _validate_launch_manifest_schema(_base_manifest()) is None
    assert (
        _validate_launch_manifest_schema(
            _base_manifest(work_id="wave-42", plan_contract_path=".ops/plans/wave-42.md")
        )
        is None
    )
    assert _validate_launch_manifest_schema(_base_manifest(work_id=None, plan_contract_path=None)) is None


def test_launch_manifest_rejects_unknown_top_level_key() -> None:
    err = _validate_launch_manifest_schema(_base_manifest(bogus_key="nope"))
    assert err is not None
    assert err["unknown_keys"] == ["bogus_key"]


@pytest.mark.parametrize("field", ["work_id", "plan_contract_path"])
@pytest.mark.parametrize("bad_value", [123, ["a"], {"k": "v"}, True])
def test_launch_manifest_rejects_non_string_work_id_and_plan_contract_path(
    field: str,
    bad_value: Any,
) -> None:
    err = _validate_launch_manifest_schema(_base_manifest(**{field: bad_value}))
    assert err is not None
    assert err["field"] == field
    assert "must be a string" in err["error"]


def test_distill_mind_read_json_input_utf8_bom_file(tmp_path: Path) -> None:
    payload = {"task": "bom-check", "turns": 3}
    bom_file = tmp_path / "bom.json"
    bom_file.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))
    assert _read_json_input(str(bom_file)) == payload


def test_distill_mind_read_json_input_utf8_plain_file(tmp_path: Path) -> None:
    payload = {"task": "plain-utf8", "turns": 2}
    plain_file = tmp_path / "plain.json"
    plain_file.write_text(json.dumps(payload), encoding="utf-8")
    assert _read_json_input(str(plain_file)) == payload


def test_distill_mind_read_json_input_stdin_bom(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"task": "stdin-bom", "turns": 1}
    monkeypatch.setattr(sys, "stdin", io.StringIO("\ufeff" + json.dumps(payload)))
    assert _read_json_input("-") == payload
