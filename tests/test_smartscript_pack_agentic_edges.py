"""Behavioral edge-case tests for SmartScript v2 pack_loader and agentic_engine facade."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.smartscripts import agentic_engine
from fractalpus.smartscripts.pack_loader import (
    canonicalize_pack_payload,
    clear_pack_cache,
    dispatch_replay_envelope,
    load_declarative_pack,
    seal_pack_manifest,
    validate_pack_manifest,
    verify_pack_manifest,
)


def test_canonicalize_rejects_non_finite_floats() -> None:
    for bad_value in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            canonicalize_pack_payload({"id": "p1", "score": bad_value})


def test_validate_pack_manifest_rejects_non_finite_floats() -> None:
    for bad_value in (math.nan, math.inf, -math.inf):
        res = validate_pack_manifest(
            {
                "id": "p1",
                "schema_version": "smartscript.v2",
                "steps": [{"id": "s1", "action": "noop", "weight": bad_value}],
            }
        )
        assert res["ok"] is False
        assert res["error_code"] == "INVALID_SCHEMA"


def test_validate_pack_manifest_checks_both_steps_and_nodes_for_path_traversal() -> None:
    res = validate_pack_manifest(
        {
            "id": "p-dual",
            "schema_version": "smartscript.v2",
            "steps": [{"id": "s1", "action": "ok"}],
            "nodes": [{"id": "n1", "path": "../etc/passwd"}],
        }
    )
    assert res["ok"] is False
    assert res["error_code"] == "PATH_TRAVERSAL"


def test_validate_pack_manifest_rejects_non_string_node_id() -> None:
    for bad_id in (True, 123, ["a"]):
        res = validate_pack_manifest(
            {
                "id": "p-bad-id",
                "schema_version": "smartscript.v2",
                "steps": [{"id": bad_id, "action": "noop"}],
            }
        )
        assert res["ok"] is False
        assert res["error_code"] == "INVALID_SCHEMA"


def test_validate_pack_manifest_rejects_dangling_depends_on_without_id() -> None:
    res = validate_pack_manifest(
        {
            "id": "p-dangling",
            "schema_version": "smartscript.v2",
            "steps": [{"action": "noop", "depends_on": ["missing"]}],
        }
    )
    assert res["ok"] is False
    assert res["error_code"] == "DANGLING_DEPENDENCY"


def test_dispatch_replay_envelope_rejects_non_string_nonce() -> None:
    manifest = {
        "id": "p-replay",
        "schema_version": "smartscript.v2",
        "steps": [{"id": "s1", "action": "noop"}],
    }
    sealed = seal_pack_manifest(manifest, prefer_native=False)
    res = dispatch_replay_envelope(
        manifest,
        expected_sha256=sealed["sha256"],
        replay_nonce=123,  # type: ignore[arg-type]
        prefer_native=False,
    )
    assert res["ok"] is False
    assert res["error_code"] == "INVALID_SCHEMA"


def test_verify_and_replay_valid_manifest_round_trip() -> None:
    manifest = {
        "id": "p-valid",
        "schema_version": "smartscript.v2",
        "steps": [
            {"id": "a", "action": "prepare"},
            {"id": "b", "action": "run", "depends_on": ["a"]},
        ],
    }
    sealed = seal_pack_manifest(manifest, prefer_native=False)
    assert sealed["ok"] is True
    verified = verify_pack_manifest(
        manifest,
        expected_sha256=sealed["sha256"],
        prefer_native=False,
    )
    assert verified["ok"] is True
    assert verified["verified"] is True
    replayed = dispatch_replay_envelope(
        manifest,
        expected_sha256=sealed["sha256"],
        replay_nonce="nonce-1",
        prefer_native=False,
    )
    assert replayed["ok"] is True
    assert len(replayed["replay_digest"]) == 64


def test_load_declarative_pack_rejects_traversal_pack_id() -> None:
    for bad_id in ("", "  ", "../evil", "a/b", "a\\b", "a\x00b"):
        with pytest.raises(ValueError):
            load_declarative_pack(bad_id)


def test_read_json_rejects_non_finite_constant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clear_pack_cache()
    bad_file = tmp_path / "bad.smartscript.json"
    bad_file.write_text('{"id": "bad", "score": NaN}', encoding="utf-8")
    monkeypatch.setattr(
        "fractalpus.smartscripts.pack_loader.get_packs_dir",
        lambda: tmp_path,
    )
    with pytest.raises(ValueError):
        load_declarative_pack("bad")
    clear_pack_cache()


def test_agentic_engine_facade_exports_core_symbols() -> None:
    assert callable(agentic_engine.resolve_safe_path)
    assert callable(agentic_engine.is_forbidden_path)
    assert agentic_engine.SmartScriptAgenticEngine is not None
