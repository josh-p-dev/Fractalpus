"""Tests for BH-12B (#9541): BOM-safe utf-8-sig JSON reading and fail-safe preservation."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.bus.directory import (
    FORWARDING_ALIASES_FILENAME,
    load_forwarding_aliases,
    register_forwarding_alias,
    resolve_forwarding_alias,
)
from scripts.config_loader import ConfigError, _read_json_dict


def test_config_loader_reads_utf8_bom_json(tmp_path: Path) -> None:
    cfg = tmp_path / "fractalpus.json"
    payload = {"org_name": "TestOrg", "models": {"l3": "gemini-helium-medium"}}
    cfg.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))

    assert _read_json_dict(cfg) == payload


def test_config_loader_reads_plain_utf8_json(tmp_path: Path) -> None:
    cfg = tmp_path / "fractalpus.json"
    payload = {"org_name": "PlainOrg", "models": {"l3": "gemini-helium-medium"}}
    cfg.write_text(json.dumps(payload), encoding="utf-8")

    assert _read_json_dict(cfg) == payload


def test_config_loader_corrupt_json_preserves_disk_file(tmp_path: Path) -> None:
    cfg = tmp_path / "fractalpus.json"
    corrupt_bytes = b"\xef\xbb\xbf{corrupt json"
    cfg.write_bytes(corrupt_bytes)

    with pytest.raises(ConfigError, match="Malformed JSON"):
        _read_json_dict(cfg)

    assert cfg.read_bytes() == corrupt_bytes


def test_directory_loads_utf8_bom_forwarding_aliases(tmp_path: Path) -> None:
    alias_file = tmp_path / FORWARDING_ALIASES_FILENAME
    payload = {"cid-old": "cid-mid", "cid-mid": "cid-new"}
    alias_file.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))

    assert load_forwarding_aliases(tmp_path) == payload
    assert resolve_forwarding_alias(tmp_path, "cid-old") == "cid-new"


def test_directory_loads_plain_utf8_forwarding_aliases(tmp_path: Path) -> None:
    alias_file = tmp_path / FORWARDING_ALIASES_FILENAME
    payload = {"cid-a": "cid-b"}
    alias_file.write_text(json.dumps(payload), encoding="utf-8")

    assert load_forwarding_aliases(tmp_path) == payload
    assert resolve_forwarding_alias(tmp_path, "cid-a") == "cid-b"


def test_directory_corrupt_aliases_never_overwritten_on_register(tmp_path: Path) -> None:
    alias_file = tmp_path / FORWARDING_ALIASES_FILENAME
    corrupt_bytes = b"\xef\xbb\xbf{not valid json"
    alias_file.write_bytes(corrupt_bytes)

    with pytest.raises(ValueError, match="Corrupt forwarding aliases file"):
        register_forwarding_alias(tmp_path, "cid-old", "cid-new")

    assert alias_file.read_bytes() == corrupt_bytes
