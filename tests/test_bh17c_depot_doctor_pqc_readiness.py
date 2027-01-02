"""Tests for BH-17C (#9575): offline ``fractalpus depot doctor [--json]`` PQC readiness."""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import socket
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import depot_cmd


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    depot_cmd.register_parser(subparsers)
    return parser


def _make_fake_envelope_module(
    *,
    has_envelope: bool = True,
    has_verify: bool = True,
    digest_algs: tuple[str, ...] = ("sha384",),
    sig_algs: tuple[str, ...] = ("SLH-DSA-SHA2-256f",),
) -> types.SimpleNamespace:
    ns: dict[str, Any] = {
        "APPROVED_DIGEST_ALGS": digest_algs,
        "APPROVED_SIGNATURE_ALGS": sig_algs,
    }
    if has_envelope:
        ns["PackEnvelopeV2"] = type("PackEnvelopeV2", (), {})
    if has_verify:
        ns["verify_pack_envelope"] = lambda *args, **kwargs: True
    return types.SimpleNamespace(**ns)


def _make_fake_slh_dsa_module(
    *,
    params: tuple[str, ...] = ("SLH-DSA-SHA2-256f",),
    has_sign: bool = True,
    has_verify: bool = True,
) -> types.SimpleNamespace:
    ns: dict[str, Any] = {"SUPPORTED_SLH_DSA_PARAMS": params}
    if has_sign:
        ns["sign"] = lambda *args, **kwargs: b"sig"
    if has_verify:
        ns["verify"] = lambda *args, **kwargs: True
    return types.SimpleNamespace(**ns)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.29.0", (0, 29, 0)),
        ("v0.29.0", (0, 29, 0)),
        ("0.29.1rc1", (0, 29, 1)),
        ("0.29.0a1", (0, 29, 0)),
        ("0.29.0+local", (0, 29, 0)),
        ("0.28.9", (0, 28, 9)),
        ("0.30", (0, 30, 0)),
        ("", None),
        (None, None),
        ("not-a-version", None),
        ("v.bad", None),
    ],
)
def test_parse_semver_edge_cases(raw: str | None, expected: tuple[int, int, int] | None) -> None:
    assert depot_cmd._parse_semver(raw) == expected


def test_doctor_healthy_0290_and_0300(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for version in ("0.29.0", "0.30.0"):
        monkeypatch.setattr(importlib.metadata, "version", lambda _pkg, v=version: v)
        monkeypatch.setattr(
            importlib,
            "import_module",
            lambda name, v=version: (
                _make_fake_envelope_module()
                if name == "smartscript_depot.verification.pqc_envelope"
                else _make_fake_slh_dsa_module()
                if name == "smartscript_depot.verification.pqc_slh_dsa"
                else types.SimpleNamespace(__version__=v)
            ),
        )
        parser = _build_parser()
        args = parser.parse_args(["depot", "doctor", "--cache-dir", str(tmp_path), "--json"])
        rc = args.func(args)
        out = capsys.readouterr().out
        payload = json.loads(out)

        assert rc == 0
        assert payload["ok"] is True
        assert payload["installed"] is True
        assert payload["version"] == version
        assert payload["min_version"] == "0.29.0"
        assert payload["version_ok"] is True
        assert payload["pqc_ready"] is True
        assert payload["fips_205_ready"] is True
        assert payload["sha384_ready"] is True
        assert payload["cache"]["readable"] is True
        assert payload["hint"] is None


def test_doctor_drifted_080_prints_upgrade_hint_and_json_parity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda _pkg: "0.8.0")
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name: (
            _make_fake_envelope_module()
            if name == "smartscript_depot.verification.pqc_envelope"
            else _make_fake_slh_dsa_module()
        ),
    )

    parser = _build_parser()
    human_args = parser.parse_args(["depot", "doctor", "--cache-dir", str(tmp_path)])
    rc_human = human_args.func(human_args)
    human_out = capsys.readouterr().out

    json_args = parser.parse_args(["depot", "--json", "doctor", "--cache-dir", str(tmp_path)])
    rc_json = json_args.func(json_args)
    json_out = capsys.readouterr().out
    payload = json.loads(json_out)

    expected_hint = 'pip install --upgrade "smartscript-depot>=0.29.0"'
    assert rc_human == 1
    assert rc_json == 1
    assert expected_hint in human_out
    assert "unhealthy" in human_out
    assert payload["ok"] is False
    assert payload["installed"] is True
    assert payload["version"] == "0.8.0"
    assert payload["version_ok"] is False
    assert payload["hint"] == expected_hint


def test_doctor_missing_package_prints_install_hint_and_json_parity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _missing_meta(_pkg: str) -> str:
        raise importlib.metadata.PackageNotFoundError(_pkg)

    def _missing_mod(name: str) -> Any:
        raise ImportError(f"No module named {name!r}")

    monkeypatch.setattr(importlib.metadata, "version", _missing_meta)
    monkeypatch.setattr(importlib, "import_module", _missing_mod)

    parser = _build_parser()
    human_args = parser.parse_args(["depot", "doctor", "--cache-dir", str(tmp_path)])
    rc_human = human_args.func(human_args)
    human_out = capsys.readouterr().out

    json_args = parser.parse_args(["depot", "doctor", "--json", "--cache-dir", str(tmp_path)])
    rc_json = json_args.func(json_args)
    json_out = capsys.readouterr().out
    payload = json.loads(json_out)

    expected_hint = 'pip install "smartscript-depot>=0.29.0"'
    assert rc_human == 1
    assert rc_json == 1
    assert expected_hint in human_out
    assert payload["ok"] is False
    assert payload["installed"] is False
    assert payload["version"] is None
    assert payload["pqc_ready"] is False
    assert payload["fips_205_ready"] is False
    assert payload["hint"] == expected_hint


def test_doctor_0290_missing_pqc_symbols(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda _pkg: "0.29.0")
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name: (
            _make_fake_envelope_module(has_envelope=False)
            if name == "smartscript_depot.verification.pqc_envelope"
            else _make_fake_slh_dsa_module(params=())
        ),
    )

    parser = _build_parser()
    args = parser.parse_args(["depot", "doctor", "--json", "--cache-dir", str(tmp_path)])
    rc = args.func(args)
    payload = json.loads(capsys.readouterr().out)

    assert rc == 1
    assert payload["ok"] is False
    assert payload["version_ok"] is True
    assert payload["pqc_ready"] is False
    assert payload["fips_205_ready"] is False
    assert payload["checks"]["pqc_envelope"]["ok"] is False
    assert payload["checks"]["pqc_slh_dsa"]["ok"] is False


def test_doctor_cache_health_states(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda _pkg: "0.29.0")
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name: (
            _make_fake_envelope_module()
            if name == "smartscript_depot.verification.pqc_envelope"
            else _make_fake_slh_dsa_module()
        ),
    )

    missing_dir = tmp_path / "does-not-exist"
    res_missing = depot_cmd.probe_depot_doctor(cache_dir=missing_dir)
    assert res_missing["ok"] is True
    assert res_missing["cache"]["exists"] is False
    assert res_missing["cache"]["ok"] is True

    existing_dir = tmp_path / "cache-ok"
    existing_dir.mkdir()
    res_ok = depot_cmd.probe_depot_doctor(cache_dir=existing_dir)
    assert res_ok["ok"] is True
    assert res_ok["cache"]["exists"] is True
    assert res_ok["cache"]["readable"] is True

    not_a_dir = tmp_path / "cache-file"
    not_a_dir.write_text("not a dir", encoding="utf-8")
    res_file = depot_cmd.probe_depot_doctor(cache_dir=not_a_dir)
    assert res_file["ok"] is False
    assert res_file["cache"]["ok"] is False


def test_doctor_offline_guarantee(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def _no_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("depot doctor must not attempt network calls")

    monkeypatch.setattr(socket, "create_connection", _no_network)
    monkeypatch.setattr(importlib.metadata, "version", lambda _pkg: "0.29.0")
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name: (
            _make_fake_envelope_module()
            if name == "smartscript_depot.verification.pqc_envelope"
            else _make_fake_slh_dsa_module()
        ),
    )

    result = depot_cmd.probe_depot_doctor(cache_dir=tmp_path)
    assert result["ok"] is True
