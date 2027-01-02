"""Tests for live memory compiled scar guard auto-injection and CLI flags."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pytest

from fractalpus.commands.memory_query_cmd import register_memory_parser
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    DEFAULT_COMPILED_SCAR_GUARDS_RELPATH,
    merge_compiled_guards_and_decisions_for_cone,
)
from fractalpus.memory_cells.living_memory_index import LivingMemoryIndex

_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")


def _write_guards_file(root: Path, payload: object, relpath: str = DEFAULT_COMPILED_SCAR_GUARDS_RELPATH) -> Path:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _parse_memory_query(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_memory_parser(subparsers)
    return parser.parse_args(argv)


def _sample_guard(
    guard_id: str = "scar-timeout-01",
    *,
    active: bool = True,
    title: str = "Subprocess timeout guard",
    summary: str = "Always pass an explicit timeout to subprocess calls",
) -> dict[str, object]:
    return {
        "guard_id": guard_id,
        "title": title,
        "summary": summary,
        "active": active,
        "roles": ["engineer"],
        "epic_id": "epic-10",
        "owned_globs": ["fractalpus/memory_cells/*.py"],
        "updated_at_utc": "2027-01-01T00:00:00Z",
    }


def _sample_decision(
    issue_id: str = "dec-001",
    *,
    title: str = "Use fail-open guard loading",
    body: str = "Missing or corrupt compiled scar guards must never crash recall",
) -> dict[str, object]:
    return {
        "issue_id": issue_id,
        "title": title,
        "body": body,
        "roles": ["engineer"],
        "epic_id": "epic-10",
        "owned_globs": ["fractalpus/memory_cells/*.py"],
        "updated_at_utc": "2027-01-02T00:00:00Z",
    }


def test_merge_compiled_scar_guards_canonical_envelope(tmp_path: Path) -> None:
    _write_guards_file(
        tmp_path,
        {
            "schema_version": "1.0",
            "guards": [_sample_guard("g-canon-1")],
        },
    )
    index = LivingMemoryIndex()
    receipt = index.merge_compiled_scar_guards(tmp_path)

    assert receipt["loaded"] == 1
    assert receipt["fail_open"] is True
    assert receipt["source"] == DEFAULT_COMPILED_SCAR_GUARDS_RELPATH
    assert "guard:g-canon-1" in receipt["sha384_digests"]
    digest = receipt["sha384_digests"]["guard:g-canon-1"]
    assert _SHA384_HEX_RE.match(digest)

    hits = index.query("subprocess timeout", top_k=5)
    assert any(hit.issue_id == "guard:g-canon-1" for hit in hits)


def test_merge_compiled_scar_guards_bare_list(tmp_path: Path) -> None:
    guards_path = _write_guards_file(
        tmp_path,
        [_sample_guard("g-bare-1", title="Bare list guard", summary="Avoid unbounded retries")],
    )
    index = LivingMemoryIndex()
    receipt = index.merge_compiled_scar_guards(guards_path)

    assert receipt["loaded"] == 1
    assert receipt["fail_open"] is True
    digest = receipt["sha384_digests"]["guard:g-bare-1"]
    assert _SHA384_HEX_RE.match(digest)

    cone = index.recall_cone_with_guards("unbounded retries", guards_path_or_root=guards_path)
    assert cone["compiled_guards_loaded"] == 1
    assert cone["fail_open"] is True
    assert _SHA384_HEX_RE.match(cone["provenance_index"]["guard:g-bare-1"])
    assert any(hit.issue_id == "guard:g-bare-1" for hit in cone["hits"])


def test_living_decisions_merge_and_dedup() -> None:
    guards = [_sample_guard("dup-1", title="Guard dup"), _sample_guard("g-unique")]
    decisions = [
        _sample_decision("dup-1", title="Decision dup should be deduped"),
        _sample_decision("dec-fresh-1", title="Fresh living decision"),
    ]
    merged = merge_compiled_guards_and_decisions_for_cone(guards, decisions)
    assert len(merged) == 3
    source_kinds = [item["source_kind"] for item in merged]
    assert source_kinds == ["compiled_scar_guard", "compiled_scar_guard", "living_decision"]
    for item in merged:
        assert _SHA384_HEX_RE.match(item["sha384"])
        assert item["provenance_sha384"] == item["sha384"]

    index = LivingMemoryIndex()
    dec_receipt = index.merge_living_decisions(decisions)
    assert dec_receipt["loaded"] == 2
    assert _SHA384_HEX_RE.match(dec_receipt["sha384_digests"]["dec-fresh-1"])
    hits = index.query("Fresh living decision", top_k=5)
    assert any(hit.issue_id == "dec-fresh-1" for hit in hits)


def test_recall_cone_with_guards_and_decisions_provenance(tmp_path: Path) -> None:
    _write_guards_file(
        tmp_path,
        {"schema_version": "1.0", "guards": [_sample_guard("g-cone-1")]},
    )
    index = LivingMemoryIndex()
    cone = index.recall_cone_with_guards(
        "fail-open timeout",
        guards_path_or_root=tmp_path,
        living_decisions=[_sample_decision("dec-cone-1")],
        top_k=5,
    )
    assert cone["compiled_guards_loaded"] == 1
    assert cone["living_decisions_loaded"] == 1
    assert cone["fail_open"] is True
    assert _SHA384_HEX_RE.match(cone["provenance_index"]["guard:g-cone-1"])
    assert _SHA384_HEX_RE.match(cone["provenance_index"]["dec-cone-1"])


@pytest.mark.parametrize(
    "content",
    [
        None,  # missing file
        "",  # empty file
        "{not valid json",  # corrupt JSON
        json.dumps({"schema_version": "1.0", "guards": "wrong-type"}),  # wrong type
        json.dumps(42),  # wrong root type
    ],
)
def test_merge_compiled_scar_guards_fail_open(tmp_path: Path, content: str | None) -> None:
    if content is not None:
        path = tmp_path / DEFAULT_COMPILED_SCAR_GUARDS_RELPATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    index = LivingMemoryIndex()
    receipt = index.merge_compiled_scar_guards(tmp_path)
    assert receipt["loaded"] == 0
    assert receipt["fail_open"] is True
    assert receipt["sha384_digests"] == {}


def test_inactive_guard_filtering(tmp_path: Path) -> None:
    _write_guards_file(
        tmp_path,
        {
            "schema_version": "1.0",
            "guards": [
                _sample_guard("g-active", active=True),
                _sample_guard("g-inactive", active=False),
            ],
        },
    )
    index_default = LivingMemoryIndex()
    rec_default = index_default.merge_compiled_scar_guards(tmp_path)
    assert rec_default["loaded"] == 1
    assert "guard:g-active" in rec_default["sha384_digests"]
    assert "guard:g-inactive" not in rec_default["sha384_digests"]

    index_all = LivingMemoryIndex()
    rec_all = index_all.merge_compiled_scar_guards(tmp_path, include_inactive=True)
    assert rec_all["loaded"] == 2
    assert "guard:g-active" in rec_all["sha384_digests"]
    assert "guard:g-inactive" in rec_all["sha384_digests"]


def test_memory_query_cmd_guards_and_scars_json_and_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_guards_file(
        tmp_path,
        {"schema_version": "1.0", "guards": [_sample_guard("g-cli-1")]},
    )
    graveyard_path = tmp_path / ".ops" / "graveyard.jsonl"
    graveyard_path.parent.mkdir(parents=True, exist_ok=True)
    graveyard_path.write_text(
        json.dumps(
            {
                "id": "scar-cli-1",
                "record_id": "scar-cli-1",
                "kind": "scar",
                "source": "graveyard",
                "summary": "Timeout scar during CLI recall",
                "text": "Timeout scar during CLI recall",
                "valid_from": "2026-01-01T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # Backward compatibility: omitting flags omits compiled_guards and scars keys.
    args_plain = _parse_memory_query(["memory", "query", "timeout", "--repo", str(tmp_path), "--json"])
    assert args_plain.func(args_plain) == 0
    plain_payload = json.loads(capsys.readouterr().out)
    assert "compiled_guards" not in plain_payload
    assert "scars" not in plain_payload
    assert plain_payload["injection_chars"] <= plain_payload["budget_chars"]

    # Bare --compiled-guards + --scars in JSON mode.
    args_json = _parse_memory_query(
        [
            "memory",
            "query",
            "timeout",
            "--repo",
            str(tmp_path),
            "--compiled-guards",
            "--scars",
            "--budget-chars",
            "120",
            "--json",
        ]
    )
    assert args_json.func(args_json) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["compiled_guards"]) == 1
    assert _SHA384_HEX_RE.match(payload["compiled_guards"][0]["sha384"])
    assert payload["loaded"]["compiled_guards"] == 1
    assert len(payload["scars"]) == 1
    assert _SHA384_HEX_RE.match(payload["scars"][0]["sha384"])
    assert len(payload["injection"]) <= 120
    assert payload["injection_chars"] <= 120

    # Explicit path in text mode.
    explicit_path = _write_guards_file(
        tmp_path,
        [_sample_guard("g-explicit-1", title="Explicit guard", summary="Timeout explicit advice")],
        relpath="custom_guards.json",
    )
    args_text = _parse_memory_query(
        [
            "memory",
            "query",
            "timeout",
            "--repo",
            str(tmp_path),
            "--compiled-guards",
            str(explicit_path),
            "--scars",
            "--budget-chars",
            "140",
        ]
    )
    assert args_text.func(args_text) == 0
    text_out = capsys.readouterr().out.rstrip("\n")
    assert len(text_out) <= 140
    assert "[guard:g-explicit-1]" in text_out
